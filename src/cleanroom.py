"""cleanroom: record exactly what one command changes, then undo it exactly. Part of Sonar.

    cleanroom run -- pip install spandrel
    cleanroom undo
    cleanroom verify

How it works:
- `run` asks for administrator rights once (Windows' consent prompt). An
  elevated helper takes a shadow copy of the drive (VSS) and starts a kernel
  event trace (ETW) of file, registry and process events. The command itself
  then runs as you, not as administrator. When it and every process it
  started have exited, the trace is stopped and read back in time order.
  Only events from the command's own process tree count, so background noise
  from Windows and other programs is left out.
- Every file and registry entry the tree touched is compared with the shadow
  copy: what is different is the session's record.
- `undo` shows the full list, warns about anything changed since, asks, then
  (with administrator rights again) restores only the recorded entries.
  Everything it removes or overwrites is kept in the session's undo-backup
  folder first. The shadow copy is deleted after a successful undo.
- `verify` checks every recorded change is reverted and nothing new from the
  session window sits in the usual leftover places.

Writes happen only in `undo` (and the session folder). regsearch.py itself
stays read-only.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import datetime as _dt
import hashlib
import json
import os
import shutil
import stat as _stat
import subprocess
import sys
import time
import traceback
import winreg

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import hivefile  # noqa: E402
import regsearch as rs  # noqa: E402

SESSIONS = os.path.join(rs.DATA_DIR, "cleanroom")
CREATE_NO_WINDOW = 0x08000000
CREATE_SUSPENDED = 0x00000004

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
kernel32.CreateJobObjectW.restype = wt.HANDLE
kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
kernel32.QueryInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p]
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.QueryDosDeviceW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.CreateFileW.restype = wt.HANDLE
kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
kernel32.GetFinalPathNameByHandleW.restype = wt.DWORD
kernel32.GetFinalPathNameByHandleW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
INVALID_HANDLE = wt.HANDLE(-1).value
ntdll.NtResumeProcess.argtypes = [wt.HANDLE]
advapi32.RegSaveKeyExW.argtypes = [wt.HKEY, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD]
advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
advapi32.LookupPrivilegeValueW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p]
advapi32.AdjustTokenPrivileges.argtypes = [wt.HANDLE, wt.BOOL, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                           ctypes.c_void_p]
advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
    wt.LPCWSTR, wt.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
kernel32.GetCurrentProcess.restype = wt.HANDLE
kernel32.LocalFree.argtypes = [ctypes.c_void_p]


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def is_admin():
    try:
        return bool(shell32.IsUserAnAdmin())
    except OSError:
        return False


def now_text(t=None):
    return _dt.datetime.fromtimestamp(t or time.time()).strftime("%Y-%m-%d %H:%M:%S")


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def peak_memory_mb():
    class PMC(ctypes.Structure):
        _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]
    pmc = PMC()
    pmc.cb = ctypes.sizeof(PMC)
    psapi = ctypes.WinDLL("psapi")
    psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD]
    kernel32.GetCurrentProcess.restype = wt.HANDLE
    psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return round(pmc.PeakWorkingSetSize / 1048576, 1)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _st_is_link(st):
    """A symlink or a junction. Neither is ever followed: what it points to
    was not made by the session, even when the link was."""
    return _stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == rs.JUNCTION_TAG


def is_link(path):
    try:
        return _st_is_link(os.lstat(path))
    except OSError:
        return False


def fingerprint(path):
    """{'dir', 'size', 'mtime'} of a file or folder, None if it is not there.
    A symlink or junction also gets 'link': True, and never counts as a folder,
    so nothing walks through it."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return None
    if _st_is_link(st):
        return {"dir": False, "link": True, "size": 0, "mtime": st.st_mtime_ns}
    return {"dir": _stat.S_ISDIR(st.st_mode), "size": 0 if _stat.S_ISDIR(st.st_mode) else st.st_size,
            "mtime": st.st_mtime_ns}


def _final_path(path):
    """The path Windows opens for path, or None if it cannot be opened. A link
    in the last part is not followed: the path is of the link itself."""
    h = kernel32.CreateFileW(path, 0x80, 7, None, 3, 0x02000000 | 0x00200000, None)
    # FILE_READ_ATTRIBUTES, share all, OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT
    if h in (None, INVALID_HANDLE):
        return None
    try:
        size = 1024
        while True:
            buf = ctypes.create_unicode_buffer(size)
            n = kernel32.GetFinalPathNameByHandleW(h, buf, size, 0)
            if n == 0:
                return None
            if n < size:
                break
            size = n + 1
    finally:
        kernel32.CloseHandle(h)
    p = buf.value
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    return p[4:] if p.startswith("\\\\?\\") else p


def real_path(path):
    """Where path really is on disk. A shadow copy holds each file only there.
    A bind link (how a packaged app's AppData folders can show at the usual
    place, for every program) or a junction or symlink above the path shows
    the file somewhere else. For a path that is not there now, its nearest
    folder that is gives the answer."""
    head, rest = path, []
    while True:
        final = _final_path(head)
        if final is not None:
            break
        parent, name = os.path.split(head)
        if not name or parent == head:
            return path
        rest.append(name)
        head = parent
    real = os.path.join(final, *reversed(rest))
    return path if os.path.normcase(real) == os.path.normcase(path) else real


def _made_before(path, t):
    """True if path was created before time t. A file moved from elsewhere
    keeps its creation time."""
    st = os.lstat(path)
    return getattr(st, "st_birthtime", st.st_ctime) < t


def file_id(path):
    """The number the drive knows a file or folder by, None if it is not
    there. It stays the same when the file is renamed or moved on its drive,
    and is the same in a shadow copy."""
    try:
        return os.lstat(path).st_ino or None
    except OSError:
        return None


def enc_value(typ, data):
    """A registry value as JSON: [type, data] with bytes as {'b64': ...}."""
    if isinstance(data, (bytes, bytearray)):
        data = {"b64": base64.b64encode(bytes(data)).decode()}
    return [typ, data]


def dec_value(v):
    typ, data = v
    if isinstance(data, dict) and "b64" in data:
        data = base64.b64decode(data["b64"])
    return typ, data


def depth(path):
    return path.count("\\")


# --------------------------------------------------------------------------
# Paths: NT device names <-> drive letters, kernel registry names <-> HKCU/HKLM
# --------------------------------------------------------------------------

def device_map():
    """{'\\device\\harddiskvolume3': 'C:'} for every drive letter."""
    out = {}
    buf = ctypes.create_unicode_buffer(1024)
    mask = kernel32.GetLogicalDrives()
    for i in range(26):
        if mask & (1 << i):
            letter = f"{chr(65 + i)}:"
            if kernel32.QueryDosDeviceW(letter, buf, 1024):
                out[buf.value.lower()] = letter
    return out


def nt_to_dos(name, devmap):
    """'\\Device\\HarddiskVolume3\\Users\\x' -> 'C:\\Users\\x', or None for pipes,
    consoles and other non-file devices."""
    if not name or not name.startswith("\\Device\\"):
        return None
    parts = name.split("\\", 3)  # ['', 'Device', 'HarddiskVolume3', 'rest']
    dev = "\\".join(parts[:3]).lower()
    letter = devmap.get(dev)
    if letter is None:
        if dev == "\\device\\mup" and len(parts) > 3:
            return "\\\\" + parts[3]
        return None
    rest = parts[3] if len(parts) > 3 else ""
    return letter + "\\" + rest


def current_sid():
    out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                         creationflags=CREATE_NO_WINDOW).stdout
    return out.strip().split(",")[-1].strip('"')


