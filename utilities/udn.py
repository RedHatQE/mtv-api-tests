"""Helpers for creating a UDN (User-Defined Network) primary-network target namespace."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from ocp_resources.namespace import Namespace
from ocp_resources.user_defined_network import Layer2UserDefinedNetwork
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from utilities.post_migration import _run_per_vm_check, get_nic_by_mac
from utilities.resources import STANDARD_NAMESPACE_LABELS, create_and_store_resource

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

    from utilities.post_migration import MigratedVmRecord

# OVN-Kubernetes label marking a namespace's primary network as a UserDefinedNetwork.
# Forklift only checks the label's presence (pkg/apis/forklift/v1beta1/plan.go), not its value.
_UDN_PRIMARY_NAMESPACE_LABEL = "k8s.ovn.org/primary-user-defined-network"
# Both ready conditions below are set immediately on creation in practice; this just bounds the
# wait against a cluster that's slow to reconcile the UserDefinedNetwork.
_UDN_NETWORK_READY_TIMEOUT = 120
# The guest agent turns AgentConnected=True before it reports per-interface ipAddresses;
# a check reading the VMI right after can race ahead of them (observed as an empty list on
# a fast boot). cnv_vm.vmi is a fresh API read on every access, so retry until the expected
# static IPs appear before asserting.
_UDN_GUEST_AGENT_IP_TIMEOUT = 300
_UDN_GUEST_AGENT_IP_RETRY = 10
# ocp_resources' own UserDefinedNetwork.wait_for_network_ready() waits for a "NetworkReady"
# condition this cluster's OVN-Kubernetes version never reports (confirmed against OCP 5.0.1 /
# CNV 5.0.0): the real conditions it sets, both True immediately on creation, are these two.
_UDN_READY_CONDITIONS = ("NetworkCreated", "NetworkAllocationSucceeded")
# Private range confirmed clear of this cluster's pod/service/join networks (10.128.0.0/14,
# 172.30.0.0/16, 100.64.0.0/16, per every manual UDN verification in MTV-3000/MTV-6060).
_UDN_SUBNET_BASE = "192.168"
# Without this, the generated NetworkAttachmentDefinition has no "allowPersistentIPs" key
# (confirmed live: ovn-kubernetes only sets it when layer2.ipam.lifecycle == "Persistent",
# pkg/clustermanager/userdefinednetwork/template/net-attach-def-template.go), and
# kubevirt-ipam-controller's pod-mutating webhook no-ops the entire static-IP-request flow
# when that key is absent (pkg/ipamclaimswebhook/podmutator.go) — OVN-K then assigns a plain
# dynamic IP regardless of Forklift's network.kubevirt.io/addresses annotation.
_UDN_PERSISTENT_IPAM = {"lifecycle": "Persistent"}


def _udn_layer2_subnet(namespace_name: str) -> str:
    """Derive a /24 UDN subnet from the namespace name.

    Keeps every subnet inside the known-clear 192.168.0.0/16 range while varying the third
    octet per namespace, so namespaces created in the same or concurrent runs never reuse the
    same subnet.

    Args:
        namespace_name (str): Name of the namespace the subnet is scoped to.

    Returns:
        str: A /24 CIDR unique to this namespace name.
    """
    third_octet = hashlib.sha256(namespace_name.encode()).digest()[0]
    return f"{_UDN_SUBNET_BASE}.{third_octet}.0/24"


def create_udn_target_namespace(
    fixture_store: dict[str, Any],
    ocp_admin_client: "DynamicClient",
    namespace_name: str,
    subnet: str | None = None,
) -> str:
    """Create a namespace with a primary Layer2 UserDefinedNetwork.

    Args:
        fixture_store (dict[str, Any]): Fixture store for resource tracking and teardown.
        ocp_admin_client (DynamicClient): OpenShift admin client.
        namespace_name (str): Name of the namespace to create.
        subnet (str | None): Explicit /24 CIDR for the UDN's Layer2 subnet. Required when a
            VM's static IP must be preserved on the UDN (Forklift's UdnStaticIPs validator
            checks the static IP falls inside this subnet); omit to derive a unique subnet
            from namespace_name for scenarios with no static IP to match. Also controls
            whether the UDN is created with persistent IPAM (see _UDN_PERSISTENT_IPAM): only
            a static-IP scenario needs it, so a namespace created without an explicit subnet
            gets ordinary (non-persistent) IPAM.

    Returns:
        str: The created namespace's name.
    """
    namespace = create_and_store_resource(
        fixture_store=fixture_store,
        resource=Namespace,
        client=ocp_admin_client,
        name=namespace_name,
        label={**STANDARD_NAMESPACE_LABELS, _UDN_PRIMARY_NAMESPACE_LABEL: ""},
    )
    namespace.wait_for_status(status=namespace.Status.ACTIVE)

    udn_network = create_and_store_resource(
        fixture_store=fixture_store,
        resource=Layer2UserDefinedNetwork,
        client=ocp_admin_client,
        name=f"{namespace_name}-primary",
        namespace=namespace_name,
        role="Primary",
        subnets=[subnet or _udn_layer2_subnet(namespace_name)],
        ipam=_UDN_PERSISTENT_IPAM if subnet else None,
    )
    for condition in _UDN_READY_CONDITIONS:
        udn_network.wait_for_condition(
            condition=condition,
            status=udn_network.Condition.Status.TRUE,
            timeout=_UDN_NETWORK_READY_TIMEOUT,
        )

    return namespace.name


def _find_pod_mapped_interface(destination_vm: dict[str, Any]) -> dict[str, Any]:
    """Return the VM spec interface mapped to the pod (UDN) network, by name.

    Finds it by name (networks[].pod) rather than assuming it is interfaces[0]: a VM
    with a non-pod-mapped NIC listed first (e.g. a static-IP NIC deliberately mapped to
    pod while another NIC stays on Multus) would otherwise check the wrong interface.

    Args:
        destination_vm (dict[str, Any]): Destination VM info with provider_vm_api.

    Returns:
        dict[str, Any]: The interface spec entry mapped to the pod network.

    Raises:
        ValueError: If no pod-type network exists, or no interface references it.
    """
    vm_spec = destination_vm["provider_vm_api"].instance.spec.template.spec
    networks = vm_spec.networks or []
    # network.get("pod", False), not "in": matches the established pattern (same truthy
    # check used by vm_dict() itself, libs/providers/openshift.py:449) for distinguishing
    # a pod-type network from a multus one on these dynamic-client-wrapped resource fields.
    pod_network_names = {network["name"] for network in networks if network.get("pod", False)}
    if not pod_network_names:
        raise ValueError(f"VM '{destination_vm['name']}': no pod-type network found in spec")

    interfaces = vm_spec.domain.devices.interfaces or []
    pod_interfaces = [interface for interface in interfaces if interface["name"] in pod_network_names]
    if not pod_interfaces:
        raise ValueError(f"VM '{destination_vm['name']}': no interface matches the pod-type network")
    return pod_interfaces[0]


def _check_udn_static_ip_via_guest_agent(
    vm: dict[str, Any],
    destination_vm: dict[str, Any],
    source_vm_data: dict[str, Any],
) -> None:
    """Verify static IP preservation using the guest-agent-reported interface IPs.

    A VM bound to a primary UDN (l2bridge binding) cannot be reached via virtctl
    ssh/port-forward — a documented OpenShift Virtualization platform limitation, not
    a suite gap. The guest-agent-reported IPs (virtio-serial channel, unaffected by UDN
    routing) are read instead of logging into the guest over SSH.

    Scoped to the pod-mapped interface only: a VM can have other static-IP NICs mapped to
    ordinary Multus NADs (an already-proven preservation mechanism predating UDN, not what
    FEATURE_STATIC_UDN_IP_ADDRESSES is about) — checking those here would assert on a
    feature this function has no business verifying.

    Reads the full ipAddresses list for the interface (not the single first-IP ipAddress
    field get_nic_by_mac's "ip" key exposes) because a single NIC can carry more than one
    static IP (confirmed on mtv-feature-rhel9-multi-nics's VMMCDP101: two addresses).

    Args:
        vm (dict[str, Any]): Plan configuration of the VM being validated.
        destination_vm (dict[str, Any]): Destination VM info with provider_vm_api.
        source_vm_data (dict[str, Any]): Source VM data with the VM's configured static IP(s).

    Raises:
        ValueError: If no static IP interface is found in source VM data, the pod-mapped
            interface has no static IP configured on the source, or destination_vm has no
            provider_vm_api.
        AssertionError: If a source static IP is missing from the destination interface's
            guest-agent-reported ipAddresses.
    """
    pod_mapped_mac = _find_pod_mapped_interface(destination_vm)["macAddress"]
    expected_ips_by_mac: dict[str, set[str]] = {}
    for interface in source_vm_data.get("network_interfaces", []):
        for ip_config in interface.get("ip_addresses", []):
            if ip_config.get("is_static_ip") is True:
                expected_ips_by_mac.setdefault(interface["macAddress"], set()).add(ip_config["ip_address"])
    if not expected_ips_by_mac:
        raise ValueError(f"VM '{vm['name']}': no static IP interfaces found in source VM data")

    # get_nic_by_mac does case/separator-insensitive matching; reused here (via a throwaway
    # "nics" list) to find the pod-mapped MAC's expected IPs without reimplementing that.
    expected_interfaces = [{"macAddress": mac, "ips": ips} for mac, ips in expected_ips_by_mac.items()]
    expected_ips = get_nic_by_mac(nics=expected_interfaces, mac_address=pod_mapped_mac)["ips"]

    cnv_vm = destination_vm.get("provider_vm_api")
    if cnv_vm is None:
        raise ValueError(f"destination_vm '{destination_vm.get('name')}' has no provider_vm_api")
    # Forklift's UDN-static-IP injection (hasUDN && PreserveStaticIPs, vsphere/builder.go) writes
    # the requested static IP(s) into this annotation on the VM template before OVN-K assigns
    # anything. Surfacing its raw value distinguishes "Forklift never requested this IP"
    # (annotation absent/empty) from "Forklift requested it but OVN-K assigned something else
    # anyway" (annotation present but guest-agent disagrees) on an assertion failure below.
    # `.annotations` is None (not {}) when the template has none at all, per the dynamic
    # client's handling of absent fields — guard before .get() rather than assume it's present.
    annotations = cnv_vm.instance.spec.template.metadata.annotations or {}
    static_udn_ip_annotation = annotations.get("network.kubevirt.io/addresses")

    def _reported_pod_interface_ips() -> set[str]:
        destination_interfaces = [
            {"macAddress": interface["mac"], "ipAddresses": interface.get("ipAddresses", [])}
            for interface in cnv_vm.vmi.interfaces
        ]
        return set(get_nic_by_mac(nics=destination_interfaces, mac_address=pod_mapped_mac)["ipAddresses"])

    reported_ips: set[str] = set()
    sampler_last_error: str | None = None
    try:
        for reported_ips in TimeoutSampler(
            wait_timeout=_UDN_GUEST_AGENT_IP_TIMEOUT,
            sleep=_UDN_GUEST_AGENT_IP_RETRY,
            func=_reported_pod_interface_ips,
        ):
            if expected_ips <= reported_ips:
                break
    except TimeoutExpiredError as exc:
        # Surface the last exception the sampler retried through (API errors, MAC-not-yet-
        # reported ValueError) — otherwise the assert below would show only an empty set.
        sampler_last_error = repr(exc.last_exp) if exc.last_exp else None

    missing_ips = expected_ips - reported_ips
    assert not missing_ips, (
        f"VM '{destination_vm['name']}': static IP(s) {sorted(missing_ips)} missing from guest-agent-reported "
        f"addresses {sorted(reported_ips)} on interface (MAC {pod_mapped_mac}). "
        f"network.kubevirt.io/addresses annotation on the VM template: {static_udn_ip_annotation!r}. "
        f"Sampler last error: {sampler_last_error!r}"
    )


def _check_vm_udn_network_binding(destination_vm: dict[str, Any]) -> None:
    """Verify the migrated VM's pod-mapped interface uses the UDN-specific l2bridge binding.

    A plain pod network uses the "masquerade" binding; Forklift only selects "l2bridge"
    when the destination namespace's pod network resolves to a primary UserDefinedNetwork.
    This distinguishes a migration that genuinely used the UDN from one that silently
    fell back to the default pod network while still reporting a pod-type destination.
    """
    binding_name = _find_pod_mapped_interface(destination_vm).get("binding", {}).get("name")
    assert binding_name == "l2bridge", (
        f"VM '{destination_vm['name']}': expected UDN interface binding 'l2bridge', got {binding_name!r}"
    )


def verify_vms_udn_network_binding(records: list["MigratedVmRecord"]) -> None:
    """Verify every migrated VM's pod-mapped interface uses the UDN l2bridge binding.

    Args:
        records (list[MigratedVmRecord]): Collected migrated VM records.
    """
    _run_per_vm_check(
        records=records,
        check_name="check_vm_udn_network_binding",
        check_fn=lambda record: _check_vm_udn_network_binding(destination_vm=record.destination_vm),
    )


def verify_vms_udn_static_ip(records: list["MigratedVmRecord"]) -> None:
    """Verify static IP preservation on the pod-mapped (UDN) interface for every migrated VM.

    Scoped to the pod-mapped interface only: a VM can have other static-IP NICs mapped to
    ordinary Multus NADs (a separate, already-proven preservation mechanism unrelated to UDN)
    — checking those here would fail on a feature this function isn't exercising.

    Args:
        records (list[MigratedVmRecord]): Collected migrated VM records.
    """
    _run_per_vm_check(
        records=records,
        check_name="check_udn_static_ip",
        check_fn=lambda record: _check_udn_static_ip_via_guest_agent(
            vm=record.vm_config,
            destination_vm=record.destination_vm,
            source_vm_data=record.source_vm_data,
        ),
    )
