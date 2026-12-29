# Toehold (Copy Appliance) disk transfer: MTV deploys a copy appliance VM inside vSphere and
# exposes the disks through it over NBD instead of using VDDK (VIRTSTRAT-757, MTV 5.0).

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ocp_resources.copy_appliance_template import CopyApplianceTemplate
from ocp_resources.deployment import Deployment
from ocp_resources.forklift_controller import ForkliftController
from ocp_resources.provider import Provider
from ocp_resources.resource import ResourceEditor
from pyVmomi import vim
from simple_logger.logger import get_logger
from timeout_sampler import TimeoutSampler, TimeoutExpiredError

from utilities.copyoffload_constants import FORKLIFT_CONTROLLER_NAME
from utilities.naming import K8S_NAME_MAX_LENGTH
from utilities.resources import create_and_store_resource, unregister_teardown_resource

if TYPE_CHECKING:
    import pytest
    from kubernetes.dynamic import DynamicClient

    from libs.providers.vmware import VMWareProvider

LOGGER = get_logger(__name__)

# The product's copy appliance gate (settings.CopyAppliance.EnabledForPlan) returns false when
# a VDDK image is configured, and settings.GetVDDKImage falls back to the controller's global
# VDDK_IMAGE env var when the provider setting is empty. Both must be clear for the appliance
# to be used, so the toehold setup asserts on them.
VDDK_INIT_IMAGE_SETTING = "vddkInitImage"
# The product default the UI-created templates build from; kept explicit so template builds
# stay stable regardless of a future controller-side default change.
DEFAULT_BASE_DISK_CONTAINER_IMAGE = "registry.redhat.io/rhel9/rhel-guest-image:latest"
UI_DISK_TRANSFER_METHOD_ANNOTATION = "forklift.konveyor.io/ui-disk-transfer-method"
GLOBAL_VDDK_IMAGE_ENV = "VDDK_IMAGE"

# The forklift operator rolls the controller deployment when its CR changes; used for
# waiting until the controller reports RUNNING again after the copy appliance patch.
FORKLIFT_CONTROLLER_ROLLOUT_TIMEOUT = 600

# Template build (libguestfs customize, image upload, vSphere clone) takes minutes; the
# provider's appliance check pod runs only after the template is ready.
COPY_APPLIANCE_TEMPLATE_TIMEOUT = 1800
COPY_APPLIANCE_CHECK_TIMEOUT = 1800

# The provider controller generates the copy appliance SSH secrets asynchronously after the
# settings patch; the CAT controller fails terminally if it runs before they exist.
PROVIDER_COPY_APPLIANCE_SECRETS_TIMEOUT = 300

# Hardcoded toehold (copy appliance) configuration, keyed by source provider name. The
# appliance placement (resource pool, datastore, folder, network) belongs to a specific
# vCenter, not to a vSphere version, so keying by provider name keeps an
# unrelated vCenter running the same vSphere version from receiving these paths. A provider
# absent here has no appliance configuration: --toehold fails fast for it, and without the
# flag the regular VDDK transfer path runs unchanged.
_TOEHOLD_SHARED_CONFIG = {
    "datacenter": "Datacenter",
    "folder": "/Datacenter/vm",
    "network": "VM Network",
}

TOEHOLD_CONFIG_BY_PROVIDER = {
    "vsphere-7.0.3": {
        **_TOEHOLD_SHARED_CONFIG,
        "resource_pool": "/Datacenter/host/10.6.46.28/Resources",
        # Place the appliance template and every appliance clone on the large VMFS, not the
        # 94.8 GiB datastore1: a tier0 run needs the template plus one clone per migrating VM
        # (and the shared-disk class clones 2x16 GiB of source VMs onto datastore1).
        "datastore": "datastore2",
    },
    "vsphere-8.0.1": {
        **_TOEHOLD_SHARED_CONFIG,
        "resource_pool": "/Datacenter/host/mtv-cluster/Resources",
        # This vCenter has no large VMFS: datastore1 is 94.8 GiB, so the appliance goes on the
        # NFS datastore the tests already use.
        "datastore": "mtv-nfs-psi-rdu2-v8",
    },
}


