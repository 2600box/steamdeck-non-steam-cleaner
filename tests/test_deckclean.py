"""Tests use explicit synthetic Steam roots and isolated XDG paths."""
import json
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from deckcleanlib import saves, vdf
from deckcleanlib.fs import Refusal
from deckcleanlib.inventory import Inventory, measure
from deckcleanlib.processes import running, snapshot
from deckcleanlib.removal import checked_target, execute, game_plan, orphan_plan
from deckcleanlib.state import State
from deckcleanlib.steam import Storage, appid, discover, gameid

REPO = Path(__file__).resolve().parents[1]
A = 3245187291
B = 3987654321
C = 3355522222

# Subprocess tests run the real CLI with the fixture's process table. The
# production launcher always uses /proc and has no override flag.
CLI_BOOT = """
from functools import partial
from pathlib import Path
from unittest.mock import patch
import sys
from deckcleanlib.cli import main
from deckcleanlib.processes import running, snapshot

proc = Path(sys.argv.pop(1))
with patch("deckcleanlib.removal.running", partial(running, proc=proc)), \
     patch("deckcleanlib.removal.snapshot", partial(snapshot, proc=proc)), \
     patch("deckcleanlib.cli.running", partial(running, proc=proc)), \
     patch("deckcleanlib.cli.snapshot", partial(snapshot, proc=proc)):
    raise SystemExit(main())
"""


def binary(obj):
    out = bytearray()
    for key, value in obj.items():
        kind = 0 if isinstance(value, dict) else 2 if isinstance(value, int) else 1
        out.extend(bytes((kind,)) + key.encode() + b"\0")
        if kind == 0:
            out.extend(binary(value))
        elif kind == 2:
            out.extend(struct.pack("<I", value & 0xffffffff))
        else:
            out.extend(os.fsencode(value) + b"\0")
    return bytes(out) + b"\x08"


def write(path, data=b"fixture"):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def quoted(value):
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "Steam Ü 'storage'"
        self.media = self.base / "Card 1"
        self.state = State(self.base / "state")
        self.backup = self.base / "data/backups"
        self.env = {**os.environ, "HOME": str(self.base), "XDG_DATA_HOME": str(self.base / "data"),
                    "XDG_STATE_HOME": str(self.base / "state-home")}
        patcher = patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.proc = self.base / "proc"
        self.proc.mkdir()
        for name, function in (("running", running), ("snapshot", snapshot)):
            patcher = patch(f"deckcleanlib.removal.{name}",
                            side_effect=lambda *args, function=function: function(*args, proc=self.proc))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.rows = {}
        self.write_accounts("42")
        self.libraries()
        self.mapping()

    def libraries(self, *paths):
        values = [self.root, *paths]
        write(self.root / "steamapps/libraryfolders.vdf", '"libraryfolders" { ' + " ".join(
            f'"{index}" {{ "path" {quoted(path)} "apps" {{}} }}' for index, path in enumerate(values)) + " }")

    def mapping(self, *ids):
        write(self.root / "config/config.vdf", '"InstallConfigStore" { "Software" { "Valve" '
              '{ "Steam" { "CompatToolMapping" { ' + " ".join(f'"{item}" {{ "name" "proton" }}'
                                                              for item in ids) + " } } } } }")

    def write_accounts(self, user):
        rows = self.rows.setdefault(user, {})
        write(self.root / "userdata" / user / "config/shortcuts.vdf", binary({"shortcuts": rows}))

    def shortcut(self, identifier, exe, title="Example", user="42", work="", options="", icon=""):
        rows = self.rows.setdefault(user, {})
        rows[str(len(rows))] = {"AppName": title, "Exe": quoted(exe), "appid": identifier,
                                "StartDir": quoted(work) if work else "", "LaunchOptions": options,
                                "Icon": icon, "ShortcutPath": "", "tags": {"0": "Games"}}
        self.write_accounts(user)

    def prefix(self, identifier, library=None):
        path = (library or self.root) / "steamapps/compatdata" / str(identifier)
        (path / "pfx/drive_c/windows").mkdir(parents=True, exist_ok=True)
        return path

    def game(self, installation=A, launch=A, title="Example"):
        prefix = self.prefix(installation)
        executable = write(prefix / "pfx/drive_c/Games/Example/Game.exe")
        self.prefix(launch)
        self.shortcut(launch, executable, title)
        return prefix, executable

    def shader(self, identifier, library=None):
        return write((library or self.root) / "steamapps/shadercache" / str(identifier) / "cache.bin").parent

    def discovery(self):
        return discover([self.root])

    def inventory(self):
        return Inventory(self.discovery(), self.state.history())

    def plan(self, inventory=None):
        inventory = inventory or self.inventory()
        return game_plan(inventory, inventory.games[0])

    def cli_command(self, *args):
        return [sys.executable, "-c", CLI_BOOT, str(self.proc), "--steam-root", str(self.root), *args]

    def cli(self, *args, status=0):
        proc = subprocess.run(self.cli_command(*args), cwd=REPO, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8)
        self.assertEqual(proc.returncode, status, (proc.stdout, proc.stderr))
        return proc.stdout


