# Ingestion contract

Every importer produces normalized raw events with these required fields:

- `source_name` and `source_type`
- `event_type`, `title`, and `content`
- `content_hash` and `source_ref`
- non-sensitive `metadata`

Importers preserve enough source identifiers to trace an event back to its input. File importers may record a local path; conversation importers should record stable thread or message identifiers. Importers normalize line endings, skip unsupported binary content, and avoid changing the meaning of source text.

Before persistence, importers redact common credential patterns. Hashes are computed from the redacted content. Importers should deduplicate using a source identifier or content hash, continue after an isolated record error, and return inserted, skipped, and failed counts with concise error details.

Adapters can cover Codex, Claude Code, Gemini, Hermes, and local files while sharing the same event contract.
