"""Command-line interface for the offline Monium toolkit."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from collections.abc import Sequence
from typing import Any

from . import parser as _parser
from . import __version__
from .config import ConfigError, resolve_config
from .parser import ExportError, parse_export
from .selectors import (
    DEFAULT_LOG_COLUMNS,
    SelectorError,
    build_log_selector,
    build_logs_url,
    build_trace_query,
    parse_key_value,
)


SCHEMA_VERSION = "1"


CAPABILITIES = (
    {
        "name": "logs.selector",
        "available": True,
        "mode": "offline",
    },
    {
        "name": "logs.export.parse",
        "available": True,
        "mode": "offline",
    },
    {
        "name": "traces.selector",
        "available": True,
        "mode": "offline",
    },
    {
        "name": "alerts.list",
        "available": False,
        "mode": "live",
        "reason_code": "no_supported_provider",
    },
    {
        "name": "alerts.read",
        "available": False,
        "mode": "live",
        "reason_code": "no_supported_provider",
    },
    {
        "name": "logs.query.live",
        "available": False,
        "mode": "live",
        "reason_code": "no_supported_provider",
    },
)


class CliError(ValueError):
    """A user-facing command-line error rendered as structured JSON."""

    def __init__(self, message: str, *, code: str = "cli_error") -> None:
        super().__init__(message)
        self.code = code


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - exercised via main
        # argparse messages may repeat unknown option values verbatim.  Those
        # values can contain credentials and must never reach structured
        # stderr/stdout or incident logs.
        del message
        raise CliError("invalid command-line arguments; run monium --help", code="invalid_arguments")


def _levels(values: list[list[str]] | None) -> list[str]:
    result: list[str] = []
    for group in values or []:
        for value in group:
            result.extend(item.strip() for item in value.split(",") if item.strip())
    return result


def _pairs(values: list[str] | None, option: str) -> list[tuple[str, str]]:
    return [parse_key_value(value, option) for value in (values or [])]


def _numeric(values: list[list[str]] | None, option: str = "--number") -> list[tuple[str, str, str]]:
    result: list[tuple[str, str, str]] = []
    for group in values or []:
        if len(group) != 3:
            raise CliError(f"{option} expects FIELD OP VALUE", code="invalid_selector")
        result.append((group[0], group[1], group[2]))
    return result


def _numeric_equal(values: list[str] | None) -> list[tuple[str, str, str]]:
    result: list[tuple[str, str, str]] = []
    for value in values or []:
        if "=" not in value:
            raise CliError("--number-field expects KEY=NUMBER", code="invalid_selector")
        key, number = value.split("=", 1)
        if not key.strip() or not number.strip():
            raise CliError("--number-field expects KEY=NUMBER", code="invalid_selector")
        result.append((key.strip(), "=", number.strip()))
    return result


def _config_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", dest="config_path", default=argparse.SUPPRESS, help="optional non-secret TOML config")
    parser.add_argument("--no-config", action="store_true", default=argparse.SUPPRESS, help="ignore the TOML config file")


def _selector_args(parser: argparse.ArgumentParser, *, project_required: bool = False) -> None:
    parser.add_argument("--project", required=project_required, help="Monium project/scope identifier")
    parser.add_argument("--service", help="service selector")
    parser.add_argument("--log-group-id", help="log group identifier (alternative Logs scope)")
    parser.add_argument("--cluster", help="cluster selector")
    parser.add_argument("--host", help="host selector")
    parser.add_argument("--level", help="exact log level")
    parser.add_argument("--min-level", help="minimum log level")
    parser.add_argument("--contains", dest="contains", help="substring on message")
    parser.add_argument("--trace-id", help="trace identifier")
    parser.add_argument("--span-id", help="span identifier")
    parser.add_argument("--field", "--exact", action="append", dest="field", help="exact string field filter KEY=VALUE (repeatable)")
    parser.add_argument("--contains-field", action="append", help="contains filter KEY=VALUE; field must be message or meta.*")
    parser.add_argument("--glob-field", "--glob", action="append", dest="glob_field", help="glob string filter KEY=VALUE (repeatable)")
    parser.add_argument("--regex-field", "--regex", action="append", dest="regex_field", help="regex string filter KEY=VALUE (repeatable)")
    parser.add_argument("--number", action="append", nargs=3, metavar=("FIELD", "OP", "VALUE"), help="numeric comparison, e.g. --number latency_ms >= 500")
    parser.add_argument("--number-field", action="append", help="numeric equality FIELD=NUMBER (repeatable)")


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        prog="monium",
        description="Unofficial CLI for Yandex Monium (offline builders and parsers).",
    )
    parser.add_argument("--version", action="version", version=__version__)
    _config_args(parser)
    commands = parser.add_subparsers(dest="domain", required=True)

    capabilities = commands.add_parser("capabilities", help="report supported operations without probing credentials or network")
    capabilities.set_defaults(handler=_handle_capabilities)

    logs = commands.add_parser("logs", help="build Logs selectors/URLs or parse an export")
    _config_args(logs)
    log_commands = logs.add_subparsers(dest="logs_command", required=True)

    url = log_commands.add_parser("url", help="build a deterministic Logs UI URL (volatile route)")
    _config_args(url)
    _selector_args(url)
    url.add_argument("--from", "--from-time", dest="from_time", help="Logs start time")
    url.add_argument("--to", "--to-time", dest="to_time", help="Logs end time")
    url.add_argument("--columns", nargs="+", help="columns to show")
    url.add_argument("--tab", choices=("logs", "errors", "aggregates"), default="logs")
    url.add_argument("--ui-base-url", help="validated HTTPS UI origin")
    url.add_argument("--open", action="store_true", help="opt-in: ask the system browser to open the URL")
    url.set_defaults(handler=_handle_logs_url)

    query = log_commands.add_parser("query", help="build a Logs selector without contacting Monium")
    _config_args(query)
    _selector_args(query)
    query.set_defaults(handler=_handle_logs_query)

    parse = log_commands.add_parser("parse", help="parse NDJSON, JSON, CSV, or text locally")
    _config_args(parse)
    parse.add_argument("export", help="path or - for stdin")
    parse.add_argument("--input-format", choices=("auto", "ndjson", "json", "csv", "text"), default=None)
    parse.add_argument("--service", help="exact service filter")
    parse.add_argument("--cluster", help="exact cluster filter")
    parse.add_argument("--level", "--levels", dest="levels", action="append", nargs="+", help="level filter; repeat or separate values with commas")
    parse.add_argument("--contains", "--text", "--message", dest="contains", help="message substring filter")
    parse.add_argument("--limit", type=int, default=20, help="maximum rows to return (default: 20)")
    parse.add_argument("--include-attributes", "--include-meta", dest="include_attributes", action="store_true")
    parse.add_argument("--summary-only", action="store_true", help="omit rows and mark rows_omitted while retaining summary")
    parse.set_defaults(handler=_handle_logs_parse)

    traces = commands.add_parser("traces", help="build a deterministic Traces selector")
    _config_args(traces)
    trace_commands = traces.add_subparsers(dest="traces_command", required=True)
    trace_query = trace_commands.add_parser("query", help="build a Traces selector query")
    _config_args(trace_query)
    trace_query.add_argument("--project", help="Monium project/scope identifier")
    trace_query.add_argument("--cluster", help="cluster selector")
    trace_query.add_argument("--service", help="service selector")
    trace_query.add_argument("--trace-id", help="trace identifier")
    trace_query.add_argument("--span-id", help="span identifier")
    trace_query.add_argument("--operation", "--span-name", dest="operation", help="operation/span name")
    trace_query.add_argument("--span-kind", help="span kind")
    trace_query.add_argument("--span-status", help="span status")
    trace_query.add_argument("--error-only", action="store_true", help="add span.status=ERROR")
    trace_query.add_argument("--min-duration", help="minimum duration, such as 1s")
    trace_query.add_argument("--max-duration", help="maximum duration, such as 5s")
    trace_query.add_argument("--attr", action="append", help="exact span attribute KEY=VALUE (repeatable)")
    trace_query.add_argument("--attr-not", action="append", help="negative span attribute KEY=VALUE (repeatable)")
    trace_query.add_argument("--attr-regex", action="append", help="regex span attribute KEY=VALUE (repeatable)")
    trace_query.add_argument("--critical-path", nargs="?", const="PRESENT", choices=("PRESENT", "ABSENT"), default=None, help="filter span.critical_path state (default PRESENT)")
    trace_query.set_defaults(handler=_handle_traces_query)
    return parser


def _handle_capabilities(args: argparse.Namespace) -> dict[str, object]:
    del args
    return {
        "command": "capabilities",
        "mode": "offline",
        "capabilities": [dict(capability) for capability in CAPABILITIES],
        "network_probed": False,
        "credentials_probed": False,
    }


def _resolve(args: argparse.Namespace) -> dict[str, Any]:
    cli_values = {
        key: getattr(args, key, None)
        for key in ("project", "service", "cluster", "ui_base_url", "from_time", "to_time", "columns", "input_format")
    }
    cfg = resolve_config(config_path=getattr(args, "config_path", None), no_config=bool(getattr(args, "no_config", False)), cli_values=cli_values)
    return cfg.values


def _log_selector(args: argparse.Namespace, config: dict[str, Any], *, require_project: bool = False) -> str:
    project = getattr(args, "project", None) or config.get("project")
    service = getattr(args, "service", None) or config.get("service")
    cluster = getattr(args, "cluster", None) or config.get("cluster")
    if require_project and project is None:
        raise CliError("project is required (pass --project or configure project)", code="missing_project")
    return build_log_selector(
        project,
        service,
        cluster=cluster,
        host=getattr(args, "host", None),
        level=getattr(args, "level", None),
        min_level=getattr(args, "min_level", None),
        contains=getattr(args, "contains", None),
        trace_id=getattr(args, "trace_id", None),
        span_id=getattr(args, "span_id", None),
        log_group_id=getattr(args, "log_group_id", None),
        fields=_pairs(getattr(args, "field", None), "--field"),
        contains_fields=_pairs(getattr(args, "contains_field", None), "--contains-field"),
        glob_fields=_pairs(getattr(args, "glob_field", None), "--glob-field"),
        regex_fields=_pairs(getattr(args, "regex_field", None), "--regex-field"),
        numeric_fields=_numeric(getattr(args, "number", None)) + _numeric_equal(getattr(args, "number_field", None)),
    )


def _effective_payload(config: dict[str, Any]) -> dict[str, Any]:
    return {key: config[key] for key in sorted(config) if key in {"project", "service", "cluster", "ui_base_url", "from_time", "to_time", "columns", "input_format"}}


def _handle_logs_url(args: argparse.Namespace) -> dict[str, object]:
    config = _resolve(args)
    query = _log_selector(args, config, require_project=True)
    project = getattr(args, "project", None) or config.get("project")
    if project is None:
        raise CliError("project is required", code="missing_project")
    base = getattr(args, "ui_base_url", None) or config.get("ui_base_url") or "https://monium.yandex.cloud"
    columns = getattr(args, "columns", None) or config.get("columns") or list(DEFAULT_LOG_COLUMNS)
    from_time = getattr(args, "from_time", None) or config.get("from_time") or "now-1h"
    to_time = getattr(args, "to_time", None) or config.get("to_time") or "now"
    url = build_logs_url(project, query, from_time=from_time, to_time=to_time, columns=columns, tab=args.tab, base_url=base)
    effective_config = {**config, "ui_base_url": base, "columns": columns, "from_time": from_time, "to_time": to_time}
    opened = False
    open_error = None
    if args.open:
        try:
            opened = bool(webbrowser.open(url))
        except Exception:  # pragma: no cover - platform/browser dependent
            open_error = "browser open failed"
    output: dict[str, object] = {
        "command": "logs url",
        "mode": "offline",
        "project": project,
        "query": query,
        "url": url,
        "open_requested": bool(args.open),
        "opened": opened,
        "config": _effective_payload(effective_config),
    }
    if open_error:
        output["open_error"] = open_error
    return output


def _handle_logs_query(args: argparse.Namespace) -> dict[str, object]:
    config = _resolve(args)
    query = _log_selector(args, config)
    return {
        "command": "logs query",
        "mode": "offline",
        "project": getattr(args, "project", None) or config.get("project"),
        "query": query,
        "config": _effective_payload(config),
    }


def _handle_logs_parse(args: argparse.Namespace) -> dict[str, object]:
    config = _resolve(args)
    result = parse_export(
        args.export,
        service=args.service or config.get("service"),
        cluster=args.cluster or config.get("cluster"),
        levels=_levels(args.levels),
        contains=args.contains,
        limit=args.limit,
        include_attributes=args.include_attributes,
        input_format=args.input_format or config.get("input_format", "auto"),
        summary_only=args.summary_only,
    )
    effective_config = {**config, "input_format": result.get("input_format", args.input_format or config.get("input_format", "auto"))}
    result.update({"command": "logs parse", "mode": "offline", "config": _effective_payload(effective_config)})
    return result


def _handle_traces_query(args: argparse.Namespace) -> dict[str, object]:
    config = _resolve(args)
    project = args.project or config.get("project")
    if project is None:
        raise CliError("project is required (pass --project or configure project)", code="missing_project")
    query = build_trace_query(
        project,
        cluster=args.cluster or config.get("cluster"),
        service=args.service or config.get("service"),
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
        critical_path=args.critical_path,
    )
    return {"command": "traces query", "mode": "offline", "project": project, "query": query, "config": _effective_payload(config)}


def _emit(payload: object) -> bool:
    """Emit bounded machine-readable JSON.

    ``parse_export`` bounds its compact payload, while this function adds the
    command envelope and pretty-print indentation.  Measure the exact bytes
    and node count that will be written so the public CLI cannot turn a
    bounded parser result into an oversized stdout response.  Oversized
    success payloads fail closed with a small structured error and a non-zero
    status from ``main``.
    """

    def encode(value: object, *, indent: int | None = 2) -> tuple[str, int, int]:
        rendered = json.dumps(value, ensure_ascii=True, allow_nan=False, indent=indent, sort_keys=True)
        # ``print`` below appends one newline; include it in the hard byte
        # budget so measured bytes equal bytes written to stdout.
        return rendered, len(rendered.encode("ascii")) + 1, _parser._json_node_count(value)

    try:
        rendered, output_bytes, output_nodes = encode(payload)
    except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
        rendered = ""
        output_bytes = _parser.MAX_OUTPUT_BYTES + 1
        output_nodes = _parser.MAX_OUTPUT_NODES + 1

    if output_bytes > _parser.MAX_OUTPUT_BYTES or output_nodes > _parser.MAX_OUTPUT_NODES:
        code = "output_too_large" if output_bytes > _parser.MAX_OUTPUT_BYTES else "output_too_complex"
        fallback: dict[str, object] = {
            "ok": False,
            "schema_version": SCHEMA_VERSION,
            "tool_version": __version__,
            "warnings": [],
            "error_code": code,
            "error": (
                f"output exceeds {_parser.MAX_OUTPUT_BYTES} bytes"
                if code == "output_too_large"
                else f"output exceeds {_parser.MAX_OUTPUT_NODES} JSON nodes"
            ),
        }
        try:
            rendered, fallback_bytes, fallback_nodes = encode(fallback)
        except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
            rendered, fallback_bytes, fallback_nodes = "", 0, 0
        # A test or embedding may deliberately set an impossibly small cap.
        # Compact the error once before giving up; never write bytes over the
        # configured limit.
        if fallback_bytes > _parser.MAX_OUTPUT_BYTES or fallback_nodes > _parser.MAX_OUTPUT_NODES:
            try:
                rendered, fallback_bytes, fallback_nodes = encode(fallback, indent=None)
            except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
                rendered, fallback_bytes, fallback_nodes = "", 0, 0
        if fallback_bytes > _parser.MAX_OUTPUT_BYTES or fallback_nodes > _parser.MAX_OUTPUT_NODES:
            return False
        try:
            print(rendered)
        except BrokenPipeError:  # pragma: no cover - shell pipeline dependent
            try:
                sys.stdout.close()
            finally:
                return True
        return False

    try:
        print(rendered)
    except BrokenPipeError:  # pragma: no cover - shell pipeline dependent
        try:
            sys.stdout.close()
        finally:
            return True
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""

    try:
        args = build_parser().parse_args(argv)
        handler = getattr(args, "handler", None)
        if handler is None:
            raise CliError("a command is required")
        payload = handler(args)
        emitted = _emit({"ok": True, "schema_version": SCHEMA_VERSION, "tool_version": __version__, "warnings": [], **payload})
        return 0 if emitted else 2
    except (CliError, SelectorError, ConfigError, ExportError, ValueError, RecursionError) as exc:
        code = getattr(exc, "code", "cli_error")
        _emit({"ok": False, "schema_version": SCHEMA_VERSION, "tool_version": __version__, "warnings": [], "error_code": code, "error": str(exc)})
        return 2
    except KeyboardInterrupt:
        _emit({"ok": False, "schema_version": SCHEMA_VERSION, "tool_version": __version__, "warnings": [], "error_code": "interrupted", "error": "interrupted"})
        return 130


__all__ = ["CAPABILITIES", "build_parser", "main"]
