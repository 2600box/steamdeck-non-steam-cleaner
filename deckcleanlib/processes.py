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