# Fixtures that build their own source Provider resource (certificate-field and
# insecure-connection variants). The toehold appliance setup patches only the session provider,
# so a test using one of these would migrate over the VDDK path while its Plan readiness check
# reported appliance-path coverage.
_TOEHOLD_OWN_PROVIDER_FIXTURES = frozenset({"ca_crt_source_provider", "insecure_source_provider"})


def is_xdist_multi_worker(config: pytest.Config) -> bool:
    """Return whether pytest is running with multiple xdist workers.

    Args:
        config (pytest.Config): Active pytest config.

    Returns:
        bool: True when running with more than one xdist worker (``-n`` > 1 / ``auto`` / ``logical``).
    """
    workerinput = getattr(config, "workerinput", None)
    if isinstance(workerinput, dict):
        return int(workerinput.get("workercount", 0)) > 1
    numprocesses = config.getoption("numprocesses", default=None)
    if numprocesses is None:
        return False
    if isinstance(numprocesses, int):
        return numprocesses > 1
    return str(numprocesses) not in ("0", "1")


def toehold_skip_reason(item: pytest.Item) -> str | None:
    """Return the skip reason for a test item incompatible with --toehold, or None.

    Args:
        item (pytest.Item): Collected test item.

    Returns:
        str | None: Skip reason when the item cannot run under --toehold, else None.
    """
    if _TOEHOLD_OWN_PROVIDER_FIXTURES.intersection(item.fixturenames):
        return (
            "--toehold configures only the session source provider; this test "
            "creates its own Provider, so keep it out of toehold runs"
        )
    if item.get_closest_marker("vddk_baseline"):
        # The appliance setup clears the provider's vddkInitImage, so a test that
        # compares a real VDDK transfer against another path would silently compare
        # against the appliance instead. Keep it out of toehold runs rather than
        # reporting a comparison the run cannot make.
        return (
            "--toehold clears the source provider's vddkInitImage; this test "
            "needs a genuine VDDK baseline, run it without --toehold"
        )
    return None


def toehold_usage_error(
    provider_name: str,
    provider_type: str | None,
    provider_data: dict[str, Any],
) -> str | None:
    """Return the --toehold usage error for the selected source provider.

    Args:
        provider_name (str): Selected source provider name from the test config.
        provider_type (str | None): Provider type (None when the provider is not configured).
        provider_data (dict[str, Any]): Source provider configuration data from providers JSON.

    Returns:
        str | None: The usage error message, or None when the provider supports toehold.
    """
    if provider_type != Provider.ProviderType.VSPHERE or provider_name not in TOEHOLD_CONFIG_BY_PROVIDER:
        return (
            f"--toehold has no copy appliance configuration for source provider "
            f"'{provider_name}' (type '{provider_type}', version "
            f"'{provider_data['version']}'). Supported providers: "
            f"{', '.join(TOEHOLD_CONFIG_BY_PROVIDER)}."
        )
    return None


def get_toehold_config(provider_name: str, provider_type: str) -> dict[str, Any]:
    """Return the copy appliance configuration for the source provider.

    Args:
        provider_name (str): Source provider name.
        provider_type (str): Source provider type.

    Returns:
        dict[str, Any]: The toehold configuration for the provider.

    Raises:
        ValueError: If the provider type is not vSphere or the provider has no appliance
            configuration.
    """
    if provider_type != Provider.ProviderType.VSPHERE:
        raise ValueError(f"Toehold requires a vSphere provider, but got '{provider_type}'.")
    if provider_name not in TOEHOLD_CONFIG_BY_PROVIDER:
        raise ValueError(
            f"No copy appliance configuration for source provider '{provider_name}'. "
            f"Supported providers: {', '.join(TOEHOLD_CONFIG_BY_PROVIDER)}."
        )
    return TOEHOLD_CONFIG_BY_PROVIDER[provider_name]


