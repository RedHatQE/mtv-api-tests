"""Reusable post-migration verification mixin and collection-time check helpers."""

from __future__ import annotations

from collections.abc import Callable
from itertools import groupby
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from kubernetes.dynamic.exceptions import ApiException

from libs.base_provider import _PROVIDER_TEST_MARKERS
from libs.providers.registry import is_post_migration_check_applicable_for_provider
from utilities.deep_inspection import DI_RESULTS_KEY
from utilities.naming import resolve_destination_vm_name
from utilities.post_migration import (
    MigratedVmRecord,
    MigratedVmRecordsCache,
    collect_migrated_vm_records,
    verify_provider_ssl_configuration,
    verify_rhv_false_vm_power_off,
    verify_vms_affinity,
    verify_vms_cpu,
    verify_vms_cpu_features,
    verify_vms_guest_agent,
    verify_vms_labels,
    verify_vms_memory,
    verify_vms_multus_network_name_form,
    verify_vms_network,
    verify_vms_node_placement,
    verify_vms_power_state,
    verify_vms_pvc_names,
    verify_vms_ssh_connectivity,
    verify_vms_static_ip_preservation,
    verify_vms_storage,
    verify_vsphere_boot_configuration,
    verify_vsphere_disconnected_nic_state,
    verify_vsphere_disk_serials,
    verify_vsphere_nic_name_preservation,
    verify_vsphere_serial_preservation,
    verify_vsphere_snapshots,
    verify_vsphere_warm_deep_inspection,
    verify_windows_vbs_status,
)
from utilities.pytest_utils import resolve_item_plan_config

if TYPE_CHECKING:
    from ocp_resources.network_map import NetworkMap
    from ocp_resources.plan import Plan
    from ocp_resources.storage_map import StorageMap

    from libs.base_provider import BaseProvider
    from libs.forklift_inventory import ForkliftInventory
    from libs.providers.openshift import OCPProvider
    from utilities.ssh_utils import SSHConnectionManager

# Shared PostMigrationChecksMixin method names in their canonical post-migration execution order.
POST_MIGRATION_CHECK_METHOD_NAMES: tuple[str, ...] = (
    "test_check_provider_ssl",
    "test_check_power_state",
    "test_check_multus_network_name_form",
    "test_check_guest_agent",
    "test_check_ssh_connectivity",
    "test_check_static_ip_preservation",
    "test_check_vsphere_nic_name_preservation",
    "test_check_node_placement",
    "test_check_labels",
    "test_check_affinity",
    "test_check_cpu_features",
    "test_check_windows_vbs_status",
    "test_check_cpu",
    "test_check_memory",
    "test_check_network",
    "test_check_storage",
    "test_check_pvc_names",
    "test_check_vsphere_snapshots",
    "test_check_vsphere_serial_preservation",
    "test_check_vsphere_disk_serials",
    "test_check_vsphere_boot_configuration",
    "test_check_vsphere_disconnected_nic_state",
    "test_check_rhv_false_vm_power_off",
    "test_check_vsphere_warm_deep_inspection",
)
_POST_MIGRATION_CHECK_METHOD_ORDER: dict[str, int] = {
    name: idx for idx, name in enumerate(POST_MIGRATION_CHECK_METHOD_NAMES)
}

# Plan-option checks deselected when an item has no single class_plan_config (dual-plan
# copy-offload classes use prepared_plan_1/prepared_plan_2 for cold vSphere plans with
# guest_agent and none of these optional plan features).
_PLAN_OPTION_ONLY_CHECKS: frozenset[str] = frozenset({
    "test_check_node_placement",
    "test_check_labels",
    "test_check_affinity",
    "test_check_pvc_names",
    "test_check_network_name_template",
    "test_check_cpu_features",
    "test_check_windows_vbs_status",
    "test_check_static_ip_preservation",
    "test_check_vsphere_nic_name_preservation",
    "test_check_vsphere_disconnected_nic_state",
    "test_check_vsphere_warm_deep_inspection",
})


