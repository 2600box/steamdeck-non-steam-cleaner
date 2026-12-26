"""Bounded, read-only Windows installation evidence within one Proton prefix."""
from collections import defaultdict
from dataclasses import dataclass
from itertools import chain
import os
from pathlib import Path, PureWindowsPath
import re
import stat

from .fs import DIRECTORY, READ_FILE, Refusal, directory, mount_id

# Only skip known runtime directories at their expected locations.
DRIVE_RUNTIME = {"windows", "$recycle.bin", "system volume information", "openxr", "vrclient"}
PROGRAM_FILES = {"program files", "program files (x86)"}
PROGRAM_RUNTIME = {"common files", "internet explorer", "windows media player", "windows nt",
                   "windows defender", "microsoft.net", "openxr", "vrclient"}
STEAM_STUB = {"steam.exe", "steamclient.dll", "steamclient64.dll", "steamservice.exe",
              "gameoverlayrenderer.dll", "gameoverlayrenderer64.dll"}
USER_CACHE = {"temp", "cache", "caches", "code cache", "gpucache", "crashdumps", "packages", "microsoft"}
COMPONENT = re.compile(
    r"^(?:bin(?:32|64)?|binaries|x86|x64|x86_64|amd64|i[36]86|32[- ]?bit|64[- ]?bit|"
    r"(?:win|windows)[-_ ]?(?:32|64|x86|x64)?|server|dedicated[-_ ]?server|"
    r"redist(?:ributables)?|_commonredist|prerequisites|directx|vcredist)$", re.I)
BUNDLED = {"_commonredist", "redist", "redistributables", "prerequisites", "directx", "vcredist"}
SUPPORT_EXE = re.compile(
    r"^(?:crash(?:pad|report(?:er|client)?|handler|sender)(?:[-_ ].*)?|"
    r"(?:ue4|ue5)[-_ ]?prereq.*|(?:vc|vcredist|vc_redist)[-_. ].*|vcredist(?:32|64)?|"
    r"dxsetup|dsetup|directx(?:_jun\d+_redist)?|dotnet[-_].*|xnafx.*|"
    r"unitycrashhandler(?:32|64)?|easyanticheat(?:[-_ ].*)?|"
    r"(?:install_|uninstall_)?battleye|beservice(?:_x64)?|belauncher|"
    r"eosoverlayrenderer.*|epiconlineservicesinstaller|"
    r".*(?:config(?:uration)?|crashreporter)|"
    r"(?:config|configure|configuration|settings|setup|launcher|dedicatedserver)(?:[-_ ].*)?|"
    r"(?:.*[-_ ])(?:config|configuration|settings|launcher|crashreporter|server))\.exe$", re.I)
VARIANT = re.compile(r"(?:[-_ ]?win(?:dows)?[-_ ]?(?:32|64|x86|x64)|[-_ ]?x(?:86|64)|"
                     r"[-_ ](?:32|64|shipping|server|dedicatedserver)|[-_ ]?launcher|(?<=[a-z])(?:32|64))$", re.I)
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
class PrefixProfile:
    ownership: str
    installations: tuple = ()
    issues: tuple = ()
    fingerprint: tuple = ()
    empty: bool = False

    def details(self):
        return {"ownership": self.ownership,
                "installations": [{"path": str(item.path), "evidence": list(item.evidence)}
                                  for item in self.installations],
                "issues": list(self.issues)}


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
                        yield path
                        break
                else:
                    for key in ("displayicon", "uninstallstring", "quietuninstallstring"):
                        match = REG_PATH.search(values.get(key, ""))
                        if match:
                            path = windows_location(match[0])
                            if path is not None:
                                yield path.parent
                                break
            section = line[1:].split("]", 1)[0].replace("\\\\", "\\")
            in_record = bool(REG_UNINSTALL.search(section))
            values = {}
        elif in_record:
            match = REG_VALUE.match(line)
            if match:
                values[match[1].casefold()] = re.sub(r'\\(["\\])', r"\1", match[2])