HIVES = {
    "NTUSER": (winreg.HKEY_CURRENT_USER, ""),
    "USRCLASS": (winreg.HKEY_CURRENT_USER, "Software\\Classes"),
    "SOFTWARE": (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE"),
    "SYSTEM": (winreg.HKEY_LOCAL_MACHINE, "SYSTEM"),
}


_CCS = []


def current_control_set():
    """'ControlSet001' or whichever set HKLM\\SYSTEM\\CurrentControlSet points at."""
    if not _CCS:
        try:
            with winreg.OpenKeyEx(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\Select", 0, winreg.KEY_READ) as k:
                n = int(winreg.QueryValueEx(k, "Current")[0])
        except (OSError, ValueError):
            n = 1
        _CCS.append(f"ControlSet{n:03d}")
    return _CCS[0]


def map_kernel_key(name, sid, ccs=None):
    """Kernel registry path -> (display path, hive id or None, path inside that hive).

    \\REGISTRY\\MACHINE\\SOFTWARE\\X     -> HKLM\\SOFTWARE\\X     (hive SOFTWARE, 'X')
    \\REGISTRY\\USER\\<sid>\\X           -> HKCU\\X              (hive NTUSER, 'X')
    \\REGISTRY\\USER\\<sid>_Classes\\X   -> HKCU\\Software\\Classes\\X (hive USRCLASS, 'X')
    Anything else keeps a readable name but has no hive (cannot be undone).

    SYSTEM\\CurrentControlSet is a link Windows makes at boot, so it is not in
    the hive file the shadow copy holds. It is named by the control set it
    points at (ccs, read from SYSTEM\\Select when not given), or every value
    under it would look newly added and undo would delete it."""
    parts = [p for p in name.split("\\") if p]
    if len(parts) < 2 or parts[0].upper() != "REGISTRY":
        return None
    top, rest = parts[1].upper(), parts[2:]
    if top == "MACHINE" and rest:
        hive = rest[0].upper()
        if hive == "SYSTEM" and len(rest) > 1 and rest[1].upper() == "CURRENTCONTROLSET":
            rest = [rest[0], ccs or current_control_set()] + rest[2:]
        disp = "HKLM\\" + "\\".join([hive] + rest[1:])
        if hive in ("SOFTWARE", "SYSTEM"):
            return disp, hive, "\\".join(rest[1:])
        return disp, None, None
    if top == "USER" and rest:
        who = rest[0].upper()
        if sid and who == (sid + "_CLASSES").upper():
            sub = "\\".join(rest[1:])
            return "HKCU\\Software\\Classes" + ("\\" + sub if sub else ""), "USRCLASS", sub
        if sid and who == sid.upper():
            sub = "\\".join(rest[1:])
            return "HKCU" + ("\\" + sub if sub else ""), "NTUSER", sub
        return "HKU\\" + "\\".join(rest), None, None
    return None


def split_display_key(key):
    """'HKCU\\Software\\X' -> (winreg root handle, 'Software\\X')."""
    hive, _, sub = key.partition("\\")
    root = {"HKCU": winreg.HKEY_CURRENT_USER, "HKLM": winreg.HKEY_LOCAL_MACHINE}.get(hive)
    if root is None:
        raise ValueError(f"cannot write {key}")
    return root, sub


# --------------------------------------------------------------------------
# Registry reading (live, and as it was just before the command ran)
# --------------------------------------------------------------------------

READ = winreg.KEY_READ | winreg.KEY_WOW64_64KEY


def read_key(root, sub):
    """{'values': {name: [type, data]}, 'subkeys': [names]} or None if missing."""
    try:
        h = winreg.OpenKeyEx(root, sub, 0, READ)
    except FileNotFoundError:
        return None
    try:
        nsub, nval, _ = winreg.QueryInfoKey(h)
        values = {}
        for i in range(nval):
            try:
                name, data, typ = winreg.EnumValue(h, i)
            except OSError:
                continue
            values[name] = enc_value(typ, data)
        subkeys = []
        for i in range(nsub):
            try:
                subkeys.append(winreg.EnumKey(h, i))
            except OSError:
                continue
        return {"values": values, "subkeys": subkeys}
    finally:
        winreg.CloseKey(h)


def live_reader(key):
    root, sub = split_display_key(key)
    return read_key(root, sub)


def _use_backup_right():
    """An administrator may copy any registry key, once this process asks to."""
    class Right(ctypes.Structure):
        _fields_ = [("count", wt.DWORD), ("luid", wt.DWORD * 2), ("attributes", wt.DWORD)]

    token, right = wt.HANDLE(), Right(1, (0, 0), 2)  # SE_PRIVILEGE_ENABLED
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x28, ctypes.byref(token)):  # ADJUST | QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not advapi32.LookupPrivilegeValueW(None, "SeBackupPrivilege", ctypes.addressof(right) + Right.luid.offset) \
                or not advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(right), 0, None, None) \
                or ctypes.get_last_error():  # it also succeeds when the right was not there to turn on
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(token)


def save_hives(folder):
    """Copy the registry as it is this moment into folder (administrator only).
    The hive files on disk, and so in the shadow copy, can be older: Windows
    writes recent changes to them later, and flushing a key does not make it.
    Only administrators can open the copies, so the command can't change them.
    A hive that can't be copied is noted in the helper's log, and changes in it
    are then listed as ones that can't be undone."""
    class Attributes(ctypes.Structure):
        _fields_ = [("size", wt.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wt.BOOL)]

    os.makedirs(folder, exist_ok=True)
    _use_backup_right()
    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:P(A;;FA;;;BA)(A;;FA;;;SY)", 1,
                                                                         ctypes.byref(sd), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = Attributes(ctypes.sizeof(Attributes), sd, False)
        for hive_id, (root, sub) in HIVES.items():
            with winreg.OpenKeyEx(root, sub, 0, READ) as h:
                rc = advapi32.RegSaveKeyExW(int(h), os.path.join(folder, hive_id + ".hive"),
                                            ctypes.byref(attributes), 2)  # REG_LATEST_FORMAT
            if rc:
                print(f"could not copy the {hive_id} hive: {ctypes.FormatError(rc)}", flush=True)
    finally:
        kernel32.LocalFree(sd)


class SavedHives:
    """Reads registry keys as they were when save_hives copied them."""

    def __init__(self, folder):
        self.folder, self.files = folder, {}

    def read(self, hive_id, sub):
        """As read_key: a key's values and subkeys, or None if it was not there."""
        if hive_id not in self.files:
            self.files[hive_id] = hivefile.HiveFile(os.path.join(self.folder, hive_id + ".hive"))
        key = self.files[hive_id].read(sub)
        return key and {"values": {name: enc_value(*v) for name, v in key[0].items()}, "subkeys": key[1]}

    def close(self):
        for f in self.files.values():
            f.close()
        self.files = {}


# --------------------------------------------------------------------------
# Shadow copies and the trace session (administrator only)
# --------------------------------------------------------------------------

def powershell(script):
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r.stdout.strip()


def create_shadow(drive):
    out = powershell(
        "$r = Invoke-CimMethod -ClassName Win32_ShadowCopy -MethodName Create "
        f"-Arguments @{{Volume='{drive}\\'; Context='ClientAccessible'}}; "
        "if ($r.ReturnValue -ne 0) { throw ('Shadow copy failed, VSS error ' + $r.ReturnValue) }; "
        "$s = Get-CimInstance Win32_ShadowCopy -Filter (\"ID='\" + $r.ShadowID + \"'\"); "
        "$s.ID + '|' + $s.DeviceObject")
    sid, device = out.splitlines()[-1].split("|")
    return {"id": sid, "device": device}


def delete_shadow(shadow_id):
    powershell(f"Get-CimInstance Win32_ShadowCopy -Filter \"ID='{shadow_id}'\" | Remove-CimInstance")


def shadow_exists(shadow_id):
    try:
        return bool(powershell(f"(Get-CimInstance Win32_ShadowCopy -Filter \"ID='{shadow_id}'\").ID"))
    except RuntimeError:
        return False


import etw  # noqa: E402  (after the helpers, it only needs ctypes)

PROVIDERS = [  # (guid, keywords, level)
    (etw.PROCESS_GUID, 0x10, 5),     # process start and stop
    (etw.FILE_GUID, 0x1C80, 5),      # create/open, create-new, delete path, rename/link path
    # create, open, close and delete key, set and delete value. Open and close
    # are needed because most events name a key only by its kernel object.
    (etw.REGISTRY_GUID, 0x7301, 5),
]


