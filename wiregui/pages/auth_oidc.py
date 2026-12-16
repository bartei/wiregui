"""OIDC authentication routes — redirect to provider and handle callback."""

from loguru import logger
from nicegui import app, ui

from fastapi import Request
from fastapi.responses import RedirectResponse

from wiregui.auth.oidc import (
    OIDCLoginRejected,
    bind_claim,
    email_from_claims,
    get_client,
    get_provider_config,
    resolve_user,
)
from wiregui.config import get_settings
from wiregui.db import async_session
from wiregui.utils.time import utcnow


async def _collect_claims(client, token: dict, provider_id: str, needed: tuple[str, ...]) -> dict:
    """Merge the user's claims from the ID token, the parsed userinfo and, if a claim we
    need is still missing, the userinfo endpoint."""
    claims: dict = {}
    id_token = token.get("id_token")
    if id_token:
        try:
            import jwt as pyjwt
            # No signature check: authlib already verified the ID token during the exchange.
            claims.update(pyjwt.decode(id_token, options={"verify_signature": False}))
        except Exception as e:
            logger.debug("OIDC: failed to decode ID token: {}", e)
    claims.update(token.get("userinfo") or {})

    if any(not claims.get(c) for c in needed):
        try:
            claims = {**claims, **(await client.userinfo(token=token))}
        except Exception as e:
            logger.debug("OIDC userinfo endpoint failed for {}: {}", provider_id, e)

    if not email_from_claims(claims):
        logger.debug("OIDC provider {} returned no email. Token keys: {}, claims: {}",
                     provider_id, list(token.keys()), sorted(claims))
    return claims


@app.get("/auth/oidc/{provider_id}")
async def oidc_redirect(provider_id: str, request: Request):
    """Redirect user to the OIDC provider's authorization endpoint."""
    try:
        client = await get_client(provider_id)
    except ValueError as e:
        logger.warning("OIDC redirect rejected for {}: {}", provider_id, e)
        return RedirectResponse(url="/login")

    settings = get_settings()
    redirect_uri = f"{settings.external_url}/auth/oidc/{provider_id}/callback"
    return await client.authorize_redirect(request, redirect_uri)


@app.get("/auth/oidc/{provider_id}/callback")
async def oidc_callback(provider_id: str, request: Request):
    """Handle the OIDC provider callback — exchange code for tokens and create session."""
    try:
        client = await get_client(provider_id)
    except ValueError as e:
        logger.warning("OIDC callback rejected for {}: {}", provider_id, e)
        return RedirectResponse(url="/login")

    try:
        token = await client.authorize_access_token(request)
    except Exception as e:
        logger.error("OIDC token exchange failed for {}: {}", provider_id, e)
        return RedirectResponse(url="/login")

    provider_config = await get_provider_config(provider_id)
    claim = bind_claim(provider_config)
    claims = await _collect_claims(client, token, provider_id, needed=("email", claim))

    async with async_session() as session:
        try:
            user, conn = await resolve_user(session, provider_id, provider_config, claims)
        except OIDCLoginRejected as e:
            logger.warning("OIDC login rejected: {}", e)
            return RedirectResponse(url="/login")

        email = user.email
        if user.disabled_at is not None:
            logger.warning("OIDC: disabled user {} attempted login via {}", email, provider_id)
            return RedirectResponse(url="/login")

        # Update sign-in tracking
        user.last_signed_in_at = utcnow()
        user.last_signed_in_method = f"oidc:{provider_id}"
        session.add(user)

        # Store the refresh token on the connection resolve_user found or created
        conn.refresh_token = token.get("refresh_token")
        conn.refresh_response = dict(token)
        conn.refreshed_at = utcnow()
        session.add(conn)

        await session.commit()

        logger.info("OIDC login: {} via {}", email, provider_id)

        # Store auth data in Starlette session — will be picked up by /auth/complete
        request.session["oidc_user_id"] = str(user.id)
        request.session["oidc_email"] = user.email
        request.session["oidc_role"] = user.role

    return RedirectResponse(url="/auth/complete")


@ui.page("/auth/complete")
def auth_complete_page(request: Request):
    """Bridge page: transfer OIDC auth from Starlette session to NiceGUI storage."""
    user_id = request.session.pop("oidc_user_id", None)
    email = request.session.pop("oidc_email", None)
    role = request.session.pop("oidc_role", None)

    if not user_id or not email:
        logger.warning("Auth complete page called without OIDC session data")
        return ui.navigate.to("/login")

    app.storage.user.update(
        authenticated=True,
        user_id=user_id,
        email=email,
        role=role or "unprivileged",
    )
    logger.info("OIDC auth completed for {} — session transferred to NiceGUI", email)
    ui.navigate.to("/")
