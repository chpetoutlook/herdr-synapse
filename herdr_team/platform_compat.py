"""Platform shims for the local Windows port of herdr-synapse.

The plugin is unix-first: it forks, flocks, signals, reads ``/dev/null`` and
talks to the Herdr server over an ``AF_UNIX`` socket. Windows has none of
those, so every unix-only primitive lives here with a Windows branch next to
it. The unix behaviour is untouched: a Windows branch is only taken when
``os.name == "nt"``.

The Windows mapping this port uses:

* **Transport.** Herdr's server socket becomes a Win32 named pipe whose name
  is the socket path VERBATIM, prefixed with ``\\\\.\\pipe\\``:
  ``C:\\Users\\me\\AppData\\Roaming\\herdr\\herdr.sock`` becomes
  ``\\\\.\\pipe\\C:\\Users\\me\\AppData\\Roaming\\herdr\\herdr.sock``. The pipe
  speaks the same line-JSON protocol the unix socket spoke. A pipe endpoint
  has no filesystem presence, so ``Path.exists()`` is meaningless for it and
  is never used as an existence test.
* **Daemonization.** ``os.fork`` becomes ``subprocess`` with
  ``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW``; the
  child reports through a status file instead of an inherited pipe fd.
* **Locking.** The POSIX ``flock`` call becomes ``msvcrt.locking`` over one byte.
* **Signals.** Windows has no ``SIGTERM`` delivery for a console-less
  process, so a stop request is a file the daemon polls; ``taskkill`` is the
  hard fallback.
* **Identity.** The daemon's identity token becomes the process creation
  time (UTC, second precision) instead of ``ps -o lstart=``. The Windows
  event hook computes the same token through ``Get-Process``/``.StartTime``.
* **Paths.** The config dir is ``%APPDATA%\\<app>`` and the state home is
  ``%LOCALAPPDATA%``; ``HOME`` may be unset, so ``USERPROFILE`` is the
  fallback.

Anything this module cannot express on Windows is left unix-only on purpose
and is called out in the port report.
"""

from __future__ import annotations

import ctypes
import errno
import os
import queue
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from herdr_team.errors import EXIT_REFUSED, HerdrTeamError

IS_WINDOWS = os.name == "nt"

#: Win32 named pipe prefix. The pipe name is the socket path, verbatim.
PIPE_PREFIX = "\\\\.\\pipe\\"

#: ``/dev/null`` on unix, ``NUL`` on Windows.
DEV_NULL = "NUL" if IS_WINDOWS else "/dev/null"

#: ``SIGALRM`` does not exist on Windows; the hook uses a thread there.
HAS_SIGALRM = hasattr(__import__("signal"), "SIGALRM")


# --------------------------------------------------------------------------
# transport


def pipe_path_for(socket_path: "os.PathLike[str] | str") -> str:
    """The Win32 named pipe the Herdr server listens on for ``socket_path``."""
    return PIPE_PREFIX + os.fspath(socket_path)


class ChannelTimeout(Exception):
    """A read on the channel passed its deadline."""


class HerdrChannel:
    """A byte channel to the Herdr server: a unix socket, or a named pipe.

    The surface mirrors the socket object ``herdr_team.api`` used on unix
    (``sendall`` / ``recv`` / ``settimeout`` / ``close``) so the protocol
    code above it does not change.
    """

    def __init__(self, socket_path: "os.PathLike[str] | str", timeout: Optional[float] = None) -> None:
        self.socket_path = os.fspath(socket_path)
        self.timeout = timeout
        if IS_WINDOWS:
            self._pipe = _WindowsPipe(self.socket_path)
            # The deadline has to reach the pipe: a pipe handle has no
            # kernel timeout of its own, so without this a slow or stuck
            # server would block the caller forever instead of timing out
            # like the unix socket does (2026-10-21 port fix).
            self._pipe.set_timeout(timeout)
        else:
            self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._sock.settimeout(timeout)
            self._sock.connect(self.socket_path)

    # -- socket-shaped API ----------------------------------------------------

    def settimeout(self, timeout: Optional[float]) -> None:
        self.timeout = timeout
        if IS_WINDOWS:
            self._pipe.set_timeout(timeout)
        else:
            self._sock.settimeout(timeout)

    def sendall(self, data: bytes) -> None:
        if IS_WINDOWS:
            self._pipe.sendall(data)
        else:
            self._sock.sendall(data)

    def recv(self, size: int) -> bytes:
        if IS_WINDOWS:
            return self._pipe.recv(size)
        return self._sock.recv(size)

    def close(self) -> None:
        if IS_WINDOWS:
            self._pipe.close()
        else:
            try:
                self._sock.close()
            except OSError:
                pass

    # -- helpers ---------------------------------------------------------------

    @property
    def fileno(self) -> int:
        if IS_WINDOWS:
            return self._pipe.fileno()
        return self._sock.fileno()


