# deckclean

Review Steam Deck storage and remove a non-Steam game and its shortcut over SSH
in Gaming Mode when Steam's local client interface is available. deckclean links
shortcuts to their Proton prefixes, shader caches and Steam grid artwork. It also finds reviewed cleanup candidates
left behind by Steam and non-Steam games.

Requires Linux with `/proc` mounted and Python 3.10 or later. Installation runs
as your regular user. All deckclean commands work offline.

## Quick start over SSH

Run these commands after signing in as the `deck` user.

```sh
git clone https://github.com/2600box/steamdeck-non-steam-cleaner.git SteamDeck-Non-Steam-Cleaner
cd SteamDeck-Non-Steam-Cleaner
./install.sh
~/bin/deckclean doctor
~/bin/deckclean list
~/bin/deckclean inspect "Resident Evil 2"
~/bin/deckclean remove "Resident Evil 2" --dry-run
```

The installer puts a self-contained executable in `~/bin`. Use
`./install.sh --prefix "$HOME/.local"` to install into `~/.local/bin`.
Run `deckclean` if the installation directory is already on your `PATH`.
An SSH session must allocate a terminal for the browser and confirmations. For a
one-off remote session, use `ssh -t deck@steamdeck '~/bin/deckclean'` with your
Deck's hostname or IP address.

## Full-screen library browser

Run `deckclean` in an interactive terminal to open Games. The same browser
works in an SSH session while Steam stays in Gaming Mode. It uses Python's
standard-library curses support. If curses or a usable terminal is unavailable,
deckclean opens the text menu in an interactive session. Piped commands stay
in CLI mode.

| Key | Action |
| --- | --- |
| ↓ or `j`, ↑ or `k` | Move down or up in lists, details and previews |
| ←/→ or `h`/`l` | Switch views |
| Page Up / Page Down, Home / End or `g` / `G` | Scroll by page, jump to the top or bottom |
| Enter / Space | Inspect or expand a row / mark a row |
| `/` / `~` | Search as you type / toggle fuzzy title matching |
| `U` | Search across filters |
| `S` / `B` / `N` | Sort and set direction / largest first / most recently added first |
| `F` / `A` / `R` | Filters / cycle source / exclude microSD ROMs |
| `D` / `V` | Duplicate titles / toggle the broader variant and alias view |
| `X` | Review removal, or review restoration in Save backups |
| `S` in Review components | Include or exclude the Steam shortcut |
| `yes` / `no` then Enter | Approve or cancel the entire removal or restore preview |
| F5 / `?` / Esc / `Q` | Refresh / help / back / quit |

Games starts on non-Steam shortcuts with ROM entries visible. Filters cover the
game source, storage device, reclaimable storage, missing executables and
associated prefixes. Settings changes the visible columns and custom ROM
roots. Sort, filters and preferred columns are saved locally. All discovered
accounts and libraries still participate in safety checks when rows are hidden.

Search accepts multiple words and ignores case, accents and punctuation.
AppIDs, executable names, installation paths and launch options are indexed
locally. Details show static launch references and option names. Arbitrary
argument values stay redacted. If a game is missing, use `U`, check the Steam
source with `A`, and review Diagnostics for inaccessible libraries or
shortcut files. Steam entries are discovered from installed manifests.

MicroSD ROM exclusion uses mounted block device information and ROM references
under a `roms` directory. Add custom paths in Settings or supply
`--rom-root /path/to/roms`. A standalone emulator with no ROM reference stays
visible. Complex launch scripts may leave a ROM location uncertain.

Duplicate titles groups normalised names across Steam and non-Steam entries.
Open a group to review each copy, including its account, location and
installation evidence. `V` switches to groups with edition or region
variants, or alternative names tied to the same executable or ROM. Similar
titles and shared paths are inspection evidence. Each eligible game is
reviewed separately. Storage views support marking several components for a
single reviewed operation.

An allocated size beginning with `~` is partial or inferred. An unknown
installation may still have measured artwork or shader storage. Date added is
an estimate from the birth time of a manifest or associated Proton prefix
(`~`) or a first observation after the initial inventory (`+`). Steam
metadata does not consistently publish a per-game addition timestamp.
Catalogue entries present at the baseline stay unknown without filesystem
evidence. Last played is shown separately when Steam recorded it. Unknown
values sort last.

