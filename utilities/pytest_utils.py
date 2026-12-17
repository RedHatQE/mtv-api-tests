from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import requests
from _pytest._code.code import (
    ExceptionChainRepr,
    ExceptionRepr,
    ReprEntry,
    ReprEntryNative,
    ReprFileLocation,
    ReprFuncArgs,
    ReprLocals,
    ReprTraceback,
)
from dotenv import load_dotenv
from keystoneauth1.exceptions.connection import ConnectionError as KeystoneConnectionError
from ocp_resources.conversion import Conversion
from ocp_resources.copy_appliance_template import CopyApplianceTemplate
from ocp_resources.exceptions import ResourceTeardownError
from ocp_resources.host import Host
from ocp_resources.migration import Migration
from ocp_resources.namespace import Namespace
from ocp_resources.network_attachment_definition import NetworkAttachmentDefinition
from ocp_resources.network_map import NetworkMap
from ocp_resources.plan import Plan
from ocp_resources.pod import Pod
from ocp_resources.provider import Provider
from ocp_resources.secret import Secret
from ocp_resources.storage_map import StorageMap
from ocp_resources.user_defined_network import UserDefinedNetwork
from ocp_resources.virtual_machine import VirtualMachine
from openstack import exceptions as os_exc
from pytest_testconfig import config as py_config
from simple_logger.logger import get_logger
from timeout_sampler import TimeoutExpiredError

from exceptions.exceptions import MissingProvidersFileError, SessionTeardownError, VmNotFoundError
from libs.providers.hyperv import HyperVProvider
from libs.providers.openstack import OpenStackProvider
from libs.providers.rhv import OvirtProvider
from libs.providers.vmware import VMWareProvider
from utilities.logger import redact_credentials
from utilities.migration_utils import append_leftovers, archive_plan, cancel_migration, check_dv_pvc_pv_deleted
from utilities.utils import (
    delete_all_vms,
    get_cluster_client,
    load_source_providers,
    resolve_cluster_credential,
)

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

LOGGER = get_logger(__name__)

_SECRET_KEY_PATTERN = re.compile(r"password|passphrase|secret|token|api[-_]?key", re.IGNORECASE)
_SECRET_ENV_VARS: tuple[str, ...] = (
    "CLUSTER_PASSWORD",
    "OPENSHIFT_PYTHON_WRAPPER_TOKEN",
    "COPYOFFLOAD_ESXI_PASSWORD",
    "AAP_TOKEN",
)
_SECRET_PY_CONFIG_KEYS: tuple[str, ...] = ("cluster_password", "aap_token")
# Structural JUnit attributes holding numeric counts, durations, and timestamps consumed by
# CI/reporting tools; short numeric secrets (e.g. "0", "1") must never corrupt them.
_JUNIT_STRUCTURAL_ATTRS: frozenset[str] = frozenset({
    "errors",
    "failures",
    "skipped",
    "tests",
    "time",
    "timestamp",
})


def is_dry_run(config: pytest.Config) -> bool:
    """Check if pytest was invoked in dry-run mode (collectonly or setupplan).

    Args:
        config (pytest.Config): The pytest config object.

    Returns:
        bool: True if pytest is in collectonly or setupplan mode.
    """
    return config.option.setupplan or config.option.collectonly


