"""Offline readers and normalisation for neutral log/telemetry exports.

The parser has no Monium client and never opens a network connection.  It
supports explicit NDJSON, JSON, CSV, and text readers plus a conservative
``auto`` mode.  Only documented OpenTelemetry envelope keys are expanded;
ordinary record fields named ``data``, ``payload``, ``logs``, ``records``,
``items``, or ``value`` remain fields unless they are an unambiguous neutral
records envelope.
"""

from __future__ import annotations

import csv
import datetime as _dt
import json
import math
import re
import sys
import threading
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, BinaryIO


class ExportError(ValueError):
    """Raised when an export cannot be read or contains malformed data."""

    def __init__(self, message: str, *, code: str = "export_error", line: int | None = None, byte: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.line = line
        self.byte = byte


MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_DEPTH = 100
MAX_INTEGER_DIGITS = 100
MAX_SUMMARY_CARDINALITY = 10_000
MAX_FIELDS = 2_000
# ``parse_export`` returns a Python object, but callers normally serialise it
# as JSON immediately.  Keep both budgets deterministic and enforce them
# before returning so a small input cannot amplify into an unbounded result
# (for example, a shared resource attribute copied onto every returned row).
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_NODES = 1_000_000
_CSV_FIELD_LIMIT_LOCK = threading.Lock()

_MISSING = object()
_CANONICAL_MARKERS = {
    "time", "timestamp", "observedtimestamp", "observedtime", "timeunixnano",
    "observedtimeunixnano", "severity", "severitytext", "severitynumber", "level",
    "body", "message", "msg", "text", "traceid", "trace_id", "spanid", "span_id",
}
_KNOWN_RECORD_KEYS = {
    "time", "timestamp", "observedtimestamp", "observedtime", "starttime", "timeunixnano",
    "observedtimeunixnano", "level", "severity", "severitytext", "severitynumber", "body",
    "message", "msg", "text", "service", "servicename", "cluster", "clustername",
    "traceid", "trace_id", "traceid", "spanid", "span_id", "operation", "operationname",
    "spankind", "spanstatus", "statuscode", "status_code", "requestpath", "request_path",
    "attributes", "meta", "labels", "resourceattributes", "scopeattributes", "resource", "scope",
}
_SEVERITY_NUMBERS = {
    **{number: "TRACE" for number in range(1, 5)},
    **{number: "DEBUG" for number in range(5, 9)},
    **{number: "INFO" for number in range(9, 13)},
    **{number: "WARN" for number in range(13, 17)},
    **{number: "ERROR" for number in range(17, 21)},
    **{number: "FATAL" for number in range(21, 25)},
}
_OTLP_CONTAINERS = {"resourcelogs", "scopelogs", "logrecords"}
# ``records`` is the sole neutral envelope name.  Other generic names are
# always fields unless they are one of the documented OTLP containers above.
_NEUTRAL_CONTAINER_KEYS = {"records"}


def _key_name(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON number {value} is not allowed")


def _parse_int(value: str) -> int:
    digits = value.lstrip("+-")
    if len(digits) > MAX_INTEGER_DIGITS:
        raise ValueError("integer is too large")
    return int(value)


def _parse_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("non-finite JSON number is not allowed")
    return parsed


def _decode_json(text: str, *, line: int | None = None, byte: int | None = None) -> Any:
    try:
        value = json.loads(text, parse_constant=_reject_constant, parse_int=_parse_int, parse_float=_parse_float)
        _check_depth(value)
        return value
    except json.JSONDecodeError as exc:
        # JSONDecodeError lineno/colno are character positions.  Include the
        # byte offset when available; line input is normally one NDJSON line.
        err_line = (line or 1) + exc.lineno - 1
        err_byte = (byte or 0) + len(text[: exc.pos].encode("utf-8", "replace"))
        raise ExportError(f"invalid JSON on line {err_line} byte {err_byte}: {exc.msg}", code="invalid_json", line=err_line, byte=err_byte) from exc
    except (ValueError, RecursionError, OverflowError) as exc:
        raise ExportError(f"invalid JSON near line {line or 1}: {exc}", code="invalid_json", line=line, byte=byte) from exc


def _check_depth(value: Any, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise ValueError(f"nested value exceeds maximum depth {MAX_DEPTH}")
    if isinstance(value, Mapping):
        for key, child in value.items():
            _check_depth(key, depth + 1)
            _check_depth(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _check_depth(child, depth + 1)


def _anyvalue(value: Any) -> Any:
    """Unwrap OpenTelemetry AnyValue scalar/array/kvlist forms."""

    if isinstance(value, Mapping):
        normalized = {_key_name(k): k for k in value}
        scalar_keys = (
            "stringvalue", "intvalue", "doublevalue", "boolvalue", "bytesvalue",
            "arrayvalue", "kvlistvalue",
        )
        for key in scalar_keys:
            original = normalized.get(key)
            if original is not None:
                nested = value[original]
                if key == "arrayvalue":
                    if isinstance(nested, Mapping):
                        nested = next((v for k, v in nested.items() if _key_name(k) == "values"), nested)
                    return [_anyvalue(item) for item in (nested if isinstance(nested, list) else [nested])]
                if key == "kvlistvalue":
                    if isinstance(nested, Mapping):
                        nested = next((v for k, v in nested.items() if _key_name(k) == "values"), nested)
                    result: dict[str, Any] = {}
                    if isinstance(nested, list):
                        for item in nested:
                            if isinstance(item, Mapping):
                                key_value = _mapping_value(item, ("key", "name"))
                                val_value = _mapping_value(item, ("value", "val"))
                                if key_value is not _MISSING:
                                    result[str(_anyvalue(key_value))] = _anyvalue(val_value if val_value is not _MISSING else item)
                    elif isinstance(nested, Mapping):
                        result = {str(k): _anyvalue(v) for k, v in nested.items()}
                    return result
                return _anyvalue(nested)
        # ``{"value": ...}`` is a common neutral wrapper, but only unwrap it
        # when it is the sole key so ordinary record fields stay intact.
        if len(value) == 1 and "value" in value:
            return _anyvalue(value["value"])
        return {str(k): _anyvalue(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_anyvalue(item) for item in value]
    return value


def _scalar(value: Any) -> Any:
    value = _anyvalue(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return value


def _preserve(value: Any) -> Any:
    """Copy an unknown field without interpreting it as an AnyValue envelope."""

    if isinstance(value, Mapping):
        return {str(key): _preserve(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_preserve(item) for item in value]
    return value


def _json_node_count(value: Any) -> int:
    """Return a deterministic JSON node count for an output value.

    Object keys count as nodes as well as their values.  Counting keys is
    intentionally conservative: it bounds the concrete JSON representation,
    not only the Python container count, and therefore remains safe for
    large unknown-field maps.
    """

    if isinstance(value, Mapping):
        return 1 + sum(1 + _json_node_count(child) for child in value.values())
    if isinstance(value, list):
        return 1 + sum(_json_node_count(child) for child in value)
    return 1


def _json_size(value: Any) -> tuple[int, int]:
    """Return canonical UTF-8 JSON bytes and node count for ``value``."""

    try:
        encoded = json.dumps(
            value,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")
        return len(encoded), _json_node_count(value)
    except (TypeError, ValueError, UnicodeError, OverflowError, RecursionError) as exc:
        raise ExportError("output cannot be represented as bounded JSON", code="output_invalid") from exc


def _mapping_value(mapping: Mapping[str, Any], aliases: Iterable[str]) -> Any:
    wanted = {_key_name(alias) for alias in aliases}
    for key, value in mapping.items():
        if _key_name(key) in wanted:
            return value
    return _MISSING


def _attribute_items(value: Any) -> Iterator[tuple[str, Any]]:
    value = _anyvalue(value)
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key), _scalar(item)
    elif isinstance(value, list):
        for item in value:
            if not isinstance(item, Mapping):
                continue
            key = _mapping_value(item, ("key", "name", "attribute", "field"))
            if key is _MISSING:
                continue
            nested = _mapping_value(item, ("value", "val"))
            yield str(_anyvalue(key)), _scalar(nested if nested is not _MISSING else item)


def _collect_attributes(record: Mapping[str, Any]) -> dict[str, Any]:
    attrs: dict[str, Any] = {}
    for key, value in record.items():
        normalized = _key_name(key)
        if normalized in {"attributes", "meta", "labels", "resourceattributes", "scopeattributes"}:
            attrs.update(_attribute_items(value))
        elif normalized in {"resource", "scope"} and isinstance(value, Mapping):
            nested = _mapping_value(value, ("attributes", "resource.attributes", "resourceAttributes", "scope.attributes", "scopeAttributes"))
            if nested is not _MISSING:
                attrs.update(_attribute_items(nested))
    return attrs


def _direct_or_attribute(record: Mapping[str, Any], attrs: Mapping[str, Any], aliases: Iterable[str]) -> Any:
    direct = _mapping_value(record, aliases)
    if direct is not _MISSING:
        return _scalar(direct)
    wanted = {_key_name(alias) for alias in aliases}
    for key, value in attrs.items():
        if _key_name(key) in wanted:
            return _scalar(value)
    return None


def _has_marker(record: Mapping[str, Any]) -> bool:
    return any(_key_name(key) in _CANONICAL_MARKERS for key in record)


def _looks_record(value: Any) -> bool:
    return isinstance(value, Mapping) and _has_marker(value)


def _iter_candidates(value: Any, inherited: Mapping[str, Any] | None = None, *, depth: int = 0) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Flatten only explicit OTLP or unambiguous neutral envelopes."""

    if depth > MAX_DEPTH:
        raise ExportError(f"nested value exceeds maximum depth {MAX_DEPTH}", code="input_too_deep")
    if isinstance(value, list):
        for item in value:
            yield from _iter_candidates(item, inherited, depth=depth + 1)
        return
    if not isinstance(value, Mapping):
        raise ExportError("each input value must be an object or an array of objects", code="record_shape")
    parent_attrs = dict(inherited or {})
    parent_attrs.update(_collect_attributes(value))
    expanded = False
    for key, child in value.items():
        normalized = _key_name(key)
        if normalized in _OTLP_CONTAINERS and isinstance(child, (Mapping, list)):
            expanded = True
            yield from _iter_candidates(child, parent_attrs, depth=depth + 1)
        elif normalized in _NEUTRAL_CONTAINER_KEYS and not _has_marker(value) and isinstance(child, list) and (
            (child and all(_looks_record(item) for item in child)) or (not child and len(value) == 1)
        ):
            # A neutral records envelope is accepted only when its children
            # clearly look like records.  Generic ``records``/``items`` fields
            # are consequently preserved on ordinary records.
            expanded = True
            yield from _iter_candidates(child, parent_attrs, depth=depth + 1)
        elif normalized in {"record", "logrecord", "entry", "log"} and not _has_marker(value) and _looks_record(child):
            expanded = True
            yield from _iter_candidates(child, parent_attrs, depth=depth + 1)
    if not expanded or _has_marker(value):
        yield value, parent_attrs


def _nanos_to_time(value: Any) -> Any:
    value = _scalar(value)
    if value is None:
        return None
    try:
        if isinstance(value, bool):
            return value
        nanos = int(value)
        if str(value).strip() != str(nanos):
            return str(value)
        dt = _dt.datetime.fromtimestamp(nanos / 1_000_000_000, tz=_dt.timezone.utc)
        return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)


def _record_time(record: Mapping[str, Any], attrs: Mapping[str, Any]) -> Any:
    for aliases in (
        ("time", "timestamp", "observedTimestamp", "observedTime", "startTime"),
        ("timeUnixNano",),
        ("observedTimeUnixNano",),
    ):
        value = _direct_or_attribute(record, attrs, aliases)
        if value is not None:
            return _nanos_to_time(value) if any("unixnano" in _key_name(alias) for alias in aliases) else value
    return None


def normalize_record(
    record: Mapping[str, Any],
    inherited_attributes: Mapping[str, Any] | None = None,
    *,
    line: int | None = None,
    byte: int | None = None,
    input_format: str | None = None,
) -> dict[str, Any]:
    """Convert one neutral/OTLP record to a stable JSON-compatible row."""

    attrs = dict(inherited_attributes or {})
    attrs.update(_collect_attributes(record))
    level = _direct_or_attribute(record, attrs, ("level", "severityText", "severity"))
    explicit_level = _mapping_value(record, ("level", "severityText"))
    severity_value = _mapping_value(record, ("severity",))
    if explicit_level is _MISSING and severity_value is not _MISSING:
        try:
            numeric_severity = int(_scalar(severity_value))
            if str(_scalar(severity_value)).strip() == str(numeric_severity):
                level = _SEVERITY_NUMBERS.get(numeric_severity, level)
        except (TypeError, ValueError, OverflowError):
            pass
    if level is None:
        number = _direct_or_attribute(record, attrs, ("severityNumber",))
        try:
            level = _SEVERITY_NUMBERS.get(int(number)) if number is not None else None
        except (TypeError, ValueError, OverflowError):
            level = None
    if level is not None:
        level = str(level).upper()
    row: dict[str, Any] = {
        "line": line,
        "time": _record_time(record, attrs),
        "level": level,
        "service": _direct_or_attribute(record, attrs, ("service", "service.name", "serviceName")),
        "cluster": _direct_or_attribute(record, attrs, ("cluster", "cluster.name", "clusterName", "k8s.cluster.name")),
        "message": _direct_or_attribute(record, attrs, ("message", "body", "msg", "text")),
        "operation": _direct_or_attribute(record, attrs, ("operation", "operationName", "span.name", "spanName")),
        "trace_id": _direct_or_attribute(record, attrs, ("trace_id", "traceId", "TraceId", "trace.id")),
        "span_id": _direct_or_attribute(record, attrs, ("span_id", "spanId", "SpanId", "span.id")),
        "status_code": _direct_or_attribute(record, attrs, ("status_code", "statusCode", "http.status_code", "httpStatusCode")),
        "request_path": _direct_or_attribute(record, attrs, ("request_path", "requestPath", "http.route", "url.path", "path")),
    }
    for field in ("time", "service", "cluster", "operation", "trace_id", "span_id", "request_path"):
        if row[field] is not None and not isinstance(row[field], str):
            row[field] = str(row[field])
    if row["message"] is not None and not isinstance(row["message"], str):
        row["message"] = str(row["message"])
    if isinstance(row["status_code"], float) and row["status_code"].is_integer():
        row["status_code"] = int(row["status_code"])

    unknown: dict[str, Any] = {}
    for key, value in record.items():
        if _key_name(key) not in _KNOWN_RECORD_KEYS:
            if len(unknown) >= MAX_FIELDS:
                raise ExportError(
                    f"record contains more than {MAX_FIELDS} unknown fields",
                    code="too_many_fields",
                    line=line,
                    byte=byte,
                )
            unknown[str(key)] = _preserve(value)
    if unknown:
        row["fields"] = dict(sorted(unknown.items(), key=lambda item: item[0]))
    if attrs:
        row["attributes"] = dict(sorted(attrs.items(), key=lambda item: item[0]))
    row["source"] = {"line": line, "byte": byte, "format": input_format}
    return row


def _matches(row: Mapping[str, Any], *, service: str | None, cluster: str | None, levels: set[str], contains: str | None) -> bool:
    if service is not None and row.get("service") != service:
        return False
    if cluster is not None and row.get("cluster") != cluster:
        return False
    if levels and str(row.get("level") or "").upper() not in levels:
        return False
    if contains is not None and contains not in str(row.get("message") or ""):
        return False
    return True


def _format_for_path(path: str | Path, requested: str) -> str:
    allowed = {"auto", "ndjson", "json", "csv", "text"}
    if requested not in allowed:
        raise ExportError(f"input format must be one of: {', '.join(sorted(allowed))}", code="invalid_input_format")
    if requested != "auto":
        return requested
    if str(path) == "-":
        raise ExportError("stdin requires --input-format when format is ambiguous", code="input_format_required")
    suffix = Path(path).suffix.casefold()
    if suffix in {".ndjson", ".jsonl"}:
        return "ndjson"
    if suffix == ".json":
        return "json"
    if suffix == ".csv":
        return "csv"
    if suffix in {".txt", ".log"}:
        return "text"
    # Unknown file extensions are handled conservatively using a small prefix;
    # JSON-looking content is treated as JSON and line-delimited objects as
    # NDJSON.  Anything else is text.
    try:
        with Path(path).open("rb") as probe:
            sample = probe.read(64 * 1024)
        text = sample.decode("utf-8")
    except (OSError, UnicodeError):
        return "text"
    nonempty = [line for line in text.splitlines() if line.strip()]
    if nonempty and all(line.lstrip().startswith(("{", "[")) for line in nonempty[:2]):
        if len(nonempty) > 1:
            try:
                for line in nonempty[:2]:
                    _decode_json(line)
                return "ndjson"
            except ExportError:
                pass
        if text.lstrip().startswith(("{", "[")):
            return "json"
    if "," in (nonempty[0] if nonempty else ""):
        return "csv"
    return "text"


def _open_binary(path: str | Path) -> tuple[BinaryIO, bool]:
    if str(path) == "-":
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        return stream, False
    try:
        return Path(path).open("rb"), True
    except OSError as exc:
        # ``str(exc)`` commonly includes the full path.  Export paths are
        # untrusted input and must not be echoed in structured CLI/API errors.
        raise ExportError("cannot read export input", code="input_unreadable") from exc


def _as_bytes(value: bytes | str) -> bytes:
    """Accept binary files and text-mode StringIO used by embedders/tests."""

    return value.encode("utf-8") if isinstance(value, str) else value


class _BoundedCSVLines:
    """Text iterator backed by bounded binary ``readline`` calls.

    ``csv.reader`` requests physical lines through ``__next__``.  Keeping the
    bound at this layer prevents an oversized line from being allocated before
    validation, while still allowing quoted fields to span several bounded
    physical lines.  The current record start gives deterministic byte
    provenance without relying on ``TextIOWrapper.tell``.  Record provenance
    is reset before each ``next(reader)`` by the caller and keeps only the
    current record start (O(1) state).
    """

    def __init__(self, stream: Any, *, max_line_bytes: int | None = None, max_input_bytes: int | None = None) -> None:
        self.stream = stream
        self.max_line_bytes = MAX_LINE_BYTES if max_line_bytes is None else max_line_bytes
        self.max_input_bytes = MAX_INPUT_BYTES if max_input_bytes is None else max_input_bytes
        self.line_number = 0
        self.total_bytes = 0
        self.record_start_line: int | None = None
        self.record_start_byte: int | None = None

    def begin_record(self) -> None:
        """Prepare to capture the first physical line of the next CSV row."""

        self.record_start_line = None
        self.record_start_byte = None

    def __iter__(self) -> "_BoundedCSVLines":
        return self

    def __next__(self) -> str:
        try:
            raw = self.stream.readline(self.max_line_bytes + 1)
        except (OSError, ValueError) as exc:
            # Never include a stream/path representation: custom file-like
            # objects may put user-supplied secrets into their exception text.
            raise ExportError("cannot read CSV input", code="input_unreadable") from exc
        if raw in (b"", ""):
            raise StopIteration
        raw_bytes = _as_bytes(raw)
        line_number = self.line_number + 1
        byte_offset = self.total_bytes
        if len(raw_bytes) > self.max_line_bytes:
            raise ExportError(
                f"line {line_number} exceeds {self.max_line_bytes} bytes",
                code="line_too_large",
                line=line_number,
                byte=byte_offset,
            )
        self.total_bytes += len(raw_bytes)
        if self.total_bytes > self.max_input_bytes:
            raise ExportError(f"input exceeds {self.max_input_bytes} bytes", code="input_too_large", line=line_number, byte=byte_offset)
        self.line_number = line_number
        # The caller skips empty rows returned for blank physical lines. Do not
        # attribute the following data record to those lines; quoted multiline
        # fields retain the first non-empty physical line as their start.
        if self.record_start_line is None and raw_bytes.rstrip(b"\r\n") != b"":
            self.record_start_line = line_number
            self.record_start_byte = byte_offset
        try:
            return raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExportError(
                f"export is not valid UTF-8 near line {line_number} byte {byte_offset + exc.start}",
                code="invalid_utf8",
                line=line_number,
                byte=byte_offset + exc.start,
            ) from exc


def parse_export(
    path: str | Path,
    *,
    service: str | None = None,
    cluster: str | None = None,
    levels: Iterable[str] | None = None,
    contains: str | None = None,
    limit: int = 20,
    include_attributes: bool = False,
    input_format: str = "auto",
    summary_only: bool = False,
) -> dict[str, Any]:
    """Parse, filter, and summarize an export without network access."""

    if limit < 0:
        raise ExportError("limit must be zero or greater", code="invalid_limit")
    if limit > 100_000:
        raise ExportError("limit must not exceed 100000", code="invalid_limit")
    fmt = _format_for_path(path, input_format)
    level_values = {str(level).strip().upper() for level in (levels or ()) if str(level).strip()}
    service = None if service is None else str(service)
    cluster = None if cluster is None else str(cluster)
    scanned = matched = 0
    rows: list[dict[str, Any]] = []
    levels_count: Counter[str] = Counter()
    services_count: Counter[str] = Counter()
    warnings: list[str] = []
    summary_cardinality_truncated = False
    total_bytes = 0
    stream, should_close = _open_binary(path)
    output_budget_exhausted = False
    accepted_rows_bytes = 0
    accepted_rows_nodes = 0

    def _payload_skeleton(
        *,
        returned: int,
        rows_omitted: bool,
        truncated: bool,
        warning_values: list[str],
    ) -> dict[str, Any]:
        """Build an output shape with an empty rows list for budget admission."""

        return {
            "file": str(path),
            "input_format": fmt,
            "total_bytes": total_bytes,
            "total_scanned": scanned,
            "matched": matched,
            "returned": returned,
            "truncated": truncated,
            "rows_omitted": rows_omitted,
            "summary": {
                "levels": dict(sorted(levels_count.items())),
                "services": dict(sorted(services_count.items())),
            },
            "warnings": list(warning_values),
            "rows": [],
        }

    def _mark_output_budget(reason: str) -> None:
        nonlocal output_budget_exhausted
        if output_budget_exhausted:
            return
        output_budget_exhausted = True
        warnings.append(f"output {reason} budget reached; rows omitted")

    def consume(value: Any, *, line: int, byte: int) -> None:
        nonlocal scanned, matched, summary_cardinality_truncated
        nonlocal accepted_rows_bytes, accepted_rows_nodes
        try:
            candidates = _iter_candidates(value)
            for candidate, inherited in candidates:
                scanned += 1
                row = normalize_record(candidate, inherited, line=line, byte=byte, input_format=fmt)
                if not _matches(row, service=service, cluster=cluster, levels=level_values, contains=contains):
                    continue
                matched += 1
                level_name = str(row.get("level") or "unknown")
                service_name = str(row.get("service") or "unknown")
                if level_name not in levels_count and len(levels_count) >= MAX_SUMMARY_CARDINALITY:
                    summary_cardinality_truncated = True
                else:
                    levels_count[level_name] += 1
                if service_name not in services_count and len(services_count) >= MAX_SUMMARY_CARDINALITY:
                    summary_cardinality_truncated = True
                else:
                    services_count[service_name] += 1
                if not summary_only and not output_budget_exhausted and len(rows) < limit:
                    if not include_attributes:
                        row.pop("attributes", None)
                    row_bytes, row_nodes = _json_size(row)
                    skeleton = _payload_skeleton(
                        returned=len(rows) + 1,
                        rows_omitted=False,
                        truncated=matched > limit,
                        warning_values=warnings,
                    )
                    base_bytes, base_nodes = _json_size(skeleton)
                    # ``skeleton`` contains an empty rows list.  Replace it
                    # with every accepted row plus this candidate, including
                    # one comma for each already accepted row.  This keeps
                    # admission cumulative rather than accidentally checking
                    # each row in isolation.
                    candidate_bytes = base_bytes + accepted_rows_bytes + row_bytes + len(rows)
                    candidate_nodes = base_nodes + accepted_rows_nodes + row_nodes
                    if candidate_bytes > MAX_OUTPUT_BYTES:
                        _mark_output_budget("byte")
                    elif candidate_nodes > MAX_OUTPUT_NODES:
                        _mark_output_budget("JSON node")
                    else:
                        rows.append(row)
                        accepted_rows_bytes += row_bytes
                        accepted_rows_nodes += row_nodes
        except ExportError:
            raise
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise ExportError(f"unsupported record shape on line {line}: {exc}", code="record_shape", line=line, byte=byte) from exc

    try:
        if fmt == "json":
            data = _as_bytes(stream.read(MAX_JSON_BYTES + 1))
            total_bytes += len(data)
            if len(data) > MAX_JSON_BYTES:
                raise ExportError(f"JSON input exceeds {MAX_JSON_BYTES} bytes", code="input_too_large")
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ExportError(f"export is not valid UTF-8 near line 1 byte {exc.start}", code="invalid_utf8", line=1, byte=exc.start) from exc
            consume(_decode_json(text, line=1, byte=0), line=1, byte=0)
        elif fmt == "csv":
            source = _BoundedCSVLines(stream)
            # ``csv.field_size_limit`` is process-global in the stdlib.  Keep
            # the whole parse under a lock and always restore the caller's
            # limit so concurrent parses cannot interleave settings.
            with _CSV_FIELD_LIMIT_LOCK:
                previous_field_limit = csv.field_size_limit()
                csv.field_size_limit(source.max_line_bytes)
                try:
                    try:
                        reader = csv.reader(source, strict=True)
                        # Consume blank physical lines before the header
                        # explicitly; each ``next`` remains bounded by source.
                        fieldnames = None
                        while fieldnames is None:
                            source.begin_record()
                            try:
                                candidate = next(reader)
                            except StopIteration:
                                break
                            if candidate:
                                fieldnames = candidate
                        if fieldnames is None:
                            total_bytes = source.total_bytes
                            empty_payload = {
                                "file": str(path),
                                "input_format": fmt,
                                "total_bytes": total_bytes,
                                "total_scanned": 0,
                                "matched": 0,
                                "returned": 0,
                                "truncated": False,
                                "rows_omitted": bool(summary_only),
                                "summary": {"levels": {}, "services": {}},
                                "warnings": [],
                                "rows": [],
                            }
                            output_bytes, output_nodes = _json_size(empty_payload)
                            if output_bytes > MAX_OUTPUT_BYTES:
                                raise ExportError(f"output exceeds {MAX_OUTPUT_BYTES} bytes", code="output_too_large")
                            if output_nodes > MAX_OUTPUT_NODES:
                                raise ExportError(f"output exceeds {MAX_OUTPUT_NODES} JSON nodes", code="output_too_complex")
                            return empty_payload
                        fieldnames = [str(field) for field in fieldnames]
                        if any(not field for field in fieldnames):
                            raise ExportError(
                                "CSV header names must not be empty",
                                code="invalid_csv",
                                line=source.record_start_line or 1,
                                byte=source.record_start_byte or 0,
                            )
                        if len(set(fieldnames)) != len(fieldnames):
                            raise ExportError(
                                "CSV header names must be unique",
                                code="invalid_csv",
                                line=source.record_start_line or 1,
                                byte=source.record_start_byte or 0,
                            )
                        while True:
                            source.begin_record()
                            try:
                                record = next(reader)
                            except StopIteration:
                                break
                            if not record:
                                continue
                            line = source.record_start_line or reader.line_num or 1
                            byte = source.record_start_byte or 0
                            if len(record) != len(fieldnames):
                                raise ExportError(
                                    f"CSV row at line {line} has {len(record)} columns; expected {len(fieldnames)}",
                                    code="invalid_csv",
                                    line=line,
                                    byte=byte,
                                )
                            mapped = {str(field): record[index] for index, field in enumerate(fieldnames)}
                            consume(mapped, line=line, byte=byte)
                    except csv.Error as exc:
                        line = getattr(reader, "line_num", None) if "reader" in locals() else source.line_number
                        raise ExportError(f"invalid CSV near line {line or 1}: {exc}", code="invalid_csv", line=line or 1) from exc
                finally:
                    csv.field_size_limit(previous_field_limit)
            total_bytes = source.total_bytes
        elif fmt == "text":
            line_number = 0
            byte_offset = 0
            while True:
                raw = stream.readline(MAX_LINE_BYTES + 1)
                if raw in (b"", ""):
                    break
                raw = _as_bytes(raw)
                line_number += 1
                total_bytes += len(raw)
                if total_bytes > MAX_INPUT_BYTES:
                    raise ExportError(f"input exceeds {MAX_INPUT_BYTES} bytes", code="input_too_large")
                if len(raw) > MAX_LINE_BYTES:
                    raise ExportError(f"line {line_number} exceeds {MAX_LINE_BYTES} bytes", code="line_too_large", line=line_number, byte=byte_offset)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ExportError(f"export is not valid UTF-8 near line {line_number} byte {byte_offset + exc.start}", code="invalid_utf8", line=line_number, byte=byte_offset + exc.start) from exc
                message = text.rstrip("\r\n")
                if message:
                    consume({"message": message}, line=line_number, byte=byte_offset)
                byte_offset += len(raw)
        else:  # ndjson
            line_number = 0
            byte_offset = 0
            while True:
                raw = stream.readline(MAX_LINE_BYTES + 1)
                if raw in (b"", ""):
                    break
                raw = _as_bytes(raw)
                line_number += 1
                total_bytes += len(raw)
                if total_bytes > MAX_INPUT_BYTES:
                    raise ExportError(f"input exceeds {MAX_INPUT_BYTES} bytes", code="input_too_large")
                if len(raw) > MAX_LINE_BYTES:
                    raise ExportError(f"line {line_number} exceeds {MAX_LINE_BYTES} bytes", code="line_too_large", line=line_number, byte=byte_offset)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ExportError(f"export is not valid UTF-8 near line {line_number} byte {byte_offset + exc.start}", code="invalid_utf8", line=line_number, byte=byte_offset + exc.start) from exc
                if text.strip():
                    consume(_decode_json(text, line=line_number, byte=byte_offset), line=line_number, byte=byte_offset)
                byte_offset += len(raw)
    except OSError as exc:
        raise ExportError("cannot read export input", code="input_unreadable") from exc
    except UnicodeError as exc:
        raise ExportError(f"export is not valid UTF-8", code="invalid_utf8") from exc
    finally:
        if should_close:
            stream.close()

    if summary_cardinality_truncated:
        warnings.append("summary cardinality exceeded the configured bound")
    payload = {
        "file": str(path),
        "input_format": fmt,
        "total_bytes": total_bytes,
        "total_scanned": scanned,
        "matched": matched,
        "returned": len(rows),
        "truncated": matched > limit or output_budget_exhausted,
        "rows_omitted": bool(summary_only or output_budget_exhausted),
        "summary": {
            "levels": dict(sorted(levels_count.items())),
            "services": dict(sorted(services_count.items())),
        },
        "warnings": warnings,
        "rows": rows,
    }
    output_bytes, output_nodes = _json_size(payload)
    if output_bytes > MAX_OUTPUT_BYTES:
        raise ExportError(f"output exceeds {MAX_OUTPUT_BYTES} bytes", code="output_too_large")
    if output_nodes > MAX_OUTPUT_NODES:
        raise ExportError(f"output exceeds {MAX_OUTPUT_NODES} JSON nodes", code="output_too_complex")
    return payload


__all__ = [
    "ExportError",
    "MAX_INPUT_BYTES",
    "MAX_JSON_BYTES",
    "MAX_LINE_BYTES",
    "MAX_OUTPUT_BYTES",
    "MAX_OUTPUT_NODES",
    "MAX_SUMMARY_CARDINALITY",
    "normalize_record",
    "parse_export",
]
