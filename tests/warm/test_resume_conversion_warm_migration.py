from typing import TYPE_CHECKING, Any

import pytest
from ocp_resources.network_map import NetworkMap
from ocp_resources.plan import Plan
from ocp_resources.storage_map import StorageMap
from pytest_testconfig import config as py_config

from exceptions.exceptions import MigrationPlanExecError
from utilities.deep_inspection import create_di_capture_callback
from utilities.migration_utils import get_cutover_value
from utilities.mtv_migration import (
    create_plan_resource,
    get_network_migration_map,
    get_storage_migration_map,
    wait_for_migration_complate,
)
from utilities.post_migration_checks import PostMigrationChecksMixin
from utilities.resume_conversion import (
    FailedConversionState,
    execute_resume_migration,
    start_migration_and_kill_conversion,
    verify_image_conversion_failed,
    verify_pvcs_bound,
    verify_resumed_vm_uses_preserved_pvcs,
    verify_resume_skipped_disk_copy,
)
from utilities.utils import populate_vm_ids

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

    from libs.base_provider import BaseProvider
    from libs.forklift_inventory import ForkliftInventory
    from libs.providers.openshift import OCPProvider


# Any: pytest provides the prepared-plan and teardown-store fixtures as dynamic dictionaries.
def _create_resume_storage_map(
    prepared_plan: dict[str, Any],
    fixture_store: dict[str, Any],
    ocp_admin_client: "DynamicClient",
    source_provider: "BaseProvider",
    destination_provider: "OCPProvider",
    source_provider_inventory: "ForkliftInventory",
    target_namespace: str,
) -> StorageMap:
    """Create the StorageMap shared by resume-conversion scenarios.

    Args:
        prepared_plan (dict[str, Any]): Prepared migration plan.
        fixture_store (dict[str, Any]): Fixture store for resource tracking.
        ocp_admin_client (DynamicClient): OpenShift admin client.
        source_provider (BaseProvider): Source provider instance.
        destination_provider (OCPProvider): Destination provider instance.
        source_provider_inventory (ForkliftInventory): Source provider inventory.
        target_namespace (str): Namespace for the StorageMap.

    Returns:
        StorageMap: Created StorageMap resource.
    """
    vm_names = [vm["name"] for vm in prepared_plan["virtual_machines"]]
    return get_storage_migration_map(
        fixture_store=fixture_store,
        source_provider=source_provider,
        destination_provider=destination_provider,
        source_provider_inventory=source_provider_inventory,
        ocp_admin_client=ocp_admin_client,
        target_namespace=target_namespace,
        vms=vm_names,
    )


# Any: pytest provides the prepared-plan and teardown-store fixtures as dynamic dictionaries.
def _create_resume_network_map(
    prepared_plan: dict[str, Any],
    fixture_store: dict[str, Any],
    ocp_admin_client: "DynamicClient",
    source_provider: "BaseProvider",
    destination_provider: "OCPProvider",
    source_provider_inventory: "ForkliftInventory",
    target_namespace: str,
    multus_network_name: dict[str, str],
) -> NetworkMap:
    """Create the NetworkMap shared by resume-conversion scenarios.

    Args:
        prepared_plan (dict[str, Any]): Prepared migration plan.
        fixture_store (dict[str, Any]): Fixture store for resource tracking.
        ocp_admin_client (DynamicClient): OpenShift admin client.
        source_provider (BaseProvider): Source provider instance.
        destination_provider (OCPProvider): Destination provider instance.
        source_provider_inventory (ForkliftInventory): Source provider inventory.
        target_namespace (str): Namespace for the NetworkMap.
        multus_network_name (dict[str, str]): Multus network configuration.

    Returns:
        NetworkMap: Created NetworkMap resource.
    """
    vm_names = [vm["name"] for vm in prepared_plan["virtual_machines"]]
    return get_network_migration_map(
        fixture_store=fixture_store,
        source_provider=source_provider,
        destination_provider=destination_provider,
        source_provider_inventory=source_provider_inventory,
        ocp_admin_client=ocp_admin_client,
        target_namespace=target_namespace,
        multus_network_name=multus_network_name,
        vms=vm_names,
    )


