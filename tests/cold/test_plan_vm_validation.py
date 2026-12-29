from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from ocp_resources.migration import Migration
from ocp_resources.network_map import NetworkMap
from ocp_resources.plan import Plan
from ocp_resources.storage_map import StorageMap
from pytest_testconfig import config as py_config

from utilities.mtv_migration import (
    create_migration_resource,
    create_plan_resource,
    get_network_migration_map,
    get_storage_migration_map,
    wait_for_resource_reconciled,
)
from utilities.utils import populate_vm_ids

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

    from libs.base_provider import BaseProvider
    from libs.forklift_inventory import ForkliftInventory
    from libs.providers.openshift import OCPProvider

_PREFERENCE_NOT_FOUND_TYPE = "VMPreferenceNotFound"
_PREFERENCE_NOT_FOUND_MESSAGE = "Preference was not found in the target namespace or as a cluster resource."
_INSTANCE_TYPE_NOT_FOUND_TYPE = "VMInstanceTypeNotFound"
_INSTANCE_TYPE_NOT_FOUND_MESSAGE = "Instance type was not found in the target namespace or as a cluster resource."
_PLAN_NOT_READY_TYPE = "PlanNotReady"
_PLAN_NOT_READY_MESSAGE = "The `plan` does not have Ready condition."
_CRITICAL_CATEGORY = "Critical"
_NOT_FOUND_REASON = "NotFound"
_RECONCILE_TIMEOUT_SECONDS = 120


# Any: Kubernetes CR status conditions are external dicts whose value shapes are not statically typed.
def _find_condition(conditions: list[dict[str, Any]], condition_type: str) -> dict[str, Any] | None:
    """Return the first condition matching ``condition_type``, or ``None``.

    Args:
        conditions: Condition dicts from a Plan or Migration status.
        condition_type: Exact condition ``type`` value to look up.

    Returns:
        The matching condition dict, or ``None`` if absent.
    """
    for condition in conditions:
        if condition.get("type") == condition_type:
            return condition
    return None


# Any: Kubernetes CR status conditions are external dicts whose value shapes are not statically typed.
def _has_true_condition(
    conditions: list[dict[str, Any]],
    condition_type: str,
    status: str = Plan.Condition.Status.TRUE,
) -> bool:
    """Return whether ``conditions`` contains ``condition_type`` with the expected ``True`` status.

    Args:
        conditions: Condition dicts from a Plan or Migration status.
        condition_type: Exact condition ``type`` value to check.
        status: Expected condition status string (defaults to ``Plan.Condition.Status.TRUE``).

    Returns:
        ``True`` if the condition is present with ``status`` equal to the expected value.
    """
    condition = _find_condition(conditions=conditions, condition_type=condition_type)
    return condition is not None and condition.get("status") == status


