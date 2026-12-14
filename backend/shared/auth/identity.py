"""Who is calling.

entra:    the UC front end signs the user in (App Service auth, Entra ID / PTT SSO) and
          forwards the user's access token for this BFF as `Authorization: Bearer`.
          The token is checked against the tenant's signing keys, audience and issuer.
easyauth: App Service built-in authentication on this app puts the signed-in user in
          X-MS-CLIENT-PRINCIPAL* headers. App Service strips these headers from client
          requests, so they can be trusted only when this app runs behind App Service auth.
jwt:      legacy front end sends an HS256 token in the Access_Token header.
none:     local development only.

identity_from_headers may fetch signing keys over the network in entra mode, so call it
from a worker thread in async code.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from functools import lru_cache

import jwt

from backend.shared.settings import Settings


class AuthError(Exception):
    pass


@dataclass
class Identity:
    user_id: str
    email: str
    display_name: str


def _claims(principal_b64: str | None) -> dict[str, str]:
    if not principal_b64:
        return {}
    try:
        data = json.loads(base64.b64decode(principal_b64))
    except (ValueError, json.JSONDecodeError):
        return {}
    claims: dict[str, str] = {}
    for c in data.get("claims", []):
        claims.setdefault(c.get("typ", ""), c.get("val", ""))
    return claims


@lru_cache
def _jwks_client(tenant_id: str) -> jwt.PyJWKClient:
    # The v2.0 key set also signs v1.0 tokens of the same tenant.
    return jwt.PyJWKClient(
        f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys",
        cache_keys=True,
        lifespan=3600,
    )


def _entra_identity(headers, settings: Settings, jwks_client=None) -> Identity:
    if not settings.entra_tenant_id or not settings.entra_audiences:
        raise AuthError("ENTRA_TENANT_ID and ENTRA_AUDIENCES are required for AUTH_MODE=entra")
    scheme, _, token = (headers.get("Authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AuthError("Bearer token is missing")
    tenant = settings.entra_tenant_id
    client = jwks_client or _jwks_client(tenant)
    try:
        key = client.get_signing_key_from_jwt(token).key
        payload = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=settings.entra_audiences,
            issuer=[f"https://login.microsoftonline.com/{tenant}/v2.0", f"https://sts.windows.net/{tenant}/"],
            options={"require": ["exp", "iss", "aud"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("Token has expired") from exc
    except (jwt.InvalidTokenError, jwt.PyJWKClientError) as exc:
        raise AuthError("Invalid token") from exc
    user_id = payload.get("oid") or payload.get("sub")
    if not user_id:
        raise AuthError("Token has no user id")
    email = payload.get("preferred_username") or payload.get("upn") or payload.get("email") or ""
    return Identity(user_id, email, payload.get("name") or email)


def identity_from_headers(headers, settings: Settings, jwks_client=None) -> Identity:
    if settings.auth_mode == "none":
        if settings.is_production:
            raise AuthError("AUTH_MODE=none is not allowed in production")
        return Identity(settings.dev_user_id, settings.dev_user_email, settings.dev_user_name)

    if settings.auth_mode == "entra":
        return _entra_identity(headers, settings, jwks_client)

    if settings.auth_mode == "easyauth":
        user_id = headers.get("X-MS-CLIENT-PRINCIPAL-ID")
        if not user_id:
            raise AuthError("Not signed in")
        claims = _claims(headers.get("X-MS-CLIENT-PRINCIPAL"))
        email = (
            claims.get("preferred_username")
            or claims.get("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress")
            or headers.get("X-MS-CLIENT-PRINCIPAL-NAME", "")
        )
        name = claims.get("name") or email
        return Identity(user_id, email, name)

    token = headers.get("Access_Token")
    if not token:
        raise AuthError("Token is missing")
    if not settings.jwt_secret:
        raise AuthError("JWT_SECRET is not configured")
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("Token has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthError("Invalid token") from exc
    try:
        return Identity(payload["userId"], payload.get("user_email", ""), payload.get("user_displayname", ""))
    except KeyError as exc:
        raise AuthError("Token has no userId") from exc
