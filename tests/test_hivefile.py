"""Reading a registry hive file: against winreg, on a hive Windows itself wrote."""

import ctypes
import os
import shutil
import sys
import tempfile
import unittest
import winreg
from ctypes import wintypes as wt

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)
import hivefile  # noqa: E402

advapi32 = ctypes.WinDLL("advapi32")
advapi32.RegLoadAppKeyW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.HKEY), wt.DWORD, wt.DWORD, wt.DWORD]
advapi32.RegSetValueExW.argtypes = [wt.HKEY, wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_char_p, wt.DWORD]
advapi32.RegCloseKey.argtypes = [wt.HKEY]


def wide(text):
    return text.encode("utf-16-le", "surrogatepass")


VALUES = [   # name, type, bytes: everything winreg treats in a way of its own
    ("", 1, wide("the default\0")), ("text", 1, wide("C:\\x\0")), ("no end", 1, wide("abc")), ("empty", 1, b""),
    ("only end", 1, wide("\0")), ("two in one", 1, wide("a\0b\0")), ("odd", 1, wide("ab") + b"\x41"),
    ("expand", 2, wide("%PATH%\0")), ("ünï 漢字", 1, wide("漢字 \U0001F600\0")), ("half a pair", 1, wide("\ud83d\0")),
    ("number", 4, b"\1\2\3\4"), ("no number", 4, b""), ("big number", 11, b"\1\2\3\4\5\6\7\x88"),
    ("other end", 5, b"\0\0\0\1"), ("bytes", 3, bytes(range(256))), ("no bytes", 3, b""), ("four", 3, b"abcd"),
    ("five", 3, b"abcde"), ("no type", 0, b"xyz"), ("odd type", 0x12345, b"xyz"),
    ("list", 7, wide("a\0b\0\0")), ("list, one end", 7, wide("a\0b\0")), ("list, no end", 7, wide("a\0b")),
    ("no list", 7, b""), ("empty list", 7, wide("\0")), ("two ends", 7, wide("\0\0")), ("a gap", 7, wide("a\0\0b\0\0")),
    ("just fits", 3, b"q" * 16344), ("just over", 3, b"r" * 16345), ("large", 3, os.urandom(300_000)),
    ("large text", 1, wide("long " * 20_000 + "\0"))]


class HiveFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """A hive of its own, not part of the registry (RegLoadAppKey)."""
        cls.tmp = tempfile.mkdtemp()
        cls.path = os.path.join(cls.tmp, "test.hive")
        root = wt.HKEY()
        rc = advapi32.RegLoadAppKeyW(cls.path, ctypes.byref(root), winreg.KEY_ALL_ACCESS, 0, 0)
        if rc:
            raise ctypes.WinError(rc)
        with winreg.CreateKey(root.value, "Values") as k:
            for name, typ, raw in VALUES:
                assert not advapi32.RegSetValueExW(int(k), name, 0, typ, raw, len(raw)), name
            cls.values = {n: (t, d) for n, d, t in (winreg.EnumValue(k, i) for i in range(len(VALUES)))}
        for i in range(3000):   # enough for a list of lists
            winreg.CloseKey(winreg.CreateKey(root.value, f"Many\\Key {i}"))
        winreg.CloseKey(winreg.CreateKey(root.value, "Ünï 漢字\\Inner"))
        winreg.CloseKey(winreg.CreateKey(root.value, "Gone"))
        winreg.DeleteKey(root.value, "Gone")
        advapi32.RegCloseKey(root.value)
        cls.hive = hivefile.HiveFile(cls.path)

    @classmethod
    def tearDownClass(cls):
        cls.hive.close()
        shutil.rmtree(cls.tmp, True)

    def test_values_are_what_winreg_gives(self):
        values, subkeys = self.hive.read("Values")
        self.assertEqual(subkeys, [])
        self.assertEqual(set(values), {name for name, _typ, _raw in VALUES})
        for name in values:
            with self.subTest(value=name):
                self.assertEqual(values[name], self.values[name])

    def test_keys_are_found_in_any_case_and_missing_ones_are_none(self):
        self.assertEqual(sorted(self.hive.read("")[1]), ["Many", "Values", "Ünï 漢字"])
        self.assertEqual(sorted(self.hive.read("many")[1]), sorted(f"Key {i}" for i in range(3000)))
        self.assertEqual(self.hive.read("MANY\\key 2999"), ({}, []))
        self.assertEqual(self.hive.read("üNÏ 漢字"), ({}, ["Inner"]))
        for sub in ("Gone", "Many\\Key 3000", "Values\\text"):
            self.assertIsNone(self.hive.read(sub))

    def test_a_damaged_file_is_an_error_not_a_missing_key(self):
        path = os.path.join(self.tmp, "damaged.hive")
        with open(self.path, "rb") as f:
            data = f.read()
        with open(path, "wb") as f:
            f.write(data[:8192])
        hive = hivefile.HiveFile(path)
        try:
            with self.assertRaises(OSError):
                hive.read("Values")
        finally:
            hive.close()
        with open(path, "wb") as f:
            f.write(b"not a hive")
        with self.assertRaises(OSError):
            hivefile.HiveFile(path)


if __name__ == "__main__":
    unittest.main()
