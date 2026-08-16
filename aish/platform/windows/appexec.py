"""Windows App Execution Alias 检测：区分「真命令」与「Store 重定向器」。

App Execution Alias（winget.EXE、python3.exe 等）都是 0 字节的 reparse point，
os.path.getsize 分不清。但 reparse 数据里带着目标：真命令指向真实 exe（winget → winget.exe），
Store 重定向器指向 Redirector（python3 → AppInstallerPythonRedirector.exe，运行跳 Store）。

本质信号：读 reparse point 拿到目标，判断是否「Redirector」。机制级、覆盖所有 alias，
无需按命令名加白名单。
"""

from __future__ import annotations

# 读 reparse point 拿目标文本（UTF-16），按路径缓存（alias 数量很少）。
_text_cache: dict = {}


def _app_exec_alias_text(path: str) -> str:
    """读 0 字节 App Execution Alias 的 reparse point，返回目标文本（PFN+entry+exe）。

    reparse 结构：REPARSE_DATA_BUFFER 头(8B) + AppExecLinkReparseBuffer
    （ULONG Version=3 + 若干 UTF-16LE 空结尾字符串：PFN、entry point、可执行路径）。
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
        # 跳过 Version(4B)，剩余是 UTF-16LE 的 PFN/entry/路径字符串
        return appexec[4:].decode("utf-16-le", "replace")
    finally:
        kernel32.CloseHandle(handle)


def is_valid_zero_byte_executable(path: str) -> bool:
    """判断一个 0 字节文件是否是真命令（App Execution Alias 且目标不是 Store 重定向器）。

    POSIX 无 App Execution Alias，0 字节文件必然不是命令（facade 直接返回 False）。
    """
    text = _text_cache.get(path)
    if text is None:
        text = _app_exec_alias_text(path)
        _text_cache[path] = text
    if not text:
        return False
    # Store 重定向器（App Installer 的 PythonRedirector 等）目标名带 Redirector，
    # 运行跳 Store 而非真命令；真命令（winget → winget.exe）不带。
    return "redirector" not in text.lower()
