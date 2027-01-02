# Database schema and data dictionary

This guide describes the implemented app database, not Home Assistant Recorder.
The authoritative SQLAlchemy Core registry is
[`storage/adapters/lifecycle/schema.py`](../../src/open_energy_planner/storage/adapters/lifecycle/schema.py).
All registered tables use the same app-owned engine: SQLite by default, or PostgreSQL,
MariaDB or MySQL. The HA integration exchanges API messages and never reads SQL.
The PostgreSQL driver bounds client I/O waits to thirty seconds in addition to
server statement and lock timeouts. Operational wait failures close the failed
connection before cleanup or pool reuse. PostgreSQL's five-second connection
timeout applies per address and connection attempt. Name resolution and trying
multiple addresses can take longer. Pool admission has a separate five-second
bound. MariaDB/MySQL retain thirty-second
read/write bounds and SQLite retains its five-second busy timeout. These limits
apply to operations across the existing shared schema without changing stored
documents, table ownership or transaction contracts. A client timeout never
establishes that an attempted write committed or permits a success response.
See [the plan archive guide](PLAN-ARCHIVE.md) for deployment, backup and cross-backend transfer.

The installation definition optionally stores `monthly_peak_target_kw` in kW
and `monthly_peak_entity` as a Home Assistant power sensor identifier. The
original plan retains its `monthly_peak` input and `monthly_peaks` forecast
rows, in kW and scoped to the installation's calendar month. The active state
JSON holds at most one pending `monthly_peak_notice` with its original plan
ID, and up to eight `monthly_peak_seen` receipts keyed by month and configured
target. Saving a plan commits its warning with that plan. Acknowledging a
warning updates the active state without altering original plan evidence.

## Storage conventions

`SqlDocuments.transaction` can enroll related document adapters from the same
engine at its outer boundary. Every enrolled namespace uses the same connection
until commit or rollback, then releases its pending connection. Existing nested
single-adapter writes reuse that connection. Late enrollment and mixed engines
are rejected. The context yields whether it owns the commit. Coupled appliance
saves must own that boundary so an external transaction cannot defer commit
until after in-memory configuration is installed. EV and thermal saves update
their `planning` pointers and `demand/consumer-settings.json` atomically. A removed
typed source also leaves the active consumer selection, while independent sources
and immutable measurement, model, request and settings archives remain retained.
Neither configuration is installed in memory before the shared commit succeeds.
No table, column, index or stored JSON shape is added by this coordination.

- `PK` identifies every component of a primary key. `FK` identifies an enforced
  SQL foreign key. All columns are non-null unless explicitly marked **nullable**.
- Canonical SHA-256 values occupy 32 binary bytes. Application readers still
  expose lowercase hexadecimal strings. The price-version dictionary preserves
  opaque legacy versions as UTF-8 and stores canonical hashes in 32 bytes.
  Hashes identify content and JSON payloads can contain installation/entity data.
- `String(n)` is bounded text. `Integer` stores integers. `Double` stores approximate
  numeric values. JSON data uses binary payload columns. MySQL and MariaDB use
  InnoDB/utf8mb4 and `text_key(...)` preserves case-sensitive comparisons there.
- SQL instant columns store signed UTC microseconds since the Unix epoch. Calendar
  `day` columns represent dates. Original timestamp strings in immutable JSON
  retain their precision and offset, including both repeated local DST quarters.
- Plan field names and price versions use dictionaries with numeric foreign keys
  in their referencing rows. Public plan IDs, document names, provider identities
  and original JSON values retain their logical form.
- Energy is kWh. Power fields declare W or kW through their `_w`/`_kw` suffix.
  Market prices and MAE are
  EUR/kWh. Settlement money is in the evaluation's currency. Negative prices and
  negative financial results are valid. Missing evidence is not replaced by zero.
