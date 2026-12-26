"""Install a self-contained zipapp, with no external packages or shell changes."""
import argparse
import os
from pathlib import Path
import shutil
import stat
import tempfile
import zipapp
import zipfile

MARKER = "deckclean-install-marker"
SIGNATURE = b"SteamDeck-Non-Steam-Cleaner/deckclean installer v1\n"


def ours(path):
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.read(MARKER) == SIGNATURE
    except (OSError, KeyError, zipfile.BadZipFile):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, default=Path.home(),
                        help="Install into PATH/bin (default ~/bin).")
    parser.add_argument("--uninstall", action="store_true", help="Remove a deckclean installation.")
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.exit(4, "Run this installer as the deck user without sudo.\n")
    directory = args.prefix.expanduser().absolute() / "bin"
    target = directory / "deckclean"
    if args.uninstall and not os.path.lexists(target):
        print(f"No deckclean installation at {target}")
        return
    original = target.lstat() if os.path.lexists(target) else None
    if original is not None and not ours(target):
        parser.exit(4, f"Existing file is not a deckclean installation: {target}\n")
    if args.uninstall:
        if not os.path.samestat(original, target.lstat()):
            parser.exit(4, "The installed executable changed. Retry uninstall.\n")
        target.unlink()
        print(f"Uninstalled {target}. User data is preserved.")
        return
    directory.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix=".deckclean-install-", dir=directory) as work:
        staging = Path(work) / "app"
        staging.mkdir()
        # Include the catalogue and curses frontend in the same self-contained
        # archive as all existing CLI and backend modules.
        shutil.copytree(source / "deckcleanlib", staging / "deckcleanlib",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copyfile(source / "LICENSE", staging / "LICENSE")
        (staging / MARKER).write_bytes(SIGNATURE)
        (staging / "__main__.py").write_bytes((source / "deckclean").read_bytes())
        artifact = Path(work) / "deckclean"
        zipapp.create_archive(staging, artifact, interpreter="/usr/bin/env python3", compressed=True)
        artifact.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP |
                       stat.S_IROTH | stat.S_IXOTH)
        if original is None:
            os.link(artifact, target)
        else:
            if not os.path.samestat(original, target.lstat()) or not ours(target):
                parser.exit(4, "The installed executable changed. Retry installation.\n")
            os.replace(artifact, target)
    print(f"Installed {target}")


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        raise SystemExit(f"Installation error: {exc}")