def prepare_base_path(base_path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        # When running pytest in parallel (-n) we may get here error even when path exists
        if base_path.exists():
            shutil.rmtree(base_path)

    base_path.mkdir(parents=True, exist_ok=True)


def setup_ai_analysis(session: pytest.Session) -> None:
    """Configure AI analysis for test failure reporting.

    Loads environment variables and validates prerequisites. Disables AI analysis
    if ROOTCOZ_SERVER_URL is missing or if pytest was invoked with --collectonly
    or --setupplan. Provider/model defaults live in `.rootcoz/settings.json` and
    are applied by rootcoz, not by pytest.

    Args:
        session (pytest.Session): The pytest session object.
    """
    if is_dry_run(session.config):
        session.config.option.analyze_with_ai = False
        return

    load_dotenv()

    LOGGER.info("Setting up AI-powered test failure analysis")

    if not os.environ.get("ROOTCOZ_SERVER_URL"):
        LOGGER.warning("ROOTCOZ_SERVER_URL is not set. Analyze with AI features will be disabled.")
        session.config.option.analyze_with_ai = False


def resolve_item_plan_config(item: pytest.Item) -> dict[str, Any] | None:
    """Resolve the plan config of a collected test item.

    Args:
        item (pytest.Item): Collected pytest item whose plan config should be resolved.

    Returns:
        dict[str, Any] | None: The test's plan config mapping, or None when the item carries none.
        The mapping values are ``Any`` because a plan config is free-form user data from
        ``tests_params``, not a fixed schema.

    Raises:
        KeyError: If the item is not parametrized and ``tests_params`` has no entry for its name. Every
            test in this suite is parametrized, so a missing entry is a configuration error that must
            fail here rather than silently run the test without its plan.
    """
    # `Any` is deliberate at this collection boundary: the plan config is user-supplied `tests_params`
    # data whose keys differ per test and per provider, it is handed straight to the plan-building
    # fixtures unchanged, and it is validated where it is consumed. A narrower type here would have to
    # either name keys this function does not read or assert a schema only the fixtures know.
    test_config: dict[str, Any] | None = None
    if hasattr(item, "callspec"):
        # Class-based tests use class_plan_config
        test_config = item.callspec.params.get("class_plan_config")
        if test_config is None:
            # Function-based tests use plan
            test_config = item.callspec.params.get("plan")

    if test_config is None:
        # Direct access on purpose: tests_params is our own config, so a missing entry has to fail fast.
        # `originalname` exists only on function items, which is what a non-parametrized item always is.
        test_config = py_config["tests_params"][cast("pytest.Function", item).originalname]

    return test_config


def collect_created_resources(session_store: dict[str, Any], data_collector_path: Path) -> None:
    """
    collect created resources and store them in resource.json file under data collector path
    """
    resources = session_store["teardown"]

    if resources:
        try:
            LOGGER.info(f"Write created resources data to {data_collector_path}/resources.json")
            with open(data_collector_path / "resources.json", "w") as fd:
                json.dump(session_store["teardown"], fd)

        except Exception as ex:
            LOGGER.error(f"Failed to store resources.json due to: {ex}")


def session_teardown(session_store: dict[str, Any]) -> None:
    LOGGER.info("Running teardown to delete all created resources")

    ocp_client = get_cluster_client()

    # When running in parallel (-n auto) `session_store` can be empty.
    if session_teardown_resources := session_store.get("teardown"):
        for migration_name in session_teardown_resources.get(Migration.kind, []):
            migration = Migration(name=migration_name["name"], namespace=migration_name["namespace"], client=ocp_client)
            cancel_migration(migration=migration)

        for plan_name in session_teardown_resources.get(Plan.kind, []):
            plan = Plan(name=plan_name["name"], namespace=plan_name["namespace"], client=ocp_client)
            archive_plan(plan=plan)

        leftovers = teardown_resources(
            session_store=session_store,
            ocp_client=ocp_client,
            target_namespace=session_store.get("target_namespace"),
        )
        if leftovers:
            raise SessionTeardownError(f"Failed to clean up the following resources: {leftovers}")


def teardown_resources(
    session_store: dict[str, Any],
    ocp_client: DynamicClient,
    target_namespace: str | None = None,
) -> dict[str, list[dict[str, str]]]:
    """
    Delete all the resources that was created by the tests.
    Check that resources that was created by the migration is deleted
    Report if we have any leftovers in the cluster and return False if any, else return True
    """
    leftovers: dict[str, list[dict[str, str]]] = {}
    session_teardown_resources: dict[str, list[dict[str, str]]] = session_store["teardown"]
    session_uuid = session_store["session_uuid"]

    # Resources that was created by the tests
    migrations = session_teardown_resources.get(Migration.kind, [])
    plans = session_teardown_resources.get(Plan.kind, [])
    providers = session_teardown_resources.get(Provider.kind, [])
    hosts = session_teardown_resources.get(Host.kind, [])
    secrets = session_teardown_resources.get(Secret.kind, [])
    network_attachment_definitions = session_teardown_resources.get(NetworkAttachmentDefinition.kind, [])
    user_defined_networks = session_teardown_resources.get(UserDefinedNetwork.kind, [])
    networkmaps = session_teardown_resources.get(NetworkMap.kind, [])
    namespaces = session_teardown_resources.get(Namespace.kind, [])
    storagemaps = session_teardown_resources.get(StorageMap.kind, [])
    conversions = session_teardown_resources.get(Conversion.kind, [])
    vmware_cloned_vms = session_teardown_resources.get(Provider.ProviderType.VSPHERE, [])
    openstack_cloned_vms = session_teardown_resources.get(Provider.ProviderType.OPENSTACK, [])
    rhv_cloned_vms = session_teardown_resources.get(Provider.ProviderType.RHV, [])
    hyperv_cloned_vms = session_teardown_resources.get(Provider.ProviderType.HYPERV, [])
    openstack_volume_snapshots = session_teardown_resources.get("VolumeSnapshot", [])
    openstack_volumes = session_teardown_resources.get("OpenstackVolume", [])
    copy_appliance_templates = session_teardown_resources.get(CopyApplianceTemplate.kind, [])

    # Resources that was created by running migration
    pods = session_teardown_resources.get(Pod.kind, [])
    virtual_machines = session_teardown_resources.get(VirtualMachine.kind, [])

    # Clean all resources that was created by the tests
    for migration in migrations:
        try:
            migration_obj = Migration(name=migration["name"], namespace=migration["namespace"], client=ocp_client)
            if not migration_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=migration_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup migration {migration['name']}: {exc}")
            leftovers.setdefault(Migration.kind, []).append(migration)

    for plan in plans:
        try:
            plan_obj = Plan(name=plan["name"], namespace=plan["namespace"], client=ocp_client)
            if not plan_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=plan_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup plan {plan['name']}: {exc}")
            leftovers.setdefault(Plan.kind, []).append(plan)

    for copy_appliance_template in copy_appliance_templates:
        try:
            template_obj = CopyApplianceTemplate(
                name=copy_appliance_template["name"],
                namespace=copy_appliance_template["namespace"],
                client=ocp_client,
            )
            if not template_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=template_obj)
        except (TimeoutExpiredError, ResourceTeardownError) as exc:
            LOGGER.error(f"Failed to cleanup copy appliance template {copy_appliance_template['name']}: {exc}")
            leftovers.setdefault(CopyApplianceTemplate.kind, []).append(copy_appliance_template)

    for provider in providers:
        try:
            provider_obj = Provider(name=provider["name"], namespace=provider["namespace"], client=ocp_client)
            if not provider_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=provider_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup provider {provider['name']}: {exc}")
            leftovers.setdefault(Provider.kind, []).append(provider)

    for host in hosts:
        try:
            host_obj = Host(name=host["name"], namespace=host["namespace"], client=ocp_client)
            if not host_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=host_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup host {host['name']}: {exc}")
            leftovers.setdefault(Host.kind, []).append(host)

    for secret in secrets:
        try:
            secret_obj = Secret(name=secret["name"], namespace=secret["namespace"], client=ocp_client)
            if not secret_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=secret_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup secret {secret['name']}: {exc}")
            leftovers.setdefault(Secret.kind, []).append(secret)

    for network_attachment_definition in network_attachment_definitions:
        try:
            network_attachment_definition_obj = NetworkAttachmentDefinition(
                name=network_attachment_definition["name"],
                namespace=network_attachment_definition["namespace"],
                client=ocp_client,
            )
            if not network_attachment_definition_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=network_attachment_definition_obj)
        except Exception as exc:
            LOGGER.error(
                f"Failed to cleanup NetworkAttachmentDefinition {network_attachment_definition['name']}: {exc}"
            )
            leftovers.setdefault(NetworkAttachmentDefinition.kind, []).append(network_attachment_definition)

    for storagemap in storagemaps:
        try:
            storagemap_obj = StorageMap(name=storagemap["name"], namespace=storagemap["namespace"], client=ocp_client)
            if not storagemap_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=storagemap_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup StorageMap {storagemap['name']}: {exc}")
            leftovers.setdefault(StorageMap.kind, []).append(storagemap)

    for networkmap in networkmaps:
        try:
            networkmap_obj = NetworkMap(name=networkmap["name"], namespace=networkmap["namespace"], client=ocp_client)
            if not networkmap_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=networkmap_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup NetworkMap {networkmap['name']}: {exc}")
            leftovers.setdefault(NetworkMap.kind, []).append(networkmap)

    for conversion in conversions:
        try:
            conversion_obj = Conversion(name=conversion["name"], namespace=conversion["namespace"], client=ocp_client)
            if not conversion_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=conversion_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup Conversion {conversion['name']}: {exc}")
            leftovers.setdefault(Conversion.kind, []).append(conversion)

    # Check that resources that was created by running migration are deleted
    for virtual_machine in virtual_machines:
        try:
            virtual_machine_obj = VirtualMachine(
                name=virtual_machine["name"], namespace=virtual_machine["namespace"], client=ocp_client
            )
            if virtual_machine_obj.exists:
                if not virtual_machine_obj.clean_up(wait=True):
                    leftovers = append_leftovers(leftovers=leftovers, resource=virtual_machine_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup VirtualMachine {virtual_machine['name']}: {exc}")
            leftovers.setdefault(VirtualMachine.kind, []).append(virtual_machine)

    for pod in pods:
        try:
            pod_obj = Pod(name=pod["name"], namespace=pod["namespace"], client=ocp_client)
            if pod_obj.exists:
                if not pod_obj.clean_up(wait=True):
                    leftovers = append_leftovers(leftovers=leftovers, resource=pod_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup Pod {pod['name']}: {exc}")
            leftovers.setdefault(Pod.kind, []).append(pod)

    if target_namespace:
        try:
            delete_all_vms(ocp_admin_client=ocp_client, namespace=target_namespace)
        except Exception as exc:
            LOGGER.error(f"Failed to delete all VMs in namespace {target_namespace}: {exc}")

        # Make sure all pods related to the test session are deleted (in parallel)
        try:
            pods_to_wait = [
                _pod for _pod in Pod.get(client=ocp_client, namespace=target_namespace) if session_uuid in _pod.name
            ]

            if pods_to_wait:
                LOGGER.info(f"Waiting for {len(pods_to_wait)} pods to be deleted in parallel...")

                def wait_for_pod_deletion(pod):
                    """Helper function to wait for a single pod deletion."""
                    try:
                        if not pod.wait_deleted():
                            return {"success": False, "pod": pod, "error": None}
                        return {"success": True, "pod": pod, "error": None}
                    except Exception as exc:
                        LOGGER.error(f"Failed to wait for pod {pod.name} deletion: {exc}")
                        return {"success": False, "pod": pod, "error": exc}

                # Wait for all pods in parallel
                with ThreadPoolExecutor(max_workers=min(len(pods_to_wait), 10)) as executor:
                    future_to_pod = {executor.submit(wait_for_pod_deletion, pod): pod for pod in pods_to_wait}

                    for future in as_completed(future_to_pod):
                        result = future.result()
                        if not result["success"]:
                            leftovers = append_leftovers(leftovers=leftovers, resource=result["pod"])
        except Exception as exc:
            LOGGER.error(f"Failed to get pods in namespace {target_namespace}: {exc}")

        try:
            leftovers = check_dv_pvc_pv_deleted(
                leftovers=leftovers, ocp_client=ocp_client, target_namespace=target_namespace, partial_name=session_uuid
            )
        except Exception as exc:
            LOGGER.error(f"Failed to check DV/PVC/PV deletion: {exc}")

    if leftovers:
        LOGGER.error(
            f"There are some leftovers after tests are done, delete tests namespaces may fail. Leftovers: {leftovers}"
        )

    # Deleted before namespaces: clean_up() tolerates an already-gone resource (e.g. via
    # namespace cascade) by returning True, so cleaning this up first avoids relying on that.
    for user_defined_network in user_defined_networks:
        try:
            udn_obj = UserDefinedNetwork(
                name=user_defined_network["name"], namespace=user_defined_network["namespace"], client=ocp_client
            )
            if not udn_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=udn_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup UserDefinedNetwork {user_defined_network['name']}: {exc}")
            leftovers.setdefault(UserDefinedNetwork.kind, []).append(user_defined_network)

    for namespace in namespaces:
        try:
            namespace_obj = Namespace(name=namespace["name"], client=ocp_client)
            if not namespace_obj.clean_up(wait=True):
                leftovers = append_leftovers(leftovers=leftovers, resource=namespace_obj)
        except Exception as exc:
            LOGGER.error(f"Failed to cleanup namespace {namespace['name']}: {exc}")
            leftovers.setdefault(Namespace.kind, []).append(namespace)

    if vmware_cloned_vms:
        try:
            # Use clone provider (vCenter) for cleanup when configured, to avoid
            # stale vCenter inventory records when source provider is ESXi
            cleanup_provider_data = session_store.get("clone_provider_data")
            if cleanup_provider_data is None:
                cleanup_provider_data = session_store["source_provider_data"]
                LOGGER.info(f"Using source provider '{cleanup_provider_data['fqdn']}' for VMware clone cleanup")
            else:
                LOGGER.info(
                    f"Using clone provider (vCenter) '{cleanup_provider_data['fqdn']}' for VMware clone cleanup"
                )

            with VMWareProvider(
                host=cleanup_provider_data["fqdn"],
                username=cleanup_provider_data["username"],
                password=cleanup_provider_data["password"],
            ) as vmware_provider:
                # Before deleting the clones: the reattachment finds the consumer clone by name.
                unrecovered_vmdks = vmware_provider.reattach_orphaned_vmdks(session_store=session_store)
                if unrecovered_vmdks:
                    # The clones are deleted below, so these VMDKs can no longer be reattached:
                    # report them as leftovers instead of claiming a clean teardown.
                    leftovers.setdefault("orphaned_vmdks_to_reattach", []).extend(unrecovered_vmdks)
                for _vm in vmware_cloned_vms:
                    _cloned_vm_name = _vm["name"]
                    try:
                        vmware_provider.delete_vm(vm_name=_cloned_vm_name)
                    except VmNotFoundError:
                        # Already deleted, e.g. by an earlier interrupted teardown pass: an absent
                        # clone is not a leftover.
                        LOGGER.info(f"Cloned vm {_cloned_vm_name} is already deleted")
                    except Exception as exc:
                        LOGGER.error(f"Failed to delete cloned vm {_cloned_vm_name}: {exc}")
                        leftovers.setdefault(vmware_provider.type, []).append({
                            "cloned_vm_name": _cloned_vm_name,
                        })

        except Exception as exc:
            LOGGER.error(f"Failed to connect to VMware provider for cleanup: {exc}")
            leftovers.setdefault(Provider.ProviderType.VSPHERE, []).extend(vmware_cloned_vms)

    if openstack_cloned_vms or openstack_volumes:
        try:
            source_provider_data = session_store["source_provider_data"]

            with OpenStackProvider(
                host=source_provider_data["fqdn"],
                username=source_provider_data["username"],
                password=source_provider_data["password"],
                auth_url=source_provider_data["api_url"],
                project_name=source_provider_data["project_name"],
                user_domain_name=source_provider_data["user_domain_name"],
                region_name=source_provider_data["region_name"],
                user_domain_id=source_provider_data["user_domain_id"],
                project_domain_id=source_provider_data["project_domain_id"],
                ca_file=session_store.get("source_provider_cacert"),
                insecure=session_store.get("source_provider_insecure", False),
            ) as openstack_provider:
                for _vm in openstack_cloned_vms:
                    _cloned_vm_name = _vm["name"]
                    try:
                        openstack_provider.delete_vm(vm_name=_cloned_vm_name)
                    except Exception as exc:
                        LOGGER.error(f"Failed to delete cloned vm {_cloned_vm_name}: {exc}")
                        leftovers.setdefault(openstack_provider.type, []).append({
                            "cloned_vm_name": _cloned_vm_name,
                        })
                # Volumes must be deleted after the servers (they are attached) and before the
                # snapshots (cinder keeps a snapshot whose dependent clone volumes still exist)
                for vol in openstack_volumes:
                    vol_id = vol["id"]
                    try:
                        vol_obj = openstack_provider.api.block_storage.get_volume(vol_id)
                    except os_exc.NotFoundException:
                        continue  # nova already deleted the volume via delete_on_termination
                    except (os_exc.SDKException, KeystoneConnectionError) as exc:
                        LOGGER.error(f"Failed to fetch clone volume {vol_id}: {exc}")
                        leftovers.setdefault("OpenstackVolume", []).append(vol)
                        continue
                    try:
                        LOGGER.info(f"Deleting clone volume (ID: {vol_id})...")
                        openstack_provider.api.block_storage.delete_volume(vol_obj, ignore_missing=True)
                        openstack_provider.api.block_storage.wait_for_delete(vol_obj, wait=120, interval=2)
                    except (os_exc.SDKException, KeystoneConnectionError) as exc:
                        LOGGER.error(f"Failed to delete clone volume {vol_id}: {exc}")
                        leftovers.setdefault("OpenstackVolume", []).append(vol)
        except Exception as exc:
            LOGGER.error(f"Failed to connect to OpenStack provider for cleanup: {exc}")
            leftovers.setdefault(Provider.ProviderType.OPENSTACK, openstack_cloned_vms)
            leftovers.setdefault("OpenstackVolume", openstack_volumes)

    if rhv_cloned_vms:
        try:
            source_provider_data = session_store["source_provider_data"]

            with OvirtProvider(
                host=source_provider_data["api_url"],
                username=source_provider_data["username"],
                password=source_provider_data["password"],
                insecure=source_provider_data.get("insecure", True),
            ) as rhv_provider:
                for _vm in rhv_cloned_vms:
                    _cloned_vm_name = _vm["name"]
                    try:
                        rhv_provider.delete_vm(vm_name=_cloned_vm_name)
                    except Exception as exc:
                        LOGGER.error(f"Failed to delete cloned vm {_cloned_vm_name}: {exc}")
                        leftovers.setdefault(rhv_provider.type, []).append({
                            "cloned_vm_name": _cloned_vm_name,
                        })
        except Exception as exc:
            LOGGER.error(f"Failed to connect to RHV provider for cleanup: {exc}")
            leftovers.setdefault(Provider.ProviderType.RHV, rhv_cloned_vms)

    if hyperv_cloned_vms:
        try:
            source_provider_data = session_store["source_provider_data"]

            with HyperVProvider(
                host=source_provider_data["fqdn"],
                username=source_provider_data["username"],
                password=source_provider_data["password"],
            ) as hyperv_provider:
                for _vm in hyperv_cloned_vms:
                    _cloned_vm_name = _vm["name"]
                    try:
                        hyperv_provider.delete_vm(vm_name=_cloned_vm_name)
                    except Exception as exc:
                        LOGGER.error(f"Failed to delete cloned vm {_cloned_vm_name}: {exc}")
                        leftovers.setdefault(hyperv_provider.type, []).append({
                            "cloned_vm_name": _cloned_vm_name,
                        })
        except Exception as exc:
            LOGGER.error(f"Failed to connect to Hyper-V provider for cleanup: {exc}")
            leftovers.setdefault(Provider.ProviderType.HYPERV, []).extend(hyperv_cloned_vms)

    if openstack_volume_snapshots:
        try:
            source_provider_data = session_store["source_provider_data"]

            with OpenStackProvider(
                host=source_provider_data["fqdn"],
                username=source_provider_data["username"],
                password=source_provider_data["password"],
                auth_url=source_provider_data["api_url"],
                project_name=source_provider_data["project_name"],
                user_domain_name=source_provider_data["user_domain_name"],
                region_name=source_provider_data["region_name"],
                user_domain_id=source_provider_data["user_domain_id"],
                project_domain_id=source_provider_data["project_domain_id"],
                ca_file=session_store.get("source_provider_cacert"),
                insecure=session_store.get("source_provider_insecure", False),
            ) as openstack_provider:
                for snapshot in openstack_volume_snapshots:
                    snapshot_id = snapshot["id"]
                    snapshot_name = snapshot["name"]
                    try:
                        snapshot_obj = openstack_provider.api.block_storage.get_snapshot(snapshot_id)
                    except os_exc.NotFoundException:
                        continue
                    except (os_exc.SDKException, KeystoneConnectionError) as exc:
                        LOGGER.error(f"Failed to fetch volume snapshot {snapshot_name}: {exc}")
                        leftovers.setdefault("VolumeSnapshot", []).append(snapshot)
                        continue
                    try:
                        LOGGER.info(f"Deleting volume snapshot '{snapshot_name}' (ID: {snapshot_id})...")
                        openstack_provider.api.block_storage.delete_snapshot(snapshot_obj, ignore_missing=True)
                        # cinder silently keeps a snapshot with dependent volumes: wait to detect it
                        openstack_provider.api.block_storage.wait_for_delete(snapshot_obj, wait=120, interval=2)
                    except (os_exc.SDKException, KeystoneConnectionError) as exc:
                        LOGGER.error(f"Failed to delete volume snapshot {snapshot_name}: {exc}")
                        leftovers.setdefault("VolumeSnapshot", []).append(snapshot)
        except Exception as exc:
            LOGGER.error(f"Failed to connect to OpenStack provider for volume snapshot cleanup: {exc}")
            leftovers.setdefault("VolumeSnapshot", openstack_volume_snapshots)

    return leftovers


def _resolve_junit_xml_path(session: pytest.Session) -> Path | None:
    """Resolve the JUnit XML path using pytest's LogXML expansion rules.

    Args:
        session (pytest.Session): The pytest session containing config options.

    Returns:
        Path | None: Normalized absolute JUnit XML path, or None when --junitxml is unset.
    """
    xml_path_raw = getattr(session.config.option, "xmlpath", None)
    if not xml_path_raw:
        return None
    expanded = os.path.expanduser(os.path.expandvars(str(xml_path_raw)))
    return Path(os.path.normpath(os.path.abspath(expanded)))


def enrich_junit_xml(session: pytest.Session) -> None:
    """Read JUnit XML, send to server for analysis, write enriched XML back.

    Reads the JUnit XML that pytest generated, POSTs the raw content to the
    rootcoz server's /analyze-failures endpoint, and writes the enriched XML
    (with analysis results) back to the same file.

    Args:
        session: The pytest session containing config options.
    """
    xml_path = _resolve_junit_xml_path(session=session)
    if xml_path is None:
        LOGGER.warning("xunit file not found; pass --junitxml. Skipping AI analysis enrichment")
        return

    if not xml_path.exists():
        LOGGER.warning(f"xunit file not found under {xml_path}. Skipping AI analysis enrichment")
        return

    server_url = os.environ["ROOTCOZ_SERVER_URL"]
    raw_xml = xml_path.read_text()

    try:
        timeout_value = int(os.environ.get("ROOTCOZ_TIMEOUT", "600"))
    except ValueError:
        LOGGER.warning("Invalid ROOTCOZ_TIMEOUT value, using default 600 seconds")
        timeout_value = 600

    # Optional overrides; when omitted, rootcoz uses .rootcoz/settings.json
    payload: dict[str, str] = {"raw_xml": raw_xml}
    if ai_provider := os.environ.get("ROOTCOZ_AI_PROVIDER"):
        payload["ai_provider"] = ai_provider
    if ai_model := os.environ.get("ROOTCOZ_AI_MODEL"):
        payload["ai_model"] = ai_model

    try:
        response = requests.post(
            f"{server_url.rstrip('/')}/analyze-failures",
            json=payload,
            timeout=timeout_value,
        )
        response.raise_for_status()
        result = response.json()
    except Exception as ex:
        LOGGER.exception(f"Failed to enrich JUnit XML, original preserved. {ex}")
        return

    if enriched_xml := result.get("enriched_xml"):
        xml_path.write_text(enriched_xml)
        LOGGER.info("JUnit XML enriched with AI analysis: %s", xml_path)
    else:
        LOGGER.info("No enriched XML returned (no failures or analysis failed)")


def _extract_mapping_secrets(data: Any) -> list[str]:
    """Recursively extract non-empty string values under credential-like keys.

    Args:
        data (Any): Nested dict/list configuration structure to inspect. ``Any`` is used because
            provider and test-config mappings hold heterogeneous user-supplied values.

    Returns:
        list[str]: Extracted non-empty secret strings.
    """
    secrets: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, str):
                if isinstance(key, str) and _SECRET_KEY_PATTERN.search(key) and value.strip():
                    secrets.append(value)
            elif isinstance(value, (dict, list)):
                secrets.extend(_extract_mapping_secrets(data=value))
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, (dict, list)):
                secrets.extend(_extract_mapping_secrets(data=item))
    return secrets


