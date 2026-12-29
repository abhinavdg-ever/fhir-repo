# billing_explore.py

Checks what billing data (RevenueCycle) a facility's Oracle Health FHIR R4 API returns for one patient:
encounters, financial accounts, guarantor balance, charges and coverage.

## Run

    pip install -r requirements.txt
    cp .env.example .env        # fill in your facility values (same as cerner_patient.py)

    python billing_explore.py --open --patient 12724066      # try the public sandbox first
    python billing_explore.py --patient <FHIR patient id>
    python billing_explore.py --name "LAST, FIRST" --dob YYYY-MM-DD --from 2025-01-01

## Copper Queen: first run

    python billing_explore.py --check-scopes
    python billing_explore.py --patient <Copper Queen patient id> --from 2025-01-01

`--check-scopes` only gets a token. If the facility refuses some scopes, it tests each one and
prints `enabled` or `REFUSED`, then carries on with the enabled ones, so you see exactly
what Copper Queen has switched on (e.g. Encounter yes, ChargeItem no).

## CERTIFICATE_VERIFY_FAILED

HTTPS is checked against the Windows certificate store whenever `truststore` is installed
(`pip install -r requirements.txt`), whatever `USE_SYSTEM_CERTS` says; `--certifi` turns it off. The first line
of output says which store is used. Settings come from `--env`
or `.env` in the current folder, then `cerner-billing/.env`, then the repo's `.env`. If it still fails, the
network's root certificate is not in the Windows store: ask IT for it as a `.pem` and set `REQUESTS_CA_BUNDLE`.

## Reading the output

- "Scopes granted" lists what the facility enabled for your app. If Account, ChargeItem or
  Coverage is missing, those calls return 403, which means "ask the facility to enable the scope",
  not a code problem.
- Per encounter: linked financial account(s), self-pay balance, and charge count with the first codes.
- Raw responses are saved in out/<patient id>/ for a closer look.

out/ contains PHI. Keep it local, never commit it, delete it when done.

## Notes from the first sandbox run

- ChargeItem searches need `-status=billable` (Cerner refuses the search without it and accepts no other value).
- Use `--from` / `--to`: they are sent to Cerner, otherwise every encounter page is read. The sandbox patient
  12724066 has 2,765 encounters (about 5 minutes). Undated registrations come back whatever the dates.
- Sandbox results for 12724066: Coverage 23 records; a guarantor balance on the ED visit; no linked accounts
  and no billable charges on the visits checked. A real tenant may differ.