def start_trace(name, etl, workdir):
    pf = os.path.join(workdir, "providers.txt")
    with open(pf, "w") as f:
        for g, kw, lvl in PROVIDERS:
            f.write(f'"{{{g}}}" 0x{kw:x} 0x{lvl:x}\n')
    r = subprocess.run(["logman", "start", name, "-ets", "-pf", pf, "-o", etl, "-bs", "1024", "-nb", "64", "256"],
                       capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
    if r.returncode:
        raise RuntimeError("logman start failed: " + (r.stdout + r.stderr).strip())


def stop_trace(name):
    subprocess.run(["logman", "stop", name, "-ets"], capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)


# --------------------------------------------------------------------------
# Reading the trace: what did the command's process tree touch?
# --------------------------------------------------------------------------

REG_CREATED_NEW_KEY = 1
REG_CREATE, REG_OPEN, REG_DELETE_KEY, REG_SET_VALUE, REG_DELETE_VALUE, REG_CLOSE = 1, 2, 3, 5, 6, 13
FILE_OPEN = 1
FILE_DIRECTORY_FILE = 0x1


class TraceCollector:
    """Feed it events in time order (from etw.EtlReader). It follows the
    process tree that starts at root_pid (started by parent_pid) and collects
    the files and registry entries that tree touched."""

    def __init__(self, root_pid, parent_pid, devmap, sid):
        self.root_pid, self.parent_pid = root_pid, parent_pid
        self.devmap, self.sid = devmap, sid
        self.tree = set()
        self.processes = []
        self.files = {}        # lower path -> {"path", "write", "dir"}
        self.keys_created = {}  # display key lower -> (display, hive, sub)
        self.keys_deleted = {}
        self.values = {}       # (display key lower, value lower) -> (display, hive, sub, value name)
        self.other_registry = set()
        self.objects = {}      # kernel key object -> full kernel name, for keys the tree has open
        self.owner = {}        # kernel key object -> pid that opened it
        self.unresolved = 0
        self.events_in_tree = 0

    def on_event(self, pid, ts, prov, eid, dec):
        if prov == etw.PROCESS_GUID:
            if eid == 1:
                d = dec()
                child, parent = d.get("ProcessID"), d.get("ParentProcessID")
                if (child == self.root_pid and parent == self.parent_pid) or parent in self.tree:
                    self.tree.add(child)
                    self.processes.append([child, parent, d.get("ImageName", "")])
            elif eid == 2:
                gone = dec().get("ProcessID")
                if gone in self.tree:
                    self.tree.discard(gone)
                    for obj in [o for o, p in self.owner.items() if p == gone]:
                        self.objects.pop(obj, None)
                        self.owner.pop(obj, None)
            return
        if pid not in self.tree:
            return
        self.events_in_tree += 1
        if prov == etw.FILE_GUID:
            d = dec()
            if eid in (12, 30):
                opts = d.get("CreateOptions", 0)
                self._file(d.get("FileName"), write=(eid == 30 or (opts >> 24) != FILE_OPEN),
                           is_dir=bool(opts & FILE_DIRECTORY_FILE))
            elif eid in (26, 27, 28):
                self._file(d.get("FilePath"), write=True, is_dir=False)
        elif prov == etw.REGISTRY_GUID:
            d = dec()
            if eid == REG_CLOSE:
                self.objects.pop(d.get("KeyObject"), None)
                self.owner.pop(d.get("KeyObject"), None)
                return
            if d.get("Status", 1) != 0:
                return
            if eid in (REG_CREATE, REG_OPEN):
                full = self._open_name(d)
                obj = d.get("KeyObject")
                if obj:
                    if full is None:
                        self.objects.pop(obj, None)
                        self.owner.pop(obj, None)
                    else:
                        self.objects[obj] = full
                        self.owner[obj] = pid
                if eid == REG_CREATE and d.get("Disposition") == REG_CREATED_NEW_KEY:
                    if full is None:
                        self.unresolved += 1
                    else:
                        self._key(self.keys_created, full)
            elif eid == REG_DELETE_KEY:
                name = self._handle_name(d)
                if name is None:
                    self.unresolved += 1
                else:
                    self._key(self.keys_deleted, name)
            elif eid in (REG_SET_VALUE, REG_DELETE_VALUE):
                name = self._handle_name(d)
                m = map_kernel_key(name, self.sid) if name else None
                if m is None:
                    self.unresolved += 1
                elif m[1] is None:
                    self.other_registry.add(m[0])
                else:
                    vname = d.get("ValueName", "")
                    self.values[(m[0].lower(), vname.lower())] = (m[0], m[1], m[2], vname)

    def _open_name(self, d):
        """Full kernel name of a key being created or opened. The kernel
        usually gives only a name relative to an open key object (BaseObject),
        so names are rebuilt from the objects this process tree opened."""
        base, rel = d.get("BaseName") or "", (d.get("RelativeName") or "").strip("\\")
        if (d.get("RelativeName") or "").upper().startswith("\\REGISTRY"):
            return d["RelativeName"].rstrip("\\")
        if not base:
            base = self.objects.get(d.get("BaseObject"))
            if base is None:
                return None
        base = base.rstrip("\\")
        return base + "\\" + rel if rel else base

    def _handle_name(self, d):
        return d.get("KeyName") or self.objects.get(d.get("KeyObject"))

    def _file(self, nt_name, write, is_dir):
        path = nt_to_dos(nt_name, self.devmap)
        if path is None:
            if nt_name and nt_name.startswith("\\Device\\HarddiskVolume"):
                self.unresolved += 1
            return
        path = path.rstrip("\\") if len(path) > 3 else path
        k = path.lower()
        c = self.files.get(k)
        if c is None:
            self.files[k] = {"path": path, "write": write, "dir": is_dir}
        else:
            c["write"] |= write
            c["dir"] |= is_dir

    def _key(self, table, kernel_name):
        m = map_kernel_key(kernel_name, self.sid)
        if m is None:
            self.unresolved += 1
        elif m[1] is None:
            self.other_registry.add(m[0])
        else:
            table[m[0].lower()] = m


# --------------------------------------------------------------------------
# Comparing with the shadow copy: what actually changed?
# --------------------------------------------------------------------------

def classify_files(cands, shadow_of, progress=None, started=None):
    """cands: {lower: {"path", "write", "dir"}}; shadow_of(path) gives the
    path inside the shadow copy, or None when the drive has none. With
    started (the session's start time), nothing made before it can count as
    created, so undo never deletes it. Returns (changes, unsupported); a
    change seen at another path than where it really is also has "real"."""
    found, unsupported, old = {}, [], []

    def add(change):
        # one file seen by two names (through a link and where it is) is one change
        found.setdefault((change.get("real") or change["path"]).lower(), change)

    for c in cands.values():
        try:
            _classify_one(c, shadow_of, add, unsupported, started, old)
        except OSError as e:
            unsupported.append({"path": c["path"], "reason": f"could not compare it ({e.strerror or e})"})
    _classify_renamed(old, found, shadow_of, add, unsupported, started)
    changes = sorted(found.values(), key=lambda c: rs._pathkey(c["path"]))
    return changes, unsupported


def _walk_all(root):
    """Every folder and file under root. Symlinks and junctions are listed
    but never entered (os.walk enters junctions before Python 3.12)."""
    stack = [root]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for e in it:
                yield e.path
                try:
                    if e.is_dir(follow_symlinks=False) and not rs._is_link(e):
                        stack.append(e.path)
                except OSError:
                    continue


LINK_GONE = "a symlink or junction was removed; cleanroom does not recreate links"
MADE_BEFORE = ("made before the session started, though the shadow copy does not have it here "
               "(moved in, or reached by a path this tool cannot follow), so it is left alone")
ERROR_INVALID_NAME = 123


def _classify_renamed(old, found, shadow_of, add, unsupported, started):
    """The paths in old were made before the session, but the shadow copy does
    not have them. One that is a file or folder the session took away
    elsewhere was renamed: undo brings the old name back from the shadow
    copy, so the new one can go. Any other is left alone and listed."""
    if not old:
        return
    gone = {file_id(shadow_of(c.get("real") or c["path"])) for c in found.values() if c["change"] == "deleted"}
    gone.discard(None)
    seen = set()
    for p in old:
        renamed_folder = os.path.isdir(p) and not is_link(p) and file_id(p) in gone
        for q in [p, *(_walk_all(p) if renamed_folder else ())]:
            if q.lower() in seen:
                continue
            seen.add(q.lower())
            after = fingerprint(q)
            if after is None:
                continue
            if file_id(q) in gone or not _made_before(q, started - 2):
                real = real_path(q)
                add({"path": q, **({"real": real} if real != q else {}), "change": "created", "dir": after["dir"],
                     "before": None, "after": after})
            else:
                unsupported.append({"path": q, "reason": MADE_BEFORE})


def _classify_one(c, shadow_of, add, unsupported, started, old):
    """Compare one touched path with the shadow copy; append what changed.
    What was made before the session goes to old (see _classify_renamed)."""
    p = c["path"]
    try:
        after = fingerprint(p)
    except OSError as e:
        if getattr(e, "winerror", None) == ERROR_INVALID_NAME:
            return  # no file can have this name: cmd.exe looks up "C:\x\tool.cmd" with its quotes on
        unsupported.append({"path": p, "reason": f"cannot read it now ({e.strerror})"})
        return
    rp = real_path(p)
    sp = shadow_of(rp)

    def put(q, **change):
        r = rp + q[len(p):]
        change = {"path": q, **({"real": r} if r != q else {}), **change}
        add(change)

    def made_before(q):
        if started is not None and _made_before(q, started - 2):
            old.append(q)
            return True
        return False

    if sp is None:
        if c["write"] and after is not None and not after["dir"]:
            unsupported.append({"path": p, "reason": "no shadow copy of this drive, so the old state is unknown"})
        return
    try:
        before = fingerprint(sp)
    except OSError as e:
        unsupported.append({"path": p, "reason": f"cannot read the shadow copy ({e.strerror})"})
        return
    if before is None and after is None:
        return
    if before is None:
        if made_before(p):
            return
        put(p, change="created", dir=after["dir"], before=None, after=after)
        if after["dir"]:
            # A new folder belongs to the session with all it holds. Folders
            # moved into place (pip --target does this) bring files that never
            # appear in the trace under their new names.
            for q in _walk_all(p):
                fq = fingerprint(q)
                if fq is not None and not made_before(q):
                    put(q, change="created", dir=fq["dir"], before=None, after=fq)
        return
    if after is None:
        if before.get("link"):
            unsupported.append({"path": p, "reason": LINK_GONE})
            return
        if not before["dir"]:
            before["sha256"] = sha256(sp)
        put(p, change="deleted", dir=before["dir"], before=before, after=None)
        if before["dir"]:
            # A folder that is gone (deleted or moved away): record what it held,
            # from the shadow copy, so undo can bring all of it back.
            for sq in _walk_all(sp):
                fq = fingerprint(sq)
                if fq is None:
                    continue
                q = p + sq[len(sp):]
                if fingerprint(q) is None:
                    if fq.get("link"):
                        unsupported.append({"path": q, "reason": LINK_GONE})
                        continue
                    if not fq["dir"]:
                        fq["sha256"] = sha256(sq)
                    put(q, change="deleted", dir=fq["dir"], before=fq, after=None)
        return
    if before.get("link") or after.get("link"):
        if bool(before.get("link")) != bool(after.get("link")):
            unsupported.append({"path": p, "reason": "changed between a link and a file or folder"})
        return  # where a link points is not compared
    if before["dir"] or after["dir"]:
        if before["dir"] != after["dir"]:
            unsupported.append({"path": p, "reason": "changed between file and folder"})
        return
    same_stamp = before["size"] == after["size"] and before["mtime"] == after["mtime"]
    if same_stamp and not c["write"]:
        return  # only opened to read, and untouched
    before["sha256"] = sha256(sp)
    after["sha256"] = sha256(p)
    if same_stamp and before["sha256"] == after["sha256"]:
        return
    put(p, change="modified", dir=False, before=before, after=after)


def _vget(values, name):
    """Registry value names ignore case."""
    if name in values:
        return values[name]
    low = name.lower()
    for k, v in values.items():
        if k.lower() == low:
            return v
    return None


def classify_registry(col, before, after, unsupported=None):
    """before(hive, sub) and after(display) return read_key() dicts or None.
    A key that can't be read (no access, say) is left out of the record and
    listed in unsupported, rather than ending the whole recording. So is a new
    key the trace did not see the command make: undo must never delete it."""
    changes, unseen = [], []
    bad = {}
    whole = set()
    keys = {}
    for table in (col.keys_created, col.keys_deleted):
        for k, m in table.items():
            keys[k] = m
    for (k, _vn), (disp, hive, sub, _n) in col.values.items():
        keys.setdefault(k, (disp, hive, sub))
    values = dict(col.values)
    cache_b, cache_a = {}, {}

    def b(m):
        if m[0] not in cache_b:
            cache_b[m[0]] = before(m[1], m[2])
        return cache_b[m[0]]

    def a(m):
        if m[0] not in cache_a:
            cache_a[m[0]] = after(m[0])
        return cache_a[m[0]]

    def both(m):
        if m[0] in bad:
            return None
        try:
            return b(m), a(m)
        except (OSError, RuntimeError) as e:
            bad[m[0]] = e
            return None

    for k, m in keys.items():
        pair = both(m)
        if pair is None:
            continue
        bk, ak = pair
        if bk is None and ak is not None and k not in col.keys_created:
            unseen.append(m[0])
            whole.add(k)
        elif bk is None and ak is not None:
            changes.append({"key": m[0], "value": None, "change": "key created", "before": None,
                            "after": {"values": sorted(ak["values"]), "subkeys": ak["subkeys"]}})
            whole.add(k)
        elif bk is not None and ak is None:
            changes.append({"key": m[0], "value": None, "change": "key deleted", "after": None,
                            "before": {"values": bk["values"]}})
            whole.add(k)
        elif bk is not None and k in col.keys_deleted:  # and made again: its values went with it, unnamed in the trace
            for name in [*bk["values"], *ak["values"]]:
                values.setdefault((k, name.lower()), (*m, name))
    for (k, _vn), (disp, _hive, _sub, name) in values.items():
        if k in whole:
            continue
        pair = both(keys[k])
        if pair is None:
            continue
        bk, ak = pair
        if bk is None and ak is None:
            continue
        bv = _vget(bk["values"], name) if bk else None
        av = _vget(ak["values"], name) if ak else None
        if bv == av:
            continue
        kind = "value added" if bv is None else "value deleted" if av is None else "value changed"
        changes.append({"key": disp, "value": name, "change": kind, "before": bv, "after": av})
    if unsupported is not None:
        for key in sorted(unseen):
            unsupported.append({"path": key, "reason": "not in the registry before the command ran, but the command "
                                                       "was not seen to make it, so it is left alone"})
        for key, e in sorted(bad.items()):
            unsupported.append({"path": key, "reason": f"could not read this key, so it is not in the record "
                                                       f"({getattr(e, 'strerror', None) or e})"})
    changes.sort(key=lambda c: (rs._pathkey(c["key"]), c["value"] or ""))
    return changes


# --------------------------------------------------------------------------
# Elevation, jobs, launching
# --------------------------------------------------------------------------

class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("fMask", wt.ULONG), ("hwnd", wt.HWND), ("lpVerb", wt.LPCWSTR),
                ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR), ("lpDirectory", wt.LPCWSTR),
                ("nShow", ctypes.c_int), ("hInstApp", wt.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY), ("dwHotKey", wt.DWORD),
                ("hIconOrMonitor", wt.HANDLE), ("hProcess", wt.HANDLE)]


