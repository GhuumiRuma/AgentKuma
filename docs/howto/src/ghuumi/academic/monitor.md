# `src/ghuumi/academic/monitor.py`

`check_updates` uses Crossref's documented `updates:DOI` filter to retrieve
editorial notices for a work. It validates target identity, preserves metadata
provenance, maps update types and records explicit success/error/partial state.
Queries are capped at 100 records and incomplete scans are labeled partial.
Provider absence of notices is never proof of no corrections.

`check_batch` selects never/least-recently checked DOI works, reports per-source
failures, and limits batches to 20. `UpdateMonitor` schedules those batches only
when enabled by `academic.monitor_interval_s`; its default is zero/manual-only.
It shares the server's two network slots and joins an in-progress thread on
shutdown. Only one server process should enable periodic monitoring.

Exception details are never client data here. `check_updates` persists the fixed
message `"Editorial update check failed."`, and `check_batch` returns that same
message for each failed source. The original exception remains in server logs
and is still raised by a direct single-source call. This keeps the batch API,
`/monitor/status`, and persisted `update_check` responses free of provider or
database diagnostic text.

Do not automatically generate reviewed criticism, credentials or copying
permission from a provider report. Human notice confirmation is handled
transactionally by `Catalog.review_notice`.
[Configuration and limits](../../../../ACADEMIC.md#corrections-concerns-and-retractions).

DOI normalisation lives in `models.normalized_doi`, shared with open-access lookups;
this module re-exports it for existing imports.
