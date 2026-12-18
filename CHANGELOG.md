# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **Source username written to the manifest**: `metabase-export` masked the password and tokens in
  `manifest.json` but wrote `source_username` as is, so a committed export exposed the account's
  e-mail. It is now masked too. Manifests exported earlier keep the old value until re-exported.
- **Dashboard questions duplicated on re-import**: Metabase omits dashboard questions from
  `GET /api/collection/:id/items` unless `show_dashboard_questions=true` is passed, so the
  lookup of existing target objects never found them and every conflict strategy created
  them again. The import and `--dry-run` lookups now request them, and an overwrite no longer
  sends `dashboard_id: null` for a card whose parent dashboard is imported later (#84).
- **Dashboard parameters pruned on update**: Metabase drops the dashboard-level parameters
  that are referenced as `inline_parameters` by a dashcard when `parameters` and `dashcards`
  are sent within the same `PUT /api/dashboard/:id`. The dashcards keep their references, but
  the parameter definitions disappear, leaving dangling references and no filter rendered on
  the card — on every update, including one with no changes, and re-applying a previous
  version does not repair it. The parameters are now re-applied in a separate, isolated call
  right after the full update, which the server accepts.

### Added

- **Duplicate target detection**: The import now stops before writing anything when several
  exported objects resolve to the same target object — the same name in the same collection for
  collections, cards or dashboards. Previously only one of them reached the target (skipped or
  overwritten depending on processing order) while the run reported `0 failed` and declared
  success. The error lists each group with its source IDs. The new `--allow-duplicate-names`
  flag (import and sync) downgrades it to a warning and keeps the previous behaviour. Under
  `--conflict rename` cards and dashboards are renamed rather than merged, so only colliding
  collections are checked.
  Fixes [#80](https://github.com/Finverity/metabase-migration-toolkit/issues/80).
- **`card_type` in the manifest**: Exports now record each card's Metabase `type` (`question`,
  `model` or `metric`), so duplicate detection and the dry run can tell a metric from a question
  of the same name. Older manifests without the field keep working.
- **`--exclude-databases` export flag**: Skip every card whose database is in a comma-separated
  list of database IDs (e.g. `--exclude-databases "4,24,39"`). Useful for legacy instances with
  questions pointing to databases that no longer exist (such as the removed Google Analytics
  driver), which previously forced manual edits to `manifest.json` to get the import past
  database-mapping validation. Skipped cards are logged and counted in the export summary;
  dashboards still export in full, and dashcards referencing excluded cards are dropped
  gracefully on import. Also available on `metabase-sync`.

### Changed

- **`--dry-run` is now target-aware**: The plan is resolved against the target instance and each
  object is labelled `[CREATE]`, `[UPDATE]`, `[SKIP]` or `[RENAME]` according to the conflict
  strategy, followed by a one-line summary. Previously every object was reported as `[CREATE]`
  regardless of the target's contents, so the plan and the outcome disagreed completely on any
  target that already held the objects, and an `overwrite` run could not be previewed at all.
  The dry run reads from the target (collection tree, collection items, databases) but never
  writes to it, and it now also validates the database mapping against the target.
  **Breaking:** `--dry-run` now requires reachable, valid target credentials — it previously ran
  fully offline.
  Fixes [#81](https://github.com/Finverity/metabase-migration-toolkit/issues/81).
- **Unit test coverage raised to 97.76%** (from 86.81%) and the enforced coverage threshold
  raised from 85% to 95%. New suites cover the previously untested branches of
  `lib/remapping/query_remapper.py` (64.79% → 99.86%), `lib/services/export_service.py`
  (74.53% → 99.59%), `lib/remapping/id_mapper.py` and the `parser.error()` paths in
  `lib/config.py`: `tests/test_query_remapper.py`, `tests/test_export_service_internals.py`,
  `tests/test_id_mapper.py`, `tests/test_config_cli_errors.py` and
  `tests/test_misc_coverage_gaps.py`.
- **Metabase v63 support**: New `v63` version option with a dedicated adapter (same MBQL 5
  stages format as v58). Versions v0.59–v0.62 remain unvalidated.
- **Measure migration (v63)**: Measures (Data Studio saved aggregations) are exported into the
  manifest, recreated on the target with remapped table and field IDs (matched by table + name
  for idempotency), and `["measure", {...}, id]` aggregation references in card queries are
  remapped.
- **`--include-library` export flag (v63)**: Includes the Library (Data Studio) collection
  subtree, which Metabase v63 excludes from the collection tree by default.
- **Document detection (v63)**: Documents found in collections are counted and reported with a
  warning during export (document migration itself is not yet supported).

### Fixed

- **Dashboard question `collection_id` mismatch**: Cards created directly within a dashboard
  ("dashboard questions") were imported with their raw source `dashboard_id`, which points to a
  dashboard that doesn't exist yet on the target (dashboards import after cards). The target
  instance rejected the request with `Mismatch detected between Dashboard's collection_id
  (null) and collection_id (<n>)`. The importer now clears `dashboard_id` on initial card
  creation/update and relinks the card to its parent dashboard once that dashboard has been
  imported.
- **"table" template-tag remapping (v63)**: Table Variables store a raw source table ID
  (`table-id`) and filter field IDs (`source-filters[].field-id`); both are now remapped on
  import instead of being copied verbatim and resolving to the wrong table on the target.
- **Parameter `label_field` remapping (v63)**: Filters sourcing dropdown values from another
  card can specify a separate label column; `values_source_config.label_field` is now remapped
  alongside `value_field`.
- **Dashcard `inline_parameters` preserved (v63)**: Header- and card-level filter-widget
  placement is no longer dropped when dashcards are rebuilt on import.
- **Collection permission revocations propagated**: Metabase 0.56.13+ omits "none" entries from
  the collection permissions graph, and PUT only overwrites pairs present in the request. The
  importer now sends explicit "none" for mapped group/collection pairs absent from the source
  graph, so source-side revocations no longer become inherited access on the target
  (Administrators excluded; the "root" collection is never synthesized).
- **Card parameter value source remapping**: Card filters that source dropdown values from
  another card (`parameters[].values_source_config.card_id`) kept staging card IDs on import,
  causing `parameter_card` foreign key failures. These references are now treated as card
  dependencies during export and remapped on import (or dropped if the source card is missing).
- **Temporal-unit template-tag field remapping**: Time-grouping variables (e.g. `date_grouping`)
  use template-tag type `temporal-unit` and were left with staging field IDs while `dimension`
  tags remapped correctly. Field IDs in `temporal-unit` tags are now remapped as well.
- **List-form template-tags field remapping**: Metabase v0.63+ exports `template-tags` as a list
  of tag objects rather than a name-keyed dict (PR
  [metabase#77133](https://github.com/metabase/metabase/pull/77133)). Import only remapped the
  dict shape, so field filters such as `date_range` (`dbo.DimDate.Date`) kept source field IDs
  and resolved to unrelated fields on the target (e.g. `MonthDate`). List-form tags are now
  remapped the same way as dict-form tags.

## [1.2.0] - 2026-03-20

### Added

- **Metabase v58 support**: Full support for Metabase v0.58.x
  - New `V58` enum value and `V58Adapter` implementation
  - Handles nullable card fields introduced in v58: `dashboard_tab_id`, `entity_id`, `parameter_mappings`
  - Same MBQL 5 (stages) query format as v57
  - New `docker-compose.test.v58.yml` for integration testing
  - Run with `MB_METABASE_VERSION=v58` or `--metabase-version v58`
- **Permissions Migration**: Export and import permission groups and access control settings
  - Export permission groups with `--include-permissions` flag
  - Import and apply permissions with `--apply-permissions` flag
  - Automatic remapping of group IDs, database IDs, and collection IDs
  - Solves "403 Forbidden" errors after migration
  - Comprehensive documentation in `doc/PERMISSIONS_MIGRATION.md`
- **Improved Permissions Logging**: Reduced log spam with batch reporting
  - Unmapped collections reported once at INFO level
  - Unmapped databases reported once at WARNING level
  - Summary report after permissions import
- Preparing for initial PyPI release
- Comprehensive test suite
- CI/CD pipeline with GitHub Actions
- Code quality tools (black, ruff, mypy)
- Community guidelines and contribution documentation

### Changed

- **Collection rename strategy behavior**: `--conflict rename` now reuses the existing
  target collection and applies renaming at the card/dashboard level only. Previously,
  a new collection with a unique name (e.g., "My Collection (1)") was created alongside
  the existing one.

### Fixed

- **Permissions Import 409 Conflict**: Fixed revision number conflict when applying permissions
  - Now fetches current revision from target instance before applying
  - Prevents "someone else edited the permissions" errors
- **v57 pMBQL `source-card` dependency extraction**: Metabase v57 changed query format from
  `"source-table": "card__123"` (string) to `"source-card": 123` (integer). The topological
  sort only looked for the string format, causing cards with v57 references to be imported in
  wrong order.
- **v57 pMBQL metric card references in export**: The export service did not discover
  `source-card` integer dependencies during dependency traversal, and the query remapper did
  not remap metric card IDs in the pMBQL `["metric", N, {...}]` tuple format.
- **Metric/question card conflict resolution**: Metric cards (`type: "metric"`) and question
  cards (`type: "question"`) can share the same name. During import with `--conflict overwrite`,
  the toolkit matched by name only, so importing a metric card would overwrite a same-named
  question card. Fixed by adding `card_type` parameter to `find_existing_card()` and filtering
  by Metabase model type.
- **Metric cards excluded from collection listing during export**: The export collection listing
  only requested `model: "card"` and `model: "dashboard"`, missing `model: "metric"`. Metric
  cards were silently dropped from exports.

## [1.0.0] - 2025-10-07

### Added

- Initial release of Metabase Migration Toolkit
- Export Metabase collections, cards (questions), and dashboards
- Import with intelligent database remapping
- Recursive dependency resolution for cards
- Conflict resolution strategies (skip, overwrite, rename)
- Dry-run mode for safe preview of import actions
- Comprehensive structured logging with configurable levels
- Retry logic with exponential backoff for API requests
- Multiple authentication methods (username/password, session token, personal token)
- Environment variable support via .env files
- Progress bars for long-running operations
- Manifest file generation for export tracking
- Collection hierarchy preservation
- Support for archived items (optional inclusion)
- Selective export by root collection IDs

### Security

- Credentials handled securely via environment variables
- Passwords and tokens masked in logs and export files
- No sensitive data exposed in error messages

[Unreleased]: https://github.com/yourusername/metabase-migration-toolkit/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/yourusername/metabase-migration-toolkit/compare/v1.0.0...v1.2.0
[1.0.0]: https://github.com/yourusername/metabase-migration-toolkit/releases/tag/v1.0.0