# Any: pytest provides the prepared-plan and teardown-store fixtures as dynamic dictionaries.
def _create_resume_plan(
    prepared_plan: dict[str, Any],
    fixture_store: dict[str, Any],
    ocp_admin_client: "DynamicClient",
    source_provider: "BaseProvider",
    destination_provider: "OCPProvider",
    source_provider_inventory: "ForkliftInventory",
    storage_map: StorageMap,
    network_map: NetworkMap,
    target_namespace: str,
) -> Plan:
    """Create the warm Plan shared by resume-conversion scenarios.

    Args:
        prepared_plan (dict[str, Any]): Prepared migration plan.
        fixture_store (dict[str, Any]): Fixture store for resource tracking.
        ocp_admin_client (DynamicClient): OpenShift admin client.
        source_provider (BaseProvider): Source provider instance.
        destination_provider (OCPProvider): Destination provider instance.
        source_provider_inventory (ForkliftInventory): Source provider inventory.
        storage_map (StorageMap): StorageMap for the Plan.
        network_map (NetworkMap): NetworkMap for the Plan.
        target_namespace (str): Namespace for the Plan.

    Returns:
        Plan: Created warm migration Plan resource.
    """
    populate_vm_ids(plan=prepared_plan, inventory=source_provider_inventory)
    return create_plan_resource(
        ocp_admin_client=ocp_admin_client,
        fixture_store=fixture_store,
        source_provider=source_provider,
        destination_provider=destination_provider,
        storage_map=storage_map,
        network_map=network_map,
        virtual_machines_list=prepared_plan["virtual_machines"],
        target_namespace=target_namespace,
        warm_migration=prepared_plan.get("warm_migration", False),
    )