class NonexistentVmResourcePlanValidationBase:
    """Shared 5-step negative Plan validation workflow for missing per-VM references.

    Subclasses parametrize the scenario (preference vs. instance type) and carry the
    per-scenario test plan. Each subclass is a separate pytest class collector, so an
    incremental failure in one scenario cannot xfail the other's steps.
    """

    _vm_config_key: ClassVar[str]
    _vm_spec_key: ClassVar[str]
    _expected_condition_type: ClassVar[str]
    _expected_condition_message: ClassVar[str]

    storage_map: StorageMap
    network_map: NetworkMap
    plan_resource: Plan
    migration_resource: Migration

    # Any: test-config and fixture payloads are heterogeneous dicts whose value shapes are not statically known.
    def test_create_storagemap(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: DynamicClient,
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_provider_inventory: ForkliftInventory,
        target_namespace: str,
    ) -> None:
        """Create the StorageMap for the source VM.

        Args:
            prepared_plan: Plan configuration with the source VM.
            fixture_store: Fixture store for resource tracking and cleanup.
            ocp_admin_client: OpenShift admin client.
            source_provider: Registered vSphere source provider.
            destination_provider: OpenShift destination provider.
            source_provider_inventory: Forklift inventory for the source VM.
            target_namespace: Namespace for migration resources.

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
        assert self.__class__.storage_map, "StorageMap creation failed"

    def test_create_networkmap(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: DynamicClient,
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_provider_inventory: ForkliftInventory,
        target_namespace: str,
        multus_network_name: dict[str, str],
    ) -> None:
        """Create the NetworkMap for the source VM.

        Args:
            prepared_plan: Plan configuration with the source VM.
            fixture_store: Fixture store for resource tracking and cleanup.
            ocp_admin_client: OpenShift admin client.
            source_provider: Registered vSphere source provider.
            destination_provider: OpenShift destination provider.
            source_provider_inventory: Forklift inventory for the source VM.
            target_namespace: Namespace for migration resources.
            multus_network_name: Multus network name for network mapping.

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
        assert self.__class__.network_map, "NetworkMap creation failed"

    def test_create_plan(
        self,
        prepared_plan: dict[str, Any],
        fixture_store: dict[str, Any],
        ocp_admin_client: DynamicClient,
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        target_namespace: str,
        source_provider_inventory: ForkliftInventory,
    ) -> None:
        """Create the cold Plan with a non-existent per-VM resource reference without waiting for Ready.

        Args:
            prepared_plan: Plan configuration with the source VM and non-existent resource reference.
            fixture_store: Fixture store for resource tracking and cleanup.
            ocp_admin_client: OpenShift admin client.
            source_provider: Registered vSphere source provider.
            destination_provider: OpenShift destination provider.
            target_namespace: Namespace for migration resources.
            source_provider_inventory: Forklift inventory for the source VM.

        Raises:
            AssertionError: If Plan creation fails or the expected ``spec.vms[0]`` field is missing.
        """
        populate_vm_ids(prepared_plan, source_provider_inventory)
        self.__class__.plan_resource = create_plan_resource(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            source_provider=source_provider,
            destination_provider=destination_provider,
            storage_map=self.__class__.storage_map,
            network_map=self.__class__.network_map,
            virtual_machines_list=prepared_plan["virtual_machines"],
            target_namespace=target_namespace,
            warm_migration=prepared_plan["warm_migration"],
            wait_for_ready=False,
        )
        assert self.__class__.plan_resource, "Plan creation failed"

        expected_value = prepared_plan["virtual_machines"][0][self._vm_config_key]
        actual_value = self.__class__.plan_resource.instance.spec.vms[0].get(self._vm_spec_key)
        assert actual_value == expected_value, (
            f"Plan spec.vms[0].{self._vm_spec_key} is '{actual_value}', expected '{expected_value}'"
        )

    def test_verify_plan_validation_error(
        self,
        prepared_plan: dict[str, Any],
    ) -> None:
        """Verify Forklift rejects the Plan with the expected critical NotFound condition.

        Args:
            prepared_plan: Plan configuration containing the expected VM name and invalid value.

        Raises:
            AssertionError: If the Plan becomes Ready or lacks the expected validation condition.
        """
        plan_status = wait_for_resource_reconciled(
            resource=self.__class__.plan_resource,
            timeout=_RECONCILE_TIMEOUT_SECONDS,
        )
        conditions: list[dict[str, Any]] = plan_status.get("conditions") or []

        assert not _has_true_condition(conditions=conditions, condition_type=Plan.Condition.READY), (
            f"Plan '{self.__class__.plan_resource.name}' unexpectedly reached Ready=True: {conditions}"
        )

        validation_condition = _find_condition(conditions=conditions, condition_type=self._expected_condition_type)
        assert validation_condition is not None, (
            f"Expected '{self._expected_condition_type}' condition on Plan '{self.__class__.plan_resource.name}', "
            f"found: {conditions}"
        )
        assert validation_condition.get("category") == _CRITICAL_CATEGORY, (
            f"Expected category '{_CRITICAL_CATEGORY}', found: {validation_condition}"
        )
        assert validation_condition.get("reason") == _NOT_FOUND_REASON, (
            f"Expected reason '{_NOT_FOUND_REASON}', found: {validation_condition}"
        )
        assert validation_condition.get("status") == Plan.Condition.Status.TRUE, (
            f"Expected status '{Plan.Condition.Status.TRUE}', found: {validation_condition}"
        )
        assert validation_condition.get("message") == self._expected_condition_message, (
            f"Expected message '{self._expected_condition_message}', found: {validation_condition}"
        )

        expected_vm_name = prepared_plan["virtual_machines"][0]["name"]
        expected_value = prepared_plan["virtual_machines"][0][self._vm_config_key]
        condition_items: list[str] = validation_condition.get("items") or []
        assert any(expected_vm_name in str(item) and expected_value in str(item) for item in condition_items), (
            f"Expected '{self._expected_condition_type}' items to reference VM '{expected_vm_name}' "
            f"and {self._vm_spec_key} '{expected_value}', found: {condition_items}"
        )

    @pytest.mark.usefixtures("class_plan_config")
    def test_verify_migration_start_blocked(
        self,
        fixture_store: dict[str, Any],
        ocp_admin_client: DynamicClient,
        target_namespace: str,
    ) -> None:
        """Verify creating a Migration CR for the non-ready Plan is blocked with PlanNotReady.

        Negative plan-validation exemption from the positive no-migration plan-readiness
        pattern: creating the Migration CR here does not execute a VM migration; it proves
        Forklift's Migration reconciler refuses to start a Plan that failed validation.

        Args:
            fixture_store: Fixture store for resource tracking and cleanup.
            ocp_admin_client: OpenShift admin client.
            target_namespace: Namespace for migration resources.

        Raises:
            AssertionError: If the Migration CR lacks PlanNotReady or reports Ready/Running/started.
        """
        self.__class__.migration_resource = create_migration_resource(
            ocp_admin_client=ocp_admin_client,
            fixture_store=fixture_store,
            plan=self.__class__.plan_resource,
            target_namespace=target_namespace,
        )
        assert self.__class__.migration_resource, "Migration creation failed"

        migration_status = wait_for_resource_reconciled(
            resource=self.__class__.migration_resource,
            timeout=_RECONCILE_TIMEOUT_SECONDS,
        )
        conditions: list[dict[str, Any]] = migration_status.get("conditions") or []

        plan_not_ready = _find_condition(conditions=conditions, condition_type=_PLAN_NOT_READY_TYPE)
        assert plan_not_ready is not None, (
            f"Expected '{_PLAN_NOT_READY_TYPE}' condition on Migration '{self.__class__.migration_resource.name}', "
            f"found: {conditions}"
        )
        assert plan_not_ready.get("category") == _CRITICAL_CATEGORY, (
            f"Expected category '{_CRITICAL_CATEGORY}', found: {plan_not_ready}"
        )
        assert plan_not_ready.get("reason") == _NOT_FOUND_REASON, (
            f"Expected reason '{_NOT_FOUND_REASON}', found: {plan_not_ready}"
        )
        assert plan_not_ready.get("status") == Migration.Condition.Status.TRUE, (
            f"Expected status '{Migration.Condition.Status.TRUE}', found: {plan_not_ready}"
        )
        assert plan_not_ready.get("message") == _PLAN_NOT_READY_MESSAGE, (
            f"Expected message '{_PLAN_NOT_READY_MESSAGE}', found: {plan_not_ready}"
        )
        assert not _has_true_condition(
            conditions=conditions,
            condition_type=Migration.Condition.READY,
            status=Migration.Condition.Status.TRUE,
        ), f"Migration '{self.__class__.migration_resource.name}' unexpectedly reported Ready=True: {conditions}"
        assert not _has_true_condition(
            conditions=conditions,
            condition_type=Migration.Status.RUNNING,
            status=Migration.Condition.Status.TRUE,
        ), f"Migration '{self.__class__.migration_resource.name}' unexpectedly reported Running=True: {conditions}"
        assert migration_status.get("started") is None, (
            f"Migration '{self.__class__.migration_resource.name}' unexpectedly set status.started: "
            f"{migration_status.get('started')}"
        )


