"""CLI commands for outbound notifications."""

from __future__ import annotations

import argparse

from secstack.core import CliError, RunTracker, add_output_args, output_options_from_args


def _discord(args: argparse.Namespace) -> int:
    from secstack.notify import discord

    webhook = None if args.dry_run else discord.webhook_from_env()
    records = discord.read_records(args.input)
    if args.only_new:
        records = discord.only_new(records)
    payloads = discord.build_payloads(
        discord.build_embeds(records, all_purchases=args.all_purchases)
    )
    tracker = RunTracker()
    for index, payload in enumerate(payloads, 1):
        if webhook is None:
            tracker.add(
                {
                    "kind": "discord_payload",
                    "message": index,
                    "messages": len(payloads),
                    "payload": payload,
                }
            )
            continue
        try:
            status = discord.post_payload(webhook, payload)
        except CliError as exc:
            tracker.error(
                exc.code,
                f"{exc.message} ({index - 1} of {len(payloads)} messages sent)",
                target=f"message {index}",
                retryable=exc.retryable,
            )
            break
        tracker.add(
            {
                "kind": "discord_delivery",
                "message": index,
                "messages": len(payloads),
                "embeds": len(payload["embeds"]),
                "http_status": status,
            }
        )
    return tracker.finish(output_options_from_args(args))


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``notify`` command group."""
    group = subparsers.add_parser("notify", help="Send scan records to external services.")
    commands = group.add_subparsers(dest="notify_command", required=True)
    p = commands.add_parser(
        "discord", help="Alert on insider scan records via $DISCORD_WEBHOOK_URL."
    )
    p.add_argument("input", help="JSONL file of insider scan records, or - for stdin.")
    p.add_argument(
        "--only-new", action="store_true", help="Alert only on the newest filed date in the input."
    )
    p.add_argument(
        "--all-purchases",
        action="store_true",
        help="Include every purchase, not only dips and rips outside clusters.",
    )
    p.add_argument("--dry-run", action="store_true", help="Print payloads without sending them.")
    add_output_args(p)
    p.set_defaults(func=_discord)
