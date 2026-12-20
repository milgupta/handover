"""The optional AI stage: the gate, the cache, the audit trail and the review app's contract.

No test here touches the network. A stand-in for the `anthropic` package is installed for the whole
module; it fails the test if it is called when it should not be, and returns a canned answer when a
test wants to see what a live call would do.
"""

import json
import os
import re
import shutil
import sys
import threading
import types
import unittest
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path

from handover import ai, audit, pipeline, server, store

from helpers import base_run, fresh_db, scratch


class FakeSDK(types.ModuleType):
    """Just enough of the SDK's surface for ai._call: a client class and the error classes it catches."""

    def __init__(self) -> None:
        super().__init__("anthropic")
        for name in ("AuthenticationError", "PermissionDeniedError", "RateLimitError", "BadRequestError",
                     "APIStatusError", "APIConnectionError"):
            setattr(self, name, type(name, (Exception,), {}))
        self.calls: list[dict] = []
        self.mode = "forbidden"
        self.Anthropic = self._client

    def _client(self, *args, **kwargs):
        if args or kwargs:
            raise AssertionError("the client must be built with no arguments")
        if self.mode == "forbidden":
            raise AssertionError("the model was called, but this test expected the cache to answer")
        if self.mode == "no_credentials":
            raise TypeError("Could not resolve authentication method. Expected either api_key or auth_token to be set.")
        create = lambda **request: self._answer(request)  # noqa: E731
        return types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(create=create)))

    def _answer(self, request: dict):
        """Propose Office Supplies at 0.90 for every line, map every account to Other Income, reword every question."""
        self.calls.append(request)
        message = request["messages"][0]["content"]
        properties = request["output_config"]["format"]["schema"]["properties"]
        if "decisions" in properties:
            data = {"decisions": [{"line_id": i, "account_code": 6450, "confidence": 0.9, "reason": "Canned answer."}
                                  for i in re.findall(r"^(L\d+)$", message, re.M)]}
        elif "mappings" in properties:
            data = {"mappings": [{"account_id": i, "account_code": 4900, "confidence": 0.7, "reason": "Canned answer."}
                                 for i in re.findall(r"^(A\d+)$", message, re.M)]}
        else:
            blocks = re.split(r"^(Q\d+)$", message, flags=re.M)[1:]
            data = {"questions": [{"question_id": qid, "text": f"Reworded {qid}?",
                                   "option_labels": [f"Choice {n}" for n in re.findall(r"^    (\d+)\. ", body, re.M)]}
                                  for qid, body in zip(blocks[::2], blocks[1::2])]}
        return types.SimpleNamespace(
            stop_reason="end_turn", model="fake-model", content=[types.SimpleNamespace(type="text", text=json.dumps(data))],
            usage=types.SimpleNamespace(input_tokens=10, output_tokens=5))


SDK = FakeSDK()
_REAL = sys.modules.get("anthropic")
_ENV = {}


def setUpModule():
    """Swap in the stand-in SDK, and clear the offline switch so tests can exercise the 'live' path against it."""
    sys.modules["anthropic"] = SDK
    for name in ("HANDOVER_AI_OFFLINE", "HANDOVER_AI_CACHE"):
        _ENV[name] = os.environ.pop(name, None)


def tearDownModule():
    if _REAL is None:
        sys.modules.pop("anthropic", None)
    else:
        sys.modules["anthropic"] = _REAL
    for name, value in _ENV.items():
        if value is not None:
            os.environ[name] = value


@lru_cache(maxsize=1)
def cached_ai_run() -> Path:
    """The demo firm run with the AI stage, answered entirely from the committed cache, with no answer key around."""
    root = scratch()
    shutil.copytree(base_run() / "input", root / "input")
    SDK.mode = "forbidden"
    return pipeline.run(root / "input", root / "out", ai_stage=True)


def ai_db() -> tuple:
    folder = scratch()
    path = folder / "handover.db"
    shutil.copy(cached_ai_run(), path)
    return store.connect(path), path