class Cancelled(Exception):
    pass


NEEDS_ADMIN = ("The clean room needs administrator rights: kernel event tracing and shadow copies are "
               "admin-only in Windows.")


def launch_helper(mode, session_dir, script="cleanroom.py"):
    """Start a script in this folder as an elevated helper. Returns a process
    handle. Shows Windows' consent prompt unless we are already elevated."""
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    args = subprocess.list2cmdline([os.path.join(HERE, script), mode, session_dir])
    if is_admin():
        p = subprocess.Popen([pyw, os.path.join(HERE, script), mode, session_dir],
                             creationflags=CREATE_NO_WINDOW)
        h = kernel32.OpenProcess(0x00100000 | 0x1000, False, p.pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        return h
    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x40  # SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = pyw
    sei.lpParameters = args
    sei.lpDirectory = HERE
    sei.nShow = 0
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error()
        if err == 1223:
            raise Cancelled("You said no to the administrator prompt, so nothing was done.")
        raise ctypes.WinError(err)
    return sei.hProcess


def process_exited(h):
    return kernel32.WaitForSingleObject(h, 0) == 0


def wait_for_file(path, helper, what, timeout=600, tick=None):
    """Wait for a helper's result file. tick, if given, runs every 0.1 s meanwhile."""
    t0 = time.time()
    while not os.path.exists(path):
        if tick:
            tick()
        if helper is not None and process_exited(helper) and not os.path.exists(path):
            raise RuntimeError(f"The helper stopped while {what}. See {os.path.join(os.path.dirname(path), 'helper.log')}")
        if time.time() - t0 > timeout:
            raise RuntimeError(f"Timed out while {what}.")
        time.sleep(0.1)


class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wt.DWORD), ("TotalProcesses", wt.DWORD),
                ("ActiveProcesses", wt.DWORD), ("TotalTerminatedProcesses", wt.DWORD)]


def job_active(job):
    info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
    kernel32.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None)
    return info.ActiveProcesses, info.TotalProcesses


def _cmd_arg(a):
    """One argument on a cmd.exe line. Quoted the way programs read their
    command line (backslashes before a quote doubled), and quoted whenever
    cmd.exe would act on it: & | < > ^ ( ) or a , ; = that splits %1 %2."""
    if a and not any(ch in a for ch in ' \t"&|<>^(),;='):
        return a
    out, slashes = [], 0
    for ch in a:
        if ch == "\\":
            slashes += 1
            continue
        out.append("\\" * (slashes * 2 + 1 if ch == '"' else slashes) + ch)
        slashes = 0
    return '"' + "".join(out) + "\\" * (slashes * 2) + '"'


def find_program(name, cwd=None):
    """The program a command starts, or None. The folder the command runs in
    is looked in first, as cmd.exe does, then the PATH."""
    here = os.path.join(cwd or os.getcwd(), name)
    exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").lower().split(";") if e]
    typed = name.lower().endswith(tuple(exts))
    for path in [here] * typed + [here + e for e in exts] + [here]:
        if os.path.isfile(path):
            return path
    return None if os.path.dirname(name) else shutil.which(name)


def missing_program(cmd, cwd=None):
    """What to say when a command's program can't be found, so that nobody
    approves a prompt for a command that can't run; None when it is there."""
    if find_program(cmd[0], cwd):
        return None
    return f"There is no program called {cmd[0]} in {cwd or os.getcwd()} or on the PATH."


def resolve_command(cmd, cwd=None):
    """The command as Popen takes it. A .cmd or .bat file (npm, for one) runs
    through cmd.exe, whose quote rules break a line with a quoted program and a
    quoted argument. So the whole line goes in one more pair of quotes, which
    /s takes off, and cmd.exe runs it as written (/d: no AutoRun commands)."""
    exe = find_program(cmd[0], cwd) or cmd[0]
    if exe.lower().endswith((".cmd", ".bat")):
        comspec = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
        line = " ".join(['"' + exe + '"'] + [_cmd_arg(a) for a in cmd[1:]])
        return f'"{comspec}" /d /s /c "{line}"'
    return [exe] + cmd[1:]


def start_command(cmd, sd):
    """Start the command suspended and note its process at once, so a
    recording cut short (this window closed) still knows which tree to follow."""
    p = subprocess.Popen(resolve_command(cmd), creationflags=CREATE_SUSPENDED)
    write_json(os.path.join(sd, "root.json"), {"root_pid": p.pid})
    return p


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------

def new_session_dir(cmd):
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = "".join(ch if ch.isalnum() else "-" for ch in " ".join(cmd))[:40].strip("-").lower()
    d = os.path.join(SESSIONS, f"{stamp}-{slug}")
    os.makedirs(d, exist_ok=True)
    return d


def list_sessions():
    if not os.path.isdir(SESSIONS):
        return []
    out = []
    for name in sorted(os.listdir(SESSIONS)):
        p = os.path.join(SESSIONS, name, "session.json")
        if os.path.exists(p):
            out.append((name, read_json(p)))
    return out


def find_session(name=None):
    sessions = list_sessions()
    if not sessions:
        raise SystemExit("No clean-room sessions yet. Start one with: cleanroom run -- <command>")
    if name is None:
        return os.path.join(SESSIONS, sessions[-1][0]), sessions[-1][1]
    hits = [x for x in sessions if x[0] == name] or [x for x in sessions if x[0].startswith(name)]
    if len(hits) > 1:
        raise SystemExit(f"{name} fits {len(hits)} sessions: {', '.join(n for n, _ in hits)}. "
                         "Give more of the name.")
    if hits:
        return os.path.join(SESSIONS, hits[0][0]), hits[0][1]
    raise SystemExit(f"No session called {name}. See: cleanroom list")


def shadow_path_fn(shadows):
    def shadow_of(path):
        s = shadows.get(path[:2].upper())
        return s["device"] + path[2:] if s else None
    return shadow_of


# --------------------------------------------------------------------------
# Helper processes (run elevated)
# --------------------------------------------------------------------------

def run_info(sd):
    """How the command's run ended (done.json). Without it, the cleanroom
    window closed before the command finished: the record is cut short there,
    but root.json still says which process tree to follow."""
    done = os.path.join(sd, "done.json")
    if os.path.exists(done):
        return read_json(done)
    root = os.path.join(sd, "root.json")
    root_pid = read_json(root)["root_pid"] if os.path.exists(root) else None
    return {"exit_code": None, "root_pid": root_pid, "ended": time.time(), "aborted": True}


