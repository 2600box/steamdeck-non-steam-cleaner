"""Read-only Valve KeyValues readers.

The appinfo record layouts are based on the upstream cleaner's local name
resolver. Appinfo names are advisory and never provide ownership evidence.
"""
import re
import struct


def text_vdf(data):
    tokens = re.compile(r'\s+|//[^\n]*|"((?:\\.|[^"\\])*)"|([{}])|([^\s"{}]+)')
    items = []
    pos = 0
    while pos < len(data):
        match = tokens.match(data, pos)
        if not match:
            raise ValueError("Invalid text KeyValues token")
        pos = match.end()
        if match[1] is not None:
            items.append((False, re.sub(r'\\(["\\])', r'\1', match[1])))
        elif match[2]:
            items.append((True, match[2]))
        elif match[3]:
            items.append((False, match[3]))
    stream = iter(items)

    def obj(nested=False, depth=0):
        if depth > 64:
            raise ValueError("Text KeyValues nesting exceeds limit")
        result = {}
        for syntax, key in stream:
            if syntax:
                if key == "}" and nested:
                    return result
                raise ValueError("Unexpected KeyValues brace")
            token = next(stream, None)
            if token is None or token == (True, "}"):
                raise ValueError("Missing KeyValues value")
            value = obj(True, depth + 1) if token == (True, "{") else token[1]
            key = key.casefold()
            if key in result:
                if isinstance(value, dict) and isinstance(result[key], dict):
                    overlap = value.keys() & result[key].keys()
                    if overlap:
                        raise ValueError("Conflicting KeyValues sections")
                    value = {**result[key], **value}
                elif value != result[key]:
                    raise ValueError("Conflicting KeyValues fields")
            result[key] = value
        if nested:
            raise ValueError("Unterminated KeyValues object")
        return result

    return obj()


class BinaryReader:
    def __init__(self, data, table=None):
        self.data = data
        self.table = table
        self.pos = 0

    def take(self, count):
        end = self.pos + count
        if end > len(self.data):
            raise ValueError("Truncated binary KeyValues")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def uint(self):
        return struct.unpack("<I", self.take(4))[0]

    def string(self):
        end = self.data.index(b"\0", self.pos)
        return self.take(end + 1 - self.pos)[:-1].decode("utf-8", "surrogateescape")

    def object(self, depth=0, end_types=(8,)):
        if depth > 64:
            raise ValueError("Binary KeyValues nesting exceeds limit")
        result = {}
        while True:
            kind = self.take(1)[0]
            if kind in end_types:
                return result
            if self.table is None:
                key = self.string().casefold()
            else:
                index = self.uint()
                if index >= len(self.table):
                    raise ValueError("Invalid appinfo string index")
                key = self.table[index].casefold()
            if key in result:
                raise ValueError("Duplicate binary KeyValues field")
            if kind == 0:
                value = self.object(depth + 1, end_types)
            elif kind == 1:
                value = self.string()
            elif kind == 2:
                value = self.uint()
            elif kind in (3, 4, 6):
                value = self.take(4)
            elif kind in (7, 10):
                value = self.take(8)
            else:
                raise ValueError(f"Unsupported binary KeyValues type {kind}")
            result[key] = value


def shortcuts(data):
    reader = BinaryReader(data)
    obj = reader.object()
    if reader.pos != len(data) or set(obj) != {"shortcuts"} or not isinstance(obj["shortcuts"], dict):
        raise ValueError("Invalid shortcuts.vdf envelope")
    return obj["shortcuts"]


def appinfo(data):
    reader = BinaryReader(data)
    magic = reader.uint()
    reader.uint()  # universe
    table = None
    limit = len(data)
    if magic == 0x07564429:
        limit, = struct.unpack("<Q", reader.take(8))
        if not reader.pos <= limit <= len(data) - 4:
            raise ValueError("Invalid appinfo string table offset")
        names = BinaryReader(data[limit:])
        count = names.uint()
        if count > len(names.data):
            raise ValueError("Invalid appinfo string count")
        table = [names.string() for _ in range(count)]
    elif magic not in (0x07564427, 0x07564428):
        raise ValueError("Unsupported appinfo version")
    header_size = 40 if magic == 0x07564427 else 60
    result = {}
    while reader.pos < limit:
        appid = reader.uint()
        if not appid:
            return result
        size = reader.uint()
        if size <= header_size or reader.pos + size > limit:
            raise ValueError("Invalid appinfo record size")
        record = BinaryReader(reader.take(size)[header_size:], table)
        try:
            obj = record.object(end_types=(8, 11))
            value = obj.get("appinfo", obj).get("common", {}).get("name")
        except (ValueError, AttributeError):
            continue  # version-specific fields in an advisory record
        if isinstance(value, str) and value:
            result[appid] = value
    raise ValueError("Missing appinfo terminator")
