from __future__ import annotations

import io
import json
import csv
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from monium_cli import __version__
from monium_cli.cli import main
from monium_cli.config import ConfigError, resolve_config
from monium_cli.parser import ExportError, _BoundedCSVLines, parse_export
from monium_cli.selectors import (
    SelectorError,
    build_log_selector,
    build_logs_url,
    build_trace_query,
    validate_duration,
    validate_https_origin,
)


class SelectorRequirementsTests(unittest.TestCase):
    def test_typed_log_operator_golden_and_literal_star(self) -> None:
        query = build_log_selector(
            "scope",
            "telemetry",
            fields=[("env", "prod*")],
            glob_fields=[("host", "web*")],
            contains="literal * text",
            contains_fields=[("meta.route", "/ready")],
        )
        self.assertIn('env=="prod*"', query)
        self.assertIn('host="web*"', query)
        self.assertIn('message=*"literal * text"', query)
        self.assertIn('meta.route=*"/ready"', query)

    def test_duration_boundaries(self) -> None:
        for value in ("150us", "1ms", "2s", "3m", "4h", ".5s"):
            with self.subTest(value=value):
                self.assertEqual(value, validate_duration(value))
        for value in ("1ns", "1µs", "1d", "-1s", "fast"):
            with self.subTest(value=value):
                with self.assertRaises(SelectorError):
                    validate_duration(value)

    def test_critical_path_states_and_trace_string_literals(self) -> None:
        for state in ("PRESENT", "ABSENT"):
            query = build_trace_query("scope", span_id="123", span_status="true", operation="1s", critical_path=state)
            self.assertIn('span.id="123"', query)
            self.assertIn('span.status="true"', query)
            self.assertIn('span.name=="1s"', query)
            self.assertIn(f'span.critical_path="{state}"', query)
            self.assertIn('span.id=', query)
            self.assertNotIn("span.id==", query)
        with self.assertRaises(SelectorError):
            build_trace_query("scope", critical_path="unknown")

    def test_log_scope_alternatives_and_conflicts(self) -> None:
        self.assertEqual('{ log_group_id=="group" }', build_log_selector(None, None, log_group_id="group"))
        self.assertEqual('{ trace.id=="trace" }', build_log_selector(None, None, trace_id="trace"))
        self.assertIn('project=="scope"', build_log_selector("scope", "telemetry"))
        with self.assertRaises(SelectorError):
            build_log_selector(None, "telemetry")
        with self.assertRaises(SelectorError):
            build_log_selector("scope", "telemetry", level="INFO", min_level="WARN")
        with self.assertRaises(SelectorError):
            build_trace_query("scope", error_only=True, span_status="WARN")

    def test_contains_restriction_and_removed_shortcuts(self) -> None:
        with self.assertRaises(SelectorError):
            build_log_selector("scope", "telemetry", contains_fields=[("service", "x")])
        with self.assertRaises(SelectorError):
            build_log_selector("scope", "telemetry", contains_fields=[("meta.", "x")])
        with self.assertRaises(TypeError):
            build_log_selector("scope", "telemetry", path="/removed")  # type: ignore[call-arg]

    def test_https_origin_adversarial_cases(self) -> None:
        self.assertEqual("https://example.test", validate_https_origin("https://example.test/"))
        bad = (
            "http://example.test",
            "https://user:pass@example.test",
            "https://example.test/path",
            "https://example.test?x=1",
            "https://example.test#fragment",
            "https://example.test:0",
            "https://example.test:65536",
            "https://example.test:",
            "https://example.test/ leading",
            "https://example.test\n",
        )
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(SelectorError):
                    validate_https_origin(value)
        with self.assertRaises(SelectorError):
            build_logs_url("scope", '{ project=="scope" }', base_url="https://example.test/path")


