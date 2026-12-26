"""Bounded, read-only Windows installation evidence within one Proton prefix."""
from collections import defaultdict
from dataclasses import dataclass
from itertools import chain
import os
from pathlib import Path, PureWindowsPath
import re
import stat

from .fs import DIRECTORY, READ_FILE, Refusal, directory, mount_id

# Runtime contexts are used to interpret individual files. Every physical
# directory is still walked, including the ones Proton normally symlinks.
PROGRAM_FILES = {"program files", "program files (x86)"}
STEAM_STUB = {"steam.exe", "steam.dll", "steamclient.dll", "steamclient64.dll", "steamservice.exe",
              "gameoverlayrenderer.dll", "gameoverlayrenderer64.dll"}
WINDOWS_CORE = {("windows",), ("windows", "system32"), ("windows", "syswow64"),
                ("windows", "system"), ("windows", "command")}
WINDOWS_EXE = {
    "attrib", "certutil", "cmd", "conhost", "control", "cscript", "dism", "dllhost", "dxdiag",
    "explorer", "find", "hostname", "iexplore", "ipconfig", "mshta", "msiexec", "net", "netsh",
    "notepad", "odbcad32", "ping", "reg", "regedit", "regsvr32", "rpcss", "rundll32", "sc",
    "schtasks", "services", "sort", "start", "taskkill", "tasklist", "winemenubuilder", "winemine",
    "wineboot", "winecfg", "winedbg", "winefile", "winepath", "winhelp", "winhlp32", "winver",
    "wmic", "wordpad", "wscript", "wusa", "xcopy",
}
RUNTIME_PRODUCTS = {
    "common files", "internet explorer", "windows media player", "windows nt", "microsoft.net",
    "windows defender", "openxr", "vrclient",
}
CACHE_FOLDERS = {"temp", "cache", "caches", "code cache", "gpucache", "crashdumps", "package cache"}
PROFILE_METADATA = {"desktop.ini", "thumbs.db"}
PROFILE_REGISTRY = {"ntuser.dat", "ntuser.dat.log", "ntuser.ini"}
DATA_FOLDERS = {"save", "saves", "saved", "savegame", "savegames", "saved games", "savedgames",
                "userdata", "profiles", "config", "screenshots", "captures", "replays", "mods", "exports"}
PERSONAL_SUFFIXES = {".sav", ".save", ".savegame", ".sgm", ".srm", ".ess", ".fos", ".sl2", ".sl3",
                     ".doc", ".docx", ".odt", ".ods", ".xls", ".xlsx", ".psd"}
PROFILE_COLLECTIONS = {"desktop", "downloads", "documents", "my documents", "games",
                       "saved games", "pictures", "music", "videos", "appdata"}
MSVC_ASSEMBLY = re.compile(r"^(?:(?:amd64|x86|wow64)_)?microsoft[.]vc[0-9]+[.]crt(?:_.+)?$", re.I)
MSVC_DLL = re.compile(r"^(?:msvc[pr][0-9]+(?:_[a-z0-9]+)?|vcruntime[0-9]+(?:_[a-z0-9]+)?|"
                      r"concrt[0-9]+|ucrtbase|api-ms-win-crt-[a-z0-9-]+)[.]dll$", re.I)
FRAMEWORK_VERSION = re.compile(r"^v[0-9]+(?:[.][0-9]+){1,3}$", re.I)
FRAMEWORK_TOOLS = {"csc", "cvtres", "ilasm", "msbuild", "ngen", "regasm", "regsvcs", "vbc"}
CACHED_INSTALLER = re.compile(r"^(?:installer|setup|uninstall|uninstaller)(?:[-_ ].*)?\.exe$", re.I)
MICROSOFT_RUNTIME = re.compile(r"^Microsoft (?:Visual C\+\+.*Redistributable|\.NET.*(?:Runtime|Framework))",
                               re.I)