class MetadataTests(Fixture):
    def test_normal_steam_game(self):
        write(self.root / "steamapps/appmanifest_10.acf",
              '"AppState" { "appid" "10" "name" "Steam example" "installdir" "Native" }')
        prefix = self.prefix(10)
        shader = self.shader(10)
        inventory = self.inventory()
        self.assertEqual(inventory.steam.manifests[0].title, "Steam example")
        for path in (prefix, shader):
            self.assertEqual(inventory.assess(inventory.by_path[path]).classification, "PROTECTED")
        self.assertEqual(json.loads(self.cli("list", "--all", "--json"))["games"][0]["kind"], "steam")

    def test_own_launch_prefix_without_mapping(self):
        prefix, _ = self.game()
        plan = self.plan()
        self.assertEqual(len(plan.assessments), 1)
        self.assertEqual(plan.assessments[0].storage.path, prefix)
        self.assertTrue(plan.assessments[0].default)
        self.assertEqual({row["role"] for row in plan.game.links[plan.assessments[0].storage]},
                         {"installation", "launch"})

    def test_separate_launch_and_installation_prefixes_and_shaders(self):
        prefix, _ = self.game(A, B)
        self.shader(A)
        self.shader(B)
        plan = self.plan()
        self.assertEqual({item.storage.appid for item in plan.assessments}, {A, B})
        self.assertEqual(len(plan.assessments), 4)
        self.assertTrue(all(item.default for item in plan.assessments))
        item = plan.inventory.by_path[prefix]
        self.assertEqual(plan.game.links[item][0]["role"], "installation")

    def test_edited_renamed_installer_retains_appid(self):
        prefix, exe = self.game(title="Windows Installer")
        self.rows["42"]["0"].update(AppName="Renamed Game", Exe=quoted(exe))
        self.write_accounts("42")
        game = self.inventory().games[0]
        self.assertEqual((game.shortcut.title, game.shortcut.appid), ("Renamed Game", A))
        self.assertEqual(next(iter(game.links)).path, prefix)

    def test_removed_installer_is_detected_as_shared_when_still_registered(self):
        prefix, exe = self.game(A, B)
        installer = write(self.base / "Outside" / "setup.exe")
        self.shortcut(A, installer, "Example Installer")
        plan = self.plan()
        self.assertIn("Example Installer", plan.inventory.related_installers(plan.game))
        self.assertFalse(plan.inventory.assess(plan.inventory.by_path[prefix], plan.game).reviewable)

    def test_shared_prefix_cross_account(self):
        prefix, exe = self.game()
        self.shortcut(B, exe, "Alternative", user="99", work=exe.parent)
        inventory = self.inventory()
        self.assertEqual(len(inventory.steam.accounts), 2)
        assessment = inventory.assess(inventory.by_path[prefix], inventory.games[0])
        self.assertEqual(assessment.classification, "SHARED")
        self.assertFalse(assessment.reviewable)
        info = json.loads(self.cli("inspect", "--appid", str(A), "--user", "42", "--json"))
        self.assertEqual(info["storage"][0]["other_shortcuts"][0]["account"], "99")

    def test_shared_launcher_with_games(self):
        prefix = self.prefix(A)
        exe = write(prefix / "pfx/drive_c/Program Files/Epic Games Launcher/Launcher.exe")
        write(prefix / "pfx/drive_c/Games/Game 1/game.exe")
        write(prefix / "pfx/drive_c/Games/Game 2/game.exe")
        self.shortcut(A, exe, "Epic Games Launcher")
        self.assertEqual(self.plan().assessments[0].classification, "PROTECTED")

    def test_additional_install_in_prefix(self):
        prefix, _ = self.game()
        write(prefix / "pfx/drive_c/Games/Another/Game.exe")
        self.assertEqual(self.plan().assessments[0].classification, "PROTECTED")

    def test_proton_steam_stub_is_allowed_but_windows_steam_install_is_protected(self):
        prefix, _ = self.game()
        stub = prefix / "pfx/drive_c/Program Files (x86)/Steam"
        write(stub / "steam.exe")
        write(stub / "steamclient64.dll")
        self.assertTrue(self.plan().assessments[0].reviewable)
        write(stub / "steamapps/common/Other Game/Game.exe")
        self.assertEqual(self.plan().assessments[0].classification, "PROTECTED")

    def test_external_installation_and_artwork(self):
        exe = write(self.base / "Game With Spaces" / "run.exe")
        custom_art = write(self.base / "art.png")
        self.shortcut(B, exe, icon=str(custom_art))
        self.prefix(B)
        grid = self.root / "userdata/42/config/grid"
        art = write(grid / f"{gameid(B)}_hero.png")
        self.assertEqual(json.loads(self.cli("inspect", "Example", "--json"))["external_installation"],
                         str(exe.parent))
        self.assertIn(art, {row.storage.path for row in self.plan().assessments})
        self.assertNotIn(custom_art, {row.storage.path for row in self.plan().assessments})

    def test_missing_executable(self):
        prefix, exe = self.game()
        exe.unlink()
        item = self.plan().assessments[0]
        self.assertEqual(item.classification, "MISSING_EXECUTABLE")
        self.assertFalse(item.reviewable)
        self.assertEqual(item.storage.path, prefix)

    def test_multiple_libraries_symlink_and_unavailable(self):
        self.prefix(A, self.media)
        alias = self.base / "SD alias"
        alias.symlink_to(self.media, target_is_directory=True)
        root_alias = self.base / "Steam alias"
        root_alias.symlink_to(self.root, target_is_directory=True)
        unavailable = self.base / "Unavailable microSD"
        self.libraries(self.media, alias, root_alias, unavailable)
        found = discover([root_alias])
        self.assertEqual(found.roots, [self.root])
        self.assertEqual(found.libraries, {self.root: True, self.media: True, unavailable: False})
        self.assertFalse(found.complete)
        self.assertEqual(orphan_plan(Inventory(found)).assessments[0].classification, "UNRESOLVED")

    def test_incomplete_library_index(self):
        write(self.root / "steamapps/libraryfolders.vdf",
              f'"libraryfolders" {{ "0" {{ "path" {quoted(self.root)} "apps" {{ "123" "0" }} }} }}')
        self.assertFalse(self.discovery().complete)

    def test_malformed_binary_in_other_account(self):
        self.game()
        write(self.root / "userdata/99/config/shortcuts.vdf", b"\0shortcuts\0\x01broken")
        self.assertFalse(self.discovery().complete)
        self.assertFalse(self.plan().assessments[0].reviewable)
        data = json.loads(self.cli("doctor", "--json", "--redacted", status=1))
        self.assertEqual(data["binary_vdf_errors"], 1)
        self.assertNotIn(str(self.root), json.dumps(data))

    def test_missing_config_blocks_removal_and_state_update(self):
        prefix = self.prefix(A)
        (self.root / "config/config.vdf").unlink()
        inventory = self.inventory()
        self.state.update(inventory)
        self.assertFalse(inventory.assess(inventory.by_path[prefix]).reviewable)
        self.assertIsNone(self.state.history()["last_successful_scan"])

    def test_signed_and_unsigned_identifiers(self):
        signed = A - (1 << 32)
        prefix = self.prefix(A)
        exe = write(prefix / "pfx/drive_c/Game/run.exe")
        self.shortcut(signed, exe)
        self.assertEqual(appid(signed), A)
        self.assertEqual(self.inventory().games[0].shortcut.appid, A)
        self.assertIn(str(A), self.cli("inspect", "--appid", str(signed)))

    def test_custom_compat_data_override(self):
        prefix = self.prefix(A)
        exe = write(self.base / "External Game/run.exe")
        self.shortcut(B, exe, options=f'env STEAM_COMPAT_DATA_PATH={quoted(prefix)} gamemoderun %command%')
        plan = self.plan()
        self.assertEqual(plan.game.overrides, {"STEAM_COMPAT_DATA_PATH": prefix})
        self.assertEqual(plan.assessments[0].storage.path, prefix)
        self.assertFalse(plan.assessments[0].reviewable)

    def test_custom_wineprefix_override(self):
        prefix = self.prefix(A)
        exe = write(self.base / "External Game/run.exe")
        self.shortcut(B, exe, options=f'WINEPREFIX={quoted(prefix / "pfx")} %command%')
        self.assertEqual(self.plan().game.overrides["WINEPREFIX"], prefix / "pfx")
        self.assertEqual(self.plan().assessments[0].classification, "PROTECTED")

    def test_quotes_unicode_and_casefold(self):
        prefix = self.prefix(A)
        exe = write(prefix / 'pfx/drive_c/Games/Été "Noël"/l\'été.exe')
        self.shortcut(A, exe, "ÉTÉ")
        found = json.loads(self.cli("search", "été", "--json"))
        self.assertEqual(found["games"][0]["executable"], str(exe))
        self.assertTrue(self.plan().assessments[0].reviewable)

    def test_duplicate_title_requires_selection(self):
        self.game()
        self.shortcut(B, write(self.base / "Other" / "run.exe"))
        found = json.loads(self.cli("remove", "exam", "--json", status=4))
        self.assertEqual(len(found["matches"]), 2)

    def test_shell_metacharacters_are_never_executed(self):
        exe = write(self.base / "Safe file.exe")
        marker = self.base / "unsafe"
        self.shortcut(A, exe, options=f'%command% ; touch {quoted(marker)} $(id)')
        self.assertTrue(self.inventory().games[0].unresolved)
        self.cli("inspect", "Example")
        self.assertFalse(marker.exists())

    def test_local_appinfo_is_advisory(self):
        kv = binary({"appinfo": {"common": {"name": "Historic Steam title"}}})
        record = b"\0" * 60 + kv
        write(self.root / "appcache/appinfo.vdf", struct.pack("<IIII", 0x07564428, 1, 123, len(record))
              + record + b"\0" * 4)
        self.assertEqual(discover([self.root], names=True).names[123], "Historic Steam title")
        self.assertEqual(self.discovery().names, {})
        self.assertEqual(vdf.text_vdf('// comment\n"LibraryFolders" { "0" "/media/a" }'),
                         {"libraryfolders": {"0": "/media/a"}})


