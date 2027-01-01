from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress

from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self

import shortuuid
from kubernetes.client.exceptions import ApiException
from ocp_resources.provider import Provider
from ocp_resources.resource import Resource, ResourceEditor
from ocp_resources.secret import Secret
from pyVim.connect import Disconnect, SmartConnect
from pyVmomi import vim, vmodl
from simple_logger.logger import get_logger
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from exceptions.exceptions import (
    VmBadDatastoreError,
    VmCloneError,
    VmMissingVmxError,
    VmNotFoundError,
)
from libs.base_provider import BaseProvider
from utilities.copyoffload_datastore import (
    ERR_EMPTY_DISK_DATASTORE_ID,
    SYMBOLIC_NON_XCOPY_DATASTORE,
    SYMBOLIC_SECONDARY_DATASTORE,
    format_custom_datastore_not_found_message,
    resolve_datastore_moid_from_disk_config,
)
from utilities.naming import resolve_destination_vm_name

if TYPE_CHECKING:
    from libs.forklift_inventory import ForkliftInventory

LOGGER = get_logger(__name__)

# get_obj's message for a name it could not find. Teardown matches it to tell an already-deleted
# clone from an inventory-access failure, so it lives here instead of being repeated.
_MISSING_OBJECT_MESSAGE = "with name '{name}' not found."

# Disk-controller types mapped to the extraConfig key prefix vSphere uses for a disk's per-disk
# CBT flag (e.g. scsi0:0.ctkEnabled, nvme0:0.ctkEnabled). Covers every bus type a disk can hang off
# so CBT verification is not restricted to SCSI-attached disks.
_DISK_CONTROLLER_CBT_PREFIXES: tuple[tuple[type[vim.vm.device.VirtualController], str], ...] = (
    (vim.vm.device.VirtualSCSIController, "scsi"),
    (vim.vm.device.VirtualSATAController, "sata"),
    (vim.vm.device.VirtualNVMEController, "nvme"),
    (vim.vm.device.VirtualIDEController, "ide"),
)


def _resolve_nic_gateway_from_routes(
    vm: vim.VirtualMachine, nic_label: str, ipv4_addresses: list[vim.net.NetIpConfigInfoIpAddress]
) -> str | None:
    """Resolve a NIC's IPv4 default gateway from the guest routing table.

    VMware Tools attributes routing-table entries to devices by its own guest-side
    enumeration, which does not reliably match vSphere device-key order (observed
    attributing two NICs' gateways to each other). A gateway is therefore attributed
    to the NIC whose subnet contains it — a default gateway is on-link for its NIC.

    Args:
        vm (vim.VirtualMachine): Powered-on VMware VM object with guest data.
        nic_label (str): NIC label, used in log messages.
        ipv4_addresses (list[vim.net.NetIpConfigInfoIpAddress]): NIC IPv4 address
            entries (ipAddress + prefixLength).

    Returns:
        str | None: The NIC's IPv4 default gateway, or None when no route matches.
    """
    if not (hasattr(vm.guest, "ipStack") and vm.guest.ipStack):
        return None

    nic_subnets = [
        ipaddress.ip_network(f"{ip_info.ipAddress}/{ip_info.prefixLength}", strict=False) for ip_info in ipv4_addresses
    ]
    for ip_stack in vm.guest.ipStack:
        if not (hasattr(ip_stack, "ipRouteConfig") and ip_stack.ipRouteConfig):
            continue
        for route in ip_stack.ipRouteConfig.ipRoute:
            gateway_ip = getattr(getattr(route, "gateway", None), "ipAddress", None)
            if route.network != "0.0.0.0" or route.prefixLength != 0 or not gateway_ip:
                continue
            try:
                gateway_address = ipaddress.ip_address(gateway_ip)
            except ValueError:
                LOGGER.info(f"VM {vm.name} NIC {nic_label}: Invalid gateway IP {gateway_ip}")
                continue
            if isinstance(gateway_address, ipaddress.IPv4Address) and any(
                gateway_address in subnet for subnet in nic_subnets
            ):
                LOGGER.info(f"VM {vm.name} NIC {nic_label}: Gateway={gateway_ip}")
                return gateway_ip
    return None


def format_insufficient_capacity_message(datastore_name: str, required_gb: float, available_gb: float) -> str:
    """Format error/log message for insufficient datastore capacity.

    Args:
        datastore_name: Name of the datastore
        required_gb: Required capacity in GB
        available_gb: Available capacity in GB

    Returns:
        Formatted message string

    """
    return (
        f"Insufficient datastore capacity for thick-provisioned disks on '{datastore_name}'. "
        f"Required: {required_gb:.2f} GB, Available: {available_gb:.2f} GB."
    )


def format_capacity_validation_log(datastore_name: str, required_gb: float, available_gb: float) -> str:
    """Format log message for datastore capacity validation.

    Args:
        datastore_name: Name of the datastore
        required_gb: Required capacity in GB
        available_gb: Available capacity in GB

    Returns:
        Formatted log message string

    """
    return (
        f"Validating datastore capacity for thick disks. "
        f"Required: {required_gb:.2f} GB, Available on '{datastore_name}': {available_gb:.2f} GB"
    )


def _ensure_datastore_space(
    source_vm: vim.VirtualMachine,
    datastore: vim.Datastore,
    extra_bytes: int = 0,
    thin: bool = False,
) -> None:
    """Warn when the target datastore cannot hold the cloned disks.

    vCenter validates the space itself and fails the clone task fast with
    vim.fault.NoDiskSpace (reporting requiredSpace), so this is advisory only: a shortfall is
    logged and the clone proceeds, because free space often grows while a run is in progress.

    Args:
        source_vm: The VM or template being cloned; its disk capacities are the space the
            clone needs (the same value vCenter reports in NoDiskSpace.requiredSpace). RDM disks
            are excluded: their LUN lives on the storage array, not on the datastore.
        datastore: The datastore the clone will be placed on.
        extra_bytes: Capacity of thick disks added to the clone on the same datastore.
        thin: Whether the clone requests thin (sparse) provisioning. Only the source disks are
            then sparse and therefore skipped; thick disks added to the clone still count.

    """
    # shortcut: a thin clone allocates only written blocks up front, so comparing source disk
    # capacity to free space over-states the requirement; skip the source disks only, thick added
    # disks still need their full capacity.
    source_bytes = 0
    if not thin:
        devices = source_vm.config.hardware.device if source_vm.config and source_vm.config.hardware else []
        source_bytes = sum(
            device.capacityInBytes
            for device in devices
            if isinstance(device, vim.vm.device.VirtualDisk)
            and not isinstance(device.backing, vim.vm.device.VirtualDisk.RawDiskMappingVer1BackingInfo)
        )
    required_bytes = source_bytes + extra_bytes
    available_bytes = datastore.summary.freeSpace or 0
    if required_bytes > available_bytes:
        LOGGER.warning(
            f"Datastore '{datastore.name}' may not have enough free space for the clone: "
            f"required {required_bytes / (1024**3):.2f} GiB, available {available_bytes / (1024**3):.2f} GiB; "
            f"proceeding, vCenter validates the requirement."
        )


