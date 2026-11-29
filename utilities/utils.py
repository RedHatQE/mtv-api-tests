import copy
import functools
import hashlib
import json
import multiprocessing
import os
import re
import ssl
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from subprocess import DEVNULL, STDOUT, check_output
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse

import ovirtsdk4
import pytest
import requests
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import ApiException, DynamicApiError
from ocp_resources.cluster_service_version import ClusterServiceVersion  # noqa: I001
from ocp_resources.cluster_version import ClusterVersion
from ocp_resources.data_source import DataSource
from ocp_resources.network_attachment_definition import NetworkAttachmentDefinition
from ocp_resources.provider import Provider
from ocp_resources.resource import get_client
from packaging.version import InvalidVersion, Version

# Optional import if available
from ocp_resources.secret import Secret
from ocp_resources.virtual_machine import VirtualMachine
from ocp_resources.virtual_machine_cluster_instancetype import VirtualMachineClusterInstancetype
from ocp_resources.virtual_machine_cluster_preference import VirtualMachineClusterPreference
from openstack import exceptions as os_exc
from pytest_testconfig import config as py_config
from pyVmomi import vim
from simple_logger.logger import get_logger
from timeout_sampler import TimeoutExpiredError

from libs.base_provider import BaseProvider
from libs.forklift_inventory import ForkliftInventory
from libs.providers.openshift import OCPProvider
from libs.providers.openstack import OpenStackProvider
from libs.providers.ova import OVAProvider
from libs.providers.rhv import OvirtProvider
from libs.providers.vmware import VMWareProvider
from libs.providers.hyperv import HyperVProvider
from exceptions.exceptions import (
    PowerShellCommandError,
    ProviderEmptyContentError,
    VmBadDatastoreError,
    VmCloneError,
    VmMissingVmxError,
    VmNotFoundError,
)
from utilities.constants import MTV_OPERATOR_NAME
from utilities.resources import create_and_store_resource

LOGGER = get_logger(__name__)

DEFAULT_PROVIDERS_JSON_PATH = ".providers.json"
CLUSTER_CREDENTIAL_KEYS: tuple[str, ...] = ("cluster_host", "cluster_username", "cluster_password")
# Valid values of the NetworkMap CRD networkIPMode enum (forklift MTV-5674)
VALID_NETWORK_IP_MODES: tuple[str, ...] = ("preserve", "dhcp", "none")
# OLM CSV phase of the operator version that is actually installed; during an upgrade the
# obsolete CSV leaves this phase (Replacing/Replaced) before it is deleted.
_CSV_PHASE_SUCCEEDED = "Succeeded"
_CSV_PHASE_SUPERSEDING = ("Replacing", "Deleting")
_PEM_CERT_PATTERN = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL)
# Precedence order for explicit CA bundle environment overrides, matching Requests and OpenSSL.
_CA_BUNDLE_OVERRIDE_ENV_VARS: tuple[str, ...] = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE")


def normalize_source_network(source_vm_nic: dict[str, Any]) -> str | None:
    """Return a source NIC's network name/id, accepting str and dict network forms.

    Args:
        source_vm_nic (dict[str, Any]): Source VM NIC dict with a "network" name/id/dict.

    Returns:
        str | None: The source network name or id, or None if a dict carried neither.
    """
    source_vm_network = source_vm_nic["network"]
    if isinstance(source_vm_network, dict):
        return source_vm_network.get("name", source_vm_network.get("id", None))
    return source_vm_network


def resolve_network_map_overrides(
    network_map_overrides: list[dict[str, Any]],
    source_vms_data: dict[str, Any],
) -> list[dict[str, Any]]:
    """Resolve requirement-based network map overrides to concrete source networks.

    Each override selects a network by ``source_ip_config`` ("dhcp" — proven by a
    guest-reported dhcp IP origin (tools on Windows, guest operations on Linux),
    "static" — one static IP, "static-multiple" — several) rather than by name;
    networks are assigned in order, each used once.

    Args:
        network_map_overrides (list[dict[str, Any]]): Requirement-based overrides.
        source_vms_data (dict[str, Any]): Source VM data (from prepared_plan) keyed by VM name.

    Returns:
        list[dict[str, Any]]: New overrides with ``source_network`` set to a matched network name.

    Raises:
        ValueError: If no unused network matches an override's requirement.
    """
    networks_by_ip_config: dict[str, list[str]] = {}
    for vm_data in source_vms_data.values():
        for nic in vm_data.get("network_interfaces", []):
            ip_configs = nic.get("ip_addresses", [])
            static_ip_count = sum(1 for ip_config in ip_configs if ip_config.get("is_static_ip"))
            if static_ip_count == 1:
                ip_config_mode = "static"
            elif static_ip_count > 1:
                ip_config_mode = "static-multiple"
            elif any(ip_config.get("ip_origin") == "dhcp" for ip_config in ip_configs):
                # Only guest tools reporting a dhcp IP origin proves a NIC is
                # DHCP-served; missing origin data must not satisfy the requirement.
                ip_config_mode = "dhcp"
            else:
                continue
            network = normalize_source_network(nic)
            if network is None:
                raise ValueError(f"Source VM NIC '{nic.get('name')}' has no resolvable network name")
            if network not in networks_by_ip_config.setdefault(ip_config_mode, []):
                networks_by_ip_config[ip_config_mode].append(network)

    resolved_overrides: list[dict[str, Any]] = []
    used_networks: set[str] = set()
    for override in network_map_overrides:
        candidates = [
            network
            for network in networks_by_ip_config.get(override["source_ip_config"], [])
            if network not in used_networks
        ]
        if not candidates:
            unavailable_vms = [
                vm_name for vm_name, vm_data in source_vms_data.items() if vm_data.get("guest_info_unavailable")
            ]
            hint = ""
            if unavailable_vms:
                hint = (
                    f" VMware Tools did not report guest info for {', '.join(unavailable_vms)}, so IP origins "
                    "(and therefore the dhcp/static requirement) could not be determined."
                )
            raise ValueError(
                f"No unused source network with guest IP configuration "
                f"'{override['source_ip_config']}' for a network_map_overrides entry; "
                f"available: {networks_by_ip_config}{hint}"
            )
        used_networks.add(candidates[0])
        resolved_overrides.append({**override, "source_network": candidates[0]})
    return resolved_overrides


def resolve_providers_json_path(cli_path: str | None = None) -> str:
    """Resolve and validate the providers JSON file path.

    Resolution order:
        1. ``cli_path`` argument (e.g. from ``--providers-json`` pytest CLI arg).
        2. ``PROVIDERS_JSON_PATH`` environment variable.
        3. Default ``.providers.json`` in the current working directory.

    Args:
        cli_path (str | None): Explicit path from CLI argument.

    Returns:
        str: The resolved file path.

    Raises:
        FileNotFoundError: If the resolved file does not exist.
    """
    if cli_path is not None:
        resolved = cli_path
    else:
        resolved = os.environ.get("PROVIDERS_JSON_PATH", DEFAULT_PROVIDERS_JSON_PATH)

    if not Path(resolved).is_file():
        raise FileNotFoundError(f"Providers JSON file not found: '{resolved}'")

    return resolved


