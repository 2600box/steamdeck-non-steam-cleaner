# tests/test_tui.py
"""Catalogue and real curses regressions on synthetic Steam libraries."""
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import signal
import struct
import subprocess
import termios
import time
import unittest
from unittest.mock import patch

from deckcleanlib.catalog import Catalogue, Volumes, addition, duplicate_groups, filtered, matches, title_key
from deckcleanlib.inventory import Meter
from deckcleanlib.tui import Cursor, Row, curses, fit
from test_deckclean import A, B, C, REPO, Fixture, quoted, write


class CatalogueTests(Fixture):
    def factory(self, volumes=None):
        inv = self.inventory()
        return Catalogue(inv, Meter(), volumes or Volumes(locations={}))

    def test_large_library_discovery_search_and_independent_filters(self):
        prefix, exe = self.game(A, A, "Sea of Stars")
        self.shortcut(B, exe, "SEA—OF STARS", user="67")
        sd = self.base / "micro SD"
        rom = write(sd / "Emulation/roms/ps2/Dark Seed.iso")
        for index in range(1100):
            if index % 2:
                target = "/usr/bin/flatpak"
                opts = f"run org.libretro.RetroArch {quoted(rom)}"
            else:
                target = "/usr/bin/flatpak"
                opts = "run com.heroicgameslauncher.hgl"
            self.rows["42"][str(index + 1)] = {"appid": 100000 + index, "AppName": f"Library item {index}",
                                                 "Exe": quoted(target), "LaunchOptions": opts}
        self.write_accounts("42")
        write(self.root / "steamapps/appmanifest_71.acf",
              '"AppState" { "appid" "71" "name" "Sea of Stars" "installdir" "Steam copy" }')
        write(self.root / "steamapps/common/Steam copy/content")
        catalogue = self.factory(Volumes(locations={sd: "microSD"}))
        self.assertEqual(len(catalogue.rows), 1103)
        rows, _ = filtered(catalogue.rows, {"kind": "all"}, "sea stars")
        self.assertEqual(len(rows), 3)
        self.assertIn("steam", {row.kind for row in rows})
        self.assertEqual(len(catalogue.exact["sea of stars"]), 3)
        self.assertEqual(catalogue.aggregate([row for row in rows if row.kind != "steam"])[0],
                         catalogue.meter([prefix])["allocated_bytes"])
        self.assertTrue(all(not row.eligible for row in rows))
        selected, excluded = filtered(catalogue.rows, {"kind": "non-steam", "hide_roms": True})
        self.assertEqual(excluded, 550)
        self.assertEqual(len(selected), 552)
        self.assertEqual(len(filtered(catalogue.rows, {"kind": "steam"})[0]), 1)
        self.assertEqual(len(filtered(catalogue.rows, {"kind": "all", "microsd": True})[0]), 550)
        self.assertTrue(any("Heroic" not in row.title and row.status == "Protected" for row in selected))

    def test_search_accents_punctuation_token_order_and_fuzzy(self):
        index = title_key("Résident Evil — Code: Veronica X")
        self.assertTrue(matches(index, "veronica resident code"))
        self.assertFalse(matches(index, "veronca"))
        self.assertTrue(matches(index, "veronca", True, index))
        self.assertEqual(title_key("Super Mario Galaxy 2"), "super mario galaxy 2")

    def test_dates_prefer_birth_then_first_seen_and_keep_unknown_last(self):
        self.game(A, A, "Old")
        with patch("deckcleanlib.catalog.birth_time", return_value=None):
            first = self.factory()
            self.state.update(first.inventory)
            self.assertIsNone(self.factory().rows[0].added)
            exe = write(self.base / "new.exe")
            self.shortcut(B, exe, "New")
            new = self.factory()
            self.state.update(new.inventory)
            for descending in (True, False):
                rows, _ = filtered(self.factory().rows, {"sort": "added", "descending": descending})
                self.assertEqual([row.title for row in rows], ["New", "Old"])
                self.assertEqual(rows[0].date_source, "first seen")
            self.assertEqual(addition([], {"first_seen": "bad date"}), (None, "unknown"))
        with patch("deckcleanlib.catalog.birth_time", return_value=1700000000):
            row = self.factory().rows[0]
            self.assertTrue(row.date_source.startswith("estimated"))
            self.assertEqual(row.added, 1700000000)

    def test_size_sort_and_artwork_only_marked_partial(self):
        self.shortcut(A, "/usr/bin/flatpak", "Launcher", options="run org.kde.kwrite")
        write(self.root / f"userdata/42/config/grid/{A}.png")
        self.game(B, B, "Installed")
        row, other = self.factory().rows
        self.assertTrue(row.partial)
        self.assertIsNone(row.install)
        sorted_rows, _ = filtered([row, other], {"sort": "size"})
        self.assertEqual(sorted_rows[0].title, "Installed")

    def test_srm_flatpak_and_emudeck_shell_quoted_rom_references(self):
        import shlex
        sd = self.base / "Media"
        target = write(sd / "Emulation/roms/gc/Super Mario Galaxy.rvz")
        symlink = self.base / "symlink.rvz"
        symlink.symlink_to(target)
        emudeck = self.base / "EmuDeck/Dolphin.sh"
        command = shlex.quote(f"{shlex.quote(str(emudeck))} -e {shlex.quote(str(symlink))}")
        self.shortcut(A, "/bin/bash", "Super Mario Galaxy", options=f"-lc {command}")
        self.shortcut(B, "/usr/bin/flatpak", "Super Mario Galaxy 2",
                      options=f"run org.DolphinEmu.dolphin-emu --file-forwarding @@ {quoted(target)} @@")
        self.shortcut(C, "/usr/bin/flatpak", "Dolphin", options="run org.DolphinEmu.dolphin-emu")
        windows = write(sd / "Windows game/Play.exe")
        self.shortcut(4000, windows, "Windows game")
        rows = self.factory(Volumes(locations={sd: "microSD"})).rows
        self.assertEqual([item.sd_rom for item in rows], [True, True, False, False])
        self.assertEqual(rows[0].roms, (target,))
        self.assertTrue(rows[2].rom_uncertain)
        self.assertFalse(duplicate_groups(rows))
        self.assertTrue(self.factory(Volumes([target.parent], locations={})).rows[0].sd_rom)

    def test_exact_and_broad_duplicates_have_separate_numbered_sequels(self):
        for i, title in enumerate(("Dark Seed", "Dark Seed (USA)", "Dark Seed 2", "Dark Seed: Deluxe Edition")):
            self.shortcut(10000 + i, "/usr/bin/flatpak", title, options="run org.kde.kwrite")
        rows = self.factory().rows
        self.assertFalse(duplicate_groups(rows))
        groups = duplicate_groups(rows, broad=True)
        self.assertEqual(len(groups["dark seed"]), 3)
        self.assertNotIn("dark seed 2", groups)

    def test_cli_compact_and_extended_sort_filter_options(self):
        self.shortcut(A, "/usr/bin/bash", "Unresolved script", options="-c true")
        plain = self.cli("list")
        self.assertIn("Unresolved script", plain)
        self.assertNotIn("interpreter", plain)
        self.assertIn("interpreter", self.cli("list", "--verbose"))
        report = json.loads(self.cli("search", "unresolv script", "--fuzzy", "--sort", "added", "--json"))
        self.assertEqual(report["games"][0]["appid"], A)

    def test_cursor_retains_exact_selected_row_after_reorder_and_resize(self):
        cursor = Cursor(key="two", index=1, top=1, marks={"two"})
        rows = [Row("two", "Same title"), Row("one", "Same title")]
        cursor.sync(rows, 1)
        self.assertEqual(cursor.index, 0)
        self.assertEqual(cursor.selected(rows)[0].key, "two")
        self.assertEqual(fit("漢ab", 3), "漢a")


