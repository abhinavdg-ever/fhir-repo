"""The EHRs the app can pull from, one module each.

Each module holds everything specific to its EHR: settings from .env, the FHIR
client subclass (auth, search quirks, which hosts document links may use) and the
guidance added to the agent's prompt. Add an EHR by writing a module like
cerner.py and listing it in EHRS.
"""
from __future__ import annotations

from ehrs.base import Ehr, EhrNotConnected
from ehrs.cerner import Cerner
from ehrs.modmed import ModMed

EHRS: dict[str, Ehr] = {e.id: e for e in (Cerner(), ModMed())}


def get_ehr(ehr_id: str) -> Ehr:
    try:
        return EHRS[ehr_id]
    except KeyError:
        raise KeyError(f"Unknown EHR '{ehr_id}' (use one of: {', '.join(EHRS)})") from None


__all__ = ["EHRS", "Ehr", "EhrNotConnected", "get_ehr"]