class LostPipeError(OSError):
    """The pipe connection was lost - the server closed it, or the handle went stale.

    This is NOT the same as the server not running. On Windows the Herdr
    server closes the pipe and the client's handle becomes invalid while the
    server keeps running: reporting that as ``server_not_running`` tells the
    daemon the server is gone, so it tears the subscription down and rebuilds
    it, over and over (measured on 2026-10-21: 313 ``agent.list`` failures
    and 105 subscription reconnects against a server that was provably up,
    with a burst of failed pane opens on every cycle).

    ``written`` says how many bytes of the request had already gone out when
    the pipe died. ``written == 0`` means the request never reached Herdr, so
    reconnecting and sending it again cannot duplicate anything.
    """

    def __init__(self, errno_: int, message: str, written: int = 0) -> None:
        super().__init__(errno_, message)
        self.written = int(written)


#: Win32 error codes that mean THE PIPE went away rather than the server:
#: ERROR_INVALID_HANDLE (6), ERROR_BROKEN_PIPE (109), ERROR_NO_DATA (232),
#: ERROR_PIPE_NOT_CONNECTED (233), ERROR_OPERATION_ABORTED (995),
#: ERROR_PIPE_NOT_CONNECTED (1168).
_LOST_PIPE_CODES = frozenset({6, 109, 232, 233, 995, 1168})


class PipeBusyError(OSError):
    """The pipe is there, but every instance of it is busy (ERROR_PIPE_BUSY).

    The Herdr server allows a limited number of concurrent pipe instances,
    and the daemon opens a fresh connection per request, so an open can lose
    the race. That is a TRANSIENT condition - wait a moment and open it
    again - and not a dead server.

    The port used to report it as "the pipe is not listening", which the
    daemon read as "the server is gone" and answered by tearing the
    subscription down and rebuilding it, over and over: 347 ``agent.list``
    failures and 116 subscription teardowns against a server that was
    provably up, each cycle costing a burst of failed pane opens
    (2026-10-21 port fix, W-15).
    """


