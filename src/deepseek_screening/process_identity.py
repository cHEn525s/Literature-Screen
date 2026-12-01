"""Check process lifetime without signalling it or confusing a reused PID."""
import os


def process_identity(pid):
    if os.name == 'nt':
        import ctypes as c
        from ctypes import wintypes as w
        kernel=c.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD]
        kernel.OpenProcess.restype=w.HANDLE
        kernel.GetProcessTimes.argtypes=[w.HANDLE]+[c.POINTER(w.FILETIME)]*4
        kernel.WaitForSingleObject.argtypes=[w.HANDLE,w.DWORD]
        kernel.CloseHandle.argtypes=[w.HANDLE]
        handle=kernel.OpenProcess(0x1000|0x100000,False,int(pid))
        if not handle:return None
        try:
            if kernel.WaitForSingleObject(handle,0)!=258:return None
            times=[w.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle,*(c.byref(t) for t in times)):return None
            return str((times[0].dwHighDateTime<<32)|times[0].dwLowDateTime)
        finally:kernel.CloseHandle(handle)
    try:
        # Linux starttime is stable for this process lifetime, including PID reuse.
        from pathlib import Path
        fields=Path(f'/proc/{int(pid)}/stat').read_text().rsplit(')',1)[1].split()
        return fields[19] if fields[0]!='Z' else None
    except (OSError,ValueError,IndexError):return None


def process_alive(pid,identity):
    return identity is not None and process_identity(pid)==identity
