# Security and privacy

## Local-first behavior

The package stores event data in a local SQLite database and does not transmit it to a third-party service. Treat imported conversations and project files as sensitive user data. Keep generated databases, exports, and source captures out of public repositories.

## Credentials

Do not intentionally ingest API keys, access or refresh tokens, cookies, passwords, private keys, or recovery codes. The redaction layer masks common credential forms before records are saved. Redaction is defense in depth, not a guarantee that every secret format is detected; review inputs and exports before sharing them.

## Local files and permissions

Import only files the current user is authorized to read. The CLI accepts explicit paths and uses user-home defaults for supported local state directories. Store the SQLite database and context exports in directories with appropriate local permissions.

## Reporting issues

When reporting a security issue, include the affected version and a minimal reproduction. Remove private event content and credentials from reports.
