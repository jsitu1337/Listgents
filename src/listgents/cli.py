"""Command line entry point.

Ask about your book of business:
    listgents brief                      # daily briefing
    listgents pipeline                   # pipeline summary
    listgents stale                      # leads gone quiet
    listgents contact "Maria Gonzalez"   # one-contact summary
    listgents ask "Who's looking in Alameda under $1.2M?"
    listgents chat                       # interactive, keeps context

Handle inbound inquiries:
    listgents inbox                      # process data/sample_inquiries.json
    listgents inbox --mode auto_safe     # let safe showing requests go out on their own
    listgents queue                      # replies waiting for approval
    listgents approve <id> [--body "edited text"]
    listgents reject <id>
"""

from __future__ import annotations

import argparse
import sys
import textwrap
from datetime import date

from listgents.agent import PRESETS, AgentResult, RealtorAgent, contact_summary_prompt
from listgents.config import Settings
from listgents.connectors.sample import DEFAULT_SAMPLE_PATH, JsonCRMConnector
from listgents.inbox import DEFAULT_INQUIRIES_PATH, load_inquiries
from listgents.inbox.policy import MODES
from listgents.inbox.queue import DEFAULT_QUEUE_PATH, ApprovalQueue, DryRunSender

NEEDS_KEY = {*PRESETS, "contact", "ask", "chat", "inbox"}


def _print_result(result: AgentResult, verbose: bool) -> None:
    print(result.text)
    if verbose:
        print("\n---", file=sys.stderr)
        for call in result.tool_calls:
            flag = " (error)" if call.is_error else ""
            print(f"tool: {call.name} {call.input}{flag}", file=sys.stderr)
        print(f"tokens: {result.input_tokens} in / {result.output_tokens} out", file=sys.stderr)


def _indent(text: str) -> str:
    return textwrap.indent(text, "    ")


def _print_item(item: dict) -> None:
    inq, tri, dec = item["inquiry"], item["triage"], item["decision"]
    who = item.get("contact") or inq.get("name") or inq.get("email") or inq.get("phone")
    tag = f"existing contact (by {item['matched_by']})" if item.get("contact") else "new lead"
    print(f"[{item['status'].upper()}] {item['id']}  {tri['urgency'].upper()} · {tri['intent']} · {inq['source']}")
    print(f"  From: {who} - {tag}")
    if item.get("listing"):
        print(f"  About your listing: {item['listing']}")
    print(f"  Summary: {tri['summary']}")
    if tri.get("needs_realtor"):
        print(f"  Needs you: {tri.get('needs_realtor_reason') or 'yes'}")
    for r in dec["reasons"]:
        print(f"  - {r}")
    for f in dec.get("flags", []):
        print(f"  ! {f}")
    if item.get("draft"):
        d = item["draft"]
        print(f"  Draft ({d['channel']} to {d['to']}):")
        print(_indent(d["body"]))
    print()


