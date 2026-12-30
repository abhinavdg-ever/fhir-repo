# write_requests.py

Upserts JSON documents into the Cosmos DB container `DocumentRequests` (database `RemoteDownload`), ad hoc.
`requestId` is the partition key (`/requestId`) and, when a document has no `id`, its id as well, so running the
same input again replaces the documents instead of adding copies.

## Run (Windows Command Prompt)

```
pip install -r requirements.txt
copy .env.example .env            set COSMOS_ENDPOINT
az login

python write_requests.py --whoami         the principal id Cosmos sees (give it to the admin for the role)
python write_requests.py --check          read the container and confirm its partition key is /requestId
python write_requests.py --dry-run --file requests.json
python write_requests.py --file requests.json
```

`requests.json`: JSON objects separated by commas or new lines, or a JSON array. Inline JSON works in bash/PowerShell
(`python write_requests.py '{"requestId": "R-1"},{"requestId": "R-2"}'`); in cmd use a file.

- Sign-in (`COSMOS_AUTH`), as `temp-cosmos/cosmos.py` in the imaging pipeline: `entra` (default) = your `az login`
  user, the machine's managed identity left out; `browser`; `managed_identity` on a VM (`COSMOS_CLIENT_ID` for a
  user-assigned one); `key` + `COSMOS_KEY`.
- Writing needs **Cosmos DB Built-in Data Contributor** for the principal `--whoami` prints.
- Every document is checked first (each needs a `requestId`; no two with the same id and requestId); if any fails,
  nothing is written. The container must exist; the script never creates it.
- Throttled requests (429) are retried for up to 5 minutes.
