# deckcleanlib/steam_live.py
"""Bounded, loopback-only access to the running Steam shortcut API."""
import base64
from dataclasses import dataclass
import hashlib
from http.client import HTTPConnection, HTTPException, HTTPResponse
import json
import os
import re
import socket
import struct
import time
from urllib.parse import urlsplit

from .fs import Refusal
from .steam import Shortcut

_ADDRESS = ("127.0.0.1", 8080)
_LIMIT = 1 << 20
_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _target():
    # Ignore proxies, redirects and advertised network destinations.
    conn = HTTPConnection(*_ADDRESS, timeout=3)
    try:
        conn.request("GET", "/json")
        with conn.getresponse() as response:
            if response.status != 200:
                raise Refusal("Steam's local client interface is unavailable.")
            raw = response.read(_LIMIT + 1)
    finally:
        conn.close()
    if len(raw) > _LIMIT:
        raise Refusal("Steam's target list is too large.")
    targets = json.loads(raw)
    if not isinstance(targets, list):
        raise Refusal("Unexpected Steam target list.")
    matches = [t for t in targets if isinstance(t, dict) and t.get("title") == "SharedJSContext"]
    if len(matches) != 1:
        raise Refusal("Expected one Steam SharedJSContext. Check Steam or exit it completely.")
    target = matches[0]
    endpoint = urlsplit(str(target.get("webSocketDebuggerUrl", "")))
    if (endpoint.scheme != "ws" or endpoint.netloc not in {"localhost:8080", "127.0.0.1:8080"}
            or endpoint.query or endpoint.fragment
            or not re.fullmatch(r"/devtools/page/[a-zA-Z0-9_-]+", endpoint.path)
            or target.get("id") != endpoint.path.split("/")[-1]):
        raise Refusal("Unexpected Steam client endpoint.")
    return endpoint.path


def _send(sock, opcode, data):
    size = len(data)
    if size > _LIMIT:
        raise Refusal("Steam request exceeds size limit.")
    header = bytes([0x80 | opcode])
    if size < 126:
        header += bytes([0x80 | size])
    elif size < 65536:
        header += b"\xfe" + struct.pack("!H", size)
    else:
        header += b"\xff" + struct.pack("!Q", size)
    mask = os.urandom(4)
    sock.sendall(header + mask + bytes(v ^ mask[i % 4] for i, v in enumerate(data)))


def _reply(sock, stream):
    deadline = time.monotonic() + 8
    data = bytearray()
    fragmented = False

    def take(size):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refusal("Steam reply timed out.")
        sock.settimeout(remaining)
        chunk = stream.read(size)
        if len(chunk) != size:
            raise Refusal("Steam disconnected.")
        return chunk

    # Accept only bounded text messages. DevTools can send events before the reply.
    for _ in range(128):
        flags, size = take(2)
        opcode = flags & 15
        if flags & 0x70 or size & 0x80 or opcode not in (0, 1, 9, 10):
            raise Refusal("Unexpected Steam WebSocket frame.")
        if opcode >= 8 and (size > 125 or not flags & 128):
            raise Refusal("Invalid WebSocket control message.")
        if size in (126, 127):
            size = int.from_bytes(take(2 if size == 126 else 8), "big")
        if len(data) + size > _LIMIT:
            raise Refusal("Steam reply exceeds size limit.")
        payload = take(size)
        if opcode == 9:
            _send(sock, 10, payload)
            continue
        if opcode == 10:
            continue
        if (opcode == 0) != fragmented:
            raise Refusal("Invalid Steam message sequence.")
        data.extend(payload)
        fragmented = not (flags & 128)
        if not fragmented:
            message = json.loads(data)
            data.clear()
            if isinstance(message, dict) and message.get("id") == 1:
                result = message.get("result")
                if isinstance(result, dict) and "exceptionDetails" not in result:
                    value = result.get("result")
                    if isinstance(value, dict) and isinstance(value.get("value"), str):
                        return value["value"]
                raise Refusal("Steam did not accept the shortcut API request.")
    raise Refusal("Missing Steam API response.")


