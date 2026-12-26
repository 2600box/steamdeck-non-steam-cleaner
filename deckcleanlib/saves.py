"""Heuristic save discovery, verified backups and exclusive restoration."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import uuid

from .fs import (DIRECTORY, READ_FILE, Refusal, check_private, directory, inode,
                 mount_id, private_path)
from .inventory import inside
from .state import atomic_json, read_json, timestamp, xdg
from .steam import directory_id

SAVE_FOLDERS = {"save", "saves", "saved", "savegame", "savegames", "saved games",
                "savedgames", "userdata", "profiles", "config"}
SAVE_SUFFIXES = {".sav", ".save", ".savegame", ".sgm", ".srm", ".ess", ".fos", ".sl2", ".sl3"}
CONFIG_SUFFIXES = {".bak", ".cfg", ".ini", ".profile"}
DRIVE = Path("pfx/drive_c")
REGISTRY = {Path("pfx") / name for name in ("user.reg", "userdef.reg", "system.reg", "system.reg.old")}
DATA_SUFFIXES = {".dat", ".bin", ".db", ".sqlite", ".sqlite3", ".json", ".xml", ".txt"}
PROFILE_DATA = {"documents", "my documents", "saved games", "appdata"}
MAX_INFERRED_FILE = 16 << 20
MAX_SAVE_FILE = 128 << 20


def likely_file(relative, size):
    if relative in REGISTRY:
        return True
    if not inside(relative, DRIVE):
        return False
    parts = tuple(part.casefold() for part in relative.relative_to(DRIVE).parts)
    if not parts or parts[0] == "windows":
        return False
    suffix = relative.suffix.casefold()
    if suffix in SAVE_SUFFIXES:
        return size <= MAX_SAVE_FILE
    if size > MAX_INFERRED_FILE:
        return False
    if suffix in CONFIG_SUFFIXES:
        return True
    if any(part in SAVE_FOLDERS for part in parts[:-1]):
        return suffix in DATA_SUFFIXES or not suffix
    return suffix in DATA_SUFFIXES and suffix != ".txt" and (
        parts[0] == "programdata" or len(parts) >= 4 and parts[0] == "users" and parts[2] in PROFILE_DATA)


@dataclass(frozen=True)
class Save:
    relative: str
    size: int
    signature: tuple


def signature(st):
    return (*inode(st), st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def candidates(prefix):
    """Walk inside the prefix only. Symlinked host data is skipped."""
    result = {}
    warnings = []

    def walk(fd, base):
        for name in sorted(os.listdir(fd)):
            rel = base / name
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                if inside(rel, DRIVE / "users") or likely_file(rel, 0):
                    warnings.append(f"Skipped symlink: {rel}")
                continue
            if stat.S_ISDIR(st.st_mode):
                if rel.parent == DRIVE and rel.name.casefold() == "windows":
                    continue
                child = os.open(name, DIRECTORY, dir_fd=fd)
                try:
                    if mount_id(child) != expected_mount:
                        raise Refusal(f"Mount inside save source: {prefix / rel}")
                    walk(child, rel)
                finally:
                    os.close(child)
            elif stat.S_ISREG(st.st_mode) and likely_file(rel, st.st_size):
                result[str(rel)] = Save(str(rel), st.st_size, signature(st))

    with directory(prefix) as root:
        expected_mount = mount_id(root)
        walk(root, Path())

    return list(result.values()), warnings


def unbacked_user_data(profile, files):
    """Estimate physical user files outside the proposed save backup."""
    backed = {item.relative for item in files}
    groups = {}
    seen = set()
    for item in profile.user_files:
        if str(item.relative) in backed:
            continue
        row = groups.setdefault(item.directory, {"path": str(item.directory), "files": 0,
                                                  "logical_bytes": 0, "allocated_bytes": 0})
        row["files"] += 1
        key = (item.directory, item.identity[:2])
        if key not in seen:
            row["logical_bytes"] += item.logical_bytes
            row["allocated_bytes"] += item.allocated_bytes
            seen.add(key)
    return [groups[path] for path in sorted(groups)]


def backup_root(override=None):
    value = override or os.environ.get("DECKCLEAN_BACKUP_DIR")
    path = Path(value).expanduser().absolute() if value else xdg("XDG_DATA_HOME", ".local/share") / "deckclean/backups"
    if ".." in path.parts or path in (Path("/"), Path.home()):
        raise Refusal("Choose a dedicated absolute backup directory.")
    return path


def ensure_outside(folder, roots):
    if any(inside(folder.resolve(), root) for root in roots):
        raise Refusal("Backups must be stored outside all Steam libraries and installations.")


def open_regular(path):
    with directory(path.parent) as parent:
        fd = os.open(path.name, READ_FILE, dir_fd=parent)
    stream = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        stream.close()
        raise Refusal(f"Expected a regular file: {path}")
    return stream


def transfer(source, destination, expected_signature=None, expected_digest=None):
    digest = hashlib.sha256()
    with open_regular(source) as incoming:
        before = signature(os.fstat(incoming.fileno()))
        if expected_signature is not None and before != expected_signature:
            raise Refusal(f"Save changed before backup: {source}")
        with directory(destination.parent, create=True) as parent:
            temp = ".deckclean-" + uuid.uuid4().hex
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(temp, flags, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as target:
                    while chunk := incoming.read(1024 * 1024):
                        digest.update(chunk)
                        target.write(chunk)
                    target.flush()
                    os.fsync(target.fileno())
                if signature(os.fstat(incoming.fileno())) != before:
                    raise Refusal(f"Save changed during transfer: {source}")
                digest = digest.hexdigest()
                if expected_digest is not None and digest != expected_digest:
                    raise Refusal(f"Backup integrity check failed: {source}")
                os.link(temp, destination.name, src_dir_fd=parent, dst_dir_fd=parent,
                        follow_symlinks=False)
                os.fsync(parent)
            finally:
                os.unlink(temp, dir_fd=parent)
    return digest


def verify_file(path, digest, size):
    with open_regular(path) as stream:
        checksum = hashlib.sha256()
        if os.fstat(stream.fileno()).st_size != size:
            raise Refusal(f"Backup size verification failed: {path}")
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
        if checksum.hexdigest() != digest:
            raise Refusal(f"Backup checksum verification failed: {path}")


def create_backup(folder, entries, roots, owner=None, review=None):
    ensure_outside(folder, roots)
    private_path(folder)
    identifier = uuid.uuid4().hex
    target = folder / identifier
    target.mkdir(mode=0o700)
    groups = []
    count = 0
    manifest = {"schema_version": 1, "id": identifier, "created": timestamp(),
                "owner": owner, "status": "incomplete", "prefixes": groups, "bytes": 0}
    atomic_json(target / "manifest.json", manifest)
    for prefix in entries:
        found, warnings = candidates(prefix)
        if review is not None and found != review[prefix]:
            raise Refusal(f"Save candidates changed since review: {prefix}")
        if not found:
            continue
        st = os.statvfs(folder)
        if sum(item.size for item in found) > st.f_bavail * st.f_frsize:
            raise Refusal("Insufficient space for save backup.")
        group = {"original": str(prefix), "prefix_inode": inode(prefix.lstat()),
                 "parent_inode": inode(prefix.parent.lstat()), "files": [], "warnings": warnings}
        for item in found:
            destination = target / str(len(groups)) / item.relative
            digest = transfer(prefix / item.relative, destination, item.signature)
            verify_file(destination, digest, item.size)
            group["files"].append({"path": item.relative, "size": item.size, "sha256": digest})
            count += item.size
        if candidates(prefix)[0] != found:
            raise Refusal(f"Save candidates changed while backing up {prefix}")
        groups.append(group)
    manifest.update(status="verified", bytes=count)
    atomic_json(target / "manifest.json", manifest)
    return manifest


def backups(folder):
    try:
        with directory(folder) as fd:
            check_private(fd, folder)
            ids = sorted(os.listdir(fd))
    except FileNotFoundError:
        return []
    result = []
    for identifier in ids:
        if re.fullmatch(r"[a-f0-9]{32}", identifier):
            try:
                result.append(load_backup(folder, identifier))
            except (OSError, ValueError, Refusal) as exc:
                result.append({"id": identifier, "status": "unreadable", "error": str(exc)})
    return result


def load_backup(folder, identifier):
    if not re.fullmatch(r"[a-f0-9]{32}", identifier):
        raise Refusal("Invalid backup ID.")
    with directory(folder / identifier) as fd:
        check_private(fd, folder / identifier)
        manifest = read_json(folder / identifier / "manifest.json")
    if manifest.get("schema_version") != 1 or manifest.get("id") != identifier:
        raise Refusal("Invalid backup manifest.")
    return manifest


def restore_plan(folder, identifier, inventory):
    manifest = load_backup(folder, identifier)
    if manifest.get("status") != "verified":
        raise Refusal("Only verified backups can be restored.")
    if not inventory.steam.complete:
        raise Refusal("Steam discovery is incomplete.")
    result = []
    for index, group in enumerate(manifest["prefixes"]):
        prefix = Path(group["original"])
        if (directory_id(prefix.name) is None or
                prefix.parent.parent.name != "steamapps" or prefix.parent.name != "compatdata" or
                not inventory.steam.libraries.get(prefix.parents[2])):
            raise Refusal(f"Original prefix is outside available Steam libraries: {prefix}")
        with directory(prefix.parent) as fd:
            if list(inode(os.fstat(fd))) != group["parent_inode"]:
                raise Refusal(f"The original compatdata parent has changed: {prefix.parent}")
        stored = inventory.by_path.get(prefix)
        live_id_refs = [g for g in inventory.games if g.shortcut.appid == int(prefix.name) or
                        (stored and stored in g.links)]
        owner = manifest["owner"]
        for game in live_id_refs:
            row = inventory.shortcut_identifiers(game)
            if not owner or any(row[key] != owner.get(key) for key in
                                ("steam_root", "account", "appid", "title")) or str(game.exe) != owner.get("executable"):
                raise Refusal(f"A different shortcut now claims {prefix}")
        if int(prefix.name) in inventory.manifest_ids:
            raise Refusal(f"A Steam manifest now claims {prefix}")
        if os.path.lexists(prefix) and (not stored or
                list(inode(prefix.lstat())) != group["prefix_inode"]):
            raise Refusal(f"The original prefix has been replaced: {prefix}")
        for item in group["files"]:
            relative = Path(item["path"])
            if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                raise Refusal("Invalid relative path in backup manifest.")
            destination = prefix / relative
            if destination.resolve() != destination or os.path.lexists(destination):
                raise Refusal(f"Existing file or symlink blocks restoration: {destination}")
            source = folder / identifier / str(index) / relative
            verify_file(source, item["sha256"], item["size"])
            result.append((source, destination, item["sha256"]))
    return manifest, result


def restore_files(plan):
    count = 0
    for source, destination, digest in plan:
        transfer(source, destination, expected_digest=digest)
        count += 1
    return count