COMPONENT = re.compile(
    r"^(?:bin(?:32|64)?|binaries|x86|x64|x86_64|amd64|i[36]86|32[- ]?bit|64[- ]?bit|"
    r"(?:win|windows)[-_ ]?(?:32|64|x86|x64)|server|dedicated[-_ ]?server)$", re.I)
SUPPORT_EXE = re.compile(
    r"^(?:crash(?:pad|report(?:er|client)?|handler|sender)(?:[-_ ].*)?|"
    r"(?:ue4|ue5)[-_ ]?prereq.*|(?:vc|vcredist|vc_redist)[-_. ].*|vcredist(?:32|64)?|"
    r"dxsetup|dsetup|directx(?:_jun\d+_redist)?|dotnet[-_].*|xnafx.*|"
    r"unitycrashhandler(?:32|64)?|easyanticheat(?:[-_ ].*)?|"
    r"(?:install_|uninstall_)?battleye|beservice(?:_x64)?|belauncher|"
    r"eosoverlayrenderer.*|epiconlineservicesinstaller|"
    r"(?:config|configure|configuration|settings|setup|launcher|dedicatedserver)(?:[-_ ].*)?|"
    r"(?:.*[-_ ])(?:config|configuration|settings|launcher|crashreporter|server))\.exe$", re.I)
VARIANT = re.compile(r"(?:[-_ ]?win(?:dows)?[-_ ]?(?:32|64|x86|x64)|[-_ ]?x(?:86|64)|"
                     r"[-_ ](?:32|64|shipping|server|dedicatedserver)|[-_ ]?(?:launcher|config(?:uration)?)|(?<=[a-z])(?:32|64))$", re.I)
UNINSTALLER = re.compile(r"^(?:unins\d*|uninstall(?:er)?)(?:[-_ ].*)?\.exe$", re.I)
MANIFEST = re.compile(r"^(?:goggame-\d+\.info|appmanifest_\d+\.acf|appxmanifest\.xml|"
                      r"installmanifest\.xml)$", re.I)
LAUNCHER = re.compile(
    r"ubisoft|uplay|epicgames|epic games|eadesktop|ea app|origin\.exe|battle[. ]?net|"
    r"gog galaxy|galaxyclient|heroic|lutris|bottles|retroarch|emudeck|emulationstation|"
    r"pcsx2|rpcs3|dolphin-emu|duckstation|ryujinx|yuzu|cemu|mame|umu-run", re.I)
REG_UNINSTALL = re.compile(r"\\uninstall\\[^\\]+$", re.I)
REG_VALUE = re.compile(r'^"([^"]+)"\s*=\s*"((?:\\.|[^"\\])*)"')
REG_PATH = re.compile(r'(?i)C:\\[^"\r\n]+?\.exe(?=[" ,]|$)')
MAX_DEPTH = 18
MAX_ENTRIES = 100_000
MAX_REGISTRY = 16 << 20


@dataclass(frozen=True)
class Installation:
    path: Path
    evidence: tuple


@dataclass(frozen=True)
class UserFile:
    relative: Path
    directory: Path
    logical_bytes: int
    allocated_bytes: int
    identity: tuple


@dataclass(frozen=True)
class PrefixProfile:
    ownership: str
    installations: tuple = ()
    issues: tuple = ()
    fingerprint: tuple = ()
    empty: bool = False
    user_files: tuple = ()
    skipped_links: tuple = ()

    def details(self):
        return {"ownership": self.ownership,
                "installations": [{"path": str(item.path), "evidence": list(item.evidence)}
                                  for item in self.installations],
                "issues": list(self.issues),
                "physical_user_file_count": len(self.user_files),
                "skipped_links": list(self.skipped_links)}


def anchor(path):
    parents = path
    while parents.parts and COMPONENT.fullmatch(parents.name):
        parents = parents.parent
    return parents


