"""
billing_explore.py - see what billing (RevenueCycle) and visit data a facility's
Oracle Health (Cerner) Millennium FHIR R4 API returns for one patient.

Reads the same .env as cerner_patient.py:
    CERNER_TENANT_ID, FHIR_BASE, TOKEN_URL, CLIENT_ID, CLIENT_SECRET
    SCOPES (optional, space separated; defaults below)

Usage
    python billing_explore.py --open --patient 12724066          # public sandbox, no login
    python billing_explore.py --patient 12724066                  # your facility
    python billing_explore.py --name "SMART, JOHN" --dob 1990-09-16
    python billing_explore.py --patient 12724066 --from 2025-01-01 --to 2026-12-31
    python billing_explore.py --check-scopes      # which scopes has the facility enabled?

What it does
    1. Gets a token (client credentials) and prints the scopes the facility granted.
    2. Finds the patient (by ID, or by name + DOB: must be exactly one match).
    3. Lists encounters, then for each encounter:
         - the financial account(s) the encounter points to   (Account/{id})
         - the guarantor balance                              (Account?-encounter=&type=guarantor-balance)
         - the charges                                        (ChargeItem?context=&-status=billable)
    4. Lists coverage (insurance)                             (Coverage?patient=)
    5. Saves every raw response under out/<patient_id>/ and prints a summary.

The out/ folder holds PHI. Keep it on your machine, out of git, and delete it when done.
"""
import argparse, base64, json, os, sys, time
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent


def _env_path():
    """--env from the command line (read before argparse: certificates must be set up before requests loads)."""
    for i, arg in enumerate(sys.argv):
        if arg == "--env" and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if arg.startswith("--env="):
            return arg.split("=", 1)[1]
    return ".env"


# Settings: --env (default .env in the current folder), then cerner-billing/.env, then the repo's .env.
# Values already set win, so the nearest file decides.
for _f in (_env_path(), HERE / ".env", HERE.parent / ".env"):
    if Path(_f).is_file():
        load_dotenv(_f, override=False)

# HTTPS through the operating system's certificate store (Windows / macOS keychain), so a corporate
# proxy's root certificate is trusted. Always on when truststore is installed; --certifi turns it off.
# Must happen before requests is imported: some requests versions build their SSL context on import.
CERTS = "Python's certifi bundle"
if "--certifi" not in sys.argv:
    try:
        import truststore
        truststore.inject_into_ssl()
        CERTS = "the operating system's certificate store"
    except ImportError:
        pass

import requests  # noqa: E402

OPEN_BASE = "https://fhir-open.cerner.com/r4/ec2458f2-1e24-41c8-b71b-0e701af7583d"
DEFAULT_SCOPES = ("system/Patient.read system/Encounter.read system/Account.read "
                  "system/ChargeItem.read system/Coverage.read")
FHIR_JSON = "application/fhir+json"


class Fhir:
    def __init__(self, base, token=None):
        self.base = base.rstrip("/")
        self.s = requests.Session()
        self.s.headers["Accept"] = FHIR_JSON
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"

    def get(self, path, params=None):
        """GET with 429 backoff. Returns (status, json_or_text)."""
        url = path if path.startswith("http") else f"{self.base}/{path.lstrip('/')}"
        for wait in (0, 2, 5, 10):
            if wait:
                time.sleep(wait)
            r = self.s.get(url, params=params, timeout=60)
            if r.status_code != 429:
                break
        try:
            body = r.json()
        except ValueError:
            body = r.text
        return r.status_code, body

    def search(self, resource, params):
        """Follow Bundle 'next' links. Returns (status, [resources], pages)."""
        status, body = self.get(resource, params)
        pages = [body]
        items = []
        while status == 200 and isinstance(body, dict):
            items += [e["resource"] for e in body.get("entry", []) if "resource" in e]
            nxt = next((l["url"] for l in body.get("link", []) if l.get("relation") == "next"), None)
            if not nxt:
                break
            status, body = self.get(nxt)
            pages.append(body)
        return status, items, pages


def _post_token(token_url, client_id, secret, scopes):
    basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    return requests.post(token_url,
                         headers={"Authorization": f"Basic {basic}",
                                  "Content-Type": "application/x-www-form-urlencoded",
                                  "Accept": "application/json"},
                         data={"grant_type": "client_credentials", "scope": scopes},
                         timeout=30)