class VMWareProvider(BaseProvider):
    """https://github.com/vmware/vsphere-automation-sdk-python"""

    PROVIDER_CHECK_PREFIX: ClassVar[str | None] = "test_check_vsphere_"
    SUPPORTS_SSL_CHECK: ClassVar[bool] = True
    SUPPORTS_STATIC_IP_CHECK: ClassVar[bool] = True
    renders_network_name_template: ClassVar[bool] = True

    DISK_TYPE_MAP = {
        "thin": ("sparse", "Setting disk provisioning to 'thin' (sparse)."),
        "thick-lazy": ("flat", "Setting disk provisioning to 'thick-lazy' (flat)."),
        "thick-eager": ("flat", "Setting disk provisioning to 'thick-eager' (flat + eagerlyScrub)."),
    }
    DISK_PROVISION_TYPE_MAP = {
        "thin": {"thinProvisioned": True, "eagerlyScrub": False},
        "thick-lazy": {"thinProvisioned": False, "eagerlyScrub": False},
        "thick-eager": {"thinProvisioned": False, "eagerlyScrub": True},
    }

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        ocp_resource: Provider | None = None,
        **kwargs: Any,
    ) -> None:
        # Extract copyoffload configuration before calling parent
        self.copyoffload_config = kwargs.pop("copyoffload", {})

        super().__init__(ocp_resource=ocp_resource, host=host, username=username, password=password, **kwargs)
        self.update_provider_clone_method()
        self.type = Provider.ProviderType.VSPHERE
        self.host = host
        self.username = username
        self.password = password

    def update_provider_clone_method(self) -> None:
        """Update the provider's esxiCloneMethod setting if specified in the config."""
        clone_method = self.copyoffload_config.get("esxi_clone_method")
        # Only patch the provider if the method is explicitly set to 'ssh'.
        # The default is 'vib', so no action is needed if it's 'vib' or not present.
        if self.ocp_resource and clone_method == "ssh":
            LOGGER.info(f"Setting esxiCloneMethod to '{clone_method}' for provider {self.ocp_resource.name}")
            patch = {"spec": {"settings": {"esxiCloneMethod": clone_method}}}
            try:
                ResourceEditor(patches={self.ocp_resource: patch}).update()
                LOGGER.info("Provider updated successfully, waiting for it to be ready.")
                self.ocp_resource.wait_for_condition(
                    condition="Validated",
                    status="True",
                    timeout=180,
                )
            except TimeoutExpiredError:
                LOGGER.exception(
                    f"Timed out waiting for provider {self.ocp_resource.name} to be validated after update"
                )
                raise
            except ApiException as e:
                LOGGER.exception(f"Kubernetes API error updating provider with esxiCloneMethod: {e.reason}")
                raise
            except (ValueError, RuntimeError):
                LOGGER.exception("Failed to update provider with esxiCloneMethod")
                raise

    def get_ssh_public_key(self, wait_timeout: int = 120) -> str:
        """Retrieves the SSH public key from the secret created by the provider.

        Args:
            wait_timeout (int): Time in seconds to wait for the secret to be created.

        Returns:
            str: The decoded SSH public key.

        """
        if not self.ocp_resource:
            raise ValueError("OCP resource for provider not available.")

        provider_name = self.ocp_resource.name
        secret_name = f"offload-ssh-keys-{provider_name}-public"
        LOGGER.info(f"Waiting for SSH public key secret '{secret_name}' in namespace '{self.ocp_resource.namespace}'")

        secret = Secret(client=self.ocp_resource.client, name=secret_name, namespace=self.ocp_resource.namespace)

        try:
            for sample in TimeoutSampler(
                wait_timeout=wait_timeout,
                sleep=5,
                func=lambda: secret.exists,
            ):
                if sample:
                    LOGGER.info("Found secret '%s'", secret_name)
                    public_key_b64 = secret.instance.data["public-key"]
                    return base64.b64decode(public_key_b64).decode("utf-8")

        except TimeoutExpiredError as exc:
            LOGGER.exception("Timed out waiting for secret '%s' to be created.", secret_name)
            raise VmCloneError(f"SSH public key secret '{secret_name}' not found.") from exc

        # This part should not be reached if TimeoutSampler works as expected
        raise VmCloneError(f"Could not retrieve SSH public key from secret '{secret_name}'.")

    def get_datastore_name_by_id(self, datastore_id: str) -> str:
        """Gets the datastore name by its MoRef ID.

        Args:
            datastore_id (str): The MoRef ID of the datastore (e.g., 'datastore-123').

        Returns:
            str: The name of the datastore.

        """
        datastore = self.get_obj([vim.Datastore], datastore_id)
        if not datastore:
            raise VmBadDatastoreError(f"Datastore with ID '{datastore_id}' not found.")
        return datastore.name

    def disconnect(self) -> None:
        LOGGER.info(f"Disconnecting VMWareProvider source provider {self.host}")
        Disconnect(si=self.api)

    def connect(self) -> Self:
        self.api = SmartConnect(  # ssl cert check is not required
            host=self.host,
            user=self.username,
            pwd=self.password,
            port=443,
            disableSslCertValidation=True,
        )
        return self

    @property
    def test(self) -> bool:
        try:
            self.api.RetrieveContent().authorizationManager.description
            return True
        except Exception:
            return False

    @property
    def reconnect_if_not_connected(self) -> None:
        if not self.test:
            LOGGER.info("Reconnecting to VMware")
            self.connect()

    @property
    def content(self) -> vim.ServiceInstanceContent:
        return self.api.RetrieveContent()

    @property
    def view_manager(self) -> vim.view.ViewManager:
        view_manager = self.content.viewManager
        if not view_manager:
            raise ValueError("View manager is not available.")

        return view_manager

    def get_vm_by_name(
        self,
        query: str,
        vm_name_suffix: str = "",
        clone_vm: bool = False,
        session_uuid: str = "",
        clone_options: dict | None = None,
    ) -> vim.VirtualMachine:
        # Determine target VM name with clone_name precedence:
        # 1. If clone_options contains a non-empty clone_name, use that (allows custom VM names for testing)
        # 2. Otherwise, fall back to default naming: query + vm_name_suffix
        clone_options = clone_options or {}
        clone_name = clone_options.get("clone_name")
        if isinstance(clone_name, str) and clone_name.strip():
            target_vm_name = clone_name
        else:
            target_vm_name = f"{query}{vm_name_suffix}"

        target_vm = None
        try:
            target_vm = self.get_obj(vimtype=[vim.VirtualMachine], name=target_vm_name)
        except ValueError as err:
            if "not found" not in str(err):
                raise

            if clone_vm:
                # Remove clone_name from options before passing to clone_vm
                clone_vm_options = {k: v for k, v in clone_options.items() if k != "clone_name"}

                # Use copyoffload datastore and host if configured, but allow clone_options to override
                if "target_datastore_id" not in clone_vm_options:
                    target_datastore_id = self.copyoffload_config.get("datastore_id")
                    if target_datastore_id:
                        clone_vm_options["target_datastore_id"] = target_datastore_id

                if "target_esxi_host" not in clone_vm_options:
                    target_esxi_host = self.copyoffload_config.get("esxi_host")
                    if target_esxi_host:
                        clone_vm_options["target_esxi_host"] = target_esxi_host

                target_vm = self.clone_vm(
                    source_vm_name=query,
                    clone_vm_name=target_vm_name,
                    session_uuid=session_uuid,
                    **clone_vm_options,
                )
                if not target_vm:
                    raise VmNotFoundError(
                        f"Failed to clone VM '{target_vm_name}' by cloning from '{query}' on host [{self.host}]",
                    )
            else:
                raise VmNotFoundError(f"VM '{target_vm_name}' not found on host [{self.host}]") from err

        if not target_vm:
            raise VmNotFoundError(f"VM {target_vm_name} not found on host [{self.host}]")

        # Perform health checks on the VM
        if self.is_vm_missing_vmx_file(vm=target_vm):
            raise VmMissingVmxError(vm=target_vm.name)

        if self.is_vm_with_bad_datastore(vm=target_vm):
            raise VmBadDatastoreError(vm=target_vm.name)

        return target_vm

    def wait_task(self, task: vim.Task, action_name: str, wait_timeout: int = 60, sleep: int = 1) -> Any:
        """Waits and provides updates on a vSphere task."""
        try:
            for sample in TimeoutSampler(
                wait_timeout=wait_timeout,
                sleep=sleep,
                func=lambda: task.info.state == vim.TaskInfo.State.success,
            ):
                if task.info.error:
                    error_msg = (
                        str(task.info.error.localizedMessage)
                        if hasattr(task.info.error, "localizedMessage")
                        else str(task.info.error)
                    )
                    raise VmCloneError(f"vSphere task failed: {error_msg}")

                if sample:
                    self.log.info(
                        msg=(
                            f"{action_name} completed successfully. "
                            f"{f'result: {task.info.result}' if task.info.result else ''}"
                        ),
                    )
                    return task.info.result

                try:
                    progress = f"{int(task.info.progress)}%" if task.info.progress else "In progress"
                except TypeError:
                    progress = "N/A"

                # Use f-string format - parameterized format ("%s", arg) not properly handled by simple_logger
                LOGGER.info(f"{action_name} progress: {progress}")
        except TimeoutExpiredError:
            self.log.error(msg=f"{action_name} did not complete successfully: {task.info.error}")
            raise

    def start_vm(self, vm):
        if vm.runtime.powerState != vm.runtime.powerState.poweredOn:
            self.wait_task(task=vm.PowerOn(), action_name=f"Starting VM {vm.name}")

    def stop_vm(self, vm):
        if vm.runtime.powerState == vm.runtime.powerState.poweredOn:
            self.wait_task(task=vm.PowerOff(), action_name=f"Stopping VM {vm.name}")

    def is_vm_powered_on(self, vm: vim.VirtualMachine) -> bool:
        """Check whether a VM is currently powered on.

        Args:
            vm (vim.VirtualMachine): The VM to check

        Returns:
            bool: True if the VM is powered on, False otherwise
        """
        return bool(vm.runtime.powerState == vm.runtime.powerState.poweredOn)

    def is_cbt_enabled(self, vm: vim.VirtualMachine) -> bool:
        """Report whether Change Block Tracking (CBT) is enabled for a VM and all its disks.

        Warm migration requires CBT. The clone path enables it via extraConfig (VM-level
        `ctkEnabled` plus a per-disk `<bus>:<unit>.ctkEnabled` for every virtual disk, where the
        bus prefix depends on the controller type — scsi, sata, nvme, or ide); skip-clone reuses an
        existing VM, so CBT must already be present on it.

        Args:
            vm (vim.VirtualMachine): The VM to inspect.

        Returns:
            bool: True when VM-level CBT and every virtual disk's per-disk CBT are enabled.
        """
        extra_config: dict[str, str] = {option.key: str(option.value) for option in (vm.config.extraConfig or [])}
        if extra_config.get("ctkEnabled", "").lower() != "true":
            return False

        devices = vm.config.hardware.device or []
        # Map each disk controller's key to its per-disk CBT prefix (e.g. "scsi0", "nvme0").
        controller_cbt_prefixes: dict[int, str] = {}
        for device in devices:
            for controller_type, prefix in _DISK_CONTROLLER_CBT_PREFIXES:
                if isinstance(device, controller_type):
                    controller_cbt_prefixes[device.key] = f"{prefix}{device.busNumber}"
                    break

        for disk in (device for device in devices if isinstance(device, vim.vm.device.VirtualDisk)):
            controller_prefix = controller_cbt_prefixes.get(disk.controllerKey)
            if controller_prefix is None:
                return False
            if extra_config.get(f"{controller_prefix}:{disk.unitNumber}.ctkEnabled", "").lower() != "true":
                return False
        return True

    def disable_drs_for_vm(self, vm: vim.VirtualMachine) -> None:
        """Disable DRS for a specific VM to prevent relocation after cloning.

        Sets a per-VM DRS override that pins the VM to its current ESXi host.
        Required when same-host cloning is active (clone_to_same_host=True) so
        DRS does not move the VM to a different host between clone and migration.

        Args:
            vm (vim.VirtualMachine): PyVmomi VM object to pin.

        Raises:
            VmCloneError: If the VM has no runtime host, is not in a
                ClusterComputeResource, per-VM DRS overrides are disabled on
                the cluster, or if the DRS reconfigure task fails.
            TimeoutExpiredError: If the DRS reconfiguration task times out.
        """
        host = vm.runtime.host
        if host is None:
            raise VmCloneError(f"VM '{vm.name}' has no runtime host — cannot determine cluster")
        cluster = host.parent
        if not isinstance(cluster, vim.ClusterComputeResource):
            raise VmCloneError(f"VM '{vm.name}' host is not in a ClusterComputeResource; cannot disable DRS per-VM")
        configuration_ex = cluster.configurationEx
        if configuration_ex is None:
            raise VmCloneError(f"Cluster '{cluster.name}' has no configurationEx — cannot verify per-VM DRS overrides")
        drs_config = configuration_ex.drsConfig
        if drs_config is None:
            raise VmCloneError(f"Cluster '{cluster.name}' has no drsConfig — cannot verify per-VM DRS overrides")
        if not drs_config.enableVmBehaviorOverrides:
            raise VmCloneError(
                f"Per-VM DRS overrides are disabled on cluster '{cluster.name}' "
                f"(enableVmBehaviorOverrides=False); drsVmConfigSpec would be ignored"
            )
        drs_vm_config = vim.cluster.DrsVmConfigInfo(key=vm, enabled=False)
        vm_config_spec = vim.cluster.DrsVmConfigSpec(
            info=drs_vm_config,
            operation=vim.option.ArrayUpdateSpec.Operation.add,
        )
        cluster_spec = vim.cluster.ConfigSpecEx(drsVmConfigSpec=[vm_config_spec])
        task = cluster.ReconfigureComputeResource_Task(cluster_spec, modify=True)
        self.wait_task(task, f"Disable DRS for VM '{vm.name}'")
        LOGGER.info(f"DRS disabled for VM '{vm.name}' on cluster '{cluster.name}'")

    def shutdown_vm_guest(self, vm: vim.VirtualMachine, timeout: int = 120) -> None:
        """Gracefully shut down a VM's guest OS via VMware Tools.

        Requests a clean OS shutdown (ShutdownGuest) which flushes filesystem
        buffers and unmounts filesystems before powering off. Falls back to hard
        PowerOff if VMware Tools is unavailable or the guest doesn't shut down
        within the timeout.

        Args:
            vm (vim.VirtualMachine): VMware VM object to stop.
            timeout (int): Seconds to wait for graceful shutdown before falling back to PowerOff.
        """
        if vm.runtime.powerState != vm.runtime.powerState.poweredOn:
            return

        try:
            vm.ShutdownGuest()
            LOGGER.info(f"Requested graceful shutdown for VM {vm.name}, waiting up to {timeout}s")
            for sample in TimeoutSampler(
                wait_timeout=timeout,
                sleep=5,
                func=lambda: vm.runtime.powerState,
            ):
                if sample != vm.runtime.powerState.poweredOn:
                    LOGGER.info(f"VM {vm.name} gracefully shut down")
                    return
        except (vim.fault.ToolsUnavailable, vim.fault.InvalidPowerState):
            LOGGER.warning(f"VMware Tools unavailable on VM {vm.name}, falling back to hard PowerOff")
        except TimeoutExpiredError:
            LOGGER.warning(f"Graceful shutdown timed out for VM {vm.name} after {timeout}s, falling back to PowerOff")

        if vm.runtime.powerState != vm.runtime.powerState.poweredOn:
            LOGGER.info(f"VM {vm.name} already powered off, skipping hard PowerOff")
            return

        try:
            self.wait_task(task=vm.PowerOff(), action_name=f"Stopping VM {vm.name}")
        except vim.fault.InvalidPowerState:
            LOGGER.info(f"VM {vm.name} powered off during fallback attempt")

    @staticmethod
    def list_snapshots(vm):
        snapshots = []
        # vm.snapshot has no rootSnapshotList attribute if the VMWare VM does not have snapshots
        if hasattr(vm.snapshot, "rootSnapshotList"):
            root_snapshot_list = vm.snapshot.rootSnapshotList
            while root_snapshot_list:
                snapshot = root_snapshot_list[0]
                snapshots.append(snapshot)
                root_snapshot_list = snapshot.childSnapshotList
        return snapshots

    def create_snapshot(
        self,
        vm: vim.VirtualMachine,
        name: str,
        description: str = "",
        memory: bool = False,
        quiesce: bool = False,
        wait_timeout: int = 60 * 10,
    ) -> None:
        """Create a VMware snapshot for a VM and wait until it completes.

        Args:
            vm: VMware VM object.
            name: Snapshot name.
            description: Snapshot description.
            memory: If True, snapshot the VM memory (requires VM powered on).
            quiesce: If True, quiesce the file system (requires VMware Tools / guest support).
            wait_timeout: Max time to wait for snapshot task completion.

        """
        self.reconnect_if_not_connected
        LOGGER.info("Creating snapshot '%s' for VM '%s' (memory=%s, quiesce=%s)", name, vm.name, memory, quiesce)
        task = vm.CreateSnapshot_Task(
            name=name,
            description=description,
            memory=memory,
            quiesce=quiesce,
        )
        self.wait_task(
            task=task,
            action_name=f"Creating snapshot '{name}' for VM {vm.name}",
            wait_timeout=wait_timeout,
            sleep=5,
        )

    def _get_network_name_from_device(self, device: vim.vm.device.VirtualEthernetCard) -> str:
        """Extract network name from a virtual ethernet device.

        Handles different network backing types:
        - Standard network backing (vSwitch)
        - Distributed Virtual Switch (DVS) portgroups

        Args:
            device: Virtual ethernet card device

        Returns:
            str: Network name or "Unknown" if unable to determine

        """
        network_name = "Unknown"

        if not device.backing:
            return network_name

        # Standard network backing (vSwitch)
        if hasattr(device.backing, "network") and device.backing.network:
            return device.backing.network.name

        # Distributed virtual port backing (DVS)
        if hasattr(device.backing, "port") and device.backing.port:
            port = device.backing.port
            if hasattr(port, "portgroupKey"):
                # Resolve the portgroup key to its name by searching all DVS portgroups
                try:
                    container = self.view_manager.CreateContainerView(
                        self.content.rootFolder,
                        [vim.dvs.DistributedVirtualPortgroup],
                        True,
                    )
                    for pg in container.view:  # type: ignore[attr-defined]
                        if pg.key == port.portgroupKey:
                            network_name = pg.name
                            break
                    container.Destroy()

                    # If we didn't find it, fall back to the key
                    if network_name == "Unknown":
                        network_name = f"DVS-{port.portgroupKey}"
                except Exception:
                    # Fallback if we can't resolve the portgroup
                    network_name = f"DVS-{port.portgroupKey}"
            else:
                network_name = "Distributed Virtual Switch"

        return network_name

    def _extract_nic_ip_info(self, vm: vim.VirtualMachine, device: vim.vm.device.VirtualEthernetCard) -> dict[str, Any]:
        """Extract IP address information from a virtual network interface.

        This method retrieves IP configuration from VMware Tools guest information including:
        - IPv4 addresses (filters out link-local and IPv6)
        - Subnet masks (prefix lengths)
        - Default gateway (from guest routing table, matched to the NIC by subnet)
        - IP assignment method (static vs DHCP)

        Args:
            vm: VMware VM object
            device: Virtual ethernet card device

        Returns:
            dict: IP information containing 'ip_addresses' list or empty dict if no IP info available

        """
        result: dict[str, Any] = {}

        # Check if guest info is available
        if not (
            hasattr(vm, "guest")
            and vm.guest
            and hasattr(vm, "runtime")
            and vm.runtime.powerState == "poweredOn"
            and vm.guest.net
        ):
            # Log why guest info is not available for debugging
            reasons = []
            if not hasattr(vm, "guest") or not vm.guest:
                reasons.append("guest object not available")
            if not hasattr(vm, "runtime") or vm.runtime.powerState != "poweredOn":
                reasons.append(
                    f"VM not powered on (state: {
                        getattr(vm.runtime, 'powerState', 'unknown') if hasattr(vm, 'runtime') else 'no runtime'
                    })",
                )
            if hasattr(vm, "guest") and vm.guest and not vm.guest.net:
                reasons.append("guest network info not available")

            LOGGER.debug(f"VM {vm.name} NIC {device.deviceInfo.label}: Cannot get IP info - {', '.join(reasons)}")
            return result

        LOGGER.debug(f"Guest info available for VM {vm.name}, checking {len(vm.guest.net)} guest NICs")

        # Loop through guest NICs to find matching MAC address
        for guest_nic in vm.guest.net:
            LOGGER.debug(f"Guest NIC: MAC={guest_nic.macAddress}, Device MAC={device.macAddress}")

            # Match by MAC address
            if not (guest_nic.macAddress and guest_nic.macAddress.lower() == device.macAddress.lower()):
                LOGGER.debug("MAC addresses don't match")
                continue

            LOGGER.debug("  MAC addresses match, checking IP config")

            if not (guest_nic.ipConfig and guest_nic.ipConfig.ipAddress):
                LOGGER.debug("No IP config or IP addresses found for guest NIC")
                break

            LOGGER.debug(f"Found {len(guest_nic.ipConfig.ipAddress)} IP addresses")

            # Look for IPv4 addresses specifically
            ipv4_addresses = []
            for ip_info in guest_nic.ipConfig.ipAddress:
                LOGGER.debug(f"IP: {ip_info.ipAddress}, Origin: {getattr(ip_info, 'origin', 'N/A')}")
                try:
                    # Use built-in ipaddress module to check if it's IPv4
                    ip_obj = ipaddress.ip_address(ip_info.ipAddress)
                    if isinstance(ip_obj, ipaddress.IPv4Address) and not ip_obj.is_link_local:
                        ipv4_addresses.append(ip_info)
                        LOGGER.debug(f"IPv4 address found: {ip_info.ipAddress}")
                    else:
                        LOGGER.debug(f"Non-IPv4 or link-local address skipped: {ip_info.ipAddress}")
                except ValueError:
                    LOGGER.debug(f"Invalid IP address skipped: {ip_info.ipAddress}")

            # Store all IPv4 addresses found
            if not ipv4_addresses:
                LOGGER.warning(
                    f"VM {vm.name} NIC {device.deviceInfo.label}: No valid IPv4 addresses found "
                    f"(skipped link-local and non-IPv4)",
                )
                break

            # Initialize ip_addresses as a list to store multiple IP configurations
            result["ip_addresses"] = []

            gateway_ip = _resolve_nic_gateway_from_routes(
                vm=vm,
                nic_label=device.deviceInfo.label,
                ipv4_addresses=ipv4_addresses,
            )

            # Extract DNS servers if available
            dns_servers = None
            if hasattr(vm.guest, "ipStack") and vm.guest.ipStack:
                for ip_stack in vm.guest.ipStack:
                    if hasattr(ip_stack, "dnsConfig") and ip_stack.dnsConfig:
                        dns_servers = ip_stack.dnsConfig.ipAddress
                        break

            # Process each IPv4 address
            for ip_info in ipv4_addresses:
                ip_config = {
                    "ip_address": ip_info.ipAddress,
                    "subnet_mask": ip_info.prefixLength,
                    "gateway": gateway_ip,  # Same gateway for all IPs on this interface
                }

                # Add DNS servers if available
                if dns_servers:
                    ip_config["dns_servers"] = dns_servers

                # Get definitive IP assignment method from VMware API
                if hasattr(ip_info, "origin") and ip_info.origin is not None:
                    ip_config["ip_origin"] = ip_info.origin
                    ip_config["is_static_ip"] = ip_info.origin == "manual"
                    LOGGER.info(
                        f"VM {vm.name} NIC {device.deviceInfo.label}: IPv4={ip_info.ipAddress}"
                        f" Origin={ip_info.origin} Static={ip_info.origin == 'manual'}",
                    )
                else:
                    ip_config["ip_origin"] = None
                    ip_config["is_static_ip"] = None
                    LOGGER.warning(f"VM {vm.name} NIC {device.deviceInfo.label}: IP origin not available")

                result["ip_addresses"].append(ip_config)

            # Log summary of all IPv4 addresses found
            if len(ipv4_addresses) > 1:
                LOGGER.info(
                    f"Multiple IPv4 addresses found on {device.deviceInfo.label}: "
                    f"{[ip.ipAddress for ip in ipv4_addresses]}",
                )
            else:
                LOGGER.info(f"Single IPv4 address found on {device.deviceInfo.label}: {ipv4_addresses[0].ipAddress}")

            if not gateway_ip:
                LOGGER.info(
                    f"VM {vm.name} NIC {device.deviceInfo.label} Device ID {device.key}: "
                    f"No default gateway found for this NIC",
                )

            break  # Found matching MAC, exit loop

        return result

    def vm_dict(self, **kwargs: Any) -> dict[str, Any]:
        # If VM object already provided, use it directly (avoids re-searching for cloned VMs)
        _vm = kwargs.get("provider_vm_api")

        if not _vm:
            vm_name = kwargs["name"]
            _vm = self.get_vm_by_name(
                query=f"{vm_name}",
                vm_name_suffix=kwargs.get("vm_name_suffix", ""),
                clone_vm=kwargs.get("clone", False),
                session_uuid=kwargs.get("session_uuid", ""),
                clone_options=kwargs.get("clone_options"),
            )

        vm_config: Any = _vm.config
        if not vm_config:
            raise ValueError(f"No config found for VM {_vm.name}")

        result_vm_info = copy.deepcopy(self.VIRTUAL_MACHINE_TEMPLATE)
        result_vm_info["provider_type"] = Resource.ProviderType.VSPHERE
        result_vm_info["provider_vm_api"] = _vm
        result_vm_info["name"] = _vm.name
        result_vm_info["id"] = _vm._moId  # VMware Managed Object ID
        result_vm_info["uuid"] = vm_config.uuid

        # Devices
        for device in vm_config.hardware.device:
            # Network Interfaces
            if isinstance(device, vim.vm.device.VirtualEthernetCard):
                network_name = self._get_network_name_from_device(device)
                nic_info = {
                    "name": device.deviceInfo.label if device.deviceInfo else "Unknown",
                    "macAddress": device.macAddress,
                    "network": {"name": network_name},
                }

                # Extract IP information using helper method
                ip_data = self._extract_nic_ip_info(vm=_vm, device=device)
                nic_info.update(ip_data)

                LOGGER.info(f"Final NIC info for VM {_vm.name} NIC {device.deviceInfo.label}: {nic_info}")
                result_vm_info["network_interfaces"].append(nic_info)

            # Disks
            if isinstance(device, vim.vm.device.VirtualDisk):
                result_vm_info["disks"].append({
                    "name": device.deviceInfo.label if device.deviceInfo else "Unknown",
                    "size_in_kb": device.capacityInKB,
                    "storage": dict(
                        name=device.backing.datastore.name
                        if device.backing and device.backing.datastore
                        else "Unknown",
                    ),
                    "device_key": device.key,
                    "unit_number": device.unitNumber,
                    "controller_key": device.controllerKey,
                })

        # CPUs
        result_vm_info["cpu"]["num_cores"] = vm_config.hardware.numCoresPerSocket
        result_vm_info["cpu"]["num_sockets"] = int(vm_config.hardware.numCPU / result_vm_info["cpu"]["num_cores"])

        # Memory
        result_vm_info["memory_in_mb"] = vm_config.hardware.memoryMB

        # Snapshots details
        for snapshot in self.list_snapshots(_vm):
            result_vm_info["snapshots_data"].append(
                dict({
                    "name": snapshot.name,
                    "id": snapshot.id,
                    "create_time": snapshot.createTime,
                    "state": snapshot.state,
                }),
            )

        # Guest Agent Status (bool)
        result_vm_info["guest_agent_running"] = (
            hasattr(_vm, "runtime")
            and _vm.runtime.powerState == "poweredOn"
            and _vm.guest
            and _vm.guest.toolsStatus == "toolsOk"
        )

        # Guest OS
        result_vm_info["win_os"] = "win" in vm_config.guestId

        # Firmware configuration — boot type, secure boot, TPM
        firmware_info: dict[str, Any] = {}
        boot_firmware_raw: str | None = vm_config.firmware
        if not boot_firmware_raw:
            raise ValueError(f"firmware attribute is missing or empty for VM '{_vm.name}'")
        boot_firmware: str = boot_firmware_raw.lower()
        if boot_firmware not in ("bios", "efi"):
            raise ValueError(f"Unexpected firmware type '{boot_firmware}' for VM '{_vm.name}'")
        firmware_info["boot_firmware"] = boot_firmware
        boot_options: vim.vm.BootOptions | None = vm_config.bootOptions
        if boot_firmware == "efi":
            if boot_options is None:
                raise ValueError(f"bootOptions is None for EFI VM '{_vm.name}' — expected boot configuration")
            firmware_info["secure_boot"] = boot_options.efiSecureBootEnabled
        else:
            firmware_info["secure_boot"] = False

        firmware_info["tpm_present"] = any(
            isinstance(device, vim.vm.device.VirtualTPM) for device in vm_config.hardware.device
        )
        result_vm_info["firmware"] = firmware_info

        # Power state
        if _vm.runtime.powerState == "poweredOn":
            result_vm_info["power_state"] = "on"
        elif _vm.runtime.powerState == "poweredOff":
            result_vm_info["power_state"] = "off"
        else:
            result_vm_info["power_state"] = "other"

        return result_vm_info

    def is_vm_missing_vmx_file(self, vm: vim.VirtualMachine) -> bool:
        if not vm.datastore:
            self.log.error(f"VM {vm.name} is inaccessible due to datastore error")
            return True

        if not vm.config:
            self.log.error(f"VM {vm.name} is inaccessible due to config error")
            return True

        search_spec = vim.host.DatastoreBrowser.SearchSpec()
        search_spec.matchPattern = ["*.vmx"]
        # SearchSubFolders expects a folder path, not a file path.
        # vmPathName is a file path like "[datastore] folder/file.vmx"
        # Extract the folder: "[datastore] folder/"
        vm_path_name = vm.config.files.vmPathName
        if "/" in vm_path_name:
            vm_folder = vm_path_name.rsplit("/", 1)[0] + "/"
        else:
            # No subdirectory: "[datastore1] file.vmx" -> "[datastore1] "
            idx = vm_path_name.find("]")
            if idx < 0:
                self.log.error(f"VM {vm.name} has malformed vmPathName (missing ']'): {vm_path_name}")
                return True
            vm_folder = vm_path_name[: idx + 1] + " "
        vm_datastore_info = vm.datastore[0].browser.SearchSubFolders(vm_folder, search_spec)
        if vm_datastore_info.info.state == "error":
            _error = vm_datastore_info.info.error.msg

            if "vmx was not found" in _error:
                self.log.error(f"VM {vm.name} is inaccessible due to datastore error: {_error}")
                return True

        return False

    def is_vm_with_bad_datastore(self, vm: vim.VirtualMachine) -> bool:
        if vm.summary.runtime.connectionState == "inaccessible":
            self.log.error(f"VM {vm.name} is inaccessible due to connection error")
            return True
        return False

    def get_obj(self, vimtype: Any, name: str) -> Any:
        self.reconnect_if_not_connected
        container = self.view_manager.CreateContainerView(self.content.rootFolder, vimtype, True)
        try:
            # Access the view property which contains the managed objects
            managed_objects = getattr(container, "view", [])
            for obj in managed_objects:
                try:
                    # Check by name first
                    if obj.name == name:
                        return obj
                    # For datastores, also check by MoRef ID
                    if vimtype == [vim.Datastore] and hasattr(obj, "_moId") and obj._moId == name:
                        return obj
                except vmodl.fault.ManagedObjectNotFound:
                    LOGGER.debug(f"Skipping stale managed object reference while searching for '{name}'")
                    continue

            raise ValueError(f"Object of type {vimtype} {_MISSING_OBJECT_MESSAGE.format(name=name)}")

        finally:
            container.Destroy()

    def get_folder_by_path(self, path: str) -> vim.Folder:
        """Traverse an inventory path to a VM folder object.

        Args:
            path (str): Inventory path like ``/Datacenter/vm`` or ``/Datacenter/vm/subfolder``;
                ``vm`` names the datacenter's VM folder itself.

        Returns:
            vim.Folder: The pyVmomi Folder object at the path.

        Raises:
            ValueError: If a path segment does not resolve.
        """
        parts = [part for part in path.strip("/").split("/") if part]
        if len(parts) < 2:
            raise ValueError(f"Folder path '{path}' must include a datacenter (e.g. '/Datacenter/vm').")

        folder = self.get_obj([vim.Datacenter], parts[0]).vmFolder
        for index, name in enumerate(parts[1:]):
            # Only the first segment may name the datacenter's vm root itself (the vmFolder
            # object shares the "vm" name). Deeper segments must resolve to a child, so a
            # same-name nested folder descends instead of silently returning its parent.
            if index == 0 and folder.name == name:
                continue
            child = next(
                (entity for entity in folder.childEntity if isinstance(entity, vim.Folder) and entity.name == name),
                None,
            )
            if child is None:
                raise ValueError(f"Folder '{name}' not found under '{folder.name}' (path '{path}').")
            folder = child
        return folder

    def get_resource_pool_by_path(self, path: str) -> vim.ResourcePool:
        """Traverse an inventory path to a resource pool.

        Args:
            path (str): Inventory path like ``/Datacenter/host/<cluster>/Resources`` or
                ``/Datacenter/host/<cluster>/Resources/<pool>``. A path ending at a cluster
                or host resolves to its root resource pool.

        Returns:
            vim.ResourcePool: The pyVmomi ResourcePool object at the path.

        Raises:
            ValueError: If a path segment does not resolve to a resource pool.
        """
        parts = [part for part in path.strip("/").split("/") if part]
        if len(parts) < 3:
            raise ValueError(
                f"Resource pool path '{path}' must include a host or cluster "
                "(e.g. '/Datacenter/host/cluster/Resources')."
            )

        entity: Any = self.get_obj([vim.Datacenter], parts[0]).hostFolder
        for index, name in enumerate(parts[1:]):
            # Only the first segment may name the datacenter's host root itself (the
            # hostFolder object shares the "host" name).
            if index == 0 and getattr(entity, "name", None) == name:
                continue
            if isinstance(entity, vim.ResourcePool):
                # Child pools of a pool live in its resourcePool collection, not childEntity;
                # the collection is a list, so it must be searched instead of name-compared.
                child = next((pool for pool in entity.resourcePool if pool.name == name), None)
            else:
                # A cluster or host names its root pool through resourcePool (a single pool).
                root_pool = getattr(entity, "resourcePool", None)
                if root_pool is not None and root_pool.name == name:
                    entity = root_pool
                    continue
                child = next(
                    (entity_child for entity_child in getattr(entity, "childEntity", []) if entity_child.name == name),
                    None,
                )
            if child is None:
                raise ValueError(
                    f"'{name}' not found under '{getattr(entity, 'name', path)}' (resource pool path '{path}')."
                )
            entity = child

        if isinstance(entity, vim.ResourcePool):
            return entity
        if root_pool := getattr(entity, "resourcePool", None):
            return root_pool
        raise ValueError(f"Resource pool path '{path}' does not resolve to a resource pool.")

    def add_rdm_disk_to_vm(
        self,
        vm: vim.VirtualMachine,
        rdm_type: Literal["virtual", "physical"],
        *,
        enable_cbt: bool = False,
    ) -> None:
        """Add an RDM disk to an existing VM. Must be called post-clone since RDM requires VMFS datastore.

        Args:
            vm: The target VM object.
            rdm_type: "virtual" or "physical" compatibility mode.
            enable_cbt: When True (warm migration), enable per-disk CBT for the new RDM via
                extraConfig only. VM-level CBT is already set during clone; RDM is attached
                post-clone so its scsi bus:unit key must be added here.

        """
        lun_uuid = self.copyoffload_config["rdm_lun_uuid"]
        datastore_id = self.copyoffload_config["datastore_id"]

        compatibility_mode = "virtualMode" if rdm_type == "virtual" else "physicalMode"
        LOGGER.info(f"Adding RDM disk to VM '{vm.name}': type={rdm_type}, LUN={lun_uuid}")

        # Get VMFS datastore for RDM mapping file
        vmfs_datastore = self.get_obj([vim.Datastore], datastore_id)

        # Find SCSI controller and available unit
        scsi_controller = next(
            (dev for dev in vm.config.hardware.device if isinstance(dev, vim.vm.device.VirtualSCSIController)),
            None,
        )
        if not scsi_controller:
            raise ValueError(f"No SCSI controller found on VM '{vm.name}'")

        used_units = {dev.unitNumber for dev in vm.config.hardware.device if dev.controllerKey == scsi_controller.key}
        # Unit 7 reserved for SCSI controller
        unit_number = next((i for i in range(16) if i != 7 and i not in used_units), None)
        if unit_number is None:
            raise ValueError(f"No available unit number on VM '{vm.name}'")

        # Create RDM disk spec
        spec = vim.vm.device.VirtualDeviceSpec()
        spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
        spec.fileOperation = vim.vm.device.VirtualDeviceSpec.FileOperation.create

        disk = vim.vm.device.VirtualDisk()
        # Temporary key for new device; vSphere assigns actual key on creation
        disk.key = -101
        disk.controllerKey = scsi_controller.key
        disk.unitNumber = unit_number

        backing = vim.vm.device.VirtualDisk.RawDiskMappingVer1BackingInfo()
        backing.deviceName = f"/vmfs/devices/disks/{lun_uuid}"
        backing.compatibilityMode = compatibility_mode
        backing.datastore = vmfs_datastore
        if rdm_type == "virtual":
            backing.lunUuid = lun_uuid
            backing.diskMode = "persistent"
        else:
            backing.diskMode = "independent_persistent"

        disk.backing = backing
        spec.device = disk

        config_spec = vim.vm.ConfigSpec()
        config_spec.deviceChange = [spec]

        if enable_cbt:
            # Match clone_vm: per-disk extraConfig only (VM-level ctkEnabled was set at clone).
            cbt_key = f"scsi{scsi_controller.busNumber}:{unit_number}.ctkEnabled"
            existing_extra_config: dict[str, str] = {
                option.key: str(option.value) for option in (vm.config.extraConfig or [])
            }
            if existing_extra_config.get(cbt_key, "").lower() != "true":
                disk_cbt_option = vim.option.OptionValue()
                disk_cbt_option.key = cbt_key
                disk_cbt_option.value = "true"
                config_spec.extraConfig = [disk_cbt_option]
                LOGGER.info(f"Enabling CTK for RDM disk {cbt_key} on VM '{vm.name}'")
            else:
                LOGGER.info(f"CBT already enabled for RDM disk {cbt_key} on VM '{vm.name}'")

        task = vm.ReconfigVM_Task(spec=config_spec)
        self.wait_task(task=task, action_name=f"Adding RDM disk to VM {vm.name}", wait_timeout=120)
        LOGGER.info(f"Successfully added RDM disk to VM '{vm.name}'")

    def add_shared_rdm_disk(
        self,
        owner_vm: vim.VirtualMachine,
        consumer_vm: vim.VirtualMachine,
        rdm_type: Literal["virtual", "physical"],
    ) -> None:
        """Attach the same physical RDM LUN to two VMs as a disk Forklift recognizes as shared.

        Forklift's shared-disk detection (buildFileCount/applySharedFlags in the vsphere
        container) keys on the RDM mapping pointer file path (disk.File), not the LUN UUID --
        vSphere always creates a small per-VM mapping file for RDM, even though it maps a shared
        physical LUN. Calling add_rdm_disk_to_vm independently on two VMs produces two different
        mapping file paths, which Forklift never recognizes as shared. This creates the RDM
        mapping on owner_vm, reads back its actual mapping file path, then attaches consumer_vm
        to that same file -- vSphere's standard pattern for RDM-backed clustering (e.g. Windows
        Failover Clustering) -- with matching SCSI bus-sharing mode on dedicated controllers on
        both VMs.

        Must be called post-clone, after both VMs already exist (RDM requires a VMFS datastore).

        Args:
            owner_vm: The VM whose RDM mapping file is created fresh.
            consumer_vm: The VM attached to the owner's existing mapping file.
            rdm_type: "virtual" or "physical" compatibility mode.

        Raises:
            ValueError: If no available SCSI unit number is found on either VM's shared
                controller, or the owner's mapping file cannot be found after attaching it.
        """
        lun_uuid = self.copyoffload_config["rdm_lun_uuid"]
        datastore_id = self.copyoffload_config["datastore_id"]
        compatibility_mode = "virtualMode" if rdm_type == "virtual" else "physicalMode"
        vmfs_datastore = self.get_obj([vim.Datastore], datastore_id)

        owner_controller_key = self._add_shared_scsi_controller(owner_vm)
        consumer_controller_key = self._add_shared_scsi_controller(consumer_vm)

        owner_filename = self._attach_rdm_device(
            vm=owner_vm,
            controller_key=owner_controller_key,
            lun_uuid=lun_uuid,
            datastore=vmfs_datastore,
            compatibility_mode=compatibility_mode,
            rdm_type=rdm_type,
        )

        self._attach_rdm_device(
            vm=consumer_vm,
            controller_key=consumer_controller_key,
            lun_uuid=lun_uuid,
            datastore=vmfs_datastore,
            compatibility_mode=compatibility_mode,
            rdm_type=rdm_type,
            existing_filename=owner_filename,
        )
        LOGGER.info(
            f"Shared RDM LUN {lun_uuid} attached: owner='{owner_vm.name}' created mapping file "
            f"'{owner_filename}', consumer='{consumer_vm.name}' attached to the same file"
        )

    def link_shared_rdm_disks(
        self,
        owner_vm_name: str,
        consumer_vm_name: str,
        rdm_type: Literal["virtual", "physical"],
    ) -> None:
        """Shut down two VMs and link them to the same shared RDM LUN.

        Convenience orchestration over ``add_shared_rdm_disk``: looks up both VMs by name,
        gracefully shuts down their guest OSes (RDM reconfiguration and Forklift's shared-disk
        readiness checks require powered-off VMs), then attaches the owner's RDM mapping file
        to the consumer.

        Args:
            owner_vm_name: Name of the VM whose RDM mapping file is created fresh.
            consumer_vm_name: Name of the VM attached to the owner's mapping file.
            rdm_type: "virtual" or "physical" compatibility mode.

        Raises:
            ValueError: If either VM cannot be found by name, or propagated from
                ``add_shared_rdm_disk``.
        """
        owner_vm = self.get_vm_by_name(query=owner_vm_name)
        consumer_vm = self.get_vm_by_name(query=consumer_vm_name)
        self.shutdown_vm_guest(vm=owner_vm)
        self.shutdown_vm_guest(vm=consumer_vm)
        self.add_shared_rdm_disk(owner_vm=owner_vm, consumer_vm=consumer_vm, rdm_type=rdm_type)

    def _add_shared_scsi_controller(self, vm: vim.VirtualMachine) -> int:
        """Add a dedicated SCSI controller with physical bus sharing, for shared RDM disks.

        A separate controller (not the boot disk's) is required: vSphere does not allow a
        controller holding non-shared disks to also use shared bus sharing. physicalSharing
        (rather than virtualSharing) is used so the two VMs can run on different ESXi hosts,
        since this suite does not force clone_to_same_host for shared-RDM test scenarios.

        Args:
            vm: The target VM object.

        Returns:
            int: The controller key vSphere assigned to the new controller.

        Raises:
            ValueError: If no SCSI bus number (0-3) is available, or the newly added controller
                cannot be found after the reconfigure task.
        """
        existing_controllers = [
            dev for dev in vm.config.hardware.device if isinstance(dev, vim.vm.device.VirtualSCSIController)
        ]
        existing_keys = {dev.key for dev in existing_controllers}
        used_bus_numbers = {dev.busNumber for dev in existing_controllers}
        bus_number = next((i for i in range(4) if i not in used_bus_numbers), None)
        if bus_number is None:
            raise ValueError(f"No available SCSI bus number (0-3) on VM '{vm.name}' for a shared controller")

        controller = vim.vm.device.ParaVirtualSCSIController()
        controller.key = -200
        controller.busNumber = bus_number
        controller.sharedBus = vim.vm.device.VirtualSCSIController.Sharing.physicalSharing

        spec = vim.vm.device.VirtualDeviceSpec()
        spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
        spec.device = controller

        config_spec = vim.vm.ConfigSpec()
        config_spec.deviceChange = [spec]

        task = vm.ReconfigVM_Task(spec=config_spec)
        self.wait_task(task=task, action_name=f"Adding shared SCSI controller to VM {vm.name}", wait_timeout=120)

        new_controller = next(
            (
                dev
                for dev in vm.config.hardware.device
                if isinstance(dev, vim.vm.device.VirtualSCSIController) and dev.key not in existing_keys
            ),
            None,
        )
        if new_controller is None:
            raise ValueError(f"Failed to find newly added shared SCSI controller on VM '{vm.name}'")
        return new_controller.key

    def _attach_rdm_device(
        self,
        vm: vim.VirtualMachine,
        controller_key: int,
        lun_uuid: str,
        datastore: vim.Datastore,
        compatibility_mode: str,
        rdm_type: Literal["virtual", "physical"],
        existing_filename: str | None = None,
    ) -> str:
        """Add an RDM disk device to a VM, creating a fresh mapping file or reusing an existing one.

        Args:
            vm: The target VM object.
            controller_key: Key of the SCSI controller to attach the disk to.
            lun_uuid: LUN UUID (naa.xxx) to map.
            datastore: VMFS datastore for the RDM mapping file.
            compatibility_mode: "virtualMode" or "physicalMode".
            rdm_type: "virtual" or "physical" compatibility mode.
            existing_filename: When set, attaches to this existing mapping file instead of
                creating a new one -- used to make a second VM share the first VM's RDM mapping.

        Returns:
            str: The datastore path of the RDM mapping file backing the new disk -- either
                `existing_filename` or the one vSphere just created.

        Raises:
            ValueError: If no available SCSI unit number is found on the controller, or the
                newly added disk cannot be found after the reconfigure task.
        """
        existing_disk_keys = {
            dev.key for dev in vm.config.hardware.device if isinstance(dev, vim.vm.device.VirtualDisk)
        }
        used_units = {dev.unitNumber for dev in vm.config.hardware.device if dev.controllerKey == controller_key}
        unit_number = next((i for i in range(16) if i != 7 and i not in used_units), None)
        if unit_number is None:
            raise ValueError(f"No available unit number on shared SCSI controller for VM '{vm.name}'")

        spec = vim.vm.device.VirtualDeviceSpec()
        spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
        if existing_filename is None:
            spec.fileOperation = vim.vm.device.VirtualDeviceSpec.FileOperation.create

        disk = vim.vm.device.VirtualDisk()
        disk.key = -101
        disk.controllerKey = controller_key
        disk.unitNumber = unit_number

        backing = vim.vm.device.VirtualDisk.RawDiskMappingVer1BackingInfo()
        backing.compatibilityMode = compatibility_mode
        backing.datastore = datastore
        if existing_filename is not None:
            backing.fileName = existing_filename
        else:
            backing.deviceName = f"/vmfs/devices/disks/{lun_uuid}"
        if rdm_type == "virtual":
            backing.lunUuid = lun_uuid
            backing.diskMode = "persistent"
        else:
            backing.diskMode = "independent_persistent"
        disk.backing = backing
        spec.device = disk

        config_spec = vim.vm.ConfigSpec()
        config_spec.deviceChange = [spec]

        task = vm.ReconfigVM_Task(spec=config_spec)
        self.wait_task(task=task, action_name=f"Attaching shared RDM disk to VM {vm.name}", wait_timeout=120)

        new_disk = next(
            (
                dev
                for dev in vm.config.hardware.device
                if isinstance(dev, vim.vm.device.VirtualDisk) and dev.key not in existing_disk_keys
            ),
            None,
        )
        if new_disk is None:
            raise ValueError(f"Failed to find newly attached RDM disk on VM '{vm.name}'")
        return new_disk.backing.fileName

    @staticmethod
    def _get_nic_network_id(nic: vim.vm.device.VirtualEthernetCard) -> str:
        """Return a stable network identifier from a NIC's backing.

        Used to determine whether two NICs share the same network.

        Args:
            nic (vim.vm.device.VirtualEthernetCard): NIC whose backing is inspected.

        Returns:
            str: The DVS portgroup key (distributed backing) or the device name
                (standard backing); an empty string for any other backing type.
        """
        backing = nic.backing
        if isinstance(backing, vim.vm.device.VirtualEthernetCard.DistributedVirtualPortBackingInfo):
            return backing.port.portgroupKey
        if isinstance(backing, vim.vm.device.VirtualEthernetCard.NetworkBackingInfo):
            return backing.deviceName
        return ""

    def add_nic(self, vm: vim.VirtualMachine, connected: bool) -> str | None:
        """Add a NIC to the VM by duplicating an existing secondary NIC, and return its MAC.

        Rather than building a network reference from scratch (which requires a valid DVS
        portgroupKey/switchUuid or standard network ref), this duplicates the backing of
        the first existing NIC that is not on the pod network. That guarantees the new NIC
        lands on a valid, migratable secondary network. This is why the function requires
        an existing secondary NIC to copy from.

        Returns None if the VM has no NIC on a secondary network to copy.

        This reconfigures the VM's hardware after it was already synced to the Forklift
        inventory, so the caller must force an inventory refresh and wait for the new NIC
        to appear before creating the NetworkMap (see
        wait_for_added_nics_in_forklift_inventory). Otherwise the NetworkMap is built from
        stale inventory and Forklift drops the added NIC during VM creation.

        Args:
            vm (vim.VirtualMachine): The target VM object (must be a clone).
            connected (bool): Whether the NIC starts connected (startConnected flag).

        Returns:
            str | None: MAC address VMware assigned to the new NIC (lowercase), or None
                if the VM has no secondary-network NIC to copy.

        Raises:
            ValueError: If the VM has no NICs, the secondary NIC has an unsupported
                backing type, or the reconfig task fails.
        """
        # Baseline: the pod network is taken from the first NIC, so we need at least one NIC.
        # (existing_nics[0] below would IndexError otherwise.)
        existing_nics = [dev for dev in vm.config.hardware.device if isinstance(dev, vim.vm.device.VirtualEthernetCard)]
        if not existing_nics:
            raise ValueError(f"VM '{vm.name}' has no existing NICs")

        existing_nic_keys = {dev.key for dev in existing_nics}
        pod_network_id = self._get_nic_network_id(existing_nics[0])

        secondary_nic = next(
            (nic for nic in existing_nics if self._get_nic_network_id(nic) != pod_network_id),
            None,
        )

        if secondary_nic is None:
            LOGGER.info(f"VM '{vm.name}' has no NIC on a secondary network — skipping secondary NIC clone")
            return None

        # Backing construction: replicate the secondary NIC's backing (distributed or standard).
        source_backing = secondary_nic.backing
        if isinstance(source_backing, vim.vm.device.VirtualEthernetCard.DistributedVirtualPortBackingInfo):
            network_backing = vim.vm.device.VirtualEthernetCard.DistributedVirtualPortBackingInfo()
            network_backing.port = vim.dvs.PortConnection()
            network_backing.port.portgroupKey = source_backing.port.portgroupKey
            network_backing.port.switchUuid = source_backing.port.switchUuid
        elif isinstance(source_backing, vim.vm.device.VirtualEthernetCard.NetworkBackingInfo):
            network_backing = vim.vm.device.VirtualEthernetCard.NetworkBackingInfo()
            network_backing.deviceName = source_backing.deviceName
            if source_backing.network:
                network_backing.network = source_backing.network
        else:
            raise ValueError(
                f"VM '{vm.name}' secondary NIC has unsupported backing type '{type(source_backing).__name__}'"
            )
        LOGGER.info(
            f"VM '{vm.name}': attaching NIC (connected={connected}) to secondary network "
            f"(id={self._get_nic_network_id(secondary_nic)})"
        )

        # Device reconfiguration: build and apply the add-NIC reconfig task.
        nic = vim.vm.device.VirtualVmxnet3()
        nic.backing = network_backing
        nic.connectable = vim.vm.device.VirtualDevice.ConnectInfo()
        nic.connectable.startConnected = connected
        nic.connectable.connected = connected
        nic.connectable.allowGuestControl = True

        spec = vim.vm.device.VirtualDeviceSpec()
        spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
        spec.device = nic

        config_spec = vim.vm.ConfigSpec()
        config_spec.deviceChange = [spec]

        task = vm.ReconfigVM_Task(spec=config_spec)
        self.wait_task(task=task, action_name=f"Adding NIC to VM '{vm.name}'", wait_timeout=120)

        # Result discovery: find the newly added NIC (the one whose key is new) and return its MAC.
        new_nics = [
            dev
            for dev in vm.config.hardware.device
            if isinstance(dev, vim.vm.device.VirtualEthernetCard) and dev.key not in existing_nic_keys
        ]
        if not new_nics:
            raise ValueError(f"NIC was not found on VM '{vm.name}' after reconfig task completed")

        mac = new_nics[0].macAddress.lower()
        LOGGER.info(f"Added NIC (connected={connected}) to VM '{vm.name}': MAC={mac}")
        return mac

    def change_disk_mode(
        self,
        vm: vim.VirtualMachine,
        disk_mode: str,
        skip_unit_numbers: tuple[int, ...] = (0,),
    ) -> None:
        """Change the disk mode for non-OS disks on a VM via ReconfigVM_Task.

        The VM must be powered off before calling this method.

        Args:
            vm (vim.VirtualMachine): The vSphere VM object to reconfigure.
            disk_mode (str): Target disk mode (e.g., "independent_nonpersistent",
                "independent_persistent", "persistent").
            skip_unit_numbers (tuple[int, ...]): Unit numbers to skip.
                Defaults to (0,) to preserve the OS disk.

        Raises:
            ValueError: If the VM is not powered off or no eligible disks are found.
        """
        power_state: str = vm.runtime.powerState
        if power_state != "poweredOff":
            raise ValueError(f"VM '{vm.name}' must be powered off to change disk mode, current state: '{power_state}'")

        disks: list[vim.vm.device.VirtualDisk] = [
            dev
            for dev in vm.config.hardware.device
            if isinstance(dev, vim.vm.device.VirtualDisk) and dev.unitNumber not in skip_unit_numbers
        ]

        if not disks:
            raise ValueError(f"No eligible disks found on VM '{vm.name}' (skipping units {skip_unit_numbers})")

        device_changes: list[vim.vm.device.VirtualDeviceSpec] = []
        for disk in disks:
            spec = vim.vm.device.VirtualDeviceSpec()
            spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.edit
            spec.device = disk
            spec.device.backing.diskMode = disk_mode
            device_changes.append(spec)
            LOGGER.info(f"VM '{vm.name}': changing disk unit {disk.unitNumber} mode to '{disk_mode}'")

        config_spec = vim.vm.ConfigSpec()
        config_spec.deviceChange = device_changes

        task = vm.ReconfigVM_Task(spec=config_spec)
        self.wait_task(
            task=task, action_name=f"Changing disk mode to '{disk_mode}' on VM '{vm.name}'", wait_timeout=120
        )
        LOGGER.info(f"Successfully changed disk mode to '{disk_mode}' on {len(disks)} disk(s) of VM '{vm.name}'")

    def _get_add_disk_device_specs(
        self,
        source_vm: vim.VirtualMachine,
        disks_to_add: list[dict[str, Any]],
        clone_vm_name: str,
        target_datastore: vim.Datastore,
    ) -> list[vim.vm.device.VirtualDeviceSpec]:
        """Helper method to generate VirtualDeviceSpec for adding new disks.

        Args:
            source_vm: The source VM object.
            disks_to_add: List of dictionaries, each specifying details for a new disk.
            clone_vm_name: The name of the cloned VM.
            target_datastore: The default datastore where new disks should be created.

        Returns:
            A list of VirtualDeviceSpec objects for the new disks.

        Raises:
            VmCloneError: If no SCSI controller/unit is available or required datastore config is missing.

        """
        device_changes = []
        scsi_controller = next(
            (
                device
                for device in source_vm.config.hardware.device
                if isinstance(device, vim.vm.device.VirtualSCSIController)
            ),
            None,
        )
        if not scsi_controller:
            raise VmCloneError(f"Could not find a SCSI controller on VM '{source_vm.name}' to add new disks.")

        used_unit_numbers = {
            device.unitNumber
            for device in source_vm.config.hardware.device
            if device.controllerKey == scsi_controller.key
        }
        available_unit_number = next((i for i in range(16) if i != 7 and i not in used_unit_numbers), None)
        if available_unit_number is None:
            raise VmCloneError(f"No available unit number on SCSI controller for VM '{source_vm.name}'.")

        # Get secondary and non-XCOPY datastores if configured
        secondary_datastore_id = (
            self.copyoffload_config.get("secondary_datastore_id") if self.copyoffload_config else None
        )
        non_xcopy_datastore_id = (
            self.copyoffload_config.get("non_xcopy_datastore_id") if self.copyoffload_config else None
        )

        secondary_datastore = None
        non_xcopy_datastore = None

        if secondary_datastore_id:
            try:
                secondary_datastore = self.get_obj([vim.Datastore], secondary_datastore_id)
            except ValueError:
                raise VmCloneError(
                    f"Secondary datastore not found. MoID '{secondary_datastore_id}' is invalid or not accessible."
                ) from None
            LOGGER.info("Secondary datastore available: %s (%s)", secondary_datastore.name, secondary_datastore_id)

        if non_xcopy_datastore_id:
            try:
                non_xcopy_datastore = self.get_obj([vim.Datastore], non_xcopy_datastore_id)
            except ValueError:
                raise VmCloneError(
                    f"Non-XCOPY datastore not found. MoID '{non_xcopy_datastore_id}' is invalid or not accessible."
                ) from None
            LOGGER.info("Non-XCOPY datastore available: %s (%s)", non_xcopy_datastore.name, non_xcopy_datastore_id)

        resolved_datastores: dict[str | None, vim.Datastore] = {}

        def _resolve_datastore(disk_datastore_id: str | None) -> vim.Datastore:
            """Helper to resolve datastore ID to datastore object.

            Args:
                disk_datastore_id: Datastore ID from disk config (may be special keyword or MoID)

            Returns:
                Resolved datastore object

            Raises:
                VmCloneError: If datastore is not found or not configured

            """
            if disk_datastore_id in resolved_datastores:
                return resolved_datastores[disk_datastore_id]
            if disk_datastore_id is None:
                resolved = target_datastore
            else:
                if not disk_datastore_id:
                    raise VmCloneError(ERR_EMPTY_DISK_DATASTORE_ID)
                # Compare symbolic keys directly — resolving to MoID and comparing would
                # always match since both sides come from the same config key (krcmarik).
                if disk_datastore_id == SYMBOLIC_SECONDARY_DATASTORE and secondary_datastore:
                    resolved = secondary_datastore
                elif disk_datastore_id == SYMBOLIC_NON_XCOPY_DATASTORE and non_xcopy_datastore:
                    resolved = non_xcopy_datastore
                else:
                    try:
                        resolved_moid = resolve_datastore_moid_from_disk_config(
                            disk_datastore_id=disk_datastore_id,
                            copyoffload_config=self.copyoffload_config or {},
                        )
                    except ValueError as err:
                        raise VmCloneError(str(err)) from err
                    try:
                        resolved = self.get_obj([vim.Datastore], resolved_moid)
                    except ValueError:
                        raise VmCloneError(format_custom_datastore_not_found_message(resolved_moid)) from None
            resolved_datastores[disk_datastore_id] = resolved
            return resolved

        # Validate datastore capacity per datastore (group disks by datastore)
        datastore_capacity_requirements: dict[str, float] = {}
        for disk in disks_to_add:
            # Determine which datastore this disk will use
            resolved_datastore = _resolve_datastore(disk.get("datastore_id"))
            datastore_moid = resolved_datastore._moId

            # Calculate required space per datastore (only for thick disks)
            if disk.get("provision_type", "thin").lower() != "thin":
                datastore_capacity_requirements[datastore_moid] = (
                    datastore_capacity_requirements.get(datastore_moid, 0) + disk["size_gb"]
                )

        # Validate capacity for each datastore
        for ds_id, required_gb in datastore_capacity_requirements.items():
            if ds_id == target_datastore._moId:
                datastore = target_datastore
            elif secondary_datastore and ds_id == secondary_datastore._moId:
                datastore = secondary_datastore
            elif non_xcopy_datastore and ds_id == non_xcopy_datastore._moId:
                datastore = non_xcopy_datastore
            else:
                datastore = self.get_obj([vim.Datastore], ds_id)
            available_space_gb = datastore.summary.freeSpace / (1024**3)
            if required_gb > available_space_gb:
                raise VmCloneError(
                    format_insufficient_capacity_message(datastore.name, required_gb, available_space_gb),
                )
            LOGGER.info(format_capacity_validation_log(datastore.name, required_gb, available_space_gb))

        new_disk_key_counter = -101
        for disk in disks_to_add:
            # Determine which datastore to use for this disk
            disk_datastore_id: str | None = disk.get("datastore_id")
            LOGGER.info("Processing disk %s: datastore_id from config = '%s'", available_unit_number, disk_datastore_id)

            # Resolve datastore using centralized logic
            disk_datastore = _resolve_datastore(disk_datastore_id)
            LOGGER.info(
                f"Disk {available_unit_number}: Using datastore '{disk_datastore.name}' (ID: {disk_datastore._moId})"
            )
            new_disk_spec = vim.vm.device.VirtualDeviceSpec()
            new_disk_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
            new_disk_spec.fileOperation = vim.vm.device.VirtualDeviceSpec.FileOperation.create
            new_disk_spec.device = vim.vm.device.VirtualDisk()
            new_disk_spec.device.key = new_disk_key_counter
            new_disk_spec.device.controllerKey = scsi_controller.key
            new_disk_spec.device.unitNumber = available_unit_number
            new_disk_spec.device.capacityInKB = disk["size_gb"] * 1024 * 1024

            backing_info = vim.vm.device.VirtualDisk.FlatVer2BackingInfo()
            backing_info.diskMode = disk.get("disk_mode", "persistent")

            # Set datastore and fileName for backing info
            # IMPORTANT: Both datastore object and fileName must be set to force disk creation on correct datastore
            backing_info.datastore = disk_datastore

            datastore_path = disk.get("datastore_path")
            if datastore_path:
                full_path = (
                    f"[{disk_datastore.name}] {datastore_path}/{clone_vm_name}_disk_{available_unit_number}.vmdk"
                )
                LOGGER.info(f"Ensuring directory '[{disk_datastore.name}] {datastore_path}' exists on datastore.")
                try:
                    file_manager = self.content.fileManager
                    datacenter = self.api.content.rootFolder.childEntity[0]
                    dir_path_for_creation = f"[{disk_datastore.name}] {datastore_path}"
                    file_manager.MakeDirectory(
                        name=dir_path_for_creation,
                        datacenter=datacenter,
                        createParentDirectories=True,
                    )
                except (vim.fault.FileAlreadyExists, vim.fault.CannotCreateFile):
                    LOGGER.debug("Directory '%s' already exists, proceeding.", datastore_path)
                except Exception as e:
                    LOGGER.warning("Could not automatically create directory '%s': %s", datastore_path, e)
                backing_info.fileName = full_path
                LOGGER.info("Disk %s: fileName set to custom path: %s", available_unit_number, full_path)
            else:
                # Set fileName to force vSphere to create disk on specified datastore
                backing_info.fileName = f"[{disk_datastore.name}]"
                LOGGER.info(
                    f"Disk {available_unit_number}: fileName set to [{disk_datastore.name}] "
                    f"to force creation on this datastore",
                )

            provision_type_config = self.DISK_PROVISION_TYPE_MAP.get(
                disk.get("provision_type", "thin").lower(),
                self.DISK_PROVISION_TYPE_MAP["thin"],
            )
            backing_info.thinProvisioned = provision_type_config["thinProvisioned"]
            backing_info.eagerlyScrub = provision_type_config["eagerlyScrub"]
            LOGGER.info(f"Disk {available_unit_number}: provisioning type: {disk.get('provision_type', 'thin')}")

            new_disk_spec.device.backing = backing_info
            device_changes.append(new_disk_spec)
            available_unit_number += 1
            # Skip unit 7 (reserved for SCSI controller)
            if available_unit_number == 7:
                available_unit_number += 1
            new_disk_key_counter -= 1
        LOGGER.info(f"Configured {len(disks_to_add)} new disks for cloning")
        return device_changes

    def clone_vm(
        self,
        source_vm_name: str,
        clone_vm_name: str,
        session_uuid: str,
        power_on: bool = False,
        regenerate_mac: bool = True,
        **kwargs: Any,
    ) -> vim.VirtualMachine:
        """Clones a virtual machine from an existing VM or template.

        Args:
            source_vm_name: The name of the VM or template to clone from.
            clone_vm_name: The name for the new cloned VM.
            session_uuid: A unique identifier for the session, used for naming.
            power_on: Whether to power on the VM after cloning. Defaults to False.
            regenerate_mac: Whether to regenerate MAC addresses for network interfaces.
                          Prevents MAC address conflicts between cloned VMs. Default: True.
            **kwargs: Additional keyword arguments for cloning options:
                - add_disks (list[dict], optional): A list of dictionaries, where each dict
                    defines a new disk to be added to the cloned VM.
                    Supported keys for each disk dict:
                      * 'size_gb' (int): The size of the disk in gigabytes.
                      * 'provision_type' (str): 'thin', 'thick-lazy', or 'thick-eager'.
                      * 'disk_mode' (str): e.g., 'persistent', 'independent_persistent'.
                      * 'datastore_path' (str, optional): A custom folder path on the datastore
                          where the disk's .vmdk file should be placed.
                          E.g., "shared_disks". If not provided, defaults to the VM's main folder.
                - target_datastore_id (str, optional): The MoRef ID of the specific datastore
                    to use for the cloned VM and all its disks.
                    If not provided, defaults to the source VM's datastore.
                - preserve_name_format (bool, optional): Whether to preserve the original clone_vm_name
                    format (e.g., capitals, underscores) instead of the default
                    sanitization. Used for testing non-conforming name handling.
                    Defaults to False.

        Returns:
            vim.VirtualMachine: The cloned VM object.

        Raises:
            ValueError: If the session_uuid is too long to build a valid clone name within
                      63 characters when preserve_name_format is True, or if a network
                      device has no deviceInfo in the source VM config.
            VmCloneError: If the datastore or resource pool cannot be determined, or if
                        cloning fails.

        """
        # Check if we should preserve the original name format (for non-conforming name tests)
        preserve_name_format = kwargs.get("preserve_name_format", False)
        if preserve_name_format:
            # Keep the original name format with capitals and underscores, just add UUID suffix
            random_suffix = shortuuid.ShortUUID().random(length=4).lower()
            prefix = f"{session_uuid}-"
            suffix = f"-{random_suffix}"
            base = clone_vm_name
            max_base_len = 63 - len(prefix) - len(suffix)
            if max_base_len < 1:
                raise ValueError(f"Cannot build clone VM name within 63 characters. session_uuid='{session_uuid}'")
            if len(prefix + base + suffix) > 63:
                LOGGER.warning(
                    "VM name '%s' is too long (%s > 63). Truncating base name.",
                    prefix + base + suffix,
                    len(prefix + base + suffix),
                )
                base = base[:max_base_len].rstrip("-")
            clone_vm_name = f"{prefix}{base}{suffix}"
            LOGGER.info("Preserving original name format: '%s'", clone_vm_name)
        else:
            clone_vm_name = self._generate_clone_vm_name(session_uuid=session_uuid, base_name=clone_vm_name)
        LOGGER.info(f"Starting clone process for '{clone_vm_name}' from '{source_vm_name}'")

        source_vm = self.get_obj([vim.VirtualMachine], source_vm_name)

        relocate_spec = vim.vm.RelocateSpec()

        target_datastore_id = kwargs.get("target_datastore_id")
        if target_datastore_id:
            # Support string resolution for special datastore keywords
            datastore_keywords = {
                "non_xcopy_datastore_id": ("non-XCOPY target", "Non-XCOPY"),
                "secondary_datastore_id": ("secondary target", "Secondary"),
            }

            if target_datastore_id in datastore_keywords:
                log_prefix, error_prefix = datastore_keywords[target_datastore_id]
                if not self.copyoffload_config or target_datastore_id not in self.copyoffload_config:
                    raise VmCloneError(
                        f"target_datastore_id='{target_datastore_id}' requires copyoffload.{target_datastore_id} to be configured"
                    )
                actual_datastore_id = self.copyoffload_config[target_datastore_id]
                if not actual_datastore_id:
                    raise VmCloneError(f"copyoffload.{target_datastore_id} is empty")
                try:
                    target_datastore = self.get_obj([vim.Datastore], actual_datastore_id)
                except ValueError as exc:
                    raise VmCloneError(
                        f"{error_prefix} datastore not found. MoID '{actual_datastore_id}' is invalid or not accessible"
                    ) from exc
                LOGGER.info(f"Using {log_prefix} datastore: {target_datastore.name} ({actual_datastore_id})")
            else:
                # Regular MoRef ID or datastore name
                target_datastore = self.get_obj([vim.Datastore], target_datastore_id)
                LOGGER.info(f"Using target datastore from config: {target_datastore.name} ({target_datastore_id})")
        elif source_vm.datastore:
            target_datastore = source_vm.datastore[0]
            LOGGER.info(f"Using source VM's default datastore: {target_datastore.name}")
        else:
            raise VmCloneError(f"Could not determine a target datastore for cloning '{source_vm_name}'.")

        relocate_spec.datastore = target_datastore  # Ensure relocate_spec uses the determined datastore

        # Handle target ESXi host specification
        target_esxi_host = kwargs.get("target_esxi_host")
        host_obj = None
        if target_esxi_host:
            host_obj = self.get_obj([vim.HostSystem], target_esxi_host)
            relocate_spec.host = host_obj
            LOGGER.info(f"Using target host from config: {host_obj.name}")

        # Determine resource pool with priority order:
        # 1. Explicit config (copyoffload.resource_pool) - user override
        # 2. Target host's pool - automatic compatibility when host is specified
        # 3. Source VM's pool - preserve original location
        # 4. Cluster search - fallback for templates (with datastore compatibility check)
        configured_pool_name = self.copyoffload_config.get("resource_pool") if self.copyoffload_config else None
        if configured_pool_name:
            # Use explicitly configured resource pool (highest priority)
            relocate_spec.pool = self.get_obj([vim.ResourcePool], configured_pool_name)
            LOGGER.info(f"Using configured resource pool: {configured_pool_name}")
        elif host_obj:
            # When a target host is specified, use its parent compute resource's pool to ensure compatibility
            relocate_spec.pool = host_obj.parent.resourcePool
            LOGGER.info(f"Using resource pool from target host's compute resource: {host_obj.parent.name}")
        elif source_vm.resourcePool:
            # Use source VM's resource pool if available
            relocate_spec.pool = source_vm.resourcePool
            LOGGER.info("Using source VM's resource pool")
        else:
            # If source is a template with no pool, find a compatible one from the cluster
            # Verify datastore accessibility to avoid incompatible pool selection
            container = self.view_manager.CreateContainerView(self.content.rootFolder, [vim.ComputeResource], True)
            try:
                view = container.view  # type: ignore[attr-defined]
                for compute_resource in view:
                    if not compute_resource.resourcePool:
                        continue
                    # Verify target datastore is accessible from this compute resource
                    if target_datastore in compute_resource.datastore:
                        relocate_spec.pool = compute_resource.resourcePool
                        LOGGER.info(
                            f"Using resource pool from compute resource '{compute_resource.name}' "
                            f"(datastore compatible)"
                        )
                        break
            finally:
                container.Destroy()

        if not relocate_spec.pool:
            raise VmCloneError("Could not determine a valid resource pool for cloning.")

        config_spec = vim.vm.ConfigSpec()
        device_changes = []

        disk_type = kwargs.get("disk_type")
        if disk_type:
            disk_config = self.DISK_TYPE_MAP.get(disk_type.lower())
            if disk_config:
                relocate_spec.transform, log_message = disk_config
                LOGGER.info(log_message)
            else:
                LOGGER.warning("Disk type '%s' not recognized. Using vSphere default.", disk_type)

            if disk_type.lower() == "thick-eager":
                disk_locators: list[vim.vm.RelocateSpec.DiskLocator] = []
                for device in source_vm.config.hardware.device:
                    if not isinstance(device, vim.vm.device.VirtualDisk):
                        continue
                    if not isinstance(device.backing, vim.vm.device.VirtualDisk.FlatVer2BackingInfo):
                        LOGGER.debug(
                            f"Skipping non-flat disk '{device.deviceInfo.label}' for eager scrub configuration."
                        )
                        continue
                    locator = vim.vm.RelocateSpec.DiskLocator()
                    locator.diskId = device.key
                    locator.datastore = target_datastore
                    locator.diskBackingInfo = vim.vm.device.VirtualDisk.FlatVer2BackingInfo()
                    locator.diskBackingInfo.eagerlyScrub = True
                    locator.diskBackingInfo.thinProvisioned = False
                    disk_locators.append(locator)
                relocate_spec.disk = disk_locators
                if not disk_locators:
                    LOGGER.warning(
                        f"thick-eager requested but no FlatVer2BackingInfo disks found on '{source_vm.name}'; "
                        f"clone will not be eager-zeroed."
                    )
                else:
                    LOGGER.info(f"Set eagerlyScrub=True on {len(disk_locators)} disk(s) for thick-eager provisioning.")

        # Handle adding new disks - RDM disks are filtered out and added post-clone
        disks_to_add = kwargs.get("add_disks", [])
        rdm_disks = [d for d in disks_to_add if "rdm_type" in d]
        regular_disks = [d for d in disks_to_add if "rdm_type" not in d]

        if regular_disks:
            disk_device_specs = self._get_add_disk_device_specs(
                source_vm=source_vm,
                disks_to_add=regular_disks,
                clone_vm_name=clone_vm_name,
                target_datastore=target_datastore,
            )
            device_changes.extend(disk_device_specs)

        uppercase_mac_nics: set[str] = set()
        if regenerate_mac:
            source_config = source_vm.config
            if source_config and source_config.hardware and source_config.hardware.device:
                for device in source_config.hardware.device:
                    if isinstance(device, vim.vm.device.VirtualEthernetCard):
                        if not device.deviceInfo:
                            raise ValueError(f"Device has no deviceInfo in VM '{source_vm_name}' config")
                        nic_label = device.deviceInfo.label
                        if device.addressType == "manual":
                            # VMware generates lowercase MACs by default. Only uppercase manual MACs
                            # need post-clone restoration — lowercase manual MACs get a new generated
                            # MAC that already matches the expected case/format.
                            if device.macAddress != device.macAddress.lower():
                                uppercase_mac_nics.add(nic_label)
                        nic = copy.copy(device)
                        nic.addressType = "generated"
                        nic.macAddress = ""
                        device_spec = vim.vm.device.VirtualDeviceSpec()
                        device_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.edit
                        device_spec.device = nic
                        device_changes.append(device_spec)
                        LOGGER.info(f"Configured MAC regeneration for network device: {nic_label}")

        if device_changes:
            config_spec.deviceChange = device_changes
            LOGGER.info(f"Applied {len(device_changes)} device changes to the clone specification.")

        # Enable Change Block Tracking (CBT) only for warm migrations
        enable_ctk = kwargs.get("enable_ctk", False)
        if enable_ctk:
            LOGGER.info("Enabling Change Block Tracking (CBT) for warm migration")
            cbt_option = vim.option.OptionValue()
            cbt_option.key = "ctkEnabled"
            cbt_option.value = "true"

            # Enable CTK on all disks (required for warm migration
            extra_config_options = [cbt_option]
            source_config = source_vm.config
            if source_config and source_config.hardware and source_config.hardware.device:
                for device in source_config.hardware.device:
                    if isinstance(device, vim.vm.device.VirtualDisk):
                        controller_key = device.controllerKey
                        unit_number = device.unitNumber
                        # Find the controller to get the bus number
                        for controller in source_config.hardware.device:
                            if hasattr(controller, "key") and controller.key == controller_key:
                                if isinstance(controller, vim.vm.device.VirtualSCSIController):
                                    bus_number = controller.busNumber
                                    disk_cbt_option = vim.option.OptionValue()
                                    disk_cbt_option.key = f"scsi{bus_number}:{unit_number}.ctkEnabled"
                                    disk_cbt_option.value = "true"
                                    extra_config_options.append(disk_cbt_option)
                                    LOGGER.info("Enabling CTK for disk scsi%s:%s", bus_number, unit_number)
                                break

            # Mirror the unit allocation logic from _get_add_disk_device_specs
            scsi_controller = None
            if source_config and source_config.hardware and source_config.hardware.device:
                scsi_controller = next(
                    (
                        device
                        for device in source_config.hardware.device
                        if isinstance(device, vim.vm.device.VirtualSCSIController)
                    ),
                    None,
                )
            if scsi_controller and regular_disks:
                used_unit_numbers = {
                    device.unitNumber
                    for device in source_config.hardware.device
                    if device.controllerKey == scsi_controller.key
                }
                available_unit = next((i for i in range(16) if i != 7 and i not in used_unit_numbers), None)
                bus_number = scsi_controller.busNumber
                current_unit = available_unit
                for _ in regular_disks:
                    if current_unit is not None:
                        disk_cbt_option = vim.option.OptionValue()
                        disk_cbt_option.key = f"scsi{bus_number}:{current_unit}.ctkEnabled"
                        disk_cbt_option.value = "true"
                        extra_config_options.append(disk_cbt_option)
                        LOGGER.info("Enabling CTK for new disk scsi%s:%s", bus_number, current_unit)
                        current_unit += 1
                        # Skip unit 7 (reserved for SCSI controller)
                        if current_unit == 7:
                            current_unit += 1

            if config_spec.extraConfig:
                config_spec.extraConfig.extend(extra_config_options)
            else:
                config_spec.extraConfig = extra_config_options
            LOGGER.info(
                "Enabled Change Block Tracking (CBT) on cloned VM '%s' and %s disk(s)",
                clone_vm_name,
                len(extra_config_options) - 1,
            )
        else:
            LOGGER.debug("Skipping CTK configuration (not needed for cold migration)")

        clone_spec = vim.vm.CloneSpec(
            location=relocate_spec,
            powerOn=power_on,
            template=False,
            config=config_spec,
        )

        _ensure_datastore_space(
            source_vm=source_vm,
            datastore=target_datastore,
            # Same source of truth as _get_add_disk_device_specs: only thick disks need full capacity.
            extra_bytes=sum(
                disk["size_gb"] * 1024**3
                for disk in regular_disks
                if disk.get("provision_type", "thin").lower() != "thin"
            ),
            thin=(disk_type or "").lower() == "thin",
        )

        task = source_vm.CloneVM_Task(folder=source_vm.parent, name=clone_vm_name, spec=clone_spec)
        LOGGER.info("Clone task started for %s. Waiting for completion...", clone_vm_name)

        try:
            res = self.wait_task(
                task=task,
                action_name=f"Cloning VM {clone_vm_name} from {source_vm_name}",
                wait_timeout=60 * 20,
                sleep=5,
            )
        except VmCloneError as e:
            if regenerate_mac and "in use" in str(e).lower():
                LOGGER.warning("Clone failed with resource conflict, retrying without MAC regeneration")
                uppercase_mac_nics.clear()
                if clone_spec.config and clone_spec.config.deviceChange:
                    non_mac_changes = [
                        change
                        for change in clone_spec.config.deviceChange
                        if not isinstance(change.device, vim.vm.device.VirtualEthernetCard)
                    ]
                    if non_mac_changes:
                        clone_spec.config.deviceChange = non_mac_changes
                    else:
                        clone_spec.config.deviceChange = []
                task = source_vm.CloneVM_Task(folder=source_vm.parent, name=clone_vm_name, spec=clone_spec)
                res = self.wait_task(
                    task=task,
                    action_name=f"Cloning VM {clone_vm_name} from {source_vm_name} (retry)",
                    wait_timeout=60 * 20,
                    sleep=5,
                )
            else:
                raise

        if self.fixture_store:
            self.fixture_store["teardown"].setdefault(self.type, []).append({"name": clone_vm_name})

        if not res:
            raise VmCloneError(f"Clone task for '{clone_vm_name}' returned no VM object")

        # Add RDM disks post-clone (RDM requires VMFS datastore, can't be added during clone on NFS)
        for rdm_config in rdm_disks:
            self.add_rdm_disk_to_vm(vm=res, rdm_type=rdm_config["rdm_type"], enable_cbt=enable_ctk)

        if regenerate_mac and uppercase_mac_nics:
            self._reconfigure_uppercase_manual_macs(
                vm=res, clone_vm_name=clone_vm_name, uppercase_mac_nics=uppercase_mac_nics
            )

        return res

    def _reconfigure_uppercase_manual_macs(
        self, vm: vim.VirtualMachine, clone_vm_name: str, uppercase_mac_nics: set[str]
    ) -> None:
        """Reconfigure cloned NICs with uppercase manual MACs back to manual address type.

        VMware generates lowercase MACs by default, so only uppercase MACs need
        reconfiguration after cloning.

        Args:
            vm (vim.VirtualMachine): The cloned VM object to reconfigure.
            clone_vm_name (str): Name of the cloned VM (used for logging and error messages).
            uppercase_mac_nics (set[str]): Set of NIC labels whose MACs need uppercasing.

        Raises:
            ValueError: If the cloned VM has no hardware device configuration
                or a network device is missing deviceInfo.
            VmCloneError: If NICs expected for MAC restoration are not found
                in the cloned VM.
        """
        if not (vm.config and vm.config.hardware and vm.config.hardware.device):
            raise ValueError(f"Cloned VM '{clone_vm_name}' has no hardware device configuration")

        matched_labels: set[str] = set()
        reconfig_specs = []
        for dev in vm.config.hardware.device:
            if not isinstance(dev, vim.vm.device.VirtualEthernetCard):
                continue
            if not dev.deviceInfo:
                raise ValueError(f"Device has no deviceInfo in cloned VM '{clone_vm_name}'")
            if dev.deviceInfo.label not in uppercase_mac_nics:
                continue
            matched_labels.add(dev.deviceInfo.label)
            dev.macAddress = dev.macAddress.upper()
            dev.addressType = "manual"
            dev_spec = vim.vm.device.VirtualDeviceSpec()
            dev_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.edit
            dev_spec.device = dev
            reconfig_specs.append(dev_spec)
            LOGGER.info(f"Set manual MAC for {dev.deviceInfo.label}: {dev.macAddress}")

        unmatched = uppercase_mac_nics - matched_labels
        if unmatched:
            raise VmCloneError(f"NICs not found in cloned VM '{clone_vm_name}' for MAC restoration: {unmatched}")

        if reconfig_specs:
            self.wait_task(
                task=vm.ReconfigVM_Task(spec=vim.vm.ConfigSpec(deviceChange=reconfig_specs)),
                action_name=f"Reconfiguring manual MACs on {clone_vm_name}",
            )

    @staticmethod
    def _get_bus_number_for_controller_key(
        vm: vim.VirtualMachine,
        controller_key: int,
    ) -> int | None:
        """Look up the SCSI bus number for a given controller key.

        Args:
            vm (vim.VirtualMachine): VM whose hardware to search.
            controller_key (int): The controller device key.

        Returns:
            int | None: The bus number, or None if no matching SCSI controller found.
        """
        for device in vm.config.hardware.device:
            if isinstance(device, vim.vm.device.VirtualSCSIController) and device.key == controller_key:
                return device.busNumber
        return None

    def _find_disk_by_scsi_position(
        self,
        vm: vim.VirtualMachine,
        bus_number: int,
        unit_number: int,
    ) -> vim.vm.device.VirtualDisk | None:
        """Find a VirtualDisk on a VM by its SCSI bus and unit number.

        Args:
            vm (vim.VirtualMachine): The VM to search.
            bus_number (int): SCSI bus number (e.g., 0, 1).
            unit_number (int): SCSI unit number (e.g., 0, 1).

        Returns:
            vim.vm.device.VirtualDisk | None: The matching disk, or None if not found.
        """
        controller_keys_by_bus: dict[int, int] = {}
        for device in vm.config.hardware.device:
            if isinstance(device, vim.vm.device.VirtualSCSIController):
                controller_keys_by_bus[device.busNumber] = device.key

        target_controller_key = controller_keys_by_bus.get(bus_number)
        if target_controller_key is None:
            return None

        for device in vm.config.hardware.device:
            if (
                isinstance(device, vim.vm.device.VirtualDisk)
                and device.controllerKey == target_controller_key
                and device.unitNumber == unit_number
            ):
                return device

        return None

    def find_shared_vmdk_paths(self, vm_names: list[str]) -> dict[str, list[tuple[int, int, int]]]:
        """Find VMDKs shared across multiple VMs.

        Args:
            vm_names (list[str]): Source VM names to scan.

        Returns:
            dict[str, list[tuple[int, int, int]]]: Mapping of shared VMDK backing-file
                paths to their SCSI positions. Each tuple is ``(vm_index, bus_number,
                unit_number)`` where ``vm_index`` is the index into the caller-supplied
                ``vm_names`` list.
        """
        return self._find_shared_vmdks(self._build_vmdk_position_map(vm_names))

    def _build_vmdk_position_map(
        self,
        source_vm_names: list[str],
    ) -> dict[str, list[tuple[int, int, int]]]:
        """Map each VMDK backing file to its SCSI positions across source VMs.

        Args:
            source_vm_names (list[str]): Original source VM names.

        Returns:
            dict[str, list[tuple[int, int, int]]]: vmdk_path -> [(vm_index, bus_number, unit_number)].
        """
        source_vms = [self.get_obj([vim.VirtualMachine], name) for name in source_vm_names]
        vmdk_positions: dict[str, list[tuple[int, int, int]]] = {}

        for vm_idx, source_vm in enumerate(source_vms):
            for device in source_vm.config.hardware.device:
                if not isinstance(device, vim.vm.device.VirtualDisk):
                    continue
                if not hasattr(device.backing, "fileName"):
                    continue

                bus_number = self._get_bus_number_for_controller_key(source_vm, device.controllerKey)
                if bus_number is None:
                    continue

                vmdk_positions.setdefault(device.backing.fileName, []).append((vm_idx, bus_number, device.unitNumber))

        return vmdk_positions

    @staticmethod
    def _find_shared_vmdks(
        vmdk_positions: dict[str, list[tuple[int, int, int]]],
    ) -> dict[str, list[tuple[int, int, int]]]:
        """Filter VMDK position map to only disks shared across multiple VMs.

        Args:
            vmdk_positions (dict[str, list[tuple[int, int, int]]]): Full VMDK position map.

        Returns:
            dict[str, list[tuple[int, int, int]]]: Only entries where the VMDK is used by 2+ VMs.
        """
        return {
            path: positions
            for path, positions in vmdk_positions.items()
            if len({vm_idx for vm_idx, _, _ in positions}) > 1
        }

    def _relink_consumer_disk(
        self,
        consumer_clone: vim.VirtualMachine,
        consumer_bus: int,
        consumer_unit: int,
        owner_vmdk: str,
    ) -> str:
        """Reconfigure a consumer clone's disk to point to the owner's VMDK.

        Args:
            consumer_clone (vim.VirtualMachine): The consumer clone VM.
            consumer_bus (int): SCSI bus number of the shared disk on the consumer.
            consumer_unit (int): SCSI unit number of the shared disk on the consumer.
            owner_vmdk (str): Datastore path of the owner clone's VMDK.

        Returns:
            str: The old VMDK path that was replaced (now orphaned).

        Raises:
            VmCloneError: If the expected disk is not found on the consumer clone.
        """
        consumer_disk = self._find_disk_by_scsi_position(consumer_clone, consumer_bus, consumer_unit)
        if not consumer_disk:
            raise VmCloneError(
                f"Expected shared disk not found on consumer clone '{consumer_clone.name}' "
                f"at SCSI({consumer_bus}:{consumer_unit})"
            )

        old_vmdk = consumer_disk.backing.fileName
        LOGGER.info(f"Relinking '{consumer_clone.name}' shared disk: {old_vmdk} -> {owner_vmdk}")

        disk_spec = vim.vm.device.VirtualDeviceSpec()
        disk_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.edit
        disk_spec.device = consumer_disk
        disk_spec.device.backing.fileName = owner_vmdk

        config_spec = vim.vm.ConfigSpec()
        config_spec.deviceChange = [disk_spec]

        task = consumer_clone.ReconfigVM_Task(spec=config_spec)
        self.wait_task(task=task, action_name=f"Relinking shared disk on '{consumer_clone.name}'")
        LOGGER.info(f"Successfully relinked shared disk on '{consumer_clone.name}'")

        return old_vmdk

    def relink_shared_disks(
        self,
        source_vm_names: list[str],
        cloned_vms: list[vim.VirtualMachine],
    ) -> None:
        """Reconfigure cloned VMs to preserve shared disk relationships from source VMs.

        When VMs with shared disks are cloned, VMware creates independent copies of all disks,
        breaking the shared disk relationship. This method identifies shared disks between source
        VMs (same backing VMDK file) and reconfigures the clones so they share a single VMDK copy.

        The first clone keeps its independent copy (owner). Subsequent clones are reconfigured
        to point to the owner clone's VMDK.

        Args:
            source_vm_names (list[str]): Original source/template VM names (before cloning).
            cloned_vms (list[vim.VirtualMachine]): Cloned VM objects, in the same order as source_vm_names.

        Raises:
            ValueError: If source_vm_names and cloned_vms have different lengths.
        """
        if len(source_vm_names) != len(cloned_vms):
            raise ValueError(
                f"source_vm_names ({len(source_vm_names)}) and cloned_vms ({len(cloned_vms)}) must have same length"
            )

        if len(source_vm_names) < 2:
            LOGGER.debug("Only one VM, no shared disk relinking needed")
            return

        vmdk_positions = self._build_vmdk_position_map(source_vm_names)
        shared_vmdks = self._find_shared_vmdks(vmdk_positions)

        if not shared_vmdks:
            LOGGER.info("No shared disks detected between source VMs, skipping relink")
            return

        LOGGER.info(f"Found {len(shared_vmdks)} shared disk(s) between source VMs")

        for shared_vmdk_path, positions in shared_vmdks.items():
            LOGGER.info(f"Processing shared VMDK: {shared_vmdk_path}")

            # First VM's clone is the owner (keeps its independent disk copy)
            owner_idx, owner_bus, owner_unit = positions[0]
            owner_clone = cloned_vms[owner_idx]

            owner_disk = self._find_disk_by_scsi_position(owner_clone, owner_bus, owner_unit)
            if not owner_disk:
                raise VmCloneError(
                    f"Expected shared disk not found on owner clone '{owner_clone.name}' "
                    f"at SCSI({owner_bus}:{owner_unit})"
                )

            owner_vmdk = owner_disk.backing.fileName
            LOGGER.info(f"Owner clone '{owner_clone.name}' shared disk VMDK: {owner_vmdk}")

            for consumer_idx, consumer_bus, consumer_unit in positions[1:]:
                consumer_clone = cloned_vms[consumer_idx]
                old_vmdk = self._relink_consumer_disk(
                    consumer_clone=consumer_clone,
                    consumer_bus=consumer_bus,
                    consumer_unit=consumer_unit,
                    owner_vmdk=owner_vmdk,
                )
                if self.fixture_store:
                    self.fixture_store["teardown"].setdefault("orphaned_vmdks_to_reattach", []).append({
                        "vm_name": consumer_clone.name,
                        "vmdk_path": old_vmdk,
                        "bus_number": consumer_bus,
                        "unit_number": consumer_unit,
                    })

    def reattach_orphaned_vmdk(self, vm_name: str, vmdk_path: str, bus_number: int, unit_number: int) -> None:
        """Reattach an orphaned VMDK to a VM at its original SCSI position.

        After migration, the consumer clone's shared disk points to the owner's VMDK.
        This reattaches the consumer's original (orphaned) VMDK back, so that normal
        VM deletion cleans it up automatically — no separate VMDK cleanup needed.

        Reuses ``_relink_consumer_disk`` which already handles the ReconfigVM_Task
        pattern for changing a disk's backing VMDK at a given SCSI position.

        Args:
            vm_name (str): Name of the consumer clone VM.
            vmdk_path (str): Datastore path of the orphaned VMDK.
            bus_number (int): Original SCSI bus number of the shared disk.
            unit_number (int): Original SCSI unit number of the shared disk.
        """
        self.reconnect_if_not_connected
        vm = self.get_obj([vim.VirtualMachine], vm_name)
        self._relink_consumer_disk(
            consumer_clone=vm,
            consumer_bus=bus_number,
            consumer_unit=unit_number,
            owner_vmdk=vmdk_path,
        )
        LOGGER.info(f"Reattached orphaned VMDK to '{vm_name}': {vmdk_path}")

    def reattach_orphaned_vmdks(self, session_store: dict[str, Any]) -> list[dict[str, Any]]:
        """Reattach the recorded orphaned VMDKs of this session to their consumer clones.

        Runs before the clones are deleted, so their deletion removes the VMDKs too; a VMDK left
        behind after the clone is gone needs manual cleanup. A record is dropped only once its
        reattachment succeeded, so a failed one survives for the next call in the same session.
        Each failure is logged and the remaining records are still attempted.

        Args:
            session_store (dict[str, Any]): Session store holding the recorded reattachments.

        Returns:
            list[dict[str, Any]]: Records that could not be reattached and stay in the store for a
                retry; their VMDKs need manual cleanup once the clone is deleted.
        """
        teardown_store = session_store["teardown"]
        # `Any` is deliberate: a record is written by relink_shared_disks as a plain dict of
        # vm_name/vmdk_path strings and bus/unit numbers, a shape no shared annotation covers.
        pending: list[dict[str, Any]] = teardown_store.get("orphaned_vmdks_to_reattach", [])
        failed: list[dict[str, Any]] = []
        for vmdk_info in pending:
            try:
                self.reattach_orphaned_vmdk(
                    vm_name=vmdk_info["vm_name"],
                    vmdk_path=vmdk_info["vmdk_path"],
                    bus_number=vmdk_info["bus_number"],
                    unit_number=vmdk_info["unit_number"],
                )
            except VmCloneError:
                # Error level with the traceback: the provider raises it for a missing disk or a
                # failed reconfig, which is what tells a teardown pass the VMDK needs manual cleanup.
                LOGGER.exception(
                    f"Failed to reattach VMDK '{vmdk_info['vmdk_path']}' to '{vmdk_info['vm_name']}', "
                    "VMDK may need manual cleanup"
                )
                failed.append(vmdk_info)
            except (vim.fault.VimFault, ValueError, ConnectionError, OSError, TimeoutExpiredError):
                LOGGER.warning(
                    f"Failed to reattach VMDK '{vmdk_info['vmdk_path']}' to '{vmdk_info['vm_name']}', "
                    "VMDK may need manual cleanup"
                )
                failed.append(vmdk_info)

        if failed:
            teardown_store["orphaned_vmdks_to_reattach"] = failed
        else:
            teardown_store.pop("orphaned_vmdks_to_reattach", None)
        return failed

    def delete_vm(self, vm_name: str) -> None:
        """Delete a VM, reporting an absent one as a domain error.

        Args:
            vm_name (str): Name of the VM to delete.

        Raises:
            VmNotFoundError: The VM does not exist, e.g. an earlier teardown deleted it.
            ValueError: The inventory could not be queried, so the VM's state is unknown.
        """
        try:
            vm = self.get_obj(vimtype=[vim.VirtualMachine], name=vm_name)
        except ValueError as err:
            # Only the missing-object message means the clone is gone; any other ValueError (e.g. no
            # view manager) means the lookup failed, and teardown must report the clone as a leftover.
            if _MISSING_OBJECT_MESSAGE.format(name=vm_name) not in str(err):
                raise
            raise VmNotFoundError(f"VM '{vm_name}' not found on {self.host}") from err
        self.stop_vm(vm=vm)
        task = vm.Destroy_Task()
        self.wait_task(task=task, action_name=f"Deleting VM {vm_name}")

    def get_vm_or_template_networks(
        self,
        names: list[str],
        inventory: ForkliftInventory,
    ) -> list[dict[str, str]]:
        """Get network mappings for VMs or templates.

        Tries Forklift inventory first (for VMs), falls back to direct vSphere
        API query (for templates not in inventory).

        Args:
            names: List of VM/template names to query
            inventory: Forklift inventory instance

        Returns:
            List of network mappings in format [{"name": "network-name"}, ...]

        Raises:
            ValueError: If networks not found or VM/template lookup fails
        """
        try:
            # Try Forklift inventory first (works for VMs)
            return inventory.vms_networks_mappings(vms=names)
        except ValueError as e:
            # Only fall back to vSphere API if VM not found in inventory (template case)
            # Propagate network mapping failures (no networks on VM) immediately
            error_msg = str(e)
            if "not found" in error_msg and "Available VMs:" in error_msg:
                LOGGER.info(f"VM(s) not found in Forklift inventory, querying vSphere directly for templates: {names}")
                return self._get_networks_from_vsphere(names=names)
            # Re-raise if it's a different error (e.g., "Networks not found for vms")
            raise

    def _get_networks_from_vsphere(self, names: list[str]) -> list[dict[str, str]]:
        """Query vSphere directly for network information from VMs or templates.

        Reuses _get_network_name_from_device() to properly handle all network
        backing types including DVS portgroups.

        Args:
            names: List of VM/template names to query

        Returns:
            List of network mappings in format [{"name": "network-name"}, ...]

        Raises:
            ValueError: If no networks found or VM/template not found
        """
        network_names: set[str] = set()

        for vm_name in names:
            vm_obj = self.get_obj([vim.VirtualMachine], vm_name)

            if not vm_obj.config or not vm_obj.config.hardware or not vm_obj.config.hardware.device:
                LOGGER.warning(f"VM/template '{vm_name}' has no hardware devices configured")
                continue

            for device in vm_obj.config.hardware.device:
                if isinstance(device, vim.vm.device.VirtualEthernetCard):
                    # Reuse existing method that handles all network backing types
                    network_name = self._get_network_name_from_device(device)
                    if network_name and network_name != "Unknown":
                        network_names.add(network_name)

        if not network_names:
            raise ValueError(f"No networks found for VMs/templates {names}")

        return [{"name": name} for name in sorted(network_names)]

    def wait_for_vmware_guest_info(self, vm: vim.VirtualMachine, timeout: int = 60) -> bool:
        """Wait for VMware guest information to become available after VM power-on.

        Args:
            vm (vim.VirtualMachine): VMware VM object
            timeout (int): Maximum time to wait in seconds (default: 60)

        Returns:
            bool: True if guest info becomes available, False if timeout
        """
        LOGGER.info(f"Waiting for VMware Tools guest info for VM {vm.name} (timeout: {timeout}s)")

        try:
            for sample in TimeoutSampler(
                wait_timeout=timeout,
                sleep=5,
                func=lambda: (
                    hasattr(vm, "guest")
                    and vm.guest
                    and hasattr(vm, "runtime")
                    and vm.runtime.powerState == "poweredOn"
                    and vm.guest.net
                    and len(vm.guest.net) > 0
                    and vm.guest.toolsStatus in ["toolsOk", "toolsOld"]  # Accept toolsOld too
                    # guestFamily is tools-populated and lags toolsStatus/net on fresh
                    # clones; guest operations depend on it to identify the guest OS.
                    and vm.guest.guestFamily
                ),
            ):
                if sample:
                    LOGGER.info(
                        f"VMware Tools guest info available for VM {vm.name} (tools status: {vm.guest.toolsStatus})",
                    )
                    return True

        except Exception as e:
            LOGGER.warning(f"Error waiting for guest info on VM {vm.name}: {e}")
            return False

        # Log diagnostic info only on timeout
        power_state = getattr(vm.runtime, "powerState", "unknown") if hasattr(vm, "runtime") else "no runtime"
        tools_status = getattr(vm.guest, "toolsStatus", "unknown") if hasattr(vm, "guest") and vm.guest else "no guest"
        net_count = len(vm.guest.net) if hasattr(vm, "guest") and vm.guest and vm.guest.net else 0
        LOGGER.warning(
            f"Timeout waiting for VMware Tools guest info on VM {vm.name} after {timeout}s "
            f"(power={power_state}, tools={tools_status}, networks={net_count})",
        )
        return False


