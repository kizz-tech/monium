# Contributing

Contributions to the current offline release line should keep the project
credential-free and based on Python's standard library at runtime. Do not add
uploads, background telemetry, private-project fixtures, private console
gateways, browser/session fallbacks, or custom live endpoints. A future live
provider is acceptable only after the official API contract and every release
gate documented in the README and SECURITY policy are available and tested.

Before opening a pull request:

```console
make test
make check
make build
```

Tests are table-driven `unittest` cases and must not require network access or
credentials. New parsers should enforce input bounds, preserve source
provenance and unknown fields, and emit structured errors without tracebacks.
Selector changes should keep typed operators and reject ambiguous/raw
injection. Update the README and CHANGELOG when public behaviour changes.

Use focused commits and include the exact validation commands in the pull
request description. Release publication is handled by maintainers through the
tag workflow; this project does not publish to PyPI.

## Maintainer release checklist

1. Confirm the working tree contains only the intended release changes and the
   package version matches the planned `v<version>` tag.
2. Run `make test`, `make check`, `make build`, strict Twine validation, and
   fresh-install smoke tests for both wheel and sdist.
3. Push the commit through a pull request and wait for every Python CI matrix
   job to succeed before merging.
4. Create an annotated, version-matching tag from the verified `main` commit,
   for example `git tag -a v0.2.0rc1 -m "Monium CLI v0.2.0rc1"`.
5. Push only that tag, wait for the Release workflow, then verify the public
   release state, asset count, `SHA256SUMS`, provenance, and a fresh install of
   the downloaded wheel.

Never move or reuse an existing release tag. Publish a corrective version and
revert through normal review if a release candidate is defective.