class _WindowsPipe:
    """A Win32 named pipe as a byte stream with deadlines.

    The pipe is opened with the raw Win32 API (``CreateFileW`` +
    ``WriteFile``/``ReadFile``) rather than through Python's ``open()``:
    the CRT's ``_read``/``_write`` pair refuses a write once a read has
    happened on the same handle (EINVAL), and the raw API does not. The
    proven ``open(pipe, "r+b")`` recipe works for a strict write-then-read
    client, but the daemon keeps a subscription handle open, so the raw API
    is the one used here.

    Reads run on a worker thread because a synchronous pipe handle has no
    socket-style timeout; the thread pushes raw chunks and the reader
    reassembles them. The reader starts lazily on the first read so the
    first write always happens on a fresh handle.
    """

    def __init__(self, socket_path: str) -> None:
        self.pipe_path = pipe_path_for(socket_path)
        self._handle = _win_open_pipe(self.pipe_path)
        if self._handle is None:
            raise OSError(errno.ENOENT, "cannot connect to Herdr at {}: the pipe is not listening".format(self.pipe_path))
        self._chunks: "queue.Queue[Any]" = queue.Queue()
        self._buffer = bytearray()
        self._eof = False
        self._closed = False
        self._timeout_value: Optional[float] = None
        self._thread: Optional[threading.Thread] = None
        self._write_lock = threading.Lock()

    def _start_reader(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._reader, name="herdr-pipe-reader", daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        try:
            while not self._closed:
                chunk = _win_read_pipe(self._handle)
                if chunk is None:
                    break
                if not chunk:
                    continue
                self._chunks.put(chunk)
        except Exception as err:  # noqa: BLE001 - the reader reports, it never raises out
            self._chunks.put(err)
            return
        finally:
            # The reader owns the handle close: CloseHandle blocks while a
            # synchronous read is pending on it, and the read is pending right
            # up to this line (2026-10-21 port fix).
            self._close_handle()
        self._chunks.put(None)

    def fileno(self) -> int:
        return int(self._handle or 0)

    def sendall(self, data: bytes) -> None:
        payload = bytes(data)
        with self._write_lock:
            _win_write_pipe(self._handle, payload)

    def recv(self, size: int) -> bytes:
        self._start_reader()
        if self._eof and not self._buffer:
            return b""
        deadline = None if self.timeout_is_none() else time.monotonic() + self._timeout_value
        while not self._buffer:
            if deadline is None:
                item = self._chunks.get()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout("timed out reading {}".format(self.pipe_path))
                try:
                    item = self._chunks.get(timeout=remaining)
                except queue.Empty:
                    raise socket.timeout("timed out reading {}".format(self.pipe_path))
            if item is None:
                self._eof = True
                return b""
            if isinstance(item, Exception):
                raise item
            self._buffer.extend(item)
        chunk = bytes(self._buffer[:size])
        del self._buffer[:size]
        return chunk

    # The channel owns the deadline; the pipe reads it through these two.
    def timeout_is_none(self) -> bool:
        return self._timeout_value is None

    def set_timeout(self, timeout: Optional[float]) -> None:
        self._timeout_value = timeout

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # The reader thread may be sitting in a synchronous ReadFile on this
        # handle, and CloseHandle BLOCKS while a synchronous I/O is pending on
        # the handle - closing a subscription would hang forever (2026-10-21
        # port fix, found by the test suite). So the handle is closed by the
        # READER, once its read returns: the server closing the connection is
        # what ends the read.
        reader = self._thread
        if reader is None:
            self._close_handle()
            return
        reader.join(timeout=0.2)
        if not reader.is_alive():
            self._close_handle()

    def _close_handle(self) -> None:
        try:
            if self._handle is not None:
                _win_close_handle(self._handle)
                self._handle = None
        except OSError:
            pass


# --------------------------------------------------------------------------
# Win32 named-pipe primitives


#: ``GENERIC_READ | GENERIC_WRITE``
_GENERIC_READ_WRITE = 0xC0000000
#: ``OPEN_EXISTING``
_OPEN_EXISTING = 3
#: ``INVALID_HANDLE_VALUE``. Win32 hands it back as the unsigned pointer
#: value 0xFFFFFFFFFFFFFFFF (ctypes' ``c_void_p(-1).value``), not as -1 - so a
#: check against -1 never matched, and a pipe that was NOT there came back as
#: an open handle whose first write failed with "the handle is invalid"
#: instead of "the pipe is not listening" (2026-10-21 port fix, W-15).
_INVALID_HANDLE = 0xFFFFFFFFFFFFFFFF


def _win_open_pipe(pipe_path: str) -> Optional[int]:
    """Open the named pipe for reading and writing; None when it is not there."""
    import ctypes
    from ctypes import wintypes

    kernel32 = _win_kernel32()
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(
        pipe_path,
        _GENERIC_READ_WRITE,
        0,
        None,
        _OPEN_EXISTING,
        0,
        None,
    )
    value = handle.value if hasattr(handle, "value") else handle
    if value is None or int(value) == _INVALID_HANDLE:
        code = ctypes.get_last_error()
        if code == 231:  # ERROR_PIPE_BUSY - every instance is in use
            raise PipeBusyError("all pipe instances of {} are busy".format(pipe_path))
        return None
    return int(value)


def _win_write_pipe(handle: Optional[int], data: bytes) -> None:
    import ctypes
    from ctypes import wintypes

    if handle is None:
        raise LostPipeError(errno.EPIPE, "the Herdr pipe is closed")
    kernel32 = _win_kernel32()
    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL
    view = memoryview(data)
    written = 0
    while written < len(data):
        chunk = bytes(view[written:])
        buffer = ctypes.create_string_buffer(chunk, len(chunk))
        count = wintypes.DWORD()
        ok = kernel32.WriteFile(handle, buffer, len(chunk), ctypes.byref(count), None)
        if not ok:
            code = ctypes.get_last_error()
            message = "write to the Herdr pipe failed: {}".format(ctypes.FormatError(code))
            if code in _LOST_PIPE_CODES:
                # The handle went stale: the CONNECTION is gone, the server
                # may well be up (2026-10-21 port fix, W-15).
                raise LostPipeError(_win_error_code(code), message, written)
            raise OSError(_win_error_code(code), message)
        if count.value == 0:
            raise LostPipeError(errno.EPIPE, "short write to the Herdr pipe", written)
        written += count.value


def _win_read_pipe(handle: Optional[int]) -> Optional[bytes]:
    """Read one chunk; None at EOF (the server closed the pipe)."""
    import ctypes
    from ctypes import wintypes

    if handle is None:
        return None
    kernel32 = _win_kernel32()
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(65536)
    count = wintypes.DWORD()
    ok = kernel32.ReadFile(handle, buffer, 65536, ctypes.byref(count), None)
    if not ok:
        code = ctypes.get_last_error()
        if code in (109, 232, 995, 1168):  # BROKEN_PIPE, NO_DATA, OPERATION_ABORTED, PIPE_NOT_CONNECTED
            return None
        message = "read from the Herdr pipe failed: {}".format(ctypes.FormatError(code))
        if code in _LOST_PIPE_CODES:
            # a stale handle: the CONNECTION is gone, the server may well be
            # up (2026-10-21 port fix, W-15).
            raise LostPipeError(_win_error_code(code), message)
        raise OSError(_win_error_code(code), message)
    if count.value == 0:
        return None
    return buffer.raw[: count.value]


def _win_close_handle(handle: int) -> None:
    from ctypes import wintypes

    kernel32 = _win_kernel32()
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(handle)


def _win_cancel_synchronous_io(thread_id: int) -> bool:
    """Cancel a pending SYNCHRONOUS I/O on another thread.

    ``CloseHandle`` blocks while a synchronous read is pending on the handle
    being closed, so the read has to be cancelled first (Windows Vista+).
    """
    kernel32 = _win_kernel32()
    cancel = getattr(kernel32, "CancelSynchronousIo", None)
    if cancel is None:
        return False
    cancel.argtypes = [ctypes.c_ulong]
    cancel.restype = ctypes.c_int
    return bool(cancel(ctypes.c_ulong(int(thread_id))))


def _win_error_code(code: int) -> int:
    """Map a Win32 error to an errno the callers already handle."""
    return {
        2: errno.ENOENT,
        3: errno.ENOENT,
        5: errno.EACCES,
        32: errno.EACCES,
        87: errno.EINVAL,
        109: errno.EPIPE,
        232: errno.EPIPE,
        995: errno.EINTR,
    }.get(int(code), errno.EIO)


# --------------------------------------------------------------------------
# process identity


def open_file(path: str, flags: int, mode: int) -> int:
    """Open a file on Windows so that a RENAME over it is allowed.

    Windows refuses to rename over a file that another handle has open, unless
    that handle was opened with ``FILE_SHARE_DELETE``. The board is read by a
    tailer that holds it open for the length of its read, so the rotation's
    rename failed with WinError 32 (ERROR_SHARING_VIOLATION) - and the board
    write lost a post (2026-10-21 port fix, W-16).

    ``os.open`` cannot ask for that share mode - the CRT's ``_wopen`` has no
    such option - so the file is opened with the Win32 API and the handle is
    handed to the CRT. Every other share mode is the permissive one, so a
    reader and a writer can be open at the same time, as on unix.

    On unix this is not used: ``os.open`` there already allows a rename over
    an open file.
    """
    import ctypes
    import msvcrt
    from ctypes import wintypes

    access = 0
    if flags & os.O_RDWR:
        access = 0x80000000 | 0x40000000  # GENERIC_READ | GENERIC_WRITE
    elif flags & os.O_WRONLY:
        access = 0x40000000  # GENERIC_WRITE
    else:
        access = 0x80000000  # GENERIC_READ
    if flags & os.O_APPEND:
        access |= 0x0004  # FILE_APPEND_DATA
    share = 0x00000001 | 0x00000002 | 0x00000004  # READ | WRITE | DELETE
    if flags & os.O_CREAT and flags & os.O_TRUNC:
        disposition = 5  # CREATE_ALWAYS
    elif flags & os.O_CREAT:
        disposition = 4  # OPEN_ALWAYS
    else:
        disposition = 3  # OPEN_EXISTING
    attributes = 0x80 if flags & os.O_APPEND else 0x40  # NORMAL | APPEND_DATA
    kernel32 = _win_kernel32()
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(path, access, share, None, disposition, attributes, None)
    value = handle.value if hasattr(handle, "value") else handle
    if value is None or int(value) == _INVALID_HANDLE:
        # The WinError is mapped to the errno and the exception class the
        # caller expects: a file that is not there must raise
        # FileNotFoundError, or the code that reads it (the daemon reads a
        # member's task file that may not exist) stops working (2026-10-21
        # port fix, W-16).
        raise ctypes.WinError(ctypes.get_last_error(), path)
    fd = msvcrt.open_osfhandle(int(value), os.O_BINARY | (flags & (os.O_RDONLY | os.O_WRONLY | os.O_RDWR | os.O_APPEND)))
    return fd


def _win_kernel32() -> Any:
    import ctypes

    return ctypes.WinDLL("kernel32", use_last_error=True)


def win_creation_filetime(pid: int) -> Optional[int]:
    """The process creation time as a Win32 FILETIME integer, or None."""
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:  # pragma: no cover - non-Windows
        return None
    kernel32 = _win_kernel32()
    process_query_limited_information = 0x1000
    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        ok = kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return None
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    finally:
        kernel32.CloseHandle(handle)


def filetime_to_iso(filetime: int) -> str:
    """FILETIME -> ``YYYY-MM-DDTHH:MM:SSZ`` (UTC, second precision).

    .NET's ``DateTime.FromFileTimeUtc`` rounds to the nearest millisecond
    before the Windows event hook ever sees the value, so the same rounding
    is applied here; both sides then truncate to the second, which is the
    resolution the comparison uses.
    """
    from datetime import datetime, timedelta, timezone

    millis = filetime // 10000
    if (filetime % 10000) >= 5000:
        millis += 1
    seconds = millis // 1000
    stamp = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def process_start_time(pid: int) -> Optional[str]:
    """The identity token of a live process, or None when it is gone.

    unix: ``ps -o lstart=`` trimmed (unchanged). Windows: the process
    creation time as ``YYYY-MM-DDTHH:MM:SSZ`` in UTC.
    """
    if IS_WINDOWS:
        filetime = win_creation_filetime(pid)
        if filetime is None:
            return None
        return filetime_to_iso(filetime)
    try:
        completed = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(int(pid))],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    text = completed.stdout.decode("utf-8", "replace").strip()
    if completed.returncode != 0 or not text:
        return None
    return text


