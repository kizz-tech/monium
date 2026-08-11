from __future__ import annotations

import json
import tempfile
import unittest
import importlib.util
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from monium_cli.cli import main
from monium_cli.parser import ExportError, parse_export
from monium_cli.selectors import (
    SelectorError,
    build_log_selector,
    build_logs_url,
    build_trace_query,
)


class SelectorTests(unittest.TestCase):
    def test_logs_selector_uses_current_exact_and_contains_operators(self) -> None:
        query = build_log_selector(
            "folder__demo",
            "telemetry-api",
            cluster="production",
            level="error",
            contains='quote " safely',
        )
        self.assertEqual(
            '{ project=="folder__demo", cluster=="production", service=="telemetry-api", level==ERROR, message=*"quote \\\" safely" }',
            query,
        )

    def test_logs_selector_rejects_unsafe_project_and_field(self) -> None:
        with self.assertRaises(SelectorError):
            build_log_selector("folder__demo/../../x", "api")
        with self.assertRaises(SelectorError):
            build_log_selector("folder__demo", "api", fields=[("bad key", "x")])

    def test_url_is_deterministic_and_escapes_query(self) -> None:
        query = build_log_selector("folder__demo", "api")
        url = build_logs_url("folder__demo", query)
        self.assertEqual(
            "https://monium.yandex.cloud/projects/folder__demo/logs?query=%7B+project%3D%3D%22folder__demo%22%2C+service%3D%3D%22api%22+%7D&from=now-1h&to=now&columns=level%2Ctime%2Cmessage%2Chost&tab=logs",
            url,
        )

    def test_trace_query_includes_ids_and_operation(self) -> None:
        query = build_trace_query(
            "folder__demo",
            service="api",
            trace_id="trace-1",
            span_id="span-1",
            operation="GET /health",
            min_duration="1s",
        )
        self.assertEqual(
            '{ project=="folder__demo", service=="api", trace.id=="trace-1", span.id="span-1", span.name=="GET /health", span.duration>=1s }',
            query,
        )

    def test_trace_query_rejects_invalid_duration(self) -> None:
        with self.assertRaisesRegex(SelectorError, "non-negative duration"):
            build_trace_query("folder__demo", min_duration="fast")


class ExportTests(unittest.TestCase):
    def _write(self, text: str) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "export.ndjson"
        path.write_text(text, encoding="utf-8")
        return path

    def test_common_monium_and_otel_shapes_are_normalized(self) -> None:
        path = self._write(
            "\n".join(
                [
                    json.dumps(
                        {
                            "time": "2026-08-11T00:00:00Z",
                            "level": "ERROR",
                            "service": "api",
                            "message": "failed",
                            "trace_id": "t1",
                            "meta": [{"name": "route", "value": "/ready"}],
                        }
                    ),
                    json.dumps(
                        {
                            "Timestamp": "2026-08-11T00:01:00Z",
                            "SeverityText": "INFO",
                            "Body": {"stringValue": "ready"},
                            "Resource": {
                                "attributes": [
                                    {"key": "service.name", "value": {"stringValue": "worker"}}
                                ]
                            },
                            "TraceId": "t2",
                        }
                    ),
                ]
            )
            + "\n",
        )
        result = parse_export(path, levels=["ERROR", "INFO"], include_attributes=True)
        self.assertEqual(2, result["matched"])
        self.assertEqual("api", result["rows"][0]["service"])
        self.assertEqual("worker", result["rows"][1]["service"])
        self.assertEqual("/ready", result["rows"][0]["attributes"]["route"])

    def test_nested_otel_envelope_and_limit_summary(self) -> None:
        path = self._write(
            json.dumps(
                {
                    "resource": {"attributes": {"service.name": "api", "cluster": "prod"}},
                    "scopeLogs": [
                        {"logRecords": [{"time": "1", "severityText": "WARN", "body": "one"}, {"time": "2", "severityText": "WARN", "body": "two"}]}
                    ],
                }
            )
            + "\n"
        )
        result = parse_export(path, service="api", contains="o", limit=1)
        self.assertEqual(2, result["matched"])
        self.assertEqual(1, result["returned"])
        self.assertTrue(result["truncated"])

    def test_invalid_json_fails_with_line_number(self) -> None:
        path = self._write('{"message":"ok"}\nnot-json\n')
        with self.assertRaisesRegex(ExportError, r"invalid JSON on line 2"):
            parse_export(path)

    def test_invalid_utf8_on_first_line_is_a_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.ndjson"
            path.write_bytes(b"\xff\n")
            with self.assertRaisesRegex(ExportError, r"not valid UTF-8 near line 1"):
                parse_export(path)


class CliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, dict]:
        output = StringIO()
        with redirect_stdout(output):
            code = main(argv)
        return code, json.loads(output.getvalue())

    def test_all_commands_emit_json(self) -> None:
        code, payload = self._run(["capabilities"])
        self.assertEqual(0, code)
        self.assertTrue(payload["ok"])
        self.assertEqual("offline", payload["mode"])
        by_name = {item["name"]: item for item in payload["capabilities"]}
        self.assertTrue(by_name["logs.selector"]["available"])
        for name in ("alerts.list", "alerts.read", "logs.query.live"):
            self.assertFalse(by_name[name]["available"])
            self.assertEqual("no_supported_provider", by_name[name]["reason_code"])
        self.assertFalse(payload["network_probed"])
        self.assertFalse(payload["credentials_probed"])

        code, payload = self._run(["logs", "url", "--project", "folder__x", "--service", "api"])
        self.assertEqual(0, code)
        self.assertTrue(payload["ok"])
        self.assertEqual("offline", payload["mode"])
        self.assertIn("url", payload)

        code, payload = self._run(["traces", "query", "--project", "folder__x"])
        self.assertEqual(0, code)
        self.assertTrue(payload["ok"])
        self.assertEqual("offline", payload["mode"])

    def test_open_is_only_called_when_requested(self) -> None:
        with patch("monium_cli.cli.webbrowser.open", return_value=True) as opener:
            code, payload = self._run(["logs", "url", "--project", "folder__x", "--service", "api"])
            self.assertEqual(0, code)
            opener.assert_not_called()
            self.assertFalse(payload["open_requested"])

            code, payload = self._run(
                ["logs", "url", "--project", "folder__x", "--service", "api", "--open"]
            )
            self.assertEqual(0, code)
            opener.assert_called_once()
            self.assertTrue(payload["opened"])

    def test_invalid_export_is_json_error_and_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.ndjson"
            path.write_text("bad\n", encoding="utf-8")
            code, payload = self._run(["logs", "parse", str(path)])
        self.assertNotEqual(0, code)
        self.assertFalse(payload["ok"])
        self.assertIn("line 1", payload["error"])

    def test_argument_errors_do_not_echo_credentials(self) -> None:
        canary = "password=super-secret-argv-canary"
        code, payload = self._run(["--token", canary])
        self.assertNotEqual(0, code)
        rendered = json.dumps(payload)
        self.assertNotIn(canary, rendered)
        self.assertNotIn("super-secret-argv-canary", rendered)
        self.assertEqual("invalid_arguments", payload["error_code"])

    def test_live_provider_surface_is_not_packaged_or_registered(self) -> None:
        self.assertIsNone(importlib.util.find_spec("monium_cli.readonly"))
        canary = "Bearer live-secret-canary"
        with patch("monium_cli.cli.webbrowser.open") as opener:
            attempts = (
                ["alerts", "list", "--project", "p", "--endpoint", canary],
                ["alerts", "read", "--project", "p", "--id", "a", "--endpoint", canary],
                ["logs", "query", "--live", "--token", canary],
            )
            for argv in attempts:
                with self.subTest(argv=argv):
                    code, payload = self._run(argv)
                    self.assertEqual(2, code)
                    self.assertEqual("invalid_arguments", payload["error_code"])
                    self.assertNotIn("live-secret-canary", json.dumps(payload))
        opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
