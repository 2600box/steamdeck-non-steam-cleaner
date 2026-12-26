"""Steam metadata discovery. No Steam files are modified."""
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import stat
from struct import error as struct_error

from . import vdf


def appid(value):
    if type(value) is int or isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,10}", value):
        number = int(value)
        if -(1 << 31) <= number < 1 << 32 and number:
            return number & 0xffffffff
    raise ValueError("Expected a non-zero 32-bit AppID")


def directory_id(value):
    try:
        return int(value) if str(appid(value)) == value else None
    except ValueError:
        return None


def gameid(value):
    return (value << 32) | 0x02000000


def storage_id(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        number = int(value)
        if str(number) == value and number >> 64 == 0 and number & 0xffffffff == 0x02000000:
            return appid(number >> 32)
    return appid(value)


@dataclass(frozen=True)
class Shortcut:
    root: Path
    account: str
    slot: str
    appid: int
    title: str
    exe: str
    startdir: str
    options: str = field(repr=False)
    icon: str = ""
    shortcut_path: str = ""
    last_played: int = 0

    @property
    def key(self):
        return (self.root, self.account, self.slot, self.appid)


@dataclass(frozen=True)
class Storage:
    path: Path
    kind: str
    appid: int
    library: Path
    account: str = ""
    identity: tuple = ()


@dataclass(frozen=True)
class Manifest:
    appid: int
    title: str
    library: Path
    path: Path
    last_played: int = 0


def played_time(value):
    try:
        # LastPlayTime can be stored in a signed 32-bit KeyValues field.
        value = int(value)
        return value if 0 < value < 2**32 else 0
    except (TypeError, ValueError):
        return 0


@dataclass
class Discovery:
    roots: list = field(default_factory=list)
    libraries: dict = field(default_factory=dict)
    accounts: set = field(default_factory=set)
    shortcuts: list = field(default_factory=list)
    manifests: list = field(default_factory=list)
    mappings: set = field(default_factory=set)
    storage: list = field(default_factory=list)
    diagnostics: list = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    names: dict = field(default_factory=dict)

    @property
    def complete(self):
        return not any(item["blocking"] for item in self.diagnostics)

    def issue(self, message, path, blocking=True):
        self.diagnostics.append({"message": str(message), "path": str(path), "blocking": blocking})

    def read(self, path, parser, *, optional=False, blocking=True, limit=64 << 20):
        try:
            before = path.stat()
        except FileNotFoundError as exc:
            self.evidence[path] = None
            if not optional or path.is_symlink():
                self.issue(exc, path, blocking)
            return None
        except OSError as exc:
            self.issue(exc, path, blocking)
            return None
        try:
            if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
                raise ValueError("Expected a regular metadata file within the size limit")
            with path.open("rb") as stream:
                raw = stream.read(limit + 1)
                after = os.fstat(stream.fileno())
            identity = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            if len(raw) > limit or identity(before) != identity(after) or identity(after) != identity(path.stat()):
                raise ValueError("Metadata changed while reading. Retry the scan.")
            if blocking:
                self.evidence[path] = (identity(after), hashlib.sha256(raw).digest())
            return parser(raw)
        except (OSError, ValueError, UnicodeError, struct_error) as exc:
            self.issue(exc, path, blocking)
            return None

    def entries(self, path, *, optional=False, blocking=True):
        try:
            mode = path.lstat().st_mode
            if not stat.S_ISDIR(mode) or path.resolve() != path:
                raise ValueError("Expected a real directory with no symlinked parents")
            return sorted(path.iterdir())
        except FileNotFoundError as exc:
            if not optional:
                self.issue(exc, path, blocking)
        except (OSError, ValueError, RuntimeError) as exc:
            self.issue(exc, path, blocking)
        return []


def canonical(path):
    return Path(path).expanduser().resolve()


def read_text(raw):
    return vdf.text_vdf(raw.decode("utf-8-sig"))


def mapping_ids(obj):
    for key, value in obj.items():
        if key == "compattoolmapping":
            if not isinstance(value, dict):
                raise ValueError("Invalid CompatToolMapping object")
            for identifier in value:
                if identifier != "0":
                    yield storage_id(identifier)
        elif isinstance(value, dict):
            yield from mapping_ids(value)


def library_paths(obj):
    folders = obj.get("libraryfolders")
    if not isinstance(folders, dict):
        raise ValueError("Missing libraryfolders section")
    for slot, entry in folders.items():
        if slot.isascii() and slot.isdecimal():
            path = entry.get("path") if isinstance(entry, dict) else entry
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise ValueError("Invalid Steam library path")
            yield path, entry.get("apps", {}) if isinstance(entry, dict) else {}


def identity(st):
    return (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode), st.st_ctime_ns)


