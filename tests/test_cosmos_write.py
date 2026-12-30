import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "cosmos-write" / "write_requests.py"
spec = importlib.util.spec_from_file_location("write_requests", SCRIPT)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def test_parse_accepts_commas_lines_and_arrays():
    assert [d["requestId"] for d in w.parse('{"requestId": "A"},{"requestId": "B"}')] == ["A", "B"]
    assert len(w.parse('{"requestId": "A"}\n{"requestId": "B"}\n')) == 2
    assert len(w.parse('[{"requestId": "A"}, {"requestId": "B"}], {"requestId": "C"}')) == 3
    with pytest.raises(ValueError, match="line 2"):
        w.parse('{"requestId": "A"},\n{"requestId": B}')


def test_prepare_sets_id_from_request_id_and_refuses_bad_input():
    docs, problems = w.prepare([{"requestId": "R/1"}, {"requestId": 42, "id": "keep"}])
    assert problems == []
    assert (docs[0]["id"], docs[0]["requestId"]) == ("R-1", "R/1")
    assert (docs[1]["id"], docs[1]["requestId"]) == ("keep", "42")
    _, problems = w.prepare([{"status": "x"}, {"requestId": "A"}, {"requestId": "A"}])
    assert problems[0] == "document 1: no requestId" and "same id and requestId" in problems[1]


class FakeContainer:
    def __init__(self, fail=None):
        self.items, self.fail, self.calls = {}, fail or {}, 0

    def upsert_item(self, doc):
        self.calls += 1
        if self.fail.get(doc["id"]):
            status = self.fail[doc["id"]].pop(0)
            err = Exception("refused")
            err.status_code = status
            raise err
        self.items[(doc["id"], doc["requestId"])] = dict(doc)


def test_write_upserts_retries_throttling_and_reports_failures():
    c = FakeContainer(fail={"B": [429], "C": [403]})
    docs, _ = w.prepare(w.parse('{"requestId": "A", "v": 1},{"requestId": "B"},{"requestId": "C"}'))
    written, failed = w.write(c, docs, sleep=lambda s: None)
    assert written == ["A", "B"] and failed[0][0] == "C" and "403" in failed[0][1]
    docs, _ = w.prepare(w.parse('{"requestId": "A", "v": 2}'))
    w.write(c, docs, sleep=lambda s: None)
    assert c.items[("A", "A")]["v"] == 2 and len(c.items) == 2   # same id: replaced, not added


def test_dry_run_writes_nothing_and_bad_input_stops_everything():
    run = lambda *args: subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                                       env={"PATH": "", "COSMOS_ENDPOINT": ""})
    r = run("--dry-run", '{"requestId": "R-1"},{"requestId": "R-2"}')
    assert r.returncode == 0 and "id R-1  requestId R-1" in r.stdout
    r = run('{"requestId": "R-1"},{"status": "no key"}')
    assert r.returncode != 0 and "Nothing written" in r.stderr and "no requestId" in r.stderr
