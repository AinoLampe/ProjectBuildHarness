"""A Windows job object around a command, so that everything it starts can be
ended (PBH-61). `taskkill /T` follows parent links and so misses a process
whose parent has already exited; membership of a job is inherited and stays."""

import subprocess
import sys

CREATE_SUSPENDED = 0x00000004

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)

    class Job:
        """The job of one command. The command must have been started with
        `CREATE_SUSPENDED`: it runs only once it is in the job, so it cannot
        start anything outside."""

        def __init__(self, process: "subprocess.Popen[str]") -> None:
            handle = wintypes.HANDLE(int(process._handle))  # type: ignore[attr-defined]
            self._job = _kernel32.CreateJobObjectW(None, None)
            if self._job and not _kernel32.AssignProcessToJobObject(self._job, handle):
                self.close()  # `taskkill` is what remains
            _ntdll.NtResumeProcess(handle)

        def terminate(self) -> None:
            if self._job:
                _kernel32.TerminateJobObject(self._job, 1)

        def close(self) -> None:
            """Forget the job. What still runs in it keeps running, as the
            background processes of a finished command do on other systems."""
            if self._job:
                _kernel32.CloseHandle(self._job)
                self._job = None
