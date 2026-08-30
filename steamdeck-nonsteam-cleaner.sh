#!/bin/bash

##############################################################################################################################################################
# NAME: Steamdeck NonSteam Cleaner
# AUTOR: Script for SteamDeck / SteamOS
# LICENSE: GNU General Public License v3.0
# ABOUT: Scans ALL Steam libraries for game remnants and orphaned data left behind by
#        uninstalled games. Identifies orphaned compatdata (Proton prefixes), shadercache,
#        common/ game directories, workshop content, partial downloads, corrupt chunks,
#        and rebuildable Steam/Mesa caches — plus separately identifies non-Steam games
#        and launcher shortcuts that are still active (via config.vdf CompatToolMapping),
#        so their Proton prefixes are never mistaken for orphans.
#        Resolves game names via local ACF files, shortcuts.vdf (binary), pfx directory
#        inspection, and the Steam Store API.
#        Report-only by default — nothing is ever deleted unless you explicitly pass
#        --delete-safe, or trigger it from the GUI ("Delete Selected") or the terminal
#        navigator ('d <num>'). Deletions go to the desktop Trash when possible.
# REQUIREMENTS: python3 (for shortcuts.vdf parsing), curl (optional, for API lookups)
# EXITS:
#   0: Completed successfully.
#   1: User pressed Exit.
#   88: Steam directory not found.
#   127: zenity not found (only if zenity strictly required).
##############################################################################################################################################################


#########################################
##      GLOBAL VARIABLES
#########################################

VERSION="1.1.1"
APP_NAME="Steamdeck NonSteam Cleaner"

# Main Steam path (symlink to ~/.local/share/Steam in the main app, vroup them ny m)
STEAM_PATH="$HOME/.steam/steam"

# Unique temp dir per run (cleaned on exit)
TMPDIR_SGF="/tmp/steamdeckNonSteamCleaner_$$"
NAMEMAP="$TMPDIR_SGF/namemap.tsv"           # AppID<TAB>Name pairs
SHORTCUTS_META="$TMPDIR_SGF/shortcuts_meta.tsv"  # AppID<TAB>Name<TAB>Exe<TAB>StartDir
PYHELPER="$TMPDIR_SGF/parse_shortcuts.py"   # Python binary VDF parser
APPINFOPY="$TMPDIR_SGF/parse_appinfo.py"    # Python appcache/appinfo.vdf parser
APPINFO_TSV="$TMPDIR_SGF/appinfo_names.tsv" # AppID<TAB>Name from appinfo.vdf
HTMLGEN="$TMPDIR_SGF/gen_html.py"           # Python HTML analysis generator
GTKLISTPY="$TMPDIR_SGF/grouped_list.py"     # Python/GTK3 grouped interactive list
GTK_ROWS_TSV="$TMPDIR_SGF/gtk_rows.tsv"     # Rows fed to the GTK list each redraw
GTK_ACTION_OUT="$TMPDIR_SGF/gtk_action.txt" # Action + selected paths read back from it
RESULTS_TSV="$TMPDIR_SGF/results.tsv"       # Scan results for HTML generator
REPORT_TMP="$TMPDIR_SGF/report.txt"         # Plain-text report buffer

# AppID -> display name, built once by fBuildNameMap and consulted for O(1) lookups
# in fGetGameName instead of re-grepping the namemap file for every remnant found.
declare -A NAME_MAP_ARR

# AppIDs (real Steam games AND non-Steam shortcuts alike) that currently have a
# Proton/compat tool assigned in config.vdf's CompatToolMapping — see
# fBuildCompatToolMapping. This is the authoritative signal for "Steam still knows
# about this AppID and it has an active compatdata mapping", used to tell an
# actively-used non-Steam game's Proton prefix apart from a truly orphaned one.
declare -A COMPAT_TOOL_APPIDS

# Persistent API name cache
# Directory name predates the rename to "Steamdeck NonSteam Cleaner" and is left
# alone on purpose: it holds AppID->name lookups that are still valid, and moving
# it would discard the whole cache and force every name to be re-fetched.
CACHE_DIR="$HOME/.cache/steamghostsfinder"

# Report saved next to the script itself
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPORT_DIR="$SCRIPT_DIR/reports"

# Create reports directory if it doesn't exist
mkdir -p "$REPORT_DIR"

# Cleanup old reports - keep only last 10 reports
function fCleanupOldReports() {
    # Ensure directory exists first
    mkdir -p "$REPORT_DIR"
    
    local -a report_files
    while IFS= read -r; do
        [ -n "$REPLY" ] && report_files+=("$REPLY")
    done < <(ls -t "$REPORT_DIR"/nonsteam_cleaner_*.txt "$REPORT_DIR"/steam_ghosts_*.txt 2>/dev/null)
    
    # Debug output
    [ -n "$DEBUG" ] && echo "[log] Found ${#report_files[@]} report files, keeping last 10"
    
    # Keep only the 10 most recent reports
    local count=0
    for file in "${report_files[@]}"; do
        ((count++))
        if [ "$count" -gt 10 ]; then
            [ -n "$DEBUG" ] && echo "[log] Removing old report: $file"
            rm -f "$file" 2>/dev/null
            # Also remove corresponding HTML report
            local html_file="${file%.txt}_analysis.html"
            rm -f "$html_file" 2>/dev/null
            rm -f "${file%.txt}.html" 2>/dev/null
        fi
    done
}


REPORT_DATE=$(date +%Y%m%d_%H%M%S)
REPORT_FILE="$REPORT_DIR/nonsteam_cleaner_${REPORT_DATE}.txt"

# Result parallel arrays (one entry per remnant found)
declare -a RES_LIBRARY RES_TYPE RES_APPID RES_NAME RES_SIZE RES_PATH RES_BYTES
# 1 once an entry has actually been deleted this run (skipped in later listings/HTML)
declare -a RES_REMOVED

# Counters
TOTAL_REMNANTS=0
TOTAL_BYTES=0       # cumulative du(1) KB blocks
FREED_BYTES=0       # cumulative KB actually deleted this run

# HTML report tracking (for button functionality)
HTML_REPORT_FILE=""
HTML_REPORT_DATE=""

# Runtime flags
FLAG_NO_API=0
FLAG_OFFLINE=0
FLAG_DEEP_SCAN=1
SCAN_MAX_DEPTH=6
SAFETY_FILTER="all"
FLAG_TERMINAL_NAV=0
FLAG_DELETE_SAFE=0
FLAG_ASSUME_YES=0
PYTHON_AVAILABLE=0
ZENITY_AVAILABLE=0
BROWSER_AVAILABLE=0
BROWSER_PATH=""
DEFAULT_BROWSER="firefox"

# Active library paths array (populated by fFindLibraries)
declare -a LIBRARIES
declare -a SCAN_ROOTS

# Shortcut metadata cache (built from shortcuts.vdf)
declare -a SHORTCUT_NAMES SHORTCUT_EXES SHORTCUT_STARTDIRS

# Path de-duplication across all scan phases
declare -A SEEN_PATHS

# Standard Windows/Proton dirs to ignore inside pfx when guessing game names
PFX_STDIRS_RE="^(Common Files|Internet Explorer|Windows Media Player|Windows NT|Steam|Uninstall Information|MSBuild|Reference Assemblies|dotnet|Microsoft|Windows|WindowsApps|Xbox Game Bar)$"

# Case-insensitive companions used by fInspectPrefix to tell "this prefix contains a
# real game" apart from "this is a stock Proton prefix". Every fresh prefix ships the
# same Wine/Windows skeleton, so anything NOT matching these is content a game put there.
PFX_STD_PROGDIRS_RE='^(common files|internet explorer|windows media player|windows nt|uninstall information|msbuild|reference assemblies|windows kits|windows photo viewer|windowspowershell|microsoft.*|dotnet|windows defender|application verifier|steam|steamworks shared)$'
PFX_STD_DRIVEC_RE='^(windows|users|programdata|program files|program files \(x86\)|openxr|vrclient|proton|users\.bak)$'
# Shell/user folders Wine creates in every prefix — present even when nothing is installed
PFX_USER_BOILER_RE='^(microsoft.*|wine.*|mozilla|packages|temp|tmp|local|locallow|roaming|programs|microsoft games|windows|internetexplorer|comms|connecteddevicesplatform|history|inetcookies|inetcache|downloads|music|pictures|videos|templates|favorites|links|searches|contacts|my music|my pictures|my videos|desktop|start menu|recent|sendto|nethood|printhood|cookies|appdata|application data|local settings|saved games|my games|crashrpt|cef|easyanticheat|d3dscache|gstreamer-1\.0|nvidia corporation|amd|intel|vulkan|directx|steam|gse saves|goldberg steamemu saves|cpy_saves|codex|empress|rune|smartsteamemu|steam_settings|onlinefix|3dmgame|ali213|valve|steamemu|creamapi|greenluma|savegames|saved|saves|save|profile|profiles|my games)$'

# Infrastructure dirs in common/ that are NOT game remnants
INFRA_DIRS_RE="^(Steam Controller Configs|Steamworks Shared|Steam\.dll|SteamLinuxRuntime.*|Proton .*|Proton - .*)$"

# Known third-party launcher AppIDs (these contain games installed via the launcher, not the launcher itself)
# These are NOT orphans even if the launcher AppID is not in the installed list
declare -A THIRD_PARTY_LAUNCHERS=(
    ["4206469918"]="Ubisoft Connect"
    ["359871853"]="Epic Games Store"
    ["1054830"]="GOG Galaxy"
    ["24900"]="Origin (EA)"
    ["1128920"]="EA App"
    ["1113280"]="Battle.net"
    ["2317050"]="Heroic Games Launcher"
    ["33559020"]="Lutris"
    ["1866730"]="Bottles"
    ["2766570"]="GameHub"
    ["1820280"]="PlayOnLinux"
    ["2726690"]="MiniGalaxy"
    ["1985480"]="Legendary"
    ["37630"]="Ubisoft Game Launcher"
    ["1007"]="Uplay"
    ["1086940"]="EA Desktop"
    ["1407150"]="EA Play"
)

# Third-party launcher subdirectory patterns - where games are installed inside the prefix
LAUNCHER_INSTALL_PATTERNS=(
    "Ubisoft Game Launcher:/drive_c/Program Files (x86)/Ubisoft"
    "Ubisoft Game Launcher:/drive_c/Program Files/Ubisoft"
    "Epic Games Store:/drive_c/Program Files/Epic Games"
    "Epic Games Store:/drive_c/Program Files (x86)/Epic Games"
    "GOG Galaxy:/drive_c/GOG Games"
    "GOG Galaxy:/drive_c/Program Files (x86)/GOG Galaxy"
    "Origin (EA):/drive_c/Program Files/Origin"
    "EA App:/drive_c/Program Files/EA Desktop"
    "Battle.net:/drive_c/Program Files (x86)/Battle.net"
    "Battle.net:/drive_c/Program Files/Battle.net"
)

# ANSI colours (used for terminal output only; report file gets plain text)
C_RED='\033[0;31m'
C_YELLOW='\033[1;33m'
C_GREEN='\033[0;32m'
C_CYAN='\033[0;36m'
C_BLUE='\033[0;34m'
C_BOLD='\033[1m'
C_DIM='\033[2m'
C_RESET='\033[0m'

# Per-type colours for terminal
declare -A TYPE_CLR=(
    ["compat_orphan"]="$C_YELLOW"
    ["empty_prefix"]="$C_GREEN"
    ["shader_orphan"]="$C_CYAN"
    ["common_orphan"]="$C_RED"
    ["workshop_orphan"]="$C_GREEN"
    ["partial_dl"]="$C_YELLOW"
    ["corrupt_chunk"]="$C_RED"
    ["nonsteam_game"]="$C_GREEN"
    ["nonsteam_active"]="$C_BLUE"
    ["mesa_cache"]="$C_CYAN"
    ["steam_htmlcache"]="$C_YELLOW"
    ["steam_appcache"]="$C_YELLOW"
    ["steam_logs"]="$C_BLUE"
    ["proton_dist_tar"]="$C_GREEN"
)

# Human-friendly label + icon per remnant type, used for the GUI list so rows read
# as plain language ("Proton prefix") instead of internal keys ("compat_orphan").
declare -A TYPE_LABEL=(
    ["compat_orphan"]="🪟 Proton prefix"
    ["empty_prefix"]="🫙 Empty prefix"
    ["shader_orphan"]="⚡ Shader cache"
    ["common_orphan"]="🎮 Game files"
    ["workshop_orphan"]="🔧 Workshop"
    ["partial_dl"]="⬇️ Partial download"
    ["corrupt_chunk"]="⚠️ Corrupt chunks"
    ["nonsteam_game"]="🗂️ Non-Steam residue"
    ["nonsteam_active"]="🕹️ Non-Steam game"
    ["mesa_cache"]="🎨 Mesa cache"
    ["steam_htmlcache"]="🌐 Steam browser cache"
    ["steam_appcache"]="🖼️ Steam app cache"
    ["steam_logs"]="📄 Steam logs"
    ["proton_dist_tar"]="📦 Proton archive"
)

# Badge shown in the SAFETY column of the GUI list
declare -A SAFETY_BADGE=(
    ["safe"]="✅ Safe"
    ["caution"]="⚠️ Caution"
    ["verify"]="🔍 Verify"
    ["info"]="ℹ️ In use"
)

# Safety levels for each remnant type
declare -A TYPE_SAFETY=(
    ["compat_orphan"]="caution"
    ["empty_prefix"]="safe"
    ["shader_orphan"]="safe"
    ["common_orphan"]="verify"
    ["workshop_orphan"]="safe"
    ["partial_dl"]="caution"
    ["corrupt_chunk"]="safe"
    ["nonsteam_game"]="caution"
    ["nonsteam_active"]="info"
    ["mesa_cache"]="safe"
    ["steam_htmlcache"]="safe"
    ["steam_appcache"]="safe"
    ["steam_logs"]="safe"
    ["proton_dist_tar"]="safe"
)

# Known game registry patterns - check for these in proton prefixes for better identification
declare -A KNOWN_GAME_PATTERNS=(
    ["ACValhalla"]="Assassin's Creed Valhalla"
    ["ACOrigins"]="Assassin's Creed Origins"
    ["ACOdyssey"]="Assassin's Creed Odyssey"
    ["FarCry6"]="Far Cry 6"
    ["FarCry5"]="Far Cry 5"
    ["RDR2"]="Red Dead Redemption 2"
    ["GTAV"]="Grand Theft Auto V"
    ["Cyberpunk"]="Cyberpunk 2077"
    ["Witcher3"]="The Witcher 3"
    ["EldenRing"]="Elden Ring"
    ["DarkSouls3"]="Dark Souls III"
    ["DarkSouls"]="Dark Souls"
    ["Sekiro"]="Sekiro"
    ["Bloodborne"]="Bloodborne"
    ["horizon"]="Horizon Zero Dawn"
    ["GodOfWar"]="God of War"
    ["spiderman"]="Marvel's Spider-Man"
    ["GhostRecon"]="Ghost Recon"
    ["RainbowSix"]="Rainbow Six Siege"
    ["Rainbow Six Siege"]="Rainbow Six Siege"
    ["Fortnite"]="Fortnite"
    ["LeagueOfLegends"]="League of Legends"
    ["VALORANT"]="VALORANT"
    [" Genshin Impact"]="Genshin Impact"
    ["BaldursGate3"]="Baldur's Gate 3"
    ["hogwarts"]="Hogwarts Legacy"
    ["Starfield"]="Starfield"
    ["Diablo IV"]="Diablo IV"
    ["diablo4"]="Diablo IV"
)

# Common non-game directories to exclude from detection
NON_GAME_DIRS="^(Common Files|Windows|Microsoft|Program Files|Program Files \(x86\)|Microsoft Visual Studio|Adobe|Autodesk|EA Games|Origin Games|Ubisoft Game Launcher|Steam|Epic Games|GOG Galaxy|My Games|Documents and Settings|ProgramData)$"

# Save data directories that indicate save game data (should be CAUTION when deleting)
SAVE_DATA_PATTERNS=(
    "savedgames"
    "savegames"
    "save"
    "saves"
    "profiles"
    "profile"
    "savedata"
    "my games"
    "roaming"
)

# Known games with cloud save support - these are safer to delete but check first
CLOUD_SAVE_GAMES=(
    "steamcloud"
    "cloud"
)

# Additional scan locations for more comprehensive detection
ADDITIONAL_SCAN_DIRS=(
    "downloads"
    "temp"
    "windows"
)



#########################################
##      FUNCTIONS
#########################################

# All language-dependent strings
function fLanguage() {
    lTITLE="$APP_NAME v$VERSION"
    lWELCOME="Welcome to $APP_NAME.\nVersion: $VERSION.\n\nScans all Steam libraries for orphaned data\nand game remnants.\n\nLicense: GNU General Public License v3.0"
    lEXIT="Exit"
    lSCANNING="Scanning Steam libraries..."
    lBUILDING_MAP="Building installed games map..."
    lNO_STEAM="The Steam directory was not found.\n\n$APP_NAME needs this path to continue.\n\nA wizard will launch to select it manually."
    lSELECT_STEAM="Select the directory where Steam is installed:"
    lSTEAM_FOUND="A steamapps directory was found in the selected path."
    lSTEAM_NOT_FOUND="The selected directory does not contain a valid Steam installation.\nRestart the program and select a correct path."
    lDONE="Scan complete."
    lREPORT_SAVED="Report saved to:"
    lNO_REMNANTS="No remnants or orphaned files found."
    lUNKNOWN="Unknown"
    lTYPE="TYPE"
    lAPPID="APPID"
    lNAME="GAME NAME"
    lSIZE="SIZE"
    lPATH="PATH"
    lTITLE_REPORT="STEAMDECK NONSTEAM CLEANER v$VERSION - REMNANT REPORT"
    lTOTAL_FOUND="Total remnants found:"
    lTOTAL_SPACE="Total space recoverable:"
    lSCANNED="Scan date:"
    lLIBRARIES_LABEL="Active libraries:"
    lLIB_HEADER="LIBRARY"
    lSUMMARY_HINT="(from prefix)"
    lOPEN_DIR="Open Directory"
    lGUI_HINT="Tick the checkbox on any row (tap it directly), then press <b>Continue</b> to open or delete it.\nRows are grouped per game under a ▶ header, biggest game first — tick every row in a group to clear that game's entire footprint."
    lOPEN_HTML="Open HTML Report"
    lHTML_REPORT="HTML Analysis Report"
    lBROWSER_SELECT="Select Browser"
    lBROWSER_PROMPT="No browser detected. Please select a browser to open the HTML report:"
    lBROWSER_CUSTOM="Enter the command to open the browser:"
    lLAUNCHER_PREFIX="Launcher Prefix (contains games)"
    lGAMES_IN_PREFIX="games in"
    lCONTINUE="Continue with checked ▸"
    lOPEN_FOLDERS="📂 Open folder(s)"
    lBACK="◂ Back"
    lACTION_PROMPT="What do you want to do with them?"
    lOPEN_FAILED="Could not open the file manager for:"
    lDELETE_SELECTED="Delete Selected"
    lDELETE_CONFIRM_TITLE="Confirm Deletion"
    lDELETE_DONE_TITLE="Deletion Complete"
    lNONSTEAM_FOUND="Identified non-Steam games:"
    lANALYSIS="📊 Analysis"
    lANALYSIS_TITLE="Space analysis"
    lANALYSIS_HEADER="Where the wasted space is"
    lANALYSIS_CAT="Category"
    lFILTER_ACTIVE="Filter:"
    lFILTER_NONE_MATCH="No rows match the current filter."
    lEMPTY_PREFIX="Empty Proton prefix — no game, no saves"
    lHAS_SAVES="[contains save data]"
    lFREED_LABEL="Freed this session:"
}

# Lightweight progress output for long operations. Also feeds a live zenity
# progress dialog (see fStartProgressDialog) when one is open — this is the ONLY
# feedback a user gets when the script is launched by double-clicking it in a file
# manager: Dolphin's "execute" behavior runs it with no terminal window attached, so
# without this dialog every fStatus line before is silently invisible for however
# long the scan takes (potentially minutes with Steam API lookups), making it look
# like nothing happened at all.
function fStatus() {
    local msg="$1"
    echo -e "${C_DIM}[progress] ${msg}${C_RESET}"
    if [ -n "$PROGRESS_FD_OPEN" ]; then
        printf '#%s\n' "$msg" >&9 2>/dev/null
    fi
}

# Open a pulsating zenity progress dialog fed through a FIFO, so callers can just
# keep calling fStatus() as normal and have it show up live on screen. No-op when
# zenity isn't available (terminal output alone remains the feedback there).
# --- Keep dialogs in front -------------------------------------------------------
# Every dialog is created with --modal, which is the only dependency-free lever we
# have and is enough for most window managers. It is NOT a guarantee of always-on-top
# though, so when a window tool is present we additionally pin each zenity window
# with the _NET_WM_STATE_ABOVE hint. A tiny background watcher does this because the
# zenity calls themselves block while waiting for the user, leaving no moment to
# touch the window from the main flow.
KEEPTOP_PID=""

function fStartKeepOnTop() {
    [ "$ZENITY_AVAILABLE" -eq 1 ] || return
    [ -n "$DISPLAY$WAYLAND_DISPLAY" ] || return

    local tool=""
    if command -v xdotool >/dev/null 2>&1;   then tool="xdotool"
    elif command -v wmctrl >/dev/null 2>&1;  then tool="wmctrl"
    elif command -v xprop  >/dev/null 2>&1;  then tool="xprop"
    else
        [ -n "$DEBUG" ] && echo "[log] no xdotool/wmctrl/xprop — relying on --modal only"
        return
    fi
    [ -n "$DEBUG" ] && echo "[log] keep-on-top using: $tool"

    (
        # Exits on its own if the main script dies, so no watcher is ever orphaned.
        local parent=$$
        while kill -0 "$parent" 2>/dev/null; do
            case "$tool" in
                xdotool)
                    for _w in $(xdotool search --onlyvisible --class zenity 2>/dev/null); do
                        xdotool windowraise "$_w" 2>/dev/null
                    done
                    ;;
                wmctrl)
                    while read -r _id _rest; do
                        [ -n "$_id" ] && wmctrl -i -r "$_id" -b add,above 2>/dev/null
                    done < <(wmctrl -l -x 2>/dev/null | grep -i 'zenity' | awk '{print $1}')
                    ;;
                xprop)
                    xprop -name "$lTITLE" -f _NET_WM_STATE 32a \
                        -set _NET_WM_STATE _NET_WM_STATE_ABOVE 2>/dev/null
                    ;;
            esac
            sleep 1
        done
    ) &
    KEEPTOP_PID=$!
    disown "$KEEPTOP_PID" 2>/dev/null
}

function fStopKeepOnTop() {
    [ -n "$KEEPTOP_PID" ] || return
    kill "$KEEPTOP_PID" 2>/dev/null
    KEEPTOP_PID=""
}

PROGRESS_FD_OPEN=""
PROGRESS_ZENITY_PID=""
function fStartProgressDialog() {
    [ "$ZENITY_AVAILABLE" -eq 1 ] || return
    local fifo="$TMPDIR_SGF/progress.fifo"
    mkfifo "$fifo" 2>/dev/null || return
    ( zenity --modal --progress --pulsate --no-cancel --title="$lTITLE" \
        --text="$lSCANNING" --width=420 < "$fifo" 2>/dev/null ) &
    PROGRESS_ZENITY_PID=$!
    # Ignore SIGPIPE: if the user closes the dialog window, writes below would
    # otherwise kill this whole script the next time fStatus tries to write to it.
    trap '' PIPE
    exec 9> "$fifo"
    PROGRESS_FD_OPEN=1
}

function fStopProgressDialog() {
    [ -n "$PROGRESS_FD_OPEN" ] || return
    exec 9>&-   # closing the FIFO's write end sends zenity EOF, which normally closes it
    PROGRESS_FD_OPEN=""
    # Fallback: don't trust EOF-on-stdin alone. If zenity is slow to notice, or the
    # window survives some other way, explicitly kill it after a short grace period
    # so a scan can never leave an orphaned progress dialog on screen.
    if [ -n "$PROGRESS_ZENITY_PID" ]; then
        local _n=0
        while [ "$_n" -lt 10 ] && kill -0 "$PROGRESS_ZENITY_PID" 2>/dev/null; do
            sleep 0.2
            _n=$((_n + 1))
        done
        kill "$PROGRESS_ZENITY_PID" 2>/dev/null
        PROGRESS_ZENITY_PID=""
    fi
}


# Browser detection function
function fDetectBrowser() {
    # Check for Firefox first (SteamOS native)
    if command -v firefox >/dev/null 2>&1; then
        BROWSER_PATH="firefox"
        BROWSER_AVAILABLE=1
        return 0
    fi
    
    # Check for other common browsers
    if command -v google-chrome >/dev/null 2>&1; then
        BROWSER_PATH="google-chrome"
        BROWSER_AVAILABLE=1
        return 0
    fi
    
    if command -v chromium >/dev/null 2>&1; then
        BROWSER_PATH="chromium"
        BROWSER_AVAILABLE=1
        return 0
    fi
    
    if command -v firefox >/dev/null 2>&1; then
        BROWSER_PATH="firefox"
        BROWSER_AVAILABLE=1
        return 0
    fi
    
    # Fallback: try xdg-open
    if command -v xdg-open >/dev/null 2>&1; then
        BROWSER_PATH="xdg-open"
        BROWSER_AVAILABLE=1
        return 0
    fi
    
    # No browser found
    BROWSER_AVAILABLE=0
    return 1
}