def load_source_providers(providers_json_path: str | None = None) -> dict[str, dict[str, Any]]:
    """Load source providers from providers JSON file.

    The file path is resolved and validated via ``resolve_providers_json_path()``.

    Args:
        providers_json_path (str | None): Explicit path to the providers JSON file.

    Returns:
        dict[str, dict[str, Any]]: Provider configurations keyed by provider name.

    Raises:
        ProviderEmptyContentError: If the file is empty.
        ValueError: If the file does not contain a JSON mapping.
    """
    resolved_path = resolve_providers_json_path(cli_path=providers_json_path)

    with open(resolved_path) as fd:
        content = fd.read()
        if not content.strip():
            raise ProviderEmptyContentError(path=resolved_path)
        providers = json.loads(content)
        if not isinstance(providers, dict):
            raise ValueError(
                f"Providers JSON must be a mapping of provider names to configurations, "
                f"got {type(providers).__name__}: '{resolved_path}'"
            )
        return providers


def generate_class_hash_prefix(nodeid: str, session_uuid: str, length: int = 6) -> str:
    """Generate a FIPS-compliant hash prefix for class-based resource naming.

    Args:
        nodeid (str): The pytest node ID (e.g., request.node.nodeid).
        session_uuid (str): Unique session identifier for parallel execution safety.
        length (int): Length of the hash prefix (default: 6).

    Returns:
        str: A hex prefix of the specified length (e.g., "a1b2c3").
    """
    return hashlib.sha256(f"{nodeid}\x00{session_uuid}".encode()).hexdigest()[:length]


def vmware_provider(provider_data: dict[str, Any]) -> bool:
    return provider_data["type"] == Provider.ProviderType.VSPHERE


def rhv_provider(provider_data: dict[str, Any]) -> bool:
    return provider_data["type"] == Provider.ProviderType.RHV


def openstack_provider(provider_data: dict[str, Any]) -> bool:
    return provider_data["type"] == Provider.ProviderType.OPENSTACK


def ova_provider(provider_data: dict[str, Any]) -> bool:
    return provider_data["type"] == Provider.ProviderType.OVA


def ocp_provider(provider_data: dict[str, Any]) -> bool:
    return provider_data["type"] == Provider.ProviderType.OPENSHIFT


def hyperv_provider(provider_data: dict[str, Any]) -> bool:
    """Check if provider data is for a Hyper-V provider.

    Args:
        provider_data (dict[str, Any]): Provider configuration dictionary.

    Returns:
        bool: True if the provider type is Hyper-V.
    """
    return provider_data["type"] == Provider.ProviderType.HYPERV


# provider_data is .providers.json config whose value types vary across provider types,
# so dict[str, Any] is required (same as the sibling provider type checks above).
def hyperv_smb_max_channels(provider_data: dict[str, Any]) -> str | None:
    """SMB max_channels for Provider.smb_max_channels when two-phase Hyper-V is configured.

    Args:
        provider_data (dict[str, Any]): Source provider configuration.

    Returns:
        str | None: Channel count for spec.settings.smbMaxChannels, or None when the
        Provider CR should omit the setting.
    """
    if not hyperv_provider(provider_data=provider_data):
        return None
    if not any(plan.get("pre_copy_source_disks", False) for plan in py_config["tests_params"].values()):
        return None
    return str(py_config["smb_max_channels"])


def _extract_pem_certificates(raw_text: str) -> list[str]:
    """Extract clean PEM-encoded certificate blocks from raw text.

    Args:
        raw_text (str): Raw text containing zero or more PEM certificates.

    Returns:
        list[str]: Extracted PEM certificate blocks in appearance order.
    """
    return _PEM_CERT_PATTERN.findall(raw_text)


def _extract_url_port(url: str, default: int = 443) -> int:
    """Extract the TCP port from a URL, falling back to the given default.

    Args:
        url (str): Endpoint URL (with or without scheme).
        default (int): Default port when the URL does not specify one.

    Returns:
        int: Parsed port number or ``default``.
    """
    parsed = urlparse(url if "://" in url else f"https://{url}")
    return parsed.port or default


def generate_ca_cert_file(provider_fqdn: str, cert_file: Path, port: int = 443) -> Path:
    """Fetch PEM CA certificates from provider FQDN and save to file.

    Args:
        provider_fqdn (str): Fully qualified domain name or IP address of the provider.
        cert_file (Path): Path where the certificate chain will be saved.
        port (int): Port to connect to (default: 443 for HTTPS).

    Returns:
        Path: Path to the certificate file.

    Raises:
        ValueError: If no valid PEM certificates can be extracted from the endpoint.
    """
    if ":" in provider_fqdn and not provider_fqdn.startswith("["):
        target = f"[{provider_fqdn}]:{port}"
    else:
        target = f"{provider_fqdn}:{port}"

    cert = check_output(
        ["openssl", "s_client", "-connect", target, "-showcerts"],
        stdin=DEVNULL,
        stderr=STDOUT,
    )

    pem_blocks = _extract_pem_certificates(raw_text=cert.decode("utf-8", errors="replace"))
    if not pem_blocks:
        raise ValueError(f"Failed to download valid certificate from {provider_fqdn}:{port}")

    cert_file.write_text("\n".join(pem_blocks) + "\n", encoding="utf-8")
    return cert_file


def _collect_pem_certificates_from_path(ca_path: Path) -> list[str]:
    """Collect PEM-encoded certificate blocks from a CA file or directory.

    Args:
        ca_path (Path): Path to a PEM certificate file or a directory of PEM files.

    Returns:
        list[str]: Extracted PEM certificate blocks in deterministic order.
    """
    if ca_path.is_file():
        return _extract_pem_certificates(raw_text=ca_path.read_text(encoding="utf-8", errors="replace"))
    if not ca_path.is_dir():
        return []

    pem_blocks: list[str] = []
    seen_files: set[Path] = set()
    for entry in sorted(ca_path.iterdir()):
        if not entry.is_file():
            continue
        resolved = entry.resolve()
        if resolved in seen_files:
            continue
        seen_files.add(resolved)
        pem_blocks.extend(_extract_pem_certificates(raw_text=entry.read_text(encoding="utf-8", errors="replace")))
    return pem_blocks


def build_ca_bundle_file(cert_file: Path, bundle_file: Path) -> Path:
    """Build a CA bundle combining trusted base CA certificates with a provider certificate file.

    When ``REQUESTS_CA_BUNDLE``, ``CURL_CA_BUNDLE``, or ``SSL_CERT_FILE`` is set, the first
    configured override path (PEM file or directory) is used as the sole base trust store
    (matching Requests precedence) rather than appending default public roots. Otherwise,
    Requests' and OpenSSL's default CA bundles form the base trust store.

    Args:
        cert_file (Path): Path to the provider's PEM certificate file.
        bundle_file (Path): Destination path for the combined CA bundle.

    Returns:
        Path: Path to the written CA bundle file.

    Raises:
        ValueError: If ``cert_file`` contains no valid PEM certificates, or if a configured
            CA bundle override environment variable does not point to an existing file or
            directory containing valid PEM certificates.
    """
    provider_pem_blocks = _extract_pem_certificates(raw_text=cert_file.read_text(encoding="utf-8", errors="replace"))
    if not provider_pem_blocks:
        raise ValueError(f"No valid PEM certificates found in {cert_file}")

    override_env = next(
        ((env_var, env_path) for env_var in _CA_BUNDLE_OVERRIDE_ENV_VARS if (env_path := os.environ.get(env_var))),
        None,
    )
    pem_blocks: list[str] = []
    if override_env is not None:
        env_var, env_path = override_env
        override_path = Path(env_path)
        if not (override_path.is_file() or override_path.is_dir()):
            raise ValueError(f"{env_var} points to a non-existent or unsupported CA path: {override_path}")
        override_pem_blocks = _collect_pem_certificates_from_path(ca_path=override_path)
        if not override_pem_blocks:
            raise ValueError(f"{env_var} contains no valid PEM certificates: {override_path}")
        pem_blocks.extend(override_pem_blocks)
    else:
        seen_paths: set[Path] = set()
        for raw_path in (requests.utils.DEFAULT_CA_BUNDLE_PATH, ssl.get_default_verify_paths().cafile):
            if not raw_path:
                continue
            candidate = Path(raw_path)
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            pem_blocks.extend(_collect_pem_certificates_from_path(ca_path=resolved))

    pem_blocks.extend(provider_pem_blocks)
    deduped_blocks = list(dict.fromkeys(pem_blocks))
    bundle_file.write_text("\n".join(deduped_blocks) + "\n", encoding="utf-8")
    return bundle_file