class OrphanAndSafetyTests(Fixture):
    def test_orphan_prefix_with_saves_and_stale_mapping(self):
        prefix = self.prefix(A)
        saved = write(prefix / "pfx/drive_c/users/steamuser/Saved Games/game/a.sav")
        self.mapping(A)
        plan = orphan_plan(self.inventory())
        row = plan.assessments[0]
        self.assertEqual(row.classification, "STALE_MAPPING")
        self.assertTrue(row.reviewable)
        self.assertFalse(row.default)
        review = plan.review([row.storage])
        self.assertIn(str(saved.relative_to(prefix)), review["save_candidates"][str(prefix)]["files"])

    def test_orphan_shader(self):
        shader = self.shader(10)
        row = orphan_plan(self.inventory()).assessments[0]
        self.assertEqual(row.storage.path, shader)
        self.assertEqual(row.classification, "ORPHANED")
        self.assertTrue(row.reviewable)

    def test_shader_of_live_installation_is_not_orphaned(self):
        self.game(A, B)
        shader = self.shader(A)
        inventory = self.inventory()
        self.assertEqual(inventory.assess(inventory.by_path[shader]).classification, "ACTIVE")

    def test_live_process_blocks_removal(self):
        prefix, _ = self.game()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
                                 env={**self.env, "STEAM_COMPAT_DATA_PATH": str(prefix)})
        self.addCleanup(child.wait, timeout=5)
        self.addCleanup(child.terminate)
        (self.proc / str(child.pid)).symlink_to(Path("/proc") / str(child.pid), target_is_directory=True)
        plan = self.plan()
        selected = [item.storage for item in plan.assessments]
        self.assertIn(child.pid, plan.review(selected)["running_pids"])
        with self.assertRaisesRegex(Refusal, "processes are running"):
            execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertTrue(prefix.exists())

    def test_unreadable_process_environment_is_a_safety_blocker(self):
        prefix, _ = self.game()
        pid = self.proc / "123"
        write(pid / "status", f"Uid:\t{os.geteuid()}\n")
        write(pid / "cmdline", b"unverifiable\0")
        write(pid / "environ", b"")
        read = Path.read_bytes

        def denied(path):
            if path == pid / "environ":
                raise PermissionError("Process environment is unreadable")
            return read(path)

        plan = self.plan()
        selected = [item.storage for item in plan.assessments]
        with patch.object(Path, "read_bytes", denied):
            self.assertEqual(plan.review(selected)["unreadable_pids"], [123])
            with self.assertRaisesRegex(Refusal, "Could not verify process state"):
                execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertTrue(prefix.exists())

    def test_symlink_storage_entry_is_refused(self):
        outside = self.base / "Outside"
        write(outside / "valuable")
        parent = self.root / "steamapps/compatdata"
        parent.mkdir()
        (parent / str(A)).symlink_to(outside, target_is_directory=True)
        self.assertFalse(self.discovery().complete)
        self.assertEqual(self.discovery().storage, [])
        self.assertTrue((outside / "valuable").is_file())

    def test_symlink_host_documents_and_nested_links(self):
        prefix, _ = self.game()
        host = write(self.base / "Host Documents/private.sav")
        docs = prefix / "pfx/drive_c/users/steamuser/Documents"
        docs.parent.mkdir(parents=True)
        docs.symlink_to(host.parent, target_is_directory=True)
        entries, warnings = saves.candidates(prefix)
        self.assertNotIn("private.sav", [entry.relative for entry in entries])
        self.assertIn("Documents", warnings[0])
        plan = self.plan()
        selected = [row.storage for row in plan.assessments]
        plan.review(selected)
        result = execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertEqual(result["status"], "complete", result)
        self.assertTrue(host.is_file())

    def test_path_changed_between_review_and_execution(self):
        prefix, _ = self.game()
        plan = self.plan()
        selected = [row.storage for row in plan.assessments]
        plan.review(selected)
        prefix.rename(prefix.parent / "original")
        write(prefix / "valuable")
        with self.assertRaises(Refusal):
            execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertTrue((prefix / "valuable").exists())

    def test_metadata_changes_block_execution(self):
        prefix, exe = self.game()
        plan = self.plan()
        selected = [row.storage for row in plan.assessments]
        plan.review(selected)
        self.shortcut(B, exe, "Other", user="99")
        with self.assertRaises(Refusal):
            execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertTrue(prefix.exists())

    def test_unexpected_mount_point_in_tree(self):
        prefix, _ = self.game()
        plan = self.plan()
        selected = [row.storage for row in plan.assessments]
        with patch("deckcleanlib.removal.mounts", return_value={prefix / "pfx/drive_c"}):
            with self.assertRaisesRegex(Refusal, "mount point"):
                plan.review(selected)

    def test_nested_paths_sparse_files_and_hardlinks(self):
        prefix, exe = self.game()
        with exe.open("r+b") as stream:
            stream.truncate(1024 * 1024 * 32)
        hardlink = exe.parent / "hardlink"
        hardlink.hardlink_to(exe)
        self.assertEqual(measure([prefix]), measure([prefix, exe.parent, hardlink]))
        single = measure([exe])
        self.assertGreater(single["logical_bytes"], single["allocated_bytes"])
        self.assertEqual(single["estimated_reclaimable_bytes"], 0)
        self.assertEqual(measure([exe, hardlink])["estimated_reclaimable_bytes"], single["allocated_bytes"])

    def test_parents_cannot_be_targets(self):
        self.prefix(A)
        inventory = self.inventory()
        for parent in (self.root, self.root / "steamapps", self.root / "steamapps/compatdata",
                       Path.home(), Path("/")):
            forged = Storage(parent, "prefix", A, self.root)
            inventory.by_path[parent] = forged
            with self.assertRaises(Refusal):
                with checked_target(inventory, forged, set()):
                    self.fail("Steam parent accepted")

    def test_history_names_orphan_after_shortcut_disappears(self):
        prefix, _ = self.game(title="Known game")
        self.state.update(self.inventory())
        self.rows["42"].clear()
        self.write_accounts("42")
        inventory = self.inventory()
        self.assertEqual(inventory.title(inventory.by_path[prefix]), "Known game (previously seen)")
        self.assertTrue(orphan_plan(inventory).assessments[0].reviewable)

    def test_concurrent_operations_refused(self):
        with self.state.lock():
            with self.assertRaisesRegex(Refusal, "holds the lock"):
                with self.state.lock():
                    self.fail("Concurrent lock accepted")

    def test_root_refused(self):
        plan = self.plan_for_game()
        with patch("deckcleanlib.removal.os.geteuid", return_value=0):
            with self.assertRaisesRegex(Refusal, "deck user"):
                execute(plan, [], self.discovery, self.state)

    def plan_for_game(self):
        self.game()
        return self.plan()


