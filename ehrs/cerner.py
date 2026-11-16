"""Oracle Health (Cerner) Millennium.

Settings: FHIR_BASE (default: the public open sandbox, no login) and, for a
secured tenant, FHIR_BEARER_TOKEN.
"""
from __future__ import annotations

from urllib.parse import urlparse

from ehrs.base import Ehr, env
from worker.fhir_client import FhirClient

SANDBOX = "https://fhir-open.cerner.com/r4/ec2458f2-1e24-41c8-b71b-0e701af7583d"

PROMPT = """EHR: Oracle Health (Cerner) Millennium, a hospital and health-system EHR.
- The record covers inpatient, emergency and outpatient care, so admissions, discharge summaries and instructions, ED notes and inpatient stays can all be in it: request them whenever the note asks.
- Most notes carry a LOINC code on DocumentReference.type; some only have Cerner's own titles (e.g. "Inpatient Clinical Summary" is a discharge summary). Keep fallback_strategy "strict" unless the note accepts similar documents.
- Lab results are DiagnosticReport (LAB) plus Observation; vitals such as blood pressure are Observation."""


class CernerClient(FhirClient):
    ehr = "cerner"

    def __init__(self, base: str, token: str | None = None, timeout: float | None = None):
        super().__init__(base, timeout=timeout)
        if token:
            self.http.headers["Authorization"] = f"Bearer {token}"

    def binary_allowed(self, url: str) -> bool:
        """Cerner also serves Binary from its other *.cerner.com / *.oraclecloud.com hosts (https only)."""
        if super().binary_allowed(url):
            return True
        try:
            u = urlparse(url)
        except ValueError:
            return False
        host = (u.hostname or "").lower()
        return ("/Binary/" in u.path and u.scheme == "https"
                and (host.endswith(".cerner.com") or host.endswith(".oraclecloud.com")))


class Cerner(Ehr):
    id = "cerner"
    label = "Cerner"
    prompt = PROMPT

    @property
    def base(self) -> str:
        return env("FHIR_BASE", SANDBOX) or SANDBOX

    def make_client(self) -> CernerClient:
        return CernerClient(self.base, env("FHIR_BEARER_TOKEN") or None)