def _fetch_and_store_cacert(
    source_provider_data: dict[str, Any],
    secret_string_data: dict[str, Any],
    tmp_dir: pytest.TempPathFactory | None,
    session_uuid: str,
    ca_cert_key: str = "cacert",
    port: int = 443,
) -> Path:
    """Fetch CA certificate from provider and store in secret data.

    Args:
        source_provider_data (dict[str, Any]): Provider configuration with 'type' and 'fqdn'.
        secret_string_data (dict[str, Any]): Secret data dict to store the certificate in.
        tmp_dir (pytest.TempPathFactory | None): Temp directory factory for cert file.
        session_uuid (str): Session UUID for unique filename.
        ca_cert_key (str): Secret field name for the CA certificate. Defaults to "cacert".
            Use "ca.crt" for the standard Kubernetes convention (MTV-4561).
        port (int): Port to connect to for certificate retrieval (default: 443).

    Returns:
        Path: Path to the certificate file.

    Raises:
        ValueError: If tmp_dir is not provided.
    """
    source_provider_type = source_provider_data["type"]
    if not tmp_dir:
        raise ValueError(f"tmp_dir is required for {source_provider_type} with SSL verification")

    cert_file = generate_ca_cert_file(
        provider_fqdn=source_provider_data["fqdn"],
        cert_file=tmp_dir.mktemp(source_provider_type.upper()) / f"{source_provider_type}_{session_uuid}_cert.crt",
        port=port,
    )
    secret_string_data[ca_cert_key] = cert_file.read_text()
    return cert_file


def _normalize_vmware_url_for_tls(api_url: str, fqdn: str) -> str:
    """Replace the host in a VMware API URL with the FQDN for TLS verification.

    When TLS verification is enabled (insecure=False), the URL host must match
    the certificate's hostname SANs. VMware provider data may contain an IP
    address in ``api_url`` while the certificate is issued for the FQDN.

    Args:
        api_url (str): Original API URL (e.g., "https://10.6.46.250/sdk").
        fqdn (str): Fully qualified domain name matching the certificate.

    Returns:
        str: URL with host replaced by FQDN (e.g., "https://vcenter.example.com/sdk").
    """
    parsed = urlparse(api_url)
    # Preserve port from original URL if fqdn doesn't include one
    if ":" not in fqdn and parsed.port:
        netloc = f"{fqdn}:{parsed.port}"
    else:
        netloc = fqdn
    normalized = parsed._replace(netloc=netloc)
    return urlunparse(normalized)


def background(func):
    """Use @background above the function you want to run in the background"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        proc = multiprocessing.Process(target=func, args=args, kwargs=kwargs)
        proc.start()

    return wrapper


def get_per_nic_networks(
    source_provider: BaseProvider,
    source_provider_inventory: ForkliftInventory,
    vms: list[str],
) -> list[dict[str, str]]:
    """Collect one network entry per NIC across all VMs without deduplication.

    Delegates to the provider-specific ``vms_networks_mappings()`` with
    ``deduplicate=False`` so each NIC produces its own entry — even when
    multiple NICs share the same source network.

    Note:
        RHV templates are not present in the Forklift inventory - only cloned
        VMs are (see ``OvirtProvider.get_vm_or_template_networks()``). This
        function queries the inventory directly because ``deduplicate=False``
        has no equivalent on ``BaseProvider.get_vm_or_template_networks()``,
        so it only supports RHV names that already exist as VMs in inventory
        (i.e. cloned VMs), not un-cloned template names.

    Args:
        source_provider (BaseProvider): Source provider instance, used to raise a
            clear error for the unsupported RHV-template case.
        source_provider_inventory (ForkliftInventory): Source provider inventory.
        vms (list[str]): VM names to query.

    Returns:
        list[dict[str, str]]: Network entries, one per NIC (may contain duplicates).

    Raises:
        ValueError: If no network mappings found for the given VMs, or if the
            source provider is RHV and any of the given names are templates not
            yet present in the inventory as cloned VMs.
    """
    if isinstance(source_provider, OvirtProvider):
        missing_vms = [vm for vm in vms if vm not in source_provider_inventory.vms_names]
        if missing_vms:
            raise ValueError(
                f"per_nic_network_map is not supported for RHV templates {missing_vms}: RHV templates "
                "are not present in the Forklift inventory, and get_per_nic_networks() requires "
                "non-deduplicated, inventory-based network data. Clone the templates to VMs before "
                "requesting per-NIC network mappings."
            )

    return source_provider_inventory.vms_networks_mappings(vms=vms, deduplicate=False)


def _validate_network_map_overrides(
    network_map_overrides: list[dict[str, Any]],
    inventory_networks_by_name: dict[str, dict[str, str]],
) -> None:
    """Validate overrides against the inventory and the NetworkMap CRD constraints.

    Args:
        network_map_overrides (list[dict[str, Any]]): Per-network destination overrides.
        inventory_networks_by_name (dict[str, dict[str, str]]): Inventory networks keyed by name.

    Raises:
        ValueError: If an override's source network is not in the inventory, an inventoried
            network has no override, a source network is overridden twice, or a destination
            type or guest IP mode is invalid.
    """
    unmatched_overrides = [
        override["source_network"]
        for override in network_map_overrides
        if override["source_network"] not in inventory_networks_by_name
    ]
    if unmatched_overrides:
        raise ValueError(
            f"network_map_overrides source networks not found in inventory: {unmatched_overrides}. "
            f"Available networks: {sorted(inventory_networks_by_name)}"
        )

    override_network_names = [override["source_network"] for override in network_map_overrides]
    uncovered_networks = sorted(set(inventory_networks_by_name) - set(override_network_names))
    if uncovered_networks:
        raise ValueError(
            f"network_map_overrides must cover every source network; missing overrides for: {uncovered_networks}"
        )

    duplicated_networks = sorted({name for name in override_network_names if override_network_names.count(name) > 1})
    if duplicated_networks:
        raise ValueError(
            f"network_map_overrides must not repeat a source network: {duplicated_networks}. "
            "network_map_overrides cannot express several NICs on one source network."
        )

    for override in network_map_overrides:
        source_network = override["source_network"]
        destination_type = override["destination"]["type"]
        network_ip_mode = override.get("network_ip_mode")

        if destination_type not in ("pod", "multus", "ignored"):
            raise ValueError(
                f"Invalid destination type '{destination_type}' for source network "
                f"'{source_network}': must be 'pod', 'multus' or 'ignored'"
            )

        if network_ip_mode is not None and network_ip_mode not in VALID_NETWORK_IP_MODES:
            raise ValueError(
                f"Invalid network_ip_mode '{network_ip_mode}' for source network "
                f"'{source_network}': must be one of {VALID_NETWORK_IP_MODES}"
            )

        if destination_type == "ignored" and network_ip_mode is not None:
            raise ValueError(
                f"network_ip_mode is not allowed on an ignored destination "
                f"(source network '{source_network}'): the product rejects this combination"
            )


def _gen_network_map_entries_from_overrides(
    source_provider_inventory: ForkliftInventory,
    vms: list[str],
    multus_network_name: dict[str, str],
    network_map_overrides: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build one NetworkMap entry per override, with ``network_ip_mode`` emitted as ``networkIPMode``.

    Multus destinations get NADs (``{base}-{n}``) in override order, matching the NADs
    the ``multus_network_name`` fixture creates for the same overrides.

    Args:
        source_provider_inventory (ForkliftInventory): Source provider inventory.
        vms (list[str]): VM names to query.
        multus_network_name (dict[str, str]): Multus network base name and namespace.
        network_map_overrides (list[dict[str, Any]]): Per-network destination overrides.

    Returns:
        list[dict[str, Any]]: Network map entries, one per override.

    Raises:
        ValueError: If an override is invalid or does not cover the inventory.
    """
    inventory_networks_by_name = {
        network["name"]: network for network in source_provider_inventory.vms_networks_mappings(vms=vms)
    }
    _validate_network_map_overrides(
        network_map_overrides=network_map_overrides,
        inventory_networks_by_name=inventory_networks_by_name,
    )

    entries: list[dict[str, Any]] = []
    multus_counter = 0
    for override in network_map_overrides:
        destination_type = override["destination"]["type"]
        network_ip_mode = override.get("network_ip_mode")

        if destination_type == "multus":
            multus_counter += 1
            destination: dict[str, Any] = {
                "name": f"{multus_network_name['name']}-{multus_counter}",
                "namespace": multus_network_name["namespace"],
                "type": "multus",
            }
        elif destination_type == "ignored":
            destination = {"type": "ignored"}
        else:
            destination = {"type": "pod"}

        entry: dict[str, Any] = {
            "destination": destination,
            "source": inventory_networks_by_name[override["source_network"]],
        }
        if network_ip_mode is not None:
            entry["networkIPMode"] = network_ip_mode
        entries.append(entry)

    return entries