def program_family(executable):
    """Fold conventional architecture and server variants of one Windows binary."""
    name = executable.stem.casefold()
    while simplified := VARIANT.sub("", name):
        if simplified == name:
            break
        name = simplified
    return name


def windows_location(value):
    path = PureWindowsPath(value)
    if path.drive.casefold() == "c:" and path.root and ".." not in path.parts[1:]:
        return Path(*path.parts[1:])
    return None


def uninstall_locations(raw):
    """Extract locations from Wine uninstall sections without interpreting registry commands."""
    values = {}
    in_record = False
    for line in chain(raw.splitlines(), ("[end]",)):
        if line.startswith("["):
            if in_record and values:
                for key in ("installlocation", "inno setup: app path"):
                    path = windows_location(values.get(key, ""))
                    if path is not None:
                        yield path, None, values.get("displayname", "")
                        break
                else:
                    for key in ("displayicon", "uninstallstring", "quietuninstallstring"):
                        match = REG_PATH.search(values.get(key, ""))
                        if match:
                            path = windows_location(match[0])
                            if path is not None:
                                yield path.parent, path, values.get("displayname", "")
                                break
            section = line[1:].split("]", 1)[0].replace("\\\\", "\\")
            in_record = bool(REG_UNINSTALL.search(section))
            values = {}
        elif in_record:
            match = REG_VALUE.match(line)
            if match:
                values[match[1].casefold()] = re.sub(r'\\(["\\])', r"\1", match[2])


def path_parts(path):
    return tuple(part.casefold() for part in path.parts)


def cache_context(parts):
    if parts[:2] in {("programdata", "package cache"), ("windows", "installer"),
                    ("windows", "temp")}:
        return True
    return (len(parts) >= 5 and parts[0] == "users" and parts[2] == "appdata"
            and parts[4] in CACHE_FOLDERS)


def runtime_context(parts):
    return bool(parts and (parts[0] in {"windows", "openxr", "vrclient"} or
                          len(parts) >= 2 and parts[0] in PROGRAM_FILES and parts[1] in RUNTIME_PRODUCTS or
                          parts[:2] == ("programdata", "microsoft")))


def net_framework(parts):
    return (len(parts) == 4 and parts[:2] == ("windows", "microsoft.net")
            and parts[2] in {"framework", "framework64"} and FRAMEWORK_VERSION.fullmatch(parts[3]))


def cache_installer(parts):
    filename = parts[-1]
    if not cache_context(parts):
        return False
    if CACHED_INSTALLER.fullmatch(filename) or SUPPORT_EXE.fullmatch(filename):
        return True
    if parts[:-1] == ("windows", "installer"):
        return bool(re.fullmatch(r"[a-f0-9]+[.](?:msi|msp|mst)", filename))
    return (parts[:2] == ("programdata", "package cache")
            and bool(re.fullmatch(r"vc_runtime(?:minimum|additional)_[\w-]+[.]msi", filename)))


def runtime_file(rel, tracked):
    parts = path_parts(rel)
    filename = parts[-1]
    if parts[:-1] in WINDOWS_CORE:
        if rel.suffix.casefold() == ".dll" or filename.endswith(".exe") and rel.stem.casefold() in WINDOWS_EXE:
            return True
    if net_framework(parts[:-1]) and (filename.endswith(".dll") or
                                       filename.endswith(".exe") and rel.stem.casefold() in FRAMEWORK_TOOLS):
        return True
    if len(parts) == 4 and parts[:2] == ("windows", "winsxs") and MSVC_ASSEMBLY.fullmatch(parts[2]):
        return bool(MSVC_DLL.fullmatch(filename))
    if len(parts) == 3 and parts[0] in PROGRAM_FILES and parts[1] == "steam":
        return filename in STEAM_STUB
    if parts[0] in {"vrclient", "openxr"} and filename in {
            "vrclient.dll", "vrclient_x64.dll", "wineopenxr64.json", "wineopenxr32.json"}:
        return True
    return rel in tracked and runtime_context(parts)


