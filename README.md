# Steamdeck NonSteam Cleaner

A single-file Bash tool for Steam Deck / SteamOS (desktop mode) that finds disk
space wasted by **uninstalled Steam games** and correctly tells them apart from
**non-Steam games and launchers that are still installed** — so a Ubisoft Connect
or Epic Games title you actively play never gets flagged as junk.

**Report-only by default.** It scans and shows you exactly what it found; nothing
is deleted unless you explicitly ask for it.

![Main view: games grouped with their leftover data, filters, and totals](screenshots/main-view.png)

## What it actually does

Steam is bad at cleaning up after itself. Uninstalling a game routinely leaves
behind its Proton prefix (which can hold save data), its shader cache, workshop
content, and sometimes the game files themselves — often multiple gigabytes, and
scattered across every drive you've ever installed to. This tool walks every
Steam library it can find and reports all of it in one place, grouped by game.

### What it finds

| Category | What it is |
|---|---|
| Orphaned Proton prefix | `compatdata/<id>` with no matching installed game |
| Empty Proton prefix | Same, but inspected and confirmed to hold **no save data** — safe to delete outright |
| Orphaned shader cache | `shadercache/<id>` for a game that's gone |
| Orphaned game folder | Leftover `common/<dir>` with no install manifest |
| Orphaned workshop content | Mods/items for a game no longer installed |
| Partial downloads / corrupt chunks | Interrupted or failed downloads |
| Rebuildable Steam/Mesa caches | Browser cache, icon cache, client logs, Mesa shader cache |
| Leftover Proton archives | `proton_dist.tar` left behind after a Proton version was installed |
| **Active non-Steam games** | Reported separately, marked "in use" — never suggested for deletion |

### The non-Steam problem this solves

Non-Steam shortcuts and launchers (Ubisoft Connect, Epic Games Store, Heroic,
Lutris, standalone `.exe`s you've added yourself) don't get an `.acf` manifest, so
a naive scanner treats every one of their Proton prefixes as an orphan the moment
it's found. This tool cross-references `config.vdf`'s `CompatToolMapping` — the
same data Steam itself uses to know which Proton build to launch a title with — to
confirm a prefix is still genuinely in use before ever calling it an orphan.

### Naming things correctly

A leftover folder's AppID or path alone rarely tells you what game it was. Names
are resolved, in order, from whichever source actually has an answer:

1. Local `.acf` manifests and `shortcuts.vdf`
2. Steam's own local app database (`appcache/appinfo.vdf`) — instant, works offline
3. Inspection of a Proton prefix's contents (the installed program, or
   game/publisher folders under Documents / Saved Games / AppData) when nothing
   else names it
4. The Steam Store API, as a last resort, with a persistent on-disk cache so
   repeat scans don't re-fetch the same names

Every result is also **grouped by game** — a title's Proton prefix, shader cache,
and leftover game folder are shown together with one combined size, sorted
biggest first, so the entries actually worth acting on are at the top.

## The interface

While scanning, a live progress dialog shows what's being checked — nothing sits
there looking frozen:

![Live scan progress dialog](screenshots/progress-dialog.png)

When [PyGObject/GTK3](https://pygobject.readthedocs.io/) is available (standard
on SteamOS), the scan then opens a native, resizable window with:

- A real tree view — each game is a checkable group; its individual items nest
  underneath. Sorting by any column only reorders within its own level, so a
  game's items never scatter across the list the way a flat list would.
- Tick a whole game or individual items, then **Open Folder(s)** or
  **Delete Selected**.
- An always-visible filter toolbar (Safety / Type / Drive dropdowns + a search
  box) — no popups.
- **Analysis** — a breakdown of the wasted space by type, by drive/location, by
  safety category, and the biggest consumers:

  ![Space analysis dialog: totals by type and by drive](screenshots/analysis-dialog.png)

- **Open HTML Report** — a self-contained, shareable analysis page with summary
  cards, a per-game "not installed" table, and charts (see below).

If GTK3 isn't available, it falls back to a `zenity`-based list with the same
actions. Without a GUI at all, it prints a colored terminal report and offers
`--terminal-nav`, an interactive prompt for opening or deleting entries by index.

### HTML report

`--no-api` or not, every scan also writes a self-contained HTML report next to
the script — open it in any browser, or share it, no server needed:

![HTML report: summary cards and games-not-installed table](screenshots/html-report-summary.png)
![HTML report: space distribution charts by type and by drive](screenshots/html-report-charts.png)

## Usage

```bash
./steamdeck-nonsteam-cleaner.sh                      # scan + interactive UI
./steamdeck-nonsteam-cleaner.sh --no-api              # skip Steam Store API lookups (offline-safe)
./steamdeck-nonsteam-cleaner.sh --no-deep-scan        # skip the full-drive scan for non-Steam remnants
./steamdeck-nonsteam-cleaner.sh --safety=safe         # only report items marked "safe"
./steamdeck-nonsteam-cleaner.sh --terminal-nav        # interactive terminal navigator, no GUI
./steamdeck-nonsteam-cleaner.sh --delete-safe         # delete everything marked "safe" (asks to confirm)
./steamdeck-nonsteam-cleaner.sh --delete-safe --yes   # same, no confirmation prompt (for scripting)
./steamdeck-nonsteam-cleaner.sh --debug               # verbose logging
```

Full flag list: `./steamdeck-nonsteam-cleaner.sh --help`

### Desktop launcher (optional)

`steamdeck-nonsteam-cleaner.desktop` is included for Steam Deck Desktop Mode. Edit
its `Exec=` line to the actual path of `steamdeck-nonsteam-cleaner.sh` on your
system, then make it executable:

```bash
chmod +x steamdeck-nonsteam-cleaner.desktop
```

Double-clicking it in Dolphin then runs the tool without a terminal window.

## Safety model

- **Nothing is ever deleted by default** — a run with no flags only scans and
  reports.
- Every result carries a category:
  - ✅ **Safe** — purely rebuildable data (caches, shader files); zero risk.
  - ⚠️ **Caution** — may hold save data; check first.
  - 🔍 **Verify** — leftover game files; confirm before removing.
  - ℹ️ **Info** — an active non-Steam game; not orphaned, shown for visibility only.
- Deletion, however it's triggered, is restricted to paths inside a recognized
  Steam library, the Steam install itself, or its cache directories — never
  anywhere else on disk.
- Deletions go through `gio trash` when available, so they land in the desktop
  Trash and can be recovered; it only falls back to permanent removal if `gio`
  isn't installed.
- `--delete-safe` only ever touches items marked **Safe**, and still asks for a
  typed confirmation unless `--yes` is also passed.

## Requirements

- `bash`, `python3` (for `shortcuts.vdf` / `appinfo.vdf` parsing and the GTK UI)
- `PyGObject` (GTK3 bindings) — optional, gives the native grouped tree view;
  pre-installed on SteamOS
- `zenity` — optional, used for dialogs and as the UI fallback without GTK3
- `curl` — optional, only needed for Steam Store API name lookups

Reports are saved next to the script as `reports/nonsteam_cleaner_<timestamp>.txt`
(plain text) and a matching `.html` analysis page.

## License

GNU General Public License v3.0
