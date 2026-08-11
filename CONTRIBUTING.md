# Contributing

Thanks for helping improve Monium CLI. Keep changes small and focused.

## Local checks

Use Python 3.11 or newer and run:

```console
make test
make check
make build
```

Runtime code must remain standard-library-only. Tests must be deterministic,
offline, and must not launch a browser or use credentials. Add or update unit
tests for behavior changes and keep JSON output stable for automation.

Please do not add Monium credentials, exported production data, or secrets to
issues, commits, fixtures, or logs. By submitting a contribution, you agree
that it may be distributed under the Apache-2.0 license in this repository.