def helper_record(sd):
    cfg = read_json(os.path.join(sd, "config.json"))
    trace_name = "cleanroom-" + os.path.basename(sd)[:40]
    etl = os.path.join(sd, "trace.etl")
    shadows, tracing = {}, False
    try:
        for drive in cfg["drives"]:
            print(f"shadow copy of {drive}...", flush=True)
            t = time.time()
            shadows[drive] = create_shadow(drive)
            print(f"  {shadows[drive]} in {time.time() - t:.1f} s", flush=True)
        write_json(os.path.join(sd, "shadows.json"), shadows)
        t = time.time()
        save_hives(os.path.join(sd, "hives"))
        print(f"copied the registry in {time.time() - t:.1f} s", flush=True)
        start_trace(trace_name, etl, sd)
        tracing = True
        write_json(os.path.join(sd, "ready.json"), {"started": time.time(), "helper_pid": os.getpid()})
        done = os.path.join(sd, "done.json")
        parent = kernel32.OpenProcess(0x00100000, False, cfg["parent_pid"])  # SYNCHRONIZE
        while not os.path.exists(done):
            if parent and process_exited(parent):
                break
            time.sleep(0.2)
        time.sleep(1.5)  # let the last events reach the trace file
        stop_trace(trace_name)
        tracing = False
        info = run_info(sd)
        session = analyze(sd, cfg, info, shadows, etl)
        write_json(os.path.join(sd, "session.json"), session)
        if not cfg.get("keep_trace"):
            os.remove(etl)
        write_json(os.path.join(sd, "result.json"), {"ok": True})
    except BaseException as e:
        traceback.print_exc()
        if tracing:
            stop_trace(trace_name)
        for s in shadows.values():
            try:
                delete_shadow(s["id"])
            except Exception:
                pass
        shutil.rmtree(os.path.join(sd, "hives"), ignore_errors=True)
        write_json(os.path.join(sd, "result.json"), {"ok": False, "error": f"{type(e).__name__}: {e}"})


def analyze(sd, cfg, info, shadows, etl):
    t0 = time.time()
    sid = current_sid()
    col = TraceCollector(info.get("root_pid"), cfg["parent_pid"], device_map(), sid)
    reader = etw.EtlReader(etl).read(col.on_event)
    t_read = time.time() - t0
    files, unsupported = classify_files(col.files, shadow_path_fn(shadows), started=cfg["started"])
    hives = SavedHives(os.path.join(sd, "hives"))
    try:
        registry = classify_registry(col, hives.read, live_reader, unsupported)
    finally:
        hives.close()
        shutil.rmtree(os.path.join(sd, "hives"), ignore_errors=True)
    for k in sorted(col.other_registry):
        unsupported.append({"path": k, "reason": "registry hive this tool cannot restore"})
    etl_mb = round(os.path.getsize(etl) / 1048576, 1)
    return {
        "id": os.path.basename(sd), "command": cfg["command"], "cwd": cfg["cwd"],
        "started": cfg["started"], "ended": info.get("ended"), "ran": info.get("ran"), "exit_code": info.get("exit_code"),
        "aborted": info.get("aborted", False), "state": "recorded", "shadows": shadows, "usn": cfg.get("usn") or {},
        "files": files, "registry": registry, "unsupported": unsupported,
        "trace": {"events": reader.events, "events_in_tree": col.events_in_tree, "lost": reader.lost,
                  "processes": col.processes, "paths_touched": len(col.files),
                  "unresolved_names": col.unresolved, "etl_mb": etl_mb,
                  "seconds_read": round(t_read, 1), "seconds_compare": round(time.time() - t0 - t_read, 1),
                  "helper_peak_mb": peak_memory_mb()},
    }


def helper_undo(sd):
    try:
        session = read_json(os.path.join(sd, "session.json"))
        plan = read_json(os.path.join(sd, "undo-plan.json"))
        results = execute_plan(plan, session, sd, shadow_path_fn(session["shadows"]), LiveRegistry())
        failed = [r for r in results if not r["ok"]]
        if not failed and not plan.get("keep_shadow"):
            for s in session["shadows"].values():
                delete_shadow(s["id"])
            session["shadows_deleted"] = True
        session["state"] = "undone" if not failed else "partly undone"
        session["undone"] = time.time()
        write_json(os.path.join(sd, "session.json"), session)
        write_json(os.path.join(sd, "undo-result.json"), {"ok": not failed, "results": results})
    except BaseException as e:
        traceback.print_exc()
        write_json(os.path.join(sd, "undo-result.json"), {"ok": False, "error": f"{type(e).__name__}: {e}",
                                                           "results": []})


def helper_accept(sd):
    try:
        session = read_json(os.path.join(sd, "session.json"))
        for s in session["shadows"].values():
            if shadow_exists(s["id"]):
                delete_shadow(s["id"])
        session["shadows_deleted"] = True
        session["state"] = "accepted"
        write_json(os.path.join(sd, "session.json"), session)
        write_json(os.path.join(sd, "accept-result.json"), {"ok": True})
    except BaseException as e:
        traceback.print_exc()
        write_json(os.path.join(sd, "accept-result.json"), {"ok": False, "error": f"{type(e).__name__}: {e}"})