def _service_command(args) -> int:
    import logging

    from listgents.app.config import AppConfig
    from listgents.app.db import Database
    from listgents.app.seed import seed_demo

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = AppConfig.from_env()
    for w in cfg.warnings:
        print(f"warning: {w}", file=sys.stderr)
    for i in cfg.integration_status():
        print(f"  {'live ' if i['live'] else 'dummy'}  {i['name']}" + ("" if i["live"] else f"  (set {i['needs']})"),
              file=sys.stderr)
    from listgents.app import migrate

    database = Database(cfg.database_url)
    if args.command == "makemigration":
        migrate.upgrade(database, cfg.database_url)
        migrate.make_revision(cfg.database_url, args.message)
        return 0
    if args.command in {"initdb", "migrate"} or cfg.auto_migrate:
        rev = migrate.upgrade(database, cfg.database_url)
        if args.command in {"initdb", "migrate"}:
            print(f"Database is at revision {rev}.")
            return 0
    else:
        migrate.prepare(database, cfg.database_url, False)
    if args.command == "seed":
        with database.session() as db:
            r = seed_demo(db)
        print(f"Demo data loaded. Sign in as {r.email} (dev mode has a one-click sign-in).")
        return 0
    if args.command == "sweep":
        from datetime import datetime

        from listgents.app.proactive import sweep
        from listgents.app.service import Services

        from listgents.app.llm_guard import attach_alerts

        at = datetime.fromisoformat(args.at) if args.at else None
        svc = Services.from_config(cfg)
        attach_alerts(svc, database, cfg)
        with database.session() as db:
            print(sweep(db, svc, at=at).summary())
        return 0
    if args.command == "worker":
        from listgents.app.service import Services
        from listgents.app.worker import run_forever

        from listgents.app.llm_guard import attach_alerts

        svc = Services.from_config(cfg)
        attach_alerts(svc, database, cfg)
        run_forever(database, svc)
        return 0
    import uvicorn

    from listgents.app.web import create_app

    print(f"Open http://{args.host}:{args.port}/login  (dev tools at /dev)", file=sys.stderr)
    uvicorn.run(create_app(cfg), host=args.host, port=args.port)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="listgents", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", default=str(DEFAULT_SAMPLE_PATH),
                        help="Path to a JSON CRM export (defaults to the bundled sample data).")
    parser.add_argument("--today", type=date.fromisoformat,
                        help="Pretend today is this date (YYYY-MM-DD). Useful with sample data.")
    parser.add_argument("--model", help="Override the Claude model.")
    parser.add_argument("--queue-file", default=str(DEFAULT_QUEUE_PATH))
    parser.add_argument("-v", "--verbose", action="store_true", help="Show tool calls and token usage.")

    sub = parser.add_subparsers(dest="command", required=True)
    for name in PRESETS:
        sub.add_parser(name)
    sub.add_parser("contact").add_argument("name")
    sub.add_parser("ask").add_argument("question", nargs="+")
    sub.add_parser("chat")
    p_inbox = sub.add_parser("inbox")
    p_inbox.add_argument("--file", default=str(DEFAULT_INQUIRIES_PATH))
    p_inbox.add_argument("--mode", choices=MODES, default="draft_only")
    sub.add_parser("queue")
    p_approve = sub.add_parser("approve")
    p_approve.add_argument("id")
    p_approve.add_argument("--body", help="Send this text instead of the draft.")
    sub.add_parser("reject").add_argument("id")
    p_serve = sub.add_parser("serve", help="Run the web service (webhooks + approval app).")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("worker", help="Run the background worker on its own.")
    sub.add_parser("initdb", help="Create or upgrade database tables (same as migrate).")
    sub.add_parser("migrate", help="Apply pending database migrations.")
    p_sweep = sub.add_parser("sweep", help="Run the proactive loop once (follow-ups, check-ins, heads-ups, digest).")
    p_sweep.add_argument("--at", help="Pretend it's this time, e.g. 2026-12-05T09:00:00-08:00 (testing).")
    sub.add_parser("makemigration", help="Autogenerate a migration from model changes.").add_argument("message")
    sub.add_parser("seed", help="Create tables and load the two demo realtors.")

    args = parser.parse_args(argv)

    if args.command in {"serve", "worker", "initdb", "seed", "migrate", "makemigration", "sweep"}:
        return _service_command(args)

    queue = ApprovalQueue(args.queue_file)
    if args.command == "queue":
        pending = queue.pending()
        if not pending:
            print("Nothing waiting for approval.")
        for item in pending:
            _print_item(item)
        return 0
    if args.command == "approve":
        item = queue.approve(args.id, DryRunSender(), edited_body=args.body)
        print(f"Approved {args.id}. (Dry run: sending is not connected yet.)")
        return 0
    if args.command == "reject":
        queue.reject(args.id)
        print(f"Rejected {args.id}.")
        return 0

    settings = Settings.from_env()
    if args.model:
        settings.model = args.model
    if args.command in NEEDS_KEY and not settings.api_key:
        print("Set ANTHROPIC_API_KEY (in your shell or a .env file).", file=sys.stderr)
        return 2

    connector = JsonCRMConnector(args.data)

    if args.command == "inbox":
        from listgents.inbox.pipeline import InquiryPipeline

        pipeline = InquiryPipeline(connector, settings=settings, mode=args.mode, queue=queue, today=args.today)
        inquiries = load_inquiries(args.file)
        print(f"Processing {len(inquiries)} inquiries in {args.mode} mode...\n")
        totals = {"input": 0, "output": 0}
        for inq in inquiries:
            result = pipeline.process(inq)
            totals["input"] += result.tokens["input"]
            totals["output"] += result.tokens["output"]
            _print_item(queue.get(inq.id))
        counts = {}
        for inq in inquiries:
            s = queue.get(inq.id)["status"]
            counts[s] = counts.get(s, 0) + 1
        print("Done: " + ", ".join(f"{n} {s}" for s, n in counts.items()))
        if args.verbose:
            print(f"tokens: {totals['input']} in / {totals['output']} out", file=sys.stderr)
        return 0

    agent = RealtorAgent(connector, settings=settings, today=args.today)

    if args.command == "chat":
        print("Ask about your contacts, deals and listings. 'reset' clears context, 'exit' quits.")
        while True:
            try:
                question = input("\n> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if question in {"exit", "quit"}:
                return 0
            if question == "reset":
                agent.reset()
                continue
            if question:
                _print_result(agent.ask(question), args.verbose)

    if args.command in PRESETS:
        prompt = PRESETS[args.command]
    elif args.command == "contact":
        prompt = contact_summary_prompt(args.name)
    else:
        prompt = " ".join(args.question)

    _print_result(agent.ask(prompt), args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
