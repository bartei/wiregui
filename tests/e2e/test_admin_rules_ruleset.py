"""Issue #11 acceptance: Admin → Rules → "View nftables Rules" on large rulesets.

A host with FireHOL-derived blocklists produced a ~5 MB `nft list ruleset`; rendering it
with syntax highlighting hung the browser. The app's `nft` is replaced by a stub (see
conftest.NftStub) so these tests can stage that output without root.
"""

from pathlib import Path

from playwright.async_api import Page, expect

from tests.e2e.conftest import TEST_APP_BASE, login
from wiregui.models.user import User
from wiregui.services.firewall import RULESET_DISPLAY_LIMIT

WIREGUI_TABLE_CMD = "list table inet wiregui"
FULL_RULESET_CMD = "list ruleset"

WIREGUI_TABLE = """table inet wiregui {
\tchain forward {
\t\ttype filter hook forward priority filter; policy accept;
\t\tip saddr 10.3.2.2 jump user_e2e_marker
\t}
}"""

HEAD_MARKER = "table inet firehol-head-marker {"
TAIL_MARKER = "# firehol-tail-marker"


def _large_ruleset(target_bytes: int = 5_000_000) -> str:
    """Build a ruleset shaped like the reporter's: one huge interval set of blocked networks."""
    lines = [HEAD_MARKER, "\tset firehol_level1 {", "\t\ttype ipv4_addr", "\t\tflags interval", "\t\telements = {"]
    size = sum(len(x) + 1 for x in lines)
    i = 0
    while size < target_bytes:
        line = f"\t\t\t{(i >> 16) & 255}.{(i >> 8) & 255}.{i & 255}.0/24,"
        lines.append(line)
        size += len(line) + 1
        i += 1
    lines += ["\t\t}", "\t}", "}", TAIL_MARKER]
    return "\n".join(lines)


async def _open_ruleset_dialog(page: Page):
    await login(page)
    await expect(page.get_by_text("My Devices")).to_be_visible(timeout=10_000)
    await page.goto(f"{TEST_APP_BASE}/admin/rules")
    await expect(page.locator("role=main").get_by_text("Firewall Rules")).to_be_visible(timeout=10_000)
    await page.get_by_role("button", name="View nftables Rules").click()
    await expect(page.get_by_text("nftables Ruleset", exact=True)).to_be_visible(timeout=5_000)


def _output(page: Page):
    return page.get_by_test_id("ruleset-output")


async def test_default_view_shows_only_wiregui_table(page: Page, test_user: User, nft_stub):
    """The dialog lists WireGUI's own table by default and never touches the full ruleset."""
    nft_stub.set_output(WIREGUI_TABLE_CMD, WIREGUI_TABLE)
    nft_stub.set_output(FULL_RULESET_CMD, _large_ruleset(10_000))

    await _open_ruleset_dialog(page)

    await expect(_output(page)).to_contain_text("jump user_e2e_marker", timeout=5_000)
    await expect(_output(page)).not_to_contain_text("firehol-head-marker")
    await expect(page.get_by_text("showing the first")).to_have_count(0)


async def test_full_large_ruleset_is_truncated_and_ui_stays_responsive(page: Page, test_user: User, nft_stub):
    """A ~5 MB full ruleset renders capped with a notice, and the page keeps working."""
    nft_stub.set_output(WIREGUI_TABLE_CMD, WIREGUI_TABLE)
    nft_stub.set_output(FULL_RULESET_CMD, _large_ruleset())

    await _open_ruleset_dialog(page)
    await page.get_by_text("Show full system ruleset").click()

    await expect(page.get_by_text("showing the first")).to_be_visible(timeout=15_000)
    output = _output(page)
    await expect(output).to_contain_text("firehol-head-marker")
    await expect(output).not_to_contain_text("firehol-tail-marker")
    rendered = await output.evaluate("el => new TextEncoder().encode(el.textContent).length")
    assert 0 < rendered <= RULESET_DISPLAY_LIMIT

    # The page must still respond: close the dialog and open another one.
    await page.get_by_role("button", name="Close").click()
    await expect(page.get_by_text("nftables Ruleset", exact=True)).to_be_hidden(timeout=5_000)
    await page.get_by_role("button", name="Add Rule").click()
    await expect(page.get_by_text("New Firewall Rule")).to_be_visible(timeout=5_000)


async def test_download_returns_full_untruncated_ruleset(page: Page, test_user: User, nft_stub):
    """Download delivers the complete listing, not the truncated view."""
    ruleset = _large_ruleset()
    nft_stub.set_output(WIREGUI_TABLE_CMD, WIREGUI_TABLE)
    nft_stub.set_output(FULL_RULESET_CMD, ruleset)

    await _open_ruleset_dialog(page)
    await page.get_by_text("Show full system ruleset").click()
    await expect(page.get_by_text("showing the first")).to_be_visible(timeout=15_000)

    async with page.expect_download(timeout=30_000) as dl_info:
        await page.get_by_role("button", name="Download").click()
    download = await dl_info.value

    assert download.suggested_filename == "nft-ruleset.txt"
    assert Path(await download.path()).read_text() == ruleset


async def test_download_default_view_is_wiregui_table(page: Page, test_user: User, nft_stub):
    nft_stub.set_output(WIREGUI_TABLE_CMD, WIREGUI_TABLE)

    await _open_ruleset_dialog(page)
    await expect(_output(page)).to_contain_text("jump user_e2e_marker", timeout=5_000)

    async with page.expect_download() as dl_info:
        await page.get_by_role("button", name="Download").click()
    download = await dl_info.value

    assert download.suggested_filename == "nft-wiregui-table.txt"
    assert Path(await download.path()).read_text() == WIREGUI_TABLE


async def test_small_full_ruleset_is_not_truncated(page: Page, test_user: User, nft_stub):
    ruleset = _large_ruleset(20_000)
    nft_stub.set_output(WIREGUI_TABLE_CMD, WIREGUI_TABLE)
    nft_stub.set_output(FULL_RULESET_CMD, ruleset)

    await _open_ruleset_dialog(page)
    await page.get_by_text("Show full system ruleset").click()

    await expect(_output(page)).to_contain_text("firehol-tail-marker", timeout=5_000)
    await expect(page.get_by_text("showing the first")).to_have_count(0)


async def test_nft_failure_shows_message(page: Page, test_user: User, nft_stub):
    """If nft fails (no table yet, no privileges), the dialog explains instead of erroring."""
    nft_stub.set_error(WIREGUI_TABLE_CMD, "Error: No such file or directory")

    await _open_ruleset_dialog(page)

    await expect(_output(page)).to_contain_text("Could not run 'nft list table inet wiregui'", timeout=5_000)