def pid_alive(pid: int) -> bool:
    """True when a process with this pid exists.

    Windows note: ``os.kill(pid, 0)`` would TERMINATE the process there
    (``os.kill`` maps to ``TerminateProcess``), so the Windows branch asks
    the kernel instead.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if IS_WINDOWS:
        return _win_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True


def _win_pid_alive(pid: int) -> bool:
    try:
        from ctypes import wintypes
    except ImportError:  # pragma: no cover - non-Windows
        return False
    kernel32 = _win_kernel32()
    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes_byref(code)):
            return True
        return int(code.value) == still_active
    finally:
        kernel32.CloseHandle(handle)


def ctypes_byref(value: Any) -> Any:
    import ctypes

    return ctypes.byref(value)


def terminate_pid(pid: int, force: bool = False) -> bool:
    """Ask a process to stop; True when the request was delivered."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if IS_WINDOWS:
        argv = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            argv.append("/F")
        try:
            completed = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return completed.returncode == 0
    import signal as _signal

    try:
        os.kill(pid, _signal.SIGKILL if force else _signal.SIGTERM)
    except OSError:
        return False
    return True


def kill_process_group(pid: int, sig: int) -> None:
    """Signal a whole process group; the unix ``killpg`` semantics.

    Windows has no process groups in the POSIX sense: a detached child is
    killed as a tree with ``taskkill /T``.
    """
    if IS_WINDOWS:
        terminate_pid(pid, force=True)
        return
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


