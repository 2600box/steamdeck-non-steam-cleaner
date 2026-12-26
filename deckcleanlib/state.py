"""Private, atomic state and an operation journal."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile

from .fs import READ_FILE, Refusal, directory, private_path


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def xdg(variable, fallback):
    value = os.environ.get(variable, "")
    path = Path(value)
    return path if path.is_absolute() else Path.home() / fallback


def atomic_json(path, data):
    fd, temp = tempfile.mkstemp(prefix=".deckclean-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        with directory(path.parent) as parent:
            os.fsync(parent)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def read_json(path):
    fd = os.open(path, READ_FILE)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Refusal(f"Invalid private state file: {path}")
        return json.load(stream)


def history_key(game):
    shortcut = game.shortcut
    return json.dumps([str(shortcut.root), shortcut.account, shortcut.appid,
                       shortcut.title, str(game.exe)])


def manifest_key(manifest):
    return json.dumps([str(manifest.library), manifest.appid])


class State:
    def __init__(self, path=None):
        self.path = path or xdg("XDG_STATE_HOME", ".local/state") / "deckclean"

    @contextmanager
    def lock(self, name="operations"):
        private_path(self.path)
        with directory(self.path) as parent:
            fd = os.open(name + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise Refusal("Invalid state lock.")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise Refusal("Another deckclean operation holds the lock.") from exc
                yield
            finally:
                os.close(fd)

    def history(self):
        try:
            with directory(self.path):
                data = read_json(self.path / "inventory.json")
            if data.get("schema_version") != 1 or not isinstance(data.get("records"), dict):
                raise ValueError("Invalid inventory format")
            return data
        except FileNotFoundError:
            return {"schema_version": 1, "last_successful_scan": None, "records": {}}

    def update(self, inventory):
        if not inventory.steam.complete:
            return
        with self.lock("inventory"):
            data = self.history()
            now = timestamp()
            baseline = bool(data.get("catalogue_baseline"))
            for game in inventory.games:
                row = inventory.shortcut_identifiers(game)
                key = history_key(game)
                row.update(executable=str(game.exe) if game.exe else None, last_seen=now,
                           storage=sorted(str(s.path) for s in game.links),
                           associations=[{"path": str(s.path), "kind": s.kind, "evidence": ev}
                                         for s, ev in game.links.items()],
                           expected_launch_prefixes=[
                               str(lib / "steamapps/compatdata" / str(game.shortcut.appid))
                               for lib in inventory.steam.libraries
                           ])
                previous = data["records"].get(key, {})
                row["first_seen"] = previous.get("first_seen", now)
                row["seen_after_baseline"] = previous.get("seen_after_baseline", baseline and not previous)
                row["storage"] = sorted(set(previous.get("storage", ())) | set(row["storage"]))
                data["records"][key] = row
            steam = data.setdefault("steam_records", {})
            for manifest in inventory.steam.manifests:
                steam.setdefault(manifest_key(manifest), {"first_seen": now, "seen_after_baseline": baseline})
            data["catalogue_baseline"] = True
            data["last_successful_scan"] = now
            atomic_json(self.path / "inventory.json", data)
            inventory.history = data

    def clear(self):
        with self.lock("inventory"):
            try:
                (self.path / "inventory.json").unlink()
            except FileNotFoundError:
                pass

    def journal(self, identifier, data):
        folder = private_path(self.path / "journal")
        atomic_json(folder / f"{identifier}.json", data)