# Dependency check; validate/select Steam path
function fCheckDependencies() {

    rm -rf "$TMPDIR_SGF" 2>/dev/null
    mkdir -p "$TMPDIR_SGF"

    # zenity — optional; degrades to terminal-only
    if zenity --help >/dev/null 2>&1; then
        ZENITY_AVAILABLE=1
    else
        [ -n "$DEBUG" ] && echo "[log] zenity not found — running in terminal-only mode"
        ZENITY_AVAILABLE=0
    fi

    # python3 — needed for shortcuts.vdf binary parsing
    if command -v python3 >/dev/null 2>&1; then
        PYTHON_AVAILABLE=1
    else
        echo "[WARN] python3 not found — shortcuts.vdf (non-Steam games) will not be parsed"
        PYTHON_AVAILABLE=0
    fi

    # curl — optional; absence implies --no-api
    if ! command -v curl >/dev/null 2>&1; then
        [ -n "$DEBUG" ] && echo "[log] curl not found — API lookups disabled"
        FLAG_NO_API=1
    fi

    # Browser detection
    fDetectBrowser
    if [ "$BROWSER_AVAILABLE" -eq 0 ]; then
        [ -n "$DEBUG" ] && echo "[WARN] No browser detected — HTML report will not open automatically"
    fi

    # Steam path validation
    if [ ! -d "$STEAM_PATH" ]; then
        if [ "$ZENITY_AVAILABLE" -eq 1 ]; then
            zenity --modal --error --no-markup --text "$lNO_STEAM" --width=350 --height=80
            local DIRECT
            DIRECT=$(zenity --modal --file-selection \
                --title="$lTITLE" \
                --width=1000 --height=300 \
                --text="$lSELECT_STEAM" \
                --directory)
            if [ -d "$DIRECT/steamapps" ]; then
                zenity --modal --timeout 5 --info --no-markup --text "$lSTEAM_FOUND" --width=300 --height=50
                STEAM_PATH="$DIRECT"
            else
                zenity --modal --timeout 10 --error --no-markup --text "$lSTEAM_NOT_FOUND" --width=350 --height=80
                exit 88
            fi
        else
            echo "[ERROR] Steam directory not found at: $STEAM_PATH"
            echo "[ERROR] Re-run with a valid Steam path or set \$HOME correctly."
            exit 88
        fi
    fi
}

# Write Python binary VDF parser to $PYHELPER
function fSetupPythonHelper() {
    cat > "$PYHELPER" << 'PYEOF'
#!/usr/bin/env python3
"""
Parse Valve's binary shortcuts.vdf format and append AppID<TAB>Name pairs
to namemap.tsv and richer metadata rows to shortcuts_meta.tsv.

Binary VDF key types (first byte of each field):
  0x00 = nested object
  0x01 = string value (null-terminated)
  0x02 = uint32 little-endian value
  0x08 = end of object / end of file marker

The shortcuts list contains entries with at minimum:
  \x02 appid \x00  [4-byte LE uint32]
  \x01 AppName \x00  [null-terminated UTF-8 string]
"""
import sys
import struct
from typing import Dict, List, Optional


def _clean_text(value: Optional[str]) -> str:
    if not value:
        return ""
    return value.replace("\t", " ").replace("\n", " ").replace("\r", " ").strip()


def parse_shortcuts(vdf_path: str, namemap_path: str, meta_path: Optional[str] = None) -> None:
    try:
        with open(vdf_path, "rb") as fh:
            data = fh.read()
    except (IOError, OSError) as exc:
        print(f"[shortcuts] Cannot open {vdf_path}: {exc}", file=sys.stderr)
        return

    results: List[Dict[str, Optional[str]]] = []
    i = 0
    n = len(data)

    current: Dict[str, Optional[str]] = {"appid": None, "name": None, "exe": None, "startdir": None}

    def push_current() -> None:
        nonlocal current
        if any(current.values()):
            results.append(current.copy())
        current = {"appid": None, "name": None, "exe": None, "startdir": None}

    while i < n:
        # uint32 field: \x02 + key name + \x00 + 4 bytes LE
        if data[i] == 0x02:
            key_end = data.find(b"\x00", i + 1)
            if key_end == -1:
                i += 1
                continue
            key = data[i + 1 : key_end].lower()
            val_start = key_end + 1
            if key == b"appid" and val_start + 4 <= n:
                appid = struct.unpack_from("<I", data, val_start)[0]
                # New shortcut object starts with an appid field
                if current.get("appid") is not None or current.get("name") is not None:
                    push_current()
                current["appid"] = str(appid)
                i = val_start + 4
                continue
            i = val_start + 4 if val_start + 4 <= n else n
            continue

        # string field: \x01 + key name + \x00 + value + \x00
        if data[i] == 0x01:
            key_end = data.find(b"\x00", i + 1)
            if key_end == -1:
                i += 1
                continue
            key = data[i + 1 : key_end].lower()
            val_start = key_end + 1
            val_end = data.find(b"\x00", val_start)
            if val_end == -1:
                i += 1
                continue
            if key == b"appname":
                current["name"] = data[val_start:val_end].decode("utf-8", errors="replace")
            elif key == b"exe":
                current["exe"] = data[val_start:val_end].decode("utf-8", errors="replace")
            elif key in (b"startdir", b"start_dir"):
                current["startdir"] = data[val_start:val_end].decode("utf-8", errors="replace")
            i = val_end + 1
            continue

        i += 1

    push_current()

    # Write completed entries
    try:
        with open(namemap_path, "a") as out:
            for entry in results:
                if entry["appid"] and entry["name"]:
                    out.write(f"{_clean_text(entry['appid'])}\t{_clean_text(entry['name'])}\n")
    except (IOError, OSError) as exc:
        print(f"[shortcuts] Cannot write namemap: {exc}", file=sys.stderr)

    if not meta_path:
        return

    try:
        with open(meta_path, "a") as meta:
            for entry in results:
                appid = _clean_text(entry.get("appid"))
                name = _clean_text(entry.get("name"))
                exe = _clean_text(entry.get("exe"))
                startdir = _clean_text(entry.get("startdir"))
                if appid or name or exe or startdir:
                    meta.write(f"{appid}\t{name}\t{exe}\t{startdir}\n")
    except (IOError, OSError) as exc:
        print(f"[shortcuts] Cannot write shortcuts meta: {exc}", file=sys.stderr)


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        print(f"Usage: {sys.argv[0]} <shortcuts.vdf> <namemap.tsv> [shortcuts_meta.tsv]", file=sys.stderr)
        sys.exit(1)
    parse_shortcuts(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else None)
PYEOF
    chmod +x "$PYHELPER"
}

# Write the appinfo.vdf parser to $APPINFOPY.
#
# Steam's own client cache (~/.steam/steam/appcache/appinfo.vdf) holds the official
# name of every app the client has ever seen — the same data the Store API returns,
# but already on disk. Reading it means names resolve instantly and OFFLINE, instead
# of one HTTP round-trip per unknown AppID (which was both slow and useless without
# a network connection). The Store API is kept only as a last-resort fallback.
function fSetupAppInfoHelper() {
    cat > "$APPINFOPY" << 'PYEOF'
#!/usr/bin/env python3
"""Extract AppID<TAB>Name pairs from Steam's binary appcache/appinfo.vdf.

Layout (per SteamDatabase/SteamAppInfo):
  header : uint32 magic, uint32 universe, [int64 string-table offset on v41+]
  app    : uint32 appid (0 terminates), uint32 size, uint32 infoState,
           uint32 lastUpdated, uint64 picsToken, byte[20] sha1,
           uint32 changeNumber, byte[20] binarySha1, then a binary-KeyValues blob
  v41+ dedupes every key into a string table, so keys are uint32 indices into it.
"""
import struct, sys

MAGIC_NO_STRTBL = 0x07564428   # keys stored inline as null-terminated strings
MAGIC_STRTBL    = 0x07564429   # keys stored as uint32 indices into a string table
APP_HEADER_LEN  = 4 + 4 + 8 + 20 + 4 + 20   # fields between "size" and the KV blob


def _read_string_table(data, offset):
    count, = struct.unpack_from('<I', data, offset)
    table, pos = [], offset + 4
    for _ in range(count):
        end = data.index(b'\x00', pos)
        table.append(data[pos:end].decode('utf-8', 'replace'))
        pos = end + 1
    return table


def _parse_kv(data, i, table, depth=0):
    """Walk one binary-KeyValues object. Returns (dict, next_index)."""
    out = {}
    if depth > 16:               # guard against a malformed/looping blob
        return out, i
    n = len(data)
    while i < n:
        vtype = data[i]; i += 1
        if vtype == 0x08:        # end of object
            return out, i
        if table is not None:
            if i + 4 > n:
                return out, i
            idx, = struct.unpack_from('<I', data, i); i += 4
            key = table[idx] if idx < len(table) else ''
        else:
            end = data.find(b'\x00', i)
            if end < 0:
                return out, i
            key = data[i:end].decode('utf-8', 'replace'); i = end + 1
        if vtype == 0x00:
            sub, i = _parse_kv(data, i, table, depth + 1)
            out[key] = sub
        elif vtype == 0x01:
            end = data.find(b'\x00', i)
            if end < 0:
                return out, i
            out[key] = data[i:end].decode('utf-8', 'replace'); i = end + 1
        elif vtype == 0x02:
            i += 4
        elif vtype == 0x07:
            i += 8
        else:
            return out, i        # unknown type: stop rather than misread
    return out, i


def extract(path):
    with open(path, 'rb') as fh:
        data = fh.read()
    if len(data) < 16:
        return {}
    magic, = struct.unpack_from('<I', data, 0)
    if magic not in (MAGIC_NO_STRTBL, MAGIC_STRTBL):
        return {}
    off = 8
    table = None
    if magic == MAGIC_STRTBL:
        st_off, = struct.unpack_from('<q', data, off); off += 8
        if 0 < st_off < len(data):
            table = _read_string_table(data, st_off)

    names = {}
    total = len(data)
    while off + 8 <= total:
        appid, = struct.unpack_from('<I', data, off)
        if appid == 0:
            break
        size, = struct.unpack_from('<I', data, off + 4)
        if size <= 0 or off + 8 + size > total:
            break
        kv, _ = _parse_kv(data, off + 8 + APP_HEADER_LEN, table)
        common = kv.get('appinfo', {}).get('common', {})
        name = common.get('name')
        if isinstance(name, str) and name:
            names[appid] = name.replace('\t', ' ').replace('\n', ' ').strip()
        off += 8 + size
    return names


if __name__ == '__main__':
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} <appinfo.vdf> <out.tsv>", file=sys.stderr)
        sys.exit(1)
    try:
        found = extract(sys.argv[1])
    except Exception as exc:                      # never let a format change break the scan
        print(f"[appinfo] parse failed: {exc}", file=sys.stderr)
        sys.exit(0)
    with open(sys.argv[2], 'w', encoding='utf-8') as out:
        for appid, name in sorted(found.items()):
            out.write(f"{appid}\t{name}\n")
    print(f"[appinfo] {len(found)} names", file=sys.stderr)
PYEOF
    chmod +x "$APPINFOPY"
}

