# deckcleanlib/tui.py
"""Full-screen terminal frontend for the existing Steam inventory and plans."""
from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from threading import Thread
import unicodedata

try:
    import curses
except ImportError:
    curses = None

from . import cli, saves
from .catalog import (COLUMNS, FILTERS, KINDS, SORTS, Catalogue, Volumes, duplicate_groups,
                      file_key, filtered, matches, title_key)
from .fs import Refusal, directory, mounts
from .inventory import Inventory, Meter, inside
from .launch import option_labels
from .processes import process_label
from .removal import GAMING_MODE, Plan, execute, game_plan, storage_assessments
from .state import State, atomic_json, read_json
from .steam import canonical, discover

VIEWS = ("Games", "Duplicate titles", "Proton prefixes", "Shader caches",
         "Orphaned storage", "Save backups", "Diagnostics", "Settings")
DEFAULTS = {"kind": "non-steam", "sort": "size", "descending": True, "fuzzy": False,
            "columns": list(COLUMNS), "rom_roots": []}
FOOT = "↑↓ j/k move  ←→ views  / find  Enter details  ? help  Q quit"
HELP = """Down or j / Up or k    Move or scroll
Left/Right or h/l    Switch views
PageUp/PageDown    Move by page
Home/End or g/G    First or last row or page
Enter    Inspect or expand a group
Space    Mark an exact row
/    Search as you type
U    Search across game filters
~    Toggle fuzzy search
S    Sort field and direction
B / N    Largest / most recently added
F    Filters and reset
A    Cycle non-Steam, all, Steam
R    Toggle microSD ROM exclusion
D    Duplicate titles
V    Toggle variant groups in Duplicate titles
X    Review a game or the selected storage
S    In component review, include the shortcut (live or offline)
yes + Enter    Approve the whole preview once
no + Enter or Esc    Cancel the preview
F5    Refresh inventory and clear marks
Esc    Return or cancel
Q    Quit

Games are reviewed individually. Storage views support batch selection.
Marks on rows hidden by a filter are outside the current selection.
Save backups can be restored with X after review.
"""


def cell_width(char):
    if unicodedata.combining(char) or unicodedata.category(char) in {"Cf", "Mn", "Me"}:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def fit(value, width, pad=False):
    if width <= 0:
        return ""
    text = cli.safe(value)
    used = 0
    out = []
    for char in text:
        size = cell_width(char)
        if used + size > width:
            break
        out.append(char)
        used += size
    return "".join(out) + (" " * (width - used) if pad else "")


def wrapped(lines, width):
    result = []
    for line in lines:
        current = ""
        used = 0
        for char in cli.safe(line):
            size = cell_width(char)
            if current and used + size > width:
                result.append(current)
                current, used = "", 0
            current += char
            used += size
        result.append(current)
    return result


def date_label(value):
    if value is not None:
        try:
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            pass
    return "Unknown"


@dataclass
class Row:
    key: object
    label: str
    item: object = None
    columns: dict = field(default_factory=dict)
    size: int = 0
    recovery: int = 0


def movement(key, length, page):
    return {curses.KEY_UP: -1, "k": -1, curses.KEY_DOWN: 1, "j": 1,
            curses.KEY_PPAGE: -page, curses.KEY_NPAGE: page,
            curses.KEY_HOME: -length, "g": -length, curses.KEY_END: length, "G": length}.get(key)


@dataclass
class Cursor:
    key: object = None
    index: int = 0
    top: int = 0
    marks: set = field(default_factory=set)
    query: str = ""
    bypass_filters: bool = False

    def sync(self, rows, page, *, find_key=True):
        if not rows:
            self.index = self.top = 0
            return
        if find_key and self.key is not None:
            self.index = next((i for i, row in enumerate(rows) if row.key == self.key), self.index)
        self.index = max(0, min(self.index, len(rows) - 1))
        self.top = max(0, min(self.top, self.index, max(0, len(rows) - page)))
        if self.index >= self.top + page:
            self.top = self.index - page + 1
        self.key = rows[self.index].key

    def move(self, key, rows, page):
        delta = movement(key, len(rows), page)
        if delta is None:
            return False
        self.index += delta
        self.sync(rows, page, find_key=False)
        return True

    def selected(self, rows):
        return [row for row in rows if row.key in self.marks] or (
            [rows[self.index]] if rows else [])