- Binary JSON payloads use a separate `encoding` column with 0 for original UTF-8
  and 1 for zlib. Hashes always cover decoded original canonical JSON. The shared
  bounded decoder verifies the compressed stream before domain validation. See
  [compression and retention](PLAN-ARCHIVE.md#retention-and-payload-representation).
- The schema is shared by runtime and backend transfer. There is no ORM object
  graph, database per module or direct connection to HA Recorder. A test-only
  selection-store constructor can create isolated SQLite. App runtime does not use it.

## Startup conversion from schema 1

The version registry runs the conversion before app writers are available.
It copies the released schema into a staged graph in bounded primary-key pages.
It independently reads back the staged rows and compares timestamps, identities,
references and decompressed payload bytes before switching. SQLite and PostgreSQL
switch inside a transaction. MySQL and MariaDB switch all tables with a single
multi-table rename; an owned marker lets the next startup finish index creation
and removal of the old graph after a committed switch. A retry before the switch
rebuilds the staged graph from the intact source. The UI shows preparation, conversion,
verification, index work and startup.

## Capacity read model

Planning projections select required `oep_archive_parts` fields and joined
`oep_archive_values` payloads before decoding. Selected leaves and complete selected
child records retain SHA-256 validation. Omitted root/snapshot content is not
validated by a projection. Full archive reads and transfers retain full hashes.
This adds no tables, persisted caches, columns, indexes or JSON contracts.
The app-local single-result scenario cache does not bypass fresh archive reads,
retention or current contract valuation. See [archive reads](PLAN-ARCHIVE.md).

Settings > Data storage reads the active engine through authenticated
`GET /v1/storage`. This live read does not write history or prune retained data.
Its `observed_at` is the UTC probe completion time with microseconds.
On opening the page, the Database card uses the latest saved daily observation
returned by the history endpoint, including its backend and estimation status.
The daily worker refreshes the current day's stored observation at app startup,
so this saved view includes the startup measurement. No saved observation means
unknown size. Available space still uses live volume evidence. An explicit Refresh switches the card and graph to the same live size
response, marked **Current**. Period changes retain that live snapshot until the
next Refresh. Reopening the page returns to the saved daily view.
If a live view crosses local midnight, later observations wait for Refresh so the
graph does not advance beyond the displayed snapshot. The projection never changes
the stored daily row. A current unknown size remains unknown even when today's
stored measurement was available.
The separate authenticated `/v1/storage/migration` maintenance API manages
cross-backend transfer from the same page. It adds no tables or columns. It copies
and verifies the complete shared registry with writers stopped, then validates
metadata, state and a rolled-back write before releasing the candidate runtime.
Private connection selection and the migration journal stay outside the moving
database. See [database maintenance](STORAGE-MIGRATION-UI.md) for ownership,
startup, interruption and recovery rules.
`database_bytes` is the logical file size including existing WAL and shared-memory
sidecars for file-backed SQLite. These files can change during measurement.
PostgreSQL uses `pg_database_size(current_database())`. MySQL and MariaDB sum
`information_schema.tables.data_length + index_length` for the connected schema.
Those table/index statistics are estimates and depend on the user's visibility.
External sizes include non-OEP tables and exclude server-wide storage overhead.

`disk_total_bytes` and `disk_free_bytes` measure the SQLite file's containing
volume. They are not reserved OEP capacity or quota information. Symbolic links
are resolved before measuring SQLite files and their volume. In-memory SQLite,
SQLite URI connections and external databases return null volume metrics.
The volume probe uses the database file itself so a file mount cannot report
its parent directory's unrelated capacity. If the file is missing, the probe
uses its containing directory while retaining the failed file-size measurement.
No remote failure falls back to application-host disk space. Null means unknown,
never zero. A measurement failure preserves independently available metrics and
sets `measurement_failed`. Exception messages, credentials, paths and database
names are excluded from the response. Reads run in a worker without the planning
state lock. Existing engine connection and SQL timeouts apply.

`status` is `low` when measured free bytes are below 1 GiB or below 5.0% of the
volume. Equality passes. A low reading takes precedence over partial measurement
failure. Otherwise status is `unavailable` on measurement failure, `unknown` when
capacity cannot be measured, or `ok`. This is an on-demand warning in the storage
page, not background monitoring or an HA notification. Refresh retries failures
and removes stale evidence. This read endpoint deletes no data. Independent
background plan/Savings retention follows the archive policy. No blocking
automatic database-file compaction is performed.

## Daily database size table

### `oep_storage_samples`

The storage sampler owns one permanent compact row per installation-local date.
The active engine and shared lifecycle transaction guard serialize the probe and
insert. The primary key prevents repeated daily observations after restart.
All app tables, including this history, transfer through backend migration.
No source connection is needed afterward. Adding this table is additive and
startup creates it without rewriting existing evidence.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `day` | String(10), PK | ISO installation-local sampling date. Ordered and queried inclusively by calendar date. |
| `observed_at` | UTC microseconds | Actual UTC observation timestamp with microseconds. Startup refreshes keep their real time. |
| `timezone` | `String(128)` | Home Assistant installation timezone at observation. Synthetic mode uses UTC. |
| `backend` | `String(32)` | Active SQLAlchemy dialect: sqlite, postgresql, mariadb or mysql. |
| `database_bytes` | `BigInteger`, **nullable** | Nonnegative measured logical bytes using the capacity read model above. Null means unavailable, never zero. The named `oep_storage_nonnegative_bytes` check rejects negative sizes. |
| `database_estimated` | `Boolean` | True for estimated MariaDB/MySQL table/index statistics. |

The worker refreshes the current installation-local date once on app startup,
even before 04:00 or when that date already has a row. It waits for HA timezone
evidence and never invents observations for offline days. After the startup
refresh, the worker checks every sixty seconds and samples after 04:00 in the
installation timezone when the current date has no row. Unknown size is retained
as null. Failed SQL writes retry on the next worker poll, and a failed startup
refresh keeps retrying until it succeeds. Shutdown drains a pending write before
closing the active engine or migrating. The observation clock is read after
acquiring the shared engine guard. A wait across local midnight therefore uses
the new date. A startup refresh records that new date immediately, while the
daily sample waits for 04:00. One writable app process is supported, as for
other lifecycle writers.

Authenticated `GET /v1/storage/history?period=month` returns `period`, inclusive
ISO `start` and `end` dates, the current `timezone`, `sample_hour` and ordered
`samples` containing the columns above, and nullable `latest`. The latter uses
the same row contract and preserves the latest observation at or before `end`,
even when it predates `start`. Empty windows use a descending primary-key query
limited to one row, without scanning all retained history.
Supported periods are `week`, `month`,
`quarter`, `year` and `all`. The default is one calendar month, with month-end
clamping. Week includes seven local dates. Reads run in a worker and never
sample. While the HA timezone is unavailable, the endpoint returns empty samples
and null date bounds and `latest` rather than guessing a UTC calendar window. The primary-key
index supports the date window. There are no foreign
keys or additional indexes. Missing days and nulls break chart lines. Backend
changes also break lines and suppress cross-backend growth comparisons because
the measurement scopes differ. History is not automatically thinned.

## Activity history table

### `oep_activities`

Owned by `storage/adapters/activities.py`. Retains seven days of execution evidence with
no foreign keys. Shared backend transfer copies and verifies this table.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | String(128), PK, binary collation | Opaque execution identity. Intermediate and terminal updates retain one row. |
| `started_at` | UTC microseconds | Aware UTC ISO start timestamp. Indexed with `id` by `oep_activity_chronology` for day paging and retention. |
| `owner` | String(128), binary collation | Business producer identity. Price owners include adapter and market area. |
| `kind` | String(128) | Activity type used by the history filter. |
| `state` | String(128) | `running`, `completed`, `failed`, `interrupted`, `cancelled` or `skipped`. Restart marks running records interrupted. |
| `encoding` | SmallInteger, default 0 | Activity payload encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | Detached finite JSON with ID, owner, kind, title, state, aware UTC start, nullable finish, safe detail, recovery flag, terminal usability, optional process-local terminal sequence and optional display `context`. Context allows a single-line label (160 characters maximum), paired aware UTC `start`/`end` and `waiting_start`/`waiting_end` ranges with end after start, an aware UTC `plan_generated_at`, and `plan_strategy` limited to `minimize cost` or `minimize consumption` when creation time is valid. Optional boolean `app_owned` is admitted only together with a valid bounded label and means the app generated that label for presentation. Its absence or false value keeps the label literal, including configured device names that resemble fallback text, and presentation must not translate it. Optional `plan_id` is one to 128 ASCII letters, digits, underscores or hyphens identifying an existing immutable plan. A referenced archive can subsequently be unavailable. Terminal enrichment preserves the captured work horizon. Invalid fields are omitted independently. No credentials, navigation URLs or raw provider payloads. |

`finished_sequence` orders outcomes sharing a finish timestamp. Startup resumes
above its retained maximum while creating a new live-subscription epoch.
`recovered` marks the first usable completion after a producer/type failure.
Completed requires `usable` to be true. Writes and startup prune records whose
start is over seven days old. Hourly housekeeping also prunes idle installations.
Reads enforce the rolling boundary. Upsert
and pruning share a transaction. Startup batches the interruption updates in
the same recovery transaction as pruning and terminal-outcome reads. Each
interrupted execution keeps its identity, original start, and existing context.
Live replay, availability, schedules and notification projections remain process-local. See [activity events](ACTIVITY-EVENTS.md)
for asynchronous-write limits and subscription recovery.

## Internal archive references

Solid relationships below are SQL foreign keys. Other references, such as a
contract version inside JSON or an evaluation revision in a document, are
application-validated logical references rather than SQL constraints.

```mermaid
erDiagram
    oep_archive_plans |o--|| oep_plan_identities : plan_id
    oep_plan_contexts |o--|| oep_plan_identities : plan_id
    oep_archive_plans }o--|| oep_archive_records : record_ref
    oep_archive_parts }o--|| oep_archive_records : owner
    oep_archive_parts }o--o| oep_archive_records : record_ref
    oep_archive_parts }o--o| oep_archive_values : value_ref
    oep_archive_state }o--o| oep_archive_plans : plan_id
    oep_plan_activations }o--o| oep_archive_plans : plan_id
    oep_activation_contexts |o--|| oep_plan_activations : activation_id
    oep_activation_contexts }o--|| oep_plan_contexts : plan_id
    oep_settlement_evaluations }o--|| oep_settlement_frames : frame_id
    oep_savings_cash_days |o--|| oep_savings_days : day_id
    oep_savings_uncapped_days |o--|| oep_savings_days : day_id
    oep_document_metadata |o--|| oep_documents : document_id
    oep_document_link_owners |o--o| oep_documents : document_id
    oep_document_link_owners |o--o| oep_archive_values : value_id
    oep_document_links }o--|| oep_document_link_owners : owner_id
    oep_document_links }o--|| oep_document_link_targets : target_id
    oep_document_forecast_block_sets |o--|| oep_documents : document_id
    oep_document_forecast_block_sets }o--|| oep_forecast_block_sets : set_id
    oep_forecast_block_set_members }o--|| oep_forecast_block_sets : set_id
    oep_forecast_block_set_members }o--|| oep_forecast_blocks : block_id
```

Parts have exactly one child reference: either a value or another record. Plans,
active state and activation events share plan identities. Settlement evidence is
separate from plans. An evaluation uses activation chronology and recorded context
to determine which advice and installation applied. Source-selection pairs join
published actuals logically on `(area, target)`. Published price events refer
logically to source versions retained in the `prices` document namespace.

## Immutable plans and execution state

Owned by [`SqlPlanRepository`](../../src/open_energy_planner/storage/adapters/lifecycle/sqlalchemy.py).
Publishing commits missing blocks, the immutable plan, activation history and
the current state in one transaction. Reading a historical plan reconstructs and
hash-checks its original content. It does not rerun the solver or apply today's rules.

Original-plan reconstruction joins each record's parts to its value payloads in
one query per record. One read snapshot keeps all numeric references bound to
the same archived evidence throughout reconstruction. Every decoded
leaf and reconstructed record retains its original hash check. Returned documents
are detached, including cache hits for shared nested records.

Background plan repricing projects the `input_snapshot.contract_version` leaf
for its bounded plan batch using the existing plan, parts and values keys. Plans
already using the requested contract need no full reconstruction. The projection
verifies the selected leaf hash and string-or-null contract. It does not verify
the complete parent record. An absent optional version returns null and requires
normal full-plan repricing. Missing plan identities, missing referenced payloads
and corrupt contract leaves fail closed. This changes no stored schema or JSON.
If a batch projection finds corrupt evidence, repricing isolates the affected
plan, records its safe failure status and retains its last successful valuation.
Healthy plans continue and the bounded queue can advance. Database connection
failures still abort the round rather than treating unavailable evidence as valid.

Daily forecast quality projects `forecast_quality_controlled` through the existing
plan, parts and values keys for enabled activation identities. It reads no solver
inputs and verifies each distinct control leaf's content hash and list of entity
IDs. Missing plans and missing or corrupt referenced values fail the read. An
absent optional field contributes no controls, matching older full-plan reads.
This projection verifies the selected leaf rather than the complete plan hash.
After deliberate full-plan thinning, the separately hash-checked control list in
`oep_plan_contexts` supplies the same ownership evidence. Activation identities
resolve through `oep_activation_contexts`. Missing or corrupt evidence still fails
closed rather than making previously controlled loads appear uncontrolled.

### Current plan JSON and archived evidence

New plans capture `comparison_names` and optional `comparison_generated_names`.
The first maps stable device and source identities to display labels. The second
lists identities whose captured label is an app-owned fallback such as `Battery`
or `Solar` because no Home Assistant name resolved. Configured literal names are
not listed. Display copies omit marked, unresolved generated fallback entries from
`comparison_names`, so presentation can supply its localized indexed fallback
without changing the archived document. Older plans without the list keep their
archived comparison names literal. These display labels are outside the solver
input hash.

New plans optionally freeze `reference_policy: unoptimized-loads-v1`. Its
`reference_forecast.service_flows` array has one object per original interval,
with `ev` and `thermal` rows using the same identities, kWh, mean watts,
temperatures and shortfall units as `expected_flows`. These are hypothetical
non-price-driven service quantities for reference charts and billing. They are
not execution commands or measurements. The absence of this policy preserves
legacy fixed EV/thermal service. Shared JSON storage, hashes and cross-backend
transfer preserve the exact policy and reference rows. No SQL schema changes.

The SQL archive schema starts at version 1. The execution document's `schema: 2`
is a separate JSON protocol version. It does not imply a SQL table migration.
Current calculations freeze an `InstallationProblem` under
`input_snapshot.problem` and publish per-device installation flows:

| Member | Current meaning |
| --- | --- |
| `intervals` | Contiguous absolute start/duration, buy/sell prices, household/PV energy, per-source PV quantities and optional original `control_group`. Billing splits retain each original control decision. |
| `inverters` | Stable converter identities, AC ratings, scalar fallback efficiency and topology. Optional `charge_stages` and `discharge_stages` each hold `power_w` at the AC port and the efficiency fraction for that direction. A hybrid curve ends at the shared AC rating. A dedicated inverter curve can end below that rating and caps the AC power in that direction. |
| `batteries` | Per-device `device_id`, `inverter_id`, nested battery capacity/initial stock/reserve/charge ceiling/terminal limits/cell losses, `wear_cost_per_kwh` in contract currency per internal kWh discharged, recovery state, DC efficiency and grid-following permission. The optional `maximum_kwh` ceiling defaults to the physical capacity when absent and caps planned charging while allowing a measured state above it to discharge. `calibration_charge` indicates an open charging window and `calibration_hold_until` records an observed hold's expected end as an aware ISO instant. Optional `calibration_hold_hours` freezes the configured hold duration in elapsed hours. `calibration_earliest_at` and `calibration_due_at` freeze the lower and upper completion bounds as aware ISO instants. Legacy plans can omit the bounds and duration. Optional `charge_soc_limits` and `discharge_soc_limits` contain increasing `soc_percent` thresholds and battery-terminal `power_w` limits. Charging thresholds cover [0, 100) and discharge thresholds cover (0, 100]. A charging threshold at 0% or a discharge threshold at 100% covers the first band in that direction without an empty unrestricted band. |
| `pv_sources` | Source identity, converter connection and on/off curtailment capability. |
| `grid_import_limit_w`, `grid_export_limit_w` | Aggregate installation connection limits. |
| `connection_phases`, `ev_phase_configured` | Optional grid count (1 or 3) and whether a charge point has phase wiring. Archived simulation uses the saved values. Missing count and false or omitted EV wiring preserve legacy behavior. Inverter and EV work entries may also omit their `phase` when unassigned. |
| `export_bonuses` | Aligned compiled aggregate-grid-export rules with chronological counters and quotas. No inert singular `bonus` member or source-attribution bonus contract. |
| `terminal_valuations` | Frozen per-device terminal rate, useful inventory volume and economic reserve. `reserve_kwh` is the maximum of the physical minimum and the energy at the highest zero-watt discharge threshold. `usable_kwh` is capped at capacity minus that economic reserve. A physically valid closing state below the economic reserve receives zero terminal credit. |
| `appliances`, `ev_work`, `thermal_work` | Immutable work/session/comfort inputs governed by their independent validators. |
| `reserve_checkpoints` | Original interval boundaries used for ordered reserve recovery after billing/command refinement. |
| `ere_credits` | Frozen Dutch ERE projections for the booking periods covered by the plan. Each entry has aware `start` and exclusive `end` instants, participating `point_ids`, net `rate` in EUR per eligible kWh, measured `measured_charge_kwh` and `measured_import_kwh`, projected `future_charge_kwh` outside the plan, and projected `background_import_kwh`. The latter estimates gross import excluding charging attributed to the eligible charge points. An empty array indicates the round has no usable ERE projection. |

Common `Interval`, `Battery`, `Costs`, `Status`, `SolveOptions` and `SolveResult`
Python contracts remain shared. Former single-network/shared-bus problem builders
and source-to-sink flow facades are not an alternate current JSON contract. Each
`expected_flows` entry retains aggregate grid import/export and identified
battery, inverter, solar, EV and thermal outcomes. Original `independent_costs`,
bonus results, immutable input hash and version evidence remain auditable.

When calibration affects a plan, `battery_calibration` maps its device IDs to
`hold_hours`, the configured duration in elapsed hours, `hold_until`, an aware
ISO instant or null, and `estimated`, which is true for a hold based on a
forecasted full charge. This projection describes the original plan. It does
not extend command validity or record measured completion. Forecast steps
return to ordinary control at the first full control interval after the expected
hold end. Plan validity ends before any fixed discharge or local grid regulation
that relies on that forecasted completion.

`independent_costs.ere_income` records the estimated incremental ERE proceeds
in EUR for the selected plan, with zero when the round has no ERE proceeds.
`cash_cost` retains supplier purchase, sale and export bonus amounts and
battery wear. The optimized `objective` subtracts terminal inventory value
and estimated ERE income from `cash_cost`.

Plans with an ERE projection include `ere.periods`, an array of booking
`start` and exclusive `end` instants and eligible session IDs in `sessions`.
`ere.expected_income` repeats the estimated `independent_costs.ere_income`
for inspection. `ere.timing` maps session IDs to `same` or `changed` when
the tariff-only comparison establishes the result. A missing session entry
means its timing effect is unconfirmed. This evidence is optional in retained
plans.

Schema-3 `steps[].devices` contains authoritative typed per-device commands.
`steps[].grid_control_mode` is `zero_grid`, `inactive` or `solar_surplus` and is
stored in both the full plan record and the detached historical context.
A `solar_surplus` step identifies its one charge-only follower by the signed
`fallback_power_w` on its `follow_grid_target` command. This is the original
fixed charge and caps the follower's charging magnitude. HA receives a
charge-only command with that cap and without a fixed fallback. Original billing flows
remain separate from merged control steps. Appliance schedules, EV session
context and thermal context retain their execution safeguards.

The archival read path preserves original JSON and its content hashes.
New battery step records carry an optional `dispatch` JSON object with the
execution mode, objective, charge source, discharge destination and planned
charge and discharge limits in terminal DC watts. The plan can record a boolean
`island_mode` for current execution. The optional `island_horizon_shortened`
is true when the stored intervals cover a shorter validated prefix after the
full island horizon was proved infeasible. An absent value means no such
shortening was recorded. `input_snapshot.problem.islanded` is true for the
zero-grid physical model that allows fractional battery forecasts outside
calibration. Replay restores it as false when it is absent, preserving the
original whole-watt model for older snapshots. The archive retains the exact
prefix input and result. Archive table columns and previously saved records
keep their layout.
Executable advice requires the current plan wire schema.

### `oep_archive_meta`

Shared schema version for the entire active database. The singleton row uses
`id = 1`. Cross-backend transfer copies the version together with the other
data and verifies compatibility before releasing the target. A compatible
schema 2 or 3 source is copied and verified in its original form. The transfer
advances the destination marker within its transaction. Both the startup and
managed routes use this operation. The source keeps its original version. A
destination with a pending schema conversion marker must finish that update
before it can be replaced.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Integer, PK | Singleton schema identity. |
| `version` | Integer | Current database layout and durable invariants. Independent of build numbers and JSON protocol versions. |

#### Schema version changes

[`schema_versions.py`](../../src/open_energy_planner/storage/adapters/lifecycle/schema_versions.py)
owns the version and ordered conversion registry. Version 1 is the initial release
installation baseline. It uses the existing tables with publication-time
plan and reference indexes. The first open of an empty database builds the
current schema directly. Startup checks the version before creating tables
or reading active state. A populated archive with missing metadata, an
unregistered older version or a newer version is rejected with its data intact.
An unsupported version logs one error that names the found version, the app
version and build, the supported schema version and the recovery step. This is
expected configuration evidence, so the log has no exception traceback and the
maintenance status reports the failed startup.

For a new supported version, increment `SCHEMA_VERSION` and register its
named `SchemaConversion` keyed by the immediately preceding version. The function
receives the shared SQLAlchemy connection. It verifies and changes only the
owned data before returning. The runner checks the entire path first and records
each completed step in order. A failed transactional change rolls back the
writes and version together. DDL on MariaDB and MySQL can commit implicitly.
Design DDL steps for idempotent restart and a documented backup/restore path,
and test interrupted steps on each real backend. Do not scatter conversions
across readers, writers or background jobs.

For a registered schema conversion, the managed startup gateway can serve
**Updating the database** while the archive runtime is closed. Use
`report_schema_progress` in the conversion with a fixed `SchemaPhase` and,
when known, the completed and total record counts for that phase. Leave both
counts absent for indeterminate work. The runner supplies the conversion label,
step number and total steps. Saving, storage release and startup are outside
the conversion count. The progress endpoint exposes that metadata, the phase,
optional counts and the startup result. Runtime admission follows a successful
schema transaction and startup. Progress belongs to the current process
attempt and starts over if an interrupted conversion runs again.

Version 5 splits appliance state into immutable device and task versions.
The current state and existing historical snapshot identities retain a compact
manifest of numeric document IDs and the exact reconstruction metadata.
Each version identifies the device independently of its manifests. Identical
content for a device or task reuses its existing version. Appliance
writes commit state, versions and explicit links in their existing transaction.
A version becomes eligible for normal retention after its last protecting
reference disappears and the version passes the 30-day age cutoff. Recorder
captures and canonical task documents use their own contracts.

The 4-to-5 conversion walks existing snapshots in bounded batches, preserves
their identity and retention timestamp, and checks exact reconstruction before
committing. An unknown snapshot payload stops the upgrade and leaves the prior
archive intact. Legacy snapshot payloads are interpreted during conversion and
verification of older transfer sources. Regular reads require a converted
manifest. SQLite uses the shared durable storage-release marker and compacts
once after all conversion steps commit.

Version 3 adds phase configuration to existing JSON documents in
`oep_documents.payload`. The table, binary payload encoding and namespace/name
constraints are unchanged. The schema 2-to-3 conversion preserves historical
documents and content hashes. Missing settings are interpreted by the domain
readers and populated on a subsequent explicit save.

| Stored document | JSON field | Type and meaning |
| --- | --- | --- |
| `installation/<version>.json` | `connection_phases` | Optional integer 1 or 3. Missing values infer 3 above 9,200 W aggregate import and 1 at or below it. |
| `installation/<version>.json` | `fuse_a` | Optional nonnegative amperes per phase for the installation summary and setup suggestion. Zero or absence skips the suggestion. |
| `installation/<version>.json` | `phase_voltage_v` | Optional nominal line-to-neutral voltage in V, derived from the installation country for the setup suggestion. Absence means 230 V. |
| Installation and solar inverter definitions | `phase` | Optional string. `L1`, `L2`, `L3` or `3`. One-phase connections accept only `L1`. Omission leaves the inverter under the aggregate limit alone. |
| Active and versioned EV charge point settings | `phase` | Optional string. `L1`, `L2`, `L3` or `3`. Omission leaves the charge under the aggregate limit alone. On a one-phase connection known chargers are modelled on L1. |
| `installation/grid-phase-settings-seen.json` | JSON scalar | `false` keeps a legacy installation's notice pending after a settings save. `true` acknowledges it across browsers and restarts. An unreadable marker keeps the notice pending without blocking installation startup. Acknowledgement does not change the active installation revision. |
| `installation/measured-monthly-peak.json` | JSON object | Latest verified maximum import in kW, tied to the sensor identifier, installation timezone and local calendar month. Replaced only when a new month, sensor, timezone or higher reading is observed. |
| `installation/recorded-monthly-peak.json` | JSON object | Latest validated Recorder quarter import maximum in kW, exact Energy grid import membership, installation timezone, billing month and scanned UTC cursor. No raw slices are retained. Empty quarters are missing evidence. |
| Original plan input snapshot | `problem.connection_phases` and device `phase` | Immutable phase assumptions used by the published calculation. Older snapshots omit these fields. |

The version 1 baseline stores numeric archive references. The version 2 converter
moves SQL document, forecast, plan, Activity and settlement payloads to binary storage. Each converted field has a separate encoding
column. Value 0 denotes original UTF-8 bytes and value 1 denotes a zlib member.
The shared codec keeps values below 128 bytes raw and uses zlib level 6 when it
reduces the stored length. It verifies the inflation boundary and checksum.
Immutable forecast block hashes still identify the exact original bytes.

An earlier development archive can also carry marker 1 while
using the old layout. Startup validates the current tables and columns before opening an archive for writes.
Changing the version marker cannot convert the tables.

To use data from the old layout, stop all archive writers and take a
consistent copy of the old database. Prepare a new database with the current
layout using a separate maintenance operation outside OEP. Preserve the
names, timestamps, hashes, original payloads and references. When changing
the forecast-retention seek fields, restart that cursor from its first page.
Verify the converted copy's schema and foreign keys, compare row counts and
open its active plan and retained forecasts before changing the binding.
Activate the validated copy separately. If activation fails, stop its writers
and point the prior build back to the untouched source. Writes made after the
switch stay in the copy.

Ordinary same-layout transfer copies private IDs with the archived rows.
It checks that the current tables and columns are present before writing.
The next write allocates above the largest live ID.

The schema upgrade commits a private, temporary
`oep_schema_storage_release` table for file-backed SQLite in the same
transaction as the converted graph and version. Table presence is the
pending marker. Its unused integer column, `id`, holds no archive data.
Before opening the runtime for writes, startup checkpoints the WAL, checks
free volume space against twice the current file size, runs SQLite
`VACUUM` outside the conversion transaction and truncates the WAL again.
Only then does it remove the marker. Startup can retry this phase after
interruption without converting the old schema again. Ordinary retention,
fresh databases and same-layout transfers do not schedule this compaction.

PostgreSQL and the MySQL family release space by dropping the verified
upgrade's old graph. Storage in a shared InnoDB tablespace may remain
allocated to the database server for reuse.

### `oep_archive_values`

Reusable leaf values: scalars, arrays and unsplit objects. Unchanged plan/input
blocks are stored once and referenced from many plan versions.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private leaf key. |
| `digest` | Binary SHA-256, unique | SHA-256 identity of canonical JSON content. |
| `encoding` | SmallInteger, default 0 | Canonical plan leaf value encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | Exact canonical finite JSON value, verified during reconstruction. |

### `oep_archive_records`

Reusable objects whose individual fields live in the parts table. The record hash
represents the reconstructed object, not a separate payload row.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private record key. |
| `digest` | Binary SHA-256, unique | SHA-256 identity of the complete reconstructed object. |

### `oep_archive_part_fields`

Stores each exact plan field name once as `identity`, referenced by the numeric
`id`. Plan reads resolve names before validating the original logical record.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private key used by archive record field references. |
| `identity` | String(128), unique, binary collation | Exact case-sensitive JSON member name. |

### `oep_archive_parts`

The field map of each content-addressed record. Nested input/problem records can
reuse unchanged fields independently of changing measurements. Arrays remain blocks.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `owner` | Signed BigInteger, PK, FK → oep_archive_records.id | Record containing this field. |
| `field` | Signed BigInteger, PK, FK | Resolves the exact case-sensitive JSON member name through `oep_archive_part_fields.id`. |
| `value_ref` | Signed BigInteger, nullable, FK → oep_archive_values.id | Leaf value. Null when the child is a record. |
| `record_ref` | Signed BigInteger, nullable, FK → oep_archive_records.id | Child record. Null when the child is a value. |

The `oep_one_part_reference` check requires exactly one non-null child reference.
Reconstruction also checks hashes and the adapter's maximum nesting depth.

### `oep_plan_identities`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Shared private key for the original, historical context and active references. |
| `plan_id` | String(128), unique | Stable identity used by APIs, retained evidence, and acknowledgements. |

### `oep_archive_plans`

Immutable plan identities and lightweight list metadata. Reusing an ID with
different content fails. Metadata avoids loading full plan JSON for history lists.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `plan_id` | Signed BigInteger, PK, FK → oep_plan_identities.id | Link to the public plan identity. |
| `record_ref` | Signed BigInteger, FK → oep_archive_records.id | Full original plan: commands, grid, inputs, assumptions, expected flows and economics. |
| `generated_at` | UTC microseconds | Normalized UTC creation time for history ordering. |
| `strategy` | String(128) | Original optimization strategy, retained independently of the user's current setting. |
| `solution_status` | String(128) | Solver outcome stored with the original plan. |


In the full original plan record, `execution_cutoff` is an optional,
timezone-aware ISO 8601 timestamp string. It is the exclusive cutoff for
execution when commands after a calibration hold depend on measured
completion. The field is absent if no such cutoff is needed. The stored
`valid_until` limits how long the app may offer the plan for acceptance.
Home Assistant's 30-minute execution window is measured from acceptance
and ends sooner when it reaches `execution_cutoff`.

### `oep_archive_state`

Mutable singleton runtime checkpoint. It is not an additional historical plan.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Integer, PK | Singleton state identity, normally 1. |
| `encoding` | SmallInteger, default 0 | Runtime state document encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | Canonical runtime state excluding the plan object: `instance_id`, boolean `enabled`, `last_control_id`, `acknowledged_plan`, and `measurement_config` once sources are stored. Invalidation clears the separate `plan_id` and records an activation, rather than adding a payload flag. |
| `plan_id` | Signed BigInteger, nullable, FK → oep_archive_plans.plan_id | Current retained plan, or null when no plan is retained. Its presence alone does not establish current command validity. |

Recording a Home Assistant receipt updates only `payload` and requires the
stored `plan_id` to match the receipt. The app commits the write before exposing
the new receipt. Existing checkpoints preserve their receipt on reload and
cross-backend migration.

### `oep_plan_activations`

Append-only chronology of changes in the retained plan or enabled state. Generation
time and activation time serve different purposes. Settlement needs activation time.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private identity for the activation context relationship. |
| `activated_at` | UTC microseconds, unique | UTC time the app commits the change. Not proof of physical execution or an HA acknowledgement. |
| `plan_id` | Signed BigInteger, nullable, FK → oep_archive_plans.plan_id | Complete plan associated with the change. Null for removal/invalidation or after deliberate thinning. Durable logical identity then remains in `oep_activation_contexts`. |
| `enabled` | Integer, default 1 | Boolean flag encoded as 0/1. Whether execution was enabled. |
| `context_hash` | Binary SHA-256, default empty string | Hash of comparison bindings to detect installation/source changes. Empty when no plan. |

Settlement's `context_plan()` resolves the latest non-null logical plan ID at
or before the interval start. Clearing advice leaves that historical physical
and market context available. `activations(start, end)` reads the last
activation at or before `start` and the changes strictly between `start` and
`end`, including entries with a null plan ID and entries with execution disabled.
Measured settlement can proceed when advice has been cleared or execution is
disabled.

### `oep_plan_contexts`

Owned by `SqlPlanRepository`. Independent historical calculation projections and
permanent control ownership. This is not a reconstructed original plan API.
Publication writes its projection in the original plan transaction. Reads
can derive a missing projection from a verified full original without storing it.
Thinning requires both the stored projection and the durable activation links.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `plan_id` | Signed BigInteger, PK, FK → oep_plan_identities.id | Identity shared with the original independently of full-plan retention. |
| `generated_at` | UTC microseconds | Fixed-width UTC generation time. Indexed with plan ID by `oep_plan_context_chronology`. |
| `controls_encoding` | SmallInteger, default 0 | Controls list encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `controls` | Binary | Permanent finite JSON list of controlled consumer entity IDs for Forecast Quality. |
| `controls_hash` | Binary SHA-256 | Canonical decoded control-list SHA-256. |
| `encoding` | SmallInteger, default 0 | Historical projection payload encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. Null payloads use 0. |
| `payload` | Binary, nullable | Temporary independent calculation projection: identity, strategy, names/bindings, commands, appliance schedule, physical problem, expected flows and original tariff evidence. Null only after daily finalization permits expiry. |
| `payload_hash` | Binary SHA-256, nullable | SHA-256 of the original decoded projection. Retained after payload expiry. |

### `oep_activation_contexts`

Preserves historical advice and configuration identity when the old full-plan
foreign key must be cleared before deleting an intermediate original plan.
Logical resolution coalesces the full-plan ID and this preserved context ID.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `activation_id` | Signed BigInteger, PK, FK → oep_plan_activations.id | Activation carrying the exact original timestamp. |
| `plan_id` | Signed BigInteger, FK → oep_plan_contexts.plan_id | Permanent logical context identity. Does not reactivate disabled or expired advice. |

## Durable documents

The versioned installation document optionally stores `island_mode_entity` as a Home Assistant binary sensor identity and `island_mode_inverted` as a boolean that reverses the sensor state. An absent inversion means off and is omitted from the canonical installation document, preserving existing identities. Cycle appliance, EV charge-point and thermal configuration documents optionally store the boolean `allow_island_start` on the specific device record. An absent value means off. Absent settings are omitted from the canonical installation document, preserving existing identities. The frozen plan input records `grid_mode_boundary` as an ISO timestamp and `island_mode` when the sensor is configured, and includes a nonempty `island_start_entities` list of Energy consumer identities when permissions apply. Effective grid limits remain in the physical problem. These optional document fields use the existing schema.

Owned by [`SqlDocuments`](../../src/open_energy_planner/storage/adapters/documents.py)
and each typed store. Document names ending in `.json` are database keys, not files.
The adapter permits updates. Immutability and payload validation belong to the owner.

### `oep_document_metadata`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `document_id` | Signed BigInteger, PK, FK → oep_documents.id | Metadata for one exact document. |
| `created_at` | UTC microseconds, required | First storage time as fixed-width UTC ISO microseconds. Rewrites preserve this age. |
| `identity` | Binary SHA-256, nullable | SHA-256 family identity for explicitly expiring solar/demand document kinds. |
| `kind` | String(32), nullable | Recognized forecast, model-parameter or diagnostic archive kind. Other documents are roots and do not expire here. |

The lifecycle owner writes metadata and payloads in the same transaction. The
`oep_document_expiry` index covers `kind`, `created_at`, `document_id`. The
family index can resolve identities across namespaces before the catalogue join.
Deleting the document cascades to its metadata.

### `oep_document_link_owners`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed 64-bit integer, PK | Private ID for a live reference owner. SQLite uses its row ID representation. |
| `document_id` | Signed BigInteger, nullable, unique FK → oep_documents.id | Document owner. |
| `value_id` | Signed BigInteger, nullable, unique FK → oep_archive_values.id | Shared plan-value owner. |

Exactly one owner column is populated.

### `oep_document_link_targets`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed 64-bit integer, PK | Private ID for a live target hash. SQLite uses its row ID representation. |
| `target_hash` | Binary SHA-256, unique | Compact key derived from the exact namespace and name of a declared target document. The target need not exist yet. |

### `oep_document_links`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `owner_id` | Signed 64-bit integer, PK and FK | Owner with this outgoing reference. |
| `target_id` | Signed 64-bit integer, PK and FK | Target document address of the outgoing reference. |

Writers that own evidence use `SqlDocuments.write(..., references=...)` or
`SeriesArchive.archive(..., references=...)` and pass explicit
`DocumentReference` addresses. Multiple declarations of the same target
produce one link per owner. The archived payload keeps its original JSON.
Checksums, data versions and other fields do not generate implicit links.
Packed original plans declare dependencies only for their forecast evidence
fields. Shared forecast block links have their own ownership and lifecycle.

Schema 4 stages dependencies from supported archive formats in bounded batches.
An unrecognized owner that has a legacy link to an existing expiring document
stops the upgrade for diagnosis. The validated index and version change commit
together. On file-backed SQLite the same commit records pending compaction.
Startup calls the existing storage release step after commit to run `VACUUM`
and truncate the write-ahead log. A restart during release repeats this step
without rebuilding the verified index.
If an authorized backend transfer into SQLite stops during release, startup
verifies that the destination's preserved data still match the recorded source
before resuming compaction. Until the new binding is published, the release
marker remains available for another startup attempt.

The primary key supports outgoing lookup and `oep_document_incoming` indexes
`target_id, owner_id` for incoming lookup. SQLite stores this table without a
separate row ID. Owner identities and target hashes are stored once per dictionary.
The shared transaction guard serializes allocation above the greatest live ID.
Transfer preserves IDs by copying the dictionaries before their links, with no
database sequence state to restore.

Owner IDs reference existing rows in `oep_documents` or `oep_archive_values`.
Retention evaluates whether those explicitly declared targets protect the
current candidates. Cross-family cycles are retained conservatively. Replacement
and deletion update edges and discard unused dictionary entries in the same writer
transaction. Plan publication handles owner and link batches separately and changes
only its shared value owners. Expiry removes document bodies in protection-check order
and batches its numeric link and metadata cleanup before committing.

### `oep_forecast_blocks`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private block identity allocated above the greatest live identity while holding the archive writer guard. |
| `digest` | Binary SHA-256, unique | SHA-256 of the canonical uncompressed array. Identical interval arrays, model selection records and solar replay weather cohorts reuse one row. |
| `full_bucket` | Signed BigInteger, indexed, nullable | UTC epoch seconds divided by 21,600 for a contiguous complete six-hour block. Partial blocks, model selections and solar replay weather cohorts have no slice lookup bucket. |
| `encoding` | SmallInteger, default 0 | Retained forecast block encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | Ordered interval rows, an array containing one model selection record or the original ordered solar replay weather-run references. Encoded as UTF-8 JSON or a smaller zlib member. |

### `oep_forecast_block_sets`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private identity allocated under the archive writer guard. |
| `digest` | Binary SHA-256, unique | Hash of the canonical sorted array of member block IDs. Documents owning the same blocks share one set. |

### `oep_forecast_block_set_members`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `set_id` | Signed BigInteger, composite PK, FK → oep_forecast_block_sets.id | Removing an unowned set cascades to its memberships. |
| `block_id` | Signed BigInteger, composite PK, FK → oep_forecast_blocks.id, indexed | The reverse index protects blocks used by other sets. |

### `oep_document_forecast_block_sets`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `document_id` | Signed BigInteger, PK, FK → oep_documents.id | Forecast or solar replay fit document. Deleting the document cascades to this entry. |
| `set_id` | Signed BigInteger, FK → oep_forecast_block_sets.id, indexed | The reverse index protects sets still needed by another document. |

Manifests retain the order, slice bounds and payload format. A writer replaces
the document and its ownership in one transaction. Explicit deletion and
retention remove sets without owners and collect blocks without memberships
in that same transaction.

Schema 6 groups the schema 5 ownership rows in bounded batches and verifies
each expanded document and block pair before saving the version. SQLite and
PostgreSQL remove the old table in the conversion transaction. MariaDB and
MySQL remove it after the version commits because their table changes commit
implicitly. A restart can finish this step before normal archive writes.
SQLite reuses the pending storage release to run VACUUM after the commit.
Archive transfer from an older supported version first verifies the original
inventory, then converts the destination. A resumed SQLite transfer also
compares its expanded forecast ownership to the source. If storage release
was interrupted by an earlier schema 5 build, startup completes the schema 6
conversion and verifies the retained source in the same transaction before
resuming storage release.

### `oep_documents`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private key used in the metadata and ownership tables. |
| `namespace` | String(128), unique with name | Validated module namespace from the list below. |
| `name` | String(128), unique with namespace | Flat logical key, such as `current.json`, a version or an evaluation pointer. |
| `encoding` | SmallInteger, default 0 | JSON document payload encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | Finite JSON object, array, scalar or null, decoded and validated by its typed owner. |

Solar `forecast-<version>.json` retains the issued values and provenance for a source/model forecast. Live weather-derived issues retain native projected quarters through the available contiguous coverage. Successive plan snapshots can reference the same issue and retain their own planning intervals. Revalidation of unchanged inputs updates only in-memory freshness. The archive document and its content identity continue to use the original issue time. Older retained intervals are read through the same duration-aware representation.

The `weather` namespace owns the shared live IFS manifest and provider caches, including for demand-only installations. This includes `weather-*`, `weather-cache-*` and `forecast-weather-*` documents with their daily blocks. The next refresh populates this namespace on an existing installation. Older irradiance references stored in solar may show as unavailable in Forecast Quality. Stored energy forecast values remain readable. Demand projections that use temperature retain its weather reference. Demand and component forecast issues may contain more native quarters than one planning window. Their immutable issue time and identity are unchanged by live revalidation. Historical readers continue to consume duration-aware forecast steps.

Forecast payloads for solar production, household demand and device demand can use
the `oep:forecast-blocks:` envelope. It stores a JSON skeleton and ordered series
paths with references. A whole-block reference is an integer. A slice is
`[block_id, offset, count]` with zero-based row offsets. Readers reconstruct the
original JSON before handing it to the typed owner. The document name, issue
time, metadata and existing historical references keep their original meaning.
Composite demand forecasts also store exact device and residual model selection
records in shared blocks. An integer at either model selection path restores
one dictionary. The existing document and block links keep each record until
its final forecast owner expires or is deleted. This format needs no new table
or schema version. Previously archived inline model selection remains readable.
Existing inline forecast payloads remain readable after transferring the SQL archive.

Solar `historical-fit-<hash>.json` documents share identical nonempty
`run_references` lists in this envelope. Each fit retains its original ordered
list, including repeated entries, and all original document and weather
dependencies. Repacking historical fits and inline solar forecasts is an offline
maintenance operation on a separate archive. It verifies decoded documents against
their originals and preserves document IDs, metadata and evidence links. Compare
SQLite sizes after `VACUUM` on both copies so free pages do not inflate the result.

Solar `training-current-<binding>.json` selects a durable daily training attempt
and last usable same-binding report. Its fields are `binding`, HA-local `day`,
completed historical `inputs` digest, UTC `validation_end`, `report` and nullable
`usable` report. Incomplete attempts retry when the UTC validation window advances,
even within the same HA local date. Successful fits keep their daily reuse policy.
Bindings include source/inverter/location, model/training/weather policies and
native library version. `ml-training-<hash>.json` additionally records that
binding and optional challenger metadata. Native weights remain shared. A
library upgrade creates a new binding without deleting older reports or shared
native weights.

Solar `training-evidence-<entity-hash>.json` stores `{entity_id, revision}` with a
nonnegative integer revision. Missing records mean revision zero. Destructive
accepted-history or historical-feedback changes advance that source's revision
in the same transaction as the evidence update. Revision is part of the model
binding, so an older model and its fallback cannot be reused after withdrawal,
including after restart. `training-site-evidence-<location-hash>.json` stores
`{site, revision}` for the shared original-weather cohort. Its nonnegative site
revision is captured in every source's binding, including sources temporarily
absent when a run is replaced. Worker jobs retain both captured revisions.
`training-runs-<location-hash>.json` maps original run initialization ISO instants
to run-version hashes. Only identities are stored. Replacement or authoritative
withdrawal advances the site revision. Partial live/history-reader batches merge
admitted identities and do not treat not-yet-loaded runs as withdrawals. They
preserve saved models during startup without bulk-restoring weather payloads.
Routine additive inputs retain daily model reuse.

Weather `forecast-weather-retries-<scope-hash>.json` retains per-original-run retry
deadlines, bounded attempts and issue labels for the normalized site, model, query
and normalization policy. Entries are limited to supported daily initialization
dates and cleared when valid original payloads are accepted. This advisory schedule
is separate from the immutable cache receipt and does not change original knowledge
times or the SQL schema.
Run admissions read and return the entity/site revision snapshot inside the same
transaction as evidence updates. Snapshot failures roll back admission. Even an
unchanged admission refreshes the runtime snapshot from the committed evidence.

Weather `temperature-day-<query-hash>-<YYYY-MM-DD>.json` stores completed
Celsius observations as ordered `[UTC hour, celsius, known_at]` rows. The hash
binds the provider endpoint and normalized site query. The unique day key
allows corrected observations to be replaced in place. Matching values and
accepted hours omitted by a refresh keep their original knowledge time. Missing or incomplete archived
days are requested in contiguous spans within each provider year. Live IFS manifests
continue to hold the weather reference for issued predictions.

Demand `active-training-<learner-hash>.json` contains `schema` (1), configuration
`binding`, HA-local `day`, `input_version`, `models`, boolean `complete` and a
`checksum` over those fields. Live fits also record a `projection_binding`
covering the measurement definition, composition boundary and feature policy
independently of the current Recorder import revision. OEP can use a matching
fit to issue a new forecast while the raw history is unavailable. Fits without
that binding remain readable with their exact training binding. The learner
identity is the household, residual or a consumer source. A replacement uses
the same row. The baseline and Ridge
remain available while an optional weather candidate is evaluated. Weather
model JSON is verified before native loading. A missing native library leaves
the baseline and Ridge usable. Original forecast and component documents retain
their issued steps and weather references independently of model weights.

Savings `archive-retention.json` stores `stage` (`complete`) and a nullable
indexed `after` cursor with `[kind, created_at, document_id]`. Expiry seeks
each admitted kind's indexed age range without scanning non-expiring roots or
young forecasts. The current write paths maintain the complete reference index.
Each batch inspects or deletes at most 128 eligible detail rows. Only unreferenced solar/demand forecasts, companion
bindings, training reports, historical-fit/assessment diagnostics, shared model
parameters and daily model bundles older than 30 elapsed days may expire.
Every family member must be old. Retained original plan values, daily quality
contexts and current pointers protect the exact documents they declare and
their companion families. Removing an expired owner releases its outgoing
links in the same transaction. The target becomes eligible once no other
owner protects its family and its age and other retention rules permit removal.
Older archived measurement originals, provider weather runs, immutable
configuration and native weights do not expire under this policy. Live training
imports are held in memory and do not enter this retention policy. Daily quality documents remain reference
roots, rather than newly compacted scores. Retention does not run SQLite VACUUM.
Forecast maintenance runs independently of settlement prerequisites under the
shared writer guard. Historical settlement uses retained calculation contexts,
tariffs and measured evidence rather than forecast/model diagnostic documents.
Cancellation drains any pending maintenance transaction, including rollback,
before the worker exits and the database engine is disposed.

| Namespace | Owner / payload contents | Version and pointer use |
| --- | --- | --- |
| `contracts` | `ContractStore`: effective-dated purchase/sale formula and bonus rule books. | Immutable `<version>.json`. `current.json` selects a book. Optional display names for the current book are stored in `current-rule-names.json` as `version` and an ordered `names` list with nullable entries. A version match binds the labels to the current book. Tariff archives and their revision hashes exclude these labels so older readers can reopen the same tariffs. |
| `bonus-counters` | `CounterStore`: confirmed historical counter seeds, period context and optional origin evidence. | Immutable `<version>.json` books and `<seed-digest>.origin.json` provenance. `current.json` selects a book. Scenario continuation is in settlement state. |
| `savings-bonus-counters` | Historical documents from the retired measured Savings bonus worker. Current planning books use `bonus-counters`. | Archived `<version>.json` books, optional `<seed-digest>.origin.json` provenance and `current.json`. |
| `installation` | `InstallationStore`: Energy-bound virtual devices, limits, relations and settings. `BatteryCalibration`: measured periodic full-charge progress. | Immutable `<version>.json`. `current.json` selects settings. Mutable bounded `battery-calibration.json` stores schema 1 and per-device progress. |
| `demand` | Consumption settings, issued forecasts and current daily fits. | `configuration-<version>.json`, `forecast-<version>.json`, `active-training-<learner-hash>.json`. `current.json` selects configuration. |
| `weather` | Shared live forecast runs, observed weather and historical training temperatures. | Live manifests, provider receipts, hourly value blocks and mutable `temperature-day-<query-hash>-<YYYY-MM-DD>.json` records. |
| `solar` | `SolarStore`: per-source configuration, forecasts, models and solar meter history. | Content-addressed kind/version documents. Unchanged daily `block-<hash>.json` reused by manifests. `current.json` selects configuration. |
| `prices` | `PriceStore`: normalized source series with original receipt/issue/expiry times, published/forecast flags and resolution. `DailyPrices`: calendar quarter prices and extreme selections. | Immutable `<version>.json`. `current.json` is the list of current series references. `refresh-anchors-<market>.json` maps forecast source IDs to an aware UTC anchor, latest accepted receipt, and accepted immutable price version. It is updated in the same transaction as each accepted periodic forecast response, including receipt-only updates of the same model version. Older archives can omit it. `daily-<identity>.json` retains daily spot-price evidence. No raw provider payloads or API secrets. |
| `planning` | `StrategyStore` in `optimization/storage/__init__.py`: requested optimization strategy. `SelectionStore`: immutable forecast-decision captures/evaluations and current model preference evidence. `CalculationHistory` in `optimization/performance.py`: original calculation summaries and bounded progress observations. | `current.json` remains the strategy scalar. `financial-tolerance.json` stores `absolute` in plan currency and `relative_percent` as a percentage. Explicit tolerance changes commit with the goal in one transaction. Goal-only saves preserve the tolerance document. A missing tolerance document uses 0.25 and 0.5%. An unreadable document leaves a configuration fault until it can be read or is explicitly replaced. `solver-budget.json` stores the primary budget as an integer from 120 to 240 seconds. It defaults to 120 when absent and commits atomically with edited planning preferences. An unreadable budget uses 120 and remains a configuration fault until explicitly replaced. `model-selection-financial-shadow-v2.json` indexes current families. `model-selection.json` retains the v1 index for rollback. `model-capture-<hash>.json` and `model-evaluation-<hash>.json` preserve content-addressed decision evidence. `calculations-YYYY-MM-DD.json` indexes summaries by UTC start date. `calculation-<id>.json` retains each full observation. |
| `savings` | `SavingsRuntime` and `PlanValuations`: capture and recovery cursors, battery timing evidence, evaluation metadata, repricing queue, retained valuation results and pointers. | `capture.json`, `recovery.json`, `meter-timing.json`, `physical-reference.json`, `head.json`, `working.json`, `evaluation-<revision>.json`, `repricing.json`, `valuation-<identity>.json`, `planvalue-<hash>.json`, `valueissue-<hash>.json`. Current pointers/queue can change. Retained evaluations/valuations preserve original evidence. |

`installation/inverter-display-names.json` is an optional mutable JSON object
owned by the Installation Setup API. It maps up to 150 configured inverter IDs
to trimmed, nonempty printable display names of at most 100 characters. The
stable IDs use the existing 1–128 character installation identity format
(`[a-zA-Z0-9_.-]`). A missing document reads as an empty map. Setup exposes the
map with an independent SHA-256 revision of its normalized, key-sorted JSON.
The optional `installation/inverter-generated-names.json` retains the generated
subset as the matching ID-to-name map. An explicit alias no longer appears in
that subset. Setup exposes the generated IDs alongside the names and verifies
their combined revision when the subset is present. Older readers can still
read and write the flat alias map. Provenance is recognized only for names that
still match. A stale expected name revision is rejected. Physical edits and a name change
in the same setup request commit together. A name-only edit leaves the active
physical configuration, plan and their revisions intact. The document uses
the existing namespace and introduces no SQL schema change.

The `installation` settings record includes per-battery `calibration_enabled` (boolean, default false), `calibration_interval_days` (integer elapsed days, default 14, configurable range 1–180) and `calibration_hold_hours` (finite hours, default 3, range 0.25–24). Only an enabled policy adds calibration requirements to planning. Disabled defaults are omitted to retain existing configuration hashes. These settings grant planning permission only. They are not BMS voltage or balancing settings.

`planning/measurement-outages.json` holds only active incidents and unseen
recoveries for the sensor notifications. The `active` object maps measurement
groups to a notice key, the UTC ISO start time, the affected Home Assistant
entities, planning impact and the Seen flag. The `recovered` list adds the UTC
ISO recovery time. Seen removes a recovered notice. An active warning already
seen is removed when its readings recover.

The document uses the existing SQL document store and its own serialized writer.
An outage write does not hold the Home Assistant observation lock or publish
plan state. Only committed notices are displayed. A failed write is retried
using the original captured time. A process interrupted before a durable write
may need a later capture to confirm recovery. Catalogue-backed identities in
confirmed incidents remain available while the discovery catalogue is loading.

`planning/initial-preparation.json` stores `{complete: boolean}` for the initial
Home Assistant preparation notice. It is written when the configured initial
backlog is first observed and when all tracked initial background tasks are
complete. The first published plan is an independent milestone. Committed work remains in its domain archives.
Transient raw Recorder fitting windows may be read again after interruption.
A completed marker remains complete across restarts. A reopened installation
checks actual domain backlogs with startup checking copy, even without an archived
plan or marker. A prior plan proves the publication milestone.
The document uses the existing shared document table and
transfers with the active archive. No DDL or schema conversion is required.

`installation/battery-calibration.json` has `{schema: 1, batteries: {device_id: progress}}`. Each progress record contains `definition` (a JSON array of SoC sensor, power sensor, sign flag, capacity in kWh, interval days and hold hours), `enabled_at` (aware ISO instant), and nullable aware ISO `completed_at`, `hold_started_at` and `observed_at`. Timestamps describe measured evidence, not solver predictions. Measured completion defines the next elapsed-day calibration target. The optional same-namespace `battery-calibration-recovery.json` uses the same schema-1 envelope. Each battery entry contains `enabled_at`, `completed_at` and `recovery_window_started_at`. The anchor is an aware observation instant no earlier than the original window end and no later than `observed_at`. The first two fields bind it to the active policy and completion. Both documents are committed together. Older readers retain measured progress. Existing anchors remain readable for rollback and clear on measured completion. Current calculations use a fresh 24-hour search instead of creating recovery anchors. Captures during a hold allow at most 2.0 percentage points of SoC drift and no positive terminal discharge. Explicit device-sample evidence must be no more than 300 seconds old for both SoC and power. Stale samples invalidate an unfinished hold but preserve earlier completed evidence. Ordinary HA state/report timestamps remain provenance only. Transitions write immediately and unchanged captures checkpoint at most once per 60 seconds. The ledger and optional recovery document bound storage to configured enabled batteries. An installation save commits pending in-memory observations atomically with the active configuration pointer before marking them durable. Restored timestamps must permit representable policy deadlines. Unreadable progress remains an explicit calibration fault without rejecting unrelated live measurements. Ordinary shared-schema transfer includes it and requires no source connection after activation. No SQL table, column, index or DDL change is introduced. See [calibration ownership](INSTALLATION-PLANNING.md#periodic-battery-calibration) for interruption and explicit reset behavior.

The optional companion document `installation/battery-calibration-natural.json` stores schema 1 with a batteries map. Its per-device records mirror `enabled_at`, `completed_at` and `observed_at` from the corresponding legacy record and add nullable `natural_hold_started_at`. An absent device is unarmed, a null start means an observed new charging cycle can start a passive hold, and a timestamp records its measured 100.0% start. The reader discards passive evidence whose three checkpoint fields cannot be matched to the legacy ledger. The core ledger and both companion documents are read in one snapshot and changes are written in one transaction. Older versions can still read measured completion from the unchanged legacy schema. A checkpoint written by an older version invalidates the stale passive evidence instead of joining unverified captures. The same namespace transfers all three documents without SQL schema changes.

Demand additionally owns `accuracy-pending-<family>.json` and immutable
`accuracy-day-<family>-<YYYY-MM-DD>.json` documents. Each envelope contains a
content digest and a capture with family, local day, timezone, aware issue time,
ordered UTC comparison hours, per-model hourly kWh predictions and original
forecast documents. The mutable pending key keeps the latest next-day forecast
before midnight. A frozen day cannot be overwritten. The family binds the
measurement boundary, algorithms and daily-selection policy. Publication history
supplies control exclusions, so no duplicate intervention archive is introduced.

`device-replay-<family>.json` in the demand namespace holds a checked, mutable
cache of evaluated local-day simulations from the last 364 days. Up to 24
days contribute to model selection at once. `checksum` hashes the complete
`replays` mapping. Each day maps to `key` (SHA-256 of model family, simulated
origin, original weather run where needed and the chronological training input
fingerprint), `origin` (aware ISO datetime), `weather_run` (original run digest
or null for calendar-only models) and `predictions` (an ordered vector of hourly
nonnegative AC kWh per model, or null when a common prediction is unavailable).
A completed entry also retains the scores and measured-hour fingerprint for
comparison reuse. Corrections can refresh the scores from the same predictions.
A live capture for the same day takes precedence. The shared document store
includes the cache in database transfer.

New plan snapshots can contain `load_components`. Each component retains an
optional Energy `entity_id` (null for household remainder), `forecast_version`,
original `forecast_steps`, remaining `steps` and `unseparated_entities` on the
household remainder. Every step has an aware `start`, positive `duration_h` in
hours and nonnegative AC `kwh`. Remaining steps integrate to physical interval
`load_kwh`. Separate appliance/EV/thermal schedules are added once by the solver.
Configured EV meters retain their original `forecast_steps` as evidence while
their remaining `steps` contain zero future energy over the full horizon.
This also applies without an eligible charging session in a normal plan.
Live SOC-based `ev_work` adds scheduled demand. A checked EV fallback restores
each original charging forecast into the corresponding remaining steps.
Unprovable separation still blocks planning. Actual meter history is unchanged.
Component forecast documents also retain `separated_entities`, the exact set
of ready Energy meters subtracted from residual training. Planning rejects a
changed or incomplete set. EV evidence additionally retains the charge point's
`energy_entity` for final ownership validation. Stored settings and previously archived hashes are unchanged. Historical
plans without attribution retain their original aggregate presentation.
Household-only publication may omit components. New cycle, EV and thermal control
requires complete component ownership. EV source evidence must match the point,
vehicle and session. Thermal source evidence must match the store. Missing,
duplicate or unmatched bindings cannot authorize publication.
An omitted optional cycle emits no schedule and does not block household-only
publication. Its original work evidence remains in the snapshot.

Bonus rule JSON includes optional boolean `prevent_battery_export` (default false).
The false default is omitted from serialized rules and canonical version hashes,
so pre-option bonus contracts retain their original immutable identities.
Compiled `export_bonuses` retain an aligned boolean tuple under the same name in
immutable plan input snapshots. True forbids simultaneous battery discharge and
grid export for that billing segment while quota remains at its start. Exhausted
quota releases later segments until a reset or cap increase restores quota.
It does not change settlement source
attribution. The first dated bonus activation starts the first counter period.
Later revisions preserve that activation and the configured annual reset.

These are module-owned JSON contracts, not additional SQL columns. Follow the
typed stores and wire models for nested fields: the database adapter does not
interpret devices, formulas or model coefficients. Database URLs, tokens,
certificates, Supervisor options and technical log files remain outside this table.

Solar `configuration-<version>.json` source objects may contain `panels`, a bounded
list of exact planes with `panel_id`, `capacity_w` in Wp, `azimuth` in degrees
clockwise from north and `tilt` in degrees. Plane capacities must sum to the source
capacity. They describe geometry behind the existing source meter, not new meters
or physical inverter connections. Empty planes retain the manual orientation
convention. `ha_imports` retains the accepted normalized snapshots separately from
the active planes. Each contains adapter identity, HA config-entry identity, original
planes and optional `inverter_limit_w` in W. This limit is provider model metadata,
not proof of physical wiring. Credentials are excluded. Immutable configuration
versions preserve original provenance. `current.json` changes after explicit save
or accepted HA panel reconciliation. Empty optional geometry/provenance fields are omitted from the
canonical version input so unchanged saved manual definitions retain their identity.
Each plane may also contain a display `name` of at most 200 characters. Missing
names default to empty text and empty names are omitted from canonical version
input, preserving existing archived identities. Names are retained in editable
planes and original HA snapshots. They do not change stable `panel_id` values or
the source accuracy family. Manual renaming requires an explicit save. HA-owned names
follow accepted discovery with the rest of the geometry.

The HA catalogue's optional `suggestions.solar_configurations` list associates each
Energy production `entity_id` with normalized `providers` and an availability
`issue`. Complete unambiguous groups seed new drafts and reconcile saved geometry.
Nonempty persisted `ha_imports` preserves HA ownership during missing or stale
discovery and restart. Only an explicit absent-link result from fresh complete
discovery clears it, retaining the last planes for manual editing. Fresh discovery
of an unavailable provider permits manual editing when no accepted imports exist.
Missing provider geometry is never assumed. An optional boolean `manual_panel_settings` persists explicit manual ownership per solar source, defaults to false when absent and is excluded from automatic-mode configuration identities and physical forecast family identifiers. A true value requires empty `ha_imports`; the editable planes remain authoritative while provider settings change. Clearing a saved override requires fresh link metadata and adopts complete provider geometry when available. Older app versions cannot read a solar configuration containing an enabled override. Before rolling back to such a version, clear the overrides with fresh discovery and save, or restore the pre-upgrade archive. Relinking in automatic mode replaces manual planes and
archives a new configuration. Physical converter settings remain independent. This discovery metadata belongs to the existing
catalogue contract and does not add tables, columns or a second source registry.

Solar source objects also contain `forecast_source`, one of `automatic`, `pvwatts`,
`ha` or `ml`. Its default `automatic` is omitted from the canonical configuration
hash. Optional `curtailment_entity_id` links a sensor or binary sensor whose
actual state describes curtailment. An absent value is omitted from both the
configuration document and canonical hash. A present value participates in
configuration and source-family identity. The original optional
`unrestricted_history_start` and `unrestricted_history_end` fields remain readable
and versioned for immutable archive replay. Their former manual interval does
not override the observed-feedback policy and is no longer edited in setup.
Without a feedback link, and before the first valid linked feedback observation,
otherwise eligible production is assumed unrestricted. After the first valid
observation, active or unknown control excludes the affected measurement interval.
No command, price or statistical anomaly establishes actual control state.
Forecast documents may contain `valid_until`, an exclusive aware UTC provider
freshness deadline. Null leaves the existing OEP forecast age policy authoritative.
Selected HA forecasts must pass both deadlines. `weather_version` is `none` when
an explicit all-HA forecast was built without independent weather.

The optional source `learning_start` is an aware UTC ISO instant. The UI edits a
calendar date beginning at midnight in the Home Assistant installation timezone.
Future cutoffs are rejected. An absent value is omitted from canonical hashing.
Unset `learning_start`, `curtailment_entity_id`, `unrestricted_history_start` and
`unrestricted_history_end` are omitted from the saved configuration document.
Saving the same current configuration reuses its exact immutable document.
Setting or clearing a learning date retains the other versions. No conversion of
earlier development document layouts is provided.
A present value participates in the configuration and comparison-family identity
and limits admitted training, validation and accuracy cohorts. Earlier raw
history, original plans, models and evidence remain stored. This setting is
independent of the source's curtailment feedback.

The `solar` namespace additionally owns these JSON contracts:

| Document | Meaning |
| --- | --- |
| `curtailment-current-<sensor hash>.json` | Mutable checked receipt and its SHA-256 reference for one exact sensor. The receipt contains `entity_id`, exclusive aware UTC `checked_until`, segment `count` and final content hash `tail`. Empty refreshes advance only this cursor. |
| `curtailment-segment-<sensor hash>-<index>.json` | Immutable append of original timestamp/boolean-or-null observations and explicit null coverage boundaries, source identity, sequence `index` and preceding content hash `previous`. A null at a requested start can mark missing retained Recorder coverage. It is not a backdated physical observation. Appends do not rewrite or hash preceding observations. In-memory ancestors retain chunks and small metadata, without retaining materialized lookup arrays for every earlier prefix. Existing training snapshots remain unchanged. Restart reads known segment names in batches of at most 128, validating source, ordering, every hash-chain link and the receipt's final tail. The retained first valid observation survives Recorder purging. |
| `curtailment-history-<hash>.json` | Immutable copy of a checked receipt, archived when model or historical-fit evidence references it. Earlier referenced receipts remain replayable against their original observation prefix. Ordinary empty polling does not retain another unreferenced receipt or full-history manifest. |

The peer route `/v1/solar/feedback` binds each response to the active configuration,
exact linked sensor and preceding checked cursor. Each range is at most 367 days
and each transfer has at most 10,000 observations. Dense transfers end exclusively
at the first omitted observation, which is retained by the next query. Native
Recorder state-change queries enforce a 10,001-row SQL limit before materializing
the result. A separate indexed native Recorder query reads at most one earliest
retained observation in the requested range, including an attribute-only update
whose original state change was purged. Its original timestamp is preserved.
Float timestamp bounds match the serialized microsecond cursor so resuming
cannot omit that observation. Later attribute-only updates do not change the
control state. A second indexed single-row query checks retained coverage at or
before the start. If that anchor is absent and no actual observation occurs at
the exact start, a null boundary marks the unchecked gap from that start. It
consumes one transfer slot and cannot extend an earlier off observation through
the gap. The policy before the first valid observation remains unchanged.
These reads share the same executor ownership and transfer budget. The
Recorder commit barrier and query share one 20-second deadline and run outside
command synchronization. A timed-out native read retains ownership until its
executor finishes, preventing overlapping retries for that sensor while other
sensors can continue. Restore failures remain fail-closed and retry through the
background lifecycle at a five-minute minimum interval. Status rendering does
not perform those reads. Diagnostics retain bounded failure types and stack
locations without private exception values. Newer observations cannot be applied
backward. Training and historical assessment record feedback
versions alongside the existing weather and production identities. Source
selection uses a distinct feedback-policy family. These documents use existing
tables and participate in the existing all-namespace database transfer.

Forecast-quality plan and day views copy source-bound immutable feedback snapshots
under the application lock. A snapshot must match the source, production meter and
feedback sensor, and its checked boundary cannot be in the future. Active missing
or unreadable feedback stays excluded without an archive fallback. Historical
source, meter and sensor bindings absent from the current configuration use the
retained archive reader, even if the same healthy feedback sensor remains linked
elsewhere. A known unavailable sensor cannot be bypassed this way. Configuration
changes retain healthy feedback for unchanged sensors. New, failed or time-invalid
sensors are restored in the existing cancellation-safe configuration writer,
before the caller releases its application lock.

The shared daily-series writer compares the expected manifest and every referenced
block in one active-database transaction. Reads use batches of at most 128 block
identities. Reusing an existing manifest does not bypass immutable-content or
missing-block checks. Valid matching blocks from an earlier incomplete write may
complete an absent manifest. New blocks and the new manifest commit or roll back
together. Document names and payloads keep their existing format. Backend transfer includes
the weather namespace.

Original forecast runs under `forecast-weather-*` supply historical forecast
training and assessment. Retained `weather-cache-*` reanalysis is diagnostic
evidence only; its receipt is not a forecast issue or publication time.

The public learning report distinguishes `training_hours` (unique physical
production hours) from `training_samples` (forecast/measurement pairs). Pairs
sharing a measured hour share that hour's total training weight of one.
Its `historical_assessment` retains status (`eligible`, `insufficient_history`
or `not_improved`), policy, weather model, predetermined run
initializations, per-origin scores, simulated windows, matched-pair and unique-hour
counts, actual creation time and owned issue. Each window binds run initialization,
simulated origin/exclusive end, origin delay, matched hours and baseline/model/
served-forecast MAE in kWh per hour, training end, actual model creation time,
training reference and original weather-run reference. `per_origin` retains the same errors and
matched-pair count for each delay group. Simulated origins are not publication
timestamps. A complete assessment has 384 pairs over 288 unique production hours.
For a shared inverter, evidence identity also binds the neighboring source
definitions and relevant production histories because their predictions share a
conversion limit. A source on an independent inverter does not reset this proof.

`source_selection.admission_basis` distinguishes `historical_forecast_backtest`
from `captured_forecasts`. Historical admission has `required_days` zero;
`complete_days` still counts only actual captured days. The current
`weather_service` exposes model, newest-available selection, nullable run
initialization, actual receipt, nullable provider publication and policy without
inventing missing provider metadata.

`SeriesArchive.transaction()` acquires the shared store instance's reentrant write
lock before opening the SQL document transaction. Weather-cache, history-import,
configuration, model and assessment writes use that ordering. Nested immutable
archive writes reuse the lock and transaction. This serializes those workers in
one app instance; it is not a distributed lock between app processes. Provider
HTTP requests and native fitting run outside the write lock.

| Document name | Contents and semantics |
| --- | --- |
| `ha-first-<version>.json` | First normalized observation of exact provider configuration and native AC `steps` with aware `start`, `duration_h` in elapsed hours and `kwh`. Partial sunrise/sunset and native quarter intervals are retained. Contains `observed_at`, nullable `provider_issued_at` and nullable `provider_refreshed_at`. Content identity excludes observation and refresh times. The first record is never rewritten by cache reads. |
| `ha-receipt-<hash>.json` | Immutable meter `entity_id` and normalized prediction including actual observation/refresh times. Credentials and raw provider payloads are excluded. New real refreshes retain separate provenance. |
| `source-day-<family>-<local-date>.json` | First forward capture for one measured source/local day. Retains exact UTC `hours`, HA timezone, original configuration/baseline/ML references, original `ha_versions` and per-model hourly kWh values. The family scopes physical source/inverter definitions and location, excluding requested source preference. Nonlinear model families additionally bind the learning policy, including library/features, cleaning, fitting and gain thresholds. Earlier scalar captures cannot admit a tree candidate. |
| `ml-weights-<hash>.json` | Immutable direct-production solar `schema` (`solar-xgboost-production-v2`) and bounded native XGBoost CPU `model_json`. The target is measured hourly kWh, not a PVWatts correction factor. Native inference provides mean kW for integration over shorter intervals. The model metadata retains its SHA-256 checksum. Native JSON is structurally validated before loading and its exact version must match the supported envelope `library_version` (`3.4.1` or `3.5.0`). No pickle or executable Python objects are stored. |
| `ml-training-<hash>.json` | Per-source training report with original configuration/location, weather/history references, optional model metadata and `weights_reference`. Metadata binds source/inverter/site, `capacity_kw` in kWp, `measurement_boundary` (`ac` or `dc`), `max_power_kw`, training cutoff, actual creation time, library/policy/features, training digest and model checksum. An optional model `time_trend` stores its selected log-rate per solar year and aware reference instant. The summary retains `training_start`, exclusive `training_end`, `training_hours`, `validation_hours`, `training_days`, `validation_days` and UTC validation bounds. Training and validation use equal observation weights. Summary `time_trend` retains status (`active`, `insufficient_history`, `not_improved` or `unstable`), selected `annual_change` and attempted `candidate_annual_change` as fractions, reference, fixed reason and chronological `folds`. Each fold stores training end, validation start/exclusive end, baseline/trend MAE in kWh/hour, fitted annual change, admitted hours and days. A trend selected inside ML does not establish that ML is the current forecast. PVWatts/direct-production XGBoost MAE is in hourly kWh. Status, excluded reason counts and coalesced UTC exclusion intervals remain auditable. `diagnostic_counts` and coalesced diagnostic periods mark irradiance/yield anomalies or possible production limitation without removing admitted observations. Insufficient training and insufficient validation have distinct statuses. Raw history/weather are unchanged. |
| `history-import-discovery-<hash>.json` | Immutable Recorder availability observation with `entity_id`, optional explicit UTC `learning_start`, `statistics_identity` (`metadata_id`, `source`, original `unit`), nullable `available_start` and actual `captured_at`. Availability is month-level metadata, not an exact first complete hourly reading. |
| `history-import-chunk-<hash>.json` | One bounded annual source transfer with entity/statistics identity, `year`, inclusive request `start`, exclusive `end`, `alignment` (`nearest_utc_hour_64s`) and compact original `hours` triples of epoch seconds, cumulative `statistics.sum` kWh and physical `statistics.state` kWh. Missing or nonfinite cells are null. Finite raw timestamps, sums and states remain unchanged, including duplicates and the one-hour read margin. Only normalized endpoints inside the original request enter learning. The 9,000-row and 367-day request bounds remain. Empty years are completed transfers. Equal duplicate sums count once. Conflicting sums exclude that normalized endpoint across overlapping chunks. Physical state is provenance, not an admission requirement or target. Earlier immutable transfers remain archived after refresh. |
| `history-import-<hash>.json` and `history-import-current-<cohort-hash>.json` | Immutable source import state and its atomically advanced current pointer. State retains entity/statistics identity, optional explicit UTC `learning_start`, coarse `available_start`, discovery time, sorted annual chunk descriptors with year/start/end/reference and `conflicts` pairs of normalized epoch seconds/original accepted sum kWh. A changed or removed accepted sum excludes only its endpoint until a compatible refreshed sum restores the original anchor. Repeating a revised value cannot silently admit it. The default cohort hash identifies the entity alone. An explicit cutoff binds entity and normalized UTC start, allowing new identity discovery without rewriting the original cohort. Annual imports retain one cumulative endpoint before the first complete learning hour. Restarts resume missing/current chunks and deterministic exclusions from the active database. Clearing the date selects the original cohort again. The aggregate has no fixed year-count cutoff. Public `history_import` status reports available month, loaded years, admitted endpoint count, loaded-through request boundary and issue. Transfer coverage does not imply that every hour contains a measurement. |
| `history-import-fault-<hash>.json` and `history-import-quarantine-<cohort-hash>.json` | Immutable incompatible-source evidence reference and durable blocking pointer for one meter/regime. A fault retains `entity_id`, optional UTC `learning_start`, fixed `issue`, `incoming_kind` and `incoming_reference`. Identity changes retain both originals and incoming evidence and prohibit mixing sources. Restart preserves the block. A compatible recheck clears the pointer to JSON null only after the original identity agrees again. Local sum conflicts use endpoint exclusions instead. Explicitly selecting a different learning date uses a separate cohort. Clearing the date restores its earlier block. Cached closed years are not periodically reread, so this detects contradictions when evidence is read rather than continuously auditing Recorder. |
| `weather-cache-data-<hash>.json` | Complete normalized historical weather month prefix in the existing daily-block manifest format. Values omit receipt timestamps and reuse immutable daily `block-<hash>.json` documents. The reference binds the complete logical query and normalized values. A month contains at most 744 hours and may require 32 daily blocks because end-labelled radiation normalizes to the preceding hour. Missing or malformed hours cannot establish complete cache coverage. |
| `weather-cache-receipt-<hash>.json` | Immutable historical weather cache provenance with logical prefix `query`, `data_reference` and ordered actual `requests`. Every actual request retains its exact endpoint/query dates/parameters, normalization revision, normalized units and original `received_at`. A suffix-only extension remains a separate actual fetch. Old normalized values and receipt times do not change when a prefix extends. Receipt time is actual retrieval, not historical issuance. |
| `weather-cache-index-<family-hash>.json` | Atomically advanced pointer for one provider, site, parameter, normalization and calendar-month family. A valid complete prefix can extend only through missing calendar dates. Complete closed months are reused across restart. Endpoint, model/run metadata when present, field, unit, timezone or site changes select a different family. Failed, partial, conflicting or corrupt input cannot advance coverage. Current forecast transport is separate. |
| `forecast-weather-data-<hash>.json` | Original normalized ECMWF IFS Single Runs weather in the shared immutable daily-block manifest format. Content identity binds the complete normalized query and original hourly values. Values omit receipt times; the separate receipt restores them. Complete runs can be reused by different simulated origins without duplicating the physical weather. Reanalysis is not substituted. |
| `forecast-weather-receipt-<hash>.json` | Immutable exact `query`, `data_reference`, model, `initialized_at`, actual `received_at`, nullable `available_at`, location version and forecast policy version. Historical publication can be unknown. Simulated origins never replace initialization or real receipt times. Model creation also retains its actual timestamp. |
| `forecast-weather-index-<query-hash>.json` | Atomic first-accepted pointer for the full endpoint/model/site/run/query/normalization identity. Retraining and restart reuse original accepted data and receipt. Read/write validates original values, complete coverage and query agreement. Incomplete or changed responses cannot silently replace accepted evidence. |
| `historical-fit-<hash>.json` | Immutable chronological replay fit with actual model metadata, separate `weights_reference`, training summary, simulated-origin cutoff and original forecast-run references. Model creation retains its actual clock. The original fit and weights are not relabelled as a model created in the past. |
| `historical-assessment-<hash>.json` | Immutable typed assessment for one source/model-policy family and predetermined run schedule. Retains original windows, training/model/run references, actual creation time and issue. Restore validates the checksum and rederives status, matched-pair/unique-hour counts and per-origin scores from the window evidence. A stored eligibility flag cannot independently admit a model. Invalid retained evidence causes learning failure and physical fallback, rather than publishing a fourth assessment status or overwriting the original. |
| `historical-assessment-current-<input-digest>.json` | Atomic pointer to an assessment, keyed by source/configuration/site/model-policy family, deterministic origins, relevant earlier production history and original run references. Changes after the last test horizon do not alter the assessment's input identity. Restart can reuse matching immutable evidence; changed inputs select another identity. |
| `source-choice-<forecast-version>.json` | Original source-selection statuses, requested/active source, matched comparison days, common-cohort per-model MAE in kWh per hour, required/completed day counts, measurement history version, policy and HA observation references. New records include `hourly_comparison_required_days`, `comparison_exclusions` (local date and stable reason per rejected day), and `daily_total_comparison` (matched dates, required count, measured kWh, signed and absolute daily kWh errors per model, materially underestimated day counts, and whether Automatic held ML back). Choices do not rewrite earlier forecasts or selections when Recorder history changes. Older records may omit the new diagnostics. |

In live Home Assistant mode, solar, household demand and individual consumer
learning use a transient working archive for the Recorder import documents
listed above. The app persists `history-source-binding-<cohort-hash>.json`
with `metadata_id`, `source` and the original `unit` for meter continuity.
For household and consumer sources, JSON `true` at
`history-projection-blocked-<cohort-hash>.json` records negative Recorder
evidence. The marker survives restart and is removed after a complete usable
refresh of that source. It contains no measurements.
The cohort hash still distinguishes an explicitly configured learning start.
During upgrade the importer can read the legacy manifest for source identity
without reading any archived hourly values. Legacy rows remain readable for
historical compatibility and are not rewritten on startup. A new live process
discovers monthly availability and fills only the current working window.
Live learners may use all eligible source history for fitting. Solar only uses
measurements matched to original weather runs. Once fitting completes, the
working set keeps 394 days for household/device replay and up to 63 days for
recent solar comparisons; these are not training limits. Live solar issues
keep provenance digests without writing copies of meter rows under
`history-<sha256>.json`. Solar also maintains one mutable
`meter-fit-evidence-<sha256>.json` per entity and configured learning start.
It maps completed UTC day dates to digests of the hour and cumulative kWh
identities considered for learning. These compact checks detect corrections
after the raw fitting rows have left memory.
The schema version stays at 1.

The existing HA request bridge reads only selected annual ranges in bounded
transfers, including the relevant parts of closed years. The next UTC input cycle
refreshes those ranges once
when the learning request path is active. A fresh request carries
`refresh_through`, the shared UTC cycle boundary used in its request digest.
Only a complete refreshed source cohort becomes active. Corrections from the
same Recorder identity supersede the corresponding working values. Conflicting
duplicate endpoints in one response, incompatible identities and gaps still
fail their existing admission checks. Revised input changes model fit identity.
Previously issued forecasts, historical quality records and finalized Savings
retain their original evidence. No SQL tables or schema version change.


Selected forecast documents also retain their source selection and HA observation
references. HA Energy solar source meters represent pure PV production at their
declared `measurement_boundary`, including hybrid and shared-inverter groups.
Their topology does not block training, selection or accuracy scoring. Raw HA
forecast observations remain AC production evidence, not independently observable
available DC. Actual curtailment, clipping and unusable history retain their
exclusions. AC comparisons use the combined disjoint meter deltas at each inverter.
A missing sibling delta leaves that hour incomparable. Captured-day and historical
assessment policy identities change with this guard, so old assessments cannot
activate a model under the new rule. Earlier records are not rewritten. Selected mixed forecasts preserve original DC values and apply one
common inverter AC cap. Existing training and quality documents retain their
original status and provenance rather than being rewritten after this policy change.
Source-day windows are immutable. Rankings may be derived
again from corrected measured sums, while earlier choices retain their original
history version. All documents use the shared SQLAlchemy engine, existing namespace
and namespace/name index, and participate in four-backend transfer. No new SQL
columns, table, file store or retention deletion is introduced.

HA prediction observations additionally retain `configuration_revision`, an opaque
hash of HA's public entry ID and modification timestamp. Options and subentry
updates change it without storing or hashing credentials. Source-day documents
retain the sorted `ha_configuration_versions` for their HA candidate. Comparisons
require the current revisions, even when predicted values happen to be unchanged.
Source-day captures are written only once every currently usable model covers the
whole comparison window. Malformed or unreadable optional comparison records
disable automatic promotion and remain retained. They do not block valid physical
forecast publication. Manual HA and legacy scalar choices keep their existing
accuracy semantics. Nonlinear candidates always require their own complete forward
evidence and material gain before activation.

Thermal storage uses the existing `planning` namespace. `thermal-state.json`
selects the complete configuration. Immutable `thermal-state-<digest>.json`
documents retain each saved configuration before its pointer changes. A store
retains its opaque UUID, Energy consumer, temperature and power entity bindings,
litres, minimum/maximum/ambient temperatures, W/°C loss coefficient, whole-watt
heater rating, enabled intent and 24 local-hour thermal draw rates. These are
model assumptions. Current observations are not restored as fresh after restart.
Original plan documents retain `thermal_work`, `thermal_evidence`, execution
`thermal_context` and interval `thermal` flows, preserving source reports,
configuration, declared draw, AC intake, temperature, bounded unserved draw
(`unmet_draw_kwh`) and comfort deficit. The existing
namespace/name key serves point reads. No new table, column or index is needed.
Backend transfer includes all of these documents and plan archives.
A space heating application can embed one optional buffer configuration with
the temperature sensor, capacity inputs, temperature limits, coil delivery
power, fixed COP values and optional direct/charge COP sensor IDs. A
`buffer-room-<digest>.json` document retains the room calibration for its
existing application and source identity once buffer planning starts. It records
the direct-heating binding fingerprint and calibration timestamp. Indoor
samples during enabled buffer operation are excluded from direct-heating calibration.
`space-heating-buffer-hour-exclusions.json` retains the latest affected UTC hour
per room binding and an optional binding-independent recovery hour. A transition
removes the overlapping indoor sample atomically with the saved settings.
Replacing a damaged ledger keeps the recovery hour across a restart.
Older flat ledgers still restore their per-binding exclusions.
Plan evidence freezes the configuration and any admitted COP values.
The optional `buffer` data on original work and interval flows preserves
solver assumptions, planned mode, stored temperature and delivered heat.
The optional `applications` list in the same thermal configuration contains UUID,
kind, display name, HA area ID, an optional climate entity, preheating margin in
degrees Celsius and source links. Each link holds the Energy meter ID and
  scheduling permission. Space heating links can also hold the optional
  `full_load_power_w` electrical input. Older configurations remain valid. Forecast
membership for all linked meters and configuration archives are written in
the existing shared document transaction.
`thermal-source-modes.json` uses the same namespace. It retains bounded,
timestamped mode reports by Energy meter and application UUID for electricity
attribution. Retention is at most 30 days and 4096 reports per meter. At capacity,
attribution starts at the first full hour at or after the oldest retained timestamp
when that shortens the window. Removing sources or restarting does not restore an
old report as current. Current climate readings and thermostat targets are transient.
Their integration capture time determines freshness. The original Home Assistant
report timestamp remains available as provenance.
`space-heating-history.json` keeps up to 30 days of hourly indoor temperatures
in degrees Celsius by a digest of the application, HA area, climate entity and
source bindings. Samples retain hourly timestamps and recorded temperatures.
An unchanged reading from an older hour does not create a new historical sample.
An active room plan archives the fitted response, observed reference target,
dispatch boundary and outdoor temperature profile. Older boiler work without
an ambient profile continues to use its fixed surroundings temperature.
Thermal work also retains `state_at`, the model initialization time, and
`initially_heating`, its measured-running admission classification. Original HA
report timestamps remain in `thermal_evidence`. Each thermal reading also retains
`captured_at`, the integration's current-state capture time. Admission expires
from that capture, not from an unchanged HA sensor timestamp. It is runtime
evidence frozen into the original plan, never a fabricated physical sample time.
General measurement evidence similarly retains original `observed_at` and
`reported_at` alongside the complete report capture. Explicit device sample metadata is retained
without an age-only rejection. The combined export-counter view uses its verified capture
time with internal `timestamp_kind = ha_capture`, while retaining original component
readings. This tag identifies a checked HA view, not a new physical device sample.
The incoming sensor-report contract still uses its original provenance kinds.
These fields distinguish passive
state evolution from the permission boundary for starting new heat.

Room continuation may also archive the accepted request's plan ID and mode in
the reading, plus `continuation_mode` and `continuation_until` in the planned
work and execution context. The end is the ordinary start boundary for that
calculation. This evidence shows that Home Assistant acknowledged a virtual
request. The original thermostat report must also be recent for early dispatch.

The `installation` JSON additionally retains Energy-owned battery
`charge_energy_entity` (the cumulative charging meter) alongside `energy_entity`
(discharging), `soc_entity`, normalized `power_entity` and usable `capacity_kwh`.
The optional `maximum_soc` percentage sets the highest charge level that planning
may use. It defaults to 100 and is omitted from records at that default so older
immutable hashes remain unchanged. It must be between `minimum_soc` and 100. During periodic calibration,
planning may charge above the configured ceiling to reach 100%. Otherwise, if
measured stored energy is above the resulting ceiling, planning may discharge
but does not charge until it is at or below the ceiling.
Each installed battery's `wear_cost_per_kwh` is a finite nonnegative rate in
contract currency per internal kWh discharged, defaulting to zero. It is copied
into the solver battery and immutable plan input snapshot. Wear is internal
discharged energy times this rate, without a capacity divisor or a second
charging cost. Cell, DC and inverter losses are applied according to the
measurement boundary before measured wear is calculated. This field changes
the installation definition hash through the normal versioned save contract.
`additional_grid_power_entities` is an ordered list of normalized grid power
sensors after the first `grid_power_entity`. All participate in the same required
measurement generation. `additional_grid_export_entities` similarly retains all
cumulative export meters after `grid_export_entity`, with separate required kWh
readings. Empty additional lists and absent charge links are omitted
from records so older immutable hashes remain readable. New HA catalogues supply
the complete links. The setup API rejects overrides. Valid changes create new
archived definitions instead of rewriting old documents or plan snapshots.
Household demand retains all signed cumulative meters in its own `terms`. Grid
settlement retains separate import/export channels rather than subtracting them
before billing. See [Energy mapping](ENERGY-DASHBOARD.md) for ownership and units.

Multi-meter bonus seeds additionally retain `component_meters`: ordered
`[entity_id, cumulative_kwh]` pairs at their baseline. The aggregate `entity_id`
is a stable internal identity derived from the exact sorted physical meter set.
It is not a new HA entity. `meter_kwh` equals the component sum. These endpoints
prevent a reset in one meter from being masked by growth in another. Empty
component evidence is omitted from legacy seed documents/hashes. Compact history
responses carry the same endpoints. Aggregate histories require common complete
hourly coverage. Counter archives and backend transfers retain the whole seed.

### Annual statistics counter document extension

`bonus-counters` seed JSON additionally stores `statistics` for annual Recorder
sum accounting. It contains aware UTC `reference_at` and `latest_at` completed
hour endpoints, `series` with each `statistic_id`, integer `metadata_id`, `source`,
native `unit`, normalized kWh `reference_sum` and `latest_sum`, nullable
`prefix_kwh`, nullable `confirmed_at`, SHA-256 `history_digest`, boolean
`physical_available`, nullable `issue` and nullable SHA-256 `rejected_digest`.
An unknown prefix is null. It is never an implicit zero. The only persisted issue
is `bonus_statistics_revalidation_required`. Sum values may be signed. The
nonnegative annual volume equals prefix plus the sum of nonnegative component
differences. Negative endpoint differences contribute no measured export, while
raw signed sums retain their original values and the fixed reference never moves.
The history digest binds the accepted identity and reference/latest endpoint pair.
Intermediate rows are not continuity evidence for this annual sum route.

`used_kwh` retains that volume at `observed_at = statistics.latest_at` and is null
until a required prefix is confirmed. Physical
`meter_kwh` and `component_meters` remain endpoint evidence for settlement only.
When physical state is absent, `meter_kwh` is null, `component_meters` is empty
and `physical_available` is false. They never become synthetic zero readings.
Annual planning uses the sum basis.
The source identity equals the exact series membership. Each series is checked
independently. A negative difference is floored separately per meter before addition.
New latest-sum corrections are accepted. Changed reference identity/value or
missing endpoints still invalidate the counter. Previous book documents remain immutable.

Immutable origin documents contain `statistics`, `recorded_at`, `source`
(`home_assistant_history` or `manual_confirmation`) and nullable `supersedes`
(the predecessor book version). These retain original and rejected correction
provenance. Books, origins and the current pointer use one existing document
transaction. No SQL table, column, index or external store is added. The shared
four-backend transfer includes all of these documents. See
[annual statistics counters](BONUS-STATISTICS.md) for validation and API semantics.

### EV document extension

The existing `planning` namespace stores the `ev-state.json` current pointer
and the bounded mutable `ev-telemetry.json` pointer. Configured vehicles may
carry `charging_phases` (1 or 3) and `efficiency_stages`, ordered by ascending
`power_w` with `efficiency_percent` at each AC power. Older vehicles may omit
both fields and use the original efficiency curve. Telemetry contains `vehicles`
keyed by vehicle UUID and `sessions` keyed by point UUID. Vehicle evidence stores
`source_entity`, original `observed_at`, `reported_at`, `timestamp_kind`, optional
`source_timestamp_attribute`, `measured_soc` in percent, estimated battery-side
`stored_kwh` and `estimate_updated_at`. Session checkpoints store `session_id`,
nullable current `vehicle_id`, nullable `attributed_at`, `energy_entity`, nullable cumulative AC `energy_kwh`,
baseline observation `energy_at`, optional `meter_connection_phases` (1 or 3 for
phase-assigned charge points), capture `at`, nullable historical
`credited_vehicle_id`, battery-side `credited_kwh`, vehicle-to-request UUID map
`request_ids` and nullable `energy_issue`. Unchanged or missing meter readings
preserve the baseline time, value and connection count independently of later
capture times. The next valid interval closes using that count. Older records
without a count use the current connection. Current
recognition may become unknown without undoing proved historical credit or
terminal-request protection. A confirmed different car withdraws the old car's
session credit. Genuine SoC samples reset preceding credit. Only whole meter
intervals beginning at or after both the anchor observation and `attributed_at`
may add energy. `attributed_at` is the UTC start of uninterrupted recognized
car/source/connection ownership. Unknown identity clears this boundary without
erasing proved credit. Recovery, source replacement and new nonces establish a
new boundary. An older meter baseline remains evidence but cannot contribute a
straddling interval. The next fully attributable interval may contribute.
Configuration edits retain session facts for the same point and physical
connection source. Changed meter/power bindings clear the energy baseline.
Request guards remain per vehicle and nonce, including across changed defaults,
temporary ambiguity and restart. Replacing a SoC source clears its anchor, not
its cancelled request's physical-session guard. Removed cars and points are
pruned. A new physical nonce starts a new request map. Vehicle anchors are
retained only when their SoC source identity is unchanged.
Telemetry and changed intent/request documents commit atomically. Sensor-only
refreshes update this pointer without creating immutable intent history.
Cross-backend transfer includes it through the existing document table.

The same namespace stores immutable `ev-state-<sha256>.json` global intent revisions. Each contains
`vehicles`, `points`, `assignments`, `active_requests` and only the active
`requests`. Vehicle records contain opaque ID, HA percentage-SoC entity,
usable `capacity_kwh`, AC `maximum_w`, default `target_soc` and local default
`departure_time`, optional `soc_timestamp_attribute` and nullable recognition
bindings `connected_entity`, `charging_entity` and `location_entity`. Point records contain opaque ID, Energy `energy_entity`, AC
`power_entity`, binary `connected_entity`, active `minimum_w`/`maximum_w`,
`control` capability and allowed `vehicle_ids`. The optional `ere` object holds the
Dutch booking `period` (`quarter` or `year`) and the net EUR-per-kWh `rate`.
Absent settings leave ERE off. Current scheduling requires the
point's meter/power pair to match Home Assistant Energy. Retained archives may
contain a former pair and are never rewritten to match current Energy.
`minimum_w` is the variable-control lower bound. On/off work uses the lower
vehicle/point maximum as its fixed active rate. Assignments link point IDs to
vehicle IDs and connection `session_id` nonces, plus automatic recognition
`origin` and compatible vehicle UUID `candidates`. They are decisions, not
fresh measurements. Restart requires new HA readings and connection identity.

Each request has a current `ev-request-current-<uuid>.json` record and immutable
`ev-request-version-<sha256>.json` versions. Records contain `id`, `vehicle_id`,
target percentage `target_soc`, aware `departure`, `ready_at`, `created_at` and
`updated_at`, `repeat_weekdays` (Monday 0 through Sunday 6), HA `timezone`, local
`repeat_time`, `creation_digest` for create retries and `status` (`planned`,
`completed`, `expired` or `cancelled`). Repeated occurrences link through
`previous_request_id` and `continued_by`. `active_requests` maps a vehicle ID to
its single planned request ID. Edit versions are hashes of the complete saved
record. Completion records also retain `completion_soc_basis` to distinguish
measured, last-known and meter-derived completion. Even a no-op edit requires the current version. Explicit create UUID
retries and already-cancelled retries remain idempotent. An edited future
occurrence cannot move `ready_at` before its existing lower bound, and its
`departure` must remain strictly later than readiness.

A global revision's `request_changes` maps only changed request IDs to immutable
request-version hashes. `previous_revision` references the preceding global
revision hash, or null at the beginning. To reconstruct the complete request
history as of a global revision, walk that chain newest first and take the first
version of each ID. Resolve each version through its immutable request document.
The embedded active records preserve the exact intent at that revision without
copying every terminal request into every later snapshot. Runtime restart loads
the current global state and request current records. History survives vehicle
removal. Repetition requires explicit weekdays. Recognized arrivals can create
one-off requests from saved defaults and bind their IDs in session telemetry.

Changed request versions, their current records, the bounded global revision and
its current pointer commit in one SQLAlchemy transaction. Any failure rolls back
all of them. Request archive payload grows with actual request changes rather
than all prior history multiplied by later commits. No SQL column, index or table
is added. Reads use existing document keys or namespace-bound prefix streaming.
Cross-backend transfer includes every pointer and immutable revision. Credentials
and technical logs are excluded. This unreleased request format has no converter.

Original plan JSON adds `input_snapshot.ev_revision`, `ev_evidence` and typed
`problem.ev_work`. It freezes session/point/vehicle IDs, aware readiness/departure,
usable capacity, measured/target SoC and physical power/control limits.
Optional `startup_delay_s` is the remaining unconfirmed startup time in seconds
from `ready_at`. An absent value means zero. The solver reserves full AC capacity
and records useful energy only after this delay, while the independent target
check still uses the maximum that the vehicle could receive.
Each new EV evidence row records the optional `request_version` string, the
canonical digest of the saved charging request admitted as that row's work.
Older rows without this field cannot establish request inclusion.
EV evidence also freezes the SoC source entity, optional device timestamp
attribute, original sample/report timestamps and the versioned delivered-power
loss curve. It also retains the labelled SoC estimate, recognition decision and
session energy checkpoint used for that plan. The `recognition` record preserves
`vehicle_id`, `origin`, `candidates` and `session_id`, plus `captured_at` and
`inputs` for every allowed vehicle, including excluded candidates. Each input
contains `vehicle_id` and `connected`, `charging`, `home` records. Each signal
record has nullable `source_entity` and nullable `observation`. A present
observation contains boolean `value`, original aware `observed_at`, `reported_at`
and `timestamp_kind`. No coordinates, location names or provider attributes are
stored. These detached inputs share the original plan identity and transfer with
it, without a new table or schema converter.
`problem.reserve_checkpoints` preserves the original stationary
reserve-priority boundaries when EV stop events refine billing intervals.
`expected_flows[].ev` stores `session_id`, AC `ac_kwh`, useful `stored_kwh` and
active `power_w` for that billing segment. `steps[].devices` has EV commands with
kind, finite nonnegative AC power in watts, vehicle and session identity. `ev_schedule` retains
per-session required/planned useful kWh, departure, predicted SoC and shortfall.
All are immutable original evidence, transferred with the plan archive.

`input_snapshot.ev_connections` is an optional array in original plan JSON.
Each entry records a charge point confirmed connected by a current EV report
when planning inputs are captured. It stores the configured `point_id`, a
nullable `vehicle_id` for the vehicle recognized in that connection session
and a nullable accepted starting `soc` in percent (0 to 100). A null value
means the identity or charge level was unavailable. An empty array records
no confirmed connected charge points. Older plans can omit the array and
continue to render EVs using `problem.ev_work`. The array preserves display
evidence and grants no charging authority. Fallback plans keep the original
connection records. Their `ev_control_deferred` flag prevents carrying forward
a constant SoC when charging is modeled as uncontrolled load.

New snapshots include `input_snapshot.ev_power_bounds`. Each entry is an
`[energy_entity_id, maximum_ac_w]` pair for a configured charge point. The
maximum is a nonnegative AC power limit in watts. The list is empty when there
is no EV work at capture. Older plan JSON may omit the field.

The optional top-level boolean `ev_control_deferred` is present and `true`
only when the independently validated fallback produced the archived plan.
New fallback plans also retain the primary stop as `ev_fallback_reason`,
either `ev_service_time_limit` or `ev_service_unproven`. Older plans can omit it.
Its inputs retain the original power bounds, restore charger forecasts in
`load_components[].steps` exactly once and use conservative effective
`problem.grid_import_limit_w` and `problem.grid_export_limit_w` in AC watts.
The limits reserve space for actual charging between zero and the configured
maximum while other work and tariff evidence are retained. The fallback input
has empty `problem.ev_work` and `ev_evidence`. Its `ev_context.work` and
`ev_schedule` are empty and the plan contains no EV device commands. The
stored input hash covers the actual fallback input. No SQL change or
historical archive conversion is required.

An identified fixed or variable charging session that was already running can carry an
optional aware `continuation_until` timestamp in its frozen `ev_evidence` row and
corresponding `ev_context.work` row. It is the ordinary new-start boundary in that
round. The integration uses it to withdraw continuation before that time after
missing or mismatched continuation evidence. The withdrawal latch and the
original local request start are process-local. Neither restores authority after
restart. The original solver inputs retain the startup delay without a new table
or schema migration.

Sustained execution-power deviation episodes and their acknowledged-replan state
are process-local. They add no database fields and never restore physical
charging authority after restart. The EV status API projects `execution_issue`
as current recovery advice, not as a persisted finding or proof of physical cause.
Confirmation spans advancing accepted EV report capture timestamps rather than
the wall time of repeated reads. The generic planning notice is fixed and log-safe.
Configured names and meter identities appear only in authenticated EV recovery views.

## Price forecast selection

Owned by [`SqlAlchemySelectionStore`](../../src/open_energy_planner/prices/storage/adapters/selection_store.py).
Paired forecasts are frozen before published prices are known. Scoring joins only
matched target hours, averages errors across cohorts per hour and weights hours
equally. Daily decisions are per market area and lead-time bucket, not global.
See [price source selection](PRICE-FORECAST-SELECTION.md) for policy thresholds.

### `oep_price_versions`

One `id` per exact logical price version. Comparison pairs, observed prices and
published projection/event rows store this numeric ID. Settlement returns the
original version from `identity`.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private key retained by every price row that cites this version. |
| `identity` | Binary, unique | Canonical SHA-256 identities use 32 bytes. Other identities use tagged UTF-8 that preserves their exact original values. |

### `oep_price_pairs`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `area` | String(32), PK | Market area. Keeps evidence from different markets separate. |
| `bucket` | Integer, PK | Zero-based forecast lead bucket defined by price policy. |
| `cohort` | UTC microseconds, PK | UTC receipt hour shared by both as-received forecasts. |
| `target` | UTC microseconds, PK | UTC delivery hour being predicted. |
| `primary_price` | Double | Primary source's original hourly EUR/kWh prediction. |
| `alternative_price` | Double | Alternative source's prediction for the same hour/cohort. |
| `primary_version` | Signed BigInteger, FK to `oep_price_versions.id` | Logical reference to the normalized primary source version. |
| `alternative_version` | Signed BigInteger, FK to `oep_price_versions.id` | Logical reference to the normalized alternative source version. |

The composite key prevents overwriting an original pair on repeated receipt.
Provider identities are supplied by composition. They are not stored per pair.

### `oep_price_actuals`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `area` | String(32), PK | Market area matching forecast pairs. |
| `target` | UTC microseconds, PK | Complete published UTC delivery hour. |
| `price` | Double | Mean published hourly EUR/kWh price used as scoring truth. |
| `version` | Signed BigInteger, FK to `oep_price_versions.id` | Normalized published source version. Newer published observations can update this projection. |

This hourly scoring projection is distinct from native-resolution settlement prices.
A bounded read checks existing truth and original pair receipts before new pairs
are inserted. Repeating the same hourly value and source version leaves the
truth row untouched. The evidence and its daily decisions share one transaction.

### `oep_price_decisions`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `area` | String(32), PK | Market area assessed. |
| `bucket` | Integer, PK | Forecast lead bucket assessed. |
| `day` | String(10), PK | UTC assessment date (`YYYY-MM-DD`). One assessment per day. |
| `preferred` | String(128) | Selected source ID after this assessment. |
| `challenger` | String(128), nullable | Source accumulating evidence to replace the preference. |
| `streak` | Integer | Consecutive qualifying daily assessments for that challenger. |
| `primary_mae` | Double, nullable | Primary mean absolute error in EUR/kWh. Null without scored evidence. |
| `alternative_mae` | Double, nullable | Alternative MAE on the same matched evidence. |
| `hours` | Integer | Number of matched target hours in the scoring window. |
| `days` | Integer | Number of distinct settled target dates represented. |
| `reason` | String(64) | Machine-readable outcome, such as insufficient evidence, pending challenger or switch. |

## Published price projection and correction events

Owned by [`prices/storage/adapters/published.py`](../../src/open_energy_planner/prices/storage/adapters/published.py).
Saving normalized sources also updates these tables in the same transaction.
Only published facts enter them. Forecast prices never become measured settlement truth.

### `oep_published_prices`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `area` | String(32), PK | Market area. |
| `currency` | String(32), PK | Currency, currently EUR in the market adapters. |
| `start` | UTC microseconds, PK | UTC delivery interval start at native published resolution. |
| `end` | UTC microseconds | Exclusive UTC delivery interval end. |
| `received_at` | UTC microseconds | Receipt time of the retained projection. Older receipts cannot replace it. |
| `version` | Signed BigInteger, FK to `oep_price_versions.id` | Logical normalized source-version reference. Original versions remain in price documents. |
| `price` | Double | Published wholesale price per kWh, before contract formulas/bonuses. |

This is the current projection. Corrections may replace its values. Evaluations
retain the exact tariff/source evidence they used, so old results remain explainable.
Daily snapshot replay selects each frame with the same canonical UTC string
overlap predicate as SQL before billing validates selected timestamps. A malformed
candidate rejects its own interval without invalidating unrelated prices.

Saving or reloading the SQL-backed normalized price cache reads existing
published points in batches by area, currency and interval start. Sources are
applied in their supplied order inside the owning transaction. Adjacent sources
with the same market and currency share a read of their distinct interval starts.
A later source wins when receipt times match. A newer observation of the same
source version advances the projection receipt and preserves the version's
original archived receipt. Only the final projection for each interval in that
group is written. Each change to price or interval end still records its own
ordered event. Reload can repair missing or outdated projection rows and records
a new event for each missing point.

### `oep_published_price_events`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `sequence` | Integer, PK | App-assigned increasing ingestion sequence. Not database auto-increment or provider time. |
| `area` | String(32) | Market area for correction scans. |
| `currency` | String(32) | Currency for correction scans. |
| `start` | UTC microseconds | Delivery interval whose price/coverage changed. |
| `version` | Signed BigInteger, FK to `oep_price_versions.id` | Source version that introduced the change. |

Insertion records new prices and semantic changes to price or interval end.
A version-only refresh creates no event. Consumers retain a sequence cursor so
a later-received correction with an old delivery timestamp is still noticed.
There is no SQL FK to a projection row or JSON source version.

## Measurements and continuous savings

Owned by [`SettlementStore`](../../src/open_energy_planner/savings/storage/adapters/sqlalchemy.py),
with calculation in `savings/accounting.py` and orchestration in `savings/runtime.py`.
Only selected settlement evidence is copied from HA, not every sensor state.
See [savings](SAVINGS.md) for the reference scenario, valuation and quality policy.

### `oep_settlement_frames`

Only valid measured intervals have rows. Missing or rejected intervals remain
absent, including when later intervals have been captured. The `savings`
namespace's `capture.json` contains `{end: aware UTC ISO instant}`. This monotone
cursor records examined time, not complete measurement coverage. A sparse capture
commits its valid rows and scanned cursor in one transaction. Recovery inserts
only missing intervals from unfinalized days and never replaces existing rows or
rewinds the cursor. Daily reports retain missing ranges and own the recovery and
finalization window. Finalization may also advance the cursor past a closed
incomplete day. Neither operation establishes complete measurement coverage.
No table or column changes are required.

The `savings/recovery.json` document contains `{end: aware UTC ISO instant}` for
the latest acknowledged recovery scan, including an empty response. This cursor
rotates independently across gaps and provisional days and may wrap backwards.
It never rewinds `capture.json`. Frames and both cursors commit atomically in the
app-owned transaction. Restart and cross-backend transfer retain its position.
A read-only in-memory continuation bounds selection across gap-free day reports
without acknowledging an unprocessed request or creating another durable store.

`SavingsRuntime` owns the optional `savings/meter-timing.json` document. Each
key is an aware UTC ISO instant for the shared boundary between two retained
quarters. Its value maps each Home Assistant charge counter ID to
`[[power_entity_id, power_inverted], counter_at_boundary_kwh, step_kwh, shifted_kwh]`.
The inversion flag is the original battery power sign setting. `step_kwh` is the
observed cumulative counter increment and `shifted_kwh` is its independently
supported share before the boundary. All three energy fields are in kWh. Intake
checks the witness against the archived start meter reading and delta. Later
receipts can add missing meters without replacing an accepted witness. Writes
advance `recovery.json` in the same transaction and prune boundaries earlier
than the oldest provisional day. At the limit of 576 boundaries, existing
provisional witnesses can be completed while new boundaries wait for capacity.
Only provisional daily comparisons use
this evidence. It leaves original `oep_settlement_frames`, `capture.json` and
the measured grid cost untouched. The document uses the existing JSON store
and transfers with the archive.

Immutable measured/estimated evidence at up-to-quarter-hour intervals, including
fragments at configuration boundaries. Ingestion looks up retained start keys
and inserts new rows in bounded batches of up to 96 intervals within the same
transaction as the capture cursors. Identical evidence is idempotent, including
repeated intervals within one capture. Conflicting replacement fails explicitly.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private frame key. |
| `start` | UTC microseconds, unique | UTC interval start, inclusive. |
| `end` | UTC microseconds | UTC interval end, exclusive. Not necessarily a whole quarter. |
| `encoding` | SmallInteger, default 0 | Settlement frame payload encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | JSON `{frame, context}`: selected source evidence plus its binding/counter/location context. |

Inside `frame`: `start`/`end`, `channels` (non-negative AC kWh deltas by HA
entity ID), `battery_start`/`battery_end` (internal kWh by virtual battery ID),
`meter_start` (cumulative start readings for counter initialization), and `quality`
(`recorded`, `estimated_hourly`, `estimated_boundary` or legacy `estimated_soc`).
New cash capture leaves battery endpoint maps empty and never reads SoC history.
Legacy `estimated_soc` retains its original reconstruction label and endpoints.
No original immutable evidence is rewritten. Direction comes from
source bindings. Absent channels remain absent. Context retains bindings, counter seeds, location and optional frozen
`market_identity` with currency and market area. New capture copies identity
from the original plan metadata. Older frames can use retained compact plan
metadata for the same guard without reconstructing physical dispatch. A known
identity mismatch excludes monetary coverage while preserving measured energy.

### `oep_settlement_evaluations`

Legacy immutable interval result per evaluation revision. Current cash processing
does not write this simulation table. Existing revisions remain readable and
transfer unchanged. Typed numeric projections
support SQL period aggregation without loading years of JSON.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `revision` | Binary SHA-256, PK | Logical identity of this continuous evaluation and its assumptions. |
| `frame_id` | Signed BigInteger, PK, FK → oep_settlement_frames.id | Original measured interval evaluated. |
| `encoding` | SmallInteger, default 0 | Interval evaluation payload encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | Full interval result: end, quality, both scenarios, tariff evidence and evaluation details. |
| `actual_purchase` | Double | Actual scenario's signed grid purchase cost. |
| `reference_purchase` | Double | Reference scenario's signed grid purchase cost. |
| `actual_sale` | Double | Actual scenario's signed export revenue. |
| `reference_sale` | Double | Reference scenario's signed export revenue. |
| `actual_bonus` | Double | Actual scenario's earned bonus. |
| `reference_bonus` | Double | Reference scenario's earned bonus, with independent period counters. |
| `actual_grid_cash` | Double | Actual purchase minus sale minus bonus. |
| `reference_grid_cash` | Double | Reference purchase minus sale minus bonus. |
| `actual_wear` | Double | Actual internal discharged kWh times the configured per-kWh wear rate. |
| `reference_wear` | Double | Reference internal discharged kWh times the same per-kWh wear rate. |
| `actual_inventory_change` | Double | Actual closing minus opening stored-energy value. |
| `reference_inventory_change` | Double | Reference closing minus opening stored-energy value. |
| `actual_economic_cost` | Double | Actual grid cash + wear − inventory value change. |
| `reference_economic_cost` | Double | Reference grid cash + wear − inventory value change. |
| `actual_import_kwh` | Double | Actual grid import energy. |
| `reference_import_kwh` | Double | Reference grid import energy. |
| `actual_export_kwh` | Double | Actual grid export energy. |
| `reference_export_kwh` | Double | Reference grid export energy. |
| `savings` | Double | Reference economic cost minus actual economic cost. Savings can be negative. |
| `avoided_import_kwh` | Double | Reference minus actual grid import. Avoided import can be negative. |
| `estimated` | Integer | 0/1 flag: non-recorded frame quality, estimated available PV or estimated subinterval reconstruction. |
| `duration_h` | Double | Interval duration in hours, used for coverage rather than assuming one row equals one quarter. |

`actual` derives import/export from measured channels and wear from measured
battery discharge with configured losses and per-internal-kWh wear costs. Contract and inventory
valuation assumptions determine the financial amounts. Recorded advice is
retained for provenance and curtailment/reference reconstruction. It does not
replace measured quantities or prove that physical devices followed the plan.
`reference` is the continuous
self-consumption scenario with unrestricted PV. Battery states and bonus counters
evolve independently from a shared starting point. A date filter reads these
continuous results. It does not restart the reference battery or bonus budgets.

### `oep_settlement_state`

Mutable continuation checkpoint, committed with its interval result to prevent
double-counting after retries or restart.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `revision` | Binary SHA-256, PK | Logical evaluation identity shared with evaluations/documents. No SQL FK. |
| `encoding` | SmallInteger, default 0 | Continuous evaluation state encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | Continuous actual/reference battery inventory, bonus counters and other continuation state used by the evaluator. |

Battery activity uses the existing Savings document namespace in `oep_documents`.
The monthly keys remain `battery-inventory-YYYY-MM.json`. Each document is keyed
by local date and retains aware start and end instants plus the existing signed
SoC-derived change in kWh, an owned unavailable reason or missing sensor edges.
The optional `energy` record contains `in_kwh`, `out_kwh` and an `estimated` flag,
an owned unavailable reason, or the IDs of missing energy meters. The chart
computes net energy from the two measured totals. Legacy days may contain
only the measured inventory result.

The `battery-energy-progress.json` cursor stores the installation timezone
and next forward and older local dates, plus a bounded retry map keyed by local
date. Each retry retains its attempt and next eligible instant, and the cursor
records whether the last receipt was a retry. It starts independently of the older
`battery-inventory-progress.json` cursor so that existing installations can
fill historical meter totals while retaining measured inventory. The cursor
and month commit together. Document transfer includes these rows across
database backends.

### `oep_savings_days`

Owned by `savings/daily.py` and `SettlementStore`. One HA local calendar day per
UTC start key. New sealed reports can include `battery_sources` with compact
historical SoC and meter bindings. This field is hash-verified with the daily
report and remains available after full calculation contexts expire.
Publication updates provisional reports only. A non-null
`finalized_at` makes the row immutable. Its report/checkpoint and ingestion cursor
commit together. There is no dependency on a complete original plan or raw frame.
All monetary columns use `currency`. Energy is kWh and coverage is elapsed seconds.
Null costs mean unavailable, while a measured/evaluated zero is stored as zero.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `id` | Signed BigInteger, PK | Private daily report key. |
| `start` | UTC microseconds, unique | Inclusive UTC start of the original local day. |
| `end` | UTC microseconds | Exclusive UTC end, including 23/25-hour DST days. |
| `day` | String(10) | HA local ISO calendar date, used for daily/monthly SQL chart bins. |
| `timezone` | String(128) | HA timezone defining this historical calendar identity. |
| `currency` | String(32) | Financial currency. Mixed-currency period totals are rejected. |
| `market_area` | String(32) | Historical market area used by billing. |
| `finalized_at` | UTC microseconds, nullable | UTC closure time after three complete recovery dates and finalized predecessors. Null means provisional. |
| `encoding` | SmallInteger, default 0 | Daily report and continuation encoding. 0 stores UTF-8 JSON and 1 stores zlib-compressed JSON. |
| `payload` | Binary | Compact report and continuation described below, optionally compressed. |
| `payload_hash` | Binary SHA-256 | SHA-256 of the decoded canonical report, checked before reuse or detail expiry. |
| `actual_purchase` | Double, nullable | Actual accepted-interval grid import cost. |
| `actual_sale` | Double, nullable | Actual export income before bonus. |
| `actual_bonus` | Double, nullable | Actual bonus income with its own chronological counter. |
| `actual_grid_cash` | Double, nullable | Actual purchase minus sale minus bonus. |
| `actual_wear` | Double, nullable | Measured battery discharge wear cost. |
| `actual_inventory_change` | Double, nullable | Actual closing minus opening battery value, excluding installation movements. |
| `actual_economic_cost` | Double, nullable | Actual grid cash plus wear minus inventory change. |
| `actual_import_kwh` | Double, nullable | Gross actual grid import on financially accepted coverage. |
| `actual_export_kwh` | Double, nullable | Gross actual grid export on financially accepted coverage. |
| `actual_coverage_seconds` | Double, nullable | Duration of accepted actual-cost intervals. Zero when unavailable. |
| `reference_purchase` | Double, nullable | Simulated self-consumption import cost. |
| `reference_sale` | Double, nullable | Simulated self-consumption export income before bonus. |
| `reference_bonus` | Double, nullable | Self-consumption bonus income with its independent counter. |
| `reference_grid_cash` | Double, nullable | Self-consumption purchase minus sale minus bonus. |
| `reference_wear` | Double, nullable | Simulated self-consumption battery wear cost. |
| `reference_inventory_change` | Double, nullable | Independent reference inventory-value change excluding installation movements. |
| `reference_economic_cost` | Double, nullable | Self-consumption grid cash plus wear minus inventory change. |
| `reference_import_kwh` | Double, nullable | Gross simulated self-consumption import on accepted coverage. |
| `reference_export_kwh` | Double, nullable | Gross simulated self-consumption export on accepted coverage. |
| `reference_coverage_seconds` | Double, nullable | Duration of accepted self-consumption-cost intervals. Zero when unavailable. |
| `without_battery_purchase` | Double, nullable | Simulated import cost without storage, using the same measured load and available-PV basis. |
| `without_battery_sale` | Double, nullable | Simulated without-battery export income before bonus. |
| `without_battery_bonus` | Double, nullable | Without-battery bonus income with its independent counter. |
| `without_battery_grid_cash` | Double, nullable | Without-battery purchase minus sale minus bonus. |
| `without_battery_wear` | Double, nullable | Zero on accepted without-battery intervals. Null if unavailable. |
| `without_battery_inventory_change` | Double, nullable | Zero on accepted without-battery intervals. Null if unavailable. |
| `without_battery_economic_cost` | Double, nullable | Without-battery grid cash. |
| `without_battery_import_kwh` | Double, nullable | Gross simulated without-battery import on accepted coverage. |
| `without_battery_export_kwh` | Double, nullable | Gross simulated without-battery export on accepted coverage. |
| `without_battery_coverage_seconds` | Double, nullable | Duration of accepted without-battery-cost intervals. Zero when unavailable. |
| `savings` | Double, nullable | Sum of self-consumption minus actual economic cost on pairwise matching quarters only. |
| `avoided_import_kwh` | Double, nullable | Self-consumption minus actual gross import on those matching quarters. |
| `comparison_seconds` | Double | Pairwise accepted actual/self-consumption duration, or zero. |
| `battery_savings` | Double, nullable | Without-battery minus actual economic cost on pairwise matching quarters. |
| `battery_comparison_seconds` | Double | Pairwise accepted actual/without-battery duration, or zero. |
| `self_consumption_savings` | Double, nullable | Without-battery minus self-consumption economic cost on matching quarters. |
| `self_consumption_comparison_seconds` | Double | Pairwise accepted self-consumption/without-battery duration, or zero. |

The scenario columns above preserve the original historical archive contract.
The two measured battery cash policies populate actual and without-battery cash
components and accepted seconds. They do not populate reference, wear, inventory,
economic-cost or old comparison totals. Existing finalized reports remain unchanged.

New report JSON contains `actual` and `without_battery` scenarios with complete,
partial or unavailable status, accepted/estimated seconds and coalesced missing UTC
ranges. `cash` contains only matching-interval actual cost, without-battery cost,
saving and coverage. `matched_components` retains each side's purchase, sale and
bonus totals on those same intervals, or null when no intervals match. Monetary
values use the report currency. `energy` retains
measured gross import/export, household and AC solar kWh with independent coverage.
Contract version, published price versions, accounting policy, evaluation
time, recovery deadline and optional daily-plan ID remain in the permanent report.

`checkpoint` contains the exclusive UTC `end`. The current uncapped policy
requires no counter continuation. Older capped reports may contain
`checkpoint.cash_counters`, a counter version and `counter_seed_evidence`.
The public daily response omits checkpoints.

### `oep_savings_cash_days`

Retired index of capped daily reports. The shared archive schema still registers
it for data retention and cross-backend transfers. Savings reads the current
uncapped projection. The existing foreign key requires deleting its child
before deleting the parent. No cascade is declared.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `day_id` | Signed BigInteger, PK, FK → oep_savings_days.id | Daily report containing the UTC day start. |
| `end` | UTC microseconds | Exclusive UTC day end. |
| `day` | String(10) | HA-local ISO date for daily/monthly chart bins. |
| `currency` | String(32) | Cost currency. Mixed-currency aggregates are rejected. |
| `policy` | String(64) | `measured-battery-cash-v1` accounting identity. |
| `actual_cost` | Double, nullable | Purchase minus export and bonus revenue on matching quarters. |
| `without_battery_cost` | Double, nullable | Same tariff bill after removing measured battery AC exchange. |
| `savings` | Double, nullable | Without-battery cost minus actual cost on that same coverage. Negative means extra cost. |
| `coverage_seconds` | Double | Matching elapsed seconds. Zero means no accepted comparison. |
| `estimated_seconds` | Double | Matching seconds using reconstructed measurements or split tariffs. |

Null money means unavailable. A known zero remains zero. These rows retain
their original measured coverage.

### `oep_savings_uncapped_days`

Owned by `SettlementStore`. The current uncapped policy writes one projection
per day in the same transaction as the report and calendar progress. A day
with no matched coverage retains null monetary amounts for the chart. Its
parent key cascades on deletion. Startup creates this table additively and
the worker can replay provisional days from retained quarters. All four
backend transfers include it.

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `day_id` | Signed BigInteger, PK, FK → oep_savings_days.id | Daily report containing the UTC day start. |
| `end` | UTC microseconds | Exclusive UTC day end. |
| `day` | String(10) | HA-local ISO date for chart grouping. |
| `currency` | String(32) | Currency shared by both estimates. |
| `actual_cost` | Double, nullable | With-battery purchase less export income and uncapped bonus. |
| `without_battery_cost` | Double, nullable | Reconstructed cost on the same quarters. |
| `savings` | Double, nullable | Without-battery cost less with-battery cost. |
| `coverage_seconds` | Double | Elapsed seconds accepted on both sides. |
| `estimated_seconds` | Double | Matched seconds with reconstructed measurements or intra-quarter tariff splits. |
| `actual_purchase` | Double, nullable | With-battery import cost on the matching quarters. |
| `actual_sale` | Double, nullable | Signed with-battery export income. |
| `actual_bonus` | Double, nullable | With-battery bonus before volume caps. |
| `without_battery_purchase` | Double, nullable | Reconstructed import cost. |
| `without_battery_sale` | Double, nullable | Signed reconstructed export income. |
| `without_battery_bonus` | Double, nullable | Reconstructed bonus before volume caps. |

Amounts and components share the same matched seconds and currency. The range
and chart aggregates both use this projection. Bounded day details join it
to the retained reports. The API includes the calculation policy.


## Indexes and query ownership

Primary keys provide the lookup/order prefixes below. The schema also declares
the secondary indexes listed here. No per-JSON-field or speculative index is implied.

| Key / index | Query it supports |
| --- | --- |
| Plan PK `plan_id` | Exact original plan lookup and activation/state references. |
| `oep_plan_chronology(generated_at, plan_id)` | Chronological plan scans. For equal timestamps, listing and pagination order by the public plan ID from the catalogue. |
| `oep_plan_record_reference(record_ref)` | Indexed incoming plan edges for shared-block garbage collection. Added explicitly to existing archives at startup if missing. |
| `oep_part_record_reference(record_ref)` | Indexed incoming nested-record edges. Prevents quadratic graph collection. |
| `oep_part_value_reference(value_ref)` | Indexed incoming leaf edges. Referenced values never expire. |
| `oep_plan_context_chronology(generated_at, plan_id)` | Historical cursor lookup and bounded detailed-context expiry. |
| `oep_savings_day_finalization(finalized_at, start)` | Provisional/final calendar checkpoint selection. |
| Value/record PK `id`, unique `digest`. Parts PK `(owner, field)` | Batched block reuse and field reconstruction of one retained plan. |
| Document unique key `(namespace, name)` | Exact configuration/version/current-pointer reads. |
| Unique activation index on `activated_at` | Last activation at/before an interval, subsequent changes and configuration-boundary scans. |
| Pair PK `(area, bucket, cohort, target)` | Idempotent forecast-pair insertion. |
| `oep_price_pair_targets(area, bucket, target)` | Bounded scoring window without scanning every retained receipt cohort. |
| Actual PK `(area, target)` | Published-hour join during matched scoring. |
| Decision PK `(area, bucket, day)` | Latest daily preference per area and lead bucket. |
| Published price PK `(area, currency, start)` | Delivery-period settlement price reads. |
| Event PK `sequence`. `oep_published_event_area(area, currency, sequence)` | Global committed ingestion sequence and per-area/currency correction cursor scans. |
| Unique frame index on `start` | Bounded chronological evidence capture/replay. |
| Evaluation PK `(revision, frame_id)` and the unique frame start index | Interval detail and SQL sums within one revision/date range. Day/month chart bins. |
| Settlement state PK `revision` | Resume a specific continuous evaluation. |

These support implemented access patterns. A filtered activation scan or grouped
aggregate can still examine rows in its selected range. An index is not a guarantee
that every arbitrary multi-year query is constant-time. Backend-specific implicit
indexes for constraints are implementation details. Add performance proof when a
new query shape or materially larger payload is introduced.

## Lifecycle and maintenance

- One app instance shares an engine-owned reentrant lifecycle guard across plan
  publication, document transactions, activity writes/retention/restart, settlement
  writes, price-selection updates, and background retention.
  Price-selection schema and index initialization also use one guarded connection.
  Initialization is acknowledged only after that transaction succeeds.
  The guard starts before the first SQL and covers commit or rollback, so collection
  cannot delete a known block while publication is preparing its new references.
  Contexts and original plan records are read and hash-verified without taking
  the lifecycle guard or modifying retained data.
  Borrowed settlement connections retain the caller's complete transaction instead
  of opening another. Ordinary reads and repeatable daily read snapshots do not
  take the writer guard. Async callers execute guarded writes off the event loop.
  Daily replay borrows one repeatable-read connection for its initial physical
  context ID, bounded activation chronology and published price rows. The same
  snapshot pattern protects provisional report details/totals. Per-frame overlap
  resolution and context decoding are local to that replay. The next replay
  rereads corrections and receipt identities. No retained document format changes.
  A Contract save preserves its immutable revision and current pointer together
  while waiting for another participating writer to finish. A failed save rolls
  both back and leaves the in-memory current contract unchanged.
  The guard coordinates one process and engine. It cannot serialize external
  writers or multiple application processes. No retry layer or larger database
  timeout is implied. Archive startup and unpublished migration-candidate checks
  finish before ordinary runtime workers use their engine.
  SQL transactions preserve publication and
  result/checkpoint boundaries. SQLAlchemy does not make arbitrary concurrent app
  writers safe. SQLite uses WAL, full synchronization, enabled foreign keys and
  a bounded busy timeout. External database failures never silently select SQLite.
  External engines bound connection/pool waits to five seconds. PostgreSQL applies
  a 30-second statement timeout and five-second lock timeout. MariaDB/MySQL use
  30-second socket read/write timeouts. Runtime and backend migration share these
  limits per operation, rather than a timeout for the entire migration.
- Plan thinning follows the fixed age policy. Each bounded page looks up earlier
  originals outside that page in one statement using the plan chronology index.
  The page then selects keepers in order, accounting for removals in overlapping
  quarter, hour and local-day buckets. Temporary financial frames, interval
  evaluations and detailed contexts expire only behind a verified final day.
  Referenced shared content, active state and permanent daily reports remain
  protected. Historical plan reconstruction and revaluation are distinct operations.
- Cross-backend transfer rebuilds the target's OEP tables only after explicit
  consent, copies **every registered table** in dependency order, and verifies
  retained data. The stopped source is retained. After successful switching the
  runtime uses only the target. Connection/bootstrap files remain outside SQL.
- Back up the database consistently, including all related tables, and the
  required private bootstrap files. HA's app-data backup can include SQLite.
  An external server requires its own consistent database backup. Do not copy
  a live SQLite main file alone while ignoring WAL/transaction consistency.
- Every database change requires updating
  this dictionary, including semantic, index/query, JSON-contract and ownership
  changes even when the registry does not change. Update the applicable
  four-backend contract/transfer tests when their contract or transfer behavior
  changes. Tests check table
  and column coverage. Explanations, JSON contracts and query suitability still
  require review.



### Plan comparison chart projections

New plans retain `reference_forecast.reference_start.status` as
`measured_common_start`, `stored` as null, empty `counters` and `estimated` false.
Null stock means use the measured battery `initial_kwh` in the same plan, not
unknown or zero energy. Both strategies also use the plan's opening bonus budgets.
The forecast uses its own frozen inputs independently of the Savings history.
Legacy archived starts and their outcomes remain unchanged and replayable.

New `reference_forecast.reference` interval JSON can include deterministic
`inverters` (converter ID, AC import/export kWh) and `solar` (source ID, used DC
kWh) alongside retained grid/battery outcomes. These optional facts use the same
immutable plan archive and introduce no tables, fields or indexes. Old reference
rows remain readable. Chart replay must match saved grid/stock outcomes first.
`scenarios` in the comparison API is a read-only projection, not another database
or a reset of continuous settlement state. Both forecast references and original
spot/import/export tariff evidence are described in [plan evidence](PLAN-EVIDENCE.md).

An optional `reference_forecast_issue` stores fixed owned recovery advice when
the original plan could be published without its comparison forecast. New writes
never store arbitrary exception values in this field. Older archived values stay
unchanged for hash-checked reconstruction and transfer. Public plan responses
project unrecognized issue text to safe advice, including nested comparison and
forecast-quality context. This projection changes no financial or physical data.


## Forecast model decision documents

`planning/model-selection-financial-shadow-v2.json` has `policy` and `families`.
The former `planning/model-selection.json` remains the v1 index. Each version
reads its own index, so pending captures and scored windows stay with their
replay rules across upgrade and rollback. Each family is keyed
by a digest of installation, demand, solar, contract, confirmed-counter and strategy
definitions, location and model/feature mode. A family retains `windows` (up to three
chronological evaluation hashes), `pending` (a capture hash or null), optional
`retry_after`, `issue` and `last_failure` evaluation reference. Preferences are
derived from checked financial evidence rather than an editable activation flag.

`model-capture-<hash>.json` retains policy, original plan ID, issue/start/end times,
family/kind/source, strategy/contract reference, equal projected opening stock and
counter positions, and baseline/candidate forecast references, model IDs and frozen
command steps. The original plan ID is a logical reference to `oep_archive_plans`.
No additional SQL FK or duplicated topology archive is introduced. Forecast/model
references point to existing demand/solar documents. kWh, W and currency conventions
are unchanged. Both native solutions are independently checked before retention.

`model-evaluation-<hash>.json` retains capture/family references and evaluation time.
Successful records include the realized window, measured common opening battery
stock and each scenario's purchase/sale/bonus/wear, inventory change, economic cost,
corrected import, end stocks, independent counters and exact tariff versions.
Failed records retain the reason, never fabricated numeric scores. Captures,
evaluations and referenced original plans are retained indefinitely. Only the
current bounded reference index changes transactionally. All documents are copied
by complete cross-backend transfer. Names use the existing unique namespace/name
key. Frame/price reads use their existing time/area indexes. No extra index is
needed for three point-read evaluations and one pending capture per family.

Forecast documents retain their original model identity. Quarter-projection
algorithms use `startup-v2`, `weekday-hour-v2`, `ridge-v2`, `pvwatts-v2` and
`pvwatts-calibrated-v2`. V1 evidence remains immutable/readable. The JSON shape,
tables and cross-backend migration contract are unchanged. Selection families
include these identities and cannot reuse v1 decision windows for v2 preferences.

### Individual forecast documents in `demand`

Phase-1 consumer forecasting uses the existing `documents` table and its unique `(namespace, name)` key. No new table, index or backend-specific query is added. `consumer-settings.json` contains a bounded list of `{entity_id, weather_sensitive}` choices. Each save also retains `consumer-settings-<sha256>.json`. Energy source membership and upstream hierarchy arrive separately through HA metadata, not user-editable meter definitions. The optimistic settings version includes the current source catalogue.

Individual-consumer ownership now lives in `appliances/forecasting.py`. Cycle,
EV and thermal services live in `appliances/cycles`, `appliances/ev` and
`appliances/thermal`. The shared selected-device settings presentation does not add another table,
document or index. EV inputs display kW while persisted power fields remain
whole watts. See [shared appliance structure](APPLIANCE-ARCHITECTURE.md).

`consumer-forecast-<forecast-version>.json` stores the complete issued household
forecast and its `components`. These include source identities, settings version,
the residual forecast and per-device intervals with UTC start, duration in hours
and kWh. The composite already recombines the residual and device demand, so its
excluded-device list is empty. Missing components retain their availability state.
Planning evidence is the original issued forecast. Replaceable model fits live in
`active-training-<learner-hash>.json`. Selection and evaluation references remain
in the planning documents. These rows are included in all-table database transfer,
backup and four-backend document contracts.

Ready component records expose `model_selection` with the daily policy, selected
model ID, readiness, completed/required days, improvement thresholds, matched-day
MAE and daily energy errors in kWh, pending end and original evidence digests.
Weather candidates additionally retain training coverage and excluded periods
with unavailable-input reasons. `weather_features_used` reports actual temperature
feature use. Component `status` reflects its daily selection readiness.

The same `demand` namespace retains these research weather-learning JSON contracts through
the existing `oep_documents` unique namespace/name key. No new SQL table,
column, index or database engine is introduced:

| Name | Immutable content or pointer contract |
|---|---|
| `consumer-weather-model-<digest>.json` | Configuration and measurement-training versions, timezone, UTC training cutoff, preceding-day mean in kWh/hour, observed Celsius support, ordered feature names, schema, source/training hour counts, excluded UTC periods/reasons, native non-executable XGBoost JSON and its digest. Native JSON is bounded to 2 MiB and checked before native parsing. |
| `consumer-weather-window-<digest>.json` | Family, configuration/training/model archive identities, model digest, known-at-issue weather digest, UTC issue/start/exclusive end, and 24 hourly kWh predictions from candidate, simpler model and weekday profile. Issue precedes the first forecast hour and training does not extend past issue. |
| `consumer-weather-assessment-<digest>.json` | Original window identity and UTC bounds, original issue time, later actual kWh values and their timestamp/value digest, each model's hourly MAE and the derived improvement result. Source corrections append different assessments without replacing original predictions or earlier assessments. |
| `consumer-weather-selection-<family>.json` | Mutable bounded pointer to at most three disjoint completed window digests and one pending digest, plus the latest excluded interval/reason. Family binds meter configuration, selection policy, feature schema and simpler algorithm. No stored promotion boolean grants activation. Reads validate referenced immutable evidence and recompute scores against available actual history. |

The retained `appliances/weather_learning.py` research helper still writes these
documents using its original UTC-window comparison policy. Production component
selection no longer calls it. Production uses `forecast_selection/accuracy.py`
and the `accuracy-pending-*` and `accuracy-day-*` contracts described above.
See [automatic model selection](MODEL-SELECTION.md) for current admission rules.
Old weather pointers and financial shadow preferences do not authorize admission.
Retained immutable source/model evidence is not rewritten or statistically trimmed.
These documents participate in the existing four-backend
restart and cross-backend transfer contracts without depending on the old source
engine afterward.

The component JSON additionally retains `baseline_forecast` per consumer and
`residual_baseline`, using the existing historical weekday/hour algorithm. These
are frozen inputs for a changed measurement boundary when explicit cycle work
replaces a device-use expectation, not approval of an ML challenger.
Transient consumer results may retain ready device records and a residual
baseline while another selected consumer lacks history. That baseline excludes
only the ready records, retaining unavailable consumers in household demand.
No incomplete composite archive is written. Plans retain the actual boundary
and component evidence through their existing immutable input documents.
Each ready device record has its own forecast status. Current activation labels
do not overwrite the original archived component records.

`quality-components-<household-forecast-version>.json` retains either the existing
`{version, selected}` reference to a complete composite archive, or
`{selected: false, components}` with the original ready-device predictions
inline when composition is incomplete. Both forms are
immutable. Inline evidence lets historical quality views retain valid device
forecasts independently of an unrelated meter's missing training history.

### Appliance documents in `planning`

No new table or SQL index is needed: active work is bounded to sixteen selected devices.
Retained records for removed devices do not count against that limit or appear
in the live device projection. Historical records remain durable. Active work is
restored once and accessed by the existing unique `(namespace, name)` key. App
HTTP actions and plan publication serialize mutations with the application lock.

| Document key | Fields / meaning |
| --- | --- |
| `appliance-state.json` | Current manifest. `devices` and `tasks` map Energy entity IDs to numeric version document IDs. The document adapter reconstructs the existing state shape, including permissions, profiles, draft deadlines and latest tasks. |
| `appliance-state-<sha256>.json` | Existing historical manifests retain their original identities and resolve to the original device and task state, excluding mutable history progress. |
| `appliance-device-version-<sha256>.json`, `appliance-task-version-<sha256>.json` | Immutable `entity` and `state` documents. Each role deduplicates versions by entity and exact JSON content. Explicit incoming references protect them from retention. |
| `appliance-progress.json` | Mutable `devices` map containing each source-bound `learning_history`, `daily_learning`, `history_import`, `fine_import`, `raw_history` and `report_coverage` described below. Coverage and checkpoint-only refreshes do not create immutable task/model versions. Startup joins this document with the current state for the live device projection. |
| `appliance-task-<uuid>.json` | Latest durable task: ID, source entity, readiness request ID, aware `ready_at`/`deadline`, frozen selected or default profile, optional explicit `program` and optional frozen `additional_profile` for automatic recognition, task status, scheduled start, accepted plan ID, attempt and ordered evidence events. Earlier revisions remain in state archives. |
| `appliance-request-<sha256>.json` | Exact readiness request, including the optional explicit program, and resulting task ID. Prevents a transport retry from creating another runnable cycle. |
| `appliance-cycle-<sha256>.json` | Completed-cycle identity, energy source entity, actual start/end, cumulative kWh points (`at`, `kwh`) and synthetic provenance. No power sensor is asserted by this energy-only API. Rebuilding includes records for the selected energy entity, reconciles overlapping automatic views and preserves each distinct explicit contribution without repeated averaging. Reusing the same identity with different evidence is rejected. |
| `appliance-hourly-<sha256>.json` | Hourly estimated run identity from source entities and UTC bounds. Stores `id`, `entity_id`, `power_entity`, `started_at`, `completed_at`, original cumulative kWh `points`, `synthetic` and `quality: hourly_estimate`. Atomically committed with the hourly checkpoint. Retained separately from fine detected cycles. |
| `appliance-detected-<sha256>.json` | Automatic cycle identity from energy/power entities, detected UTC boundaries and the statistical profile when present. Stores `id`, `entity_id`, `power_entity`, `started_at`, `completed_at`, measured `energy_kwh`, `synthetic` and cumulative kWh `points`. New five-minute views also store `quality: five_minute_statistics`, the normalized mean-power `profile` and original interval `mean_power` rows (`at`, `power_w`, `kwh`). Original counter-derived archives remain intact. Overlap reconciliation prefers the new mean-power statistical view without adding a second cycle. Existing keys prevent duplicate learning. |
| `appliance-state-history-<sha256>.json` | Immutable original bounded Recorder frame shared by raw run records. Retains `entity_id`, `power_entity`, aware `start`/`end`, original `energy_states`/`power_states` arrays of `{at, state, unit}`, `energy_reported_at`/`power_reported_at` or null, `limited` and `synthetic`. `at` is the original state update time. State strings and per-event units remain original, including unknown/unavailable states and attribute-only unit changes. The reported timestamps refer to actual matching current HA reports, not carry-in samples. Input is limited to 2,049 states per sensor, fourteen hours and 512 KiB. Supported conversion units are Wh/kWh/MWh and W/kW. No fabricated counter points are persisted. |
| `appliance-raw-<sha256>.json` | Immutable raw cycle view with source-bound `id`, `entity_id`, `power_entity`, aware `started_at`/`completed_at`, `quality: recorder_state`, `synthetic`, `history_ref`, `training_usable`, nullable validated `profile` and original-time canonical power `points` (`at`, `power_w`). The identity includes the validated profile, allowing a previously unverified physical run to acquire a conserved view without deleting the earlier evidence. Optional `rejection: complexity_limited` records bounded-profile admission failure. Only eligible views contribute to reconstruction. Overlap reconciliation prefers the conserved actual-timing view and counts one physical run once. Frame, view, model, observation and progress writes share one transaction. |

Frames assembled from the live HA state buffer may include
`observation_only: true`. They retain original state times and completed
evidence for the daily learner. This marker does not itself change the wire
schema for older archived frames.

New original frames also carry an optional `observer_session`, a nonempty live HA
observer identity of at most 64 characters. Missing identities cannot establish
new continuously followed coverage. New raw cycle views store boolean
`observation_coverage`. Their identity includes that outcome so later verified
observation can coexist with an earlier rejected view. A valid raw profile still
requires full followed coverage before `training_usable` becomes true.
`rejection: not_observed` and `raw_history.status: not_observed` retain unobserved
curves without modifying a good profile. Explicit complexity rejection remains
independent. Older accepted raw views remain preserved without acquiring an
observation-coverage claim.

Profiles contain `power_w` (consecutive mean AC W with a potentially partial last phase), `phase_seconds` (300 for native five-minute evidence or 900 for legacy/manual/hourly estimates, default 900 when absent), optional `measured_duration_seconds` (total cycle seconds ending within that last phase, null or absent for legacy complete phases), `samples` (positive
completed-cycle count, or one placeholder sample for manual estimates) and `evidence` (`measured`/`synthetic`/`manual`/`hourly_estimate`). Device settings may retain `manual_profile` (`duration_minutes`, `energy_kwh`), `learned_profile`, `learning_source` (Energy power entity), `last_detected_end` (latest accepted fine completion) and up to twelve `recent_cycles` summaries. The effective `profile` switches to automatic learning after the first complete sample. Original manual values and detected archives remain retained. Power binding changes withdraw learned evidence and restore the manual fallback. Additional source-bound JSON fields in `devices[entity]` are:

Irregular profiles additionally contain `phase_durations_seconds`, a tuple/list of
positive finite elapsed seconds with one duration per `power_w` entry and at most
2,048 phases. When present, these exact durations own the time and energy
meaning, `measured_duration_seconds` is null, and the legacy `phase_seconds`
default does not imply a raw measurement cadence. Total duration remains fifteen
minutes to twelve hours. Energy is the exact sum of phase W times phase seconds
divided by 3,600,000. Absence/null retains the original uniform-profile contract.
The app, solver refinement, Savings replay and HA sensors use the same durations.

| Field | Meaning and units |
| --- | --- |
| `report_coverage` | Mutable current power-report coverage: `power_entity`, nullable live HA `session`, aware UTC `captured_at`/nullable `reported_at`, boolean `valid` and up to 168 `[start, end]` UTC observation `windows`. Windows whose end is older than fourteen hours are removed. Only new captures in the same observer session and uninterrupted app lifetime extend coverage. Report and capture gaps may be at most 600 seconds. Unchanged reports count through `last_reported`, not `last_updated`. A restart or invalid report interrupts observation. Coverage never authorizes a physical command. |
| `profile_basis` | Selected profile provenance: `statistics` for provisional hourly/five-minute reconstruction, `observed` for continuously followed raw cycles or `explicit` for explicit-only completion evidence. Previously accepted legacy profiles may omit it. Followed cycles supply the selected model without later statistical shape or energy scaling. |
| `learning_weight`, `first_detected_start` | Fine aggregate weight at `last_detected_end` and first accepted aware UTC start. Automatic weights use the fixed 90-day half-life. Explicit completions keep their arithmetic-mean contract. `learning_source` binds retained automatic fine or hourly aggregates to their actual Energy power entity after every reconstruction, including explicit-cycle submission. Pure explicit profiles have no power owner. Relinking withdraws automatic summaries and rebuilds retained explicit-only evidence atomically without changing frozen task profiles. The in-memory archive cache is invalidated only after the successful withdrawal commit. |
| `daily_learning` | Optional queried-through boundary for each recent learning resolution (`300`, `3600` seconds), stored as an aware ISO timestamp and bound to `power_entity`. A successful empty range can advance a query boundary without claiming measurement coverage. Missing progress triggers the initial import. A source change drops the old checkpoint. |
| `learning_history` | Latest validated fine upload: `power_entity`, `synthetic`, received `start`/`end` (exclusive), `expected_intervals`, `usable_intervals` and detected candidate count `detected_cycles`. Initial counter baseline and missing/reset intervals are not usable deltas. |
| `raw_history` | Mutable current Recorder projection in the progress document: `power_entity`, aware capture `start`/`end`, `limited`, `synthetic`, `status`, canonical `power_curve` (`at`, nullable `power_w`) and `energy_curve` (`at`, nullable `kwh`), plus nullable `cycle_started_at`/`cycle_completed_at` for the inspected run. Status is `running`, `complete`, `unverified`, `limited`, `complexity_limited` or `no_complete_cycle`. Original timestamps remain visible. This field does not itself version the model or authorize work. Source changes withdraw the old projection. Completed raw originals remain in immutable frames/views. |
| `hourly_profile`, `hourly_weight` | Separate aggregate with `evidence: hourly_estimate`, raw accepted sample count and recency weight at `hourly_last_end`. Quarter-hour phases uniformly spread each measured hourly kWh. They are estimates, not finer measurements. |
| `hourly_first_start`, `hourly_last_end`, `hourly_synthetic` | First accepted run start, latest accepted completion and whether simulated evidence contributes to the hourly aggregate. |
| `history_import.power_entity`, `phase` | Owning power entity and `discovering`, `processing`, `complete`, `unavailable` or `failed`. Missing `start` means discovery has not found a paired range. |
| `history_import.start`, `end`, `cursor` | Aware hourly UTC initial examined boundary, target boundary and exclusive committed core checkpoint. No cursor means no bounded range yet. Failed work resumes this checkpoint. |
| `history_import.expected_intervals`, `usable_intervals`, `detected_cycles` | Cumulative core hours examined, usable paired nonreset hourly deltas and accepted hourly cycles. Retries and read overlap never add to these totals twice. Missing hours count only toward examined hours. |
| `history_import.last_batch` | Last committed core `start`, exclusive `end`, expected/usable interval counts and accepted cycle count, excluding detector overlap. |
| `fine_import` | Source-bound fine scan with the same phase/bounds/count fields as `history_import`. `cursor` moves backwards from the fixed `backfill_end` to `start` in seven-day cores. `forward_cursor` moves forward from `backfill_end` to the growing `end` in seven-day cores, examining extensions before the older backlog resumes. The examined ranges are `[cursor, backfill_end)` and `[backfill_end, forward_cursor)`. All four boundaries are aware UTC instants. Counts represent committed five-minute core intervals, never the unexamined gap or read overlap. Empty weeks advance examined coverage without declaring older data absent. Complete requires both cursors to reach their respective targets. Extensions reopen completed scans without resetting the backwards cursor. Both cursors, original evidence and counts commit atomically and transfer across backends. `fine_history_request` projects the exact next core and overlap. |
| `profile_sources` | Selected model counts of distinct `fine_cycles` and contributing, nonoverlapping `hourly_cycles`. An hourly-only profile uses cycles near the median duration. Fine observations supersede overlapping hourly ranges without deleting original evidence. |
| `hourly_profile_policy` | Integer policy version used to rebuild the selected hourly estimate from its saved cycles. Existing estimates without the version are rebuilt when the archive is complete. |
| `learn_additional_profile` | Per-device opt-in to learn at most one additional program. Missing or false means disabled. |
| `additional_profile` | Optional learned profile with the same phase and energy contract as `profile`. Appears only when distinguishable recurring cycles support two profiles. `profile` is then the default. |
| `observed_run` | Separate measured activity with owning `power_entity`, aware `started_at`, `observed_until`, measured `energy_kwh`, frozen optional `profile`, pending recognition candidate `additional_profile`, optional selected or recognized `program` and status `observed`, `uncertain`, `idle` or `complete`. This never supplies authenticated task feedback. Recent observed activity may create fixed remaining planning work. Only newly accepted running evidence may intercept readiness or set its frozen observed profile. Admission requires a newer observation timestamp and an actual age from zero through 600 seconds at app processing time, including monotonic elapsed executor and archive/refinement work after UTC operation entry. The process-local timing marker is never persisted. The closing timestamp remains a replay watermark. Idle after missing evidence does not invent a completed-cycle sample. |

The effective profile averages distinct cycle energy with the existing recency
weights and uses available fine observations for timing. Raw resolution-specific
archives remain immutable. A pending task overtaken by observed manual activity
uses `execution_observed`, retains its original profile and has no fabricated
attempt or events. It remains unresolved until user cancellation, including after attempt expiry or authenticated started/not_started/completed feedback, preventing a
second start after the manual run ends. Feedback still updates the actual attempt and its event archive. Fine progress, evidence and changed
model/task state commit in one transaction and transfer with the shared archive.


Prefix archive reads remain namespace-bound and reuse an active transaction,
including its uncommitted rows. Numeric measurement faults are excluded from
usable-interval counts, not written as nonfinite JSON or admitted into profiles.

`learning_history` and `history_import` are stored only in the mutable progress
document. Model and task changes create immutable per-entity versions when
stored content changes. Progress, accepted
cycle archives and any changed state pointer commit in the same SQL transaction.
Failure rolls back every participating document before live state changes.
Backend transfer copies progress with the rest of the planning namespace.

Progress, cycle-profile learning and inactive hourly candidates do not change
`appliance_revision` used by planning. Task changes, manual profile settings and
observed-run transitions do. The public appliance read revision still changes when
the learned profile changes so the interface reloads its projection. API-only
`history_request` projects
the next seven-day core from the cursor, together with app-owned `read_start` and
`read_end` including detector overlap. `learning_half_life_days`, `profile_kind`
and `learning_status` are projections, not additional persisted policies. Historical
planning uses `provisional` status. The first complete fine cycle supplies a usable provisional profile.
The first usable hourly cycle activates its estimate during backfill when neither
a ready fine model nor a manual fallback takes precedence. New models never rewrite frozen accepted tasks.

See [automatic appliance learning](APPLIANCE-LEARNING.md). Task profiles are copied
at submission. Later learning cannot change acknowledged work. An attempt has a
UUID, status, planned/actual start, issue/expiry time and optional actual completion.
Events contain attempt ID, outcome, aware observation time and cancellation assurance.
Settings, task changes, cycle/request evidence and the current state pointer commit
in one SQLAlchemy transaction before live state changes. Unknown execution survives
restart. All these documents transfer with the existing all-table backend migration.
The source database is not needed afterward. Once a device or task version is
more than 30 days old and has no retaining references, ordinary archive
maintenance can remove it.

Plan snapshots add `appliance_revision`, exact `appliance_evidence` baseline inputs
and immutable `problem.appliances` (task ID/entity, window, profile and optional fixed
actual start). The revision excludes plan publication IDs/timestamps so ordinary
publication cannot itself trigger another solve. Refinement preserves the original
`demand_evidence` forecast/configuration references. Derived residual loads belong
to `problem.intervals`. `appliance_evidence` retains copies of the input baseline
forecasts used to calculate them, not the resulting interval loads or a fabricated
forecast archive ID.
Original plan output retains
`appliance_schedule`, chosen start/end, complete cycle kWh and exact interval kWh.
These are logical references to original plans/tasks and are never recomputed in
place. Technical credentials and physical control configuration remain outside
these app-owned documents, as before.

Appliance planning cancellation retains the original `attempt` and execution
events, clears task schedule/plan linkage and sets task `status` to `cancelled`.
Later matching observations may update execution evidence without changing that
closed planning status. Retained original plans and older historical manifests
preserve their own schedule evidence. Superseded task versions follow the
30-day rule when no retained document references them.
No physical stopped/completed measurement is manufactured by cancellation.

Split HA inputs additionally retain `finish_date` (local ISO calendar date),
`finish_time` (local ISO clock time, without offset), and `finish_time_zone` (IANA
HA timezone). `finish_before` is the resulting aware timestamp or null while the
draft is incomplete/invalid. These fields never change accepted tasks or planner
revision. Readiness still requires a valid future deadline in the supported window.

`appliance-feedback-<sha256>.json` is an immutable complete snapshot of a cancelled
historical task after late correlated physical feedback. Its canonical
`appliance-task-<uuid>.json` is updated in the same transaction. The current task
pointer/revision are unchanged, so late evidence cannot affect replacement work.


Contract calendar dates are a transport/UI convenience only: stored period and
bonus `effective_from`/`effective_until` values remain canonical timezone-aware
instants. The HA installation supplies the conversion timezone. Changing a bonus
clock through HA creates a new contract revision rather than mutating stored plan
inputs. Monetary presentation rounds to two decimals, without changing numeric
storage or calculation precision. No table, field or backend migration is added.

Contract bonus JSON stores optional `price_condition` as null or `{expression, operator, threshold}`. Threshold is a decimal string, expression is bounded arithmetic text and operator is one of the six stable comparison identifiers documented in BONUS-RULES.md. ContractStore owns validation and immutable content identity. No SQL columns or relationships change. The shared document table and all-backend transfer include this payload.

Price-period JSON `effective_until` is a derived exclusive boundary equal to the next rule start. The final value is null. ContractSchedule validates continuous coverage and unique increasing starts. The UI exposes only starts, so there is no independently editable expiry or new SQL schema. No price rule applies before the first start.


Contract document JSON can include `periods[].contract_start`, each price rule's timezone-aware original supplier contract start, independent of `periods[].effective_from`. It is not a document-level field. Changed terms keep their supplier start. A supplier change can use a different start and opaque bonus counter identity. Bonus first-period boundaries are clamped to that start, so previous suppliers' exports do not consume the new budget. It is owned by `ContractStore`, used by the editor's anniversary reset, included in new revision identity and transferred with the existing `contracts` namespace across all database backends. Older documents without this optional metadata retain their original content hash. Displaying a confirmation default does not rewrite them. There is no SQL column/index change. Preview drafts and temporary derived bonus baselines are bounded in-memory UI state, not committed configuration or historical evidence, and are never transferred or used for planning.

New browser-created contracts obtain an opaque UUID from the app. The editor does not supply a name as `contract_id`. The initial bonus counter identity is also system-managed. There are no contract-name or rule-name fields/columns in the durable contract document. Existing technical identifiers in immutable versions are retained to keep original references verifiable.

### Original forecast-quality evidence

The same `demand` namespace now owns immutable `quality-day-YYYY-MM-DD.json`
midnight baselines. `day` and `timezone` define the original HA calendar day.
`start` and `end` are its exclusive UTC bounds. `captured_at` is the actual
post-transition capture time and `observed_at` is the last pre-midnight
observation, not a backdated plan timestamp. `context` freezes source bindings,
display names, original comparison names, initial controlled-consumer identities
and `input_snapshot.demand_evidence` / `solar_evidence`. These entries reference
existing immutable forecast/configuration documents and retain `forecast_version`,
`configuration_version`, `model`, `issued_at` and PV `source_ids` where applicable.
They contain no new solver inputs or invented observations. `capture_issue` and
null `context` explicitly represent an unobserved midnight. `version` hashes the
record. A missing day record is absent evidence, never a zero-energy day.

`context.expected_sources` retains configured source IDs and display titles so
missing household, component or PV forecasts remain explicit even when another
family had usable midnight evidence.

`quality-days.json` is the descending retained date index. Baseline and index
commit atomically through the existing unique namespace/name key. Day listing
returns at most 20 dates per page and does not prune history. Controlled-consumer
eligibility reuses the existing atomic activation history and immutable original
plan fields. Publication time assigns controls to the day, including the plan
already active at midnight. No second eligibility write can fail after publication.
Read failure withholds the comparison. Daily totals, errors and
scores are derived read results in kWh or percent, not stored as measurements.
These documents participate in all four backend persistence/migration contracts
without new SQL columns, tables, indexes, relationships or external stores.

The existing `demand` document namespace additionally owns `quality-history-<binding-sha256>-YYYY-MM-DD.json` daily pointers. A pointer contains `block`, `received_at` and `request`. The binding hashes `entity_id`, HA registry `device_id` and source `unit`. `quality-block-<sha256>.json` is immutable and contains `entity_id` plus `hours`, tuples of UTC hour start, cumulative normalized kWh and meter kWh. The day pointer retains the current receipt. Standalone `quality-receipt-<sha256>.json` documents were legacy duplicate receipts and have no runtime reader. Requests retain source, UTC start/end, configuration binding and request version. Daily addressing uses the existing unique namespace/name key. Receipt admission reads the affected daily pointers and their original blocks in bounded batches within the same transaction that installs the replacement. No global listing or new SQL index is required.

Forecast Quality charge-counter blocks can also contain `charge_shifts`. Each row
contains the UTC hour start, the preceding and current Recorder cumulative sums
in kWh, and the estimated kWh to allocate to the preceding hour. The two sums
bind the estimate to both original endpoints. A receipt can contain
`charge_power_entity` and `charge_power_direction` (`1` or `-1`, with normalized
positive power representing charge). The optional evidence augments the
immutable block. It does not replace the original `hours` tuples.


The same namespace owns immutable `quality-components-<household-forecast-version>.json` references to the same-issue individual composite forecast archive. This preserves component evidence when a different household model was selected. Existing forecast documents remain the prediction authority.

Original plan JSON adds `forecast_quality_sources`, `forecast_quality_names` and `forecast_quality_controlled`. These freeze metering identities, bounded display names and controlled consumer entity IDs at publication. Optional `display_sources` maps stable planning device/source IDs to HA entity IDs for presentation. Daily forecast contexts retain the same mapping for their solar sources. Historical views use these frozen links, or existing `comparison_bindings`, to overlay current Energy names in response copies. Forecast-quality views also resolve source identities from the retained original forecast configuration, including older daily captures. Removed sources retain archived names. These labels and links are outside the original solver input hash. No existing archived document is rewritten for a rename. Reads use original forecast/configuration versions. Missing bindings in older plans remain explicitly unavailable. Values use kWh, UTC timestamps and registered HA units. These documents and plan fields transfer with every table through the existing cross-backend transfer. They introduce no separate database, credentials, executable models or source-backend dependency. See [Forecast quality](FORECAST-QUALITY.md) for admission, corrections, eligibility and query bounds.

The `solar` namespace additionally retains immutable `quality-source-models-<forecast-version>.json` maps from source ID to the actual predictor used at forecast creation. A mixed calibrated/physical PV forecast therefore retains the correct model per roof independently of later model selection. These maps use the same namespace/name key and shared cross-backend transfer.

Forecast-quality reads snapshot the bounded daily-pointer set in one SQL statement through `SqlDocuments.read_many`. Referenced blocks are immutable, so a concurrent Recorder baseline correction cannot mix old and new cumulative endpoints across midnight. This avoids holding the app's planning lock while rendering a quality page. Missing pointers remain absent. The existing namespace/name key supports the bounded lookup on all four backends.

### Legacy physical checkpoint

The `savings` document `physical-reference.json` is retained historical data only.
Earlier versions stored independent battery stock and capacities here. New Savings
processing neither reads nor advances a simulated battery trajectory. Legacy
checkpoint documents transfer unchanged with the document archive. Capped cash
reports may retain `oep_savings_days.payload.checkpoint.cash_counters` as
historical evidence. The current daily estimate has no bonus counter dependency.

### Historical bonus counter documents

The `documents` table additionally permits the `savings-bonus-counters` namespace.
`CounterStore` owns immutable `<version>.json` books and the transactional
`current.json` pointer using the existing unique `(namespace, name)` key.
Books retain `recorded_at` and `seeds`. Each seed stores `rule_id`, `period_start`,
`used_kwh`, `meter_kwh`, `entity_id`, `observed_at` and `component_meters`.
Energy values are kWh. Times are aware UTC instants. The rule/period/source link
is logical, validated against the current contract and frozen measurement
bindings rather than a SQL foreign key. Component readings sum to the aggregate
meter. These automatically derived historical anchors initialize old settlement
intervals. Historical statistics seeds also use the existing optional
`statistics` JSON described in the annual counter extension, including Recorder
identities, reference/latest sums, physical availability, confirmed prefix and
history digest. Their immutable origin documents retain the same statistics
and confirmation provenance. Validation against the live counter-book version
is process-local. Restart re-requests HA evidence before cached reuse. They never replace confirmed planning books in `bonus-counters`.
Backdated anchors and their provenance are also retained in immutable settlement
results as `counter_seeds`. No new table, column or index is needed. Complete
backend transfer includes both namespaces, their immutable books and pointers.
The active historical book retains up to the shared 64-seed limit. New requested
periods always survive admission, including older periods. Remaining slots retain
the most recently observed other periods. Replaced/evicted immutable books remain
archived. This bounded cache does not prune current planning confirmations.


### Bonus opening origin documents

Both `bonus-counters` and `savings-bonus-counters` may additionally contain immutable
`<seed-digest>.origin.json` records owned by `CounterStore`. These use the existing
`oep_documents` catalogue key and active SQLAlchemy engine. There is no SQL schema or
index change. Complete database-backend transfer includes these documents.

The digest identifies normalized exact seed content. `seed` repeats that identity
for validation. `source` is `home_assistant_history` or `manual_confirmation` and
`recorded_at` is an aware timestamp. A missing or unreadable origin is unknown.
It never changes the seed, counter book hash, original plan or calculation result.
Original documents and previously recorded origins are not rewritten.

Automatic origin fields are `history_start`, `history_end`, `anchor_hour` (aware
instants), `hourly_rows` (count including the pre-boundary anchor),
`start_sum_kwh`/`end_sum_kwh` (cumulative reset-aware HA statistics),
`request_version` and `history_digest` (SHA256 references). Their difference
reproduces the seed's used export kWh. Source meter IDs, physical cumulative
readings, period start and opening measurement date remain in the attached seed.
The metadata contains summary evidence, not all transferred hourly rows. A digest
supports content comparison and is not independent proof of provider authenticity.
Seed, origin and pointer writes share one document transaction on all backends.

## Additional identified price comparisons

The original `oep_price_pairs` and `oep_price_decisions` retain the initial
EnergyPriceForecast/Epex history. Additional pairs have explicit source identities.
Both tables belong to the active engine and every verified backend transfer.
There are no database foreign keys to immutable normalized price documents.
Version fields are logical references into the `prices` document namespace.

### `oep_price_comparison_pairs`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `area` | String(32), PK | Market area. |
| `bucket` | Integer, PK | Receipt-to-delivery lead bucket, zero based. |
| `cohort` | UTC microseconds, PK | UTC collection hour of the first matched original receipt. |
| `target` | UTC microseconds, PK | UTC delivery-hour start, used for scoring and joining published truth. |
| `primary_price` | Double | Original complete-hour primary forecast in EUR/kWh. |
| `alternative_price` | Double | Original complete-hour challenger forecast in EUR/kWh. |
| `primary_version` | Signed BigInteger, FK to `oep_price_versions.id` | Immutable primary normalized source version. |
| `alternative_version` | Signed BigInteger, FK to `oep_price_versions.id` | Immutable alternative normalized source version. |
| `primary_source` | String(128), PK | Explicit ordered primary provider identity. |
| `alternative_source` | String(128), PK | Explicit ordered alternative provider identity. |

The composite primary key prevents another receipt from replacing an original
pair. `oep_comparison_targets` indexes area, primary source, alternative source,
bucket and target. Equality predicates precede the bounded target range.
The shared `oep_price_actuals` key `(area, target)` supports the truth join.

### `oep_price_comparison_decisions`

| Field | Type / key | Meaning and use |
| --- | --- | --- |
| `area` | String(32), PK | Market area. |
| `bucket` | Integer, PK | Independent forecast lead bucket. |
| `day` | String(10), PK | Completed daily assessment date in UTC. |
| `preferred` | String(128) | Pair-local statistical preference after assessment. |
| `challenger` | String(128), nullable | Pending pair-local challenger. |
| `streak` | Integer | Consecutive qualifying UTC daily assessments. |
| `primary_mae` | Double, nullable | Primary mean absolute error in EUR/kWh. Null without matched evidence. |
| `alternative_mae` | Double, nullable | Alternative error on exactly the same samples in EUR/kWh. |
| `hours` | Integer | Number of equally weighted matched delivery hours. |
| `days` | Integer | Number of distinct settled delivery dates. |
| `reason` | String(64) | Stable policy outcome code. |
| `primary_source` | String(128), PK | Ordered primary source identity for this assessment. |
| `alternative_source` | String(128), PK | Ordered alternative source identity for this assessment. |

`oep_comparison_latest` indexes area, primary source, alternative source, bucket
and day. The latest-decision lookup uses equality filters and descending day with
limit one. Retention is indefinite. Scoring still reads only the completed
30-day window and does not rewrite historical assessments.

### Price selection document contracts

`DailyPrices` in `prices/daily.py` owns `daily-<identity>.json` in the `prices`
namespace. Identity is the SHA-256 of area, EUR currency, installation timezone
and local ISO date. Each document contains `day` (ISO calendar date), `start` and
`end` (aware ISO UTC instants), `timezone` (IANA name), `market_area`, `currency`,
`status` (`incomplete`, `provisional` or `final`), `quarters` (ordered records with
aware UTC `start`/`end`, finite `market_price` in EUR/kWh and `price_kind`), and
`cheapest`/`most_expensive` (arrays of quarter-start instants, including all ties at
the twelfth price in each direction for a complete day, otherwise empty). Each UTC quarter lasts fifteen minutes.
A local DST day therefore contains 92 or 100 quarters. No SQL columns, indexes or
constraints change. Shared document transactions and engine lifecycle guards own
atomicity. The refresh worker serializes these writes with financial publication.
Unchanged documents are not rewritten. Reads are bounded to four keyed local dates.

Retained elapsed quarters preserve full-day context when forecasts roll forward.
Future forecast quarters require currently usable source coverage. Provisional
rankings may change. Published corrections replace earlier published quarters until
the whole day is final. Forecasts never replace published quarters. The first
completely published document is final and remains
immutable, including after published corrections. Ties are ordered by UTC start.
The two selections can overlap when both cutoffs have the same price. Reads
derive the selections from retained quarter prices, including for legacy
documents, without rewriting the retained evidence. Retention is indefinite.
Ordinary shared-schema backup and cross-backend transfer include these documents.
The browser consumes the projected selections.
Original plan evidence and current settlement-price corrections are independent.

Within `oep_documents`, namespace `prices`, `SourceSelection` owns
`source-selection-<area>.json` and daily
`source-selection-<area>-<UTC-date>.json` snapshots. They map lead-bucket strings
to global automatic decisions, including preferred source, challenger, streak,
assessment date, reason, assessment-pair source identities and available matched
scores. Those identities travel with the scores, including retained preferences.
Pair-local decisions alone
do not establish the global recommendation among three sources.

`source-preferences-<area>.json` stores `preferences`, a three-element array of
source IDs or null for Automatic, and `version`, a SHA-256 digest of area plus
preferences. `source-preferences-<version>.json` preserves the immutable revision.
Registered source IDs that are no longer market-eligible remain unchanged in
these documents and their digest. Runtime treats them as Automatic until the
source is eligible again or the user explicitly saves a replacement. Restoring
does not rewrite the pointer or immutable revision. New choices must be
market-eligible and support the selected window's horizon. A save may retain an
ineligible value only unchanged in its original bucket. Effective API preferences
remain distinct from exact stored preferences, so editing another bucket cannot
implicitly clear an inactive choice. Selecting Automatic explicitly clears it.
Optimistic saves check the current durable revision inside the transaction.
Runtime manual preferences change only after commit. Normalized price documents,
the existing `current.json` list, old hashes and historical plans are unchanged.


### Fixed daylight location documents

Export bonus JSON in the `contracts` document namespace may include
`daylight_location` on a `daylight` window. It contains `name`, `country`,
`region`, `latitude`, `longitude` and `timezone`. A saved place is part of the
immutable contract revision. Omitted locations continue to use the installation
location and preserve the original document identity. No SQL schema changes.

### Monthly bonus window documents

The `contracts` namespace in `oep_documents` additionally accepts bonus JSON with
`window: "monthly_schedule"` and `monthly_schedule`, an ordered twelve-element
January-to-December array. Each entry is null (disabled) or exactly
`{start_time: "HH:MM", end_time: "HH:MM"}`. Endpoints use the contract timezone,
include the start and exclude the end. An overnight range belongs to its opening
date even across month/year boundaries. Other strategies omit this array.
`ContractStore` validates and versions this immutable configuration. The shared
window resolver compiles it into exact billing edges and payment eligibility.
The existing SQL document table owns persistence and all-backend transfer.
There are no new SQL tables, columns, indexes, relationships or migrations.
Existing counters, identities, historical plans and archived bytes are retained.

The private `archive-backend.json` bootstrap binding is written by
`storage/adapters/lifecycle/files.py` during retained repository startup.
It is technical connection identity outside the active database. Moving this
writer changes ownership only and preserves its atomic replacement and private permissions.

## Read-only latest-decision ownership

`prices/storage/adapters/queries/selection.py` reads the latest decision for each
lead bucket through an existing SQLAlchemy connection. It preserves area and
provider-identity isolation, descending decision-day ordering and a one-row
limit per bucket. `SqlAlchemySelectionStore` retains standalone initialization,
atomic ingestion and decision writes. This ownership change does not alter any
table, column, type, index, row representation, unit or archived JSON contract.
The functional migration suite remains responsible for transfer of every table.


### Planning calculation history

`CalculationHistory` in `optimization/performance.py` owns `planning` keys `calculations-YYYY-MM-DD.json` in `oep_documents`. The date is the UTC start date. Each atomically appended array row stores opaque `id`, aware `started_at` and `finished_at`, whole-round `duration_seconds`, nullable actual `time_limit_seconds`, original `snapshot_id`, `strategy`, `intervals` count, publication `reason`, nullable native `stop_reason`, published `plan_id` and contract `currency`. No credentials or raw provider failures enter the document.

`calculations-<UTC-date>.json` arrays retain summary rows without `progress`. Each separate `calculation-<id>.json` document retains the full observation, including its bounded `progress` curve. When an eligible controlled EV stop requires the conservative base result, the detail also stores
`ev_fallback_attempt` with `primary_reason` and `fallback_reason` stop codes,
elapsed worker seconds (`primary_seconds` and `fallback_seconds`), solver
budgets in seconds (`primary_budget_seconds` and `fallback_budget_seconds`),
and `used` indicating whether a verified base candidate was selected before
publication checks. The summary keeps the primary solver budget and omits the
attempt detail. Legacy rows may omit the field. Both writes share one
transaction. The authenticated daily endpoint returns summaries. The detail endpoint loads one record by validated opaque ID when requested.

The detail may retain `solver_status`, the native outcome (`optimal`,
`feasible`, `infeasible`, `unbounded`, `no_candidate` or `error`), independently
of publication. The summary and detail both store the optional opaque UUID
`capture_id` after a successful opt-in capture write. Planning performance
marks a chart bar only if that identifier matches the capture currently stored
on the app host. Older summaries can omit the identifier, and a stored link can
outlive the file. The database archive stores the identifier only. The actual
solver input stays in the app's local capture file.

Nullable `build_seconds`, `solve_seconds` and `financial_started_seconds` are worker-relative durations. Nullable `worker_start_seconds` aligns the worker with the coordinator. Nullable `first_candidate_seconds` is whole-round elapsed time and requires an observed finite incumbent during final financial search, including a retained service-stage seed. `progress` contains up to 256 observations with whole-round `elapsed_seconds`, finite currency-valued `objective` and nullable finite `best_bound`. Service priorities are already fixed. Native feasibility is distinct from publication. No old archives are rewritten or backfilled.

When a solver worker reaches its parent deadline without returning, the detail can contain `timeout_progress`. It records the last reported `phase` and a `financial_candidate_seen` boolean. The conservative EV base and a controlled timeout that led to fallback retain their own phase evidence in `ev_fallback_attempt.fallback_timeout_progress` and `ev_fallback_attempt.primary_timeout_progress`. Phase evidence is absent for a worker that sent no report and for older records. Daily summaries omit both detail objects. A native candidate observation contains no schedule and does not authorize publication.

The existing composite primary key supports direct daily lookup. Local days read adjacent UTC partitions and filter aware starts. No new table, index or foreign key is introduced. `plan_id` is descriptive evidence. Shared database transfer retains and verifies these documents with all other data. Restart and source-independent transfer regressions use the shared SQLite, PostgreSQL, MariaDB and MySQL matrices.

Calculation diagnostics retain the last 14 installation-local calendar dates, including today. `HISTORY_RETENTION_DAYS` in `optimization/performance.py` owns the fixed policy. The cutoff is the first retained local midnight converted to UTC. The daily endpoint returns `retention: {days, min_day, max_day}` alongside its existing fields. Dates outside that period return an empty calculation list. Expired detail records return 410 while physical cleanup is pending, or 404 once deleted. No older diagnostics can be read through these endpoints while cleanup catches up. There is no retention setting.

The existing serialized history writer runs bounded cleanup at startup and when its local-date cutoff changes. Idle clock checks occur at most one minute apart, and cleanup resumes across restarts. Each transaction removes at most 128 expired summaries and their exact `calculation-<id>.json` records, updating or deleting the corresponding UTC index atomically. A UTC boundary partition may also contain retained local-day records, which remain unchanged. `SqlDocuments.first_before` uses the existing namespace/name composite key with an explicit prefix lower bound, exclusive name upper bound and one-row limit. `SqlDocuments.delete` removes one exact namespace/name identity. No table, column or index is added. Planning configuration, source/model documents, original plans, activations and financial history are outside this cleanup. Database transfer still preserves both indexes and individual observations. The destination runtime applies the same fixed retention policy.


Optional calculation recording uses one serialized background writer. The coordinator only captures a detached summary and at most 256 samples, then enqueues without waiting for SQL. Up to 32 pending observations bound memory. Queue saturation logs an unrecorded observation rather than delaying planning or fabricating a history row. Observations already outside the retained period are not written. Pending observations take precedence between bounded cleanup transactions. Individual write or cleanup failures are contained. Cleanup failures retry with a bounded clock-check delay and log recovery without exposing exception values. Normal shutdown stops planning, drains queued observations and any active cleanup thread, then closes the shared archive engine. Forced termination or storage failure cannot guarantee retained diagnostics. This changes no device command or solver budget.

### Forecast comparison and satellite irradiance documents

The existing `demand` and `solar` document namespaces retain
`quality-candidates-<selected-forecast-version>.json`. Demand entries contain
`forecasts`, an array of `{version, model}` references. Solar entries contain
`forecasts`, an array of immutable forecast-version references. They identify
same-issue alternatives to the original selected forecast. Original configuration,
issue time and per-source predictor maps remain authoritative. These documents
add no model-selection policy or solver input.

The `weather` namespace owns `quality-satellite-<sha256>.json` latest pointers and
immutable `quality-satellite-receipt-<sha256>.json` observations. Both payloads
contain `location` from the archived forecast, aware UTC `start`/`end`, named
`dataset`, actual UTC `received_at`, and `hours` entries with UTC interval `start`
and mean `ghi` in W/m². The pointer hash binds location, window and dataset.
Receipts retain their original values when a pointer advances. Null or absent
provider hours remain absent. The existing `(namespace, name)` key supports
bounded reads. Both writes commit in one transaction. These documents transfer
with the shared document table on SQLite, PostgreSQL, MariaDB and MySQL.


### Demand training-history JSON contracts

The existing `oep_documents` namespace `demand` now retains the same immutable
history-import documents as `solar`. No table, column or external file store is
added. The history owner manages the bounded importer and source continuity.
Solar retains its existing namespace, wire names, content hashes and cohorts.

| Document name | Meaning and usage |
|---|---|
| `history-import-discovery-<hash>.json` | One meter's monthly availability result with `entity_id`, Recorder `statistics_identity` (`metadata_id`, `source`, original `unit`), nullable aware UTC `available_start` and actual aware UTC `captured_at`. |
| `history-import-chunk-<hash>.json` | Immutable annual cumulative endpoints. Fields are `entity_id`, `statistics_identity`, integer `year`, aware UTC inclusive `start`, exclusive `end`, raw `hours` triples of Unix seconds, kWh sum and physical state, and `alignment`. Transfers retain at most 9000 rows over at most 367 days. Missing physical state does not invalidate an otherwise usable training sum. |
| `history-import-<hash>.json` | Immutable source checkpoint containing `entity_id`, `statistics_identity`, nullable `available_start`, aware `discovered_at`, annual `chunks` descriptors (`year`, `start`, `end`, immutable `reference`) and `conflicts` endpoint/value anchors. Conflicting endpoints are excluded individually without rewriting originals. |
| `history-import-current-<meter-hash>.json` | Mutable pointer to the last committed immutable source checkpoint. Chunk/checkpoint writes precede pointer advancement within the import transaction. Hashes use the existing Solar canonical JSON SHA256 representation. |
| `history-import-fault-<hash>.json` and `history-import-quarantine-<meter-hash>.json` | Original incompatible-source receipt and durable fault pointer. The fault records `entity_id`, `issue`, `incoming_kind` and `incoming_reference`. Source identity changes cannot mix accepted cohorts. Compatible rechecks clear quarantine to JSON null. |
| `consumer-history-cohort-<meter-hash>.json` | One selected consumer's accepted singleton mapping from entity to immutable source-checkpoint hash. Advances atomically with the source checkpoint only after all currently requested years complete. Partial year imports resume independently without replacing the previously accepted forecast input. |
| `household-history-cohort-<configuration-version>.json` | Atomically replaced mapping from every configured household/exclusion entity to its immutable source-checkpoint hash. Advances only when every source has completed the current import target without continuity faults. Restart reads these references rather than mixing newer partial source pointers. |

Consumer settings remain in their existing documents. Selected meters restore
accepted source history without restoring forecasts as live evidence. All these
records migrate with the existing shared document table and remain usable after
the source database is disconnected. Source faults and failed transfers preserve
original chunks. No production measurements belong in public fixtures.

Initialization or a changed demand definition may publish its first household
cohort directly from validated source checkpoints when every required meter
already satisfies the current import target without faults. An absent pointer
does not require another transfer of unchanged complete data. Incomplete sources
remain unavailable and a failed publication does not replace accepted evidence.
The normalized annual chunk cache is process-local, binds the original immutable
reference and does not add persisted fields or migration dependencies.

### Battery power windows

An installation document's battery may have an optional `power_schedule`
object. It stores `start_minute` and `end_minute` as distinct local
quarter-hour boundaries in the range 0–1439 and `charge_limit_w` and
`discharge_limit_w` as nullable DC terminal watt ceilings. The planning
snapshot retains the resolved `schedule_timezone` alongside the schedule.
An optional `override_entity` binds a Home Assistant on/off source. The snapshot
records `power_schedule_overridden` when the resolved override was on, so audit
and replay use the original effective limits. `battery_override_boundary`
records the last effective transition, including transitions coalesced into a
single Home Assistant report.
A missing schedule keeps the existing serialized installation shape and
uses the battery's ordinary ratings. The time windows require no database
schema change.

## Effective tariffs from Home Assistant scripts

A contract revision can optionally contain `tariff_script`, a Home Assistant
`script.*` entity identifier. The field is absent from built-in market contracts
and their immutable hash inputs. The paired integration executes direct script
actions with response data, using a bounded start and end in UTC. The
app validates both final rates against the original request before admitting
them. The short-lived response cache and test evidence are runtime-only.

Archived tariff segments from this source record effective `buy_price` and
`sell_price` in contract currency per kWh, `market_price: null`, and the
`home_assistant_script` source. The chosen script is preserved in the immutable
contract revision. No tables, columns or indexes are added. Script prices
already include the entire per-unit export remuneration, so OEP does not
compile separate export bonus rules for those plans.
