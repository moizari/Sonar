"""Minimal ETW reading with ctypes and the Windows TDH API (standard library only).

Reads a recorded .etl file in time order and decodes manifest events (the
Microsoft-Windows-Kernel-* providers) into dicts. Recording itself is done
with Windows' own `logman`, see cleanroom.py.
"""

import ctypes
import ctypes.wintypes as wt
import struct
import uuid

advapi = ctypes.WinDLL("advapi32", use_last_error=True)
tdh = ctypes.WinDLL("tdh", use_last_error=True)

ERROR_INSUFFICIENT_BUFFER = 122
PROCESS_TRACE_MODE_EVENT_RECORD = 0x10000000
INVALID_PROCESSTRACE_HANDLE = 0xFFFFFFFFFFFFFFFF
EVENT_HEADER_FLAG_32_BIT_HEADER = 0x0020

FILE_GUID = uuid.UUID("edd08927-9cc4-4e65-b970-c2560fb5c289")
REGISTRY_GUID = uuid.UUID("70eb4f03-c1de-4f73-a051-33d13d5413bd")
PROCESS_GUID = uuid.UUID("22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716")


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def from_uuid(cls, u):
        return cls.from_buffer_copy(u.bytes_le)

    def to_uuid(self):
        return uuid.UUID(bytes_le=bytes(self))


class EVENT_DESCRIPTOR(ctypes.Structure):
    _fields_ = [("Id", wt.USHORT), ("Version", ctypes.c_ubyte), ("Channel", ctypes.c_ubyte),
                ("Level", ctypes.c_ubyte), ("Opcode", ctypes.c_ubyte), ("Task", wt.USHORT),
                ("Keyword", ctypes.c_ulonglong)]


class EVENT_HEADER(ctypes.Structure):
    _fields_ = [("Size", wt.USHORT), ("HeaderType", wt.USHORT), ("Flags", wt.USHORT),
                ("EventProperty", wt.USHORT), ("ThreadId", wt.ULONG), ("ProcessId", wt.ULONG),
                ("TimeStamp", ctypes.c_longlong), ("ProviderId", GUID),
                ("EventDescriptor", EVENT_DESCRIPTOR), ("ProcessorTime", ctypes.c_ulonglong),
                ("ActivityId", GUID)]


class ETW_BUFFER_CONTEXT(ctypes.Structure):
    _fields_ = [("ProcessorNumber", ctypes.c_ubyte), ("Alignment", ctypes.c_ubyte), ("LoggerId", wt.USHORT)]


class EVENT_RECORD(ctypes.Structure):
    _fields_ = [("EventHeader", EVENT_HEADER), ("BufferContext", ETW_BUFFER_CONTEXT),
                ("ExtendedDataCount", wt.USHORT), ("UserDataLength", wt.USHORT),
                ("ExtendedData", ctypes.c_void_p), ("UserData", ctypes.c_void_p),
                ("UserContext", ctypes.c_void_p)]


class TIME_ZONE_INFORMATION(ctypes.Structure):
    _fields_ = [("Bias", wt.LONG), ("StandardName", wt.WCHAR * 32), ("StandardDate", wt.WORD * 8),
                ("StandardBias", wt.LONG), ("DaylightName", wt.WCHAR * 32), ("DaylightDate", wt.WORD * 8),
                ("DaylightBias", wt.LONG)]


class TRACE_LOGFILE_HEADER(ctypes.Structure):
    _fields_ = [("BufferSize", wt.ULONG), ("Version", wt.ULONG), ("ProviderVersion", wt.ULONG),
                ("NumberOfProcessors", wt.ULONG), ("EndTime", ctypes.c_longlong),
                ("TimerResolution", wt.ULONG), ("MaximumFileSize", wt.ULONG), ("LogFileMode", wt.ULONG),
                ("BuffersWritten", wt.ULONG), ("StartBuffers", wt.ULONG), ("PointerSize", wt.ULONG),
                ("EventsLost", wt.ULONG), ("CpuSpeedInMHz", wt.ULONG), ("LoggerName", ctypes.c_void_p),
                ("LogFileName", ctypes.c_void_p), ("TimeZone", TIME_ZONE_INFORMATION),
                ("BootTime", ctypes.c_longlong), ("PerfFreq", ctypes.c_longlong),
                ("StartTime", ctypes.c_longlong), ("ReservedFlags", wt.ULONG), ("BuffersLost", wt.ULONG)]


