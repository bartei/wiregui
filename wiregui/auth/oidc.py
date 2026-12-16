"""OIDC authentication via authlib — provider registry and authorization code flow."""

import hashlib
import json

from authlib.integrations.starlette_client import OAuth
from loguru import logger

from wiregui.db import async_session
from wiregui.models.configuration import Configuration

# Global OAuth instance — providers are registered dynamically
oauth = OAuth()

# provider_id -> fingerprint of the config it was last registered with, so a provider edited
# in the admin UI is rebuilt instead of keeping the credentials it was booted with.
_registered: dict[str, str] = {}

# The config keys that determine the client authlib builds; a change to any of them means the
# registered client is stale.
_CLIENT_KEYS = ("client_id", "client_secret", "discovery_document_uri", "scope")


def _fingerprint(provider: dict) -> str:
    payload = json.dumps({k: provider.get(k) for k in _CLIENT_KEYS}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


async def load_providers() -> list[dict]:
    """Load OIDC provider configs from the Configuration singleton."""
    from sqlmodel import select

    async with async_session() as session:
        result = await session.execute(select(Configuration).limit(1))
        config = result.scalar_one_or_none()
        if not config:
            return []
        return config.openid_connect_providers or []


def register_provider(provider: dict) -> None:
    """Register — or re-register — a single provider with authlib.

    A no-op when the provider is already registered with the same settings.
    """
    provider_id = provider.get("id")
    if not provider_id:
        return

    fingerprint = _fingerprint(provider)
    if _registered.get(provider_id) == fingerprint:
        return

    # oauth.register() only replaces the stored *config*: create_client() hands back the
    # instance it built the first time, so without evicting that cache a re-register would
    # silently keep serving the previous client_id/secret.
    oauth._clients.pop(provider_id, None)
    oauth.register(
        name=provider_id,
        client_id=provider.get("client_id"),
        client_secret=provider.get("client_secret"),
        server_metadata_url=provider.get("discovery_document_uri"),
        client_kwargs={"scope": provider.get("scope", "openid email profile")},
    )
    _registered[provider_id] = fingerprint
    logger.info("OIDC provider registered: {}", provider_id)


def unregister_provider(provider_id: str) -> None:
    """Drop a provider from the authlib registry, e.g. once it has been deleted."""
    oauth._registry.pop(provider_id, None)
    oauth._clients.pop(provider_id, None)
    if _registered.pop(provider_id, None) is not None:
        logger.info("OIDC provider unregistered: {}", provider_id)


async def register_providers() -> None:
    """Register all configured OIDC providers with authlib. Call on startup."""
    providers = await load_providers()
    for p in providers:
        try:
            register_provider(p)
        except Exception as e:
            logger.error("Failed to register OIDC provider {}: {}", p.get("id"), e)


async def get_client(provider_id: str):
    """Get an authlib OAuth client for a provider, registering it on demand.

    The provider is resolved from the database on every call rather than trusting the
    registry built at startup. Providers are created and edited in the admin UI while the
    process is running, and a startup-only registry leaves every one of those changes dead
    until the next restart — the login page offers the button (it reads the database) while
    the auth route 307s straight back to /login.
    """
    provider = await get_provider_config(provider_id)
    if provider is None:
        raise ValueError(f"OIDC provider '{provider_id}' is not configured")

    register_provider(provider)

    client = oauth.create_client(provider_id)
    if client is None:
        raise ValueError(f"OIDC provider '{provider_id}' is not registered")
    return client


async def get_provider_config(provider_id: str) -> dict | None:
    """Get the config dict for a specific provider."""
    providers = await load_providers()
    for p in providers:
        if p.get("id") == provider_id:
            return p
    return None


DEFAULT_BIND_CLAIM = "email"


def bind_claim(provider: dict | None) -> str:
    """The claim a provider matches users by: `bind_claim` from its config, default email."""
    return ((provider or {}).get("bind_claim") or DEFAULT_BIND_CLAIM).strip()


def email_from_claims(claims: dict) -> str | None:
    """The user's email, falling back to `sub` when the IdP puts an email address there."""
    email = claims.get("email")
    if not email:
        sub = claims.get("sub") or ""
        if "@" in sub:
            email = sub
    return email or None


class OIDCLoginRejected(Exception):
    """The callback cannot sign this identity in; the message is logged, not shown."""


async def resolve_user(session, provider_id: str, provider: dict | None, claims: dict):
    """Find (or auto-create) the WireGUI user for an OIDC login and record its binding.

    With the default `bind_claim: email` users are matched by email, as before. With any
    other claim (typically `sub`, which IdPs keep stable when a user changes their email)
    the user is matched by that claim's value on their OIDC connection, so an email change
    at the IdP signs into the same account and updates its email. The first login after
    switching a provider to a new claim links the existing account by email.

    Returns the user and its OIDC connection for this provider (new ones are added to the
    session, not committed). Raises OIDCLoginRejected when the login must be refused.
    """
    from sqlmodel import select

    from wiregui.models.oidc_connection import OIDCConnection
    from wiregui.models.user import User

    claim = bind_claim(provider)
    email = email_from_claims(claims)
    value = email if claim == "email" else claims.get(claim)
    if value is None or value == "":
        raise OIDCLoginRejected(f"provider {provider_id} did not return the '{claim}' claim it binds users by")
    value = str(value)

    async def connection_of(user: User) -> OIDCConnection | None:
        return (await session.execute(
            select(OIDCConnection).where(
                OIDCConnection.user_id == user.id, OIDCConnection.provider == provider_id
            )
        )).scalar_one_or_none()

    user = conn = None
    if claim != "email":
        conn = (await session.execute(
            select(OIDCConnection).where(
                OIDCConnection.provider == provider_id,
                OIDCConnection.bound_claim == claim,
                OIDCConnection.bound_value == value,
            )
        )).scalar_one_or_none()
        if conn:
            user = await session.get(User, conn.user_id)

    if user is None and email:
        user = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
        if user is not None:
            conn = await connection_of(user)
            if claim != "email" and conn and conn.bound_claim == claim and conn.bound_value != value:
                # This account is bound to a different identity at the same IdP: matching
                # it by email would let whoever now holds that email take it over.
                raise OIDCLoginRejected(
                    f"{email} is bound to another {claim} at {provider_id}; refusing to link {claim}={value}"
                )

    if user is None:
        if not (provider or {}).get("auto_create_users", False):
            raise OIDCLoginRejected(f"no user for {claim}={value} and auto-create is disabled for {provider_id}")
        if not email:
            raise OIDCLoginRejected(f"cannot auto-create a user for {claim}={value}: {provider_id} sent no email")
        user = User(email=email, role="unprivileged")
        session.add(user)
        await session.flush()
        logger.info("OIDC: auto-created user {} via {}", email, provider_id)

    if claim != "email" and email and user.email != email:
        taken = (await session.execute(
            select(User.id).where(User.email == email, User.id != user.id)
        )).first()
        if taken:
            logger.warning(
                "OIDC: {} changed email to {} at {}, but another user has that email; keeping {}",
                claim + "=" + value, email, provider_id, user.email,
            )
        else:
            logger.info("OIDC: updating email {} -> {} ({}={} at {})", user.email, email, claim, value, provider_id)
            user.email = email
            session.add(user)

    if conn is None:
        conn = OIDCConnection(provider=provider_id, user_id=user.id)
    conn.bound_claim = claim
    conn.bound_value = value
    session.add(conn)
    return user, conn
