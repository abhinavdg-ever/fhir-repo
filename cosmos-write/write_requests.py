"""
write_requests.py - upsert JSON documents into the Cosmos DB container DocumentRequests, ad hoc.

Each document needs "requestId": it is the partition key (/requestId) and, when the document has no "id",
its id too. Upsert: a document with the same id and requestId is replaced, otherwise added.

Give the documents as JSON objects: one or more, separated by commas, new lines or nothing, or as a JSON array.
    python write_requests.py '{"requestId": "R-1", "status": "ready"},{"requestId": "R-2", "status": "failed"}'
    python write_requests.py --file requests.json
    type requests.json | python write_requests.py -          (macOS/Linux: cat requests.json | ...)
    python write_requests.py --dry-run --file requests.json  (checks and lists the ids; writes nothing)
    python write_requests.py --whoami                        (the principal Cosmos sees: give its id to the admin)
    python write_requests.py --check                         (can you read the container?)

Sign-in, as temp-cosmos/cosmos.py in the imaging pipeline. COSMOS_AUTH:
    entra (default)    Entra ID as your `az login` user (run `az login` first); the machine's managed identity is
                       left out, so a VM whose identity can only read does not get in the way
    browser            Entra ID through a browser sign-in
    managed_identity   the VM's identity; COSMOS_CLIENT_ID names a user-assigned one
    key                the account key in COSMOS_KEY
Writing needs the data-plane role "Cosmos DB Built-in Data Contributor" for the principal --whoami prints.

Settings (.env in this folder, then the repo's .env; the environment wins):
    COSMOS_ENDPOINT        https://<account>.documents.azure.com:443/
    COSMOS_DATABASE        default RemoteDownload
    COSMOS_CONTAINER       default DocumentRequests
    COSMOS_AUTH, COSMOS_KEY, COSMOS_CLIENT_ID   see above
"""
import argparse
import base64
import json
import os
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
for _f in (Path(".env"), HERE / ".env", HERE.parent / ".env"):
    if _f.is_file():
        load_dotenv(_f, override=False)

# Corporate HTTPS inspection: check certificates against the Windows/macOS store when truststore is installed.
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

PARTITION_KEY = "requestId"
BAD_ID = re.compile(r"[/\\?#]")  # not allowed in a Cosmos id
RETRY_STATUS = {408, 429, 449, 503}
SCOPE = "https://cosmos.azure.com/.default"


def setting(name, default=""):
    return (os.getenv("COSMOS_" + name) or default).strip()


def parse(text):
    """Every JSON object in text: an array, or objects separated by commas, white space or nothing."""
    text = text.strip().lstrip("\ufeff")
    decoder = json.JSONDecoder()
    docs, pos = [], 0
    while pos < len(text):
        if text[pos] in ", \t\r\n":
            pos += 1
            continue
        try:
            value, pos = decoder.raw_decode(text, pos)
        except json.JSONDecodeError as e:
            line = text.count("\n", 0, e.pos) + 1
            raise ValueError(f"not valid JSON at line {line}, character {e.pos + 1}: {e.msg}") from None
        items = value if isinstance(value, list) else [value]
        for item in items:
            if not isinstance(item, dict):
                raise ValueError(f"expected JSON objects, got {type(item).__name__}")
            docs.append(item)
    return docs


def prepare(docs):
    """Check requestId and set id. Returns the documents and a list of problems (nothing is written if any)."""
    problems, seen = [], {}
    for n, doc in enumerate(docs, 1):
        rid = doc.get(PARTITION_KEY)
        if rid in (None, "") or not isinstance(rid, (str, int)):
            problems.append(f"document {n}: no requestId")
            continue
        doc[PARTITION_KEY] = rid = str(rid)
        doc.setdefault("id", BAD_ID.sub("-", rid))
        doc["id"] = str(doc["id"])
        if BAD_ID.search(doc["id"]):
            problems.append(f"document {n}: id {doc['id']!r} has / \\ ? or #")
        key = (doc["id"], rid)
        if key in seen:
            problems.append(f"document {n}: same id and requestId as document {seen[key]} (it would overwrite it)")
        seen[key] = n
    return docs, problems