def _collect_provider_secrets(
    config: pytest.Config,
    source_provider_data: dict[str, Any] | None,
    source_providers: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Extract secrets from explicit provider data or the configured providers JSON entry.

    Args:
        config (pytest.Config): Active pytest configuration.
        source_provider_data (dict[str, Any] | None): Resolved provider dict when already loaded.
        source_providers (dict[str, dict[str, Any]] | None): Full providers mapping for resolving
            a ``clone_provider`` entry when ``source_provider_data`` is passed directly.

    Returns:
        list[str]: Extracted provider secret strings.
    """
    if source_provider_data is not None:
        provider_entry = source_provider_data
        providers: dict[str, dict[str, Any]] | None = source_providers
    else:
        if is_dry_run(config):
            return []

        try:
            providers = load_source_providers(providers_json_path=config.getoption("providers_json", default=None))
        except (MissingProvidersFileError, FileNotFoundError, OSError, json.JSONDecodeError, ValueError):
            return []

        if "source_provider" not in py_config:
            return []
        provider_name = py_config["source_provider"]
        raw_entry = providers.get(provider_name) if isinstance(provider_name, str) else None
        if not isinstance(raw_entry, dict):
            return []
        provider_entry = raw_entry

    secrets = _extract_mapping_secrets(provider_entry)
    if (
        isinstance(providers, dict)
        and isinstance(clone_provider_name := provider_entry.get("clone_provider"), str)
        and isinstance(clone_entry := providers.get(clone_provider_name), dict)
    ):
        secrets.extend(_extract_mapping_secrets(clone_entry))
    return secrets


def collect_configured_secrets(
    config: pytest.Config,
    source_provider_data: dict[str, Any] | None = None,
    source_providers: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Collect configured secrets from environment variables, py_config, and provider config.

    Args:
        config (pytest.Config): Active pytest configuration.
        source_provider_data (dict[str, Any] | None): Resolved source provider mapping when
            already selected (for example, in pool mode).
        source_providers (dict[str, dict[str, Any]] | None): Full providers mapping used to
            resolve ``clone_provider`` secrets alongside ``source_provider_data``.

    Returns:
        list[str]: Secret strings to register for log and report redaction.
    """
    secrets: list[str] = []

    if (cluster_password := resolve_cluster_credential("cluster_password")) and cluster_password.strip():
        secrets.append(cluster_password)

    for env_var in _SECRET_ENV_VARS:
        if (env_value := os.environ.get(env_var)) and env_value.strip():
            secrets.append(env_value)

    if raw_extra := os.environ.get("COPYOFFLOAD_STORAGE_SECRET_EXTRA"):
        try:
            parsed_extra = json.loads(raw_extra)
        except (json.JSONDecodeError, TypeError):
            parsed_extra = None
        if isinstance(parsed_extra, dict):
            secrets.extend(_extract_mapping_secrets(parsed_extra))

    for config_key in _SECRET_PY_CONFIG_KEYS:
        if config_key in py_config:
            config_value = py_config[config_key]
            if isinstance(config_value, str) and config_value.strip():
                secrets.append(config_value)

    if "tests_params" in py_config and isinstance(tests_params := py_config["tests_params"], dict):
        for test_param in tests_params.values():
            if not isinstance(test_param, dict):
                continue
            vms = test_param.get("virtual_machines")
            if not isinstance(vms, list):
                continue
            for vm in vms:
                if (
                    isinstance(vm, dict)
                    and isinstance(passphrase := vm.get("luks_passphrase"), str)
                    and passphrase.strip()
                ):
                    secrets.append(passphrase)

    secrets.extend(
        _collect_provider_secrets(
            config=config,
            source_provider_data=source_provider_data,
            source_providers=source_providers,
        )
    )
    return secrets


def _sanitize_repr_traceback(traceback_repr: ReprTraceback) -> None:
    """Redact credentials in place across a pytest ``ReprTraceback``.

    Args:
        traceback_repr (ReprTraceback): Pytest traceback representation to sanitize.
    """
    if isinstance(traceback_repr.extraline, str):
        traceback_repr.extraline = redact_credentials(traceback_repr.extraline)

    for entry in traceback_repr.reprentries:
        if isinstance(entry, ReprEntry):
            entry.lines = [redact_credentials(line) for line in entry.lines]
            if isinstance(entry.reprfuncargs, ReprFuncArgs):
                entry.reprfuncargs.args = [
                    (
                        arg_name,
                        "*****" if _SECRET_KEY_PATTERN.search(arg_name) else redact_credentials(str(arg_value)),
                    )
                    for arg_name, arg_value in entry.reprfuncargs.args
                ]
            if isinstance(entry.reprlocals, ReprLocals):
                entry.reprlocals.lines = [redact_credentials(line) for line in entry.reprlocals.lines]
            if isinstance(entry.reprfileloc, ReprFileLocation):
                entry.reprfileloc.message = redact_credentials(entry.reprfileloc.message)
        elif isinstance(entry, ReprEntryNative):
            entry.lines = [redact_credentials(line) for line in entry.lines]


def _sanitize_exception_repr(exc_repr: ExceptionRepr) -> None:
    """Redact credentials in place across a pytest ``ExceptionRepr`` or ``ExceptionChainRepr``.

    Args:
        exc_repr (ExceptionRepr): Pytest exception representation to sanitize.
    """
    if isinstance(exc_repr, ExceptionChainRepr):
        sanitized_chain: list[tuple[ReprTraceback, ReprFileLocation | None, str | None]] = []
        for reprtraceback, reprcrash, descr in exc_repr.chain:
            _sanitize_repr_traceback(reprtraceback)
            if isinstance(reprcrash, ReprFileLocation):
                reprcrash.message = redact_credentials(reprcrash.message)
            sanitized_chain.append((
                reprtraceback,
                reprcrash,
                redact_credentials(descr) if isinstance(descr, str) else descr,
            ))
        exc_repr.chain = sanitized_chain

    _sanitize_repr_traceback(exc_repr.reprtraceback)
    if isinstance(exc_repr.reprcrash, ReprFileLocation):
        exc_repr.reprcrash.message = redact_credentials(exc_repr.reprcrash.message)
    exc_repr.sections = [
        (redact_credentials(title), redact_credentials(content), sep) for title, content, sep in exc_repr.sections
    ]


def sanitize_test_report(report: pytest.TestReport | pytest.CollectReport) -> None:
    """Redact credentials in place from a pytest test or collection report.

    Args:
        report (pytest.TestReport | pytest.CollectReport): Pytest report object to sanitize.
    """
    report.sections = [(title, redact_credentials(content)) for title, content in report.sections]

    if isinstance(report, pytest.TestReport):
        wasxfail = getattr(report, "wasxfail", None)
        if isinstance(wasxfail, str):
            report.wasxfail = redact_credentials(wasxfail)

    longrepr = report.longrepr
    if isinstance(longrepr, str):
        report.longrepr = redact_credentials(longrepr)
    elif isinstance(longrepr, tuple) and len(longrepr) == 3 and isinstance(longrepr[2], str):
        report.longrepr = (longrepr[0], longrepr[1], redact_credentials(longrepr[2]))
    elif isinstance(longrepr, ExceptionRepr):
        _sanitize_exception_repr(longrepr)


def sanitize_junit_xml(session: pytest.Session) -> None:
    """Redact credentials from the generated JUnit XML file in place if present.

    Parses the XML tree and redacts element text, tails, and non-structural attribute values
    rather than running regexes over raw markup so closing tags and attribute quotes cannot be
    corrupted.

    Args:
        session (pytest.Session): The pytest session containing config options.
    """
    if getattr(session.config, "workerinput", None) is not None:
        return

    xml_path = _resolve_junit_xml_path(session=session)
    if xml_path is None or not xml_path.is_file():
        return

    raw_xml = xml_path.read_text(encoding="utf-8")
    root = ET.fromstring(raw_xml)
    changed = False
    for elem in root.iter():
        if elem.text is not None:
            redacted_text = redact_credentials(elem.text)
            if redacted_text != elem.text:
                elem.text = redacted_text
                changed = True
        if elem.tail is not None:
            redacted_tail = redact_credentials(elem.tail)
            if redacted_tail != elem.tail:
                elem.tail = redacted_tail
                changed = True
        for key, value in list(elem.attrib.items()):
            if key in _JUNIT_STRUCTURAL_ATTRS:
                continue
            redacted_value = redact_credentials(value)
            if redacted_value != value:
                elem.attrib[key] = redacted_value
                changed = True

    if changed:
        xml_path.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))
