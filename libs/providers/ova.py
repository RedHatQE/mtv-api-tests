from __future__ import annotations

import copy
import re
from typing import TYPE_CHECKING, Any, ClassVar, Self

from ocp_resources.provider import Provider
from simple_logger.logger import get_logger

from libs.base_provider import BaseProvider

if TYPE_CHECKING:
    from libs.forklift_inventory import ForkliftInventory

LOGGER = get_logger(__name__)


class OVAProvider(BaseProvider):
    EXCLUDED_POST_MIGRATION_CHECKS: ClassVar[frozenset[str]] = frozenset({
        "test_check_cpu",
        "test_check_memory",
        "test_check_storage",
        "test_check_pvc_names",
        "test_check_network",
    })

    def __init__(self, ocp_resource: Provider | None = None, **kwargs: Any) -> None:
        super().__init__(ocp_resource=ocp_resource, **kwargs)
        self.type = Provider.ProviderType.OVA

    def disconnect(self) -> None:
        LOGGER.info("Disconnecting OVAProvider source provider")
        return

    def connect(self) -> Self:
        return self

    @property
    def test(self) -> bool:
        return True

    def vm_dict(self, **kwargs: Any) -> dict[str, Any]:
        result_vm_info = copy.deepcopy(self.VIRTUAL_MACHINE_TEMPLATE)
        result_vm_info["provider_type"] = self.type
        result_vm_info["power_state"] = "off"
        result_vm_info["win_os"] = False

        # Detect Windows OS from Forklift inventory's OVF metadata
        source_provider_inventory: ForkliftInventory | None = kwargs.get("source_provider_inventory")
        vm_name: str | None = kwargs.get("name")
        if source_provider_inventory and vm_name:
            vm_data = source_provider_inventory.get_vm(name=vm_name)
            raw_os_type = vm_data.get("osType")
            if raw_os_type is not None and not isinstance(raw_os_type, str):
                raise ValueError(
                    f"Invalid osType for OVA VM '{vm_name}': expected string or None, got {type(raw_os_type).__name__}"
                )
            result_vm_info["win_os"] = (
                "win" in raw_os_type.lower()
                if raw_os_type
                else bool(re.search(r"(?<![a-z0-9])win(?:dows)?\d*(?![a-z0-9])", vm_name, re.IGNORECASE))
            )
            LOGGER.info(f"OVA VM '{vm_name}' OS type: '{raw_os_type}', win_os={result_vm_info['win_os']}")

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
        """Delegate to Forklift inventory for OVA VMs.

        Args:
            names: List of VM names to query
            inventory: Forklift inventory instance

        Returns:
            List of network mappings
        """
        return inventory.vms_networks_mappings(vms=names)