def _wait_for_forklift_controller_running(forklift_controller: ForkliftController) -> None:
    """Wait until the ForkliftController reports its Running condition.

    The operator reconciles the CR asynchronously, so both applying and restoring the
    feature gate need this wait: returning before the controller is Running again would let a
    later regular run start against a controller that still serves the previous configuration.

    Args:
        forklift_controller (ForkliftController): The ForkliftController to wait for.

    Raises:
        TimeoutExpiredError: If the controller does not report Running in time.
    """
    forklift_controller.wait_for_condition(
        status=forklift_controller.Condition.Status.TRUE,
        condition=forklift_controller.Condition.Type.RUNNING,
        timeout=FORKLIFT_CONTROLLER_ROLLOUT_TIMEOUT,
    )


def patch_forklift_controller(
    ocp_admin_client: DynamicClient,
    mtv_namespace: str,
    state: ToeholdClusterState,
) -> None:
    """Enable the copy appliance feature on the ForkliftController, with backup for restore.

    The gate is restored on teardown: leaving ``feature_copy_appliance`` enabled after a
    toehold run breaks subsequent non-toehold vSphere plans that omit ``vddkInitImage``
    (MTV validates them as copy-appliance plans and rejects them for missing
    ``spec.settings.datacenter``). No other controller config is patched: the base disk image
    stays at the controller default (rhel-guest-image:latest), the same image the product's
    own UI flow builds templates with.

    Args:
        ocp_admin_client (DynamicClient): OpenShift admin client.
        mtv_namespace (str): Namespace where the ForkliftController is installed.
        state (ToeholdClusterState): Sink updated with the editor and controller before
            waiting, so a rollout timeout still restores the CR on teardown.

    Raises:
        TimeoutExpiredError: If the controller does not report Running after the patch.
    """
    forklift_controller = ForkliftController(
        client=ocp_admin_client,
        name=FORKLIFT_CONTROLLER_NAME,
        namespace=mtv_namespace,
        ensure_exists=True,
    )

    controller_editor = ResourceEditor(patches={forklift_controller: {"spec": {"feature_copy_appliance": "true"}}})
    controller_editor.update(backup_resources=True)
    state.forklift_controller = forklift_controller
    state.controller_editor = controller_editor
    _wait_for_forklift_controller_running(forklift_controller=forklift_controller)


def patch_provider_copy_appliance_settings(
    provider: Provider,
    toehold_config: dict[str, Any],
    placement: dict[str, str],
) -> ResourceEditor:
    """Patch the provider's copy appliance settings, with backup for restore.

    Mirrors the UI copy-appliance flow: sets the disk-transfer-method annotation and the
    provider placement settings (managed object IDs) so the provider controller generates
    the copy appliance SSH keypair secrets before the suite creates the
    CopyApplianceTemplate.

    The provider's vddkInitImage is cleared in the same patch: the product gives VDDK
    priority over the copy appliance, so otherwise the appliance is validated but never used.

    Args:
        provider (Provider): The source Provider OCP resource.
        toehold_config (dict[str, Any]): Validated toehold configuration (carries the
            datacenter name the check appliance deployment requires).
        placement (dict[str, str]): Placement managed object IDs from
            resolve_copy_appliance_placement, keyed by the toehold config keys
            (datastore, folder, network, resource_pool).

    Returns:
        ResourceEditor: Editor applied with backup_resources=True; call restore() on teardown.
    """
    editor = ResourceEditor(
        patches={
            provider: {
                # Same annotation the UI sets for a copy-appliance provider.
                "metadata": {
                    "annotations": {
                        UI_DISK_TRANSFER_METHOD_ANNOTATION: "copy-appliance",
                    }
                },
                "spec": {
                    "settings": {
                        # A merge-patch null deletes the key. The product gives VDDK priority
                        # over the copy appliance (EnabledForPlan), so a provider that keeps
                        # vddkInitImage silently transfers every disk over VDDK even when the
                        # appliance is built and validated.
                        "vddkInitImage": None,
                        "datacenter": toehold_config["datacenter"],
                        "copyApplianceDatastore": placement["datastore"],
                        "copyApplianceFolder": placement["folder"],
                        "copyApplianceNetwork": placement["network"],
                        "copyApplianceResourcePool": placement["resource_pool"],
                    }
                },
            }
        }
    )
    editor.update(backup_resources=True)
    return editor


