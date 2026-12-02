"""Offline tests of the in-cluster runner's decision logic (live-run 1 fixes)."""
import importlib
import inspect
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def t():
    import os
    os.environ["POC_USERS_FILE"] = str(ROOT / "lab/poc/keycloak/users.json")
    sys.path.insert(0, str(ROOT / "lab/poc/tests"))
    return importlib.import_module("poc_tests")


def test_inconclusive_and_see_evidence_statuses(t):
    r = t.Result("T2", "x")
    r.check("a", True)
    r.check("b", t.INCONCLUSIVE)
    assert r.status() == "INCONCLUSIVE"
    r.check("c", False)
    assert r.status() == "FAIL"
    r2 = t.Result("T14", "x")
    r2.see_evidence("manual probe text")
    assert r2.status() == "SEE-EVIDENCE" and r2.doc()["evidence"] == "manual probe text"


@pytest.mark.parametrize("before,after,window_cost,ok", [
    ([("b1", 0.102804)], [("b1", 0.103454)], 0.00065, True),      # live run 1: one request landed in the window
    ([("b1", 0.102804)], [("b1", 0.102804)], 0.0, True),
    ([("b1", 0.102804)], [("b1", 0.0)], 0.0, False),               # reset
    ([("b1", 0.102804)], [("b2", 0.102804)], 0.0, False),          # budget recreated
    ([("b1", 0.10)], [("b1", 0.20)], 0.01, False),                 # grew more than was spent
])
def test_budget_not_reset_criterion(t, before, after, window_cost, ok):
    assert t.budget_not_reset(before, after, window_cost)[0] is ok


def test_rate_limit_verdict(t):
    rb = [["rl1", 5, 100, "2026-12-01 10:00:00"]]
    assert t.rate_limit_verdict(rb, [["rl1", 5, 100, "2026-12-01 10:00:00"]]) is True
    assert t.rate_limit_verdict(rb, [["rl1", 0, 0, "2026-12-01 10:00:00"]]) is False
    assert t.rate_limit_verdict(rb, [["rl1", 0, 0, "2026-12-01 10:01:00"]]) == t.INCONCLUSIVE
    assert t.rate_limit_verdict(None, rb) == t.INCONCLUSIVE


def test_restart_detection_is_replica_aware(t):
    assert t.all_replaced(["a"], ["b"]) and not t.all_replaced(["a"], ["a"]) and not t.all_replaced(["a"], [])
    assert t.all_replaced(["a", "b"], ["c", "d"]) and not t.all_replaced(["a", "b"], ["a", "c"])
    assert t.one_replaced(["a"], ["b"]) and t.one_replaced(["a", "b"], ["a", "c"]) and not t.one_replaced(["a", "b"], ["c", "d"])


def test_t14_single_replica_is_see_evidence(t, monkeypatch):
    monkeypatch.setattr(t, "pods", lambda: ["10.0.0.1"])
    r = t.Result("T14", "Two replicas")
    t.t14(None, r)
    assert r.status() == "SEE-EVIDENCE" and "401" in r.doc()["evidence"] and "replica" in r.doc()["evidence"]


class FakeG:
    def __init__(self):
        self.deleted = []
        self.keys = [{"id": "k1", "is_active": True, "name": "poc:team-a:standard:u:old"}]

    def keys_by_owner(self, sub):
        return list(self.keys)

    def delete_key(self, kid):
        self.deleted.append(kid)
        self.keys = [k for k in self.keys if k["id"] != kid]


def test_state_key_clears_leftovers_on_key_limit(t, monkeypatch):
    calls = []

    def broker(method, path, tok, body=None):
        calls.append(body["label"])
        return (409, {"error": "key limit reached"}) if len(calls) == 1 else (201, {"id": "new", "value": "v"})
    monkeypatch.setattr(t, "broker", broker)
    monkeypatch.setattr(t, "user_token", lambda u, *a, **k: "tok")
    st = object.__new__(t.State)
    st.keys, st.g = {}, FakeG()
    assert st.key("carol", label="kc-down")["id"] == "new"
    assert st.g.deleted == ["k1"] and len(calls) == 2


def test_gapi_retries_once_on_timeout_and_names_the_step(t, capsys):
    class Resp:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Op:
        n = 0
        timeouts = []

        def open(self, req, timeout=None):
            Op.timeouts.append(timeout)
            Op.n += 1
            if Op.n == 1:
                raise TimeoutError("timed out")
            return Resp()
    assert t.gapi(Op(), "/api/search", step="ken-before-removal") == (200, {"ok": True})
    assert Op.timeouts == [90, 90]
    assert "ken-before-removal" in capsys.readouterr().out


def test_create_with_retry(t, monkeypatch):
    import gov
    monkeypatch.setattr(t.time, "sleep", lambda s: None)
    n = {"c": 0}

    class G:
        def create_key(self, body):
            n["c"] += 1
            if n["c"] < 3:
                raise gov.GovError(502, "upstream unavailable")
            return {"id": "ok", "value": "x"}
    assert t.create_with_retry(G(), {}, attempts=4) == "ok"

    class Bad:
        def create_key(self, body):
            raise gov.GovError(502, "upstream unavailable")
    assert t.create_with_retry(Bad(), {}, attempts=3) is None

    class Fatal:
        def create_key(self, body):
            raise gov.GovError(400, "bad")
    with pytest.raises(gov.GovError):
        t.create_with_retry(Fatal(), {}, attempts=3)


def test_pr_actions_wait_1800s(t):
    assert t.PR_ACTION_TIMEOUT == 1800
    for fn in (t.t8, t.t9, t.t15):
        assert "timeout=PR_ACTION_TIMEOUT" in inspect.getsource(fn), fn.__name__
