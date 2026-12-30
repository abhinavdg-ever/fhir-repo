"""
write_requests.py - upsert JSON documents into the Cosmos DB container DocumentRequests, ad hoc.

Each document needs "requestId": it is the partition key (/requestId) and, when the document has no "id",
its id too. Upsert: a document with the same id and requestId is replaced, otherwise added.

Give the documents as JSON objects: one or more, separated by commas, new lines or nothing, or as a JSON array.
    python write_requests.py '{"requestId": "R-1", "status": "ready"},{"requestId": "R-2", "status": "failed"}'
    python write_requests.py --file requests.json
    type requests.json | python write_requests.py -          (macOS/Linux: cat requests.json | ...)
    python write_requests.py --dry-run --file requests.json  (checks and lists the ids; writes nothing)

Settings (.env in this folder, then the repo's .env; the environment wins):
    COSMOS_ENDPOINT        https://<account>.documents.azure.com:443/
    COSMOS_DATABASE        default RemoteDownload
    COSMOS_CONTAINER       default DocumentRequests
    COSMOS_KEY             account key; empty = Azure AD (az login, or the managed identity below)
    COSMOS_IS_LOCAL        true (default): az login; false: the managed identity
    COSMOS_MANAGED_IDENTITY_CLIENT_ID
The INCLUSION_API_COSMOS_* names from model-router work too.
"""
import argparse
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


def setting(name, default=""):
    return (os.getenv("COSMOS_" + name) or os.getenv("INCLUSION_API_COSMOS_" + name) or default).strip()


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


def connect():
    endpoint = setting("ENDPOINT")
    if not endpoint:
        sys.exit("COSMOS_ENDPOINT is not set (in .env or the environment)")
    database, container = setting("DATABASE", "RemoteDownload"), setting("CONTAINER", "DocumentRequests")
    key = setting("KEY")
    is_local = setting("IS_LOCAL", "true").lower() not in ("false", "0", "no")
    mi = setting("MANAGED_IDENTITY_CLIENT_ID") or os.getenv("MANAGED_IDENTITY_CLIENT_ID", "").strip()
    if not key:
        try:
            from native_python.cosmos_connection import create_client, get_container
        except ImportError:
            pass
        else:
            client = create_client(endpoint, is_local=is_local, managed_identity_client_id=mi or None)
            return get_container(client, database, container), f"{database}/{container}"
    from azure.cosmos import CosmosClient

    if key:
        credential = key
    elif is_local:
        from azure.identity import DefaultAzureCredential
        credential = DefaultAzureCredential(exclude_managed_identity_credential=True)
    else:
        if not mi:
            sys.exit("COSMOS_IS_LOCAL=false needs COSMOS_MANAGED_IDENTITY_CLIENT_ID")
        from azure.identity import ManagedIdentityCredential
        credential = ManagedIdentityCredential(client_id=mi)
    client = CosmosClient(endpoint, credential=credential, connection_mode="Gateway", connection_timeout=30)
    return client.get_database_client(database).get_container_client(container), f"{database}/{container}"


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
    a = ap.parse_args()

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
