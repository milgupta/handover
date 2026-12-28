"""Whole-system checks: determinism, truth isolation, the demo command, the review server."""

import contextlib
import hashlib
import io
import json
import re
import shutil
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from handover import cli, evaluate, pipeline, server, store, synth

from helpers import SEED, base_run, fresh_db, scratch


def tree_hash(folder: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(folder)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def decision_fingerprint(db: Path) -> list[tuple]:
    conn = store.connect(db)
    return [tuple(r) for r in conn.execute(
        "SELECT client_id, bank_line_id, std_code, confidence, stage, status FROM decisions ORDER BY id")]


class SynthTests(unittest.TestCase):
    def test_same_seed_gives_identical_files(self):
        other = scratch()
        synth.generate(other, SEED)
        self.assertEqual(tree_hash(other), tree_hash_of_base())

    def test_different_seed_gives_different_data(self):
        other = scratch()
        synth.generate(other, SEED + 1)
        self.assertNotEqual(tree_hash(other / "input"), tree_hash(base_run() / "input"))

    def test_firm_shape(self):
        root = base_run()
        clients = sorted(p.name for p in (root / "input").iterdir() if p.is_dir())
        self.assertEqual(len(clients), 12)
        layouts = {r["layout"] for r in store.connect(root / "out" / "handover.db").execute("SELECT layout FROM clients")}
        self.assertEqual(layouts, {"A", "B", "C"})
        counts = json.loads((root / "truth" / "summary.json").read_text())["clients"]
        self.assertTrue(all(250 <= c["bank_lines"] <= 750 for c in counts.values()), counts)


def tree_hash_of_base() -> str:
    """Hash only what synth wrote (input and truth), not the pipeline output."""
    root = base_run()
    copy = scratch()
    shutil.copytree(root / "input", copy / "input")
    shutil.copytree(root / "truth", copy / "truth")
    return tree_hash(copy)


class PipelineTests(unittest.TestCase):
    def test_pipeline_does_not_need_the_answer_key(self):
        isolated = scratch()
        shutil.copytree(base_run() / "input", isolated / "input")
        db = pipeline.run(isolated / "input", isolated / "out")
        self.assertFalse((isolated / "truth").exists())
        self.assertEqual(decision_fingerprint(db), decision_fingerprint(base_run() / "out" / "handover.db"))

    def test_only_evaluate_mentions_the_truth_folder(self):
        package = Path(pipeline.__file__).parent
        offenders = [p.name for p in package.glob("*.py") if p.name not in ("evaluate.py", "synth.py", "cli.py")
                     and ('"truth"' in p.read_text(encoding="utf-8") or "'truth'" in p.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [])

    def test_nothing_below_threshold_is_auto_applied(self):
        conn, _ = fresh_db()
        low = conn.execute("SELECT COUNT(*) FROM decisions WHERE status = 'auto' AND confidence < 0.80").fetchone()[0]
        unapplied = conn.execute("SELECT COUNT(*) FROM decisions WHERE status IN ('review', 'client') AND final_code IS NOT NULL").fetchone()[0]
        self.assertEqual((low, unapplied), (0, 0))

    def test_every_decision_has_a_reason_and_auto_decisions_have_evidence(self):
        conn, _ = fresh_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM decisions WHERE reason = ''").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM decisions WHERE status = 'auto' AND evidence = '[]'").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM mappings WHERE reason = ''").fetchone()[0], 0)

    def test_higher_threshold_sends_more_to_people(self):
        strict = scratch()
        db = pipeline.run(base_run() / "input", strict, threshold=0.95)
        auto_strict = store.connect(db).execute("SELECT COUNT(*) FROM decisions WHERE status = 'auto'").fetchone()[0]
        auto_default = fresh_db()[0].execute("SELECT COUNT(*) FROM decisions WHERE status = 'auto'").fetchone()[0]
        self.assertLess(auto_strict, auto_default)

    def test_reports_are_written_and_self_contained(self):
        out = base_run() / "out"
        page = (out / "report.html").read_text(encoding="utf-8")
        self.assertIn("Saline Precision Machining", page)
        self.assertNotIn("<script", page)
        self.assertNotIn("http://", page)
        self.assertEqual(len(json.loads((out / "report.json").read_text())["clients"]), 12)


class DemoSmokeTest(unittest.TestCase):
    def test_demo_command_runs_end_to_end(self):
        run = scratch() / "demo"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(["demo", "--run", str(run), "--seed", str(SEED)])
        self.assertEqual(code, 0)
        self.assertIn("LEARNING CURVE", output.getvalue())
        result = json.loads((run / "out" / "eval.json").read_text())
        self.assertEqual(result["anomalies"]["opening_imbalance"]["found"], 1)
        self.assertEqual([f["client_id"] for f in result["invariants_failed"]], ["c06"])
        self.assertGreater(result["categorization"]["auto"]["accuracy"], result["categorization"]["below_threshold"]["accuracy"])
        curve = result["learning_curve"]
        self.assertLess(curve[-1]["open_review"] + curve[-1]["open_questions"], curve[0]["open_review"] + curve[0]["open_questions"])
        self.assertEqual(evaluate.format_table(result).splitlines()[0][:19], "handover evaluation")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["audit", "--run", str(run), "verify"]), 0)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, cls.db = fresh_db()
        cls.httpd = server.make_server(cls.db, 0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as response:
            return json.load(response)

    def post(self, path, body):
        request = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request) as response:
            return json.load(response)

    def test_index_page_is_served(self):
        with urllib.request.urlopen(self.base + "/") as response:
            page = response.read().decode()
        self.assertIn("<title>handover review</title>", page)
        links = re.findall(r"https?://[^\"'\s)]+", page)
        self.assertEqual(links, ["https://github.com/milgupta/handover"],
                         "the only outside address is the footer link; the page must not load anything from a CDN")

    def test_read_endpoints(self):
        firm = self.get("/api/firm")
        self.assertEqual(len(firm["clients"]), 12)
        self.assertTrue(firm["audit"]["ok"])
        self.assertGreater(len(self.get("/api/accounts")), 40)
        client = self.get("/api/clients/c08")
        self.assertEqual(len(client["reconciliation"]), 36)
        self.assertTrue(client["review"] and client["questions"] and client["mappings"])
        self.assertTrue(all(i["reason"] and i["evidence"] for i in client["review"]))
        self.assertTrue(self.get("/api/audit")["verify"]["ok"])

    def test_review_action_over_http_updates_state_and_audit(self):
        item = self.get("/api/clients/c01")["review"][0]
        before = self.get("/api/audit")["verify"]["entries"]
        result = self.post(f"/api/review/{item['id']}", {"action": "approve" if item["can_approve"] else "dismiss"})
        self.assertGreaterEqual(result["cleared"], 1)
        self.assertNotIn(item["id"], [i["id"] for i in self.get("/api/clients/c01")["review"]])
        self.assertGreater(self.get("/api/audit")["verify"]["entries"], before)

    def test_question_answer_over_http(self):
        question = self.get("/api/clients/c08")["questions"][0]
        result = self.post(f"/api/questions/{question['id']}", {"option": 0})
        self.assertGreaterEqual(result["cleared"], 1)

    def test_errors_are_json_with_status_codes(self):
        for path, body, status in (("/api/review/999999", {"action": "approve"}, 400), ("/api/nope", {}, 404)):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.post(path, body)
            self.assertEqual(caught.exception.code, status)
            self.assertIn("error", json.load(caught.exception))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/api/clients/zzz")
        self.assertEqual(caught.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
