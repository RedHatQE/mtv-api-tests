"""Reusable post-migration verification mixin providing granular ``test_check_*`` steps."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from utilities.deep_inspection import DI_RESULTS_KEY
from utilities.naming import resolve_destination_vm_name
from utilities.post_migration import (
    MigratedVmRecord,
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

if TYPE_CHECKING:
    from ocp_resources.network_map import NetworkMap
    from ocp_resources.plan import Plan
    from ocp_resources.storage_map import StorageMap

    from libs.base_provider import BaseProvider
    from libs.forklift_inventory import ForkliftInventory
    from libs.providers.openshift import OCPProvider
    from utilities.ssh_utils import SSHConnectionManager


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

    def _get_migrated_vm_records(
        self,
        plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
        source_provider_inventory: ForkliftInventory | None = None,
    ) -> list[MigratedVmRecord]:
        """Return cached migrated VM records for ``plan``, collecting them once per plan.

        Args:
            plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace (OpenShift source only; ``None`` otherwise).
            migrated_vm_records_cache: Per-class-parametrization cache for migrated VM records.
            source_provider_inventory: Optional Forklift inventory for source VM queries.

        Returns:
            Cached ``MigratedVmRecord`` list for the plan.
        """
        cache_key = (
            plan["_vm_target_namespace"],
            tuple(resolve_destination_vm_name(vm) for vm in plan["virtual_machines"]),
        )
        if cache_key not in migrated_vm_records_cache:
            migrated_vm_records_cache[cache_key] = collect_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                source_provider_inventory=source_provider_inventory,
            )
        return migrated_vm_records_cache[cache_key]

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
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify destination power state for migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_power_state(records=records, plan=plan)

    def test_check_multus_network_name_form(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify Multus ``networkName`` formatting on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_multus_network_name_form(
                records=records,
                source_provider=source_provider,
                network_map_resource=network_map,
                plan=plan,
            )

    def test_check_guest_agent(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify guest agent status on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_guest_agent(records=records)

    def test_check_ssh_connectivity(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_provider_data: dict[str, Any],
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        vm_ssh_connections: SSHConnectionManager | None,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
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
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_ssh_connectivity(
                records=records,
                vm_ssh_connections=vm_ssh_connections,
                source_provider_data=source_provider_data,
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
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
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
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_static_ip_preservation(
                records=records,
                plan=plan,
                source_provider=source_provider,
                vm_ssh_connections=vm_ssh_connections,
                source_provider_data=source_provider_data,
                network_map_resource=network_map,
            )

    def test_check_vsphere_nic_name_preservation(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify guest NIC names are preserved on migrated vSphere VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vsphere_nic_name_preservation(
                records=records,
                plan=plan,
                source_provider=source_provider,
                network_map_resource=network_map,
            )

    def test_check_node_placement(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        labeled_worker_node: dict[str, Any],
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify migrated VMs run on the expected labeled worker node.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            labeled_worker_node: Labeled worker node fixture data.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_node_placement(
                records=records,
                plan=plan,
                labeled_worker_node=labeled_worker_node,
            )

    def test_check_labels(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        target_vm_labels: dict[str, Any],
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify target labels are applied to migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            target_vm_labels: Target VM labels fixture data.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_labels(
                records=records,
                plan=plan,
                target_vm_labels=target_vm_labels,
            )

    def test_check_affinity(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify target affinity rules are applied to migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_affinity(records=records, plan=plan)

    def test_check_cpu_features(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify nested virtualization CPU feature policy on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_cpu_features(
                records=records,
                plan=plan,
                source_provider=source_provider,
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
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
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
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_windows_vbs_status(
                records=records,
                plan=plan,
                source_provider=source_provider,
                vm_ssh_connections=vm_ssh_connections,
                source_provider_data=source_provider_data,
            )

    def test_check_cpu(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify destination CPU configuration matches source VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_cpu(records=records, source_provider=source_provider)

    def test_check_memory(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify destination memory configuration matches source VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_memory(records=records, source_provider=source_provider)

    def test_check_network(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify destination network configuration matches source VMs and NetworkMap.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_network(
                records=records,
                source_provider=source_provider,
                network_map_resource=network_map,
            )

    def test_check_storage(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify destination storage and disk counts match source VMs and StorageMap.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_storage(
                records=records,
                source_provider=source_provider,
                storage_map_resource=storage_map,
            )

    def test_check_pvc_names(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify destination PVC names match the plan's PVC name template.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vms_pvc_names(
                records=records,
                plan=plan,
                source_provider=source_provider,
                source_provider_inventory=source_provider_inventory,
            )

    def test_check_vsphere_snapshots(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify source vSphere snapshots remain intact after migration.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vsphere_snapshots(records=records, source_provider=source_provider)

    def test_check_vsphere_serial_preservation(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify vSphere SMBIOS serial preservation on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vsphere_serial_preservation(
                records=records,
                source_provider=source_provider,
                destination_provider=destination_provider,
            )

    def test_check_vsphere_disk_serials(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify vSphere disk serial contract on migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vsphere_disk_serials(
                records=records,
                source_provider=source_provider,
                source_provider_inventory=source_provider_inventory,
            )

    def test_check_vsphere_boot_configuration(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify firmware and SecureBoot configuration on vSphere-migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vsphere_boot_configuration(records=records, source_provider=source_provider)

    def test_check_vsphere_disconnected_nic_state(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify disconnected NIC link state on vSphere-migrated VMs.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_vsphere_disconnected_nic_state(records=records, source_provider=source_provider)

    def test_check_rhv_false_vm_power_off(
        self,
        prepared_plan: dict[str, Any],
        source_provider: BaseProvider,
        destination_provider: OCPProvider,
        source_provider_data: dict[str, Any],
        source_vms_namespace: str | None,
        source_provider_inventory: ForkliftInventory,
        migrated_vm_records_cache: dict[tuple[str, tuple[str, ...]], list[MigratedVmRecord]],
    ) -> None:
        """Verify RHV source VMs did not power off unexpectedly during migration.

        Args:
            prepared_plan: Prepared migration plan configuration.
            source_provider: Source provider instance.
            destination_provider: Destination OpenShift provider instance.
            source_provider_data: Source provider configuration data.
            source_vms_namespace: Source VMs namespace, or ``None``.
            source_provider_inventory: Forklift inventory for source VM queries.
            migrated_vm_records_cache: Per-class cache for collected migrated VM records.
        """
        self._ensure_vms_migrated()
        for plan, _storage_map, _network_map, _plan_resource in self._get_plan_targets(prepared_plan):
            records = self._get_migrated_vm_records(
                plan=plan,
                source_provider=source_provider,
                destination_provider=destination_provider,
                source_vms_namespace=source_vms_namespace,
                migrated_vm_records_cache=migrated_vm_records_cache,
                source_provider_inventory=source_provider_inventory,
            )
            verify_rhv_false_vm_power_off(
                records=records,
                source_provider=source_provider,
                source_provider_data=source_provider_data,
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
        for plan, _storage_map, _network_map, plan_resource in self._get_plan_targets(prepared_plan):
            verify_vsphere_warm_deep_inspection(
                plan_resource=plan_resource,
                plan=plan,
                source_provider=source_provider,
                di_results=di_results,
            )
