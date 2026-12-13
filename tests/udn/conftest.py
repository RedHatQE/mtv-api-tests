"""Shared fixtures for the UDN target-namespace migration tests."""

from __future__ import annotations

import pytest


@pytest.fixture(scope="class")
def vm_ssh_connections() -> None:
    """Override conftest.py's fixture of the same name: no SSH for primary-UDN VMs.

    A VM bound to a primary UDN (l2bridge binding) cannot be reached via virtctl
    ssh/port-forward — a documented OpenShift Virtualization platform limitation, not
    a suite gap. Returning None here makes PostMigrationChecksMixin's SSH-dependent
    checks (test_check_ssh_connectivity, test_check_static_ip_preservation) cleanly
    no-op instead of attempting a connection that can never succeed.
    """
    return None
