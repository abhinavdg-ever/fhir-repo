"""ModMed EMA (Modernizing Medicine), ambulatory specialty practices.

Settings: MODMED_FHIR_BASE, MODMED_TOKEN_URL, MODMED_USERNAME, MODMED_PASSWORD,
optional MODMED_API_KEY, MODMED_TOKEN_BODY (auto | form | json) and
MODMED_DOC_DATE_PARAM (period | date). See docs/DETAILS.md#modmed-ema.
"""
from __future__ import annotations

import asyncio
import os
import time

import httpx

from ehrs.base import Ehr, env
from worker.fhir_client import CALL_LOG, FhirClient, FhirError, _env_float

PROMPT = """EHR: ModMed EMA, an ambulatory specialty-practice EHR (dermatology, ophthalmology, orthopedics, gastroenterology and similar).
- The record is the practice's outpatient care: office visit / progress notes, consult and referral letters, procedure notes, medication lists, and labs the practice ordered. It holds no inpatient or ED care of its own, so hospital admission, discharge and ED documents are rarely in it. Still request every group the named measure requires (a missing one is reported as a gap), but add Encounter inpatient_stays or emergency_visits only when the note asks for them.
- Many note types are practice-defined and not LOINC-coded, so use fallback_strategy "title_match" unless the note calls for "broad" or "progress_notes_if_missing".
- Vitals such as blood pressure are recorded at office visits as Observation."""


class ModMedAuth:
    """ModMed EMA token: POST {token_url} with grant_type=password, username, password.

    x-api-key goes on the token call and every FHIR call when an API key is set.
    body_format: "form" (x-www-form-urlencoded), "json", or "auto" (form, then JSON).
    The token is cached until a minute before it expires, then refreshed with the
    refresh_token (or a new password grant). One instance is shared by every request.
    """

    def __init__(self, token_url: str, username: str, password: str,
                 api_key: str | None = None, body_format: str = "auto"):
        self.token_url, self.username, self.password = token_url, username, password
        self.api_key, self.body_format = api_key, body_format
        self._token: str | None = None
        self._refresh: str | None = None
        self._expires = 0.0
        self._lock: asyncio.Lock | None = None
        self._loop = None

    def invalidate(self) -> None:
        self._token, self._expires = None, 0.0

    def _key(self) -> dict:
        return {"x-api-key": self.api_key} if self.api_key else {}

    async def headers(self) -> dict:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:  # one lock per event loop
            self._lock, self._loop = asyncio.Lock(), loop
        async with self._lock:
            if not self._token or time.time() > self._expires - 60:
                await self._fetch()
        return {"Authorization": f"Bearer {self._token}", **self._key()}

    async def _post(self, http: httpx.AsyncClient, data: dict) -> httpx.Response:
        formats = ["form", "json"] if self.body_format == "auto" else [self.body_format]
        r = None
        for fmt in formats:
            started = time.monotonic()
            if fmt == "json":
                r = await http.post(self.token_url, json=data, headers=self._key())
            else:
                r = await http.post(self.token_url, data=data, headers=self._key())
            # Logged without the body: it carries the password.
            CALL_LOG.add(method="POST", url=self.token_url, accept="application/json", status=r.status_code,
                         attempt=1, ms=round((time.monotonic() - started) * 1000),
                         error=None if r.status_code < 400 else r.reason_phrase,
                         note=f"token ({data['grant_type']}, {fmt})", ehr="modmed")
            if r.status_code < 400:
                return r
        return r

    async def _fetch(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=_env_float("FHIR_TIMEOUT", 60)) as http:
                r = None
                if self._refresh:
                    r = await self._post(http, {"grant_type": "refresh_token", "refresh_token": self._refresh})
                if r is None or r.status_code >= 400:
                    r = await self._post(http, {"grant_type": "password",
                                                "username": self.username, "password": self.password})
        except httpx.HTTPError as e:
            raise FhirError(0, self.token_url, f"ModMed token request failed: {type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            raise FhirError(r.status_code, self.token_url, "ModMed token request failed: " + r.text[:300])
        try:
            body = r.json()
        except ValueError:
            body = {}
        self._token = body.get("access_token")
        if not self._token:
            raise FhirError(502, self.token_url, "ModMed token response had no access_token")
        self._refresh = body.get("refresh_token") or self._refresh
        try:
            self._expires = time.time() + float(body.get("expires_in") or 3600)
        except (TypeError, ValueError):
            self._expires = time.time() + 3600


class ModMedClient(FhirClient):
    """Every request carries the ModMed token (+ x-api-key). Document links may only
    point at the ModMed FHIR host, so the token never goes anywhere else."""

    ehr = "modmed"

    def __init__(self, base: str, auth: ModMedAuth, doc_date_param: str = "period", timeout: float | None = None):
        super().__init__(base, timeout=timeout)
        self.auth = auth
        self.doc_date_param = doc_date_param

    async def auth_headers(self) -> dict:
        return await self.auth.headers()

    async def reauthenticate(self) -> bool:
        self.auth.invalidate()
        return True


class ModMed(Ehr):
    id = "modmed"
    label = "ModMed"
    prompt = PROMPT
    REQUIRED = ("MODMED_FHIR_BASE", "MODMED_TOKEN_URL", "MODMED_USERNAME", "MODMED_PASSWORD")

    def __init__(self):
        self._auth: ModMedAuth | None = None  # built on first use, then shared so the token is cached

    @property
    def base(self) -> str | None:
        return env("MODMED_FHIR_BASE") or None

    def missing_settings(self) -> list[str]:
        return [name for name in self.REQUIRED if not env(name)]

    def make_client(self) -> ModMedClient:
        if self._auth is None:
            self._auth = ModMedAuth(
                token_url=env("MODMED_TOKEN_URL"),
                username=env("MODMED_USERNAME"),
                password=os.getenv("MODMED_PASSWORD", ""),  # as typed: a password may contain " #"
                api_key=env("MODMED_API_KEY") or None,
                body_format=env("MODMED_TOKEN_BODY", "auto") or "auto",
            )
        return ModMedClient(self.base, self._auth, env("MODMED_DOC_DATE_PARAM", "period") or "period")
