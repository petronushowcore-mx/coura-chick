"""Opt in to one verified Windows sign-in shortcut for Coura Chick."""

import ctypes
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from uuid import UUID


_NAME = "Coura Chick.lnk"
_LIMIT = 1024 * 1024


def handler_status() -> str:
    """Read the current user's codex URI association without launching its handler.

    A packaged app may have an AppUserModelID or a delegated verb instead of
    a conventional executable. Registration does not prove which app will run.
    """
    if sys.platform != "win32":
        return "handler_unknown"
    try:
        # AssocQueryStringW maps a URI scheme without the colon. Do not repair
        # registry entries or fall back to the generic Unknown file handler.
        query = ctypes.WinDLL("shlwapi").AssocQueryStringW
        query.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p,
                          ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint)]
        query.restype = ctypes.c_long
        flags = 0x1000 | 0x0400 | 0x0100  # IS_PROTOCOL | INIT_IGNOREUNKNOWN | NOFIXUPS
        absent = {0x80070483, 0x80070002, 0x80070003}  # NO_ASSOCIATION, FILE/PATH_NOT_FOUND
        status = "handler_missing"
        # ASSOCSTR_APPID, ASSOCSTR_DELEGATEEXECUTE, ASSOCSTR_EXECUTABLE.
        for field in (21, 18, 2):
            value = ctypes.create_unicode_buffer(32768)
            length = ctypes.c_uint(len(value))
            mode = flags | (0x0040 if field == 2 else 0)  # VERIFY executable on disk
            code = query(mode, field, "codex", None, value, ctypes.byref(length)) & 0xffffffff
            if code == 0 and value.value.strip():
                return "registered"
            if code not in absent:
                status = "handler_unknown"
        return status
    except (OSError, AttributeError, ctypes.ArgumentError, ValueError):
        return "handler_unknown"


def _startup_folder():
    if sys.platform != "win32":
        raise ValueError("Login shortcuts require Windows")
    # CSIDL_STARTUP follows the current user's redirected or localized folder.
    path = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 7, None, 0, path) or not path.value:
        raise OSError("Cannot locate the current user's Startup folder")
    return Path(path.value)


def _spec(config):
    # Preserve the selected virtual environment, including a symlinked executable.
    python = Path(sys.executable).absolute().with_name("pythonw.exe")
    entry = Path(__file__).absolute().with_name("chick.py")
    if any("%" in str(path) for path in (python, entry, config)):
        raise ValueError("Shortcut paths cannot contain environment substitutions")
    args = subprocess.list2cmdline(["-B", str(entry), "--config", str(config), "wake", "watch"])
    identity = hashlib.sha256((str(python) + "\0" + args).encode()).hexdigest()
    return dict(target=str(python), arguments=args, directory=str(entry.parent),
                description="Coura Chick login watcher v1 " + identity)


def _shell_link(ole, path, spec, *, create):
    """Use IShellLinkW and IPersistFile directly to preserve Unicode arguments."""
    from ctypes import byref, c_int, c_long, c_void_p, c_wchar_p, POINTER, WINFUNCTYPE

    def guid(prefix):
        return ctypes.create_string_buffer(UUID(prefix + "-0000-0000-c000-000000000046").bytes_le, 16)

    def check(code):
        if code < 0:
            raise OSError(f"Windows Shell link operation failed (0x{code & 0xffffffff:08x})")

    def call(obj, slot, types=(), *args):
        # COM interface slots follow IShellLinkW in ShObjIdl_core.h and IPersistFile
        # in ObjIdl.h. All calls include an explicit pointer-sized 'this'.
        table = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
        method = WINFUNCTYPE(c_long, c_void_p, *types)(table[slot])
        check(method(obj, *args))

    link, file = c_void_p(), c_void_p()
    clsid, iid, persist = guid("00021401"), guid("000214f9"), guid("0000010b")
    check(ole.CoCreateInstance(byref(clsid), None, 1, byref(iid), byref(link)))
    try:
        call(link, 0, (c_void_p, c_void_p), byref(persist), byref(file))  # QueryInterface
        if create:
            for slot, key in ((20, "target"), (11, "arguments"), (9, "directory"), (7, "description")):
                call(link, slot, (c_wchar_p,), spec[key])
            call(file, 6, (c_wchar_p, c_int), str(path), 1)  # Save
        else:
            call(file, 5, (c_wchar_p, c_int), str(path), 0)  # Load, STGM_READ
            value = ctypes.create_unicode_buffer(32768)
            for slot, key in ((3, "target"), (10, "arguments"), (8, "directory"), (6, "description")):
                value.value = ""
                if key == "target":
                    call(link, slot, (c_wchar_p, c_int, c_void_p, c_int), value, len(value), None, 0)
                else:
                    call(link, slot, (c_wchar_p, c_int), value, len(value))
                if value.value != spec[key]:
                    raise ValueError(f"Shortcut {key} does not match this installation")
    finally:
        if file.value:
            call(file, 2)  # Release
        call(link, 2)


