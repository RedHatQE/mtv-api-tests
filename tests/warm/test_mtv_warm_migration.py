from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytz
import pytest
from ocp_resources.migration import Migration
from ocp_resources.network_map import NetworkMap
from ocp_resources.plan import Plan
from ocp_resources.provider import Provider
from ocp_resources.storage_map import StorageMap
from pytest_testconfig import py_config
from timeout_sampler import TimeoutSampler

from utilities.deep_inspection import create_di_capture_callback
from utilities.migration_utils import get_cutover_value, patch_migration_vm_cutover
from utilities.mtv_migration import (
    create_migration_resource,
    create_plan_resource,
    execute_migration,
    get_migration_for_plan,
    get_network_migration_map,
    get_plan_migration_status,
    get_storage_migration_map,
    wait_for_migration_complate,
)
from utilities.overlay import OverlayLogCapture, verify_overlay_lifecycle
from utilities.post_migration_checks import PostMigrationChecksMixin
from utilities.utils import get_value_from_py_config, populate_vm_ids
from utilities.warm_migration_scheduling import ConvertorNodeSelectorTarget, ConvertorPodPlacementObserver

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

    from libs.base_provider import BaseProvider
    from libs.forklift_inventory import ForkliftInventory
    from libs.providers.openshift import OCPProvider


# Per-VM cutover scenario constants (MTV-6339).
# The global cutover is scheduled far in the future so both VMs keep pre-copying
# until each VM's own vmCutover entry finalizes it.
_GLOBAL_CUTOVER_MINUTES = 120
_VM_CUTOVER_MINUTES = 2
_VM_COMPLETED_PHASE = "Completed"