def _request(path, expression):
    key = base64.b64encode(os.urandom(16))
    accept = base64.b64encode(hashlib.sha1(key + _GUID).digest()).decode("ascii")
    with socket.create_connection(_ADDRESS, timeout=3) as sock:
        sock.sendall(b"GET " + path.encode("ascii") + b" HTTP/1.1\r\nHost: 127.0.0.1:8080\r\n"
                     b"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                     b"Sec-WebSocket-Key: " + key + b"\r\n\r\n")
        with HTTPResponse(sock) as response:
            response.begin()
            if (response.status != 101 or response.getheader("Upgrade", "").lower() != "websocket"
                    or response.getheader("Sec-WebSocket-Accept") != accept):
                raise Refusal("Steam refused the local client connection.")
            params = {"expression": expression, "returnByValue": True, "awaitPromise": True}
            _send(sock, 1, json.dumps({"id": 1, "method": "Runtime.evaluate", "params": params}).encode())
            return _reply(sock, response.fp)


# Check again inside the same JS turn as removal. Only a fixed operation is
# exposed. All shortcut fields are JSON data, never fragments of source code.
_ACTION = r"""
(async ({id, user, title, exe, work, options, remove, expires}) => {
    const apps = globalThis.SteamClient?.Apps, store = globalThis.appStore;
    const active = () => globalThis.App?.m_CurrentUser?.strSteamID === user
        && globalThis.appStore === store && store.m_bIsInitialized !== false;
    if (!apps || !store || typeof store.GetAppOverviewByAppID !== "function" ||
        typeof apps.RegisterForAppDetails !== "function" || typeof apps.RemoveShortcut !== "function")
        return "api";
    const lookup = () => store.GetAppOverviewByAppID(id);
    const valid = a => a?.appid === id && a.app_type === 1073741824 && a.display_name === title
        && (typeof a.BIsShortcut !== "function" || a.BIsShortcut());
    if (!active()) return "account";
    if (!valid(lookup())) return "identity";
    let handle, timer, d;
    try {
        d = await new Promise(resolve => {
            timer = setTimeout(() => resolve(null), 2500);
            handle = apps.RegisterForAppDetails(id, value => {
                if (typeof value?.strShortcutExe === "string") resolve(value);
            });
        });
    } finally {
        clearTimeout(timer);
        if (typeof handle === "function") handle();
        else handle?.unregister?.();
    }
    if (!d || (d.unAppID != null && d.unAppID !== id)) return "details";
    if (d.strShortcutExe !== exe || (d.strShortcutStartDir ?? "") !== work) return "launch";
    const launch = d.strShortcutLaunchOptions ?? "";
    if (launch || options) {
        const bytes = new TextEncoder().encode(launch);
        const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
        if (Array.from(digest, b => b.toString(16).padStart(2, "0")).join("") !== options)
            return "launch";
    }
    if (!active() || !valid(lookup())) return "identity";
    if (!remove) return "verified";
    if (Date.now() > expires) return "expired";
    apps.RemoveShortcut(id);
    for (let i = 0; i < 30; i++) {
        await new Promise(resolve => setTimeout(resolve, 100));
        if (!active()) return "account";
        if (lookup() == null) return "removed";
    }
    return "pending";
})
"""


def _expression(shortcut, remove):
    args = {"id": shortcut.appid, "user": str(76561197960265728 + int(shortcut.account)),
            "title": shortcut.title, "exe": shortcut.exe, "work": shortcut.startdir,
            # Launch options can contain secrets. Never embed them in a debug request.
            "options": hashlib.sha256(os.fsencode(shortcut.options)).hexdigest() if shortcut.options else "",
            "remove": remove, "expires": int(time.time() * 1000) + 4000}
    return _ACTION + "(" + json.dumps(args, ensure_ascii=True) + ")"


@dataclass(frozen=True)
class LiveShortcut:
    shortcut: Shortcut
    target: str

    @classmethod
    def review(cls, shortcut):
        try:
            session = cls(shortcut, _target())
        except (OSError, ValueError, HTTPException, RecursionError) as exc:
            raise Refusal("Steam is running but its local interface is unavailable. "
                          "Exit Steam, refresh with F5 and review again.") from exc
        session.check()
        return session

    def check(self, *, remove=False):
        try:
            if _target() != self.target:
                raise Refusal("Steam session changed. Refresh with F5 and review again.")
            result = _request(self.target, _expression(self.shortcut, remove))
        except (OSError, ValueError, HTTPException, RecursionError) as exc:
            raise Refusal("Lost contact with Steam. Check the library before retrying.") from exc
        if result != ("removed" if remove else "verified"):
            reasons = {"identity": "The live entry is missing or differs from the reviewed non-Steam game.",
                       "account": "Could not verify the active Steam account.",
                       "details": "Steam did not confirm the shortcut details.",
                       "launch": "The live executable, working directory or launch options differ.",
                       "pending": "Steam has not confirmed removal. Check the library before retrying."}
            raise Refusal(reasons.get(result, "Steam could not verify the shortcut request."))