## Listing and inspecting games

```sh
deckclean                           # full-screen library browser
deckclean list --sort size         # allocated size, largest first
deckclean list --all --sort title  # also include Steam manifest games
deckclean list --sort added --exclude-sd-roms
deckclean list --steam-only --sort install --descending
deckclean duplicates --all
deckclean duplicates --broad --verbose
deckclean search "resident evil"
deckclean inspect "Resident Evil 2"
deckclean inspect --appid 3245187291
deckclean scan                    # refresh inventory and list storage
deckclean report > deck-storage.txt
```

List and search show one row per game. Use `--verbose` for component detail
and warnings, or `--json` for automation. CLI sort fields are `size`, `install`,
`recoverable`, `added`, `played`, `title`, `appid`, `location` and `status`.
Use `--ascending` or `--descending` to set the direction. Source flags are
`--all`, `--non-steam-only` and `--steam-only`. Other filters are
`--exclude-sd-roms`, `--internal-only`, `--microsd-only`, `--recoverable-only`,
`--missing-only` and `--with-prefix`. Search optionally accepts `--fuzzy`.
Inspect and remove accept a case-insensitive title fragment and show a
selection prompt for ambiguous titles.

 `--user` accepts a numeric account
ID or individual SteamID64 and filters shortcut results. `--library PATH`
adds a library and filters relevant results and cleanup plans to it.
`--steam-root PATH` chooses the Steam installation to discover. By default
deckclean discovers the conventional Steam locations and canonicalises aliases,
then reads library configuration and checks mounted SteamOS removable storage.

An inspection might look like this.

```text
Resident Evil 2 · AppID 3987654321 · account 12345678
Executable  /home/deck/.local/share/Steam/steamapps/compatdata/3245187291/pfx/drive_c/Games/RE2/re2.exe
prefix · ACTIVE · Resident Evil 2 · 8.3 GiB
  /home/deck/.local/share/Steam/steamapps/compatdata/3245187291
  installation · strong · Shortcut executable is within this prefix
prefix · ACTIVE · Resident Evil 2 · 715.0 MiB
  /home/deck/.local/share/Steam/steamapps/compatdata/3987654321
  launch · strong · Directory ID matches stored shortcut AppID
```

Installation data within a prefix contributes once to the total. Proton
overhead is shown separately where the installation directory can be identified.
Shared and protected storage is shown separately. Allocated bytes include actual
file blocks where reported by the filesystem and count hard-linked files once.
Logical bytes measure file lengths. Confirmed recovery remains an estimate
because snapshots, reflinks, compression and other processes affect free space.

## Removing a game

### Uninstall a non-Steam game from the browser

1. Close the game and any shortcut managers. You can stay in Gaming Mode
   if Steam exposes its local CEF interface. Otherwise switch to Desktop
   Mode and exit Steam completely before opening the browser.
2. Run `deckclean` over SSH, or press F5 to refresh an existing session.
   In Games, press `/` to find the game and press Enter to finish searching.
   Press `X` on the game. A single Proton prefix with one registered owner
   also opens that game's review.
3. Press `S` to mark the shortcut. A star marks each selected component.
   Check the account, AppID, installation prefix, any separate launch prefix,
   shader caches and grid artwork. Space toggles individual components.
   Use Enter to inspect a component. Protected items stay in place.
4. Trash is the default and retains disk usage until purged. Press `T` for
   permanent storage deletion. Save backup is enabled by default.
5. Press `X` to preview selected paths and retained items. Scroll with
   `j` and `k`, or press `G` for the end and `g` for the top. Verify the
   installation prefix is selected if you want to free its space.
6. Type **yes** and press Enter on the preview to approve all marked items
   together, including any shortcut, whole prefixes and files outside the
   save backup. Type **no** and press Enter, press Esc or leave the answer
   blank to go back. Restoring a backup uses the same single prompt.

If blocked, press `X` for process names and parent IDs. Esc twice returns
to components, where `X` runs a fresh check.

An unverified process means deckclean could not fully inspect it. The game
may already be closed. If only the environment is restricted, deckclean
recognises common SteamOS session helpers and Decky workers by their launch
arguments or parent relationships alongside their names. Readable game
paths and executable matches still block removal, as do unknown restricted
processes. Avoid stopping session services to clear a warning.