def assert_copy_appliance_path_enabled(
    provider: Provider,
    ocp_admin_client: DynamicClient,
    mtv_namespace: str,
) -> None:
    """Fail fast when the product would still prefer VDDK over the copy appliance.

    The appliance is built and validated regardless of the VDDK setting, so a fallback is
    silent: every disk transfers over VDDK while the run still looks like a toehold run.
    This mirrors the product gate before the migration, including its fallback to the
    controller's global VDDK image.

    Args:
        provider (Provider): The source Provider OCP resource.
        ocp_admin_client (DynamicClient): OpenShift admin client.
        mtv_namespace (str): Namespace where the ForkliftController is installed.

    Raises:
        ValueError: If a VDDK image would take priority over the copy appliance.
    """
    # Re-read: ResourceEditor patches through the API without refreshing the wrapper's
    # cached instance, so the in-memory provider would still show the cleared setting.
    patched_provider = Provider(
        client=ocp_admin_client,
        name=provider.name,
        namespace=provider.namespace,
        ensure_exists=True,
    )
    provider_settings = patched_provider.instance.to_dict()["spec"].get("settings") or {}
    if provider_vddk_image := provider_settings.get(VDDK_INIT_IMAGE_SETTING):
        raise ValueError(
            f"Provider '{provider.name}' sets {VDDK_INIT_IMAGE_SETTING} "
            f"('{provider_vddk_image}'). The product prefers VDDK over the copy appliance, "
            "so --toehold would transfer every disk over VDDK instead of the appliance."
        )

    controller_deployment = Deployment(
        client=ocp_admin_client,
        name=FORKLIFT_CONTROLLER_NAME,
        namespace=mtv_namespace,
        ensure_exists=True,
    )
    controller_dict = controller_deployment.instance.to_dict()
    for container in controller_dict["spec"]["template"]["spec"]["containers"]:
        for env_var in container.get("env", []):
            if env_var["name"] == GLOBAL_VDDK_IMAGE_ENV and env_var.get("value"):
                raise ValueError(
                    f"Forklift controller deployment sets a global {GLOBAL_VDDK_IMAGE_ENV} "
                    f"('{env_var['value']}'). The product falls back to it when the provider "
                    "has no VDDK image, so --toehold would transfer every disk over VDDK."
                )


def copy_appliance_template_name(provider: Provider) -> str:
    """Return the CopyApplianceTemplate name the controllers look up for this provider.

    Args:
        provider (Provider): The source Provider OCP resource.

    Returns:
        str: ``<provider>-copy-appliance-template``.

    Raises:
        ValueError: If the name exceeds the Kubernetes name limit — truncation would break the
            controller lookup, so an over-long provider name is a configuration error.
    """
    template_name = f"{provider.name}-copy-appliance-template"
    if len(template_name) > K8S_NAME_MAX_LENGTH:
        raise ValueError(
            f"CopyApplianceTemplate name '{template_name}' exceeds the Kubernetes limit "
            f"({K8S_NAME_MAX_LENGTH} chars); use a shorter provider name."
        )
    return template_name