def get_token(token_url, client_id, secret, scopes):
    """Ask for all scopes. If the facility refuses some (invalid_scope), test each
    scope on its own, report which are enabled, and continue with those."""
    r = _post_token(token_url, client_id, secret, scopes)
    if r.status_code == 200:
        tok = r.json()
        return tok["access_token"], tok.get("scope", scopes)
    if r.status_code == 400 and "invalid_scope" in r.text:
        print("Some scopes were refused. Checking each one:")
        allowed = []
        for sc in scopes.split():
            ok = _post_token(token_url, client_id, secret, sc).status_code == 200
            print(f"  {'enabled ' if ok else 'REFUSED '} {sc}")
            if ok:
                allowed.append(sc)
        if not allowed:
            sys.exit("No requested scope is enabled for this app at this facility.")
        r = _post_token(token_url, client_id, secret, " ".join(allowed))
        if r.status_code == 200:
            tok = r.json()
            return tok["access_token"], tok.get("scope", " ".join(allowed))
    hint = ""
    if "invalid_client" in r.text:
        hint = ("\n  invalid_client: wrong client ID/secret pair, the secret has expired, or the app "
                "is not enabled for this tenant (the facility must approve it).")
    sys.exit(f"Token request failed: HTTP {r.status_code} {r.text[:300]}{hint}")


def problem(status, body):
    """One-line reason for a failed call."""
    hint = {401: "token rejected", 403: "scope not granted to this app",
            404: "not found", 400: "search refused"}.get(status, "error")
    detail = ""
    if isinstance(body, dict) and body.get("resourceType") == "OperationOutcome":
        detail = "; ".join(i.get("diagnostics", "") or i.get("details", {}).get("text", "")
                           for i in body.get("issue", []))
    return f"HTTP {status} ({hint}) {detail[:200]}"


def save(folder, name, data):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps(data, indent=2))


def money(m):
    return f"{m.get('value', '?')} {m.get('currency', '')}".strip() if isinstance(m, dict) else "-"


def ext(res, suffix):
    for e in res.get("extension", []):
        if e.get("url", "").endswith(suffix):
            return e
    return None