class GateTests(unittest.TestCase):
    def test_agreement_with_confidence_is_applied(self):
        self.assertEqual(ai.gate(6450, 6450, 0.80, 0.80, "client"), "auto")
        self.assertEqual(ai.gate(6450, 6450, 0.95, 0.80, "review"), "auto")

    def test_disagreement_goes_to_the_accountant_however_sure_claude_is(self):
        self.assertEqual(ai.gate(6450, 6650, 0.99, 0.80, "client"), "review")

    def test_agreement_without_confidence_goes_to_the_accountant(self):
        self.assertEqual(ai.gate(6450, 6450, 0.79, 0.80, "client"), "review")

    def test_claude_alone_is_never_applied(self):
        self.assertEqual(ai.gate(None, 6450, 0.99, 0.80, "client"), "review")

    def test_an_unsure_or_empty_proposal_leaves_the_line_where_the_rules_put_it(self):
        self.assertEqual(ai.gate(None, 6450, 0.3, 0.80, "client"), "client")
        self.assertEqual(ai.gate(6450, None, 0.0, 0.80, "client"), "client")
        self.assertEqual(ai.gate(6450, None, 0.0, 0.80, "review"), "review")

    def test_gate_on_real_rows(self):
        """With a model that says 'Office Supplies, 0.90' for everything, only lines the rules also put there are applied."""
        conn, _ = fresh_db()
        rules = {r["id"]: r["std_code"] for r in conn.execute("SELECT id, std_code FROM decisions WHERE status <> 'auto'")}
        SDK.mode = "canned"
        result = ai.run_stage(conn, cache_root=scratch())
        applied = {r["ref_id"] for r in conn.execute("SELECT ref_id FROM ai_proposals WHERE kind = 'categorization' AND gate = 'auto'")}
        self.assertEqual(applied, {d for d, code in rules.items() if code == 6450})
        self.assertTrue(applied and len(applied) < len(rules))
        self.assertEqual(result["auto_applied_by_agreement"], len(applied))
        for row in conn.execute("SELECT * FROM decisions WHERE id IN (%s)" % ",".join(map(str, applied))):
            self.assertEqual((row["status"], row["final_code"], row["stage"]), ("auto", 6450, ai.AGREEMENT_STAGE))
        others = conn.execute("SELECT status, final_code FROM decisions WHERE id IN (%s)" % ",".join(
            str(d) for d in rules if d not in applied)).fetchall()
        self.assertTrue(all(r["status"] in ("review", "escalated") and r["final_code"] is None for r in others))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM questions WHERE status = 'open'").fetchone()[0], 0)
        # Mapping proposals are recorded but never applied.
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM mappings WHERE status = 'review'").fetchone()[0],
                         conn.execute("SELECT COUNT(*) FROM ai_proposals WHERE kind = 'mapping'").fetchone()[0])

    def test_a_code_outside_the_chart_is_not_a_proposal(self):
        code, confidence, reason = ai._clean({"account_code": 1234, "confidence": 0.99, "reason": "x"})
        self.assertEqual((code, confidence), (None, 0.0))
        self.assertIn("not in the chart", reason)
        self.assertEqual(ai._clean({"account_code": 6450, "confidence": 7, "reason": "x"})[1], 1.0)