def discover(roots=(), libraries=(), *, names=False, deep=False):
    found = Discovery()
    candidates = roots or (Path.home() / ".local/share/Steam", Path.home() / ".steam/steam",
                           Path.home() / ".var/app/com.valvesoftware.Steam/.local/share/Steam")
    library_set = set()
    expected = {}
    for candidate in candidates:
        try:
            root = canonical(candidate)
            if not roots and not os.path.lexists(candidate):
                continue
            if root in found.roots:
                continue
            if root in (Path("/"), Path.home().resolve()) or not root.is_dir():
                raise ValueError("Steam root is unavailable or invalid")
        except (OSError, ValueError, RuntimeError) as exc:
            found.issue(exc, candidate)
            continue
        found.roots.append(root)
        library_set.add(root)
        current = root / "steamapps/libraryfolders.vdf"
        fallback = root / "config/libraryfolders.vdf"
        if not os.path.lexists(current) and os.path.lexists(fallback):
            current = fallback
        folders = found.read(current, lambda raw: list(library_paths(read_text(raw))))
        for path, apps in folders or ():
            try:
                library = canonical(path)
                library_set.add(library)
                if not isinstance(apps, dict):
                    raise ValueError("Malformed library app index")
                expected.setdefault(library, set()).update(appid(key) for key in apps)
            except (OSError, ValueError, RuntimeError) as exc:
                found.issue(exc, path)
        mappings = found.read(root / "config/config.vdf", lambda raw: set(mapping_ids(read_text(raw))))
        found.mappings.update(mappings or ())
        if names or deep:
            found.names.update(found.read(root / "appcache/appinfo.vdf", vdf.appinfo,
                                          optional=True, blocking=False, limit=512 << 20) or {})
        for user in found.entries(root / "userdata"):
            if directory_id(user.name) is None:
                continue
            found.accounts.add((root, user.name))
            config = user / "config"
            if not found.entries(config, optional=False) and not config.is_dir():
                continue
            shortcut_file = config / "shortcuts.vdf"
            entries = found.read(shortcut_file, vdf.shortcuts, optional=True)
            for slot, row in (entries or {}).items():
                try:
                    if not isinstance(row, dict):
                        raise ValueError("Malformed shortcut record")
                    fields = [row.get(key, "") for key in
                              ("appname", "exe", "startdir", "launchoptions", "icon", "shortcutpath")]
                    if not all(isinstance(value, str) for value in fields) or not fields[0] or not fields[1]:
                        raise ValueError("Incomplete shortcut record")
                    found.shortcuts.append(Shortcut(root, user.name, slot, appid(row.get("appid")), *fields,
                                                    last_played=played_time(row.get("lastplaytime"))))
                except ValueError as exc:
                    found.issue(exc, shortcut_file)
            grid = config / "grid"
            for art in found.entries(grid, optional=True, blocking=False):
                match = re.fullmatch(r"(\d{1,20})(?:p|_hero|_logo|_icon)?\.(?:png|jpe?g|webp|ico|tga|gif|avif)",
                                     art.name, re.ASCII | re.IGNORECASE)
                if match:
                    try:
                        identifier = storage_id(match[1])
                        st = art.lstat()
                        if stat.S_ISREG(st.st_mode):
                            found.storage.append(Storage(art, "artwork", identifier, root,
                                                         user.name, identity(st)))
                    except (OSError, ValueError) as exc:
                        found.issue(exc, art, False)
    if not found.roots:
        found.issue("No Steam root found. Supply --steam-root with a Steam installation.", "")
    for path in libraries:
        try:
            library_set.add(canonical(path))
        except (OSError, RuntimeError, ValueError) as exc:
            found.issue(exc, path)
    if not roots:
        library_set.update(removable_libraries(deep))
    for library in sorted(library_set):
        scan_library(found, library, expected.get(library, ()))
    return found