def ignored(path):
    parts = tuple(part.casefold() for part in path.parts)
    if len(parts) == 1:
        return parts[0] in DRIVE_RUNTIME
    if len(parts) == 2:
        if parts[0] in PROGRAM_FILES:
            return parts[1] in PROGRAM_RUNTIME
        if parts[0] == "programdata":
            return parts[1] in {"microsoft", "package cache"}
        if parts[0] == "users":
            return parts[1] in {"public", "default", "default user", "all users"}
    # Wine redirects the other profile folders to user data. AppData can
    # contain per-user applications as well as configuration and saves.
    if parts[0] == "users":
        return len(parts) == 3 and parts[2] != "appdata" or (
            len(parts) == 5 and parts[2] == "appdata" and parts[4] in USER_CACHE)
    return False


def prefix_profile(path, mounted, shortcut_exes=()):
    drive = path / "pfx/drive_c"
    signals = defaultdict(set)
    programs = defaultdict(set)
    directories = {}
    issues = []
    fingerprints = []
    ambiguous = set()
    ancillary = set()
    launcher = False
    count = 0

    def note(stat_result):
        return (stat_result.st_dev, stat_result.st_ino, stat_result.st_ctime_ns)

    def visit(fd, base, expected_mount):
        nonlocal count, launcher
        if len(base.parts) > MAX_DEPTH:
            raise Refusal(f"Installation inspection depth limit reached at {drive / base}.")
        directories[tuple(part.casefold() for part in base.parts)] = base
        fingerprints.append((base.as_posix(), note(os.fstat(fd))))
        with os.scandir(fd) as entries:
            for entry in entries:
                count += 1
                if count > MAX_ENTRIES:
                    raise Refusal("Installation inspection entry limit reached.")
                rel = base / entry.name
                if ignored(rel):
                    continue
                try:
                    if entry.is_symlink():
                        # Proton can symlink its Steam stub files. Avoid
                        # traversing even a symlink with a familiar name.
                        if (len(base.parts) == 2 and base.parts[0].casefold() in PROGRAM_FILES
                                and base.name.casefold() == "steam" and entry.name.casefold() in STEAM_STUB):
                            continue
                        if rel.suffix.casefold() not in {".dll", ".so"}:
                            issues.append(f"Unverified installation symlink at {drive / rel}.")
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        launcher |= bool(LAUNCHER.search(entry.name))
                        if len(rel.parts) >= 3 and rel.parts[0].casefold() in PROGRAM_FILES and (
                                rel.parts[1].casefold() == "steam"):
                            launcher = True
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
                    filename = entry.name.casefold()
                    if (len(base.parts) == 2 and base.parts[0].casefold() in PROGRAM_FILES
                            and base.name.casefold() == "steam"):
                        if filename in STEAM_STUB:
                            continue
                        launcher = True
                    if LAUNCHER.search(entry.name) and filename.endswith(".exe"):
                        launcher = True
                    bundled = any(part.casefold() in BUNDLED for part in base.parts)
                    root = base
                    if MANIFEST.fullmatch(filename):
                        why = "Installation manifest"
                    elif bundled and (UNINSTALLER.fullmatch(filename) or SUPPORT_EXE.fullmatch(filename)
                                      or filename.endswith(".dll")):
                        continue
                    elif UNINSTALLER.fullmatch(filename):
                        why = "Independent uninstaller"
                    elif filename.endswith(".exe") and not SUPPORT_EXE.fullmatch(filename):
                        why = "Application executable"
                        root = anchor(base)
                        programs[root].add(program_family(rel))
                    elif filename.endswith((".exe", ".msi", ".com", ".cmd", ".bat", ".dll")):
                        ancillary.add(rel)
                        continue
                    else:
                        continue
                    if any(LAUNCHER.search(part) for part in base.parts):
                        launcher = True
                    signals[root].add(f"{why} {rel}")
                    fingerprints.append((rel.as_posix(), note(entry.stat(follow_symlinks=False))))
                except OSError:
                    issues.append(f"Installation entry is inaccessible at {drive / rel}.")

    if any(point == path or path in point.parents for point in mounted):
        return PrefixProfile("UNKNOWN", issues=("An unexpected mount point is in this prefix.",))
    empty = False
    try:
        with directory(path) as prefix_fd:
            expected_mount = mount_id(prefix_fd)
            with os.scandir(prefix_fd) as contents:
                names = set()
                for entry in contents:
                    names.add(entry.name)
                    if len(names) > MAX_ENTRIES:
                        raise Refusal("Prefix layout exceeds the inspection entry limit.")
            empty = not names
            if "pfx" not in names:
                if names - {"version", "tracked_files", "pfx.lock", "config_info"}:
                    return PrefixProfile("UNKNOWN", issues=("Prefix has files but no verified Proton layout.",))
                return PrefixProfile("RUNTIME_ONLY", empty=empty)
            pfx = os.open("pfx", DIRECTORY, dir_fd=prefix_fd)
            try:
                if mount_id(pfx) != expected_mount:
                    raise Refusal("Unexpected mount at pfx.")
                dc = os.open("drive_c", DIRECTORY, dir_fd=pfx)
                try:
                    if mount_id(dc) != expected_mount:
                        raise Refusal("Unexpected mount at drive_c.")
                    visit(dc, Path(), expected_mount)
                finally:
                    os.close(dc)
                for name in ("system.reg", "user.reg", "userdef.reg"):
                    try:
                        fd = os.open(name, READ_FILE, dir_fd=pfx)
                    except FileNotFoundError:
                        continue
                    with os.fdopen(fd, "rb") as stream:
                        before = os.fstat(stream.fileno())
                        if not stat.S_ISREG(before.st_mode) or mount_id(stream.fileno()) != expected_mount:
                            raise Refusal(f"Unverified Wine registry file {name}.")
                        raw = stream.read(MAX_REGISTRY + 1)
                        if len(raw) > MAX_REGISTRY or note(os.fstat(stream.fileno())) != note(before):
                            raise Refusal(f"Wine registry file {name} is too large or changed during review.")
                        fingerprints.append((name, note(before)))
                    for target in uninstall_locations(raw.decode("utf-8-sig", "surrogateescape")):
                        actual = directories.get(tuple(part.casefold() for part in target.parts))
                        candidate = actual if actual is not None else target
                        if any(ignored(parent) for parent in (candidate, *candidate.parents) if parent.parts):
                            continue
                        if actual is None:
                            ambiguous.add(f"Wine uninstall record in {name} names an unverified location {drive / target}.")
                            continue
                        signals[actual].add(f"Windows uninstall registry record in {name}")
            finally:
                os.close(pfx)
    except (OSError, Refusal) as exc:
        issues.append(f"Could not complete installation inspection at {drive}. {exc}")

    for exe in shortcut_exes:
        if drive not in exe.parents:
            continue
        rel = exe.relative_to(drive)
        if any(ignored(part) for part in (rel, *rel.parents) if part.parts):
            continue
        base = anchor(rel.parent)
        signals[base].add(f"Registered shortcut executable {rel}")

    for rel in sorted(ancillary):
        if not any(root in signals for root in rel.parents):
            ambiguous.add(f"Additional application files lack an identified installation at {drive / rel.parent}.")
    for root, families in programs.items():
        if len(families) > 1:
            ambiguous.add(f"Distinct application binaries share the installation directory {drive / root}.")
    if Path() in signals:
        ambiguous.add("Application evidence at the root of C: has no isolated installation directory.")

    installations = tuple(Installation(drive / root, tuple(sorted(evidence)[:12]) +
                                       ((f"{len(evidence) - 12} more evidence entries in this directory.",)
                                        if len(evidence) > 12 else ()))
                          for root, evidence in sorted(signals.items()))
    if launcher:
        ownership = "SHARED_LAUNCHER"
    elif issues:
        ownership = "UNKNOWN"
    elif len(installations) > 1:
        ownership = "MULTIPLE_INSTALLATIONS"
    elif ambiguous:
        ownership = "POSSIBLY_SHARED"
    elif installations:
        ownership = "CONFIRMED_SINGLE_INSTALLATION"
    else:
        ownership = "RUNTIME_ONLY"
    return PrefixProfile(ownership, installations, tuple(sorted(set(issues) | ambiguous)),
                         tuple(sorted(fingerprints)), empty)
