"""Searchable, display-only catalogue. Removal always uses inventory identities."""
from collections import defaultdict
import ctypes
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from functools import lru_cache
import os
from pathlib import Path
import re
import struct
import unicodedata

from .inventory import game_installations, inside
from .launch import ROM_SUFFIXES, real
from .removal import game_plan
from .state import history_key, manifest_key


SORTS = {"size": "Allocated size", "install": "Installation size", "recoverable": "Recoverable",
         "added": "Date added", "played": "Last played", "title": "Title", "appid": "AppID",
         "location": "Storage location", "status": "Status"}
FILTERS = {"hide_roms": "Exclude microSD ROMs", "internal": "Internal only",
           "microsd": "microSD only", "recoverable_only": "Recoverable storage",
           "missing": "Missing executable", "with_prefix": "Has Proton prefix"}
KINDS = ("non-steam", "all", "steam")
COLUMNS = ("total", "recoverable", "added", "type", "location", "status")


def search_text(text):
    return " ".join("".join(
        char if char.isalnum() else "" if unicodedata.combining(char) else " "
        for char in unicodedata.normalize("NFKD", text.casefold())).split())


@lru_cache(maxsize=8192)
def title_key(title):
    return search_text(title)


def matches(index, query, fuzzy=False, title=""):
    terms = search_text(query).split()
    if all(term in index for term in terms):
        return True
    if not fuzzy:
        return False
    words = title.split()
    return all(term in index or len(term) >= 3 and any(
        abs(len(term) - len(word)) <= 2 and SequenceMatcher(None, term, word).ratio() >= 0.72
        for word in words) for term in terms)


def timestamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


try:
    _statx = ctypes.CDLL(None, use_errno=True).statx
    _statx.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p)
    _statx.restype = ctypes.c_int
except (AttributeError, OSError):
    _statx = None


def birth_time(path):
    if _statx is not None:
        # Linux statx has a fixed 256-byte ABI. stx_mask is at byte 0
        # and stx_btime is at byte 80. Never substitute ctime/mtime.
        buffer = ctypes.create_string_buffer(256)
        if _statx(-100, os.fsencode(path), 0x4100, 0x0800, buffer) == 0:
            if struct.unpack_from("=I", buffer)[0] & 0x0800:
                value = struct.unpack_from("=q", buffer, 80)[0]
                return value if value > 0 else None
    return None


def addition(paths, record):
    dates = [date for path in paths if (date := birth_time(path))]
    if dates:
        return min(dates), "estimated (filesystem birth time)"
    if record.get("seen_after_baseline") and (date := timestamp(record.get("first_seen"))):
        return date, "first seen"
    return None, "unknown"


def present_file(path):
    try:
        return path.is_file()
    except OSError:
        return False


class Volumes:
    def __init__(self, rom_roots=(), locations=None):
        self.rom_roots = tuple(real(Path(path).expanduser()) for path in rom_roots if Path(path).expanduser().is_absolute())
        self.locations = locations if locations is not None else self.discover()

    @staticmethod
    def discover():
        locations = {}
        try:
            # Map mount paths to the Linux block device, including UUID/source aliases.
            with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as stream:
                for line in stream:
                    row = line.split()
                    mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), row[4]))
                    block = real(Path("/sys/dev/block") / row[2])
                    source = Path(row[row.index("-", 6) + 2]).name
                    if any(re.fullmatch(r"mmcblk\d+(?:p\d+)?", part) for part in (*block.parts, source)):
                        locations[mount] = "microSD"
                    elif any(base in mount.parents for base in (Path("/run/media"), Path("/media"), Path("/mnt"))):
                        locations[mount] = "External"
        except OSError:
            pass
        return locations

    def location(self, path):
        if path is None:
            return "Unknown"
        path = real(path)
        root = next((point for point in (path, *path.parents) if point in self.locations), None)
        return self.locations[root] if root is not None else "Internal"

    def rom_candidates(self, game):
        # A standalone emulator's binary or working directory is not a ROM.
        paths = {real(path) for path in game.launch_paths
                 if path.suffix.casefold() in ROM_SUFFIXES and path != game.working}
        if game.kind == "windows":
            return (), False
        candidates = tuple(sorted(paths))
        on_sd = bool(candidates) and all(
            present_file(path) and (any(inside(path, root) for root in self.rom_roots) or
                                    self.location(path) == "microSD" and
                                    "roms" in (part.casefold() for part in path.parts[:-1]))
            for path in candidates)
        return candidates, on_sd


