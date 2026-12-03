import uuid

global config

insecure_verify_skip: str = "true"  # SSL verification for OCP API connections
source_provider_insecure_skip_verify: str = "false"  # SSL verification for source provider (VMware, RHV, etc.)
number_of_vms: int = 1
check_vms_signals: bool = True
target_namespace_prefix: str = "auto"
mtv_namespace: str = "openshift-mtv"
vm_name_search_pattern: str = ""
remote_ocp_cluster: str = ""
snapshots_interval: int = 2
mins_before_cutover: int = 5
plan_wait_timeout: int = 3600
smb_max_channels: int = 4  # Hyper-V Provider spec.settings.smbMaxChannels when pre_copy_source_disks is enabled
# Shared Multus namespace for tests whose VMs land in a dedicated target namespace: pods may
# only reference NADs from their own namespace or "default", so NADs go to "default".
default_multus_namespace: str = "default"
tests_params: dict = {
    "test_sanity_warm_mtv_migration": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
        "preserve_static_ips": True,
    },
    "test_warm_mtv_convertor_node_selector": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
        "preserve_static_ips": True,
        "convertor_node_selector": {"mtv-warm-test": None},
    },
    "test_mtv_migration_warm_2disks2nics": {
        "virtual_machines": [
            {
                "name": "mtv-rhel8-warm-2disks2nics",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
    },
    "test_cold_migration_network_ip_mode": {
        "virtual_machines": [
            {
                # 4-NIC Windows VM: one DHCP-served NIC, one single-static-IP NIC,
                # one multiple-static-IP NIC, one NIC on the network to ignore
                "name": "mtv-feature-win2019-multi-nics",
                "source_vm_power": "on",  # Guest tools must report IP origin for preserve_static_ips
                "guest_agent": True,
            },
        ],
        "warm_migration": False,
        "preserve_static_ips": True,
        "target_power_state": "on",
        # Per-network destination overrides: each entry selects one source
        # network by its guest IP configuration (source_ip_config: "dhcp", "static" for
        # a single static IP, "static-multiple" for several static IPs on one NIC) and
        # maps it to an explicit destination. network_ip_mode maps 1:1 to the NetworkMap
        # CRD networkIPMode enum (forklift MTV-5674): preserve/dhcp/none.
        "network_map_overrides": [
            {"source_ip_config": "dhcp", "destination": {"type": "pod"}},
            {"source_ip_config": "static", "destination": {"type": "multus"}, "network_ip_mode": "dhcp"},
            {"source_ip_config": "static", "destination": {"type": "ignored"}},
            {"source_ip_config": "static-multiple", "destination": {"type": "multus"}, "network_ip_mode": "preserve"},
        ],
    },
    "test_cold_migration_network_ip_mode_linux": {
        "virtual_machines": [
            {
                # 4-NIC Linux VM: one DHCP-served NIC, two single-static-IP NICs
                # (on different networks), one multiple-static-IP NIC
                "name": "mtv-feature-rhel9-multi-nics",
                "source_vm_power": "on",  # Guest IP origins are detected in the guest (open-vm-tools reports no origin)
                "guest_agent": True,
            },
        ],
        "warm_migration": False,
        "preserve_static_ips": True,
        "target_power_state": "on",
        # Linux variant of the Windows overrides: covers the `none` guest IP
        # mode (the Windows variant covers `dhcp` and an ignored destination);
        # networks are selected by guest IP configuration (see
        # test_cold_migration_network_ip_mode), the two single-static networks
        # assigned in NIC order. The second single-static network carries no
        # guest IP mode (plan-level preserve) until the Linux dhcp mode is
        # fixed — a dhcp-mode NIC keeps its source static configuration
        # instead of being switched to DHCP (MTV-7040); re-add
        # "network_ip_mode": "dhcp" to this entry once the fix ships.
        "network_map_overrides": [
            {"source_ip_config": "dhcp", "destination": {"type": "pod"}},
            {"source_ip_config": "static", "destination": {"type": "multus"}, "network_ip_mode": "none"},
            {"source_ip_config": "static", "destination": {"type": "multus"}},
            {"source_ip_config": "static-multiple", "destination": {"type": "multus"}, "network_ip_mode": "preserve"},
        ],
    },
    "test_warm_remote_ocp": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
        "run_preflight_inspection": False,
    },
    "test_sanity_cold_mtv_migration": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
                "add_nic": True,
                "add_nic_start_connected": False,
            },
        ],
        "warm_migration": False,
        "target_power_state": "on",
        "per_nic_network_map": True,
        "pre_copy_source_disks": True,
        "guest_agent_timeout": 600,
    },
    "test_cold_migration_skip_guest_conversion": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": False,
        "target_power_state": "on",
        "skip_guest_conversion": True,
    },
    "test_cold_migration_skip_guest_conversion_win": {
        "virtual_machines": [
            {
                "name": "mtv-feature-win2019-multi-nics",
                "source_vm_power": "on",
            },
        ],
        "warm_migration": False,
        "target_power_state": "on",
        "skip_guest_conversion": True,
    },
    "test_cold_remote_ocp": {
        "virtual_machines": [
            {"name": "mtv-tests-rhel8"},
            {
                "name": "mtv-win2019-79",
            },
        ],
        "warm_migration": False,
    },
    "test_cold_dual_nic_same_network_migration": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel9-dual-nic",
            },
        ],
        "warm_migration": False,
        "per_nic_network_map": True,
        "skip_clone": True,
    },
    "test_ova_cold_migration": {
        "virtual_machines": [
            {"name": "mtv-win2019-3disks", "guest_agent": True},
        ],
        "warm_migration": False,
        "target_power_state": "on",
        "target_labels": {
            "mtv-comprehensive-label": None,  # None = auto-generate with session_uuid
            "test-type": "comprehensive",  # Static value
        },
        "target_affinity": {
            "podAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "podAffinityTerm": {
                            "labelSelector": {"matchLabels": {"app": "test"}},
                            "topologyKey": "kubernetes.io/hostname",
                        },
                        "weight": 50,
                    }
                ]
            }
        },
    },
    "test_udn_cold_migration": {
        "virtual_machines": [
            {"name": "mtv-tests-rhel8", "source_vm_power": "on", "guest_agent": True},
        ],
        "warm_migration": False,
        # Explicit (empty/None) values so the tests read them with direct key access
        # (controlled-config rule) instead of unguarded .get().
        "network_map_overrides": [],
        "udn_subnet": None,  # Derived automatically from the namespace name (see utilities/udn.py)
        "vm_target_namespace": f"mtv-udn-cold-{uuid.uuid4().hex[:6]}",
        "multus_namespace": default_multus_namespace,  # Cross-namespace NAD access, needed since the VM lands in vm_target_namespace
    },
    "test_udn_static_ip_migration": {
        "virtual_machines": [
            {"name": "mtv-feature-rhel9-multi-nics", "source_vm_power": "on", "guest_agent": True},
        ],
        "warm_migration": False,
        "preserve_static_ips": True,
        # Matches the other preserve_static_ips plans below (default 120s is too tight for this
        # VM's VMware Tools to repopulate guest info after a fresh clone's power-on).
        "guest_agent_timeout": 600,
        # mtv-tests-rhel8 (the original VM here) turned out unusable: virt-v2v's static-IP
        # preservation needs an existing ifcfg/NetworkManager/DHCP-lease record on disk to know
        # what to rewrite, and that VM has none for either of its static NICs (confirmed via its
        # conversion pod log: "no nm config file name found" / "No lease found" for every static
        # IP). mtv-feature-rhel9-multi-nics is the VM test_cold_migration_network_ip_mode_linux
        # already proves this actually works on.
        # The pod-mapped NIC must carry exactly one static IP: OVN-Kubernetes' primary-UDN
        # persistent IPAM rejects a claim requesting two IPv4s on one interface (confirmed live —
        # IPAMClaim status / ovnk-controlplane event: "layer2 network expects 1 IP(s), got 2:
        # requested IPs family types must match network's IP family configuration"; the pod sandbox
        # then fails CNI ADD forever and the VM never leaves Starting). So the single-static NIC
        # VMMCDB112 (confirmed live via govc: 192.168.100.101) is mapped to pod here — not the
        # static-multiple NIC VMMCDP101 (192.18.19.19/.29), which cannot work on a primary UDN at
        # all. The DHCP NIC and the other single-static NIC go to ordinary Multus NADs.
        # No network_ip_mode on the pod entry: Plan.Spec.PreserveStaticIPs alone already drives
        # UDN static-IP injection (confirmed across every prior run), and the existing
        # test_cold_migration_network_ip_mode_linux only ever sets network_ip_mode on multus
        # entries — pairing it with a pod destination made the NetworkMap never reach Ready
        # (Plan stuck on "Map.Network does not have Ready condition"), so it's intentionally
        # omitted here.
        # Order matters: resolve_network_map_overrides() assigns same-category NICs in discovery
        # order (adapter order), so the first "static" entry below claims VM Network (adapter 2,
        # single static IP) for multus, leaving the second "static" entry to claim VMMCDB112
        # (adapter 4) for pod.
        "network_map_overrides": [
            {"source_ip_config": "static", "destination": {"type": "multus"}},
            {"source_ip_config": "dhcp", "destination": {"type": "multus"}},
            {"source_ip_config": "static-multiple", "destination": {"type": "multus"}},
            {"source_ip_config": "static", "destination": {"type": "pod"}},
        ],
        # Matches VMMCDB112's real static IP (192.168.100.101) so Forklift's UdnStaticIPs
        # validator (and OVN-K itself) accept it on the primary UDN.
        "udn_subnet": "192.168.100.0/24",
        "vm_target_namespace": f"mtv-udn-static-ip-{uuid.uuid4().hex[:6]}",
        "multus_namespace": default_multus_namespace,  # Cross-namespace NAD access, needed since the VM lands in vm_target_namespace
    },
    "test_copyoffload_thin_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_thick_lazy_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_thick_eager_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-eager",
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_thick_eager_snapshots_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-eager",
                "snapshots": 2,
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_multi_disk_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "add_disks": [
                    {"size_gb": 30, "disk_mode": "persistent", "provision_type": "thick-lazy"},
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_dual_disk_mixed_thin_thick_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 30, "disk_mode": "persistent", "provision_type": "thick-lazy"},
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_multi_disk_different_path_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "add_disks": [
                    {
                        "size_gb": 30,
                        "disk_mode": "persistent",
                        "provision_type": "thick-lazy",
                        "datastore_path": "shared_disks",
                    },
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_rdm_virtual_disk_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "add_disks": [
                    {"rdm_type": "virtual"},  # LUN UUID from copyoffload.rdm_lun_uuid
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
        "rdm_as_lun": True,
    },
    "test_copyoffload_rdm_physical_disk_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "add_disks": [
                    {"rdm_type": "physical"},  # physicalMode + independent_persistent; LUN from rdm_lun_uuid
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
        "rdm_as_lun": True,
    },
    "test_copyoffload_warm_rdm_virtual_disk_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "source_vm_power": "on",
                "guest_agent": True,
                "clone": True,
                "add_disks": [
                    {"rdm_type": "virtual"},  # virtualMode + persistent; LUN from copyoffload.rdm_lun_uuid
                ],
            },
        ],
        "warm_migration": True,
        "copyoffload": True,
    },
    "test_copyoffload_scsi_reservation_plan_enabled": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "clone_name": "xcopy-scsi-reservation-enabled-vm1",
                "guest_agent": True,
                "clone": True,
                # Raw camelCase key (not migrate_shared_disks): delivers the real Plan field so this
                # VM owns the shared PVC, while deliberately skipping relink_shared_disks. That helper
                # keys off the snake_case migrate_shared_disks name and assumes distinct source VMs;
                # both VMs here clone the same xcopy-template-test source, so it would misidentify
                # every disk on the template (including the boot disk) as shared and corrupt a clone.
                # The actual RDM LUN linking (owner/consumer attached to the identical mapping file,
                # required for Forklift to see the disk as Shared) is done post-clone by the
                # shared_rdm_disks fixture, which reads this True/False marker to find the owner/consumer.
                "migrateSharedDisks": True,
            },
            {
                "name": "xcopy-template-test",
                "clone_name": "xcopy-scsi-reservation-enabled-vm2",
                "guest_agent": True,
                "clone": True,
                "migrateSharedDisks": False,  # Attaches to VM1's PVC instead of creating its own
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
        "rdm_as_lun": True,
        "scsi_reservation": True,
    },
    "test_copyoffload_thick_lazy_snapshots_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
                "snapshots": 2,
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_thin_snapshots_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "snapshots": 2,  # Number of snapshots to create on the source VM before migration
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_multi_datastore_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {
                        "size_gb": 30,
                        "disk_mode": "persistent",
                        "provision_type": "thin",
                        "datastore_id": "secondary_datastore_id",
                    },
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_multi_disk_different_datastore_path_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {
                        "size_gb": 30,
                        "disk_mode": "persistent",
                        "provision_type": "thin",
                        "datastore_id": "secondary_datastore_id",
                        "datastore_path": "shared_disks",
                    },
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_independent_persistent_disk_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {
                        "size_gb": 30,
                        "disk_mode": "independent_persistent",
                        "provision_type": "thin",
                    },
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_independent_nonpersistent_disk_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {
                        "size_gb": 30,
                        "provision_type": "thin",
                    },
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_10_mixed_disks_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thick-lazy"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thick-lazy"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thick-lazy"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thick-lazy"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thick-lazy"},
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_populator_throttling_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_vm_populator_throttling_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                ],
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
        "clone_to_same_host": True,
        "disable_drs_for_vms": True,
        "inventory_timeout": 600,
    },
    "test_copyoffload_dedicated_migration_host_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                ],
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
        "disable_drs_for_vms": True,
        "pin_to_non_dedicated_host": True,
        "inventory_timeout": 600,
    },
    "test_copyoffload_dedicated_host_shared_populator_limit_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                ],
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
        "disable_drs_for_vms": True,
        "pin_to_non_dedicated_host": True,
        "pin_first_vm_to_dedicated_host": True,
        "vm_inflight_limit": 2,
        "populator_inflight_limit": 1,
        "require_cross_source_contention": True,
        "inventory_timeout": 600,
    },
    "test_copyoffload_dedicated_migration_host_invalid_id_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {"size_gb": 10, "disk_mode": "persistent", "provision_type": "thin"},
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_large_vm_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {
                        "size_gb": 1024,
                        "disk_mode": "persistent",
                        "provision_type": "thin",
                    },
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_warm_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "source_vm_power": "on",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
            },
        ],
        "warm_migration": True,
        "copyoffload": True,
    },
    "test_copyoffload_2tb_vm_snapshots_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {
                        "size_gb": 2048,
                        "disk_mode": "persistent",
                        "provision_type": "thin",
                    },
                ],
                "snapshots": 2,  # Number of snapshots to create on the source VM before migration
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_mixed_datastore_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
                "add_disks": [
                    {
                        "size_gb": 30,
                        "provision_type": "thin",
                        "datastore_id": "non_xcopy_datastore_id",
                    },
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_simultaneous_copyoffload_migrations": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_nonconforming_name_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "clone_name": "XCopy_Test_VM_CAPS",  # Non-conforming name for cloned VM
                "preserve_name_format": True,  # Don't sanitize the name (keep capitals and underscores)
                "guest_agent": True,
                "clone": True,
                "disk_type": "thin",
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_copyoffload_fallback_large_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "target_datastore_id": "non_xcopy_datastore_id",
                "disk_type": "thin",
                "add_disks": [
                    {
                        "size_gb": 100,
                        "provision_type": "thin",
                        "datastore_id": "non_xcopy_datastore_id",
                    },
                ],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_mtv_clusterrole_warm_migration": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
        "run_preflight_inspection": False,
    },
    "test_mtv_clusterrole_warm_migration_with_scc": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
        "run_preflight_inspection": False,
    },
    "test_copyoffload_scale_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
                "add_disks": [{"size_gb": 30, "provision_type": "thick-lazy", "disk_mode": "persistent"}],
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
                "add_disks": [{"size_gb": 30, "provision_type": "thick-lazy", "disk_mode": "persistent"}],
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
                "add_disks": [{"size_gb": 30, "provision_type": "thick-lazy", "disk_mode": "persistent"}],
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
                "add_disks": [{"size_gb": 30, "provision_type": "thick-lazy", "disk_mode": "persistent"}],
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
                "add_disks": [{"size_gb": 30, "provision_type": "thick-lazy", "disk_mode": "persistent"}],
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
        "guest_agent_timeout": 600,
    },
    "test_concurrent_xcopy_vddk_migration": {
        "virtual_machines": [
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
            },
            {
                "name": "xcopy-template-test",
                "guest_agent": True,
                "clone": True,
                "disk_type": "thick-lazy",
            },
        ],
        "warm_migration": False,
        "copyoffload": True,
    },
    "test_warm_migration_comprehensive": {
        "virtual_machines": [
            {
                "name": "mtv-win2022-ip-3disks",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
        "target_power_state": "on",
        "preserve_static_ips": True,
        "enable_nested_virtualization": False,
        "vm_target_namespace": f"mtv-vms-warm-comprehensive-{uuid.uuid4().hex[:4]}",
        "multus_namespace": default_multus_namespace,  # Cross-namespace NAD access
        # Keys must be Provider.ProviderType string values (e.g. "vsphere") or "default".
        # vsphere uses .FileName; default truncates VmName to stay within 63 chars.
        "pvc_name_template": {
            "vsphere": '{{ .FileName | trimSuffix ".vmdk" | replace "_" "-" }}-{{.DiskIndex}}',
            "default": '{{ .VmName | trunc 32 | trimSuffix "-" }}-{{ .VmName | trunc -4 }}-disk-{{.DiskIndex}}',
        },
        "pvc_name_template_use_generate_name": True,
        "target_labels": {
            "mtv-comprehensive-test": None,  # None = auto-generate with session_uuid
            "static-label": "static-value",
        },
        "target_affinity": {
            "podAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "podAffinityTerm": {
                            "labelSelector": {"matchLabels": {"app": "comprehensive-test"}},
                            "topologyKey": "kubernetes.io/hostname",
                        },
                        "weight": 75,
                    }
                ]
            }
        },
        "guest_agent_timeout": 600,
    },
    "test_cold_migration_comprehensive": {
        "virtual_machines": [
            {
                "name": "mtv-win2019-3disks",
                "source_vm_power": "on",  # VM must be on for guest tools to report static IP info
                "guest_agent": True,
            },
        ],
        "warm_migration": False,
        "pre_copy_source_disks": True,
        "target_power_state": "on",
        "preserve_static_ips": True,
        "enable_nested_virtualization": False,
        "pvc_name_template": '{{ .VmName | trunc 32 | trimSuffix "-" }}-{{ .VmName | trunc -4 }}-disk-{{.DiskIndex}}',
        "pvc_name_template_use_generate_name": False,
        "network_name_template": "net-{{.NetworkType | lower}}-{{.NetworkIndex}}",
        "target_node_selector": {
            "mtv-comprehensive-node": None,  # None = auto-generate with session_uuid
        },
        "target_labels": {
            "mtv-comprehensive-label": None,  # None = auto-generate with session_uuid
            "test-type": "comprehensive",  # Static value
        },
        "target_affinity": {
            "podAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "podAffinityTerm": {
                            "labelSelector": {"matchLabels": {"app": "test"}},
                            "topologyKey": "kubernetes.io/hostname",
                        },
                        "weight": 50,
                    }
                ]
            }
        },
        "vm_target_namespace": f"mtv-vms-cold-comprehensive-{uuid.uuid4().hex[:4]}",
        "multus_namespace": default_multus_namespace,  # Cross-namespace NAD access
        "guest_agent_timeout": 600,
    },
    "test_convertor_settings_and_instance_type": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
                "instance_type": "u1.medium",  # CNV standard general-purpose instancetype (1 vCPU, 4Gi)
            },
        ],
        "warm_migration": False,
        "target_power_state": "on",
    },
    "test_post_hook_retain_failed_vm": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": False,
        "target_power_state": "off",
        "pre_hook": {"expected_result": "succeed"},
        "post_hook": {"expected_result": "fail"},
        "expected_migration_result": "fail",
    },
    "test_aap_hook_migration": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": False,
        "target_power_state": "off",
    },
    "test_shared_disk_rhel_migration": {
        "virtual_machines": [
            {
                "name": "mtv-feature-shared-rhel1",
                "source_vm_power": "off",
                "guest_agent": True,
                "migrate_shared_disks": True,
            },
            {
                "name": "mtv-feature-shared-rhel2",
                "source_vm_power": "off",
                "guest_agent": True,
                "migrate_shared_disks": False,
            },
        ],
        "warm_migration": False,
        "migrate_shared_disks": True,
        "target_power_state": "on",
    },
    "test_shared_disk_remigrate": {
        "virtual_machines": [
            {
                "name": "mtv-feature-shared-rhel1",
                "source_vm_power": "off",
                "guest_agent": True,
                "migrate_shared_disks": True,
            },
            {
                "name": "mtv-feature-shared-rhel2",
                "source_vm_power": "off",
                "guest_agent": True,
                "migrate_shared_disks": False,
            },
        ],
        "warm_migration": False,
        "migrate_shared_disks": True,
        "target_power_state": "on",
    },
    "test_luks_cold_migration": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel9-luks",
                "source_vm_power": "on",
                "guest_agent": True,
                "luks": True,
                "clone": True,
            },
        ],
        "warm_migration": False,
    },
    "test_luks_cold_migration_wrong_key": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel9-luks",
                "luks": True,
                "luks_passphrase": "WRONGPASSWORD",
                "clone": True,
            },
        ],
        "warm_migration": False,
    },
    "test_exclude_disks_cold_migration": {
        "virtual_machines": [
            {
                "name": "mtv-func-rhel8-2disks",
                "source_vm_power": "on",
                "guest_agent": True,
                "add_disks": [{"size_gb": 4, "provision_type": "thin", "disk_mode": "persistent"}],
                # Disk layout: the VM's boot disk is the first disk on the SCSI controller
                # (scsi0:0, 16 GB, kept); its native 4 GB data disk sits at scsi0:1 (EXCLUDED);
                # the clone-time added 4 GB disk takes the next free unit (scsi0:2, kept). The
                # kept and excluded 4 GB disks have EQUAL capacity deliberately — capacities
                # alone cannot tell them apart, so verification relies on disk serial
                # provenance (the source disk UUID preserved as the destination disk serial).
                # Keeping the boot disk first in bus order matters: when the conversion
                # reports no boot disk, forklift assigns boot order to the first volume,
                # which must be the OS disk.
                "exclude_disks": ["scsi0:1"],
            },
        ],
        "warm_migration": False,
        "vm_target_namespace": f"mtv-vms-exclude-disks-{uuid.uuid4().hex[:4]}",
        "multus_namespace": default_multus_namespace,  # Cross-namespace NAD access
    },
    "test_shared_disk_windows_migration": {
        "virtual_machines": [
            {
                "name": "mtv-tests-shared-win1",
                "source_vm_power": "off",
                "guest_agent": True,
                "migrate_shared_disks": True,
            },
            {
                "name": "mtv-tests-shared-win2",
                "source_vm_power": "off",
                "guest_agent": True,
                "migrate_shared_disks": False,
            },
        ],
        "warm_migration": False,
        "migrate_shared_disks": True,
        "target_power_state": "on",
    },
    "test_ca_crt_cold_migration": {
        "virtual_machines": [
            {"name": "mtv-tests-rhel8", "guest_agent": True},
        ],
        "warm_migration": False,
    },
    "test_insecure_skip_verify_cold_migration": {
        "virtual_machines": [
            {"name": "mtv-tests-rhel8", "guest_agent": True},
        ],
        "warm_migration": False,
        "skip_clone": True,
    },
    "test_insecure_skip_verify_cold_migration_rhv": {
        "virtual_machines": [
            {"name": "mtv-tests-rhel8", "guest_agent": True},
        ],
        "warm_migration": False,
    },
    "test_upgrade_cold_migration": {
        "virtual_machines": [
            {"name": "mtv-tests-rhel8", "guest_agent": True},
        ],
        "warm_migration": False,
    },
    "test_warm_migration_xfs": {
        "virtual_machines": [
            {
                "name": "mtv-feature-rhel7-xfs",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
        "target_power_state": "on",
        "xfs_compatibility": True,
        "xfs_check": {
            "command": "/usr/sbin/xfs_info",
            "mount_point": "/",
            "expected_output": "crc=0",
        },
    },
    "test_cold_migration_xfs": {
        "virtual_machines": [
            {
                "name": "mtv-feature-rhel8-2xfs",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": False,
        "target_power_state": "on",
        "xfs_compatibility": True,
        "xfs_check": {
            "command": "/usr/sbin/xfs_info",
            "mount_point": "/sdb1",
            "expected_output": "crc=0",
        },
    },
    "test_cold_migration_root_disk": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel-2os",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": False,
        "target_power_state": "on",
    },
    "test_plan_archive_pvc_cleanup": {
        "virtual_machines": [
            {"name": "mtv-tests-rhel8", "source_vm_power": "on", "guest_agent": True},
        ],
        "warm_migration": False,
        "target_power_state": "off",
        "post_hook": {"expected_result": "fail"},
        "vm_target_namespace": f"mtv-vms-archive-{uuid.uuid4().hex[:4]}",
        "multus_namespace": default_multus_namespace,
    },
    "test_standalone_di_vsphere": {
        "virtual_machines": [
            {
                "name": "mtv-tests-di-rhel8",
            },
        ],
    },
    "test_warm_di_concerns": {
        "virtual_machines": [{"name": "mtv-test-di-concern-bypath-fstab", "source_vm_power": "on"}],
        "warm_migration": True,
    },
    "test_resume_conversion_warm": {
        "virtual_machines": [
            {
                "name": "mtv-tests-rhel8",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
    },
    "test_warm_migration_ipv6": {
        "virtual_machines": [
            {
                "name": "mtv-feature-win2019-ipv6",
                "source_vm_power": "on",
                "guest_agent": True,
            },
        ],
        "warm_migration": True,
        "target_power_state": "on",
        "skip_clone": True,
    },
}

for _dir in dir():
    val = locals()[_dir]
    if type(val) not in [bool, list, dict, str, int]:
        continue

    if _dir in ["encoding", "py_file", "__annotations__"]:
        continue

    config[_dir] = locals()[_dir]  # type: ignore # noqa: F821