@pytest.mark.vsphere
@pytest.mark.rhv
@pytest.mark.hyperv
@pytest.mark.tier0
@pytest.mark.warm
@pytest.mark.upgrade
@pytest.mark.incremental
@pytest.mark.parametrize(
    "class_plan_config",
    [
        pytest.param(
            py_config["tests_params"]["test_sanity_warm_mtv_migration"],
        )
    ],
    indirect=True,
    ids=["rhel8"],
)
@pytest.mark.usefixtures("precopy_interval_forkliftcontroller", "cleanup_migrated_vms")
class TestSanityWarmMtvMigration(PostMigrationChecksMixin):
    """Warm-migrate a running Linux VM with static IP preservation and verify the result including inspection data.

    Purpose/Regression:
        Basic end-to-end warm migration sanity: a powered-on VM is copied
        incrementally and finalized at cutover, with its static IP
        configuration preserved on the destination (verified for vSphere
        and Hyper-V sources). On a vSphere source the
        scenario also verifies the warm-migration Deep Inspection results
        captured during pre-copy and the qcow2 overlay lifecycle reported
        by the virt-v2v conversion pods. There is no induced failure.

    Prerequisites:
        Register and connect a source provider (vSphere, RHV, or Hyper-V) and an
        OpenShift destination with MTV installed, with accessible destination
        storage and network. Use a disposable, powered-on RHEL VM with
        guest-agent access, at least one NIC configured with a static IP
        (address, subnet, gateway), and disks whose changes can be captured
        incrementally (e.g. changed-block tracking on vSphere, or VHDX disks
        without pre-existing checkpoints on Hyper-V). Have
        permission to create maps and a Plan in a target namespace and to
        adjust the controller's pre-copy interval for a timely scenario.
        When migrating from vSphere, warm-migration Deep Inspection must be
        available.

    Test plan:
        1. Prepare the disposable powered-on VM with its static IP
           configuration and wait until it appears in Forklift inventory.
        2. Create a StorageMap for the VM's disks and a NetworkMap for its
           network. Confirm both are created.
        3. Create a warm Plan for the VM with static IP preservation
           enabled. Check the Plan's Ready condition is True.
        4. Run the warm migration with a cutover time: incremental copies
           run while the VM stays on, the migration finalizes at cutover.
           Check it reaches Succeeded. On a vSphere source, the inspection
           data captured during the migration is recorded, and the logs of
           terminated virt-v2v conversion containers are captured for
           overlay lifecycle verification.
        5. Validate the migrated VM: power state, guest-agent presence,
           connectivity, and CPU, memory, network, and storage equivalence
           with the source. When migrating from vSphere or Hyper-V, also
           verify static IP/subnet/gateway preservation; on vSphere, also
           NIC name preservation. On a vSphere source, also verify the
           captured warm-migration Deep Inspection results are present and
           complete, and that the conversion logs confirm virt-v2v-in-place
           mode with every created qcow2 overlay committed and none
           discarded. After the checks, delete the migrated VM; the maps and
           Plan are removed with the run.

    Expected result:
        The warm migration completes through cutover, the migrated VM keeps
        its static network configuration and connectivity, and (on vSphere)
        the inspection results captured during pre-copy are complete and
        the overlay lifecycle is healthy: in-place conversion mode,
        matching created and committed overlay sets, and no discarded
        overlays. On failure, inspect the migration CR status for the failed
        stage (pre-copy or cutover), the guest network configuration inside
        the migrated VM, and the Plan-created DeepInspection Conversions'
        results.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan
    check_warm_deep_inspection = True

    def test_create_storagemap(
        self,
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_provider,
        source_provider_inventory,
        target_namespace,
    ):
        """Create StorageMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (Namespace): Target namespace for migration.

        Returns:
            None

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
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_provider,
        source_provider_inventory,
        target_namespace,
        multus_network_name,
    ):
        """Create NetworkMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (Namespace): Target namespace for migration.
            multus_network_name (str): Name of the multus network.

        Returns:
            None

        Raises:
            AssertionError: If NetworkMap creation fails.
        """
        vms = [vm["name"] for vm in prepared_plan["virtual_machines"]]
        self.__class__.network_map = get_network_migration_map(
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            multus_network_name=multus_network_name,
            vms=vms,
        )
        assert self.network_map, "NetworkMap creation failed"

    def test_create_plan(
        self,
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_provider,
        target_namespace,
        source_provider_inventory,
    ):
        """Create MTV Plan CR resource.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            target_namespace (Namespace): Target namespace for migration.
            source_provider_inventory (ForkliftInventory): Source provider inventory.

        Returns:
            None

        Raises:
            AssertionError: If Plan creation fails.
        """
        populate_vm_ids(plan=prepared_plan, inventory=source_provider_inventory)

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
        )
        assert self.plan_resource, "Plan creation failed"

    def test_migrate_vms(
        self,
        fixture_store,
        ocp_admin_client,
        target_namespace,
        source_provider,
    ):
        """Execute warm migration with cutover and verify vSphere overlay lifecycle.

        Args:
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (Namespace): Target namespace for migration.
            source_provider (BaseProvider): Source provider, used to gate DI capture and overlay checks to vSphere.

        Returns:
            None
        """
        is_vsphere = source_provider.type == Provider.ProviderType.VSPHERE
        di_callback = (
            create_di_capture_callback(plan=self.plan_resource, fixture_store=fixture_store) if is_vsphere else None
        )
        overlay_capture = (
            OverlayLogCapture(
                ocp_admin_client=ocp_admin_client,
                plan=self.__class__.plan_resource,
                target_namespace=target_namespace,
                on_status_poll=di_callback,
            )
            if is_vsphere
            else None
        )
        execute_migration(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.plan_resource,
            target_namespace=target_namespace,
            cut_over=get_cutover_value(),
            on_status_poll=overlay_capture.capture if overlay_capture is not None else di_callback,
        )
        if overlay_capture is not None:
            overlay_capture.wait_for_complete_logs()
            verify_overlay_lifecycle(capture=overlay_capture)