@dataclass
class Entry:
    key: tuple
    title: str
    appid: int
    kind: str
    source: object
    paths: set = field(default_factory=set)
    installations: set = field(default_factory=set)
    protected: set = field(default_factory=set)
    eligible: set = field(default_factory=set)
    size: int = 0
    install: int | None = None
    recoverable: int = 0
    partial: bool = False
    status: str = ""
    location: str = "Unknown"
    locations: set = field(default_factory=set)
    added: float | None = None
    date_source: str = "unknown"
    first_seen: str | None = None
    played: int | None = None
    roms: tuple = ()
    sd_rom: bool = False
    rom_uncertain: bool = False
    missing: bool = False
    with_prefix: bool = False
    index: str = ""


def file_key(path):
    if path:
        try:
            info = path.stat()
            return ("inode", info.st_dev, info.st_ino)
        except OSError:
            return ("path", str(real(path)))
    return None


class Catalogue:
    def __init__(self, inventory, meter, volumes, *, games=None, manifests=None, progress=lambda message: None):
        self.inventory = inventory
        self.meter = meter
        self.volumes = volumes
        self.rows = []
        games = inventory.games if games is None else games
        manifests = inventory.steam.manifests if manifests is None else manifests
        total = len(games) + len(manifests)
        for i, game in enumerate(games, 1):
            if i == 1 or i % 25 == 0:
                progress(f"Measuring library {i}/{total}")
            self.rows.append(self.shortcut(game))
        for i, manifest in enumerate(manifests, len(games) + 1):
            if i % 25 == 0:
                progress(f"Measuring library {i}/{total}")
            self.rows.append(self.steam(manifest))
        self.by_key = {row.key: row for row in self.rows}
        self.exact = duplicate_groups(self.rows)

    def finish(self, row, primary, record, estimate_paths):
        measured = self.meter(row.paths)
        row.size = measured["allocated_bytes"]
        row.partial = not row.installations or bool(measured["measurement_warnings"])
        if row.installations:
            info = self.meter(row.installations)
            row.install = None if info["measurement_warnings"] else info["allocated_bytes"]
        row.recoverable = self.meter(row.eligible)["estimated_reclaimable_bytes"]
        row.locations = {self.volumes.location(path) for path in primary}
        if len(row.locations) == 1:
            row.location = next(iter(row.locations))
        elif row.locations:
            row.location = "Mixed"
        row.first_seen = record.get("first_seen")
        row.added, row.date_source = addition(estimate_paths, record)
        return row

    def shortcut(self, game):
        s = game.shortcut
        row = Entry(("shortcut", *s.key), s.title, s.appid, "non-steam", game)
        row.paths = {item.path for item in game.links}
        external, row.installations = game_installations(self.inventory, game, row.paths)
        if external:
            row.paths.add(external)
        row.roms, row.sd_rom = self.volumes.rom_candidates(game)
        row.paths.update(path for path in row.roms if present_file(path))
        row.rom_uncertain = (any(not present_file(path) for path in row.roms) or
                             game.recognised == "emulator" and (not row.roms or not row.sd_rom and
                             any(self.volumes.location(path) == "microSD" for path in row.roms)))
        assessments = game_plan(self.inventory, game).assessments
        row.eligible = {item.storage.path for item in assessments if item.reviewable}
        row.protected = row.paths - row.eligible
        row.missing = game.missing
        row.with_prefix = any(item.kind == "prefix" for item in game.links)
        row.status = ("Shared" if any(item.classification == "SHARED" for item in assessments) else
                      "Protected" if any(not item.reviewable for item in assessments) or game.shared else "Missing" if row.missing else
                      "Eligible" if row.eligible else "Associated only" if row.paths else "Unmeasured")
        row.played = s.last_played or None
        row.index = search_text(" ".join((s.title, str(s.appid), s.exe, s.startdir, s.options,
                                         *map(str, row.paths | set(row.roms) | set(game.launch_paths)))))
        primary = row.roms or tuple(row.installations) or tuple(row.paths)
        # A prefix can predate an edited shortcut. Treat its birth as an estimate.
        estimated = [item.path for item, evidence in game.links.items() if item.kind == "prefix" and
                     any(ev["role"] in ("installation", "launch") for ev in evidence)]
        self.finish(row, primary, self.inventory.history.get("records", {}).get(history_key(game), {}), estimated)
        if external in row.installations:
            row.partial = True
        return row

    def steam(self, manifest):
        row = Entry(("steam", manifest.library, manifest.appid), manifest.title, manifest.appid,
                    "steam", manifest, status="Steam managed")
        row.paths = {item.path for item in self.inventory.by_id[manifest.appid] if
                     item.kind != "artwork" and item.library == manifest.library}
        if manifest.path.is_dir() and real(manifest.path) == manifest.path:
            row.paths.add(manifest.path)
            row.installations.add(manifest.path)
        row.with_prefix = any(item.kind == "prefix" and item.library == manifest.library
                              for item in self.inventory.by_id[manifest.appid])
        row.protected = set(row.paths)
        row.played = manifest.last_played or None
        row.index = search_text(f"{row.title} {row.appid} {manifest.path}")
        return self.finish(row, [manifest.library],
                           self.inventory.history.get("steam_records", {}).get(manifest_key(manifest), {}),
                           [manifest.library / "steamapps" / f"appmanifest_{manifest.appid}.acf"])

    def aggregate(self, rows):
        size = self.meter({path for row in rows for path in row.paths})["allocated_bytes"]
        protected = self.meter({path for row in rows for path in row.protected})["allocated_bytes"]
        recovery = self.meter({path for row in rows for path in row.eligible})["estimated_reclaimable_bytes"]
        return size, protected, recovery