class Screen:
    def __init__(self, window, monochrome=False):
        self.window = window
        self.header_style = curses.A_BOLD
        self.heading = None
        self.window.timeout(200)
        try:
            curses.curs_set(0)
            curses.set_escdelay(35)
            if not monochrome and curses.has_colors():
                curses.start_color()
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_CYAN, -1)
                self.header_style |= curses.color_pair(1)
        except curses.error:
            pass

    @property
    def shape(self):
        return self.window.getmaxyx()

    @property
    def page(self):
        return max(1, self.shape[0] - 5)

    def put(self, y, x, text, attr=0):
        h, w = self.shape
        if 0 <= y < h and 0 <= x < w - 1:
            try:
                self.window.addstr(y, x, fit(text, w - x - 1), attr)
            except curses.error:
                pass  # A resize can occur between getmaxyx and addstr.

    def resize(self):
        try:
            width, height = os.get_terminal_size(sys.stdout.fileno())
            if width > 0 and height > 0 and (height, width) != self.shape:
                curses.resizeterm(height, width)
                self.heading = None
                return True
        except (OSError, ValueError, curses.error):
            pass
        return False

    def frame(self, heading, context, footer):
        self.resize()
        h, width = self.shape
        if width < 50 and footer == FOOT:
            footer = "j/k move  ←→ views  / find  X review  Q quit"
        if heading != self.heading:
            self.window.clear()
            self.heading = heading
        else:
            self.window.erase()
        self.put(0, 0, f"deckclean | {heading}", self.header_style)
        self.put(1, 0, context)
        if h >= 4:
            self.put(h - 1, 0, footer)

    def table(self, heading, rows, cursor, context, footer=FOOT, columns=()):
        h, w = self.shape
        context, _, summary = context.partition("\n")
        self.frame(heading, context, footer)
        cursor.sync(rows, self.page)
        shown = []
        available = max(0, w - 1)
        for key, label, width, minimum in columns:
            if available >= minimum:
                shown.append((key, label, width))
                available -= width + 1
        self.put(2, 0, fit("  Title", available, True) + "".join(
            " " + fit(label, width, True) for _, label, width in shown), curses.A_UNDERLINE)
        for y, row in enumerate(rows[cursor.top:cursor.top + self.page], 3):
            prefix = "* " if row.key in cursor.marks else "  "
            text = fit(prefix + row.label, available, True) + "".join(
                " " + fit(row.columns.get(key, ""), width, True) for key, _, width in shown)
            if y < h - 2:
                self.put(y, 0, text, curses.A_REVERSE if y - 3 + cursor.top == cursor.index else 0)
        if not rows:
            self.put(3, 0, "No results.")
        if h >= 5:
            position = f"{cursor.index + 1 if rows else 0}/{len(rows)}"
            marked = sum(row.key in cursor.marks for row in rows)
            if summary and w < 60:
                self.put(h - 2, 0, summary.split("|", 1)[-1])
            else:
                self.put(h - 2, 0, f"{position} {marked} marked · {summary.split('|', 1)[0]}" if summary else
                         f"{position} · {marked} marked")
        self.window.refresh()

    def key(self):
        while True:
            try:
                return self.window.get_wch()
            except curses.error:
                if self.resize():
                    return curses.KEY_RESIZE

    def message(self, heading, text):
        return self.document(heading, text.splitlines(), "Enter or Esc to return")

    def document(self, heading, lines, footer, actions=(), *, question=None):
        offset = 0
        answer = ""
        while True:
            h, w = self.shape
            page = max(1, h - 4)
            shown = wrapped(lines, max(1, w - 1))
            offset = max(0, min(offset, max(0, len(shown) - page)))
            if question:
                prompt = f"{question} yes/no + Enter > "
                if len(prompt) + 4 >= w:
                    prompt = "Confirm? yes/no [no] > "
                footer = prompt + answer
            self.frame(heading, f"Lines {offset + 1}–{min(offset + page, len(shown))} of {len(shown)}", footer)
            for y, line in enumerate(shown[offset:offset + page], 2):
                self.put(y, 0, line)
            if len(shown) > page and h >= 5:
                hint = "j down  k up  g top  G end  ↑↓ scroll  PgUp/PgDn"
                if w < 27:
                    hint = "j↓ k↑  g top G end"
                self.put(h - 2, 0, hint, curses.A_BOLD)
            self.window.refresh()
            key = self.key()
            if key in actions:
                return key
            if key in ("\x1b", "q", "Q"):
                return None
            if key in ("\n", "\r", curses.KEY_ENTER):
                return answer.lower() == "yes" if question else None
            if key == curses.KEY_RESIZE:
                self.heading = None
            delta = movement(key, len(shown), page)
            if delta is not None and not (answer and isinstance(key, str)):
                offset += delta
            elif question and key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                answer = answer[:-1]
            elif question and key == "\x15":
                answer = ""
            elif question and isinstance(key, str) and key.isprintable():
                # Retain a fourth character so a longer reply cannot become "yes".
                answer = (answer + key)[:4]

    def operation_preview(self, heading, lines, summary, question):
        """A blocked X can only explain the check, never advance to confirmation."""
        hits, unknown = summary["running_pids"], summary["unreadable_pids"]
        if not hits and not unknown:
            return self.document(heading, lines, "", question=question)
        reasons = []
        if hits:
            reasons.append(f"Associated processes running ({len(hits)}). Close the game or launcher.")
        if unknown:
            reasons.append(f"Unverified processes ({len(unknown)}). The game may already be closed.")
        details = [*reasons, "Esc twice to return to components, then X to recheck." if heading == "Removal preview"
                   else "Return to Save backups to check again."]
        for label, pids in (("Associated", hits), ("Unverified", unknown)):
            if pids:
                details.extend(["", label, *(process_label(pid) for pid in pids)])
        while self.document(heading, ["BLOCKED", *reasons, "", *lines],
                            "Blocked  X details  Esc back", actions=("x", "X")):
            self.document("Process check", details, "Esc back to preview")
        return False

    def edit(self, heading, prompt, value="", *, preview=None):
        original = value
        offset = 0
        while True:
            if preview:
                preview(value)
            else:
                h, w = self.shape
                self.frame(heading, "Enter accepts · Esc cancels", "Backspace edits · Ctrl+U clears")
                page = max(1, h - 4)
                lines = wrapped([prompt], max(1, w - 1))
                offset = max(0, min(offset, max(0, len(lines) - page)))
                for y, line in enumerate(lines[offset:offset + page], 2):
                    self.put(y, 0, line)
                tail = wrapped(["> " + value], max(1, w - 1))[-1]
                self.put(h - 2, 0, tail)
                self.window.refresh()
            key = self.key()
            if key == curses.KEY_RESIZE:
                self.heading = None
            if key == "\x1b":
                if preview:
                    preview(original)
                return None
            if key in ("\n", "\n", curses.KEY_ENTER):
                return value
            if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                value = value[:-1]
            elif key == "\x15":
                value = ""
            elif isinstance(key, str) and key.isprintable():
                value += key

    def choose(self, heading, options):
        rows = [Row(value, label) for value, label in options]
        cursor = Cursor()
        while True:
            self.table(heading, rows, cursor, "Choose an option", "↑↓ move  Enter select  Esc cancel")
            key = self.key()
            if key in ("\x1b", "q", "Q"):
                return None
            if key in ("\n", "\n", curses.KEY_ENTER):
                return rows[cursor.index].key if rows else None
            cursor.move(key, rows, self.page)

    def work(self, title, function, *, cancellable=False):
        events = SimpleQueue()

        def run():
            try:
                result = function(lambda status: events.put(("progress", status)))
            except BaseException as exc:
                events.put(("error", exc))
            else:
                events.put(("done", result))

        Thread(target=run, daemon=True).start()
        context = title
        self.window.timeout(100)
        try:
            while True:
                while True:
                    try:
                        event, result = events.get_nowait()
                    except Empty:
                        break
                    if event == "done":
                        return result
                    if event == "error":
                        raise result
                    context = result
                self.frame(title, context, "Q quit" if cancellable else "Working…")
                self.window.refresh()
                try:
                    key = self.window.get_wch()
                except curses.error:
                    continue
                if cancellable and key in ("q", "Q", "\x1b"):
                    raise cli.Cancelled("Scan cancelled.")
        finally:
            self.window.timeout(200)