# --------------------------------------------------------------------------
# process groups / detached children


def detached_creation_flags() -> int:
    """``creationflags`` for a detached child (0 on unix)."""
    if not IS_WINDOWS:
        return 0
    import subprocess as _subprocess

    flags = 0
    for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
        flags |= getattr(_subprocess, name, 0)
    return flags


def no_window_creation_flags() -> int:
    """``creationflags`` for a child that must not flash a console window (0 on unix).

    Pass as ``creationflags=no_window_creation_flags()`` to ``subprocess.run``/
    ``Popen`` for console-subsystem children (``bd``, ``git``, ``python.exe``,
    ``node.exe``, ``cmd.exe``) launched from the daemon or any GUI-less parent.
    Windows ``CREATE_NO_WINDOW`` (0x08000000) suppresses the visible console
    without affecting ``capture_output``/pipes. Mirrors upstream opencode
    ``windowsHide: true`` fix (#52266).
    """
    if not IS_WINDOWS:
        return 0
    import subprocess as _subprocess
    return getattr(_subprocess, "CREATE_NO_WINDOW", 0x08000000)


def spawn_detached(
    argv: Sequence[str],
    env: Optional[Dict[str, str]] = None,
    cwd: Optional[str] = None,
) -> "subprocess.Popen":
    """Start a child that outlives its parent.

    unix: ``start_new_session`` (a new session, no controlling terminal).
    Windows: ``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP |
    CREATE_NO_WINDOW`` so the child is not killed with the console and
    never flashes a window.
    """
    argv = [str(a) for a in argv]
    if IS_WINDOWS:
        return subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=detached_creation_flags(),
            close_fds=True,
        )
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def start_new_session_supported() -> bool:
    """``start_new_session`` is ignored on Windows; use the creation flags."""
    return not IS_WINDOWS


# --------------------------------------------------------------------------
# misc


