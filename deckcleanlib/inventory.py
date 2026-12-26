"""Build the shortcut/storage graph and explain live and orphan ownership."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat

from .fs import DIRECTORY, Refusal, directory, inode, mount_id, mounts
from .launch import inspect_launch, real, reference_paths
from .prefix import prefix_profile
from .steam import gameid


def inside(path, parent):
    return path == parent or parent in path.parents


@dataclass
class Game:
    shortcut: object
    exe: Path = None
    working: Path = None
    overrides: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    kind: str = "unresolved"
    flatpak: bool = False
    recognised: str = ""
    resolution_issues: list = field(default_factory=list)
    shared: bool = False
    installer: bool = False
    missing: bool = False
    launch_paths: tuple = ()

    @property
    def unresolved(self):
        return bool(self.resolution_issues)

    def label(self):
        return f"{self.shortcut.title} (AppID {self.shortcut.appid}, account {self.shortcut.account})"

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
    prefix_confirmation: bool = False


class Inventory:
    def __init__(self, steam, history=None):
        self.steam = steam
        self.history = history or {}
        self.by_id = defaultdict(list)
        self.by_path = {}
        self.dependencies = defaultdict(list)
        self.profiles = {}
        self.mounted = None
        self.manifest_ids = {row.appid for row in steam.manifests}
        self.shortcuts_by_id = Counter(row.appid for row in steam.shortcuts)
        self.storage_parents = defaultdict(list)
        for storage in steam.storage:
            if storage.kind in ("prefix", "shader"):
                self.storage_parents[storage.path.parent].append(storage)
            self.by_id[storage.appid].append(storage)
            self.by_path[storage.path] = storage
        self.games = [self.associate(shortcut) for shortcut in steam.shortcuts]
        for game in self.games:
            for storage in game.links:
                self.dependencies[storage].append(game)
        self.unresolved_games = [game for game in self.games if game.unresolved]
        self.discovery_issues = [f"{item['message']} ({item['path']})" if item["path"] else item["message"]
                                 for item in steam.diagnostics if item["blocking"]]

    def associate(self, shortcut):
        launch = inspect_launch(shortcut)
        game = Game(shortcut, exe=launch.exe, working=launch.working, overrides=launch.overrides,
                    kind=launch.kind, flatpak=launch.flatpak, recognised=launch.recognised,
                    resolution_issues=launch.issues, shared=bool(launch.recognised))
        try:
            game.missing = not game.flatpak and (game.exe is None or not game.exe.is_file())
        except OSError:
            game.missing = True
            game.resolution_issues.append("The executable is inaccessible.")
        if game.missing:
            game.warnings.append("Executable is missing or could not be resolved.")
        if game.exe:
            launch.references = [(path, role, reason) for path, role, reason in launch.references
                                 if path != game.exe or role != "argument"]
            launch.references.insert(0, (game.exe, "installation", "Shortcut executable is within this prefix"))
            game.installer = bool(re.search(r"(?:^|[^a-z])(?:setup|installer|install)(?:[^a-z]|$)",
                                            game.exe.stem, re.I))
        if game.working:
            launch.references.append((game.working, "working_directory", "Shortcut working directory references storage"))
        game.launch_paths = tuple(dict.fromkeys(path for path, _, _ in launch.references))
        for raw, role, reason in launch.references:
            for path in reference_paths(raw):
                for ancestor in (path, *path.parents):
                    storage = self.by_path.get(ancestor)
                    if storage and storage.kind in ("prefix", "shader"):
                        role_for_kind = "argument" if storage.kind == "shader" else role
                        game.link(storage, role_for_kind, reason,
                                  "supporting" if role_for_kind in ("working_directory", "argument") else "strong")
                # An explicit reference to a managed storage parent can
                # plausibly access any child in that parent.
                if path in self.storage_parents:
                    for storage in self.storage_parents[path]:
                        game.link(storage, "argument", "Launch path names this storage's immediate parent",
                                  "supporting")
        for parent, identifier in sorted(launch.hints):
            for storage in self.by_id[identifier]:
                if storage.path.parent.name == parent:
                    game.link(storage, "argument", "Dynamic or malformed launch path names this storage ID",
                              "supporting")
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
        game.warnings.extend(game.resolution_issues)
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
            if self.mounted is None:
                self.mounted = mounts()
            executables = [real(game.exe) for game in self.dependencies[storage] if game.exe and not game.missing
                           and game.kind == "windows" and not game.installer]
            self.profiles[storage] = prefix_profile(storage.path, self.mounted, executables)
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

    def unresolved_summary(self, excluding=None):
        games = [game for game in self.unresolved_games if game is not excluding]
        names = ", ".join(game.label() for game in games[:5])
        return f"{names} and {len(games) - 5} more (see doctor)" if len(games) > 5 else names

    def assess(self, storage, game=None):
        owners = self.dependencies[storage]
        label = "ACTIVE" if owners else "ORPHANED"
        reasons = []
        if not self.steam.complete:
            return Assessment(storage, "UNRESOLVED", self.discovery_issues, False)
        if storage.appid in self.manifest_ids:
            return Assessment(storage, "PROTECTED", ["A Steam manifest claims this AppID."], False)
        if len(owners) > 1:
            return Assessment(storage, "SHARED", [
                f"{owner.label()} · " + "; ".join(ev["evidence"] for ev in owner.links[storage])
                for owner in owners], False)

        profile = self.profile(storage) if storage.kind == "prefix" else None
        if profile and profile.ownership in {"SHARED_LAUNCHER", "UNKNOWN"}:
            why = ("Shared launcher detected in the prefix." if profile.ownership == "SHARED_LAUNCHER"
                   else "Installation ownership could not be verified.")
            return Assessment(storage, "PROTECTED", [why, *profile.issues], False)
        if storage.kind == "shader":
            for prefix in self.by_id[storage.appid]:
                if prefix.kind != "prefix":
                    continue
                other = [owner for owner in self.dependencies[prefix] if owner is not game]
                if other:
                    return Assessment(storage, "ACTIVE", [f"Matching prefix referenced by {g.label()}"
                                                          for g in other], False)
                ownership = self.profile(prefix).ownership
                if ownership in {"MULTIPLE_INSTALLATIONS", "POSSIBLY_SHARED", "SHARED_LAUNCHER", "UNKNOWN"}:
                    return Assessment(storage, "PROTECTED",
                                      [f"Matching prefix {prefix.path} has {ownership.lower().replace('_', ' ')}."],
                                      False)
        if owners:
            owner = owners[0]
            if owner.shared or owner.unresolved:
                why = owner.resolution_issues or ["Recognised shared launcher or emulator."]
                return Assessment(storage, "PROTECTED",
                                  [f"{owner.label()} · {issue}" for issue in why] +
                                  [ev["evidence"] for ev in owner.links[storage]], False)
            if owner.missing:
                label = "MISSING_EXECUTABLE"
            roles = {ev["role"] for ev in owner.links[storage]}
            if roles & {"custom_prefix", "argument", "working_directory"} and not roles & {"installation", "launch"}:
                return Assessment(storage, "PROTECTED", [f"{owner.label()} · {ev['evidence']}"
                                                         for ev in owner.links[storage]], False)
            if owner is not game:
                if profile and profile.ownership in {"MULTIPLE_INSTALLATIONS", "POSSIBLY_SHARED"}:
                    return Assessment(storage, "PROTECTED", [f"Referenced by {owner.label()}",
                                                             "The prefix has additional installation evidence."],
                                      False)
                return Assessment(storage, label, [f"Referenced by {owner.label()}"], False)
            if storage.kind in ("prefix", "shader") and len(
                    [item for item in self.by_id[storage.appid] if item.kind == storage.kind]) > 1:
                return Assessment(storage, "UNRESOLVED", ["The same storage ID occurs in multiple libraries."], False)
            if profile:
                if game.overrides or not roles.intersection({"launch", "installation"}):
                    return Assessment(storage, "PROTECTED", [f"Custom or indirect prefix used by {owner.label()}."],
                                      False)
                if owner.missing or owner.installer:
                    return Assessment(storage, label, [f"Missing executable or installer-only shortcut · {owner.label()}"],
                                      False)
                if profile.ownership != "RUNTIME_ONLY":
                    if (profile.ownership != "CONFIRMED_SINGLE_INSTALLATION" or "installation" not in roles
                            or not inside(real(owner.exe), profile.installations[0].path)):
                        return Assessment(storage, "PROTECTED",
                                          ["Whole-prefix ownership is not exclusive to the selected shortcut.",
                                           *profile.issues], False)
                elif "installation" in roles:
                    return Assessment(storage, "PROTECTED", ["Executable lacks a verified Windows installation."], False)
            return Assessment(storage, label, ["Strong shortcut association with no conflicting live references."],
                              True, True)

        if storage.kind == "artwork":
            return Assessment(storage, "PROTECTED", ["Artwork requires an owning account shortcut."], False)
        if self.shortcuts_by_id[storage.appid]:
            return Assessment(storage, "ACTIVE", ["Stored shortcut AppID is still registered."], False)
        if storage.appid in self.steam.mappings:
            label = "STALE_MAPPING"
            reasons.append("Compatibility mapping remains, with no known live shortcut or Steam manifest.")
        confirm = False
        if profile:
            confirm = profile.ownership in {"MULTIPLE_INSTALLATIONS", "POSSIBLY_SHARED"} or bool(self.unresolved_games)
            if profile.installations or confirm:
                if label != "STALE_MAPPING":
                    label = "POSSIBLY_ORPHANED"
            elif profile.empty and label != "STALE_MAPPING":
                label = "EMPTY_PREFIX"
                reasons.append("Directory currently has no entries.")
            reasons.extend(profile.issues)
            if self.unresolved_games:
                reasons.append(f"No direct reference found. Runtime dependencies remain unverified for "
                               f"{self.unresolved_summary()}.")
            reasons.append("Explicit prefix review is required. User data may still be present.")
        elif any(item.kind == "prefix" for item in self.by_id[storage.appid]):
            if label != "STALE_MAPPING":
                label = "POSSIBLY_ORPHANED"
            reasons.append("A matching unreferenced prefix remains.")
        else:
            reasons.append("No registered game, shortcut or relevant prefix matches this cache.")
        return Assessment(storage, label, reasons, True, prefix_confirmation=confirm)

    def shortcut_diagnostics(self):
        counts = {name: 0 for name in ("resolved", "native", "flatpak", "launcher", "emulator",
                                      "appimage", "windows", "opaque", "unresolved")}
        rows = []
        for game in self.games:
            if game.kind != "unresolved":
                counts[game.kind] += 1
            if game.flatpak and game.kind != "flatpak":
                counts["flatpak"] += 1
            if game.recognised and game.kind != game.recognised:
                counts[game.recognised] += 1
            issues = list(game.resolution_issues)
            if game.missing:
                issues.append("Executable is missing or could not be resolved.")
            if not issues:
                counts["resolved"] += 1
                continue
            counts["unresolved"] += 1
            rows.append({**self.shortcut_identifiers(game), "kind": game.kind, "reasons": issues,
                         "recognised": game.recognised or None,
                         "blocks_globally": False,
                         "affected_storage": [
                             {"path": str(storage.path), "kind": storage.kind,
                              "evidence": [item["evidence"] for item in evidence]}
                             for storage, evidence in sorted(game.links.items(), key=lambda item: item[0].path)
                         ],
                         "orphan_prefix_review": game.unresolved})
        return counts, rows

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

        def walk(parent, name, path, device, filesystem):
            try:
                st = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if st.st_dev != device or path in self.mounts:
                    errors.append(f"Skipped mount: {path}")
                    return
                key = st.st_dev, st.st_ino
                if stat.S_ISDIR(st.st_mode):
                    child = os.open(name, DIRECTORY, dir_fd=parent)
                    try:
                        if inode(os.fstat(child)) != inode(st) or mount_id(child) != filesystem:
                            errors.append(f"Skipped changed directory or mount: {path}")
                            return
                        entries[key] = (st, None)
                        with os.scandir(child) as children:
                            for entry in children:
                                walk(child, entry.name, path / entry.name, device, filesystem)
                    finally:
                        os.close(child)
                elif st.st_nlink == 1:
                    entries[key] = (st, None)
                else:
                    entries.setdefault(key, (st, set()))[1].add(path)
            except (OSError, Refusal, RecursionError) as exc:
                errors.append(f"{path}: {exc}")

        try:
            with directory(root.parent) as parent:
                walk(parent, root.name or ".", root, os.fstat(parent).st_dev, mount_id(parent))
        except (OSError, Refusal) as exc:
            errors.append(f"{root}: {exc}")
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


def game_installations(inventory, game, managed):
    external = external_installation(game, managed)
    # A launcher, ROM player or isolated executable is measured as a file
    # association. Its containing application tree is still unknown.
    locations = {external} if external and external != real(game.exe) else set()
    for storage, associations in game.links.items():
        if game.exe and any(row["role"] == "installation" for row in associations):
            matches = [item.path for item in inventory.profile(storage).installations
                       if inside(real(game.exe), item.path)]
            if matches:
                locations.add(max(matches, key=lambda path: len(path.parts)))
    return external, locations