def scan_library(found, library, expected):
    steamapps = library / "steamapps"
    try:
        available = steamapps.is_dir() and steamapps.resolve() == steamapps
    except (OSError, RuntimeError):
        available = False
    if library in (Path("/"), Path.home().resolve()):
        available = False
    found.libraries[library] = available
    if not available:
        found.issue("Library unavailable or has symlinked steamapps. Mount it and retry.", library)
        return
    local = set()
    for path in found.entries(steamapps):
        match = re.fullmatch(r"appmanifest_(\d+)\.acf", path.name, re.ASCII)
        if not match:
            continue
        obj = found.read(path, read_text)
        if obj is None:
            continue
        try:
            row = obj["appstate"]
            title = row["name"]
            dirname = row["installdir"]
            identifier = appid(row["appid"])
            if (identifier != directory_id(match[1]) or not isinstance(title, str) or
                    not isinstance(dirname, str) or not dirname or Path(dirname).name != dirname
                    or dirname in (".", "..") or "\0" in dirname):
                raise ValueError("Invalid or inconsistent ACF fields")
            install = steamapps / "common" / dirname
            local.add(identifier)
            found.manifests.append(Manifest(identifier, title, library, install, played_time(row.get("lastplayed"))))
        except (ValueError, AttributeError, KeyError, TypeError) as exc:
            found.issue(f"Invalid app manifest: {exc}", path)
    if set(expected) - local:
        found.issue("Library index lists games with missing manifests. Check Steam storage.", steamapps)
    for parent, kind in (("compatdata", "prefix"), ("shadercache", "shader")):
        for path in found.entries(steamapps / parent, optional=True):
            identifier = directory_id(path.name)
            if identifier is None:
                continue
            try:
                st = path.lstat()
                if stat.S_ISDIR(st.st_mode):
                    found.storage.append(Storage(path, kind, identifier, library, identity=identity(st)))
                else:
                    found.issue("Storage entry is a symlink or is not a directory.", path)
            except OSError as exc:
                found.issue(exc, path)


def removable_libraries(deep):
    """Check conventional paths on local removable mounts. Explicit roots are isolated."""
    from .fs import mount_table

    bases = (Path("/run/media"), Path("/media"), Path("/mnt"))
    result = set()
    for mount, filesystem in mount_table().items():
        if filesystem not in {"btrfs", "ext2", "ext3", "ext4", "xfs", "f2fs", "exfat",
                              "vfat", "ntfs", "ntfs3", "fuseblk", "udf", "bcachefs"}:
            continue
        if not any(base in mount.parents for base in bases):
            continue
        # Hidden metadata, network discovery and recursive home walks are
        # deliberately outside this scanner.
        candidates = [mount, mount / "SteamLibrary", mount / "steam-library"]
        if deep:
            try:
                candidates.extend(child for child in mount.iterdir()
                                  if child.is_dir() and not child.is_symlink())
            except OSError:
                continue
        for candidate in candidates:
            if not candidate.is_symlink() and (candidate / "steamapps").is_dir():
                result.add(candidate.resolve())
    return result
