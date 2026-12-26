# tests/test_processes.py
"""Restricted SteamOS sessions and the boundary with game processes."""
import os
from pathlib import Path
from unittest.mock import patch

from deckcleanlib.fs import Refusal
from deckcleanlib.processes import process_label, running, snapshot
from deckcleanlib.removal import execute
from test_deckclean import A, Fixture, write


def task(proc, pid, parent, name, *argv, uid=None):
    entry = proc / str(pid)
    if uid is None:
        uid = os.geteuid()
    write(entry / "status", f"Name:\t{name}\nPPid:\t{parent}\nUid:\t{uid}\n")
    write(entry / "cmdline", b"".join(os.fsencode(arg) + b"\0" for arg in argv))
    write(entry / "environ", b"")
    return entry


def gaming_session(proc):
    task(proc, 1354, 1, "systemd", "/usr/lib/systemd/systemd", "--user")
    task(proc, 1370, 1354, "(sd-pam)", "(sd-pam)")
    task(proc, 1558, 1354, "gamescope-wl", "/usr/bin/gamescope", "-e", "--", "steam")
    task(proc, 2211, 1354, "xdg-document-po")
    task(proc, 2217, 2211, "fusermount3", "fusermount3", "-o", "rw", "--", "/run/user/1000/doc")
    task(proc, 4172, 1, "Decky Loader", uid=0)
    for pid, name in enumerate(("MagicPods", "EmuDecky", "SteamGridDB", "MagicBlack", "Storage Cleaner",
                                "CheatDeck", "TabMaster", "MoonDeck", "Decky LSFG-VK"), 4173):
        task(proc, pid, 4172, name, f"{name} (/home/deck/homebrew/plugins/{name}/main.py)")
    task(proc, 201876, 1, "sshd-session", uid=0)
    task(proc, 201884, 201876, "sshd-session", "sshd-session: deck@pts/0")


class SessionTests(Fixture):
    def setUp(self):
        super().setUp()
        original = Path.read_bytes

        def restricted(path):
            if path.name == "environ" and self.proc in path.parents:
                raise PermissionError()
            return original(path)

        patcher = patch.object(Path, "read_bytes", restricted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_helpers_still_checked_for_path_and_executable_matches(self):
        gaming_session(self.proc)
        prefix, exe = self.game()
        processes, unknown = snapshot(self.proc)
        self.assertEqual(len(processes), 14)
        self.assertEqual(unknown, [])
        self.assertIn("parent 4172 Decky Loader", process_label(4173, self.proc))
        self.assertEqual(running([prefix], {A}, exe, self.proc), ([], []))
        (self.proc / "4173/cwd").symlink_to(exe.parent)
        (self.proc / "1558/exe").symlink_to(exe)
        self.assertEqual(running([prefix], {A}, exe, self.proc), ([1558, 4173], []))

    def test_names_alone_never_exempt_unknown_processes_or_plugin_children(self):
        gaming_session(self.proc)
        task(self.proc, 801, 1, "systemd", "systemd")
        task(self.proc, 802, 1, "gamescope-wl", "gamescope")
        task(self.proc, 803, 1, "sshd-session", "sshd-session: deck@pts/0")
        task(self.proc, 804, 1, "fusermount3", "fusermount3")
        task(self.proc, 805, 4172, "EmuDecky", "python3")
        task(self.proc, 806, 4173, "Other", "Other (/plugins/Other/main.py)")
        task(self.proc, 807, 1354, "gamescope-wl", "gamescope", "wine", "Game.exe")
        task(self.proc, 808, 4172, "Test", "Test (/plugins/Test/main.py)", "SteamAppId=42")
        task(self.proc, 809, 1, "other", "--private-argument")
        task(self.proc, 810, 1354, "gamescope-wl", "gamescope", "--", "/usr/bin/wine64")
        self.assertEqual(snapshot(self.proc)[1], list(range(801, 811)))
        self.assertEqual(process_label(809, self.proc), "809  other  (parent 1)")

    def test_process_change_between_preview_and_execution_blocks_deletion(self):
        gaming_session(self.proc)
        prefix, exe = self.game()
        plan = self.plan()
        selected = [row.storage for row in plan.assessments if row.default]
        self.assertEqual(plan.review(selected)["unreadable_pids"], [])
        task(self.proc, 4173, 4172, "MagicPods", "wine", str(exe))
        with self.assertRaisesRegex(Refusal, "processes are running"):
            execute(plan, selected, self.discovery, self.state, mode="permanent")
        self.assertTrue(prefix.exists())