# Forklift aligns DataVolume capacity up to this block size (1 MiB) when sizing destination PVCs.
_DATAVOLUME_ALIGN_BLOCK_BYTES = 1024 * 1024

_DISK_SERIAL_MAX = 20  # libvirt disk serial limit; forklift writes the source disk UUID prefix

_CDI_FILESYSTEM_OVERHEAD = 0.055  # CDI default filesystem overhead fraction for Filesystem-mode volumes
_PVC_REQUEST_ROUNDING_SLACK_KB = 1024 * 1024  # 1 GiB slack for provisioner rounding of PVC requests to whole GiB


def verify_kept_disks_attached(
    vm: dict[str, Any],  # untyped pytest-testconfig JSON; accessed fields documented below
    destination_provider: BaseProvider,
    source_provider_inventory: ForkliftInventory,
    vm_target_namespace: str,
) -> int:
    """Verify a migrated VM has exactly its non-excluded disks attached (vSphere source implementation).

    Splits the source VM disks, read from the Forklift inventory, into excluded and kept
    sets using the Plan excludeDisks vSphere bus addresses, then compares the destination
    VM disks against the kept set by serial provenance and capacity: each kept source
    disk's serial (the vSphere disk UUID prefix forklift preserves as the destination
    disk serial) must appear on a destination disk, no destination disk may carry an
    excluded disk's serial, and capacities are verified per disk, paired by serial —
    Block volumes require an exact match (aligned to 1 MiB), Filesystem volumes are
    checked within CDI-overhead bounds because CDI inflates their PVC requests.
    Serial provenance distinguishes same-sized kept and excluded disks that capacities
    alone cannot tell apart.

    Args:
        vm (dict[str, Any]): VM configuration dict from prepared_plan["virtual_machines"]
            containing the "exclude_disks" bus address list.
        destination_provider (BaseProvider): Destination provider of the migrated VM.
        source_provider_inventory (ForkliftInventory): Source provider inventory.
        vm_target_namespace (str): Namespace of the migrated VM.

    Returns:
        int: Number of non-excluded (kept) source disks.

    Raises:
        AssertionError: If the destination VM disks do not match the non-excluded source
            disks by serial, or a kept disk's destination capacity does not satisfy its
            volume mode's expectation.
        ValueError: If the excludeDisks bus address list contains duplicates, an
            excludeDisks bus address matches no source disk, the inventory disk list
            for the VM is missing or malformed, a source disk reports a busAddress
            or serial that is not a non-empty string, serial-prefix ambiguity exists
            among the VM's disks (kept or excluded disks sharing a 20-character
            serial prefix), or the destination disks share duplicate serials.
    """
    excluded_addresses = vm.get("exclude_disks", [])
    vm_name = vm["name"]

    # Inventory validation
    if len(excluded_addresses) != len(set(excluded_addresses)):
        raise ValueError(f"Duplicate bus addresses in exclude_disks for VM '{vm_name}': {excluded_addresses}")

    inventory_vm = source_provider_inventory.get_vm(name=vm_name)
    inventory_disks = inventory_vm.get("disks")
    if not isinstance(inventory_disks, list) or not inventory_disks:
        raise ValueError(f"Forklift inventory reported no valid disk list for VM '{vm_name}'")

    source_disks: list[dict[str, Any]] = inventory_disks
    for disk in source_disks:
        if not isinstance(disk, dict):
            raise ValueError(f"Malformed disk entry in Forklift inventory for VM '{vm_name}': {disk}")
        for field in ("busAddress", "serial"):
            # String type is required: non-string values would reach set comparisons and serial slicing
            field_value = disk.get(field)
            if not isinstance(field_value, str) or not field_value:
                raise ValueError(
                    f"Malformed disk entry in Forklift inventory for VM '{vm_name}': "
                    f"'{field}' must be a non-empty string, got {field_value!r}"
                )

    # Kept/excluded partitioning
    excluded_disks = [disk for disk in source_disks if disk.get("busAddress") in excluded_addresses]
    unmatched_addresses = set(excluded_addresses) - {disk.get("busAddress") for disk in excluded_disks}
    if unmatched_addresses:
        raise ValueError(
            f"excludeDisks bus addresses {sorted(unmatched_addresses)} match no disk on source VM '{vm_name}'"
        )

    kept_disks = [disk for disk in source_disks if disk.get("busAddress") not in excluded_addresses]

    # Serial verification
    destination_vm = destination_provider.vm_dict(
        name=resolve_destination_vm_name(vm),
        namespace=vm_target_namespace,
    )

    # Ambiguity guard: set comparisons cannot tell disks apart when serial prefixes collide
    kept_serial_prefixes = [disk["serial"][:_DISK_SERIAL_MAX] for disk in kept_disks]
    excluded_serial_prefixes = [disk["serial"][:_DISK_SERIAL_MAX] for disk in excluded_disks]
    if len(set(kept_serial_prefixes)) != len(kept_serial_prefixes) or set(kept_serial_prefixes) & set(
        excluded_serial_prefixes
    ):
        raise ValueError(
            f"VM '{vm_name}': kept and/or excluded disks share a 20-character serial prefix — "
            f"disk identity cannot be established (kept: {kept_serial_prefixes}, excluded: {excluded_serial_prefixes})"
        )
    destination_disk_serials = [disk["serial"] for disk in destination_vm["disks"]]
    if len(set(destination_disk_serials)) != len(destination_disk_serials):
        raise ValueError(
            f"VM '{vm_name}': destination disks share serials — disk identity cannot be established: {destination_disk_serials}"
        )

    kept_serials = {disk["serial"][:_DISK_SERIAL_MAX] for disk in kept_disks}
    destination_serials = {disk["serial"] for disk in destination_vm["disks"]}
    assert kept_serials == destination_serials, (
        f"VM '{vm_name}': destination disk serials {destination_serials} must exactly match the kept source "
        f"disks' serial prefixes {kept_serials} (excluded bus addresses: {excluded_addresses}) — this catches "
        "a same-sized excluded disk being migrated instead of a kept one"
    )

    # Capacity verification
    LOGGER.info(
        f"VM '{vm_name}': excluded bus addresses {excluded_addresses}, "
        f"kept source disk serial prefixes {kept_serials}; verifying per-disk serial-paired capacities"
    )
    destination_disks_by_serial = {disk["serial"]: disk for disk in destination_vm["disks"]}
    for disk in kept_disks:
        destination_disk = destination_disks_by_serial[disk["serial"][:_DISK_SERIAL_MAX]]
        # Forklift aligns DataVolume capacity up to 1 MiB blocks when sizing destination PVCs.
        capacity = int(disk["capacity"])
        align = _DATAVOLUME_ALIGN_BLOCK_BYTES
        expected_capacity_kb = (capacity + align - 1) // align * align // 1024
        actual_capacity_kb = destination_disk["size_in_kb"]
        if destination_disk["volume_mode"] == "Block":
            assert actual_capacity_kb == expected_capacity_kb, (
                f"VM '{vm_name}': destination disk with serial '{destination_disk['serial']}' (volumeMode "
                f"Block) has capacity {actual_capacity_kb} KB, expected exactly {expected_capacity_kb} KB "
                f"(source capacity aligned to 1 MiB)"
            )
        else:
            # CDI inflates Filesystem-mode PVC requests by filesystem overhead; only bounds are enforceable
            max_capacity_kb = expected_capacity_kb / (1 - _CDI_FILESYSTEM_OVERHEAD) + _PVC_REQUEST_ROUNDING_SLACK_KB
            assert expected_capacity_kb <= actual_capacity_kb <= max_capacity_kb, (
                f"VM '{vm_name}': destination disk with serial '{destination_disk['serial']}' (volumeMode "
                f"Filesystem) has capacity {actual_capacity_kb} KB, expected between {expected_capacity_kb} "
                f"KB and {int(max_capacity_kb)} KB (CDI filesystem overhead bounds)"
            )
    return len(kept_disks)


