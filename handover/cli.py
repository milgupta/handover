"""Command line interface: synth, run, ai, evaluate, serve, review, audit verify, demo."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path
from typing import Callable

from . import ai, audit, evaluate, learn, pipeline, readiness, server, store, synth
from .coa import name_of

DEFAULT_RUN = Path("runs") / "demo"


def _db(run_dir: Path) -> sqlite3.Connection:
    """Open an existing run database or explain how to create one."""
    path = run_dir / "out" / "handover.db"
    if not path.exists():
        raise SystemExit(f"No run found at {path}. Run `python3.11 -m handover demo` first.")
    return store.connect(path)


def cmd_synth(args: argparse.Namespace) -> int:
    """Generate the fictional firm's legacy exports and the answer key."""
    summary = synth.generate(args.run, args.seed)
    print(f"Wrote {len(summary['clients'])} synthetic clients ({summary['bank_lines']} bank lines) to {args.run / 'input'}")
    print(f"Answer key (not read by the pipeline) is in {args.run / 'truth'}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Run the pipeline and print each client's readiness."""
    db_path = pipeline.run(args.run / "input", args.run / "out", args.threshold, ai_stage=args.ai,
                           ai_offline=args.offline, log=print)
    conn = store.connect(db_path)
    print(readiness.text_summary(readiness.firm_summary(conn)))
    print(f"\nReport: {args.run / 'out' / 'report.html'}")
    return 0


def cmd_ai(args: argparse.Namespace) -> int:
    """Run the optional AI stage on an existing run: Claude proposes, the gate decides, the rest waits for a person."""
    conn = _db(args.run)
    result = ai.run_stage(conn, offline=args.offline, log=print)
    audit.append(conn, "pipeline", "ai.stage", store.get_meta(conn, "firm", "Acquired firm"), None,
                 {k: result[k] for k in ("model", "proposals", "auto_applied_by_agreement",
                                         "sent_to_review_with_suggestion", "questions_removed")},
                 "optional AI stage: proposals recorded and gated")
    conn.commit()
    readiness.write_reports(conn, args.run / "out")
    print(ai.describe(result))
    return 0


def cmd_evaluate(args: argparse.Namespace) -> int:
    """Score the pipeline against the answer key and print the table."""
    result = evaluate.evaluate(args.run)
    print(evaluate.format_table(result))
    print(f"\nWrote {args.run / 'out' / 'eval.json'}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """Generate, run and evaluate in one go."""
    cmd_synth(args)
    print()
    cmd_run(args)
    print()
    cmd_evaluate(args)
    print(f"\nOpen the report at {args.run / 'out' / 'report.html'}")
    print(f"or review interactively: python3.11 -m handover serve --run {args.run}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """Start the local review app for an existing run."""
    _db(args.run).close()
    server.serve(args.run / "out" / "handover.db", args.port)
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Verify the audit log's hash chain; exit code 1 if it is broken."""
    result = audit.verify(_db(args.run))
    if result["ok"]:
        print(f"Audit chain OK: {result['entries']} entries, every hash links to the one before it.")
        return 0
    print(f"Audit chain BROKEN at entry {result['broken_at']} ({result['entries']} entries verified before it).")
    return 1


def cmd_review(args: argparse.Namespace) -> int:
    """List open review items, or approve, change or dismiss one from the terminal."""
    conn = _db(args.run)
    if args.action == "list":
        query = "SELECT * FROM review_items WHERE status = 'open'"
        params: tuple = ()
        if args.client:
            query, params = query + " AND client_id = ?", (args.client,)
        rows = conn.execute(query + " ORDER BY weight DESC, confidence DESC, id LIMIT ?", params + (args.limit,)).fetchall()
        for row in rows:
            print(f"#{row['id']:<5} {row['client_id']} {row['kind']:<19} {row['confidence']:.2f}  {row['title']}"
                  f"  -> {name_of(row['suggestion'])}")
            print(f"       why: {row['reason']}")
            proposal = ai.proposal_for(conn, row)
            if proposal:
                print(f"       claude ({proposal['confidence']:.2f}): {proposal['suggestion_name']}. {proposal['reason']}")
        return 0
    if args.id is None:
        raise SystemExit("review approve/approve-ai/change/dismiss needs an item id")
    try:
        if args.action == "approve-ai":
            result = ai.approve_ai(conn, args.id, actor="reviewer-cli", scope=args.scope)
        else:
            result = learn.resolve_review(conn, args.id, args.action, args.code, actor="reviewer-cli", scope=args.scope)
            ai.apply_wordings(conn)
            conn.commit()
    except ValueError as error:
        raise SystemExit(str(error)) from error
    readiness.write_reports(conn, args.run / "out")
    print(f"Done. This cleared {result['cleared']} queue items; {result['open']} remain open across the firm.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Define every command and its options."""
    parser = argparse.ArgumentParser(prog="handover", description="Migration kit for an acquired accounting practice "
                                     "(independent demo on synthetic data).")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, handler: Callable[[argparse.Namespace], int], help_text: str) -> argparse.ArgumentParser:
        """Register a command; every command takes --run."""
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--run", type=Path, default=DEFAULT_RUN, help="run directory (default runs/demo)")
        command.set_defaults(handler=handler)
        return command

    add("synth", cmd_synth, "generate the fictional firm's legacy exports").add_argument("--seed", type=int, default=7)
    run = add("run", cmd_run, "run the migration pipeline over <run>/input")
    demo = add("demo", cmd_demo, "synth + run + evaluate in one go")
    demo.add_argument("--seed", type=int, default=7)
    for command in (run, demo):
        command.add_argument("--threshold", type=float, default=0.80, help="auto-accept confidence (default 0.80)")
        command.add_argument("--ai", action="store_true", help="also run the optional AI stage (Claude proposes, "
                             "a gate and a person decide)")
    stage = add("ai", cmd_ai, "run the optional AI stage on an existing run")
    for command in (run, demo, stage):
        command.add_argument("--offline", action="store_true", help="AI stage: use cached answers only, never the network")
    add("evaluate", cmd_evaluate, "score the run against <run>/truth")
    add("serve", cmd_serve, "start the local review app").add_argument("--port", type=int, default=8765)
    add("audit", cmd_audit, "audit log tools").add_argument("action", choices=["verify"])
    review = add("review", cmd_review, "list or resolve review items from the terminal")
    review.add_argument("action", choices=["list", "approve", "approve-ai", "change", "dismiss"])
    review.add_argument("id", type=int, nargs="?")
    review.add_argument("--code", type=int, help="standard account code for 'change'")
    review.add_argument("--scope", choices=["payee", "item"], help="apply to the whole payee or this item only")
    review.add_argument("--client", help="filter 'list' to one client id")
    review.add_argument("--limit", type=int, default=20)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch to the chosen command."""
    args = build_parser().parse_args(argv)
    return int(args.handler(args))