def item_originalname(item: pytest.Item) -> str:
    """Return a collected item's unparametrized method or function name.

    Args:
        item (pytest.Item): Collected pytest test item.

    Returns:
        str: ``item.originalname`` for Python function items, or ``item.name`` otherwise.
    """
    return item.originalname if isinstance(item, pytest.Function) else item.name


def order_post_migration_checks(items: list[pytest.Item]) -> None:
    """Order post-migration check methods after setup and migration steps within each class.

    Pytest collects inherited base-class (``PostMigrationChecksMixin``) methods in reverse-MRO
    order before subclass methods. This helper reorders consecutive items per ``item.parent``
    while preserving class order across the test suite:

    1. Non-``test_check_*`` methods in definition order (setup, migration, verify steps).
    2. Subclass ``test_check_xcopy*`` methods in definition order.
    3. Shared mixin ``test_check_*`` methods in ``POST_MIGRATION_CHECK_METHOD_NAMES`` order.
    4. Remaining subclass ``test_check_*`` methods in definition order.

    Args:
        items (list[pytest.Item]): Collected pytest items modified in place.
    """
    reordered: list[pytest.Item] = []
    for _, group in groupby(items, key=lambda item: item.parent):
        non_checks: list[pytest.Item] = []
        xcopy_checks: list[pytest.Item] = []
        mixin_checks: list[pytest.Item] = []
        subclass_checks: list[pytest.Item] = []

        for item in group:
            name = item_originalname(item=item)
            if not name.startswith("test_check_"):
                non_checks.append(item)
            elif name.startswith("test_check_xcopy"):
                xcopy_checks.append(item)
            elif name in _POST_MIGRATION_CHECK_METHOD_ORDER:
                mixin_checks.append(item)
            else:
                subclass_checks.append(item)

        mixin_checks.sort(key=lambda item: _POST_MIGRATION_CHECK_METHOD_ORDER[item_originalname(item=item)])
        reordered.extend(non_checks)
        reordered.extend(xcopy_checks)
        reordered.extend(mixin_checks)
        reordered.extend(subclass_checks)

    items[:] = reordered


def _is_check_applicable_for_plan(
    check_name: str,
    plan: dict[str, Any] | None,
    item_cls: type[Any] | None = None,
) -> bool:
    """Return whether a post-migration check applies to the resolved plan configuration.

    Args:
        check_name (str): Unparametrized ``test_check_*`` method name.
        plan (dict[str, Any] | None): Plan configuration resolved from ``tests_params``, or ``None``
            for dual-plan classes without a single ``class_plan_config``; values are ``Any`` because
            ``tests_params`` entries are heterogeneous user-defined configs.
        item_cls (type[Any] | None): Test class owning the collected item, or ``None`` for module-level items.

    Returns:
        bool: ``True`` if the check should remain collected for this plan, ``False`` to deselect it.
    """
    if plan is None:
        return check_name not in _PLAN_OPTION_ONLY_CHECKS

    vms: list[dict[str, Any]] = plan["virtual_machines"]

    if check_name == "test_check_node_placement":
        return "target_node_selector" in plan and bool(plan["target_node_selector"])
    if check_name == "test_check_labels":
        return "target_labels" in plan and bool(plan["target_labels"])
    if check_name == "test_check_affinity":
        return "target_affinity" in plan and bool(plan["target_affinity"])
    if check_name == "test_check_pvc_names":
        return "pvc_name_template" in plan and bool(plan["pvc_name_template"])
    if check_name == "test_check_network_name_template":
        return "network_name_template" in plan and bool(plan["network_name_template"])
    if check_name == "test_check_cpu_features":
        return "enable_nested_virtualization" in plan and plan["enable_nested_virtualization"] is False
    if check_name == "test_check_windows_vbs_status":
        if "enable_nested_virtualization" not in plan or plan["enable_nested_virtualization"] is not False:
            return False
        # Keep when any VM is explicitly Windows or has unknown OS at collection time;
        # deselect only when authoritative config marks every VM as non-Windows.
        return any("win_os" not in vm or vm["win_os"] is not False for vm in vms)
    if check_name == "test_check_ssh_connectivity":
        return "target_power_state" not in plan or plan["target_power_state"] != "off"
    if check_name in ("test_check_static_ip_preservation", "test_check_vsphere_nic_name_preservation"):
        return bool(plan.get("preserve_static_ips", False))
    if check_name == "test_check_vsphere_disconnected_nic_state":
        return any(vm.get("add_nic", False) and vm["add_nic_start_connected"] is False for vm in vms)
    if check_name == "test_check_vsphere_warm_deep_inspection":
        return bool(plan.get("warm_migration", False)) and bool(getattr(item_cls, "check_warm_deep_inspection", False))
    if check_name == "test_check_guest_agent":
        return any(vm.get("guest_agent", False) for vm in vms)
    if check_name in ("test_check_cpu", "test_check_memory"):
        return not (vms and all("instance_type" in vm and bool(vm["instance_type"]) for vm in vms))

    return True


