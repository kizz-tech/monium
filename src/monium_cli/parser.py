"""Offline NDJSON parsing for common Monium and OpenTelemetry log exports."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any


class ExportError(ValueError):
    """Raised when an export cannot be read or contains malformed JSON."""


_MISSING = object()
_CONTAINER_KEYS = {
    "records",
    "logs",
    "items",
    "entries",
    "resourcelogs",
    "scopelogs",
    "logrecords",
    "results",
    "data",
}
_WRAPPER_KEYS = {"record", "logrecord", "log", "entry", "payload"}
_CANONICAL_MARKERS = {
    "time",
    "timestamp",
    "observedtimestamp",
    "observedtime",
    "severity",
    "severitytext",
    "severitynumber",
    "level",
    "body",
    "message",
    "msg",
    "traceid",
    "spanid",
}
_SEVERITY_NUMBERS = {
    **{number: "TRACE" for number in range(1, 5)},
    **{number: "DEBUG" for number in range(5, 9)},
    **{number: "INFO" for number in range(9, 13)},
    **{number: "WARN" for number in range(13, 17)},
    **{number: "ERROR" for number in range(17, 21)},
    **{number: "FATAL" for number in range(21, 25)},
}


def _key_name(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


def _unwrap(value: Any) -> Any:
    """Unwrap OpenTelemetry ``AnyValue`` objects without losing primitives."""

    if isinstance(value, Mapping):
        for key in (
            "stringValue",
            "string_value",
            "intValue",
            "int_value",
            "doubleValue",
            "double_value",
            "boolValue",
            "bool_value",
            "bytesValue",
            "bytes_value",
            "value",
        ):
            if key in value:
                return _unwrap(value[key])
        # Some exporters use a lower-case key or a one-item AnyValue object.
        for key, nested in value.items():
            if _key_name(key) in {"stringvalue", "intvalue", "doublevalue", "boolvalue", "bytesvalue", "value"}:
                return _unwrap(nested)
    return value


def _scalar(value: Any) -> Any:
    value = _unwrap(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(value)


def _mapping_value(mapping: Mapping[str, Any], aliases: Iterable[str]) -> Any:
    wanted = {_key_name(alias) for alias in aliases}
    for key, value in mapping.items():
        if _key_name(key) in wanted:
            return value
    return _MISSING


def _attribute_items(value: Any) -> Iterator[tuple[str, Any]]:
    """Yield ``(key, value)`` pairs from dict/list OTEL attribute forms."""

    value = _unwrap(value)
    if isinstance(value, Mapping):
        # An AnyValue object is a scalar, not an attribute map.
        if any(_key_name(key) in {"stringvalue", "intvalue", "doublevalue", "boolvalue", "bytesvalue"} for key in value):
            return
        for key, item in value.items():
            yield str(key), _scalar(item)
        return
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, Mapping):
                continue
            key = _mapping_value(item, ("key", "name", "attribute", "field"))
            if key is _MISSING:
                continue
            nested = _mapping_value(item, ("value", "val"))
            if nested is _MISSING:
                nested = item
            yield str(_unwrap(key)), _scalar(nested)


def _collect_attributes(record: Mapping[str, Any]) -> dict[str, Any]:
    attrs: dict[str, Any] = {}
    for key, value in record.items():
        normalized = _key_name(key)
        if normalized in {"attributes", "meta", "labels", "resourceattributes", "scopeattributes"}:
            for attr_key, attr_value in _attribute_items(value):
                attrs[attr_key] = attr_value
        elif normalized in {"resource", "scope"} and isinstance(value, Mapping):
            nested = _mapping_value(value, ("attributes", "resource.attributes", "resourceAttributes"))
            if nested is not _MISSING:
                for attr_key, attr_value in _attribute_items(nested):
                    attrs[attr_key] = attr_value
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


def _iter_candidates(value: Any, inherited: Mapping[str, Any] | None = None) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Flatten exporter envelopes while carrying resource attributes down."""

    if isinstance(value, list):
        for item in value:
            yield from _iter_candidates(item, inherited)
        return
    if not isinstance(value, Mapping):
        raise ExportError("each NDJSON value must be an object or an array of objects")

    parent_attrs = dict(inherited or {})
    parent_attrs.update(_collect_attributes(value))
    expanded = False

    for key, child in value.items():
        normalized = _key_name(key)
        if normalized in _CONTAINER_KEYS and isinstance(child, (Mapping, list)):
            # A scalar ``data`` field is a valid log body, not an envelope.
            if normalized == "data" and not isinstance(child, (Mapping, list)):
                continue
            expanded = True
            yield from _iter_candidates(child, parent_attrs)
        elif normalized in _WRAPPER_KEYS and isinstance(child, Mapping):
            expanded = True
            yield from _iter_candidates(child, parent_attrs)

    if not expanded or _has_marker(value):
        yield value, parent_attrs


