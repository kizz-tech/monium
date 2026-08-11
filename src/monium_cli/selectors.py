"""Pure builders for Monium Logs and Traces selectors.

The builders intentionally do not contact Monium.  They only validate values,
escape selector literals, and construct stable query strings and URLs that can
be pasted into a browser or consumed by automation.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Iterable, Sequence


class SelectorError(ValueError):
    """Raised when a selector value cannot be represented safely."""


_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$")
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]{0,127}$")
_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$")
_NUMBER_RE = re.compile(r"^-?(?:\d+\.?\d*|\d*\.\d+)$")
_DURATION_RE = re.compile(r"^(?:\d+\.?\d*|\d*\.\d+)(?:ns|us|µs|ms|s|m|h)$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

DEFAULT_LOG_COLUMNS = ("level", "time", "message", "host")
LOG_TABS = frozenset(("logs", "errors", "aggregates"))


def _text(value: object, name: str, *, max_length: int = 512, allow_empty: bool = False) -> str:
    if value is None:
        if allow_empty:
            return ""
        raise SelectorError(f"{name} is required")
    result = str(value).strip()
    if not result and not allow_empty:
        raise SelectorError(f"{name} must not be empty")
    if len(result) > max_length:
        raise SelectorError(f"{name} is too long (maximum {max_length} characters)")
    if _CONTROL_RE.search(result):
        raise SelectorError(f"{name} contains a control character")
    return result


def validate_project(project: object) -> str:
    """Validate a project/scope identifier used in a URL path and selector."""

    value = _text(project, "project", max_length=200)
    if not _PROJECT_RE.fullmatch(value):
        raise SelectorError(
            "project must contain only letters, numbers, '.', '_', ':', and '-'; "
            "pass the Monium scope identifier exactly as shown in the UI"
        )
    return value


def validate_key(key: object, name: str = "field name") -> str:
    value = _text(key, name, max_length=128)
    if not _KEY_RE.fullmatch(value):
        raise SelectorError(
            f"{name} must start with a letter or underscore and contain only "
            "letters, numbers, '_', '.', ':', and '-'"
        )
    return value


def validate_value(value: object, name: str = "value", *, max_length: int = 512) -> str:
    return _text(value, name, max_length=max_length)


def validate_duration(value: object, name: str = "duration") -> str:
    text = validate_value(value, name, max_length=64)
    if not _DURATION_RE.fullmatch(text):
        raise SelectorError(f"{name} must be a non-negative duration such as 500ms, 2s, or 1.5m")
    return text


def quote_log_value(value: object) -> str:
    """Return a Monium log-selector string literal.

    Only a small, explicit escape set is used.  The input is validated before
    this function is called, so selector punctuation in a value cannot escape
    its quoted literal.
    """

    text = validate_value(value)
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _render_selector_value(value: object, *, raw: bool = False) -> str:
    text = validate_value(value)
    if raw:
        if not _TOKEN_RE.fullmatch(text):
            raise SelectorError("raw selector values must be simple tokens")
        return text
    return quote_log_value(text)


def parse_key_value(item: str, option: str = "--field") -> tuple[str, str]:
    """Parse and validate an explicit ``KEY=VALUE`` filter."""

    if "=" not in item:
        raise SelectorError(f"{option} expects KEY=VALUE")
    key, value = item.split("=", 1)
    return validate_key(key.strip(), f"{option} key"), validate_value(value.strip(), f"{option} value")


def _append_selector(
    selectors: list[tuple[str, str, str, bool]],
    key: str,
    value: object,
    *,
    operator: str = "==",
    raw: bool = False,
) -> None:
    if value is None or value == "":
        return
    if operator not in {"=", "==", "!=", ">=", "<=", "=*", "=~"}:
        raise SelectorError(f"unsupported selector operator: {operator}")
    selectors.append((validate_key(key), operator, validate_value(value), raw))


def build_log_selector(
    project: object,
    service: object,
    *,
    cluster: object | None = None,
    host: object | None = None,
    level: object | None = None,
    min_level: object | None = None,
    contains: object | None = None,
    message: object | None = None,
    path: object | None = None,
    status_code: object | None = None,
    trace_id: object | None = None,
    span_id: object | None = None,
    fields: Iterable[tuple[str, str]] | None = None,
    contains_fields: Iterable[tuple[str, str]] | None = None,
) -> str:
    """Build a deterministic Logs selector.

    ``contains`` and ``message`` are aliases.  ``fields`` and
    ``contains_fields`` are already split ``KEY=VALUE`` pairs; use
    :func:`parse_key_value` for command-line values.
    """

    project_value = validate_project(project)
    service_value = validate_value(service, "service")
    if contains is not None and message is not None:
        raise SelectorError("pass only one of contains and message")
    message_value = contains if contains is not None else message

    selectors: list[tuple[str, str, str, bool]] = []
    _append_selector(selectors, "project", project_value, operator="==")
    _append_selector(selectors, "cluster", cluster, operator="==")
    _append_selector(selectors, "service", service_value, operator="==")
    _append_selector(selectors, "host", host, operator="==")
    if level is not None:
        level_value = validate_value(level, "level", max_length=64).upper()
        _append_selector(selectors, "level", level_value, operator="==", raw=True)
    if min_level is not None:
        min_level_value = validate_value(min_level, "min-level", max_length=64).upper()
        _append_selector(selectors, "level", min_level_value, operator=">=", raw=True)
    if message_value is not None:
        _append_selector(selectors, "message", message_value, operator="=*")
    if path is not None:
        _append_selector(selectors, "meta.RequestPath", path, operator="=*")
    if status_code is not None:
        status = str(status_code).strip()
        if not re.fullmatch(r"\d{3}", status):
            raise SelectorError("status-code must be a three-digit HTTP status")
        _append_selector(selectors, "meta.StatusCode", status, raw=True)
    _append_selector(selectors, "trace.id", trace_id, operator="==")
    _append_selector(selectors, "span.id", span_id, operator="==")
    for key, value in fields or ():
        _append_selector(selectors, key, value, operator="==")
    for key, value in contains_fields or ():
        _append_selector(selectors, key, value, operator="=*")

    rendered = []
    for key, operator, value, raw in selectors:
        rendered.append(f"{key}{operator}{_render_selector_value(value, raw=raw)}")
    return "{ " + ", ".join(rendered) + " }"


def build_logs_url(
    project: object,
    query: object,
    *,
    from_time: object = "now-1h",
    to_time: object = "now",
    columns: Sequence[object] = DEFAULT_LOG_COLUMNS,
    tab: str = "logs",
    base_url: str = "https://monium.yandex.cloud",
) -> str:
    """Build the stable Log Explorer URL used by ``logs url``."""

    project_value = validate_project(project)
    query_value = validate_value(query, "query", max_length=20_000)
    from_value = validate_value(from_time, "from-time", max_length=128)
    to_value = validate_value(to_time, "to-time", max_length=128)
    if tab not in LOG_TABS:
        raise SelectorError(f"tab must be one of: {', '.join(sorted(LOG_TABS))}")
    if not columns:
        raise SelectorError("at least one column is required")
    normalized_columns = []
    for column in columns:
        normalized_columns.append(validate_key(column, "column"))

    base = str(base_url).rstrip("/")
    if not re.fullmatch(r"https://[^/?#]+", base):
        raise SelectorError("base URL must be an HTTPS origin")
    params = {
        "query": query_value,
        "from": from_value,
        "to": to_value,
        "columns": ",".join(normalized_columns),
        "tab": tab,
    }
    path_project = urllib.parse.quote(project_value, safe="")
    return f"{base}/projects/{path_project}/logs?{urllib.parse.urlencode(params)}"


def _trace_literal(value: object) -> str:
    text = validate_value(value)
    if text in {"true", "false"} or _NUMBER_RE.fullmatch(text) or _DURATION_RE.fullmatch(text):
        return text
    return quote_log_value(text)


def build_trace_query(
    project: object,
    *,
    service: object | None = None,
    cluster: object | None = None,
    trace_id: object | None = None,
    span_id: object | None = None,
    operation: object | None = None,
    span_name: object | None = None,
    span_kind: object | None = None,
    span_status: object | None = None,
    error_only: bool = False,
    min_duration: object | None = None,
    max_duration: object | None = None,
    attributes: Iterable[tuple[str, str]] | None = None,
    attributes_not: Iterable[tuple[str, str]] | None = None,
    attributes_regex: Iterable[tuple[str, str]] | None = None,
) -> str:
    """Build a deterministic Traces query in Monium's selector syntax."""

    project_value = validate_project(project)
    if operation is not None and span_name is not None:
        raise SelectorError("pass only one of operation and span-name")
    operation_value = operation if operation is not None else span_name
    clauses: list[tuple[str, str, str]] = [("project", "==", project_value)]
    for key, value in (
        ("cluster", cluster),
        ("service", service),
        ("trace.id", trace_id),
        ("span.id", span_id),
        ("span.name", operation_value),
        ("span.kind", span_kind),
        ("span.status", span_status),
    ):
        if value is not None and value != "":
            clauses.append((key, "==", validate_value(value, key)))
    if error_only and span_status is None:
        clauses.append(("span.status", "==", "ERROR"))
    if min_duration is not None:
        clauses.append(("span.duration", ">=", validate_duration(min_duration, "min-duration")))
    if max_duration is not None:
        clauses.append(("span.duration", "<=", validate_duration(max_duration, "max-duration")))
    for key, value in attributes or ():
        clauses.append((validate_key(key, "attribute key"), "==", validate_value(value, "attribute value")))
    for key, value in attributes_not or ():
        clauses.append((validate_key(key, "attribute key"), "!=", validate_value(value, "attribute value")))
    for key, value in attributes_regex or ():
        clauses.append((validate_key(key, "attribute key"), "=~", validate_value(value, "attribute value")))

    rendered = [f"{key}{operator}{_trace_literal(value)}" for key, operator, value in clauses]
    return "{ " + ", ".join(rendered) + " }"


__all__ = [
    "DEFAULT_LOG_COLUMNS",
    "LOG_TABS",
    "SelectorError",
    "build_log_selector",
    "build_logs_url",
    "build_trace_query",
    "parse_key_value",
    "quote_log_value",
    "validate_key",
    "validate_project",
    "validate_duration",
    "validate_value",
]
