from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from monium_cli import parser
from monium_cli.cli import _emit, main
from monium_cli.parser import ExportError, parse_export


class ParserOutputBoundsTests(unittest.TestCase):
    def _write(self, name: str, value: str | bytes) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / name
        if isinstance(value, bytes):
            path.write_bytes(value)
        else:
            path.write_text(value, encoding="utf-8")
        return path

    def _size(self, value: object) -> tuple[int, int]:
        return parser._json_size(value)

    def test_unknown_field_overflow_fails_closed_including_summary_only(self) -> None:
        record = {"message": "ok", **{f"unknown_{index}": index for index in range(2_001)}}
        path = self._write("too-many-fields.ndjson", json.dumps(record) + "\n")
        for summary_only in (False, True):
            with self.subTest(summary_only=summary_only), self.assertRaises(ExportError) as raised:
                parse_export(path, input_format="ndjson", summary_only=summary_only)
            self.assertEqual("too_many_fields", raised.exception.code)

    def test_shared_resource_attributes_are_bounded_without_losing_summary(self) -> None:
        export = {
            "resource": {"attributes": {"shared": "x" * 500}},
            "scopeLogs": [{"logRecords": [{"message": "one"}, {"message": "two"}]}],
        }
        path = self._write("shared-resource.ndjson", json.dumps(export) + "\n")
        with patch.object(parser, "MAX_OUTPUT_BYTES", 400):
            result = parse_export(path, input_format="ndjson", include_attributes=True)

        output_bytes, _ = self._size(result)
        self.assertLessEqual(output_bytes, 400)
        self.assertEqual(2, result["matched"])
        self.assertEqual(0, result["returned"])
        self.assertTrue(result["rows_omitted"])
        self.assertTrue(any("output" in warning and "budget" in warning for warning in result["warnings"]))

    def test_summary_only_avoids_row_amplification(self) -> None:
        export = {
            "resource": {"attributes": {"shared": "x" * 500}},
            "scopeLogs": [{"logRecords": [{"message": "one"}, {"message": "two"}]}],
        }
        path = self._write("shared-summary.ndjson", json.dumps(export) + "\n")
        with patch.object(parser, "MAX_OUTPUT_BYTES", 400):
            result = parse_export(path, input_format="ndjson", include_attributes=True, summary_only=True)

        output_bytes, _ = self._size(result)
        self.assertLessEqual(output_bytes, 400)
        self.assertEqual(2, result["matched"])
        self.assertEqual([], result["rows"])
        self.assertTrue(result["rows_omitted"])
        self.assertFalse(any("output" in warning for warning in result["warnings"]))

    def test_output_byte_boundary_and_cap_plus_one(self) -> None:
        path = self._write("boundary.ndjson", '{"message":"ok"}\n')
        baseline = parse_export(path, input_format="ndjson")
        baseline_bytes, _ = self._size(baseline)

        for cap in (baseline_bytes, baseline_bytes + 1):
            with self.subTest(cap=cap), patch.object(parser, "MAX_OUTPUT_BYTES", cap):
                result = parse_export(path, input_format="ndjson")
            output_bytes, _ = self._size(result)
            self.assertLessEqual(output_bytes, cap)
            self.assertEqual(1, result["returned"])

        # One byte below the full row is still safe because the parser makes
        # the loss explicit and retains matching/summary counts.
        with patch.object(parser, "MAX_OUTPUT_BYTES", baseline_bytes - 1):
            result = parse_export(path, input_format="ndjson")
        output_bytes, _ = self._size(result)
        self.assertLessEqual(output_bytes, baseline_bytes - 1)
        self.assertEqual(1, result["matched"])
        self.assertEqual(0, result["returned"])
        self.assertTrue(result["warnings"])

    def test_output_node_boundary_and_cap_plus_one(self) -> None:
        path = self._write("node-boundary.ndjson", '{"message":"ok"}\n')
        baseline = parse_export(path, input_format="ndjson")
        _, baseline_nodes = self._size(baseline)

        for cap in (baseline_nodes, baseline_nodes + 1):
            with self.subTest(cap=cap), patch.object(parser, "MAX_OUTPUT_NODES", cap):
                result = parse_export(path, input_format="ndjson")
            _, output_nodes = self._size(result)
            self.assertLessEqual(output_nodes, cap)
            self.assertEqual(1, result["returned"])

        with patch.object(parser, "MAX_OUTPUT_NODES", baseline_nodes - 1):
            result = parse_export(path, input_format="ndjson")
        _, output_nodes = self._size(result)
        self.assertLessEqual(output_nodes, baseline_nodes - 1)
        self.assertEqual(1, result["matched"])
        self.assertEqual(0, result["returned"])
        self.assertTrue(result["warnings"])

    def test_cumulative_byte_budget_admits_partial_rows_only(self) -> None:
        path = self._write(
            "many-rows.ndjson",
            "".join(json.dumps({"message": "x" * 100}) + "\n" for _ in range(20)),
        )
        with patch.object(parser, "MAX_OUTPUT_BYTES", 1_000):
            result = parse_export(path, input_format="ndjson", limit=20)

        output_bytes, _ = self._size(result)
        self.assertLessEqual(output_bytes, 1_000)
        self.assertEqual(20, result["matched"])
        self.assertEqual(2, result["returned"])
        self.assertTrue(result["truncated"])
        self.assertTrue(result["rows_omitted"])
        self.assertTrue(any("byte budget" in warning for warning in result["warnings"]))

    def test_cumulative_node_budget_admits_partial_rows_only(self) -> None:
        path = self._write(
            "many-nodes.ndjson",
            "".join(json.dumps({"message": "x"}) + "\n" for _ in range(20)),
        )
        with patch.object(parser, "MAX_OUTPUT_NODES", 100):
            result = parse_export(path, input_format="ndjson", limit=20)

        _, output_nodes = self._size(result)
        self.assertLessEqual(output_nodes, 100)
        self.assertEqual(20, result["matched"])
        self.assertEqual(2, result["returned"])
        self.assertTrue(result["truncated"])
        self.assertTrue(result["rows_omitted"])
        self.assertTrue(any("JSON node budget" in warning for warning in result["warnings"]))

    def test_unrepresentable_minimum_budget_is_structured(self) -> None:
        path = self._write("minimum.ndjson", '{"message":"ok"}\n')
        with patch.object(parser, "MAX_OUTPUT_BYTES", 1), self.assertRaises(ExportError) as raised:
            parse_export(path, input_format="ndjson")
        self.assertEqual("output_too_large", raised.exception.code)

        with patch.object(parser, "MAX_OUTPUT_NODES", 1), self.assertRaises(ExportError) as raised:
            parse_export(path, input_format="ndjson")
        self.assertEqual("output_too_complex", raised.exception.code)

    def test_unreadable_path_is_not_echoed_in_error(self) -> None:
        canary = "export-path-secret-canary"
        missing = Path(tempfile.gettempdir()) / f"{canary}.ndjson"
        with self.assertRaises(ExportError) as raised:
            parse_export(missing, input_format="ndjson")
        self.assertEqual("input_unreadable", raised.exception.code)
        self.assertNotIn(canary, str(raised.exception))

    def test_cli_emit_byte_boundary_includes_pretty_print_and_newline(self) -> None:
        payload = {
            "ok": True,
            "schema_version": "1",
            "tool_version": "0.2.0rc1",
            "warnings": [],
            "rows": [
                {
                    "fields": {"nested": {"items": [{"value": "x" * 32}, {"value": "y" * 32}]}},
                    "message": "ready",
                }
                for _ in range(8)
            ],
        }
        rendered = json.dumps(payload, ensure_ascii=True, allow_nan=False, indent=2, sort_keys=True)
        wire_bytes = len(rendered.encode("ascii")) + 1  # print() newline

        with patch.object(parser, "MAX_OUTPUT_BYTES", wire_bytes):
            output = StringIO()
            with redirect_stdout(output):
                emitted = _emit(payload)
        self.assertTrue(emitted)
        self.assertEqual(wire_bytes, len(output.getvalue().encode("ascii")))
        self.assertEqual(payload, json.loads(output.getvalue()))

        with patch.object(parser, "MAX_OUTPUT_BYTES", wire_bytes - 1):
            output = StringIO()
            with redirect_stdout(output):
                emitted = _emit(payload)
        self.assertFalse(emitted)
        self.assertLessEqual(len(output.getvalue().encode("ascii")), wire_bytes - 1)
        self.assertEqual("output_too_large", json.loads(output.getvalue())["error_code"])

    def test_cli_emit_node_boundary_includes_envelope_nodes(self) -> None:
        payload = {
            "ok": True,
            "schema_version": "1",
            "tool_version": "0.2.0rc1",
            "warnings": [],
            "rows": [{"index": index, "nested": {"value": index}} for index in range(24)],
        }
        node_count = parser._json_node_count(payload)

        with patch.object(parser, "MAX_OUTPUT_NODES", node_count):
            output = StringIO()
            with redirect_stdout(output):
                emitted = _emit(payload)
        self.assertTrue(emitted)
        self.assertEqual(payload, json.loads(output.getvalue()))

        with patch.object(parser, "MAX_OUTPUT_NODES", node_count - 1):
            output = StringIO()
            with redirect_stdout(output):
                emitted = _emit(payload)
        self.assertFalse(emitted)
        fallback = json.loads(output.getvalue())
        self.assertEqual("output_too_complex", fallback["error_code"])
        self.assertLessEqual(parser._json_node_count(fallback), node_count - 1)

    def test_main_returns_nonzero_when_envelope_exceeds_cap(self) -> None:
        output = StringIO()
        with patch.object(parser, "MAX_OUTPUT_BYTES", 300), redirect_stdout(output):
            code = main(["capabilities"])
        self.assertEqual(2, code)
        payload = json.loads(output.getvalue())
        self.assertEqual("output_too_large", payload["error_code"])
        self.assertLessEqual(len(output.getvalue().encode("ascii")), 300)


if __name__ == "__main__":
    unittest.main()
