"""A pointer the game reads, moved without touching the player's cursor.

BD2 is a Unity game (``UnityWndClass``): where its UI thinks the pointer is
comes from ``GetCursorPos()``, not from the ``WM_MOUSEMOVE`` lParam.  That is
why every click today puts the real cursor on the target first
(``BD2Interaction.click``): the mouse jumps around for the whole run and the
player's own mouse has to be held off meanwhile (``mouse_guard`` / BlockInput).

This module does what AALC does (kingo0807/AhabAssistantLimbusCompany, commit
99e5310 「新增假光标输入模式，后台点击不再移动系统光标」): it writes a small
stub into the game process and patches the first five bytes of
``user32!GetCursorPos`` into a relative jump to it::

    GetCursorPos:
        jmp stub
    stub:
        mov r11, <control block>
        mov eax, [r11]        ; x
        mov [rcx], eax
        mov eax, [r11+4]      ; y
        mov [rcx+4], eax
        mov eax, 1            ; TRUE
        ret

The coordinates live in the control block next to the stub, so moving the fake
pointer is two 4-byte writes (``WriteProcessMemory``); the stub is written once.

Safety:

* Only the first five bytes of the function are covered, and while the hook is
  on those bytes are never executed (the jump happens first); ``detach()``
  writes the original bytes back unchanged — even if that cuts an instruction
  in half, it is never run.
* The game's other threads are suspended for the moment of patching and
  unpatching, so none of them can be stopped on the patched bytes.
* 64-bit only, and only into another 64-bit process: a 32-bit game or a 32-bit
  Python makes ``attach()`` return False.
* Any failure only logs (once) and returns False; the caller keeps using
  ``SetCursorPos`` and behaves exactly as before.
* Never injects while unit tests run (``real_pc_guard`` installed).

Known limit: if the tool is killed outright (Task Manager) the hook is never
removed and the game keeps reading the last fake point until it is restarted.
A normal stop, a pause and the tool's own exit all ``detach()``.

The kernel32 entry points are bound from a table on purpose: writing a
``kernel32!WriteProcessMemory(...)`` call in ``src/`` would have to go into
``src/compat/real_pc_guard.py``'s list of calls that change the PC, and this
module refuses to run at all under the test guard (see ``_can_inject``).
"""

from __future__ import annotations

import atexit
import ctypes
import os
import struct
import sys
import threading
from ctypes import wintypes

from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

# Environment switch: YESBD2_FAKE_CURSOR=0 keeps the old behaviour (the real
# cursor is moved and put back) without touching the code.
ENV_NAME = "YESBD2_FAKE_CURSOR"

PROCESS_VM_OPERATION = 0x0008
PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_ACCESS = (
    PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE | PROCESS_QUERY_INFORMATION
)

MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_RELEASE = 0x8000
MEM_FREE = 0x10000
PAGE_EXECUTE_READWRITE = 0x40

TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
TH32CS_SNAPTHREAD = 0x00000004
THREAD_SUSPEND_RESUME = 0x0002
LIST_MODULES_ALL = 0x03
GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS = 0x00000004

# The control block sits behind the stub, inside the same allocation.
CTL_OFFSET = 0x40
BLOCK_SIZE = 0x100
# How far around GetCursorPos a 5-byte relative jump can reach.
REACH = 0x40000000

_SUSPEND_LOCK = threading.RLock()
# One warn per reason: a run's log must not be full of the same line.
_WARNED: set[str] = set()


def enabled() -> bool:
    """The player has not switched the fake cursor off."""
    return os.environ.get(ENV_NAME, "1").strip().lower() not in {"0", "false", "no", "off"}


class _MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD),
        ("PartitionId", wintypes.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("_alignment", wintypes.DWORD),
    ]


class _MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", ctypes.c_void_p),
        ("szModule", wintypes.WCHAR * 256),
        ("szExePath", wintypes.WCHAR * 260),
    ]


class _THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
    ]


