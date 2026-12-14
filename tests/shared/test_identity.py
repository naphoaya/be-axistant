import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from backend.shared.auth.identity import AuthError, identity_from_headers
from backend.shared.settings import Settings

TENANT = "11111111-2222-3333-4444-555555555555"
AUDIENCE = "api://axistant-uc2-bff"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class StubJwks:
    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key=KEY.public_key())


def settings(**overrides):
    values = dict(auth_mode="entra", entra_tenant_id=TENANT, entra_audiences=[AUDIENCE])
    return Settings(_env_file=None, **{**values, **overrides})


def token(key=KEY, **claims):
    payload = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "aud": AUDIENCE,
        "exp": int(time.time()) + 600,
        "oid": "user-oid-1",
        "preferred_username": "somchai@example.com",
        "name": "Somchai",
        **claims,
    }
    return jwt.encode(payload, key, algorithm="RS256")


def bearer(value):
    return {"Authorization": f"Bearer {value}"}


def test_entra_token_gives_identity():
    identity = identity_from_headers(bearer(token()), settings(), jwks_client=StubJwks())
    assert (identity.user_id, identity.email, identity.display_name) == ("user-oid-1", "somchai@example.com", "Somchai")


def test_entra_accepts_v1_issuer():
    v1 = token(iss=f"https://sts.windows.net/{TENANT}/", upn="somchai@example.com", preferred_username=None)
    assert identity_from_headers(bearer(v1), settings(), jwks_client=StubJwks()).email == "somchai@example.com"


@pytest.mark.parametrize(
    "bad",
    [
        token(aud="api://other-app"),
        token(iss="https://login.microsoftonline.com/other-tenant/v2.0"),
        token(exp=int(time.time()) - 60),
        token(key=OTHER_KEY),
        token(oid=None, sub=None),
        "not-a-token",
    ],
    ids=["audience", "issuer", "expired", "signature", "no-user", "garbage"],
)
def test_entra_rejects_bad_tokens(bad):
    with pytest.raises(AuthError):
        identity_from_headers(bearer(bad), settings(), jwks_client=StubJwks())


def test_entra_requires_bearer_and_config():
    with pytest.raises(AuthError):
        identity_from_headers({}, settings(), jwks_client=StubJwks())
    with pytest.raises(AuthError):
        identity_from_headers(bearer(token()), settings(entra_audiences=[]), jwks_client=StubJwks())


def test_audiences_from_environment(monkeypatch):
    monkeypatch.setenv("ENTRA_AUDIENCES", "api://a,b")
    assert Settings(_env_file=None).entra_audiences == ["api://a", "b"]
