# Backend and JSON interface

The executable uses the Python standard library. The Bash launcher remains a
separate legacy reporter.

| Module | Responsibility |
| --- | --- |
| `vdf`, `steam` | Parse metadata and discover roots, libraries, accounts and managed storage |
| `launch` | Identify common launch methods and extract static path evidence from shortcut text |
| `prefix` | Find nested installation evidence using a bounded filesystem walk and Wine registry records |
| `inventory` | Build many-to-many links, classify ownership and measure allocated/logical storage |
| `processes` | Correlate same-user Linux process paths, Proton variables and AppIDs |
| `shortcut_edit` | Bind one reviewed edit to the offline database or running Steam session |
| `steam_live` | Verify a live shortcut, request removal and confirm disappearance via local CEF |
| `removal` | Build and review plans, confirm assumptions against fresh discovery, execute exact targets |
| `fs` | Walk directory descriptors without symlinks and validate inode and mount identities |
| `saves` | Find save candidates, verify copies and plan exclusive restoration |
| `state` | Lock, atomically store inventory and journal operations |
| `catalog` | Index games for display, search and sorting, estimate dates and classify ROM locations |
| `cli` | Validate command-line options, format details and expose scriptable workflows |
| `tui` | Render full-screen views and invoke the same review, confirmation and execution APIs |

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
| `duplicates` | `duplicates` with title, copy count, unique allocated bytes and individual entries |
| `inspect` | Shortcut identity, paths, redacted `launch_options`, `storage`, `running_pids`, `unreadable_pids`, `estimated_safely_recoverable` |
| `remove` | `game`, `storage`, `mode`, `backup_saves`, `review`, `complete` |
| `orphans`, `prefixes`, `shaders`, `scan`, `report` | `storage`, `complete`, and either `counts`, `allocated`, `reviewable` or cleanup preferences for a dry run |
| `doctor` | Steam roots, libraries, accounts, `shortcut_counts`, `shortcut_issues`, `diagnostics`, `discovery_blocks_globally`, `disabled_features`, backup and Trash information |
| `inventory` | `records`, `last_successful_scan` |
| `backups`, `restore` | `backups` or a restore plan with `backup_id`, `files`, `logical_bytes`, `running_pids`, `unreadable_pids` |

A shortcut identity contains `appid`, `game_id`, `account`, `steam_root`,
`slot` and `title`. Use the full identity for account or AppID collisions.
A storage row has `kind` (`prefix`, `shader` or `artwork`), `path`, `appid`,
`library`, `title`, `classification`, `eligible`, `default_selected`,
`reasons` and `size`. Prefix rows add `installation_profile` with `ownership`,
`installations` (absolute directory and evidence strings), `issues`,
`skipped_links` and `physical_user_file_count`. The latter is a heuristic count
of observed data files. Ownership describes the detected installations.
`prefix_confirmation` indicates that explicit whole-prefix approval is
required if selected. Inspection also exposes `associations` (role, confidence
and evidence) and `other_shortcuts` for each linked row. A size object carries
`allocated_bytes`, `logical_bytes`, `estimated_reclaimable_bytes` and
`measurement_warnings`. Measurements are snapshots and may be partial when
filesystem entries cannot be read. An installation or external size can be an
approximation based on the executable's containing directory. Only a managed
storage assessment can make a target eligible.

`remove --json` produces a proposal for the default selection. Its `review`
can be null when nothing is default-selected. A review includes the exact
`paths`, deduplicated `size`, `save_candidates` indexed by original prefix,
`prefix_confirmations` (exact paths requiring approval),
`user_data_confirmations`, `unbacked_user_data` and process blockers.
`unbacked_user_data` maps each affected prefix to groups with a directory
`path`, `files`, `logical_bytes` and `allocated_bytes`. These are estimates
based on physical user and application data outside the proposed backup.
 Save candidate files are relative to the prefix. A
future UI can render the proposal and use the Python API for newly selected
components and confirmation. A JSON proposal never authorises execution.

Doctor shortcut issues include shortcut identity, safe reasons, linked
`affected_storage` and `orphan_prefix_review`. Shortcut issues are scoped,
while `discovery_blocks_globally` reports incomplete authoritative discovery.
Diagnostic counts can overlap. For example, a recognised RetroArch Flatpak
counts as both a Flatpak and an emulator. Redacted rows omit shortcut identity
and replace affected paths with a count.

## In-process API

Create a `steam.Discovery` with `steam.discover(roots, libraries)`, then pass it
to `inventory.Inventory`. Resolve a shortcut from `Inventory.games`. Call
`removal.game_plan(inventory, game)` or `removal.orphan_plan(inventory)` for the
assessments. Pass selected `Storage` objects to `Plan.review`. After explicit
user confirmation, invoke `removal.execute` with the same plan and selection,
a callback that repeats Steam discovery, and a `state.State`. For each path in
`Plan.review`'s `prefix_confirmations` list, show its installation evidence and
obtain confirmation of the exact prefix. Pass the confirmed paths as `Path`
objects in `confirmed_prefixes`. Use the callback with the same discovery
scope on every invocation. The backend returns a
journal-shaped result. Callers must inspect both the operation status and
each target's status.

The curses game review can opt into `Plan.review(..., remove_shortcut=True)`.
One `yes` on the preview covers the displayed selection, including the backup
choice, whole prefixes and any user data outside the backup. The browser
passes the displayed paths as `confirmed_prefixes` and `acknowledged_user_data`.
When shortcut removal is selected, it also passes the exact reviewed
`game.shortcut.key` as `confirmed_shortcut` to `execute`. Only this mode accepts
an empty storage selection. Offline editing requires Steam to be closed. The executor checks the
account, slot, AppID, file identity, digest and process state. It preserves
surviving record payloads byte for byte and renumbers their numeric slots.
The database backup and replacement are verified before storage removal.
The final atomic replace follows successful storage work. A shortcut entry
in the journal records the original path, backup, method and progress.

With `allow_live=True`, a running Steam client selects the live route. It
requires a unique native Steam root and AppID and checks the active account,
app type, name, executable, starting directory and launch options in the
same shared context throughout the operation. Matching managed data must
be selected at review and absent before calling `SteamClient.Apps.RemoveShortcut`.
The original on-disk database is backed up and remains under Steam's control.
An unsuccessful final check or lost response leaves the journal marked
`unconfirmed`. There is no automatic retry or offline fallback.

The executor reacquires discovery under an exclusive lock, verifies the
paths and owners, preflights mounts and Trash, and verifies any requested
backup before staging. Subsequent targets are revalidated individually.
Profiles are cached per inventory and rebuilt during execution. The executor
compares reviewed installation and user-data evidence against fresh
directory and file identities. The bounded installation scan walks
physical directories even in runtime, cache and Windows profile locations.
Positive file-level runtime evidence affects classification. Manifests,
credible uninstall records and registered executable locations can still
protect those locations. The installation scan, size estimation and deletion
walk use directory descriptors without following symlinks and check Linux
mount identities before and during recursion. An entire batch
is not atomic. Journals describe completed, pending and staged items so
partial runs can be diagnosed. The Linux client holds no Steam transaction
lock, so users should keep the selected game closed until the operation ends.

For local verification run `python3 -m unittest discover -s tests -v`.
The fixtures are synthetic and use explicit temporary roots and XDG paths.