def in_range(enc, d_from, d_to):
    start = (enc.get("period") or {}).get("start", "")[:10]
    if not start:
        return True
    return (not d_from or start >= d_from) and (not d_to or start <= d_to)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--patient", help="FHIR Patient ID")
    ap.add_argument("--name", help='"LAST, FIRST" (use with --dob)')
    ap.add_argument("--dob", help="YYYY-MM-DD")
    ap.add_argument("--from", dest="d_from", help="only encounters starting on/after YYYY-MM-DD")
    ap.add_argument("--to", dest="d_to", help="only encounters starting on/before YYYY-MM-DD")
    ap.add_argument("--max-encounters", type=int, default=25)
    ap.add_argument("--open", action="store_true", help="use the public Cerner sandbox, no login")
    ap.add_argument("--env", default=".env")
    ap.add_argument("--scopes", help="space-separated scopes to request (overrides SCOPES in .env)")
    ap.add_argument("--certifi", action="store_true",
                    help="check HTTPS against Python's certifi bundle instead of the Windows/macOS certificate store")
    ap.add_argument("--check-scopes", action="store_true",
                    help="only get a token and report which scopes the facility enabled, then stop")
    a = ap.parse_args()
    if not a.check_scopes and not a.patient and not (a.name and a.dob):
        ap.error("give --patient, or --name and --dob (or use --check-scopes)")

    print(f"HTTPS certificates checked against {CERTS}")

    # 1. connect
    if a.open:
        fhir, granted = Fhir(OPEN_BASE), "(open sandbox: no token)"
    else:
        need = ["FHIR_BASE", "TOKEN_URL"]
        cid = os.getenv("CLIENT_ID") or os.getenv("CERNER_CLIENT_ID")
        sec = os.getenv("CLIENT_SECRET") or os.getenv("CERNER_CLIENT_SECRET")
        missing = [k for k in need if not os.getenv(k)] + ([] if cid else ["CLIENT_ID"]) + ([] if sec else ["CLIENT_SECRET"])
        if missing:
            sys.exit(f"Missing in {a.env}: {', '.join(missing)}")
        scopes = a.scopes or os.getenv("SCOPES") or DEFAULT_SCOPES
        token, granted = get_token(os.getenv("TOKEN_URL"), cid, sec, scopes)
        fhir = Fhir(os.getenv("FHIR_BASE"), token)

    print(f"\nScopes granted: {granted or '(none listed)'}")
    for s in ("Account", "ChargeItem", "Coverage", "Encounter"):
        if not a.open and s not in granted:
            print(f"  ! {s} not in granted scopes: expect 403 for {s} calls")
    if a.check_scopes:
        return

    # 2. patient
    if a.patient:
        st, pat = fhir.get(f"Patient/{a.patient}")
        if st != 200:
            sys.exit(f"Patient {a.patient}: {problem(st, pat)}")
    else:
        family, _, given = [p.strip() for p in a.name.partition(",")]
        st, found, _ = fhir.search("Patient", {"family": family, "given": given, "birthdate": a.dob})
        if st != 200:
            sys.exit(f"Patient search: {problem(st, found)}")
        if len(found) != 1:
            sys.exit(f"Patient search returned {len(found)} matches; need exactly 1 (try --patient)")
        pat = found[0]
    pid = pat["id"]
    out = Path("out") / pid
    save(out, "patient", pat)
    print(f"Patient: {pid}")

    report = {"patient": pid, "encounters": [], "coverage": None}

    # 3. encounters
    # --from/--to go to the server too: a long-time patient can have thousands of encounters
    params = {"patient": pid, "_count": 50}
    dates = ([f"ge{a.d_from}T00:00:00Z"] if a.d_from else []) + ([f"le{a.d_to}T23:59:59Z"] if a.d_to else [])
    if dates:
        params["date"] = dates
    st, encs, pages = fhir.search("Encounter", params)
    save(out, "encounters", pages)
    if st != 200:
        sys.exit(f"Encounter search: {problem(st, pages[-1])}")
    encs = [e for e in encs if in_range(e, a.d_from, a.d_to)]
    encs.sort(key=lambda e: (e.get("period") or {}).get("start", ""), reverse=True)
    print(f"Encounters: {len(encs)} in range (showing up to {a.max_encounters})\n")

    for enc in encs[: a.max_encounters]:
        eid = enc["id"]
        row = {"encounter": eid,
               "start": (enc.get("period") or {}).get("start", "")[:10],
               "class": (enc.get("class") or {}).get("display") or (enc.get("class") or {}).get("code"),
               "status": enc.get("status"),
               "accounts": [], "guarantor_balance": None, "charges": None, "notes": []}

        # financial account(s) linked from the encounter
        for ref in enc.get("account", []):
            acc_id = ref.get("reference", "").split("/")[-1]
            if not acc_id:
                continue
            st, acc = fhir.get(f"Account/{acc_id}")
            save(out, f"account_{acc_id}", acc)
            if st == 200:
                row["accounts"].append({"id": acc_id,
                                        "type": (acc.get("type") or {}).get("text"),
                                        "status": acc.get("status")})
            else:
                row["notes"].append(f"Account/{acc_id}: {problem(st, acc)}")

        # guarantor (self-pay) balance for the encounter
        st, bal, pages = fhir.search("Account", {"-encounter": eid, "type": "guarantor-balance"})
        save(out, f"guarantor_balance_{eid}", pages)
        if st == 200:
            row["guarantor_balance"] = [money((ext(b, "account-balance") or {}).get("valueMoney")) for b in bal]
        else:
            row["notes"].append(f"guarantor-balance: {problem(st, pages[-1])}")

        # charges for the encounter
        # Cerner refuses a ChargeItem search without -status, and only accepts "billable"
        st, chg, pages = fhir.search("ChargeItem", {"context": eid, "-status": "billable"})
        save(out, f"charges_{eid}", pages)
        if st == 200:
            codes = []
            for c in chg:
                cc = (c.get("code") or {}).get("coding", [])
                codes.append(cc[0].get("code") if cc else (c.get("code") or {}).get("text"))
            row["charges"] = {"count": len(chg), "codes": [x for x in codes if x][:10]}
        else:
            row["notes"].append(f"ChargeItem: {problem(st, pages[-1])}")

        report["encounters"].append(row)
        print(f"- {row['start'] or '????-??-??'}  Encounter {eid}  {row['class'] or ''} {row['status'] or ''}")
        accs = ", ".join("%s (%s)" % (x["id"], x["type"]) for x in row["accounts"]) or "none linked"
        print(f"    accounts: {accs}")
        print(f"    guarantor balance: {row['guarantor_balance'] if row['guarantor_balance'] is not None else '-'}")
        ch = row["charges"]
        if ch:
            codes = ("codes " + ", ".join(ch["codes"])) if ch["codes"] else ""
            print(f"    charges: {ch['count']} {codes}")
        else:
            print("    charges: -")
        for n in row["notes"]:
            print(f"    ! {n}")

    # 4. coverage
    st, cov, pages = fhir.search("Coverage", {"patient": pid})
    save(out, "coverage", pages)
    if st == 200:
        report["coverage"] = [{"id": c["id"], "status": c.get("status"),
                               "payor": [p.get("display") for p in c.get("payor", [])]} for c in cov]
        print(f"\nCoverage: {len(cov)} " + "; ".join(f"{c['payor']} ({c['status']})" for c in report["coverage"]))
    else:
        print(f"\nCoverage: {problem(st, pages[-1])}")

    save(out, "summary", report)
    print(f"\nRaw responses and summary saved in {out}/  (contains PHI: keep local, delete when done)")


if __name__ == "__main__":
    try:
        main()
    except requests.exceptions.SSLError as e:
        if "CERTIFICATE_VERIFY_FAILED" not in str(e):
            raise
        sys.exit(f"\nCERTIFICATE_VERIFY_FAILED, checking against {CERTS}.\n"
                 + ("  Install truststore so the Windows certificate store is used: pip install -r requirements.txt\n"
                    if "certifi" in CERTS else
                    "  The network's root certificate is not in the Windows certificate store either.\n"
                    "  Ask IT to install it, or get it as a .pem file and set REQUESTS_CA_BUNDLE=<path to .pem>.\n"))
