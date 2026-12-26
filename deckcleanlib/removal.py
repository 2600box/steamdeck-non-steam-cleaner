# deckcleanlib/removal.py
"""Reusable removal planning and the central destructive operation engine."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
from urllib.parse import quote_from_bytes
import uuid

from . import saves
from .fs import (DIRECTORY, Refusal, assert_entry, directory, erase_tree,
                 inode, mount_id, mounts, no_mounts, private_path, verify_tree)
from .inventory import Assessment, Inventory, inside, measure
from .processes import running, snapshot, storage_processes
from .shortcut_edit import ShortcutEdit, require_live_scope
from .state import timestamp, xdg
from .steam import directory_id, identity

GAMING_MODE = "Gaming Mode → Select game → Manage → Remove non-Steam game from your library."


@dataclass
class Plan:
    inventory: Inventory
    assessments: list
    game: object = None
    reviewed: dict = field(default_factory=dict)
    parents: dict = field(default_factory=dict)
    prefix_profiles: dict = field(default_factory=dict)
    prefix_confirmations: set = field(default_factory=set)
    user_data_confirmations: set = field(default_factory=set)
    backup_reviewed: bool = True
    edit: ShortcutEdit = None

    @property
    def executable(self):
        return self.game.exe if self.game else None

    @property
    def token(self):
        return str(self.game.shortcut.appid) if self.game else "ORPHANS"

    def review(self, selected, *, backup=True, remove_shortcut=False, allow_live=False):
        self.edit = None
        self.parents.clear()
        if remove_shortcut and self.game is None:
            raise Refusal("Select an individual non-Steam game to remove a shortcut.")
        if (not selected and not remove_shortcut) or len(set(selected)) != len(selected):
            raise Refusal("Select at least one distinct eligible entry.")
        allowed = {item.storage for item in self.assessments if item.reviewable}
        if not set(selected) <= allowed:
            raise Refusal("Only eligible entries from this plan can be removed.")
        edit = (ShortcutEdit.review(self.inventory, self.game, selected, allow_live=allow_live)
                if remove_shortcut else None)
        mounted = mounts()
        self.reviewed.clear()
        self.prefix_profiles.clear()
        self.prefix_confirmations.clear()
        self.user_data_confirmations.clear()
        unbacked = {}
        parents = {}
        reviewed = {}
        profiles = {}
        for storage in selected:
            with checked_target(self.inventory, storage, mounted) as (parent, _):
                parents[storage] = inode(os.fstat(parent))
            if storage.kind == "prefix":
                profiles[storage] = self.inventory.profile(storage)
                reviewed[storage.path] = saves.candidates(storage.path)
                groups = saves.unbacked_user_data(profiles[storage],
                                                  reviewed[storage.path][0] if backup else ())
                if groups:
                    unbacked[storage.path] = groups
        hits, unknown = self.processes(selected)
        self.edit = edit
        self.parents = parents
        self.reviewed = reviewed
        self.prefix_profiles = profiles
        self.prefix_confirmations = {row.storage.path for row in self.assessments
                                     if row.prefix_confirmation and row.storage in selected}
        self.backup_reviewed = backup
        self.user_data_confirmations = set(unbacked)
        return {"prefix_confirmations": [str(path) for path in sorted(self.prefix_confirmations)],
                "user_data_confirmations": [str(path) for path in sorted(self.user_data_confirmations)],
                "unbacked_user_data": {str(path): groups for path, groups in unbacked.items()},
                "paths": [str(item.path) for item in selected],
                "size": measure([item.path for item in selected], mounted),
                "save_candidates": {str(path): {"files": [item.relative for item in found],
                                                "logical_bytes": sum(item.size for item in found),
                                                "warnings": warnings}
                                    for path, (found, warnings) in self.reviewed.items()},
                "running_pids": hits, "unreadable_pids": unknown}

    def processes(self, selected):
        identifiers = {item.appid for item in selected}
        if self.game:
            identifiers.add(self.game.shortcut.appid)
        prefixes = [item.path.parent.parent / "compatdata" / item.path.name for item in selected
                    if item.kind == "shader"]
        paths = [item.path for item in selected] + prefixes
        if self.game:
            paths.extend(item.path for item in self.game.links if item.kind == "prefix")
            paths.extend(self.game.overrides.values())
        return running(paths, identifiers, self.executable)


def confirmation_steps(plan, mode, backup, path_label=str):
    """Typed confirmations for the line-oriented CLI."""
    verb = "PERMANENTLY DELETE" if mode == "permanent" else "TRASH"
    if not backup and plan.reviewed:
        yield "skip", None, "SKIP BACKUP"
    for path in sorted(plan.prefix_confirmations):
        yield "prefix", path, f"{verb} PREFIX {path_label(path)}"
    for path in sorted(plan.user_data_confirmations):
        yield "data", path, f"ACKNOWLEDGE USER DATA {path_label(path)}"
    if plan.edit:
        yield "shortcut", None, f"REMOVE SHORTCUT {plan.token}"
    if plan.parents or not plan.edit:
        yield "final", None, f"{verb} {plan.token}"


def game_plan(inventory, game):
    return Plan(inventory, [inventory.assess(storage, game) for storage in sorted(
        game.links, key=lambda item: (item.kind, str(item.path)))], game)


def orphan_plan(inventory, kind=None, library=None):
    return Plan(inventory, storage_assessments(inventory, kind, library))


def storage_assessments(inventory, kind=None, library=None, *, owners=None):
    """Allow a browser to show game-specific eligibility without making a batch plan."""
    processes, unreadable = snapshot()
    hits = storage_processes(processes, inventory.steam.storage)
    rows = []
    for item in inventory.steam.storage:
        if item.kind not in ("prefix", "shader") or kind and item.kind != kind:
            continue
        if library and library != item.library:
            continue
        result = inventory.assess(item, owners.get(item) if owners else None)
        if item in hits:
            result = Assessment(item, "ACTIVE", ["Associated processes are running (PIDs " +
                                ", ".join(map(str, sorted(hits[item]))) + ")."], False)
        elif unreadable and result.reviewable:
            result = Assessment(item, "UNRESOLVED", ["Some process state is unreadable. Retry when accessible."],
                                False)
        rows.append(result)
    return rows


@contextmanager
def checked_target(inventory, storage, mounted, parent_inode=None):
    path = storage.path
    if inventory.by_path.get(path) != storage:
        raise Refusal(f"Target is outside the discovered inventory: {path}")
    protected = {Path.home().resolve(), Path("/"), *inventory.steam.roots, *inventory.steam.libraries}
    if not path.is_absolute() or ".." in path.parts or any(inside(root, path) for root in protected):
        raise Refusal(f"Invalid target or target contains protected storage: {path}")
    if storage.kind in ("prefix", "shader"):
        name = "compatdata" if storage.kind == "prefix" else "shadercache"
        if (not inventory.steam.libraries.get(storage.library) or
                path.parent != storage.library / "steamapps" / name or
                directory_id(path.name) != storage.appid):
            raise Refusal(f"Invalid Steam storage target: {path}")
        required_mode = stat.S_IFDIR
    elif storage.kind == "artwork":
        if ((storage.library, storage.account) not in inventory.steam.accounts or
                path.parent != storage.library / "userdata" / storage.account / "config/grid" or
                not re.fullmatch(r"[0-9]{1,20}(?:p|_hero|_logo|_icon)?\.[a-z0-9]+", path.name, re.I)):
            raise Refusal(f"Invalid artwork target: {path}")
        required_mode = stat.S_IFREG
    else:
        raise Refusal(f"Unknown storage type: {storage.kind}")
    no_mounts(path, mounted)
    with directory(path.parent) as fd:
        if parent_inode is not None and inode(os.fstat(fd)) != parent_inode:
            raise Refusal(f"Parent directory changed since review: {path.parent}")
        st = os.stat(path.name, follow_symlinks=False, dir_fd=fd)
        if (stat.S_IFMT(st.st_mode) != required_mode or identity(st) != storage.identity or
                st.st_uid != os.geteuid()):
            raise Refusal(f"Target identity or ownership changed: {path}")
        yield fd, st


def check_processes(plan, selected):
    hits, unknown = plan.processes(selected)
    if hits:
        raise Refusal("Associated processes are running (PIDs " + ", ".join(map(str, hits)) + ").")
    if unknown:
        raise Refusal("Could not verify process state (PIDs " + ", ".join(map(str, unknown)) + ").")


def refresh(plan, selected, discover_again):
    fresh = Inventory(discover_again())
    if not fresh.steam.complete or fresh.steam.evidence != plan.inventory.steam.evidence:
        raise Refusal("Steam metadata changed or is incomplete. Review a new plan.")
    game = None
    if plan.game:
        game = next((item for item in fresh.games if item.shortcut == plan.game.shortcut), None)
        if game is None or (game.exe, game.working, game.overrides, game.links) != (
                plan.game.exe, plan.game.working, plan.game.overrides, plan.game.links):
            # Other selected entries can already have been removed during this
            # operation. Associations to remaining entries must still match.
            if game is None or (game.exe, game.working, game.overrides) != (
                    plan.game.exe, plan.game.working, plan.game.overrides) or any(
                        game.links.get(item) != plan.game.links.get(item) for item in selected):
                raise Refusal("Shortcut associations changed. Review a new plan.")
    for storage in selected:
        current = fresh.by_path.get(storage.path)
        if current != storage:
            raise Refusal(f"Storage identity changed: {storage.path}")
        assessment = fresh.assess(current, game)
        if not assessment.reviewable:
            raise Refusal(f"Storage ownership or identity changed: {storage.path}. Review a new plan.")
        if assessment.prefix_confirmation != (storage.path in plan.prefix_confirmations):
            raise Refusal(f"Whole-prefix confirmation requirements changed: {storage.path}")
        if storage in plan.prefix_profiles and fresh.profile(current) != plan.prefix_profiles[storage]:
            raise Refusal(f"Installation evidence changed after review: {storage.path}. Review a new plan.")
    check_processes(plan, selected)
    if plan.edit:
        if plan.edit.live:
            require_live_scope(fresh, game.shortcut, selected)
        plan.edit.check()
    return fresh


def trash_location(path, parent, mounted):
    # Freedesktop Trash on the home filesystem or a private mount-local Trash.
    parent_mount = mount_id(parent)
    home = xdg("XDG_DATA_HOME", ".local/share")
    # Use an existing ancestor for mount detection, then create the dedicated
    # directories only after selecting the volume.
    ancestor = next(candidate for candidate in (home, *home.parents) if candidate.exists())
    with directory(ancestor) as home_fd:
        same = mount_id(home_fd) == parent_mount
    if same:
        return home / "Trash", str(path)
    root = max((candidate for candidate in mounted if candidate in path.parents),
               key=lambda item: len(item.parts), default=None)
    if root is None:
        raise Refusal(f"Cannot identify a Trash volume for {path}")
    return root / f".Trash-{os.geteuid()}", str(path.relative_to(root))


@contextmanager
def open_trash(path, parent, mounted):
    location, original = trash_location(path, parent, mounted)
    if inside(location, path.parent.parent):
        raise Refusal("Trash location overlaps Steam storage. Set a separate XDG_DATA_HOME.")
    try:
        private_path(location)
        private_path(location / "files")
        private_path(location / "info")
        with directory(location / "files") as files, directory(location / "info") as info:
            if mount_id(files) != mount_id(parent) or mount_id(info) != mount_id(parent):
                raise Refusal(f"Trash is on a different mount: {location}")
            yield location, original, files, info
    except OSError as exc:
        raise Refusal(f"Trash is unavailable at {location}: {exc}. Choose --permanent explicitly.") from exc


def move_to_trash(stage, path, parent, mounted, identifier, expected, record_trash):
    with open_trash(path, parent, mounted) as (location, original, files, info):
        name = f"deckclean-{identifier}-{path.name}"
        if len(os.fsencode(name)) > 240:
            name = f"deckclean-{identifier}"
        record = name + ".trashinfo"
        metadata = ("[Trash Info]\nPath=" + quote_from_bytes(os.fsencode(original), safe="/") +
                    "\nDeletionDate=" + timestamp()[:19] + "\n")
        fd = os.open(record, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=info)
        moved = False
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(metadata)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(info)
            record_trash(location / "files" / name)
            assert_entry(stage, "item", expected)
            os.rename("item", name, src_dir_fd=stage, dst_dir_fd=files)
            moved = True
            assert_entry(files, name, expected)
            os.fsync(files)
        finally:
            if not moved:
                os.unlink(record, dir_fd=info)
        return str(location / "files" / name)


def remove_one(inventory, storage, planned_parent, mode, identifier, journal, journal_data, record):
    path = storage.path
    mounted = mounts()
    with checked_target(inventory, storage, mounted, planned_parent) as (parent, st):
        stage_name = ".deckclean-" + identifier
        record.update(status="staging", staging=str(path.parent / stage_name / "item"))
        journal(identifier, journal_data)
        os.mkdir(stage_name, mode=0o700, dir_fd=parent)
        stage = os.open(stage_name, DIRECTORY, dir_fd=parent)
        try:
            if mode == "trash":
                with open_trash(path, parent, mounted):
                    pass
            assert_entry(parent, path.name, st)
            os.rename(path.name, "item", src_dir_fd=parent, dst_dir_fd=stage)
            assert_entry(stage, "item", st)
            no_mounts(path.parent / stage_name / "item", mounts())
            os.fsync(parent)
            os.fsync(stage)
            record["status"] = "staged"
            journal(identifier, journal_data)
            if mode == "trash":
                def record_trash(destination):
                    record["trash_path"] = str(destination)
                    journal(identifier, journal_data)

                record["trash_path"] = move_to_trash(
                    stage, path, parent, mounted, identifier + "-" + uuid.uuid4().hex[:8],
                    st, record_trash)
                record["status"] = "trashed"
            else:
                if stat.S_ISDIR(st.st_mode):
                    fd = os.open("item", DIRECTORY, dir_fd=stage)
                    try:
                        expected_mount = mount_id(parent)
                        if mount_id(fd) != expected_mount:
                            raise Refusal("Target changed to a different mount.")
                        verify_tree(fd, expected_mount)
                        assert_entry(stage, "item", st)
                        record["status"] = "erasing"
                        journal(identifier, journal_data)
                        erase_tree(fd, expected_mount)
                        assert_entry(stage, "item", st)
                        os.rmdir("item", dir_fd=stage)
                    finally:
                        os.close(fd)
                else:
                    assert_entry(stage, "item", st)
                    os.unlink("item", dir_fd=stage)
                record["status"] = "deleted"
            os.fsync(stage)
        finally:
            # Keep staged data recoverable. The journal records its exact
            # location even if the original name has already been reused.
            try:
                if not os.listdir(stage):
                    os.rmdir(stage_name, dir_fd=parent)
                    os.fsync(parent)
            finally:
                os.close(stage)


def execute(plan, selected, discover_again, state, *, mode="trash", backup=True, backup_folder=None,
            confirmed_prefixes=(), acknowledged_user_data=(), confirmed_shortcut=None):
    """Execute previously reviewed targets; callers must obtain explicit confirmation."""
    if os.geteuid() == 0:
        raise Refusal("Run destructive operations as the deck user, without sudo.")
    if mode not in {"trash", "permanent"}:
        raise Refusal("Choose Trash or permanent deletion.")
    if confirmed_shortcut != (plan.game.shortcut.key if plan.edit else None):
        raise Refusal("Shortcut removal requires confirmation of the reviewed account and entry.")
    if (not selected and not plan.edit) or set(selected) != set(plan.parents) or len(selected) != len(plan.parents):
        raise Refusal("Removal selection must match the reviewed plan.")
    if set(confirmed_prefixes) != plan.prefix_confirmations:
        raise Refusal("Whole-prefix removal requires explicit confirmation of each reviewed prefix path.")
    if plan.reviewed and backup != plan.backup_reviewed:
        raise Refusal("Save backup selection changed. Review the prefix again.")
    if set(acknowledged_user_data) != plan.user_data_confirmations:
        raise Refusal("User files outside the save backup require explicit acknowledgement for each prefix.")
    if plan.game:
        def order(item):
            if item.kind != "prefix":
                return 0
            return 2 if any(row["role"] == "installation" for row in plan.game.links[item]) else 1

        selected = sorted(selected, key=order)
    backup_folder = backup_folder or saves.backup_root()
    if any(inside(state.path.resolve(), item.path) or inside(backup_folder.resolve(), item.path)
           for item in selected):
        raise Refusal("Selected storage contains the state or backup directory.")
    with state.lock(), ExitStack() as staging:
        fresh = refresh(plan, selected, discover_again)
        mounted = mounts()
        before = {}
        for storage in selected:
            with checked_target(fresh, storage, mounted, plan.parents[storage]) as (parent, st):
                if mode == "trash":
                    with open_trash(storage.path, parent, mounted):
                        pass
                if stat.S_ISDIR(st.st_mode):
                    fd = os.open(storage.path.name, DIRECTORY, dir_fd=parent)
                    try:
                        assert_entry(parent, storage.path.name, os.fstat(fd))
                        if mount_id(fd) != mount_id(parent):
                            raise Refusal("Unexpected target mount.")
                        verify_tree(fd, mount_id(fd))
                    finally:
                        os.close(fd)
                before.setdefault(storage.path.parent, available(storage.path.parent))
        identifier = uuid.uuid4().hex
        records = [{"path": str(item.path), "status": "pending"} for item in selected]
        data = {"schema_version": 1, "id": identifier, "started": timestamp(),
                "mode": mode, "status": "in_progress", "targets": records, "backup": None,
                "acknowledged_user_data": [str(path) for path in sorted(plan.user_data_confirmations)]}
        state.journal(identifier, data)
        try:
            if plan.edit:
                backup_path = plan.edit.prepare(state, identifier)
                data["shortcut"] = {"path": str(plan.edit.path), "account": plan.game.shortcut.account,
                                    "appid": plan.game.shortcut.appid, "slot": plan.game.shortcut.slot,
                                    "method": "live" if plan.edit.live else "offline",
                                    "backup": str(backup_path), "status": "pending"}
                state.journal(identifier, data)
                commit_shortcut = staging.enter_context(plan.edit.stage(identifier))
            prefixes = list(plan.reviewed)
            if backup and any(files for files, _ in plan.reviewed.values()):
                owner = plan.inventory.shortcut_identifiers(plan.game) if plan.game else None
                if owner is not None:
                    owner["executable"] = str(plan.executable)
                manifest = saves.create_backup(
                    backup_folder, prefixes,
                    [*fresh.steam.roots, *fresh.steam.libraries], owner,
                    {path: files for path, (files, _) in plan.reviewed.items()})
                data["backup"] = {"id": manifest["id"], "bytes": manifest["bytes"]}
                state.journal(identifier, data)
            estimate = measure([item.path for item in selected], mounted)
            for index, (storage, record) in enumerate(zip(selected, records)):
                if backup and storage.path in plan.reviewed:
                    if saves.candidates(storage.path)[0] != plan.reviewed[storage.path][0]:
                        raise Refusal(f"Save candidates have changed: {storage.path}")
                fresh = refresh(plan, selected[index:], discover_again)
                remove_one(fresh, storage, plan.parents[storage], mode, identifier, state.journal,
                           data, record)
                state.journal(identifier, data)
            if plan.edit:
                # The shortcut remains authoritative for every storage re-check.
                refresh(plan, [], discover_again)
                data["shortcut"]["status"] = "committing"
                state.journal(identifier, data)
                try:
                    commit_shortcut()
                except (Refusal, OSError, KeyboardInterrupt):
                    data["shortcut"]["status"] = "unconfirmed"
                    raise
                data["shortcut"]["status"] = "removed"
            data["status"] = "complete"
            data["estimated_reclaimable_bytes"] = estimate["estimated_reclaimable_bytes"]
        except KeyboardInterrupt:
            data["status"] = "interrupted"
        except (OSError, Refusal, ValueError, RecursionError) as exc:
            data.update(status="failed", error=str(exc))
        # Report observed filesystem changes, including backups and unrelated activity.
        changes = {}
        for parent, (dev, old) in before.items():
            try:
                current_dev, new = available(parent)
                if dev == current_dev:
                    changes.setdefault(str(dev), {"path": str(parent), "bytes": new - old})
            except OSError:
                continue
        data["available_space_change"] = list(changes.values())
        data["finished"] = timestamp()
        state.journal(identifier, data)
        return data


def available(path):
    st = os.statvfs(path)
    return path.stat().st_dev, st.f_bavail * st.f_frsize
