"""Own just the opt-in test peer and its descendants, including on timeout."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess


@contextlib.contextmanager
def _windows_job(peer):
    import ctypes as c
    from ctypes import wintypes as w

    class BasicLimits(c.Structure):
        _fields_ = [
            ("time_limits", c.c_int64 * 2),
            ("flags", w.DWORD),
            ("working_set", c.c_size_t * 2),
            ("process_limit", w.DWORD),
            ("affinity", c.c_size_t),
            ("priority", w.DWORD),
            ("scheduling", w.DWORD),
        ]

    class ExtendedLimits(c.Structure):
        _fields_ = [
            ("basic", BasicLimits),
            ("io_counters", c.c_uint64 * 6),
            ("memory", c.c_size_t * 4),
        ]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise c.WinError(c.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(
            job, 9, c.byref(limits), c.sizeof(limits)
        ):
            raise c.WinError(c.get_last_error())
        # Popen owns the handle. A PID lookup could race with a peer crash.
        if not kernel.AssignProcessToJobObject(job, int(peer._handle)):
            raise c.WinError(c.get_last_error())
        yield
    finally:
        kernel.CloseHandle(job)


@contextlib.contextmanager
def _posix_group(peer):
    try:
        yield
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(peer.pid, signal.SIGKILL)


@contextlib.contextmanager
def peer_process(args, *, cwd, env, timeout=25):
    """The peer must wait for its first stdin line before creating children."""
    with subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=os.name != "nt",
    ) as process:
        try:
            with (_windows_job if os.name == "nt" else _posix_group)(process):
                try:
                    yield process
                finally:
                    with contextlib.suppress(BrokenPipeError):
                        process.stdin.close()
                    process.wait(timeout=timeout)
        finally:
            # Also cover a failure before the first input line, e.g. job setup.
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
    assert process.returncode == 0