**Live Steam** in the preview means deckclean has checked the signed-in
account, non-Steam AppID, title and launch details with the running client.
Keep Steam open and leave the library unchanged. The client can clear Proton
and shader data when a shortcut is removed. Live removal requires all matching
prefixes, shader caches and account artwork to be eligible and selected.
Shared or newly created matching storage blocks the call. Steam-managed games
remain inspection only. External game folders and ROMs stay in place.

This feature uses Steam's internal, version-dependent shortcut API. It only
contacts the existing local `SharedJSContext` at `127.0.0.1:8080`. It never
enables debugging or opens a listening port. Keep the debugging interface
private. If verification fails, exit Steam fully and start a fresh review
with F5. deckclean never retries a live removal automatically or switches to
direct file editing mid-operation.

**Offline Steam** means Steam is closed. To remove just a shortcut and keep
its files, use this mode and unmark the storage components. If all storage
is protected, press `S` on the explanation screen to review only the shortcut.

Before changing game data, deckclean saves a verified copy of the account's
on-disk binary shortcut database under
`${XDG_STATE_HOME:-$HOME/.local/state}/deckclean/shortcut-backups`.
The result and journal give its exact path. This backup is mandatory even
if you turn off save backups. The shortcut is removed last. A partial failure
can leave some game data removed and the shortcut still registered.
An unconfirmed result means you should check Steam and the journal before
retrying. Steam can delay writing changes to disk. A successful live removal
is verified in the client and the stale entry is hidden during that session.
Restoring a whole database backup
replaces subsequent shortcut changes for that account. Keep Steam closed
and preserve the current database before attempting recovery.

### Data-only commands

```sh
deckclean remove "Resident Evil 2" --dry-run
deckclean remove "Resident Evil 2" --trash
deckclean remove --appid 3987654321 --permanent
```

Pick a numbered result when a title matches several entries. Then toggle
component numbers and press Enter to review exact paths, save candidates and
the estimated recovery. Type the displayed confirmation, including the
AppID. For example, permanent deletion of data for shortcut `3987654321` requires
`PERMANENTLY DELETE 3987654321`. Type `q` or press Ctrl+C to cancel before
confirmation. If the game or launcher is running, close it and start a fresh review.

If you installed with a shortcut and later created a separate play shortcut,
deckclean can select both the prefix holding the executable and the prefix
named by the play shortcut. A still-registered installer shortcut can protect
the installation prefix as a live dependency. Review that shortcut, remove it
from Steam if obsolete, and run a fresh plan. External installations, shared
launchers and ambiguous prefixes are protected. Only verified per-account Steam
grid copies can be removed as artwork. Source artwork files stay in place.

Prefix review inspects physical directories across the Windows drive,
including custom folders, Common Files, ProgramData, AppData and every
Windows user profile. This includes Desktop, Downloads, Documents and Public
folders when they exist physically inside the prefix. Profile symlinks are
reported and their targets are left alone. Executable locations, manifests,
independent uninstallers and Wine uninstall records provide installation
evidence. Proton's tracked runtime files, known system binaries and cache
installers are assessed individually. A directory name cannot hide an
installation manifest or a credible registry record.
If a prefix holds multiple installations or ownership is uncertain, the
game removal plan protects the whole prefix and shows the evidence. A verified
separate launch prefix and independently owned cache can still be removed.

The CLI and unmarked shortcut row leave the Steam entry intact. You can
remove it separately in Gaming Mode via **Manage → Remove non-Steam game
from your library**.

## Cleaning leftover prefixes and shader caches

```sh
deckclean orphans --dry-run
deckclean orphans
deckclean prefixes --clean
deckclean shaders --clean --permanent
```

An interactive `orphans` session offers candidate selection. `prefixes` and
`shaders` show all entries in their category and enter selection with `--clean`.
Select individual numbers, type `group APPID` to select eligible entries with
one ID, or type `shaders` to select confident orphan shader caches. Prefixes
start deselected, including empty directories and stale mappings. Review the
paths and type the displayed `TRASH ORPHANS` or `PERMANENTLY DELETE ORPHANS`
confirmation.

