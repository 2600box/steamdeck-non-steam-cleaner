"""Classify launch commands and collect static path references without running them."""
from dataclasses import dataclass, field
import os
from pathlib import Path, PureWindowsPath
import re
import shlex

from .prefix import LAUNCHER

ROM_SUFFIXES = {".7z", ".zip", ".iso", ".cue", ".bin", ".chd", ".rvz", ".gcm", ".wbfs",
                ".wad", ".nes", ".sfc", ".smc", ".gb", ".gbc", ".gba", ".nds", ".3ds",
                ".n64", ".z64", ".v64", ".gen", ".md", ".sms", ".gg", ".pce", ".a26",
                ".pbp", ".cso", ".gdi", ".m3u", ".xci", ".nsp", ".wua", ".wud", ".rpx",
                ".adf", ".d64", ".rom", ".scummvm", ".p8", ".sfrom"}
WRAPPERS = {"env", "gamemoderun", "mangohud", "gamescope"}
INTERPRETER = re.compile(r"^(?:bash|sh|zsh|fish|dash|python(?:\d+(?:\.\d+)?)?|"
                         r"wine(?:64)?|bwrap|proton|steam-run|cmd\.exe|powershell\.exe)$", re.I)
EMULATOR = re.compile(r"retroarch|emudeck|steam[ -]rom[ -]manager|emulationstation|pcsx2|rpcs3|"
                      r"dolphin(?:-emu)?|duckstation|ryujinx|yuzu|cemu|mame|ppsspp", re.I)
FLATPAK_ID = re.compile(r"[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*){2,}", re.ASCII)
ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z_0-9]*)=(.*)$", re.S)
ID_HINT = re.compile(r"(?i)(?:^|[/\\])(compatdata|shadercache)[/\\]([0-9]{1,10})(?![0-9])"
                     r"(?=$|[/\\'\x22\s;:&|\x60)])")
OVERRIDES = {"STEAM_COMPAT_DATA_PATH", "WINEPREFIX"}
DYNAMIC = re.compile(r"\x60|\$(?:\(|\{|[A-Za-z_])")
META = re.compile(r"^[;&|<>]+$")


def real(path):
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return path


def local_path(value, base=None):
    if not value or "\0" in value or DYNAMIC.search(value) or value.startswith("~"):
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    if base and ("/" in value or "\\" not in value):
        return base / path
    return None


