from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from monium_cli.cli import main
from monium_cli.config import ConfigError, resolve_config


class ConfigErrorRedactionTests(unittest.TestCase):
    """Config failures stay bounded and never echo user-controlled paths."""

    CANARY = "MONIUM_CONFIG_CANARY_BEARER_TOKEN_7f9e"

    def _path(self, directory: str, suffix: str = "toml") -> Path:
        return Path(directory) / f"monium-{self.CANARY}.{suffix}"

    def _assert_direct_error(self, path: Path, code: str) -> ConfigError:
        with self.assertRaises(ConfigError) as raised:
            resolve_config(config_path=path)
        error = raised.exception
        self.assertEqual(code, error.code)
        self.assertNotIn(self.CANARY, str(error))
        self.assertNotIn(str(path), str(error))
        return error

    def _assert_cli_error(self, path: Path, code: str) -> dict[str, object]:
        output = StringIO()
        with redirect_stdout(output):
            exit_code = main(["--config", str(path), "logs", "query", "--project", "scope"])
        self.assertEqual(2, exit_code)
        raw = output.getvalue()
        self.assertNotIn(self.CANARY, raw)
        self.assertNotIn(str(path), raw)
        payload = json.loads(raw)
        self.assertFalse(payload["ok"])
        self.assertEqual(code, payload["error_code"])
        self.assertIsInstance(payload["error"], str)
        self.assertNotIn(self.CANARY, payload["error"])
        self.assertNotIn(str(path), payload["error"])
        return payload

    def test_missing_path_is_redacted_in_exception_and_cli_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._path(directory)
            self._assert_direct_error(path, "config_missing")
            self._assert_cli_error(path, "config_missing")

    def test_directory_path_uses_bounded_unreadable_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._path(directory, "directory")
            path.mkdir()
            self._assert_direct_error(path, "config_unreadable")
            self._assert_cli_error(path, "config_unreadable")

    def test_invalid_utf8_is_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._path(directory)
            path.write_bytes(b"project = \"ok\"\n\xff\n")
            self._assert_direct_error(path, "config_invalid_utf8")
            self._assert_cli_error(path, "config_invalid_utf8")

    def test_invalid_toml_is_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._path(directory)
            path.write_text("project = \"unterminated\n", encoding="utf-8")
            self._assert_direct_error(path, "config_invalid_toml")
            self._assert_cli_error(path, "config_invalid_toml")

    def test_unknown_key_does_not_echo_key_or_credential_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._path(directory)
            path.write_text(
                f'"{self.CANARY}" = "Bearer {self.CANARY}"\n',
                encoding="utf-8",
            )
            self._assert_direct_error(path, "config_unknown_key")
            self._assert_cli_error(path, "config_unknown_key")


if __name__ == "__main__":
    unittest.main()