def chmod_quiet(path: "os.PathLike[str] | str", mode: int) -> None:
    """``os.chmod`` that never fails; POSIX modes are meaningless on Windows."""
    if IS_WINDOWS:
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def read_at(fd: int, size: int, offset: int) -> bytes:
    """Read ``size`` bytes at ``offset`` without moving the write cursor.

    POSIX uses ``os.pread``; Windows has no ``pread``, so the read pointer
    is moved and restored (``O_APPEND`` keeps every write at the tail
    anyway).
    """
    pread = getattr(os, "pread", None)
    if pread is not None:
        return pread(fd, size, offset)
    try:
        current = os.lseek(fd, 0, os.SEEK_CUR)
    except OSError:
        current = None
    if current is None:
        # Not seekable (a pipe): read from where the handle stands.
        try:
            return os.read(fd, size)
        except OSError:
            return b""
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size)
    except OSError:
        return b""
    finally:
        try:
            os.lseek(fd, current, os.SEEK_SET)
        except OSError:
            pass


def nofollow_flags() -> int:
    """``O_NOFOLLOW|O_CLOEXEC`` where they exist (0 on Windows)."""
    flags = 0
    for name in ("O_NOFOLLOW", "O_CLOEXEC"):
        flags |= int(getattr(os, name, 0))
    return flags


def is_executable(path: "os.PathLike[str] | str") -> bool:
    """Whether a launcher may be executed.

    POSIX ``X_OK`` has no Windows meaning, so the Windows branch accepts a
    file that exists (the launcher is invoked through ``cmd``/``powershell``).
    """
    if IS_WINDOWS:
        return os.path.isfile(path)
    return os.access(path, os.X_OK)