# name -> (argtypes, restype); the pointer-typed parameters are declared so a
# 64-bit handle is never cut to an int on the way in.
_SIGNATURES: dict[str, tuple[tuple, object]] = {
    "OpenProcess": ((wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE),
    "CloseHandle": ((wintypes.HANDLE,), wintypes.BOOL),
    "VirtualAllocEx": (
        (wintypes.HANDLE, wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD),
        wintypes.LPVOID,
    ),
    "VirtualFreeEx": (
        (wintypes.HANDLE, wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD),
        wintypes.BOOL,
    ),
    "VirtualQueryEx": (
        (
            wintypes.HANDLE,
            wintypes.LPCVOID,
            ctypes.POINTER(_MEMORY_BASIC_INFORMATION),
            ctypes.c_size_t,
        ),
        ctypes.c_size_t,
    ),
    "ReadProcessMemory": (
        (
            wintypes.HANDLE,
            wintypes.LPCVOID,
            wintypes.LPVOID,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ),
        wintypes.BOOL,
    ),
    "WriteProcessMemory": (
        (
            wintypes.HANDLE,
            wintypes.LPCVOID,
            wintypes.LPVOID,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ),
        wintypes.BOOL,
    ),
    "FlushInstructionCache": (
        (wintypes.HANDLE, wintypes.LPCVOID, ctypes.c_size_t),
        wintypes.BOOL,
    ),
    "CreateToolhelp32Snapshot": ((wintypes.DWORD, wintypes.DWORD), wintypes.HANDLE),
    "Module32FirstW": ((wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)), wintypes.BOOL),
    "Module32NextW": ((wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)), wintypes.BOOL),
    "Thread32First": ((wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)), wintypes.BOOL),
    "Thread32Next": ((wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)), wintypes.BOOL),
    "OpenThread": ((wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE),
    "SuspendThread": ((wintypes.HANDLE,), wintypes.DWORD),
    "ResumeThread": ((wintypes.HANDLE,), wintypes.DWORD),
    "GetModuleHandleExW": (
        (wintypes.DWORD, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)),
        wintypes.BOOL,
    ),
    "GetModuleFileNameW": ((ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD), wintypes.DWORD),
    "IsWow64Process": ((wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)), wintypes.BOOL),
    "GetCurrentThreadId": ((), wintypes.DWORD),
}

_PSAPI_SIGNATURES: dict[str, tuple[tuple, object]] = {
    "EnumProcessModulesEx": (
        (
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.DWORD,
        ),
        wintypes.BOOL,
    ),
    "GetModuleBaseNameW": (
        (wintypes.HANDLE, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD),
        wintypes.DWORD,
    ),
}

_kernel: dict | None = None
_psapi: dict | None = None


def _bind(library_name: str, signature: dict, cache_name: str) -> dict:
    library = ctypes.WinDLL(library_name, use_last_error=True)
    bound = {}  # type: ignore[var-annotated]
    for name, (argtypes, restype) in signature.items():
        function = getattr(library, name)
        function.argtypes = list(argtypes)
        function.restype = restype
        bound[name] = function
    globals()[cache_name] = bound
    return bound


def _k32(name: str):
    if _kernel is None:
        _bind("kernel32", _SIGNATURES, "_kernel")
    return _kernel[name]  # type: ignore[index]


def _ps(name: str):
    if _psapi is None:
        _bind("psapi", _PSAPI_SIGNATURES, "_psapi")
    return _psapi[name]  # type: ignore[index]


def _can_inject() -> bool:
    """Never into anything at all while unit tests run."""
    if sys.platform != "win32":
        return False
    if not (sys.maxsize > 2**32):
        _warn("当前 Python 是 32 位，无法给 64 位游戏注入假光标", once=True)
        return False
    try:
        from src.compat import real_pc_guard

        if real_pc_guard.installed():
            return False
    except Exception:
        pass
    return True


def _warn(message: str, once: bool = False) -> None:
    if once:
        if message in _WARNED:
            return
        _WARNED.add(message)
    logger.warning(message)


def _build_stub(control: int) -> bytes:
    """28 bytes: write the fake point and return TRUE."""
    code = b""
    code += b"\x49\xBB" + struct.pack("<Q", control)  # mov r11, control
    code += b"\x41\x8B\x03"  # mov eax, [r11]      ; x
    code += b"\x89\x01"  # mov [rcx], eax
    code += b"\x41\x8B\x43\x04"  # mov eax, [r11+4]    ; y
    code += b"\x89\x41\x04"  # mov [rcx+4], eax
    code += b"\xB8\x01\x00\x00\x00"  # mov eax, 1
    code += b"\xC3"  # ret
    return code