def user_directory(relative):
    """Select user-data reporting groups. These rules never skip a physical directory."""
    parts = path_parts(relative)
    if parts[0] == "users" and len(parts) >= 3:
        if parts[-1] in PROFILE_METADATA or len(parts) == 3 and parts[-1] in PROFILE_REGISTRY:
            return None
        if parts[2] != "appdata":
            return Path(*relative.parts[:min(3, len(parts) - 1)])
        if len(parts) >= 5:
            return Path(*relative.parts[:min(5, len(parts) - 1)])
        return relative.parent
    if parts[0] == "programdata" and len(parts) >= 2:
        return Path(*relative.parts[:min(2, len(parts) - 1)])
    for index, name in enumerate(parts[:-1], 1):
        if name in DATA_FOLDERS:
            return Path(*relative.parts[:index])
    return relative.parent if relative.suffix.casefold() in PERSONAL_SUFFIXES else None


def runtime_link(rel, tracked):
    parts = path_parts(rel)
    return (runtime_file(rel, tracked) or rel.suffix.casefold() in {".dll", ".so"} or
            parts[:-1] == ("windows", "fonts") and rel.suffix.casefold() in {".ttf", ".ttc", ".otf", ".fon"} or
            parts in {("documents and settings",), ("programdata", "application data")})


def read_evidence(parent, name, expected_mount):
    try:
        fd = os.open(name, READ_FILE, dir_fd=parent)
    except FileNotFoundError:
        return None, None
    with os.fdopen(fd, "rb") as stream:
        file_stat = os.fstat(stream.fileno())
        if not stat.S_ISREG(file_stat.st_mode) or mount_id(stream.fileno()) != expected_mount:
            raise Refusal(f"Unverified prefix evidence file {name}.")
        raw = stream.read(MAX_REGISTRY + 1)
        if len(raw) > MAX_REGISTRY or os.fstat(stream.fileno()).st_ctime_ns != file_stat.st_ctime_ns:
            raise Refusal(f"Prefix evidence file {name} is too large or changed during review.")
    return raw.decode("utf-8-sig", "surrogateescape"), file_stat


def tracked_runtime_files(raw):
    for line in raw.splitlines():
        # Proton records directories with a trailing slash. They do not
        # confer runtime status on the directory or any of its descendants.
        if not line.startswith("drive_c/") or line.endswith("/"):
            continue
        rel = Path(line.removeprefix("drive_c/"))
        if rel.parts and not rel.is_absolute() and ".." not in rel.parts and runtime_context(path_parts(rel)):
            yield rel


def group_unreal_installation(signals, programs, registered):
    """Match the bootstrap and platform builds only within one Unreal project."""
    for bootstrap in registered:
        root = bootstrap.parent
        if bootstrap.suffix.casefold() != ".exe" or bootstrap.stem.casefold() in {"", ".", ".."}:
            continue
        if f"Application executable {bootstrap}" not in signals.get(root, ()):
            continue
        project = root / bootstrap.stem
        builds = signals.get(project, ())
        # Preserve independent uninstall records, manifests and unrelated binaries.
        allowed = {f"application executable {project}/binaries/win64/{project.name}-{platform}-shipping.exe".casefold()
                   for platform in ("Win64", "Deck")}
        if not builds or not {line.casefold() for line in builds} <= allowed:
            continue
        signals[root].update(signals.pop(project))
        programs.pop(project, None)
        for folder in list(signals):
            relative = path_parts(folder)[len(root.parts):]
            if (root in folder.parents and len(relative) == 4 and
                    relative[:3] == ("engine", "extras", "redist") and
                    signals[folder] == {f"Application executable {folder}/UEPrereqSetup_x64.exe"}):
                signals[root].update(signals.pop(folder))
                programs.pop(folder, None)