@unittest.skipIf(curses is None, "Python curses unavailable")
class TerminalTests(Fixture):
    def terminal(self, *args, rows=24, cols=80, program=None):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.resize(slave, rows, cols)
        before = termios.tcgetattr(slave)
        command = self.cli_command(*args) if program is None else [str(program), "--steam-root", str(self.root), *args]
        proc = subprocess.Popen(command, cwd=REPO, env={**self.env, "TERM": "xterm-256color", "NO_COLOR": "1"},
                                stdin=slave, stdout=slave, stderr=slave)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        return proc, master, slave, before, bytearray()

    @staticmethod
    def resize(fd, rows, cols):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def await_text(self, session, expected):
        proc, master, _, _, output = session
        until = time.monotonic() + 20
        while expected not in output and time.monotonic() < until:
            if select.select([master], [], [], 0.1)[0]:
                output.extend(os.read(master, 16384))
            elif proc.poll() is not None:
                break
        self.assertIn(expected, output, output[-5000:].decode(errors="replace"))

    def step(self, session, keys, label):
        session[-1].clear()
        os.write(session[1], keys)
        self.await_text(session, label)

    def test_large_curses_library_search_duplicate_views_and_resize(self):
        self.game(A, A, "Sea of Stars")
        duplicate = self.base / "duplicate.exe"
        write(duplicate)
        self.shortcut(B, duplicate, "Sea of Stars", user="67")
        for i in range(1100):
            self.rows["42"][str(i + 1)] = {"AppName": f"Retro entry {i:04d}", "appid": 200000 + i,
                                           "Exe": quoted("flatpak"),
                                           "LaunchOptions": "run org.libretro.RetroArch"}
        self.write_accounts("42")
        session = self.terminal(rows=18, cols=65)
        self.await_text(session, b"1102 games")
        self.step(session, b"/sea stars", b"2 matches")
        self.step(session, b"q", b"No results")
        self.step(session, b"\x1b", b"1102 games")
        self.step(session, b"d", b"Duplicate titles")
        self.step(session, b"\r", b"2 copies")
        self.step(session, b"\r", b"Last played")
        self.step(session, b"\x1b", b"2 copies")
        self.step(session, b"\x1b", b"Normalised exact")
        self.step(session, b"\x1b", b"1102 games")
        self.resize(session[2], 10, 29)
        session[-1].clear()
        os.kill(session[0].pid, signal.SIGWINCH)
        self.await_text(session, b"deckclean")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)
        self.assertEqual(termios.tcgetattr(session[2]), session[3])

    def test_removal_preview_and_incorrect_confirmation_preserve_files(self):
        prefix, _ = self.game()
        session = self.terminal()
        self.await_text(session, b"1 games")
        self.step(session, b"x", b"Review components")
        for reply in (b"\r", b"y\r", b"yesplease\r", b"yes\x1b", b"x\r", b"no\r"):
            self.step(session, b"x", b"yes/no + Enter")
            self.step(session, reply, b"Review components")
            self.assertTrue(prefix.exists())
        os.write(session[1], b"\x1bq")
        self.assertEqual(session[0].wait(timeout=8), 0)
        self.assertEqual(termios.tcgetattr(session[2]), session[3])

    def test_confirmed_curses_removal_uses_the_backend(self):
        prefix, exe = self.game()
        save = write(exe.parent / "Saves/slot.sav", b"restore me")
        session = self.terminal()
        self.await_text(session, b"1 games")
        self.step(session, b"x", b"Review components")
        self.step(session, b"tx", b"Removal preview")
        self.await_text(session, b"Delete permanently? yes/no + Enter")
        self.step(session, b"YES\r", b"Verified backup")
        self.assertFalse(prefix.exists())
        self.assertFalse(save.exists())
        self.step(session, b"\x1b", b"1 games")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)

    def test_single_answer_covers_orphan_batch_and_disabled_backup(self):
        prefixes = [self.prefix(A), self.prefix(B)]
        for prefix in prefixes:
            for name in ("One", "Two"):
                write(prefix / f"pfx/drive_c/GOG Games/{name}/Game.exe")
            write(prefix / "pfx/drive_c/users/steamuser/Saved Games/One/main.sav")
        self.mapping(A, B)
        session = self.terminal(rows=29, cols=63)
        self.await_text(session, b"0 games")
        self.step(session, b"l", b"Duplicate titles")
        self.step(session, b"l", b"Proton prefixes")
        self.step(session, b" j x", b"Review components")
        self.step(session, b" j btx", b"Whole prefixes included")
        self.await_text(session, b"Save backup OFF")
        self.await_text(session, b"Outside the save backup")
        self.await_text(session, b"Delete permanently? yes/no")
        self.assertTrue(all(path.exists() for path in prefixes))
        self.step(session, b"yes\r", b"Removal result")
        self.assertFalse(any(path.exists() for path in prefixes))
        self.step(session, b"\x1b", b"Proton prefixes")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)

    def test_ctrl_c_restores_terminal(self):
        self.game()
        session = self.terminal()
        self.await_text(session, b"1 games")
        os.kill(session[0].pid, signal.SIGINT)
        self.assertEqual(session[0].wait(timeout=8), 3)
        self.assertEqual(termios.tcgetattr(session[2]), session[3])

    def test_installed_zipapp_launches_curses(self):
        dest = self.base / "install"
        subprocess.run([str(REPO / "install.sh"), "--prefix", str(dest)], cwd=REPO, env=self.env,
                       capture_output=True, check=True, timeout=15)
        self.game()
        session = self.terminal(program=dest / "bin/deckclean")
        self.await_text(session, b"deckclean | Games")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)

    def test_filter_changes_do_not_hide_shared_dependencies_from_removal(self):
        prefix, exe = self.game(A, A, "Visible Game")
        self.shortcut(B, exe, "Hidden duplicate", user="67")
        session = self.terminal()
        self.await_text(session, b"2 games")
        self.step(session, b"/visible\r", b"1 games")
        self.step(session, b"x", b"Removal protected")
        self.await_text(session, b"Hidden duplicate")
        self.assertTrue(prefix.exists())
        self.step(session, b"\x1b", b"1 games")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)

    def test_switching_source_persists_browser_preference(self):
        self.game()
        session = self.terminal()
        self.await_text(session, b"1 games")
        self.step(session, b"a", b"all")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)
        data = json.loads((self.base / "state-home/deckclean/browser.json").read_text())
        self.assertEqual(data["kind"], "all")
        again = self.terminal()
        self.await_text(again, b"ROMs excluded")
        self.await_text(again, b"all")
        os.write(again[1], b"q")
        self.assertEqual(again[0].wait(timeout=8), 0)

    def test_backup_view_previews_and_restores_exact_files(self):
        from deckcleanlib.removal import execute

        prefix, exe = self.game()
        saved = write(exe.parent / "Saves/slot.sav", b"save state")
        plan = self.plan()
        selected = [item.storage for item in plan.assessments if item.default]
        plan.review(selected)
        result = execute(plan, selected, self.discovery, self.state, mode="permanent",
                         backup_folder=self.base / "data/deckclean/backups")
        self.assertEqual(result["status"], "complete")
        session = self.terminal()
        self.await_text(session, b"1 games")
        for heading in (b"Duplicate titles", b"Proton prefixes", b"Shader caches",
                        b"Orphaned storage", b"Save backups"):
            self.step(session, b"l", heading)
        self.step(session, b"x", b"Restore preview")
        self.assertFalse(prefix.exists())
        self.await_text(session, b"Restore these saves? yes/no")
        self.step(session, b"no\r", b"Save backups")
        self.assertFalse(prefix.exists())
        self.step(session, b"x", b"Restore preview")
        self.step(session, b"yes\r", b"Restored 1 file")
        self.assertEqual(saved.read_bytes(), b"save state")
        self.step(session, b"\x1b", b"Save backups")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)

    def test_mobile_prefix_review_removes_shortcut_and_data_after_confirmation(self):
        from test_shortcut_edit import unreal_game
        prefix, root = unreal_game(self)
        session = self.terminal(rows=29, cols=63)
        self.await_text(session, b"1 games")
        self.step(session, b"l", b"Duplicate titles")
        self.step(session, b"l", b"Proton prefixes")
        self.step(session, b"x", b"Review components")
        self.step(session, b"stx", b"Removal preview")
        self.await_text(session, b"Remove shortcut")
        self.await_text(session, b"Delete permanently and remove shortcut? yes/no")
        self.assertTrue(prefix.exists())
        self.step(session, b"yes\r", b"Shortcut removed")
        self.assertFalse(prefix.exists())
        self.assertEqual(self.discovery().shortcuts, [])
        self.step(session, b"\x1b", b"Proton prefixes")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)

    def test_declined_shortcut_confirmation_keeps_database_and_storage(self):
        prefix, _ = self.game()
        db = self.root / "userdata/42/config/shortcuts.vdf"
        before = db.read_bytes()
        session = self.terminal()
        self.await_text(session, b"1 games")
        self.step(session, b"x", b"Review components")
        self.step(session, b"sx", b"Removal preview")
        self.step(session, b"no\r", b"Review components")
        self.assertTrue(prefix.exists())
        self.assertEqual(before, db.read_bytes())
        os.write(session[1], b"\x1bq")
        self.assertEqual(session[0].wait(timeout=8), 0)

    def test_phone_blocked_preview_explains_x_and_shows_navigation(self):
        from test_processes import task
        prefix, exe = self.game()
        for i in range(60):
            write(exe.parent / f"Saves/slot{i:02d}.sav")
        write(exe.parent / "Saves/zz-last.sav")
        entry = task(self.proc, 909, 1, "unknown", "unknown", "--private-argument")
        write(entry / "environ", b"unreadable")
        command = self.cli_command()
        command[2] = """
from pathlib import Path
from functools import partial
from deckcleanlib import tui
import sys
tui.process_label = partial(tui.process_label, proc=Path(sys.argv[1]))
read = Path.read_bytes
def restricted(path):
    data = read(path)
    if path.name == "environ" and data == b"unreadable":
        raise PermissionError()
    return data
Path.read_bytes = restricted
""" + command[2]
        with patch.object(self, "cli_command", return_value=command):
            session = self.terminal(rows=49, cols=63)
        self.await_text(session, b"1 games")
        self.step(session, b"x", b"Review components")
        self.step(session, b"tx", b"Unverified processes (1)")
        self.await_text(session, b"j down  k up  g top  G end")
        self.await_text(session, b"Blocked  X details")
        self.assertNotIn(b"yes/no", session[-1])
        self.step(session, b"yes\r", b"Review components")
        self.assertTrue(prefix.exists())
        self.step(session, b"x", b"Unverified processes (1)")
        self.step(session, b"j", b"slot")
        self.step(session, b"k", b"BLOCKED")
        self.step(session, b"G", b"zz-last")
        self.step(session, b"g", b"BLOCKED")
        self.step(session, b"x", b"909  unknown  (parent 1)")
        self.assertNotIn(b"private-argument", session[-1])
        self.assertNotIn(b"PERMANENTLY DELETE", session[-1])
        self.assertTrue(prefix.exists())
        self.step(session, b"\x1b", b"Removal preview")
        self.step(session, b"\x1b", b"Review components")
        write(entry / "environ", f"SteamAppId={A}\0")
        self.step(session, b"x", b"Associated processes running")
        self.step(session, b"\x1b", b"Review components")
        write(entry / "environ", b"")
        self.step(session, b"x", b"Delete permanently? yes/no")
        self.assertTrue(prefix.exists())
        os.write(session[1], b"\x1b\x1bq")
        self.assertEqual(session[0].wait(timeout=8), 0)

    def test_mobile_live_preview_and_verified_removal_with_stale_vdf(self):
        from test_processes import gaming_session
        from test_shortcut_edit import unreal_game
        prefix, _ = unreal_game(self)
        gaming_session(self.proc)
        write(prefix / "pfx/drive_c/users/steamuser/Desktop/notes.txt", "unbacked")
        alias = self.base / ".local/share/Steam"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(self.root)
        db = self.root / "userdata/42/config/shortcuts.vdf"
        before = db.read_bytes()
        command = self.cli_command()
        # Isolate all client traffic from the test runner's Steam installation.
        command[2] = """
from unittest.mock import patch
from deckcleanlib.shortcut_edit import SteamRunning
from pathlib import Path
read = Path.read_bytes
def restricted(path):
    if path.name == "environ":
        raise PermissionError()
    return read(path)
patch.object(Path, "read_bytes", restricted).start()
patch("deckcleanlib.shortcut_edit.require_steam_closed", side_effect=SteamRunning()).start()
patch("deckcleanlib.steam_live._target", return_value="/devtools/page/123").start()
patch("deckcleanlib.steam_live._request", side_effect=lambda path, js:
      "removed" if '"remove": true' in js else "verified").start()
""" + command[2]
        with patch.object(self, "cli_command", return_value=command):
            session = self.terminal(rows=29, cols=63)
        self.await_text(session, b"1 games")
        self.step(session, b"x", b"Review components")
        self.step(session, b"sx", b"Live Steam")
        self.assertTrue(prefix.exists())
        self.await_text(session, b"Outside the save backup")
        self.await_text(session, b"Trash files and remove shortcut? yes/no")
        self.step(session, b"Gyes\r", b"Removal verified")
        self.assertFalse(prefix.exists())
        self.assertEqual(before, db.read_bytes())
        self.step(session, b"\x1b", b"No results")
        os.write(session[1], b"q")
        self.assertEqual(session[0].wait(timeout=8), 0)