def _infer_dry_run_provider_type(item: pytest.Item) -> str | None:
    """Infer provider type in dry-run mode when an item carries a single provider marker.

    Args:
        item (pytest.Item): Collected pytest test item.

    Returns:
        str | None: Provider type when uniquely identified by markers, otherwise ``None``.
    """
    matched = [provider_type for provider_type, marker in _PROVIDER_TEST_MARKERS.items() if marker in item.keywords]
    return matched[0] if len(matched) == 1 else None


def deselect_inapplicable_post_migration_checks(
    config: pytest.Config,
    items: list[pytest.Item],
    source_provider_type: str | None,
) -> None:
    """Deselect ``test_check_*`` items inapplicable to the plan or source provider.

    Runs in both normal and dry-run modes so ``--collect-only`` and ``--setup-plan`` stay clean
    and never request fixtures for checks that cannot apply. Provider-specific applicability is
    delegated to concrete provider classes via ``libs.providers.registry``.

    Args:
        config (pytest.Config): Pytest configuration object used to emit ``pytest_deselected``.
        items (list[pytest.Item]): Collected pytest items filtered in place.
        source_provider_type (str | None): Configured source provider type, or ``None`` in dry-run.
    """
    kept: list[pytest.Item] = []
    deselected: list[pytest.Item] = []

    for item in items:
        check_name = item_originalname(item=item)
        if not check_name.startswith("test_check_"):
            kept.append(item)
            continue

        plan = resolve_item_plan_config(item=item)
        effective_provider_type = (
            source_provider_type if source_provider_type is not None else _infer_dry_run_provider_type(item=item)
        )
        if _is_check_applicable_for_plan(
            check_name=check_name, plan=plan, item_cls=getattr(item, "cls", None)
        ) and is_post_migration_check_applicable_for_provider(
            check_name=check_name, provider_type=effective_provider_type
        ):
            kept.append(item)
        else:
            deselected.append(item)

    if deselected:
        items[:] = kept
        config.hook.pytest_deselected(items=deselected)


