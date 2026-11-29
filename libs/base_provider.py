from __future__ import annotations

import abc
from logging import Logger
from typing import TYPE_CHECKING, Any, ClassVar

from ocp_resources.provider import Provider
from simple_logger.logger import get_logger

from utilities.naming import generate_name_with_uuid

if TYPE_CHECKING:
    from libs.forklift_inventory import ForkliftInventory

# Pytest marker identifying provider-specific test classes, keyed by source provider type.
_PROVIDER_TEST_MARKERS: dict[str, str] = {
    Provider.ProviderType.VSPHERE: "vsphere",
    Provider.ProviderType.RHV: "rhv",
    Provider.ProviderType.OPENSTACK: "openstack",
    Provider.ProviderType.OPENSHIFT: "openshift",
    Provider.ProviderType.HYPERV: "hyperv",
    Provider.ProviderType.OVA: "ova",
}


def supports_add_nic(provider_type: str) -> bool:
    """Report whether a source provider type can add a NIC through the migration plan.

    ``add_nic`` relies on vSphere-specific disk and network controller behaviour, so no other provider
    can honour it. The decision lives here, in the provider layer, so the execution site in
    ``prepared_plan`` only applies the resulting decision and a provider gaining support changes no
    general test scaffolding.

    Args:
        provider_type (str): The ``type`` of the source provider as configured in the providers JSON.

    Returns:
        bool: True when the provider type supports the plan's ``add_nic``.
    """
    return provider_type == Provider.ProviderType.VSPHERE


# Value of the vSphere provider's optional `endpoint_type` field (providers_schema.json enum
# ["vcenter", "esxi"]) that marks a direct ESXi host connection rather than vCenter Server.
VSPHERE_ESXI_ENDPOINT_TYPE = "esxi"


def is_direct_esxi_connection(provider_data: dict[str, Any]) -> bool:
    """Report whether a source provider config is a direct vSphere ESXi host connection.

    A direct ESXi connection (vs. vCenter Server) is marked by the vSphere provider's
    ``endpoint_type`` field. Centralizing this check in the provider layer keeps the
    endpoint-type literal out of general test scaffolding.

    Args:
        provider_data (dict[str, Any]): Source provider configuration from the providers JSON.

    Returns:
        bool: True when the provider is vSphere connected directly to an ESXi host.
    """
    return (
        provider_data.get("type") == Provider.ProviderType.VSPHERE
        and provider_data.get("endpoint_type") == VSPHERE_ESXI_ENDPOINT_TYPE
    )


def supports_ipv6_migration(provider_data: dict[str, Any]) -> bool:
    """Report whether a source provider config supports an IPv6-reachable migration endpoint.

    IPv6 migration is currently supported only for a direct vSphere ESXi host connection, not
    vCenter Server. The decision lives here, in the provider layer, so the collection hook and
    fixtures only apply the result: a provider (e.g. a future vCenter release) gaining IPv6
    support is a one-line change here with no edits to general test scaffolding.

    Args:
        provider_data (dict[str, Any]): Source provider configuration from the providers JSON.

    Returns:
        bool: True when the provider configuration supports the IPv6 migration scenario.
    """
    return is_direct_esxi_connection(provider_data)