In the line-oriented CLI, an unreferenced prefix with multiple installations or residual ownership
uncertainty requires a separate confirmation of its exact path before the
batch confirmation. Review all the displayed installations first. A live
shortcut, running process, inaccessible installation or incomplete Steam
metadata still blocks removal. Cleanup operates on the whole verified prefix.

| Prefix ownership | Meaning |
| --- | --- |
| `CONFIRMED_SINGLE_INSTALLATION` | One installation directory is supported by the available evidence |
| `MULTIPLE_INSTALLATIONS` | Separate directories contain independent installation evidence |
| `POSSIBLY_SHARED` | The scanner found unresolved installation evidence |
| `SHARED_LAUNCHER` | A recognised shared launcher protects the prefix |
| `RUNTIME_ONLY` | The scan found no independent installation evidence. Physical user files may still be present |
| `UNKNOWN` | An inaccessible path, unexpected mount or inspection limit prevents a decision |

| Status | Meaning |
| --- | --- |
| `ACTIVE` | A shortcut, matching live prefix or process uses this storage |
| `SHARED` | Multiple shortcuts reference the storage |
| `ORPHANED` | Discovery found no live owner. Prefixes still require individual review |
| `POSSIBLY_ORPHANED` | No live owner was found and potential installed content or a matching prefix remains |
| `STALE_MAPPING` | Steam still has a compatibility assignment. Reviewable if no other blocker applies |
| `EMPTY_PREFIX` | The prefix directory had no entries when scanned |
| `MISSING_EXECUTABLE` | A shortcut remains registered and its executable could not be found |
| `UNRESOLVED` | The discovery, process state or ownership evidence is incomplete |
| `PROTECTED` | Steam manifest, shared environment or another safety rule protects it |

A mapping only records a compatibility choice. Clearing it in Steam is
unnecessary for cleanup. A mapped entry may be reviewed if no executable,
working directory, override, manifest or process depends on the storage.

## Save backups and restoration

Before deleting a prefix, deckclean proposes a backup of likely save files,
configuration and Wine registry files. It looks across physically present
Windows user profiles and game data folders. Photo collections, downloads
and general documents need separate copies. File type and size limits keep
large unrelated files out of the proposed save backup. Review the candidate
list with `saves` during removal.

When physical user or application data falls outside the proposed backup,
the review shows the affected directories, file counts and estimated size.
Copy anything you want to keep before continuing. The browser includes these
files in the single yes/no decision. The line-oriented CLI asks for
`ACKNOWLEDGE USER DATA PATH` for each affected prefix. Turning off backups
can expose additional files. A nested change to installations or reviewed user data
invalidates a removal plan and requires a fresh review.

The default location is `${XDG_DATA_HOME:-$HOME/.local/share}/deckclean/backups`.
Use `--backup-dir PATH` or `DECKCLEAN_BACKUP_DIR` to choose a private location
outside all Steam libraries. Verification failure, insufficient disk space or
a changed candidate set blocks a requested backup and stops removal. Use
`--no-backup` only when you accept possible save loss. The CLI asks for
`SKIP BACKUP` separately. `--backup-saves` explicitly requests the default.

```sh
deckclean backups
deckclean restore                    # choose a verified backup
deckclean restore BACKUP_ID --dry-run
deckclean restore BACKUP_ID
```

Restoration verifies hashes and shows original paths. It recreates missing
directories under the verified original library and refuses existing files,
symlinked destinations, a recreated prefix or a different shortcut claiming
the AppID. Restore before launching the game again. If Steam or another tool
has already recreated the prefix, use the manifest and files in the backup
to copy only the verified save data manually after closing the game.

## Trash and permanent deletion

Trash is the default. On Linux deckclean uses the freedesktop Trash format,
with a private Trash on the relevant mount where available. Trash retains
disk usage until those items are purged separately. If the mount does not
support safe Trash, the operation reports that failure. To permanently delete,
run a new review with `--permanent` and type the distinct confirmation.

The final output identifies each completed move or deletion, retained backups,
and the observed change in available space. This last number includes activity
from other applications and the space used by backups. A partial failure or
interruption can leave a private `.deckclean-…/item` under the original storage
parent. Find the path and status in the operation journal under
`${XDG_STATE_HOME:-$HOME/.local/state}/deckclean/journal`. Check the journal and
verify the data before moving a staged item back to an unused original path.
An item marked `erasing` may already have lost some contents. Trashed entries
have a recorded Trash path and a matching `.trashinfo` file.

