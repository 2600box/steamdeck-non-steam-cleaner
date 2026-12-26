# deckcleanlib/processes.py
"""Read same-user process state without invoking game or shell commands."""
from dataclasses import dataclass
import os
from pathlib import Path
import re

from .inventory import inside, real
from .steam import storage_id


@dataclass
class Process:
    pid: int
    ids: set
    paths: set
    names: set


def _identity(status):
    name = re.search(rb"^Name:\t([^\n]+)", status, re.M)
    parent = re.search(rb"^PPid:\s+(\d+)", status, re.M)
    return (os.fsdecode(name[1]) if name else "", int(parent[1]) if parent else 0)


def process_label(pid, proc=Path("/proc")):
    """Best-effort display only. Never expose arguments or environment values."""
    try:
        name, parent = _identity((proc / str(pid) / "status").read_bytes())
    except OSError:
        return f"{pid}  (unavailable)"
    try:
        manager, _ = _identity((proc / str(parent) / "status").read_bytes())
    except OSError:
        manager = ""
    parent_label = f"{parent} {manager}".rstrip()
    return f"{pid}  {name or '?'}  (parent {parent_label})"


def _session_helper(entry, status, argv):
    """Recognise restricted session services only when their role is corroborated."""
    if not argv or any(re.search(r"(?i)compatdata|shadercache|wineprefix|steam_compat_|"
                                 r"steamappid|steamgameid|\.exe\b|[/\\]pfx[/\\]|"
                                 r"\b(?:wine64|wine|wineserver|proton)\b", arg) for arg in argv):
        return False
    name, parent = _identity(status)
    program = os.path.basename(argv[0])
    if name == "systemd":
        return parent == 1 and program == "systemd" and "--user" in argv
    if not parent:
        return False
    try:
        owner = (entry.parent / str(parent) / "status").read_bytes()
    except OSError:
        return False
    manager, grandparent = _identity(owner)
    if name in ("(sd-pam)", "gamescope-wl", "gamescope"):
        return (manager == "systemd" and grandparent == 1 and
                (name == "(sd-pam)" or program in ("gamescope", "gamescope-wl")))
    if name in ("sshd", "sshd-session"):
        return (manager in ("sshd", "sshd-session") and
                re.search(rb"^Uid:\s+0\b", owner, re.M) is not None and
                argv[0].startswith(("sshd: ", "sshd-session: ")))
    if name == "fusermount3" and program == name:
        return (manager in ("xdg-document-po", "gvfsd-fuse") or
                ("-o" in argv and "--" in argv and argv[-1].startswith("/")))
    # Decky sets each worker's title to "Plugin (/.../plugins/.../main.py)".
    # Never treat arbitrary children of a plugin as background services.
    if manager in ("Decky Loader", "PluginLoader") and name:
        title, _, script = argv[0].partition(" (")
        return (os.fsencode(title)[:15] == os.fsencode(name) and script.startswith("/") and
                "/plugins/" in script and script.endswith("/main.py)"))
    return False


def snapshot(proc=Path("/proc")):
    processes = []
    uncertain = []
    for entry in proc.iterdir():
        if not entry.name.isascii() or not entry.name.isdecimal() or entry.name == str(os.getpid()):
            continue
        try:
            status = (entry / "status").read_bytes()
            uid = re.search(rb"^Uid:\s+(\d+)", status, re.M)
            if not uid or int(uid[1]) != os.geteuid():
                continue
            cmdline = (entry / "cmdline").read_bytes()
            if not cmdline:
                continue
            values = [os.fsdecode(arg) for arg in cmdline.split(b"\0") if arg]
            identifiers = set()
            try:
                environment = (entry / "environ").read_bytes()
            except PermissionError:
                # Only the missing environment can be excused. Keep all readable
                # evidence in the normal path, executable and AppID checks.
                if not _session_helper(entry, status, values):
                    uncertain.append(int(entry.name))
                environment = b""
            for record in environment.split(b"\0"):
                key, _, raw = record.partition(b"=")
                if key in (b"SteamAppId", b"SteamGameId", b"STEAM_COMPAT_APP_ID"):
                    try:
                        identifiers.add(storage_id(os.fsdecode(raw)))
                    except ValueError:
                        pass
                elif key in (b"WINEPREFIX", b"STEAM_COMPAT_DATA_PATH", b"STEAM_COMPAT_INSTALL_PATH"):
                    values.append(os.fsdecode(raw))
            for link in ("cwd", "exe"):
                try:
                    values.append(os.readlink(entry / link).removesuffix(" (deleted)"))
                except (FileNotFoundError, PermissionError):
                    continue
            values += [arg.partition("=")[2] for arg in values if "=" in arg]
            paths = set()
            names = set()
            for value in values:
                arg = value.strip('"')
                if arg.startswith("/"):
                    paths.add(real(Path(arg)))
                else:
                    names.add(re.split(r"[/\\]", arg)[-1].casefold())
            processes.append(Process(int(entry.name), identifiers, paths, names))
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            if entry.exists():
                # With hidepid, entries of other users may be unreadable.
                # Same-user status necessarily needs to be verifiable.
                try:
                    if entry.stat().st_uid == os.geteuid():
                        uncertain.append(int(entry.name))
                except OSError:
                    pass
    return processes, sorted(set(uncertain))


def match(processes, paths, identifiers, executable=None):
    targets = {real(path) for path in paths}
    exe = real(executable) if executable else None
    return sorted(process.pid for process in processes
                  if process.ids & identifiers or exe in process.paths or
                  exe and exe.name.casefold() in process.names or
                  any(inside(path, target) for path in process.paths for target in targets))


def running(paths, identifiers, executable=None, proc=Path("/proc")):
    processes, uncertain = snapshot(proc)
    return match(processes, paths, identifiers, executable), uncertain


def storage_processes(processes, storage):
    """Index same-user processes against all entries with one pass over /proc."""
    by_path = {item.path: item for item in storage}
    by_id = {}
    for item in storage:
        by_id.setdefault(item.appid, []).append(item)
    hits = {}
    for process in processes:
        for identifier in process.ids:
            for item in by_id.get(identifier, ()):
                hits.setdefault(item, set()).add(process.pid)
        for path in process.paths:
            for ancestor in (path, *path.parents):
                item = by_path.get(ancestor)
                if item is not None:
                    hits.setdefault(item, set()).add(process.pid)
                    for related in by_id[item.appid]:
                        if related.kind == "shader":
                            hits.setdefault(related, set()).add(process.pid)
    return hits