def _verify(path, spec, *, create):
    ole = ctypes.WinDLL("ole32")
    initialized = ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    if initialized < 0 and initialized & 0xffffffff != 0x80010106:  # RPC_E_CHANGED_MODE
        raise OSError("Cannot initialize the Windows Shell")
    try:
        if create:
            _shell_link(ole, path, spec, create=True)
        # A fresh COM object verifies the persisted bytes, never in-memory fields.
        _shell_link(ole, path, spec, create=False)
    finally:
        if initialized >= 0:
            ole.CoUninitialize()


def _read(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size > _LIMIT
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Refusing an unexpected Startup entry")
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if not data or len(data) > _LIMIT:
        raise ValueError("Invalid shortcut size")
    return data


def _delete_verified(path, expected):
    """Compare bytes again under an exclusive handle and remove only that file."""
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    # GENERIC_READ | DELETE, no sharing, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT.
    handle = open_file(str(path), 0x80010000, 0, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    with os.fdopen(descriptor, "rb") as stream:
        if stream.read(_LIMIT + 1) != expected:
            raise ValueError("The file changed before removal")
        # FileDispositionInfo acts on the compared handle, even if a path changes.
        flag = ctypes.c_ubyte(1)
        if not kernel.SetFileInformationByHandle(wintypes.HANDLE(handle), 4, ctypes.byref(flag),
                                                ctypes.sizeof(flag)):
            raise ctypes.WinError(ctypes.get_last_error())


def _change(config, *, remove):
    path = _startup_folder() / _NAME
    # Keep the selected profile name and its adjacent wake settings together.
    config = Path(config).absolute()
    spec = _spec(config)
    result = dict(shortcut=str(path), config=str(config))
    if not remove and not all(p.is_file() for p in (
            config, Path(spec["target"]), Path(spec["directory"]) / "chick.py")):
        raise ValueError("Installation requires a profile, chick.py and pythonw.exe")
    try:
        data = _read(path)
    except FileNotFoundError:
        if remove:
            return dict(result, status="absent")
        data = None
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        staged = Path(folder) / _NAME
        if data is None:
            _verify(staged, spec, create=True)
            data = _read(staged)
            # Atomic publication without replacing a concurrent install.
            os.link(staged, path)
            if _read(path) != data:
                raise ValueError("The published shortcut changed")
            return dict(result, status="installed")

        # Never pass another application's shortcut to the shell for resolution.
        if not any(spec["description"].encode(enc) in data for enc in ("utf-16le", "ascii")):
            raise ValueError("The existing Startup shortcut belongs to another installation")
        staged.write_bytes(data)
        _verify(staged, spec, create=False)
        if not remove:
            if _read(path) != data:
                raise ValueError("The shortcut changed during verification")
            return dict(result, status="already_installed")
        _delete_verified(path, data)
        if os.path.lexists(path):
            raise OSError("A Startup entry remains after removal")
        return dict(result, status="uninstalled")


def install(config: Path) -> dict:
    """Install or verify the sign-in shortcut for exactly one profile."""
    return _change(config, remove=False)


def uninstall(config: Path) -> dict:
    """Remove only a verified shortcut belonging to this installation and profile."""
    return _change(config, remove=True)