## Diagnostics and options

```sh
deckclean doctor
deckclean doctor --redacted --json
deckclean doctor --steam-root "$HOME/.local/share/Steam"
deckclean scan --deep
deckclean inventory
deckclean inventory clear
```

If discovery is incomplete, reconnect the listed storage and check file
permissions and metadata in Steam, then rerun `doctor`. The app uses all
discovered accounts and libraries for safety checks even when the displayed
games are filtered. `--deep` checks extra locations one level below
recognised removable mounts and uses the local Steam app database for names.
`doctor` distinguishes global discovery failures from individual shortcut
issues. It counts resolved and unresolved shortcuts, native applications,
Flatpaks, AppImages, recognised launchers, emulators and opaque commands.
It identifies unresolved shortcuts by title and AppID and shows their known
storage references. Use `--redacted` when sharing diagnostics.

Unrelated native applications and Flatpaks leave cleanup available. Explicit
paths and prefix overrides protect the storage they name. Shell and Python
scripts can have additional run-time dependencies. A script with no direct
reference leaves independently verified game storage and unrelated shader
caches eligible and adds a review step for unreferenced prefixes.

`list`, `search` and `scan` update private history after successful discovery.
History remembers titles and associations for later orphan reviews and never
authorises deletion. Clearing inventory requires confirmation and leaves
backups and journals available.

Common options can appear before or after a subcommand. Use one of `--trash`
and `--permanent`, and one of `--backup-saves` and `--no-backup`, for cleanup.
`--dry-run` works with removal, orphan tools and restore. It also lets
`list` and `search` run without updating history. `--clean` requires a
terminal and is incompatible with `--json` and `--dry-run`.
With `--json`, removal and restore return plans.
Without a terminal, the default command lists shortcuts. Unattended removal
and restoration are refused. Use `--verbose` for progress or `--debug` for
unexpected error details on stderr. Plain output respects `NO_COLOR`.
`--no-colour` disables colour. `--no-api` disables live Steam shortcut editing.

Exit statuses are **0** for success, **1** for a failed or partial operation
or incomplete discovery, **2** for invalid arguments, **3** for cancellation
or interruption, and **4** for a safety refusal.

## Updating and uninstalling

```sh
git switch main
git pull --ff-only origin main
./install.sh
```

Run `./install.sh --uninstall` to remove the installed command. Use the same
`--prefix` when updating or uninstalling a custom installation.
User data remains available after uninstall. Remove the backup directory,
inventory and journal explicitly if you intend to discard them.

## Legacy interface and limits

The existing [Desktop Mode launcher](steamdeck-nonsteam-cleaner.desktop) and
`./steamdeck-nonsteam-cleaner.sh` still provide GTK/Zenity views, a terminal
navigator and HTML reports. Edit the desktop file's `Exec=` path if you use it.
The legacy scanner reports additional categories such as Workshop remnants
and Steam caches using its historical heuristics. It now runs storage reporting
only. Older bulk deletion flags are refused before scanning. Use `--api` or
`--deep-scan` to opt into the legacy name API or expanded scan.

- Automatic removal supports individual managed Proton prefixes, shader caches
  and account grid files. Shared launcher prefixes, external game directories,
  unreadable layouts, Steam runtime files and general caches are report-only.
- Installation evidence is heuristic and bounded. Profiles with unreadable
  directories, unexpected mounts, unfamiliar alternate drives or exceeded
  scan limits require investigation. Proton and Wine builds can lay out
  runtime files differently. Script contents and dynamic dependencies are
  outside static shortcut inspection.
- Steam can remain in Gaming Mode for inspection and eligible removal. Close
  the selected game or launcher and avoid starting or installing games during
  removal. Unreadable process state can block cleanup.
- Save detection is heuristic and local. Some games use unconventional paths
  or host paths outside Proton. Backups do not rely on Steam Cloud.
- Linux automated tests use synthetic Steam installations. Physical Steam Deck,
  Gaming Mode process visibility and microSD Trash interoperability still
  need device verification.

See [backend and JSON interface](docs/backend.md) for integration details.
This fork retains the upstream history, attribution and [GPL-3.0 licence](LICENSE).