def credential():
    auth = setting("AUTH", "entra").lower()
    if auth == "key":
        key = setting("KEY")
        if not key:
            sys.exit("COSMOS_AUTH=key needs COSMOS_KEY")
        print("sign-in: account key")
        return key
    if auth in ("managed_identity", "mi", "msi"):
        from azure.identity import ManagedIdentityCredential

        cid = setting("CLIENT_ID") or os.getenv("AZURE_CLIENT_ID", "").strip()
        print(f"sign-in: managed identity ({'user-assigned' if cid else 'system-assigned'})")
        return ManagedIdentityCredential(client_id=cid) if cid else ManagedIdentityCredential()
    if auth in ("browser", "interactive", "entra_interactive"):
        from azure.identity import InteractiveBrowserCredential

        print("sign-in: browser")
        return InteractiveBrowserCredential()
    from azure.identity import DefaultAzureCredential

    print("sign-in: Entra ID, your az login user (managed identity left out)")
    return DefaultAzureCredential(exclude_managed_identity_credential=True,
                                  exclude_interactive_browser_credential=True)


def connect():
    from azure.cosmos import CosmosClient

    endpoint = setting("ENDPOINT")
    if not endpoint:
        sys.exit("COSMOS_ENDPOINT is not set (in .env or the environment)")
    database, container = setting("DATABASE", "RemoteDownload"), setting("CONTAINER", "DocumentRequests")
    # throttled (429) requests: the SDK waits and retries up to 100 times / 300 s, as temp-cosmos does
    client = CosmosClient(endpoint, credential=credential(), connection_timeout=30,
                          retry_throttle_total=100, retry_throttle_backoff_max=300)
    return client.get_database_client(database).get_container_client(container), f"{database}/{container}"


def whoami():
    cred = credential()
    if isinstance(cred, str):
        print("account key: no principal")
        return
    part = cred.get_token(SCOPE).token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    print(f"principal id (oid): {claims.get('oid')}")
    print(f"name: {claims.get('upn') or claims.get('unique_name') or claims.get('app_displayname') or '-'}")
    print(f"tenant: {claims.get('tid')}")


def check():
    container, where = connect()
    props = container.read()
    paths = props.get("partitionKey", {}).get("paths", [])
    print(f"{where}: readable, partition key {', '.join(paths) or '?'}")
    if paths and paths != ["/" + PARTITION_KEY]:
        sys.exit(f"the container's partition key is {paths}, not /{PARTITION_KEY}: documents would not land as expected")


def upsert(container, doc, sleep=time.sleep, attempts=5):
    for attempt in range(attempts):
        try:
            container.upsert_item(doc)
            return
        except Exception as e:  # CosmosHttpResponseError, without importing the SDK
            if getattr(e, "status_code", None) not in RETRY_STATUS or attempt == attempts - 1:
                raise
            sleep(min(8.0, 0.5 * 2 ** attempt))


def write(container, docs, sleep=time.sleep):
    """Upsert each document; returns (ids written, [(id, error)])."""
    written, failed = [], []
    for doc in docs:
        try:
            upsert(container, doc, sleep)
            written.append(doc["id"])
        except Exception as e:
            status = getattr(e, "status_code", None)
            failed.append((doc["id"], f"{type(e).__name__}{f' {status}' if status else ''}: {str(e).splitlines()[0][:200]}"))
    return written, failed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("json", nargs="?", help="the JSON objects, or - to read them from stdin")
    ap.add_argument("--file", help="read the JSON objects from this file")
    ap.add_argument("--dry-run", action="store_true", help="check the documents and list their ids; write nothing")
    ap.add_argument("--whoami", action="store_true", help="print the principal Cosmos sees, then stop")
    ap.add_argument("--check", action="store_true", help="read the container and its partition key, then stop")
    a = ap.parse_args()

    if a.whoami:
        return whoami()
    if a.check:
        return check()

    if a.file:
        text = Path(a.file).read_text(encoding="utf-8-sig")
    elif a.json == "-" or (a.json is None and not sys.stdin.isatty()):
        text = sys.stdin.read()
    elif a.json:
        text = a.json
    else:
        ap.error("give the JSON objects, --file, or - for stdin")

    try:
        docs, problems = prepare(parse(text))
    except ValueError as e:
        sys.exit(f"Input: {e}")
    if not docs:
        sys.exit("Input: no JSON objects found")
    if problems:
        sys.exit("Nothing written:\n  " + "\n  ".join(problems))

    if a.dry_run:
        print(f"{len(docs)} document(s) ready (dry run, nothing written):")
        for d in docs:
            print(f"  id {d['id']}  requestId {d[PARTITION_KEY]}")
        return

    container, where = connect()
    written, failed = write(container, docs)
    print(f"{len(written)} of {len(docs)} document(s) written to {where}")
    for doc_id in written:
        print(f"  ok      {doc_id}")
    for doc_id, error in failed:
        print(f"  FAILED  {doc_id}: {error}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
