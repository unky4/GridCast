"""Source ingestion: HTTP clients, parsing/validation, loading and orchestration.

Module map (extract -> transform/validate -> load):

- ``http``: one bounded, retrying JSON-over-HTTP client shared by both sources;
- ``elexon``: INDO demand request planning and response validation;
- ``open_meteo``: hourly city weather forecast request and response validation;
- ``load``: short database transactions that record batches and upsert rows;
- ``pipeline``: ``backfill`` and ``ingest`` orchestration and run status rules;
- ``fixtures``: SYNTHETIC offline stand-ins for both APIs (tests and fixture runs).
"""