COLUMN_SPECS = {"total": ("total", "Allocated", 11, 25), "recoverable": ("recoverable", "Eligible", 10, 25),
                "added": ("added", "Added", 11, 31), "type": ("type", "Type", 9, 28),
                "location": ("location", "Storage", 9, 28), "status": ("status", "Status", 13, 30)}


def game_row(entry):
    size = ("~" if entry.partial else "") + cli.human(entry.size) if entry.paths else "?"
    date = date_label(entry.added) if entry.added else "?"
    if entry.added:
        date = ("~" if entry.date_source.startswith("estimated") else "+") + date
    return Row(entry.key, entry.title, entry, {
        "total": size, "recoverable": cli.human(entry.recoverable), "added": date,
        "type": entry.kind, "location": entry.location, "status": entry.status})


def removal_preview(plan, title, selected, summary, mode, backup):
    """Keep the consequences of one answer above the scrollable path details."""
    shortcut = plan.game.shortcut if plan.game else None
    lines = [title]
    question = "Remove shortcut?"
    if selected:
        paths = "1 path" if len(selected) == 1 else f"{len(selected)} paths"
        size = cli.human(summary["size"]["estimated_reclaimable_bytes"])
        if mode == "trash":
            question = "Trash files and remove shortcut?" if plan.edit else "Move files to Trash?"
            lines.append(f"Trash · {paths} · {size} after emptying Trash")
        else:
            question = "Delete permanently and remove shortcut?" if plan.edit else "Delete permanently?"
            lines.append(f"Permanent deletion · {paths} · {size}")
    if summary["save_candidates"]:
        count = sum(len(data["files"]) for data in summary["save_candidates"].values())
        lines.append(f"Save backup on · candidates found {count}" if backup else
                     "Save backup OFF · saves may be lost.")
    if summary["unbacked_user_data"]:
        count = sum(group["files"] for groups in summary["unbacked_user_data"].values()
                    for group in groups)
        lines.append(f"Outside the save backup · files to remove {count}")
    if summary["prefix_confirmations"]:
        lines.append("Whole prefixes included · may contain other games.")
        lines.extend(summary["prefix_confirmations"])
    if plan.edit:
        lines.extend([f"Remove shortcut · account {shortcut.account} · AppID {shortcut.appid}",
                      shortcut.exe, str(plan.edit.path), "A private database backup is mandatory."])
        if plan.edit.live:
            lines.insert(1, "Live Steam · account and shortcut verified")
            lines.append("Steam may clear matching Proton and shader data. "
                         "Keep Steam open and leave the library unchanged.")
        else:
            lines.insert(1, "Offline Steam · edit backed-up shortcuts.vdf")
        if not selected:
            lines.append("Shortcut only. No storage selected.")
        for item in plan.game.links:
            if item not in selected:
                lines.append(f"Kept · {item.path}")
        if not any(item.kind == "prefix" and any(link["role"] == "installation"
                   for link in plan.game.links[item]) for item in selected):
            lines.append("No installation prefix selected. External files are kept.")
    elif shortcut:
        lines.append("Keep the Steam shortcut. S toggles it in component review.")
    cli.print_review(summary, backup, emit=lines.append)
    for prefix, data in summary["save_candidates"].items():
        lines.extend((f"Save candidates for {prefix}", *data["files"]))
    for path in summary["prefix_confirmations"]:
        cli.print_installation_profile(plan.prefix_profiles[plan.inventory.by_path[Path(path)]].details(),
                                       emit=lines.append)
    return lines, question


