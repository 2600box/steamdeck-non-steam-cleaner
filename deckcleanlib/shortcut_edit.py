# deckcleanlib/shortcut_edit.py
"""Offline, single-record edits of Steam's binary shortcut database."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import stat

from . import vdf
from .fs import READ_FILE, Refusal, directory, inode, mount_id, private_path
from .steam import appid


def require_steam_closed(proc=Path("/proc")):
    """Steam caches shortcuts and may overwrite edits when it exits."""
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            if entry.stat().st_uid != os.geteuid():
                continue
            comm = (entry / "comm").read_text(errors="replace").strip()
            command = (entry / "cmdline").read_bytes().split(b"\0", 1)[0]
            names = {comm.casefold(), os.path.basename(os.fsdecode(command)).casefold()}
            if names & {"steam", "steam.sh", "steamwebhelper", "steam.exe"}:
                raise Refusal("Exit Steam completely in Desktop Mode before removing a shortcut. "
                              "Keep Steam closed, refresh with F5 and review again.")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError as exc:
            raise Refusal("Cannot verify that Steam is closed.") from exc


def without_shortcut(raw, shortcut):
    """Preserve each surviving record verbatim, including unknown fields and tags."""
    rows = vdf.shortcuts(raw)
    target = rows.get(shortcut.slot)
    if (not isinstance(target, dict) or appid(target.get("appid")) != shortcut.appid or
            target.get("appname") != shortcut.title or target.get("exe") != shortcut.exe):
        raise Refusal("Shortcut identity changed. Refresh the library.")
    reader = vdf.BinaryReader(raw)
    reader.take(1)
    reader.string()
    output = bytearray(raw[:reader.pos])
    kept = {}
    for slot, row in rows.items():
        if (reader.take(1) != b"\0" or reader.string() != slot or
                not slot.isascii() or not slot.isdecimal()):
            raise Refusal("Unexpected Steam shortcut layout.")
        start = reader.pos
        reader.object(depth=2)
        if slot != shortcut.slot:
            key = str(len(kept))
            output.extend(b"\0" + key.encode("ascii") + b"\0")
            output.extend(raw[start:reader.pos])
            kept[key] = row
    output.extend(raw[reader.pos:])
    result = bytes(output)
    if vdf.shortcuts(result) != kept or len(kept) != len(rows) - 1:
        raise Refusal("Could not verify the updated shortcut database.")
    return result


def read_database(parent, name, evidence):
    with os.fdopen(os.open(name, READ_FILE, dir_fd=parent), "rb") as stream:
        st = os.fstat(stream.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
                or mount_id(stream.fileno()) != mount_id(parent)):
            raise Refusal("Expected a single, owned shortcuts.vdf on its original mount.")
        raw = stream.read((64 << 20) + 1)
        after = os.fstat(stream.fileno())
        stamp = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        if (len(raw) > 64 << 20 or (stamp, hashlib.sha256(raw).digest()) != evidence or
                st.st_ctime_ns != after.st_ctime_ns or
                not os.path.samestat(after, os.stat(name, dir_fd=parent, follow_symlinks=False))):
            raise Refusal("Shortcut database changed. Refresh the library.")
        return raw


def write_verified(parent, name, payload):
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=parent), "w+b") as stream:
        identity = inode(os.fstat(stream.fileno()))
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            if stream.read(len(payload) + 1) != payload:
                raise Refusal("Shortcut database write failed verification.")
            return identity
        except BaseException:
            if inode(os.stat(name, dir_fd=parent, follow_symlinks=False)) == identity:
                os.unlink(name, dir_fd=parent)
            raise


@dataclass(frozen=True)
class ShortcutEdit:
    path: Path
    parent_id: tuple
    evidence: tuple
    original: bytes = field(repr=False)
    updated: bytes = field(repr=False)

    @classmethod
    def review(cls, inventory, game):
        steam = inventory.steam
        shortcut = game.shortcut
        if not steam.complete or shortcut not in steam.shortcuts or shortcut.appid in inventory.manifest_ids:
            raise Refusal("A verified non-Steam shortcut is required.")
        path = shortcut.root / "userdata" / shortcut.account / "config/shortcuts.vdf"
        evidence = steam.evidence.get(path)
        if not evidence:
            raise Refusal("Missing shortcut database evidence.")
        require_steam_closed()
        with directory(path.parent) as parent:
            raw = read_database(parent, path.name, evidence)
            return cls(path, inode(os.fstat(parent)), evidence, raw, without_shortcut(raw, shortcut))

    def check(self):
        require_steam_closed()
        with directory(self.path.parent) as parent:
            if inode(os.fstat(parent)) != self.parent_id:
                raise Refusal("Steam configuration directory changed.")
            read_database(parent, self.path.name, self.evidence)

    def prepare(self, state, identifier):
        self.check()
        folder = private_path(state.path / "shortcut-backups")
        name = identifier + ".vdf"
        with directory(folder) as parent:
            write_verified(parent, name, self.original)
            os.fsync(parent)
        return folder / name

    @contextmanager
    def stage(self, identifier):
        # Reserve and verify the replacement before any game files are moved.
        with directory(self.path.parent) as parent:
            if inode(os.fstat(parent)) != self.parent_id:
                raise Refusal("Steam configuration directory changed.")
            temp = f".deckclean-{identifier}.tmp"
            written = write_verified(parent, temp, self.updated)

            def commit():
                with os.fdopen(os.open(temp, READ_FILE, dir_fd=parent), "rb") as stream:
                    if (inode(os.fstat(stream.fileno())) != written or
                            stream.read(len(self.updated) + 1) != self.updated):
                        raise Refusal("Staged shortcut file changed.")
                self.check()
                os.replace(temp, self.path.name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)

            try:
                yield commit
            finally:
                try:
                    if inode(os.stat(temp, dir_fd=parent, follow_symlinks=False)) == written:
                        os.unlink(temp, dir_fd=parent)
                except FileNotFoundError:
                    pass
