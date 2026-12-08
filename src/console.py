"""A console inside the Sonar window.

Screen reads what a program writes to a terminal (text plus the VT escape
codes Windows' pseudo console sends) and keeps the lines, colours and cursor.
PtyProcess starts a program in a pseudo console (ConPTY, Windows 10 1809 and
later), suspended like cleanroom's own start, and hands its output to a
callback as text. Together they let the Clean room tab show a recorded
command and answer its questions, without a separate console window.
"""

import codecs
import ctypes
import ctypes.wintypes as wt
import subprocess
import threading

ESC = "\x1b"
BLANK = (" ", None)


class Screen:
    """A terminal screen of cols x rows, plus the lines that scrolled off its
    top (at most `keep`). Styles are None or (text colour, bold, background
    colour, inverse), each colour 0-15 or None for the console's own."""

    def __init__(self, cols=100, rows=30, keep=5000):
        self.cols, self.rows, self.keep = cols, rows, keep
        self.back = []          # lines that scrolled off: lists of (char, style)
        self.grid = [[] for _ in range(rows)]
        self.row = self.col = 0
        self.fg, self.bold, self.bg, self.inverse = None, False, None, False
        self.title = ""
        self.saved = (0, 0)
        self.replies = []
        self.state, self.buf = "text", ""

    # ---- reading ----------------------------------------------------------
    def feed(self, text):
        for ch in text:
            st = self.state
            if st == "text":
                if ch == ESC:
                    self.state, self.buf = "esc", ""
                elif ch >= " " and ch != "\x7f":
                    self._put(ch)
                else:
                    self._control(ch)
            elif st == "esc":
                if ch == "[":
                    self.state, self.buf = "csi", ""
                elif ch == "]":
                    self.state, self.buf = "osc", ""
                elif ch in "()*+":
                    self.state = "charset"
                else:
                    self.state = "text"
                    if ch == "7":
                        self.saved = (self.row, self.col)
                    elif ch == "8":
                        self.row, self.col = self.saved
                    elif ch == "M":
                        self.row = max(0, self.row - 1)
            elif st == "charset":
                self.state = "text"
            elif st == "csi":
                if "\x40" <= ch <= "\x7e":
                    self.state = "text"
                    self._csi(self.buf, ch)
                else:
                    self.buf += ch
            elif st == "osc":
                if ch == "\x07":
                    self._osc(self.buf)
                    self.state = "text"
                elif ch == ESC:
                    self.state = "osc_esc"
                else:
                    self.buf += ch
            elif st == "osc_esc":  # ESC \ ends an OSC too
                self._osc(self.buf)
                self.state = "text"

    def _control(self, ch):
        if ch == "\r":
            self.col = 0
        elif ch == "\n":
            self._down()
        elif ch == "\b":
            self.col = max(0, min(self.col, self.cols - 1) - 1)
        elif ch == "\t":
            self.col = min(self.cols - 1, (self.col // 8 + 1) * 8)

    def _down(self):
        if self.row == self.rows - 1:
            self.back.append(self.grid.pop(0))
            self.grid.append([])
            if len(self.back) > self.keep:
                del self.back[:len(self.back) - self.keep]
        else:
            self.row += 1

    def _line(self, r, upto):
        line = self.grid[r]
        if len(line) < upto:
            line.extend([BLANK] * (upto - len(line)))
        return line

    def _put(self, ch):
        if self.col >= self.cols:  # the wrap waits until there is something to put on the next line
            self.col = 0
            self._down()
        line = self._line(self.row, self.col + 1)
        style = (self.fg, self.bold, self.bg, self.inverse)
        line[self.col] = (ch, None if style == (None, False, None, False) else style)
        self.col += 1

    def _osc(self, body):
        num, _, text = body.partition(";")
        if num in ("0", "2"):
            self.title = text

    def _csi(self, body, final):
        private = body[:1] in "?>=<" and body != ""
        if private:
            return  # modes such as ?25h (cursor shown) change nothing that is drawn here
        parts = [p for p in body.split(";")]
        nums = [int(p) if p.isdigit() else 0 for p in parts]
        n = nums[0] if nums and nums[0] else 1
        if final in "Hf":
            r = nums[0] if nums and nums[0] else 1
            c = nums[1] if len(nums) > 1 and nums[1] else 1
            self.row, self.col = min(r, self.rows) - 1, min(c, self.cols) - 1
        elif final == "A":
            self.row = max(0, self.row - n)
        elif final == "B":
            self.row = min(self.rows - 1, self.row + n)
        elif final == "C":
            self.col = min(self.cols - 1, self.col + n)
        elif final == "D":
            self.col = max(0, min(self.col, self.cols - 1) - n)
        elif final == "E":
            self.row, self.col = min(self.rows - 1, self.row + n), 0
        elif final == "F":
            self.row, self.col = max(0, self.row - n), 0
        elif final == "G":
            self.col = min(n, self.cols) - 1
        elif final == "d":
            self.row = min(n, self.rows) - 1
        elif final == "J":
            how = nums[0] if nums else 0
            if how == 0:
                del self.grid[self.row][self.col:]
                for r in range(self.row + 1, self.rows):
                    self.grid[r] = []
            elif how == 1:
                for r in range(self.row):
                    self.grid[r] = []
                line = self._line(self.row, self.col + 1)
                line[:self.col + 1] = [BLANK] * (self.col + 1)
            else:
                self.grid = [[] for _ in range(self.rows)]
                if how == 3:
                    self.back = []
        elif final == "K":
            how = nums[0] if nums else 0
            line = self.grid[self.row]
            if how == 0:
                del line[self.col:]
            elif how == 1:
                line = self._line(self.row, self.col + 1)
                line[:self.col + 1] = [BLANK] * (self.col + 1)
            else:
                self.grid[self.row] = []
        elif final == "X":
            line = self._line(self.row, self.col + n)
            line[self.col:self.col + n] = [BLANK] * n
        elif final == "P":
            del self.grid[self.row][self.col:self.col + n]
        elif final == "@":
            line = self.grid[self.row]
            if len(line) > self.col:
                line[self.col:self.col] = [BLANK] * n
                del line[self.cols:]
        elif final == "L":
            for _ in range(n):
                self.grid.insert(self.row, [])
                self.grid.pop()
        elif final == "M":
            for _ in range(n):
                self.grid.pop(self.row)
                self.grid.append([])
        elif final == "S":
            for _ in range(n):
                self.back.append(self.grid.pop(0))
                self.grid.append([])
        elif final == "T":
            for _ in range(n):
                self.grid.pop()
                self.grid.insert(0, [])
        elif final == "m":
            self._sgr(nums if parts != [""] else [0])
        elif final == "n" and nums and nums[0] == 6:
            self.replies.append(f"{ESC}[{self.row + 1};{min(self.col, self.cols - 1) + 1}R")
        elif final == "s":
            self.saved = (self.row, self.col)
        elif final == "u":
            self.row, self.col = self.saved

    def _sgr(self, nums):
        i = 0
        while i < len(nums):
            k = nums[i]
            if k == 0:
                self.fg, self.bold, self.bg, self.inverse = None, False, None, False
            elif k == 1:
                self.bold = True
            elif k == 22:
                self.bold = False
            elif k == 7:
                self.inverse = True
            elif k == 27:
                self.inverse = False
            elif 30 <= k <= 37:
                self.fg = k - 30
            elif 90 <= k <= 97:
                self.fg = k - 90 + 8
            elif k == 39:
                self.fg = None
            elif 40 <= k <= 47:
                self.bg = k - 40
            elif 100 <= k <= 107:
                self.bg = k - 100 + 8
            elif k == 49:
                self.bg = None
            elif k in (38, 48):
                kind = nums[i + 1] if i + 1 < len(nums) else 0
                if kind == 5:  # one of 256 colours: the first 16 are the theme's, the rest fall back to its own
                    c = nums[i + 2] if i + 2 < len(nums) else 0
                    if k == 38:
                        self.fg = c if c < 16 else None
                    else:
                        self.bg = c if c < 16 else None
                    i += 2
                elif kind == 2:  # an exact colour: the theme's own keeps the console readable
                    if k == 38:
                        self.fg = None
                    else:
                        self.bg = None
                    i += 4
            i += 1

    # ---- what to draw -----------------------------------------------------
    def _all(self):
        rows = self.back + self.grid
        last = len(self.back) + self.row
        n = len(rows)
        while n > last + 1 and not any(c != " " for c, _ in rows[n - 1]):
            n -= 1
        while n > 0 and not any(c != " " for c, _ in rows[n - 1]):
            n -= 1
        return rows[:n]

    def lines(self):
        return ["".join(c for c, _ in line).rstrip() for line in self._all()]

    def runs(self, index):
        """Line `index` as [(text, style)], neighbours with one style joined."""
        out = []
        line = self._all()[index]
        while line and line[-1] == BLANK:
            line = line[:-1]
        for ch, style in line:
            if out and out[-1][1] == style:
                out[-1] = (out[-1][0] + ch, style)
            else:
                out.append((ch, style))
        return out

    def cursor(self):
        """(line, column) of the cursor, in lines() numbering."""
        return len(self.back) + self.row, min(self.col, self.cols)

    def take_replies(self):
        text, self.replies = "".join(self.replies), []
        return text

    def resize(self, cols, rows):
        while rows < self.rows:
            if self.row > 0:
                self.back.append(self.grid.pop(0))
                self.row -= 1
            else:
                self.grid.pop()
            self.rows -= 1
        while rows > self.rows:
            self.grid.append([])
            self.rows += 1
        self.cols = cols


KEYS = {"Return": b"\r", "KP_Enter": b"\r", "BackSpace": b"\x7f", "Tab": b"\t", "Escape": b"\x1b",
        "Up": b"\x1b[A", "Down": b"\x1b[B", "Right": b"\x1b[C", "Left": b"\x1b[D",
        "Home": b"\x1b[H", "End": b"\x1b[F", "Delete": b"\x1b[3~", "Insert": b"\x1b[2~",
        "Prior": b"\x1b[5~", "Next": b"\x1b[6~"}


def key_bytes(keysym, char):
    """What a console program reads for a key press in Tk (its keysym and the
    character Tk made of it), or None for keys that type nothing."""
    if keysym in KEYS:
        return KEYS[keysym]
    if char:
        return char.encode("utf-8")
    return None


# --------------------------------------------------------------------------
# The pseudo console
# --------------------------------------------------------------------------

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")

EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
STARTF_USESTDHANDLES = 0x00000100


class COORD(ctypes.Structure):
    _fields_ = [("X", wt.SHORT), ("Y", wt.SHORT)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
                ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
                ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE),
                ("hStdError", wt.HANDLE)]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD),
                ("dwThreadId", wt.DWORD)]


