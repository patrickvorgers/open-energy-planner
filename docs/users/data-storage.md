# Data storage and preservation

Open **Settings > Data storage** to inspect the database that holds OEP settings, original plans and retained calculation evidence. This is OEP's storage. It is separate from Home Assistant Recorder.

## Understand what is retained

The active database contains OEP configuration, rules, source/model versions, original plans and historical evaluations. SQLite is the default. PostgreSQL, MariaDB and MySQL are supported alternatives with their own server administration requirements.

Connection credentials and private bootstrap/recovery files remain outside the database. Preserve the complete OEP data directory as well as the active database when planning a backup. A database-only export is not automatically a complete installation backup.

### Database updates

Some OEP upgrades convert the database on first startup. **Updating the database**
shows the current phase, the active conversion and its position in the upgrade
path. It shows a processed-record count when the total is known and an animated
bar otherwise. When app language settings are available, the screen follows the
same preference during startup. You can close or refresh the browser tab while
OEP works. Keep the app running until the update and its checks finish. OEP reopens automatically
after the runtime starts.

The first update from database schema 1 to 2 builds a compact copy beside the
existing data and verifies every record before switching to it. Allow temporary
space for both copies and database journals. The conversion time depends on the
size of the database and the speed of its storage.

During **Releasing storage**, SQLite automatically compacts the upgraded
database and truncates its write-ahead log. Before compacting, OEP checks for
free space equal to twice the current database file size. If SQLite compaction
is interrupted, free space if needed and restart OEP. It resumes the release
phase without converting the records again.

On PostgreSQL, MariaDB and MySQL, OEP drops the old tables after verification.
An InnoDB shared tablespace may keep the released space for reuse inside the
database server.

The update from schema 3 to 4 rebuilds the index that protects archived
forecasts and model reports while other documents still need them. During
**Building indexes**, OEP reads the archived documents in batches. It then
indexes references from archived plans, replaces the old index, verifies the
new references and saves the database update. The screen
shows each step, whether OEP responds to status requests, and an animated bar
while a step has no record count. The update keeps the original
documents, measurements, forecasts and model results.
If the app cannot determine an older document's dependencies, the update stops
and keeps the prior index. The OEP app log identifies the affected archive area.

Schema 5 converts existing appliance snapshots to shared versions of each
appliance and task. Existing snapshots remain readable under the same identity
with the same contents.

Schema 6 stores identical sets of forecast blocks once. During **Share forecast
block sets**, OEP verifies that each archived forecast and model comparison
still owns exactly the same blocks. An archive on schema 3 goes through all
three updates in order. An archive on schema 5 only needs the block set update.

**Saving the database update**, **Releasing storage** and **Starting Open Energy
Planner** appear separately when active. On SQLite, the upgrade compacts the
file once after all conversions are saved. If there is insufficient free space or
compaction is interrupted, free space if needed and restart Open Energy Planner.
Startup resumes storage release from the already verified converted database.

If the screen displays **Database update stopped**, read the OEP app log for
the failure and check storage space and database connectivity before retrying
startup. Keep the matching backup of the previous app and database available
for recovery.

If the database schema version is not supported by the installed app, the log
names the found version, the supported version and the app version and build.
The screen keeps normal use closed. Restore a backup that matches the installed
app version, or install the app version that matches the database. The log
shows this message once without a stack trace.

### Plan history and daily Savings

Complete original plans are thinned automatically. The current active plan is always protected.

| Plan age | Complete original plans retained |
| --- | --- |
| Less than 24 hours | All publications, including ad-hoc recalculations |
| 24 hours to 3 days | The first publication in each UTC quarter-hour |
| 3 to 14 days | The first publication in each UTC hour |
| Older than 14 days | The first publication in each Home Assistant local calendar day |

Kept plans preserve their exact original contents. Thinning removes complete versions between those anchors. Separate activation and control evidence remains available, so pruning cannot falsely make an appliance appear uncontrolled in Forecast quality.

