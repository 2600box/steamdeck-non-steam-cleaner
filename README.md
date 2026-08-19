# SteamDeck-Non-Steam-Cleaner

A single-file Bash tool for Steam Deck / SteamOS (desktop mode) that finds orphaned
Steam data left behind by uninstalled games, and identifies non-Steam games and
launcher shortcuts so their Proton prefixes are never mistaken for orphans.

Report-only by default — nothing is deleted unless you explicitly ask for it.

## What it finds

- Orphaned `compatdata` (Proton prefixes) with no matching installed game
- Orphaned `shadercache`, workshop content, and leftover `common/` game folders
- Partial downloads and corrupt download chunks
- Rebuildable Steam/Mesa caches (browser cache, icon cache, logs, Mesa shader cache)
- Leftover Proton install archives (`proton_dist.tar`)
- Empty Proton prefixes (stock skeleton, no game, no save data) vs. ones that still
  hold real save data
- Non-Steam games and launcher shortcuts that are still active, cross-referenced
  against `config.vdf`'s `CompatToolMapping` so they are never flagged as deletable

Results are grouped per game (a title's prefix, shader cache, and leftover game
folder are shown together with a combined size) and sorted biggest first.

## Name resolution

Names are resolved, in order, from:

1. Local `.acf` manifests and `shortcuts.vdf`
2. Steam's own local app database (`appcache/appinfo.vdf`) — works offline
3. Inspection of a Proton prefix's contents (installed program, or game/publisher
   folders under Documents / Saved Games / AppData) when nothing else names it
4. The Steam Store API, as a last resort, with a persistent on-disk cache

## Usage

```bash
./steamdeck-nonsteam-cleaner.sh                      # interactive scan + GUI (needs zenity)
./steamdeck-nonsteam-cleaner.sh --no-api              # skip Steam Store API lookups
./steamdeck-nonsteam-cleaner.sh --no-deep-scan        # skip full-drive scan for non-Steam remnants
./steamdeck-nonsteam-cleaner.sh --safety=safe         # only report items marked "safe"
./steamdeck-nonsteam-cleaner.sh --terminal-nav        # interactive terminal navigator
./steamdeck-nonsteam-cleaner.sh --delete-safe         # delete everything marked "safe" (asks to confirm)
./steamdeck-nonsteam-cleaner.sh --delete-safe --yes   # same, no confirmation prompt
./steamdeck-nonsteam-cleaner.sh --debug               # verbose logging
```

Full flag list: `./steamdeck-nonsteam-cleaner.sh --help`

## GUI

When `zenity` is available, the scan opens an interactive list with checkboxes,
inline filter buttons (safety / type / drive, tap to cycle), a space-usage
analysis view (by type, by location, by safety, biggest games), and buttons to
open a result's folder or delete the checked items. Deletions go to the desktop
Trash when possible, so they're recoverable.

Without a GUI it falls back to a colored terminal report plus an optional
interactive navigator (`--terminal-nav`) for opening or deleting entries by index.

## Safety

- Nothing is ever deleted by default — only scanned and reported.
- Every result is labeled Safe / Caution / Verify / Info, based on whether it can
  hold save data or is still in active use.
- Deletion (however triggered) is restricted to paths inside a recognized Steam
  library, the Steam install itself, or its cache directories — never anywhere else.
- Deletions use `gio trash` when available, falling back to permanent removal only
  if it isn't installed.

## Requirements

- `bash`, `python3` (for `shortcuts.vdf` and `appinfo.vdf` parsing)
- `zenity` (optional, for the GUI — falls back to terminal-only otherwise)
- `curl` (optional, only needed for Steam Store API name lookups)

## License

GNU General Public License v3.0