def assert_copy_appliance_template_absent(
    ocp_admin_client: DynamicClient,
    provider: Provider,
    template_name: str,
) -> None:
    """Fail fast when a template with the provider's fixed name already exists.

    The template name is fixed per provider, so an existing one is a leftover from another
    session: reusing (and deleting it on teardown) would destroy foreign state.

    Args:
        ocp_admin_client (DynamicClient): OpenShift admin client.
        provider (Provider): The source Provider OCP resource.
        template_name (str): The fixed template name for that provider.

    Raises:
        ValueError: If a CopyApplianceTemplate with that name already exists.
    """
    for existing_template in CopyApplianceTemplate.get(client=ocp_admin_client, namespace=provider.namespace):
        if existing_template.name == template_name:
            raise ValueError(
                f"CopyApplianceTemplate '{template_name}' already exists in namespace "
                f"'{provider.namespace}'; delete the leftover before running."
            )


def resolve_copy_appliance_placement(
    vmware_provider: "VMWareProvider",
    toehold_config: dict[str, Any],
) -> dict[str, str]:
    """Resolve configured vSphere names and inventory paths to managed object IDs.

    The provider's copy appliance settings (copyApplianceDatastore and friends) carry
    managed object IDs, and the provider controller derives the CopyApplianceTemplate
    spec from them — the same flow the UI applies for a copy-appliance provider. The
    configured names and inventory paths are resolved through the live vCenter connection
    the session already uses for cloning.

    Args:
        vmware_provider (VMWareProvider): Source provider connected to the toehold vCenter.
        toehold_config (dict[str, Any]): Validated toehold configuration.

    Returns:
        dict[str, str]: Managed object IDs keyed by the toehold config placement keys
            (datastore, folder, network, resource_pool).

    Raises:
        ValueError: If any configured name or path does not resolve in vCenter.
    """
    return {
        "datastore": vmware_provider.get_obj([vim.Datastore], toehold_config["datastore"])._moId,
        "folder": vmware_provider.get_folder_by_path(path=toehold_config["folder"])._moId,
        "network": vmware_provider.get_obj([vim.Network], toehold_config["network"])._moId,
        "resource_pool": vmware_provider.get_resource_pool_by_path(path=toehold_config["resource_pool"])._moId,
    }


def create_provider_copy_appliance_template(
    ocp_admin_client: DynamicClient,
    placement: dict[str, str],
    fixture_store: dict[str, Any],
    provider: Provider,
) -> CopyApplianceTemplate:
    """Create the provider's CopyApplianceTemplate once its SSH secrets exist.

    The template is created by the API (this suite), completing the setup the same way the
    UI's disk-transfer finish action does; the provider controller does not create it on its
    own. The name is fixed: the provider controller's appliance check, the plan controller
    and the template sync all look it up as <provider>-copy-appliance-template in the
    provider's namespace. The body is built explicitly (kind_dict) because the schema
    identifies the placement resources by managed object ID, while the generated
    ocp_resources class still models the older string fields.

    Args:
        ocp_admin_client (DynamicClient): OpenShift admin client.
        placement (dict[str, str]): Placement managed object IDs from
            resolve_copy_appliance_placement, keyed by the toehold config keys
            (datastore, folder, network, resource_pool).
        fixture_store (dict[str, Any]): Session fixture store for resource tracking.
        provider (Provider): The source Provider OCP resource.

    Returns:
        CopyApplianceTemplate: The created CopyApplianceTemplate resource.

    Raises:
        TimeoutExpiredError: If the provider does not name its copy appliance SSH secrets in
            time.
        ValueError: If a template with that name already exists in the provider namespace.
    """
    _wait_for_provider_copy_appliance_secrets(provider=provider)

    template_name = copy_appliance_template_name(provider=provider)
    assert_copy_appliance_template_absent(
        ocp_admin_client=ocp_admin_client,
        provider=provider,
        template_name=template_name,
    )

    template_body = {
        "apiVersion": "forklift.konveyor.io/v1beta1",
        "kind": CopyApplianceTemplate.kind,
        "metadata": {"name": template_name, "namespace": provider.namespace},
        "spec": {
            "baseDisk": {"containerImage": DEFAULT_BASE_DISK_CONTAINER_IMAGE},
            "datastore": {"id": placement["datastore"]},
            "folder": {"id": placement["folder"]},
            "network": {"id": placement["network"]},
            "resourcePool": {"id": placement["resource_pool"]},
            "provider": {"name": provider.name, "namespace": provider.namespace},
            "templateName": template_name,
        },
    }

    return create_and_store_resource(
        fixture_store=fixture_store,
        resource=CopyApplianceTemplate,
        client=ocp_admin_client,
        name=template_name,
        namespace=provider.namespace,
        kind_dict=template_body,
        # The caller owns the fixed name; the pre-check above covers the common case and this
        # covers a concurrent actor creating the same template between check and deploy.
        on_conflict="fail",
    )