@pytest.mark.vsphere
@pytest.mark.warm
@pytest.mark.tier1
@pytest.mark.incremental
@pytest.mark.parametrize(
    "class_plan_config",
    [pytest.param(py_config["tests_params"]["test_resume_conversion_warm"])],
    indirect=True,
    ids=["MTV-6203-resume-conversion"],
)
@pytest.mark.usefixtures("precopy_interval_forkliftcontroller", "cleanup_migrated_vms")
class TestResumeConversionWarmMigration(PostMigrationChecksMixin):
    """Verify resumeConversion recovers a warm migration after conversion failure.

    Purpose/Regression:
        Verify that a vSphere warm migration whose virt-v2v conversion process
        fails after disk transfer can resume conversion from preserved PVCs
        without copying the source disks again.

    Prerequisites:
        Register connected vSphere and OpenShift providers. Prepare an isolated,
        disposable, powered-on Linux VM with a guest agent and SSH access. Ensure
        the destination cluster has accessible storage and network mappings,
        supports warm migration and resumeConversion, and grants permission to
        create and inspect Forklift resources and migration pods.

    Test plan:
        1. Confirm the source VM is visible in inventory, then create StorageMap
           and NetworkMap resources for its destination storage and network.
        2. Create a warm Plan for the VM and confirm that the Plan is Ready.
        3. Start the migration, schedule warm cutover, and wait for disk transfer
           to complete and its destination PVCs to become Bound; record each PVC UID.
        4. Terminate the running virt-v2v conversion process and confirm the
           migration fails during ImageConversion while the PVC UIDs remain unchanged.
        5. Create a new Migration for the same Plan with resumeConversion enabled
           and wait for it to succeed using the preserved PVCs.
        6. Confirm the PVC UIDs remain unchanged, DiskTransfer is not repeated,
           and the destination VM powers on with guest-agent and SSH connectivity
           and preserves the expected CPU, memory, disks and network mapping.
        7. Delete the test Plan, migrations, maps, destination VM and PVCs, and
           remove the disposable source VM created for the scenario.

    Expected result:
        The first Migration reports an ImageConversion failure after disk transfer.
        The resume Migration succeeds, reuses the same Bound PVCs, omits a repeated
        DiskTransfer step, and produces a usable destination VM. Diagnose failures
        from the Plan and Migration conditions, VM pipeline, pod logs and PVC UIDs.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan
    failed_conversion_state: FailedConversionState
    check_warm_deep_inspection = True

    def test_create_storagemap(
        self,
        prepared_plan: dict[str, Any],  # Any: dynamic pytest plan configuration.
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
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
            target_namespace (str): Target namespace for migration.
        """
        self.__class__.storage_map = _create_resume_storage_map(
            prepared_plan=prepared_plan,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
        )
        assert self.storage_map, "StorageMap creation failed"

    def test_create_networkmap(
        self,
        prepared_plan: dict[str, Any],  # Any: dynamic pytest plan configuration.
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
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
            target_namespace (str): Target namespace for migration.
            multus_network_name (dict[str, str]): Multus network configuration.
        """
        self.__class__.network_map = _create_resume_network_map(
            prepared_plan=prepared_plan,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            multus_network_name=multus_network_name,
        )
        assert self.network_map, "NetworkMap creation failed"

    def test_create_plan(
        self,
        prepared_plan: dict[str, Any],  # Any: dynamic pytest plan configuration.
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
        ocp_admin_client: "DynamicClient",
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        target_namespace: str,
        source_provider_inventory: "ForkliftInventory",
    ) -> None:
        """Create warm migration Plan CR.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (BaseProvider): Destination provider instance.
            target_namespace (str): Target namespace for migration.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
        """
        self.__class__.plan_resource = _create_resume_plan(
            prepared_plan=prepared_plan,
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            storage_map=self.storage_map,
            network_map=self.network_map,
            target_namespace=target_namespace,
            source_provider_inventory=source_provider_inventory,
        )
        assert self.plan_resource, "Plan creation failed"

    def test_migrate_vms(
        self,
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
    ) -> None:
        """Start warm migration, record PVC UIDs, then kill conversion pod.

        Waits for the DiskTransfer pipeline step to complete, snapshots PVC UIDs
        (baseline for preservation checks), then waits for the virt-v2v pod
        (``forklift.app=virt-v2v``) and kills its processes. Verifies the migration
        fails specifically at the ImageConversion step.

        Args:
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Target namespace for migration.
        """
        di_callback = create_di_capture_callback(plan=self.plan_resource, fixture_store=fixture_store)
        self.__class__.failed_conversion_state = start_migration_and_kill_conversion(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.plan_resource,
            target_namespace=target_namespace,
            cut_over=get_cutover_value(),
            on_status_poll=di_callback,
        )
        with pytest.raises(MigrationPlanExecError, match="ImageConversion"):
            wait_for_migration_complate(plan=self.plan_resource)
        verify_image_conversion_failed(plan=self.plan_resource)

    def test_verify_pvcs_preserved(
        self,
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
    ) -> None:
        """Verify PVCs survived the conversion failure with unchanged UIDs.

        Compares current PVC UIDs against the baseline recorded before the
        conversion pod was killed.

        Args:
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Target namespace for migration.
        """
        post_failure_pvc_uids = verify_pvcs_bound(
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            migration_uid=self.failed_conversion_state.migration_uid,
        )
        assert post_failure_pvc_uids == self.failed_conversion_state.pvc_uids, (
            f"PVC UIDs changed after failure — PVCs were not preserved. "
            f"Before: {self.failed_conversion_state.pvc_uids}, After: {post_failure_pvc_uids}"
        )

    def test_resume_migration(
        self,
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
        ocp_admin_client: "DynamicClient",
        prepared_plan: dict[str, Any],  # Any: dynamic pytest plan configuration.
        target_namespace: str,
    ) -> None:
        """Resume migration after conversion failure.

        Creates a new Migration CR with ``resumeConversion: true``. Forklift
        handles cleanup of the failed conversion pod automatically. The resumed
        migration skips disk copy and re-runs only the conversion phase.
        Verifies PVC UIDs are unchanged (reuse, not recreate) and that the
        resumed pipeline did not re-execute DiskTransfer.

        Args:
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            prepared_plan (dict[str, Any]): The prepared migration plan.
            target_namespace (str): Target namespace for migration.
        """
        execute_resume_migration(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.plan_resource,
            target_namespace=target_namespace,
        )
        resumed_pvc_uids = verify_pvcs_bound(
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            migration_uid=self.failed_conversion_state.migration_uid,
        )
        assert resumed_pvc_uids == self.failed_conversion_state.pvc_uids, (
            f"PVC UIDs changed after resume — PVCs were recreated instead of reused. "
            f"Before: {self.failed_conversion_state.pvc_uids}, Resumed: {resumed_pvc_uids}"
        )
        verify_resumed_vm_uses_preserved_pvcs(
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            vm_name=prepared_plan["virtual_machines"][0]["name"],
            pvc_uids=self.failed_conversion_state.pvc_uids,
        )
        verify_resume_skipped_disk_copy(plan=self.plan_resource)


@pytest.mark.vsphere
@pytest.mark.warm
@pytest.mark.tier1
@pytest.mark.incremental
@pytest.mark.parametrize(
    "class_plan_config",
    [pytest.param(py_config["tests_params"]["test_resume_conversion_warm"])],
    indirect=True,
    ids=["MTV-6205-ineligible-resume"],
)
@pytest.mark.usefixtures("precopy_interval_forkliftcontroller", "cleanup_migrated_vms")
class TestResumeConversionWarmIneligible:
    """Verify resumeConversion rejects a Plan with no failed conversion to resume.

    Purpose/Regression:
        Verify that resumeConversion is rejected when a warm Plan has no previous
        migration failure and therefore has no preserved conversion state or PVCs.

    Prerequisites:
        Register connected vSphere and OpenShift providers. Prepare an isolated,
        disposable, powered-on Linux VM visible in source inventory. Ensure the
        destination cluster has accessible storage and network mappings, supports
        warm migration and resumeConversion, and permits creation and inspection
        of Forklift resources.

    Test plan:
        1. Confirm the source VM is visible in inventory, then create StorageMap
           and NetworkMap resources for its destination storage and network.
        2. Create a warm Plan for the VM and confirm that the Plan is Ready, but
           do not start an initial migration.
        3. Create a Migration for that Plan with resumeConversion enabled and
           observe the resulting Migration and Plan conditions.
        4. Confirm the request does not succeed, then delete the test Migration,
           Plan and maps and remove the disposable source VM.

    Expected result:
        Forklift rejects the resume request because no failed conversion is
        available to resume. Diagnose failures from the Migration and Plan
        conditions and the Forklift controller events/logs.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan

    def test_create_storagemap(
        self,
        prepared_plan: dict[str, Any],  # Any: dynamic pytest plan configuration.
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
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
            destination_provider (OCPProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (str): Target namespace for migration.
        """
        self.__class__.storage_map = _create_resume_storage_map(
            prepared_plan=prepared_plan,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
        )
        assert self.storage_map, "StorageMap creation failed"

    def test_create_networkmap(
        self,
        prepared_plan: dict[str, Any],  # Any: dynamic pytest plan configuration.
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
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
            destination_provider (OCPProvider): Destination provider instance.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
            target_namespace (str): Target namespace for migration.
            multus_network_name (dict[str, str]): Multus network configuration.
        """
        self.__class__.network_map = _create_resume_network_map(
            prepared_plan=prepared_plan,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_provider_inventory=source_provider_inventory,
            ocp_admin_client=ocp_admin_client,
            target_namespace=target_namespace,
            multus_network_name=multus_network_name,
        )
        assert self.network_map, "NetworkMap creation failed"

    def test_create_plan(
        self,
        prepared_plan: dict[str, Any],  # Any: dynamic pytest plan configuration.
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
        ocp_admin_client: "DynamicClient",
        source_provider: "BaseProvider",
        destination_provider: "OCPProvider",
        target_namespace: str,
        source_provider_inventory: "ForkliftInventory",
    ) -> None:
        """Create warm migration Plan CR.

        Args:
            prepared_plan (dict[str, Any]): The prepared migration plan.
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            source_provider (BaseProvider): Source provider instance.
            destination_provider (OCPProvider): Destination provider instance.
            target_namespace (str): Target namespace for migration.
            source_provider_inventory (ForkliftInventory): Source provider inventory.
        """
        self.__class__.plan_resource = _create_resume_plan(
            prepared_plan=prepared_plan,
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            storage_map=self.storage_map,
            network_map=self.network_map,
            target_namespace=target_namespace,
            source_provider_inventory=source_provider_inventory,
        )
        assert self.plan_resource, "Plan creation failed"

    def test_resume_without_prior_failure(
        self,
        fixture_store: dict[str, Any],  # Any: dynamic pytest teardown store.
        ocp_admin_client: "DynamicClient",
        target_namespace: str,
    ) -> None:
        """Verify resumeConversion fails when no migration has run.

        Creates a resume Migration CR for a plan that has never been migrated.
        The resume should fail because there is no prior conversion failure and
        no preserved PVCs to reuse.

        Args:
            fixture_store (dict[str, Any]): Fixture store for resource tracking.
            ocp_admin_client (DynamicClient): OpenShift admin client.
            target_namespace (str): Target namespace for migration.
        """
        with pytest.raises(
            MigrationPlanExecError,
            match="Resume conversion requires VMs with completed disk copy",
        ):
            execute_resume_migration(
                ocp_admin_client=ocp_admin_client,
                fixture_store=fixture_store,
                plan=self.plan_resource,
                target_namespace=target_namespace,
            )
