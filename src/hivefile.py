"""Reads a registry hive file (the "regf" format) without asking Windows to
open it: RegLoadAppKey refuses copies of SOFTWARE and SYSTEM, and RegLoadKey
is refused on some versions of Windows. Values come back as winreg gives them.

A hive is a header of 4,096 bytes and then cells, each named by its offset
after the header. A key's cell names the cells of its subkey and value lists."""

import mmap
import struct
import winreg

BASE = 4096          # where cells start; a cell's own first 4 bytes are its size
BIG = 16344          # the most data one cell holds; more is in several
COMPRESSED_KEY, COMPRESSED_VALUE = 0x20, 0x1   # the name has one byte for each letter


def decode(typ, raw):
    """A value's bytes as winreg would return them."""
    if typ in (winreg.REG_DWORD, winreg.REG_QWORD):
        size = 4 if typ == winreg.REG_DWORD else 8
        return int.from_bytes(raw[:size], "little")
    if typ in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or typ == winreg.REG_MULTI_SZ and raw:
        text = raw[:len(raw) // 2 * 2].decode("utf-16-le", "surrogatepass")
        if typ != winreg.REG_MULTI_SZ:
            return text.split("\0", 1)[0]
        if text.endswith("\0"):   # the one that ends the list
            text = text[:-1]
        if not text:
            return []
        return (text[:-1] if text.endswith("\0") else text).split("\0")
    return bytes(raw) or None


class HiveFile:
    def __init__(self, path):
        with open(path, "rb") as f:
            self.data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        if self.data[:4] != b"regf":
            self.close()
            raise OSError(f"{path} is not a registry hive")
        self.root, = struct.unpack_from("<I", self.data, 36)
        self.lists = {}   # a key's offset -> {subkey name in lower case: (name, offset)}

    def close(self):
        self.data.close()

    def _cell(self, at):
        size, = struct.unpack_from("<i", self.data, BASE + at)
        if size >= 0:
            raise ValueError(f"cell {at:#x} is not in use")
        return self.data[BASE + at + 4:BASE + at - size]

    def _offsets(self, at):
        """The keys in a subkey list, which can be a list of lists."""
        cell = self._cell(at)
        kind, (count,) = cell[:2], struct.unpack_from("<H", cell, 2)
        step = {b"lf": 8, b"lh": 8, b"li": 4, b"ri": 4}[kind]
        found = [struct.unpack_from("<I", cell, 4 + i * step)[0] for i in range(count)]
        return [x for sub in found for x in self._offsets(sub)] if kind == b"ri" else found

    def _name(self, cell, start, length, one_byte):
        raw = cell[start:start + length]
        return raw.decode("latin-1") if one_byte else raw.decode("utf-16-le", "surrogatepass")

    def _subkeys(self, at):
        if at not in self.lists:
            cell = self._cell(at)
            count, _volatile, subkeys = struct.unpack_from("<III", cell, 20)
            found = {}
            for x in self._offsets(subkeys) if count else ():
                key = self._cell(x)
                flags, length = struct.unpack_from("<H", key, 2)[0], struct.unpack_from("<H", key, 72)[0]
                name = self._name(key, 76, length, flags & COMPRESSED_KEY)
                found[name.lower()] = name, x
            self.lists[at] = found
        return self.lists[at]

    def _value(self, at):
        cell = self._cell(at)
        length, size, where, typ, flags = struct.unpack_from("<HIIIH", cell, 2)
        name = self._name(cell, 20, length, flags & COMPRESSED_VALUE)
        if size & 0x80000000:   # up to 4 bytes are kept where the offset would be
            raw = cell[8:8 + (size & 0x7FFFFFFF)]
        elif not size:
            raw = b""
        else:
            raw = self._cell(where)
            if size > BIG and raw[:2] == b"db":
                count, parts = struct.unpack_from("<HI", raw, 2)
                raw = b"".join(self._cell(x)[:BIG] for x in struct.unpack_from(f"<{count}I", self._cell(parts)))
            if len(raw) < size:
                raise ValueError(f"the data of {name} is cut short")
            raw = raw[:size]
        return name, typ, decode(typ, raw)

    def read(self, sub):
        """({value name: (type, data)}, [subkey names]) of a key, or None if it is not there."""
        try:
            at = self.root
            for part in sub.split("\\") if sub else ():
                hit = self._subkeys(at).get(part.lower())
                if hit is None:
                    return None
                at = hit[1]
            count, where = struct.unpack_from("<II", self._cell(at), 36)
            cells = struct.unpack_from(f"<{count}I", self._cell(where)) if count else ()
            values = {name: (typ, data) for name, typ, data in map(self._value, cells)}
            return values, [name for name, _at in self._subkeys(at).values()]
        except (struct.error, ValueError, KeyError, IndexError) as e:
            raise OSError(f"the copy of the registry is damaged at {sub or 'its root'} ({e})") from e
