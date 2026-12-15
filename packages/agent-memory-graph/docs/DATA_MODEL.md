# Data model

## Sources

Each source identifies an importer or a local event stream. Configuration metadata should contain only non-sensitive settings.

## Raw events

`raw_events` is the durable event history. Importance ranking never deletes or replaces these records.

| Field | Purpose |
| --- | --- |
| `source_id` | Originating source |
| `external_id` | Source identifier or stable importer-generated identifier |
| `event_type` | Conversation, message, file, or other event kind |
| `title`, `content` | Human-readable event text |
| `content_hash` | Deduplication and change detection |
| `source_ref` | Local path, URL, thread, or message reference |
| `metadata_json` | Additional non-secret source metadata |
| `occurred_at`, `imported_at` | Source and ingestion timestamps |

## Importance tiers

`event_importance` stores a score, reasons, and the latest ranking time for a raw event. The tiers are:

- `core`: durable decisions, instructions, handoffs, and project facts.
- `supporting`: logs, reports, quality checks, errors, and output records.
- `archive`: low-signal status updates and older session details.

These tiers affect default retrieval; they do not alter the raw event.

## Knowledge graph

Projects, tasks, and entities provide optional organization around imported events. Relations connect entities with predicates such as `belongs_to`, `uses_tool`, `depends_on`, `resolved_by`, and `related_to`. Each derived record can retain a `source_event_id` for traceability.
