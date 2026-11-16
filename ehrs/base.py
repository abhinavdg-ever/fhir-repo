"""What every EHR module provides. One subclass per EHR (cerner.py, modmed.py)."""
from __future__ import annotations

import os

from worker.fhir_client import FhirClient


def env(name: str, default: str = "") -> str:
    """An .env value with any trailing ` # comment` removed."""
    return (os.getenv(name) or default).split(" #")[0].strip()


class EhrNotConnected(Exception):
    """The EHR's settings are missing from .env."""


class Ehr:
    id: str = ""
    label: str = ""
    # EHR-specific guidance appended to the agent's system prompt: what this EHR's
    # record holds and how its notes are coded, so the plan fits what can be found.
    prompt: str = ""

    @property
    def base(self) -> str | None:
        """The FHIR base URL, or None when not configured."""
        raise NotImplementedError

    def missing_settings(self) -> list[str]:
        """The .env names still needed before this EHR can be used."""
        return []

    @property
    def ready(self) -> bool:
        return not self.missing_settings()

    def make_client(self) -> FhirClient:
        raise NotImplementedError

    def client(self) -> FhirClient:
        if not self.ready:
            raise EhrNotConnected(f"{self.label} isn't connected: set {', '.join(self.missing_settings())} "
                                  "in .env and restart")
        return self.make_client()

    def info(self) -> dict:
        return {"id": self.id, "label": self.label, "base": self.base, "ready": self.ready,
                "missing": self.missing_settings()}