[Finalized daily Savings](savings.md#provisional-and-finalized-days) remain independent of full old plans. Temporary measurements and detailed calculation context expire only after their daily report and continuation are safely stored. Configuration, contracts and source/model archives have their own ownership. This policy does not change Home Assistant Recorder retention.

Stored JSON keeps its exact original values. OEP uses zlib compression when it reduces the size of the stored data.

Keep a consistent backup before upgrading or downgrading. Older app versions cannot read the new compressed representation. Restoring the complete matching app/database backup is the rollback route. Expired original plan versions and temporary quarters cannot be recovered from compact daily totals.

### Planning performance

[Planning performance](planning-performance.md#available-dates) keeps calculation summaries and detailed progress curves for the last 14 Home Assistant calendar dates, including today. Older calculation diagnostics are cleaned up automatically. This is independent of complete-plan thinning and daily Savings retention.

## Inspect capacity

For local SQLite, the page can show database size and available volume space. It warns below 1 GiB or 5.0% free. External database server free space remains unknown. OEP's local free-space figure must not be read as that server's capacity.

[![The Data storage screen showing SQLite capacity, one month of daily database size and the database connection controls.](../assets/data-storage.png)](../assets/data-storage.png)

[View the mobile Data storage screen.](../assets/data-storage-mobile.png)

*Check the active backend and the measurement scope. Unknown external capacity is not a measured zero and does not establish sufficient space.*

## Follow database growth

**Database growth** opens on the last month of daily observations. Open the date
control for shortcuts such as **Last 7 days**, **This month** and **All history**,
or choose **Custom period** and apply an inclusive start and end date. The arrows
move the selected period within the available history.
On opening the page, the **Database size** card and graph show the saved daily
observations. The card uses the latest saved observation, including its backend
and estimation status. Every app startup refreshes today's saved observation with
the current database size, including before **04:00** and when that local date
already has an observation. If the latest observation is older than the selected
period, widen the period to inspect that point. Without a saved observation the
size is **Unknown**. **Available space** still shows current volume capacity.

Choose **Refresh** to show the current database size in both the card and the
graph. When the chart shows the live observation, its tooltip is marked
**Current**. When no sizes are available and no chart is shown, use
**Observation** to inspect the measurement instead. The live view remains while changing
periods. Opening the page again returns to the saved daily view. Refresh never
overwrites or adds a saved daily observation.

[![After Refresh, the database card and Current graph point use the same live measurement.](../assets/data-storage-current.png)](../assets/data-storage-current.png)

Open **Period** and choose a standard shortcut or **Custom period**. For three months or a rolling year, enter **From** and **To**, then select **Apply period**. The graph shows the inclusive selected dates.
The summary shows the change between the first and last available observation
and shows the average change per elapsed day once those observations are at
least 24 hours apart. A decrease can reflect database maintenance. It is not a prediction of when storage will run out.

Every app startup records a fresh observation for the current local date at the
actual observation time. Collection and the history window wait until the
installation timezone is available. While the app runs, it also records one
measurement each day after **04:00 in the Home Assistant installation timezone**,
checked every minute, when that local date has no saved observation. No browser
page needs to be open. Days without a startup or scheduled measurement remain
gaps. After Refresh, today's live point can appear without changing the saved
observation. Two available points are needed to calculate growth.

Hover a point or focus the chart and use the Left and Right arrow keys to inspect
its timestamp, size, backend and estimation status in the tooltip. Screen readers
receive the same selected details. The chart has no repeated size or schedule
caption beneath it. Home and End reach the first
and last retained observation in the selected period. Unknown size never becomes
zero. When every size is unavailable, use **Observation** to inspect the recorded
timestamps, backends and estimation status. Refresh updates the view without
creating another daily point.

Measurements use the same scope as the capacity cards. SQLite includes WAL and
shared-memory sidecars, so file activity can change the total even when the
retained dataset shrinks. MariaDB and MySQL sizes are estimates. History moves
with the database when using **Change database**. Lines stop at a backend change
and growth is not compared across different backends.

## Change database deliberately

Use this operation only with backups and authority over the destination database. Existing OEP tables at the destination may be replaced after explicit consent. A connection check alone does not start the migration.

1. Choose **Change database**.
2. Supply the intended destination and choose **Test connection**.
3. Review the destination identity and the existing-data warning.
4. Save the offered recovery instructions before starting.
5. Confirm replacement only for the intended destination, choose **Migrate database**, then review and confirm **Change database** in the dialog. Cancel or Escape leaves the migration unstarted.
6. Wait for copy, verification and application restart. Confirm the active database and retained history afterward.

Normal app work pauses while the runtime drains and the archive is copied. Closing a browser tab does not cancel the server-side operation. A temporary loss of HTTP does not prove migration failed.

## Respect the recovery boundary

Before the target is released for normal operation, the screen can offer restoration of the retained source. After release, new writes may exist on the target. Returning to the old source then requires another verified migration rather than changing connection files back.

If interrupted, reopen Data storage and follow its recorded recovery state.
A standalone browser with an active session loads the recovery controls even
while the planner is paused.
If the retained source needs a schema upgrade, restore it first. Allow OEP to
finish the upgrade, then start a new transfer with fresh consent. Test connection
rejects an incompatible destination before pausing normal operation. Do not delete journals, select an empty archive or manually restore an old connection to bypass the message. For administrator recovery, use [database maintenance and recovery](../development/STORAGE-MIGRATION-UI.md#user-experience-and-recovery).

Database migration transfers OEP tables. It does not move Home Assistant Recorder or operate equipment. Preserved source data is recovery evidence, not permission to run two writable OEP instances against the same installation.

**Next:** [Troubleshooting](troubleshooting.md), or [the technical archive guide](../development/PLAN-ARCHIVE.md).