class ExecutionTests(Fixture):
    def reviewed_game(self, both=False):
        prefix, exe = self.game(A, B if both else A)
        plan = self.plan()
        selected = [item.storage for item in plan.assessments if item.reviewable]
        plan.review(selected)
        return plan, selected, prefix, exe

    def test_backup_removal_restore_and_no_overwrite(self):
        prefix, exe = self.game()
        saved = write(prefix / "pfx/drive_c/users/steamuser/AppData/Local/Game/slot.sav", b"save contents")
        in_game = write(exe.parent / "Saves/second.save", b"in-game contents")
        registry = write(prefix / "pfx/user.reg", b"Wine registry")
        unrelated = write(self.prefix(C) / "pfx/drive_c/Other/game.exe")
        original_shortcuts = (self.root / "userdata/42/config/shortcuts.vdf").read_bytes()
        plan = self.plan()
        selected = [item.storage for item in plan.assessments]
        plan.review(selected)
        result = execute(plan, selected, self.discovery, self.state, mode="permanent",
                         backup_folder=self.backup)
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(prefix.exists())
        self.assertTrue(unrelated.is_file())
        self.assertEqual((self.root / "userdata/42/config/shortcuts.vdf").read_bytes(), original_shortcuts)
        self.assertEqual(result["targets"][0]["status"], "deleted")
        identifier = result["backup"]["id"]
        manifest, restoration = saves.restore_plan(self.backup, identifier, self.inventory())
        self.assertEqual(manifest["bytes"], sum(map(len, [b"save contents", b"in-game contents", b"Wine registry"])))
        self.assertEqual(saves.restore_files(restoration), 3)
        self.assertEqual(saved.read_bytes(), b"save contents")
        self.assertEqual(in_game.read_bytes(), b"in-game contents")
        self.assertEqual(registry.read_bytes(), b"Wine registry")
        with self.assertRaises(Refusal):
            saves.restore_plan(self.backup, identifier, self.inventory())

    def test_backup_failure_prevents_any_deletion(self):
        prefix, exe = self.game()
        write(exe.parent / "slot.sav")
        plan = self.plan()
        selected = [item.storage for item in plan.assessments]
        plan.review(selected)
        with patch("deckcleanlib.saves.verify_file", side_effect=Refusal("Injected verification failure")):
            result = execute(plan, selected, self.discovery, self.state, mode="permanent",
                             backup_folder=self.backup)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["targets"][0]["status"], "pending")
        self.assertTrue(prefix.exists())
        self.assertTrue(exe.exists())
        self.assertEqual(saves.backups(self.backup)[0]["status"], "incomplete")

    def test_traversal_and_reused_id_in_restore_are_refused(self):
        from deckcleanlib.state import atomic_json
        prefix, exe = self.game()
        write(exe.parent / "slot.sav")
        plan = self.plan()
        selected = [item.storage for item in plan.assessments]
        plan.review(selected)
        result = execute(plan, selected, self.discovery, self.state, mode="permanent",
                         backup_folder=self.backup)
        identifier = result["backup"]["id"]
        manifest = saves.load_backup(self.backup, identifier)
        path = self.backup / identifier / "manifest.json"
        original = manifest["prefixes"][0]["files"][0]["path"]
        manifest["prefixes"][0]["files"][0]["path"] = "../outside"
        atomic_json(path, manifest)
        with self.assertRaisesRegex(Refusal, "relative path"):
            saves.restore_plan(self.backup, identifier, self.inventory())
        manifest["prefixes"][0]["files"][0]["path"] = original
        atomic_json(path, manifest)
        self.rows["42"].clear()
        self.shortcut(A, write(self.base / "New game/new.exe"), "Different game")
        with self.assertRaisesRegex(Refusal, "different shortcut"):
            saves.restore_plan(self.backup, identifier, self.inventory())
        self.assertFalse(prefix.exists())

    def test_trash_failure_has_no_permanent_fallback(self):
        plan, selected, prefix, exe = self.reviewed_game()
        with patch("deckcleanlib.removal.open_trash", side_effect=Refusal("Trash unavailable")):
            with self.assertRaisesRegex(Refusal, "Trash unavailable"):
                execute(plan, selected, self.discovery, self.state)
        self.assertTrue(prefix.exists())
        self.assertTrue(exe.is_file())

    def test_trash_record_and_file(self):
        plan, selected, prefix, exe = self.reviewed_game()
        result = execute(plan, selected, self.discovery, self.state)
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(prefix.exists())
        self.assertEqual(result["targets"][0]["status"], "trashed")
        trash = Path(result["targets"][0]["trash_path"])
        self.assertTrue((trash / exe.relative_to(prefix)).exists())
        info = trash.parent.parent / "info" / (trash.name + ".trashinfo")
        self.assertIn("%20", info.read_text())

    def test_partial_failure_is_journalled(self):
        from deckcleanlib.removal import remove_one
        plan, selected, prefix, _ = self.reviewed_game(both=True)

        def fail_second(*args):
            if args[1].path == prefix:
                raise OSError("Injected installation-prefix failure")
            return remove_one(*args)

        with patch("deckcleanlib.removal.remove_one", side_effect=fail_second):
            result = execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual([item["status"] for item in result["targets"]], ["deleted", "pending"])
        saved = json.loads((self.state.path / "journal" / (result["id"] + ".json")).read_text())
        self.assertEqual(saved, result)
        self.assertTrue(prefix.exists())
        self.assertFalse((prefix.parent / str(B)).exists())

    def test_interruption_retains_staged_data_and_journal(self):
        plan, selected, prefix, exe = self.reviewed_game()
        with patch("deckcleanlib.removal.erase_tree", side_effect=KeyboardInterrupt):
            result = execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertEqual(result["status"], "interrupted", result)
        record = result["targets"][0]
        self.assertEqual(record["status"], "erasing")
        self.assertTrue((Path(record["staging"]) / exe.relative_to(prefix)).is_file())

    def test_dry_run_json_does_not_change_storage_or_state(self):
        prefix, _ = self.game()
        data = json.loads(self.cli("remove", "--appid", str(A), "--json", "--dry-run"))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["review"]["paths"], [str(prefix)])
        self.assertTrue(prefix.exists())
        self.assertFalse((self.base / "state-home").exists())

    def test_non_interactive_never_waits_for_confirmation(self):
        self.game()
        self.cli("remove", "Example", "--permanent", status=4)
        self.assertIn("non-Steam shortcut", self.cli())
        self.assertIn("storage entries", self.cli("orphans"))

    def test_invalid_options(self):
        self.cli("remove", "Example", "--permanent", "--trash", status=2)
        self.cli("inspect", "Example", "--backup-saves", status=2)
        self.cli("remove", "Example", "--backup-saves", "--no-backup", status=2)

    def test_interactive_confirmation_removes_isolated_game(self):
        prefix, exe = self.game(A, B)
        shader = self.shader(B)
        unrelated = write(self.prefix(C) / "pfx/drive_c/other.exe")
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        proc = subprocess.Popen(self.cli_command("remove", "exam", "--permanent"), cwd=REPO,
                                env=self.env, stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        output = bytearray()

        def wait_for(needle):
            until = time.monotonic() + 8
            while needle not in output and time.monotonic() < until:
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        output.extend(os.read(master, 16384))
                    except OSError:
                        break
            self.assertIn(needle, output, output.decode(errors="replace"))

        wait_for(b"Toggle numbers")
        os.write(master, b"\n")
        wait_for(b"candidate files")
        os.write(master, b"\n")
        wait_for(b"PERMANENTLY DELETE")
        self.assertTrue(exe.exists())
        os.write(master, f"PERMANENTLY DELETE {B}\n".encode())
        wait_for(b"Remove non-Steam game from your library.")
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertFalse(prefix.exists())
        self.assertFalse(shader.exists())
        self.assertTrue(unrelated.exists())

    def test_installer_update_uninstall_and_collision(self):
        prefix = self.base / "installation"
        target = prefix / "bin/deckclean"
        foreign = write(target, "different executable")
        command = [str(REPO / "install.sh"), "--prefix", str(prefix)]
        proc = subprocess.run(command, env=self.env, capture_output=True, timeout=8)
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(foreign.read_text(), "different executable")
        foreign.unlink()
        for attempt in range(2):
            subprocess.run(command, env=self.env, capture_output=True, timeout=8, check=True)
            version = subprocess.check_output([target, "--version"], env=self.env, text=True, timeout=8)
            self.assertTrue(version.startswith("deckclean "))
        preserved = write(self.backup / "preserved")
        subprocess.run(command + ["--uninstall"], env=self.env, capture_output=True, timeout=8, check=True)
        self.assertFalse(target.exists())
        self.assertTrue(preserved.exists())

    def test_legacy_bulk_deletion_refuses_before_scanning(self):
        protected = self.shader(1)
        proc = subprocess.run([str(REPO / "steamdeck-nonsteam-cleaner.sh"), "--delete-safe", "--yes"],
                              env=self.env, capture_output=True, timeout=8)
        self.assertEqual(proc.returncode, 4)
        self.assertIn(b"deckclean orphans", proc.stderr)
        self.assertTrue(protected.exists())

    def test_explicit_cleanup_of_stale_prefix_and_shader(self):
        prefix = self.prefix(A)
        write(prefix / "pfx/drive_c/users/steamuser/Documents/slot.sav", b"slot")
        shader = self.shader(A)
        self.mapping(A)
        plan = orphan_plan(self.inventory())
        self.assertTrue(all(row.classification == "STALE_MAPPING" and row.reviewable
                            and not row.default for row in plan.assessments))
        selected = [row.storage for row in plan.assessments]
        plan.review(selected)
        result = execute(plan, selected, self.discovery, self.state, mode="permanent",
                         backup_folder=self.backup)
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(prefix.exists())
        self.assertFalse(shader.exists())
        self.assertEqual(result["backup"]["bytes"], 4)
        self.assertEqual(self.discovery().mappings, {A})

    def test_failed_review_does_not_authorise_deletion(self):
        self.game()
        plan = self.plan()
        selected = [row.storage for row in plan.assessments]
        plan.review(selected)
        with patch("deckcleanlib.saves.candidates", side_effect=OSError("Injected review failure")):
            with self.assertRaises(OSError):
                plan.review(selected)
        with self.assertRaisesRegex(Refusal, "match the reviewed plan"):
            execute(plan, selected, self.discovery, self.state, mode="permanent")
