"""Cold migrations into a UDN (User-Defined Network) primary-network target namespace."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from ocp_resources.network_map import NetworkMap
from ocp_resources.plan import Plan
from ocp_resources.storage_map import StorageMap
from pytest_testconfig import config as py_config

from utilities.mtv_migration import (
    create_plan_resource,
    execute_migration,
    get_network_migration_map,
    get_storage_migration_map,
)
from utilities.post_migration_checks import PostMigrationChecksMixin
from utilities.udn import create_udn_target_namespace, verify_vms_udn_network_binding, verify_vms_udn_static_ip
from utilities.utils import populate_vm_ids, resolve_network_map_overrides

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from libs.base_provider import BaseProvider
    from libs.forklift_inventory import ForkliftInventory
    from libs.providers.openshift import OCPProvider
    from utilities.post_migration import MigratedVmRecordsCache


@pytest.fixture(scope="class")
def vm_ssh_connections() -> None:
    """Override conftest.py's fixture of the same name: no SSH for primary-UDN VMs.

    A VM bound to a primary UDN (l2bridge binding) cannot be reached via virtctl
    ssh/port-forward — a documented OpenShift Virtualization platform limitation, not
    a suite gap. Returning None here makes PostMigrationChecksMixin's SSH-dependent
    checks (test_check_ssh_connectivity, test_check_static_ip_preservation) cleanly
    no-op instead of attempting a connection that can never succeed.
    """
    return None


class UdnColdMigrationBase(PostMigrationChecksMixin):
    """Shared setup for cold migrations into a UDN primary-network target namespace.

    Provides the UDN namespace, storagemap, networkmap, and plan creation steps, plus the
    UDN-specific network-binding check. Subclasses select the source provider via markers and
    parametrized config; standard post-migration checks (power state, guest agent, network,
    storage, etc.) come from PostMigrationChecksMixin.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan

    def test_create_udn_namespace(
        self,
        class_plan_config: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
    ) -> None:
        """Create the destination namespace with a primary Layer2 UserDefinedNetwork.

        Args:
            class_plan_config (dict[str, Any]): Raw plan configuration from parametrization.
            fixture_store (dict[str, Any]): Resource tracking dictionary.
            ocp_admin_client (DynamicClient): OpenShift admin client.

        Raises:
            AssertionError: If the namespace is not created under the configured name.
        """
        namespace_name = create_udn_target_namespace(
            fixture_store=fixture_store,
            ocp_admin_client=ocp_admin_client,
            namespace_name=class_plan_config["vm_target_namespace"],
            subnet=class_plan_config.get("udn_subnet"),
        )
        assert namespace_name == class_plan_config["vm_target_namespace"], "UDN namespace name mismatch"

    def test_create_storagemap(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        source_provider: "BaseProvider",
        destination_provider: "BaseProvider",
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
        source_provider_inventory: "ForkliftInventory",
    ) -> None:
        """Create StorageMap resource.

        Args:
            prepared_plan (dict[str, Any]): Test plan configuration with VM details.
            fixture_store (dict[str, Any]): Resource tracking dictionary.
            source_provider (BaseProvider): Source provider connection.
            destination_provider (BaseProvider): Destination provider connection.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Namespace holding the migration resources (maps, Plan).
            source_provider_inventory (ForkliftInventory): Source provider inventory.

        Raises:
            AssertionError: If StorageMap creation fails.
        """
        vms = [vm["name"] for vm in prepared_plan["virtual_machines"]]
        self.__class__.storage_map = get_storage_migration_map(
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            vms=vms,
        )
        assert self.storage_map, "StorageMap creation failed"

    def test_create_networkmap(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        source_provider: "BaseProvider",
        destination_provider: "BaseProvider",
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
        source_provider_inventory: "ForkliftInventory",
        multus_network_name: dict[str, str],
    ) -> None:
        """Create NetworkMap resource.

        With no network_map_overrides configured, the VM's single network maps to the pod
        network by default (the suite's standard first-network behavior), which the
        UDN-labeled destination namespace transparently resolves to its primary
        UserDefinedNetwork. When network_map_overrides is configured, it is resolved to
        concrete source networks (by guest IP configuration) first, letting a specific NIC
        (e.g. a static-IP one) be forced onto the pod destination instead.

        Args:
            prepared_plan (dict[str, Any]): Test plan configuration with VM details.
            fixture_store (dict[str, Any]): Resource tracking dictionary.
            source_provider (BaseProvider): Source provider connection.
            destination_provider (BaseProvider): Destination provider connection.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Namespace holding the migration resources (maps, Plan).
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            multus_network_name (dict[str, str]): Multus network name for network mapping.

        Raises:
            AssertionError: If NetworkMap creation fails.
        """
        vms = [vm["name"] for vm in prepared_plan["virtual_machines"]]
        network_map_overrides = None
        if prepared_plan.get("network_map_overrides"):
            network_map_overrides = resolve_network_map_overrides(
                network_map_overrides=prepared_plan["network_map_overrides"],
                source_vms_data=prepared_plan["source_vms_data"],
            )
        self.__class__.network_map = get_network_migration_map(
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            multus_network_name=multus_network_name,
            target_namespace=target_namespace,
            vms=vms,
            network_map_overrides=network_map_overrides,
        )
        assert self.network_map, "NetworkMap creation failed"

    def test_create_plan(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
        source_provider_inventory: "ForkliftInventory",
    ) -> None:
        """Create MTV Plan CR resource targeting the UDN namespace.

        Args:
            prepared_plan (dict[str, Any]): Test plan configuration with VM details.
            fixture_store (dict[str, Any]): Resource tracking dictionary.
            source_provider (BaseProvider): Source provider connection.
            destination_provider (OCPProvider): Destination provider connection.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Namespace holding the migration resources (maps, Plan).
            source_provider_inventory (ForkliftInventory): Source provider inventory.

        Raises:
            AssertionError: If Plan creation fails.
        """
        populate_vm_ids(prepared_plan, source_provider_inventory)

        self.__class__.plan_resource = create_plan_resource(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            storage_map=self.storage_map,
            network_map=self.network_map,
            virtual_machines_list=prepared_plan["virtual_machines"],
            target_namespace=target_namespace,
            warm_migration=prepared_plan.get("warm_migration", False),
            preserve_static_ips=prepared_plan.get("preserve_static_ips", False),
            vm_target_namespace=prepared_plan["vm_target_namespace"],
        )
        assert self.plan_resource, "Plan creation failed"

    @pytest.mark.usefixtures("cleanup_migrated_vms")
    def test_migrate_vms(
        self,
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
    ) -> None:
        """Execute migration into the UDN namespace.

        Requests cleanup_migrated_vms here rather than at class level: that fixture depends on
        prepared_plan, and class-level usefixtures would pull prepared_plan into every method's
        setup, including test_create_udn_namespace — triggering prepared_plan's own namespace
        creation before this class's UDN-labeled namespace exists.

        Args:
            fixture_store (dict[str, Any]): Resource tracking dictionary.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Namespace holding the migration resources (maps, Plan).

        Raises:
            MigrationPlanExecError: If migration execution fails.
        """
        execute_migration(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.plan_resource,
            target_namespace=target_namespace,
        )

    def test_check_udn_network_binding(
        self,
        prepared_plan: dict[str, Any],
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        source_vms_namespace: str | None,
        source_provider_inventory: "ForkliftInventory",
        migrated_vm_records_cache: "MigratedVmRecordsCache",
    ) -> None:
        """Verify every migrated VM's pod-mapped interface uses the UDN l2bridge binding.

        A plain pod network uses the "masquerade" binding; Forklift only selects "l2bridge"
        when the destination namespace's pod network resolves to a primary UserDefinedNetwork.
        This distinguishes a migration that genuinely used the UDN from one that silently
        fell back to the default pod network while still reporting a pod-type destination.

        Args:
            prepared_plan (dict[str, Any]): Test plan configuration with VM details.
            source_provider (BaseProvider): Source provider connection.
            destination_provider (OCPProvider): Destination provider connection.
            source_vms_namespace (str | None): Source VMs namespace, or None.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            migrated_vm_records_cache (MigratedVmRecordsCache): Per-parametrization cache for
                collected migrated VM records.

        Raises:
            AssertionError: If any migrated VM's pod-mapped interface binding isn't l2bridge.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_udn_network_binding(records=records),
        )


@pytest.mark.vsphere
@pytest.mark.rhv
@pytest.mark.openstack
@pytest.mark.openshift
@pytest.mark.udn
@pytest.mark.tier1
@pytest.mark.parametrize(
    "class_plan_config",
    [pytest.param(py_config["tests_params"]["test_udn_cold_migration"])],
    indirect=True,
    ids=["udn-cold-migration"],
)
@pytest.mark.incremental
# Satisfies pytest's "function uses no fixture 'class_plan_config'" collection-time validation
# for PostMigrationChecksMixin methods that don't request it (e.g. test_check_provider_ssl).
# class_plan_config itself (not cleanup_migrated_vms, the sibling convention elsewhere) is used
# here specifically because it has no side effect: unlike prepared_plan/cleanup_migrated_vms, it
# can't create a namespace before test_create_udn_namespace's own UDN-labeled one exists.
@pytest.mark.usefixtures("class_plan_config")
class TestUdnColdMigration(UdnColdMigrationBase):
    """Cold-migrate a VM into a namespace whose primary network is a UserDefinedNetwork (UDN).

    Purpose/Regression:
        A namespace with a primary UDN replaces the cluster's default pod
        network for every pod created in it, including the conversion pod
        Forklift runs during migration. This verifies a standard cold
        migration still completes and the migrated VM is reachable when its
        destination namespace uses a primary UDN instead of the default pod
        network. There is no induced failure.

    Prerequisites:
        Register and connect a source provider (vSphere, RHV, OpenStack, or
        OpenShift) and an OpenShift destination with MTV installed. Use a
        disposable VM with a single DHCP network interface and guest
        agent/tools installed. Have permission to create a namespace
        labeled k8s.ovn.org/primary-user-defined-network, a Layer2
        UserDefinedNetwork custom resource with role Primary in it, maps,
        and a Plan.

    Test plan:
        1. Create the destination namespace labeled as a primary UDN
           namespace and the Layer2 UserDefinedNetwork inside it; confirm
           the UserDefinedNetwork's NetworkReady condition is True.
        2. Create a StorageMap for the VM's disk and a NetworkMap mapping
           its network to the pod network. Confirm both are created.
        3. Create a cold Plan for the VM targeting the UDN namespace. Check
           the Plan's Ready condition is True.
        4. Run the migration and check it reaches Succeeded.
        5. Run the standard VM validation: power state, guest agent
           connectivity, and CPU, memory, network, and storage equivalence
           with the source, plus a check that the migrated VM's interface
           uses the UDN-specific l2bridge binding. SSH-dependent checks are
           skipped: virtctl ssh/port-forward cannot reach a VM bound to a
           primary UDN, a documented OpenShift Virtualization platform
           limitation.
        6. Delete the migrated VM; the UserDefinedNetwork, namespace, maps,
           and Plan are removed with the run.

    Expected result:
        The migration succeeds and the migrated VM's interface uses the
        l2bridge binding, matching the source VM's power state, resources,
        network mapping, and storage. On failure, inspect the Plan CR
        status for the failed step, the conversion pod's logs and network
        status (ovn-udn1 interface) for lost connectivity to the Forklift
        controller, and the UserDefinedNetwork's conditions.
    """


@pytest.mark.vsphere
@pytest.mark.udn
@pytest.mark.tier1
@pytest.mark.parametrize(
    "class_plan_config",
    [pytest.param(py_config["tests_params"]["test_udn_static_ip_migration"])],
    indirect=True,
    ids=["udn-static-ip-migration"],
)
@pytest.mark.incremental
@pytest.mark.usefixtures("class_plan_config")  # see TestUdnColdMigration for why
class TestUdnStaticIpMigration(UdnColdMigrationBase):
    """Cold-migrate a VM with a static IP into a primary-UDN namespace and verify the IP is preserved.

    Purpose/Regression:
        A VM's explicitly assigned static IP must keep working after
        migrating into a namespace whose primary network is a
        UserDefinedNetwork (UDN), when the Plan requests static IP
        preservation and that static-IP NIC is the one mapped to the pod
        destination (the only NIC per VM that can land on the primary UDN).
        This is a distinct capability (FEATURE_STATIC_UDN_IP_ADDRESSES) from
        Multus-based static IP preservation, which already works
        independently of UDN. There is no induced failure.

    Prerequisites:
        Register and connect a vSphere source provider and an OpenShift
        destination with MTV installed. Use a disposable, powered-on VM
        with one DHCP-served network interface and at least one interface
        holding an explicitly assigned static IP, plus guest agent/tools
        installed. Have permission to create a namespace labeled
        k8s.ovn.org/primary-user-defined-network, a Layer2
        UserDefinedNetwork custom resource with role Primary in it whose
        subnet contains the VM's static IP, maps, and a Plan with static IP
        preservation enabled.

    Test plan:
        1. Create the destination namespace labeled as a primary UDN
           namespace and the Layer2 UserDefinedNetwork inside it, with its
           subnet matching the VM's static IP; confirm the
           UserDefinedNetwork's conditions are True.
        2. Create a StorageMap for the VM's disks. Create a NetworkMap that
           maps the static-IP NIC to the pod destination (landing it on the
           UDN) and every other NIC to Multus. Confirm both are created.
        3. Create a cold Plan for the VM targeting the UDN namespace with
           static IP preservation enabled. Check the Plan's Ready condition
           is True.
        4. Run the migration and check it reaches Succeeded.
        5. Run the standard VM validation (see TestUdnColdMigration), plus
           a static IP preservation check comparing every static IP
           configured on the source NIC against the migrated VM's
           guest-agent-reported interface IPs (not SSH: virtctl
           ssh/port-forward cannot reach a VM bound to a primary UDN).
        6. Delete the migrated VM; the UserDefinedNetwork, namespace, maps,
           and Plan are removed with the run.

    Expected result:
        The migration succeeds and every static IP configured on the
        source's pod-mapped NIC appears in the migrated VM's guest-agent-
        reported interface addresses. On failure, inspect the Plan CR
        status for the failed step, the Plan's VMIpNotMatchingUdnSubnet
        condition for a UDN-subnet mismatch, and the migrated VM's
        guest-agent-reported addresses against the source VM's configured
        static IPs.
    """

    def test_check_udn_static_ip(
        self,
        prepared_plan: dict[str, Any],
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        source_vms_namespace: str | None,
        source_provider_inventory: "ForkliftInventory",
        migrated_vm_records_cache: "MigratedVmRecordsCache",
    ) -> None:
        """Verify static IP preservation via the guest-agent-reported interface IP.

        Scoped to the pod-mapped interface only: a VM can have other static-IP NICs
        mapped to ordinary Multus NADs (a separate, already-proven preservation
        mechanism unrelated to UDN) — checking those here would fail on a feature this
        test isn't exercising, before ever reaching the interface that matters.

        Args:
            prepared_plan (dict[str, Any]): Test plan configuration with VM details.
            source_provider (BaseProvider): Source provider connection.
            destination_provider (OCPProvider): Destination provider connection.
            source_vms_namespace (str | None): Source VMs namespace, or None.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            migrated_vm_records_cache (MigratedVmRecordsCache): Per-parametrization cache for
                collected migrated VM records.

        Raises:
            AssertionError: If any migrated VM's pod-mapped interface is missing a static IP.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_udn_static_ip(records=records),
        )
