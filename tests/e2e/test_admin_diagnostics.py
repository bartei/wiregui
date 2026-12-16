"""E2E acceptance tests for the Diagnostics page and interface address convergence.

The 2026-08-19 incident: a host DHCP client stripped wg0's IPv4 address. Handshakes kept
working, so every signal looked healthy while no peer was reachable; restarts left the
address missing. WireGUI now re-asserts its addresses and the Diagnostics page shows
whether they are present.

The WireGuard-enabled instance runs unprivileged: `ip`, `wg` and `nft` are stubs that
succeed by default and serve whatever a test stages (see conftest.CommandStub).
"""

import asyncio
import json
import os

import pytest
from playwright.async_api import Page, expect

from wiregui.config import get_settings
from wiregui.models.user import User
from wiregui.services.wireguard import _server_addresses
from tests.e2e.conftest import (
    TEST_APP_BASE,
    CommandStub,
    login,
    make_command_stubs,
    start_app,
    stop_app,
    stubbed_env,
)

WG_APP_PORT = 13005
WG_APP_BASE = f"http://localhost:{WG_APP_PORT}"

SETTINGS = get_settings()
IFACE = SETTINGS.wg_interface
V4_ADDR, V6_ADDR = _server_addresses(SETTINGS)
ADDR_SHOW = f"-json address show dev {IFACE}"


def _addr_json(*addrs: str) -> str:
    return json.dumps([{"addr_info": [
        {"local": a.split("/")[0], "prefixlen": int(a.split("/")[1])} for a in addrs
    ]}])


@pytest.fixture(scope="module")
def wg_stubs(tmp_path_factory):
    return make_command_stubs(tmp_path_factory.mktemp("wg-cmds"), ("ip", "wg", "nft"))


@pytest.fixture(scope="module")
def ip_stub(wg_stubs) -> CommandStub:
    return CommandStub(wg_stubs[1], "ip")


@pytest.fixture(scope="module")
def wg_app(wg_stubs, ip_stub):
    """A WireGuard-enabled instance whose interface already exists with only its IPv6 address,
    as after the incident."""
    ip_stub.set_output(ADDR_SHOW, _addr_json(V6_ADDR))
    env = stubbed_env(os.environ.copy(), wg_stubs, default_ok=True)
    env["WG_WG_ENABLED"] = "true"
    proc = start_app(WG_APP_PORT, env)
    yield proc
    stop_app(proc)


async def _open_diagnostics(page: Page, base: str):
    await login(page, base=base)
    await expect(page.get_by_text("My Devices")).to_be_visible(timeout=10_000)
    await page.goto(f"{base}/admin/diagnostics")
    await expect(page.get_by_text("WireGuard Interface")).to_be_visible(timeout=10_000)


async def test_startup_restores_stripped_address(wg_app, ip_stub):
    """On an existing interface missing its IPv4 address, startup puts it back."""
    # /api/health answers before the startup handler has finished, so wait for it.
    restore = f"address replace {V4_ADDR} dev {IFACE}"
    for _ in range(80):
        calls = ip_stub.calls()
        if f"link set {IFACE} up" in calls:
            break
        await asyncio.sleep(0.25)
    assert f"link add {IFACE} type wireguard" not in calls, "the interface already existed"
    assert restore in calls
    assert f"link set {IFACE} up" in calls


async def test_diagnostics_flags_missing_address(wg_app, ip_stub, page: Page, test_user: User):
    ip_stub.set_output(ADDR_SHOW, _addr_json(V6_ADDR))

    await _open_diagnostics(page, WG_APP_BASE)

    await expect(page.get_by_text("Server Addresses:")).to_be_visible()
    await expect(page.get_by_text(f"{V4_ADDR} — missing, peers unreachable")).to_be_visible()
    await expect(page.get_by_text(V6_ADDR, exact=True)).to_be_visible()


async def test_diagnostics_all_addresses_present(wg_app, ip_stub, page: Page, test_user: User):
    ip_stub.set_output(ADDR_SHOW, _addr_json(V4_ADDR, V6_ADDR, "fe80::1/64"))

    await _open_diagnostics(page, WG_APP_BASE)

    await expect(page.get_by_text(V4_ADDR, exact=True)).to_be_visible()
    await expect(page.get_by_text(V6_ADDR, exact=True)).to_be_visible()
    await expect(page.get_by_text("missing, peers unreachable")).to_have_count(0)


async def test_diagnostics_without_wireguard(page: Page, test_user: User):
    """In UI-only mode the page renders and does not probe the interface."""
    await _open_diagnostics(page, TEST_APP_BASE)

    await expect(page.get_by_text("Disabled (UI-only mode)")).to_be_visible()
    await expect(page.get_by_text("Server Addresses:")).to_have_count(0)
