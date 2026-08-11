from __future__ import annotations

import json
import re
import unittest
from contextlib import redirect_stdout
from io import StringIO

from monium_cli.cli import main
from monium_cli.selectors import SelectorClause, SelectorError, build_log_selector, build_trace_query


LOG_RESERVED = ("project", "cluster", "service", "log_group_id", "trace.id", "span.id")
TRACE_RESERVED = (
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


class ScopeOverrideTests(unittest.TestCase):
    def test_log_generic_filter_families_reject_reserved_scope_and_target_fields(self) -> None:
        families = (
            ("exact", lambda key: build_log_selector("project", "service", fields=[(key, "value")])),
            ("contains", lambda key: build_log_selector("project", "service", contains_fields=[(key, "value")])),
            ("glob", lambda key: build_log_selector("project", "service", glob_fields=[(key, "value")])),
            ("regex", lambda key: build_log_selector("project", "service", regex_fields=[(key, "value")])),
            (
                "numeric",
                lambda key: build_log_selector("project", "service", numeric_fields=[(key, "=", "1")]),
            ),
            (
                "clause",
                lambda key: build_log_selector(
                    "project", "service", clauses=[SelectorClause(key, "==", "value")]
                ),
            ),
        )
        for family, build in families:
            for key in LOG_RESERVED:
                with self.subTest(family=family, key=key):
                    error_pattern = rf"^generic filters cannot target first-class selector field: {re.escape(key)}$"
                    with self.assertRaisesRegex(
                        SelectorError,
                        error_pattern,
                    ):
                        build(key)

    def test_trace_generic_attribute_families_reject_reserved_selector_fields(self) -> None:
        families = (
            ("attribute", lambda key: build_trace_query("project", attributes=[(key, "value")])),
            ("attribute-not", lambda key: build_trace_query("project", attributes_not=[(key, "value")])),
            (
                "attribute-regex",
                lambda key: build_trace_query("project", attributes_regex=[(key, "value")]),
            ),
        )
        for family, build in families:
            for key in TRACE_RESERVED:
                with self.subTest(family=family, key=key):
                    error_pattern = rf"^generic filters cannot target first-class selector field: {re.escape(key)}$"
                    with self.assertRaisesRegex(
                        SelectorError,
                        error_pattern,
                    ):
                        build(key)

    def test_legitimate_generic_fields_and_metadata_remain_supported(self) -> None:
        logs = build_log_selector(
            "project",
            "service",
            fields=[("http.status_code", "200"), ("message", "ready")],
            contains_fields=[("message", "read"), ("meta.route", "/health")],
            glob_fields=[("meta.host", "web*")],
            regex_fields=[("http.route", r"^/health")],
            numeric_fields=[("latency_ms", ">=", "10")],
        )
        self.assertIn('http.status_code=="200"', logs)
        self.assertIn('message=="ready"', logs)
        self.assertIn('message=*"read"', logs)
        self.assertIn('meta.route=*"/health"', logs)
        self.assertIn('meta.host="web*"', logs)
        self.assertIn('http.route=~"^/health"', logs)
        self.assertIn("latency_ms>=10", logs)

        traces = build_trace_query(
            "project",
            attributes=[("http.route", "/health")],
            attributes_not=[("meta.region", "test")],
            attributes_regex=[("http.method", "GET|HEAD")],
        )
        self.assertIn('http.route="/health"', traces)
        self.assertIn('meta.region!="test"', traces)
        self.assertIn('http.method=~"GET|HEAD"', traces)

    def test_cli_rejects_reserved_fields_for_logs_and_traces(self) -> None:
        log_attempts = (
            ("--field", "project=value"),
            ("--contains-field", "service=value"),
            ("--glob-field", "trace.id=value"),
            ("--regex-field", "log_group_id=value"),
            ("--number-field", "span.id=1"),
        )
        for option, value in log_attempts:
            with self.subTest(option=option):
                code, payload = self._run(
                    ["logs", "query", "--project", "project", "--service", "service", option, value]
                )
                self.assertEqual(2, code)
                self.assertEqual("cli_error", payload["error_code"])
                self.assertEqual(
                    "generic filters cannot target first-class selector field: "
                    + value.split("=", 1)[0],
                    payload["error"],
                )

        trace_attempts = (
            ("--attr", "project=value"),
            ("--attr-not", "span.status=value"),
            ("--attr-regex", "span.duration=value"),
        )
        for option, value in trace_attempts:
            with self.subTest(option=option):
                code, payload = self._run(["traces", "query", "--project", "project", option, value])
                self.assertEqual(2, code)
                self.assertEqual("cli_error", payload["error_code"])
                self.assertEqual(
                    "generic filters cannot target first-class selector field: "
                    + value.split("=", 1)[0],
                    payload["error"],
                )

    @staticmethod
    def _run(argv: list[str]) -> tuple[int, dict[str, object]]:
        output = StringIO()
        with redirect_stdout(output):
            code = main(argv)
        return code, json.loads(output.getvalue())


if __name__ == "__main__":
    unittest.main()