@pytest.mark.vsphere
@pytest.mark.tier1
@pytest.mark.incremental
@pytest.mark.usefixtures("mtv_version_checker")
@pytest.mark.min_mtv_version("5.1.0")
@pytest.mark.parametrize(
    "class_plan_config",
    [pytest.param(py_config["tests_params"]["test_nonexistent_vm_preference_plan_validation"])],
    indirect=True,
    ids=["MTV-5589-nonexistent-vm-preference"],
)
class TestNonexistentVmPreferencePlanValidation(NonexistentVmResourcePlanValidationBase):
    """A Plan referencing a non-existent per-VM preference must fail Plan validation and block migration start (MTV-5589).

    Purpose/Regression:
        Validates MTV-5589 Plan-level preference checks: when a Plan sets
        ``spec.vms[].preference`` to a name that does not exist as a
        ``VirtualMachinePreference`` in the target namespace or as a
        ``VirtualMachineClusterPreference``, Forklift must fail fast during
        Plan validation by reporting a critical ``VMPreferenceNotFound``
        condition and withholding the ``Ready`` condition, rather than letting
        a migration start and fail later at VM creation. The failure is
        induced by configuring a non-existent preference name on the VM entry
        in the Plan spec.

    Prerequisites:
        Register and connect a vSphere source provider and an OpenShift
        destination provider with MTV 5.1 or later installed (per-VM
        preference validation requires MTV >= 5.1). Prepare accessible
        destination storage and network, and ensure permission to create
        StorageMap, NetworkMap, Plan, and Migration resources in an isolated
        target namespace. Use any existing Linux VM on the vSphere source
        visible in Forklift inventory; the VM is not cloned, altered, or
        migrated. Verify that the chosen preference name (for example
        ``nonexistent-pref-5589``) does not exist as a
        ``VirtualMachinePreference`` in the target namespace or as a
        ``VirtualMachineClusterPreference`` on the destination cluster.

    Test plan:
        1. Confirm the source VM is visible in Forklift inventory and create
           a StorageMap covering the VM's disks in the target namespace.
           Verify the StorageMap is created.
        2. Create a NetworkMap covering the VM's networks in the target
           namespace. Verify the NetworkMap is created.
        3. Create a cold Plan for the VM referencing the StorageMap and
           NetworkMap, with ``spec.vms[0].preference`` set to a non-existent
           preference name (for example ``nonexistent-pref-5589``). Verify the
           Plan is created and ``spec.vms[0].preference`` stores the
           configured name.
        4. Wait up to 120 seconds for Forklift to reconcile the Plan
           (``status.observedGeneration == metadata.generation``). Verify the
           Plan has no ``Ready=True`` condition and reports a
           ``VMPreferenceNotFound`` condition with ``category: Critical``,
           ``reason: NotFound``, ``status: "True"``,
           ``message: "Preference was not found in the target namespace or as a cluster resource."``,
           and an ``items`` entry referencing the VM and the configured preference name.
        5. Create a Migration CR referencing the non-ready Plan and wait up
           to 120 seconds for reconciliation
           (``status.observedGeneration == metadata.generation``). Verify the
           Migration CR reports a ``PlanNotReady`` condition with
           ``category: Critical``, ``reason: NotFound``, ``status: "True"``,
           and ``message: "The `plan` does not have Ready condition."``, has
           neither ``Ready=True`` nor ``Running=True``, and leaves
           ``status.started`` unset. Delete the Migration, Plan, NetworkMap,
           and StorageMap resources after verification.

    Expected result:
        The reconciled Plan is not Ready and surfaces the critical
        ``VMPreferenceNotFound`` condition naming the missing preference, and
        the Migration CR is blocked with ``PlanNotReady`` without starting. On
        failure, inspect the Plan's ``metadata.generation``,
        ``status.observedGeneration``, ``spec.vms[].preference``, and
        ``status.conditions``; inspect the Migration CR's ``status.conditions``
        and ``status.started``; and check ``VirtualMachinePreference`` in the
        target namespace and cluster-scoped ``VirtualMachineClusterPreference``
        resources for an unexpected name collision.
    """

    _vm_config_key = "preference"
    _vm_spec_key = "preference"
    _expected_condition_type = _PREFERENCE_NOT_FOUND_TYPE
    _expected_condition_message = _PREFERENCE_NOT_FOUND_MESSAGE


