# tests/test_shortcut_edit.py
"""Protect other games and account metadata during a reviewed uninstall."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from deckcleanlib.fs import Refusal
from deckcleanlib.removal import confirmation_steps, execute, game_plan
from deckcleanlib.shortcut_edit import require_steam_closed, without_shortcut
from test_deckclean import A, B, C, Fixture, binary, write


def unreal_game(fixture):
    prefix = fixture.prefix(A)
    root = prefix / "pfx/drive_c/Games/Wuchang Fallen Feathers"
    exe = write(root / "Project_Plague.exe")
    write(root / "UNINSTALL.exe")
    for platform in ("Deck", "Win64"):
        write(root / f"Project_Plague/Binaries/Win64/Project_Plague-{platform}-Shipping.exe")
    write(root / "Engine/Extras/Redist/en-us/UEPrereqSetup_x64.exe")
    write(prefix / "pfx/system.reg", '[Software\\\\Microsoft\\\\Windows\\\\Uninstall\\\\Game]\n'
          '"InstallLocation"="C:\\\\Games\\\\Wuchang Fallen Feathers"\n')
    stub = prefix / "pfx/drive_c/Program Files (x86)/Steam"
    for filename in ("steam.exe", "Steam.dll", "steamclient.dll", "steamclient64.dll", "GameOverlayRenderer64.dll"):
        write(stub / filename)
    for name in ("config", "steamapps"):
        write(stub / name / "libraryfolders.vdf", '"libraryfolders" {}')
    fixture.shortcut(A, exe, "Wuchang")
    return prefix, root


class ShortcutTests(Fixture):
    def setUp(self):
        super().setUp()
        self.db = self.root / "userdata/42/config/shortcuts.vdf"

    def uninstall(self, plan, items):
        return execute(plan, items, self.discovery, self.state, backup_folder=self.backup,
                       confirmed_shortcut=plan.game.shortcut.key)

    def test_unreal_shader_and_artwork_with_identical_title_and_other_account(self):
        self.shortcut(B, self.base / "other", "Wuchang")
        prefix, root = unreal_game(self)
        self.shortcut(C, self.base / "other game", "Final")
        self.shortcut(B, self.base / "unrelated", "Wuchang", user="67")
        other_db = self.root / "userdata/67/config/shortcuts.vdf"
        account = other_db.read_bytes()
        original = self.db.read_bytes()
        shader = self.shader(A)
        art = write(self.db.parent / f"grid/{A}p.png")
        save = write(prefix / "pfx/drive_c/users/steamuser/AppData/Local/Project_Plague/Saved/1/slot.sav")
        inv = self.inventory()
        plan = game_plan(inv, next(g for g in inv.games if g.shortcut.appid == A))
        selected = [a.storage for a in plan.assessments if a.default]
        self.assertEqual({prefix, shader, art}, {s.path for s in selected})
        plan.review(selected, remove_shortcut=True)
        self.assertEqual([x[-1] for x in confirmation_steps(plan, "trash", True)],
                         [f"REMOVE SHORTCUT {A}", f"TRASH {A}"])
        result = self.uninstall(plan, selected)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(result["shortcut"]["status"], "removed")
        for path in (prefix, shader, art):
            self.assertFalse(path.exists())
        self.assertTrue(all(Path(r["trash_path"]).exists() for r in result["targets"]))
        self.assertTrue((self.backup / result["backup"]["id"] / "0" / save.relative_to(prefix)).exists())
        self.assertEqual(Path(result["shortcut"]["backup"]).read_bytes(), original)
        self.assertEqual(self.db.read_bytes(), binary({"shortcuts": {"0": self.rows["42"]["0"],
                                                                    "1": self.rows["42"]["2"]}}))
        self.assertEqual(other_db.read_bytes(), account)
        self.assertEqual(json.loads((self.state.path / "journal" / (result["id"] + ".json")).read_text())
                         ["shortcut"], result["shortcut"])

    def test_nested_game_uninstaller_manifest_and_unrelated_exe_remain_protected(self):
        prefix, root = unreal_game(self)
        for extra in ("UNINSTALL.exe", "appmanifest_13.acf", "Binaries/Win64/Other-Shipping.exe"):
            with self.subTest(extra=extra):
                path = write(root / "Project_Plague" / extra)
                self.assertFalse(self.plan().assessments[0].reviewable)
                path.unlink()

    def test_client_or_game_in_steam_directory_still_blocks(self):
        prefix, root = unreal_game(self)
        exe = write(prefix / "pfx/drive_c/Program Files (x86)/Steam/steamapps/common/Other/start.exe")
        plan = self.plan()
        self.assertFalse(plan.assessments[0].reviewable)
        self.assertIn("Steam/steamapps", str(plan.assessments[0].reasons))
        self.assertTrue(exe.exists())

    def test_empty_steam_folders_do_not_protect_but_new_content_invalidates_review(self):
        prefix, _ = unreal_game(self)
        stub = prefix / "pfx/drive_c/Program Files (x86)/Steam"
        for name in ("config", "steamapps"):
            (stub / name / "libraryfolders.vdf").unlink()
        plan = self.plan()
        items = [plan.assessments[0].storage]
        plan.review(items, remove_shortcut=True)
        other = write(stub / "steamapps/appmanifest_25.acf")
        with self.assertRaises(Refusal):
            self.uninstall(plan, items)
        self.assertTrue(other.exists())
        self.assertEqual(len(self.discovery().shortcuts), 1)
        other.unlink()
        write(stub / "config/loginusers.vdf")
        self.assertFalse(self.plan().assessments[0].reviewable)

    def test_shortcut_only_keeps_shared_prefix_and_unrelated_records(self):
        prefix, exe = self.game()
        self.shortcut(B, exe)
        plan = self.plan()
        with self.assertRaises(Refusal):
            plan.review([plan.assessments[0].storage], remove_shortcut=True)
        plan.review([], remove_shortcut=True)
        self.assertEqual(self.uninstall(plan, [])["status"], "complete")
        self.assertTrue(exe.exists())
        self.assertEqual(self.discovery().shortcuts[0].appid, B)

    def test_last_entry_and_non_utf8_unknown_field(self):
        self.game()
        self.rows["42"]["0"]["Extra"] = "☃"
        self.write_accounts("42")
        raw = self.db.read_bytes()
        self.assertEqual(without_shortcut(raw, self.discovery().shortcuts[0]), binary({"shortcuts": {}}))
        self.shortcut(B, self.base / "other")
        self.rows["42"]["1"]["Unknown"] = os.fsdecode(b"\xff")
        self.write_accounts("42")
        plan = self.plan()
        plan.review([], remove_shortcut=True)
        self.assertEqual(self.uninstall(plan, [])["status"], "complete")
        self.assertEqual(self.db.read_bytes(), binary({"shortcuts": {"0": self.rows["42"]["1"]}}))

    def test_missing_confirmation_and_changed_db_block_before_storage(self):
        prefix, _ = self.game()
        plan = self.plan()
        items = [plan.assessments[0].storage]
        plan.review(items, remove_shortcut=True)
        with self.assertRaisesRegex(Refusal, "confirmation"):
            execute(plan, items, self.discovery, self.state)
        self.shortcut(B, self.base / "other")
        with self.assertRaisesRegex(Refusal, "metadata changed"):
            self.uninstall(plan, items)
        self.assertTrue(prefix.exists())
        self.assertEqual(len(self.discovery().shortcuts), 2)

    def test_running_steam_and_restart_after_review(self):
        prefix, _ = self.game()
        write(self.proc / "142/comm", "steam\n")
        write(self.proc / "142/cmdline", b"/home/deck/steam\0")
        with self.assertRaisesRegex(Refusal, "Exit Steam"):
            require_steam_closed(self.proc)
        plan = self.plan()
        items = [plan.assessments[0].storage]
        plan.review(items, remove_shortcut=True)
        with patch("deckcleanlib.shortcut_edit.require_steam_closed", side_effect=Refusal("Steam running")):
            with self.assertRaisesRegex(Refusal, "Steam running"):
                self.uninstall(plan, items)
        self.assertTrue(prefix.exists())

    def test_no_symlink_or_hardlink_database(self):
        self.game()
        other = self.db.rename(self.base / "original")
        for link in (self.db.symlink_to, self.db.hardlink_to):
            link(other)
            with self.assertRaises((Refusal, OSError)):
                self.plan().review([], remove_shortcut=True)
            self.db.unlink()
        self.assertEqual(other.read_bytes(), binary({"shortcuts": self.rows["42"]}))

    def test_database_backup_failure_stops_storage_work(self):
        prefix, _ = self.game()
        plan = self.plan()
        items = [plan.assessments[0].storage]
        plan.review(items, remove_shortcut=True)
        with patch("deckcleanlib.shortcut_edit.write_verified", side_effect=OSError("disk full")):
            self.assertEqual(self.uninstall(plan, items)["status"], "failed")
        self.assertTrue(prefix.exists())
        self.assertEqual(len(self.discovery().shortcuts), 1)

    def test_failed_storage_operation_keeps_shortcut_and_cleans_stage(self):
        prefix, _ = self.game()
        plan = self.plan()
        items = [plan.assessments[0].storage]
        plan.review(items, remove_shortcut=True)
        with patch("deckcleanlib.removal.remove_one", side_effect=Refusal("changed")):
            result = self.uninstall(plan, items)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["shortcut"]["status"], "pending")
        self.assertTrue(prefix.exists())
        self.assertEqual(len(self.discovery().shortcuts), 1)
        self.assertFalse(list(self.db.parent.glob(".deckclean-*")))
