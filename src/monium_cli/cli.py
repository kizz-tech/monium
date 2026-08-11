"""Command-line interface for the offline Monium CLI."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from collections.abc import Sequence

from . import __version__
from .parser import ExportError, parse_export
from .selectors import (
    DEFAULT_LOG_COLUMNS,
    SelectorError,
    build_log_selector,
    build_logs_url,
    build_trace_query,
    parse_key_value,
)


class CliError(ValueError):
    """A user-facing command-line error that should be rendered as JSON."""


class JsonArgumentParser(argparse.ArgumentParser):
    """Argparse parser whose validation errors are handled by :func:`main`."""

    def error(self, message: str) -> None:  # pragma: no cover - exercised via main
        raise CliError(message)


def _levels(values: list[list[str]] | None) -> list[str]:
    result: list[str] = []
    for group in values or []:
        for value in group:
            result.extend(item.strip() for item in value.split(",") if item.strip())
    return result


def _pairs(values: list[str] | None, option: str) -> list[tuple[str, str]]:
    result = []
    for value in values or []:
        result.append(parse_key_value(value, option))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        prog="monium",
        description="Build Monium Logs/Traces links and parse exported NDJSON offline.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="domain", required=True)

    logs = commands.add_parser("logs", help="build Logs links or parse an export")
    log_commands = logs.add_subparsers(dest="logs_command", required=True)

    url = log_commands.add_parser("url", help="build a deterministic Monium Logs URL")
    url.add_argument("--project", required=True, help="Monium project/scope identifier")
    url.add_argument("--service", required=True, help="service selector")
    url.add_argument("--cluster", help="cluster selector")
    url.add_argument("--host", help="host selector")
    url.add_argument("--level", help="exact log level (for example ERROR)")
    url.add_argument("--min-level", help="minimum level (for example WARN)")
    url.add_argument("--contains", "--text", "--message", dest="contains", help="substring to find in messages")
    url.add_argument("--path", help="request path substring")
    url.add_argument("--status-code", help="HTTP status code")
    url.add_argument("--trace-id", help="trace identifier")
    url.add_argument("--span-id", help="span identifier")
    url.add_argument("--field", action="append", help="exact field filter, KEY=VALUE (repeatable)")
    url.add_argument("--contains-field", action="append", help="substring field filter, KEY=VALUE (repeatable)")
    url.add_argument("--from", "--from-time", dest="from_time", default="now-1h", help="Logs start time")
    url.add_argument("--to", "--to-time", dest="to_time", default="now", help="Logs end time")
    url.add_argument("--columns", nargs="+", default=list(DEFAULT_LOG_COLUMNS), help="columns to show")
    url.add_argument("--tab", choices=("logs", "errors", "aggregates"), default="logs")
    url.add_argument("--open", action="store_true", help="ask the system browser to open the generated URL")
    url.set_defaults(handler=_handle_logs_url)

    parse = log_commands.add_parser("parse", help="parse a Monium/OpenTelemetry NDJSON export")
    parse.add_argument("export", help="path to an NDJSON export")
    parse.add_argument("--service", help="exact service filter")
    parse.add_argument("--cluster", help="exact cluster filter")
    parse.add_argument(
        "--level",
        "--levels",
        dest="levels",
        action="append",
        nargs="+",
        help="level filter; repeat or separate values with commas",
    )
    parse.add_argument("--contains", "--text", "--message", dest="contains", help="message substring filter")
    parse.add_argument("--limit", type=int, default=20, help="maximum rows to return (default: 20)")
    parse.add_argument("--include-attributes", "--include-meta", dest="include_attributes", action="store_true")
    parse.add_argument("--summary-only", action="store_true", help="omit rows while retaining the summary")
    parse.set_defaults(handler=_handle_logs_parse)

    traces = commands.add_parser("traces", help="build a deterministic Traces query")
    trace_query = traces.add_subparsers(dest="traces_command", required=True)
    query = trace_query.add_parser("query", help="build a Monium Traces selector query")
    query.add_argument("--project", required=True, help="Monium project/scope identifier")
    query.add_argument("--cluster", help="cluster selector")
    query.add_argument("--service", help="service selector")
    query.add_argument("--trace-id", help="trace identifier")
    query.add_argument("--span-id", help="span identifier")
    query.add_argument("--operation", "--span-name", dest="operation", help="operation/span name")
    query.add_argument("--span-kind", help="span kind")
    query.add_argument("--span-status", help="span status")
    query.add_argument("--error-only", action="store_true", help="add span.status==ERROR")
    query.add_argument("--min-duration", help="minimum duration, such as 1s")
    query.add_argument("--max-duration", help="maximum duration, such as 5s")
    query.add_argument("--attr", action="append", help="exact span attribute, KEY=VALUE (repeatable)")
    query.add_argument("--attr-not", action="append", help="negative span attribute, KEY=VALUE (repeatable)")
    query.add_argument("--attr-regex", action="append", help="regex span attribute, KEY=VALUE (repeatable)")
    query.set_defaults(handler=_handle_traces_query)
    return parser


def _handle_logs_url(args: argparse.Namespace) -> dict[str, object]:
    query = build_log_selector(
        args.project,
        args.service,
        cluster=args.cluster,
        host=args.host,
        level=args.level,
        min_level=args.min_level,
        contains=args.contains,
        path=args.path,
        status_code=args.status_code,
        trace_id=args.trace_id,
        span_id=args.span_id,
        fields=_pairs(args.field, "--field"),
        contains_fields=_pairs(args.contains_field, "--contains-field"),
    )
    url = build_logs_url(
        args.project,
        query,
        from_time=args.from_time,
        to_time=args.to_time,
        columns=args.columns,
        tab=args.tab,
    )
    opened = False
    open_error = None
    if args.open:
        try:
            opened = bool(webbrowser.open(url))
        except Exception as exc:  # pragma: no cover - platform/browser dependent
            open_error = str(exc)
    output: dict[str, object] = {
        "command": "logs url",
        "project": args.project,
        "query": query,
        "url": url,
        "open_requested": bool(args.open),
        "opened": opened,
    }
    if open_error:
        output["open_error"] = open_error
    return output


def _handle_logs_parse(args: argparse.Namespace) -> dict[str, object]:
    result = parse_export(
        args.export,
        service=args.service,
        cluster=args.cluster,
        levels=_levels(args.levels),
        contains=args.contains,
        limit=args.limit,
        include_attributes=args.include_attributes,
    )
    if args.summary_only:
        result["rows"] = []
        result["returned"] = 0
    result["command"] = "logs parse"
    return result


def _handle_traces_query(args: argparse.Namespace) -> dict[str, object]:
    query = build_trace_query(
        args.project,
        cluster=args.cluster,
        service=args.service,
        trace_id=args.trace_id,
        span_id=args.span_id,
        operation=args.operation,
        span_kind=args.span_kind,
        span_status=args.span_status,
        error_only=args.error_only,
        min_duration=args.min_duration,
        max_duration=args.max_duration,
        attributes=_pairs(args.attr, "--attr"),
        attributes_not=_pairs(args.attr_not, "--attr-not"),
        attributes_regex=_pairs(args.attr_regex, "--attr-regex"),
    )
    return {"command": "traces query", "project": args.project, "query": query}


def _emit(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""

    try:
        args = build_parser().parse_args(argv)
        handler = getattr(args, "handler", None)
        if handler is None:
            raise CliError("a command is required")
        payload = handler(args)
        _emit({"ok": True, **payload})
        return 0
    except (CliError, SelectorError, ExportError) as exc:
        _emit({"ok": False, "error": str(exc)})
        return 2
    except KeyboardInterrupt:
        _emit({"ok": False, "error": "interrupted"})
        return 130


__all__ = ["build_parser", "main"]
