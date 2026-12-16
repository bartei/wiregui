"""E2E acceptance tests for issue #10 — bind OIDC users by a chosen claim.

Matching OIDC logins by email created a second account when a user changed their email
at the IdP. With `bind_claim: sub` the same IdP identity keeps its account and the
account's email follows the IdP.

Needs the mock-oidc container: docker compose up -d mock-oidc. Its login form takes the
`sub` as username and extra claims as JSON, which lets the tests change only the email.
"""

import json
import os

import pytest
import pytest_asyncio
from playwright.async_api import Browser, expect
from sqlmodel import select

from wiregui.db import async_session
from wiregui.models.oidc_connection import OIDCConnection
from wiregui.models.user import User
from wiregui.utils.time import utcnow
from tests.e2e.conftest import _cleanup_user_by_email, start_app, stop_app
from tests.e2e.test_idp_seed import MOCK_OIDC_DISCOVERY, _write_yaml

BINDING_APP_PORT = 13004
BINDING_APP_BASE = f"http://localhost:{BINDING_APP_PORT}"

SUB = "e2e-binding-subject"
OLD_EMAIL = "e2e-binding-old@example.com"
NEW_EMAIL = "e2e-binding-new@example.com"


def _provider(provider_id: str, **extra) -> dict:
    return {
        "id": provider_id,
        "label": f"Sign in with {provider_id}",
        "scope": "openid email profile",
        "client_id": "wiregui-test",
        "client_secret": "wiregui-test-secret",
        "discovery_document_uri": MOCK_OIDC_DISCOVERY,
        "auto_create_users": True,
        **extra,
    }


@pytest.fixture(scope="module")
def app_with_binding_idps():
    """A WireGUI instance with two providers on the mock IdP: one binding by sub, one default."""
    yaml_path = _write_yaml({"openid_connect_providers": [
        _provider("sub-idp", bind_claim="sub"),
        _provider("email-idp"),
    ]})
    proc = start_app(BINDING_APP_PORT, {**os.environ, "WG_IDP_CONFIG_FILE": str(yaml_path)})
    yield proc
    stop_app(proc)
    yaml_path.unlink()


@pytest_asyncio.fixture
async def clean_users(app_with_binding_idps):
    for email in (OLD_EMAIL, NEW_EMAIL):
        await _cleanup_user_by_email(email)
    yield
    for email in (OLD_EMAIL, NEW_EMAIL):
        await _cleanup_user_by_email(email)


async def _oidc_login(browser: Browser, provider_id: str, email: str, sub: str = SUB, *, accepted: bool = True) -> None:
    """Sign in through the mock IdP as `sub` with the given email, in a fresh browser.

    With accepted=False, assert WireGUI refused the login (back on /login, not signed in).
    """
    ctx = await browser.new_context()
    pg = await ctx.new_page()
    await pg.goto(f"{BINDING_APP_BASE}/auth/oidc/{provider_id}")
    await pg.wait_for_url("**/test-idp/authorize**", timeout=10_000)
    await pg.locator("input[name='username']").fill(sub)
    await pg.locator("textarea[name='claims']").fill(json.dumps({"email": email}))
    await pg.locator("input[type='submit']").click()
    await pg.wait_for_url(f"{BINDING_APP_BASE}/**", timeout=15_000)
    await pg.wait_for_load_state("networkidle")
    if accepted:
        await expect(pg.get_by_text("My Devices")).to_be_visible(timeout=10_000)
        # The signed-in identity shown in the UI is the account's current email.
        await expect(pg.get_by_text(email).first).to_be_visible(timeout=5_000)
    else:
        await pg.wait_for_url(f"{BINDING_APP_BASE}/login", timeout=10_000)
        await expect(pg.get_by_role("button", name="Sign in", exact=True)).to_be_visible(timeout=10_000)
        await expect(pg.get_by_text("My Devices")).to_have_count(0)
    await ctx.close()


async def _users_by_email() -> dict[str, User]:
    async with async_session() as session:
        users = (await session.execute(
            select(User).where(User.email.in_([OLD_EMAIL, NEW_EMAIL]))
        )).scalars().all()
        return {u.email: u for u in users}


async def test_sub_binding_email_change_signs_into_same_account(
    app_with_binding_idps, browser: Browser, clean_users,
):
    """The reported scenario: the user changes their email at the IdP and logs in again."""
    await _oidc_login(browser, "sub-idp", OLD_EMAIL)
    before = await _users_by_email()
    assert set(before) == {OLD_EMAIL}
    user_id = before[OLD_EMAIL].id

    await _oidc_login(browser, "sub-idp", NEW_EMAIL)

    after = await _users_by_email()
    assert set(after) == {NEW_EMAIL}, "no second account; the existing one took the new email"
    assert after[NEW_EMAIL].id == user_id

    async with async_session() as session:
        conns = (await session.execute(
            select(OIDCConnection).where(OIDCConnection.user_id == user_id)
        )).scalars().all()
    assert [(c.provider, c.bound_claim, c.bound_value) for c in conns] == [("sub-idp", "sub", SUB)]


async def test_email_binding_is_still_the_default(
    app_with_binding_idps, browser: Browser, clean_users,
):
    """Without bind_claim the provider still matches by email, as before this change."""
    await _oidc_login(browser, "email-idp", OLD_EMAIL)
    await _oidc_login(browser, "email-idp", NEW_EMAIL)

    users = await _users_by_email()
    assert set(users) == {OLD_EMAIL, NEW_EMAIL}
    assert users[OLD_EMAIL].id != users[NEW_EMAIL].id


async def test_other_identity_with_same_email_is_refused(
    app_with_binding_idps, browser: Browser, clean_users,
):
    """Someone who sets the victim's email at the IdP must not get into the victim's account."""
    await _oidc_login(browser, "sub-idp", OLD_EMAIL)
    victim_id = (await _users_by_email())[OLD_EMAIL].id

    await _oidc_login(browser, "sub-idp", OLD_EMAIL, sub="e2e-binding-attacker", accepted=False)

    async with async_session() as session:
        conns = (await session.execute(
            select(OIDCConnection).where(OIDCConnection.provider == "sub-idp",
                                         OIDCConnection.user_id == victim_id)
        )).scalars().all()
    assert [(c.bound_claim, c.bound_value) for c in conns] == [("sub", SUB)], "binding unchanged"


async def test_disabled_user_is_refused(app_with_binding_idps, browser: Browser, clean_users):
    await _oidc_login(browser, "sub-idp", OLD_EMAIL)
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.email == OLD_EMAIL))).scalar_one()
        user.disabled_at = utcnow()
        session.add(user)
        await session.commit()

    await _oidc_login(browser, "sub-idp", OLD_EMAIL, accepted=False)