class EVENT_TRACE_HEADER(ctypes.Structure):
    _fields_ = [("Size", wt.USHORT), ("FieldTypeFlags", wt.USHORT), ("Version", wt.ULONG),
                ("ThreadId", wt.ULONG), ("ProcessId", wt.ULONG), ("TimeStamp", ctypes.c_longlong),
                ("Guid", GUID), ("ClientContext", wt.ULONG), ("Flags", wt.ULONG)]


class EVENT_TRACE(ctypes.Structure):
    _fields_ = [("Header", EVENT_TRACE_HEADER), ("InstanceId", wt.ULONG), ("ParentInstanceId", wt.ULONG),
                ("ParentGuid", GUID), ("MofData", ctypes.c_void_p), ("MofLength", wt.ULONG),
                ("ClientContext", wt.ULONG)]


EVENT_RECORD_CALLBACK = ctypes.WINFUNCTYPE(None, ctypes.POINTER(EVENT_RECORD))
BUFFER_CALLBACK = ctypes.WINFUNCTYPE(wt.ULONG, ctypes.c_void_p)


class EVENT_TRACE_LOGFILEW(ctypes.Structure):
    _fields_ = [("LogFileName", wt.LPWSTR), ("LoggerName", wt.LPWSTR), ("CurrentTime", ctypes.c_longlong),
                ("BuffersRead", wt.ULONG), ("ProcessTraceMode", wt.ULONG), ("CurrentEvent", EVENT_TRACE),
                ("LogfileHeader", TRACE_LOGFILE_HEADER), ("BufferCallback", BUFFER_CALLBACK),
                ("BufferSize", wt.ULONG), ("Filled", wt.ULONG), ("EventsLost", wt.ULONG),
                ("EventRecordCallback", EVENT_RECORD_CALLBACK), ("IsKernelTrace", wt.ULONG),
                ("Context", ctypes.c_void_p)]


advapi.OpenTraceW.restype = ctypes.c_ulonglong
advapi.OpenTraceW.argtypes = [ctypes.POINTER(EVENT_TRACE_LOGFILEW)]
advapi.ProcessTrace.restype = wt.ULONG
advapi.ProcessTrace.argtypes = [ctypes.POINTER(ctypes.c_ulonglong), wt.ULONG, ctypes.c_void_p, ctypes.c_void_p]
advapi.CloseTrace.restype = wt.ULONG
advapi.CloseTrace.argtypes = [ctypes.c_ulonglong]
tdh.TdhGetEventInformation.restype = wt.ULONG
tdh.TdhGetEventInformation.argtypes = [ctypes.POINTER(EVENT_RECORD), wt.ULONG, ctypes.c_void_p,
                                       ctypes.c_void_p, ctypes.POINTER(wt.ULONG)]
tdh.TdhGetManifestEventInformation.restype = wt.ULONG
tdh.TdhGetManifestEventInformation.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(EVENT_DESCRIPTOR),
                                               ctypes.c_void_p, ctypes.POINTER(wt.ULONG)]
tdh.TdhEnumerateManifestProviderEvents.restype = wt.ULONG
tdh.TdhEnumerateManifestProviderEvents.argtypes = [ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.POINTER(wt.ULONG)]

