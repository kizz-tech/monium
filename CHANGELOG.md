# Changelog

## 0.2.0rc1 — 2026-08-11

- Reframed the package as an explicitly offline, credential-free toolkit.
- Added `logs query`, typed repeated selector clauses, critical-path support,
  strict trace literal semantics, and HTTPS-origin validation.
- Added bounded NDJSON/JSON/CSV/text readers with neutral and OpenTelemetry
  normalization, AnyValue handling, provenance, bounded unknown-field
  preservation, structured errors, and summary-only omission markers. Records
  over the field cap fail closed; output is independently capped by bytes and
  JSON nodes with explicit row-omission warnings and an exact final CLI-envelope
  size check.
- Added optional non-secret TOML/environment configuration with deterministic
  CLI precedence and effective-value echoing.
- Rebuilt packaging and CI for Python 3.11–3.14, single-build verified and
  attested release assets, metadata validation, and fresh-install smoke tests.
- Breaking change: removed the legacy path/status selector shortcuts and their
  Python keyword arguments; use generic typed field filters instead.
- Duration selectors accept `us`, `ms`, `s`, `m`, and `h` (not `ns`, `µs`, or
  `d`). Critical-path selectors use `span.critical_path` PRESENT/ABSENT.
- Added `monium capabilities`, which reports offline support and explicitly
  marks native live Alerts/Logs reads unavailable without probing credentials,
  network, or a browser. Private console APIs are not packaged as providers.
- Documented the fail-closed live-read release gate. No speculative provider,
  transport model, alert wire schema, or live plugin API is packaged in this
  offline release candidate.
- Rejected generic filters that attempt to override first-class project,
  cluster, service, log-group, trace, or span scope; sanitized config/export
  read errors so credential-like path values are not echoed.

## 0.1.0 — 2026-08-11

- Initial offline selector builders and NDJSON parser.
