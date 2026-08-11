# Monium CLI

Monium CLI is a small, unofficial Python command-line tool for repeatable Monium Logs and Traces workflows. It builds links and selector queries locally and parses an exported NDJSON file locally. Version 0.1.0 makes no live API calls and has no authentication or telemetry.

## Install

Python 3.11 or newer is required. From a checkout:

```console
python -m pip install .
monium --version
```

For development, the package can also be used without installation:

```console
PYTHONPATH=src python -m monium_cli --version
```

## Build a Logs link

The project and service are required. Optional selectors are escaped and validated before they are placed in the query. `--open` is opt-in; without it, no browser is started.

```console
monium logs url \
  --project folder__demo \
  --cluster production \
  --service payments \
  --level ERROR \
  --contains "payment failed" \
  --from now-2h \
  --to now
```

Example (formatted for readability):

```json
{
  "command": "logs url",
  "ok": true,
  "open_requested": false,
  "opened": false,
  "project": "folder__demo",
  "query": "{ project==\"folder__demo\", cluster==\"production\", service==\"payments\", level==ERROR, message=*\"payment failed\" }",
  "url": "https://monium.yandex.cloud/projects/folder__demo/logs?query=...&from=now-2h&to=now&columns=level%2Ctime%2Cmessage%2Chost&tab=logs"
}
```

The URL path and `query/from/to/columns/tab` parameters follow the current Monium Logs UI shape. The CLI does not verify that a project exists.

## Build a Traces query

```console
monium traces query \
  --project folder__demo \
  --service payments \
  --trace-id 4bf92f3577b34da6a3ce929d0e0e4736 \
  --operation "POST /charge" \
  --min-duration 1s
```

Output is deterministic JSON such as:

```json
{
  "command": "traces query",
  "ok": true,
  "project": "folder__demo",
  "query": "{ project==\"folder__demo\", service==\"payments\", trace.id==\"4bf92f3577b34da6a3ce929d0e0e4736\", span.name==\"POST /charge\", span.duration>=1s }"
}
```

`--operation` maps to the Monium `span.name` field. Current Monium selector semantics are used: `==` for exact values, `=*` for substring matching, and comparison operators for durations.

## Parse an exported NDJSON file

Export the file from Monium, then parse it without credentials or network access:

```console
monium logs parse export.ndjson \
  --service payments \
  --level ERROR WARN \
  --contains timeout \
  --limit 50
```

The parser accepts flat Monium rows and common OpenTelemetry forms (camelCase or snake_case fields, `Resource.attributes`, `scopeLogs/logRecords`, and `AnyValue` wrappers). It returns a summary and compact rows. `--include-attributes` includes normalized resource/meta/label attributes.

```json
{
  "command": "logs parse",
  "file": "export.ndjson",
  "matched": 1,
  "ok": true,
  "returned": 1,
  "rows": [
    {
      "cluster": "production",
      "level": "ERROR",
      "line": 7,
      "message": "payment timeout",
      "operation": null,
      "request_path": "/charge",
      "service": "payments",
      "span_id": "e7a886",
      "status_code": 504,
      "time": "2026-08-11T10:00:00Z",
      "trace_id": "4bf92f..."
    }
  ],
  "summary": {"levels": {"ERROR": 1}, "services": {"payments": 1}},
  "total_scanned": 7,
  "truncated": false
}
```

Malformed JSON is a hard error with a line number and a non-zero exit code; partial output is not presented as complete. All normal command and error responses are JSON, which makes the CLI suitable for scripts.

## Limitations and privacy

- v0.1.0 has no Monium API client, Yandex Cloud SDK, authentication flow, retries, uploads, or background telemetry.
- URL generation assumes the Monium web UI route shown above; the UI may change independently of this package.
- NDJSON exports are read locally as UTF-8. Unrecognized fields are ignored unless they are normalized attributes.
- Selector values are bounded, validated, and escaped. Do not put credentials or other secrets in command arguments, exported files, shell history, or bug reports.

This project is not affiliated with, sponsored by, or endorsed by Monium, Yandex Cloud, or their respective trademark owners. “Monium” and “Yandex Cloud” are used only to identify the service this unofficial tool can interoperate with.

## Development

```console
make test
make check
make build
```

The project uses only Python's standard library at runtime. Tests never access the network or launch a browser.
