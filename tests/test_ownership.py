"""Regression tests for prefix and shortcut ownership on synthetic Steam filesystems."""
import json

from deckcleanlib.fs import Refusal
from deckcleanlib.removal import execute, orphan_plan
from test_deckclean import A, B, C, Fixture, quoted, write


class OwnershipTests(Fixture):
    def remove(self, plan, selected, **options):
        plan.review(selected)
        return execute(plan, selected, self.discovery, self.state, mode="permanent",
                       backup_folder=self.backup, **options)

    def verify_nested_games(self, parent):
        prefix = self.prefix(A)
        first = write(prefix / "pfx/drive_c" / parent / "One/Game.exe")
        second = write(prefix / "pfx/drive_c" / parent / "Two/Game2.exe")
        self.shortcut(B, first, "Game One")
        launch = self.prefix(B)
        shader = self.shader(B)
        plan = self.plan()
        selected = [row.storage for row in plan.assessments if row.default]
        result = self.remove(plan, selected)
        self.assertEqual(result["status"], "complete", result)
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())
        self.assertFalse(launch.exists())
        self.assertFalse(shader.exists())
        return prefix

    def test_separate_games_under_gog_games_survive_targeted_removal(self):
        self.verify_nested_games("GOG Games")

    def test_separate_games_under_publisher_survive_targeted_removal(self):
        self.verify_nested_games("Program Files/Publisher")

    def test_unrelated_flatpak_cannot_disable_game_or_shader_cleanup(self):
        prefix, _ = self.game()
        self.shortcut(B, "/usr/bin/flatpak", "Flatpak browser", options="run org.mozilla.firefox")
        shader = self.shader(C)
        plan = self.plan()
        selected = [row.storage for row in plan.assessments if row.default]
        self.assertEqual(self.remove(plan, selected)["status"], "complete")
        self.assertFalse(prefix.exists())
        orphans = orphan_plan(self.inventory(), kind="shader")
        selected = [row.storage for row in orphans.assessments if row.reviewable]
        self.assertEqual(self.remove(orphans, selected)["status"], "complete")
        self.assertFalse(shader.exists())

    def test_separate_games_under_arbitrary_custom_parent(self):
        self.verify_nested_games("Apps & Spiele/Another level")

    def test_both_registered_games_protect_shared_prefix(self):
        prefix = self.prefix(A)
        game = write(prefix / "pfx/drive_c/Program Files (x86)/Publisher/Game One/Game.exe")
        other = write(prefix / "pfx/drive_c/Program Files (x86)/Publisher/Game Two/Game2.exe")
        self.shortcut(B, game, "One")
        self.shortcut(C, other, "Two", user="99", work=other.parent)
        self.prefix(B)
        plan = self.plan()
        assessment = next(item for item in plan.assessments if item.storage.path == prefix)
        self.assertEqual(assessment.classification, "SHARED")
        self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "MULTIPLE_INSTALLATIONS")
        self.assertEqual(self.remove(plan, [row.storage for row in plan.assessments if row.default])["status"],
                         "complete")
        self.assertTrue(game.exists())
        self.assertTrue(other.exists())

    def test_gog_game_with_helpers_redistributables_and_architectures(self):
        prefix = self.prefix(A)
        game = write(prefix / "pfx/drive_c/GOG Games/Échos/bin/Win64/Echo.exe")
        folder = game.parents[2]
        for relative in ("bin/Win32/Echo.exe", "Tools/Configuration.exe", "Server/Echo-server.exe",
                         "Engine/Binaries/Win64/CrashReportClient.exe", "EchoLauncher.exe",
                         "AntiCheat/EasyAntiCheat_EOS_Setup.exe", "UnityCrashHandler64.exe",
                         "_CommonRedist/DirectX/Jun2010/DXSETUP.exe", "_CommonRedist/VC/VC_redist.x64.exe",
                         "unins000.exe", "goggame-12345.info"):
            write(folder / relative)
        save = write(folder / "Config/settings.ini", b"saved")
        self.shortcut(A, game, "Échos")
        plan = self.plan()
        storage = plan.assessments[0].storage
        profile = plan.inventory.profile(storage)
        self.assertEqual(profile.ownership, "CONFIRMED_SINGLE_INSTALLATION", profile)
        self.assertEqual([item.path for item in profile.installations], [folder])
        result = self.remove(plan, [storage])
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(prefix.exists())
        identifier = result["backup"]["id"]
        from deckcleanlib import saves
        _, restoration = saves.restore_plan(self.backup, identifier, self.inventory())
        self.assertEqual(saves.restore_files(restoration), 1)
        self.assertEqual(save.read_bytes(), b"saved")

    def test_runtime_only_ignores_proton_stubs_and_user_save_files(self):
        prefix = self.prefix(A)
        drive = prefix / "pfx/drive_c"
        write(drive / "windows/system32/rundll32.exe")
        write(drive / "Program Files (x86)/Steam/steam.exe")
        write(drive / "Program Files/Common Files/tool.exe")
        write(prefix / "tracked_files", "drive_c/Program Files/Common Files/tool.exe\n")
        write(drive / "users/steamuser/AppData/Local/Temp/installer.exe")
        write(drive / "users/steamuser/Saved Games/game/a.sav")
        inventory = self.inventory()
        profile = inventory.profile(inventory.by_path[prefix])
        self.assertEqual(profile.ownership, "RUNTIME_ONLY", profile)

    def test_additional_programdata_and_per_user_installs(self):
        prefix, exe = self.game()
        for relative in ("users/steamuser/AppData/Local/Programs/Indie Tool/tool.exe",
                         "ProgramData/Custom/Indie Tool/tool.exe"):
            with self.subTest(relative=relative):
                app = write(prefix / "pfx/drive_c" / relative)
                plan = self.plan()
                row = plan.assessments[0]
                self.assertEqual(plan.inventory.profile(row.storage).ownership, "MULTIPLE_INSTALLATIONS")
                with self.assertRaises(Refusal):
                    plan.review([row.storage])
                self.assertTrue(app.exists())
                self.assertTrue(exe.exists())
                app.unlink()

    def test_registry_uninstall_location_adds_independent_installation_evidence(self):
        prefix, _ = self.game()
        other = prefix / "pfx/drive_c/Games/Data Installation"
        other.mkdir()
        write(prefix / "pfx/system.reg",
              'WINE REGISTRY Version 2\n'
              '[Software\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Uninstall\\\\Other] 3\n'
              '"DisplayName"="Another product"\n"InstallLocation"="C:\\\\games\\\\data installation"\n')
        report = json.loads(self.cli("inspect", "Example", "--json"))
        row = report["storage"][0]
        self.assertFalse(row["eligible"])
        profile = row["installation_profile"]
        self.assertEqual(profile["ownership"], "MULTIPLE_INSTALLATIONS")
        self.assertIn({"path": str(other), "evidence": ["Windows uninstall registry record in system.reg"]},
                      profile["installations"])
        self.assertNotIn("Another product", json.dumps(report))

    def test_registry_uninstall_command_is_data_and_anchors_existing_directory(self):
        prefix, _ = self.game()
        second = prefix / "pfx/drive_c/Custom Apps/Elsewhere"
        second.mkdir(parents=True)
        write(prefix / "pfx/user.reg",
              'WINE REGISTRY Version 2\n'
              '[Software\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Uninstall\\\\Other] 3\n'
              '"UninstallString"="\\"C:\\\\Custom Apps\\\\Elsewhere\\\\remove.exe\\" /S"\n')
        plan = self.plan()
        row = plan.assessments[0]
        self.assertFalse(row.reviewable)
        self.assertIn(second, {item.path for item in plan.inventory.profile(row.storage).installations})

    def test_inaccessible_installation_directory_blocks_whole_prefix(self):
        from unittest.mock import patch
        import os
        prefix, _ = self.game()
        closed = prefix / "pfx/drive_c/Games/Second"
        closed.mkdir()
        original = os.open

        def denied(name, *args, **kwargs):
            if name == "Second":
                raise PermissionError("test directory denied")
            return original(name, *args, **kwargs)

        with patch("deckcleanlib.prefix.os.open", side_effect=denied):
            plan = self.plan()
            row = plan.assessments[0]
            self.assertFalse(row.reviewable)
            profile = plan.inventory.profile(row.storage)
        self.assertEqual(profile.ownership, "UNKNOWN")
        self.assertTrue(any(str(closed) in reason for reason in profile.issues))

    def test_installation_symlink_and_nested_mount_are_not_followed(self):
        from unittest.mock import patch
        prefix, _ = self.game()
        second = prefix / "pfx/drive_c/Games/Second"
        outside = write(self.base / "other-install/Other.exe")
        second.symlink_to(outside.parent, target_is_directory=True)
        plan = self.plan()
        row = plan.assessments[0]
        profile = plan.inventory.profile(row.storage)
        self.assertEqual(profile.ownership, "UNKNOWN")
        self.assertFalse(row.reviewable)
        self.assertNotIn(outside.parent, {item.path for item in profile.installations})
        second.unlink()
        second.mkdir()
        with patch("deckcleanlib.inventory.mounts", return_value={second}):
            plan = self.plan()
            row = plan.assessments[0]
            self.assertFalse(row.reviewable)
            self.assertEqual(plan.inventory.profile(row.storage).ownership, "UNKNOWN")

    def test_added_nested_installation_invalidates_confirmed_plan(self):
        prefix, exe = self.game()
        parent = prefix / "pfx/drive_c/Games"
        other = parent / "Another Game"
        other.mkdir()
        plan = self.plan()
        selected = [row.storage for row in plan.assessments if row.default]
        plan.review(selected)
        new_file = write(other / "New.exe")
        with self.assertRaisesRegex(Refusal, "ownership or identity changed"):
            execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertTrue(new_file.exists())
        self.assertTrue(exe.exists())

    def test_new_release_in_same_installation_requires_fresh_review(self):
        prefix, exe = self.game()
        plan = self.plan()
        selected = [row.storage for row in plan.assessments if row.default]
        plan.review(selected)
        exe.write_bytes(b"updated executable")
        with self.assertRaisesRegex(Refusal, "Installation evidence changed"):
            execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertTrue(prefix.exists())

    def test_orphan_whole_prefix_with_two_games_requires_exact_confirmation(self):
        prefix = self.prefix(A)
        for folder in ("One", "Two"):
            write(prefix / f"pfx/drive_c/GOG Games/{folder}/Game.exe")
        self.mapping(A)
        review = json.loads(self.cli("orphans", "--dry-run", "--json"))["storage"][0]
        self.assertTrue(review["prefix_confirmation"])
        self.assertEqual(review["classification"], "STALE_MAPPING")
        self.assertEqual(len(review["installation_profile"]["installations"]), 2)
        plan = orphan_plan(self.inventory())
        selected = [plan.assessments[0].storage]
        plan.review(selected)
        for confirmations in ((), (self.root,), (str(A),)):
            with self.assertRaisesRegex(Refusal, "reviewed prefix path"):
                execute(plan, selected, self.discovery, self.state, mode="permanent",
                        confirmed_prefixes=confirmations)
        self.assertTrue(prefix.exists())
        result = execute(plan, selected, self.discovery, self.state, mode="permanent",
                         confirmed_prefixes=[prefix])
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(prefix.exists())

    def test_multiple_flatpaks_native_appimage_and_emulators_keep_cleanup_available(self):
        prefix, _ = self.game()
        orphan = self.prefix(C)
        for identifier, (command, args) in enumerate((
                ("/usr/bin/flatpak", "run org.mozilla.firefox"),
                ("flatpak", "--user run org.kde.kwrite"),
                ("org.mozilla.Thunderbird", ""),
                (write(self.base / "Text Editor"), ""),
                (write(self.base / "Personal Tool.AppImage"), ""),
                (write(self.base / "pcsx2.AppImage"), "-batch"),
                ("/usr/bin/flatpak", "run org.libretro.RetroArch"),
                ("/usr/bin/flatpak", "run org.DolphinEmu.dolphin-emu"),
                ("/usr/bin/flatpak", "run com.heroicgameslauncher.hgl"),
                ("/usr/bin/flatpak", "run net.lutris.Lutris"),
                ("/usr/bin/flatpak", "run com.usebottles.bottles")), 5000):
            self.shortcut(identifier, command, f"Native app {identifier}", options=args)
        inventory = self.inventory()
        self.assertEqual([g.kind for g in inventory.games[1:]], [
            "flatpak", "flatpak", "flatpak", "native", "appimage", "emulator", "emulator",
            "emulator", "launcher", "launcher", "launcher"])
        plan = self.plan(inventory)
        self.assertEqual(self.remove(plan, [row.storage for row in plan.assessments if row.default])["status"],
                         "complete")
        self.assertFalse(prefix.exists())
        plan = orphan_plan(self.inventory(), kind="prefix")
        row = next(row for row in plan.assessments if row.storage.path == orphan)
        self.assertFalse(row.prefix_confirmation)
        self.assertEqual(self.remove(plan, [row.storage])["status"], "complete")
        self.assertFalse(orphan.exists())

    def test_opaque_bash_and_python_are_scoped_across_accounts(self):
        prefix, _ = self.game()
        orphan = self.prefix(C)
        shader = self.shader(417)
        self.shortcut(B, "/usr/bin/bash", "My Bash script", options=quoted(write(self.base / "script.sh")))
        self.shortcut(419, "/usr/bin/python3.13", "My Python script", user="99",
                      options=quoted(write(self.base / "script.py")))
        plan = self.plan()
        self.assertEqual(self.remove(plan, [row.storage for row in plan.assessments if row.default])["status"],
                         "complete")
        self.assertFalse(prefix.exists())
        orphans = orphan_plan(self.inventory())
        cache = next(row for row in orphans.assessments if row.storage.path == shader)
        self.assertEqual(cache.classification, "ORPHANED")
        self.assertEqual(self.remove(orphans, [cache.storage])["status"], "complete")
        self.assertFalse(shader.exists())
        row = next(row for row in orphans.assessments if row.storage.path == orphan)
        self.assertTrue(row.prefix_confirmation)
        self.assertTrue(any("My Bash script" in reason and "account 99" in reason for reason in row.reasons))

    def test_nested_shell_command_with_symlink_path_protects_only_its_dependency(self):
        import shlex
        prefix, exe = self.game()
        unrelated = self.shader(800)
        alias = self.base / "Wine data alias"
        alias.symlink_to(prefix, target_is_directory=True)
        launch = shlex.quote(f'cd {shlex.quote(str(alias))}; exec {shlex.quote(str(alias / exe.relative_to(prefix)))}')
        self.shortcut(B, "/bin/bash", "Script alias", user="99", options=f"-lc {launch}")
        plan = self.plan()
        self.assertEqual(plan.assessments[0].classification, "SHARED")
        self.assertFalse(plan.assessments[0].reviewable)
        self.assertTrue(any("Script alias" in reason for reason in plan.assessments[0].reasons))
        self.assertTrue(plan.inventory.assess(plan.inventory.by_path[unrelated]).reviewable)

    def test_flatpak_filesystem_arg_explicitly_protects_prefix(self):
        prefix, _ = self.game()
        self.shortcut(B, "/usr/bin/flatpak", "Editor", options=f"run --filesystem={quoted(prefix)}:ro org.kde.kate")
        plan = self.plan()
        self.assertEqual(plan.assessments[0].classification, "SHARED")
        self.assertFalse(plan.assessments[0].reviewable)
        self.assertEqual(plan.inventory.games[1].kind, "flatpak")

    def test_dynamic_scope_and_malformed_text_keep_specific_references(self):
        prefix, _ = self.game()
        other_shader = self.shader(801)
        self.shortcut(B, "/bin/bash", "Scoped script",
                      options=f'''-c 'wine "$ROOT/compatdata/{A}/pfx/drive_c/Game.exe"''')
        plan = self.plan()
        self.assertEqual(plan.assessments[0].classification, "SHARED")
        self.assertFalse(plan.assessments[0].reviewable)
        self.assertTrue(plan.inventory.assess(plan.inventory.by_path[other_shader]).reviewable)
        self.assertTrue(prefix.exists())
        self.rows["42"]["1"]["LaunchOptions"] = f'-c "wine /mount/compatdata/{A}/pfx/drive_c/Game.exe'
        self.write_accounts("42")
        self.assertEqual(self.plan().assessments[0].classification, "SHARED")

    def test_overrides_protect_prefix_and_leave_unrelated_game_removable(self):
        owned, _ = self.game()
        custom = self.prefix(C)
        for identifier, key, path in ((B, "WINEPREFIX", custom / "pfx"),
                                      (301, "STEAM_COMPAT_DATA_PATH", custom)):
            self.shortcut(identifier, "/usr/bin/flatpak", f"Override {key}",
                          options=f"env {key}={quoted(path)} %command% run org.kde.kwrite")
        plan = self.plan()
        self.assertEqual(plan.inventory.assess(plan.inventory.by_path[custom]).classification, "SHARED")
        self.assertEqual(self.remove(plan, [row.storage for row in plan.assessments if row.default])["status"],
                         "complete")
        self.assertFalse(owned.exists())
        self.assertTrue(custom.exists())

    def test_recognised_launchers_share_a_prefix_via_working_directory(self):
        prefix, _ = self.game()
        self.shortcut(B, "/usr/bin/flatpak", "Heroic", work=prefix / "pfx",
                      options="run com.heroicgameslauncher.hgl")
        row = self.plan().assessments[0]
        self.assertEqual(row.classification, "SHARED")

    def test_gamescope_mangohud_and_gamemode_wrap_known_game(self):
        prefix = self.prefix(A)
        exe = write(prefix / "pfx/drive_c/Games/Real Game/Real.exe")
        self.shortcut(A, exe, options="env MANGOHUD=1 gamescope -W 1280 -- mangohud --dlsym gamemoderun %command%")
        plan = self.plan()
        self.assertEqual(plan.game.kind, "windows")
        self.assertEqual(self.remove(plan, [row.storage for row in plan.assessments if row.default])["status"],
                         "complete")
        self.assertFalse(prefix.exists())

    def test_global_metadata_blocks_still_report_the_problem(self):
        prefix, _ = self.game()
        self.libraries(self.base / "unmounted")
        self.shortcut(B, "/usr/bin/flatpak", "Flatpak", options="run org.kde.kwrite")
        write(self.root / "userdata/99/config/shortcuts.vdf", b"\0shortcut\0\xff")
        row = self.plan().assessments[0]
        self.assertFalse(row.reviewable)
        self.assertTrue(any("Library unavailable" in reason for reason in row.reasons))
        self.assertTrue(any("shortcuts.vdf" in reason for reason in row.reasons))
        doctor = json.loads(self.cli("doctor", "--json", status=1))
        self.assertTrue(doctor["discovery_blocks_globally"])
        self.assertTrue(prefix.exists())

    def test_doctor_names_unresolved_shortcuts_without_disclosing_arguments(self):
        prefix, _ = self.game()
        self.shortcut(B, "/usr/bin/python3", "Private script name", options=f"--secret=secret-token-987 {quoted(prefix)}")
        payload = self.cli("doctor", "--json")
        self.assertNotIn("secret-token-987", payload)
        report = json.loads(payload)
        self.assertEqual(report["shortcut_counts"]["resolved"], 1)
        self.assertEqual(report["shortcut_counts"]["opaque"], 1)
        self.assertEqual(report["shortcut_counts"]["unresolved"], 1)
        row = report["shortcut_issues"][0]
        self.assertEqual(row["appid"], B)
        self.assertEqual(row["affected_storage"][0]["path"], str(prefix))
        self.assertFalse(row["blocks_globally"])
        self.assertTrue(row["orphan_prefix_review"])
        redacted = self.cli("doctor", "--redacted", "--json")
        self.assertNotIn("Private script name", redacted)
        self.assertNotIn(str(prefix), redacted)

    def test_hundreds_of_mixed_shortcuts_still_use_metadata_indexes_and_cached_profiles(self):
        from unittest.mock import patch
        from deckcleanlib.prefix import prefix_profile
        first, _ = self.game(A, B, title="Selected Windows title")
        exe = write(self.base / "Native")
        for offset in range(90):
            for slot, program, options in ((0, exe, ""), (1, "flatpak", "run org.kde.kwrite"),
                                           (2, "flatpak", "run org.libretro.RetroArch"),
                                           (3, exe.with_suffix(".exe"), "")):
                identifier = 10000 + offset * 4 + slot
                self.rows["42"][str(identifier)] = {"AppName": f"App {identifier}", "appid": identifier,
                                                   "Exe": quoted(program), "LaunchOptions": options}
        self.write_accounts("42")
        with patch("deckcleanlib.inventory.prefix_profile", wraps=prefix_profile) as scan:
            inventory = self.inventory()
            inventory.shortcut_diagnostics()
            self.assertEqual(len(inventory.games), 361)
            self.assertEqual(scan.call_count, 0)
            plan = self.plan(inventory)
            self.plan(inventory)
            self.assertEqual(scan.call_count, 2)
        self.assertEqual(self.remove(plan, [row.storage for row in plan.assessments if row.default])["status"],
                         "complete")
        self.assertFalse(first.exists())
        self.assertFalse((first.parent / str(B)).exists())

    def test_history_names_old_game_and_stale_mapping_with_native_shortcuts(self):
        prefix, _ = self.game(title="Remembered")
        self.shortcut(B, "flatpak", "Another programme", options="run org.kde.kwrite")
        self.state.update(self.inventory())
        self.rows["42"].pop("0")
        self.write_accounts("42")
        self.mapping(A)
        inventory = self.inventory()
        row = orphan_plan(inventory).assessments[0]
        self.assertEqual(row.classification, "STALE_MAPPING")
        self.assertTrue(row.reviewable)
        self.assertEqual(inventory.title(row.storage), "Remembered (previously seen)")
        self.assertEqual(self.remove(orphan_plan(inventory), [row.storage])["status"], "complete")
        self.assertFalse(prefix.exists())

    def test_list_dry_run_does_not_update_inventory(self):
        self.game()
        self.assertEqual(json.loads(self.cli("list", "--dry-run", "--json"))["non_steam_count"], 1)
        self.assertFalse((self.base / "state-home").exists())

    def test_emudeck_shell_wrapper_is_recognised_with_residual_uncertainty(self):
        prefix, _ = self.game()
        script = write(self.base / "Emulation/tools/retroarch.sh")
        self.shortcut(B, "/usr/bin/bash", "Saved console entry", options=quoted(script))
        self.shortcut(C, "flatpak", "Dolphin", options="run org.kde.dolphin")
        inventory = self.inventory()
        bash, dolphin = inventory.games[1:]
        self.assertEqual((bash.kind, bash.recognised), ("opaque", "emulator"))
        self.assertEqual(dolphin.kind, "flatpak")
        row = self.plan(inventory).assessments[0]
        self.assertEqual(row.storage.path, prefix)
        self.assertTrue(row.reviewable)
        counts, _ = inventory.shortcut_diagnostics()
        self.assertEqual((counts["emulator"], counts["opaque"]), (1, 1))

    def test_whole_prefix_confirmation_does_not_bypass_running_game(self):
        prefix = self.prefix(A)
        for folder in ("One", "Two"):
            write(prefix / f"pfx/drive_c/GOG Games/{folder}/Game.exe")
        plan = orphan_plan(self.inventory())
        selected = [plan.assessments[0].storage]
        plan.review(selected)
        fake = self.proc / "4567"
        import os
        write(fake / "status", f"Uid:\t{os.geteuid()}\n")
        write(fake / "cmdline", b"wine\0")
        write(fake / "environ", os.fsencode(f"WINEPREFIX={prefix}/pfx") + b"\0")
        with self.assertRaisesRegex(Refusal, "processes are running"):
            execute(plan, selected, self.discovery, self.state, mode="permanent",
                    confirmed_prefixes=[prefix])
        self.assertTrue(prefix.exists())

    def test_cli_requires_full_path_before_global_orphan_confirmation(self):
        import os
        import pty
        import select
        import subprocess
        import time

        prefix = self.prefix(A)
        for folder in ("One", "Two"):
            write(prefix / f"pfx/drive_c/GOG Games/{folder}/Game.exe")
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        from test_deckclean import REPO
        process = subprocess.Popen(self.cli_command("orphans", "--permanent"), cwd=REPO, env=self.env,
                                   stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        self.addCleanup(process.wait, timeout=5)
        self.addCleanup(process.terminate)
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
        self.assertIn(b"GOG Games/One", output)
        self.assertIn(b"GOG Games/Two", output)
        os.write(master, b"1\n\n")
        wait_for(b"candidate files")
        os.write(master, b"\n")
        token = os.fsencode(f"PERMANENTLY DELETE PREFIX {prefix}")
        wait_for(token)
        self.assertTrue(prefix.exists())
        os.write(master, token + b"\n")
        wait_for(b"Type PERMANENTLY DELETE ORPHANS")
        self.assertTrue(prefix.exists())
        os.write(master, b"PERMANENTLY DELETE ORPHANS\n")
        wait_for(b"deleted")
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertFalse(prefix.exists())

    def test_independent_executable_inside_conventional_server_directory_is_ambiguous(self):
        prefix, exe = self.game()
        unrelated = write(exe.parent / "Server/UnrelatedGame.exe")
        self.shader(A)
        plan = self.plan()
        assessment = next(row for row in plan.assessments if row.storage.path == prefix)
        self.assertEqual(plan.inventory.profile(assessment.storage).ownership, "POSSIBLY_SHARED")
        self.assertFalse(assessment.reviewable)
        with self.assertRaises(Refusal):
            plan.review([assessment.storage])
        self.assertTrue(unrelated.exists())

    def test_proton_binary_variants_are_recognised_as_one_family(self):
        prefix = self.prefix(A)
        folder = prefix / "pfx/drive_c/Custom/Binaries"
        exe = write(folder / "Win64/Game-Win64-Shipping.exe")
        write(folder / "Win32/Game-Win32-Shipping.exe")
        write(folder / "Dedicated Server/Game-DedicatedServer.exe")
        self.shortcut(A, exe)
        plan = self.plan()
        self.assertEqual(plan.inventory.profile(plan.assessments[0].storage).ownership,
                         "CONFIRMED_SINGLE_INSTALLATION")
        self.assertTrue(plan.assessments[0].default)
