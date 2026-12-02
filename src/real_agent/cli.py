"""Command line entry point.

    real-agent brief                      # daily briefing
    real-agent pipeline                   # pipeline summary
    real-agent stale                      # leads gone quiet
    real-agent contact "Maria Gonzalez"   # one-contact summary
    real-agent ask "Who's looking in Alameda under $1.2M?"
    real-agent chat                       # interactive, keeps context
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from real_agent.agent import PRESETS, AgentResult, RealtorAgent, contact_summary_prompt
from real_agent.config import Settings
from real_agent.connectors.sample import DEFAULT_SAMPLE_PATH, JsonCRMConnector


def _print_result(result: AgentResult, verbose: bool) -> None:
    print(result.text)
    if verbose:
        print("\n---", file=sys.stderr)
        for call in result.tool_calls:
            flag = " (error)" if call.is_error else ""
            print(f"tool: {call.name} {call.input}{flag}", file=sys.stderr)
        print(
            f"tokens: {result.input_tokens} in / {result.output_tokens} out", file=sys.stderr
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="real-agent", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", default=str(DEFAULT_SAMPLE_PATH),
                        help="Path to a JSON CRM export (defaults to the bundled sample data).")
    parser.add_argument("--today", type=date.fromisoformat,
                        help="Pretend today is this date (YYYY-MM-DD). Useful with sample data.")
    parser.add_argument("--model", help="Override the Claude model.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show tool calls and token usage.")

    sub = parser.add_subparsers(dest="command", required=True)
    for name in PRESETS:
        sub.add_parser(name)
    p_contact = sub.add_parser("contact")
    p_contact.add_argument("name")
    p_ask = sub.add_parser("ask")
    p_ask.add_argument("question", nargs="+")
    sub.add_parser("chat")

    args = parser.parse_args(argv)

    settings = Settings.from_env()
    if args.model:
        settings.model = args.model
    if not settings.api_key:
        print("Set ANTHROPIC_API_KEY (in your shell or a .env file).", file=sys.stderr)
        return 2

    agent = RealtorAgent(JsonCRMConnector(args.data), settings=settings, today=args.today)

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