# TDH in-types we decode. Anything else ends decoding of that event.
T_UNICODESTRING, T_ANSISTRING, T_INT8, T_UINT8, T_INT16, T_UINT16 = 1, 2, 3, 4, 5, 6
T_INT32, T_UINT32, T_INT64, T_UINT64, T_FLOAT, T_DOUBLE, T_BOOLEAN = 7, 8, 9, 10, 11, 12, 13
T_BINARY, T_GUID, T_POINTER, T_FILETIME, T_SYSTEMTIME, T_SID, T_HEXINT32, T_HEXINT64 = 14, 15, 16, 17, 18, 19, 20, 21
FIXED = {T_INT8: "<b", T_UINT8: "<B", T_INT16: "<h", T_UINT16: "<H", T_INT32: "<i", T_UINT32: "<I",
         T_INT64: "<q", T_UINT64: "<Q", T_FLOAT: "<f", T_DOUBLE: "<d", T_BOOLEAN: "<i",
         T_HEXINT32: "<I", T_HEXINT64: "<Q", T_FILETIME: "<q"}
PROP_STRUCT, PROP_PARAM_LENGTH, PROP_PARAM_COUNT = 0x1, 0x2, 0x4


def _layout(buf):
    """Turn a TRACE_EVENT_INFO buffer into [(name, in_type, flags, count, length)]."""
    raw = bytes(buf)
    count = struct.unpack_from("<I", raw, 100)[0]  # PropertyCount
    props = []
    for i in range(count):
        flags, name_off, in_type, _out, _map, cnt, length = struct.unpack_from("<IIHHIHH", raw, 112 + 24 * i)
        name = ctypes.wstring_at(ctypes.addressof(buf) + name_off)
        props.append((name, in_type, flags, cnt, length))
    return props


def manifest_layouts(provider_guid):
    """{(event id, version): [property names and types]} straight from the manifest."""
    g = GUID.from_uuid(provider_guid)
    size = wt.ULONG(0)
    tdh.TdhEnumerateManifestProviderEvents(ctypes.byref(g), None, ctypes.byref(size))
    buf = ctypes.create_string_buffer(size.value)
    rc = tdh.TdhEnumerateManifestProviderEvents(ctypes.byref(g), buf, ctypes.byref(size))
    if rc:
        raise OSError(rc, "TdhEnumerateManifestProviderEvents failed")
    n = struct.unpack_from("<I", buf.raw, 0)[0]
    out = {}
    for i in range(n):
        desc = EVENT_DESCRIPTOR.from_buffer_copy(buf.raw, 8 + 16 * i)
        isize = wt.ULONG(0)
        tdh.TdhGetManifestEventInformation(ctypes.byref(g), ctypes.byref(desc), None, ctypes.byref(isize))
        ibuf = ctypes.create_string_buffer(isize.value)
        if tdh.TdhGetManifestEventInformation(ctypes.byref(g), ctypes.byref(desc), ibuf, ctypes.byref(isize)) == 0:
            out[(desc.Id, desc.Version)] = _layout(ibuf)
    return out


def decode(data, props, ptr_size=8):
    """Decode an event's user data with a property layout. Stops quietly at
    anything it does not understand, keeping what it got so far."""
    out = {}
    pos = 0
    n = len(data)
    for name, t, flags, _cnt, length in props:
        if flags & (PROP_STRUCT | PROP_PARAM_COUNT):
            break
        try:
            if t == T_UNICODESTRING:
                if flags & PROP_PARAM_LENGTH:
                    ln = out.get(props[length][0], 0) * 2
                    out[name] = data[pos:pos + ln].decode("utf-16-le", "replace")
                    pos += ln
                else:
                    end = pos
                    while end + 1 < n and (data[end] or data[end + 1]):
                        end += 2
                    out[name] = data[pos:end].decode("utf-16-le", "replace")
                    pos = end + 2
            elif t == T_ANSISTRING:
                end = data.index(b"\0", pos)
                out[name] = data[pos:end].decode("mbcs", "replace")
                pos = end + 1
            elif t in FIXED:
                fmt = FIXED[t]
                out[name] = struct.unpack_from(fmt, data, pos)[0]
                pos += struct.calcsize(fmt)
            elif t == T_POINTER:
                out[name] = struct.unpack_from("<Q" if ptr_size == 8 else "<I", data, pos)[0]
                pos += ptr_size
            elif t == T_GUID:
                out[name] = str(uuid.UUID(bytes_le=data[pos:pos + 16]))
                pos += 16
            elif t == T_BINARY:
                ln = out.get(props[length][0], 0) if flags & PROP_PARAM_LENGTH else length
                out[name] = data[pos:pos + ln]
                pos += ln
            elif t == T_SID:
                sub = data[pos + 1]
                ln = 8 + 4 * sub
                out[name] = data[pos:pos + ln]
                pos += ln
            elif t == T_SYSTEMTIME:
                out[name] = data[pos:pos + 16]
                pos += 16
            else:
                break
        except (struct.error, ValueError, IndexError):
            break
    return out