kernel32.CreatePseudoConsole.argtypes = [COORD, wt.HANDLE, wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
kernel32.CreatePseudoConsole.restype = ctypes.c_long
kernel32.ResizePseudoConsole.argtypes = [wt.HANDLE, COORD]
kernel32.ResizePseudoConsole.restype = ctypes.c_long
kernel32.ClosePseudoConsole.argtypes = [wt.HANDLE]
kernel32.ClosePseudoConsole.restype = None
kernel32.CreatePipe.argtypes = [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), ctypes.c_void_p, wt.DWORD]
kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD,
                                                       ctypes.POINTER(ctypes.c_size_t)]
kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                               ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
kernel32.CreateProcessW.argtypes = [wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL, wt.DWORD,
                                    ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p,
                                    ctypes.POINTER(PROCESS_INFORMATION)]
kernel32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
ntdll.NtResumeProcess.argtypes = [wt.HANDLE]


def _check(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


class PtyProcess:
    """A program in its own pseudo console, started suspended. Looks enough
    like a Popen for cleanroom.record(): pid, _handle, poll() and wait()."""

    def __init__(self, cmd, cwd, cols, rows, on_output):
        line = cmd if isinstance(cmd, str) else subprocess.list2cmdline(cmd)
        in_read, self._in = wt.HANDLE(), wt.HANDLE()
        self._out, out_write = wt.HANDLE(), wt.HANDLE()
        _check(kernel32.CreatePipe(ctypes.byref(in_read), ctypes.byref(self._in), None, 0))
        _check(kernel32.CreatePipe(ctypes.byref(self._out), ctypes.byref(out_write), None, 0))
        self._pc = wt.HANDLE()
        hr = kernel32.CreatePseudoConsole(COORD(cols, rows), in_read, out_write, 0, ctypes.byref(self._pc))
        if hr != 0:
            raise OSError(f"Windows could not make a console for the command (0x{hr & 0xFFFFFFFF:08X}).")
        size = ctypes.c_size_t()
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attrs = ctypes.create_string_buffer(size.value)
        _check(kernel32.InitializeProcThreadAttributeList(attrs, 1, 0, ctypes.byref(size)))
        try:
            _check(kernel32.UpdateProcThreadAttribute(attrs, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, self._pc,
                                                      ctypes.sizeof(wt.HANDLE), None, None))
            si = STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(si)
            # No standard handles of ours: the program gets the pseudo console's,
            # even when this process has its own output sent to a pipe.
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            si.lpAttributeList = ctypes.cast(attrs, ctypes.c_void_p)
            pi = PROCESS_INFORMATION()
            buf = ctypes.create_unicode_buffer(line)
            ok = kernel32.CreateProcessW(None, buf, None, None, False,
                                         EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT,
                                         None, cwd, ctypes.byref(si), ctypes.byref(pi))
            if not ok:
                err = ctypes.get_last_error()
                kernel32.ClosePseudoConsole(self._pc)
                for h in (in_read, out_write, self._in, self._out):
                    kernel32.CloseHandle(h)
                raise ctypes.WinError(err)
        finally:
            kernel32.DeleteProcThreadAttributeList(attrs)
        kernel32.CloseHandle(in_read)  # the pseudo console holds its own copies
        kernel32.CloseHandle(out_write)
        kernel32.CloseHandle(pi.hThread)
        self.pid, self._handle = pi.dwProcessId, pi.hProcess
        self.returncode = None
        self._closed = False
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._read, args=(on_output,), daemon=True)
        self._reader.start()

    def _read(self, on_output):
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buf = ctypes.create_string_buffer(8192)
        n = wt.DWORD()
        while kernel32.ReadFile(self._out, buf, len(buf), ctypes.byref(n), None) and n.value:
            text = dec.decode(buf.raw[:n.value])
            if text:
                on_output(text)
        tail = dec.decode(b"", final=True)
        if tail:
            on_output(tail)

    def resume(self):
        ntdll.NtResumeProcess(self._handle)

    def write(self, data):
        if self._closed or not data:
            return
        n = wt.DWORD()
        kernel32.WriteFile(self._in, data, len(data), ctypes.byref(n), None)

    def resize(self, cols, rows):
        if not self._closed:
            kernel32.ResizePseudoConsole(self._pc, COORD(cols, rows))

    def poll(self):
        if self.returncode is None and kernel32.WaitForSingleObject(self._handle, 0) == 0:
            code = wt.DWORD()
            kernel32.GetExitCodeProcess(self._handle, ctypes.byref(code))
            self.returncode = code.value
        return self.returncode

    def wait(self, timeout=None):
        kernel32.WaitForSingleObject(self._handle, 0xFFFFFFFF if timeout is None else int(timeout * 1000))
        return self.poll()

    def close(self):
        """End the pseudo console once the program is done: its last output is
        read before this returns."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        kernel32.ClosePseudoConsole(self._pc)
        self._reader.join(10)
        kernel32.CloseHandle(self._in)
        kernel32.CloseHandle(self._out)

    def kill(self):
        if self.poll() is None:
            kernel32.TerminateProcess(self._handle, 1)
        self.close()