def filtered(rows, prefs, query="", *, all_filters=False):
    selected, excluded = [], 0
    kind = prefs.get("kind", "non-steam")
    for row in rows:
        if not matches(row.index, query, prefs.get("fuzzy", False), title_key(row.title)):
            continue
        if not all_filters:
            if kind != "all" and kind != row.kind:
                continue
            if (prefs.get("internal") and "Internal" not in row.locations or
                prefs.get("microsd") and "microSD" not in row.locations or
                prefs.get("recoverable_only") and not row.recoverable or
                prefs.get("missing") and not row.missing or
                prefs.get("with_prefix") and not row.with_prefix):
                continue
            if prefs.get("hide_roms") and row.sd_rom:
                excluded += 1
                continue
        selected.append(row)
    return sort_entries(selected, prefs.get("sort", "size"), prefs.get("descending", True)), excluded


def sort_entries(rows, field, descending):
    def value(row):
        return title_key(row.title) if field == "title" else getattr(row, field)
    ordered = sorted(rows, key=lambda row: (title_key(row.title), row.appid, str(row.key)))
    known, missing = [], []
    for row in ordered:
        if value(row) is None or field == "size" and row.partial and not row.paths:
            missing.append(row)
        else:
            known.append(row)
    return sorted(known, key=value, reverse=descending) + missing


def duplicate_groups(rows, broad=False):
    groups = defaultdict(list)
    identities = defaultdict(list)
    for row in rows:
        key = title_key(row.title)
        if broad:
            key = re.sub(r"\s+(?:(?:us|usa|europe|japan|world|pal|ntsc|eng)|"
                         r"(?:deluxe|ultimate|standard|definitive|collector s) edition|"
                         r"remastered|remake)$", "", key)
            if row.kind == "non-steam":
                for rom in row.roms:
                    identities[("rom", file_key(rom))].append(row)
                if row.source.kind == "windows" and row.source.exe:
                    identities[("exe", file_key(row.source.exe))].append(row)
        if key:
            groups[key].append(row)
    result = {key: items for key, items in groups.items() if len(items) > 1}
    if broad:
        sets = {frozenset(row.key for row in items) for items in result.values()}
        for items in identities.values():
            if len({title_key(row.title) for row in items}) < 2:
                continue
            keys = frozenset(row.key for row in items)
            if keys not in sets:
                key = f"{title_key(items[0].title)} alias {len(result) + 1}"
                result[key] = items
                sets.add(keys)
    return result
