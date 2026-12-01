from __future__ import annotations

import copy
from time import sleep
from typing import TYPE_CHECKING, Any, ClassVar, Self

import humanfriendly
from kubernetes.client.exceptions import ApiException
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.provider import Provider
from ocp_resources.resource import NotFoundError, Resource
from ocp_resources.virtual_machine import VirtualMachine
from simple_logger.logger import get_logger
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from exceptions.exceptions import InvalidVMNameError, VmNotFoundError
from libs.base_provider import BaseProvider
from utilities.naming import sanitize_kubernetes_name, truncate_resource_name
from utilities.ssh_utils import VMSSHConnection, create_vm_ssh_connection

if TYPE_CHECKING:
    from libs.forklift_inventory import ForkliftInventory

LOGGER = get_logger(__name__)

# A destination VM reports transitional printable statuses (Starting, Stopping, Provisioning,
# Migrating) that are not failures, so both the power-state read and the start verdict wait for a
# terminal status instead of trusting a single sample. 300s mirrors the slow-booting copy-offload
# VMs that already start with an explicit timeout=300.
_VM_STABLE_STATE_TIMEOUT_SECONDS: int = 120
_VM_RUNNING_TIMEOUT_SECONDS: int = 300
_VM_STATUS_POLL_SECONDS: int = 5


def _wait_for_printable_status(
    cnv_vm: VirtualMachine,
    statuses: tuple[str, ...],
    timeout: int,
) -> str | None:
    """Wait for a destination VM to reach one of the expected printable statuses.

    ``VirtualMachine.printable_status`` reads ``instance.status``, and ``instance`` is a property
    that re-fetches the VM on every access, so each sample is already a fresh cluster read — no
    explicit ``get()`` is needed.

    Args:
        cnv_vm (VirtualMachine): Destination VM to poll.
        statuses (tuple[str, ...]): Printable statuses that end the wait.
        timeout (int): Maximum time in seconds to keep polling.

    Returns:
        str | None: The last observed printable status, or None when the VM reported none. When
            the status never matched, this is the value to report, not the first sample.
    """
    last_status: str | None = None
    try:
        for status in TimeoutSampler(
            wait_timeout=timeout,
            sleep=_VM_STATUS_POLL_SECONDS,
            func=lambda: cnv_vm.printable_status,
        ):
            last_status = status
            if status in statuses:
                return status
    except TimeoutExpiredError:
        return last_status

    return last_status