@pytest.mark.vsphere
@pytest.mark.rhv
@pytest.mark.hyperv
@pytest.mark.warm
@pytest.mark.incremental
@pytest.mark.parametrize(
    "class_plan_config",
    [
        pytest.param(
            py_config["tests_params"]["test_mtv_migration_warm_2disks2nics"],
        )
    ],
    indirect=True,
    ids=["MTV-200 rhel"],
)
@pytest.mark.usefixtures("precopy_interval_forkliftcontroller", "cleanup_migrated_vms")
class TestMtvMigrationWarm2disks2nics(PostMigrationChecksMixin):
    """Warm-migrate a running VM with two disks and two NICs and verify both survive cutover (MTV-200).

    Purpose/Regression:
        Warm migration must handle a VM with multiple disks and multiple
        network interfaces: both disks must be copied incrementally and
        finalized at cutover, and both NICs must appear on the migrated VM
        per the NetworkMap (MTV-200). There is no induced failure.

    Prerequisites:
        Register and connect a source provider (vSphere, RHV, or Hyper-V) and an
        OpenShift destination with MTV installed, with accessible destination
        storage and network (including a destination network for the second
        NIC). Use a disposable, powered-on RHEL VM with two disks, two NICs,
        and guest-agent access, with disks whose changes can be captured
        incrementally. Have permission to create maps and a Plan in a target
        namespace and to adjust the controller's pre-copy interval.

    Test plan:
        1. Prepare the disposable powered-on VM with its two disks and two
           NICs and wait until it appears in Forklift inventory.
        2. Create a StorageMap for both disks and a NetworkMap that maps
           both NICs to destination networks. Confirm both are created.
        3. Create a warm Plan for the VM. Check the Plan's Ready condition
           is True.
        4. Run the warm migration with a cutover time and check it reaches
           Succeeded.
        5. Validate the migrated VM: power state, guest-agent presence,
           connectivity, and CPU, memory, network (both NICs), and storage
           (both disks) equivalence with the source. After the checks,
           delete the migrated VM; the maps and Plan are removed with the
           run.

    Expected result:
        The warm migration completes through cutover with both disks and
        both NICs present and equivalent on the migrated VM. On failure,
        inspect the migration CR status for the failed stage and the
        migrated VM's disk attachments and network interfaces.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan
    check_warm_deep_inspection = True

    def test_create_storagemap(
        self,
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_provider,
        source_provider_inventory,
        target_namespace,
    ):
        """Create StorageMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (Namespace): Target namespace for migration.

        Returns:
            None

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
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_provider,
        source_provider_inventory,
        target_namespace,
        multus_network_name,
    ):
        """Create NetworkMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (Namespace): Target namespace for migration.
            multus_network_name (str): Name of the multus network.

        Returns:
            None

        Raises:
            AssertionError: If NetworkMap creation fails.
        """
        vms = [vm["name"] for vm in prepared_plan["virtual_machines"]]
        self.__class__.network_map = get_network_migration_map(
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            multus_network_name=multus_network_name,
            vms=vms,
        )
        assert self.network_map, "NetworkMap creation failed"

    def test_create_plan(
        self,
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_provider,
        target_namespace,
        source_provider_inventory,
    ):
        """Create MTV Plan CR resource.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            target_namespace (Namespace): Target namespace for migration.
            source_provider_inventory (ForkliftInventory): Source provider inventory.

        Returns:
            None

        Raises:
            AssertionError: If Plan creation fails.
        """
        populate_vm_ids(plan=prepared_plan, inventory=source_provider_inventory)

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
        )
        assert self.plan_resource, "Plan creation failed"

    def test_migrate_vms(
        self,
        fixture_store,
        ocp_admin_client,
        target_namespace,
        source_provider,
    ):
        """Execute warm migration with cutover.

        Args:
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (Namespace): Target namespace for migration.
            source_provider (BaseProvider): Source provider, used to gate DI capture to vSphere.

        Returns:
            None
        """
        di_callback = (
            create_di_capture_callback(plan=self.plan_resource, fixture_store=fixture_store)
            if source_provider.type == Provider.ProviderType.VSPHERE
            else None
        )
        execute_migration(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.plan_resource,
            target_namespace=target_namespace,
            cut_over=get_cutover_value(),
            on_status_poll=di_callback,
        )


