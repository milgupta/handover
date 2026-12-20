"""Local review app: a small JSON API over the run database plus one static page.

Standard library only. It binds to localhost and is meant for one reviewer
on their own machine, so there is no authentication; that is a demo limit,
not a recommendation.
"""

from __future__ import annotations

import json
import re
import sqlite3
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import ai, audit, learn, readiness, reconcile, store
from .coa import load_standard, name_of
from .queues import REVIEW_ORDER

WEB = Path(__file__).parent / "web"
REVIEW_PAGE = 60
DISMISSABLE = ("duplicate", "unmatched_ledger", "one_sided_transfer", "miscategorized", "personal_expense")
CHANGEABLE = ("categorization", "mapping", "miscategorized", "personal_expense", "one_sided_transfer")
ACTION_SUGGESTION = {"duplicate": "Void this entry", "unmatched_ledger": "Void it, or dismiss to keep it as outstanding"}
APPROVE_LABEL = {"duplicate": "Void duplicate", "unmatched_ledger": "Void entry", "mapping": "Approve mapping",
                 "one_sided_transfer": "Record transfer"}


def _review_item(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """Shape one review item for the page, including which buttons make sense for its kind.

    `ai` is Claude's suggestion for the same item when the AI stage made one, otherwise None.
    """
    kind = row["kind"]
    return {
        "ai": ai.proposal_for(conn, row),
        "id": row["id"], "kind": kind, "title": row["title"], "detail": row["detail"], "payee": row["payee"],
        "suggestion": row["suggestion"], "suggestion_name": ACTION_SUGGESTION.get(kind) or name_of(row["suggestion"]),
        "confidence": row["confidence"], "reason": row["reason"], "evidence": json.loads(row["evidence"]),
        "siblings": row["weight"] if kind == "categorization" else 1,
        "approve_label": APPROVE_LABEL.get(kind, "Approve"),
        "can_approve": row["suggestion"] is not None or kind in ("duplicate", "unmatched_ledger"),
        "can_change": kind in CHANGEABLE, "can_dismiss": kind in DISMISSABLE,
        "payee_scope": learn.PAYEE_SCOPE_DEFAULT.get(kind, False) and bool(row["payee"]),
    }


def client_payload(conn: sqlite3.Connection, client_id: str) -> dict | None:
    """Everything the client page shows."""
    client = conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
    if client is None:
        return None
    mappings = [
        {**dict(r), "std_name": name_of(r["std_code"])} for r in conn.execute(
            "SELECT m.legacy_ref, m.std_code, m.confidence, m.reason, m.status, a.number, a.name, a.legacy_type"
            " FROM mappings m JOIN legacy_accounts a ON a.client_id = m.client_id AND a.ref = m.legacy_ref"
            " WHERE m.client_id = ? ORDER BY m.confidence, m.legacy_ref", (client_id,))]
    review = conn.execute(
        f"SELECT * FROM review_items WHERE client_id = ? AND status = 'open' ORDER BY {REVIEW_ORDER} LIMIT ?",
        (client_id, REVIEW_PAGE)).fetchall()
    questions = [
        {"id": q["id"], "text": q["text"], "payee": q["payee"], "options": json.loads(q["options"]),
         "transactions": len(json.loads(q["decision_ids"])), "ai_worded": bool(q["ai_worded"])}
        for q in conn.execute("SELECT * FROM questions WHERE client_id = ? AND status = 'open' ORDER BY id", (client_id,))]
    return {
        "client": {**dict(client), **readiness.client_readiness(conn, client_id)},
        "mappings": mappings,
        "reconciliation": reconcile.month_summary(conn, client_id),
        "review": [_review_item(conn, r) for r in review],
        "questions": questions,
    }


def make_handler(db_path: Path) -> type[BaseHTTPRequestHandler]:
    """Build a request handler bound to one run database."""

    class Handler(BaseHTTPRequestHandler):
        """Routes GET to read endpoints and POST to the two actions a person can take."""

        server_version = "handover/0.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - signature set by the base class
            """Keep the terminal quiet; the audit log is the record that matters."""

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: object, status: int = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

        def _error(self, status: int, message: str) -> None:
            self._json({"error": message}, status)

        def do_GET(self) -> None:  # noqa: N802 - name set by the base class
            """Serve the page and the read-only JSON endpoints."""
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8")
                return
            conn = store.connect(db_path)
            try:
                client = re.fullmatch(r"/api/clients/([\w-]+)", path)
                if path == "/api/firm":
                    self._json(readiness.firm_summary(conn))
                elif path == "/api/accounts":
                    self._json([{"code": a["code"], "name": a["name"], "type": a["type"]}
                                for a in load_standard().values()])
                elif path == "/api/audit":
                    self._json({"verify": audit.verify(conn), "entries": audit.entries(conn, 200)})
                elif client:
                    payload = client_payload(conn, client.group(1))
                    if payload is None:
                        self._error(HTTPStatus.NOT_FOUND, "no such client")
                    else:
                        self._json(payload)
                else:
                    self._error(HTTPStatus.NOT_FOUND, "not found")
            finally:
                conn.close()

        def do_POST(self) -> None:  # noqa: N802 - name set by the base class
            """Apply a reviewer action or a client answer, then refresh the static report."""
            review = re.fullmatch(r"/api/review/(\d+)", self.path)
            question = re.fullmatch(r"/api/questions/(\d+)", self.path)
            if not (review or question):
                self._error(HTTPStatus.NOT_FOUND, "not found")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                self._error(HTTPStatus.BAD_REQUEST, "request body must be JSON")
                return
            conn = store.connect(db_path)
            try:
                if review and body.get("action") == "approve_ai":
                    result = ai.approve_ai(conn, int(review.group(1)), "reviewer", body.get("scope"))
                elif review:
                    code = body.get("code")
                    result = learn.resolve_review(conn, int(review.group(1)), str(body.get("action", "")),
                                                  int(code) if code is not None else None, "reviewer",
                                                  body.get("scope"))
                else:
                    result = learn.answer_question(conn, int(question.group(1)), int(body.get("option", -1)))
                # The question queue was just rebuilt from templates; put Claude's wording back where it still fits.
                ai.apply_wordings(conn)
                conn.commit()
                readiness.write_reports(conn, db_path.parent)
                self._json(result)
            except (ValueError, TypeError) as error:
                conn.rollback()
                self._error(HTTPStatus.BAD_REQUEST, str(error))
            finally:
                conn.close()

    return Handler


def make_server(db_path: Path, port: int) -> HTTPServer:
    """Create the server without starting it, so tests can run it on a free port."""
    return HTTPServer(("127.0.0.1", port), make_handler(db_path))


def serve(db_path: Path, port: int = 8765) -> None:
    """Serve the review app until interrupted."""
    httpd = make_server(db_path, port)
    print(f"handover review app: http://127.0.0.1:{httpd.server_address[1]}  (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()