class EtlReader:
    """Reads an .etl file in time order. For each event, `on_event(pid, ts,
    provider_uuid, event_id, decode_fn)` is called; decode_fn() returns the
    fields as a dict (decoded only when asked, so skipping is cheap)."""

    def __init__(self, path):
        self.path = path
        self.layouts = {}
        self.events = 0
        self.lost = 0
        self.error = None

    def _props(self, rec):
        h = rec.EventHeader
        key = (bytes(h.ProviderId), h.EventDescriptor.Id, h.EventDescriptor.Version)
        props = self.layouts.get(key)
        if props is None:
            size = wt.ULONG(0)
            tdh.TdhGetEventInformation(rec, 0, None, None, ctypes.byref(size))
            buf = ctypes.create_string_buffer(max(size.value, 1))
            rc = tdh.TdhGetEventInformation(rec, 0, None, buf, ctypes.byref(size))
            props = _layout(buf) if rc == 0 else []
            self.layouts[key] = props
        return props

    def read(self, on_event):
        guids = {}

        def callback(prec):
            try:
                rec = prec.contents
                h = rec.EventHeader
                self.events += 1
                pg = bytes(h.ProviderId)
                prov = guids.get(pg)
                if prov is None:
                    prov = guids[pg] = uuid.UUID(bytes_le=pg)

                def dec():
                    data = ctypes.string_at(rec.UserData, rec.UserDataLength) if rec.UserDataLength else b""
                    ptr = 4 if h.Flags & EVENT_HEADER_FLAG_32_BIT_HEADER else 8
                    return decode(data, self._props(rec), ptr)

                on_event(h.ProcessId, h.TimeStamp, prov, h.EventDescriptor.Id, dec)
            except Exception as e:  # never let an exception cross into native code
                if self.error is None:
                    self.error = e

        cb = EVENT_RECORD_CALLBACK(callback)
        lf = EVENT_TRACE_LOGFILEW()
        lf.LogFileName = self.path
        lf.ProcessTraceMode = PROCESS_TRACE_MODE_EVENT_RECORD
        lf.EventRecordCallback = cb
        handle = advapi.OpenTraceW(ctypes.byref(lf))
        if handle == INVALID_PROCESSTRACE_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self.lost = lf.LogfileHeader.EventsLost + lf.LogfileHeader.BuffersLost
            h = ctypes.c_ulonglong(handle)
            rc = advapi.ProcessTrace(ctypes.byref(h), 1, None, None)
            if rc:
                raise OSError(rc, f"ProcessTrace failed ({rc})")
        finally:
            advapi.CloseTrace(handle)
        if self.error:
            raise self.error
        return self


if __name__ == "__main__":
    want = {FILE_GUID: {12, 26, 27, 28, 30, 19, 17}, REGISTRY_GUID: {1, 2, 3, 5, 6, 11},
            PROCESS_GUID: {1, 2}}
    for g, ids in want.items():
        print("=====", g)
        for (eid, ver), props in sorted(manifest_layouts(g).items()):
            if eid in ids:
                print(f"  id {eid} v{ver}: " + ", ".join(f"{p[0]}:{p[1]}" + ("*" if p[2] else "") for p in props))