@pytest.mark.vsphere
@pytest.mark.rhv
@pytest.mark.hyperv
@pytest.mark.warm
@pytest.mark.remote
@pytest.mark.incremental
@pytest.mark.parametrize(
    "class_plan_config",
    [
        pytest.param(
            py_config["tests_params"]["test_warm_remote_ocp"],
        )
    ],
    indirect=True,
    ids=["MTV-394"],
)
@pytest.mark.skipif(not get_value_from_py_config("remote_ocp_cluster"), reason="No remote OCP cluster provided")
@pytest.mark.usefixtures("precopy_interval_forkliftcontroller", "cleanup_migrated_vms")
class TestWarmRemoteOcp(PostMigrationChecksMixin):
    """Warm-migrate a running VM to a separate remote OpenShift cluster and verify the result.

    Purpose/Regression:
        Warm migration where the destination is a different, remote
        OpenShift cluster than the one running MTV: the incremental copies
        and cutover must run against the remote destination and the migrated
        VM must validate there. Preflight Deep Inspection is disabled for
        this scenario. There is no induced failure.

    Prerequisites:
        Two OpenShift clusters: one running MTV (with the source provider
        and migration resources) and a remote destination cluster with
        accessible storage and network, registered with MTV and mutually
        reachable. Register and connect a source provider (vSphere, RHV, or
        Hyper-V). Use a disposable, powered-on Linux VM with guest-agent
        access and disks whose changes can be captured incrementally. Have
        permission to create maps and a Plan on the MTV cluster and the
        target namespace on the remote cluster.

    Test plan:
        1. Prepare the disposable powered-on VM and wait until it appears
           in Forklift inventory.
        2. Create a StorageMap for the VM's disks and a NetworkMap for its
           network, targeting the remote OpenShift destination. Confirm both
           are created.
        3. Create a warm Plan for the VM with preflight inspection
           disabled. Check the Plan's Ready condition is True.
        4. Run the warm migration with a cutover time and check it reaches
           Succeeded.
        5. Validate the migrated VM on the remote cluster: power state,
           guest-agent presence, connectivity, and CPU, memory, network,
           and storage equivalence with the source. After the checks, delete
           the migrated VM; the maps and Plan are removed with the run.

    Expected result:
        The warm migration to the remote cluster completes through cutover
        and the migrated VM validates. On failure, inspect the migration CR
        status for the failed stage (pre-copy or cutover), the remote
        provider resource's conditions on the MTV cluster, and the migrated
        VM's spec and events in the remote target namespace.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan
    check_warm_deep_inspection = True

    def test_create_storagemap(
        self,
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_ocp_provider,
        source_provider_inventory,
        target_namespace,
    ):
        """Create StorageMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_ocp_provider (BaseProvider): Destination OCP provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (Namespace): Target namespace for migration.

        Returns:
            None

        Raises:
            AssertionError: If StorageMap creation fails.
        """
        vms = [vm["name"] for vm in prepared_plan["virtual_machines"]]
        self.__class__.storage_map = get_storage_migration_map(
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_ocp_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            vms=vms,
        )
        assert self.storage_map, "StorageMap creation failed"

    def test_create_networkmap(
        self,
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_ocp_provider,
        source_provider_inventory,
        target_namespace,
        multus_network_name,
    ):
        """Create NetworkMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_ocp_provider (BaseProvider): Destination OCP provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (Namespace): Target namespace for migration.
            multus_network_name (str): Name of the multus network.

        Returns:
            None

        Raises:
            AssertionError: If NetworkMap creation fails.
        """
        vms = [vm["name"] for vm in prepared_plan["virtual_machines"]]
        self.__class__.network_map = get_network_migration_map(
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_ocp_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            multus_network_name=multus_network_name,
            vms=vms,
        )
        assert self.network_map, "NetworkMap creation failed"

    def test_create_plan(
        self,
        prepared_plan,
        fixture_store,
        ocp_admin_client,
        source_provider,
        destination_ocp_provider,
        target_namespace,
        source_provider_inventory,
    ):
        """Create MTV Plan CR resource.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_ocp_provider (BaseProvider): Destination OCP provider instance.
            target_namespace (Namespace): Target namespace for migration.
            source_provider_inventory (ForkliftInventory): Source provider inventory.

        Returns:
            None

        Raises:
            AssertionError: If Plan creation fails.
        """
        populate_vm_ids(plan=prepared_plan, inventory=source_provider_inventory)

        self.__class__.plan_resource = create_plan_resource(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_ocp_provider,
            storage_map=self.storage_map,
            network_map=self.network_map,
            virtual_machines_list=prepared_plan["virtual_machines"],
            target_namespace=target_namespace,
            warm_migration=prepared_plan.get("warm_migration", False),
            run_preflight_inspection=prepared_plan.get("run_preflight_inspection"),
        )
        assert self.plan_resource, "Plan creation failed"

    def test_migrate_vms(
        self,
        fixture_store,
        ocp_admin_client,
        target_namespace,
        source_provider,
    ):
        """Execute warm migration with cutover.

        Args:
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (Namespace): Target namespace for migration.
            source_provider (BaseProvider): Source provider, used to gate DI capture to vSphere.

        Returns:
            None
        """
        di_callback = (
            create_di_capture_callback(plan=self.plan_resource, fixture_store=fixture_store)
            if source_provider.type == Provider.ProviderType.VSPHERE
            else None
        )
        execute_migration(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.plan_resource,
            target_namespace=target_namespace,
            cut_over=get_cutover_value(),
            on_status_poll=di_callback,
        )


@pytest.mark.vsphere
@pytest.mark.tier1
@pytest.mark.warm
@pytest.mark.incremental
@pytest.mark.parametrize(
    "class_plan_config",
    [pytest.param(py_config["tests_params"]["test_warm_mtv_convertor_node_selector"])],
    indirect=True,
    ids=["rhel8 warm ConvertorNodeSelector"],
)
@pytest.mark.usefixtures("precopy_interval_forkliftcontroller", "cleanup_migrated_vms")
class TestWarmMtvConvertorNodeSelector(PostMigrationChecksMixin):
    """Recover a warm migration after its ConvertorNodeSelector leaves importer pods unschedulable.

    Purpose/Regression:
        Verify MTV copies a Plan's ConvertorNodeSelector to warm CDI importer and virt-v2v conversion pods, and that
        a migration recovers after a matching worker label is added.

    Prerequisites:
        Register and connect a vSphere source provider and an OpenShift destination with MTV 5.0 or later, accessible
        storage, and destination networks. Use a disposable, powered-on RHEL 8 VM with a guest agent, disks that
        support incremental warm copies, and a statically configured NIC mapped to a Multus network. Enable
        changed-block tracking, make warm Deep Inspection available, and provide at least one Ready, schedulable
        worker that can satisfy CDI's normal importer placement requirements.

    Test plan:
        1. Prepare the VM and confirm it appears in source inventory. Create storage and network mappings and confirm
           the maps are ready.
        2. Create a warm Plan with a selector that matches no worker and confirm the Plan is Ready and contains it.
        3. Start the Migration with a future cutover time. Confirm at least one CDI importer pod inherits the selector
           and becomes Pending with PodScheduled=Unschedulable. Add the matching label to a compatible worker, then
           confirm the initially unschedulable importer pods recover, importer and virt-v2v pods inherit the selector
           and run on that worker, and the Migration succeeds.
        4. Verify the migrated VM is powered on and reachable, its static IP, subnet, and gateway are preserved, and
           its NIC name and captured warm Deep Inspection results are preserved.
        5. Remove the temporary worker label and remove the migrated VM, Plan, StorageMap, and NetworkMap.

    Expected result:
        At least one importer is observed Pending with PodScheduled=Unschedulable. After the matching worker label is
        added, each importer observed unschedulable and each virt-v2v pod schedules on that worker, and the warm
        migration completes through cutover. The migrated guest retains its static network configuration, and the test
        captures complete Deep Inspection results. The worker label is removed after the migration.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan
    check_warm_deep_inspection = True

    # Any: prepared-plan and fixture-store payload shapes are dynamic per tests_params config.
    def test_create_storagemap(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
        source_provider: "BaseProvider",
        destination_provider: "BaseProvider",
        source_provider_inventory: "ForkliftInventory",
        target_namespace: str,
    ) -> None:
        """Create StorageMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (str): Target namespace for migration.

        Returns:
            None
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

    # Any: prepared-plan and fixture-store payload shapes are dynamic per tests_params config.
    def test_create_networkmap(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
        source_provider: "BaseProvider",
        destination_provider: "BaseProvider",
        source_provider_inventory: "ForkliftInventory",
        target_namespace: str,
        multus_network_name: dict[str, str],
    ) -> None:
        """Create NetworkMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (str): Target namespace for migration.
            multus_network_name (dict[str, str]): Multus network name and namespace.

        Returns:
            None
        """
        vms = [vm["name"] for vm in prepared_plan["virtual_machines"]]
        self.__class__.network_map = get_network_migration_map(
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            multus_network_name=multus_network_name,
            vms=vms,
        )
        assert self.network_map, "NetworkMap creation failed"

    # Any: prepared-plan and fixture-store payload shapes are dynamic per tests_params config.
    def test_create_plan(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        target_namespace: str,
        source_provider_inventory: "ForkliftInventory",
        convertor_node_selector_target: ConvertorNodeSelectorTarget,
    ) -> None:
        """Create a warm Plan with a selector that currently matches no worker.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): vSphere source provider.
            destination_provider (OCPProvider): OpenShift destination provider.
            target_namespace (str): Target namespace for migration.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            convertor_node_selector_target (ConvertorNodeSelectorTarget): Selector and eligible workers.

        Returns:
            None
        """
        populate_vm_ids(plan=prepared_plan, inventory=source_provider_inventory)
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
            convertor_node_selector=convertor_node_selector_target.selector,
        )
        assert self.plan_resource, "Plan creation failed"
        plan_spec: dict[str, Any] = self.plan_resource.instance.to_dict()["spec"]
        assert plan_spec.get("convertorNodeSelector") == convertor_node_selector_target.selector, (
            f"Plan convertorNodeSelector is {plan_spec.get('convertorNodeSelector')}, "
            f"expected {convertor_node_selector_target.selector}"
        )

    def test_migrate_vms(
        self,
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
        convertor_node_selector_target: ConvertorNodeSelectorTarget,
    ) -> None:
        """Recover importer scheduling and verify converter pod placement during warm migration.

        Args:
            fixture_store (dict[str, Any]): Fixture store for resource tracking and DI results.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Target namespace for migrated VMs.
            convertor_node_selector_target (ConvertorNodeSelectorTarget): Selector and worker used for recovery.

        Returns:
            None
        """
        di_callback = create_di_capture_callback(plan=self.plan_resource, fixture_store=fixture_store)
        placement_observer = ConvertorPodPlacementObserver(
            plan=self.plan_resource,
            target=convertor_node_selector_target,
            on_status_poll=di_callback,
        )
        execute_migration(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.plan_resource,
            target_namespace=target_namespace,
            cut_over=get_cutover_value(),
            on_status_poll=placement_observer,
        )
        placement_observer.assert_placements_observed()


def _get_utc_cutover(minutes: int) -> str:
    """Return an RFC3339 UTC cutover time `minutes` from now.

    Args:
        minutes (int): Minutes from now until the cutover time.

    Returns:
        str: Cutover time formatted as "%Y-%m-%dT%H:%M:%SZ" (the format
            `meta.Time` expects in the Migration spec).
    """
    return (datetime.now(pytz.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_vm_phase(migration: Migration, vm_id: str) -> str:
    """Return the current migration phase of a VM, or an empty string.

    Args:
        migration (Migration): The running Migration CR to read status from.
        vm_id (str): Source VM ID (as set on the Plan spec by populate_vm_ids).

    Returns:
        str: The VM's migration phase (e.g. "CopyingPaused"), or an empty
            string when the VM is not in the Migration status yet.
    """
    if not migration.instance.status:
        return ""
    for vm_status in migration.instance.status.vms or []:
        if vm_status.id == vm_id:
            return vm_status.phase
    return ""


@pytest.mark.vsphere
@pytest.mark.rhv
@pytest.mark.warm
@pytest.mark.incremental
@pytest.mark.min_mtv_version("5.1.0")
@pytest.mark.parametrize(
    "class_plan_config",
    [
        pytest.param(
            py_config["tests_params"]["test_warm_per_vm_cutover"],
        )
    ],
    indirect=True,
    ids=["per-vm-cutover"],
)
@pytest.mark.usefixtures("mtv_version_checker", "precopy_interval_forkliftcontroller", "cleanup_migrated_vms")
class TestWarmPerVMCutover(PostMigrationChecksMixin):
    """Warm-migrate two running VMs where each VM is finalized by its own per-VM cutover time.

    Purpose/Regression:
        Feature coverage for per-VM cutover in migration plans (MTV-6339):
        a Migration CR with `spec.vmCutover` entries cuts over individual VMs
        at their own times while the remaining VMs keep pre-copying, and the
        plan stays Executing until every VM is finalized. The second VM is
        cut over through duplicate `vmCutover` entries, proving the first
        entry wins. There is no induced failure; on success the whole plan
        reaches Succeeded and both migrated VMs pass post-migration checks.

    Prerequisites:
        Register and connect a vSphere (or RHV) source provider and an
        OpenShift destination with MTV 5.1.0 or later installed (the
        `spec.vmCutover` field does not exist in earlier versions and is
        silently dropped by the API server). Prepare two disposable,
        powered-on Linux VMs with guest-agent access and disks whose changes
        can be captured incrementally (changed-block tracking on vSphere is
        enabled by the clone options for warm plans). Have permission to
        create maps, a Plan, and a Migration CR in a target namespace, and to
        adjust the controller's pre-copy interval for a timely scenario.

    Test plan:
        1. Create a StorageMap and a NetworkMap covering both VMs. Confirm
           both are created.
        2. Create a warm Plan for both VMs and confirm the Plan is created.
        3. Start the Migration with a global cutover far in the future so
           both VMs keep pre-copying. Patch `spec.vmCutover` with an entry
           for the first VM due in the near future. Check the first VM
           reaches Completed while the second VM is still pre-copying (not
           Completed) and the plan is still Executing.
        4. Patch `spec.vmCutover` with two duplicate entries for the second
           VM: the first due immediately, the second far in the future. Check
           the migration completes (the first entry wins) and the plan
           reaches Succeeded.
        5. Validate both migrated VMs with the post-migration checks and
           delete them; the maps and Plan are removed with the run.

    Expected result:
        Each VM is finalized only by its own cutover time: after the first
        VM completes, the second is still pre-copying and the plan has not
        finished. The duplicate-entry patch finalizes the second VM at the
        first entry's time (had the second entry won, the migration would
        time out waiting for the far-future cutover) and the plan reaches
        Succeeded with both VMs migrated. On failure, inspect the Migration
        CR `spec.vmCutover` entries and per-VM pipeline in the plan status to
        determine which cutover did not fire.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan

    def test_create_storagemap(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        source_provider_inventory: "ForkliftInventory",
        target_namespace: str,
    ) -> None:
        """Create StorageMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (Namespace): Target namespace for migration.

        Returns:
            None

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
        ocp_admin_client: "DynamicClient",
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        source_provider_inventory: "ForkliftInventory",
        target_namespace: str,
        multus_network_name: dict[str, str],
    ) -> None:
        """Create NetworkMap resource for migration.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (Namespace): Target namespace for migration.
            multus_network_name (str): Name of the multus network.

        Returns:
            None

        Raises:
            AssertionError: If NetworkMap creation fails.
        """
        vms = [vm["name"] for vm in prepared_plan["virtual_machines"]]
        self.__class__.network_map = get_network_migration_map(
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            multus_network_name=multus_network_name,
            vms=vms,
        )
        assert self.network_map, "NetworkMap creation failed"

    def test_create_plan(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        target_namespace: str,
        source_provider_inventory: "ForkliftInventory",
    ) -> None:
        """Create MTV Plan CR resource.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            target_namespace (Namespace): Target namespace for migration.
            source_provider_inventory (ForkliftInventory): Source provider inventory.

        Returns:
            None

        Raises:
            AssertionError: If Plan creation fails.
        """
        populate_vm_ids(plan=prepared_plan, inventory=source_provider_inventory)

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
        )
        assert self.plan_resource, "Plan creation failed"

    def test_migrate_vms(
        self,
        fixture_store: dict[str, Any],
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
    ) -> None:
        """Cut over each VM by its own per-VM cutover time and verify partial-cutover isolation.

        Args:
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Target namespace for migration.

        Returns:
            None
        """
        # A far-future global cutover keeps both VMs pre-copying until each
        # VM's own vmCutover entry finalizes it.
        migration = create_migration_resource(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.plan_resource,
            target_namespace=target_namespace,
            cut_over=datetime.now(pytz.utc) + timedelta(minutes=_GLOBAL_CUTOVER_MINUTES),
        )
        first_vm_id, second_vm_id = [vm.id for vm in self.plan_resource.instance.spec.vms]

        patch_migration_vm_cutover(
            migration=migration,
            vm_cut_over=[{"id": first_vm_id, "cutover": _get_utc_cutover(minutes=_VM_CUTOVER_MINUTES)}],
        )
        for phase in TimeoutSampler(
            func=_get_vm_phase,
            sleep=30,
            wait_timeout=py_config["plan_wait_timeout"],
            migration=migration,
            vm_id=first_vm_id,
        ):
            if phase == _VM_COMPLETED_PHASE:
                break

        second_vm_phase = _get_vm_phase(migration=migration, vm_id=second_vm_id)
        assert second_vm_phase, "Second VM missing from Migration status before cutover"
        assert second_vm_phase != _VM_COMPLETED_PHASE, (
            "Second VM completed together with the first VM: per-VM cutover did not isolate the VMs"
        )
        assert get_plan_migration_status(plan=self.plan_resource) == Plan.Status.EXECUTING, (
            "Plan finished while a VM was still pending cutover"
        )

        # Duplicate entries: the first (near) entry must win; had the second
        # (far) entry won, wait_for_migration_complate below would time out.
        patch_migration_vm_cutover(
            migration=migration,
            vm_cut_over=[
                {"id": second_vm_id, "cutover": _get_utc_cutover(minutes=_VM_CUTOVER_MINUTES)},
                {"id": second_vm_id, "cutover": _get_utc_cutover(minutes=_GLOBAL_CUTOVER_MINUTES)},
            ],
        )
        wait_for_migration_complate(plan=self.plan_resource)