def prefix_profile(path, mounted, shortcut_exes=()):
    drive = path / "pfx/drive_c"
    signals = defaultdict(set)
    programs = defaultdict(set)
    directories = {}
    issues = []
    fingerprints = []
    ambiguous = set()
    ancillary = set()
    user_files = []
    skipped_links = []
    tracked = set()
    launchers = set()
    count = 0

    def note(stat_result):
        return (stat_result.st_dev, stat_result.st_ino, stat_result.st_ctime_ns)

    def entries_in(fd):
        nonlocal count
        with os.scandir(fd) as entries:
            for entry in entries:
                count += 1
                if count > MAX_ENTRIES:
                    raise Refusal("Installation inspection entry limit reached.")
                yield entry

    def visit(fd, base, expected_mount):
        if len(base.parts) > MAX_DEPTH:
            raise Refusal(f"Installation inspection depth limit reached at {drive / base}.")
        key = path_parts(base)
        if key in directories:
            issues.append(f"Case-insensitive installation path collision at {drive / base}.")
        directories[key] = base
        fingerprints.append((base.as_posix(), note(os.fstat(fd))))
        for entry in entries_in(fd):
            rel = base / entry.name
            parts = path_parts(rel)
            try:
                # A Proton stub may mirror the two library indexes. Walk both
                # directories and protect any additional client content.
                steam_child = len(parts) >= 3 and parts[0] in PROGRAM_FILES and parts[1] == "steam"
                if steam_child and len(parts) > 3:
                    if (len(parts) == 4 and parts[2] in {"config", "steamapps"}
                            and parts[3] == "libraryfolders.vdf" and entry.is_file(follow_symlinks=False)):
                        fingerprints.append((rel.as_posix(), note(entry.stat(follow_symlinks=False))))
                        continue
                    launchers.add(rel)
                if entry.is_symlink():
                    if parts[0] == "users":
                        destination = Path(os.readlink(entry.name, dir_fd=fd))
                        target = Path(os.path.abspath(drive / base / destination))
                        scope = "within prefix" if path in target.parents or target == path else "outside prefix"
                        skipped_links.append(f"Skipped profile symlink {rel} ({scope}).")
                    elif not runtime_link(rel, tracked):
                        issues.append(f"Unverified installation symlink at {drive / rel}.")
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if parts[0] != "users" and LAUNCHER.search(entry.name):
                        launchers.add(rel)
                    if steam_child and len(parts) == 3 and parts[2] not in {"config", "steamapps"}:
                        launchers.add(rel)
                    child = os.open(entry.name, DIRECTORY, dir_fd=fd)
                    try:
                        if mount_id(child) != expected_mount:
                            issues.append(f"Unexpected installation mount at {drive / rel}.")
                        else:
                            visit(child, rel, expected_mount)
                    finally:
                        os.close(child)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    issues.append(f"Unexpected special file at {drive / rel}.")
                    continue
                filename = parts[-1]
                # Positive installation markers take precedence over
                # runtime or cache context and Proton's tracked file list.
                marker = MANIFEST.fullmatch(filename) or UNINSTALLER.fullmatch(filename)
                if not marker and runtime_file(rel, tracked):
                    continue
                if steam_child and len(parts) == 3:
                    launchers.add(rel)
                cached_tool = cache_installer(parts)
                group = user_directory(rel)
                st = None
                if group is not None and not cached_tool:
                    st = entry.stat(follow_symlinks=False)
                    user_files.append(UserFile(Path("pfx/drive_c") / rel, drive / group, st.st_size,
                                               st.st_blocks * 512, note(st)))
                root = base
                if MANIFEST.fullmatch(filename):
                    why = "Installation manifest"
                elif UNINSTALLER.fullmatch(filename) and not cached_tool:
                    why = "Independent uninstaller"
                elif filename.endswith(".exe") and not cached_tool and not SUPPORT_EXE.fullmatch(filename):
                    why = "Application executable"
                    root = anchor(base)
                    programs[root].add(program_family(rel))
                elif filename.endswith((".exe", ".msi", ".com", ".cmd", ".bat", ".dll")) and not cached_tool:
                    ancillary.add(rel)
                    continue
                else:
                    continue
                if LAUNCHER.search(filename) or any(LAUNCHER.search(part) for part in base.parts):
                    launchers.add(rel)
                signals[root].add(f"{why} {rel}")
                fingerprints.append((rel.as_posix(), note(st if st is not None else
                                                           entry.stat(follow_symlinks=False))))
            except OSError:
                issues.append(f"Installation entry is inaccessible at {drive / rel}.")

    def check_layout(fd, directories, files, parent):
        empty = True
        for entry in entries_in(fd):
            empty = False
            if entry.name in directories and entry.is_dir(follow_symlinks=False):
                continue
            if entry.name in files and entry.is_file(follow_symlinks=False):
                continue
            # Runtime lock and registry layout is precise enough that an
            # unexpected directory could contain an uninspected alternate drive.
            issues.append(f"Unverified prefix entry at {parent / entry.name}.")
        return empty

    if any(point == path or path in point.parents for point in mounted):
        return PrefixProfile("UNKNOWN", issues=("An unexpected mount point is in this prefix.",))
    empty = False
    try:
        with directory(path) as prefix_fd:
            expected_mount = mount_id(prefix_fd)
            empty = check_layout(prefix_fd, {"pfx", "gstreamer-1.0"},
                                 {"version", "tracked_files", "pfx.lock", "config_info"}, path)
            try:
                gstreamer = os.open("gstreamer-1.0", DIRECTORY, dir_fd=prefix_fd)
            except FileNotFoundError:
                pass
            else:
                try:
                    if mount_id(gstreamer) != expected_mount:
                        raise Refusal("Unexpected mount at gstreamer-1.0.")
                    for entry in entries_in(gstreamer):
                        if not (re.fullmatch(r"registry[.][\w.-]+[.]bin", entry.name) and
                                entry.is_file(follow_symlinks=False)):
                            issues.append(f"Unverified prefix entry at {path / 'gstreamer-1.0' / entry.name}.")
                finally:
                    os.close(gstreamer)
            raw, st = read_evidence(prefix_fd, "tracked_files", expected_mount)
            if raw is not None:
                tracked.update(tracked_runtime_files(raw))
                fingerprints.append(("tracked_files", note(st)))
            try:
                pfx = os.open("pfx", DIRECTORY, dir_fd=prefix_fd)
            except FileNotFoundError:
                if shortcut_exes:
                    issues.append("A shortcut has an executable but the Proton layout is missing.")
            else:
                try:
                    if mount_id(pfx) != expected_mount:
                        raise Refusal("Unexpected mount at pfx.")
                    fingerprints.append(("pfx", note(os.fstat(pfx))))
                    check_layout(pfx, {"drive_c", "dosdevices"},
                                 {"system.reg", "system.reg.old", "user.reg", "userdef.reg", ".update-timestamp",
                                  "creation_sync_guard"}, path / "pfx")
                    try:
                        dosdevices = os.open("dosdevices", DIRECTORY, dir_fd=pfx)
                    except FileNotFoundError:
                        pass
                    else:
                        try:
                            if mount_id(dosdevices) != expected_mount:
                                raise Refusal("Unexpected mount at dosdevices.")
                            if any(not entry.is_symlink() for entry in entries_in(dosdevices)):
                                issues.append("Physical data in dosdevices could not be verified.")
                        finally:
                            os.close(dosdevices)
                    dc = os.open("drive_c", DIRECTORY, dir_fd=pfx)
                    try:
                        if mount_id(dc) != expected_mount:
                            raise Refusal("Unexpected mount at drive_c.")
                        visit(dc, Path(), expected_mount)
                    finally:
                        os.close(dc)
                    for name in ("system.reg", "user.reg", "userdef.reg"):
                        raw, st = read_evidence(pfx, name, expected_mount)
                        if raw is None:
                            continue
                        fingerprints.append((name, note(st)))
                        for target, executable, title in uninstall_locations(raw):
                            if MICROSOFT_RUNTIME.search(title) and net_framework(path_parts(target)):
                                continue
                            if executable is not None:
                                if path_parts(executable.parent) in WINDOWS_CORE and executable.name.casefold() in {
                                        "msiexec.exe", "rundll32.exe", "regsvr32.exe"}:
                                    continue  # These uninstall frontends reveal no installation location.
                                if (cache_context(path_parts(executable)) and MICROSOFT_RUNTIME.search(title)
                                        and SUPPORT_EXE.fullmatch(executable.name)):
                                    continue
                            actual = directories.get(path_parts(target))
                            if actual is None:
                                ambiguous.add(f"Wine uninstall record in {name} names an unverified location "
                                              f"{drive / target}.")
                            else:
                                signals[actual].add(f"Windows uninstall registry record in {name}")
                finally:
                    os.close(pfx)
    except (OSError, Refusal) as exc:
        issues.append(f"Could not complete installation inspection at {drive}. {exc}")

    registered = []
    for exe in shortcut_exes:
        if drive not in exe.parents:
            continue
        rel = exe.relative_to(drive)
        if directories.get(path_parts(rel.parent)) != rel.parent:
            issues.append(f"Shortcut executable is outside inspected installation directories at {exe}.")
            continue
        registered.append(rel)
        signals[anchor(rel.parent)].add(f"Registered shortcut executable {rel}")

    group_unreal_installation(signals, programs, registered)
    for rel in sorted(ancillary):
        if not any(root in signals for root in rel.parents):
            ambiguous.add(f"Additional application files lack an identified installation at {drive / rel.parent}.")
    for root, families in programs.items():
        if len(families) > 1:
            ambiguous.add(f"Distinct application binaries share the installation directory {drive / root}.")
    for root in signals:
        parts = path_parts(root)
        if (not parts or len(parts) == 1 and parts[0] in PROGRAM_FILES | {"programdata", "users"} or
                parts[:1] == ("users",) and (len(parts) == 2 or
                                             len(parts) == 3 and parts[2] in PROFILE_COLLECTIONS)):
            ambiguous.add(f"Application evidence at {drive / root} has no isolated installation directory.")

    def is_user_data(item):
        rel = item.relative.relative_to("pfx/drive_c")
        if rel.suffix.casefold() in PERSONAL_SUFFIXES:
            return True
        for root in rel.parents:
            if root in signals:
                return any(part in DATA_FOLDERS for part in path_parts(rel.relative_to(root))[:-1])
        return True

    installations = tuple(Installation(drive / root, tuple(sorted(evidence)[:12]) +
                                       ((f"{len(evidence) - 12} more evidence entries in this directory.",)
                                        if len(evidence) > 12 else ()))
                          for root, evidence in sorted(signals.items()))
    if issues:
        ownership = "UNKNOWN"
    elif launchers:
        ownership = "SHARED_LAUNCHER"
    elif len(installations) > 1:
        ownership = "MULTIPLE_INSTALLATIONS"
    elif ambiguous:
        ownership = "POSSIBLY_SHARED"
    elif installations:
        ownership = "CONFIRMED_SINGLE_INSTALLATION"
    else:
        ownership = "RUNTIME_ONLY"
    if launchers:
        ambiguous.update(f"Launcher evidence at {drive / rel}" for rel in sorted(launchers)[:12])
    return PrefixProfile(ownership, installations, tuple(sorted(set(issues) | ambiguous)),
                         tuple(sorted(fingerprints)), empty,
                         tuple(sorted((item for item in user_files if is_user_data(item)),
                                      key=lambda item: item.relative)), tuple(sorted(skipped_links)))