class CacheTests(unittest.TestCase):
    def test_live_call_uses_the_documented_request_and_writes_the_cache(self):
        conn, _ = fresh_db()
        cache = scratch()
        SDK.mode, SDK.calls = "canned", []
        result = ai.run_stage(conn, cache_root=cache)
        self.assertGreater(result["requests_live"], 0)
        request = SDK.calls[0]
        self.assertEqual(request["model"], "claude-opus-5-5")
        self.assertEqual(request["thinking"], {"type": "adaptive"})
        self.assertEqual(request["output_config"]["format"]["type"], "json_schema")
        self.assertFalse({"temperature", "top_p", "tool_choice"} & set(request))
        self.assertEqual([m["role"] for m in request["messages"]], ["user"])
        saved = json.loads((cache / "7" / "categorize-c08.json").read_text())
        self.assertEqual(set(saved) >= {"request_sha256", "response", "model", "input_tokens", "output_tokens"}, True)

    def test_cache_hit_makes_no_call(self):
        cache = scratch()
        first, _ = fresh_db()
        SDK.mode, SDK.calls = "canned", []
        ai.run_stage(first, cache_root=cache)
        made = len(SDK.calls)
        self.assertGreater(made, 0)
        second, _ = fresh_db()
        SDK.mode = "forbidden"  # any call now fails the test
        result = ai.run_stage(second, cache_root=cache)
        self.assertEqual(len(SDK.calls), made)
        self.assertEqual((result["requests_cache"], result.get("requests_live", 0)), (made, 0))
        same = "SELECT client_id, kind, ref_id, ref_key, code, gate FROM ai_proposals ORDER BY id"
        self.assertEqual([tuple(r) for r in first.execute(same)], [tuple(r) for r in second.execute(same)])

    def test_stage_is_idempotent(self):
        conn, _ = ai_db()
        before = conn.execute("SELECT COUNT(*) FROM ai_proposals").fetchone()[0]
        SDK.mode = "forbidden"
        ai.run_stage(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM ai_proposals").fetchone()[0], before)

    def test_missing_cache_without_credentials_skips_cleanly(self):
        conn, _ = fresh_db()
        decisions = [tuple(r) for r in conn.execute("SELECT id, status, final_code FROM decisions ORDER BY id")]
        SDK.mode = "no_credentials"
        notes: list[str] = []
        result = ai.run_stage(conn, cache_root=scratch(), log=notes.append)
        self.assertFalse(result["enabled"])
        self.assertEqual(result["proposals"], 0)
        self.assertTrue(notes and all("no API credentials" in n for n in notes), notes)
        self.assertEqual([tuple(r) for r in conn.execute("SELECT id, status, final_code FROM decisions ORDER BY id")], decisions)
        self.assertIn("nothing was proposed", ai.describe(result))

    def test_offline_never_calls_even_with_credentials(self):
        conn, _ = fresh_db()
        SDK.mode = "forbidden"
        result = ai.run_stage(conn, cache_root=scratch(), offline=True)
        self.assertFalse(result["enabled"])
        self.assertTrue(all("offline" in s for s in result["skipped"]))

    def test_stale_cache_entry_is_not_reused(self):
        conn, _ = fresh_db()
        cache = scratch()
        (cache / "7").mkdir()
        (cache / "7" / "categorize-c01.json").write_text(json.dumps(
            {"request_sha256": "something else", "response": {"decisions": [
                {"line_id": "L1", "account_code": 6450, "confidence": 1.0, "reason": "for other input"}]}}))
        SDK.mode = "forbidden"
        result = ai.run_stage(conn, cache_root=cache, offline=True)
        self.assertEqual(result["proposals"], 0)
        self.assertTrue(any("different input" in s for s in result["skipped"]))


class CommittedCacheTests(unittest.TestCase):
    """The demo firm with the AI stage, reproduced from ai_cache/7 with no network and no answer key."""

    def test_runs_from_the_cache_without_the_answer_key(self):
        db = cached_ai_run()
        self.assertFalse((db.parent.parent / "truth").exists())
        summary = store.ai_summary(store.connect(db))
        self.assertTrue(summary["enabled"])
        self.assertEqual(summary["model"], "claude-opus-5-5")
        self.assertGreater(summary["proposals"], 0)
        self.assertGreater(summary["questions_removed"], 0)

    def test_ai_module_does_not_name_the_answer_key(self):
        source = Path(ai.__file__).read_text(encoding="utf-8")
        self.assertNotIn("truth", source.replace("never opens the answer key", ""))

    def test_every_unsettled_line_and_mapping_got_exactly_one_proposal(self):
        conn = store.connect(base_run() / "out" / "handover.db")
        open_lines = conn.execute("SELECT COUNT(*) FROM decisions WHERE status <> 'auto'").fetchone()[0]
        open_maps = conn.execute("SELECT COUNT(*) FROM mappings WHERE status = 'review'").fetchone()[0]
        after = store.connect(cached_ai_run())
        count = lambda kind: after.execute("SELECT COUNT(*) FROM ai_proposals WHERE kind = ?", (kind,)).fetchone()[0]  # noqa: E731
        self.assertEqual((count("categorization"), count("mapping")), (open_lines, open_maps))

    def test_nothing_is_applied_on_claude_alone(self):
        conn = store.connect(cached_ai_run())
        applied = conn.execute(
            "SELECT p.*, d.status, d.final_code, d.stage FROM ai_proposals p JOIN decisions d ON d.id = p.ref_id"
            " WHERE p.kind = 'categorization' AND p.gate = 'auto'").fetchall()
        for row in applied:
            self.assertEqual(row["code"], row["rules_code"])
            self.assertGreaterEqual(row["confidence"], 0.80)
            self.assertEqual((row["status"], row["final_code"], row["stage"]), ("auto", row["code"], ai.AGREEMENT_STAGE))
        held = conn.execute(
            "SELECT COUNT(*) FROM ai_proposals p JOIN decisions d ON d.id = p.ref_id WHERE p.kind = 'categorization'"
            " AND p.gate <> 'auto' AND (d.status = 'auto' OR d.final_code IS NOT NULL)").fetchone()[0]
        self.assertEqual(held, 0)
        base = store.connect(base_run() / "out" / "handover.db")
        unchanged = "SELECT client_id, legacy_ref, std_code, status FROM mappings ORDER BY client_id, legacy_ref"
        self.assertEqual([tuple(r) for r in conn.execute(unchanged)], [tuple(r) for r in base.execute(unchanged)])

    def test_audit_entries_have_actor_claude_and_the_model(self):
        conn = store.connect(cached_ai_run())
        self.assertTrue(audit.verify(conn)["ok"])
        proposals = conn.execute("SELECT COUNT(*) FROM ai_proposals").fetchone()[0]
        logged = conn.execute("SELECT * FROM audit_log WHERE action = 'ai.proposal'").fetchall()
        gates = conn.execute("SELECT * FROM audit_log WHERE action LIKE 'ai.gate.%'").fetchall()
        self.assertEqual((len(logged), len(gates)), (proposals, proposals))
        for entry in logged + gates:
            self.assertEqual(entry["actor"], "claude")
            self.assertEqual(json.loads(entry["after"])["model"], "claude-opus-5-5")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_log WHERE actor = 'claude' AND action NOT LIKE 'ai.%'").fetchone()[0], 0)

    def test_reworded_questions_keep_their_buttons(self):
        conn, base = store.connect(cached_ai_run()), store.connect(base_run() / "out" / "handover.db")
        worded = conn.execute("SELECT * FROM questions WHERE status = 'open' AND ai_worded = 1").fetchall()
        self.assertTrue(worded)
        templates = {(q["client_id"], q["decision_ids"]): q for q in base.execute("SELECT * FROM questions")}
        for question in worded:
            template = templates[(question["client_id"], question["decision_ids"])]
            codes = lambda q: [o["code"] for o in json.loads(q["options"])]  # noqa: E731
            self.assertEqual(codes(question), codes(template))
            self.assertNotEqual(question["text"], template["text"])


class ReviewAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, cls.db = ai_db()
        cls.httpd = server.make_server(cls.db, 0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as response:
            return json.load(response)

    def post(self, path, body):
        request = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request) as response:
            return json.load(response)

    def test_contract_fields(self):
        firm = self.get("/api/firm")
        self.assertEqual(set(firm["ai"]), {"enabled", "model", "proposals", "auto_applied_by_agreement",
                                           "sent_to_review_with_suggestion", "questions_removed"})
        self.assertIs(firm["ai"]["enabled"], True)
        self.assertIsInstance(firm["ai"]["model"], str)
        with_ai = worded = 0
        for client in firm["clients"]:
            payload = self.get(f"/api/clients/{client['id']}")
            for item in payload["review"]:
                self.assertIn("ai", item)
                if item["ai"] is not None:
                    with_ai += 1
                    self.assertEqual(set(item["ai"]), {"suggestion_code", "suggestion_name", "confidence", "reason",
                                                       "agrees_with_rules"})
                    self.assertIsInstance(item["ai"]["suggestion_code"], int)
                    self.assertIsInstance(item["ai"]["agrees_with_rules"], bool)
                    self.assertEqual(item["ai"]["agrees_with_rules"], item["ai"]["suggestion_code"] == item["suggestion"])
                    self.assertIn(item["kind"], ("categorization", "mapping"))
            for question in payload["questions"]:
                self.assertIsInstance(question["ai_worded"], bool)
                worded += question["ai_worded"]
        self.assertGreater(with_ai, 0)
        self.assertGreater(worded, 0)

    def test_contract_without_the_ai_stage(self):
        conn, _ = fresh_db()
        self.assertEqual(store.ai_summary(conn), {"enabled": False, "model": None, "proposals": 0,
                                                  "auto_applied_by_agreement": 0, "sent_to_review_with_suggestion": 0,
                                                  "questions_removed": 0})
        payload = server.client_payload(conn, "c08")
        self.assertTrue(all(i["ai"] is None for i in payload["review"]))
        self.assertTrue(all(q["ai_worded"] is False for q in payload["questions"]))

    def _first(self, want):
        for client in self.get("/api/firm")["clients"]:
            for item in self.get(f"/api/clients/{client['id']}")["review"]:
                if want(item):
                    return client["id"], item
        self.fail("no matching review item")

    def test_approve_ai_applies_claudes_suggestion_and_logs_a_human_approval(self):
        client, item = self._first(lambda i: i["kind"] == "categorization" and i["ai"] and not i["ai"]["agrees_with_rules"])
        code = item["ai"]["suggestion_code"]
        row = self.conn.execute("SELECT ref_id FROM review_items WHERE id = ?", (item["id"],)).fetchone()
        result = self.post(f"/api/review/{item['id']}", {"action": "approve_ai"})
        self.assertGreaterEqual(result["cleared"], 1)
        decision = store.connect(self.db).execute("SELECT * FROM decisions WHERE id = ?", (row["ref_id"],)).fetchone()
        self.assertEqual((decision["final_code"], decision["status"]), (code, "overridden"))
        log = self.get("/api/audit")
        self.assertTrue(log["verify"]["ok"])
        entry = next(e for e in log["entries"] if e["action"] == "ai.proposal.approved")
        self.assertEqual((entry["actor"], entry["subject"]), ("reviewer", f"decision:{row['ref_id']}"))
        self.assertEqual(json.loads(entry["after"])["final"], code)
        self.assertEqual(json.loads(entry["before"])["model"], "claude-opus-5-5")
        self.assertNotIn(item["id"], [i["id"] for i in self.get(f"/api/clients/{client}")["review"]])

    def test_approve_ai_on_a_mapping(self):
        client, item = self._first(lambda i: i["kind"] == "mapping" and i["ai"])
        self.post(f"/api/review/{item['id']}", {"action": "approve_ai"})
        ref = self.conn.execute("SELECT ref_key FROM review_items WHERE id = ?", (item["id"],)).fetchone()["ref_key"]
        mapping = store.connect(self.db).execute("SELECT * FROM mappings WHERE client_id = ? AND legacy_ref = ?",
                                                 (client, ref)).fetchone()
        self.assertEqual(mapping["std_code"], item["ai"]["suggestion_code"])
        self.assertIn(mapping["status"], ("approved", "overridden"))

    def test_approve_ai_without_a_suggestion_is_refused(self):
        _, item = self._first(lambda i: i["ai"] is None)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post(f"/api/review/{item['id']}", {"action": "approve_ai"})
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("no AI suggestion", json.load(caught.exception)["error"])

    def test_wording_survives_a_queue_rebuild(self):
        conn, _ = ai_db()
        client = conn.execute("SELECT client_id FROM questions WHERE status = 'open' AND ai_worded = 1").fetchone()["client_id"]
        count = "SELECT COUNT(*) FROM questions WHERE client_id = ? AND status = 'open' AND ai_worded = 1"
        before = conn.execute(count, (client,)).fetchone()[0]
        from handover import learn
        learn._refresh(conn, [client])  # what every reviewer action does: rebuild the questions from templates
        self.assertEqual(conn.execute(count, (client,)).fetchone()[0], 0)
        self.assertEqual(ai.apply_wordings(conn, client), before)
        self.assertEqual(conn.execute(count, (client,)).fetchone()[0], before)


if __name__ == "__main__":
    unittest.main()