# Write the grouped, sortable, checkable Python/GTK3 list to $GTKLISTPY.
# This replaces the flat zenity --list for the interactive view: zenity has no
# tree/group widget, so column-sort there reorders every row including a
# game's items, scattering them across the list. A Gtk.TreeStore sorts
# siblings within their own level only, so a game stays intact under its own
# header no matter which column is sorted. Used only when PyGObject/GTK3 is
# available (see fCheckGtkAvailable); falls back to fShowGUI_Zenity otherwise.
function fSetupGtkListHelper() {
    cat > "$GTKLISTPY" << 'PYEOF'
#!/usr/bin/env python3
"""Grouped, checkable, sortable remnant list — replaces zenity --list for the main
interactive view. Games are real parent rows in a Gtk.TreeStore; remnants are real
child rows. GTK sorts siblings within their own level only, so clicking a column
header re-sorts games among themselves and items within a game among themselves —
it can never scatter a game's items across the list the way a flat zenity list did.

Input: a TSV file, one line per remnant:
    group_key<TAB>group_label<TAB>type_label<TAB>safety_label<TAB>size_kb<TAB>size_human<TAB>library<TAB>path

Output: written to the path given as argv[2] when the window closes:
    line 1: ACTION (OPEN, DELETE, ANALYSIS, HTML, or CANCEL)
    following lines: one selected path per line
"""
import sys
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Pango

COL_CHECK, COL_GROUP, COL_TYPE, COL_SAFETY, COL_SIZE_KB, COL_SIZE_H, COL_LIB, COL_PATH, COL_ISGROUP, COL_KEY = range(10)


def human_size(kb):
    kb = int(kb)
    if kb >= 1073741824: return f"{kb/1073741824:.2f} TB"
    if kb >= 1048576:    return f"{kb/1048576:.2f} GB"
    if kb >= 1024:       return f"{kb/1024:.1f} MB"
    return f"{kb} KB"


def load_rows(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 8:
                continue
            key, glabel, tlabel, slabel, kb, sizeh, lib, p = parts[:8]
            try:
                kb = int(kb)
            except ValueError:
                kb = 0
            rows.append(dict(key=key, glabel=glabel, tlabel=tlabel, slabel=slabel,
                              kb=kb, sizeh=sizeh, lib=lib, path=p))
    return rows


class App:
    def __init__(self, rows, out_path, title, subtitle=""):
        self.rows = rows
        self.out_path = out_path
        self.win = Gtk.Window(title=title)
        self.win.set_default_size(1180, 700)
        self.win.connect("destroy", self.on_cancel)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.set_border_width(8)
        self.win.add(outer)

        hint = Gtk.Label(xalign=0)
        hint.set_markup("Tick items or a whole game, then pick an action below. "
                         "Click a column header to sort — a game's items stay grouped under it.")
        hint.set_line_wrap(True)
        outer.pack_start(hint, False, False, 0)

        if subtitle:
            sub = Gtk.Label(xalign=0)
            sub.set_markup(subtitle)
            outer.pack_start(sub, False, False, 0)

        # --- filter toolbar ---
        filt_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(filt_box, False, False, 0)

        self.safety_combo = self._make_filter_combo(
            filt_box, "Safety", sorted({r["slabel"] for r in rows}))
        self.type_combo = self._make_filter_combo(
            filt_box, "Type", sorted({r["tlabel"] for r in rows}))
        self.lib_combo = self._make_filter_combo(
            filt_box, "Drive", sorted({r["lib"] for r in rows}))

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Search name or path…")
        self.search_entry.connect("search-changed", lambda w: self.rebuild())
        filt_box.pack_start(self.search_entry, True, True, 0)

        clear_btn = Gtk.Button(label="✕ Clear filters")
        clear_btn.connect("clicked", self.on_clear_filters)
        filt_box.pack_start(clear_btn, False, False, 0)

        self.summary_label = Gtk.Label(xalign=0)
        outer.pack_start(self.summary_label, False, False, 0)

        # --- tree view ---
        self.group_base_label = {}  # group key -> plain game name, no "N items" suffix
        self.store = Gtk.TreeStore(bool, str, str, str, int, str, str, str, bool, str)
        self.filtered_store = self.store.filter_new()
        self.filtered_store.set_visible_func(self.row_visible)
        self.sorted_store = Gtk.TreeModelSort(model=self.filtered_store)

        self.tree = Gtk.TreeView(model=self.sorted_store)
        self.tree.set_headers_clickable(True)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.add(self.tree)
        outer.pack_start(scroller, True, True, 0)

        toggle = Gtk.CellRendererToggle()
        toggle.connect("toggled", self.on_toggle)
        col = Gtk.TreeViewColumn("✓", toggle, active=COL_CHECK)
        col.set_sort_column_id(COL_CHECK)
        self.tree.append_column(col)

        self._add_text_col("Game / Item", COL_GROUP, 320, expand=True, bold_group=True)
        self._add_text_col("Type", COL_TYPE, 160)
        self._add_text_col("Safety", COL_SAFETY, 110)
        self._add_size_col("Size", COL_SIZE_KB, COL_SIZE_H, 100)
        self._add_text_col("Drive", COL_LIB, 130)
        self._add_text_col("Path", COL_PATH, 260)

        # --- action buttons ---
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(btn_box, False, False, 0)

        exit_btn = Gtk.Button(label="Exit")
        exit_btn.connect("clicked", self.on_cancel)
        btn_box.pack_start(exit_btn, False, False, 0)

        open_btn = Gtk.Button(label="📂 Open Folder(s)")
        open_btn.connect("clicked", lambda w: self.finish("OPEN"))
        btn_box.pack_start(open_btn, False, False, 0)

        analysis_btn = Gtk.Button(label="📊 Analysis")
        analysis_btn.connect("clicked", lambda w: self.finish("ANALYSIS"))
        btn_box.pack_start(analysis_btn, False, False, 0)

        html_btn = Gtk.Button(label="🌐 Open HTML Report")
        html_btn.connect("clicked", lambda w: self.finish("HTML"))
        btn_box.pack_start(html_btn, False, False, 0)

        del_btn = Gtk.Button(label="🗑 Delete Selected")
        del_btn.connect("clicked", lambda w: self.finish("DELETE"))
        btn_box.pack_end(del_btn, False, False, 0)

        self.populate()
        self.win.show_all()

    def _make_filter_combo(self, box, label_text, values):
        box.pack_start(Gtk.Label(label=label_text), False, False, 0)
        combo = Gtk.ComboBoxText()
        combo.append_text("all")
        for v in values:
            combo.append_text(v)
        combo.set_active(0)
        combo.connect("changed", lambda w: self.rebuild())
        box.pack_start(combo, False, False, 0)
        return combo

    def _add_text_col(self, title, col_id, width, expand=False, bold_group=False):
        renderer = Gtk.CellRendererText()
        renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
        col = Gtk.TreeViewColumn(title, renderer, text=col_id)
        if bold_group:
            col.set_cell_data_func(renderer, self._group_bold_func, col_id)
        col.set_resizable(True)
        col.set_min_width(width)
        col.set_expand(expand)
        col.set_sort_column_id(col_id)
        self.tree.append_column(col)

    def _group_bold_func(self, column, cell, model, it, col_id):
        is_group = model.get_value(it, COL_ISGROUP)
        cell.set_property("weight", 700 if is_group else 400)
        cell.set_property("text", model.get_value(it, col_id))

    def _add_size_col(self, title, kb_col, h_col, width):
        renderer = Gtk.CellRendererText()
        renderer.set_property("xalign", 1.0)
        col = Gtk.TreeViewColumn(title, renderer, text=h_col)
        col.set_resizable(True)
        col.set_min_width(width)
        col.set_sort_column_id(kb_col)
        self.tree.append_column(col)

    def on_clear_filters(self, *_):
        self.safety_combo.set_active(0)
        self.type_combo.set_active(0)
        self.lib_combo.set_active(0)
        self.search_entry.set_text("")
        self.rebuild()

    def row_visible(self, model, it, _data):
        if model.get_value(it, COL_ISGROUP):
            # A group has no type/safety of its own (those columns are blank on
            # its row), so it must never be tested against the filters directly —
            # it's visible exactly when at least one of its children still is.
            child = model.iter_children(it)
            while child is not None:
                if self._leaf_visible(model, child):
                    return True
                child = model.iter_next(child)
            return False
        return self._leaf_visible(model, it)

    def _leaf_visible(self, model, it):
        s = self._combo_val(self.safety_combo)
        t = self._combo_val(self.type_combo)
        d = self._combo_val(self.lib_combo)
        q = self.search_entry.get_text().strip().lower()
        if s != "all" and model.get_value(it, COL_SAFETY) != s:
            return False
        if t != "all" and model.get_value(it, COL_TYPE) != t:
            return False
        if d != "all" and model.get_value(it, COL_LIB) != d:
            return False
        if q:
            hay = (model.get_value(it, COL_GROUP) + " " + model.get_value(it, COL_PATH)).lower()
            if q not in hay:
                return False
        return True

    @staticmethod
    def _combo_val(combo):
        return combo.get_active_text() or "all"

    def rebuild(self):
        self._refresh_group_labels()
        self.filtered_store.refilter()
        self.update_summary()

    def _refresh_group_labels(self):
        # A group's "N items, size" heading was fixed at populate() time and never
        # reflected an active filter, so a group left showing only 1 of its 3 items
        # still claimed "3 items" — worth just as much confusion as a group with no
        # visible children at all. Recomputed here from only the children that
        # currently pass the filter, every time the filter changes.
        it = self.store.get_iter_first()
        while it is not None:
            if self.store.get_value(it, COL_ISGROUP):
                key = self.store.get_value(it, COL_KEY)
                base_label = self.group_base_label.get(key, self.store.get_value(it, COL_GROUP))
                vis_count = 0
                vis_kb = 0
                child = self.store.iter_children(it)
                while child is not None:
                    if self._leaf_visible(self.store, child):
                        vis_count += 1
                        vis_kb += self.store.get_value(child, COL_SIZE_KB)
                    child = self.store.iter_next(child)
                label = f"{base_label}  ·  {vis_count} items, {human_size(vis_kb)}"
                self.store.set_value(it, COL_GROUP, label)
                self.store.set_value(it, COL_SIZE_KB, vis_kb)
                self.store.set_value(it, COL_SIZE_H, human_size(vis_kb))
            it = self.store.iter_next(it)

    def update_summary(self):
        total = 0
        count = 0

        def walk(model, it):
            nonlocal total, count
            while it is not None:
                if not model.get_value(it, COL_ISGROUP):
                    total += model.get_value(it, COL_SIZE_KB)
                    count += 1
                child = model.iter_children(it)
                if child is not None:
                    walk(model, child)
                it = model.iter_next(it)

        walk(self.filtered_store, self.filtered_store.get_iter_first())
        self.summary_label.set_markup(f"<b>{count}</b> items shown · <b>{human_size(total)}</b>")

    def populate(self):
        groups = {}
        order = []
        for r in self.rows:
            if r["key"] not in groups:
                groups[r["key"]] = []
                order.append(r["key"])
            groups[r["key"]].append(r)

        for key in order:
            items = groups[key]
            gkb = sum(i["kb"] for i in items)
            glabel = items[0]["glabel"]
            if len(items) > 1:
                self.group_base_label[key] = glabel
                label = f"{glabel}  ·  {len(items)} items, {human_size(gkb)}"
                parent = self.store.append(None, [False, label, "", "", gkb, human_size(gkb), "", "", True, key])
                for i in items:
                    self.store.append(parent, [False, i["glabel"], i["tlabel"], i["slabel"],
                                                i["kb"], i["sizeh"], i["lib"], i["path"], False, key])
            else:
                i = items[0]
                self.store.append(None, [False, i["glabel"], i["tlabel"], i["slabel"],
                                          i["kb"], i["sizeh"], i["lib"], i["path"], False, key])
        self.tree.expand_all()
        self.update_summary()

    def on_toggle(self, renderer, sorted_path):
        s_it = self.sorted_store.get_iter(sorted_path)
        f_it = self.sorted_store.convert_iter_to_child_iter(s_it)
        store_it = self.filtered_store.convert_iter_to_child_iter(f_it)
        new_val = not self.store.get_value(store_it, COL_CHECK)
        self.store.set_value(store_it, COL_CHECK, new_val)
        # Propagate to children (checking/unchecking a game checks/unchecks every item)
        child = self.store.iter_children(store_it)
        while child is not None:
            self.store.set_value(child, COL_CHECK, new_val)
            child = self.store.iter_next(child)
        # Reflect partial/full selection on the parent when a child is toggled directly
        parent = self.store.iter_parent(store_it)
        if parent is not None:
            self._sync_parent_state(parent)
        self.update_summary()

    def _sync_parent_state(self, parent):
        total = 0
        checked = 0
        child = self.store.iter_children(parent)
        while child is not None:
            total += 1
            if self.store.get_value(child, COL_CHECK):
                checked += 1
            child = self.store.iter_next(child)
        self.store.set_value(parent, COL_CHECK, checked == total and total > 0)

    def collect_checked_paths(self):
        paths = []

        def walk(it):
            while it is not None:
                if not self.store.get_value(it, COL_ISGROUP) and self.store.get_value(it, COL_CHECK):
                    paths.append(self.store.get_value(it, COL_PATH))
                child = self.store.iter_children(it)
                if child is not None:
                    walk(child)
                it = self.store.iter_next(it)

        walk(self.store.get_iter_first())
        return paths

    def finish(self, action):
        paths = self.collect_checked_paths()
        with open(self.out_path, "w", encoding="utf-8") as f:
            f.write(action + "\n")
            for p in paths:
                f.write(p + "\n")
        self.done = True
        self.win.destroy()
        Gtk.main_quit()

    def on_cancel(self, *_):
        # win.destroy() from finish() also fires this "destroy" signal handler,
        # so without the flag a completed OPEN/DELETE action would immediately
        # get overwritten back to CANCEL by this same handler.
        if getattr(self, "done", False):
            return
        with open(self.out_path, "w", encoding="utf-8") as f:
            f.write("CANCEL\n")
        Gtk.main_quit()


def main():
    if len(sys.argv) < 4:
        print(f"Usage: {sys.argv[0]} <rows.tsv> <out.txt> <title> [subtitle]", file=sys.stderr)
        sys.exit(1)
    rows = load_rows(sys.argv[1])
    subtitle = sys.argv[4] if len(sys.argv) > 4 else ""
    App(rows, sys.argv[2], sys.argv[3], subtitle)
    Gtk.main()


if __name__ == "__main__":
    main()
PYEOF
    chmod +x "$GTKLISTPY"
}

# Merge appinfo.vdf names into NAME_MAP_ARR without overwriting ACF/shortcut names
# (those describe what is actually installed here and stay authoritative).
function fLoadAppInfoNames() {
    [ "$PYTHON_AVAILABLE" -eq 1 ] || return
    local appinfo="$STEAM_PATH/appcache/appinfo.vdf"
    [ -f "$appinfo" ] || return

    fStatus "Reading Steam's local app database (appinfo.vdf)..."
    python3 "$APPINFOPY" "$appinfo" "$APPINFO_TSV" 2>/dev/null
    [ -s "$APPINFO_TSV" ] || return

    local _ai_id _ai_name _added=0
    while IFS=$'\t' read -r _ai_id _ai_name; do
        [ -n "$_ai_id" ] && [ -n "$_ai_name" ] || continue
        if [ -z "${NAME_MAP_ARR[$_ai_id]}" ]; then
            NAME_MAP_ARR[$_ai_id]="$_ai_name"
            _added=$((_added + 1))
        fi
    done < "$APPINFO_TSV"
    fStatus "Local app database: +${_added} names (no network needed)"
}

# Parse libraryfolders.vdf and populate LIBRARIES[] with mounted paths
function fFindLibraries() {
    local vdf="$STEAM_PATH/steamapps/libraryfolders.vdf"

    if [ ! -f "$vdf" ]; then
        # Fallback: config/ copy
        vdf="$STEAM_PATH/config/libraryfolders.vdf"
    fi

    if [ ! -f "$vdf" ]; then
        echo "[ERROR] libraryfolders.vdf not found under $STEAM_PATH"
        exit 88
    fi

    LIBRARIES=()
    declare -A _seen_lib

    # Extract every "path"  "/some/path" line (handles spaces in the path since the
    # match is anchored on the trailing quote, not on whitespace).
    local line
    while IFS= read -r line; do
        if [[ "$line" =~ ^[[:space:]]*\"path\"[[:space:]]+\"(.+)\"[[:space:]]*$ ]]; then
            local path="${BASH_REMATCH[1]}"
            [ -n "$path" ] || continue
            [ -n "${_seen_lib[$path]}" ] && continue
            _seen_lib[$path]=1
            if [ -d "$path/steamapps" ]; then
                LIBRARIES+=("$path")
                [ -n "$DEBUG" ] && echo "[log] Library found (mounted): $path"
            else
                [ -n "$DEBUG" ] && echo "[log] Library not mounted, skipping: $path"
            fi
        fi
    done < "$vdf"

    unset _seen_lib
    [ -n "$DEBUG" ] && echo "[log] Active libraries: ${#LIBRARIES[@]}"
}

# Discover additional scan roots (Steam libraries + common mounted external locations).
# Roots must stay few and non-overlapping: each one gets independently walked up to
# SCAN_MAX_DEPTH by the deep-scan functions, so adding every subdirectory of $HOME as
# its own "root" (as an earlier version did) causes the same subtree to be re-walked
# once per nested directory — an exponential blow-up on real home directories.
function fDiscoverScanRoots() {
    SCAN_ROOTS=()
    declare -A _seen_roots

    # Always include Steam path, known libraries, and $HOME itself (each exactly once)
    local _root
    for _root in "$STEAM_PATH" "${LIBRARIES[@]}" "$HOME"; do
        [ -d "$_root" ] || continue
        _root="${_root%/}"
        if [ -z "${_seen_roots[$_root]}" ]; then
            _seen_roots[$_root]=1
            SCAN_ROOTS+=("$_root")
        fi
    done

    # Removable-media mount points: one level under each mount base is enough to reach
    # the actual mounted drive (e.g. /run/media/mmcblk0p1); no need to recurse further
    # here since fDeepScan* already walks each discovered root to SCAN_MAX_DEPTH.
    local _base
    for _base in "/run/media" "/media" "/mnt"; do
        [ -d "$_base" ] || continue
        while IFS= read -r -d $'\0' _cand; do
            [ -d "$_cand" ] || continue
            _cand="${_cand%/}"
            if [ -z "${_seen_roots[$_cand]}" ]; then
                _seen_roots[$_cand]=1
                SCAN_ROOTS+=("$_cand")
            fi
        done < <(find "$_base" -mindepth 1 -maxdepth 1 -type d -print0 2>/dev/null)
    done

    # Drop any root that is a subdirectory of another root already in the list —
    # otherwise the parent's walk re-covers the child's tree a second time.
    local -a _deduped=()
    local _a _b _nested
    for _a in "${SCAN_ROOTS[@]}"; do
        _nested=0
        for _b in "${SCAN_ROOTS[@]}"; do
            [ "$_a" = "$_b" ] && continue
            if [[ "$_a" == "$_b"/* ]]; then
                _nested=1
                break
            fi
        done
        [ "$_nested" -eq 0 ] && _deduped+=("$_a")
    done
    SCAN_ROOTS=("${_deduped[@]}")

    [ -n "$DEBUG" ] && echo "[log] Scan roots discovered: ${#SCAN_ROOTS[@]}"
    unset _seen_roots
}


# Build global AppID→name map from ACF manifests + libraryfolders.vdf + binary shortcuts.vdf files.
# Also writes installed_ids.txt (one AppID per line) and
# installed_dirs.txt (one installdir name per line) for orphan detection.
function fBuildNameMap() {
    > "$NAMEMAP"
    > "$SHORTCUTS_META"
    NAME_MAP_ARR=()

    # --- Phase 1: Parse all appmanifest_*.acf files across every active library ---
    # Only mounted libraries are walked here on purpose: per-library orphan detection
    # (see fScanLibrary) checks each library's OWN manifests, since compatdata/shader
    # cache/workshop content is orphaned the moment a game is gone from THAT specific
    # drive — even if the same AppID is still installed on another library. A global
    # "installed anywhere" set would incorrectly suppress those real orphans, so no
    # such set is built here; this phase exists purely to populate display names.
    local _bm_idx=0
    local _bm_total="${#LIBRARIES[@]}"
    for lib in "${LIBRARIES[@]}"; do
        _bm_idx=$((_bm_idx + 1))
        fStatus "Building map from library ${_bm_idx}/${_bm_total}: $lib"
        local steamapps="$lib/steamapps"
        for acf in "$steamapps"/appmanifest_*.acf; do
            [ -f "$acf" ] || continue

            # appid: extract first quoted number after "appid" key
            local appid
            appid=$(grep -m1 '"appid"' "$acf" | grep -oP '"\d+"' | tail -1 | tr -d '"')
            [ -z "$appid" ] && continue

            # name
            local name
            name=$(grep -m1 '"name"' "$acf" | sed 's/.*"name"[[:space:]]*"\(.*\)"/\1/')
            [ -z "$name" ] && name="$lUNKNOWN (AppID: $appid)"

            printf '%s\t%s\n' "$appid" "$name" >> "$NAMEMAP"
            [ -z "${NAME_MAP_ARR[$appid]}" ] && NAME_MAP_ARR[$appid]="$name"
        done
    done

    # --- Phase 2: Parse binary shortcuts.vdf for each Steam user profile ---
    if [ "$PYTHON_AVAILABLE" -eq 1 ]; then
        fStatus "Parsing non-Steam shortcuts metadata..."
        for userdir in "$STEAM_PATH/userdata"/*/; do
            local svdf="$userdir/config/shortcuts.vdf"
            if [ -f "$svdf" ]; then
                [ -n "$DEBUG" ] && echo "[log] Parsing shortcuts.vdf: $svdf"
                python3 "$PYHELPER" "$svdf" "$NAMEMAP" "$SHORTCUTS_META"
            fi
        done
        # Shortcuts.vdf entries were appended straight to $NAMEMAP by the python
        # helper (not yet reflected in NAME_MAP_ARR) — merge them in now.
        if [ -s "$NAMEMAP" ]; then
            local _sm_id _sm_name
            while IFS=$'\t' read -r _sm_id _sm_name; do
                [ -n "$_sm_id" ] || continue
                [ -z "${NAME_MAP_ARR[$_sm_id]}" ] && NAME_MAP_ARR[$_sm_id]="$_sm_name"
            done < "$NAMEMAP"
        fi
    fi

    # --- Deduplicate on-disk copies (kept for --debug inspection) ---
    sort -t$'\t' -k1,1 -u "$NAMEMAP" -o "$NAMEMAP"
    [ -f "$SHORTCUTS_META" ] && sort -u "$SHORTCUTS_META" -o "$SHORTCUTS_META"

    [ -n "$DEBUG" ] && echo "[log] Namemap: ${#NAME_MAP_ARR[@]} entries"
}

# Load shortcuts metadata into memory for path/name correlation
function fLoadShortcutMeta() {
    SHORTCUT_NAMES=()
    SHORTCUT_EXES=()
    SHORTCUT_STARTDIRS=()

    [ -f "$SHORTCUTS_META" ] || return

    while IFS=$'\t' read -r _sid _sname _sexe _sstart; do
        [ -n "$_sname$_sexe$_sstart" ] || continue
        SHORTCUT_NAMES+=("$_sname")
        SHORTCUT_EXES+=("$_sexe")
        SHORTCUT_STARTDIRS+=("$_sstart")
    done < "$SHORTCUTS_META"

    [ -n "$DEBUG" ] && echo "[log] Loaded shortcut metadata rows: ${#SHORTCUT_NAMES[@]}"
}

# Parse config.vdf's CompatToolMapping block for AppIDs with an assigned compat tool.
# This is the key to correctly identifying non-Steam games: the AppID stored inside
# shortcuts.vdf's own "appid" field is frequently NOT the same ID used for that
# shortcut's compatdata/<id>/ folder (a well-documented Steam quirk — the two can
# diverge). CompatToolMapping, by contrast, is keyed by whatever AppID Steam is
# actually using at launch time to pick a Proton/compat tool for that title — Steam
# game or shortcut alike — so it reliably lines up with the compatdata folder name.
# Brace-depth tracking (not indentation) keeps this correct regardless of VDF
# formatting, and only the top-level numeric keys directly under the tag are taken —
# not the nested "name"/"config"/"priority" keys one level deeper.
function fBuildCompatToolMapping() {
    COMPAT_TOOL_APPIDS=()
    local cfg="$STEAM_PATH/config/config.vdf"
    [ -f "$cfg" ] || return

    local id
    while IFS= read -r id; do
        [ -n "$id" ] && COMPAT_TOOL_APPIDS[$id]=1
    done < <(awk '
        /"CompatToolMapping"/ { intag=1; next }
        intag && /^[[:space:]]*\{/ { depth++; next }
        intag && depth>=1 {
            if ($0 ~ /^[[:space:]]*\}/) {
                depth--
                if (depth==0) intag=0
                next
            }
            if (depth==1 && $0 ~ /^[[:space:]]*"[0-9]+"[[:space:]]*$/) {
                gsub(/"/,""); gsub(/^[ \t]+|[ \t]+$/,"")
                print
            }
        }
    ' "$cfg" 2>/dev/null)

    [ -n "$DEBUG" ] && echo "[log] CompatToolMapping: ${#COMPAT_TOOL_APPIDS[@]} AppIDs with an assigned compat tool"
}

# Guess name by correlating path with shortcuts metadata (exe/startdir/name)
function fGuessFromShortcutMetaByPath() {
    local path="$1"
    local path_l
    path_l=$(printf '%s' "$path" | tr '[:upper:]' '[:lower:]')

    local best_name=""
    local best_score=0
    local i
    for ((i=0; i<${#SHORTCUT_NAMES[@]}; i++)); do
        local n="${SHORTCUT_NAMES[$i]}"
        local e="${SHORTCUT_EXES[$i]}"
        local s="${SHORTCUT_STARTDIRS[$i]}"
        [ -n "$n$e$s" ] || continue

        local score=0
        local ebase sbase nlow

        if [ -n "$e" ]; then
            ebase=$(basename "$e" 2>/dev/null | tr '[:upper:]' '[:lower:]')
            ebase="${ebase%.exe}"
            [ -n "$ebase" ] && [[ "$path_l" == *"$ebase"* ]] && score=$((score+3))
        fi

        if [ -n "$s" ]; then
            sbase=$(basename "$s" 2>/dev/null | tr '[:upper:]' '[:lower:]')
            [ -n "$sbase" ] && [[ "$path_l" == *"$sbase"* ]] && score=$((score+2))
        fi

        if [ -n "$n" ]; then
            nlow=$(printf '%s' "$n" | tr '[:upper:]' '[:lower:]')
            nlow="${nlow// /}"
            [ -n "$nlow" ] && [[ "${path_l// /}" == *"$nlow"* ]] && score=$((score+2))
        fi

        if [ "$score" -gt "$best_score" ] && [ -n "$n" ]; then
            best_score="$score"
            best_name="$n"
        fi
    done

    if [ -n "$best_name" ] && [ "$best_score" -ge 3 ]; then
        printf '%s' "$best_name"
    fi
}

# Check if running on SteamOS
function fIsSteamOS() {
    # Check for SteamOS-specific indicators
    if [ -f "/etc/os-release" ]; then
        if grep -q "SteamOS" /etc/os-release 2>/dev/null; then
            return 0
        fi
    fi
    # Check for Steam Deck hardware
    if [ -f "/sys/class/dmi/id/product_name" ]; then
        if grep -q "Steam Deck" /sys/class/dmi/id/product_name 2>/dev/null; then
            return 0
        fi
    fi
    return 1
}

# Enhanced game name lookup with SteamOS-specific patterns
function fEnhancedGetGameName() {
    local appid="$1"
    local path="$2"
    
    # First try standard methods
    local name=$(fGetGameName "$appid")
    if [ -n "$name" ] && [[ ! "$name" =~ "Unknown" ]]; then
        echo "$name"
        return 0
    fi
    
    # SteamOS-specific identification for non-Steam games
    if fIsSteamOS; then
        name=$(identify_steamos_files "$path")
        if [ -n "$name" ]; then
            echo "$name"
            return 0
        fi
    fi

    # Shortcut metadata correlation (exe/startdir/name vs path)
    name=$(fGuessFromShortcutMetaByPath "$path")
    if [ -n "$name" ]; then
        echo "$name"
        return 0
    fi
    
    # Enhanced guessing for non-Steam games
    name=$(fGuessNonSteamName "$path")
    if [ -n "$name" ]; then
        echo "$name"
        return 0
    fi
    
    # Final fallback
    echo "$lUNKNOWN (AppID: $appid)"
}

# Identify SteamOS-specific file patterns
function identify_steamos_files() {
    local path="$1"
    local name=""
    
    # Check for Proton prefix patterns
    if [[ "$path" =~ compatdata/([0-9]+) ]]; then
        local compat_appid="${BASH_REMATCH[1]}"
        local pfx_path="$path/pfx"
        
        if [ -d "$pfx_path" ]; then
            # Look for SteamOS-specific game directories
            for subdir in "$pfx_path/drive_c/"*/; do
                [ -d "$subdir" ] || continue
                local bname=$(basename "$subdir")
                case "$bname" in
                    "Program Files"|"Program Files (x86)"|"windows"|"users"|"$"*)
                        continue
                        ;;
                    *)
                        if [ -n "$bname" ] && [ "$bname" != "pfx" ]; then
                            name="$bname"
                            break
                        fi
                        ;;
                esac
            done
        fi
    fi
    
    # Check for shader cache patterns
    if [[ "$path" =~ shadercache/([0-9]+) ]]; then
        local shader_appid="${BASH_REMATCH[1]}"
        # Try to find the game name from the shader cache directory
        if [ -d "$path" ]; then
            # Look for SteamOS-specific shader cache files
            local shader_name=$(find "$path" -name "*.cache" -o -name "*.shader" 2>/dev/null | head -1)
            if [ -n "$shader_name" ]; then
                name=$(basename "$shader_name" | sed 's/\.[a-zA-Z]*$//')
            fi
        fi
    fi
    
    # Check for workshop content patterns
    if [[ "$path" =~ workshop/content/([0-9]+) ]]; then
        local workshop_appid="${BASH_REMATCH[1]}"
        if [ -d "$path" ]; then
            # Look for SteamOS-specific workshop patterns
            local workshop_name=$(find "$path" -name "*.json" -o -name "*.txt" 2>/dev/null | head -1)
            if [ -n "$workshop_name" ]; then
                name=$(basename "$workshop_name" | sed 's/\.[a-zA-Z]*$//')
            fi
        fi
    fi
    
    echo "$name"
}

# Look up game name for a given AppID.
# Resolution order: namemap → API cache → Steam Store API → fallback label.
function fGetGameName() {
    local appid="$1"
    local name=""

    # 1. Local namemap (built from ACF + shortcuts.vdf), O(1) via in-memory array
    name="${NAME_MAP_ARR[$appid]}"
    [ -n "$name" ] && echo "$name" && return 0

    # 2. Persistent API cache
    local cache_file="$CACHE_DIR/${appid}.name"
    if [ -f "$cache_file" ]; then
        name=$(cat "$cache_file")
        # "__NONSTEAM__" means we already confirmed this ID has no Steam Store entry
        if [ "$name" = "__NONSTEAM__" ]; then
            echo "$lUNKNOWN (AppID: $appid)"
            return 0
        fi
        if [ -n "$name" ]; then
            NAME_MAP_ARR[$appid]="$name"
            echo "$name"
            return 0
        fi
    fi

    # 3. Steam Store API
    if [ "$FLAG_NO_API" -eq 0 ] && [ "$FLAG_OFFLINE" -eq 0 ]; then
        local response
        response=$(curl -sf --max-time 8 \
            "https://store.steampowered.com/api/appdetails?appids=${appid}&filters=basic" \
            2>/dev/null)

        if [ -n "$response" ]; then
            # Parse success flag and name with Python (handles unicode in game names).
            # Use -c with single-quoted script so $appid is safely interpolated (numeric only).
            local api_result
            api_result=$(printf '%s' "$response" | python3 -c "
import sys, json
appid = '${appid}'
try:
    data = json.load(sys.stdin)
    entry = data.get(appid, {})
    if entry.get('success') and 'data' in entry:
        print('OK:' + entry['data'].get('name', ''))
    else:
        print('NONE')
except Exception:
    print('NONE')
")

            if [[ "$api_result" == OK:* ]]; then
                name="${api_result#OK:}"
                if [ -n "$name" ]; then
                    mkdir -p "$CACHE_DIR"
                    echo "$name" > "$cache_file"
                    printf '%s\t%s\n' "$appid" "$name" >> "$NAMEMAP"
                    NAME_MAP_ARR[$appid]="$name"
                    echo "$name"
                    return 0
                fi
            else
                # Non-Steam or delisted — cache the negative result
                mkdir -p "$CACHE_DIR"
                echo "__NONSTEAM__" > "$cache_file"
            fi
        else
            # curl failed — treat as offline for the rest of this run
            FLAG_OFFLINE=1
            [ -n "$DEBUG" ] && echo "[log] curl failed — disabling API lookups for this run"
        fi
    fi

    # 4. Fallback
    echo "$lUNKNOWN (AppID: $appid)"
}

# Try to infer a game name by inspecting installed programs inside a Proton prefix.
# Returns a non-empty hint string if a plausible candidate is found, otherwise "".
function fGuessNonSteamName() {
    local compat_dir="$1"    # e.g. /…/steamapps/compatdata/2167278699
    local -a hints=()

    for pfx_sub in "Program Files" "Program Files (x86)"; do
        local scan_dir="$compat_dir/pfx/drive_c/$pfx_sub"
        [ -d "$scan_dir" ] || continue

        while IFS= read -r -d $'\0' entry; do
            local bname
            bname=$(basename "$entry")
            if ! [[ "$bname" =~ $PFX_STDIRS_RE ]]; then
                hints+=("$bname")
            fi
        done < <(find "$scan_dir" -maxdepth 1 -mindepth 1 -type d -print0 2>/dev/null)
    done

    if [ ${#hints[@]} -gt 0 ]; then
        printf '%s' "${hints[0]}"
    fi
}

# Inspect a Proton prefix and report what is actually inside it.
# Prints "<status>|<name hint>" where status is one of:
#   populated - a game/launcher is installed under Program Files or drive_c
#   saves     - no installed program, but the prefix holds real user/save data
#   empty     - nothing but the stock Wine/Proton skeleton
#
# Most leftover prefixes are stock skeletons of roughly 700MB-1GB holding no game
# and no saves, so they are safe to delete; ones that DO hold save data must stay
# flagged as risky. Checking only Program Files cannot tell those apart, and it
# misses the best name source: game/publisher folders under the user's
# Documents / Saved Games / AppData, which name titles that appear nowhere else.
function fInspectPrefix() {
    local compat_dir="$1"
    local dc="$compat_dir/pfx/drive_c"
    if [ ! -d "$dc" ]; then
        printf 'empty|'
        return
    fi

    local d bn low

    # 1. A real install under Program Files — strongest signal, use it as the name.
    local sub
    for sub in "Program Files" "Program Files (x86)"; do
        [ -d "$dc/$sub" ] || continue
        for d in "$dc/$sub"/*/; do
            [ -d "$d" ] || continue
            bn=$(basename "$d")
            low="${bn,,}"
            [[ "$low" =~ $PFX_STD_PROGDIRS_RE ]] && continue
            printf 'populated|%s' "$bn"
            return
        done
    done

    # 2. Anything unexpected sitting directly in drive_c (portable installs, launchers)
    for d in "$dc"/*/; do
        [ -d "$d" ] || continue
        bn=$(basename "$d")
        low="${bn,,}"
        [[ "$bn" == \$* ]] && continue
        [[ "$low" =~ $PFX_STD_DRIVEC_RE ]] && continue
        printf 'populated|%s' "$bn"
        return
    done

    # 3. No installed program: look for game/publisher folders in the user's data dirs.
    #    Their presence also means real save data lives here, so the caller must treat
    #    the prefix as risky to delete even though nothing is "installed".
    local su="$dc/users/steamuser"
    local udir
    for udir in "Documents" "My Documents" "Saved Games" "AppData/Roaming" "AppData/LocalLow"; do
        [ -d "$su/$udir" ] || continue
        for d in "$su/$udir"/*/; do
            [ -d "$d" ] || continue
            bn=$(basename "$d")
            low="${bn,,}"
            [[ "$bn" == .* ]] && continue
            [[ "$low" =~ $PFX_USER_BOILER_RE ]] && continue
            printf 'saves|%s' "$bn"
            return
        done
    done

    printf 'empty|'
}

# Check if a compatdata AppID is a known third-party launcher.
# Returns the launcher name if found, empty string otherwise.
function fIsThirdPartyLauncher() {
    local appid="$1"
    local launcher_name="${THIRD_PARTY_LAUNCHERS[$appid]}"
    if [ -n "$launcher_name" ]; then
        echo "$launcher_name"
        return 0
    fi
    return 1
}

# Scan a third-party launcher compatdata prefix for installed games.
# Returns a list of game names found inside the prefix.
function fScanLauncherGames() {
    local compat_dir="$1"
    local -a games=()
    
    # Check each known launcher install pattern
    for pattern in "${LAUNCHER_INSTALL_PATTERNS[@]}"; do
        local launcher_name="${pattern%%:*}"
        local search_path="${pattern#*:}"
        local full_path="$compat_dir/pfx/$search_path"
        
        if [ -d "$full_path" ]; then
            # Found a launcher directory, look for game subdirectories
            while IFS= read -r -d $'\0' entry; do
                local bname
                bname=$(basename "$entry")
                # Skip common non-game directories
                if [[ "$bname" =~ ^(Common Files|Ubisoft Game Launcher|data|support|webcache|uplay|_CommonRedist|etc)$ ]]; then
                    continue
                fi
                # This looks like a game directory
                if [ -n "$bname" ] && [ -d "$entry" ]; then
                    games+=("$bname")
                fi
            done < <(find "$full_path" -maxdepth 1 -mindepth 1 -type d -print0 2>/dev/null)
        fi
    done
    
    # Also do a broader scan for any game-like directories
    local pfx_base="$compat_dir/pfx/drive_c"
    if [ -d "$pfx_base" ]; then
        for scan_dir in "$pfx_base"/*/; do
            [ -d "$scan_dir" ] || continue
            local bname
            bname=$(basename "$scan_dir")
            
            # Skip known system directories
            case "$bname" in
                "Program Files"|"Program Files (x86)"|"windows"|"users"|"$"*|"Common Files"|"Microsoft")
                    continue
                    ;;
            esac
            
            # Skip if we already found this game from specific patterns
            local already_found=0
            for existing in "${games[@]}"; do
                if [ "$existing" = "$bname" ]; then
                    already_found=1
                    break
                fi
            done
            
            if [ "$already_found" -eq 0 ] && [ -n "$bname" ]; then
                # Check if it looks like a game (has .exe files or common game structures)
                if find "$scan_dir" -maxdepth 2 -name "*.exe" 2>/dev/null | head -1 | grep -q .; then
                    games+=("$bname")
                fi
            fi
        done
    fi
    
    # Output found games
    if [ ${#games[@]} -gt 0 ]; then
        printf '%s\n' "${games[@]}"
    fi
}

# Convert raw 1K-block du output to human-readable string (standalone, no subshell)
function fHumanSize() {
    local kb="$1"
    awk -v kb="$kb" 'BEGIN {
        if (kb >= 1073741824)      printf "%.1f TB", kb/1073741824
        else if (kb >= 1048576)   printf "%.1f GB", kb/1048576
        else if (kb >= 1024)      printf "%.1f MB", kb/1024
        else                       printf "%s KB", kb
    }'
}

# Build a per-game summary of games that are NOT currently installed, by
# aggregating compat_orphan/shader_orphan/workshop_orphan/common_orphan rows —
# the types that specifically represent leftover data from something no longer
# installed — grouped by AppID (or by directory name for common_orphan, which has
# no AppID). Turns a flat list of individual remnant rows into the actual question
# a user wants answered: "which games aren't installed, and how much space is each
# one's leftover data still holding?"
declare -a NI_NAME NI_KB NI_TYPES
function fBuildNotInstalledSummary() {
    NI_NAME=(); NI_KB=(); NI_TYPES=()
    local -A _ni_idx
    local -A _ni_seen_type
    local -A _type_label=(
        [compat_orphan]="Proton prefix"
        [shader_orphan]="shader cache"
        [workshop_orphan]="workshop"
        [common_orphan]="game files"
    )

    local idx
    for (( idx=0; idx<TOTAL_REMNANTS; idx++ )); do
        [ "${RES_REMOVED[$idx]}" = "1" ] && continue
        local rtype="${RES_TYPE[$idx]}"
        local label="${_type_label[$rtype]}"
        [ -n "$label" ] || continue

        # Key on the game itself, not the AppID: a title's Proton prefix carries its
        # AppID while its leftover steamapps/common folder has none, so keying on
        # AppID listed one game twice ("Far Cry 5" and "(dir: FarCry5)").
        local key
        key=$(fGroupKey "${RES_NAME[$idx]}")
        [ -z "$key" ] && key="appid:${RES_APPID[$idx]}"

        local ni_i="${_ni_idx[$key]}"
        if [ -z "$ni_i" ]; then
            ni_i="${#NI_NAME[@]}"
            _ni_idx[$key]=$ni_i
            NI_NAME+=("$(fBaseName "${RES_NAME[$idx]}")")
            NI_KB+=(0)
            NI_TYPES+=("")
        else
            NI_NAME[$ni_i]=$(fBetterLabel "${NI_NAME[$ni_i]}" "$(fBaseName "${RES_NAME[$idx]}")")
        fi

        NI_KB[$ni_i]=$(( NI_KB[ni_i] + RES_BYTES[idx] ))
        local seenkey="${key}|${label}"
        if [ -z "${_ni_seen_type[$seenkey]}" ]; then
            _ni_seen_type[$seenkey]=1
            if [ -z "${NI_TYPES[$ni_i]}" ]; then
                NI_TYPES[$ni_i]="$label"
            else
                NI_TYPES[$ni_i]="${NI_TYPES[$ni_i]}, $label"
            fi
        fi
    done
}

# Append one result entry to the parallel arrays
function fAddResult() {
    local lib_label="$1" rtype="$2" appid="$3" name="$4" size_h="$5" size_kb="$6" path="$7"

    # Optional safety filter for terminal-oriented workflows
    local _safety="${TYPE_SAFETY[$rtype]:-unknown}"
    if [ "$SAFETY_FILTER" != "all" ] && [ "$SAFETY_FILTER" != "$_safety" ]; then
        return
    fi

    local norm_path="${path%/}"
    # Path de-duplication key. corrupt_chunk is the one type whose entries legitimately
    # SHARE a path: every AppID's broken chunks sit together in one corrupt/ folder, and
    # the entry's real identity is the AppID (fDeleteResultEntry removes only that
    # AppID's own *_corrupt.chunk files). Keying those purely on the path made every
    # AppID after the first collapse into the first one and vanish from the report.
    local dedupe_key="$norm_path"
    [ "$rtype" = "corrupt_chunk" ] && dedupe_key="$norm_path#$appid"
    if [ -n "$norm_path" ] && [ -n "${SEEN_PATHS[$dedupe_key]}" ]; then
        return
    fi
    [ -n "$norm_path" ] && SEEN_PATHS[$dedupe_key]=1

    RES_LIBRARY+=("$lib_label")
    RES_TYPE+=("$rtype")
    RES_APPID+=("$appid")
    RES_NAME+=("$name")
    RES_SIZE+=("$size_h")
    RES_PATH+=("$path")
    RES_BYTES+=("$size_kb")
    RES_REMOVED+=(0)
    TOTAL_BYTES=$(( TOTAL_BYTES + size_kb ))
    (( TOTAL_REMNANTS++ ))
}

#########################################
##      DELETION ENGINE
##
## Off by default — nothing below runs unless the user explicitly triggers it via
## --delete-safe, the GUI's "Delete Selected" button, or the terminal navigator's
## 'd' command. Every deletion path funnels through fIsPathSafeToDelete() first.
#########################################

# Roots under which deletion is permitted — built once, after libraries/scan roots
# are final. A target must be strictly NESTED under one of these (never equal to
# the root itself), so a whole steamapps tree, Steam install, or $HOME can never be
# the thing that gets removed — only something found underneath it.
declare -a SAFE_DELETE_ROOTS

function fBuildSafeDeleteRoots() {
    SAFE_DELETE_ROOTS=()
    local lib real
    for lib in "${LIBRARIES[@]}"; do
        [ -d "$lib/steamapps" ] || continue
        real=$(readlink -f "$lib/steamapps" 2>/dev/null)
        [ -n "$real" ] && SAFE_DELETE_ROOTS+=("$real")
    done
    if [ -d "$STEAM_PATH" ]; then
        real=$(readlink -f "$STEAM_PATH" 2>/dev/null)
        [ -n "$real" ] && SAFE_DELETE_ROOTS+=("$real")
    fi
    if [ -d "$HOME/.cache" ]; then
        real=$(readlink -f "$HOME/.cache" 2>/dev/null)
        [ -n "$real" ] && SAFE_DELETE_ROOTS+=("$real")
    fi
    local root
    for root in "${SCAN_ROOTS[@]}"; do
        real=$(readlink -f "$root" 2>/dev/null)
        [ -n "$real" ] && SAFE_DELETE_ROOTS+=("$real")
    done
    [ -n "$DEBUG" ] && echo "[log] Safe-delete roots: ${#SAFE_DELETE_ROOTS[@]}"
}

# 0 (safe) or 1 (refused). Resolves symlinks/.. before comparing so a crafted or
# relative path can't escape the recognized roots.
function fIsPathSafeToDelete() {
    local target="$1"
    [ -n "$target" ] || return 1
    [ -e "$target" ] || return 1
    local real
    real=$(readlink -f "$target" 2>/dev/null)
    [ -n "$real" ] && [ "$real" != "/" ] || return 1
    [ "$real" = "$(readlink -f "$HOME" 2>/dev/null)" ] && return 1

    local root
    for root in "${SAFE_DELETE_ROOTS[@]}"; do
        [ -n "$root" ] || continue
        [ "$real" = "$root" ] && return 1          # never the root itself
        [[ "$real" == "$root"/* ]] && return 0     # must be strictly nested under it
    done
    return 1
}

# Send to the desktop Trash when possible (reversible — restorable by the user);
# falls back to a permanent rm -rf only if `gio` is unavailable. The safety check
# always runs first regardless of which removal method is used.
function fTrashOrRemove() {
    local target="$1"
    fIsPathSafeToDelete "$target" || return 1

    if command -v gio >/dev/null 2>&1; then
        gio trash -- "$target" 2>/dev/null && return 0
    fi
    rm -rf -- "$target" 2>/dev/null
}

# Delete one scanned entry by its RES_* array index. corrupt_chunk is special-cased:
# RES_PATH for that type is the *shared* corrupt/ folder for the whole library (all
# AppIDs' broken chunks live flatly in one directory), so deleting RES_PATH itself
# would remove other AppIDs' chunks too — only that entry's own
# "<appid>_*_corrupt.chunk" files are removed instead.
function fDeleteResultEntry() {
    local idx="$1"
    [ "${RES_REMOVED[$idx]}" = "1" ] && return 0

    local target="${RES_PATH[$idx]}"
    local rtype="${RES_TYPE[$idx]}"
    local appid="${RES_APPID[$idx]}"
    local freed=0
    local any_ok=1

    if [ "$rtype" = "corrupt_chunk" ]; then
        local f fkb
        shopt -s nullglob
        for f in "${target}${appid}"_*_corrupt.chunk; do
            fIsPathSafeToDelete "$f" || continue
            fkb=$(du -s "$f" 2>/dev/null | cut -f1); fkb=${fkb:-0}
            if fTrashOrRemove "$f"; then
                freed=$((freed + fkb))
                any_ok=0
            fi
        done
        shopt -u nullglob
    else
        if fTrashOrRemove "$target"; then
            freed="${RES_BYTES[$idx]}"
            any_ok=0
        fi
    fi

    if [ "$any_ok" -eq 0 ]; then
        RES_REMOVED[$idx]=1
        FREED_BYTES=$((FREED_BYTES + freed))
        return 0
    fi
    return 1
}

# Non-interactive cleanup for --delete-safe: only ever touches entries whose type
# carries TYPE_SAFETY="safe" (rebuildable caches, shader caches, corrupt chunks,
# etc.) — "caution", "verify", and "info" entries are never auto-deleted this way,
# no matter what. Requires a typed confirmation unless --yes was also passed.
function fRunDeleteSafe() {
    local -a _idxs=()
    local i kb=0
    for (( i=0; i<TOTAL_REMNANTS; i++ )); do
        [ "${TYPE_SAFETY[${RES_TYPE[$i]}]:-}" = "safe" ] || continue
        _idxs+=("$i")
        kb=$((kb + RES_BYTES[i]))
    done

    if [ "${#_idxs[@]}" -eq 0 ]; then
        echo -e "${C_DIM}[--delete-safe] Nothing in the 'safe' category to delete.${C_RESET}"
        return
    fi

    echo
    echo -e "${C_BOLD}${C_YELLOW}[--delete-safe] ${#_idxs[@]} safe item(s), $(fHumanSize "$kb") total${C_RESET}"
    if [ "$FLAG_ASSUME_YES" -ne 1 ]; then
        printf 'Type DELETE to remove them (sent to Trash where possible), anything else to cancel: '
        local confirm
        read -r confirm
        if [ "$confirm" != "DELETE" ]; then
            echo "Cancelled — nothing deleted."
            return
        fi
    fi

    local ok=0 fail=0
    for i in "${_idxs[@]}"; do
        if fDeleteResultEntry "$i"; then
            ok=$((ok + 1))
        else
            fail=$((fail + 1))
            echo -e "${C_RED}  ✗ Failed: ${RES_PATH[$i]}${C_RESET}"
        fi
    done
    echo -e "${C_GREEN}Deleted $ok item(s), freed $(fHumanSize "$FREED_BYTES").${C_RESET} $([ "$fail" -gt 0 ] && echo "${C_RED}$fail failed.${C_RESET}")"
}

# Terminal navigator: open any scanned location by index
function fShowTerminalNavigator() {
    [ "$TOTAL_REMNANTS" -eq 0 ] && return
    [ -t 0 ] || return

    echo
    echo "[Terminal Navigator]"
    echo "Type a row number to open its location, 'd <num>' to delete it, 'l' to list, 'q' to quit."

    local show_list=1
    while true; do
        if [ "$show_list" -eq 1 ]; then
            local i
            echo
            printf "%-5s %-14s %-9s %-34s %s\n" "#" "TYPE" "SAFETY" "NAME" "PATH"
            printf "%s\n" "------------------------------------------------------------------------------------------------------"
            for (( i=0; i<TOTAL_REMNANTS; i++ )); do
                if [ "${RES_REMOVED[$i]}" = "1" ]; then
                    printf "%-5s %s\n" "$((i+1))" "(deleted)"
                    continue
                fi
                local _rtype _safety _name _path
                _rtype="${RES_TYPE[$i]}"
                _safety="${TYPE_SAFETY[$_rtype]:-unknown}"
                _name="${RES_NAME[$i]}"
                _path="${RES_PATH[$i]}"
                [ ${#_name} -gt 34 ] && _name="${_name:0:31}..."
                printf "%-5s %-14s %-9s %-34s %s\n" "$((i+1))" "$_rtype" "$_safety" "$_name" "$_path"
            done
            [ "$FREED_BYTES" -gt 0 ] && echo "Freed so far this session: $(fHumanSize "$FREED_BYTES")"
            show_list=0
        fi

        printf "\nopen> "
        local choice
        read -r choice || break

        case "$choice" in
            q|Q|quit|exit)
                break
                ;;
            l|L|list)
                show_list=1
                continue
                ;;
        esac

        if [[ "$choice" =~ ^[Dd][[:space:]]+([0-9]+)$ ]]; then
            local didx=$((${BASH_REMATCH[1]}-1))
            if [ "$didx" -lt 0 ] || [ "$didx" -ge "$TOTAL_REMNANTS" ]; then
                echo "Invalid index. Choose 1..$TOTAL_REMNANTS"
                continue
            fi
            if [ "${RES_REMOVED[$didx]}" = "1" ]; then
                echo "Already deleted."
                continue
            fi
            echo "  ${RES_NAME[$didx]}  (${RES_SIZE[$didx]})"
            echo "  ${RES_PATH[$didx]}"
            printf "Delete this? Sent to Trash where possible. [y/N] "
            local confirm
            read -r confirm
            if [[ "$confirm" =~ ^[Yy]$ ]]; then
                if fDeleteResultEntry "$didx"; then
                    echo "Deleted. Freed so far this session: $(fHumanSize "$FREED_BYTES")"
                else
                    echo "Delete failed or refused by the safety check."
                fi
            else
                echo "Cancelled."
            fi
            continue
        fi

        if [[ "$choice" =~ ^[0-9]+$ ]]; then
            if [ "$choice" -ge 1 ] && [ "$choice" -le "$TOTAL_REMNANTS" ]; then
                local idx=$((choice-1))
                if [ "${RES_REMOVED[$idx]}" = "1" ]; then
                    echo "Already deleted."
                    continue
                fi
                local target="${RES_PATH[$idx]}"
                if fOpenPath "$target"; then
                    echo "Opened: $target"
                else
                    echo "Could not open a file manager for: $target"
                fi
            else
                echo "Invalid index. Choose 1..$TOTAL_REMNANTS"
            fi
        else
            echo "Unknown command. Use a number, 'd <num>', 'l', or 'q'."
        fi
    done
}

# Derive a concise library/root label from an absolute path
function fRootLabelFromPath() {
    local path="$1"
    local best=""
    local root
    for root in "${SCAN_ROOTS[@]}"; do
        [ -n "$root" ] || continue
        if [[ "$path" == "$root"* ]]; then
            if [ ${#root} -gt ${#best} ]; then
                best="$root"
            fi
        fi
    done

    if [ -z "$best" ]; then
        printf '%s' "Deep Scan | $(dirname "$path")"
        return
    fi

    local tag
    tag=$(basename "$best")
    [ -z "$tag" ] && tag="$best"
    printf '%s | %s' "$tag" "$best"
}

# Try known game-token matching against a path
function fGuessKnownGameFromPath() {
    local path="$1"
    local path_l
    path_l=$(printf '%s' "$path" | tr '[:upper:]' '[:lower:]')

    local k
    for k in "${!KNOWN_GAME_PATTERNS[@]}"; do
        local kl
        kl=$(printf '%s' "$k" | tr '[:upper:]' '[:lower:]')
        if [[ "$path_l" == *"$kl"* ]]; then
            printf '%s' "${KNOWN_GAME_PATTERNS[$k]}"
            return 0
        fi
    done
    return 1
}

# Deep scan: find additional Steam libraries not listed in libraryfolders.vdf
function fDeepScanExtraSteamLibraries() {
    [ "$FLAG_DEEP_SCAN" -eq 1 ] || return

    declare -A _seen_libs
    local lib
    for lib in "${LIBRARIES[@]}"; do
        local real
        real=$(readlink -f "$lib" 2>/dev/null)
        [ -n "$real" ] || real="$lib"
        _seen_libs[$real]=1
    done

    local root
    for root in "${SCAN_ROOTS[@]}"; do
        [ -d "$root" ] || continue
        fStatus "Deep scan (extra libraries): $root"
        while IFS= read -r -d $'\0' steamapps_dir; do
            local parent real_parent
            parent=$(dirname "$steamapps_dir")
            [ -d "$parent/steamapps" ] || continue
            real_parent=$(readlink -f "$parent" 2>/dev/null)
            [ -n "$real_parent" ] || real_parent="$parent"

            if [ -n "${_seen_libs[$real_parent]}" ]; then
                continue
            fi

            _seen_libs[$real_parent]=1
            LIBRARIES+=("$parent")
            [ -n "$DEBUG" ] && echo "[log] Deep scan discovered extra library: $parent"
            fScanLibrary "$parent"
        done < <(find "$root" -maxdepth "$SCAN_MAX_DEPTH" -type d -name steamapps -print0 2>/dev/null)
    done
}

# Deep scan: detect non-Steam/launcher leftovers via Wine/Proton-like prefixes outside steamapps
function fDeepScanNonSteamPrefixes() {
    [ "$FLAG_DEEP_SCAN" -eq 1 ] || return

    local root
    for root in "${SCAN_ROOTS[@]}"; do
        [ -d "$root" ] || continue
        fStatus "Deep scan (non-Steam prefixes): $root"

        local _pfx_count=0

        while IFS= read -r -d $'\0' pfx; do
            # Skip Steam-managed compatdata (already covered)
            [[ "$pfx" == *"/steamapps/compatdata/"*"/pfx" ]] && continue

            local prefix_root
            prefix_root=$(dirname "$pfx")
            [ -d "$prefix_root" ] || continue

            local kb h name known shortcut_guess label
            kb=$(du -s "$prefix_root" 2>/dev/null | cut -f1); kb=${kb:-0}
            h=$(fHumanSize "$kb")

            name=""
            shortcut_guess=$(fGuessFromShortcutMetaByPath "$prefix_root")
            [ -n "$shortcut_guess" ] && name="$shortcut_guess"

            if [ -z "$name" ]; then
                known=$(fGuessKnownGameFromPath "$prefix_root")
                [ -n "$known" ] && name="$known"
            fi

            if [ -z "$name" ]; then
                local base
                base=$(basename "$prefix_root")
                if [[ "$base" =~ ^[0-9]+$ ]]; then
                    base=$(basename "$(dirname "$prefix_root")")
                fi
                [ -n "$base" ] && name="$base"
            fi

            [ -z "$name" ] && name="$lUNKNOWN (non-Steam prefix)"

            label=$(fRootLabelFromPath "$prefix_root")
            fAddResult "$label" "nonsteam_game" "N/A" "$name" "$h" "$kb" "$prefix_root"

            _pfx_count=$((_pfx_count + 1))
            if [ $((_pfx_count % 25)) -eq 0 ]; then
                fStatus "Deep scan progress on $root: ${_pfx_count} prefix candidates processed"
            fi
        done < <(find "$root" -maxdepth "$SCAN_MAX_DEPTH" -type d -name pfx -print0 2>/dev/null)

        fStatus "Deep scan finished on $root: ${_pfx_count} prefix candidates processed"
    done
}

# Scan a single library for all remnant types
function fScanLibrary() {
    local lib="$1"
    local steamapps="$lib/steamapps"
    [ -d "$steamapps" ] || return

    # Human-readable label for this library
    local disk_label
    if [ "$(readlink -f "$lib" 2>/dev/null)" = "$(readlink -f "$STEAM_PATH" 2>/dev/null)" ] \
       || [ "$lib" = "$STEAM_PATH" ]; then
        disk_label="Internal SSD"
    else
        disk_label=$(basename "$lib")
    fi
    local lib_label="$disk_label | $steamapps"
    fStatus "Scanning library: $disk_label"

    local re_numeric='^[0-9]+$'

    # Build per-library installed AppID and installdir sets from this library's own
    # ACF manifests, as O(1)-lookup associative arrays. Checking the library's own
    # manifests is critical: compat data, shader cache, and workshop content are
    # orphaned the moment the game is no longer installed on THIS specific drive —
    # even if the same game is still installed on another library.
    local -A lib_appids_map lib_installdirs_map
    local _lib_confirmed=0
    for _lib_acf in "$steamapps"/appmanifest_*.acf; do
        [ -f "$_lib_acf" ] || continue
        local _lib_id _lib_dir
        _lib_id=$(grep -m1 '"appid"' "$_lib_acf" | grep -oP '"\d+"' | tail -1 | tr -d '"')
        _lib_dir=$(grep -m1 '"installdir"' "$_lib_acf" | sed 's/.*"installdir"[[:space:]]*"\(.*\)"/\1/')
        [ -n "$_lib_id" ] || continue
        # Detect zombie ACFs: manifest file exists but game files are gone and no active
        # download is in progress. Incomplete/interrupted uninstalls commonly leave the
        # ACF behind while removing the game files. Excluding the AppID from
        # lib_appids_map allows orphaned compatdata/shadercache to be detected.
        if [ -n "$_lib_dir" ] && [ ! -d "$steamapps/common/$_lib_dir" ] \
           && [ ! -d "$steamapps/downloading/$_lib_id" ]; then
            [ -n "$DEBUG" ] && echo "[log] Zombie ACF: AppID=$_lib_id installdir='$_lib_dir' (game files absent)"
            continue
        fi
        lib_appids_map[$_lib_id]=1
        [ -n "$_lib_dir" ] && lib_installdirs_map[$_lib_dir]=1
        _lib_confirmed=$((_lib_confirmed + 1))
    done
    [ -n "$DEBUG" ] && echo "[log] $disk_label: $_lib_confirmed ACF-confirmed installs locally"

    # -----------------------------------------------------------
    # 1. Orphaned compatdata  (Proton prefix, no installed game)
    # -----------------------------------------------------------
    if [ -d "$steamapps/compatdata" ]; then
        fStatus "  • Checking compatdata in $disk_label"
        for dir in "$steamapps/compatdata"/*/; do
            [ -d "$dir" ] || continue
            # Skip symlinks outright: Steam itself creates aliases like
            # steamapps/common/common -> steamapps/common (a self-referential
            # compatibility symlink), and `du -s` on a "path/" with a trailing
            # slash dereferences symlinks — so without this check a Steam-created
            # alias gets walked and reported as a multi-GB "orphan" of its own
            # parent directory. Real game/prefix/workshop directories are never
            # symlinks, so this never excludes anything genuine.
            [ -L "${dir%/}" ] && continue
            local appid
            appid=$(basename "$dir")
            [[ "$appid" =~ $re_numeric ]] || continue
            [ "$appid" -eq 0 ] 2>/dev/null && continue

            if [ -n "${lib_appids_map[$appid]}" ]; then
                continue   # ACF-confirmed real Steam install — not a remnant
            fi

            local kb h name
            kb=$(du -s "$dir" 2>/dev/null | cut -f1); kb=${kb:-0}
            h=$(fHumanSize "$kb")
            local launcher_name
            launcher_name=$(fIsThirdPartyLauncher "$appid")

            # No ACF manifest exists (non-Steam games/launchers never get one), but
            # if config.vdf's CompatToolMapping still has a compat tool assigned to
            # this exact AppID, Steam considers it active right now — not an orphan.
            # (shortcuts.vdf's own "appid" field is unreliable for this check: it
            # frequently does not match the compatdata folder name Steam actually
            # uses, a known Steam quirk — CompatToolMapping does match.)
            # Inspect the prefix contents up front — the result is used by BOTH the
            # still-in-use branch below and the orphan branch further down. For
            # non-Steam titles this is usually the ONLY place a real name exists
            # (no ACF manifest, and the Store API knows nothing about these AppIDs).
            local inspect="" status="" hint=""
            if [ -d "$dir/pfx" ]; then
                inspect=$(fInspectPrefix "$dir")
                status="${inspect%%|*}"
                hint="${inspect#*|}"
            fi

            if [ -n "${COMPAT_TOOL_APPIDS[$appid]}" ] && fIsNonSteamAppId "$appid"; then
                if [ -n "$launcher_name" ]; then
                    name="$launcher_name"
                else
                    name=$(fEnhancedGetGameName "$appid" "$dir")
                    if [[ "$name" == "$lUNKNOWN"* ]] && [ -n "$hint" ]; then
                        name="$hint $lSUMMARY_HINT"
                    fi
                fi
                fAddResult "$lib_label" "nonsteam_active" "$appid" "$name" "$h" "$kb" "$dir"
                continue
            fi

            if [ -n "$launcher_name" ] && [ -d "$dir/pfx" ]; then
                # This is a third-party launcher - scan for games inside
                local -a found_games
                while IFS= read -r game; do
                    [ -n "$game" ] && found_games+=("$game")
                done < <(fScanLauncherGames "$dir")

                if [ ${#found_games[@]} -gt 0 ]; then
                    # Games found - report as launcher with games
                    local games_list=$(IFS=,; echo "${found_games[*]}")
                    name="$launcher_name ($lGAMES_IN_PREFIX: $games_list)"
                else
                    # No games found in the launcher prefix
                    name="$launcher_name ($lLAUNCHER_PREFIX - no games found)"
                fi
            else
                # Not a known third-party launcher - use standard detection
                name=$(fEnhancedGetGameName "$appid" "$dir")
            fi

            # Look inside the prefix: this both names titles that appear in no other
            # source (game/publisher folders under the user's Documents/AppData) and
            # separates stock empty prefixes — which hold no saves and are therefore
            # safe to delete — from ones that still contain real user data.
            local prefix_type="compat_orphan"
            if [ -z "$launcher_name" ] && [ -n "$inspect" ]; then
                if [[ "$name" == "$lUNKNOWN"* ]] && [ -n "$hint" ]; then
                    name="$hint $lSUMMARY_HINT"
                fi

                case "$status" in
                    empty)
                        prefix_type="empty_prefix"
                        [[ "$name" == "$lUNKNOWN"* ]] && name="$lEMPTY_PREFIX (AppID: $appid)"
                        ;;
                    saves)
                        name="$name  $lHAS_SAVES"
                        ;;
                esac
            fi
            fAddResult "$lib_label" "$prefix_type" "$appid" "$name" "$h" "$kb" "$dir"
        done
    fi


    # -----------------------------------------------------------
    # 2. Orphaned shadercache
    # -----------------------------------------------------------
    if [ -d "$steamapps/shadercache" ]; then
        fStatus "  • Checking shadercache in $disk_label"
        local _shader_total _shader_idx
        _shader_total=$(find "$steamapps/shadercache" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l)
        _shader_total=${_shader_total:-0}
        _shader_idx=0

        for dir in "$steamapps/shadercache"/*/; do
            [ -d "$dir" ] || continue
            # Skip symlinks outright: Steam itself creates aliases like
            # steamapps/common/common -> steamapps/common (a self-referential
            # compatibility symlink), and `du -s` on a "path/" with a trailing
            # slash dereferences symlinks — so without this check a Steam-created
            # alias gets walked and reported as a multi-GB "orphan" of its own
            # parent directory. Real game/prefix/workshop directories are never
            # symlinks, so this never excludes anything genuine.
            [ -L "${dir%/}" ] && continue
            _shader_idx=$((_shader_idx + 1))
            if [ $((_shader_idx % 50)) -eq 0 ]; then
                fStatus "    - Shadercache progress in $disk_label: ${_shader_idx}/${_shader_total} directories checked"
            fi

            local appid
            appid=$(basename "$dir")
            [[ "$appid" =~ $re_numeric ]] || continue
            [ "$appid" -eq 0 ] 2>/dev/null && continue

            if [ -n "${lib_appids_map[$appid]}" ]; then
                continue   # ACF-confirmed real Steam install — not a remnant
            fi
            local kb h name
            kb=$(du -s "$dir" 2>/dev/null | cut -f1); kb=${kb:-0}
            h=$(fHumanSize "$kb")
            name=$(fEnhancedGetGameName "$appid" "$dir")
            if [ -n "${COMPAT_TOOL_APPIDS[$appid]}" ] && fIsNonSteamAppId "$appid"; then
                # Same active-non-Steam-game signal as compatdata: not an orphan.
                fAddResult "$lib_label" "nonsteam_active" "$appid" "$name (shader cache)" "$h" "$kb" "$dir"
            else
                fAddResult "$lib_label" "shader_orphan" "$appid" "$name" "$h" "$kb" "$dir"
            fi
        done

        fStatus "    - Shadercache complete in $disk_label: ${_shader_idx}/${_shader_total} directories checked"
    fi

    # -----------------------------------------------------------
    # 3. Orphaned common/ directories (game files with no manifest)
    # -----------------------------------------------------------
    if [ -d "$steamapps/common" ]; then
        fStatus "  • Checking common/ in $disk_label"
        for dir in "$steamapps/common"/*/; do
            [ -d "$dir" ] || continue
            # Skip symlinks outright: Steam itself creates aliases like
            # steamapps/common/common -> steamapps/common (a self-referential
            # compatibility symlink), and `du -s` on a "path/" with a trailing
            # slash dereferences symlinks — so without this check a Steam-created
            # alias gets walked and reported as a multi-GB "orphan" of its own
            # parent directory. Real game/prefix/workshop directories are never
            # symlinks, so this never excludes anything genuine.
            [ -L "${dir%/}" ] && continue
            local dirname
            dirname=$(basename "$dir")

            # Skip Valve infrastructure
            [[ "$dirname" =~ $INFRA_DIRS_RE ]] && continue

            if [ -z "${lib_installdirs_map[$dirname]}" ]; then
                local kb h
                kb=$(du -s "$dir" 2>/dev/null | cut -f1); kb=${kb:-0}
                h=$(fHumanSize "$kb")
                fAddResult "$lib_label" "common_orphan" "N/A" "(dir: $dirname)" "$h" "$kb" "$dir"
            fi
        done
    fi

    # -----------------------------------------------------------
    # 4. Orphaned workshop content
    # -----------------------------------------------------------
    if [ -d "$steamapps/workshop/content" ]; then
        fStatus "  • Checking workshop content in $disk_label"
        for dir in "$steamapps/workshop/content"/*/; do
            [ -d "$dir" ] || continue
            # Skip symlinks outright: Steam itself creates aliases like
            # steamapps/common/common -> steamapps/common (a self-referential
            # compatibility symlink), and `du -s` on a "path/" with a trailing
            # slash dereferences symlinks — so without this check a Steam-created
            # alias gets walked and reported as a multi-GB "orphan" of its own
            # parent directory. Real game/prefix/workshop directories are never
            # symlinks, so this never excludes anything genuine.
            [ -L "${dir%/}" ] && continue
            local appid
            appid=$(basename "$dir")
            [[ "$appid" =~ $re_numeric ]] || continue

            if [ -n "${lib_appids_map[$appid]}" ]; then
                continue   # ACF-confirmed real Steam install — not a remnant
            fi
            local kb h name
            kb=$(du -s "$dir" 2>/dev/null | cut -f1); kb=${kb:-0}
            h=$(fHumanSize "$kb")
            name=$(fEnhancedGetGameName "$appid" "$dir")
            if [ -n "${COMPAT_TOOL_APPIDS[$appid]}" ] && fIsNonSteamAppId "$appid"; then
                fAddResult "$lib_label" "nonsteam_active" "$appid" "$name (workshop content)" "$h" "$kb" "$dir"
            else
                fAddResult "$lib_label" "workshop_orphan" "$appid" "$name" "$h" "$kb" "$dir"
            fi
        done
    fi

    # -----------------------------------------------------------
    # 5. Partial downloads (downloading/APPID/ subdirs)
    # -----------------------------------------------------------
    if [ -d "$steamapps/downloading" ]; then
        fStatus "  • Checking partial downloads in $disk_label"
        for dir in "$steamapps/downloading"/*/; do
            [ -d "$dir" ] || continue
            # Skip symlinks outright: Steam itself creates aliases like
            # steamapps/common/common -> steamapps/common (a self-referential
            # compatibility symlink), and `du -s` on a "path/" with a trailing
            # slash dereferences symlinks — so without this check a Steam-created
            # alias gets walked and reported as a multi-GB "orphan" of its own
            # parent directory. Real game/prefix/workshop directories are never
            # symlinks, so this never excludes anything genuine.
            [ -L "${dir%/}" ] && continue
            local appid
            appid=$(basename "$dir")
            [[ "$appid" =~ $re_numeric ]] || continue

            local kb h name
            kb=$(du -s "$dir" 2>/dev/null | cut -f1); kb=${kb:-0}
            h=$(fHumanSize "$kb")
            name=$(fEnhancedGetGameName "$appid" "$dir")
            fAddResult "$lib_label" "partial_dl" "$appid" "$name" "$h" "$kb" "$dir"
        done
    fi

    # -----------------------------------------------------------
    # 6. Corrupt download chunks (corrupt/*_corrupt.chunk)
    #    Group by AppID prefix (filename: APPID_DEPOTID_HASH_corrupt.chunk)
    # -----------------------------------------------------------
    if [ -d "$steamapps/corrupt" ]; then
        fStatus "  • Checking corrupt chunks in $disk_label"
        declare -A _csizes _ccounts
        while IFS= read -r -d $'\0' chunkfile; do
            local fname chunk_appid fkb
            fname=$(basename "$chunkfile")
            chunk_appid=$(printf '%s' "$fname" | cut -d_ -f1)
            [[ "$chunk_appid" =~ $re_numeric ]] || continue
            fkb=$(du -s "$chunkfile" 2>/dev/null | cut -f1); fkb=${fkb:-0}
            _csizes[$chunk_appid]=$(( ${_csizes[$chunk_appid]:-0} + fkb ))
            _ccounts[$chunk_appid]=$(( ${_ccounts[$chunk_appid]:-0} + 1 ))
        done < <(find "$steamapps/corrupt" -maxdepth 1 -name "*_corrupt.chunk" -print0 2>/dev/null)

        for chunk_appid in "${!_csizes[@]}"; do
            local kb="${_csizes[$chunk_appid]}"
            local cnt="${_ccounts[$chunk_appid]}"
            local h name
            h=$(fHumanSize "$kb")
            name=$(fEnhancedGetGameName "$chunk_appid" "$steamapps/corrupt/")
            fAddResult "$lib_label" "corrupt_chunk" "$chunk_appid" \
                "$name ($cnt chunk(s))" "$h" "$kb" "$steamapps/corrupt/"
        done
        unset _csizes _ccounts
    fi
}

# Scan Steam's own rebuildable caches (not per-library — these live once under the
# main Steam install regardless of how many library drives are mounted):
#   - Mesa GPU shader cache (~/.cache/mesa_shader_cache*)      — rebuilds on next draw
#   - Steam's CEF browser cache (steamapps-adjacent config/htmlcache) — rebuilds
#   - Steam's icon/store appcache (appcache/)                  — rebuilds
#   - Steam client logs (logs/)                                — pure diagnostics
#   - Leftover proton_dist.tar archives inside installed Proton versions — the
#     archive is only the already-extracted install payload, kept around by Steam
#     without ever being cleaned up after the initial install.
function fScanSteamCacheJunk() {
    fStatus "Checking Steam/Mesa rebuildable caches"

    local kb h

    local mdir
    for mdir in "$HOME/.cache/mesa_shader_cache" "$HOME/.cache/mesa_shader_cache_db"; do
        [ -d "$mdir" ] || continue
        kb=$(du -s "$mdir" 2>/dev/null | cut -f1); kb=${kb:-0}
        [ "$kb" -eq 0 ] && continue
        h=$(fHumanSize "$kb")
        fAddResult "Mesa Cache | $HOME/.cache" "mesa_cache" "N/A" "$(basename "$mdir")" "$h" "$kb" "$mdir"
    done

    local hcache="$STEAM_PATH/config/htmlcache"
    if [ -d "$hcache" ]; then
        kb=$(du -s "$hcache" 2>/dev/null | cut -f1); kb=${kb:-0}
        if [ "$kb" -gt 0 ]; then
            h=$(fHumanSize "$kb")
            fAddResult "Internal SSD | $STEAM_PATH" "steam_htmlcache" "N/A" "Steam browser cache" "$h" "$kb" "$hcache"
        fi
    fi

    local acache="$STEAM_PATH/appcache"
    if [ -d "$acache" ]; then
        kb=$(du -s "$acache" 2>/dev/null | cut -f1); kb=${kb:-0}
        if [ "$kb" -gt 0 ]; then
            h=$(fHumanSize "$kb")
            fAddResult "Internal SSD | $STEAM_PATH" "steam_appcache" "N/A" "Steam icon/store cache" "$h" "$kb" "$acache"
        fi
    fi

    local ldir="$STEAM_PATH/logs"
    if [ -d "$ldir" ]; then
        kb=$(du -s "$ldir" 2>/dev/null | cut -f1); kb=${kb:-0}
        if [ "$kb" -gt 0 ]; then
            h=$(fHumanSize "$kb")
            fAddResult "Internal SSD | $STEAM_PATH" "steam_logs" "N/A" "Steam client logs" "$h" "$kb" "$ldir"
        fi
    fi

    local lib
    for lib in "${LIBRARIES[@]}"; do
        while IFS= read -r -d $'\0' tarball; do
            kb=$(du -s "$tarball" 2>/dev/null | cut -f1); kb=${kb:-0}
            [ "$kb" -eq 0 ] && continue
            h=$(fHumanSize "$kb")
            local proton_name
            proton_name=$(basename "$(dirname "$tarball")")
            local lib_label
            if [ "$(readlink -f "$lib" 2>/dev/null)" = "$(readlink -f "$STEAM_PATH" 2>/dev/null)" ]; then
                lib_label="Internal SSD | $lib/steamapps"
            else
                lib_label="$(basename "$lib") | $lib/steamapps"
            fi
            fAddResult "$lib_label" "proton_dist_tar" "N/A" "$proton_name (leftover install archive)" "$h" "$kb" "$tarball"
        done < <(find "$lib/steamapps/common" -maxdepth 2 -iname "proton_dist.tar" -print0 2>/dev/null)
    done
}

# Print formatted report to terminal (coloured) and write plain-text copy to file
function fPrintResults() {
    local scan_time
    scan_time=$(date '+%Y-%m-%d %H:%M:%S')
    local lib_count="${#LIBRARIES[@]}"
    local total_human
    total_human=$(fHumanSize "$TOTAL_BYTES")

    local BORDER="════════════════════════════════════════════════════════════════════════════════"
    local SEP="────────────────────────────────────────────────────────────────────────────────"

    # Column widths
    local W_TYPE=16 W_SAFETY=9 W_APPID=12 W_NAME=32 W_SIZE=9

    # Helper: write a line to both stdout (colored) and report file (plain)
    # fLine <plain-text> [<coloured-text>]
    fLine() {
        printf '%s\n' "$1" >> "$REPORT_TMP"
        if [ -n "$2" ]; then
            printf '%b\n' "$2"
        else
            printf '%s\n' "$1"
        fi
    }

    # ---- Header ----
    fLine "$BORDER" "${C_BOLD}${C_CYAN}$BORDER${C_RESET}"
    fLine "  $lTITLE_REPORT" "  ${C_BOLD}${C_CYAN}$lTITLE_REPORT${C_RESET}"
    fLine "  $lSCANNED $scan_time | $lLIBRARIES_LABEL $lib_count | $lTOTAL_FOUND $TOTAL_REMNANTS" \
          "  $lSCANNED $scan_time | $lLIBRARIES_LABEL $lib_count | ${C_BOLD}$lTOTAL_FOUND $TOTAL_REMNANTS${C_RESET}"
    fLine "$BORDER" "${C_BOLD}${C_CYAN}$BORDER${C_RESET}"
    fLine ""

    # ---- Games not currently installed (summary) ----
    fBuildNotInstalledSummary
    if [ "${#NI_NAME[@]}" -gt 0 ]; then
        fLine "GAMES NOT CURRENTLY INSTALLED — leftover data found" "${C_BOLD}${C_YELLOW}GAMES NOT CURRENTLY INSTALLED${C_RESET} — leftover data found"
        local ni_sortfile="$TMPDIR_SGF/ni_sort.tsv"
        : > "$ni_sortfile"
        local ni_i
        for (( ni_i=0; ni_i<${#NI_NAME[@]}; ni_i++ )); do
            printf '%s\t%s\n' "${NI_KB[$ni_i]}" "$ni_i" >> "$ni_sortfile"
        done
        local W_NIN=38 W_NIT=28
        local ni_hdr
        ni_hdr=$(printf "  %-${W_NIN}s │ %-${W_NIT}s │ %s" "GAME" "LEFTOVER DATA" "SIZE")
        fLine "$ni_hdr" "${C_DIM}$ni_hdr${C_RESET}"
        while IFS=$'\t' read -r _ni_kb _ni_i; do
            local nname="${NI_NAME[$_ni_i]}"
            local ntypes="${NI_TYPES[$_ni_i]}"
            local nsize
            nsize=$(fHumanSize "$_ni_kb")
            [ ${#nname} -gt $W_NIN ] && nname="${nname:0:$((W_NIN-3))}..."
            [ ${#ntypes} -gt $W_NIT ] && ntypes="${ntypes:0:$((W_NIT-3))}..."
            local ni_row
            ni_row=$(printf "  %-${W_NIN}s │ %-${W_NIT}s │ %s" "$nname" "$ntypes" "$nsize")
            fLine "$ni_row" "${C_DIM}$ni_row${C_RESET}"
        done < <(sort -t$'\t' -k1,1 -rn "$ni_sortfile")
        fLine ""
        fLine "$SEP" "${C_DIM}$SEP${C_RESET}"
        fLine ""
    fi

    if [ "$TOTAL_REMNANTS" -eq 0 ]; then
        fLine "  $lNO_REMNANTS" "  ${C_GREEN}$lNO_REMNANTS${C_RESET}"
        fLine ""
    else
        local prev_lib=""
        local col_hdr
        col_hdr=$(printf "  %-${W_TYPE}s │ %-${W_SAFETY}s │ %-${W_APPID}s │ %-${W_NAME}s │ %-${W_SIZE}s │ %s" \
            "$lTYPE" "SAFETY" "$lAPPID" "$lLIB_HEADER" "$lSIZE" "$lPATH")
        local col_sep
        col_sep=$(printf "  %s┼%s┼%s┼%s┼%s┼%s" \
            "$(printf '─%.0s' $(seq 1 $((W_TYPE+1))))" \
            "$(printf '─%.0s' $(seq 1 $((W_SAFETY+2))))" \
            "$(printf '─%.0s' $(seq 1 $((W_APPID+2))))" \
            "$(printf '─%.0s' $(seq 1 $((W_NAME+2))))" \
            "$(printf '─%.0s' $(seq 1 $((W_SIZE+2))))" \
            "$(printf '─%.0s' $(seq 1 20))")

        # ---- Group every remnant under the game it belongs to ----
        # A single title usually leaves several traces behind (Proton prefix + shader
        # cache + leftover game folder, often on different drives). Listing them by
        # library scattered those across the report; grouping by title puts a game's
        # whole footprint together with a combined size, which is what you actually
        # decide on. Groups are ordered biggest-first.
        local grp_file="$TMPDIR_SGF/groups.tsv"
        : > "$grp_file"
        declare -A _g_bytes _g_count _g_label _g_idxs
        local _gk
        for (( idx=0; idx < TOTAL_REMNANTS; idx++ )); do
            _gk=$(fGroupKey "${RES_NAME[$idx]}")
            [ -z "$_gk" ] && _gk="(unnamed)"
            _g_bytes[$_gk]=$(( ${_g_bytes[$_gk]:-0} + RES_BYTES[idx] ))
            _g_count[$_gk]=$(( ${_g_count[$_gk]:-0} + 1 ))
            _g_idxs[$_gk]="${_g_idxs[$_gk]} $idx"
            _g_label[$_gk]=$(fBetterLabel "${_g_label[$_gk]}" "$(fBaseName "${RES_NAME[$idx]}")")
        done
        for _gk in "${!_g_bytes[@]}"; do
            printf '%s\t%s\n' "${_g_bytes[$_gk]}" "$_gk" >> "$grp_file"
        done

        local _gsize _gname
        while IFS=$'\t' read -r _gsize _gk; do
            [ -n "$_gk" ] || continue
            _gname="${_g_label[$_gk]}"
            [ -z "$_gname" ] && _gname="$_gk"
            fLine ""
            local ghdr
            ghdr=$(printf "[%s]  —  %s item(s), %s" "$_gname" "${_g_count[$_gk]}" "$(fHumanSize "$_gsize")")
            fLine "$ghdr" "${C_BOLD}${C_CYAN}${ghdr}${C_RESET}"
            fLine "$col_hdr" "${C_DIM}$col_hdr${C_RESET}"
            fLine "$col_sep"

        for idx in ${_g_idxs[$_gk]}; do
            local rtype="${RES_TYPE[$idx]}"
            local rsafety="${TYPE_SAFETY[$rtype]:-unknown}"
            local rappid="${RES_APPID[$idx]}"
            local rsize="${RES_SIZE[$idx]}"
            local rpath="${RES_PATH[$idx]}"
            local clr="${TYPE_CLR[$rtype]:-$C_RESET}"

            # The game name is the group heading now, so this column carries the
            # drive instead — a game's traces often span several libraries.
            local rname="${RES_LIBRARY[$idx]%%|*}"
            rname=$(fTrim "$rname")
            if [ ${#rname} -gt $W_NAME ]; then
                rname="${rname:0:$((W_NAME-3))}..."
            fi

            local plain_row
            plain_row=$(printf "  %-${W_TYPE}s │ %-${W_SAFETY}s │ %-${W_APPID}s │ %-${W_NAME}s │ %-${W_SIZE}s │ %s" \
                "$rtype" "$rsafety" "$rappid" "$rname" "$rsize" "$rpath")
            local color_row
            color_row=$(printf "  ${clr}%-${W_TYPE}s${C_RESET} │ %-${W_SAFETY}s │ %-${W_APPID}s │ %-${W_NAME}s │ ${C_BOLD}%-${W_SIZE}s${C_RESET} │ ${C_DIM}%s${C_RESET}" \
                "$rtype" "$rsafety" "$rappid" "$rname" "$rsize" "$rpath")

            fLine "$plain_row" "$color_row"
        done
        done < <(sort -t$'\t' -k1,1 -rn "$grp_file")

        unset _g_bytes _g_count _g_label _g_idxs
        fLine ""
    fi

    # ---- Footer ----
    fLine "$SEP" "${C_BOLD}$SEP${C_RESET}"
    fLine "$lTOTAL_FOUND $TOTAL_REMNANTS" "${C_BOLD}$lTOTAL_FOUND ${C_CYAN}$TOTAL_REMNANTS${C_RESET}"
    fLine "$lTOTAL_SPACE $total_human"    "${C_BOLD}$lTOTAL_SPACE ${C_GREEN}$total_human${C_RESET}"

    # Breakdown by safety category — quick at-a-glance answer to "how much of this
    # can I just delete" vs "how much needs a human decision first".
    if [ "$TOTAL_REMNANTS" -gt 0 ]; then
        local -A _cat_count _cat_kb
        local _ci
        for (( _ci=0; _ci<TOTAL_REMNANTS; _ci++ )); do
            local _cs="${TYPE_SAFETY[${RES_TYPE[$_ci]}]:-unknown}"
            _cat_count[$_cs]=$(( ${_cat_count[$_cs]:-0} + 1 ))
            _cat_kb[$_cs]=$(( ${_cat_kb[$_cs]:-0} + RES_BYTES[_ci] ))
        done
        local _cat _cat_line=""
        for _cat in safe caution verify info; do
            [ -n "${_cat_count[$_cat]}" ] || continue
            _cat_line+="  ${_cat}: ${_cat_count[$_cat]} ($(fHumanSize "${_cat_kb[$_cat]}"))"
        done
        [ -n "$_cat_line" ] && fLine "By category:$_cat_line" "${C_DIM}By category:$_cat_line${C_RESET}"
        unset _cat_count _cat_kb

        # ---- Space analysis: where the waste actually is ----
        # Same fBuildAnalysis() the GUI's Analysis dialog uses, so the saved report
        # and the on-screen breakdown can never disagree.
        local _a_sect _a_label _a_items _a_size _a_share _a_prev="" _a_row
        while IFS=$'\t' read -r _ _a_sect _a_label _a_items _a_size _a_share; do
            [ -n "$_a_sect" ] || continue
            if [ "$_a_sect" != "$_a_prev" ]; then
                fLine ""
                fLine "  ── $_a_sect ──" "  ${C_BOLD}── $_a_sect ──${C_RESET}"
                _a_prev="$_a_sect"
            fi
            local _a_plain="${_a_label##*[![:alnum:]]}"
            [ -z "$_a_plain" ] && _a_plain="$_a_label"
            case "$_a_label" in
                [A-Za-z0-9]*) _a_plain="$_a_label" ;;
                *) _a_plain="${_a_label#"${_a_label%%[A-Za-z0-9]*}"}" ;;
            esac
            _a_row=$(printf "    %-34s %5s item(s)  %10s  %5s" \
                "$_a_plain" "$_a_items" "$_a_size" "$_a_share")
            fLine "$_a_row" "${C_DIM}${_a_row}${C_RESET}"
        done < <(fBuildAnalysis)
        fLine ""
    fi

    [ "$FREED_BYTES" -gt 0 ] && fLine "Freed this session: $(fHumanSize "$FREED_BYTES")" "${C_BOLD}${C_GREEN}Freed this session: $(fHumanSize "$FREED_BYTES")${C_RESET}"
    fLine "$lREPORT_SAVED $REPORT_FILE"   "${C_DIM}$lREPORT_SAVED $REPORT_FILE${C_RESET}"
    fLine "$BORDER" "${C_BOLD}${C_CYAN}$BORDER${C_RESET}"

    # Save plain-text report next to the script
    cp "$REPORT_TMP" "$REPORT_FILE" 2>/dev/null
}

# Interactive zenity GUI: shows all remnants grouped by library with Location column
# and lets the user open any entry's directory. Also includes a dedicated button to 
# open the HTML analysis report.
# Escape text that gets interpolated into a zenity --text string. Those are parsed
# as Pango markup (that's what lets the header use <b>), so a stray & or < in a
# path or game name would otherwise make the whole dialog render as raw markup or
# fail to display at all.
# True when an AppID belongs to a non-Steam shortcut rather than a real Steam title.
# Steam derives shortcut AppIDs as (crc32(exe+name) | 0x80000000), so every non-Steam
# entry lands at or above 2147483648, while Valve's own AppIDs are far below it.
# This matters because CompatToolMapping entries SURVIVE uninstalling a game: without
# this range check, a real Steam game that was removed but still had a Proton tool
# assigned looked "active" and its genuinely orphaned prefix was never reported.
function fIsNonSteamAppId() {
    local appid="$1"
    [[ "$appid" =~ ^[0-9]+$ ]] || return 1
    [ "$appid" -ge 2147483648 ] 2>/dev/null
}

function fPangoEscape() {
    local s="$1"
    s="${s//&/&amp;}"
    s="${s//</&lt;}"
    s="${s//>/&gt;}"
    printf '%s' "$s"
}

# Open a path in the desktop file manager. Tries xdg-open first, then the file
# managers commonly present on SteamOS/KDE, and reports whether anything worked so
# the caller can tell the user instead of failing silently.
function fOpenPath() {
    local target="$1"
    [ -n "$target" ] || return 1
    # Directories open directly; a file opens its containing folder.
    local dir="$target"
    [ -d "$dir" ] || dir=$(dirname "$dir")
    [ -d "$dir" ] || return 1

    local opener
    for opener in xdg-open dolphin nautilus thunar pcmanfm nemo; do
        if command -v "$opener" >/dev/null 2>&1; then
            setsid "$opener" "$dir" >/dev/null 2>&1 &
            return 0
        fi
    done
    return 1
}

# Strip leading/trailing whitespace (inner spaces are preserved, so drive labels
# like "Internal SSD" survive intact).
function fTrim() {
    local s="$1"
    s="${s#"${s%%[![:space:]]*}"}"
    s="${s%"${s##*[![:space:]]}"}"
    printf '%s' "$s"
}

# Reduce a result's display name to the underlying title, so every remnant belonging
# to the same game collapses onto one grouping key. The scan appends annotations to
# names ("(shader cache)", "(from prefix)", "[contains save data]", "(3 chunk(s))")
# and common/ entries arrive as "(dir: Foo)" — without stripping those, one game's
# prefix, shader cache and game folder would each look like a different title.
function fBaseName() {
    local n="$1"

    # common_orphan rows are labelled "(dir: <installdir>)"
    if [[ "$n" == "(dir: "*")" ]]; then
        n="${n#(dir: }"
        n="${n%)}"
    fi

    # The replacement patterns MUST be quoted. Unquoted, bash treats them as globs,
    # and "[contains save data]" is then a bracket class matching any one of those
    # letters — which silently chewed characters out of unrelated names
    # ("Palworld (3 chunk(s))" became "Palworld (3hunk(s))").
    n="${n//" (shader cache)"/}"
    n="${n//" (workshop content)"/}"
    [ -n "$lSUMMARY_HINT" ] && n="${n//" $lSUMMARY_HINT"/}"
    [ -n "$lHAS_SAVES" ]    && n="${n//" $lHAS_SAVES"/}"

    # "Ubisoft Connect (games in: X, Y)" / "(Launcher Prefix - no games found)" -> "Ubisoft Connect"
    case "$n" in
        *" ($lGAMES_IN_PREFIX: "*)   n="${n%% ($lGAMES_IN_PREFIX: *}" ;;
        *" ($lLAUNCHER_PREFIX"*)     n="${n%% ($lLAUNCHER_PREFIX*}" ;;
    esac

    # "Name (3 chunk(s))" -> "Name"
    if [[ "$n" =~ ^(.*)\ \([0-9]+\ chunk\(s\)\)$ ]]; then
        n="${BASH_REMATCH[1]}"
    fi

    n="${n//  / }"
    fTrim "$n"
}

# Grouping key: case-insensitive base name, so "Assassin's Creed Odyssey" and
# "Assassin's Creed Odyssey (shader cache)" land in the same bucket.
function fGroupKey() {
    local b
    b=$(fBaseName "$1")
    b="${b,,}"
    # steamapps/common/ folders use the installdir ("FarCry5") while the store name
    # is "Far Cry 5"; collapsing spacing and punctuation groups those together.
    b="${b//[^a-z0-9]/}"
    printf '%s' "$b"
}

# Pick the friendlier of two labels for the same group: prefer the one that reads
# like a title (has spaces) over a run-together installdir, then the longer one.
function fBetterLabel() {
    local a="$1" b="$2"
    [ -z "$a" ] && { printf '%s' "$b"; return; }
    [ -z "$b" ] && { printf '%s' "$a"; return; }
    local sa="${a//[^ ]/}" sb="${b//[^ ]/}"
    if [ "${#sb}" -gt "${#sa}" ]; then printf '%s' "$b"
    elif [ "${#sa}" -gt "${#sb}" ]; then printf '%s' "$a"
    elif [ "${#b}" -gt "${#a}" ]; then printf '%s' "$b"
    else printf '%s' "$a"; fi
}

# Return the value after $1 in the remaining arguments, wrapping around to the
# first. Used by the inline filter buttons so each tap advances one step.
function fCycleValue() {
    local cur="$1"; shift
    local -a vals=("$@")
    local n="${#vals[@]}"
    [ "$n" -eq 0 ] && { printf 'all'; return; }
    local i
    for (( i=0; i<n; i++ )); do
        if [ "${vals[$i]}" = "$cur" ]; then
            printf '%s' "${vals[$(( (i+1) % n ))]}"
            return
        fi
    done
    printf '%s' "${vals[0]}"
}

# Prefix used for a group-header row's placeholder path. Real paths always start
# with "/", so this can never collide with one — checking a header row is
# therefore harmless: it never resolves to an entry in PATH_TO_IDX.
GUI_GROUP_HEADER_MARK="##GROUP_HEADER##"

# --- GUI filter state (applies to the interactive list only, never to the report) ---
GUI_F_SAFETY="all"
GUI_F_TYPE="all"
GUI_F_DRIVE="all"
GUI_F_TEXT=""

# True when a row passes the current GUI filters.
function fRowPassesFilter() {
    local idx="$1"
    local rtype="${RES_TYPE[$idx]}"

    [ "$GUI_F_TYPE" != "all" ] && [ "$GUI_F_TYPE" != "$rtype" ] && return 1

    if [ "$GUI_F_SAFETY" != "all" ]; then
        [ "${TYPE_SAFETY[$rtype]:-unknown}" != "$GUI_F_SAFETY" ] && return 1
    fi

    if [ "$GUI_F_DRIVE" != "all" ]; then
        local lib="${RES_LIBRARY[$idx]%%|*}"
        lib="${lib%"${lib##*[![:space:]]}"}"
        [ "$lib" != "$GUI_F_DRIVE" ] && return 1
    fi

    if [ -n "$GUI_F_TEXT" ]; then
        local hay="${RES_NAME[$idx]} ${RES_PATH[$idx]} ${RES_APPID[$idx]}"
        [[ "${hay,,}" == *"${GUI_F_TEXT,,}"* ]] || return 1
    fi
    return 0
}


# Build a breakdown of where the wasted space actually is and print it as TSV rows
# (section, label, items, size, share-of-total). Used by both the GUI analysis
# dialog and the text report, so the two can never disagree.
function fBuildAnalysis() {
    local total=0 i
    for (( i=0; i < TOTAL_REMNANTS; i++ )); do
        [ "${RES_REMOVED[$i]}" = "1" ] && continue
        total=$(( total + RES_BYTES[i] ))
    done
    [ "$total" -le 0 ] && total=1

    local -A t_b t_c l_b l_c s_b s_c g_b g_c g_l
    local k lib
    for (( i=0; i < TOTAL_REMNANTS; i++ )); do
        [ "${RES_REMOVED[$i]}" = "1" ] && continue
        local ty="${RES_TYPE[$i]}"
        local sf="${TYPE_SAFETY[$ty]:-unknown}"
        lib="${RES_LIBRARY[$i]%%|*}"; lib=$(fTrim "$lib")
        [ -z "$lib" ] && lib="?"
        t_b[$ty]=$(( ${t_b[$ty]:-0} + RES_BYTES[i] )); t_c[$ty]=$(( ${t_c[$ty]:-0} + 1 ))
        l_b[$lib]=$(( ${l_b[$lib]:-0} + RES_BYTES[i] )); l_c[$lib]=$(( ${l_c[$lib]:-0} + 1 ))
        s_b[$sf]=$(( ${s_b[$sf]:-0} + RES_BYTES[i] )); s_c[$sf]=$(( ${s_c[$sf]:-0} + 1 ))
        k=$(fGroupKey "${RES_NAME[$i]}"); [ -z "$k" ] && k="(unnamed)"
        g_b[$k]=$(( ${g_b[$k]:-0} + RES_BYTES[i] )); g_c[$k]=$(( ${g_c[$k]:-0} + 1 ))
        g_l[$k]=$(fBetterLabel "${g_l[$k]}" "$(fBaseName "${RES_NAME[$i]}")")
    done

    # emit <sort-bytes>\t<section>\t<label>\t<items>\t<size>\t<share>
    local pct
    for k in "${!t_b[@]}"; do
        pct=$(( t_b[$k] * 100 / total ))
        printf '%s\t%s\t%s\t%s\t%s\t%s%%\n' "${t_b[$k]}" "BY TYPE" \
            "${TYPE_LABEL[$k]:-$k}" "${t_c[$k]}" "$(fHumanSize "${t_b[$k]}")" "$pct"
    done | sort -t$'\t' -k1,1nr
    for k in "${!l_b[@]}"; do
        pct=$(( l_b[$k] * 100 / total ))
        printf '%s\t%s\t%s\t%s\t%s\t%s%%\n' "${l_b[$k]}" "BY LOCATION" \
            "$k" "${l_c[$k]}" "$(fHumanSize "${l_b[$k]}")" "$pct"
    done | sort -t$'\t' -k1,1nr
    for k in safe caution verify info unknown; do
        [ -n "${s_b[$k]}" ] || continue
        pct=$(( s_b[$k] * 100 / total ))
        printf '%s\t%s\t%s\t%s\t%s\t%s%%\n' "${s_b[$k]}" "BY SAFETY" \
            "${SAFETY_BADGE[$k]:-$k}" "${s_c[$k]}" "$(fHumanSize "${s_b[$k]}")" "$pct"
    done
    for k in "${!g_b[@]}"; do
        pct=$(( g_b[$k] * 100 / total ))
        printf '%s\t%s\t%s\t%s\t%s\t%s%%\n' "${g_b[$k]}" "TOP CONSUMERS" \
            "${g_l[$k]:-$k}" "${g_c[$k]}" "$(fHumanSize "${g_b[$k]}")" "$pct"
    done | sort -t$'\t' -k1,1nr | head -15
}

# Analysis dialog: where the wasted space actually lives.
function fShowAnalysisDialog() {
    local -a rows=()
    local sortb sect label items size share prev=""
    while IFS=$'\t' read -r sortb sect label items size share; do
        [ -n "$sect" ] || continue
        if [ "$sect" != "$prev" ]; then
            rows+=( "── $sect ──" "" "" "" )
            prev="$sect"
        fi
        rows+=( "$label" "$items" "$size" "$share" )
    done < <(fBuildAnalysis)

    if [ "${#rows[@]}" -eq 0 ]; then
        zenity --modal --info --no-markup --title="$lANALYSIS_TITLE" --text="$lNO_REMNANTS" --width=320 2>/dev/null
        return
    fi

    local total_h
    total_h=$(fHumanSize "$TOTAL_BYTES")
    zenity --modal --list --title="$lANALYSIS_TITLE" \
        --text="<b>$lANALYSIS_HEADER</b>   —   total $total_h across $TOTAL_REMNANTS item(s)" \
        --width=720 --height=640 \
        --column="$lANALYSIS_CAT" --column="Items" --column="$lSIZE" --column="Share" \
        --ok-label="$lBACK" --cancel-label="Close" \
        "${rows[@]}" >/dev/null 2>&1
}


# Detect whether PyGObject/GTK3 is usable. Checked once at startup; if it fails for
# any reason (not installed, broken install, no display) the script transparently
# falls back to fShowGUI_Zenity, which is fully self-contained and always works
# whenever zenity itself does.
GTK_LIST_AVAILABLE=0
function fCheckGtkAvailable() {
    [ "$PYTHON_AVAILABLE" -eq 1 ] || return
    python3 -c "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk" \
        >/dev/null 2>&1 && GTK_LIST_AVAILABLE=1
    [ -n "$DEBUG" ] && echo "[log] GTK3 list UI available: $GTK_LIST_AVAILABLE"
}

# Interactive view backed by the real Gtk.TreeStore list (see fSetupGtkListHelper).
# Mirrors fShowGUI_Zenity's action flow (open / delete / analysis / HTML report) but
# delegates all grouping, sorting, checkbox propagation, and filtering to the GTK
# widget itself, since it does all of that correctly and natively.
function fShowGUI_GTK() {
    if [ "$TOTAL_REMNANTS" -eq 0 ]; then
        [ "$ZENITY_AVAILABLE" -eq 1 ] && zenity --modal --info --no-markup --title="$lTITLE" \
            --text="$lDONE\n\n$lNO_REMNANTS" --width=380 --height=100 2>/dev/null
        return
    fi

    while true; do
        : > "$GTK_ROWS_TSV"
        declare -A PATH_TO_IDX
        local idx live_count=0 reclaimable_bytes=0 nonsteam_count=0
        for (( idx=0; idx < TOTAL_REMNANTS; idx++ )); do
            [ "${RES_REMOVED[$idx]}" = "1" ] && continue
            local rtype="${RES_TYPE[$idx]}"
            local rsafety="${TYPE_SAFETY[$rtype]:-unknown}"
            [ "$rtype" = "nonsteam_active" ] && nonsteam_count=$((nonsteam_count + 1))
            [ "$rsafety" != "info" ] && reclaimable_bytes=$((reclaimable_bytes + RES_BYTES[idx]))

            local gk gl lib
            gk=$(fGroupKey "${RES_NAME[$idx]}"); [ -z "$gk" ] && gk="(unnamed)"
            gl=$(fBaseName "${RES_NAME[$idx]}"); [ -z "$gl" ] && gl="$lUNKNOWN"
            lib="${RES_LIBRARY[$idx]%%|*}"; lib=$(fTrim "$lib")

            printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
                "$gk" "$gl" "${TYPE_LABEL[$rtype]:-$rtype}" "${SAFETY_BADGE[$rsafety]:-$rsafety}" \
                "${RES_BYTES[$idx]}" "${RES_SIZE[$idx]}" "$lib" "${RES_PATH[$idx]}" >> "$GTK_ROWS_TSV"
            PATH_TO_IDX["${RES_PATH[$idx]}"]=$idx
            live_count=$((live_count + 1))
        done

        if [ "$live_count" -eq 0 ]; then
            unset PATH_TO_IDX
            [ "$ZENITY_AVAILABLE" -eq 1 ] && zenity --modal --info --no-markup --title="$lTITLE" \
                --text="$lDONE\n\n$lNO_REMNANTS" --width=380 --height=100 2>/dev/null
            break
        fi

        local subtitle
        subtitle="<b>$live_count</b> items total · <b>$(fHumanSize "$reclaimable_bytes")</b> reclaimable"
        [ "$nonsteam_count" -gt 0 ] && subtitle+="  ·  $lNONSTEAM_FOUND <b>$nonsteam_count</b>"
        [ "$FREED_BYTES" -gt 0 ] && subtitle+="  ·  $lFREED_LABEL <b>$(fHumanSize "$FREED_BYTES")</b>"

        : > "$GTK_ACTION_OUT"
        python3 "$GTKLISTPY" "$GTK_ROWS_TSV" "$GTK_ACTION_OUT" "$lTITLE" "$subtitle" 2>/dev/null

        local action=""
        local -a out_paths=()
        if [ -s "$GTK_ACTION_OUT" ]; then
            local _first=1 _line
            while IFS= read -r _line; do
                if [ "$_first" -eq 1 ]; then action="$_line"; _first=0
                else [ -n "$_line" ] && out_paths+=("$_line"); fi
            done < "$GTK_ACTION_OUT"
        fi
        [ -n "$DEBUG" ] && echo "[log] gtk action=$action paths=${#out_paths[@]}"

        if [ -z "$action" ] || [ "$action" = "CANCEL" ]; then
            unset PATH_TO_IDX
            break
        fi

        if [ "$action" = "ANALYSIS" ]; then
            unset PATH_TO_IDX
            fShowAnalysisDialog
            continue
        fi
        if [ "$action" = "HTML" ]; then
            unset PATH_TO_IDX
            fShowHTMLReport
            continue
        fi

        local -a sel_idxs=()
        local p i
        for p in "${out_paths[@]}"; do
            i="${PATH_TO_IDX[$p]}"
            [ -n "$i" ] && sel_idxs+=("$i")
        done
        unset PATH_TO_IDX

        [ "${#sel_idxs[@]}" -eq 0 ] && continue

        if [ "$action" = "OPEN" ]; then
            local failed_paths=""
            for i in "${sel_idxs[@]}"; do
                fOpenPath "${RES_PATH[$i]}" || failed_paths+="\n$(fPangoEscape "${RES_PATH[$i]}")"
            done
            [ -n "$failed_paths" ] && [ "$ZENITY_AVAILABLE" -eq 1 ] && zenity --modal --error \
                --title="$lTITLE" --text="$lOPEN_FAILED$failed_paths" --width=480 2>/dev/null
            continue
        fi

        if [ "$action" = "DELETE" ]; then
            local sel_kb=0
            for i in "${sel_idxs[@]}"; do sel_kb=$((sel_kb + RES_BYTES[i])); done

            local preview="" shown=0
            for i in "${sel_idxs[@]}"; do
                if [ "$shown" -lt 8 ]; then
                    preview+="   • $(fPangoEscape "${RES_NAME[$i]}")  <i>(${RES_SIZE[$i]})</i>\n"
                    shown=$((shown + 1))
                fi
            done
            [ "${#sel_idxs[@]}" -gt 8 ] && preview+="   • …and $(( ${#sel_idxs[@]} - 8 )) more\n"

            # Deletion requires an explicit positive confirmation. Default to refused
            # (proceed=1) rather than allowed, so that if zenity is ever unavailable
            # here (GTK list present but zenity missing — unlikely on SteamOS since
            # both ship together, but not guaranteed) the DELETE action is silently
            # dropped instead of running with no confirmation step at all.
            local proceed=1
            if [ "$ZENITY_AVAILABLE" -eq 1 ]; then
                local confirm_text
                confirm_text="Delete <b>${#sel_idxs[@]}</b> item(s) and free <b>$(fHumanSize "$sel_kb")</b>?\n\n${preview}\n"
                confirm_text+="They are moved to the Trash where possible, so this can be undone."
                zenity --modal --question --title="$lDELETE_CONFIRM_TITLE" --text="$confirm_text" \
                    --ok-label="$lDELETE_SELECTED" --cancel-label="$lBACK" --width=470 2>/dev/null
                proceed=$?
            else
                echo "[WARN] zenity unavailable — cannot confirm deletion, skipping." >&2
            fi
            if [ "$proceed" -eq 0 ]; then
                local ok=0 fail=0
                for i in "${sel_idxs[@]}"; do
                    if fDeleteResultEntry "$i"; then ok=$((ok + 1)); else fail=$((fail + 1)); fi
                done
                if [ "$ZENITY_AVAILABLE" -eq 1 ]; then
                    local done_text="✅ Deleted <b>$ok</b> item(s).\n$lFREED_LABEL <b>$(fHumanSize "$FREED_BYTES")</b>"
                    [ "$fail" -gt 0 ] && done_text+="\n\n⚠️ $fail item(s) could not be removed."
                    zenity --modal --info --title="$lDELETE_DONE_TITLE" --text="$done_text" --width=400 2>/dev/null
                fi
            fi
        fi
    done
}

# Dispatcher: use the real grouped GTK list when available, otherwise fall back to
# the flat zenity list (still functional, just without persistent visual grouping).
function fShowGUI() {
    if [ "$GTK_LIST_AVAILABLE" -eq 1 ]; then
        fShowGUI_GTK
    else
        fShowGUI_Zenity
    fi
}
function fShowGUI_Zenity() {
    [ "$ZENITY_AVAILABLE" -ne 1 ] && return

    if [ "$TOTAL_REMNANTS" -eq 0 ]; then
        zenity --modal --info --no-markup --title="$lTITLE" \
            --text="$lDONE\n\n$lNO_REMNANTS" --width=380 --height=100 2>/dev/null
        return
    fi

    # Loop: re-show the dialog after every action (open/delete/HTML report), rebuilt
    # fresh each time so deleted rows drop out and the freed-space tally stays live.
    while true; do
        local lib_count nonsteam_count
        lib_count="${#LIBRARIES[@]}"
        nonsteam_count=0

        # Order rows by GAME, biggest game first, keeping each game's rows together.
        # One title normally leaves several traces (prefix + shader cache + game
        # folder, sometimes across drives); showing them adjacent means one glance
        # tells you a game's whole footprint, and the checkboxes let you clear all
        # of it in a single action. Within a game, the biggest item leads.
        local -a ORDER=()
        local _oi
        declare -A _gb _glabel
        for (( _i=0; _i < TOTAL_REMNANTS; _i++ )); do
            [ "${RES_REMOVED[$_i]}" = "1" ] && continue
            fRowPassesFilter "$_i" || continue
            local _k
            _k=$(fGroupKey "${RES_NAME[$_i]}")
            [ -z "$_k" ] && _k="(unnamed)"
            _gb[$_k]=$(( ${_gb[$_k]:-0} + RES_BYTES[_i] ))
            _glabel[$_k]=$(fBetterLabel "${_glabel[$_k]}" "$(fBaseName "${RES_NAME[$_i]}")")
        done
        while IFS= read -r _oi; do
            [ -n "$_oi" ] && ORDER+=("$_oi")
        done < <(
            for (( _i=0; _i < TOTAL_REMNANTS; _i++ )); do
                [ "${RES_REMOVED[$_i]}" = "1" ] && continue
                fRowPassesFilter "$_i" || continue
                local _k
                _k=$(fGroupKey "${RES_NAME[$_i]}")
                [ -z "$_k" ] && _k="(unnamed)"
                # sort: group total desc, then group key (keeps ties adjacent), then row size desc
                printf '%s\t%s\t%s\t%s\n' "${_gb[$_k]:-0}" "$_k" "${RES_BYTES[$_i]}" "$_i"
            done | sort -t$'\t' -k1,1nr -k2,2 -k3,3nr | cut -f4
        )

        # Build flat argument list for zenity --list --checklist (real checkbox per
        # row — plain --multiple relies on ctrl/shift-click, which is unusable on a
        # touchscreen), and a path->index map to resolve checked rows back to RES_*
        # indices. Deleted entries are skipped entirely (the list shrinks).
        local -a GUI_LIST=()
        declare -A PATH_TO_IDX
        declare -A _gcount _gseen
        local _ck
        for idx in "${ORDER[@]}"; do
            _ck=$(fGroupKey "${RES_NAME[$idx]}"); [ -z "$_ck" ] && _ck="(unnamed)"
            _gcount[$_ck]=$(( ${_gcount[$_ck]:-0} + 1 ))
        done
        local live_count=0 live_bytes=0 reclaimable_bytes=0
        declare -A _types_present _drives_present
        local _pi _pl
        for (( _pi=0; _pi < TOTAL_REMNANTS; _pi++ )); do
            [ "${RES_REMOVED[$_pi]}" = "1" ] && continue
            _types_present["${RES_TYPE[$_pi]}"]=1
            _pl="${RES_LIBRARY[$_pi]%%|*}"; _pl=$(fTrim "$_pl")
            [ -n "$_pl" ] && _drives_present["$_pl"]=1
        done
        local idx
        for idx in "${ORDER[@]}"; do
            local row_type="${RES_TYPE[$idx]}"
            local row_safety="${TYPE_SAFETY[$row_type]:-unknown}"
            [ "$row_type" = "nonsteam_active" ] && nonsteam_count=$((nonsteam_count + 1))

            local lib_full="${RES_LIBRARY[$idx]}"
            local lib_short="${lib_full%%|*}"
            lib_short="${lib_short%"${lib_short##*[![:space:]]}"}"

            local game_name _rk
            _rk=$(fGroupKey "${RES_NAME[$idx]}")
            [ -z "$_rk" ] && _rk="(unnamed)"
            game_name="${_glabel[$_rk]}"
            [ -z "$game_name" ] && game_name=$(fBaseName "${RES_NAME[$idx]}")
            [ -z "$game_name" ] && game_name="$lUNKNOWN"

            # zenity's --list has no real group/tree widget — every row is an
            # independent, fully-detailed, individually-checkable line no matter
            # what's in it, so a marker in one column reads as just another item,
            # not a group. A dedicated header row ahead of the group (with every
            # OTHER column dashed out) is the only way inside a flat list to make
            # a group visually distinct from its members. Each item row still
            # carries the plain game name, so the group is identifiable even
            # without the header in view (e.g. after scrolling).
            if [ -z "${_gseen[$_rk]}" ] && [ "${_gcount[$_rk]:-1}" -gt 1 ]; then
                GUI_LIST+=(
                    "FALSE"
                    "▶ $game_name  •  ${_gcount[$_rk]} items, $(fHumanSize "${_gb[$_rk]:-0}")"
                    "──────────"
                    "──────────"
                    "──────────"
                    "──────────"
                    "──────────"
                    "$GUI_GROUP_HEADER_MARK$_rk"
                )
            fi
            _gseen[$_rk]=1

            GUI_LIST+=(
                "FALSE"
                "$game_name"
                "${TYPE_LABEL[$row_type]:-$row_type}"
                "${SAFETY_BADGE[$row_safety]:-$row_safety}"
                "${RES_SIZE[$idx]}"
                "$lib_short"
                "${RES_PATH[$idx]}"
                "${RES_PATH[$idx]}"
            )
            PATH_TO_IDX["${RES_PATH[$idx]}"]=$idx
            live_count=$((live_count + 1))
            live_bytes=$((live_bytes + RES_BYTES[idx]))
            # "info" rows are games still in use — not space you can actually reclaim
            [ "$row_safety" != "info" ] && reclaimable_bytes=$((reclaimable_bytes + RES_BYTES[idx]))
        done
        unset _glabel _gb _gcount _gseen

        if [ "$live_count" -eq 0 ]; then
            unset PATH_TO_IDX
            if [ "$GUI_F_SAFETY" != "all" ] || [ "$GUI_F_TYPE" != "all" ] \
               || [ "$GUI_F_DRIVE" != "all" ] || [ -n "$GUI_F_TEXT" ]; then
                # A filter is hiding everything — offer to change it rather than quit.
                # If the user cancels that dialog the filters are reset instead of
                # looping back to this same empty state forever.
                zenity --modal --info --no-markup --title="$lTITLE" \
                    --text="$lFILTER_NONE_MATCH" --width=360 2>/dev/null
                GUI_F_SAFETY="all"; GUI_F_TYPE="all"; GUI_F_DRIVE="all"; GUI_F_TEXT=""
                continue
            fi
            zenity --modal --info --no-markup --title="$lTITLE" --text="$lDONE\n\n$lNO_REMNANTS" --width=380 --height=100 2>/dev/null
            break
        fi

        local header_text
        header_text="$lGUI_HINT\n\n"
        header_text+="<b>$live_count</b> items   •   <b>$(fHumanSize "$reclaimable_bytes")</b> reclaimable"
        header_text+="   •   $lLIBRARIES_LABEL $lib_count"
        [ "$nonsteam_count" -gt 0 ] && header_text+="   •   $lNONSTEAM_FOUND <b>$nonsteam_count</b>"
        [ "$FREED_BYTES" -gt 0 ] && header_text+="   •   $lFREED_LABEL <b>$(fHumanSize "$FREED_BYTES")</b>"
        local _fdesc=""
        [ "$GUI_F_SAFETY" != "all" ] && _fdesc+=" $lFILTER_SAFETY=$GUI_F_SAFETY"
        [ "$GUI_F_TYPE"   != "all" ] && _fdesc+=" $lFILTER_TYPE=$GUI_F_TYPE"
        [ "$GUI_F_DRIVE"  != "all" ] && _fdesc+=" $lFILTER_DRIVE=$(fPangoEscape "$GUI_F_DRIVE")"
        [ -n "$GUI_F_TEXT" ]         && _fdesc+=" \"$(fPangoEscape "$GUI_F_TEXT")\""
        [ -n "$_fdesc" ] && header_text+="\n<b>$lFILTER_ACTIVE</b>$_fdesc"

        # --- inline filter controls -------------------------------------------
        # zenity has no widgets inside a --list, so each filter is a button whose
        # label shows its current value; clicking cycles to the next value and the
        # list re-renders. Filters stay visible and one tap away in the main window.
        local -a SAFETY_CYCLE=(all safe caution verify info)
        local -a TYPE_CYCLE=(all)
        local _t
        for _t in "${!_types_present[@]}"; do TYPE_CYCLE+=("$_t"); done
        local -a DRIVE_CYCLE=(all)
        for _t in "${!_drives_present[@]}"; do DRIVE_CYCLE+=("$_t"); done

        local btn_safety="🛡 ${GUI_F_SAFETY}"
        local _tlabel="$GUI_F_TYPE"
        [ "$_tlabel" != "all" ] && _tlabel="${TYPE_LABEL[$GUI_F_TYPE]:-$GUI_F_TYPE}"
        local btn_type="🏷 ${_tlabel}"
        local btn_drive="💾 ${GUI_F_DRIVE}"

        local SELECTED ans
        # stderr must go to /dev/null, not into the capture. GTK prints warnings
        # (e.g. the canberra-gtk-module message present on SteamOS) on stderr, and
        # merging them with 2>&1 would corrupt the returned selection — the first
        # checked path would get glued onto the warning text and match nothing.
        SELECTED=$(zenity --modal --list \
            --title="$lTITLE" \
            --text="$header_text" \
            --width=1180 --height=700 \
            --column="✓" \
            --column="$lNAME" \
            --column="$lTYPE" \
            --column="SAFETY" \
            --column="$lSIZE" \
            --column="$lLIB_HEADER" \
            --column="$lPATH" \
            --column="__path__" \
            --print-column=8 \
            --hide-column=8 \
            --checklist --multiple --separator="|" \
            --ok-label="$lCONTINUE" \
            --cancel-label="$lEXIT" \
            --extra-button="$btn_safety" \
            --extra-button="$btn_type" \
            --extra-button="$btn_drive" \
            --extra-button="$lANALYSIS" \
            --extra-button="$lOPEN_HTML" \
            "${GUI_LIST[@]}" 2>/dev/null)
        ans=$?

        [ -n "$DEBUG" ] && echo "[log] list exit=$ans stdout=[$SELECTED]"

        # Clicking an --extra-button on a --list dialog returns the same exit code
        # as Cancel and discards whatever was checked, printing only the button's
        # own label on stdout. The label comparison must happen before the exit
        # code is examined.
        if [ "$SELECTED" = "$lANALYSIS" ]; then
            unset PATH_TO_IDX
            fShowAnalysisDialog
            continue
        fi

        # Cycle a filter to its next value and redraw. fCycleValue wraps around, so
        # every filter always has a one-tap route back to "all".
        if [ "$SELECTED" = "$btn_safety" ]; then
            unset PATH_TO_IDX
            GUI_F_SAFETY=$(fCycleValue "$GUI_F_SAFETY" "${SAFETY_CYCLE[@]}")
            continue
        fi
        if [ "$SELECTED" = "$btn_type" ]; then
            unset PATH_TO_IDX
            GUI_F_TYPE=$(fCycleValue "$GUI_F_TYPE" "${TYPE_CYCLE[@]}")
            continue
        fi
        if [ "$SELECTED" = "$btn_drive" ]; then
            unset PATH_TO_IDX
            GUI_F_DRIVE=$(fCycleValue "$GUI_F_DRIVE" "${DRIVE_CYCLE[@]}")
            continue
        fi

        if [ "$SELECTED" = "$lOPEN_HTML" ]; then
            fShowHTMLReport
            unset PATH_TO_IDX
            continue
        fi

        if [ "$ans" -ne 0 ]; then
            unset PATH_TO_IDX
            break   # Exit / window closed
        fi

        if [ -z "$SELECTED" ]; then
            unset PATH_TO_IDX
            continue   # Continue pressed with nothing ticked
        fi

        # Split on the separator with read -ra rather than an unquoted $SELECTED:
        # unquoted expansion would also glob-expand, so a path containing * or ?
        # would be silently rewritten into whatever happened to match on disk.
        local -a sel_paths=() sel_idxs=()
        IFS='|' read -ra sel_paths <<< "$SELECTED"
        local sel_path
        for sel_path in "${sel_paths[@]}"; do
            local i="${PATH_TO_IDX[$sel_path]}"
            [ -n "$i" ] && sel_idxs+=("$i")
        done
        unset PATH_TO_IDX

        [ "${#sel_idxs[@]}" -eq 0 ] && continue

        # Ask what to do with the ticked rows. The selection was already captured
        # reliably above via the OK button, so this dialog only needs to report
        # which of its three buttons was pressed.
        local sel_kb=0 i
        for i in "${sel_idxs[@]}"; do sel_kb=$((sel_kb + RES_BYTES[i])); done

        local preview="" shown=0
        for i in "${sel_idxs[@]}"; do
            if [ "$shown" -lt 8 ]; then
                preview+="   • $(fPangoEscape "${RES_NAME[$i]}")  <i>(${RES_SIZE[$i]})</i>\n"
                shown=$((shown + 1))
            fi
        done
        [ "${#sel_idxs[@]}" -gt 8 ] && preview+="   • …and $(( ${#sel_idxs[@]} - 8 )) more\n"

        local action_text
        action_text="<b>${#sel_idxs[@]} item(s) ticked</b>  •  $(fHumanSize "$sel_kb") total\n\n${preview}\n$lACTION_PROMPT"

        local q_out q_ans
        q_out=$(zenity --modal --question --title="$lTITLE" --text="$action_text" \
            --ok-label="$lOPEN_FOLDERS" --cancel-label="$lBACK" \
            --extra-button="$lDELETE_SELECTED" --width=460 2>/dev/null)
        q_ans=$?

        [ -n "$DEBUG" ] && echo "[log] action exit=$q_ans stdout=[$q_out]"

        if [ "$q_out" = "$lDELETE_SELECTED" ]; then
            local confirm_text
            confirm_text="Delete <b>${#sel_idxs[@]}</b> item(s) and free <b>$(fHumanSize "$sel_kb")</b>?\n\n${preview}\n"
            confirm_text+="They are moved to the Trash where possible, so this can be undone."
            if zenity --modal --question --title="$lDELETE_CONFIRM_TITLE" --text="$confirm_text" \
                    --ok-label="$lDELETE_SELECTED" --cancel-label="$lBACK" --width=470 2>/dev/null; then
                local ok=0 fail=0
                for i in "${sel_idxs[@]}"; do
                    if fDeleteResultEntry "$i"; then ok=$((ok+1)); else fail=$((fail+1)); fi
                done
                local done_text="✅ Deleted <b>$ok</b> item(s).\n$lFREED_LABEL <b>$(fHumanSize "$FREED_BYTES")</b>"
                [ "$fail" -gt 0 ] && done_text+="\n\n⚠️ $fail item(s) could not be removed."
                zenity --modal --info --title="$lDELETE_DONE_TITLE" --text="$done_text" --width=400 2>/dev/null
            fi
        elif [ "$q_ans" -eq 0 ]; then
            local failed_paths=""
            for i in "${sel_idxs[@]}"; do
                fOpenPath "${RES_PATH[$i]}" || failed_paths+="\n$(fPangoEscape "${RES_PATH[$i]}")"
            done
            [ -n "$failed_paths" ] && zenity --modal --error --title="$lTITLE" \
                --text="$lOPEN_FAILED$failed_paths" --width=480 2>/dev/null
        fi
        # Back / closed: fall through and redisplay the list
    done
}





# Write the Python HTML-analysis generator to $HTMLGEN
function fSetupHTMLGen() {
    cat > "$HTMLGEN" << 'PYEOF'
#!/usr/bin/env python3
"""Generate a self-contained Steamdeck NonSteam Cleaner HTML analysis report.
Usage: gen_html.py <results.tsv> <scan_date> <version> <output.html>
"""
import sys, json, os

COLORS = {
    'compat_orphan':   '#f5a623',
    'empty_prefix':    '#8bc34a',
    'shader_orphan':   '#4fc3f7',
    'common_orphan':   '#ef5350',
    'workshop_orphan': '#66bb6a',
    'partial_dl':      '#ffa726',
    'corrupt_chunk':   '#c62828',
    'nonsteam_game':   '#66bb6a',
    'nonsteam_active': '#4a90d9',
    'mesa_cache':      '#4fc3f7',
    'steam_htmlcache': '#ab47bc',
    'steam_appcache':  '#ab47bc',
    'steam_logs':      '#7ab6d8',
    'proton_dist_tar': '#66bb6a',
}

TYPE_INFO = {
    'compat_orphan': {
        'label': 'Proton Prefix', 'short': 'Proton Prefix', 'icon': '\U0001fa9f',
        'color': '#f5a623', 'risk': 'caution',
        'tooltip': ('A Windows compatibility layer (Proton/Wine prefix) left behind after '
                    'uninstalling a game. Contains a virtual C: drive, Windows registry, and '
                    'possibly game save data. Safe to delete if you no longer need saves from '
                    'that installation.'),
    },
    'empty_prefix': {
        'label': 'Empty Proton Prefix', 'short': 'Empty Prefix', 'icon': '\U0001fad9',
        'color': '#8bc34a', 'risk': 'safe',
        'tooltip': ('A leftover Proton prefix that contains only the stock Wine/Windows '
                    'skeleton — no game is installed in it and no save data was found '
                    'anywhere inside. Each one still costs roughly 0.7-1 GB. Safe to '
                    'delete: Steam simply recreates a fresh prefix if the game is ever '
                    'run again.'),
    },
    'shader_orphan': {
        'label': 'Shader Cache', 'short': 'Shader Cache', 'icon': '\u26a1',
        'color': '#4fc3f7', 'risk': 'safe',
        'tooltip': ('Pre-compiled GPU shader cache for a game no longer installed. Rebuilds '
                    'automatically on next install and gameplay. Deleting causes zero data loss.'),
    },
    'common_orphan': {
        'label': 'Orphaned Game Dir', 'short': 'Game Files', 'icon': '\U0001f3ae',
        'color': '#ef5350', 'risk': 'verify',
        'tooltip': ('A game directory in steamapps/common/ with no matching install manifest '
                    '(.acf file). These are the actual game files that were not cleaned up '
                    'during uninstallation. Verify the contents before deleting.'),
    },
    'workshop_orphan': {
        'label': 'Workshop Content', 'short': 'Workshop', 'icon': '\U0001f527',
        'color': '#66bb6a', 'risk': 'safe',
        'tooltip': ('Steam Workshop mods, maps, or items downloaded for a game no longer '
                    'installed on this library. Safe to delete.'),
    },
    'partial_dl': {
        'label': 'Partial Download', 'short': 'Partial DL', 'icon': '\u23ec',
        'color': '#ffa726', 'risk': 'caution',
        'tooltip': ('Game download that was interrupted or cancelled. Steam may be able to '
                    'resume it, but partial downloads are often abandoned and safe to remove.'),
    },
    'corrupt_chunk': {
        'label': 'Corrupt Chunks', 'short': 'Corrupt', 'icon': '\u26a0\ufe0f',
        'color': '#c62828', 'risk': 'safe',
        'tooltip': ('Broken download fragments from a failed file verification or interrupted '
                    'download. Steam stores these but cannot automatically repair them. '
                    'Safe to delete.'),
    },
    'nonsteam_game': {
        'label': 'Non-Steam Prefix/Residue', 'short': 'Non-Steam', 'icon': '\U0001f5c2\ufe0f',
        'color': '#66bb6a', 'risk': 'caution',
        'tooltip': ('Likely non-Steam game remnant found by deep scan (Wine/Proton-like prefix '
                    'or launcher-managed residue outside regular steamapps locations). Verify '
                    'before deleting, especially if save data may be present.'),
    },
    'nonsteam_active': {
        'label': 'Identified Non-Steam Game', 'short': 'Non-Steam (active)', 'icon': '\U0001f579\ufe0f',
        'color': '#4a90d9', 'risk': 'info',
        'tooltip': ('A non-Steam game or launcher shortcut that IS still active: no .acf '
                    'install manifest exists for it (normal \u2014 those only exist for real Steam '
                    'games), but config.vdf currently has a Proton/compat tool assigned to '
                    'this exact AppID, confirming Steam still uses this prefix today. Not an '
                    'orphan \u2014 shown so you can see every non-Steam game this scan found.'),
    },
    'mesa_cache': {
        'label': 'Mesa Shader Cache', 'short': 'Mesa Cache', 'icon': '\U0001f3a8',
        'color': '#4fc3f7', 'risk': 'safe',
        'tooltip': ('The GPU driver\'s own on-disk shader cache (separate from Steam\'s '
                    'shadercache/ folders). Rebuilds automatically as games run. Safe to delete.'),
    },
    'steam_htmlcache': {
        'label': 'Steam Browser Cache', 'short': 'Browser Cache', 'icon': '\U0001f310',
        'color': '#ab47bc', 'risk': 'safe',
        'tooltip': ('CEF browser cache used by the Steam client UI, overlay, and store pages. '
                    'Steam rebuilds it on next launch. Safe to delete.'),
    },
    'steam_appcache': {
        'label': 'Steam Icon/App Cache', 'short': 'App Cache', 'icon': '\U0001f5bc️',
        'color': '#ab47bc', 'risk': 'safe',
        'tooltip': ('Cached store icons, images, and metadata for the Steam client. Steam '
                    're-downloads what it needs on next launch. Safe to delete.'),
    },
    'steam_logs': {
        'label': 'Steam Client Logs', 'short': 'Client Logs', 'icon': '\U0001f4c4',
        'color': '#7ab6d8', 'risk': 'safe',
        'tooltip': ('Diagnostic log files written by the Steam client. Purely informational — '
                    'safe to delete, Steam starts fresh logs on next launch.'),
    },
    'proton_dist_tar': {
        'label': 'Leftover Proton Archive', 'short': 'Proton Archive', 'icon': '\U0001f4e6',
        'color': '#66bb6a', 'risk': 'safe',
        'tooltip': ('The compressed install archive left behind inside an already-extracted '
                    'Proton version folder. Only the extracted files next to it are actually '
                    'used at runtime; the archive itself is redundant. Safe to delete — Steam '
                    'redownloads it only if that Proton build is reinstalled or updated.'),
    },
}

RISK_LABEL = {
    'safe':    'No risk — delete freely',
    'caution': 'Check for save data before deleting',
    'verify':  'Verify contents before deleting',
    'info':    'Active — not an orphan, shown for visibility only',
}

def fmt_kb(kb):
    kb = int(kb)
    if kb >= 1073741824: return f"{kb/1073741824:.2f} TB"
    if kb >= 1048576:    return f"{kb/1048576:.2f} GB"
    if kb >= 1024:       return f"{kb/1024:.1f} MB"
    return f"{kb} KB"

def load_tsv(path):
    rows = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            p = line.rstrip('\n').split('\t')
            if len(p) >= 7:
                try:
                    rows.append({
                        'type':     p[0],
                        'appid':    p[1],
                        'name':     p[2],
                        'size':     p[3],
                        'bytes_kb': int(p[4]) if p[4].isdigit() else 0,
                        'path':     p[5].rstrip('/'),
                        'library':  p[6],
                    })
                except Exception:
                    pass
    return rows

def generate_html(rows, scan_date, version):
    # Aggregate stats
    by_type = {}
    by_lib  = {}
    for r in rows:
        t = r['type']
        by_type.setdefault(t, {'count': 0, 'kb': 0})
        by_type[t]['count'] += 1
        by_type[t]['kb']    += r['bytes_kb']
        lib = r['library'].split('|')[0].strip() if '|' in r['library'] else r['library']
        by_lib.setdefault(lib, {'count': 0, 'kb': 0})
        by_lib[lib]['count'] += 1
        by_lib[lib]['kb']    += r['bytes_kb']

    total_kb    = sum(r['bytes_kb'] for r in rows)
    total_count = len(rows)
    total_size  = fmt_kb(total_kb)
    drives      = sorted(by_lib.keys())

    # Embed data as JSON inside the HTML template using placeholder substitution
    # so we never need to escape Python f-string braces inside JS/CSS.
    replacements = {
        '%%VERSION%%':    version,
        '%%SCAN_DATE%%':  scan_date,
        '%%TOTAL_COUNT%%': str(total_count),
        '%%TOTAL_SIZE%%': total_size,
        '%%TYPE_INFO%%':  json.dumps(TYPE_INFO,  ensure_ascii=False),
        '%%COLORS%%':     json.dumps(COLORS,     ensure_ascii=False),
        '%%BY_TYPE%%':    json.dumps(by_type,    ensure_ascii=False),
        '%%BY_LIB%%':     json.dumps(by_lib,     ensure_ascii=False),
        '%%DRIVES%%':     json.dumps(drives,      ensure_ascii=False),
        '%%DATA%%':       json.dumps(rows,        ensure_ascii=False),
    }
    html = TEMPLATE
    for k, v in replacements.items():
        html = html.replace(k, v)
    return html

# ─── HTML TEMPLATE ────────────────────────────────────────────────────────────
# Uses %%PLACEHOLDER%% markers so JS/CSS braces need no escaping.
TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Steamdeck NonSteam Cleaner %%VERSION%% — Analysis</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#1b2838;color:#c6d4df;font-family:system-ui,-apple-system,sans-serif;font-size:14px;line-height:1.5}
/* HEADER */
header{background:linear-gradient(135deg,#16202d 0%,#1e3a5f 100%);padding:20px 28px;
  border-bottom:2px solid #1a9fff;display:flex;align-items:center;gap:16px}
.logo{font-size:32px;line-height:1}
.hdr-text h1{font-size:20px;color:#fff;font-weight:700;letter-spacing:.4px}
.hdr-text .sub{color:#7ab6d8;font-size:12px;margin-top:3px}
/* MAIN */
main{max-width:1440px;margin:0 auto;padding:20px}
section{margin-bottom:28px}
h2{font-size:14px;font-weight:600;color:#e8edf1;margin-bottom:12px;
  display:flex;align-items:center;gap:8px;text-transform:uppercase;letter-spacing:.5px}
h2 .ln{flex:1;height:1px;background:#2a4a6b;margin-left:6px}
/* CARDS */
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.card{background:#16202d;border:1px solid #2a3f5f;border-top-width:3px;border-radius:8px;
  padding:14px 12px;text-align:center;cursor:default;transition:border-color .2s,transform .2s}
.card:hover{border-color:#1a9fff!important;transform:translateY(-2px)}
.card .cv{font-size:24px;font-weight:700;line-height:1.2}
.card .cl{font-size:10px;color:#7ab6d8;margin-top:3px;text-transform:uppercase;letter-spacing:.5px}
.card .cs{font-size:11px;color:#c6d4df;margin-top:2px}
/* CHARTS */
.charts-row{display:grid;grid-template-columns:1fr 1fr 1fr;gap:14px}
.chart-box{background:#16202d;border:1px solid #2a3f5f;border-radius:8px;padding:16px}
.chart-box h3{font-size:11px;color:#7ab6d8;text-align:center;margin-bottom:10px;
  text-transform:uppercase;letter-spacing:.5px}
canvas{display:block}
.legend{margin-top:10px;display:flex;flex-direction:column;gap:4px}
.li{display:flex;align-items:center;gap:7px;font-size:11px;padding:2px 4px;border-radius:4px;cursor:pointer;transition:background .15s}
.li:hover{background:#1e3a5f}
.ld{width:11px;height:11px;border-radius:50%;flex-shrink:0}
.lp{margin-left:auto;color:#7ab6d8;font-family:monospace;font-size:10px}
/* FILTERS */
.filters{background:#16202d;border:1px solid #2a3f5f;border-radius:8px;padding:14px 16px;
  display:flex;flex-wrap:wrap;gap:14px;align-items:flex-end}
.fg{display:flex;flex-direction:column;gap:5px}
.fl{font-size:10px;color:#7ab6d8;text-transform:uppercase;letter-spacing:.5px}
.btn-grp{display:flex;flex-wrap:wrap;gap:5px}
.tbtn{padding:4px 11px;border-radius:16px;border:1px solid #2a4a6b;background:transparent;
  color:#c6d4df;cursor:pointer;font-size:12px;transition:all .15s;white-space:nowrap}
.tbtn:hover{background:#1e3a5f}
.tbtn.on{font-weight:600}
select.ds,input.si{background:#0e1822;border:1px solid #2a4a6b;color:#c6d4df;border-radius:5px;
  padding:5px 9px;font-size:13px;outline:none;transition:border-color .15s}
select.ds:focus,input.si:focus{border-color:#1a9fff}
input.si{width:200px}
.clrbtn{padding:5px 12px;border-radius:5px;border:1px solid #2a4a6b;background:transparent;
  color:#7ab6d8;cursor:pointer;font-size:12px;transition:all .15s}
.clrbtn:hover{background:#1e3a5f;color:#c6d4df}
.rc{margin-left:auto;color:#7ab6d8;font-size:11px;align-self:center}
/* TABLE */
.twrap{background:#16202d;border:1px solid #2a3f5f;border-radius:8px;overflow:hidden}
.tscroll{max-height:500px;overflow-y:auto}
table{width:100%;border-collapse:collapse}
thead{position:sticky;top:0;z-index:10}
th{background:#0e1822;padding:9px 11px;text-align:left;font-size:10px;text-transform:uppercase;
  letter-spacing:.5px;color:#7ab6d8;cursor:pointer;user-select:none;white-space:nowrap;
  border-bottom:1px solid #2a4a6b;transition:color .15s}
th:hover{color:#c6d4df}
th.srt{color:#4fc3f7}
.sa{margin-left:3px;opacity:.35;font-size:10px}
th.srt .sa{opacity:1}
td{padding:8px 11px;border-bottom:1px solid #1e2d3d;vertical-align:middle;font-size:12px}
tr:last-child td{border-bottom:none}
tr:hover td{background:#1a2a3a}
.re td{background:rgba(255,255,255,.018)}
/* BADGES */
.tbadge{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:11px;
  font-size:10px;font-weight:600;cursor:help;white-space:nowrap}
.risk{display:inline-block;padding:2px 6px;border-radius:9px;font-size:9px;font-weight:600;margin-left:3px}
.rs{background:#1a3f2a;color:#66bb6a;border:1px solid #2d5a3d}
.rc2{background:#3f2a1a;color:#ffa726;border:1px solid #5a3d2d}
.rv{background:#1a2f4f;color:#4fc3f7;border:1px solid #2d4a6f}
.ri{background:#1a2a4f;color:#4a90d9;border:1px solid #2d3d6f}
/* CELLS */
.aidc{font-family:monospace;font-size:11px;color:#7ab6d8}
.szc{font-family:monospace;text-align:right;white-space:nowrap;color:#e8c56e}
.nc{max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pc{font-family:monospace;font-size:10px;color:#4fc3f7;max-width:280px;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap;cursor:help}
/* TOOLTIP */
#tt{position:fixed;background:#0a1520;border:1px solid #1a9fff;border-radius:7px;
  padding:10px 13px;max-width:300px;font-size:12px;line-height:1.5;color:#c6d4df;
  box-shadow:0 6px 24px rgba(0,0,0,.6);pointer-events:none;z-index:9999;display:none}
#tt .tth{font-weight:700;color:#fff;margin-bottom:5px;display:flex;align-items:center;gap:6px;font-size:13px}
#tt .ttb{color:#8fa3b3}
#tt .ttp{font-family:monospace;font-size:10px;color:#4fc3f7;word-break:break-all;
  margin-top:7px;padding-top:7px;border-top:1px solid #2a4a6b}
#tt .tts{margin-top:5px;font-size:11px}
/* CHART TOOLTIP */
#ctt{position:fixed;background:#0a1520;border:1px solid #2a4a6b;border-radius:5px;
  padding:6px 10px;font-size:11px;color:#c6d4df;pointer-events:none;z-index:9998;display:none}
/* EMPTY */
.empty{text-align:center;padding:40px;color:#4a6a8a}
.empty .ei{font-size:40px;margin-bottom:10px}
/* RESPONSIVE */
@media(max-width:900px){
  .charts-row{grid-template-columns:1fr}
  .cards{grid-template-columns:repeat(auto-fit,minmax(120px,1fr))}
}
</style></head>
<body>
<header>
  <div class="logo">&#x1F9F9;</div>
  <div class="hdr-text">
    <h1>Steamdeck NonSteam Cleaner %%VERSION%%</h1>
    <div class="sub">Analysis Report &nbsp;&bull;&nbsp; Scanned: %%SCAN_DATE%% &nbsp;&bull;&nbsp;
      %%TOTAL_COUNT%% remnants &nbsp;&bull;&nbsp; %%TOTAL_SIZE%% recoverable</div>
  </div>
</header>
<main>

<!-- SUMMARY CARDS -->
<section>
  <h2>&#x1F4CA; Summary <span class="ln"></span></h2>
  <div class="cards" id="cards"></div>
</section>

<!-- NOT INSTALLED -->
<section id="niSection" style="display:none">
  <h2>&#x1F9F9; Games Not Installed <span class="ln"></span></h2>
  <div class="twrap"><div class="tscroll">
    <table>
      <thead><tr><th>Game</th><th>Leftover Data</th><th style="text-align:right">Size</th></tr></thead>
      <tbody id="niBody"></tbody>
    </table>
  </div></div>
</section>

<!-- CHARTS -->
<section>
  <h2>&#x1F4C8; Space Distribution <span class="ln"></span></h2>
  <div class="charts-row">
    <div class="chart-box"><h3>By Type &mdash; Size</h3>
      <canvas id="cPieType" height="200"></canvas>
      <div class="legend" id="lPieType"></div></div>
    <div class="chart-box"><h3>By Drive &mdash; Size</h3>
      <canvas id="cBarDrive" height="200"></canvas>
      <div class="legend" id="lBarDrive"></div></div>
    <div class="chart-box"><h3>By Type &mdash; Count</h3>
      <canvas id="cBarCount" height="200"></canvas>
      <div class="legend" id="lBarCount"></div></div>
  </div>
</section>

<!-- FILTERS -->
<section>
  <h2>&#x1F50D; Filters <span class="ln"></span></h2>
  <div class="filters">
    <div class="fg"><div class="fl">Type</div><div class="btn-grp" id="typeBtns"></div></div>
    <div class="fg"><div class="fl">Drive</div>
      <select class="ds" id="driveSel"><option value="">All Drives</option></select></div>
    <div class="fg"><div class="fl">Search</div>
      <input class="si" id="search" type="text" placeholder="Name, path, AppID&hellip;"></div>
    <button class="clrbtn" onclick="clearFilters()">&times; Clear</button>
    <span class="rc" id="rc"></span>
  </div>
</section>

<!-- TABLE -->
<section>
  <h2>&#x1F4CB; Remnants <span class="ln"></span></h2>
  <div class="twrap"><div class="tscroll">
    <table>
      <thead><tr>
        <th data-c="type"     onclick="srt('type')">Type <span class="sa">&#x21F5;</span></th>
        <th data-c="appid"    onclick="srt('appid')">AppID <span class="sa">&#x21F5;</span></th>
        <th data-c="name"     onclick="srt('name')">Game Name <span class="sa">&#x21F5;</span></th>
        <th data-c="bytes_kb" onclick="srt('bytes_kb')" style="text-align:right">Size <span class="sa">&#x21F5;</span></th>
        <th data-c="library"  onclick="srt('library')">Drive <span class="sa">&#x21F5;</span></th>
        <th data-c="path"     onclick="srt('path')">Path <span class="sa">&#x21F5;</span></th>
      </tr></thead>
      <tbody id="tbody"></tbody>
    </table>
  </div></div>
</section>
</main>
<div id="tt"></div>
<div id="ctt"></div>
<script>
const TYPE_INFO = %%TYPE_INFO%%;
const COLORS    = %%COLORS%%;
const BY_TYPE   = %%BY_TYPE%%;
const BY_LIB    = %%BY_LIB%%;
const DRIVES    = %%DRIVES%%;
const DATA      = %%DATA%%;

// ── TOOLTIP ─────────────────────────────────────────────────────────────────
const tt = document.getElementById('tt');
function showTT(e, html) { tt.innerHTML = html; tt.style.display = 'block'; mvTT(e); }
function mvTT(e) {
  let x = e.clientX + 14, y = e.clientY - 12;
  if (x + 320 > innerWidth)  x = e.clientX - 320;
  if (y + 160 > innerHeight) y = e.clientY - 160;
  tt.style.left = x + 'px'; tt.style.top = y + 'px';
}
function hideTT() { tt.style.display = 'none'; }
document.addEventListener('mousemove', e => { if (tt.style.display !== 'none') mvTT(e); });

function typeTT(e, t) {
  const i = TYPE_INFO[t] || {}; const c = COLORS[t] || '#888';
  showTT(e,
    `<div class="tth" style="color:${c}">${i.icon || ''} ${i.label || t}</div>` +
    `<div class="ttb">${i.tooltip || ''}</div>` +
    `<div class="tts" style="color:#aaa">&#9432; Risk: ${RISK_LABEL[i.risk] || ''}</div>`);
}
const RISK_LABEL = {safe:'No risk — delete freely',caution:'Check for save data before deleting',verify:'Verify contents before deleting',info:'Active — not an orphan, shown for visibility only'};
function pathTT(e, r) {
  const parts = r.path.split('/').filter(Boolean);
  const parent = '/' + parts.slice(0,-1).join('/');
  showTT(e,
    `<div class="tth">&#x1F4C1; Location</div>` +
    `<div class="ttp">${r.path}</div>` +
    `<div class="tts" style="color:#7ab6d8;margin-top:5px">Parent dir: ${parent}</div>` +
    `<div class="tts" style="color:#4fc3f7;margin-top:5px">Click to copy the full path</div>`);
}

// A browser page cannot launch the host's file manager (no such API exists for
// security reasons), so this copies the path to the clipboard instead — paste it
// into your file manager's location bar (Dolphin: Ctrl+L) to jump straight there.
// The in-app GUI's "Open Directory" button (zenity) does the real thing via xdg-open.
let toastTimer = null;
function toast(msg) {
  let el = document.getElementById('toast');
  if (!el) {
    el = document.createElement('div');
    el.id = 'toast';
    el.style.cssText = 'position:fixed;left:50%;bottom:28px;transform:translateX(-50%);'
      + 'background:#0e1822;border:1px solid #1a9fff;color:#c6d4df;padding:9px 18px;'
      + 'border-radius:20px;font-size:12px;box-shadow:0 6px 20px rgba(0,0,0,.5);'
      + 'z-index:10000;opacity:0;transition:opacity .2s;pointer-events:none';
    document.body.appendChild(el);
  }
  el.textContent = msg;
  el.style.opacity = '1';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.style.opacity = '0'; }, 1800);
}
function copyPath(path) {
  navigator.clipboard.writeText(path).then(
    () => toast('Path copied — paste into your file manager'),
    () => toast('Clipboard blocked by browser — copy manually: ' + path)
  );
}
function nameTT(e, r) {
  showTT(e,
    `<div class="tth">&#x1F3AE; ${r.name}</div>` +
    `<div class="ttb">AppID: ${r.appid}</div>` +
    `<div class="tts">Size: ${r.size}</div>`);
}
function sizeTT(e, r) {
  showTT(e,
    `<div class="tth">&#x1F4BE; Size on disk</div>` +
    `<div class="ttb">${fmtKB(r.bytes_kb)}</div>` +
    `<div class="tts" style="color:#7ab6d8">${r.bytes_kb} KB blocks (1 K = 1024 bytes)</div>`);
}

// ── HELPERS ─────────────────────────────────────────────────────────────────
function fmtKB(kb) {
  if (kb >= 1073741824) return (kb/1073741824).toFixed(2) + ' TB';
  if (kb >= 1048576)    return (kb/1048576).toFixed(2) + ' GB';
  if (kb >= 1024)       return (kb/1024).toFixed(1) + ' MB';
  return kb + ' KB';
}
function libShort(lib) { return lib.includes('|') ? lib.split('|')[0].trim() : lib; }

// ── SUMMARY CARDS ────────────────────────────────────────────────────────────
(function() {
  const el = document.getElementById('cards');
  const total = DATA.reduce((s,r) => s+r.bytes_kb, 0);
  const mkCard = (val, lbl, sub, color) => {
    const d = document.createElement('div');
    d.className = 'card';
    d.style.borderTopColor = color;
    d.innerHTML = `<div class="cv" style="color:${color}">${val}</div><div class="cl">${lbl}</div><div class="cs">${sub}</div>`;
    el.appendChild(d);
  };
  mkCard(DATA.length, 'Total Remnants', fmtKB(total) + ' recoverable', '#4fc3f7');
  Object.keys(TYPE_INFO).forEach(t => {
    const rows = DATA.filter(r => r.type === t);
    if (!rows.length) return;
    const kb = rows.reduce((s,r) => s+r.bytes_kb, 0);
    const i = TYPE_INFO[t];
    mkCard(rows.length, i.short, fmtKB(kb), i.color);
  });
})();

// ── NOT INSTALLED GAMES ──────────────────────────────────────────────────────
// Aggregates the same four "leftover from an uninstalled game" types shown in the
// per-type cards above, but grouped by game instead of by remnant type — answers
// "which games aren't installed, and how much space is each one still holding".
(function() {
  const NI_TYPE_LABEL = {compat_orphan:'Proton prefix', shader_orphan:'shader cache', workshop_orphan:'workshop', common_orphan:'game files'};
  const groups = {};
  DATA.forEach(r => {
    const label = NI_TYPE_LABEL[r.type];
    if (!label) return;
    const key = (r.appid && r.appid !== 'N/A') ? r.appid : ('dir:' + r.name);
    if (!groups[key]) groups[key] = {name: r.name, kb: 0, types: new Set()};
    groups[key].kb += r.bytes_kb;
    groups[key].types.add(label);
  });
  const list = Object.values(groups).sort((a, b) => b.kb - a.kb);
  if (!list.length) return;
  document.getElementById('niSection').style.display = '';
  const tbody = document.getElementById('niBody');
  list.forEach(g => {
    const tr = document.createElement('tr');
    const nc = document.createElement('td'); nc.textContent = g.name; nc.className = 'nc';
    const tc = document.createElement('td'); tc.textContent = [...g.types].join(', ');
    const sc = document.createElement('td'); sc.className = 'szc'; sc.textContent = fmtKB(g.kb);
    tr.append(nc, tc, sc);
    tbody.appendChild(tr);
  });
})();

// ── CHART ENGINE ─────────────────────────────────────────────────────────────
const ctt = document.getElementById('ctt');
function setupCTT(canvas, segs) {
  canvas.addEventListener('mousemove', e => {
    const r = canvas.getBoundingClientRect();
    const mx = e.clientX-r.left, my = e.clientY-r.top;
    const h = segs.find(s => s.hit(mx,my));
    if (h) {
      ctt.innerHTML = `<strong style="color:${h.color}">${h.label}</strong>: ${h.val}`;
      ctt.style.cssText = `display:block;left:${e.clientX+10}px;top:${e.clientY-8}px`;
    } else { ctt.style.display='none'; }
  });
  canvas.addEventListener('mouseleave', () => { ctt.style.display='none'; });
}

function drawPie(cid, lid, items, lk, vk, cf) {
  const canvas = document.getElementById(cid);
  if (!canvas) return;
  const dpr = devicePixelRatio||1, box = canvas.parentElement;
  const W = box.clientWidth-32, H = 200;
  canvas.width=W*dpr; canvas.height=H*dpr;
  canvas.style.cssText = `width:${W}px;height:${H}px`;
  const ctx = canvas.getContext('2d'); ctx.scale(dpr,dpr);
  const total = items.reduce((s,x)=>s+x[vk],0); if(!total) return;
  const cx=W/2, cy=H/2, r=Math.min(cx,cy)-8;
  let ang = -Math.PI/2;
  const segs=[];
  items.forEach(item => {
    const frac=item[vk]/total, sweep=frac*2*Math.PI, color=cf(item);
    const sa=ang, ea=ang+sweep;
    ctx.beginPath(); ctx.moveTo(cx,cy);
    ctx.arc(cx,cy,r,sa,ea); ctx.closePath();
    ctx.fillStyle=color; ctx.fill();
    ctx.strokeStyle='#1b2838'; ctx.lineWidth=2; ctx.stroke();
    segs.push({color, label:item[lk], val:fmtKB(item[vk]),
      hit:(mx,my)=>{
        const dx=mx-cx,dy=my-cy; if(Math.sqrt(dx*dx+dy*dy)>r) return false;
        let a=Math.atan2(dy,dx); if(a<sa && sa>0) a+=2*Math.PI;
        if(a<-Math.PI/2) a+=2*Math.PI;
        const ns=sa<-Math.PI/2?sa+2*Math.PI:sa;
        return a>=ns && a<ns+sweep;
      }});
    ang+=sweep;
  });
  setupCTT(canvas,segs);
  // Legend
  const leg=document.getElementById(lid); leg.innerHTML='';
  items.forEach(item=>{
    if(!item[vk]) return;
    const pct=(item[vk]/total*100).toFixed(1);
    const d=document.createElement('div'); d.className='li';
    d.innerHTML=`<span class="ld" style="background:${cf(item)}"></span>`+
      `<span>${item[lk]}</span><span class="lp">${pct}%&nbsp;${fmtKB(item[vk])}</span>`;
    leg.appendChild(d);
  });
}

function drawBar(cid, lid, items, lk, vk, cf) {
  const canvas=document.getElementById(cid); if(!canvas) return;
  const dpr=devicePixelRatio||1, box=canvas.parentElement;
  const W=box.clientWidth-32, H=200;
  canvas.width=W*dpr; canvas.height=H*dpr;
  canvas.style.cssText=`width:${W}px;height:${H}px`;
  const ctx=canvas.getContext('2d'); ctx.scale(dpr,dpr);
  const maxV=Math.max(...items.map(x=>x[vk])); if(!maxV) return;
  const pL=6,pR=6,pT=8,pB=28, cW=W-pL-pR, cH=H-pT-pB;
  const slot=cW/items.length, bW=slot*0.68;
  const segs=[];
  items.forEach((item,i)=>{
    const bH=(item[vk]/maxV)*cH, bx=pL+i*slot+slot*0.16, by=pT+cH-bH;
    const color=cf(item,i);
    const rr=Math.min(3,bH/2);
    ctx.fillStyle=color;
    ctx.beginPath();
    ctx.moveTo(bx,by+rr); ctx.quadraticCurveTo(bx,by,bx+rr,by);
    ctx.lineTo(bx+bW-rr,by); ctx.quadraticCurveTo(bx+bW,by,bx+bW,by+rr);
    ctx.lineTo(bx+bW,by+bH); ctx.lineTo(bx,by+bH); ctx.closePath(); ctx.fill();
    ctx.fillStyle='#7ab6d8';
    ctx.font=`${Math.max(8,Math.min(10,Math.floor(slot*0.85)))}px sans-serif`;
    ctx.textAlign='center';
    const lbl=item[lk].length>10?item[lk].slice(0,9)+'\u2026':item[lk];
    ctx.fillText(lbl, bx+bW/2, H-6);
    segs.push({color, label:item[lk], val:fmtKB(item[vk]), hit:(mx,my)=>mx>=bx&&mx<=bx+bW&&my>=by&&my<=by+bH});
  });
  setupCTT(canvas,segs);
  const leg=document.getElementById(lid); leg.innerHTML='';
  items.forEach((item,i)=>{
    const d=document.createElement('div'); d.className='li';
    d.innerHTML=`<span class="ld" style="background:${cf(item,i)}"></span>`+
      `<span>${item[lk]}</span><span class="lp">${fmtKB(item[vk])}</span>`;
    leg.appendChild(d);
  });
}

const driveColorPalette=['#1a9fff','#66bb6a','#f5a623','#ab47bc','#4fc3f7','#ef5350'];
const typeItems = Object.entries(BY_TYPE)
  .map(([k,v])=>({type:TYPE_INFO[k]?TYPE_INFO[k].short:k, key:k, bytes_kb:v.kb, count:v.count}))
  .sort((a,b)=>b.bytes_kb-a.bytes_kb);
const libItems = Object.entries(BY_LIB)
  .map(([k,v])=>({lib:k, bytes_kb:v.kb, count:v.count}))
  .sort((a,b)=>b.bytes_kb-a.bytes_kb);

function renderCharts() {
  drawPie('cPieType','lPieType', typeItems,'type','bytes_kb', x=>COLORS[x.key]||'#888');
  drawBar('cBarDrive','lBarDrive', libItems,'lib','bytes_kb',
    (_,i)=>driveColorPalette[i%driveColorPalette.length]);
  drawBar('cBarCount','lBarCount', typeItems,'type','count', x=>COLORS[x.key]||'#888');
}
renderCharts();
window.addEventListener('resize', renderCharts);

// ── FILTERS ─────────────────────────────────────────────────────────────────
let activeTypes = new Set(Object.keys(TYPE_INFO));
let activeDrive = '', searchTxt = '', sortCol = 'bytes_kb', sortDir = -1;

// Type buttons
const tbEl = document.getElementById('typeBtns');
Object.entries(TYPE_INFO).forEach(([k,info]) => {
  if (!DATA.some(r => r.type===k)) return;
  const cnt = DATA.filter(r=>r.type===k).length;
  const btn = document.createElement('button');
  btn.className = 'tbtn on';
  btn.style.cssText = `background:${info.color}22;border-color:${info.color};color:${info.color}`;
  btn.textContent = `${info.icon} ${info.short} (${cnt})`;
  btn.dataset.t = k;
  btn.addEventListener('click', () => {
    if (activeTypes.has(k)) { activeTypes.delete(k); btn.classList.remove('on'); btn.style.opacity='.4'; }
    else { activeTypes.add(k); btn.classList.add('on'); btn.style.opacity='1'; }
    render();
  });
  tbEl.appendChild(btn);
});

// Drive select
const dsel = document.getElementById('driveSel');
DRIVES.forEach(d => { const o=document.createElement('option'); o.value=d; o.textContent=d; dsel.appendChild(o); });
dsel.addEventListener('change', () => { activeDrive=dsel.value; render(); });
document.getElementById('search').addEventListener('input', e => { searchTxt=e.target.value.toLowerCase(); render(); });
function clearFilters() {
  activeTypes = new Set(Object.keys(TYPE_INFO)); activeDrive=''; searchTxt='';
  dsel.value=''; document.getElementById('search').value='';
  document.querySelectorAll('.tbtn').forEach(b => { b.classList.add('on'); b.style.opacity='1'; });
  render();
}

// ── TABLE ────────────────────────────────────────────────────────────────────
function srt(col) {
  if (sortCol===col) sortDir*=-1; else { sortCol=col; sortDir=-1; }
  document.querySelectorAll('th').forEach(th=>th.classList.remove('srt'));
  const th=document.querySelector(`th[data-c="${col}"]`); if(th) th.classList.add('srt');
  render();
}

function render() {
  let rows = DATA.filter(r => {
    if (!activeTypes.has(r.type)) return false;
    if (activeDrive && libShort(r.library) !== activeDrive) return false;
    if (searchTxt && !(r.name+r.path+r.appid+r.type+r.library).toLowerCase().includes(searchTxt)) return false;
    return true;
  });
  rows.sort((a,b) => {
    const av=a[sortCol]??'', bv=b[sortCol]??'';
    if (typeof av==='number') return (av-bv)*sortDir;
    return String(av).localeCompare(String(bv))*sortDir;
  });
  document.getElementById('rc').textContent = `${rows.length} of ${DATA.length}`;
  const tbody = document.getElementById('tbody');
  tbody.innerHTML = '';
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="6"><div class="empty"><div class="ei">&#x1F50E;</div>No entries match your filters.</div></td></tr>';
    return;
  }
  const riskBadge = {safe:'<span class="risk rs">&#x2713; Safe</span>',caution:'<span class="risk rc2">&#x26A0; Caution</span>',verify:'<span class="risk rv">&#x1F50D; Verify</span>',info:'<span class="risk ri">&#x2139; Active</span>'};
  rows.forEach((r,i) => {
    const info=TYPE_INFO[r.type]||{}, color=COLORS[r.type]||'#888';
    const risk=riskBadge[info.risk]||'';
    const ls=libShort(r.library);
    const pp=r.path.split('/').filter(Boolean).slice(-2).join('/');
    const tr=document.createElement('tr');
    if(i%2===0) tr.className='re';
    // type cell
    const tc=document.createElement('td');
    tc.innerHTML=`<span class="tbadge" style="background:${color}22;color:${color};border:1px solid ${color}55">${info.icon||'&#x25C6;'} ${info.short||r.type}</span>${risk}`;
    tc.querySelector('.tbadge').addEventListener('mouseenter', e=>typeTT(e,r.type));
    tc.querySelector('.tbadge').addEventListener('mouseleave', hideTT);
    tr.appendChild(tc);
    // appid
    const ac=document.createElement('td'); ac.className='aidc'; ac.textContent=r.appid;
    ac.addEventListener('mouseenter', e=>showTT(e,`<div class="tth">App ID</div><div class="ttb">${r.appid==='N/A'?'No AppID — orphaned game directory':r.appid}</div>`));
    ac.addEventListener('mouseleave', hideTT); tr.appendChild(ac);
    // name
    const nc=document.createElement('td'); nc.className='nc';
    nc.textContent=r.name.length>42?r.name.slice(0,41)+'\u2026':r.name;
    nc.addEventListener('mouseenter', e=>nameTT(e,r));
    nc.addEventListener('mouseleave', hideTT); tr.appendChild(nc);
    // size
    const sc=document.createElement('td'); sc.className='szc'; sc.textContent=r.size;
    sc.addEventListener('mouseenter', e=>sizeTT(e,r));
    sc.addEventListener('mouseleave', hideTT); tr.appendChild(sc);
    // drive
    const dc=document.createElement('td'); dc.textContent=ls; tr.appendChild(dc);
    // path - click to copy full path (browsers can't launch a file manager directly)
    const pc=document.createElement('td'); pc.className='pc'; pc.textContent='/'+pp; pc.title=r.path;
    pc.style.cursor='pointer';
    pc.style.textDecoration='underline';
    pc.style.color='#4fc3f7';
    pc.addEventListener('mouseenter', e=>pathTT(e,r));
    pc.addEventListener('mouseleave', hideTT);
    pc.addEventListener('click', ()=>copyPath(r.path));
    tr.appendChild(pc);
    tbody.appendChild(tr);
  });
}
render();
</script>
</body>
</html>
"""

if __name__ == '__main__':
    if len(sys.argv) < 5:
        print(f"Usage: {sys.argv[0]} <results.tsv> <scan_date> <version> <output.html>", file=sys.stderr)
        sys.exit(1)
    rows   = load_tsv(sys.argv[1])
    html   = generate_html(rows, sys.argv[2], sys.argv[3])
    with open(sys.argv[4], 'w', encoding='utf-8') as f:
        f.write(html)
    print(f"HTML report: {sys.argv[4]}")
PYEOF
    chmod +x "$HTMLGEN"
}

# Write the results parallel arrays to a TSV file for the HTML generator.
# Columns: type<TAB>appid<TAB>name<TAB>size_human<TAB>bytes_kb<TAB>path<TAB>library
function fWriteResultsTSV() {
    > "$RESULTS_TSV"
    for (( idx=0; idx < TOTAL_REMNANTS; idx++ )); do
        [ "${RES_REMOVED[$idx]}" = "1" ] && continue
        printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
            "${RES_TYPE[$idx]}" \
            "${RES_APPID[$idx]}" \
            "${RES_NAME[$idx]}" \
            "${RES_SIZE[$idx]}" \
            "${RES_BYTES[$idx]}" \
            "${RES_PATH[$idx]}" \
            "${RES_LIBRARY[$idx]}" \
            >> "$RESULTS_TSV"
    done
}

# Generate the HTML analysis report (without auto-opening)
function fGenerateHTML() {
    [ "$PYTHON_AVAILABLE" -ne 1 ] && return
    [ "$TOTAL_REMNANTS" -eq 0 ]   && return

    fWriteResultsTSV

    local html_file="$REPORT_DIR/nonsteam_cleaner_analysis_${REPORT_DATE}.html"
    local scan_date
    scan_date=$(date '+%Y-%m-%d %H:%M:%S')

    python3 "$HTMLGEN" "$RESULTS_TSV" "$scan_date" "$VERSION" "$html_file" 2>/dev/null

    if [ -f "$html_file" ]; then
        [ -n "$DEBUG" ] && echo "[log] HTML analysis report generated: $html_file"
        HTML_REPORT_FILE="$html_file"
        HTML_REPORT_DATE="$scan_date"
    fi
}

# Show HTML report with browser detection and user control
function fShowHTMLReport() {
    [ "$PYTHON_AVAILABLE" -ne 1 ] && return
    [ "$TOTAL_REMNANTS" -eq 0 ]   && return
    [ -z "$HTML_REPORT_FILE" ]    && return

    if [ "$BROWSER_AVAILABLE" -eq 1 ]; then
        # Use detected browser
        "$BROWSER_PATH" "$HTML_REPORT_FILE" 2>/dev/null &
        [ -n "$DEBUG" ] && echo "[log] Opening HTML report with: $BROWSER_PATH"
    else
        # Fallback: prompt user to choose browser
        if [ "$ZENITY_AVAILABLE" -eq 1 ]; then
            local browser_choice
            browser_choice=$(zenity --modal --list \
                --title="$lTITLE" \
                --text="$lBROWSER_PROMPT" \
                --width=400 --height=200 \
                --column="Browser" \
                "Firefox" \
                "Google Chrome" \
                "Chromium" \
                "Other")
            
            if [ "$browser_choice" = "Firefox" ]; then
                firefox "$HTML_REPORT_FILE" 2>/dev/null &
            elif [ "$browser_choice" = "Google Chrome" ]; then
                google-chrome "$HTML_REPORT_FILE" 2>/dev/null &
            elif [ "$browser_choice" = "Chromium" ]; then
                chromium "$HTML_REPORT_FILE" 2>/dev/null &
            elif [ "$browser_choice" = "Other" ]; then
                local custom_browser
                custom_browser=$(zenity --modal --entry \
                    --title="$lTITLE" \
                    --text="$lBROWSER_CUSTOM" \
                    --width=400)
                if [ -n "$custom_browser" ]; then
                    $custom_browser "$HTML_REPORT_FILE" 2>/dev/null &
                fi
            fi
        else
            # Terminal fallback
            echo "[INFO] HTML report generated: $HTML_REPORT_FILE"
            echo "[INFO] No browser detected. Please open it manually."
            echo "[INFO] Command: firefox $HTML_REPORT_FILE"
        fi
    fi
}

# Cleanup: close the progress dialog if still open (e.g. an error exited the script
# early) and remove the temp directory (registered via trap)
function fCleanup() {
    fStopProgressDialog
    fStopKeepOnTop
    rm -rf "$TMPDIR_SGF" 2>/dev/null
}
trap fCleanup EXIT


#########################################
##      MAIN
#########################################

# --- Parse command-line flags ---
for _arg in "$@"; do
    case "$_arg" in
        --no-api|--offline)  FLAG_NO_API=1 ;;
        --no-deep-scan)      FLAG_DEEP_SCAN=0 ;;
        --terminal-nav|--console-nav) FLAG_TERMINAL_NAV=1 ;;
        --delete-safe)       FLAG_DELETE_SAFE=1 ;;
        --yes)                FLAG_ASSUME_YES=1 ;;
        --safety=*)
            SAFETY_FILTER="${_arg#*=}"
            case "$SAFETY_FILTER" in
                all|safe|caution|verify|info) ;;
                *)
                    echo "[WARN] Invalid --safety value '$SAFETY_FILTER'. Using 'all'."
                    SAFETY_FILTER="all"
                    ;;
            esac
            ;;
        --deep-max-depth=*)
            SCAN_MAX_DEPTH="${_arg#*=}"
            [[ "$SCAN_MAX_DEPTH" =~ ^[0-9]+$ ]] || SCAN_MAX_DEPTH=6
            ;;
        --debug)             DEBUG=1 ;;
        --help|-h)
            echo "Usage: $0 [--no-api] [--no-deep-scan] [--deep-max-depth=N] [--safety=all|safe|caution|verify|info] [--terminal-nav] [--delete-safe] [--yes] [--debug]"
            echo "  --no-api        Disable Steam Store API name lookups"
            echo "  --no-deep-scan  Disable full-drive deep scan for non-Steam remnants"
            echo "  --deep-max-depth=N  Max find depth for deep scan (default: 6)"
            echo "  --safety=LEVEL  Filter results by category: all|safe|caution|verify|info"
            echo "                  ('info' = identified non-Steam games, not deletable)"
            echo "  --terminal-nav  Show interactive terminal navigator to open/delete by index"
            echo "  --delete-safe   After scanning, delete every 'safe' item (asks to type"
            echo "                  DELETE to confirm unless --yes is also given). Never"
            echo "                  touches 'caution', 'verify', or 'info' items. Uses the"
            echo "                  desktop Trash when available, so deletions are reversible."
            echo "  --yes           Skip the confirmation prompt for --delete-safe"
            echo "  --debug         Enable verbose log output"
            echo "Report is saved in the same directory as this script. By default nothing"
            echo "is ever deleted — deletion only happens via --delete-safe or an explicit"
            echo "action in the GUI / terminal navigator."
            exit 0
            ;;
    esac
done

# Keep only the last 10 reports (older ones + their HTML companions are pruned)
fCleanupOldReports

# 1. Language strings
fLanguage

# 2. Check dependencies, validate Steam path
fCheckDependencies

# 3. Welcome dialog
if [ "$ZENITY_AVAILABLE" -eq 1 ]; then
    zenity --modal --timeout 3 --title="$lTITLE" --info --no-markup \
        --text "$lWELCOME" --width=360 --height=130 2>/dev/null
fi

# 3a. Keep every dialog in front of other windows for the rest of the run
fStartKeepOnTop

# 3b. Live progress dialog — the only visible feedback when launched by double-click
# from a file manager (no terminal window attached in that case). Stopped again
# right before the results are printed/shown.
fStartProgressDialog

# 4. Python helpers (shortcuts.vdf parser + HTML analysis generator + grouped GTK list)
if [ "$PYTHON_AVAILABLE" -eq 1 ]; then
    fSetupPythonHelper
    fSetupAppInfoHelper
    fSetupHTMLGen
    fCheckGtkAvailable
    [ "$GTK_LIST_AVAILABLE" -eq 1 ] && fSetupGtkListHelper
fi

# 5. Discover all active Steam libraries
[ -n "$DEBUG" ] && echo "[log] Discovering libraries..."
fFindLibraries
fDiscoverScanRoots
fStatus "Discovered ${#LIBRARIES[@]} active Steam libraries and ${#SCAN_ROOTS[@]} scan roots"

# 6. Build global name map (ACF manifests + shortcuts.vdf)
[ -n "$DEBUG" ] && echo "[log] $lBUILDING_MAP"
echo -e "${C_DIM}$lBUILDING_MAP${C_RESET}"
fBuildNameMap
fLoadAppInfoNames
fLoadShortcutMeta
fBuildCompatToolMapping
fStatus "Name map ready. Starting remnant scan..."

# 7. Scan every active library for remnants
echo -e "${C_DIM}$lSCANNING${C_RESET}"
for _lib in "${LIBRARIES[@]}"; do
    [ -n "$DEBUG" ] && echo "[log] Scanning: $_lib"
    fScanLibrary "$_lib"
done
fScanSteamCacheJunk

# 7b. Deep scan for extra libraries and non-Steam prefixes on mounted drives
if [ "$FLAG_DEEP_SCAN" -eq 1 ]; then
    [ -n "$DEBUG" ] && echo "[log] Deep scan enabled (max depth: $SCAN_MAX_DEPTH)"
    fStatus "Deep scan enabled (max depth: $SCAN_MAX_DEPTH)"
    fDeepScanExtraSteamLibraries
    fDeepScanNonSteamPrefixes
fi

# 7c. Now that LIBRARIES/SCAN_ROOTS are final, build the allow-list deletion targets
# must fall under (see the DELETION ENGINE section) — needed regardless of whether
# a delete flag was passed, since the interactive GUI/terminal navigator can trigger
# deletion later in this same run.
fBuildSafeDeleteRoots
fStopProgressDialog

# 8. Print and save the report (terminal + file)
fPrintResults

# 8b. Optional non-interactive cleanup of everything marked "safe"
if [ "$FLAG_DELETE_SAFE" -eq 1 ]; then
    fRunDeleteSafe
fi

# 9. HTML analysis report (charts, tooltips, filters) — opens in browser
fGenerateHTML

# 10. Interactive GUI: full list with open-directory support
fShowGUI

# 11. Optional terminal navigator (or fallback when GUI is unavailable)
if [ "$FLAG_TERMINAL_NAV" -eq 1 ] || [ "$ZENITY_AVAILABLE" -ne 1 ]; then
    fShowTerminalNavigator
fi

exit 0