def _wait_for_provider_copy_appliance_secrets(provider: Provider) -> None:
    """Wait until the provider status names its copy appliance SSH secrets.

    The provider controller generates the copy appliance SSH keypair secrets asynchronously
    once the copyAppliance settings are set. The CAT controller fails terminally when it
    reconciles before those secrets exist, so the wait must precede the CAT creation.

    Args:
        provider (Provider): The source Provider OCP resource.

    Raises:
        TimeoutExpiredError: If the provider does not name its copy appliance SSH secrets in
            time.
    """
    for public_secret in TimeoutSampler(
        wait_timeout=PROVIDER_COPY_APPLIANCE_SECRETS_TIMEOUT,
        sleep=5,
        func=lambda: provider.instance.status.get("copyApplianceSSHPublicSecret"),
    ):
        if public_secret:
            break


def wait_copy_appliance_template_ready(
    copy_appliance_template: CopyApplianceTemplate,
    provider: Provider,
) -> None:
    """Wait until the template is built and the provider's appliance check passes.

    Fails fast on a terminal Failed build phase instead of blocking for the full
    timeout, so the controller's failure details surface immediately.

    Args:
        copy_appliance_template (CopyApplianceTemplate): The template to wait for.
        provider (Provider): The source Provider OCP resource.

    Raises:
        TimeoutExpiredError: If the template build or the provider appliance check does not
            succeed in time.
        ValueError: If the template build or the provider appliance check fails.
    """
    LOGGER.info(f"Waiting for CopyApplianceTemplate {copy_appliance_template.name} to build")
    for phase in TimeoutSampler(
        wait_timeout=COPY_APPLIANCE_TEMPLATE_TIMEOUT,
        sleep=10,
        func=lambda: getattr(getattr(copy_appliance_template.instance, "status", None), "phase", None),
    ):
        if phase == "Succeeded":
            break
        if phase == "Failed":
            raise ValueError(
                f"Copy appliance template '{copy_appliance_template.name}' build failed: "
                f"{copy_appliance_template.instance.status}"
            )

    _wait_for_provider_copy_appliance_check(provider=provider)


def _wait_for_provider_copy_appliance_check(provider: Provider) -> None:
    """Wait until the provider's copy appliance check passes.

    The check clones the template, boots an appliance, and sets it up. The verdict is recorded
    on the durable CopyApplianceChecked condition (True even when the check FAILED), while the
    blocking CopyApplianceCheckNotReady condition is set both while the check is pending
    (reason CopyApplianceCheckPending, e.g. while the template is still building) and when it
    failed (reason CopyApplianceCheckFailed). The wait therefore fails fast only on the failed
    reason and otherwise samples until the checked condition arrives without the blocker.

    Args:
        provider (Provider): The source Provider OCP resource.

    Raises:
        TimeoutExpiredError: If the check does not complete in time.
        ValueError: If the check completed with a failure.
    """
    for conditions in TimeoutSampler(
        wait_timeout=COPY_APPLIANCE_CHECK_TIMEOUT,
        sleep=10,
        func=lambda: {condition["type"]: condition for condition in provider.instance.status.get("conditions", [])},
    ):
        checked = conditions.get("CopyApplianceChecked")
        blocked = conditions.get("CopyApplianceCheckNotReady")
        if blocked and blocked.get("status") == "True" and "Failed" in str(blocked.get("reason", "")):
            raise ValueError(f"Copy appliance check failed: {blocked.get('message')}")
        if checked and checked.get("status") == "True" and not blocked:
            return