class BaseProvider(abc.ABC):
    # Class-level post-migration check capabilities owned by concrete provider subclasses.
    PROVIDER_CHECK_PREFIX: ClassVar[str | None] = None
    EXCLUDED_POST_MIGRATION_CHECKS: ClassVar[frozenset[str]] = frozenset()
    SUPPORTS_SSL_CHECK: ClassVar[bool] = False
    SUPPORTS_STATIC_IP_CHECK: ClassVar[bool] = False
    renders_network_name_template: ClassVar[bool] = False
    _REGISTERED_PROVIDER_CHECK_PREFIXES: ClassVar[set[str]] = set()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Register any provider-scoped post-migration check prefix declared by a subclass."""
        super().__init_subclass__(**kwargs)
        if cls.PROVIDER_CHECK_PREFIX is not None:
            BaseProvider._REGISTERED_PROVIDER_CHECK_PREFIXES.add(cls.PROVIDER_CHECK_PREFIX)

    # Unified Representation of a VM of All Provider Types
    VIRTUAL_MACHINE_TEMPLATE: dict[str, Any] = {
        "id": "",
        "name": "",
        "provider_type": "",  # "ovirt" / "vsphere" / "openstack"
        "provider_vm_api": None,
        "network_interfaces": [],
        "disks": [],
        "cpu": {},
        "memory_in_mb": 0,
        "snapshots_data": [],
        "power_state": "",
        "firmware": {},
    }

    def __init__(
        self,
        fixture_store: dict[str, Any] | None = None,
        ocp_resource: Provider | None = None,
        username: str | None = None,
        password: str | None = None,
        host: str | None = None,
        debug: bool = False,
        log: Logger | None = None,
    ) -> None:
        self.ocp_resource = ocp_resource

        self.type = ""
        self.username = username
        self.password = password
        self.host = host
        self.debug = debug
        self.log = log or get_logger(name=__name__)
        self.api: Any = None
        self.fixture_store = fixture_store

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return

    @classmethod
    def is_post_migration_check_applicable(
        cls,
        check_name: str,
        provider_check_prefixes: tuple[str, ...] | None = None,
    ) -> bool:
        """Report whether a post-migration ``test_check_*`` method applies to this provider.

        Args:
            check_name (str): Unparametrized ``test_check_*`` method name.
            provider_check_prefixes (tuple[str, ...] | None): All provider-scoped
                ``test_check_<provider>_`` prefixes declared across registered providers;
                defaults to the prefixes auto-registered via ``__init_subclass__``.

        Returns:
            bool: ``True`` if the check applies to this provider, ``False`` to deselect it.
        """
        prefixes = (
            provider_check_prefixes
            if provider_check_prefixes is not None
            else tuple(BaseProvider._REGISTERED_PROVIDER_CHECK_PREFIXES)
        )
        if check_name in cls.EXCLUDED_POST_MIGRATION_CHECKS:
            return False
        if check_name == "test_check_provider_ssl":
            return cls.SUPPORTS_SSL_CHECK
        if check_name == "test_check_static_ip_preservation":
            return cls.SUPPORTS_STATIC_IP_CHECK
        if check_name == "test_check_network_name_template":
            return cls.renders_network_name_template
        if prefixes and check_name.startswith(prefixes):
            return cls.PROVIDER_CHECK_PREFIX is not None and check_name.startswith(cls.PROVIDER_CHECK_PREFIX)
        return True

    @abc.abstractmethod
    def connect(self) -> Any:
        pass

    @abc.abstractmethod
    def disconnect(self) -> Any:
        pass

    @property
    @abc.abstractmethod
    def test(self) -> bool:
        pass

    @abc.abstractmethod
    def vm_dict(self, **kwargs: Any) -> dict[str, Any]:
        """
        Create a dict for a single vm holding the Network Interface details, Disks and Storage, etc..
        """
        pass

    def _generate_clone_vm_name(self, session_uuid: str, base_name: str) -> str:
        """
        Generate a unique clone VM name with UUID and truncate if needed.

        Args:
            session_uuid: The session UUID to prefix the name
            base_name: The base name for the cloned VM

        Returns:
            A unique VM name, truncated to 63 chars if needed (keeping last 63 chars to
            preserve UUID) and DNS-1123 compliant (no leading/trailing hyphen)
        """
        clone_vm_name = generate_name_with_uuid(f"{session_uuid}-{base_name}")
        if len(clone_vm_name) > 63:
            self.log.warning(f"VM name '{clone_vm_name}' is too long ({len(clone_vm_name)} > 63). Truncating.")
            # Keep the last 63 chars (preserves the UUID suffix), then strip invalid edge
            # characters: a left-side cut can land right after a hyphen, leaving a leading '-'
            # which Kubernetes names must not have (forklift would silently drop it on the
            # destination VM, breaking name-based lookups).
            clone_vm_name = clone_vm_name[-63:].strip("-")
        return clone_vm_name

    @abc.abstractmethod
    def clone_vm(self, source_vm_name: str, clone_vm_name: str, session_uuid: str, **kwargs: Any) -> Any:
        pass

    @abc.abstractmethod
    def delete_vm(self, vm_name: str) -> Any:
        pass

    @abc.abstractmethod
    def get_vm_or_template_networks(
        self,
        names: list[str],
        inventory: ForkliftInventory,
    ) -> list[dict[str, str]]:
        """Get network mappings for VMs or templates (before cloning).

        This method handles provider-specific differences:
        - RHV: Queries template networks directly (templates don't exist in inventory yet)
        - VMware/OpenStack/OVA/OpenShift: Queries VM networks from Forklift inventory

        Args:
            names: List of VM or template names to query
            inventory: Forklift inventory instance (required for all providers)

        Returns:
            List of network mappings in format [{"name": "network1"}, ...]
        """
        pass

    def supports_skip_clone(self) -> bool:
        """Whether this provider supports skipping the cloning phase for plan-readiness tests.

        Returns:
            bool: True if VMs can be used directly without cloning, False otherwise.
        """
        return True