def split(value):
    lexer = shlex.shlex(value, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def executable_tokens(value):
    # A Steam Exe field can be an unquoted filename containing spaces.
    first = value.split(maxsplit=1)[0] if value.strip() else ""
    if value.startswith("/") and (Path(value).is_file() or
                                  (Path(value).suffix.casefold() == ".exe" and
                                   command_name(first) not in WRAPPERS | {"flatpak"} and
                                   not is_interpreter(first) and not re.search(r"[;&|<>\x60$]", value))):
        return [value]
    return split(value)


def command_name(value):
    name = Path(value).name.casefold()
    return name.removesuffix(".appimage") if name.endswith(".appimage") else name


def option_labels(value):
    """Show option names without disclosing arbitrary argument values."""
    try:
        tokens = split(value)
    except ValueError:
        return ()
    names = []
    for token in tokens:
        key, sep, _ = token.partition("=")
        if re.fullmatch(r"--?[A-Za-z][A-Za-z0-9_-]*", key) or sep and ASSIGN.fullmatch(token):
            names.append(key)
        elif token == "%command%":
            names.append(token)
    return tuple(dict.fromkeys(names))


@dataclass
class Launch:
    exe: Path = None
    working: Path = None
    kind: str = "unresolved"
    flatpak: bool = False
    recognised: str = ""
    overrides: dict = field(default_factory=dict)
    references: list = field(default_factory=list)
    hints: set = field(default_factory=set)
    issues: list = field(default_factory=list)

    def issue(self, message):
        if message not in self.issues:
            self.issues.append(message)

    def record(self, tokens, depth=0):
        """Keep references from wrapper arguments, assignments and shell command strings."""
        if depth > 4:
            self.issue("Nested launch arguments exceed the inspection limit.")
            return
        for index, token in enumerate(tokens):
            if META.fullmatch(token) or DYNAMIC.search(token):
                self.issue("Launch text contains shell syntax or dynamic variables.")
            key, sep, value = token.partition("=")
            if not sep or "/" in key:
                key, value = "", token
            # Flatpak's filesystem permissions accept a path followed by a mode.
            if key == "--filesystem":
                value = re.sub(r":(?:ro|rw|create)$", "", value)
            # Tokenise a shell command string again only when a launcher supplied
            # it as an argument. Never interpret substitutions or source scripts.
            shell_command = (index and re.fullmatch(r"-[a-z]*c[a-z]*", tokens[index - 1], re.I)
                             and any(is_interpreter(item) for item in tokens[:index - 1]))
            env_split = key == "--split-string" or (index and tokens[index - 1] in ("-S", "--split-string")
                                                    and "env" in map(command_name, tokens[:index - 1]))
            if shell_command or env_split:
                try:
                    self.record(split(value), depth + 1)
                except ValueError:
                    self.issue("A nested shell command could not be tokenised.")
                continue
            # Expand only static current-user home spellings. No shell is run.
            if value.startswith(("~/", "$HOME/", "${HOME}/")):
                value = str(Path.home()) + value[value.index("/"):]
            direct = local_path(value)
            windows = PureWindowsPath(value) if value[:2].casefold() == "z:" else None
            if direct is None and key not in OVERRIDES and windows and windows.root and ".." not in windows.parts[1:]:
                host = Path("/", *windows.parts[1:])  # Proton usually maps Z: to the host root.
                self.references.append((host, "argument", "Wine Z: path may reference this host storage"))
                continue
            if key in OVERRIDES:
                if direct is None:
                    self.issue(f"{key} does not name a static absolute path.")
                else:
                    if key in self.overrides and self.overrides[key] != real(direct):
                        self.issue(f"Conflicting {key} assignments.")
                    self.overrides[key] = real(direct)
                    self.references.append((direct, "custom_prefix", f"{key} names this prefix"))
            elif direct is not None:
                self.references.append((direct, "argument", "Absolute launch argument references this storage"))
            elif value.startswith(("./", "../")) and self.working:
                self.references.append((self.working / value, "argument", "Relative launch argument refers to this storage"))
            elif Path(value).suffix.casefold() in ROM_SUFFIXES | {".exe", ".sh", ".py", ".appimage"} and self.working:
                relative = local_path(value, self.working)
                if relative is not None:
                    self.references.append((relative, "argument", "Launch argument under StartDir refers to this storage"))


    def unwrap(self, tokens):
        tokens = list(tokens)
        while tokens:
            name = command_name(tokens[0])
            if ASSIGN.fullmatch(tokens[0]) or name in WRAPPERS:
                tokens.pop(0)
            else:
                return tokens
            if name == "gamescope":
                if "--" not in tokens:
                    self.issue("Gamescope has no explicit wrapped command separator.")
                    return []
                tokens = tokens[tokens.index("--") + 1:]
            elif name == "env":
                while tokens and (tokens[0] in ("-u", "--unset", "-C", "--chdir", "-i", "--ignore-environment")
                                  or tokens[0].startswith(("--unset=", "--chdir="))):
                    option = tokens.pop(0)
                    if option in ("-i", "--ignore-environment") or option.startswith("--unset="):
                        continue
                    option, equals, value = option.partition("=")
                    if not equals:
                        if not tokens:
                            self.issue("Environment wrapper option has no value.")
                            return []
                        value = tokens.pop(0)
                    if option in ("-C", "--chdir"):
                        self.working = local_path(value, self.working)
                        if self.working is None:
                            self.issue("Environment wrapper working directory cannot be resolved.")
            elif name == "mangohud" and tokens[:1] == ["--dlsym"]:
                tokens.pop(0)
            if tokens[:1] == ["--"]:
                tokens.pop(0)
            elif tokens and tokens[0].startswith("-"):
                self.issue("Unrecognised wrapper options obscure the wrapped executable.")
                return []
        return tokens


def is_interpreter(token):
    command = token.removeprefix("--command=")
    return bool(INTERPRETER.fullmatch(command_name(command)))


def inspect_launch(shortcut):
    launch = Launch()
    fields = ((shortcut.exe, executable_tokens, "Exe"), (shortcut.options, split, "LaunchOptions"))
    # Hints are used only when a literal pathname could not be resolved; a
    # dynamic root with a stated AppID must protect matching managed storage.
    for value, _, _ in fields:
        if DYNAMIC.search(value) or value.lstrip().startswith("~"):
            launch.hints.update((match[1].casefold(), int(match[2])) for match in ID_HINT.finditer(value))
    work = shortcut.startdir
    if work.startswith('"'):
        try:
            values = split(work)
            work = values[0] if len(values) == 1 else ""
        except ValueError:
            work = ""
    launch.working = local_path(work)
    if shortcut.startdir and launch.working is None:
        launch.issue("StartDir does not name a static absolute path.")
        launch.hints.update((match[1].casefold(), int(match[2])) for match in ID_HINT.finditer(shortcut.startdir))

    parsed = []
    for value, parser, field_name in fields:
        try:
            parsed.append(parser(value))
        except (ValueError, OSError):
            launch.issue(f"{field_name} could not be tokenised.")
            launch.hints.update((match[1].casefold(), int(match[2])) for match in ID_HINT.finditer(value))
            parsed.append([])
    exe, options = parsed
    if "%command%" in options:
        wrapped = [*options[:options.index("%command%")], *exe, *options[options.index("%command%")+1:]]
    else:
        wrapped = [*exe, *options]

    original_working = launch.working
    command = launch.unwrap(wrapped)
    if original_working is not None and original_working != launch.working:
        launch.references.append((original_working, "working_directory", "Shortcut StartDir references storage"))
    # Record original option paths as well, including arguments before a wrapper separator.
    launch.record(wrapped)
    if not command:
        launch.issue("The shortcut has no determinable executable.")
        return launch

    raw, *arguments = command
    name = command_name(raw)
    flatpak_args = iter(arguments)
    action = next((token for token in flatpak_args if token not in {"--user", "--system"}
                   and not token.startswith("--installation=")), "")
    known_flatpak = name == "flatpak" and action == "run"
    app = next((token for token in flatpak_args if FLATPAK_ID.fullmatch(token)), "") if known_flatpak else ""
    if not app and FLATPAK_ID.fullmatch(raw) and Path(raw).suffix.casefold() not in (".exe", ".py", ".sh"):
        app = raw
    launch.flatpak = bool(app)
    launch.exe = local_path(raw, launch.working)
    if known_flatpak and raw == "flatpak":
        launch.exe = Path("/usr/bin/flatpak")
    helper_names = [command_name(path.name) for path, _, _ in launch.references
                    if path.suffix.casefold() in (".sh", ".py", ".appimage")]
    names = " ".join((name, app, *helper_names))
    # Dolphin's file-manager ID is distinct from the emulator.
    emulator = (app.casefold() != "org.kde.dolphin"
                and ((name != "dolphin" and bool(EMULATOR.search(names)))
                     or "dolphin emulator" in shortcut.title.casefold()
                     or name == "dolphin" and any(item.casefold().endswith((".iso", ".rvz", ".gcm"))
                                                  for item in arguments)))
    launcher = bool(LAUNCHER.search(names) or LAUNCHER.search(shortcut.title))
    launch.recognised = "emulator" if emulator else "launcher" if launcher else ""
    if is_interpreter(name) or name == "flatpak" and (not app or any(
            argument.startswith("--command=") and is_interpreter(argument) for argument in arguments)) or (
            launch.exe and launch.exe.suffix.casefold() in (".sh", ".py", ".desktop")):
        launch.kind = "opaque"
        launch.issue("Script, interpreter or unsupported launcher can reference additional storage at run time.")
    elif launch.recognised:
        launch.kind = launch.recognised
    elif app:
        launch.kind = "flatpak"
    elif launch.exe and launch.exe.suffix.casefold() == ".appimage":
        launch.kind = "appimage"
    elif launch.exe and launch.exe.suffix.casefold() == ".exe":
        launch.kind = "windows"
    elif launch.exe and launch.exe.suffix.casefold() not in (".bat", ".cmd", ".ps1"):
        launch.kind = "native"
    else:
        launch.issue("The executable is relative or has an unsupported launch format.")
    if launch.kind in {"flatpak", "launcher", "emulator"} and app and raw == app:
        launch.exe = None
    return launch


def reference_paths(path):
    return {Path(os.path.abspath(path)), real(path)}
