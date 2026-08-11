# Security policy

Monium CLI v0.1.0 is intentionally offline. It does not authenticate to
Monium, store credentials, upload files, execute shell commands, or collect
telemetry.

Do not include secrets or private log exports in bug reports. For a suspected
security issue, contact the repository maintainers privately before public
disclosure. Include a concise reproduction that uses synthetic identifiers
and omit credentials, tokens, cookies, and customer data.

The selector builders reject control characters and unsafe project/field names;
they are not a substitute for reviewing data before sharing a generated URL.