def verify_disk_serials(
    vm: dict[str, Any],  # untyped prepared-plan/testconfig JSON; accessed fields documented below
    destination_vm: dict[str, Any],  # untyped destination provider payload; "disks" entries carry "serial"
    source_provider_inventory: ForkliftInventory,
) -> int:
    """Verify the disk-serial contract on a migrated VM (vSphere source implementation).

    MTV-6854: forklift assigns every migrated disk a serial — the source disk's
    vSphere UUID prefix (truncated to 20 characters, the libvirt serial limit)
    when the source disk reports one, or a deterministic 20-character lowercase
    hex serial (sha256 of vmID:diskKey) otherwise. Per disk, this check verifies:

    1. Contract — every destination disk carries a non-empty serial of at most
       20 characters, unique within the VM.
    2. Provenance — every destination serial matches the 20-character prefix of
       some source disk's inventory serial; a serial belonging to an excluded
       disk must NOT appear (a migrated excluded disk).
    3. Completeness — every non-excluded (kept) source disk's serial prefix
       appears on some destination disk (a dropped kept disk).
    4. Fallback — destination serials matching no source prefix (disks whose
       source had no serial) must be exactly 20 lowercase hex characters, and
       their count must equal the number of serial-less kept source disks.

    Per-disk capacity verification remains the responsibility of check_storage;
    exact kept/excluded serial-set equality with per-disk capacities for
    exclusion plans is verified by verify_kept_disks_attached.

    The fallback branch (source disk without an inventory serial, e.g. legacy
    FlatVer1 or physical-mode RDM v2 backings) cannot be triggered in the test
    environment — those backing types cannot be created with current VMware
    tooling — but the fallback serial is still verified exactly when it occurs:
    it must equal sha256 of the inventory VM id and the disk's key, truncated
    to 20 hex characters.

    Args:
        vm (dict[str, Any]): VM configuration dict from prepared_plan["virtual_machines"],
            optionally containing the "exclude_disks" bus address list.
        destination_vm (dict[str, Any]): Destination VM dict whose "disks" entries
            carry a "serial" field (empty when the VMI disk spec has none).
        source_provider_inventory (ForkliftInventory): Source provider inventory
            providing each source disk's "serial" (the vSphere backing UUID).

    Returns:
        int: Number of non-excluded (kept) source disks.

    Raises:
        AssertionError: If a destination disk has an empty serial, a serial longer
            than 20 characters, a duplicate serial, a serial that matches no source
            disk serial prefix, a fallback serial that differs from the expected
            sha256(vmID:diskKey) value, a kept disk's serial missing from the
            destination, or an excluded disk's serial present.
        ValueError: If the inventory disk list for the VM is missing or malformed,
            or kept and/or excluded source disks share a 20-character serial
            prefix (disk identity cannot be established).
    """
    vm_name = vm["name"]
    excluded_addresses = set(vm.get("exclude_disks", []))

    inventory_vm = source_provider_inventory.get_vm(name=vm_name)
    inventory_disks = inventory_vm.get("disks")
    if not isinstance(inventory_disks, list) or not inventory_disks:
        raise ValueError(f"Forklift inventory reported no valid disk list for VM '{vm_name}'")
    for disk in inventory_disks:
        if not isinstance(disk, dict):
            raise ValueError(f"Malformed disk entry in Forklift inventory for VM '{vm_name}': {disk}")
        serial = disk.get("serial")
        if serial is not None and not isinstance(serial, str):
            raise ValueError(
                f"Malformed disk entry in Forklift inventory for VM '{vm_name}': "
                f"'serial' must be a string, got {serial!r}"
            )

    # Kept/excluded partitioning — excluded disks are neither copied nor attached
    kept_disks = [disk for disk in inventory_disks if disk.get("busAddress") not in excluded_addresses]
    excluded_disks = [disk for disk in inventory_disks if disk.get("busAddress") in excluded_addresses]

    # Ambiguity guard: set comparisons cannot tell disks apart when serial prefixes collide
    kept_serial_prefixes = [disk["serial"][:_DISK_SERIAL_MAX] for disk in kept_disks if disk.get("serial")]
    excluded_serial_prefixes = [disk["serial"][:_DISK_SERIAL_MAX] for disk in excluded_disks if disk.get("serial")]
    if len(set(kept_serial_prefixes)) != len(kept_serial_prefixes) or set(kept_serial_prefixes) & set(
        excluded_serial_prefixes
    ):
        raise ValueError(
            f"VM '{vm_name}': kept and/or excluded disks share a 20-character serial prefix — "
            f"disk identity cannot be established (kept: {kept_serial_prefixes}, excluded: {excluded_serial_prefixes})"
        )

    # 1. Contract: every destination disk carries a non-empty, unique serial of at most 20 characters
    destination_disk_serials = [disk["serial"] for disk in destination_vm["disks"]]
    for serial in destination_disk_serials:
        assert isinstance(serial, str) and serial, (
            f"VM '{vm_name}': destination disk has no serial — forklift must assign one to every "
            f"migrated disk, whether or not the source disk reported one (MTV-6854); got: {serial!r}"
        )
        assert len(serial) <= _DISK_SERIAL_MAX, (
            f"VM '{vm_name}': destination disk serial '{serial}' exceeds the libvirt limit of "
            f"{_DISK_SERIAL_MAX} characters ({len(serial)} given)"
        )
    assert len(set(destination_disk_serials)) == len(destination_disk_serials), (
        f"VM '{vm_name}': destination disks share serials — disk identity cannot be established: "
        f"{destination_disk_serials}"
    )

    destination_serial_set = set(destination_disk_serials)
    all_source_prefixes = set(kept_serial_prefixes) | set(excluded_serial_prefixes)
    fallback_serials = destination_serial_set - all_source_prefixes

    # 4. Fallback: kept disks without a source serial must carry the exact deterministic
    # serial forklift derives — sha256 of "<inventory vm id>:<disk key>", truncated to 20 hex
    # characters (pkg/controller/plan/adapter/base/disk_serial.go in forklift). Computing the
    # expectation from the inventory VM ID and each disk's key verifies the formula itself, not
    # just the serial's shape, and distinguishes kept from excluded serial-less disks (distinct keys).
    vm_id = inventory_vm.get("id")
    if not isinstance(vm_id, str) or not vm_id:
        raise ValueError(f"Forklift inventory reported no valid id for VM '{vm_name}': {vm_id!r}")
    expected_fallback_serials = set()
    for disk in kept_disks:
        if disk.get("serial"):
            continue
        disk_key = disk.get("key")
        if not isinstance(disk_key, int) or isinstance(disk_key, bool):
            raise ValueError(
                f"Malformed disk entry in Forklift inventory for VM '{vm_name}': 'key' must be an int, got {disk_key!r}"
            )
        expected_fallback_serials.add(hashlib.sha256(f"{vm_id}:{disk_key}".encode()).hexdigest()[:_DISK_SERIAL_MAX])
    assert fallback_serials == expected_fallback_serials, (
        f"VM '{vm_name}': destination fallback serials {sorted(fallback_serials)} do not match the "
        f"expected sha256-derived serials {sorted(expected_fallback_serials)} of the kept source "
        "disk(s) without a serial (MTV-6854)"
    )

    # 2. Provenance: no excluded disk's serial may appear on the destination
    migrated_excluded = destination_serial_set & set(excluded_serial_prefixes)
    assert not migrated_excluded, (
        f"VM '{vm_name}': destination carries serial(s) {migrated_excluded} belonging to excluded "
        f"disk(s) (excluded bus addresses: {sorted(excluded_addresses)})"
    )

    # 3. Completeness: every kept disk's serial prefix must appear on the destination
    missing_kept = set(kept_serial_prefixes) - destination_serial_set
    assert not missing_kept, (
        f"VM '{vm_name}': kept source disk serial prefix(es) {missing_kept} missing from the "
        f"destination — a kept disk was dropped or lost its serial (MTV-6854)"
    )

    LOGGER.info(
        f"VM '{vm_name}': verified disk-serial contract for {len(destination_disk_serials)} destination "
        f"disk(s) — {len(kept_serial_prefixes)} UUID-provenance, {len(fallback_serials)} fallback, "
        f"{len(excluded_serial_prefixes)} excluded"
    )
    return len(kept_disks)