@dataclass
class ToeholdClusterState:
    """Cluster-wide changes applied by the toehold setup, in restore order.

    Each field is filled in as the matching change is applied, so a setup that fails part-way
    still restores everything that was already applied instead of leaving the cluster on the
    patched appliance configuration.

    Attributes:
        settings_editor (ResourceEditor | None): Provider settings editor, once applied.
        forklift_controller (ForkliftController | None): Patched ForkliftController CR, once
            updated.
        controller_editor (ResourceEditor | None): ForkliftController feature-gate editor,
            once applied.
        copy_appliance_template (CopyApplianceTemplate | None): Created CopyApplianceTemplate
            CR, deleted before restoring Provider settings and ForkliftController on teardown.
    """

    settings_editor: ResourceEditor | None = field(default=None)
    forklift_controller: ForkliftController | None = field(default=None)
    controller_editor: ResourceEditor | None = field(default=None)
    copy_appliance_template: CopyApplianceTemplate | None = field(default=None)


def apply_toehold_setup(
    ocp_admin_client: DynamicClient,
    ocp_provider: Provider,
    vmware_provider: "VMWareProvider",
    toehold_config: dict[str, Any],
    fixture_store: dict[str, Any],
    mtv_namespace: str,
    state: ToeholdClusterState,
) -> None:
    """Apply every cluster-wide toehold change, cheapest fail-fast checks first.

    Args:
        ocp_admin_client (DynamicClient): OpenShift admin client.
        ocp_provider (Provider): The session's source Provider OCP resource.
        vmware_provider (VMWareProvider): Source provider connected to the toehold vCenter,
            used to resolve the placement managed object IDs the template spec requires.
        toehold_config (dict[str, Any]): Validated toehold configuration.
        fixture_store (dict[str, Any]): Session fixture store for resource tracking.
        mtv_namespace (str): Namespace where the ForkliftController is installed.
        state (ToeholdClusterState): Sink updated as each change is applied, so the caller can
            restore a partially applied setup.

    Raises:
        ValueError: If the appliance path is disabled, or a leftover template exists.
    """
    # Leftover template first: the settings patch below can already make the provider
    # controller reconcile the appliance if the feature gate is already enabled on the cluster.
    assert_copy_appliance_template_absent(
        ocp_admin_client=ocp_admin_client,
        provider=ocp_provider,
        template_name=copy_appliance_template_name(provider=ocp_provider),
    )

    placement = resolve_copy_appliance_placement(
        vmware_provider=vmware_provider,
        toehold_config=toehold_config,
    )

    # Provider settings next: the assertion below reads them back from the cluster.
    state.settings_editor = patch_provider_copy_appliance_settings(
        provider=ocp_provider,
        toehold_config=toehold_config,
        placement=placement,
    )
    assert_copy_appliance_path_enabled(
        provider=ocp_provider,
        ocp_admin_client=ocp_admin_client,
        mtv_namespace=mtv_namespace,
    )

    # Cluster-wide override: the feature gate must be on before the controller reconciles
    # the provider template below, and is restored on teardown so subsequent non-toehold
    # vSphere runs without vddkInitImage are not routed into copy-appliance validation.
    patch_forklift_controller(
        ocp_admin_client=ocp_admin_client,
        mtv_namespace=mtv_namespace,
        state=state,
    )

    # The template completes the setup the way the UI's disk-transfer finish action does:
    # the provider settings alone do not make the controller create it. The provider's
    # pull access to the nbd imagestream is covered by the MTV-7457 product fix.
    state.copy_appliance_template = create_provider_copy_appliance_template(
        ocp_admin_client=ocp_admin_client,
        placement=placement,
        fixture_store=fixture_store,
        provider=ocp_provider,
    )
    wait_copy_appliance_template_ready(
        copy_appliance_template=state.copy_appliance_template,
        provider=ocp_provider,
    )


