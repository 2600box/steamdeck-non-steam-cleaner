"""Build the shortcut/storage graph and explain live and orphan ownership."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shlex
import stat

from .steam import gameid

LAUNCHER = re.compile(
    r"ubisoft|uplay|epicgames|epic games|eadesktop|ea app|origin\.exe|battle[. ]?net|"
    r"gog galaxy|galaxyclient|heroic|lutris|bottles|retroarch|emudeck|emulationstation|"
    r"pcsx2|rpcs3|dolphin-emu|duckstation|ryujinx|yuzu|cemu|mame|flatpak|umu-run",
    re.I,
)
WRAPPERS = {"env", "gamemoderun", "mangohud", "gamescope"}
OPAQUE = {"bash", "sh", "zsh", "fish", "dash", "python", "python3", "wine", "wine64",
          "flatpak", "bwrap", "proton", "steam-run", "cmd.exe", "powershell.exe"}
OVERRIDES = {"STEAM_COMPAT_DATA_PATH", "WINEPREFIX"}
PROTON_STEAM_FILES = {"steam.exe", "steamclient.dll", "steamclient64.dll", "steamservice.exe",
                      "gameoverlayrenderer.dll", "gameoverlayrenderer64.dll"}
STOCK = {"windows", "users", "programdata", "program files", "program files (x86)",
         "common files", "internet explorer", "windows media player", "windows nt",
         "windows defender", "microsoft", "microsoft.net", "desktop.ini",
         "$recycle.bin", "system volume information", "openxr", "vrclient"}


def inside(path, parent):
    return path == parent or parent in path.parents


def real(path):
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return path


def local_path(value, base=None):
    if not value or "\0" in value or "$" in value or value.startswith("~"):
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    if base and ("/" in value or "\\" not in value):
        return base / path
    return None


def split(value):
    lexer = shlex.shlex(value, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def executable_tokens(value):
    # Steam quotes the entire filename. Preserve unquoted existing paths,
    # including apostrophes and spaces, as single path values.
    if value.startswith("/") and (Path(value).is_file() or
                                  (Path(value).suffix.casefold() == ".exe" and
                                   not re.search(r"[;&|<>\x60$]", value))):
        return [value]
    return split(value)


def prefix_profile(path):
    """Shallow evidence, never certification that a prefix has no user data."""
    drive = path / "pfx/drive_c"
    if real(drive) != drive:
        return [], True, False
    if not drive.is_dir():
        return [], False, False
    roots = []
    shared = False
    try:
        for folder in (drive, drive / "Program Files", drive / "Program Files (x86)", drive / "Games"):
            if real(folder) != folder or not folder.is_dir():
                continue
            for child in folder.iterdir():
                if child.name.casefold() in STOCK or child == drive / "Games":
                    continue
                if child.is_symlink():
                    if inside(real(child), drive):
                        continue
                    return roots, True, True
                if (folder.name.casefold() in {"program files", "program files (x86)"} and
                        child.name.casefold() == "steam" and child.is_dir()):
                    files = list(child.iterdir())
                    if all(file.name.casefold() in PROTON_STEAM_FILES and file.is_file()
                           and not file.is_symlink() for file in files):
                        continue
                    shared = True
                shared |= bool(LAUNCHER.search(child.name))
                roots.append(child)
    except OSError:
        return roots, True, True
    return roots, shared, True


@dataclass
class Game:
    shortcut: object
    exe: Path = None
    working: Path = None
    overrides: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    unresolved: bool = False
    shared: bool = False
    installer: bool = False
    missing: bool = False

    def link(self, storage, role, why, confidence="strong"):
        evidence = {"role": role, "evidence": why, "confidence": confidence}
        rows = self.links.setdefault(storage, [])
        if evidence not in rows:
            rows.append(evidence)


@dataclass
class Assessment:
    storage: object
    classification: str
    reasons: list
    reviewable: bool
    default: bool = False


class Inventory:
    def __init__(self, steam, history=None):
        self.steam = steam
        self.history = history or {}
        self.by_id = defaultdict(list)
        self.by_path = {}
        self.dependencies = defaultdict(list)
        self.profiles = {}
        self.manifest_ids = {row.appid for row in steam.manifests}
        self.shortcuts_by_id = Counter(row.appid for row in steam.shortcuts)
        for storage in steam.storage:
            self.by_id[storage.appid].append(storage)
            self.by_path[storage.path] = storage
        self.games = [self.associate(shortcut) for shortcut in steam.shortcuts]
        for game in self.games:
            for storage in game.links:
                self.dependencies[storage].append(game)
        self.uncertain = any(game.unresolved for game in self.games)

    def associate(self, shortcut):
        game = Game(shortcut)
        paths = []
        wrapper_options = []
        try:
            working = shortcut.startdir
            if len(working) >= 2 and working[0] == working[-1] == '"':
                values = split(working)
                working = values[0] if len(values) == 1 else ""
            game.working = local_path(working)
            if working and not game.working:
                game.unresolved = True
            tokens = executable_tokens(shortcut.exe)
            options = split(shortcut.options)
            for token in tokens + options:
                if token and all(c in ";&|<>" for c in token) or re.search(r"\x60|\$\(", token):
                    game.unresolved = True
            while tokens and (Path(tokens[0]).name.casefold() in WRAPPERS or
                              re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", tokens[0])):
                token = tokens.pop(0)
                if Path(token).name.casefold() == "gamescope":
                    if "--" not in tokens:
                        game.unresolved = True
                        break
                    tokens = tokens[tokens.index("--") + 1:]
                elif "=" in token:
                    wrapper_options.append(token)
                elif tokens and tokens[0] == "--":
                    tokens.pop(0)
                elif tokens and tokens[0].startswith("-"):
                    game.unresolved = True
                    break
            if not tokens and "%command%" in options:
                game.unresolved = True
            command = tokens[0] if tokens else ""
            game.exe = local_path(command, game.working)
            name = Path(command).name.casefold()
            if name in OPAQUE or (game.exe and game.exe.suffix.casefold() in (".sh", ".py", ".appimage")):
                game.unresolved = True
            game.shared = bool(LAUNCHER.search(f"{shortcut.title} {command}"))
            for token in wrapper_options + options + tokens[1:]:
                key, sep, value = token.partition("=")
                if sep and key in OVERRIDES:
                    path = local_path(value)
                    if key in game.overrides or path is None:
                        game.unresolved = True
                    if path is not None:
                        game.overrides[key] = real(path)
                        paths.append((path, "custom_prefix", key + " names this prefix"))
                elif token == "%command%":
                    continue
                else:
                    path = local_path(value if sep else token)
                    if path is not None:
                        paths.append((path, "argument", "Absolute argument references storage"))
                    elif "/compatdata/" in token or re.search(r"\$(?:\{|[A-Za-z_])", token):
                        game.unresolved = True
            if not game.exe:
                game.unresolved = True
        except (ValueError, OSError):
            game.unresolved = True
        try:
            game.missing = game.exe is None or not game.exe.is_file()
        except OSError:
            game.missing = game.unresolved = True
        if game.missing:
            game.warnings.append("Executable is missing or could not be resolved.")
        if game.exe:
            paths.append((game.exe, "installation", "Shortcut executable is within this prefix"))
            game.installer = bool(re.search(r"(?:^|[^a-z])(?:setup|installer|install)(?:[^a-z]|$)",
                                            game.exe.stem, re.I))
        if game.working:
            paths.append((game.working, "working_directory", "Shortcut working directory references storage"))
        for raw, role, reason in paths:
            for path in {Path(os.path.abspath(raw)), real(raw)}:
                for ancestor in (path, *path.parents):
                    storage = self.by_path.get(ancestor)
                    if storage and storage.kind == "prefix":
                        game.link(storage, role, reason,
                                  "supporting" if role in ("working_directory", "argument") else "strong")
        for storage in self.by_id[shortcut.appid]:
            if storage.kind == "artwork":
                if storage.library == shortcut.root and storage.account == shortcut.account:
                    game.link(storage, "artwork", "Account grid filename matches stored shortcut AppID or game ID")
            else:
                role = "launch" if storage.kind == "prefix" else "shader"
                game.link(storage, role, "Directory ID matches stored shortcut AppID")
        installation_prefixes = [item for item, evidence in game.links.items()
                                 if any(row["role"] == "installation" for row in evidence)]
        for prefix in installation_prefixes:
            for storage in self.by_id[prefix.appid]:
                if storage.kind == "shader" and storage.library == prefix.library:
                    game.link(storage, "installation_shader",
                              "Shader cache ID matches the executable's installation prefix")
        if game.unresolved:
            game.warnings.append("Some executable or launch-option references could not be parsed reliably.")
        if game.shared:
            game.warnings.append("Shortcut appears to invoke a shared launcher or emulator.")
        if len([item for item in game.links if item.kind == "prefix"]) > 1:
            game.warnings.append("Multiple Proton prefixes are associated.")
        if game.exe and not any(ev["role"] == "installation" for rows in game.links.values() for ev in rows):
            game.warnings.append("Executable is outside a recognised Proton prefix. Its installation is report-only.")
        if game.overrides:
            game.warnings.append("Custom Proton or Wine environment. Custom storage is report-only.")
        return game

    def profile(self, storage):
        if storage not in self.profiles:
            self.profiles[storage] = prefix_profile(storage.path)
        return self.profiles[storage]

    def title(self, storage):
        owners = self.dependencies[storage]
        if owners:
            return " / ".join(dict.fromkeys(g.shortcut.title for g in owners))
        for row in self.steam.manifests:
            if row.appid == storage.appid:
                return row.title
        for row in self.history.get("records", {}).values():
            if str(storage.path) in row.get("storage", ()):
                return row["title"] + " (previously seen)"
        return self.steam.names.get(storage.appid, f"AppID {storage.appid}")

    def assess(self, storage, game=None):
        owners = self.dependencies[storage]
        label = "ACTIVE" if owners else "ORPHANED"
        reasons = []
        permitted = False
        default = False
        prefixes = [item for item in self.by_id[storage.appid] if item.kind == "prefix"]
        if storage.appid in self.manifest_ids:
            return Assessment(storage, "PROTECTED", ["A Steam manifest claims this AppID."], False)
        if len(owners) > 1:
            return Assessment(storage, "SHARED", ["Referenced by " + ", ".join(
                f"{g.shortcut.title} (account {g.shortcut.account})" for g in owners)], False)
        if storage.kind == "prefix":
            contents, launcher, has_drive = self.profile(storage)
            if launcher or any(owner.shared for owner in owners):
                return Assessment(storage, "PROTECTED", ["Shared launcher or unusual prefix layout detected."], False)
        elif storage.kind == "shader" and any(self.dependencies[p] or self.profile(p)[1] for p in prefixes):
            if game is None or any(self.profile(p)[1] or any(g is not game for g in self.dependencies[p])
                                   for p in prefixes):
                return Assessment(storage, "ACTIVE", ["A matching prefix has live references or a shared launcher."],
                                  False)
        if not self.steam.complete:
            return Assessment(storage, "UNRESOLVED", ["Steam metadata or library discovery is incomplete."], False)
        if storage.kind != "artwork" and self.uncertain:
            # Opaque commands are ubiquitous. Protect ambiguous orphans and
            # installation prefixes, while allowing exact-ID shader/artwork owners.
            if game is None or storage.kind == "prefix":
                return Assessment(storage, "UNRESOLVED", ["A shortcut has unresolved launch references."], False)
        if owners:
            owner = owners[0]
            if owner.missing:
                label = "MISSING_EXECUTABLE"
            if owner is not game:
                return Assessment(storage, label, ["Referenced by a registered shortcut."], False)
            if owner.shared or owner.unresolved:
                return Assessment(storage, "PROTECTED", owner.warnings, False)
            if storage.kind in ("prefix", "shader") and len(
                    [item for item in self.by_id[storage.appid] if item.kind == storage.kind]) > 1:
                return Assessment(storage, "UNRESOLVED", ["The same storage ID occurs in multiple libraries."], False)
            if storage.kind == "prefix":
                roles = {ev["role"] for ev in game.links[storage]}
                if game.overrides or not roles.intersection({"launch", "installation"}):
                    return Assessment(storage, "PROTECTED", ["Custom or indirect prefix reference."], False)
                if owner.missing or owner.installer:
                    return Assessment(storage, label, ["Missing executable or installer-only shortcut."], False)
                resolved_exe = real(game.exe)
                if contents and ("installation" not in roles or
                                 any(not inside(resolved_exe, root) for root in contents)):
                    return Assessment(storage, "PROTECTED", ["Additional or unverified installed content in prefix."],
                                      False)
                if "installation" in roles and (not has_drive or
                                                 not inside(resolved_exe, storage.path / "pfx/drive_c")):
                    return Assessment(storage, "PROTECTED", ["Executable lacks a verified Windows installation path."],
                                      False)
            reasons.append("Strong shortcut association with no conflicting live references.")
            permitted = default = True
        elif storage.kind == "artwork":
            return Assessment(storage, "PROTECTED", ["Artwork requires an owning account shortcut."], False)
        else:
            if self.shortcuts_by_id[storage.appid]:
                return Assessment(storage, "ACTIVE", ["Stored shortcut AppID is still registered."], False)
            if storage.appid in self.steam.mappings:
                label = "STALE_MAPPING"
                reasons.append("Compatibility mapping remains, with no known live shortcut or Steam manifest.")
            if storage.kind == "prefix":
                if contents:
                    label = "STALE_MAPPING" if label == "STALE_MAPPING" else "POSSIBLY_ORPHANED"
                    reasons.append("Possible installed content: " + ", ".join(path.name for path in contents[:12]))
                elif not has_drive:
                    try:
                        empty = not any(storage.path.iterdir())
                    except OSError:
                        return Assessment(storage, "UNRESOLVED", ["Prefix contents are inaccessible."], False)
                    if empty:
                        label = "EMPTY_PREFIX" if label != "STALE_MAPPING" else label
                        reasons.append("Directory currently has no entries.")
                reasons.append("Explicit prefix review is required. User data may still be present.")
            elif prefixes:
                if label != "STALE_MAPPING":
                    label = "POSSIBLY_ORPHANED"
                reasons.append("A matching unreferenced prefix remains.")
            else:
                reasons.append("No registered game, shortcut or relevant prefix matches this cache.")
            permitted = True
        return Assessment(storage, label, reasons, permitted, default)

    def related_installers(self, game):
        found = []
        for other in self.games:
            if other is game or not other.installer:
                continue
            for storage in game.links.keys() & other.links.keys():
                if storage.kind == "prefix":
                    found.append(other.shortcut.title)
                    break
        return sorted(set(found))

    def shortcut_identifiers(self, game):
        return {"appid": game.shortcut.appid, "game_id": str(gameid(game.shortcut.appid)),
                "account": game.shortcut.account, "steam_root": str(game.shortcut.root),
                "slot": game.shortcut.slot, "title": game.shortcut.title}


class Meter:
    """Cache per-root walks for one report and deduplicate by device and inode."""

    def __init__(self, mounts=()):
        self.mounts = mounts
        self.cache = {}

    def collect(self, root):
        if root in self.cache:
            return self.cache[root]
        entries = {}
        errors = []

        def walk(path, device):
            try:
                st = path.lstat()
                if st.st_dev != device or path in self.mounts:
                    errors.append(f"Skipped mount: {path}")
                    return
                key = st.st_dev, st.st_ino
                if stat.S_ISDIR(st.st_mode):
                    entries[key] = (st, None)
                    for child in path.iterdir():
                        walk(child, device)
                elif st.st_nlink == 1:
                    entries[key] = (st, None)
                else:
                    entries.setdefault(key, (st, set()))[1].add(path)
            except (OSError, RecursionError) as exc:
                errors.append(str(exc))

        try:
            walk(root, root.lstat().st_dev)
        except OSError as exc:
            errors.append(str(exc))
        self.cache[root] = entries, errors
        return entries, errors

    def __call__(self, paths):
        seen = {}
        errors = []
        roots = []
        for path in sorted(set(paths), key=lambda path: (len(path.parts), str(path))):
            if any(inside(path, parent) for parent in roots):
                continue
            roots.append(path)
            entries, warnings = self.collect(path)
            errors.extend(warnings)
            for key, (st, refs) in entries.items():
                if key not in seen:
                    seen[key] = (st, refs)
                elif refs is not None and seen[key][1] is not None:
                    seen[key] = (st, seen[key][1] | refs)
        return {"allocated_bytes": sum(st.st_blocks * 512 for st, _ in seen.values()),
                "logical_bytes": sum(st.st_size for st, _ in seen.values()),
                "estimated_reclaimable_bytes": sum(st.st_blocks * 512 for st, refs in seen.values()
                                                   if refs is None or len(refs) >= st.st_nlink),
                "measurement_warnings": errors}


def measure(paths, mounts=()):
    return Meter(mounts)(paths)


def external_installation(game, roots):
    if not game.exe or game.missing or game.shared or game.unresolved:
        return None
    path = real(game.exe)
    parent = path.parent
    if (path.suffix.casefold() != ".exe" or parent in (Path.home(), Path("/")) or
            parent.name.casefold() in {"downloads", "desktop", "documents", "bin", "games"} or
            str(parent).startswith(("/usr/", "/opt/", "/var/", "/etc/")) or
            any(inside(path, root) for root in roots)):
        return path
    return parent
