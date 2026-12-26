"""Regression tests for physical user directories in synthetic Proton prefixes."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from deckcleanlib import saves
from deckcleanlib.fs import Refusal
from deckcleanlib.removal import execute
from test_deckclean import A, B, Fixture, write


class PhysicalPrefixTests(Fixture):
    def assert_other_install_survives(self, location, *, gog=False):
        prefix = self.prefix(A)
        drive = prefix / "pfx/drive_c"
        game = write(drive / "GOG Games/One/Game.exe")
        other = write(drive / location / "Game2.exe")
        if gog:
            write(other.parent / "goggame-12345.info")
            write(other.parent / "unins000.exe")
        self.shortcut(B, game, "One")
        launch = self.prefix(B)
        plan = self.plan()
        selected = [row.storage for row in plan.assessments if row.default]
        plan.review(selected)
        result = execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(other.read_bytes(), b"fixture")
        self.assertTrue(game.exists())
        self.assertFalse(launch.exists())
        assessment = next(row for row in plan.assessments if row.storage.path == prefix)
        self.assertFalse(assessment.reviewable)
        self.assertFalse(assessment.default)
        profile = plan.inventory.profile(assessment.storage)
        self.assertEqual(profile.ownership, "MULTIPLE_INSTALLATIONS")
        installations = {item.path: item.evidence for item in profile.installations}
        self.assertIn(other.parent, installations)
        if gog:
            self.assertTrue(any("Installation manifest" in item for item in installations[other.parent]))
            self.assertTrue(any("Independent uninstaller" in item for item in installations[other.parent]))

    def test_physical_steamuser_desktop(self):
        self.assert_other_install_survives("users/steamuser/Desktop/Two")

    def test_physical_steamuser_downloads(self):
        self.assert_other_install_survives("users/steamuser/Downloads/Two")

    def test_physical_steamuser_games(self):
        self.assert_other_install_survives("users/steamuser/Games/Two")

    def test_physical_public_games(self):
        self.assert_other_install_survives("users/Public/Games/Two")

    def test_gog_manifest_and_uninstaller_in_user_folder(self):
        self.assert_other_install_survives("users/steamuser/Games/Other", gog=True)

    def test_physical_documents(self):
        self.assert_other_install_survives("users/steamuser/Documents/Two")

    def test_physical_default_profile(self):
        self.assert_other_install_survives("users/Default/Saved Games/Two")

    def test_custom_windows_username_and_folder(self):
        self.assert_other_install_survives("users/Alice 漢字/An arbitrary folder/Two")

    def test_custom_profile_folder(self):
        self.assert_other_install_survives("users/steamuser/Personal apps/Two")

    def test_program_files_common_files(self):
        self.assert_other_install_survives("Program Files/Common Files/Vendor/Two")

    def test_program_files_x86_common_files(self):
        self.assert_other_install_survives("Program Files (x86)/Common Files/Vendor/Two")

    def test_appdata_local_programs(self):
        self.assert_other_install_survives("users/steamuser/AppData/Local/Programs/Two")

    def test_appdata_local_packages(self):
        self.assert_other_install_survives("users/steamuser/AppData/Local/Packages/Two")

    def test_appdata_roaming(self):
        self.assert_other_install_survives("users/steamuser/AppData/Roaming/Microsoft/Two")

    def test_appdata_locallow(self):
        self.assert_other_install_survives("users/Public/AppData/LocalLow/Cache/Two")

    def test_programdata_inside_microsoft_context(self):
        self.assert_other_install_survives("ProgramData/Microsoft/Apps/Two")

    def test_runtime_directory_name_alone_does_not_hide_apps(self):
        self.assert_other_install_survives("windows/system32/Arbitrary App/Two")

    def test_runtime_manifest_does_not_hide_installation_evidence(self):
        prefix, _ = self.game()
        second = write(prefix / "pfx/drive_c/Program Files/Common Files/Two/Game2.exe")
        manifest = write(second.parent / "goggame-12345.info")
        uninstaller = write(second.parent / "unins000.exe")
        files = [second.parent, second, manifest, uninstaller]
        write(prefix / "tracked_files", "\n".join(str(path.relative_to(prefix / "pfx"))
                                                  + ("/" if path.is_dir() else "") for path in files))
        plan = self.plan()
        assessment = plan.assessments[0]
        self.assertFalse(assessment.default)
        self.assertFalse(assessment.reviewable)
        profile = plan.inventory.profile(assessment.storage)
        self.assertEqual(profile.ownership, "MULTIPLE_INSTALLATIONS")
        self.assertIn(second.parent, [item.path for item in profile.installations])
        with self.assertRaises(Refusal):
            plan.review([assessment.storage])
        self.assertTrue(second.is_file())

    def test_registry_only_installation_in_physical_user_folder(self):
        prefix, first = self.game()
        other = write(prefix / "pfx/drive_c/users/Public/Documents/Other/resource.dat")
        write(prefix / "pfx/system.reg",
              'WINE REGISTRY Version 2\n'
              '[Software\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Uninstall\\\\Other] 3\n'
              '"DisplayName"="Another product"\n"InstallLocation"="C:\\\\users\\\\public\\\\Documents\\\\Other"\n')
        plan = self.plan()
        assessment = plan.assessments[0]
        profile = plan.inventory.profile(assessment.storage)
        self.assertEqual(profile.ownership, "MULTIPLE_INSTALLATIONS", profile)
        self.assertIn(other.parent, [item.path for item in profile.installations])
        self.assertFalse(assessment.reviewable)
        with self.assertRaises(Refusal):
            plan.review([assessment.storage])
        self.assertTrue(first.exists())
        self.assertTrue(other.exists())

    def test_uninstaller_under_prerequisites_remains_installation_evidence(self):
        prefix, first = self.game()
        other = write(first.parent / "_CommonRedist/Unrelated/unins000.exe")
        plan = self.plan()
        assessment = plan.assessments[0]
        self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "MULTIPLE_INSTALLATIONS")
        self.assertFalse(assessment.reviewable)
        self.assertTrue(other.is_file())
        self.assertTrue(prefix.exists())

    def test_windows_profile_symlinks_are_never_opened(self):
        prefix, _ = self.game()
        profile = prefix / "pfx/drive_c/users/steamuser"
        host_files = [write(self.base / f"Host {name}/Outside.exe")
                      for name in ("Desktop", "Documents", "Downloads")]
        profile.mkdir(parents=True)
        for name, file in zip(("Desktop", "Documents", "Downloads"), host_files):
            (profile / name).symlink_to(file.parent, target_is_directory=True)
        (profile / "Pictures").symlink_to("Missing target")
        save = write(profile / "AppData/Roaming/Game/existing.sav", b"save")
        (profile / "Local Settings").symlink_to("AppData/Roaming", target_is_directory=True)
        opens = os.open

        def guarded(name, *args, **kwargs):
            if name in {"Desktop", "Documents", "Downloads", "Pictures", "Local Settings"}:
                self.fail(f"A profile symlink was opened: {name}")
            return opens(name, *args, **kwargs)

        with patch("os.open", side_effect=guarded):
            plan = self.plan()
            assessment = plan.assessments[0]
            self.assertTrue(assessment.default)
            result = plan.inventory.profile(assessment.storage)
            self.assertEqual(result.ownership, "CONFIRMED_SINGLE_INSTALLATION", result)
            self.assertEqual(len(result.skipped_links), 5)
            self.assertIn("within prefix", " ".join(result.skipped_links))
            self.assertIn("outside prefix", " ".join(result.skipped_links))
            review = plan.review([assessment.storage])
            self.assertEqual(review["save_candidates"][str(prefix)]["files"], [str(save.relative_to(prefix))])
            self.assertEqual(review["unbacked_user_data"], {})
        self.assertEqual(execute(plan, [assessment.storage], self.discovery, self.state, mode="permanent",
                                 backup_folder=self.backup)["status"], "complete")
        self.assertFalse(prefix.exists())
        self.assertTrue(all(path.read_bytes() == b"fixture" for path in host_files))

    def test_profile_symlink_cannot_hide_a_physical_installation_elsewhere_in_prefix(self):
        prefix, _ = self.game()
        shadow = write(prefix / "pfx/Another drive/hidden.exe")
        games = prefix / "pfx/drive_c/users/steamuser/Games"
        games.parent.mkdir(parents=True)
        games.symlink_to(shadow.parent, target_is_directory=True)
        plan = self.plan()
        assessment = plan.assessments[0]
        self.assertFalse(assessment.reviewable)
        self.assertTrue(any("Another drive" in reason for reason in assessment.reasons))
        self.assertTrue(shadow.exists())

    def test_inaccessible_physical_user_directory_blocks_whole_prefix(self):
        prefix, _ = self.game()
        other = write(prefix / "pfx/drive_c/users/steamuser/Desktop/Two/Game2.exe")
        opens = os.open

        def denied(name, *args, **kwargs):
            if name == "Desktop":
                raise PermissionError("test directory denied")
            return opens(name, *args, **kwargs)

        with patch("os.open", side_effect=denied):
            plan = self.plan()
            assessment = plan.assessments[0]
            self.assertFalse(assessment.reviewable)
            self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "UNKNOWN")
            self.assertTrue(any("Desktop" in reason and "inaccessible" in reason for reason in assessment.reasons))
            with self.assertRaises(Refusal):
                plan.review([assessment.storage])
        self.assertTrue(other.exists())

    def test_mount_beneath_windows_user_directory_blocks_removal(self):
        prefix, _ = self.game()
        other = write(prefix / "pfx/drive_c/users/steamuser/Documents/Two/Game2.exe")
        with patch("deckcleanlib.inventory.mounts", return_value={other.parent}):
            plan = self.plan()
            assessment = plan.assessments[0]
            self.assertFalse(assessment.reviewable)
            self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "UNKNOWN")
            self.assertTrue(any("mount point" in reason for reason in assessment.reasons))
            with self.assertRaises(Refusal):
                plan.review([assessment.storage])
        self.assertTrue(other.exists())

    def test_single_game_with_runtime_files_and_bundled_helpers_can_be_removed(self):
        prefix, exe = self.game()
        drive = prefix / "pfx/drive_c"
        write(drive / "windows/system32/rundll32.exe")
        write(drive / "windows/syswow64/msvcp140.dll")
        write(drive / "Program Files (x86)/Steam/Steam.dll")
        write(drive / "Program Files/Common Files/Microsoft Shared/runtime.exe")
        write(prefix / "tracked_files", "drive_c/Program Files/Common Files/Microsoft Shared/runtime.exe\n")
        write(prefix / "gstreamer-1.0/registry.x86_64.bin")
        write(prefix / "pfx/user.reg", "WINE REGISTRY Version 2\n")
        write(exe.parent / "_CommonRedist/DirectX/DXSETUP.exe")
        write(exe.parent / "Tools/Configuration.exe")
        font = drive / "windows/Fonts/System.ttf"
        font.parent.mkdir(parents=True)
        font.symlink_to(self.base / "not-installed-font.ttf")
        plan = self.plan()
        assessment = plan.assessments[0]
        profile = plan.inventory.profile(assessment.storage)
        self.assertEqual(profile.ownership, "CONFIRMED_SINGLE_INSTALLATION", profile)
        self.assertTrue(assessment.default)
        review = plan.review([assessment.storage])
        self.assertEqual(review["unbacked_user_data"], {})
        self.assertEqual(execute(plan, [assessment.storage], self.discovery, self.state,
                                 mode="permanent", backup_folder=self.backup)["status"], "complete")
        self.assertFalse(prefix.exists())

    def test_physical_user_documents_are_disclosed_but_not_silently_backed_up(self):
        prefix, _ = self.game()
        raw = prefix / "pfx/drive_c/users"
        document = write(raw / "steamuser/Documents/Private notes.txt", b"personal")
        download = write(raw / "steamuser/Downloads/download.bin")
        pictures = write(raw / "steamuser/Pictures/picture.png")
        custom = write(raw / "J. Example/Custom collection/important.dat")
        backup_file = write(raw / "steamuser/Saved Games/Example/main.sav", b"game progress")
        large = write(raw / "steamuser/Documents/Large unrelated export.dat")
        with large.open("ab") as stream:
            stream.truncate(saves.MAX_INFERRED_FILE + 1)
        unrelated_backup = write(raw / "steamuser/Downloads/Large unrelated backup.bak")
        with unrelated_backup.open("ab") as stream:
            stream.truncate(saves.MAX_INFERRED_FILE + 1)
        plan = self.plan()
        assessment = plan.assessments[0]
        self.assertTrue(assessment.reviewable)
        self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "CONFIRMED_SINGLE_INSTALLATION")
        review = plan.review([assessment.storage])
        candidates = review["save_candidates"][str(prefix)]["files"]
        self.assertEqual(candidates, [str(backup_file.relative_to(prefix))])
        groups = {item["path"]: item for item in review["unbacked_user_data"][str(prefix)]}
        self.assertEqual(set(groups), {str(file.parent) for file in (document, download, pictures, custom)})
        self.assertGreaterEqual(groups[str(document.parent)]["logical_bytes"], large.stat().st_size)
        self.assertEqual(review["user_data_confirmations"], [str(prefix)])
        data = json.loads(self.cli("remove", "--appid", str(A), "--json"))["review"]
        self.assertEqual(data["unbacked_user_data"], review["unbacked_user_data"])
        for ack in ((), (self.root,)):
            with self.assertRaisesRegex(Refusal, "explicit acknowledgement"):
                execute(plan, [assessment.storage], self.discovery, self.state, mode="permanent",
                        acknowledged_user_data=ack)
        self.assertTrue(document.exists())
        result = execute(plan, [assessment.storage], self.discovery, self.state, mode="permanent",
                         backup_folder=self.backup, acknowledged_user_data=[prefix])
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(result["backup"]["bytes"], len(b"game progress"))
        self.assertFalse(prefix.exists())

    def test_runtime_only_ownership_reports_physical_user_files(self):
        prefix = self.prefix(A)
        document = write(prefix / "pfx/drive_c/users/Public/Documents/User-owned.txt")
        report = json.loads(self.cli("prefixes", "--json"))
        row = report["storage"][0]
        self.assertEqual(row["classification"], "ORPHANED")
        self.assertEqual(row["installation_profile"]["ownership"], "RUNTIME_ONLY")
        self.assertEqual(row["installation_profile"]["physical_user_file_count"], 1)
        self.assertTrue(document.exists())

    def test_new_independent_game_in_user_folder_invalidates_original_plan(self):
        prefix, exe = self.game()
        folder = prefix / "pfx/drive_c/users/steamuser/Downloads/Two"
        folder.mkdir(parents=True)
        plan = self.plan()
        assessment = plan.assessments[0]
        self.assertTrue(assessment.default)
        plan.review([assessment.storage])
        initial = prefix.stat().st_ctime_ns
        added = write(folder / "Game2.exe")
        self.assertEqual(prefix.stat().st_ctime_ns, initial)
        with self.assertRaisesRegex(Refusal, "ownership or identity changed"):
            execute(plan, [assessment.storage], self.discovery, self.state, mode="permanent")
        self.assertTrue(added.exists())
        self.assertTrue(exe.exists())

    def test_modified_unbacked_document_invalidates_acknowledgement(self):
        prefix, _ = self.game()
        document = write(prefix / "pfx/drive_c/users/Public/Documents/Notes.txt")
        plan = self.plan()
        selected = [plan.assessments[0].storage]
        plan.review(selected)
        document.write_bytes(b"added information")
        with self.assertRaisesRegex(Refusal, "evidence changed after review"):
            execute(plan, selected, self.discovery, self.state, mode="permanent",
                    acknowledged_user_data=[prefix])
        self.assertEqual(document.read_bytes(), b"added information")

    def test_depth_limit_is_reported_and_blocks_whole_prefix(self):
        prefix, _ = self.game()
        deep = "/".join(["Nested"] * 8)
        other = write(prefix / f"pfx/drive_c/users/steamuser/Documents/{deep}/Two/Game2.exe")
        with patch("deckcleanlib.prefix.MAX_DEPTH", 7):
            plan = self.plan()
            assessment = plan.assessments[0]
            self.assertFalse(assessment.reviewable)
            self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "UNKNOWN")
            self.assertTrue(any("depth limit" in reason for reason in assessment.reasons))
        self.assertTrue(other.exists())

    def test_entry_limit_is_reported_and_blocks_whole_prefix(self):
        prefix, _ = self.game()
        for index in range(25):
            write(prefix / f"pfx/drive_c/users/steamuser/Documents/{index}.txt")
        with patch("deckcleanlib.prefix.MAX_ENTRIES", 10):
            plan = self.plan()
            assessment = plan.assessments[0]
            self.assertFalse(assessment.reviewable)
            self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "UNKNOWN")
            self.assertTrue(any("entry limit" in reason for reason in assessment.reasons))
        self.assertTrue((prefix / "pfx/drive_c/users/steamuser/Documents/24.txt").exists())

    def test_cli_requires_specific_user_data_acknowledgement(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        from deckcleanlib.cli import main

        prefix, _ = self.game()
        personal = write(prefix / "pfx/drive_c/users/steamuser/Desktop/Private.docx")
        args = ["--steam-root", str(self.root), "remove", "--appid", str(A), "--permanent"]
        stdout, stderr = StringIO(), StringIO()
        with (redirect_stdout(stdout), redirect_stderr(stderr),
              patch("deckcleanlib.cli.interactive", return_value=True),
              patch("deckcleanlib.cli.prompt", side_effect=["", "", "q"]) as prompt):
            self.assertEqual(main(args), 3)
        self.assertIn(str(personal.parent), stdout.getvalue())
        self.assertIn("outside the proposed save backup", stdout.getvalue())
        self.assertIn(f"ACKNOWLEDGE USER DATA {prefix}", prompt.call_args.args[0])
        self.assertTrue(personal.exists())

        with (redirect_stdout(stdout), redirect_stderr(stderr),
              patch("deckcleanlib.cli.interactive", return_value=True),
              patch("deckcleanlib.cli.prompt",
                    side_effect=["", "", f"ACKNOWLEDGE USER DATA {prefix}", f"PERMANENTLY DELETE {A}"])):
            self.assertEqual(main(args), 0, stderr.getvalue())
        self.assertFalse(prefix.exists())

    def test_disabling_backup_requires_a_fresh_user_data_review(self):
        prefix, _ = self.game()
        save = write(prefix / "pfx/drive_c/users/steamuser/Saved Games/Example/main.sav")
        plan = self.plan()
        selected = [plan.assessments[0].storage]
        self.assertEqual(plan.review(selected)["unbacked_user_data"], {})
        with self.assertRaisesRegex(Refusal, "Save backup selection changed"):
            execute(plan, selected, self.discovery, self.state, mode="permanent", backup=False)
        review = plan.review(selected, backup=False)
        self.assertEqual(review["user_data_confirmations"], [str(prefix)])
        self.assertTrue(save.exists())

    def test_standalone_game_data_folder_is_reported_beyond_the_backup_limit(self):
        prefix, exe = self.game()
        replay = write(exe.parent / "Replays/final.mp4")
        plan = self.plan()
        selected = [plan.assessments[0].storage]
        review = plan.review(selected)
        self.assertEqual(review["save_candidates"][str(prefix)]["files"], [])
        self.assertEqual(review["unbacked_user_data"][str(prefix)][0]["path"], str(replay.parent))
        self.assertTrue(replay.exists())

    def test_realistic_microsoft_runtime_components_keep_eligibility(self):
        prefix, _ = self.game()
        drive = prefix / "pfx/drive_c"
        write(drive / "windows/winsxs/x86_microsoft.vc140.crt_example/vcruntime140.dll")
        write(drive / "windows/Microsoft.NET/Framework64/v4.0.30319/ngen.exe")
        write(drive / "windows/Microsoft.NET/Framework64/v4.0.30319/System.Data.dll")
        write(drive / "windows/Installer/004d07.msi")
        write(drive / "ProgramData/Package Cache/{GUID}/VC_redist.x64.exe")
        write(drive / "ProgramData/Package Cache/{GUID}/vc_runtimeMinimum_x64.msi")
        write(prefix / "pfx/system.reg",
              'WINE REGISTRY Version 2\n'
              '[Software\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Uninstall\\\\Framework] 3\n'
              '"DisplayName"="Microsoft .NET Framework 4"\n'
              '"InstallLocation"="C:\\\\windows\\\\Microsoft.NET\\\\Framework64\\\\v4.0.30319"\n')
        plan = self.plan()
        assessment = plan.assessments[0]
        self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "CONFIRMED_SINGLE_INSTALLATION")
        self.assertTrue(assessment.default)
        review = plan.review([assessment.storage])
        self.assertEqual(review["user_data_confirmations"], [])
        self.assertEqual(execute(plan, [assessment.storage], self.discovery, self.state,
                                 mode="permanent", backup_folder=self.backup)["status"], "complete")
        self.assertFalse(prefix.exists())

    def test_size_estimate_refuses_directory_replaced_by_host_symlink(self):
        from deckcleanlib.inventory import Meter

        prefix, _ = self.game()
        documents = prefix / "pfx/drive_c/users/steamuser/Documents"
        documents.mkdir(parents=True)
        outside = write(self.base / "Host Documents/private.txt", b"private" * 100_000)
        opens = os.open

        def replaced(name, *args, **kwargs):
            if name == "Documents":
                documents.rmdir()
                documents.symlink_to(outside.parent, target_is_directory=True)
            return opens(name, *args, **kwargs)

        with patch("os.open", side_effect=replaced):
            result = Meter()([prefix])
        self.assertTrue(any("Documents" in warning for warning in result["measurement_warnings"]))
        self.assertLess(result["logical_bytes"], outside.stat().st_size)
        self.assertTrue(outside.exists())