def _provider_exists(ocp_admin_client: DynamicClient, provider: Provider) -> bool:
    """Return whether the provider resource still exists in the cluster.

    Args:
        ocp_admin_client (DynamicClient): OpenShift admin client.
        provider (Provider): The provider to look for.

    Returns:
        bool: True when a provider with that name is present in its namespace.
    """
    return any(
        existing.name == provider.name
        for existing in Provider.get(client=ocp_admin_client, namespace=provider.namespace)
    )


def _delete_copy_appliance_template(
    ocp_admin_client: DynamicClient,
    state: ToeholdClusterState,
    fixture_store: dict[str, Any],
    provider: Provider | None,
) -> None:
    """Delete the session's CopyApplianceTemplate while the appliance settings are still active.

    Covers both a fully created template (stored on ``state.copy_appliance_template``) and a
    template whose post-create ``deploy(wait=True)`` timed out (tracked in ``fixture_store``
    before deploy), so finalizer and vSphere template cleanup run before Provider settings and
    ``ForkliftController`` are restored.

    Args:
        ocp_admin_client (DynamicClient): OpenShift admin client.
        state (ToeholdClusterState): Cluster state holding the created template handle, if any.
        fixture_store (dict[str, Any]): Session fixture store; the deleted template is
            unregistered so session teardown does not attempt a second delete.
        provider (Provider | None): Session source provider, used to locate a tracked template
            when ``deploy(wait=True)`` failed before returning a handle.
    """
    template = state.copy_appliance_template
    if template is None and provider is not None:
        template_name = copy_appliance_template_name(provider=provider)
        tracked_templates = fixture_store.get("teardown", {}).get(CopyApplianceTemplate.kind, [])
        if any(
            entry.get("name") == template_name and entry.get("namespace") == provider.namespace
            for entry in tracked_templates
        ):
            template = CopyApplianceTemplate(
                name=template_name,
                namespace=provider.namespace,
                client=ocp_admin_client,
            )

    if template is not None and template.clean_up(wait=True):
        unregister_teardown_resource(fixture_store=fixture_store, resource=template)


def restore_toehold_setup(
    ocp_admin_client: DynamicClient,
    state: ToeholdClusterState,
    fixture_store: dict[str, Any],
    provider: Provider | None = None,
    skip_teardown: bool = False,
) -> None:
    """Restore cluster state modified by the toehold setup.

    Args:
        ocp_admin_client (DynamicClient): OpenShift admin client.
        state (ToeholdClusterState): Changes actually applied by the setup; unset fields are
            skipped, so a partially applied setup restores only what it changed.
        fixture_store (dict[str, Any]): Session fixture store tracking created resources.
        provider (Provider | None): The session provider; its settings restore is skipped when
            session cleanup already deleted it (nothing left to restore).
        skip_teardown (bool): When True (``--skip-teardown``), leave the CopyApplianceTemplate
            in place while still restoring cluster-wide settings.
    """
    try:
        if not skip_teardown:
            _delete_copy_appliance_template(
                ocp_admin_client=ocp_admin_client,
                state=state,
                fixture_store=fixture_store,
                provider=provider,
            )
    finally:
        try:
            if state.settings_editor is not None and (
                provider is None or _provider_exists(ocp_admin_client=ocp_admin_client, provider=provider)
            ):
                state.settings_editor.restore()
        finally:
            if state.controller_editor is not None and state.forklift_controller is not None:
                state.controller_editor.restore()
                _wait_for_forklift_controller_running(forklift_controller=state.forklift_controller)
