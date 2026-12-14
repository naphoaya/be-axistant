"""Department code of a user from PTT PIS, cached in memory."""

from __future__ import annotations

import base64
import json
import logging
import time

import httpx

from backend.shared.settings import Settings

logger = logging.getLogger(__name__)


class PisClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._cache: dict[str, tuple[float, str | None]] = {}
        self._token: tuple[float, str] | None = None

    @property
    def enabled(self) -> bool:
        s = self.settings
        return bool(s.pis_endpoint and s.pis_employee_endpoint and s.pis_client_id and s.pis_client_secret)

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        if self._token and self._token[0] > time.monotonic():
            return self._token[1]
        s = self.settings
        response = await client.post(
            f"{s.pis_endpoint.rstrip('/')}/oauth2/token",
            auth=(s.pis_client_id, s.pis_client_secret),
            data={"grant_type": s.pis_grant_type},
        )
        response.raise_for_status()
        body = response.json()
        if "Data" in body:  # some PTT gateways wrap the token in base64 JSON
            body = json.loads(base64.b64decode(body["Data"]))
        token = body["access_token"]
        expires_in = int(body.get("expires_in", 600))
        self._token = (time.monotonic() + max(expires_in - 60, 30), token)
        return token

    async def department_code(self, email: str) -> str | None:
        s = self.settings
        # Local development, or a non-production environment before PIS is provisioned:
        # every user gets DEV_DEPARTMENT_CODE. Production without PIS gets no department,
        # so only user_override rows give access.
        if s.dev_department_code and not s.is_production and (s.auth_mode == "none" or not self.enabled):
            return s.dev_department_code
        if not email or not self.enabled:
            return None
        cached = self._cache.get(email.lower())
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            async with httpx.AsyncClient(timeout=self.settings.pis_timeout_seconds) as client:
                token = await self._get_token(client)
                response = await client.get(
                    self.settings.pis_employee_endpoint,
                    headers={"Authorization": f"Bearer {token}", "accept": "application/json"},
                    params={"Email": email},
                )
                response.raise_for_status()
                entries = response.json().get("entries", {}).get("entry", [])
                code = entries[0].get("DepartmentCode") if entries else None
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("PIS lookup failed: %s", exc)
            return None
        self._cache[email.lower()] = (time.monotonic() + self.settings.department_cache_seconds, code)
        return code
