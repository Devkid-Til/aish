"""Windows App Execution Alias 检测：区分「真命令」与「Store 桩」。

App Execution Alias（winget.EXE、python3.exe 等）都是 0 字节的 reparse point，
os.path.getsize 分不清「目标 app 已装（真命令）」和「目标 app 未装（运行跳 Store 的桩）」。
本模块读 reparse point 拿到目标 PackageFamilyName，再用 Get-AppxPackage 查该包是否已装
——装了就放行，没装就判伪命令。这是机制级判断，覆盖所有 alias，不需要白名单。
"""

from __future__ import annotations

import subprocess

# 读 reparse point 拿 PFN（ctypes DeviceIoControl），按路径缓存（alias 数量很少）。
_pfn_cache: dict = {}


def _app_exec_alias_pfn(path: str) -> str:
    """读 0 字节 App Execution Alias 的 reparse point，取目标 PackageFamilyName。

    reparse 数据结构：REPARSE_DATA_BUFFER 头(8B) + AppExecLinkReparseBuffer
    （ULONG Version=3 + WCHAR PackageId[] UTF-16LE 空结尾 + EntryPoint…）。
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    GENERIC_READ = 0x80000000
    SHARE_ALL = 0x1 | 0x2 | 0x4
    OPEN_EXISTING = 3
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FSCTL_GET_REPARSE_POINT = 0x000900A8
    IO_REPARSE_TAG_APPEXECLINK = 0x8000001B

    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    handle = kernel32.CreateFileW(
        path, GENERIC_READ, SHARE_ALL, None, OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    if handle == INVALID_HANDLE:
        return ""
    try:
        max_size = 16 * 1024
        buf = ctypes.create_string_buffer(max_size)
        returned = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            handle, FSCTL_GET_REPARSE_POINT, None, 0,
            buf, max_size, ctypes.byref(returned), None,
        )
        if not ok:
            return ""
        data = buf.raw
        if int.from_bytes(data[0:4], "little") != IO_REPARSE_TAG_APPEXECLINK:
            return ""
        reparse_len = int.from_bytes(data[4:6], "little")
        appexec = data[8:8 + reparse_len]
        if len(appexec) < 4:
            return ""
        # 跳过 Version(4B)，读 UTF-16LE 空结尾的 PFN
        pfn_utf16 = appexec[4:]
        pfn = ""
        for i in range(0, len(pfn_utf16) - 1, 2):
            lo, hi = pfn_utf16[i], pfn_utf16[i + 1]
            if lo == 0 and hi == 0:
                break
            pfn += chr(lo | (hi << 8))
        return pfn
    finally:
        kernel32.CloseHandle(handle)


def is_valid_zero_byte_executable(path: str) -> bool:
    """判断一个 0 字节文件是否是真命令（App Execution Alias 且目标 app 已装）。

    POSIX 无 App Execution Alias，0 字节文件必然不是命令（facade 直接返回 False）。
    """
    pfn = _pfn_cache.get(path)
    if pfn is None:
        pfn = _app_exec_alias_pfn(path)
        _pfn_cache[path] = pfn
    if not pfn:
        return False
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"$p = Get-AppxPackage -PackageFamilyName '{pfn}'; if ($p) {{ 'installed' }}"],
            capture_output=True, text=True, errors="replace", timeout=10,
        )
        return "installed" in (proc.stdout or "")
    except (OSError, subprocess.TimeoutExpired):
        return False