class ConfigRequirementsTests(unittest.TestCase):
    def test_precedence_cli_env_toml_and_no_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text('project = "toml"\nservice = "toml-service"\ncluster = "toml-cluster"\n', encoding="utf-8")
            env = {"MONIUM_PROJECT": "env", "MONIUM_SERVICE": "env-service", "MONIUM_IGNORED": "x"}
            resolved = resolve_config(config_path=path, environ=env, cli_values={"project": "cli"})
            self.assertEqual("cli", resolved.values["project"])
            self.assertEqual("env-service", resolved.values["service"])
            self.assertEqual("toml-cluster", resolved.values["cluster"])
            without_file = resolve_config(config_path=path, no_config=True, environ={})
            self.assertEqual({}, without_file.values)

    def test_unknown_toml_keys_and_credential_like_keys_fail(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for key in ("token", "cookie", "credentials"):
                path = Path(directory) / f"{key}.toml"
                path.write_text(f'{key} = "secret"\n', encoding="utf-8")
                with self.subTest(key=key), self.assertRaises(ConfigError):
                    resolve_config(config_path=path)


class ParserRequirementsTests(unittest.TestCase):
    def _write(self, name: str, data: str | bytes) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / name
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8")
        return path

    def test_all_explicit_formats_and_auto(self) -> None:
        ndjson = self._write("records.ndjson", '{"message":"ndjson"}\n')
        json_path = self._write("records.json", '[{"message":"json"}]')
        csv_path = self._write("records.csv", "message,service\nhello,telemetry\n")
        text_path = self._write("records.txt", "plain text\n")
        self.assertEqual("ndjson", parse_export(ndjson, input_format="auto")["input_format"])
        self.assertEqual("json", parse_export(json_path, input_format="auto")["input_format"])
        self.assertEqual("csv", parse_export(csv_path, input_format="auto")["input_format"])
        self.assertEqual("text", parse_export(text_path, input_format="auto")["input_format"])
        self.assertEqual("json", parse_export(json_path, input_format="json")["input_format"])
        self.assertEqual("telemetry", parse_export(csv_path, input_format="csv")["rows"][0]["service"])
        self.assertEqual("plain text", parse_export(text_path, input_format="text")["rows"][0]["message"])

    def test_stdin_requires_format_and_accepts_csv(self) -> None:
        with patch("sys.stdin", io.StringIO("message,service\nhello,telemetry\n")):
            result = parse_export("-", input_format="csv")
        self.assertEqual("hello", result["rows"][0]["message"])
        with patch("sys.stdin", io.StringIO('{"message":"ambiguous"}\n')):
            with self.assertRaisesRegex(ExportError, "requires --input-format"):
                parse_export("-", input_format="auto")

    def test_csv_embedded_newline_and_malformed_error(self) -> None:
        path = self._write("embedded.csv", 'message,service\n"hello\nworld",telemetry\n')
        result = parse_export(path, input_format="csv")
        self.assertEqual("hello\nworld", result["rows"][0]["message"])
        bad = self._write("bad.csv", 'message,service\n"unterminated,telemetry\n')
        with self.assertRaisesRegex(ExportError, "invalid CSV"):
            parse_export(bad, input_format="csv")

    def test_csv_provenance_is_record_start_and_state_is_o1(self) -> None:
        prefix = "\n" * 10_000
        data = prefix + "message,service\n\n\n\"hello\nworld\",telemetry\n"
        path = self._write("many-blank.csv", data)
        before_limit = csv.field_size_limit()
        result = parse_export(path, input_format="csv")
        self.assertEqual(before_limit, csv.field_size_limit())
        row = result["rows"][0]
        self.assertEqual(10_004, row["line"])
        self.assertEqual(len(prefix + "message,service\n\n\n"), row["source"]["byte"])

        source = _BoundedCSVLines(io.BytesIO(data.encode("utf-8")))
        reader = csv.reader(source, strict=True)
        source.begin_record()
        while not next(reader):
            source.begin_record()
        source.begin_record()
        while not next(reader):
            source.begin_record()
        self.assertFalse(hasattr(source, "line_starts"))
        self.assertEqual(10_004, source.record_start_line)

    def test_csv_field_limit_is_locked_restored_and_width_is_strict(self) -> None:
        path = self._write("limit.csv", "message,service\nhello,telemetry\n")
        expected = parse_export(path, input_format="csv")
        ambient = csv.field_size_limit()
        for ambient_limit in (8, 1_000_000):
            csv.field_size_limit(ambient_limit)
            try:
                self.assertEqual(expected["rows"], parse_export(path, input_format="csv")["rows"])
                self.assertEqual(ambient_limit, csv.field_size_limit())
            finally:
                csv.field_size_limit(ambient)

        extra_header = self._write("extra-header.csv", "a,_extra\n1,2\n")
        row = parse_export(extra_header, input_format="csv")["rows"][0]
        self.assertEqual("2", row["fields"]["_extra"])
        for name, contents in (("missing.csv", "a,b\n1\n"), ("extra.csv", "a,b\n1,2,3\n")):
            bad = self._write(name, contents)
            with self.subTest(name=name), self.assertRaisesRegex(ExportError, "CSV row") as raised:
                parse_export(bad, input_format="csv")
            self.assertEqual("invalid_csv", raised.exception.code)

        for name, contents in (
            ("duplicate-header.csv", "message,message\nfirst,second\n"),
            ("empty-header.csv", "message,\nhello,value\n"),
        ):
            bad = self._write(name, contents)
            with self.subTest(name=name), self.assertRaises(ExportError) as raised:
                parse_export(bad, input_format="csv")
            self.assertEqual("invalid_csv", raised.exception.code)

    def test_generic_container_names_are_fields(self) -> None:
        record = {"message": "outer", "data": "d", "payload": "p", "logs": ["l"], "records": ["r"], "items": ["i"], "value": "v"}
        path = self._write("generic.ndjson", json.dumps(record) + "\n")
        row = parse_export(path, input_format="ndjson")["rows"][0]
        self.assertEqual("d", row["fields"]["data"])
        self.assertEqual(["r"], row["fields"]["records"])
        self.assertEqual("v", row["fields"]["value"])
        empty = self._write("empty.ndjson", '{"records":[]}\n')
        self.assertEqual(0, parse_export(empty, input_format="ndjson")["total_scanned"])

    def test_otlp_time_anyvalue_and_severity(self) -> None:
        value = {
            "resourceLogs": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "telemetry"}}]},
                "scopeLogs": [{"logRecords": [{
                    "timeUnixNano": "1720000000000000000",
                    "severityNumber": 17,
                    "body": {"stringValue": "ready"},
                    "attributes": [{"key": "tags", "value": {"arrayValue": {"values": [{"stringValue": "a"}, {"intValue": 2}]}}}, {"key": "kv", "value": {"kvlistValue": {"values": [{"key": "ok", "value": {"boolValue": True}}]}}}],
                }]}],
            }],
        }
        path = self._write("otel.ndjson", json.dumps(value) + "\n")
        row = parse_export(path, input_format="ndjson", include_attributes=True)["rows"][0]
        self.assertEqual("ERROR", row["level"])
        self.assertTrue(row["time"].endswith("Z"))
        self.assertEqual(["a", 2], row["attributes"]["tags"])
        self.assertEqual({"ok": True}, row["attributes"]["kv"])

    def test_strict_json_errors_location_and_bounds(self) -> None:
        for payload in ('{"value":NaN}\n', '{"value":Infinity}\n', '{"value":1e9999}\n', '{"value":' + "9" * 101 + '}\n'):
            path = self._write("bad.ndjson", payload)
            with self.subTest(payload=payload[:20]), self.assertRaises(ExportError):
                parse_export(path, input_format="ndjson")
        invalid_utf8 = self._write("utf8.ndjson", b'{"message":"ok"}\n\xff\n')
        with self.assertRaisesRegex(ExportError, r"line 2 byte"):
            parse_export(invalid_utf8, input_format="ndjson")
        deep = self._write("deep.json", "{" * 110 + "null" + "}" * 110)
        with self.assertRaises(ExportError):
            parse_export(deep, input_format="json")

    def test_allocation_bounds_cardinality_and_summary_only(self) -> None:
        path = self._write("large.ndjson", b"{" + b"x" * 64 + b"}\n")
        with patch("monium_cli.parser.MAX_LINE_BYTES", 16), self.assertRaisesRegex(ExportError, "exceeds"):
            parse_export(path, input_format="ndjson")
        csv_path = self._write("large.csv", b"message\n" + b"x" * 64 + b"\n")
        with patch("monium_cli.parser.MAX_LINE_BYTES", 16), self.assertRaisesRegex(ExportError, "exceeds"):
            parse_export(csv_path, input_format="csv")
        text_path = self._write("large.txt", b"x" * 64 + b"\n")
        with patch("monium_cli.parser.MAX_LINE_BYTES", 16), self.assertRaisesRegex(ExportError, "exceeds"):
            parse_export(text_path, input_format="text")
        input_path = self._write("input.ndjson", b'{"message":"1"}\n{"message":"2"}\n')
        with patch("monium_cli.parser.MAX_INPUT_BYTES", 20), self.assertRaisesRegex(ExportError, "input exceeds"):
            parse_export(input_path, input_format="ndjson")
        rows = "\n".join(json.dumps({"level": str(101 + i), "message": str(i)}) for i in range(4)) + "\n"
        summary_path = self._write("summary.ndjson", rows)
        with patch("monium_cli.parser.MAX_SUMMARY_CARDINALITY", 2):
            result = parse_export(summary_path, input_format="ndjson", summary_only=True, limit=1)
        self.assertTrue(result["rows_omitted"])
        self.assertEqual([], result["rows"])
        self.assertTrue(result["truncated"])
        self.assertTrue(result["warnings"])

    def test_ascii_locale_machine_output_and_no_traceback(self) -> None:
        env = dict(os.environ)
        env.update({"LC_ALL": "C", "PYTHONPATH": str(Path(__file__).parents[1] / "src")})
        proc = subprocess.run(
            [sys.executable, "-m", "monium_cli", "logs", "query", "--project", "scope", "--service", "telemetry"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(0, proc.returncode, proc.stderr.decode("ascii", "replace"))
        proc.stdout.decode("ascii")
        payload = json.loads(proc.stdout)
        self.assertEqual("1", payload["schema_version"])
        self.assertEqual(__version__, payload["tool_version"])
        bad = self._write("bad.ndjson", "not-json\n")
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["logs", "parse", str(bad)])
        self.assertEqual(2, code)
        self.assertIn("error_code", json.loads(output.getvalue()))


class CliRequirementsTests(unittest.TestCase):
    def _run(self, argv: list[str], *, env: dict[str, str] | None = None) -> tuple[int, dict[str, object]]:
        output = io.StringIO()
        with patch.dict(os.environ, env or {}, clear=False), redirect_stdout(output):
            code = main(argv)
        return code, json.loads(output.getvalue())

    def test_query_scope_paths_and_critical_path_cli(self) -> None:
        code, payload = self._run(["logs", "query", "--log-group-id", "group"])
        self.assertEqual(0, code)
        self.assertNotIn("project==", payload["query"])
        code, payload = self._run(["logs", "query", "--trace-id", "trace"])
        self.assertEqual(0, code)
        self.assertIn('trace.id=="trace"', payload["query"])
        code, payload = self._run(["logs", "url", "--service", "telemetry"])
        self.assertEqual(2, code)
        self.assertEqual("missing_project", payload["error_code"])
        code, payload = self._run(["traces", "query", "--project", "scope", "--critical-path", "ABSENT"])
        self.assertEqual(0, code)
        self.assertIn('span.critical_path="ABSENT"', payload["query"])
        code, payload = self._run(["logs", "query", "--project", "scope", "--service", "telemetry", "--number-field", "telemetry.status=503"])
        self.assertEqual(0, code)
        self.assertIn("telemetry.status=503", payload["query"])
        code, payload = self._run(["logs", "query", "--project", "scope", "--service", "telemetry", "--number", "latency", "==", "5"])
        self.assertEqual(2, code)
        self.assertEqual("cli_error", payload["error_code"])

    def test_browser_opt_in_false_and_error(self) -> None:
        with patch("monium_cli.cli.webbrowser.open", side_effect=RuntimeError("browser unavailable")) as opener:
            code, payload = self._run(["logs", "url", "--project", "scope", "--service", "telemetry", "--open"])
        self.assertEqual(0, code)
        opener.assert_called_once()
        self.assertFalse(payload["opened"])
        self.assertIn("open_error", payload)
        with patch("monium_cli.cli.webbrowser.open") as opener:
            code, payload = self._run(["logs", "url", "--project", "scope", "--service", "telemetry"])
        self.assertEqual(0, code)
        opener.assert_not_called()
        self.assertFalse(payload["open_requested"])

    def test_config_cli_over_env_and_toml(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text('project = "toml"\nservice = "toml-service"\n', encoding="utf-8")
            code, payload = self._run(["--config", str(config), "logs", "query", "--service", "cli"], env={"MONIUM_PROJECT": "env"})
        self.assertEqual(0, code)
        self.assertIn('project=="env"', payload["query"])
        self.assertIn('service=="cli"', payload["query"])

    def test_version_and_ci_source_layout_contract(self) -> None:
        self.assertTrue(__version__.startswith("0.2.0rc1"))
        root = Path(__file__).parents[1]
        self.assertTrue((root / "src/monium_cli/config.py").is_file())
        self.assertTrue((root / ".github/dependabot.yml").is_file())
        workflow = (Path(__file__).parents[1] / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("PYTHONPATH: src", workflow)
        self.assertIn("contents: read", workflow)


if __name__ == "__main__":
    unittest.main()
