"""Offline, typed builders for Monium Logs and Traces selectors.

This module deliberately contains no network or authentication code.  The
public builders validate a small selector IR and render deterministic strings
which can be copied into the (volatile) Monium web UI.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from collections.abc import Iterable, Sequence


class SelectorError(ValueError):
    """Raised when a selector value cannot be represented safely."""


_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$")
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]{0,127}$")
_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$")
_NUMBER_RE = re.compile(r"^-?(?:\d+(?:\.\d*)?|\.\d+)$")
# The unified duration grammar accepts microseconds (``us``), milliseconds,
# seconds, minutes, and hours.  Nanoseconds, the micro sign, and days are not
# accepted by the selector grammar used by this tool.
_DURATION_RE = re.compile(r"^(?:\d+(?:\.\d*)?|\.\d+)(?:us|ms|s|m|h)$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

DEFAULT_LOG_COLUMNS = ("level", "time", "message", "host")
LOG_TABS = frozenset(("logs", "errors", "aggregates"))
ALLOWED_OPERATORS = frozenset(("=", "==", "!=", "=*", "=~", ">", ">=", "<", "<="))

# These fields are rendered by the typed selector arguments above.  Generic
# filters must not be able to add a second clause for them: duplicate clauses
# would make the meaning of a scope/target selector depend on provider-specific
# precedence rules instead of the CLI's explicit arguments.
_LOG_RESERVED_GENERIC_FIELDS = frozenset(
    ("project", "cluster", "service", "log_group_id", "trace.id", "span.id")
)
_TRACE_RESERVED_ATTRIBUTE_FIELDS = frozenset(
    (
        "project",
        "cluster",
        "service",
        "trace.id",
        "span.id",
        "span.name",
        "span.kind",
        "span.status",
        "span.duration",
        "span.critical_path",
    )
)
_RESERVED_SELECTOR_ERROR = "generic filters cannot target first-class selector field"


@dataclass(frozen=True)
class SelectorClause:
    """A typed, validated selector clause.

    ``value_type`` controls literal rendering.  In particular, trace IDs and
    statuses are always strings even when their spelling looks numeric or
    boolean; only values explicitly marked ``number`` or ``duration`` are
    rendered without quotes.
    """

    field: str
    operator: str
    value: str
    value_type: str = "string"

    def __post_init__(self) -> None:
        validate_key(self.field, "selector field")
        if self.operator not in ALLOWED_OPERATORS:
            raise SelectorError(f"unsupported selector operator: {self.operator}")
        validate_value(self.value, "selector value")
        if self.value_type not in {"string", "token", "number", "duration", "glob", "regex"}:
            raise SelectorError(f"unsupported selector value type: {self.value_type}")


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
        raise SelectorError(f"{name} must be a non-negative duration such as 150us, 500ms, 2s, or 1.5m")
    return text


def validate_number(value: object, name: str = "number") -> str:
    text = validate_value(value, name, max_length=64)
    if not _NUMBER_RE.fullmatch(text):
        raise SelectorError(f"{name} must be a decimal number")
    return text


def quote_log_value(value: object) -> str:
    text = validate_value(value)
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _render_literal(value: object, *, value_type: str = "string") -> str:
    text = validate_value(value)
    if value_type in {"number", "duration", "token"}:
        if value_type == "number":
            return validate_number(text)
        if value_type == "duration":
            return validate_duration(text)
        if not _TOKEN_RE.fullmatch(text):
            raise SelectorError("token selector values must be simple identifiers")
        return text
    return quote_log_value(text)


def parse_key_value(item: str, option: str = "--field") -> tuple[str, str]:
    """Parse an explicit ``KEY=VALUE`` pair without interpreting operators."""

    if not isinstance(item, str) or "=" not in item:
        raise SelectorError(f"{option} expects KEY=VALUE")
    key, value = item.split("=", 1)
    return validate_key(key.strip(), f"{option} key"), validate_value(value.strip(), f"{option} value")


def parse_clause(item: str, option: str = "--clause") -> SelectorClause:
    """Parse a documented ``FIELD OP VALUE`` clause.

    This parser is intentionally strict and only accepts one of the known
    operators.  Values are always strings; callers that need numeric or
    duration semantics should use the typed flags/builders below.
    """

    if not isinstance(item, str):
        raise SelectorError(f"{option} expects FIELD OP VALUE")
    match = re.fullmatch(r"\s*([^\s]+)\s*(==|!=|>=|<=|=\*|=~|=|>|<)\s*(.+?)\s*", item)
    if not match:
        raise SelectorError(f"{option} expects FIELD OP VALUE using a supported operator")
    key, operator, value = match.groups()
    return SelectorClause(validate_key(key, f"{option} field"), operator, validate_value(value, f"{option} value"))


def _clause(field: object, value: object, operator: str, *, value_type: str = "string") -> SelectorClause:
    return SelectorClause(validate_key(field), operator, validate_value(value), value_type)


def _render_clauses(clauses: Iterable[SelectorClause]) -> str:
    rendered = [f"{c.field}{c.operator}{_render_literal(c.value, value_type=c.value_type)}" for c in clauses]
    return "{ " + ", ".join(rendered) + " }"


def _validate_generic_field(field: object, *, family: str, reserved: frozenset[str]) -> str:
    """Validate a generic field and reject first-class selector overrides.

    ``family`` is included in the validation context so malformed keys retain
    useful diagnostics, while reserved-field failures intentionally share one
    stable error contract across Logs and Traces generic filter families.
    """

    key = validate_key(field, f"{family} field")
    if key in reserved:
        raise SelectorError(f"{_RESERVED_SELECTOR_ERROR}: {key}")
    return key


def _validate_contains_field(field: object) -> str:
    key = _validate_generic_field(field, family="contains", reserved=_LOG_RESERVED_GENERIC_FIELDS)
    if key != "message" and not (key.startswith("meta.") and len(key) > len("meta.")):
        raise SelectorError("contains filters are only allowed on message or meta.* fields")
    return key


def build_log_selector(
    project: object | None,
    service: object | None = None,
    *,
    cluster: object | None = None,
    host: object | None = None,
    level: object | None = None,
    min_level: object | None = None,
    contains: object | None = None,
    message: object | None = None,
    trace_id: object | None = None,
    span_id: object | None = None,
    log_group_id: object | None = None,
    fields: Iterable[tuple[str, str]] | None = None,
    contains_fields: Iterable[tuple[str, str]] | None = None,
    glob_fields: Iterable[tuple[str, str]] | None = None,
    regex_fields: Iterable[tuple[str, str]] | None = None,
    numeric_fields: Iterable[tuple[str, str, object]] | None = None,
    clauses: Iterable[SelectorClause] | None = None,
) -> str:
    """Build a deterministic Logs selector from typed generic clauses.

    A Logs query accepts project+service, a log-group ID alone, or a trace ID
    alone.  ``logs url`` separately requires project for its UI route.  There
    are intentionally no domain-specific request-path or status-code
    shortcuts; use typed generic field filters when those fields exist in an
    export.
    """

    project_value = None if project is None else validate_project(project)
    service_value = None if service is None else validate_value(service, "service")
    group_value = None if log_group_id is None else validate_value(log_group_id, "log-group-id")
    trace_value = None if trace_id is None else validate_value(trace_id, "trace-id")
    if contains is not None and message is not None:
        raise SelectorError("pass only one of contains and message")
    message_value = contains if contains is not None else message
    if level is not None and min_level is not None:
        raise SelectorError("--level and --min-level cannot be used together")
    if group_value is None and trace_value is None and (project_value is None or service_value is None):
        raise SelectorError("logs query requires project plus service, log-group-id, or trace-id")

    result: list[SelectorClause] = []
    if project_value is not None:
        result.append(_clause("project", project_value, "=="))
    if cluster is not None:
        result.append(_clause("cluster", cluster, "=="))
    if service_value is not None:
        result.append(_clause("service", service_value, "=="))
    if group_value is not None:
        result.append(_clause("log_group_id", group_value, "=="))
    if host is not None:
        result.append(_clause("host", host, "=="))
    if level is not None:
        result.append(_clause("level", validate_value(level, "level", max_length=64).upper(), "==", value_type="token"))
    if min_level is not None:
        result.append(_clause("level", validate_value(min_level, "min-level", max_length=64).upper(), ">=", value_type="token"))
    if message_value is not None:
        result.append(_clause("message", message_value, "=*", value_type="glob"))
    if trace_value is not None:
        result.append(_clause("trace.id", trace_value, "=="))
    if span_id is not None:
        result.append(_clause("span.id", span_id, "=="))
    for key, value in fields or ():
        result.append(
            _clause(
                _validate_generic_field(key, family="exact", reserved=_LOG_RESERVED_GENERIC_FIELDS),
                value,
                "==",
            )
        )
    for key, value in contains_fields or ():
        result.append(_clause(_validate_contains_field(key), value, "=*", value_type="glob"))
    for key, value in glob_fields or ():
        result.append(
            _clause(
                _validate_generic_field(key, family="glob", reserved=_LOG_RESERVED_GENERIC_FIELDS),
                value,
                "=",
                value_type="glob",
            )
        )
    for key, value in regex_fields or ():
        result.append(
            _clause(
                _validate_generic_field(key, family="regex", reserved=_LOG_RESERVED_GENERIC_FIELDS),
                value,
                "=~",
                value_type="regex",
            )
        )
    for key, operator, value in numeric_fields or ():
        validated_key = _validate_generic_field(key, family="numeric", reserved=_LOG_RESERVED_GENERIC_FIELDS)
        if operator not in {"=", "!=", ">", ">=", "<", "<="}:
            raise SelectorError("numeric filters support =, !=, >, >=, <, <=")
        result.append(
            _clause(
                validated_key,
                validate_number(value, "numeric value"),
                operator,
                value_type="number",
            )
        )
    for clause in clauses or ():
        _validate_generic_field(clause.field, family="clause", reserved=_LOG_RESERVED_GENERIC_FIELDS)
        result.append(clause)
    return _render_clauses(result)


def validate_https_origin(base_url: object) -> str:
    """Validate an HTTPS origin for the volatile UI adapter.

    Userinfo, whitespace/control characters, paths, queries, fragments, and
    malformed/out-of-range ports are rejected.  A trailing slash is tolerated
    and removed for deterministic output.
    """

    if base_url is None:
        raise SelectorError("base URL is required")
    raw_text = str(base_url)
    if raw_text != raw_text.strip():
        raise SelectorError("base URL must not contain whitespace or control characters")
    text = _text(raw_text, "base URL", max_length=512)
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise SelectorError("base URL must not contain whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise SelectorError("base URL must be an HTTPS origin") from exc
    if parsed.scheme.lower() != "https":
        raise SelectorError("base URL must be an HTTPS origin")
    if parsed.username is not None or parsed.password is not None:
        raise SelectorError("base URL must not contain userinfo")
    if not parsed.hostname:
        raise SelectorError("base URL must include a hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise SelectorError("base URL has an invalid port") from exc
    if parsed.netloc.endswith(":") or port is not None and not (1 <= port <= 65535):
        raise SelectorError("base URL has an invalid port")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise SelectorError("base URL must be an origin without path, query, or fragment")
    # Preserve IPv6 brackets and explicit port while canonicalising a trailing
    # slash.  urlsplit's netloc is safe after the checks above.
    return f"https://{parsed.netloc}"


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
    project_value = validate_project(project)
    query_value = validate_value(query, "query", max_length=20_000)
    from_value = validate_value(from_time, "from-time", max_length=128)
    to_value = validate_value(to_time, "to-time", max_length=128)
    if tab not in LOG_TABS:
        raise SelectorError(f"tab must be one of: {', '.join(sorted(LOG_TABS))}")
    if not columns:
        raise SelectorError("at least one column is required")
    normalized_columns = [validate_key(column, "column") for column in columns]
    base = validate_https_origin(base_url)
    params = {
        "query": query_value,
        "from": from_value,
        "to": to_value,
        "columns": ",".join(normalized_columns),
        "tab": tab,
    }
    path_project = urllib.parse.quote(project_value, safe="")
    return f"{base}/projects/{path_project}/logs?{urllib.parse.urlencode(params)}"


def _trace_string(value: object, name: str) -> str:
    return validate_value(value, name)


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
    critical_path: object | None = None,
) -> str:
    project_value = validate_project(project)
    if operation is not None and span_name is not None:
        raise SelectorError("pass only one of operation and span-name")
    operation_value = operation if operation is not None else span_name
    if error_only and span_status is not None and str(span_status).upper() != "ERROR":
        raise SelectorError("--error-only conflicts with a non-ERROR --span-status")
    clauses: list[SelectorClause] = [_clause("project", project_value, "==")]
    # Trace semantic positions are strings.  This prevents IDs such as 123,
    # booleans, and duration-looking values from becoming unquoted literals.
    for key, value, operator in (
        ("cluster", cluster, "=="),
        ("service", service, "=="),
        ("trace.id", trace_id, "=="),
        ("span.id", span_id, "="),
        ("span.name", operation_value, "=="),
        ("span.kind", span_kind, "=="),
        ("span.status", span_status, "="),
    ):
        if value is not None and value != "":
            clauses.append(_clause(key, _trace_string(value, key), operator))
    if error_only and span_status is None:
        clauses.append(_clause("span.status", "ERROR", "="))
    if min_duration is not None:
        clauses.append(_clause("span.duration", validate_duration(min_duration, "min-duration"), ">=", value_type="duration"))
    if max_duration is not None:
        clauses.append(_clause("span.duration", validate_duration(max_duration, "max-duration"), "<=", value_type="duration"))
    if critical_path:
        state = "PRESENT" if critical_path is True else validate_value(critical_path, "critical-path", max_length=16).upper()
        if state not in {"PRESENT", "ABSENT"}:
            raise SelectorError("critical-path must be PRESENT or ABSENT")
        clauses.append(_clause("span.critical_path", state, "="))
    for key, value in attributes or ():
        clauses.append(
            _clause(
                _validate_generic_field(key, family="attribute", reserved=_TRACE_RESERVED_ATTRIBUTE_FIELDS),
                validate_value(value, "attribute value"),
                "=",
            )
        )
    for key, value in attributes_not or ():
        clauses.append(
            _clause(
                _validate_generic_field(key, family="attribute-not", reserved=_TRACE_RESERVED_ATTRIBUTE_FIELDS),
                validate_value(value, "attribute value"),
                "!=",
            )
        )
    for key, value in attributes_regex or ():
        clauses.append(
            _clause(
                _validate_generic_field(key, family="attribute-regex", reserved=_TRACE_RESERVED_ATTRIBUTE_FIELDS),
                validate_value(value, "attribute value"),
                "=~",
                value_type="regex",
            )
        )
    return _render_clauses(clauses)


__all__ = [
    "ALLOWED_OPERATORS",
    "DEFAULT_LOG_COLUMNS",
    "LOG_TABS",
    "SelectorClause",
    "SelectorError",
    "build_log_selector",
    "build_logs_url",
    "build_trace_query",
    "parse_clause",
    "parse_key_value",
    "quote_log_value",
    "validate_duration",
    "validate_https_origin",
    "validate_key",
    "validate_number",
    "validate_project",
    "validate_value",
]