@pytest.mark.vsphere
@pytest.mark.tier1
@pytest.mark.incremental
@pytest.mark.usefixtures("mtv_version_checker")
@pytest.mark.min_mtv_version("5.1.0")
@pytest.mark.parametrize(
    "class_plan_config",
    [pytest.param(py_config["tests_params"]["test_nonexistent_vm_instance_type_plan_validation"])],
    indirect=True,
    ids=["MTV-8143-nonexistent-vm-instance-type"],
)
class TestNonexistentVmInstanceTypePlanValidation(NonexistentVmResourcePlanValidationBase):
    """A Plan referencing a non-existent per-VM instance type must fail Plan validation and block migration start (MTV-8143).

    Purpose/Regression:
        Validates MTV-8143 Plan-level instance type checks: when a Plan sets
        ``spec.vms[].instanceType`` to a name that does not exist as a
        ``VirtualMachineInstancetype`` in the target namespace or as a
        ``VirtualMachineClusterInstancetype``, Forklift must fail fast during
        Plan validation by reporting a critical ``VMInstanceTypeNotFound``
        condition and withholding the ``Ready`` condition, rather than letting
        a migration start and fail later at VM creation. The failure is
        induced by configuring a non-existent instance type name on the VM
        entry in the Plan spec.

    Prerequisites:
        Register and connect a vSphere source provider and an OpenShift
        destination provider with MTV 5.1 or later installed (per-VM instance
        type validation requires MTV >= 5.1). Prepare accessible destination
        storage and network, and ensure permission to create StorageMap,
        NetworkMap, Plan, and Migration resources in an isolated target
        namespace. Use any existing Linux VM on the vSphere source visible in
        Forklift inventory; the VM is not cloned, altered, or migrated. Verify
        that the chosen instance type name (for example
        ``nonexistent-instancetype-8143``) does not exist as a
        ``VirtualMachineInstancetype`` in the target namespace or as a
        ``VirtualMachineClusterInstancetype`` on the destination cluster.

    Test plan:
        1. Confirm the source VM is visible in Forklift inventory and create
           a StorageMap covering the VM's disks in the target namespace.
           Verify the StorageMap is created.
        2. Create a NetworkMap covering the VM's networks in the target
           namespace. Verify the NetworkMap is created.
        3. Create a cold Plan for the VM referencing the StorageMap and
           NetworkMap, with ``spec.vms[0].instanceType`` set to a non-existent
           instance type name (for example ``nonexistent-instancetype-8143``).
           Verify the Plan is created and ``spec.vms[0].instanceType`` stores
           the configured name.
        4. Wait up to 120 seconds for Forklift to reconcile the Plan
           (``status.observedGeneration == metadata.generation``). Verify the
           Plan has no ``Ready=True`` condition and reports a
           ``VMInstanceTypeNotFound`` condition with ``category: Critical``,
           ``reason: NotFound``, ``status: "True"``,
           ``message: "Instance type was not found in the target namespace or as a cluster resource."``,
           and an ``items`` entry referencing the VM and the configured
           instance type name.
        5. Create a Migration CR referencing the non-ready Plan and wait up
           to 120 seconds for reconciliation
           (``status.observedGeneration == metadata.generation``). Verify the
           Migration CR reports a ``PlanNotReady`` condition with
           ``category: Critical``, ``reason: NotFound``, ``status: "True"``,
           and ``message: "The `plan` does not have Ready condition."``, has
           neither ``Ready=True`` nor ``Running=True``, and leaves
           ``status.started`` unset. Delete the Migration, Plan, NetworkMap,
           and StorageMap resources after verification.

    Expected result:
        The reconciled Plan is not Ready and surfaces the critical
        ``VMInstanceTypeNotFound`` condition naming the missing instance type,
        and the Migration CR is blocked with ``PlanNotReady`` without starting.
        On failure, inspect the Plan's ``metadata.generation``,
        ``status.observedGeneration``, ``spec.vms[].instanceType``, and
        ``status.conditions``; inspect the Migration CR's ``status.conditions``
        and ``status.started``; and check ``VirtualMachineInstancetype`` in
        the target namespace and cluster-scoped
        ``VirtualMachineClusterInstancetype`` resources for an unexpected name
        collision.
    """

    _vm_config_key = "instance_type"
    _vm_spec_key = "instanceType"
    _expected_condition_type = _INSTANCE_TYPE_NOT_FOUND_TYPE
    _expected_condition_message = _INSTANCE_TYPE_NOT_FOUND_MESSAGE
