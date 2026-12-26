# Backend and JSON interface

The executable uses the Python standard library. The Bash launcher remains a
separate legacy reporter.

| Module | Responsibility |
| --- | --- |
| `vdf`, `steam` | Parse metadata and discover roots, libraries, accounts and managed storage |
| `inventory` | Build many-to-many links, classify ownership and measure allocated/logical storage |
| `processes` | Correlate same-user Linux process paths, Proton variables and AppIDs |
| `removal` | Build and review plans, confirm assumptions against fresh discovery, execute exact targets |
| `fs` | Walk directory descriptors without symlinks and validate inode and mount identities |
| `saves` | Find save candidates, verify copies and plan exclusive restoration |
| `state` | Lock, atomically store inventory and journal operations |
| `cli` | Validate options, select rows, confirm actions and render results |

## JSON schema version 1

Use `--json` with a command. An invocation emits a single JSON object with
`schema_version: 1` on stdout. Diagnostics go to stderr. Argument parser
failures exit with status 2 and emit usage to stderr. Machine-mode failures
after parsing return an `error` string and numeric `status`, or a `matches`
array for ambiguous selection. Consumers should ignore additional fields and
unknown enum values. Byte quantities are integers. Paths are absolute unless
explicitly defined as relative. AppIDs are unsigned 32-bit integers. 64-bit
game IDs are decimal strings for safe use in JavaScript. Account and slot IDs
are strings.

| Command | Main fields |
| --- | --- |
| `list`, `search` | `games`, `non_steam_count`, `non_steam_executables_found`, `associated_size`, `shared_size`, `estimated_recovery`, `complete` |
| `inspect` | Shortcut identity, paths, redacted `launch_options`, `storage`, `running_pids`, `unreadable_pids`, `estimated_safely_recoverable` |
| `remove` | `game`, `storage`, `mode`, `backup_saves`, `review`, `complete` |
| `orphans`, `prefixes`, `shaders`, `scan`, `report` | `storage`, `complete`, and either `counts`, `allocated`, `reviewable` or cleanup preferences for a dry run |
| `doctor` | Steam roots, libraries, accounts, discovery counts, `diagnostics`, `disabled_features`, backup and Trash information |
| `inventory` | `records`, `last_successful_scan` |
| `backups`, `restore` | `backups` or a restore plan with `backup_id`, `files`, `logical_bytes`, `running_pids`, `unreadable_pids` |

A shortcut identity contains `appid`, `game_id`, `account`, `steam_root`,
`slot` and `title`. Use the full identity for account or AppID collisions.
A storage row has `kind` (`prefix`, `shader` or `artwork`), `path`, `appid`,
`library`, `title`, `classification`, `eligible`, `default_selected`,
`reasons` and `size`. Inspection also exposes `associations` (role, confidence
and evidence) and `other_shortcuts` for each linked row. A size object carries
`allocated_bytes`, `logical_bytes`, `estimated_reclaimable_bytes` and
`measurement_warnings`. Measurements are snapshots and may be partial when
filesystem entries cannot be read. An installation or external size can be an
approximation based on the executable's containing directory. Only a managed
storage assessment can make a target eligible.

`remove --json` produces a proposal for the default selection. Its `review`
can be null when nothing is default-selected. A review includes the exact
`paths`, deduplicated `size`, `save_candidates` indexed by original prefix,
and process blockers. Save candidate files are relative to the prefix. A
future UI can render the proposal and use the Python API for newly selected
components and confirmation. A JSON proposal never authorises execution.

## In-process API

Create a `steam.Discovery` with `steam.discover(roots, libraries)`, then pass it
to `inventory.Inventory`. Resolve a shortcut from `Inventory.games`. Call
`removal.game_plan(inventory, game)` or `removal.orphan_plan(inventory)` for the
assessments. Pass selected `Storage` objects to `Plan.review`. After explicit
user confirmation, invoke `removal.execute` with the same plan and selection,
a callback that repeats Steam discovery, and a `state.State`. Use the callback
with the same discovery scope on every invocation. The backend returns a
journal-shaped result. Callers must inspect both the operation status and
each target's status.

The executor reacquires discovery under an exclusive lock, verifies the
paths and owners, preflights mounts and Trash, and verifies any requested
backup before staging. Subsequent targets are revalidated individually.
Directory descriptors are opened without following symlinks, and Linux
mount identities are verified before and during recursion. An entire batch
is not atomic. Journals describe completed, pending and staged items so
partial runs can be diagnosed. The Linux client holds no Steam transaction
lock, so users should keep the selected game closed until the operation ends.

For local verification run `python3 -m unittest discover -s tests -v`.
The fixtures are synthetic and use explicit temporary roots and XDG paths.
