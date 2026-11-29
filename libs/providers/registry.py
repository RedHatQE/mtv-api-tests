"""Provider class registry for collection-time capability lookups."""

from __future__ import annotations

from ocp_resources.provider import Provider

from libs.base_provider import BaseProvider
from libs.providers.hyperv import HyperVProvider
from libs.providers.openshift import OCPProvider
from libs.providers.openstack import OpenStackProvider
from libs.providers.ova import OVAProvider
from libs.providers.rhv import OvirtProvider
from libs.providers.vmware import VMWareProvider

_PROVIDER_CLASSES: dict[str, type[BaseProvider]] = {
    Provider.ProviderType.VSPHERE: VMWareProvider,
    Provider.ProviderType.RHV: OvirtProvider,
    Provider.ProviderType.OPENSTACK: OpenStackProvider,
    Provider.ProviderType.OPENSHIFT: OCPProvider,
    Provider.ProviderType.OVA: OVAProvider,
    Provider.ProviderType.HYPERV: HyperVProvider,
}

_PROVIDER_CHECK_PREFIXES: tuple[str, ...] = tuple(
    prefix for provider_cls in _PROVIDER_CLASSES.values() if (prefix := provider_cls.PROVIDER_CHECK_PREFIX) is not None
)


def is_post_migration_check_applicable_for_provider(check_name: str, provider_type: str | None) -> bool:
    """Return whether a post-migration check applies to the given source provider type.

    Delegates provider-specific rules to the concrete provider class in ``libs/providers/``.

    Args:
        check_name (str): Unparametrized ``test_check_*`` method name.
        provider_type (str | None): Source provider type, or ``None`` when unresolved.

    Returns:
        bool: ``True`` if the check applies (or provider is unresolved), ``False`` to deselect it.
    """
    if provider_type is None:
        return True

    provider_cls = _PROVIDER_CLASSES[provider_type]
    return provider_cls.is_post_migration_check_applicable(
        check_name=check_name,
        provider_check_prefixes=_PROVIDER_CHECK_PREFIXES,
    )
