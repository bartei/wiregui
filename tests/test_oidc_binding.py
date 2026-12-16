"""OIDC user binding by a configurable claim (issue #10).

Matching OIDC logins by email created a second account when a user changed their email
at the IdP. Providers can now bind users by another claim (typically `sub`).
"""

import pytest
from sqlmodel import func, select

from wiregui.auth.oidc import OIDCLoginRejected, bind_claim, email_from_claims, resolve_user
from wiregui.models.oidc_connection import OIDCConnection
from wiregui.models.user import User

PID = "test-idp"
BY_SUB = {"id": PID, "bind_claim": "sub", "auto_create_users": True}
BY_EMAIL = {"id": PID, "auto_create_users": True}


async def _login(session, provider, **claims):
    user, conn = await resolve_user(session, PID, provider, claims)
    await session.commit()
    return user, conn


async def _user_count(session) -> int:
    return (await session.execute(select(func.count()).select_from(User))).scalar()


def test_bind_claim_defaults_to_email():
    assert bind_claim(None) == "email"
    assert bind_claim({"id": PID}) == "email"
    assert bind_claim({"bind_claim": ""}) == "email"
    assert bind_claim({"bind_claim": " sub "}) == "sub"


def test_email_from_claims_falls_back_to_email_shaped_sub():
    assert email_from_claims({"email": "a@x.io", "sub": "b@x.io"}) == "a@x.io"
    assert email_from_claims({"sub": "b@x.io"}) == "b@x.io"
    assert email_from_claims({"sub": "opaque-id"}) is None


async def test_email_binding_unchanged_email_change_creates_new_user(session):
    """Default behaviour is kept: with email binding an email change is a different user."""
    first, _ = await _login(session, BY_EMAIL, sub="alice", email="alice@old.io")
    second, conn = await _login(session, BY_EMAIL, sub="alice", email="alice@new.io")

    assert first.id != second.id
    assert await _user_count(session) == 2
    assert (conn.bound_claim, conn.bound_value) == ("email", "alice@new.io")


async def test_sub_binding_email_change_keeps_account_and_updates_email(session):
    """The issue #10 scenario: same `sub`, new email -> same account, email updated."""
    first, conn1 = await _login(session, BY_SUB, sub="alice", email="alice@old.io")
    second, conn2 = await _login(session, BY_SUB, sub="alice", email="alice@new.io")

    assert first.id == second.id
    assert second.email == "alice@new.io"
    assert conn1.id == conn2.id
    assert (conn2.bound_claim, conn2.bound_value) == ("sub", "alice")
    assert await _user_count(session) == 1


async def test_switching_to_sub_links_existing_account_by_email(session):
    """An account created under email binding is linked on its first login after the switch."""
    legacy, legacy_conn = await _login(session, BY_EMAIL, sub="alice", email="alice@old.io")

    user, conn = await _login(session, BY_SUB, sub="alice", email="alice@old.io")

    assert user.id == legacy.id
    assert conn.id == legacy_conn.id
    assert (conn.bound_claim, conn.bound_value) == ("sub", "alice")


async def test_legacy_connection_without_binding_is_linked(session):
    """Connections from before this change have no recorded binding."""
    user = User(email="bob@x.io", role="unprivileged")
    session.add(user)
    await session.flush()
    session.add(OIDCConnection(provider=PID, user_id=user.id))
    await session.commit()

    found, conn = await _login(session, BY_SUB, sub="bob-sub", email="bob@x.io")

    assert found.id == user.id
    assert (conn.bound_claim, conn.bound_value) == ("sub", "bob-sub")
    count = (await session.execute(select(func.count()).select_from(OIDCConnection))).scalar()
    assert count == 1


async def test_email_match_refused_when_account_bound_to_another_sub(session):
    """Someone else taking the victim's email at the IdP must not get the victim's account."""
    await _login(session, BY_SUB, sub="victim", email="victim@x.io")

    with pytest.raises(OIDCLoginRejected, match="bound to another sub"):
        await resolve_user(session, PID, BY_SUB, {"sub": "attacker", "email": "victim@x.io"})