def normalize_record(record: Mapping[str, Any], inherited_attributes: Mapping[str, Any] | None = None, *, line: int | None = None) -> dict[str, Any]:
    """Convert one Monium/OpenTelemetry record to a compact stable row."""

    attrs = dict(inherited_attributes or {})
    attrs.update(_collect_attributes(record))
    # OpenTelemetry records often place resource attrs in a sibling resource;
    # the inherited map already contains them, while direct attrs win.
    level = _direct_or_attribute(record, attrs, ("level", "severityText", "severity"))
    if level is None:
        severity_number = _direct_or_attribute(record, attrs, ("severityNumber",))
        try:
            level = _SEVERITY_NUMBERS.get(int(severity_number))
        except (TypeError, ValueError):
            level = None
    if level is not None:
        level = str(level).upper()

    row = {
        "line": line,
        "time": _direct_or_attribute(record, attrs, ("time", "timestamp", "observedTimestamp", "observedTime", "startTime")),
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
    if row["message"] is not None:
        row["message"] = str(row["message"])
    for field in ("time", "service", "cluster", "operation", "trace_id", "span_id", "request_path"):
        if row[field] is not None:
            row[field] = str(row[field])
    # A status code is more useful as a number when the export carried one;
    # retain an unusual value as text rather than dropping the row.
    if isinstance(row["status_code"], float) and row["status_code"].is_integer():
        row["status_code"] = int(row["status_code"])
    if inherited_attributes or _collect_attributes(record):
        row["attributes"] = dict(sorted(attrs.items(), key=lambda item: item[0]))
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


def parse_export(
    path: str | Path,
    *,
    service: str | None = None,
    cluster: str | None = None,
    levels: Iterable[str] | None = None,
    contains: str | None = None,
    limit: int = 20,
    include_attributes: bool = False,
) -> dict[str, Any]:
    """Parse, filter, and summarize an NDJSON export.

    Invalid JSON is a hard error with a line number.  This avoids silently
    presenting a partial export as if it were complete.
    """

    if limit < 0:
        raise ExportError("limit must be zero or greater")
    if limit > 100_000:
        raise ExportError("limit must not exceed 100000")
    level_values = {str(level).upper() for level in (levels or ()) if str(level).strip()}
    if service is not None:
        service = str(service)
    if cluster is not None:
        cluster = str(cluster)

    source = Path(path)
    try:
        handle = source.open("r", encoding="utf-8")
    except OSError as exc:
        raise ExportError(f"cannot read export {source}: {exc.strerror or exc}") from exc

    scanned = 0
    matched = 0
    line_number = 0
    rows: list[dict[str, Any]] = []
    levels_count: Counter[str] = Counter()
    services_count: Counter[str] = Counter()
    try:
        with handle:
            for line_number, raw_line in enumerate(handle, start=1):
                if not raw_line.strip():
                    continue
                try:
                    decoded = json.loads(raw_line)
                except json.JSONDecodeError as exc:
                    raise ExportError(f"invalid JSON on line {line_number}: {exc.msg}") from exc
                try:
                    candidates = _iter_candidates(decoded)
                    for candidate, inherited in candidates:
                        scanned += 1
                        row = normalize_record(candidate, inherited, line=line_number)
                        if not _matches(row, service=service, cluster=cluster, levels=level_values, contains=contains):
                            continue
                        matched += 1
                        level = str(row.get("level") or "unknown")
                        service_name = str(row.get("service") or "unknown")
                        levels_count[level] += 1
                        services_count[service_name] += 1
                        if len(rows) < limit:
                            if not include_attributes:
                                row.pop("attributes", None)
                            rows.append(row)
                except ExportError:
                    raise
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ExportError(f"unsupported record shape on line {line_number}: {exc}") from exc
    except UnicodeError as exc:
        raise ExportError(f"export is not valid UTF-8 near line {line_number or 1}") from exc

    return {
        "file": str(source),
        "total_scanned": scanned,
        "matched": matched,
        "returned": len(rows),
        "truncated": matched > len(rows),
        "summary": {
            "levels": dict(sorted(levels_count.items())),
            "services": dict(sorted(services_count.items())),
        },
        "rows": rows,
    }


__all__ = ["ExportError", "normalize_record", "parse_export"]