class OCPProvider(BaseProvider):
    EXCLUDED_POST_MIGRATION_CHECKS: ClassVar[frozenset[str]] = frozenset({
        "test_check_multus_network_name_form",
        "test_check_network",
        "test_check_cpu_features",
        "test_check_windows_vbs_status",
    })

    def __init__(self, ocp_resource: Provider | None = None, **kwargs: Any) -> None:
        super().__init__(ocp_resource=ocp_resource, **kwargs)
        self.type = Provider.ProviderType.OPENSHIFT
        # Namespace holding the CNV source VMs created by create_source_cnv_vms();
        # set by the prepared_plan fixture before any VM lookup. Concurrent sessions
        # create identically-named VMs in their own namespaces, so lookups must be
        # scoped to this namespace.
        self.source_vms_namespace: str = ""

    def connect(self) -> Self:
        return self

    def disconnect(self) -> None:
        LOGGER.info("Disconnecting from OCPProvider source provider")
        pass

    @property
    def test(self) -> bool:
        if not self.ocp_resource:
            raise ValueError("Missing `ocp_resource`")

        return bool(self.ocp_resource.exists)

    def supports_skip_clone(self) -> bool:
        """Whether this provider supports skipping the cloning phase.

        OpenShift source VMs are always freshly created by create_source_cnv_vms()
        with a name suffix — there are no pre-existing VMs to reuse — so skip_clone
        is not a meaningful mode for this provider.

        Returns:
            bool: Always False.
        """
        return False

    def wait_for_cnv_vm_guest_agent(self, vm_dict: dict[str, Any], timeout: int = 301) -> bool:
        """
        Wait until the guest agent is Reporting OK Status and return True
        Return False if guest agent is not reporting OK
        """
        status: dict[str, Any] = {}
        conditions: list[dict[str, Any]] = []
        vm_resource = vm_dict.get("provider_vm_api")
        if not vm_resource:
            LOGGER.error(f"VM {vm_dict.get('name')} does not have provider_vm_api")
            return False

        vmi = vm_resource.vmi
        self.log.info(f"Wait until guest agent is active on {vmi.name}")
        sampler = TimeoutSampler(wait_timeout=timeout, sleep=1, func=lambda: vmi.instance)
        try:
            for sample in sampler:
                status = sample.get("status", {})
                conditions = status.get("conditions", {})

                agent_status = [
                    condition
                    for condition in conditions
                    if condition.get("type") == "AgentConnected" and condition.get("status") == "True"
                ]
                if agent_status:
                    return True

        except TimeoutExpiredError:
            self.log.error(
                f"Guest agent is not installed or not active on {vmi.name}. Last status {status}. Last condition: {conditions}"
            )
            return False

        return True

    @staticmethod
    def get_ip_by_mac_address(mac_address: str, vm: VirtualMachine) -> str:
        it_num = 30
        while not vm.vmi.interfaces and it_num > 0:
            sleep(5)
            it_num = it_num - 1

        interfaces = [interface["ipAddress"] for interface in vm.vmi.interfaces if interface["mac"] == mac_address]
        if interfaces:
            return interfaces[0]

        return ""

    @staticmethod
    def start_vm(vm_api: VirtualMachine) -> None:
        if not vm_api.ready:
            try:
                vm_api.start(wait=True)
            except ApiException as exp:
                # 409 means the VM already started
                if exp.status != 409:
                    raise

    @staticmethod
    def stop_vm(vm_api: VirtualMachine) -> None:
        if vm_api.ready:
            vm_api.stop(vmi_delete_timeout=600, wait=True)

    @staticmethod
    def is_vm_powered_on(vm_api: VirtualMachine) -> bool:
        """Check whether a VM is currently powered on.

        Args:
            vm_api (VirtualMachine): The VM to check

        Returns:
            bool: True if the VM is ready (running), False otherwise
        """
        return bool(vm_api.ready)

    def get_vm_by_name(
        self,
        query: str,
        vm_name_suffix: str = "",
        clone_vm: bool = False,
        session_uuid: str = "",
        clone_options: dict[str, Any] | None = None,
    ) -> VirtualMachine:
        """Look up an existing CNV VirtualMachine by name.

        Source VMs for OpenShift providers are created up-front by create_source_cnv_vms()
        (name = query + vm_name_suffix, truncated by create_and_store_resource()); cloning does
        not apply, so clone_vm, session_uuid and clone_options are accepted for signature
        compatibility with other providers and ignored.

        Args:
            query: Base VM name.
            vm_name_suffix: Suffix appended to the base name at VM creation.
            clone_vm: Ignored (the VM already exists).
            session_uuid: Ignored (the VM already exists).
            clone_options: Ignored (the VM already exists).

        Returns:
            VirtualMachine: The existing CNV VirtualMachine.

        Raises:
            VmNotFoundError: If no VirtualMachine with the resolved name exists in the
                source VMs namespace.
            ValueError: If `ocp_resource` is not set or `source_vms_namespace` was not
                set by the fixture flow.
        """
        if not self.ocp_resource:
            raise ValueError("Missing `ocp_resource`")

        if not self.source_vms_namespace:
            raise ValueError(
                "source_vms_namespace is not set; the prepared_plan fixture must set it before OCPProvider VM lookup"
            )

        # Same truncation rule as create_and_store_resource() so the lookup always
        # matches the created VM name. Constructing the resource with name + namespace
        # scopes it to this session's source VMs: identically-named VMs in other
        # sessions' namespaces can never be selected.
        vm_name = truncate_resource_name(name=f"{query}{vm_name_suffix}")
        vm = VirtualMachine(
            client=self.ocp_resource.client,
            name=vm_name,
            namespace=self.source_vms_namespace,
        )
        if not vm.exists:
            raise VmNotFoundError(f"VM '{vm_name}' not found in namespace '{self.source_vms_namespace}'")
        return vm

    def vm_dict(
        self, *, wait_for_guest_agent: bool = False, guest_agent_timeout: int = 301, **kwargs: Any
    ) -> dict[str, Any]:
        """
        Create a dict for a single vm holding the Network Interface details, Disks and Storage, etc.

        Args:
            wait_for_guest_agent (bool): Whether to wait for the guest agent to be ready.
            guest_agent_timeout (int): Timeout in seconds to wait for the guest agent.
            **kwargs: Additional arguments (e.g., name, namespace, source, vm_name_suffix).

        Returns:
            dict[str, Any]: VM information dictionary.

        Raises:
            ValueError: If `ocp_resource` is not set, VM fails to start,
                or secureBoot is missing from an EFI VM's firmware config.
            InvalidVMNameError: If destination VM name fails Kubernetes validation.
        """
        if not self.ocp_resource:
            raise ValueError("Missing `ocp_resource`")

        dynamic_client = self.ocp_resource.client
        _source = kwargs.get("source", False)

        cnv_vm_name = f"{kwargs['name']}{kwargs.get('vm_name_suffix', '')}"

        if _source:
            # Source VMs are created by create_and_store_resource(), which truncates long
            # names to the Kubernetes limit keeping the trailing characters. Apply the same
            # rule here so the lookup always matches the created VM, and the actual (truncated)
            # name flows into the plan via the returned vm info.
            cnv_vm_name = truncate_resource_name(name=cnv_vm_name)

        # For destination VMs, sanitize the name to match Kubernetes naming conventions
        # The MTV operator converts source VM names (which may have capitals and underscores)
        # to valid Kubernetes resource names (lowercase, hyphens instead of underscores)
        original_name = cnv_vm_name
        if not _source:
            try:
                cnv_vm_name = sanitize_kubernetes_name(cnv_vm_name)
            except InvalidVMNameError:
                LOGGER.error(
                    f"Failed to sanitize VM name for Kubernetes lookup. original_name='{original_name}', namespace='{kwargs.get('namespace')}'"
                )
                raise

            if original_name != cnv_vm_name:
                LOGGER.info(
                    "Sanitized VM name for Kubernetes lookup: '%s' -> '%s'",
                    original_name,
                    cnv_vm_name,
                )
        cnv_vm_namespace = kwargs["namespace"]

        result_vm_info = copy.deepcopy(self.VIRTUAL_MACHINE_TEMPLATE)
        result_vm_info["provider_type"] = Resource.ProviderType.OPENSHIFT
        result_vm_info["name"] = cnv_vm_name

        cnv_vm = VirtualMachine(
            client=dynamic_client,
            name=cnv_vm_name,
            namespace=cnv_vm_namespace,
            ensure_exists=True,
        )

        result_vm_info["provider_vm_api"] = cnv_vm
        result_vm_info["id"] = cnv_vm.instance.metadata.uid

        # Wait for VM to reach stable state before recording power state. Transitional states
        # (Starting, Stopping, Provisioning, Migrating) would record the wrong power state.
        stable_status = _wait_for_printable_status(
            cnv_vm=cnv_vm,
            statuses=(cnv_vm.Status.RUNNING, cnv_vm.Status.STOPPED),
            timeout=_VM_STABLE_STATE_TIMEOUT_SECONDS,
        )
        if stable_status not in (cnv_vm.Status.RUNNING, cnv_vm.Status.STOPPED):
            LOGGER.warning(
                f"VM {cnv_vm_name} did not reach a stable state within {_VM_STABLE_STATE_TIMEOUT_SECONDS}s. "
                f"Last state: '{stable_status}'"
            )

        # Only a confirmed terminal reading may be recorded: "off" drives the restore path at the
        # end of this function, so a VM that never left a transitional status in time must stay
        # unresolved (None) instead of being recorded as off and then stopped after it boots.
        if stable_status == cnv_vm.Status.RUNNING:
            result_vm_info["power_state"] = "on"
        elif stable_status == cnv_vm.Status.STOPPED:
            result_vm_info["power_state"] = "off"
        else:
            result_vm_info["power_state"] = None

        # Serial number (from firmware) - for serial preservation verification
        domain: dict[str, Any] = cnv_vm.instance.spec.template.spec.domain

        firmware_spec: dict[str, Any] | None = domain.get("firmware")
        result_vm_info["serial"] = firmware_spec.get("serial") if firmware_spec else None
        # Firmware configuration — boot type, secure boot, TPM
        firmware_info: dict[str, Any] = {}

        devices: dict[str, Any] = domain.get("devices", {})
        tpm_config: dict[str, Any] | None = devices.get("tpm")
        # KubeVirt adds empty tpm: {} even for VMs without TPM; only persistent=true indicates actual TPM
        firmware_info["tpm_present"] = bool(tpm_config.get("persistent")) if tpm_config else False

        bootloader: dict[str, Any] | None = firmware_spec.get("bootloader") if firmware_spec else None
        efi_config: dict[str, Any] | None = bootloader.get("efi") if bootloader else None

        if efi_config:
            firmware_info["boot_firmware"] = "efi"
            secure_boot: bool | None = efi_config.get("secureBoot")
            if secure_boot is None:
                raise ValueError(f"secureBoot not found in EFI config for VM '{cnv_vm_name}'")
            firmware_info["secure_boot"] = secure_boot
        else:
            firmware_info["boot_firmware"] = "bios"
            firmware_info["secure_boot"] = False

        result_vm_info["firmware"] = firmware_info

        # Extract template once to avoid duplicate attribute access
        template = cnv_vm.instance.spec.template

        # VM labels - from template.metadata.labels (VMI template)
        template_metadata: dict[str, Any] = template.metadata if template else {}
        result_vm_info["labels"] = template_metadata.get("labels", {})

        # VM affinity - from template.spec.affinity (VMI template)
        template_spec: dict[str, Any] = template.spec if template else {}
        result_vm_info["affinity"] = template_spec.get("affinity", {})

        self.start_vm(cnv_vm)

        try:
            # start_vm() waits for status.ready, which turns true while printableStatus is still
            # 'Starting' (Ready: GuestNotRunning on a VM that has not booted yet), so the running
            # verdict needs its own bounded wait instead of a single sample.
            running_status = _wait_for_printable_status(
                cnv_vm=cnv_vm,
                statuses=(cnv_vm.Status.RUNNING,),
                timeout=_VM_RUNNING_TIMEOUT_SECONDS,
            )
            if running_status != cnv_vm.Status.RUNNING:
                conditions: list[dict[str, Any]] = cnv_vm.instance.status.get("conditions", [])
                condition_details = "; ".join(
                    f"{c['type']}: {c.get('reason', '')} - {c.get('message', '')}" for c in conditions
                )
                raise ValueError(
                    f"VM '{cnv_vm_name}' in namespace '{cnv_vm_namespace}' did not reach status "
                    f"'{cnv_vm.Status.RUNNING}' within {_VM_RUNNING_TIMEOUT_SECONDS}s. "
                    f"Last status: '{running_status}'. Conditions: {condition_details}"
                )

            if result_vm_info["power_state"] is None:
                # The pre-start read never resolved; the confirmed Running state is the truth now, and
                # leaving it unset would make the restore path below stop a VM that just booted.
                result_vm_info["power_state"] = "on"

            # True guest agent is reporting all ok
            result_vm_info["guest_agent_running"] = (
                self.wait_for_cnv_vm_guest_agent(vm_dict=result_vm_info, timeout=guest_agent_timeout)
                if wait_for_guest_agent
                else False
            )

            def _all_interfaces_named() -> bool:
                """Return whether the current VMI interfaces are ready.

                Returns:
                    bool: True when each interface has a non-empty
                        ``interfaceName`` value.
                """
                interfaces = cnv_vm.vmi.interfaces
                if not interfaces:
                    return False
                return all(iface.get("interfaceName") for iface in interfaces)

            if result_vm_info["guest_agent_running"]:
                try:
                    for sample in TimeoutSampler(
                        wait_timeout=60,
                        sleep=5,
                        func=_all_interfaces_named,
                    ):
                        if sample:
                            break
                except TimeoutExpiredError:
                    LOGGER.warning(
                        f"Guest agent on VM {cnv_vm_name} did not report interfaceName for all NICs within 60s"
                    )

            # Node name - where the VM is scheduled (collected after VM start)
            try:
                result_vm_info["node_name"] = cnv_vm.vmi.instance.status.nodeName
            except (AttributeError, NotFoundError):
                LOGGER.debug("Could not retrieve node name for VM %s", cnv_vm_name)
                result_vm_info["node_name"] = None

            for interface in cnv_vm.vmi.interfaces:
                matching_networks = [
                    network for network in cnv_vm.vmi.instance.spec.networks if network.name == interface.name
                ]

                if not matching_networks:
                    LOGGER.debug(
                        f"No network found for interface {interface.name} - skipping "
                        "(likely loopback or system interface)"
                    )
                    continue

                network = matching_networks[0]
                mac_addr = interface["mac"]
                result_vm_info["network_interfaces"].append({
                    "name": interface.name,
                    "macAddress": mac_addr,
                    "ip": self.get_ip_by_mac_address(mac_address=mac_addr, vm=cnv_vm) if not _source else "",
                    # networkName is "<ns>/<nad>" or just "<nad>" when the NAD is in the VM's namespace
                    "network": "pod" if network.get("pod", False) else network["multus"]["networkName"].split("/")[-1],
                    "guest_interface_name": interface.get("interfaceName") or "",
                })

            # Serial is the source disk UUID prefix set by forklift, keyed by volume name.
            serials_by_name = {}
            for disk in cnv_vm.vmi.instance.spec.domain.devices.disks:
                serial = disk.get("serial")
                if serial is not None and not isinstance(serial, str):
                    raise ValueError(f"Malformed serial on destination disk '{disk.name}': {serial!r}")
                serials_by_name[disk.name] = serial or ""

            disk_idx = 0
            for volume in cnv_vm.vmi.instance.spec.volumes:
                if not _source:
                    name = volume.persistentVolumeClaim.claimName
                else:
                    if volume.name in ("cloudinitdisk", "cloudInitNoCloud", "cloudinit"):
                        continue

                    name = volume.dataVolume.name

                _pvc = PersistentVolumeClaim(
                    namespace=cnv_vm.namespace,
                    name=name,
                    client=dynamic_client,
                )
                volume_mode = _pvc.instance.spec.get("volumeMode")
                if volume_mode is None:
                    # Kubernetes defaults volumeMode to Filesystem when unset
                    volume_mode = "Filesystem"
                elif volume_mode not in ("Block", "Filesystem"):
                    raise ValueError(f"Unsupported volumeMode '{volume_mode}' on PVC '{_pvc.name}'")
                result_vm_info["disks"].append({
                    "name": _pvc.name,
                    "size_in_kb": int(
                        humanfriendly.parse_size(_pvc.instance.spec.resources.requests.storage, binary=True) / 1024
                    ),
                    "storage": {
                        "name": _pvc.instance.spec.storageClassName,
                        "access_mode": _pvc.instance.spec.accessModes,
                    },
                    "device_key": _pvc.name,  # PVC name as unique identifier
                    "unit_number": disk_idx,  # Order in volumes list (excluding cloud-init)
                    # Empty when absent — never matches a source disk UUID prefix
                    "serial": serials_by_name.get(volume.name, ""),
                    "volume_mode": volume_mode,
                })
                disk_idx += 1

            result_vm_info["cpu"]["num_cores"] = cnv_vm.vmi.instance.spec.domain.cpu.cores
            result_vm_info["cpu"]["num_sockets"] = cnv_vm.vmi.instance.spec.domain.cpu.sockets
            # KubeVirt leaves threads unset when 1; default only a truly absent field so a
            # malformed VMI value fails here instead of breaking the instance-type check math.
            vmi_cpu_threads = cnv_vm.vmi.instance.spec.domain.cpu.get("threads")
            if vmi_cpu_threads is None:
                vmi_cpu_threads = 1
            elif not isinstance(vmi_cpu_threads, int) or vmi_cpu_threads < 1:
                raise ValueError(f"Malformed cpu.threads on VMI of VM '{result_vm_info['name']}': {vmi_cpu_threads!r}")
            result_vm_info["cpu"]["num_threads"] = vmi_cpu_threads
            # CPU features are read from the VM template spec (not VMI) because features are configured at template level.
            template_cpu: dict[str, Any] = cnv_vm.instance.spec.template.spec.domain.get("cpu", {})
            result_vm_info["cpu"]["features"] = list(template_cpu.get("features", []))

            result_vm_info["memory_in_mb"] = int(
                humanfriendly.parse_size(
                    cnv_vm.vmi.instance.spec.domain.memory.guest,
                    binary=True,
                )
                / 1024
                / 1024
            )
        finally:
            if result_vm_info["power_state"] == "off":
                self.log.info("Restoring VM Power State (turning off)")
                self.stop_vm(cnv_vm)

        result_vm_info["snapshots_data"] = None

        return result_vm_info

    def clone_vm(self, source_vm_name: str, clone_vm_name: str, session_uuid: str, **kwargs: Any) -> Any:
        return

    def delete_vm(self, vm_name: str) -> Any:
        return

    def get_vm_or_template_networks(
        self,
        names: list[str],
        inventory: ForkliftInventory,
    ) -> list[dict[str, str]]:
        """Delegate to Forklift inventory for OpenShift VMs.

        Args:
            names: List of VM names to query
            inventory: Forklift inventory instance

        Returns:
            List of network mappings
        """
        return inventory.vms_networks_mappings(vms=names)

    def create_ssh_connection_to_vm(
        self,
        vm_name: str,
        namespace: str,
        username: str,
        password: str | None = None,
        private_key_path: str | None = None,
        ocp_token: str | None = None,
        ocp_api_server: str | None = None,
        ocp_insecure: bool = False,
        **kwargs: Any,
    ) -> VMSSHConnection:
        """
        Create SSH connection to a VM running on OpenShift.

        Args:
            vm_name: Name of the VM
            namespace: Namespace where VM is running
            username: SSH username
            password: SSH password (if using password auth)
            private_key_path: Path to private key file (if using key auth)
            ocp_token: OCP cluster token for virtctl authentication
            ocp_api_server: OCP API server URL for virtctl authentication
            ocp_insecure: Whether to skip TLS verification for OCP
            **kwargs: Additional arguments passed to VMSSHConnection

        Returns:
            VMSSHConnection: Ready-to-use SSH connection object
        """
        if not self.ocp_resource:
            raise ValueError("Missing `ocp_resource`")

        vm = VirtualMachine(
            client=self.ocp_resource.client,
            name=vm_name,
            namespace=namespace,
            ensure_exists=True,
        )

        return create_vm_ssh_connection(
            vm=vm,
            username=username,
            password=password,
            private_key_path=private_key_path,
            ocp_token=ocp_token,
            ocp_api_server=ocp_api_server,
            ocp_insecure=ocp_insecure,
            **kwargs,
        )