class PostMigrationChecksMixin:
    """Mixin adding granular post-migration ``test_check_*`` methods to migration test classes.

    Subclasses expose ``storage_map``, ``network_map``, and optionally ``plan_resource``,
    ``should_check_vms``, and ``check_warm_deep_inspection`` on the class. Source and
    destination VM dictionaries are collected once per plan and cached per class
    parametrization via the ``migrated_vm_records_cache`` fixture.
    """

    storage_map: StorageMap
    network_map: NetworkMap
    check_warm_deep_inspection: ClassVar[bool] = False
    guest_agent_timeout: ClassVar[int | None] = None

    def _ensure_vms_migrated(self) -> None:
        """Skip post-migration checks when a prior hook failed before VM migration."""
        if not getattr(self.__class__, "should_check_vms", True):
            pytest.skip("Skipping VM checks - hook failed before VM migration")

    def _get_plan_targets(
        self,
        prepared_plan: dict[str, Any],
    ) -> list[tuple[dict[str, Any], StorageMap, NetworkMap, Plan | None]]:
        """Return ``(plan, storage_map, network_map, plan_resource)`` targets to validate.

        Subclasses running multiple plans can override this method to validate every plan.

        Args:
            prepared_plan: Prepared migration plan configuration fixture.

        Returns:
            List of ``(plan, storage_map, network_map, plan_resource)`` tuples.
        """
        return [(prepared_plan, self.storage_map, self.network_map, getattr(self, "plan_resource", None))]

    def _run_for_plan_targets(
        self,
        prepared_plan: dict[str, Any],
        check_fn: Callable[[dict[str, Any], StorageMap, NetworkMap, Plan | None], None],
    ) -> None:
        """Run a check callback across all plan targets, collecting assertion failures per target.

        Args:
            prepared_plan: Prepared migration plan configuration fixture.
            check_fn: Per-target validation callback.

        Raises:
            AssertionError: When one or more plan targets fail the check.
        """
        targets = self._get_plan_targets(prepared_plan)
        if len(targets) == 1:
            plan, storage_map, network_map, plan_resource = targets[0]
            check_fn(plan, storage_map, network_map, plan_resource)
            return

        failures: list[str] = []
        for idx, (plan, storage_map, network_map, plan_resource) in enumerate(targets, start=1):
            try:
                check_fn(plan, storage_map, network_map, plan_resource)
            except (AssertionError, ValueError, ApiException) as err:
                plan_label = plan_resource.name if plan_resource is not None else f"plan_{idx}"
                failures.append(f"{plan_label}: {err}")

        if failures:
            raise AssertionError("; ".join(failures))

    def _get_migrated_vm_records(
        self,
        plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        migrated_vm_records_cache: MigratedVmRecordsCache,
        source_provider_inventory: ForkliftInventory | None = None,
    ) -> list[MigratedVmRecord]:
        """Return cached migrated VM records for ``plan``, collecting them once per plan.

        Caches collection failures as ``None`` so sibling ``test_check_*`` methods fail fast
        instead of repeating multi-minute boot and guest-agent waits.

        Args:
            plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace (OpenShift source only; ``None`` otherwise).
            migrated_vm_records_cache: Per-class-parametrization cache for migrated VM records.
            source_provider_inventory: Optional Forklift inventory for source VM queries.

        Returns:
            Cached ``MigratedVmRecord`` list for the plan.

        Raises:
            ValueError: If record collection already failed for this plan in an earlier check.
        """
        vm_namespace = plan["_vm_target_namespace"]
        vm_identities = tuple((vm["name"], resolve_destination_vm_name(vm)) for vm in plan["virtual_machines"])
        cache_key = (id(plan), vm_namespace, vm_identities)
        if cache_key in migrated_vm_records_cache:
            cached_records = migrated_vm_records_cache[cache_key]
            if cached_records is None:
                destination_names = [dest_name for _src_name, dest_name in vm_identities]
                raise ValueError(
                    f"Migrated VM record collection already failed for namespace '{vm_namespace}' "
                    f"VMs {destination_names}; see the first test_check_* failure for details."
                )
            return cached_records

        # Pre-populate None before collecting so any exception prevents sibling test_check_*
        # methods from repeating slow destination VM start/wait timeouts.
        migrated_vm_records_cache[cache_key] = None
        records = collect_migrated_vm_records(
            plan=plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            guest_agent_timeout=self.guest_agent_timeout,
        )
        migrated_vm_records_cache[cache_key] = records
        return records

    def _run_records_check(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
        check_fn: Callable[[list[MigratedVmRecord], dict[str, Any], StorageMap, NetworkMap, Plan | None], None],
    ) -> None:
        """Collect or reuse records per plan target and invoke ``check_fn``.

        Args:
            prepared_plan: Prepared migration plan configuration fixture.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
            check_fn: Validation callback receiving ``(records, plan, storage_map, network_map, plan_resource)``.
        """
        self._ensure_vms_migrated()
        self._run_for_plan_targets(
            prepared_plan=prepared_plan,
            check_fn=lambda plan, storage_map, network_map, plan_resource: check_fn(
                self._get_migrated_vm_records(
                    plan=plan,
                    source_provider=source_provider,
                    destination_provider=destination_provider,
                    source_vms_namespace=source_vms_namespace,
                    migrated_vm_records_cache=migrated_vm_records_cache,
                    source_provider_inventory=source_provider_inventory,
                ),
                plan,
                storage_map,
                network_map,
                plan_resource,
            ),
        )

    def test_check_provider_ssl(self, source_provider: BaseProvider) -> None:
        """Verify source provider SSL configuration matches global config.

        Args:
            source_provider: Source provider instance.
        """
        self._ensure_vms_migrated()
        verify_provider_ssl_configuration(source_provider=source_provider)

    def test_check_power_state(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify destination power state for migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, plan_resource: verify_vms_power_state(
                records=records,
                target_power_state=plan_resource.target_power_state if plan_resource is not None else None,
            ),
        )

    def test_check_multus_network_name_form(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify Multus ``networkName`` formatting on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, plan, _sm, network_map, _pr: verify_vms_multus_network_name_form(
                records=records,
                source_provider=source_provider,
                network_map_resource=network_map,
                plan=plan,
            ),
        )

    def test_check_guest_agent(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify guest agent status on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_guest_agent(records=records),
        )

    def test_check_ssh_connectivity(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_provider_data: dict[str, Any],
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        vm_ssh_connections: SSHConnectionManager | None,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify SSH connectivity to powered-on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_provider_data: Source provider configuration data.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            vm_ssh_connections: SSH connection manager, or ``None``.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_ssh_connectivity(
                records=records,
                vm_ssh_connections=vm_ssh_connections,
                source_provider_data=source_provider_data,
            ),
        )

    def test_check_static_ip_preservation(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_provider_data: dict[str, Any],
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        vm_ssh_connections: SSHConnectionManager | None,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify static IP preservation on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_provider_data: Source provider configuration data.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            vm_ssh_connections: SSH connection manager, or ``None``.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, plan, _sm, network_map, _pr: verify_vms_static_ip_preservation(
                records=records,
                plan=plan,
                source_provider=source_provider,
                vm_ssh_connections=vm_ssh_connections,
                source_provider_data=source_provider_data,
                network_map_resource=network_map,
            ),
        )

    def test_check_vsphere_nic_name_preservation(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify guest NIC names are preserved on migrated vSphere VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, plan, _sm, network_map, _pr: verify_vsphere_nic_name_preservation(
                records=records,
                plan=plan,
                source_provider=source_provider,
                network_map_resource=network_map,
            ),
        )

    def test_check_node_placement(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        labeled_worker_node: dict[str, Any],
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify migrated VMs run on the expected labeled worker node.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            labeled_worker_node: Labeled worker node fixture data.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_node_placement(
                records=records,
                labeled_worker_node=labeled_worker_node,
            ),
        )

    def test_check_labels(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        target_vm_labels: dict[str, Any],
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify target labels are applied to migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            target_vm_labels: Target VM labels fixture data.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_labels(
                records=records,
                target_vm_labels=target_vm_labels,
            ),
        )

    def test_check_affinity(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify target affinity rules are applied to migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, plan, _sm, _nm, _pr: verify_vms_affinity(records=records, plan=plan),
        )

    def test_check_cpu_features(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify nested virtualization CPU feature policy on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_cpu_features(
                records=records,
                source_provider=source_provider,
            ),
        )

    def test_check_windows_vbs_status(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_provider_data: dict[str, Any],
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        vm_ssh_connections: SSHConnectionManager | None,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify Windows VBS status when nested virtualization is disabled.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_provider_data: Source provider configuration data.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            vm_ssh_connections: SSH connection manager, or ``None``.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_windows_vbs_status(
                records=records,
                source_provider=source_provider,
                vm_ssh_connections=vm_ssh_connections,
                source_provider_data=source_provider_data,
            ),
        )

    def test_check_cpu(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify destination CPU configuration matches source VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_cpu(
                records=records, source_provider=source_provider
            ),
        )

    def test_check_memory(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify destination memory configuration matches source VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vms_memory(
                records=records, source_provider=source_provider
            ),
        )

    def test_check_network(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify destination network configuration matches source VMs and NetworkMap.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, network_map, _pr: verify_vms_network(
                records=records,
                source_provider=source_provider,
                network_map_resource=network_map,
            ),
        )

    def test_check_storage(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify destination storage and disk counts match source VMs and StorageMap.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, storage_map, _nm, _pr: verify_vms_storage(
                records=records,
                source_provider=source_provider,
                storage_map_resource=storage_map,
            ),
        )

    def test_check_pvc_names(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify destination PVC names match the plan's PVC name template.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, plan, _sm, _nm, _pr: verify_vms_pvc_names(
                records=records,
                plan=plan,
                source_provider=source_provider,
                source_provider_inventory=source_provider_inventory,
            ),
        )

    def test_check_vsphere_snapshots(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify source vSphere snapshots remain intact after migration.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vsphere_snapshots(
                records=records, source_provider=source_provider
            ),
        )

    def test_check_vsphere_serial_preservation(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify vSphere SMBIOS serial preservation on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vsphere_serial_preservation(
                records=records,
                source_provider=source_provider,
                destination_provider=destination_provider,
            ),
        )

    def test_check_vsphere_disk_serials(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify vSphere disk serial contract on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vsphere_disk_serials(
                records=records,
                source_provider=source_provider,
                source_provider_inventory=source_provider_inventory,
            ),
        )

    def test_check_vsphere_boot_configuration(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify firmware and SecureBoot configuration on vSphere-migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vsphere_boot_configuration(
                records=records, source_provider=source_provider
            ),
        )

    def test_check_vsphere_disconnected_nic_state(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify disconnected NIC link state on vSphere-migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_vsphere_disconnected_nic_state(
                records=records, source_provider=source_provider
            ),
        )

    def test_check_rhv_false_vm_power_off(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: MigratedVmRecordsCache,
    ) -> None:
        """Verify RHV source VMs did not power off unexpectedly during migration.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-parametrization cache for collected migrated VM records.
        """
        self._run_records_check(
            prepared_plan=prepared_plan,
            source_provider=source_provider,
            destination_provider=destination_provider,
            source_vms_namespace=source_vms_namespace,
            source_provider_inventory=source_provider_inventory,
            migrated_vm_records_cache=migrated_vm_records_cache,
            check_fn=lambda records, _plan, _sm, _nm, _pr: verify_rhv_false_vm_power_off(
                records=records,
                source_provider=source_provider,
            ),
        )

    def test_check_vsphere_warm_deep_inspection(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        fixture_store: dict[str, Any],
    ) -> None:
        """Verify Deep Inspection results for warm vSphere migrations.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            fixture_store: Session fixture store holding captured DI results.
        """
        self._ensure_vms_migrated()
        di_results = fixture_store.get(DI_RESULTS_KEY)
        self._run_for_plan_targets(
            prepared_plan=prepared_plan,
            check_fn=lambda plan, _sm, _nm, plan_resource: verify_vsphere_warm_deep_inspection(
                plan_resource=plan_resource,
                plan=plan,
                source_provider=source_provider,
                di_results=di_results,
            ),
        )