def run_helper_mode(mode, sd):
    log = open(os.path.join(sd, "helper.log"), "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = log
    print(f"--- {mode} {now_text()} pid {os.getpid()} admin={is_admin()}")
    if not is_admin():
        print(NEEDS_ADMIN)
        name = {"_record": "result.json", "_undo": "undo-result.json", "_accept": "accept-result.json"}[mode]
        write_json(os.path.join(sd, name), {"ok": False, "error": NEEDS_ADMIN, "results": []})
        return
    {"_record": helper_record, "_undo": helper_undo, "_accept": helper_accept}[mode](sd)
    print(f"--- end {now_text()}")


# --------------------------------------------------------------------------
# Undo: plan (shown to you first) and execution (only what is in the plan)
# --------------------------------------------------------------------------

def _stamp_differs(fp_now, fp_after):
    if fp_now is None or fp_after is None:
        return (fp_now is None) != (fp_after is None)
    return fp_now["size"] != fp_after["size"] or fp_now["mtime"] != fp_after["mtime"]


def build_plan(session, reg_now=live_reader, fp=fingerprint):
    """The list of undo steps, each with a note when the thing has changed
    since the session ended (undoing it would lose that later change)."""
    steps = []
    for c in session["files"]:
        p, now = c["path"], None
        try:
            now = fp(p)
        except OSError:
            pass
        if c["change"] == "created":
            if now is None:
                continue  # already gone
            if c["dir"]:
                steps.append({"op": "remove_dir", "path": p})
            else:
                steps.append({"op": "remove_file", "path": p,
                              "changed_since": _stamp_differs(now, c["after"])})
        elif c["change"] == "modified":
            steps.append({"op": "restore_file", "path": p, "changed_since": _stamp_differs(now, c["after"])})
        elif c["change"] == "deleted":
            if c["dir"]:
                steps.append({"op": "restore_dir", "path": p})
            else:
                steps.append({"op": "restore_file", "path": p, "changed_since": now is not None})
    for c in session["registry"]:
        k, v = c["key"], c["value"]
        try:
            cur = reg_now(k)
        except (OSError, ValueError):
            cur = None
        if c["change"] == "key created":
            if cur is None:
                continue
            extra_vals = [n for n in cur["values"] if n not in c["after"]["values"]]
            recorded_sub = {x["key"].lower() for x in session["registry"] if x["change"] == "key created"}
            extra_subs = [s for s in cur["subkeys"] if (k + "\\" + s).lower() not in recorded_sub]
            steps.append({"op": "delete_key", "key": k, "changed_since": bool(extra_vals or extra_subs),
                          "note": "has entries added after the session, so it will be kept"
                          if extra_vals or extra_subs else ""})
        elif c["change"] == "key deleted":
            steps.append({"op": "restore_key", "key": k, "changed_since": cur is not None})
        else:
            now_v = _vget(cur["values"], v) if cur else None
            steps.append({"op": "delete_value" if c["change"] == "value added" else "restore_value",
                          "key": k, "value": v, "changed_since": now_v != c["after"]})
    order = {"restore_dir": 0, "restore_file": 1, "remove_file": 2, "remove_dir": 3,
             "restore_key": 4, "restore_value": 5, "delete_value": 6, "delete_key": 7}

    def sort_key(s):
        where = s.get("path") or s.get("key")
        d = depth(where)
        return (order[s["op"]], -d if s["op"] in ("remove_dir", "delete_key") else d, where.lower())

    steps.sort(key=sort_key)
    return {"session": session["id"], "steps": steps}


class LiveRegistry:
    """The registry writes undo needs. Used only by `undo`."""

    def read(self, key):
        return live_reader(key)

    def create_key(self, key):
        root, sub = split_display_key(key)
        winreg.CloseKey(winreg.CreateKeyEx(root, sub, 0, winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY))

    def set_value(self, key, name, typ, data):
        root, sub = split_display_key(key)
        h = winreg.CreateKeyEx(root, sub, 0, winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY)
        try:
            winreg.SetValueEx(h, name, 0, typ, data)
        finally:
            winreg.CloseKey(h)

    def delete_value(self, key, name):
        root, sub = split_display_key(key)
        h = winreg.OpenKeyEx(root, sub, 0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY)
        try:
            winreg.DeleteValue(h, name)
        finally:
            winreg.CloseKey(h)

    def delete_key(self, key):
        root, sub = split_display_key(key)
        winreg.DeleteKeyEx(root, sub, winreg.KEY_WOW64_64KEY, 0)


def _remove_link(path):
    """Remove a symlink or junction itself. os.unlink removes directory links
    on Windows without entering them; rmdir is the fallback."""
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def execute_plan(plan, session, sd, shadow_of, reg):
    """Carry out the plan. Only paths and keys that are in the session record
    are touched. Anything removed or overwritten goes to undo-backup first."""
    recorded_paths = {c["path"].lower(): c for c in session["files"]}
    recorded_reg = {(c["key"].lower(), (c["value"] or "").lower() if c["value"] is not None else None): c
                    for c in session["registry"]}
    backup = os.path.join(sd, "undo-backup")
    reg_backup = []
    results = []

    def keep(path, move):
        dst = os.path.join(backup, path.replace(":", "", 1).lstrip("\\"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if move:
            shutil.move(path, dst)
        else:
            shutil.copy2(path, dst)

    for s in plan["steps"]:
        r = {"op": s["op"], "what": s.get("path") or (s["key"] + (f" -> {s['value']}" if s.get("value") is not None else "")),
             "ok": True}
        try:
            if "path" in s:
                c = recorded_paths.get(s["path"].lower())
                if c is None:
                    raise RuntimeError("not in the session record, refused")
                p = c["path"]
                if s["op"] == "restore_dir":
                    os.makedirs(p, exist_ok=True)
                elif s["op"] == "restore_file":
                    src = shadow_of(c.get("real") or p)  # the shadow copy has it where it really is
                    if src is None or not os.path.exists(src):
                        raise RuntimeError("the shadow copy no longer has it")
                    if os.path.exists(p):
                        keep(p, move=False)
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    shutil.copy2(src, p)
                elif s["op"] == "remove_file":
                    if is_link(p):
                        _remove_link(p)
                        r["note"] = "removed the link only, not what it points to"
                    elif os.path.exists(p):
                        keep(p, move=True)
                elif s["op"] == "remove_dir":
                    if is_link(p):
                        _remove_link(p)
                        r["note"] = "removed the link only, not what it points to"
                    elif os.path.isdir(p):
                        if os.listdir(p):
                            r["ok"] = True
                            r["note"] = "kept, it holds things the session did not create"
                        else:
                            os.rmdir(p)
            else:
                key, value = s["key"], s.get("value")
                c = recorded_reg.get((key.lower(), value.lower() if value is not None else None))
                if c is None:
                    raise RuntimeError("not in the session record, refused")
                if s["op"] == "restore_key":
                    reg.create_key(key)
                    for name, v in c["before"]["values"].items():
                        reg.set_value(key, name, *dec_value(v))
                elif s["op"] == "restore_value":
                    cur = reg.read(key)
                    reg_backup.append({"key": key, "value": value,
                                       "data": _vget(cur["values"], value) if cur else None})
                    reg.set_value(key, value, *dec_value(c["before"]))
                elif s["op"] == "delete_value":
                    cur = reg.read(key)
                    old = _vget(cur["values"], value) if cur else None
                    if old is not None:
                        reg_backup.append({"key": key, "value": value, "data": old})
                        reg.delete_value(key, value)
                elif s["op"] == "delete_key":
                    cur = reg.read(key)
                    if cur is not None:
                        if s.get("changed_since"):
                            r["note"] = "kept, it holds entries the session did not create"
                            for name in c["after"]["values"]:
                                old = _vget(cur["values"], name)
                                if old is not None:
                                    reg_backup.append({"key": key, "value": name, "data": old})
                                    reg.delete_value(key, name)
                        else:
                            reg_backup.append({"key": key, "value": None, "data": cur["values"]})
                            reg.delete_key(key)
        except Exception as e:
            r["ok"] = False
            r["error"] = f"{type(e).__name__}: {e}"
        results.append(r)
    if reg_backup:
        os.makedirs(backup, exist_ok=True)
        write_json(os.path.join(backup, "registry.json"), reg_backup)
    return results


# --------------------------------------------------------------------------
# Verify
# --------------------------------------------------------------------------

LEFTOVER_PLACES = [
    r"%LOCALAPPDATA%\pip\cache", r"%LOCALAPPDATA%\uv\cache", r"%USERPROFILE%\.cache",
    r"%APPDATA%\NVIDIA\ComputeCache", r"%LOCALAPPDATA%\NVIDIA\ComputeCache", r"%TEMP%",
    r"%LOCALAPPDATA%\Programs\Python", r"%APPDATA%\Python",
]


def verify(session, reg_now=live_reader, places=None, scan_limit=200000):
    """Returns (problems, checked, leftovers)."""
    problems, checked = [], 0
    for c in session["files"]:
        checked += 1
        p = c["path"]
        try:
            now = fingerprint(p)
        except OSError as e:
            problems.append(f"cannot read {p} ({e.strerror})")
            continue
        if c["change"] == "created":
            if now is not None and not (c["dir"] and now["dir"] and os.listdir(p)):
                problems.append(f"still there: {p}")
        else:
            b = c["before"]
            if now is None:
                problems.append(f"missing: {p}")
            elif not c["dir"] and (now["dir"] or now["size"] != b["size"] or sha256(p) != b.get("sha256")):
                problems.append(f"not the original content: {p}")
    for c in session["registry"]:
        checked += 1
        k, v = c["key"], c["value"]
        try:
            cur = reg_now(k)
        except (OSError, ValueError):
            cur = None
        if c["change"] == "key created" and cur is not None:
            problems.append(f"key still there: {k}")
        elif c["change"] == "key deleted" and cur is None:
            problems.append(f"key missing: {k}")
        elif c["value"] is not None or c["change"].startswith("value"):
            now_v = _vget(cur["values"], v) if cur else None
            if now_v != c["before"]:
                problems.append(f"value not as before: {k} -> {v}")
    leftovers, _how = find_leftovers(session, places, scan_limit=scan_limit)
    return problems, checked, leftovers


def find_leftovers(session, places=None, everywhere=False, scan_limit=200000):
    """Files and folders born during the session window that are not in its
    record. Returns (collapsed list, how they were found).

    When the session saved its place in the drive's change journal, the
    journal lists every file created on the drive in that window, so nothing
    has to be walked: with everywhere=True that is the whole drive, otherwise
    only the usual leftover places. Without it (an older session, or the
    journal has moved on), the leftover places are walked and creation times
    compared."""
    t0 = session["started"] - 1
    t1 = (session.get("ended") or session["started"]) + 5
    recorded = {c["path"].lower() for c in session["files"]}
    recorded |= {c["real"].lower() for c in session["files"] if c.get("real")}  # as the journal names it
    roots = [os.path.expandvars(p) for p in (places if places is not None else LEFTOVER_PLACES)]
    roots = [r for r in roots if "%" not in r]
    own = rs.DATA_DIR.lower() + "\\"
    usn = (session.get("usn") or {}).get("C:")
    if usn and places is None:
        import filesearch as fs
        try:
            born = fs.created_between("C:", usn[0], usn[1], t0, t1)
        except OSError:
            born = None
        if born is not None:
            # the journal names each file where it really is, so a place counts by both names: one that is
            # itself a link or bind link (see real_path) is followed to where its contents are
            prefixes = {x.lower().rstrip("\\") + "\\" for r in roots for x in (r, os.path.realpath(r))}
            found = [p for p in born if p.lower() not in recorded and not p.lower().startswith(own)
                     and (everywhere or any(p.lower().startswith(x) for x in prefixes))]
            return rs.collapse(found), "journal"
    leftovers, scanned = [], 0
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            for n in dirnames + filenames:
                scanned += 1
                p = os.path.join(dirpath, n)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                born_t = getattr(st, "st_birthtime", st.st_ctime)
                if t0 <= born_t <= t1 and p.lower() not in recorded:
                    leftovers.append(p)
            if scanned > scan_limit:
                break
    return rs.collapse(leftovers), "walk"


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def change_rows(session):
    """What a session changed: a summary line and its rows as (sign, path,
    tail), in path order, new folders folded into one row each."""
    files, reg = session["files"], session["registry"]
    counts = {}
    for c in files:
        counts[c["change"]] = counts.get(c["change"], 0) + 1
    rcounts = {}
    for c in reg:
        rcounts[c["change"]] = rcounts.get(c["change"], 0) + 1
    reg_parts = []
    for change, n in sorted(rcounts.items()):
        noun, verb = change.split(" ", 1)  # "key created", "value added"
        reg_parts.append(f"{rs.plural(n, noun)} {verb}")
    summary = (f"Files: {counts.get('created', 0):,} created, {counts.get('modified', 0):,} changed, "
               f"{counts.get('deleted', 0):,} deleted.   Registry: {', '.join(reg_parts) or 'no changes'}.")
    rows = []
    for kind, sign in (("created", "+"), ("deleted", "-")):
        for p, n in rs.collapse([c["path"] for c in files if c["change"] == kind]):
            rows.append((sign, p, f"   (+{n} inside)" if n else ""))
    for c in files:
        if c["change"] == "modified":
            rows.append(("~", c["path"], ""))
    for c in reg:
        sign = {"key created": "+ KEY ", "key deleted": "- KEY ", "value added": "+ VALUE",
                "value deleted": "- VALUE", "value changed": "~ VALUE"}[c["change"]]
        rows.append((sign, c["key"], f"  ->  \"{c['value']}\"" if c["value"] is not None else ""))
    rows.sort(key=lambda r: rs._pathkey(r[1]))
    return summary, rows


def print_changes(session, limit=40):
    summary, lines = change_rows(session)
    print(summary)
    for sign, p, tail in lines[:limit if limit > 0 else None]:
        print(f"  {sign} {p}{tail}")
    if limit > 0 and len(lines) > limit:
        print(f"  ... and {len(lines) - limit:,} more. `cleanroom show --all` lists them all.")
    bad = session.get("unsupported") or []
    if bad:
        print(f"Can't be undone ({len(bad):,}):")
        shown = bad if limit <= 0 else bad[:10]
        for u in shown:
            print(f"  ! {u['path']}: {u['reason']}")
        if len(bad) > len(shown):
            print(f"  ... and {len(bad) - len(shown):,} more. `cleanroom show --all` lists them all.")


def norm_drives(given):
    """C: always (the registry's before-state comes from its shadow copy), plus
    any --drive, as 'D:' whether typed D, d:, or D:\\."""
    out = {"C:"}
    for raw in given or []:
        d = raw.strip().rstrip("\\/")
        if len(d) == 1:
            d += ":"
        if len(d) != 2 or d[1] != ":" or not d[0].isalpha():
            raise ValueError(f"not a drive: {raw!r}")
        out.add(d.upper())
    return sorted(out)


def cmd_run(args):
    cmd = args.command
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise SystemExit("Give the command after --, for example: cleanroom run -- pip install spandrel")
    for name, s in list_sessions():
        if s.get("state") in ("recorded", "partly undone") and not s.get("shadows_deleted"):
            print(f"Note: session {name} still holds a shadow copy. Run `cleanroom accept {name}` or "
                  f"`cleanroom undo {name}` when you are done with it.")
    try:
        drives = norm_drives(args.drive)
    except ValueError as e:
        raise SystemExit(f"cleanroom: {e}") from None
    missing = missing_program(cmd)
    if missing:
        raise SystemExit(f"cleanroom: {missing}")
    return record(cmd, drives, args.keep_trace, os.getcwd(), CliReport())[0]


class CliReport:
    """How `cleanroom run` tells each step of a recording: printed lines."""

    def session(self, sd):
        print(f"Session {os.path.basename(sd)}")

    def asking(self, already_admin):
        if not already_admin:
            print("Asking Windows for administrator rights (for the trace and the shadow copy)...")
        else:
            print("Note: this window is already elevated, so the command also runs as administrator.")

    def cancelled(self, message):
        print(message)

    def starting(self, drives):
        print(f"Making a shadow copy of {', '.join(drives)} and starting the trace...", flush=True)

    def recording(self, cmd):
        print(f"Recording. Running: {subprocess.list2cmdline(cmd)}\n", flush=True)

    def lingering(self, n):
        print(f"\nThe command is done, but {rs.plural(n, 'process', 'processes')} it started "
              f"{'is' if n == 1 else 'are'} still running. Recording until "
              f"{'it ends' if n == 1 else 'they end'} (Ctrl+C stops now)...", flush=True)

    def not_started(self, program, error):
        print(f"Could not start {program}: {error.strerror or error}.")

    def ended(self, how, rc, seconds):
        print(f"\n{end_note(how, rc, seconds)} Working out what changed...", flush=True)

    def failed(self, error, sd):
        print(f"Recording failed: {error}\nDetails: {os.path.join(sd, 'helper.log')}")

    def recorded(self, session):
        print_changes(session)
        t = session["trace"]
        print(f"\nTrace: {t['events']:,} events, {t['events_in_tree']:,} of them from the command's "
              f"{rs.plural(len(t['processes']), 'process', 'processes')}. Read in {t['seconds_read']} s, "
              f"compared in {t['seconds_compare']} s.")
        if t["lost"]:
            print(f"Warning: Windows dropped {rs.plural(t['lost'], 'trace event or buffer', 'trace events or buffers')}"
                  ", so the record may miss some changes.")
        if t.get("unresolved_names"):
            print(f"Left out: {unresolved_text(t['unresolved_names'])}")
        print("Next: `cleanroom undo` puts everything back, or `cleanroom accept` keeps it and deletes the shadow copy.")


def record(cmd, drives, keep_trace, cwd, report, start=None, stop=None):
    """Record one command: shadow copy and trace through the elevated helper,
    then the command itself, told step by step to `report` (CliReport prints
    them; the window shows them). `start(cmd, sd)` starts the command suspended
    (start_command by default); `stop()`, polled while it runs, ends it and
    everything it started. Returns (exit code, session folder or None)."""
    start = start or start_command
    sd = new_session_dir(cmd)
    cfg = {"command": cmd, "cwd": cwd, "drives": drives, "parent_pid": os.getpid(),
           "started": time.time(), "keep_trace": keep_trace, "usn": {}}
    try:  # where the change journal is now, so verify can read what was created from here on
        import filesearch as fs
        cfg["usn"]["C:"] = list(fs.journal_position("C:"))
    except OSError:
        pass
    write_json(os.path.join(sd, "config.json"), cfg)
    report.session(sd)
    report.asking(is_admin())
    try:
        helper = launch_helper("_record", sd)
    except Cancelled as e:
        shutil.rmtree(sd, ignore_errors=True)
        report.cancelled(str(e))
        return 1, None
    report.starting(drives)
    wait_for_file(os.path.join(sd, "ready.json"), helper, "starting the trace", timeout=300)
    report.recording(cmd)
    job = kernel32.CreateJobObjectW(None, None)
    t0 = time.time()
    root_pid, rc, how = None, None, "finished"

    def stopped():
        if stop is not None and stop():
            kernel32.TerminateJobObject(job, 1)
            return True
        return False

    try:
        p = start(cmd, sd)
        root_pid = p.pid
        write_json(os.path.join(sd, "root.json"), {"root_pid": p.pid})
        kernel32.AssignProcessToJobObject(job, int(p._handle))
        ntdll.NtResumeProcess(int(p._handle))
        if stop is None:
            rc = p.wait()
        else:
            while (rc := p.poll()) is None and not stopped():
                time.sleep(0.1)
            if rc is None:
                how = "stopped"
        shown = False
        while how != "stopped" and job_active(job)[0] > 0:
            if stopped():
                how = "stopped"
                break
            if not shown and time.time() - t0 > 2:
                report.lingering(job_active(job)[0])
                shown = True
            time.sleep(0.2)
    except KeyboardInterrupt:
        how = "stopped"
    except OSError as e:  # not found, or not a program Windows can run
        how = "not started"
        report.not_started(cmd[0], e)
    finally:
        write_json(os.path.join(sd, "done.json"), {"exit_code": rc, "root_pid": root_pid, "ended": time.time(),
                                                   "ran": round(time.time() - t0, 1)})
    report.ended(how, rc, time.time() - t0)
    wait_for_file(os.path.join(sd, "result.json"), helper, "reading the trace", timeout=3600)
    res = read_json(os.path.join(sd, "result.json"))
    if not res["ok"]:
        report.failed(res["error"], sd)
        return 1, sd
    report.recorded(read_json(os.path.join(sd, "session.json")))
    return 0, sd


def unresolved_text(n):
    return (f"{rs.plural(n, 'change')} to a key or file the trace could not name "
            "(often Windows' own note of which programs ran).")


def end_note(how, rc, seconds):
    """One line on how the recorded command ended: 'finished', 'stopped' (Ctrl+C) or 'not started'."""
    if how == "not started":
        return "Nothing ran, so the record will be empty."
    if how == "stopped":
        return f"Stopped after {seconds:.1f} s. The record holds what happened until then."
    return f"The command finished in {seconds:.1f} s (exit code {rc})."


def step_parts(s):
    """One undo step as (verb, what, changed since the session, note or None)."""
    what = s.get("path") or s["key"] + (f"  ->  \"{s['value']}\"" if s.get("value") is not None else "")
    verb = {"restore_dir": "recreate folder", "restore_file": "restore", "remove_file": "remove",
            "remove_dir": "remove folder", "restore_key": "recreate key", "restore_value": "restore value",
            "delete_value": "remove value", "delete_key": "remove key"}[s["op"]]
    return verb, what, bool(s.get("changed_since")), s.get("note") or None


def describe_step(s):
    verb, what, changed, note = step_parts(s)
    warn = "  [!] changed since the session" if changed else ""
    note = f"  ({note})" if note else ""
    return f"  {verb:<15} {what}{warn}{note}"


def cmd_undo(args):
    sd, session = find_session(args.session)
    if session.get("state") in ("undone", "accepted"):
        raise SystemExit(f"Session {session['id']} is already {session['state']}.")
    plan = build_plan(session)
    steps = plan["steps"]
    if not steps:
        if session["files"] or session["registry"]:
            print("Nothing to undo: every recorded change is already back as it was.")
        else:
            print(f"Session {session['id']} recorded no changes, so there is nothing to undo.")
        if not session.get("shadows_deleted"):
            print(f"`cleanroom accept {session['id']}` deletes the shadow copy it still holds.")
        return 0
    if session.get("shadows_deleted"):
        raise SystemExit("Its shadow copy is gone, so the old contents cannot be restored.")
    print(f"Undo session {session['id']}: {subprocess.list2cmdline(session['command'])}")
    print(f"These {len(steps)} steps will run, and nothing else:")
    for s in steps:
        print(describe_step(s))
    changed = [s for s in steps if s.get("changed_since")]
    if changed:
        print(f"\nWARNING: {len(changed)} of these changed after the session ended. Undoing them loses those "
              "later changes (the current version is kept in the session's undo-backup folder).")
    print(f"\nAnything removed or overwritten is first kept in {os.path.join(sd, 'undo-backup')}")
    if not args.yes:
        try:
            answer = input("Type yes to undo: ")
        except (EOFError, KeyboardInterrupt):  # no answer: input closed, Ctrl+Z or Ctrl+C
            print()
            answer = ""
        if answer.strip().lower() != "yes":
            print("Nothing done.")
            return 1
    try:
        res = run_undo(sd, plan, args.keep_shadow)
    except Cancelled as e:
        print(e)
        return 1
    if res.get("error"):
        print(f"Undo failed: {res['error']}")
        return 1
    bad = [r for r in res["results"] if not r["ok"]]
    notes = [r for r in res["results"] if r.get("note")]
    print(f"\nUndo: {len(res['results']) - len(bad)} of {len(res['results'])} steps done.")
    for r in notes:
        print(f"  note: {r['what']}: {r['note']}")
    for r in bad:
        print(f"  FAILED: {r['what']}: {r['error']}")
    left = len(session.get("unsupported") or [])
    if left:
        print(f"{left} more can't be undone and {'was' if left == 1 else 'were'} left alone. "
              f"`cleanroom show {session['id']}` lists {'it' if left == 1 else 'them'}.")
    if not bad:
        print("Shadow copy deleted." if not args.keep_shadow else "Shadow copy kept (--keep-shadow).")
    print()
    return cmd_verify(argparse.Namespace(session=session["id"]))


def run_undo(sd, plan, keep_shadow=False):
    """Hand an undo plan to the elevated helper and return its result
    ({"results": [...]} or {"error": ...}). Raises Cancelled on a no."""
    plan["keep_shadow"] = keep_shadow
    write_json(os.path.join(sd, "undo-plan.json"), plan)
    for f in ("undo-result.json",):
        if os.path.exists(os.path.join(sd, f)):
            os.remove(os.path.join(sd, f))
    helper = launch_helper("_undo", sd)
    wait_for_file(os.path.join(sd, "undo-result.json"), helper, "undoing", timeout=3600)
    return read_json(os.path.join(sd, "undo-result.json"))


def run_accept(sd):
    """Delete a session's shadow copy through the elevated helper and return
    its result ({"ok": ...}). Raises Cancelled on a no."""
    helper = launch_helper("_accept", sd)
    wait_for_file(os.path.join(sd, "accept-result.json"), helper, "deleting the shadow copy", timeout=300)
    return read_json(os.path.join(sd, "accept-result.json"))


def verify_session(session, everywhere=False):
    """Check every recorded change is back, then look for leftovers. Returns
    problems, checked, leftovers, how (journal or walk) and the time each took."""
    t0 = time.time()
    problems, checked, _ = verify(session, places=[])
    t1 = time.time()
    leftovers, how = find_leftovers(session, everywhere=everywhere)
    return {"problems": problems, "checked": checked, "leftovers": leftovers, "how": how,
            "seconds_check": t1 - t0, "seconds_look": time.time() - t1}


def cmd_verify(args):
    sd, session = find_session(args.session)
    everywhere = getattr(args, "everywhere", False)
    v = verify_session(session, everywhere=everywhere)
    problems, checked, leftovers, how = v["problems"], v["checked"], v["leftovers"], v["how"]
    print(f"Verify session {session['id']} ({session['state']}): {rs.plural(checked, 'recorded change')} checked "
          f"in {v['seconds_check']:.1f} s, leftovers looked for in {v['seconds_look']:.1f} s "
          f"({'from the change journal' if how == 'journal' else 'by walking the folders'}).")
    if problems:
        print(f"{len(problems)} not back to how they were:")
        for p in problems[:50]:
            print(f"  {p}")
    else:
        print("All recorded changes are reverted.")
    if everywhere and how == "journal":
        where = "anywhere on C:"
    else:
        where = "in the usual leftover places (pip and uv caches, .cache, NVIDIA ComputeCache, %TEMP%, Python folders)"
    if leftovers:
        print(f"Born {where} during the session but not in its record "
              f"(made by another program, or missed by the trace; left alone): {len(leftovers)}")
        for p, n in leftovers[:15 if not everywhere else 200]:
            print(f"  {p}" + (f"   (+{n} inside)" if n else ""))
    else:
        print(f"Nothing new {where} from the session window.")
    if how == "journal" and not everywhere:
        print("To see everything created anywhere on C: in that time (by any program): "
              "cleanroom verify --everywhere")
    return 0 if not problems else 1


def cmd_accept(args):
    sd, session = find_session(args.session)
    if session.get("shadows_deleted"):
        print("Its shadow copy is already gone.")
        return 0
    print(f"Keeping the changes of {session['id']} and deleting its shadow copy (needs administrator rights).")
    try:
        res = run_accept(sd)
    except Cancelled as e:
        print(e)
        return 1
    print("Done." if res["ok"] else f"Failed: {res['error']}")
    return 0 if res["ok"] else 1


def cmd_list(args):
    rows = list_sessions()
    if not rows:
        print("No sessions yet. `cleanroom run -- COMMAND` records one.")
    for name, s in rows:
        shadow = "shadow copy kept" if not s.get("shadows_deleted") else "no shadow copy"
        print(f"{name}   {s['state']:<13} {rs.plural(len(s['files']), 'file change')}, "
              f"{rs.plural(len(s['registry']), 'registry change')}, {shadow}   "
              f"{subprocess.list2cmdline(s['command'])}")
    return 0


def cmd_show(args):
    sd, session = find_session(args.session)
    code = session.get("exit_code")
    print(f"{session['id']}   {session['state']}   started {now_text(session['started'])}   "
          f"exit code {'unknown' if code is None else code}")
    print(f"Command: {subprocess.list2cmdline(session['command'])}   (in {session['cwd']})")
    if session.get("aborted"):
        print("The recording was cut short: the cleanroom window closed before the command finished, "
              "so what the command did after that is not in this record.")
    print_changes(session, limit=0 if args.all else 60)
    t = session["trace"]
    print("\nProcesses recorded: " + ", ".join(os.path.basename(p[2]) for p in t["processes"]))
    if t.get("unresolved_names"):
        print(f"Left out: {unresolved_text(t['unresolved_names'])}")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] in ("_record", "_undo", "_accept"):
        run_helper_mode(argv[0], argv[1])
        return 0
    p = argparse.ArgumentParser(
        prog="cleanroom", epilog=EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Run one command, record every file and registry change it makes, and undo\n"
                    "exactly those changes later. The old contents come from a shadow copy that\n"
                    "Windows takes just before the command runs.")
    sub = p.add_subparsers(dest="cmd", title="commands", metavar="COMMAND")
    which = "a session's name, or enough of its start to pick it (default: the last one)"
    r = sub.add_parser("run", help="run a command and record what it changes",
                       usage="cleanroom run [--drive D:] [--keep-trace] -- COMMAND...",
                       description="Run a command and record every file and registry change made by it and the "
                                   "processes it starts. Windows asks for administrator rights first, to take the "
                                   "shadow copy and start the trace.")
    r.add_argument("--drive", action="append", metavar="D:",
                   help="also shadow-copy this drive, for commands that write there; repeat for more "
                        "(C: is always included)")
    r.add_argument("--keep-trace", action="store_true", help="keep the raw trace.etl in the session folder")
    r.add_argument("command", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    u = sub.add_parser("undo", help="put back everything a session changed",
                       description="Put back every file and registry change a session recorded, then check the "
                                   "result. It lists the steps and asks first. Anything it removes or overwrites "
                                   "is kept in the session's undo-backup folder.")
    u.add_argument("session", nargs="?", metavar="SESSION", help=which)
    u.add_argument("--yes", action="store_true", help="undo without asking")
    u.add_argument("--keep-shadow", action="store_true", help="keep the shadow copy after undoing")
    v = sub.add_parser("verify", help="check that a session's changes are all undone",
                       description="Check that every recorded change is back as it was, and look for files made "
                                   "during the session that the record does not hold.")
    v.add_argument("session", nargs="?", metavar="SESSION", help=which)
    v.add_argument("--everywhere", action="store_true",
                   help="look for new files anywhere on C:, not just in the usual leftover places")
    a = sub.add_parser("accept", help="keep a session's changes and delete its shadow copy",
                       description="Keep a session's changes and delete its shadow copy, which frees the space it "
                                   "takes. After this the session can't be undone.")
    a.add_argument("session", nargs="?", metavar="SESSION", help=which)
    sub.add_parser("list", help="list every session", description="List every session, oldest first.")
    s = sub.add_parser("show", help="show what a session changed",
                       description="Show the files and registry keys and values a session created, changed or "
                                   "deleted.")
    s.add_argument("session", nargs="?", metavar="SESSION", help=which)
    s.add_argument("--all", action="store_true", help="show every line, not just the first 60")
    args = p.parse_args(argv)
    if args.cmd is None:
        p.print_help()
        return 0
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        return {"run": cmd_run, "undo": cmd_undo, "verify": cmd_verify, "accept": cmd_accept,
                "list": cmd_list, "show": cmd_show}[args.cmd](args)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130
    except RuntimeError as e:
        print(f"cleanroom: {e}")
        return 1


EXAMPLES = r"""
examples:
  cleanroom run -- pip install spandrel    run a command and record what it changes
  cleanroom show                           see what the last session changed
  cleanroom undo                           put all of it back, then check
  cleanroom accept                         keep the changes and delete the shadow copy
  cleanroom list                           every session so far

Running, undoing and accepting need administrator rights, so Windows asks each time.
Sessions are kept in %LOCALAPPDATA%\Sonar\cleanroom.
"""


if __name__ == "__main__":
    sys.exit(main())