class App:
    def __init__(self, screen, args):
        self.screen, self.args = screen, args
        self.state = State()
        self.backup_folder = saves.backup_root(args.flag("backup_dir"))
        self.library = canonical(args.library) if args.flag("library") else None
        self.prefs = {**DEFAULTS}
        self.cursors = {name: Cursor() for name in VIEWS}
        self.view = 0
        self.broad = False
        self.status = ""
        self.aggregate_cache = {}
        self.storage = None
        self.backups = None
        self.storage_rows = {}
        self.groups = None
        # Steam may defer persisting a confirmed removal. Hide the exact stale
        # row during this session without excluding it from ownership checks.
        self.removed_live = set()
        self.prefs_path = self.state.path / "browser.json"
        try:
            with directory(self.state.path):
                saved = read_json(self.prefs_path)
            if not isinstance(saved, dict):
                raise ValueError("Invalid browser preferences.")
            for key, value in saved.items():
                if key in FILTERS | {"fuzzy": "", "descending": ""} and isinstance(value, bool):
                    self.prefs[key] = value
                elif key == "kind" and value in KINDS:
                    self.prefs[key] = value
                elif key == "sort" and isinstance(value, str) and value in SORTS:
                    self.prefs[key] = value
                elif key in ("rom_roots", "columns") and isinstance(value, list) and all(
                        isinstance(item, str) for item in value):
                    self.prefs[key] = value
        except FileNotFoundError:
            pass
        except (OSError, ValueError, Refusal) as exc:
            self.status = str(exc)

    def discover(self):
        return discover([self.args.steam_root] if self.args.flag("steam_root") else [],
                        [self.library] if self.library else [])

    def save_prefs(self):
        if any(inside(self.state.path.resolve(), lib) for lib in self.inventory.steam.libraries):
            raise Refusal("Browser preferences must be stored outside Steam libraries.")
        with self.state.lock("browser"):
            atomic_json(self.prefs_path, self.prefs)

    def load(self):
        def scan(progress):
            progress("Reading Steam metadata and linking storage…")
            history = {}
            try:
                history = self.state.history()
            except (OSError, ValueError, Refusal) as exc:
                progress(f"History unavailable · {exc}")
            inventory = Inventory(self.discover(), history)
            if not any(inside(self.state.path.resolve(), lib) for lib in inventory.steam.libraries):
                try:
                    self.state.update(inventory)
                except (OSError, ValueError, Refusal) as exc:
                    progress(f"History unavailable · {exc}")
            meter = Meter(mounts())
            volumes = Volumes([*self.prefs["rom_roots"], *(self.args.flag("rom_root") or [])])
            visible = [game for game in cli.game_matches(inventory, self.args)
                       if game.shortcut not in self.removed_live]
            catalogue = Catalogue(inventory, meter, volumes, games=visible,
                                  manifests=[m for m in inventory.steam.manifests
                                             if self.library is None or m.library == self.library], progress=progress)
            return inventory, meter, catalogue

        self.inventory, self.meter, self.catalogue = self.screen.work("Scanning Steam libraries", scan, cancellable=True)
        for cursor in self.cursors.values():
            cursor.marks.clear()
        self.aggregate_cache.clear()
        self.storage = self.backups = self.groups = None
        self.storage_rows.clear()

    def game_rows(self, cursor, entries=None, *, typing=False):
        rows, excluded = filtered(self.catalogue.rows if entries is None else entries, self.prefs,
                                  cursor.query, all_filters=cursor.bypass_filters or entries is not None)
        flags = [self.prefs["kind"]] + [FILTERS[key] for key in FILTERS if self.prefs.get(key)]
        if cursor.bypass_filters:
            flags = ["entire library"]
        context = f"{len(rows)} games · {excluded} ROMs excluded · " + " / ".join(flags)
        if self.prefs.get("fuzzy"):
            context += " · fuzzy"
        if typing:
            context = f"Find /{cursor.query} · {len(rows)} matches · {excluded} ROMs excluded"
        else:
            group = frozenset(row.key for row in rows)
            sizes = self.aggregate_cache.get(group)
            if sizes is None:
                sizes = self.screen.work("Aggregating visible storage", lambda _: self.catalogue.aggregate(rows))
                if len(self.aggregate_cache) >= 24:
                    self.aggregate_cache.clear()
                self.aggregate_cache[group] = sizes
            size, protected, recoverable = map(cli.human, sizes)
            compact = " ".join(f"{key}{value.replace(' ', '')}" for key, value in
                               (("U", size), ("P", protected), ("R", recoverable)))
            context += f"\n{size} unique · {protected} protected · {recoverable} eligible|{compact}"
        if not rows and cursor.query and not cursor.bypass_filters:
            hidden, _ = filtered(self.catalogue.rows, self.prefs, cursor.query, all_filters=True)
            if hidden:
                context = f"{len(hidden)} matches hidden · U searches all"
        return list(map(game_row, rows)), context

    def duplicate_rows(self, cursor):
        rows = []
        if self.groups is None:
            def grouping(_):
                groups = duplicate_groups(self.catalogue.rows, self.broad)
                if self.broad:
                    groups = {key: items for key, items in groups.items()
                              if len({title_key(item.title) for item in items}) > 1}
                return [(key, items, self.catalogue.aggregate(items)[0]) for key, items in groups.items()]
            self.groups = self.screen.work("Grouping titles", grouping)
        for key, entries, size in self.groups:
            if any(matches(item.index, cursor.query, self.prefs.get("fuzzy"), title_key(item.title))
                   for item in entries):
                rows.append(Row(key, f"{entries[0].title} · {len(entries)} copies", entries,
                                {"total": cli.human(size)}))
        rows.sort(key=lambda row: row.key)
        return rows, ("Variant groups" if self.broad else "Normalised exact groups") + " · V switches mode"

    def other_rows(self, view, cursor):
        if view == "Save backups":
            if self.backups is None:
                self.backups = self.screen.work("Loading save backups", lambda _: saves.backups(self.backup_folder))
            rows = [Row(row["id"], (row.get("owner") or {}).get("title", row["id"]), row,
                        {"total": cli.human(row.get("bytes", 0)), "status": row["status"]})
                    for row in self.backups]
        else:
            if self.storage is None:
                owners = {item: owner.source for item in self.inventory.steam.storage
                          if (owner := self.prefix_owner(item))}
                self.storage = self.screen.work("Assessing Proton storage", lambda _: storage_assessments(
                    self.inventory, library=self.library, owners=owners))
            if view not in self.storage_rows:
                def storage_rows(_):
                    rows = []
                    for assessment in self.storage:
                        item = assessment.storage
                        if view == "Orphaned storage":
                            if self.inventory.dependencies[item] or assessment.classification in ("ACTIVE", "SHARED"):
                                continue
                        elif item.kind != ("prefix" if view == "Proton prefixes" else "shader"):
                            continue
                        size = self.meter([item.path])
                        rows.append(Row(item.path, f"{self.inventory.title(item)} · {item.appid}", assessment,
                                        {"total": cli.human(size["allocated_bytes"]),
                                         "recoverable": cli.human(size["estimated_reclaimable_bytes"]
                                                                  if assessment.reviewable else 0),
                                         "status": assessment.classification},
                                        size["allocated_bytes"],
                                        size["estimated_reclaimable_bytes"] if assessment.reviewable else 0))
                    return rows
                self.storage_rows[view] = self.screen.work("Measuring storage", storage_rows)
            rows = self.storage_rows[view]
        order = self.prefs["sort"]
        def sort_value(row):
            if order in ("size", "recoverable"):
                if view == "Save backups":
                    return row.item.get("bytes", 0)
                return row.size if order == "size" else row.recovery
            if order == "status":
                return row.columns.get("status", "")
            if order == "appid" and view != "Save backups":
                return row.item.storage.appid
            return title_key(row.label)
        shown = [row for row in rows if matches(title_key(row.label + " " + str(row.key)), cursor.query)]
        shown.sort(key=sort_value, reverse=self.prefs["descending"])
        return shown, f"{len(shown)} entries"

    def rows(self, view, cursor, *, typing=False):
        if view == "Games":
            return self.game_rows(cursor, typing=typing)
        if view == "Duplicate titles":
            return self.duplicate_rows(cursor)
        if view == "Diagnostics":
            return [Row("doctor", "Full diagnostics and shortcut warnings")], (
                "Discovery complete" if self.inventory.steam.complete else "Discovery incomplete")
        if view == "Settings":
            return [Row("columns", "Preferred columns"), Row("roots", "Custom microSD ROM roots"),
                    Row("filters", "Game filters"), Row("sort", "Sort order"),
                    Row("fuzzy", "Fuzzy search")], "Preferences are stored locally"
        return self.other_rows(view, cursor)

    def columns(self, view):
        names = self.prefs["columns"] if view == "Games" else ("total", "recoverable", "status")
        return tuple(COLUMN_SPECS[name] for name in names if name in COLUMN_SPECS)

    def search(self, view, cursor, entries=None):
        old = cursor.key, cursor.index, cursor.top
        def preview(value):
            cursor.query = value
            rows, label = (self.game_rows(cursor, entries, typing=True) if entries is not None else
                           self.rows(view, cursor, typing=True))
            self.screen.table(view, rows, cursor, label if view == "Games" else f"Find /{value}",
                              "Enter accepts  Esc cancels  Backspace edits", self.columns(view))
        if self.screen.edit("Search", "", cursor.query, preview=preview) is None:
            cursor.key, cursor.index, cursor.top = old

    def sort(self):
        choice = self.screen.choose("Sort", [(key, label) for key, label in SORTS.items()])
        if choice:
            direction = self.screen.choose("Direction", [(False, "Ascending"), (True, "Descending")])
            if direction is not None:
                self.prefs.update(sort=choice, descending=direction)
                self.save_prefs()

    def filters(self):
        while True:
            flags = [(key, f"[{'x' if self.prefs.get(key) else ' '}] {label}") for key, label in FILTERS.items()]
            choice = self.screen.choose("Game filters", [("kind", f"Source · {self.prefs['kind']}"), *flags,
                                                          ("reset", "Reset filters")])
            if choice is None:
                return
            if choice == "kind":
                self.cycle_kind()
            elif choice == "reset":
                self.prefs["kind"] = DEFAULTS["kind"]
                self.prefs.update({key: False for key in FILTERS})
                self.cursors["Games"].bypass_filters = False
            else:
                self.prefs[choice] = not self.prefs.get(choice)
                if choice in ("internal", "microsd") and self.prefs[choice]:
                    self.prefs["internal" if choice == "microsd" else "microsd"] = False
            self.save_prefs()

    def cycle_kind(self):
        current = self.prefs["kind"]
        self.prefs["kind"] = KINDS[(KINDS.index(current) + 1) % len(KINDS)]
        self.cursors["Games"].bypass_filters = False

    def settings(self, item):
        if item == "sort":
            self.sort()
        elif item == "filters":
            self.filters()
        elif item == "fuzzy":
            self.prefs["fuzzy"] = not self.prefs.get("fuzzy")
            self.save_prefs()
        elif item == "columns":
            while True:
                choice = self.screen.choose("Columns", [(key, f"[{'x' if key in self.prefs['columns'] else ' '}] "
                                                          f"{COLUMN_SPECS[key][1]}") for key in COLUMNS])
                if choice is None:
                    return
                enabled = set(self.prefs["columns"])
                enabled.symmetric_difference_update([choice])
                self.prefs["columns"] = [column for column in COLUMNS if column in enabled]
                self.save_prefs()
        elif item == "roots":
            value = self.screen.edit("ROM roots", "Enter absolute paths separated by |",
                                     " | ".join(self.prefs["rom_roots"]))
            if value is not None:
                roots = [part.strip() for part in value.split("|") if part.strip()]
                if any(not Path(path).expanduser().is_absolute() for path in roots):
                    raise Refusal("ROM roots must be absolute paths.")
                self.prefs["rom_roots"] = roots
                self.save_prefs()
                self.load()

    def details(self, entry):
        def describe(_):
            lines = [entry.title, f"{entry.kind} · AppID {entry.appid} · {entry.location}",
                     f"Added: {date_label(entry.added)} · {entry.date_source}",
                     f"Last played: {date_label(entry.played)}",
                     f"First observed: {entry.first_seen or 'Unknown'}",
                     f"Installation: {cli.human(entry.install) if entry.install is not None else 'Unknown'}",
                     f"Associated allocated: {cli.human(entry.size)}{' (partial)' if entry.partial else ''}",
                     f"Estimated eligible recovery: {cli.human(entry.recoverable)}", ""]
            for path in sorted(entry.installations):
                lines.append(f"Installation directory  {path}")
            for path in entry.roms:
                lines.append(f"ROM argument  {path}")
            if entry.rom_uncertain:
                lines.append("ROM location is uncertain. This entry remains visible.")
            if entry.kind == "steam":
                lines.extend((f"Steam library  {entry.source.library}", "Steam-managed installation · inspection only"))
                for item in sorted(entry.paths):
                    lines.append(str(item))
            else:
                game = entry.source
                data = cli.game_data(self.inventory, game, self.meter, True)
                breakdown = data["breakdown"]
                lines.append(f"Proton overhead {cli.human(breakdown['proton_other_bytes'])} · "
                             f"Shaders {cli.human(breakdown['shader_bytes'])} · Artwork {cli.human(breakdown['artwork_bytes'])}")
                options = option_labels(game.shortcut.options)
                if options:
                    lines.append("Launch option names  " + " ".join(options))
                for item in game.launch_paths:
                    lines.append(f"Static launch reference  {item}")
                cli.print_game(data, emit=lines.append, save_limit=None)
            related = self.catalogue.exact.get(title_key(entry.title), ())
            for other in related:
                if other.key == entry.key:
                    continue
                relation = self.relation(entry, other)
                lines.append(f"Related title  {other.title} · AppID {other.appid} · {relation}")
            return lines

        lines = self.screen.work("Inspecting game", describe)
        if entry.kind == "non-steam":
            return self.screen.document(entry.title, lines, "X review removal  Esc back", actions=("x", "X"))
        return self.screen.document(entry.title, lines, "Esc back")

    @staticmethod
    def relation(first, other):
        if set(map(file_key, first.roms)) & set(map(file_key, other.roms)):
            return "same ROM"
        a = file_key(first.source.exe) if first.kind == "non-steam" else None
        b = file_key(other.source.exe) if other.kind == "non-steam" else None
        if a is not None and a == b and not (first.roms or other.roms) and first.source.kind == "windows":
            return "same executable"
        if first.installations & other.installations:
            return "shared installation directory"
        if first.kind != other.kind:
            return "Steam and non-Steam entries"
        if first.installations and other.installations:
            return "separate measured locations"
        return "relationship unverified"

    def expand(self, row):
        entries = row.item
        cursor = Cursor()
        while True:
            rows, context = self.game_rows(cursor, entries)
            if entries:
                reference = entries[0]
                for entry in rows:
                    item = entry.item
                    label = f"{item.kind} #{item.appid}"
                    if item.kind == "non-steam":
                        label += f" account {item.source.shortcut.account}"
                    relation = self.relation(reference, item) if item is not reference else "first copy"
                    entry.label += f" · {label} · {relation}"
            self.screen.table(row.label, rows, cursor, context, "Enter inspect  / search  X review  Esc back",
                              self.columns("Games"))
            key = self.screen.key()
            if key in ("\x1b", "q", "Q"):
                return
            if key == "/":
                self.search("Games", cursor, entries)
            elif rows and key in ("\n", "\n", curses.KEY_ENTER, "x", "X"):
                entry = rows[cursor.index].item
                if key in ("x", "X") or self.details(entry):
                    if self.review_game(entry):
                        return
            else:
                cursor.move(key, rows, self.screen.page)

    def prefix_owner(self, item):
        if item.kind != "prefix" or item.appid in self.inventory.manifest_ids:
            return None
        owners = self.inventory.dependencies[item]
        if len(owners) == 1:
            return self.catalogue.by_key.get(("shortcut", *owners[0].shortcut.key))
        return None

    def review_storage(self, rows):
        if len(rows) == 1:
            owner = self.prefix_owner(rows[0].item.storage)
            if owner:
                return self.review_game(owner)
        if any(self.prefix_owner(row.item.storage) for row in rows):
            raise Refusal("Review each registered game separately.")
        return self.review(Plan(self.inventory, [row.item for row in rows]), "Selected storage")

    def review_game(self, entry):
        if entry.kind == "steam":
            raise Refusal("Steam-managed installations are inspection only.")
        plan = game_plan(self.inventory, entry.source)
        if self.library is not None:
            plan.assessments = [row for row in plan.assessments if row.storage.library == self.library]
        return self.review(plan, entry.title)

    def review(self, plan, title):
        rows = [Row(a.storage.path, f"{a.storage.kind} · {a.storage.appid} · "
                    f"{cli.human(self.meter([a.storage.path])['allocated_bytes'])} · "
                    f"{a.classification} · {a.storage.path}", a)
                for a in plan.assessments]
        eligible = {row.key for row in rows if row.item.reviewable}
        cursor = Cursor(marks={row.key for row in rows if row.item.default})
        backup = not self.args.flag("no_backup")
        mode = "permanent" if self.args.flag("permanent") else "trash"
        shortcut = plan.game.shortcut if plan.game else None
        if not eligible:
            lines = [reason for row in rows for reason in row.item.reasons]
            if not self.screen.document("Removal protected", lines or ["No eligible storage."],
                                        "S review shortcut only  Esc back" if shortcut else "Esc back",
                                        actions=("s", "S") if shortcut else ()):
                return False
            cursor.marks.add("shortcut")
        footer = "Space mark  Enter details  B backup  T mode  X preview  Esc back"
        if shortcut:
            rows.insert(0, Row("shortcut", f"Steam shortcut · {shortcut.appid} · account {shortcut.account}"))
            eligible.add("shortcut")
            footer = "S shortcut  X preview  Space mark  B saves  T mode  Esc back"
        while True:
            self.screen.table("Review components", rows, cursor,
                              f"{title} · {mode} · saves {'on' if backup else 'off'}", footer)
            key = self.screen.key()
            if key in ("\x1b", "q", "Q"):
                return False
            if shortcut and key in ("s", "S"):
                cursor.marks.symmetric_difference_update({"shortcut"})
            elif key in ("b", "B"):
                backup = not backup
            elif key in ("t", "T"):
                mode = "permanent" if mode == "trash" else "trash"
            elif key == " " and rows[cursor.index].key in eligible:
                cursor.marks.symmetric_difference_update({rows[cursor.index].key})
            elif key in ("\n", "\n", curses.KEY_ENTER):
                a = rows[cursor.index].item
                if rows[cursor.index].key == "shortcut":
                    self.screen.message("Steam shortcut", f"{title} · account {shortcut.account} · {shortcut.appid}"
                                        f"\n{shortcut.exe}\nS toggles removal. With Steam open, deckclean verifies the "
                                        "live shortcut before proceeding. "
                                        "A copy of shortcuts.vdf is always saved.")
                    continue
                lines = []
                cli.print_item(cli.item_data(self.inventory, a, meter=self.meter), emit=lines.append)
                self.screen.document("Component evidence", lines, "Esc back")
            elif key in ("x", "X") and cursor.marks:
                selected = [a.storage for a in plan.assessments if a.storage.path in cursor.marks]
                summary = self.screen.work("Reviewing exact paths and saves", lambda _: plan.review(
                    selected, backup=backup, remove_shortcut="shortcut" in cursor.marks,
                    allow_live=not self.args.flag("no_api")))
                lines, question = removal_preview(plan, title, selected, summary, mode, backup)
                if not self.screen.operation_preview("Removal preview", lines, summary, question):
                    continue
                # Execute on the main thread so Ctrl+C reaches the backend and
                # is recorded in its operation journal.
                self.screen.frame("Executing reviewed removal", "Revalidating storage and processes…", "Ctrl+C interrupts")
                self.screen.window.refresh()
                result = execute(plan, selected, self.discover, self.state, mode=mode, backup=backup,
                                 backup_folder=self.backup_folder,
                                 confirmed_prefixes=[Path(p) for p in summary["prefix_confirmations"]],
                                 acknowledged_user_data=[Path(p) for p in summary["user_data_confirmations"]],
                                 confirmed_shortcut=shortcut.key if plan.edit else None)
                if result["status"] == "interrupted":
                    raise cli.Cancelled(f"Removal interrupted · operation {result['id']}")
                lines = [f"Operation {result['id']} · {result['status']}"]
                for item in result["targets"]:
                    lines.append(f"{item['status']}  {item['path']}")
                    if item.get("trash_path"):
                        lines.append(f"Trash location  {item['trash_path']}")
                if result.get("error"):
                    lines.append(result["error"])
                if "estimated_reclaimable_bytes" in result:
                    suffix = " after emptying these Trash items" if mode == "trash" else ""
                    lines.append(f"Estimated recovery {cli.human(result['estimated_reclaimable_bytes'])}{suffix}")
                for change in result.get("available_space_change", ()):
                    lines.append(f"Available space change {cli.human(change['bytes'])} · {change['path']}")
                if result.get("backup"):
                    lines.append(f"Verified backup  {result['backup']['id']}")
                if "shortcut" in result:
                    if plan.edit.live and result["shortcut"]["status"] == "removed":
                        self.removed_live.add(shortcut)
                        lines.append("Removal verified in the running Steam library.")
                    elif result["shortcut"]["status"] == "unconfirmed":
                        lines.append("Check Steam before retrying. Storage work may already be complete.")
                    lines += ["Shortcut " + result["shortcut"]["status"],
                              "Shortcut database backup  " + result["shortcut"]["backup"]]
                elif plan.game and result["status"] == "complete":
                    lines.append(GAMING_MODE)
                self.screen.document("Removal result", lines, "Esc back")
                self.load()
                return True
            else:
                cursor.move(key, rows, self.screen.page)

    def backup(self, row, restore=False):
        manifest = row.item
        identifier = manifest["id"]
        if not restore:
            lines = [identifier, manifest["status"], f"Created {manifest.get('created', 'unknown')}",
                     f"Backup size {cli.human(manifest.get('bytes', 0))}"]
            for prefix in manifest.get("prefixes", ()):
                lines.append(prefix["original"])
                lines.extend(file["path"] for file in prefix["files"])
            restore = self.screen.document("Save backup", lines, "X review restoration  Esc back",
                                           actions=("x", "X") if manifest["status"] == "verified" else ())
        if not restore:
            return
        data, plan, prefixes = self.screen.work("Checking restore destinations",
                                                lambda _: cli.restore_review(self.inventory, self.backup_folder,
                                                                            identifier))
        lines = [f"Restore {len(data['files'])} file(s) · {cli.human(data['logical_bytes'])}", *data["files"]]
        if self.screen.operation_preview("Restore preview", lines, data, "Restore these saves?"):
            self.screen.frame("Restoring save files", "Checking destinations again…", "Ctrl+C interrupts")
            self.screen.window.refresh()
            count = cli.restore_confirmed(self.backup_folder, identifier, plan, prefixes,
                                          self.state, self.discover)
            self.screen.message("Restore complete", f"Restored {count} file(s).")
            self.load()

    def activate(self, view, row):
        if view == "Games":
            if self.details(row.item):
                self.review_game(row.item)
        elif view == "Duplicate titles":
            self.expand(row)
        elif view == "Save backups":
            self.backup(row)
        elif view == "Diagnostics":
            lines = []
            cli.doctor(self.inventory.steam, self.args, self.backup_folder, self.state,
                       emit=lines.append, inventory=self.inventory)
            self.screen.document("Diagnostics", lines, "Esc back")
        elif view == "Settings":
            self.settings(row.key)
        else:
            lines = []
            cli.print_item(cli.item_data(self.inventory, row.item, meter=self.meter), emit=lines.append)
            item = row.item.storage
            if item.kind == "prefix" and self.inventory.profile(item).ownership != "UNKNOWN":
                found, warnings = self.screen.work("Inspecting potential saves", lambda _: saves.candidates(item.path))
                lines.append(f"Potential saves · {len(found)}")
                lines.extend(item.relative for item in found)
                lines.extend(warnings)
            if self.screen.document("Storage details", lines, "X review  Esc back", actions=("x", "X")):
                self.review_storage([row])

    def removal(self, view, cursor, rows):
        selected = cursor.selected(rows)
        if not selected:
            return
        if view == "Games":
            if len(selected) != 1:
                raise Refusal("Review games one at a time. Clear marks or select one game.")
            self.review_game(selected[0].item)
        elif view == "Save backups":
            if len(selected) != 1:
                raise Refusal("Select one backup to restore.")
            self.backup(selected[0], restore=True)
        elif view in ("Proton prefixes", "Shader caches", "Orphaned storage"):
            self.review_storage(selected)
        elif view == "Duplicate titles":
            raise Refusal("Expand the group to select an individual entry.")

    def run(self):
        self.load()
        while True:
            view = VIEWS[self.view]
            cursor = self.cursors[view]
            try:
                rows, context = self.rows(view, cursor)
            except (Refusal, ValueError, OSError, RecursionError) as exc:
                if view == "Games":
                    raise
                self.screen.message("Could not load view", str(exc))
                self.view = 0
                continue
            try:
                if cursor.query:
                    context = f"/{cursor.query} · " + context
                self.screen.table(view, rows, cursor, context, self.status or FOOT, self.columns(view))
                self.status = ""
                key = self.screen.key()
                if key == curses.KEY_RESIZE:
                    self.screen.heading = None
                if key in ("q", "Q"):
                    return 0
                if key in (curses.KEY_LEFT, "h", curses.KEY_RIGHT, "l"):
                    self.view = (self.view + (1 if key in (curses.KEY_RIGHT, "l") else -1)) % len(VIEWS)
                elif key == "\x1b":
                    if cursor.query or cursor.bypass_filters:
                        cursor.query = ""
                        cursor.bypass_filters = False
                    elif view == "Games":
                        return 0
                    else:
                        self.view = 0
                elif key in ("d", "D"):
                    self.view = VIEWS.index("Duplicate titles")
                elif key in ("v", "V") and view == "Duplicate titles":
                    self.broad = not self.broad
                    self.groups = None
                elif key in ("f", "F"):
                    self.filters()
                elif key in ("s", "S"):
                    self.sort()
                elif key in ("b", "B", "n", "N"):
                    self.prefs.update(sort="added" if key.lower() == "n" else "size", descending=True)
                    self.save_prefs()
                elif key in ("a", "A"):
                    self.cycle_kind()
                    self.save_prefs()
                elif key in ("r", "R"):
                    self.prefs["hide_roms"] = not self.prefs.get("hide_roms")
                    cursor.bypass_filters = False
                    self.save_prefs()
                elif key in ("u", "U"):
                    games = self.cursors["Games"]
                    if view != "Games":
                        games.query = cursor.query
                        self.view = 0
                    games.bypass_filters = not games.bypass_filters
                elif key == "~":
                    self.prefs["fuzzy"] = not self.prefs.get("fuzzy")
                    self.save_prefs()
                elif key == "/":
                    self.search(view, cursor)
                elif key == "?":
                    self.screen.document(f"{view} help", HELP.splitlines(), "Esc back")
                elif key == curses.KEY_F5:
                    self.load()
                elif key in ("x", "X"):
                    self.removal(view, cursor, rows)
                elif rows and key == " ":
                    cursor.marks.symmetric_difference_update({rows[cursor.index].key})
                elif rows and key in ("\n", "\n", curses.KEY_ENTER):
                    self.activate(view, rows[cursor.index])
                else:
                    cursor.move(key, rows, self.screen.page)
            except (Refusal, ValueError, OSError, RecursionError) as exc:
                self.screen.message("Unable to complete operation", str(exc))


def launch(args):
    if curses is None or os.environ.get("TERM", "") in ("", "dumb"):
        print("Full-screen terminal mode unavailable. Opening the text menu.", file=sys.stderr)
        return cli.menu(args)
    entered = False

    def start(window):
        nonlocal entered
        entered = True
        return App(Screen(window, args.flag("no_colour") or "NO_COLOR" in os.environ), args).run()

    try:
        return curses.wrapper(start)
    except curses.error:
        if entered:
            raise
        print("Could not initialise curses. Opening the text menu.", file=sys.stderr)
        return cli.menu(args)