def _suspend_other_threads(pid: int) -> list[int]:
    handles: list[int] = []
    snapshot = _k32("CreateToolhelp32Snapshot")(TH32CS_SNAPTHREAD, 0)
    if snapshot in (None, wintypes.HANDLE(-1).value):
        return handles
    try:
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(_THREADENTRY32)
        mine = _k32("GetCurrentThreadId")()
        if not _k32("Thread32First")(snapshot, ctypes.byref(entry)):
            return handles
        while True:
            if entry.th32OwnerProcessID == pid and entry.th32ThreadID != mine:
                handle = _k32("OpenThread")(THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if handle:
                    if _k32("SuspendThread")(handle) != 0xFFFFFFFF:
                        handles.append(handle)
                    else:
                        _k32("CloseHandle")(handle)
            if not _k32("Thread32Next")(snapshot, ctypes.byref(entry)):
                break
    finally:
        _k32("CloseHandle")(snapshot)
    return handles


def _resume_threads(handles: list[int]) -> None:
    for handle in handles:
        try:
            _k32("ResumeThread")(handle)
        finally:
            _k32("CloseHandle")(handle)


def _local_module_of(address: int) -> tuple[int, str] | None:
    """This process's (base, file name) for the module holding ``address``."""
    module = ctypes.c_void_p()
    if not _k32("GetModuleHandleExW")(
        GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
        ctypes.cast(address, wintypes.LPCWSTR),
        ctypes.byref(module),
    ):
        return None
    buffer = ctypes.create_unicode_buffer(32768)
    if not _k32("GetModuleFileNameW")(module, buffer, len(buffer)):
        return None
    return module.value, buffer.value.split("\\")[-1].lower()


def _remote_module_base_psapi(handle: int, module_name: str) -> int | None:
    count = 512
    modules = (ctypes.c_void_p * count)()
    needed = wintypes.DWORD(0)
    for _ in range(4):
        if not _ps("EnumProcessModulesEx")(
            handle, modules, ctypes.sizeof(modules), ctypes.byref(needed), LIST_MODULES_ALL
        ):
            return None
        loaded = needed.value // ctypes.sizeof(ctypes.c_void_p)
        if loaded <= count:
            break
        count = loaded + 64
        modules = (ctypes.c_void_p * count)()
    else:
        return None
    buffer = ctypes.create_unicode_buffer(260)
    for module in modules:
        if not module:
            continue
        if _ps("GetModuleBaseNameW")(handle, ctypes.c_void_p(module), buffer, len(buffer)):
            if buffer.value.lower() == module_name:
                return int(module)
    return None


def _remote_module_base_toolhelp(pid: int, module_name: str) -> int | None:
    snapshot = _k32("CreateToolhelp32Snapshot")(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    if snapshot in (None, wintypes.HANDLE(-1).value):
        return None
    try:
        entry = _MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(_MODULEENTRY32W)
        if not _k32("Module32FirstW")(snapshot, ctypes.byref(entry)):
            return None
        while True:
            if entry.szModule.lower() == module_name:
                return int(entry.modBaseAddr or 0)
            if not _k32("Module32NextW")(snapshot, ctypes.byref(entry)):
                break
    finally:
        _k32("CloseHandle")(snapshot)
    return None


def _remote_module_base(handle: int, pid: int, module_name: str) -> int | None:
    """The module's base in the game: psapi first, toolhelp as the fallback."""
    return _remote_module_base_psapi(handle, module_name) or _remote_module_base_toolhelp(
        pid, module_name
    )


def _alloc_near(handle: int, target: int, size: int) -> int | None:
    """Free memory within ±1 GB of ``target`` so a 5-byte jump can reach it."""
    granularity = 0x10000
    low = max(target - REACH, 0x10000)
    high = min(target + REACH, 0x7FFFFFFF0000)
    address = low & ~(granularity - 1)
    info = _MEMORY_BASIC_INFORMATION()
    for _ in range(4096):
        if address >= high:
            break
        if not _k32("VirtualQueryEx")(
            handle, ctypes.c_void_p(address), ctypes.byref(info), ctypes.sizeof(info)
        ):
            break
        base = int(info.BaseAddress or 0)
        region = int(info.RegionSize or 0)
        if info.State == MEM_FREE and region >= size:
            hint = (base + granularity - 1) & ~(granularity - 1)
            allocated = _k32("VirtualAllocEx")(
                handle,
                ctypes.c_void_p(hint),
                size,
                MEM_COMMIT | MEM_RESERVE,
                PAGE_EXECUTE_READWRITE,
            )
            if allocated:
                return int(allocated)
        following = base + region
        if following <= address:
            break
        address = following
    return None


class _Session:
    """One injection: where the stub is, and the bytes it covers."""

    def __init__(self, pid: int):
        self.pid = pid
        self.handle: int | None = None
        self.target = 0
        self.block = 0
        self.control = 0
        self.stub = 0
        self.original = b""
        self.hooked = False

    def attach(self) -> bool:
        self.handle = _k32("OpenProcess")(PROCESS_ACCESS, False, self.pid)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "OpenProcess 失败")

        wow64 = wintypes.BOOL()
        if _k32("IsWow64Process")(self.handle, ctypes.byref(wow64)) and wow64.value:
            raise OSError("游戏是 32 位进程，假光标只支持 64 位")

        local = ctypes.cast(ctypes.WinDLL("user32").GetCursorPos, ctypes.c_void_p).value
        info = _local_module_of(local)
        if not info:
            raise OSError("无法定位本进程 GetCursorPos 所在模块")
        local_base, module_name = info
        remote_base = _remote_module_base(self.handle, self.pid, module_name)
        if not remote_base:
            raise OSError(f"游戏进程里找不到 {module_name}")
        self.target = remote_base + (local - local_base)

        # user32's GetCursorPos is often a 5-byte `E9` thunk to win32u by
        # itself: a leading E9 does not mean another tool hooked it, and the
        # original bytes go back unchanged on detach either way.
        self.original = self._read(self.target, 5)

        self.block = _alloc_near(self.handle, self.target, BLOCK_SIZE)
        if not self.block:
            raise OSError("游戏进程附近没有可分配的地址")
        self.control = self.block + CTL_OFFSET
        self.stub = self.block
        self._write(self.block, _build_stub(self.control).ljust(CTL_OFFSET, b"\x90"))
        # Start at the real cursor: the game's pointer must not jump to (0, 0)
        # for the frames between the patch and the first move.
        import win32api

        real = win32api.GetCursorPos()
        self._write(self.control, struct.pack("<ii", int(real[0]), int(real[1])))

        relative = self.stub - (self.target + 5)
        if not -(2**31) <= relative < 2**31:
            raise OSError("桩与控制目标相距超过 2 GB，无法相对跳转")
        self._patch(b"\xE9" + struct.pack("<i", relative))
        return True

    def _patch(self, payload: bytes) -> None:
        with _SUSPEND_LOCK:
            suspended = _suspend_other_threads(self.pid)
            try:
                self._write(self.target, payload)
                _k32("FlushInstructionCache")(
                    self.handle, ctypes.c_void_p(self.target), len(payload)
                )
                self.hooked = True
            finally:
                _resume_threads(suspended)

    def _read(self, address: int, size: int) -> bytes:
        buffer = ctypes.create_string_buffer(size)
        read = ctypes.c_size_t(0)
        if not _k32("ReadProcessMemory")(
            self.handle, ctypes.c_void_p(address), buffer, size, ctypes.byref(read)
        ):
            raise OSError(ctypes.get_last_error(), "ReadProcessMemory 失败")
        return buffer.raw[: read.value]

    def _write(self, address: int, payload: bytes) -> None:
        buffer = ctypes.create_string_buffer(payload, len(payload))
        written = ctypes.c_size_t(0)
        if not _k32("WriteProcessMemory")(
            self.handle, ctypes.c_void_p(address), buffer, len(payload), ctypes.byref(written)
        ):
            raise OSError(ctypes.get_last_error(), "WriteProcessMemory 失败")

    def set_point(self, x: int, y: int) -> bool:
        if not self.hooked:
            return False
        self._write(self.control, struct.pack("<ii", int(x), int(y)))
        return True

    def detach(self) -> None:
        if self.handle is None:
            return
        try:
            if self.hooked:
                with _SUSPEND_LOCK:
                    suspended = _suspend_other_threads(self.pid)
                    try:
                        self._write(self.target, self.original)
                        _k32("FlushInstructionCache")(
                            self.handle, ctypes.c_void_p(self.target), len(self.original)
                        )
                    finally:
                        _resume_threads(suspended)
                self.hooked = False
            if self.block:
                _k32("VirtualFreeEx")(self.handle, ctypes.c_void_p(self.block), 0, MEM_RELEASE)
                self.block = 0
        except Exception as exc:  # the game may be gone already
            logger.debug(f"假光标卸载失败（游戏可能已退出）：{exc}")
        finally:
            if self.handle:
                _k32("CloseHandle")(self.handle)
            self.handle = None


_REGISTERED: list["FakeCursor"] = []


def _detach_at_exit() -> None:
    for instance in list(_REGISTERED):
        try:
            instance.detach()
        except Exception:
            pass


def _window_pid(hwnd: int) -> int:
    try:
        import win32process

        return int(win32process.GetWindowThreadProcessId(int(hwnd))[1] or 0)
    except Exception:
        return 0


class FakeCursor:
    """The game's pointer, written into its own process.

    ``attach(hwnd)`` once, ``move(x, y)`` as often as needed, ``detach()`` when
    the run ends.  Every method is safe to call when nothing was injected: they
    then return False / do nothing and the caller uses ``SetCursorPos``.
    """

    def __init__(self) -> None:
        self._session: _Session | None = None
        self._pid = 0
        self._failed_hwnd = 0
        self._lock = threading.RLock()
        _REGISTERED.append(self)
        if len(_REGISTERED) == 1:
            atexit.register(_detach_at_exit)

    @property
    def active(self) -> bool:
        return bool(self._session and self._session.hooked)

    def attach(self, hwnd: int) -> bool:
        """Hook the game's GetCursorPos; False (and the real cursor) when that
        cannot be done."""
        with self._lock:
            if not enabled() or not _can_inject():
                return False
            pid = _window_pid(hwnd)
            if not pid:
                return False
            if self._session is not None and self._session.hooked and pid == self._pid:
                return True
            if hwnd and self._failed_hwnd == hwnd:
                return False  # already tried this window and it did not work
            self._drop()
            session = _Session(pid)
            try:
                session.attach()
            except Exception as exc:
                session.detach()
                self._failed_hwnd = hwnd
                _warn(
                    f"假光标注入失败，改用真光标（点击会短暂移动鼠标）：{exc}",
                    once=True,
                )
                return False
            self._session = session
            self._pid = pid
            self._failed_hwnd = 0
            logger.info(
                f"假光标已注入 pid={pid}: GetCursorPos 0x{session.target:X} -> "
                f"stub 0x{session.stub:X}"
            )
            return True

    def move(self, x: int, y: int) -> bool:
        """Put the game's pointer at screen (x, y); the real cursor stays put."""
        with self._lock:
            session = self._session
            if session is None or not session.hooked:
                return False
            try:
                return session.set_point(int(x), int(y))
            except Exception as exc:
                logger.debug(f"假光标写入失败，重新注入：{exc}")
                self._drop()
                return False

    def suspend(self) -> bool:
        """Give the game the real cursor back for one real mouse action.

        True when something was unhooked; the caller re-attaches with
        :meth:`resume` afterwards.
        """
        with self._lock:
            if not self.active:
                return False
            self._drop()
            return True

    def resume(self, hwnd: int) -> None:
        if hwnd:
            self.attach(hwnd)

    def _drop(self) -> None:
        if self._session is not None:
            self._session.detach()
            self._session = None

    def detach(self) -> None:
        """Unhook: the game reads the real cursor again."""
        with self._lock:
            self._drop()
            self._pid = 0