async def test_email_not_updated_when_taken_by_another_user(session):
    other = User(email="taken@x.io", role="unprivileged")
    session.add(other)
    await session.commit()
    alice, _ = await _login(session, BY_SUB, sub="alice", email="alice@x.io")

    again, _ = await _login(session, BY_SUB, sub="alice", email="taken@x.io")

    assert again.id == alice.id
    assert again.email == "alice@x.io"


async def test_missing_bind_claim_is_rejected(session):
    with pytest.raises(OIDCLoginRejected, match="'oid' claim"):
        await resolve_user(session, PID, {"bind_claim": "oid", "auto_create_users": True},
                           {"sub": "alice", "email": "alice@x.io"})


async def test_unknown_identity_without_auto_create_is_rejected(session):
    with pytest.raises(OIDCLoginRejected, match="auto-create is disabled"):
        await resolve_user(session, PID, {"bind_claim": "sub"}, {"sub": "alice", "email": "alice@x.io"})


async def test_auto_create_requires_email(session):
    with pytest.raises(OIDCLoginRejected, match="sent no email"):
        await resolve_user(session, PID, BY_SUB, {"sub": "opaque-id"})


async def test_known_sub_without_email_still_signs_in(session):
    """Once bound, a login whose token carries no email still finds the account."""
    alice, _ = await _login(session, BY_SUB, sub="alice", email="alice@x.io")

    again, _ = await _login(session, BY_SUB, sub="alice")

    assert again.id == alice.id
    assert again.email == "alice@x.io"


async def test_custom_claim_binding(session):
    provider = {"id": PID, "bind_claim": "preferred_username", "auto_create_users": True}
    first, _ = await _login(session, provider, sub="s1", preferred_username="alice", email="a@old.io")
    second, conn = await _login(session, provider, sub="s1", preferred_username="alice", email="a@new.io")

    assert first.id == second.id
    assert (conn.bound_claim, conn.bound_value) == ("preferred_username", "alice")


# ========== _collect_claims (callback claim gathering) ==========


class _FakeClient:
    def __init__(self, userinfo=None, error=None):
        self._userinfo, self._error, self.calls = userinfo or {}, error, 0

    async def userinfo(self, token):
        self.calls += 1
        if self._error:
            raise self._error
        return self._userinfo


def _id_token(**claims) -> str:
    import jwt as pyjwt
    return pyjwt.encode(claims, "test-secret-key-at-least-32-bytes-long", algorithm="HS256")


async def test_collect_claims_merges_id_token_and_userinfo_without_endpoint_call():
    from wiregui.pages.auth_oidc import _collect_claims

    client = _FakeClient()
    token = {"id_token": _id_token(sub="alice", preferred_username="al"), "userinfo": {"email": "a@x.io"}}

    claims = await _collect_claims(client, token, PID, needed=("email", "sub"))

    assert claims["sub"] == "alice" and claims["email"] == "a@x.io" and claims["preferred_username"] == "al"
    assert client.calls == 0


async def test_collect_claims_fetches_userinfo_for_missing_claim():
    from wiregui.pages.auth_oidc import _collect_claims

    client = _FakeClient(userinfo={"email": "a@x.io", "oid": "o-1"})
    claims = await _collect_claims(client, {"id_token": _id_token(sub="alice")}, PID, needed=("email", "oid"))

    assert client.calls == 1
    assert (claims["sub"], claims["email"], claims["oid"]) == ("alice", "a@x.io", "o-1")


async def test_collect_claims_survives_bad_id_token_and_userinfo_failure():
    from wiregui.pages.auth_oidc import _collect_claims

    client = _FakeClient(error=RuntimeError("userinfo down"))
    claims = await _collect_claims(client, {"id_token": "not-a-jwt"}, PID, needed=("email",))

    assert claims == {}
    assert client.calls == 1