def gen_network_map_list(
    source_provider: BaseProvider,
    source_provider_inventory: ForkliftInventory,
    target_namespace: str,
    vms: list[str],
    multus_network_name: dict[str, str],
    pod_only: bool = False,
    per_nic_network_map: bool = False,
    network_map_overrides: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build network map entries from source provider inventory.

    Args:
        source_provider (BaseProvider): Source provider instance. Used to resolve
            networks via ``get_vm_or_template_networks()``, which handles the
            RHV-template case (templates aren't present in Forklift inventory).
        source_provider_inventory (ForkliftInventory): Source provider inventory.
        target_namespace (str): Target namespace.
        vms (list[str]): VM names to query.
        multus_network_name (dict[str, str]): Multus network name and namespace.
        pod_only (bool): Map all networks to pod network.
        per_nic_network_map (bool): Create one map entry per NIC without deduplication.
        network_map_overrides (list[dict[str, Any]] | None): Per-network destination
            overrides (pod/multus/ignored + optional guest IP mode); replaces the
            automatic destination assignment.

    Returns:
        list[dict[str, Any]]: Network map entries.

    Raises:
        ValueError: If no networks are found for the given VMs, or an override is invalid.
    """
    if network_map_overrides is not None:
        return _gen_network_map_entries_from_overrides(
            source_provider_inventory=source_provider_inventory,
            vms=vms,
            multus_network_name=multus_network_name,
            network_map_overrides=network_map_overrides,
        )

    network_map_list: list[dict[str, Any]] = []
    _destination_pod: dict[str, str] = {"type": "pod"}
    multus_counter = 1

    if per_nic_network_map:
        networks = get_per_nic_networks(
            source_provider=source_provider, source_provider_inventory=source_provider_inventory, vms=vms
        )
    else:
        networks = source_provider_inventory.vms_networks_mappings(vms=vms)

    for index, network in enumerate(networks):
        if pod_only or index == 0:
            # First network or pod_only mode → pod network
            _destination = _destination_pod
        else:
            # Extract base name and namespace from multus_network_name (only when needed)
            multus_network_name_str = multus_network_name["name"]
            multus_namespace = multus_network_name["namespace"]

            # Generate unique NAD name for each additional network
            # Use consistent naming: {base_name}-1, {base_name}-2, etc.
            # Where base_name includes unique test identifier (e.g., cnv-bridge-abc12345)
            nad_name = f"{multus_network_name_str}-{multus_counter}"

            _destination = {
                "name": nad_name,
                "namespace": multus_namespace,
                "type": "multus",
            }
            multus_counter += 1  # Increment for next NAD

        network_map_list.append({
            "destination": _destination,
            "source": network,
        })
    return network_map_list


@contextmanager
def create_source_provider(
    source_provider_data: dict[str, Any],
    namespace: str,
    admin_client: DynamicClient,
    session_uuid: str,
    fixture_store: dict[str, Any],
    ocp_admin_client: DynamicClient,
    destination_ocp_secret: Secret,
    insecure: bool,
    tmp_dir: pytest.TempPathFactory | None = None,
    ca_cert_key: str = "cacert",
) -> Generator[BaseProvider, None, None]:
    """Source provider configured and registered as a Forklift Provider CR.

    Args:
        source_provider_data (dict[str, Any]): Provider configuration from providers JSON.
        namespace (str): Target namespace for the provider resources.
        admin_client (DynamicClient): OpenShift client for resource creation.
        session_uuid (str): Unique session identifier for resource naming.
        fixture_store (dict[str, Any]): Session fixture store for resource tracking and teardown.
        ocp_admin_client (DynamicClient): OpenShift admin client for cluster operations.
        destination_ocp_secret (Secret): Secret for the destination OCP provider.
        insecure (bool): Whether to skip TLS certificate verification.
        tmp_dir (pytest.TempPathFactory | None): Temporary directory factory for storing fetched certificates.
        ca_cert_key (str): Secret data key for the CA certificate (default: "cacert",
            use "ca.crt" to test the alternative secret field name).

    Yields:
        BaseProvider: Connected source provider instance.

    Raises:
        ValueError: If the provider type cannot be determined from source_provider_data.
        ValueError: If the provider secret fails to create.
        ConnectionError: If the provider is created but its availability check fails.
    """
    # common
    source_provider_secret: Secret | None = None
    source_provider: Any = None
    source_provider_data_copy = copy.deepcopy(source_provider_data)
    # Configured URL, kept before provider-specific rewrites (e.g. the OpenShift cluster host)
    # so failure messages report the endpoint from the providers configuration.
    configured_api_url = source_provider_data_copy["api_url"]

    # Check if copy-offload configuration is present
    has_copyoffload = "copyoffload" in source_provider_data_copy

    secret_string_data = {
        "url": source_provider_data_copy["api_url"],
        "insecureSkipVerify": "true" if insecure else "false",
    }
    provider_args = {
        "username": source_provider_data_copy["username"],
        "password": source_provider_data_copy["password"],
        "fixture_store": fixture_store,
    }
    metadata_labels = {
        "createdForProviderType": source_provider_data_copy["type"],
    }

    if ocp_provider(provider_data=source_provider_data_copy):
        source_provider = OCPProvider
        source_provider_data_copy["api_url"] = ocp_admin_client.configuration.host
        source_provider_data_copy["type"] = Provider.ProviderType.OPENSHIFT
        source_provider_secret = destination_ocp_secret

    elif vmware_provider(provider_data=source_provider_data_copy):
        source_provider = VMWareProvider
        provider_args["host"] = source_provider_data_copy["fqdn"]
        secret_string_data["user"] = source_provider_data_copy["username"]
        secret_string_data["password"] = source_provider_data_copy["password"]
        # Pass copyoffload configuration if present
        if has_copyoffload:
            provider_args["copyoffload"] = source_provider_data_copy["copyoffload"]

        if not insecure:
            original_url = source_provider_data_copy["api_url"]
            normalized_url = _normalize_vmware_url_for_tls(
                api_url=original_url,
                fqdn=source_provider_data_copy["fqdn"],
            )
            if normalized_url != original_url:
                LOGGER.info(f"Normalized VMware API URL for TLS: '{original_url}' -> '{normalized_url}'")
            source_provider_data_copy["api_url"] = normalized_url
            secret_string_data["url"] = normalized_url
            _fetch_and_store_cacert(source_provider_data_copy, secret_string_data, tmp_dir, session_uuid, ca_cert_key)

    elif rhv_provider(provider_data=source_provider_data_copy):
        source_provider = OvirtProvider
        provider_args["host"] = source_provider_data_copy["api_url"]
        secret_string_data["user"] = source_provider_data_copy["username"]
        secret_string_data["password"] = source_provider_data_copy["password"]

        # Always fetch CA certificate for RHV provider, even when insecure=True
        # The certificate is required for imageio connection, insecureSkipVerify controls validation
        cert_file = _fetch_and_store_cacert(
            source_provider_data_copy, secret_string_data, tmp_dir, session_uuid, ca_cert_key
        )

        # Set ca_file in provider_args only when secure mode (for SDK connection)
        if not insecure:
            provider_args["ca_file"] = str(cert_file)
        else:
            provider_args["insecure"] = insecure

    elif openstack_provider(provider_data=source_provider_data_copy):
        source_provider = OpenStackProvider
        provider_args["host"] = source_provider_data_copy["api_url"]
        provider_args["auth_url"] = source_provider_data_copy["api_url"]
        provider_args["project_name"] = source_provider_data_copy["project_name"]
        provider_args["user_domain_name"] = source_provider_data_copy["user_domain_name"]
        provider_args["region_name"] = source_provider_data_copy["region_name"]
        provider_args["user_domain_id"] = source_provider_data_copy["user_domain_id"]
        provider_args["project_domain_id"] = source_provider_data_copy["project_domain_id"]
        secret_string_data["username"] = source_provider_data_copy["username"]
        secret_string_data["password"] = source_provider_data_copy["password"]
        secret_string_data["regionName"] = source_provider_data_copy["region_name"]
        secret_string_data["projectName"] = source_provider_data_copy["project_name"]
        secret_string_data["domainName"] = source_provider_data_copy["user_domain_name"]

        # Add CA certificate for SSL verification
        if not insecure:
            openstack_port = _extract_url_port(url=source_provider_data_copy["api_url"])
            cert_file = _fetch_and_store_cacert(
                source_provider_data_copy, secret_string_data, tmp_dir, session_uuid, ca_cert_key, port=openstack_port
            )
            sdk_ca_bundle = build_ca_bundle_file(
                cert_file=cert_file,
                bundle_file=cert_file.with_name(f"{cert_file.stem}_bundle.crt"),
            )
            provider_args["ca_file"] = str(sdk_ca_bundle)
        else:
            provider_args["insecure"] = insecure

    elif hyperv_provider(provider_data=source_provider_data_copy):
        source_provider = HyperVProvider
        provider_args["host"] = source_provider_data_copy["fqdn"]
        secret_string_data["username"] = source_provider_data_copy["username"]
        secret_string_data["password"] = source_provider_data_copy["password"]
        secret_string_data["smbUrl"] = source_provider_data_copy["smb_url"]
        if smb_user := source_provider_data_copy.get("smb_user"):
            secret_string_data["smbUser"] = smb_user
        if smb_password := source_provider_data_copy.get("smb_password"):
            secret_string_data["smbPassword"] = smb_password

        if not insecure:
            cert_file = _fetch_and_store_cacert(
                source_provider_data_copy, secret_string_data, tmp_dir, session_uuid, ca_cert_key, port=5986
            )
            provider_args["cert_validation"] = str(cert_file)
        else:
            provider_args["cert_validation"] = False

    elif ova_provider(provider_data=source_provider_data_copy):
        source_provider = OVAProvider
        provider_args["host"] = source_provider_data_copy["api_url"]

    if not source_provider:
        raise ValueError("Failed to get source provider data")

    if not source_provider_secret:  # OCP provider use the local OCP secret
        # Creating the source Secret and source Provider CRs
        source_provider_secret = create_and_store_resource(
            fixture_store=fixture_store,
            resource=Secret,
            client=admin_client,
            namespace=namespace,
            string_data=secret_string_data,
            label=metadata_labels,
        )

    if not source_provider_secret:
        raise ValueError("Failed to create source provider secret")

    # Add copy-offload annotation only when copy-offload is configured
    provider_annotations = {}
    if vmware_provider(provider_data=source_provider_data_copy) and has_copyoffload:
        provider_annotations["forklift.konveyor.io/empty-vddk-init-image"] = "yes"

    ocp_resource_provider = create_and_store_resource(
        fixture_store=fixture_store,
        resource=Provider,
        client=admin_client,
        namespace=namespace,
        secret_name=source_provider_secret.name,
        secret_namespace=namespace,
        url=source_provider_data_copy["api_url"],
        provider_type=source_provider_data_copy["type"],
        vddk_init_image=source_provider_data_copy.get("vddk_init_image"),
        sdk_endpoint=source_provider_data_copy.get("endpoint_type"),
        management_type=source_provider_data_copy.get("management_type"),
        smb_max_channels=hyperv_smb_max_channels(provider_data=source_provider_data_copy),
        annotations=provider_annotations or None,
    )
    # OVA (NFS-based) can transiently report ConnectionFailed while NFS initializes;
    # allow retry until timeout instead of failing immediately.
    stop_status = None if ova_provider(provider_data=source_provider_data_copy) else "ConnectionFailed"
    ocp_resource_provider.wait_for_status(Provider.Status.READY, timeout=600, stop_status=stop_status)

    # this is for communication with the provider
    with source_provider(ocp_resource=ocp_resource_provider, **provider_args) as _source_provider:
        # Teardown re-creates providers from scratch; remember the CA bundle and the insecure
        # setting so those connections trust the same endpoints as this one.
        if ca_file := provider_args.get("ca_file"):
            fixture_store["source_provider_cacert"] = ca_file
        if insecure:
            fixture_store["source_provider_insecure"] = insecure
        if not _source_provider.test:
            # The wrappers connect to provider_args["host"] when they have one (Hyper-V and vSphere use the
            # fqdn, the rest use the api_url); OpenShift sets no host and connects to the cluster.
            unavailable_endpoint = provider_args.get("host") or configured_api_url
            raise ConnectionError(f"{_source_provider.type} provider {unavailable_endpoint} is not available.")

        yield _source_provider


def create_source_cnv_vms(
    fixture_store: dict[str, Any],
    client: DynamicClient,
    vms: list[dict[str, Any]],
    namespace: str,
    network_name: str,
    vm_name_suffix: str,
) -> None:
    vms_to_create: list[VirtualMachine] = []

    for vm_dict in vms:
        vms_to_create.append(
            create_and_store_resource(
                resource=VirtualMachineFromInstanceType,
                fixture_store=fixture_store,
                name=f"{vm_dict['name']}{vm_name_suffix}",
                namespace=namespace,
                client=client,
                instancetype_name="u1.small",
                preference_name="rhel.9",
                datasource_name="rhel9",
                storage_size="30Gi",
                additional_networks=[network_name],
                cloud_init_user_data="""#cloud-config
chpasswd:
expire: false
password: 123456
user: rhel
""",
                run_strategy=VirtualMachine.RunStrategy.MANUAL,
            ),
        )

    for vm in vms_to_create:
        if not vm.ready:
            vm.start()

    for vm in vms_to_create:
        vm.wait_for_ready_status(status=True)


def get_value_from_py_config(value: str) -> Any:
    config_value = py_config.get(value)

    if not config_value:
        return config_value

    if isinstance(config_value, str):
        if config_value.lower() == "true":
            return True

        if config_value.lower() == "false":
            return False

        return config_value

    return config_value


def delete_all_vms(ocp_admin_client: DynamicClient, namespace: str) -> None:
    for vm in VirtualMachine.get(client=ocp_admin_client, namespace=namespace):
        with suppress(Exception):
            vm.clean_up(wait=True)


def restore_skip_clone_power_states(
    source_provider: Any,
    original_power_states: list[tuple[str, str]],
) -> None:
    """Restore skip_clone VMs to the power state recorded before the plan setup changed it.

    skip_clone VMs are shared, real VMs (not disposable clones) that other tests may depend on,
    so the restore also has to run when the class setup fails before the plan is yielded. The
    list is drained while restoring, so the setup-failure finalizer and the teardown call are
    idempotent. Every VM is attempted: one unreachable VM must not leave the others behind.

    Args:
        source_provider (Any): Source provider owning the shared VMs. Typed ``Any`` because the
            VM power APIs it is called with are provider-specific and not declared on ``BaseProvider``.
        original_power_states (list[tuple[str, str]]): (VM name, original power state) pairs;
            drained by this call.

    Raises:
        ValueError: A VM could not be resolved, or the provider rejected the power operation.
        OSError: The provider connection failed while restoring.
        TimeoutExpiredError: The provider did not complete the power operation in time.
        VmNotFoundError: The shared source VM no longer exists.
        VmMissingVmxError: The shared source VM is missing its VMX file.
        VmBadDatastoreError: The shared source VM has a bad datastore status.
        VmCloneError: The provider reported a clone-level failure for the VM.
        PowerShellCommandError: A Windows guest rejected the power command.
        vim.fault.VimFault: The vSphere provider rejected the power operation.
        ovirtsdk4.Error: The oVirt provider rejected the power operation.
        os_exc.SDKException: The OpenStack provider rejected the power operation.
        DynamicApiError: The OpenShift API rejected the power operation.
        ApiException: An OpenShift resource call failed.

    The first failure is re-raised only after every VM was attempted.
    """
    first_error: Exception | None = None
    while original_power_states:
        vm_name, original_power = original_power_states.pop()
        try:
            provider_vm_api = source_provider.get_vm_by_name(vm_name)
            if original_power == "on":
                source_provider.start_vm(provider_vm_api)
            else:
                source_provider.stop_vm(provider_vm_api)
        except (
            ValueError,
            OSError,
            TimeoutExpiredError,
            VmNotFoundError,
            VmMissingVmxError,
            VmBadDatastoreError,
            VmCloneError,
            PowerShellCommandError,
            vim.fault.VimFault,
            ovirtsdk4.Error,
            os_exc.SDKException,
            DynamicApiError,
            ApiException,
        ) as err:
            LOGGER.error(f"Failed to restore power state '{original_power}' of skip_clone VM '{vm_name}': {err}")
            first_error = first_error or err

    if first_error is not None:
        raise first_error


class VirtualMachineFromInstanceType(VirtualMachine):
    """Custom VirtualMachine class that simplifies VM creation with instancetype/preference
    and automatically builds the entire configuration from simple parameters.
    """

    def __init__(
        self,
        instancetype_name: str,
        preference_name: str,
        datasource_name: str | None = None,
        datasource_namespace: str = "openshift-virtualization-os-images",
        storage_size: str = "30Gi",
        additional_networks: list[str] | None = None,  # List of NAD names for multus networks
        cloud_init_user_data: str | None = None,
        run_strategy: str = VirtualMachine.RunStrategy.MANUAL,
        labels: dict[str, str] | None = None,
        annotations: dict[str, str] | None = None,
        **kwargs: Any,
    ):
        """Initialize VirtualMachineFromInstanceType with automatic configuration

        Args:
            instancetype_name: Name of the cluster instancetype (e.g., "u1.small")
            preference_name: Name of the cluster preference (e.g., "rhel.9")
            datasource_name: Name of the DataSource to use for root disk
            datasource_namespace: Namespace of the DataSource (default: openshift-virtualization-os-images)
            storage_size: Size of the root disk (default: 30Gi)
            additional_networks: List of NetworkAttachmentDefinition names to add as multus networks
            cloud_init_user_data: Cloud-init user data (e.g., for setting password)
            run_strategy: VM run strategy (default: Manual)
            labels: Labels for the VM template
            annotations: Annotations for the VM
            **kwargs: Additional arguments passed to the base VirtualMachine class (name, namespace, client, etc.)

        """
        # Extract client from kwargs to use with resource creation before calling super()
        client = kwargs.get("client")
        kwargs.setdefault("client", client)

        super().__init__(**kwargs)

        # Create instancetype object - required
        self.instancetype: VirtualMachineClusterInstancetype = VirtualMachineClusterInstancetype(
            client=client,
            name=instancetype_name,
        )

        # Create preference object - required
        self.preference: VirtualMachineClusterPreference = VirtualMachineClusterPreference(
            client=client,
            name=preference_name,
        )

        # Store configuration
        self.run_strategy = run_strategy
        self.datasource_name = datasource_name
        self.datasource_namespace = datasource_namespace
        self.storage_size = storage_size
        self.additional_networks = additional_networks or []
        self.cloud_init_user_data = cloud_init_user_data
        self.vm_labels = labels or {}
        self.annotations = annotations or {}

        # Initialize lists for VM components - will be populated in to_dict() if needed
        self.data_volume_templates: list[dict[str, Any]] = []
        self.volumes: list[dict[str, Any]] = []
        self.networks: list[dict[str, Any]] = []
        self.interfaces: list[dict[str, Any]] = []

    def _build_vm_configuration(self) -> None:
        """Build the complete VM configuration from the provided parameters"""
        # Add DataSource-based disk if datasource_name is provided
        if self.datasource_name:
            # Create the DataSource object
            datasource = DataSource(client=self.client, name=self.datasource_name, namespace=self.datasource_namespace)

            # Add DataVolumeTemplate
            dv_name = self.name
            self.data_volume_templates.append({
                "metadata": {"name": dv_name},
                "spec": {
                    "sourceRef": {"kind": "DataSource", "name": datasource.name, "namespace": datasource.namespace},
                    "storage": {"resources": {"requests": {"storage": self.storage_size}}},
                },
            })

            # Add volume referencing the DataVolume
            self.volumes.append({"name": "rootdisk", "dataVolume": {"name": dv_name}})

        # Add cloud-init volume if provided
        if self.cloud_init_user_data:
            self.volumes.append({"name": "cloudinit", "cloudInitNoCloud": {"userData": self.cloud_init_user_data}})

        # Add default pod network
        self.networks.append({"name": "default", "pod": {}})
        self.interfaces.append({"name": "default", "masquerade": {}, "model": "virtio"})

        # Add additional multus networks
        for i, nad_name in enumerate(self.additional_networks):
            network_name = f"net{i + 1}"
            nad = NetworkAttachmentDefinition(client=self.client, name=nad_name, namespace=self.namespace)

            self.networks.append({"name": network_name, "multus": {"networkName": f"{nad.namespace}/{nad.name}"}})

            self.interfaces.append({"name": network_name, "bridge": {}, "model": "virtio"})

    def to_dict(self) -> None:
        """Build the VM specification"""
        super().to_dict()

        # If there's no kind_dict and no yaml_file, build it
        if not self.kind_dict and not self.yaml_file:
            # Build the VM configuration only when needed
            self._build_vm_configuration()
            # Build spec
            spec: dict[str, Any] = {}

            # Add dataVolumeTemplates if provided
            if self.data_volume_templates:
                spec["dataVolumeTemplates"] = self.data_volume_templates

            # Add instancetype reference - required
            if not self.instancetype.name:
                raise ValueError("VirtualMachineClusterInstancetype must have a name")
            spec["instancetype"] = {"kind": "VirtualMachineClusterInstancetype", "name": self.instancetype.name}

            # Add preference reference - required
            if not self.preference.name:
                raise ValueError("VirtualMachineClusterPreference must have a name")
            spec["preference"] = {"kind": "VirtualMachineClusterPreference", "name": self.preference.name}

            # Set run strategy
            spec["runStrategy"] = self.run_strategy

            # Build template
            template: dict[str, Any] = {"metadata": {}, "spec": {"domain": {"devices": {}}}}

            # Add labels to template metadata
            if self.vm_labels:
                template["metadata"]["labels"] = self.vm_labels

            # Add resources (empty for instancetype)
            template["spec"]["domain"]["resources"] = {}

            # Add interfaces
            if self.interfaces:
                template["spec"]["domain"]["devices"]["interfaces"] = self.interfaces

            # Add networks
            if self.networks:
                template["spec"]["networks"] = self.networks

            # Add volumes (already built in _build_vm_configuration)
            if self.volumes:
                template["spec"]["volumes"] = self.volumes

            # Set template in spec
            spec["template"] = template

            # Set the complete spec
            self.res["spec"] = spec


def resolve_cluster_credential(config_key: str) -> str | None:
    """Resolve a single cluster credential from pytest config, then the environment.

    Args:
        config_key (str): The pytest config key, e.g. ``cluster_username``.
            The environment fallback is the same key uppercased, e.g.
            ``CLUSTER_USERNAME``.

    Returns:
        str | None: The resolved credential, or None when neither source sets it.
    """
    configured = get_value_from_py_config(config_key)
    if configured is None:
        configured = os.environ.get(config_key.upper())
    return None if configured is None else str(configured)


def _is_blank(value: str | None) -> bool:
    """Return True when a credential value is absent, empty or whitespace only.

    Args:
        value (str | None): Credential value to inspect.

    Returns:
        bool: True when the value cannot be used as a credential.
    """
    return not value or not value.strip()


def require_cluster_credential(config_key: str) -> str:
    """Resolve a required cluster credential, rejecting a missing or blank value.

    Args:
        config_key (str): Pytest config key, e.g. ``cluster_password``; the environment fallback is
            the same key uppercased.

    Returns:
        str: The non-empty credential value.

    Raises:
        ValueError: If neither the pytest config nor the environment variable supplies a non-blank
            value. Configuration errors are ``ValueError`` by repository convention.
    """
    credential = resolve_cluster_credential(config_key) or ""
    if _is_blank(credential):
        raise ValueError(f"Missing cluster credential: set '{config_key}' in pytest config or {config_key.upper()}")
    return credential


def _validate_cluster_credentials() -> None:
    """Fail fast when cluster credentials are configured incompletely.

    The CLI passes all three credentials from an OCP provider entry, or none of
    them when it authenticates with an existing ``oc`` token. Anything in between
    is a configuration error: the run would otherwise fail deep inside the client
    library without naming what was missing, or would hand a blank credential to
    the client.

    Raises:
        ValueError: If at least one credential is set and any of them is absent,
            empty or whitespace-only.

    Returns:
        None: Validation passed; the resolved credentials are usable as-is.
    """
    resolved_credentials = {key: resolve_cluster_credential(key) for key in CLUSTER_CREDENTIAL_KEYS}
    unusable = [key for key, credential in resolved_credentials.items() if _is_blank(credential)]
    is_token_path = all(credential is None for credential in resolved_credentials.values())
    if unusable and not is_token_path:
        names = ", ".join(f"'{key}' in pytest config or {key.upper()}" for key in unusable)
        raise ValueError(f"Missing cluster credentials: set {names}")


def get_cluster_client() -> DynamicClient:
    """Get a DynamicClient for the cluster.

    Credentials are resolved from pytest-testconfig (``py_config``) first,
    then from environment variables (``CLUSTER_HOST``,
    ``CLUSTER_USERNAME``, ``CLUSTER_PASSWORD``).
    This allows the CLI to pass sensitive credentials via env vars instead of
    exposing them in process arguments.

    SSL verification is resolved from the ``CLUSTER_VERIFY_SSL``
    environment variable first (note the inverted semantics:
    ``CLUSTER_VERIFY_SSL=true`` means
    ``insecure_verify_skip=False``), then from
    ``py_config["insecure_verify_skip"]``. When neither is set, SSL
    verification is skipped by default (``insecure_verify_skip=True``).

    Returns:
        DynamicClient: The cluster client.

    Raises:
        ValueError: If the cluster credentials are configured incompletely, or
            if the client cannot be created.
    """
    _validate_cluster_credentials()
    host = resolve_cluster_credential("cluster_host")
    username = resolve_cluster_credential("cluster_username")
    password = resolve_cluster_credential("cluster_password")
    verify_ssl_env = os.environ.get("CLUSTER_VERIFY_SSL")
    if verify_ssl_env is not None:
        insecure_verify_skip = verify_ssl_env.lower() not in ("true", "1", "yes")
    else:
        insecure_verify_skip = get_value_from_py_config("insecure_verify_skip")
        if insecure_verify_skip is None:
            insecure_verify_skip = True
    client = get_client(host=host, username=username, password=password, verify_ssl=not insecure_verify_skip)
    if not isinstance(client, DynamicClient):
        raise ValueError("Failed to get client for cluster")
    return client


def get_cluster_version_str(client: DynamicClient) -> str:
    """Get the raw OpenShift cluster version string.

    Returns the version string exactly as reported by the cluster, without
    any PEP 440 normalization. Use this when the exact version string matters
    (e.g., cache directory naming).

    Args:
        client (DynamicClient): OpenShift client.

    Returns:
        str: Raw cluster version string (e.g., "4.22.0-ec.2", "4.20.1").

    Raises:
        ValueError: If version cannot be determined.
    """
    cluster_version = ClusterVersion(client=client, name="version", ensure_exists=True)

    try:
        return cluster_version.instance.status.desired.version
    except (AttributeError, KeyError) as e:
        raise ValueError(f"Failed to get OCP version: {e}") from e


def get_cluster_version(client: DynamicClient) -> Version:
    """Get the OpenShift cluster version as a PEP 440 Version object.

    Handles non-PEP 440 compliant versions (e.g., "4.22.0-ec.2") by extracting
    the base semantic version (X.Y.Z) and returning it as a Version object.
    A warning is logged when this fallback is used.

    Args:
        client (DynamicClient): OpenShift client.

    Returns:
        Version: Cluster version object (e.g., Version("4.20.1")).
            For non-PEP 440 versions like "4.22.0-ec.2", returns Version("4.22.0").

    Raises:
        ValueError: If version cannot be determined or parsed.
    """
    version_str = get_cluster_version_str(client=client)

    try:
        return Version(version_str)
    except InvalidVersion:
        match = re.match(r"(\d+\.\d+(?:\.\d+)?)", version_str)
        if not match:
            raise ValueError(f"Failed to parse OCP version '{version_str}': no base version found") from None
        base_version = match.group(1)
        LOGGER.warning(f"OCP version '{version_str}' is not PEP 440 compliant, using base version '{base_version}'")
        try:
            return Version(base_version)
        except InvalidVersion as e:
            raise ValueError(
                f"Failed to parse OCP version '{version_str}': base version '{base_version}' is also invalid"
            ) from e


def populate_vm_ids(plan: dict[str, Any], inventory: ForkliftInventory) -> None:
    """Populate VM IDs from Forklift inventory into the plan's virtual machines.

    Args:
        plan (dict[str, Any]): The migration plan containing virtual_machines list.
        inventory (ForkliftInventory): The Forklift inventory to query for VM IDs.

    Returns:
        None

    Raises:
        ValueError: If the plan is malformed (not a dict or missing 'virtual_machines' list),
            or if inventory.get_vm raises ValueError when a VM is not found.
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("virtual_machines"), list):
        raise ValueError("plan must contain 'virtual_machines' list")

    for vm in plan["virtual_machines"]:
        vm_name = vm["name"]
        vm_data = inventory.get_vm(vm_name)
        vm["id"] = vm_data["id"]


def extract_vm_from_plan(
    prepared_plan: dict[str, Any],
    vm_index: int,
    fixture_name: str,
) -> dict[str, Any]:
    """Extract a single VM from a multi-VM prepared plan.

    Helper function to create independent plan configurations for simultaneous migrations
    by extracting a specific VM from a prepared plan containing multiple VMs.

    Args:
        prepared_plan: Base prepared plan with cloned VMs
        vm_index: Zero-based index of the VM to extract
        fixture_name: Name of the calling fixture (for error messages)

    Returns:
        Deep copy of prepared plan with only the specified VM

    Raises:
        ValueError: If prepared_plan contains insufficient VMs for the requested index
        ValueError: If VM name is missing from source_vms_data
    """
    vms = prepared_plan.get("virtual_machines", [])
    min_required_vms = vm_index + 1

    if len(vms) < min_required_vms:
        raise ValueError(f"{fixture_name} requires at least {min_required_vms} VM(s) in prepared_plan")

    plan: dict[str, Any] = copy.deepcopy(prepared_plan)
    plan["virtual_machines"] = [plan["virtual_machines"][vm_index]]

    vm_name = plan["virtual_machines"][0]["name"]
    if vm_name not in prepared_plan.get("source_vms_data", {}):
        raise ValueError(f"VM '{vm_name}' missing from prepared_plan source_vms_data")

    plan["source_vms_data"] = {vm_name: prepared_plan["source_vms_data"][vm_name]}
    return plan


def _get_csv_replaces(csv: ClusterServiceVersion) -> Optional[str]:
    """Return the CSV name replaced by the given CSV, if any."""
    spec = csv.instance.spec or {}
    if isinstance(spec, dict):
        return spec.get("replaces")
    return getattr(spec, "replaces", None)


def get_mtv_version(client: DynamicClient) -> str:
    """Get MTV operator version from ClusterServiceVersion.

    Args:
        client (DynamicClient): OpenShift client

    Returns:
        str: MTV version string (e.g., "2.10.0")

    Raises:
        ValueError: If no installed MTV operator CSV is found; among coexisting
            CSVs during an upgrade, only the active (non-superseded) one counts.
    """
    mtv_namespace = py_config["mtv_namespace"]

    all_mtv_csvs = [
        csv
        for csv in ClusterServiceVersion.get(client=client, namespace=mtv_namespace)
        if csv.name.startswith(MTV_OPERATOR_NAME)
    ]
    if not all_mtv_csvs:
        raise ValueError(f"Installed MTV operator ClusterServiceVersion not found in namespace '{mtv_namespace}'")

    # CSVs being superseded during an upgrade: phased out by OLM or replaced by a newer CSV.
    replaced_names = {replace for csv in all_mtv_csvs for replace in [_get_csv_replaces(csv)] if replace}
    active_csvs = [
        csv
        for csv in all_mtv_csvs
        if (csv.instance.status or {}).get("phase") not in _CSV_PHASE_SUPERSEDING
        and csv.instance.metadata.name not in replaced_names
    ]

    # Prefer Succeeded CSVs among the active ones; fall back to any active CSV
    # (its phase may be briefly Pending/Failed during operator rescheduling).
    succeeded_csvs = [csv for csv in active_csvs if (csv.instance.status or {}).get("phase") == _CSV_PHASE_SUCCEEDED]
    candidates = succeeded_csvs or active_csvs
    # Multiple candidates are transient; report the highest version among them.
    return max(candidates, key=lambda csv: Version(csv.instance.spec.version)).instance.spec.version


def has_mtv_minimum_version(min_version: str, client: DynamicClient) -> bool:
    """Check if MTV version meets minimum requirement.

    Args:
        min_version (str): Minimum required version (e.g., "2.10.0")
        client (DynamicClient): OpenShift client

    Returns:
        bool: True if MTV version >= min_version

    Raises:
        Exception: Re-raises any unexpected exceptions after logging.
            Expected exceptions (ValueError, InvalidVersion, AttributeError,
            KeyError, ConnectionError) are caught and return False.
    """
    try:
        current_version = get_mtv_version(client=client)
        return Version(current_version) >= Version(min_version)
    except (ValueError, InvalidVersion, AttributeError, KeyError, ConnectionError) as e:
        LOGGER.warning(f"Failed to check MTV version: {e}")
        return False
    except Exception:
        LOGGER.exception("Unexpected error checking MTV version")
        raise