def split_command_line(raw: str) -> List[str]:
    """Split a command line the way THIS platform does.

    unix: a shell word list, POSIX rules - unchanged. Windows: the C
    runtime's rules, where a double quote groups and a backslash is an
    ordinary character.

    It matters for ``$EDITOR``: ``"C:\\Program Files\\Microsoft VS Code\\
    code.exe --wait"`` is the normal Windows case, and POSIX rules eat the
    backslashes and split the path on its spaces, so the product cannot find
    the editor at all (measured 2026-10-22: the value became
    ``['C:Program', 'FilesMicrosoft', 'VS', 'Codecode.exe', '--wait']``). A
    quoted path is how a Windows command line says it, and it survives this
    split whole - on both platforms.
    """
    if not IS_WINDOWS:
        return shlex.split(raw)
    lexer = shlex.shlex(raw, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    return list(lexer)


def temp_dir(env: Optional[Dict[str, str]] = None) -> str:
    """A writable temp dir: ``%TEMP%`` on Windows, ``/tmp`` on unix."""
    if IS_WINDOWS:
        source = env if env is not None else os.environ
        for name in ("TEMP", "TMP", "LOCALAPPDATA"):
            value = source.get(name)
            if value:
                return value
        return os.path.abspath(".")
    return "/tmp"


# --------------------------------------------------------------------------
# session identity
# --------------------------------------------------------------------------

#: The markers a HARNESS plants in the environment of the commands it runs.
#: Herdr's own variables (``HERDR_ENV``, ``TERM_PROGRAM``) are NOT here: they
#: are planted in every pane, human or agent, so they cannot tell the two
#: apart. These can: a human in a plain shell pane has none of them.
#:
#: ``AGENT`` is DELIBERATELY NOT HERE even though it looks like a harness
#: marker: Herdr itself sets it (measured - the name is in the Herdr
#: binary), so a human's plain shell pane carries it too, and including it
#: would close the outside tier for the operator. The list holds only
#: names Herdr does not set, and each entry is a harness's own fact.
#:
#: The list is the conventional names the harnesses use. It is a
#: discriminator, not a trust anchor - see ``harness_marker_in_env``.
HARNESS_MARKER_VARS = (
    "AI_AGENT", "OPENCODE", "OPENCODE_TERMINAL", "CLAUDE", "CLAUDECODE",
    "CLAUDE_CODE", "CODEX", "CURSOR", "GEMINI", "AMP", "OPENAI", "AIDER",
    "GOOSE", "CRUSH", "QODO", "DROID",
)

#:
#: Executable names (base name, lowercased) for known agent harnesses.
#: Used by ``hosting_agent_pane`` to detect agent-originated processes
#: on Windows where the shared opencode service breaks pane ancestry.
#: Kept in sync with ``HARNESS_MARKER_VARS``.
HARNESS_EXE_VARS = (
    "opencode.exe", "claude.exe", "codex.exe", "gemini.exe", "amp.exe",
    "aider.exe", "goose.exe", "crush.exe", "qodo.exe", "droid.exe",
)

#:
#: Executable names (base name, lowercased) for superuser agents.
#: These are ALLOWED through the W-1 ancestry sweep even when they
#: appear in the process ancestry. Configured via team config
#: ``work.superuser_exes``. The default includes the Synapse
#: superuser agent executable name.
SUPERUSER_EXE_VARS = (
    "synapse-superuser.exe", "synapse_superuser.exe",
)


def harness_marker_in_env(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The name of the harness marker in this environment, or None.

    A harness plants these in the environment of the commands it runs, and
    they are inherited by every child - so their presence says "an agent
    harness started this process", and their absence says "a human's shell
    did". That is a weaker fact than a session id (a caller controls its
    own environment), and it is used only to decide the SAFE default for a
    process that cannot be attributed: an agent we cannot place is refused
    from the human gates rather than trusted as the operator.

    The operator's own path is unaffected - a human in a plain shell pane
    has no harness marker, so they keep the outside tier.
    """
    source = os.environ if env is None else env
    for name in HARNESS_MARKER_VARS:
        value = source.get(name)
        if value:
            return name
    return None


def session_ids_in_env(env: Optional[Dict[str, str]] = None) -> List[str]:
    """The agent-session ids present in this process's environment.

    Herdr reports each agent pane's session id as ``agent_session.value``
    (``herdr:opencode`` -> ``ses_...``, ``herdr:claude`` -> a uuid), and the
    harness puts the SAME id in the environment of every command it runs.
    So a value in the environment that matches a pane's session id is that
    pane's session - which is how a process finds the pane it belongs to on
    Windows.

    The id is matched by VALUE, not by a list of variable names, so the
    answer does not have to be maintained per harness: opencode names it
    ``OPENCODE_SESSION_ID``, claude names it something else, and both are
    found the same way. A harness this port has never seen simply
    contributes nothing, which is the safe direction - the answer is
    "no session id" rather than a wrong one.

    The scan is over the values only, and the returned ids are the ones
    that look like session ids (longer than a few characters), so an
    ordinary environment variable is not mistaken for one.
    """
    source = os.environ if env is None else env
    found: List[str] = []
    for key, value in source.items():
        if not isinstance(value, str) or len(value) < 8:
            continue
        if value not in found:
            found.append(value)
    return found


def panes_for_session_ids(
    panes: Sequence[Dict[str, Any]],
    session_ids: Sequence[str],
) -> List[str]:
    """The pane ids whose ``agent_session.value`` is one of ``session_ids``.

    ``panes`` is a ``pane.list`` result. A session id that names more than
    one pane is a shared-server case (the same session drives two panes),
    and every one of them is returned: the answer is a SET of panes, and
    the caller decides what to do with a set that has more than one member.
    """
    wanted = set(session_ids)
    if not wanted:
        return []
    matched: List[str] = []
    for pane in panes:
        if not isinstance(pane, dict):
            continue
        session = pane.get("agent_session")
        if not isinstance(session, dict):
            continue
        value = session.get("value")
        pane_id = pane.get("pane_id")
        if isinstance(value, str) and value in wanted and isinstance(pane_id, str):
            if pane_id not in matched:
                matched.append(pane_id)
    return matched


# --------------------------------------------------------------------------
# process table
# --------------------------------------------------------------------------

#: How long a built table is reused.  The table is a snapshot of a moving
#: system - a pane's process comes and goes - so the cache is short-lived.
#: Measured: the table builds in about 20-30 ms on this machine, and the
#: identity layer asks for it on the hot path.
PROCESS_TABLE_TTL_S = 1.0

#: The built table, and when it was built: ``(table, names, monotonic)``.
_PROCESS_TABLE: Optional[Tuple[Dict[int, int], Dict[str, str], float]] = None


def win_process_table() -> Tuple[Dict[int, int], Dict[str, str]]:
    """``({pid: ppid}, {pid: exe name})`` for every process on this machine.

    Built with ``CreateToolhelp32Snapshot`` - a Win32 call, so it needs no
    subprocess and no shell, and it works on a machine that has no ``ps``.
    Returns empty dicts when the snapshot cannot be taken.
    """
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return {}, {}
    table: Dict[int, int] = {}
    names: Dict[str, str] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            table[pid] = int(entry.th32ParentProcessID)
            names[pid] = entry.szExeFile
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return table, names


def process_table() -> Tuple[Dict[int, int], Dict[str, str]]:
    """``({pid: ppid}, {pid: exe name})`` - the Windows process table, cached.

    Cached for :data:`PROCESS_TABLE_TTL_S` seconds: the table is a snapshot
    of a moving system, and the identity layer asks for it on the hot path
    (measured: about 20-30 ms to build, on a machine with 848 processes).
    """
    global _PROCESS_TABLE
    if not IS_WINDOWS:
        return {}, {}
    import time as _time
    now = _time.monotonic()
    cached = _PROCESS_TABLE
    if cached is not None and now - cached[2] < PROCESS_TABLE_TTL_S:
        return cached[0], cached[1]
    table, names = win_process_table()
    _PROCESS_TABLE = (table, names, now)
    return table, names


# --------------------------------------------------------------------------
# symlinks
# --------------------------------------------------------------------------

#: Win32 ``ERROR_PRIVILEGE_NOT_HELD``: Windows refuses to create a symlink
#: unless the process holds the symlink privilege (developer mode, or an
#: administrator token). The raw call then fails with WinError 1314.
_NO_SYMLINK_PRIVILEGE = 1314

#: cached answer of :func:`symlink_capability` - the privilege does not change
#: while the process runs, so the probe is asked once.
_SYMLINK_CAPABILITY: Optional[Tuple[bool, str]] = None


def looks_absolute(value: str) -> bool:
    """Whether a path LOOKS absolute, without asking the platform.

    ``Path(value).is_absolute()`` is a platform question: on Windows a path
    that starts with "/" is NOT absolute, and a path that starts with a drive
    letter is. The question this guards is a string question - "does this name
    Synapse's own canvas door?" - so on Windows it is answered as one, and
    the unix branch keeps the platform's own answer (measured 2026-10-22: a
    POSIX-shaped config path was reported MISSING on Windows, so a launch
    that carried the canvas door was reported broken).
    """
    if value.startswith("/"):
        return True
    return len(value) > 2 and value[1] == ":" and value[2] in ("\\", "/")


def symlink_capability() -> Tuple[bool, str]:
    """``(available, reason)`` - can this machine create a symlink at all?

    The answer comes from the PLATFORM, not from the test suite, so the
    product and the suite can never disagree about it. On unix a symlink
    always works. On Windows it needs a privilege, and the only honest
    answer is the one the platform gives when asked: the probe creates a
    symlink in a temp dir and removes it again, and the reason it carries
    is the error the platform reported.
    """
    global _SYMLINK_CAPABILITY
    if _SYMLINK_CAPABILITY is not None:
        return _SYMLINK_CAPABILITY
    if not IS_WINDOWS:
        _SYMLINK_CAPABILITY = (True, "symlinks are available on this platform")
        return _SYMLINK_CAPABILITY
    probe = tempfile.mkdtemp(prefix="ht-symlink-cap-")
    try:
        target = os.path.join(probe, "target")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("x")
        try:
            os.symlink(target, os.path.join(probe, "link"))
        except (OSError, NotImplementedError) as err:
            _SYMLINK_CAPABILITY = (
                False,
                "this Windows machine cannot create symlinks: {}: {}".format(type(err).__name__, err),
            )
            return _SYMLINK_CAPABILITY
        _SYMLINK_CAPABILITY = (True, "symlink creation is available on this machine")
        return _SYMLINK_CAPABILITY
    finally:
        try:
            os.remove(os.path.join(probe, "link"))
        except OSError:
            pass
        try:
            os.remove(os.path.join(probe, "target"))
        except OSError:
            pass
        try:
            os.rmdir(probe)
        except OSError:
            pass


def symlink_or_raise(source: "os.PathLike[str] | str", target: "os.PathLike[str] | str") -> None:
    """Create a symlink, or raise the typed refusal the CLI contract wants.

    On unix this is ``os.symlink`` and nothing else - the unix behaviour is
    unchanged, down to the exception type. On Windows a symlink needs a
    privilege; without it the raw call fails with WinError 1314, which
    reaches the user as a traceback and leaves the test suite with a path
    it cannot exercise. The port turns that one failure into a typed
    refusal: code ``symlink_unavailable``, exit 1 (``EXIT_REFUSED``), with
    the path and the platform's own reason in the details.

    Every product call site goes through here, so no caller can meet a raw
    WinError 1314.
    """
    try:
        os.symlink(source, target)
    except (OSError, NotImplementedError) as err:
        if not _is_missing_symlink_privilege(err):
            raise
        raise HerdrTeamError(
            "symlink_unavailable",
            "this Windows machine cannot create symlinks ({}); enable developer mode "
            "or run as administrator, or copy the target instead".format(err),
            EXIT_REFUSED,
            {
                "path": os.fspath(target),
                "reason": "{}: {}".format(type(err).__name__, err),
            },
        ) from err


def _is_missing_symlink_privilege(err: BaseException) -> bool:
    """Is this the Windows "no symlink privilege" failure?"""
    if isinstance(err, NotImplementedError):
        return True
    if not IS_WINDOWS:
        return False
    if getattr(err, "winerror", None) == _NO_SYMLINK_PRIVILEGE:
        return True
    # python maps ERROR_PRIVILEGE_NOT_HELD to EPERM, so the errno carries the
    # same refusal when the winerror is not available.
    return getattr(err, "errno", None) == errno.EPERM
