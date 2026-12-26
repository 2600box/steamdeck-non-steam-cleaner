"""SSH-friendly command-line frontend. The backend has no prompts."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
import traceback

from . import __version__, saves
from .fs import Refusal, directory, mounts, no_mounts
from .inventory import Inventory, Meter, external_installation, inside
from .processes import running, snapshot
from .removal import GAMING_MODE, execute, game_plan, orphan_plan, trash_location
from .state import State, read_json
from .steam import appid, canonical, discover

SCHEMA = 1
COMMANDS = ("list", "search", "inspect", "remove", "orphans", "shaders", "prefixes",
            "scan", "report", "backups", "restore", "doctor", "inventory")


class Cancelled(Exception):
    pass


def options(parser):
    kwargs = {"default": argparse.SUPPRESS}
    for flag, description in (
        ("json", "Write one versioned JSON object."),
        ("no-colour", "Use plain terminal output (the default)."),
        ("no-api", "Operate offline (the default)."),
        ("verbose", "Show discovery progress on stderr."),
        ("debug", "Show tracebacks on stderr."),
        ("dry-run", "Display a plan without modifying storage or state."),
        ("permanent", "Permanently delete selected data after confirmation."),
        ("trash", "Use filesystem Trash after confirmation (the default)."),
        ("backup-saves", "Back up detected save candidates (the default)."),
        ("no-backup", "Skip save backup after an additional confirmation."),
    ):
        parser.add_argument("--" + flag, action="store_true", help=description, **kwargs)
    parser.add_argument("--steam-root", type=Path, metavar="PATH", help="Use this Steam root.", **kwargs)
    parser.add_argument("--library", type=Path, metavar="PATH", help="Include and filter by this library.", **kwargs)
    parser.add_argument("--user", metavar="STEAM_USER_ID", help="Filter shortcuts by account.", **kwargs)
    parser.add_argument("--backup-dir", type=Path, metavar="PATH", help="Use an alternative save backup directory.",
                        **kwargs)


def parser():
    top = argparse.ArgumentParser(prog="deckclean", description="Review Steam Deck storage from a terminal.")
    top.add_argument("--version", action="version", version=f"deckclean {__version__}")
    options(top)
    commands = top.add_subparsers(dest="command")
    descriptions = {
        "list": "List non-Steam shortcuts and their allocated size.",
        "search": "Find shortcut titles with a case-insensitive query.",
        "inspect": "Explain a game's storage associations and protections.",
        "remove": "Review and remove a game's eligible storage.",
        "orphans": "Review unreferenced prefixes and shader caches.",
        "shaders": "Review shader caches.",
        "prefixes": "Review Proton prefixes.",
        "scan": "Refresh the inventory and summarise storage.",
        "report": "Print a storage report to stdout.",
        "backups": "List verified and incomplete save backups.",
        "restore": "Review and restore saved files.",
        "doctor": "Diagnose discovery, metadata and storage safety.",
        "inventory": "Inspect or clear local inventory history.",
    }
    for name in COMMANDS:
        command = commands.add_parser(name, help=descriptions[name], description=descriptions[name])
        options(command)
        if name in {"search", "inspect", "remove"}:
            command.add_argument("title", nargs="?", help="Case-insensitive title fragment.")
            if name != "search":
                command.add_argument("--appid", type=appid, metavar="ID", help="Select by stored shortcut AppID.")
        if name in {"list", "search"}:
            command.add_argument("--sort", choices=("size", "title", "appid"), default="size")
        if name == "list":
            command.add_argument("--all", action="store_true", help="Include installed Steam games.")
        if name in {"orphans", "shaders", "prefixes"}:
            command.add_argument("--clean", action="store_true", help="Enter interactive selection for cleanup.")
        if name in {"doctor", "report", "scan", "orphans", "shaders", "prefixes"}:
            command.add_argument("--deep", action="store_true",
                                 help="Include mounted library discovery and local appinfo names.")
        if name == "doctor":
            command.add_argument("--redacted", action="store_true", help="Omit paths, account IDs and error details.")
        if name == "restore":
            command.add_argument("backup_id", nargs="?")
        if name == "inventory":
            command.add_argument("action", nargs="?", choices=("show", "clear"), default="show")
    return top


def validate(top, args):
    if args.flag("trash") and args.flag("permanent"):
        top.error("--trash and --permanent are mutually exclusive")
    if args.flag("backup_saves") and args.flag("no_backup"):
        top.error("--backup-saves and --no-backup are mutually exclusive")
    removal = args.command in (None, "remove", "orphans", "shaders", "prefixes")
    if not removal and any(args.flag(name) for name in ("trash", "permanent", "backup_saves", "no_backup")):
        top.error("Removal and backup preferences require a cleanup command")
    if args.flag("dry_run") and not removal and args.command not in {"restore", "list", "search"}:
        top.error("--dry-run requires a cleanup, restore, list or search command")
    if args.flag("clean") and (args.flag("json") or args.flag("dry_run")):
        top.error("--clean requires an interactive terminal and cannot be combined with --json or --dry-run")
    if args.command in {"search", "inspect", "remove"}:
        if bool(getattr(args, "title", None)) == bool(getattr(args, "appid", None)):
            top.error("Supply either one title or --appid")
        if getattr(args, "title", "") is not None and not args.title.strip():
            top.error("The title must contain non-whitespace characters")
    if args.command == "inventory" and args.action == "clear" and args.flag("json"):
        top.error("Clearing inventory requires an interactive terminal")
    if args.flag("user"):
        try:
            number = int(args.user)
            if 76561197960265728 < number <= 76561197960265728 + 0xffffffff:
                number -= 76561197960265728
            if not 0 < number <= 0xffffffff or not re.fullmatch(r"[0-9]+", args.user):
                raise ValueError
            args.user = str(number)
        except ValueError:
            top.error("--user requires a numeric Steam account ID or individual SteamID64")


class Arguments(argparse.Namespace):
    def flag(self, name):
        return getattr(self, name, False)


def safe(value):
    return "".join(char if char.isprintable() else str(ascii(char))[1:-1] for char in str(value))


def say(value=""):
    print(safe(value))


def output(args, data, render):
    if args.flag("json"):
        print(json.dumps({"schema_version": SCHEMA, **data}, ensure_ascii=True))
    else:
        render(data)


def progress(args, text):
    if not args.flag("json") and (args.flag("verbose") or args.flag("debug") or sys.stderr.isatty()):
        print(safe(text), file=sys.stderr)


def human(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(value) < 1024 or unit == "PiB":
            return f"{value:.0f} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def interactive(args):
    return (not args.flag("json") and not args.flag("dry_run") and
            sys.stdin.isatty() and sys.stdout.isatty())


def prompt(text):
    try:
        return input(safe(text)).strip()
    except EOFError as exc:
        raise Cancelled("Input closed.") from exc


def choose(rows, label, message):
    for index, row in enumerate(rows, 1):
        say(f"{index}. {label(row)}")
    answer = prompt(message + " [number/q] ")
    if answer.isascii() and answer.isdecimal() and len(answer) < 10 and 1 <= int(answer) <= len(rows):
        return rows[int(answer) - 1]
    raise Cancelled("Selection cancelled.")


def game_matches(inventory, args, query=None, identifier=None, library=None):
    account = args.flag("user")
    library = library or (canonical(args.library) if args.flag("library") else None)
    return [game for game in inventory.games
            if (not account or game.shortcut.account == account)
            and (library is None or any(item.library == library for item in game.links) or
                 game.exe is not None and inside(game.exe, library))
            and (identifier is None or game.shortcut.appid == identifier)
            and (query is None or query.casefold() in game.shortcut.title.casefold())]


def selected_game(inventory, args):
    matches = game_matches(inventory, args, args.title, getattr(args, "appid", None))
    if not matches:
        raise Refusal("No matching shortcut. Check the title, account and library filters.")
    if len(matches) == 1:
        return matches[0]
    if not interactive(args):
        labels = [inventory.shortcut_identifiers(game) for game in matches]
        if args.flag("json"):
            raise Ambiguous(labels)
        for row in labels:
            say(f"{row['title']}  {row['appid']}  account {row['account']}")
        raise Refusal("Multiple matching shortcuts. Specify --appid and, if needed, --user.")
    return choose(matches, lambda g: f"{g.shortcut.title} · {g.shortcut.appid} · account {g.shortcut.account}",
                  "Select shortcut")


class Ambiguous(Refusal):
    def __init__(self, matches):
        super().__init__("Multiple matching shortcuts.")
        self.matches = matches


def item_data(inventory, assessment, *, meter):
    storage = assessment.storage
    row = {"path": str(storage.path), "kind": storage.kind, "appid": storage.appid,
           "library": str(storage.library), "title": inventory.title(storage),
           "classification": assessment.classification, "reasons": assessment.reasons,
           "eligible": assessment.reviewable, "default_selected": assessment.default,
           "prefix_confirmation": assessment.prefix_confirmation, "size": meter([storage.path])}
    if storage.kind == "prefix":
        row["installation_profile"] = inventory.profile(storage).details()
    return row



def game_data(inventory, game, meter, detailed=False):
    plan = game_plan(inventory, game)
    data = inventory.shortcut_identifiers(game)
    managed = {item.path for item in game.links}
    external = external_installation(game, managed)
    paths = managed | ({external} if external else set())
    permitted = [item.storage.path for item in plan.assessments if item.reviewable]
    shared = [item.storage.path for item in plan.assessments if item.classification in ("SHARED", "PROTECTED")]
    installations = {external} if external else set()
    for storage, associations in game.links.items():
        if any(row["role"] == "installation" for row in associations) and game.exe:
            profile = inventory.profile(storage)
            # Unverified or overlapping directories should not inflate the
            # installation size estimate.
            matches = [item.path for item in profile.installations if inside(game.exe.resolve(), item.path)]
            if matches:
                installations.add(max(matches, key=lambda path: len(path.parts)))
    installation_bytes = meter(installations)["allocated_bytes"]
    prefix_bytes = meter(item.path for item in game.links if item.kind == "prefix")["allocated_bytes"]
    nested_installation = meter(path for path in installations if any(inside(path, parent) for parent in managed))
    breakdown = {"installation_bytes": installation_bytes,
                 "proton_other_bytes": max(0, prefix_bytes - nested_installation["allocated_bytes"]),
                 "shader_bytes": meter(item.path for item in game.links if item.kind == "shader")["allocated_bytes"],
                 "artwork_bytes": meter(item.path for item in game.links if item.kind == "artwork")["allocated_bytes"]}
    data.update(executable=str(game.exe) if game.exe else None,
                launch_kind=game.kind,
                breakdown=breakdown,
                working_directory=str(game.working) if game.working else None,
                expected_launch_prefixes=[str(lib / "steamapps/compatdata" / str(game.shortcut.appid))
                                          for lib in inventory.steam.libraries],
                external_installation=str(external) if external else None,
                warnings=game.warnings + (["Storage is shared or protected."] if shared else []) +
                (["Steam metadata discovery is incomplete."] if not inventory.steam.complete else []),
                size=meter(paths), shared_size=meter(shared),
                estimated_safely_recoverable=meter(permitted)["estimated_reclaimable_bytes"])
    if detailed:
        if names := inventory.unresolved_summary(excluding=game):
            data["warnings"].append(f"Other shortcuts with unverified runtime dependencies · {names}")
        rows = []
        for assessment in plan.assessments:
            item = item_data(inventory, assessment, meter=meter)
            item["associations"] = game.links[assessment.storage]
            item["other_shortcuts"] = [inventory.shortcut_identifiers(other)
                                       for other in inventory.dependencies[assessment.storage] if other is not game]
            if assessment.storage.kind == "prefix" and item["installation_profile"]["ownership"] != "UNKNOWN":
                try:
                    found, warnings = saves.candidates(assessment.storage.path)
                    item["potential_save_files"] = [entry.relative for entry in found]
                    item["backup_logical_bytes"] = sum(entry.size for entry in found)
                    item["unbacked_user_data"] = saves.unbacked_user_data(
                        inventory.profile(assessment.storage), found)
                    item["save_warnings"] = warnings
                except (OSError, Refusal, RecursionError) as exc:
                    item["save_warnings"] = [str(exc)]
            rows.append(item)
        pids, unreadable = plan.processes([row.storage for row in plan.assessments])
        data.update(storage=rows, running_pids=pids, unreadable_pids=unreadable,
                    external_size=meter([external]) if external else None,
                    launch_options={"present": bool(game.shortcut.options), "arguments": "[redacted]",
                                    "prefix_overrides": {key: ("[redacted]" if "@" in str(value) else str(value))
                                                         for key, value in game.overrides.items()}},
                    related_installers=inventory.related_installers(game))
    return data


def print_games(data):
    say(f"{data['non_steam_count']} non-Steam shortcut(s) · "
        f"{data['non_steam_executables_found']} executable(s) found")
    for row in data["games"]:
        say(f"{row['title']} · {human(row['size']['allocated_bytes'])} · {row['appid']}")
        if "account" in row:
            say(f"  Account {row['account']} · shared/protected {human(row['shared_size']['allocated_bytes'])}")
            parts = row["breakdown"]
            say(f"  Install {human(parts['installation_bytes'])} · Proton {human(parts['proton_other_bytes'])}"
                f" · shader {human(parts['shader_bytes'])}")
        for warning in row.get("warnings", []):
            say("  " + warning)
    say(f"Associated storage (unique allocated) {human(data['associated_size']['allocated_bytes'])}")
    say(f"Shared/protected {human(data['shared_size']['allocated_bytes'])}")
    say(f"Estimated eligible recovery {human(data['estimated_recovery'])}")


def print_game(data):
    say(f"{data['title']} · AppID {data['appid']} · account {data['account']}")
    say(f"Executable  {data['executable'] or 'unresolved'}")
    say(f"Working directory  {data['working_directory'] or 'unspecified'}")
    say(f"Launch method  {data['launch_kind']}")
    say("Launch arguments  " + ("[redacted]" if data["launch_options"]["present"] else "none"))
    for key, path in data["launch_options"]["prefix_overrides"].items():
        say(f"  {key}  {path}")
    if data["external_installation"]:
        say(f"External storage (report-only) {human(data['external_size']['allocated_bytes'])}")
        say(f"  {data['external_installation']}")
    for path in data["expected_launch_prefixes"]:
        say(f"Expected launch prefix  {path}")
    for row in data["storage"]:
        print_item(row)
        for evidence in row["associations"]:
            say(f"  {evidence['role']} · {evidence['confidence']} · {evidence['evidence']}")
        for other in row["other_shortcuts"]:
            say(f"  Also referenced by {other['title']} (account {other['account']})")
        for path in row.get("potential_save_files", [])[:8]:
            say(f"  Potential save  {path}")
        if "backup_logical_bytes" in row:
            say(f"  Backup candidates {len(row['potential_save_files'])} · "
                f"{human(row['backup_logical_bytes'])} logical")
        print_user_data(row.get("unbacked_user_data", ()))
        for warning in row.get("save_warnings", []):
            say(f"  {warning}")
    for warning in data["warnings"] + data["size"]["measurement_warnings"]:
        say(warning)
    if data["related_installers"]:
        say("Related installer shortcuts  " + ", ".join(data["related_installers"]))
    say("Running process IDs  " + (", ".join(map(str, data["running_pids"])) or "none detected"))
    if data["unreadable_pids"]:
        say("Some processes could not be verified.")
    say(f"Estimated eligible recovery  {human(data['estimated_safely_recoverable'])}")


def print_item(row, index=""):
    size = f" · {human(row['size']['allocated_bytes'])}" if row["size"] is not None else ""
    say(f"{index}{row['kind']} · {row['classification']} · {row['title']}{size}")
    say(f"  {row['path']}")
    for reason in row["reasons"]:
        say(f"  {reason}")
    if "installation_profile" in row:
        print_installation_profile(row["installation_profile"])
    if row["prefix_confirmation"]:
        say("  Whole-prefix review requires confirmation of this exact path.")
    if row["size"]:
        for warning in row["size"]["measurement_warnings"]:
            say(f"  {warning}")


def print_installation_profile(profile):
    say(f"  Prefix ownership  {profile['ownership']}")
    for installation in profile["installations"]:
        say(f"  Installation  {installation['path']}")
        for evidence in installation["evidence"]:
            say(f"    {evidence}")
    if profile["physical_user_file_count"]:
        say(f"  Physical user or application data files  {profile['physical_user_file_count']}")
    for reason in profile["issues"]:
        say(f"  {reason}")
    for warning in profile["skipped_links"]:
        say(f"  {warning}")


def list_games(inventory, args, meter):
    games = game_matches(inventory, args, query=getattr(args, "title", None))
    rows = [game_data(inventory, game, meter) for game in games]
    all_paths = {item.path for game in games for item in game.links}
    all_paths.update(Path(row["external_installation"]) for row in rows if row["external_installation"])
    shared = set()
    eligible = set()
    for game in games:
        for item in game_plan(inventory, game).assessments:
            if item.classification in ("SHARED", "PROTECTED"):
                shared.add(item.storage.path)
            if item.reviewable:
                eligible.add(item.storage.path)
    if args.flag("all"):
        lib = canonical(args.library) if args.flag("library") else None
        for manifest in inventory.steam.manifests:
            if lib and lib != manifest.library:
                continue
            paths = [item.path for item in inventory.by_id[manifest.appid] if item.kind != "artwork"]
            if manifest.path.is_dir() and manifest.path.resolve() == manifest.path:
                paths.append(manifest.path)
            all_paths.update(paths)
            rows.append({"title": manifest.title, "appid": manifest.appid, "kind": "steam",
                         "size": meter(paths)})
    if args.sort == "size":
        key = lambda row: (-row["size"]["allocated_bytes"], row["title"].casefold())
    elif args.sort == "title":
        key = lambda row: (row["title"].casefold(), row["appid"])
    else:
        key = lambda row: (row["appid"], row["title"].casefold())
    rows.sort(key=key)
    output(args, {"games": rows, "non_steam_count": len(games),
                  "non_steam_executables_found": sum(not game.missing for game in games),
                  "associated_size": meter(all_paths),
                  "shared_size": meter(shared),
                  "estimated_recovery": meter(eligible)["estimated_reclaimable_bytes"],
                  "complete": inventory.steam.complete}, print_games)


def print_user_data(groups):
    if groups:
        say("Physical user files outside the proposed save backup")
        for group in groups:
            say(f"  {group['path']} · {group['files']} file(s) · "
                f"{human(group['logical_bytes'])} logical · {human(group['allocated_bytes'])} allocated")


def print_review(review, backup):
    say("Exact paths selected")
    for path in review["paths"]:
        say(f"  {path}")
    say(f"Estimated recovery  {human(review['size']['estimated_reclaimable_bytes'])}")
    for warning in review["size"]["measurement_warnings"]:
        say(warning)
    for prefix, rows in review["save_candidates"].items():
        say(f"Potential save files  {len(rows['files'])} · {human(rows['logical_bytes'])} logical")
        say(f"  {prefix}")
        for warning in rows["warnings"]:
            say(f"  {warning}")
    if review["save_candidates"]:
        say("Save discovery is heuristic. " + ("Verified backup required for detected files." if backup
                                                  else "Save backup is disabled. Save data may be lost."))
    for groups in review["unbacked_user_data"].values():
        print_user_data(groups)
    if review["running_pids"]:
        say(f"Associated processes are running  {review['running_pids']}")
    if review["unreadable_pids"]:
        say(f"Process state could not be verified  {review['unreadable_pids']}")


def selection(plan, rows, orphan=False):
    by_index = {index: item for index, item in enumerate(plan.assessments, 1)
                if item.reviewable}
    selected = {index for index, item in by_index.items() if item.default}
    if not by_index:
        raise Refusal("No entries have sufficient safety evidence for removal.")
    for index, row in enumerate(rows, 1):
        mark = "x" if index in selected else " " if index in by_index else "-"
        print_item(row, f"{index} [{mark}] ")
    while True:
        commands = ", shaders or group APPID" if orphan else ""
        answer = prompt(f"Toggle numbers{commands}, enter to review, q to cancel: ")
        if answer == "q":
            raise Cancelled("Removal cancelled.")
        if not answer:
            if selected:
                return [by_index[index].storage for index in sorted(selected)]
            say("Select at least one entry.")
            continue
        if answer == "shaders" and orphan:
            selected.update(index for index, item in by_index.items()
                            if item.storage.kind == "shader" and item.classification == "ORPHANED")
            say(f"Selected {sorted(selected)}")
            continue
        if orphan and re.fullmatch(r"group [0-9]{1,10}", answer):
            identifier = int(answer.split()[1])
            selected.update(index for index, item in by_index.items() if item.storage.appid == identifier)
            say(f"Selected {sorted(selected)}")
            continue
        values = answer.replace(",", " ").split()
        if all(value.isascii() and value.isdecimal() and len(value) < 10 and int(value) in by_index
               for value in values):
            selected.symmetric_difference_update(map(int, values))
            say(f"Selected {sorted(selected)}")
        else:
            say("Choose only eligible entry numbers.")


def removal_flow(inventory, plan, args, state, refresh, meter, *, orphan=False):
    rows = [item_data(inventory, item, meter=meter) for item in plan.assessments]
    dry = args.flag("dry_run") or args.flag("json")
    backup = not args.flag("no_backup")
    mode = "permanent" if args.flag("permanent") else "trash"
    names = inventory.unresolved_summary(excluding=plan.game) if not orphan else ""
    warnings = [f"Other shortcuts with unverified runtime dependencies · {names}"] if names else []
    if dry:
        if orphan:
            output(args, {"storage": rows, "complete": inventory.steam.complete, "mode": mode,
                          "backup_saves": backup}, lambda d: [print_item(row) for row in d["storage"]])
            return 0
        defaults = [item.storage for item in plan.assessments if item.default and
                    (not args.flag("library") or item.storage.library == canonical(args.library))]
        review = plan.review(defaults, backup=backup) if defaults else None
        data = {"game": inventory.shortcut_identifiers(plan.game), "storage": rows,
                "mode": mode, "backup_saves": backup, "review": review, "complete": inventory.steam.complete,
                "warnings": warnings}
        def render(data):
            say(data["game"]["title"])
            for warning in data["warnings"]:
                say(warning)
            for row in data["storage"]:
                print_item(row)
            if data["review"]:
                print_review(data["review"], backup)
            else:
                say("No default-selected storage.")
            say("Plan only.")
        output(args, data, render)
        return 0
    if not interactive(args):
        raise Refusal("Removal requires a terminal on stdin and stdout. Use --dry-run or --json for a plan.")
    if plan.game:
        say(plan.game.shortcut.title)
        for warning in [*plan.game.warnings, *warnings]:
            say(warning)
        installers = inventory.related_installers(plan.game)
        if installers:
            say("Related installer shortcuts  " + ", ".join(installers))
    selected = selection(plan, rows, orphan)
    review = plan.review(selected, backup=backup)
    print_review(review, backup)
    if review["running_pids"] or review["unreadable_pids"]:
        raise Refusal("Close the game or associated launcher and resolve process access before retrying.")
    if review["save_candidates"]:
        answer = prompt("Type saves to list candidate files, or press enter [q cancels]: ")
        if answer == "q":
            raise Cancelled("Removal cancelled.")
        if answer == "saves":
            for prefix, rows in review["save_candidates"].items():
                for relative in rows["files"]:
                    say(Path(prefix) / relative)
    if not backup and review["save_candidates"] and prompt("Type SKIP BACKUP to accept possible save loss: ") != "SKIP BACKUP":
        raise Cancelled("Removal cancelled.")
    verb = "PERMANENTLY DELETE" if mode == "permanent" else "TRASH"
    confirmed_prefixes = []
    for path in sorted(plan.prefix_confirmations):
        say(f"Review all detected installations in {path}")
        print_installation_profile(plan.prefix_profiles[inventory.by_path[path]].details())
        token = f"{verb} PREFIX {safe(path)}"
        if prompt(f"Type {token} to confirm this whole prefix, or q to cancel: ") != token:
            raise Cancelled("Removal cancelled.")
        confirmed_prefixes.append(path)
    acknowledged_user_data = []
    for path in sorted(plan.user_data_confirmations):
        token = f"ACKNOWLEDGE USER DATA {safe(path)}"
        if prompt(f"Type {token} to proceed with unbacked files, or q to cancel: ") != token:
            raise Cancelled("Removal cancelled.")
        acknowledged_user_data.append(path)
    token = f"{verb} {plan.token}"
    if prompt(f"Type {token} to confirm, or q to cancel: ") != token:
        raise Cancelled("Removal cancelled.")
    progress(args, "Revalidating metadata, processes and reviewed paths…")
    result = execute(plan, selected, refresh, state, mode=mode, backup=backup,
                     backup_folder=saves.backup_root(args.flag("backup_dir")),
                     confirmed_prefixes=confirmed_prefixes, acknowledged_user_data=acknowledged_user_data)
    say(f"Operation {result['id']} · {result['status']}")
    for item in result["targets"]:
        say(f"  {item['status']}  {item['path']}")
        if item.get("trash_path"):
            say(f"    Trash path  {item['trash_path']}")
    if result.get("error"):
        print(safe(result["error"]), file=sys.stderr)
    if "estimated_reclaimable_bytes" in result:
        say(f"Estimated recovery  {human(result['estimated_reclaimable_bytes'])}" +
            (" after emptying these Trash items" if mode == "trash" else ""))
    for change in result["available_space_change"]:
        say(f"Available space change  {human(change['bytes'])} at {change['path']}")
    if result["backup"]:
        say(f"Verified backup {result['backup']['id']} · {human(result['backup']['bytes'])}")
    if plan.game and result["status"] == "complete":
        say(GAMING_MODE)
        if installers:
            say("Review additional installer shortcuts  " + ", ".join(installers))
    return {"complete": 0, "interrupted": 3, "failed": 1}[result["status"]]


def doctor(steam, args, folder, state):
    available = [str(path) for path, present in steam.libraries.items() if present]
    unavailable = [str(path) for path, present in steam.libraries.items() if not present]
    diagnostics = steam.diagnostics
    shortcut_counts, shortcut_issues = Inventory(steam).shortcut_diagnostics()
    if args.redacted:
        shortcut_issues = [{"kind": item["kind"], "reasons": item["reasons"], "recognised": item["recognised"],
                            "blocks_globally": False, "affected_storage": len(item["affected_storage"]),
                            "orphan_prefix_review": item["orphan_prefix_review"]} for item in shortcut_issues]
    target = next((path for path in (folder, *folder.parents) if path.exists()), folder)
    backup_check = (not any(inside(folder.resolve(), lib) for lib in steam.libraries) and
                    target.is_dir() and os.access(target, os.W_OK | os.X_OK) and
                    folder.resolve() == folder and
                    (not folder.exists() or folder.stat().st_uid == os.geteuid()
                     and not folder.stat().st_mode & 0o077))
    interrupted = 0
    journal = state.path / "journal"
    if journal.is_dir() and journal.resolve() == journal:
        for path in journal.glob("*.json"):
            try:
                interrupted += read_json(path).get("status") != "complete"
            except (OSError, ValueError, Refusal):
                interrupted += 1
    trash_volumes = []
    mounted = mounts()
    for library, present in sorted(steam.libraries.items()):
        if not present:
            continue
        ready = False
        try:
            with directory(library / "steamapps") as parent:
                trash, _ = trash_location(library / "steamapps/compatdata/1", parent, mounted)
            ancestor = next(candidate for candidate in (trash, *trash.parents) if candidate.exists())
            ready = trash.resolve() == trash and os.access(ancestor, os.W_OK | os.X_OK)
            if trash.exists():
                ready = ready and trash.is_dir() and trash.stat().st_uid == os.geteuid() and (
                    not trash.stat().st_mode & 0o077)
        except (Refusal, OSError, RuntimeError):
            pass
        trash_volumes.append({"library": "[redacted]" if args.redacted else str(library),
                              "likely_writable": ready})
    _, unreadable = snapshot()
    data = {"complete": steam.complete,
            "steam_roots": len(steam.roots) if args.redacted else list(map(str, steam.roots)),
            "available_libraries": len(available) if args.redacted else available,
            "unavailable_libraries": len(unavailable) if args.redacted else unavailable,
            "accounts": len(steam.accounts) if args.redacted else
            [{"root": str(root), "id": account} for root, account in sorted(steam.accounts)],
            "shortcuts": len(steam.shortcuts), "manifests": len(steam.manifests),
            "shortcut_counts": shortcut_counts, "shortcut_issues": shortcut_issues,
            "discovery_blocks_globally": not steam.complete,
            "compatibility_mappings": len(steam.mappings),
            "prefixes": sum(item.kind == "prefix" for item in steam.storage),
            "shader_caches": sum(item.kind == "shader" for item in steam.storage),
            "binary_vdf_errors": sum(Path(row["path"]).name in {"shortcuts.vdf", "appinfo.vdf"}
                                     for row in diagnostics),
            "diagnostics": [{"blocking": row["blocking"], "message": "Discovery issue (details redacted)"}
                            for row in diagnostics] if args.redacted else diagnostics,
            "backup_directory": "[redacted]" if args.redacted else str(folder),
            "backup_directory_writable": backup_check,
            "trash": trash_volumes,
            "unreadable_same_user_processes": len(unreadable),
            "optional_dependencies": {tool: bool(shutil.which(tool)) for tool in ("zenity", "curl", "gio")},
            "incomplete_operations": interrupted,
            "disabled_features": (["storage removal", "inventory updates", "save restoration"]
                                  if not steam.complete else
                                  ["storage removal", "save restoration"] if unreadable else [])}

    def render(value):
        for key, label in (("steam_roots", "Steam roots"), ("available_libraries", "Available libraries"),
                           ("unavailable_libraries", "Unavailable libraries"), ("accounts", "Steam accounts")):
            entries = value[key]
            if isinstance(entries, list):
                say(f"{label}  {len(entries)}")
                for entry in entries:
                    say(f"  {entry['id']}  {entry['root']}" if isinstance(entry, dict) else f"  {entry}")
            else:
                say(f"{label}  {entries}")
        for key in ("shortcuts", "manifests", "compatibility_mappings", "prefixes", "shader_caches",
                    "binary_vdf_errors", "incomplete_operations", "backup_directory",
                    "backup_directory_writable", "unreadable_same_user_processes", "optional_dependencies"):
            say(f"{key.replace('_', ' ').capitalize()}  {value[key]}")
        for key, count in value["shortcut_counts"].items():
            say(f"Shortcuts · {key}  {count}")
        for issue in value["shortcut_issues"]:
            label = (f"{issue['title']} (AppID {issue['appid']}, account {issue['account']})"
                     if "title" in issue else "Shortcut details redacted")
            recognised = f" · recognised {issue['recognised']}" if issue["recognised"] else ""
            say(f"{label} · {issue['kind']}{recognised} · scoped review")
            for reason in issue["reasons"]:
                say(f"  {reason}")
            if isinstance(issue["affected_storage"], list):
                for affected in issue["affected_storage"]:
                    say(f"  {affected['path']} · {', '.join(affected['evidence'])}")
            if issue["orphan_prefix_review"]:
                say("  Unreferenced prefixes require whole-prefix review.")
        for entry in value["trash"]:
            say(f"Trash  {entry['library']} · {'likely available' if entry['likely_writable'] else 'unavailable'}")
        for issue in value["diagnostics"]:
            say(issue["message"])
            if issue.get("path"):
                say(f"  {issue['path']}")
        if value["disabled_features"]:
            say("Disabled by discovery or process checks  " + ", ".join(value["disabled_features"]))
    output(args, data, render)
    return 0 if steam.complete else 1


def print_backups(data):
    for row in data["backups"]:
        owner = row.get("owner") or {}
        say(f"{row['id']} · {row['status']} · {owner.get('title', 'orphan review')} · "
            f"{human(row.get('bytes', 0))}")
    if not data["backups"]:
        say("No save backups found.")


def restore(inventory, args, folder, state, refresh):
    identifier = args.backup_id
    if not identifier:
        lately = [row for row in saves.backups(folder) if row["status"] == "verified"]
        if not interactive(args):
            output(args, {"backups": lately}, print_backups)
            return 0
        if not lately:
            say("No verified backups found.")
            return 0
        identifier = choose(lately, lambda row: f"{row['id']} · {row['created']} · {human(row['bytes'])}",
                            "Select backup")["id"]
    manifest, plan = saves.restore_plan(folder, identifier, inventory)
    prefixes = [Path(row["original"]) for row in manifest["prefixes"]]
    for prefix in prefixes:
        no_mounts(prefix, mounts())
    hits, unknown = running(prefixes, {int(prefix.name) for prefix in prefixes})
    data = {"backup_id": identifier, "files": [str(row[1]) for row in plan],
            "logical_bytes": manifest["bytes"], "running_pids": hits, "unreadable_pids": unknown}
    def render(value):
        say(f"Restore {len(value['files'])} file(s) · {human(value['logical_bytes'])}")
        for name in value["files"]:
            say(f"  {name}")
    output(args, data, render)
    if args.flag("dry_run") or args.flag("json"):
        return 0
    if not interactive(args):
        raise Refusal("Restore requires a terminal on stdin and stdout.")
    if hits or unknown:
        raise Refusal("Associated processes are running or process state could not be verified.")
    if prompt(f"Type RESTORE {identifier} to confirm, or q to cancel: ") != f"RESTORE {identifier}":
        raise Cancelled("Restore cancelled.")
    if os.geteuid() == 0:
        raise Refusal("Run restoration as the deck user, without sudo.")
    with state.lock():
        _, current = saves.restore_plan(folder, identifier, Inventory(refresh()))
        if plan != current:
            raise Refusal("Restore destinations changed. Review a new plan.")
        for prefix in prefixes:
            no_mounts(prefix, mounts())
        hits, unknown = running(prefixes, {int(prefix.name) for prefix in prefixes})
        if hits or unknown:
            raise Refusal("Process state changed. Review a new plan.")
        say(f"Restored {saves.restore_files(current)} file(s).")
    return 0


def load_history(state):
    try:
        return state.history()
    except (OSError, ValueError, Refusal, AttributeError) as exc:
        print(safe(f"Inventory history unavailable: {exc}"), file=sys.stderr)
        return {}


def run(args):
    command = args.command
    if command is None:
        if interactive(args):
            return menu(args)
        command = "list"
        args = Arguments(**{**vars(args), "command": command, "sort": "size"})
    state = State()
    folder = saves.backup_root(args.flag("backup_dir"))
    if command == "inventory":
        if args.action == "clear":
            if os.geteuid() == 0:
                raise Refusal("Clear inventory as the deck user, without sudo.")
            if not interactive(args):
                raise Refusal("Clearing inventory requires an interactive terminal.")
            if prompt("Type CLEAR INVENTORY to confirm, or q to cancel: ") != "CLEAR INVENTORY":
                raise Cancelled("Inventory clear cancelled.")
            state.clear()
            say("Inventory cleared.")
            return 0
        data = state.history()
        output(args, data, lambda value: say(json.dumps(value, indent=2)))
        return 0
    if command == "backups":
        output(args, {"backups": saves.backups(folder)}, print_backups)
        return 0
    roots = [args.steam_root] if args.flag("steam_root") else []
    libraries = [args.library] if args.flag("library") else []

    # Optional name lookups never participate in destructive revalidation.
    def refresh():
        return discover(roots, libraries, deep=args.flag("deep"))

    progress(args, "Reading Steam metadata…")
    if command == "doctor":
        return doctor(discover(roots, libraries, names=True, deep=args.flag("deep")), args, folder, state)
    steam = refresh()
    if not args.flag("json"):
        for problem in steam.diagnostics:
            prefix = "Incomplete discovery" if problem["blocking"] else "Advisory"
            print(safe(f"{prefix}: {problem['message']}"), file=sys.stderr)
    inventory = Inventory(steam, load_history(state))
    meter = Meter(mounts())
    if command in {"list", "search", "scan"} and not args.flag("dry_run"):
        try:
            if any(inside(state.path.resolve(), lib) for lib in steam.libraries):
                raise Refusal("Inventory must be stored outside all Steam libraries.")
            state.update(inventory)
        except (OSError, ValueError, Refusal) as exc:
            print(safe(f"Inventory was not updated: {exc}"), file=sys.stderr)
            if command == "scan":
                return 1
    if command in {"list", "search"}:
        progress(args, "Measuring associated allocated storage…")
        list_games(inventory, args, meter)
        return 0 if steam.complete else 1
    if command in {"inspect", "remove"}:
        game = selected_game(inventory, args)
        if command == "inspect":
            progress(args, "Measuring selected game and looking for save files…")
            output(args, game_data(inventory, game, meter, True), print_game)
            return 0 if steam.complete else 1
        plan = game_plan(inventory, game)
        if libraries:
            plan.assessments = [row for row in plan.assessments if row.storage.library == canonical(libraries[0])]
        return removal_flow(inventory, plan, args, state, refresh, meter)
    if command == "restore":
        return restore(inventory, args, folder, state, refresh)
    kind = {"shaders": "shader", "prefixes": "prefix"}.get(command)
    library = canonical(libraries[0]) if libraries else None
    plan = orphan_plan(inventory, kind, library)
    if command == "orphans":
        plan.assessments = [row for row in plan.assessments if row.classification not in ("ACTIVE", "SHARED")
                            or any(game.unresolved or game.overrides for game in inventory.dependencies[row.storage])]
    cleanup = args.flag("clean") or command == "orphans" and interactive(args) and any(
        item.reviewable for item in plan.assessments)
    progress(args, "Measuring storage entries…")
    if cleanup or args.flag("dry_run"):
        return removal_flow(inventory, plan, args, state, refresh, meter, orphan=True)
    rows = [item_data(inventory, item, meter=meter) for item in plan.assessments]
    data = {"storage": rows, "complete": steam.complete,
            "counts": {"shortcuts": len(steam.shortcuts), "manifests": len(steam.manifests),
                       "prefixes": sum(row["kind"] == "prefix" for row in rows),
                       "shaders": sum(row["kind"] == "shader" for row in rows)},
            "allocated": meter([item.storage.path for item in plan.assessments]),
            "reviewable": meter([item.storage.path for item in plan.assessments if item.reviewable])}
    def render(value):
        say(f"{len(value['storage'])} storage entries · {human(value['allocated']['allocated_bytes'])} allocated")
        say(f"Estimated reviewable recovery  {human(value['reviewable']['estimated_reclaimable_bytes'])}")
        for row in value["storage"]:
            print_item(row)
    output(args, data, render)
    return 0 if steam.complete else 1


def menu(args):
    actions = [("List non-Steam games", ["list"]), ("Search and remove a game", ["remove"]),
               ("Inspect a game", ["inspect"]), ("Review orphaned prefixes", ["prefixes", "--clean"]),
               ("Review orphaned shader caches", ["shaders", "--clean"]),
               ("Review reclaimable storage", ["orphans"]), ("Manage save backups", ["restore"]),
               ("Diagnostics", ["doctor"]), ("Quit", [])]
    while True:
        action = choose(actions, lambda row: row[0], "deckclean")
        if not action[1]:
            return 0
        parsed = parser().parse_args(action[1] + (["--appid", "1"] if action[1][0] in
                                                 ("remove", "inspect") else []), namespace=Arguments())
        for key, value in vars(args).items():
            if key != "command":
                setattr(parsed, key, value)
        if action[1][0] in ("remove", "inspect"):
            parsed.title = prompt("Game title, or q to cancel: ")
            parsed.appid = None
            if parsed.title in ("", "q"):
                continue
        try:
            run(parsed)
        except (Cancelled, Refusal, OSError, ValueError) as exc:
            print(safe(exc), file=sys.stderr)


def main(argv=None):
    top = parser()
    args = top.parse_args(argv, namespace=Arguments())
    validate(top, args)
    try:
        return run(args)
    except (Cancelled, KeyboardInterrupt) as exc:
        error, code = str(exc) or "Cancelled.", 3
    except Ambiguous as exc:
        output(args, {"error": str(exc), "matches": exc.matches}, lambda row: say(row["error"]))
        return 4
    except (Refusal, PermissionError) as exc:
        error, code = str(exc), 4
    except (OSError, ValueError, RecursionError, RuntimeError) as exc:
        error, code = str(exc), 1
        if args.flag("debug"):
            traceback.print_exc()
    print(safe(error), file=sys.stderr)
    if args.flag("json"):
        print(json.dumps({"schema_version": SCHEMA, "error": error, "status": code}, ensure_ascii=True))
    return code
