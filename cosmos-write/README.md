# write_requests.py

Upserts JSON documents into the Cosmos DB container `DocumentRequests` (database `RemoteDownload`), ad hoc.
`requestId` is the partition key (`/requestId`) and, when a document has no `id`, its id as well, so running the
same input again replaces the documents instead of adding copies.

## Run

    pip install -r requirements.txt
    cp .env.example .env          # set COSMOS_ENDPOINT; az login, or COSMOS_KEY

    python write_requests.py '{"requestId": "R-1", "status": "ready"},{"requestId": "R-2", "status": "failed"}'
    python write_requests.py --file requests.json      # objects separated by commas or new lines, or an array
    python write_requests.py --dry-run --file requests.json

On Windows `cmd`, put the JSON in a file and use `--file`: cmd's quoting mangles inline JSON.

Every document is checked first (each needs a `requestId`; no two with the same id and requestId); if any
fails, nothing is written. Sign-in needs **Cosmos DB Built-in Data Contributor** on the account or container
(or use the account key). The container must exist already; the script never creates it.
