"""Windows AppContainer creation for the existing owned-process launcher.

Native integration contract (CPython 3.12, Windows 10+):

* The parent selects the trusted static ffprobe executable and opens
  media read-only. No media path is granted an ACL or passed to the child.
* Pass ``popen_factory(trusted_binary)`` with ``atomic_job=True`` inside the
  existing ``popen_owned`` implementation. Its Job remains the sole owner:
  native creation assigns that Job, and the owner verifies it before resume.
* Supply ``stdin=media.open('rb')``, stdout/stderr PIPE, close_fds=True,
  CREATE_SUSPENDED, and a list ending in ``-fd 0 ... fd:``. The fd input
  whitelist and flat-container whitelist belong to the existing input policy.
* With ``second_input=True``, stdout carries a separately opened readonly
  handle for the same media file. Captured stderr carries diagnostics and progress.
* ``amf=True`` grants registryRead for AMD D3D11 device discovery in the
  owned encoder. Probe, software encode, and player transport use zero capabilities.
* The player transport contract uses ``player_channels=True`` with two
  preconnected duplex stdin/stdout descriptors and captured stderr. Both
  duplex handles must already permit data reads and writes before duplication.
* ``communicate``, cancellation, reap and release remain normal Popen/Job
  operations. This module never starts a watchdog, resumes a process, or
  substitutes a weaker launch when any security setup fails.

The capability-free LPAC creation policy excludes access granted only to
ALL APPLICATION PACKAGES; other OS grants can still permit shared resources.
This is not a claim that only the selected file is readable.

Owned native jobs use distinct registered profiles, journaled before creation
and retired by the existing process owner after physical exit. The direct
legacy factory contract retains a fixed profile for compatibility only.
Owned profiles seal their new private filesystem objects read-only before
native creation and their mapped private registry before resume. The OS
profile deletion follows registry links, so a profile whose inventory was not
fully verified link-free (a link, the budget, any walk failure, or a crash
before the seal completed) is retained, never deleted. Other
OS-private areas are not a promise of zero writable storage or a disk quota. The executable is
pinned by a read/execute handle during process creation; the parent maps
its image without granting the AppContainer filesystem access. Probe changes
only its owned profile ACLs. Copy-remux grants RW only on one newly created, pinned
staging file, never on its directory, source or installed runtime.

API contracts: learn.microsoft.com/en-us/windows/win32/secauthz/implementing-an-appcontainer
and .../api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute.
"""

from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import re
import stat
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any, cast

import psutil

from mediadl.utils import paths, state_file
from mediadl.utils import windows_process_creation as creation

log = logging.getLogger(__name__)
PROFILE_NAME = "MDA.MediaProbe.v1"
_PROFILE_SIGNATURE = "MDA_NATIVE_PROFILE_V1"
_PROFILE_RECORD = re.compile(r"[0-9a-f]{32}\.(?:json|tmp)")
_PROFILE_LOCK = threading.RLock()
_MAX_PROFILE_RECORDS = 128
_MAX_PROFILE_BYTES = 4096
_MAX_PRIVATE_OBJECTS = 128
_MAX_PRIVATE_DEPTH = 8
_SUSPENDED = creation.SUSPENDED
_DETACHED = 0x00000008
_NO_WINDOW = 0x08000000
_FILE_GENERIC_READ = 0x00120089
_FILE_GENERIC_WRITE = 0x00120116
_FILE_GENERIC_EXECUTE = 0x001200A0
_FILE_TYPE_DISK = 1
_FILE_TYPE_PIPE = 3
_FILE_READ_WRITE_DATA = 0x0003  # FILE_READ_DATA | FILE_WRITE_DATA
_INVALID_HANDLE = ctypes.c_void_p(-1).value
# Existing native oracles inspect the actual PROCESS_INFORMATION layout.
_ProcessInfo = creation.ProcessInfo
_RETAINED_PROFILE = "Профиль изоляции медиа оставлен без удаления: его реестр мог перенаправить удаление"


class _UnsafeRegistryError(OSError):
    """A private registry whose OS deletion could follow a link outside it.

    DeleteAppContainerProfile follows REG_LINK (actual Windows 11 proof:
    profile A's link deleted profile B's root). Such a profile is retained.
    """


class _Capabilities(ctypes.Structure):
    _fields_ = [("sid", wintypes.LPVOID), ("capabilities", wintypes.LPVOID),
                ("count", wintypes.DWORD), ("reserved", wintypes.DWORD)]


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", wintypes.LPVOID), ("attributes", wintypes.DWORD)]


class _AttributeTag(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]


class _ObjectBasicInformation(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.ULONG),
        ("granted_access", wintypes.ULONG),
        ("handle_count", wintypes.ULONG),
        ("pointer_count", wintypes.ULONG),
        ("reserved", wintypes.ULONG * 10),
    ]


class _Guid(ctypes.Structure):
    _fields_ = [("first", ctypes.c_uint32), ("second", ctypes.c_uint16),
                ("third", ctypes.c_uint16), ("last", ctypes.c_ubyte * 8)]


class _FileIdentity(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_ulonglong), ("file", ctypes.c_ubyte * 16)]


class _FileStandard(ctypes.Structure):
    _fields_ = [("allocation", ctypes.c_longlong), ("size", ctypes.c_longlong),
                ("links", wintypes.DWORD), ("deleting", ctypes.c_ubyte), ("directory", ctypes.c_ubyte)]


class _FileBasic(ctypes.Structure):
    _fields_ = [*[(name, ctypes.c_longlong) for name in ("created", "accessed", "written", "changed")],
                ("attributes", wintypes.DWORD)]


class _Windows(creation.WindowsCreation):
    def __init__(self) -> None:
        super().__init__()
        self.security = ctypes.WinDLL("advapi32", use_last_error=True, winmode=0x800)
        self.userenv = ctypes.WinDLL("userenv", use_last_error=True, winmode=0x800)
        self.shell = ctypes.WinDLL("shell32", use_last_error=True, winmode=0x800)
        self.ole = ctypes.WinDLL("ole32", use_last_error=True, winmode=0x800)
        pointer = wintypes.LPVOID
        self._bind(self.kernel, "GetWindowsDirectoryW", [wintypes.LPWSTR, wintypes.UINT], wintypes.UINT)
        self._bind(self.kernel, "GetSystemDirectoryW", [wintypes.LPWSTR, wintypes.UINT], wintypes.UINT)
        self._bind(self.kernel, "CreateFileW", [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                   pointer, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE], wintypes.HANDLE)
        self._bind(self.kernel, "GetFileInformationByHandleEx", [wintypes.HANDLE, ctypes.c_int,
                   pointer, wintypes.DWORD], wintypes.BOOL)
        self._bind(self.kernel, "SetFileInformationByHandle", [wintypes.HANDLE, ctypes.c_int,
                   pointer, wintypes.DWORD], wintypes.BOOL)
        self._bind(self.kernel, "GetFileType", [wintypes.HANDLE], wintypes.DWORD)
        self._bind(self.kernel, "GetCurrentProcess", [], wintypes.HANDLE)
        self._bind(self.kernel, "GetCurrentThread", [], wintypes.HANDLE)
        self._bind(self.kernel, "DuplicateHandle", [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                   ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.BOOL)
        self._bind(self.kernel, "LocalFree", [pointer], pointer)
        self._bind(self.security, "FreeSid", [pointer], pointer)
        self._bind(self.security, "OpenProcessToken", [wintypes.HANDLE, wintypes.DWORD,
                   ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL)
        self._bind(self.security, "OpenThreadToken", [wintypes.HANDLE, wintypes.DWORD,
                   wintypes.BOOL, ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL)
        self._bind(self.security, "ImpersonateLoggedOnUser", [wintypes.HANDLE], wintypes.BOOL)
        self._bind(self.security, "RevertToSelf", [], wintypes.BOOL)
        self._bind(self.security, "GetTokenInformation", [wintypes.HANDLE, ctypes.c_int,
                   pointer, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL)
        self._bind(self.security, "GetSecurityInfo", [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                   ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer), pointer,
                   ctypes.POINTER(pointer)], wintypes.DWORD)
        self._bind(self.security, "SetSecurityInfo", [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                   pointer, pointer, pointer, pointer], wintypes.DWORD)
        self._bind(self.security, "ConvertSidToStringSidW", [pointer, ctypes.POINTER(wintypes.LPWSTR)], wintypes.BOOL)
        self._bind(self.security, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                   [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(pointer), pointer], wintypes.BOOL)
        self._bind(self.security, "GetSecurityDescriptorDacl", [pointer, ctypes.POINTER(wintypes.BOOL),
                   ctypes.POINTER(pointer), ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL)
        self._bind(self.security, "GetAce", [pointer, wintypes.DWORD, ctypes.POINTER(pointer)], wintypes.BOOL)
        self._bind(self.security, "EqualSid", [pointer, pointer], wintypes.BOOL)
        self._bind(self.security, "InitializeAcl", [pointer, wintypes.DWORD, wintypes.DWORD], wintypes.BOOL)
        self._bind(self.security, "AddAce", [pointer, wintypes.DWORD, wintypes.DWORD, pointer,
                   wintypes.DWORD], wintypes.BOOL)
        self._bind(self.security, "AddAccessAllowedAceEx", [pointer, wintypes.DWORD, wintypes.DWORD,
                   wintypes.DWORD, pointer], wintypes.BOOL)
        self._bind(self.userenv, "CreateAppContainerProfile", [wintypes.LPCWSTR, wintypes.LPCWSTR,
                   wintypes.LPCWSTR, pointer, wintypes.DWORD, ctypes.POINTER(pointer)], ctypes.c_long)
        self._bind(self.userenv, "DeriveAppContainerSidFromAppContainerName",
                   [wintypes.LPCWSTR, ctypes.POINTER(pointer)], ctypes.c_long)
        self._bind(self.userenv, "DeleteAppContainerProfile", [wintypes.LPCWSTR], ctypes.c_long)
        self._bind(self.userenv, "GetAppContainerFolderPath",
                   [wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPWSTR)], ctypes.c_long)
        self._bind(self.userenv, "GetAppContainerRegistryLocation",
                   [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], ctypes.c_long)
        self._bind(self.security, "RegOpenKeyExW", [wintypes.HANDLE, wintypes.LPCWSTR,
                   wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], ctypes.c_long)
        self._bind(self.security, "RegEnumKeyExW", [wintypes.HANDLE, wintypes.DWORD,
                   wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), pointer, wintypes.LPWSTR,
                   ctypes.POINTER(wintypes.DWORD), pointer], ctypes.c_long)
        self._bind(self.security, "RegQueryValueExW", [wintypes.HANDLE, wintypes.LPCWSTR,
                   pointer, ctypes.POINTER(wintypes.DWORD), pointer,
                   ctypes.POINTER(wintypes.DWORD)], ctypes.c_long)
        self._bind(self.security, "RegCloseKey", [wintypes.HANDLE], ctypes.c_long)
        self._bind(self.shell, "SHGetKnownFolderPath", [ctypes.POINTER(_Guid), wintypes.DWORD,
                   wintypes.HANDLE, ctypes.POINTER(wintypes.LPWSTR)], ctypes.c_long)
        self._bind(self.ole, "CoTaskMemFree", [pointer], None)

    @staticmethod
    def status(code: int) -> None:
        if code:
            # FormatError accepts a signed Windows LONG. Unsigned HRESULTs
            # such as 0x80070005 otherwise raise OverflowError during cleanup.
            raise ctypes.WinError(ctypes.c_long(code).value)

    @contextmanager
    def profile(self) -> Iterator[wintypes.LPVOID]:
        sid = wintypes.LPVOID()
        code = self.userenv.CreateAppContainerProfile(PROFILE_NAME, "MDA FFprobe", "Isolated media metadata",
                                                      None, 0, ctypes.byref(sid))
        if code & 0xFFFFFFFF == 0x800700B7:  # ERROR_ALREADY_EXISTS
            code = self.userenv.DeriveAppContainerSidFromAppContainerName(PROFILE_NAME, ctypes.byref(sid))
        self.status(code)
        try:
            if not sid:
                raise OSError("AppContainer identity is unavailable")
            yield sid
        finally:
            if sid:
                self.security.FreeSid(sid)

    @contextmanager
    def executable(self, path: Path) -> Iterator[None]:
        # Pin the exact final image without WRITE_DAC or a filesystem grant
        # to the sandbox. This also works for an all-users installation.
        handle = self.kernel.CreateFileW(str(path), _FILE_GENERIC_READ | _FILE_GENERIC_EXECUTE,
                                         1, None, 3, 0x00200000, None)
        if handle in (None, _INVALID_HANDLE):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            tags = _AttributeTag()
            self.checked(self.kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(tags), ctypes.sizeof(tags)))
            if tags.attributes & (0x400 | 0x10):
                raise OSError("Sandbox executable is not a regular non-reparse file")
            yield
        finally:
            self.kernel.CloseHandle(handle)

    def duplicate(self, original: int, access: int, *, inherit: bool = True) -> int:
        duplicate = wintypes.HANDLE()
        current = self.kernel.GetCurrentProcess()
        self.checked(self.kernel.DuplicateHandle(current, original, current, ctypes.byref(duplicate), access, inherit, 0))
        if duplicate.value is None:
            raise OSError("Sandbox standard handle is unavailable")
        return int(duplicate.value)

    def require_player_duplex(self, stdin: int, stdout: int) -> None:
        if any(self.kernel.GetFileType(handle) != _FILE_TYPE_PIPE for handle in (stdin, stdout)):
            raise ValueError("Sandbox player stdin and stdout require duplex pipes")
        ntdll = ctypes.WinDLL("ntdll", winmode=0x800)
        self._bind(ntdll, "NtQueryObject", [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.ULONG, wintypes.LPVOID,
        ], ctypes.c_long)
        query = ntdll.NtQueryObject
        for handle in (stdin, stdout):
            information = _ObjectBasicInformation()
            # Public ObjectBasicInformation reports granted access without I/O.
            status = query(handle, 0, ctypes.byref(information), ctypes.sizeof(information), None)
            if status < 0:
                raise OSError(f"Sandbox player pipe access could not be read (NTSTATUS {status & 0xFFFFFFFF:#x})")
            if information.granted_access & _FILE_READ_WRITE_DATA != _FILE_READ_WRITE_DATA:
                raise ValueError("Sandbox player stdin and stdout require duplex pipes")

    def require_regular_input(self, handle: int) -> None:
        if self.kernel.GetFileType(handle) != _FILE_TYPE_DISK:
            raise ValueError("Sandbox input must be a parent-opened regular file")
        tags = _AttributeTag()
        self.checked(self.kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(tags), ctypes.sizeof(tags)))
        if tags.attributes & 0x10:
            raise ValueError("Sandbox input must not be a directory")

    def require_separate_input_cursor(self, first: int, second: int) -> None:
        """Require the same regular file and distinct Windows file objects."""
        self.require_regular_input(second)
        identities = []
        for handle in (first, second):
            identity = _FileIdentity()
            self.checked(self.kernel.GetFileInformationByHandleEx(
                handle, 18, ctypes.byref(identity), ctypes.sizeof(identity)))
            identities.append((identity.volume, bytes(identity.file)))
        if identities[0] != identities[1]:
            raise ValueError("Sandbox inputs must refer to the same file")
        compare = ctypes.WinDLL("kernelbase", use_last_error=True, winmode=0x800).CompareObjectHandles
        compare.argtypes, compare.restype = [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL
        if compare(first, second):
            raise ValueError("Sandbox inputs must have independent file cursors")

    @contextmanager
    def file_security(self, handle: int) -> Iterator[tuple[wintypes.LPVOID, wintypes.LPVOID]]:
        owner, acl, descriptor = wintypes.LPVOID(), wintypes.LPVOID(), wintypes.LPVOID()
        self.status(self.security.GetSecurityInfo(handle, 1, 5, ctypes.byref(owner), None,
                                                  ctypes.byref(acl), None, ctypes.byref(descriptor)))
        try:
            if not owner or not acl:
                raise OSError("Native output must have an owner and a DACL")
            yield owner, acl
        finally:
            self.kernel.LocalFree(descriptor)

    def protect_new_output(self, handle: int) -> None:
        # OWNER RIGHTS RC suppresses implicit owner WRITE_DAC. An explicit
        # ordinary user ACE retains parent administration; the package's
        # restricted access check also needs its separate narrow grant.
        with self.file_security(handle) as (owner, _acl):
            user = self.sid_text(owner)
        self.set_file_dacl(handle, f"D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{user})(A;;RC;;;OW)")

    def sid_text(self, sid: wintypes.LPVOID) -> str:
        text = wintypes.LPWSTR()
        self.checked(self.security.ConvertSidToStringSidW(sid, ctypes.byref(text)))
        try:
            if not text.value:
                raise OSError("Native security identity is unavailable")
            return text.value
        finally:
            self.kernel.LocalFree(ctypes.cast(text, wintypes.LPVOID))

    def parent_user(self) -> str:
        token = wintypes.HANDLE()
        self.checked(self.security.OpenProcessToken(self.kernel.GetCurrentProcess(), 8, ctypes.byref(token)))
        try:
            return self._token_sid(token, 1)  # TokenUser, not the profile's Package SID owner.
        finally:
            self.kernel.CloseHandle(token)

    def _token_sid(self, token: Any, kind: int) -> str:
        required = wintypes.DWORD()
        self.security.GetTokenInformation(token, kind, None, 0, ctypes.byref(required))
        if ctypes.get_last_error() != 122 or not ctypes.sizeof(wintypes.LPVOID) <= required.value <= 4096:
            raise OSError("Native token identity is unavailable")
        storage = ctypes.create_string_buffer(required.value)
        self.checked(self.security.GetTokenInformation(token, kind, storage, len(storage), ctypes.byref(required)))
        # TOKEN_USER and TOKEN_APPCONTAINER_INFORMATION begin with a SID
        # pointer into the returned buffer; retain it until conversion.
        sid = ctypes.cast(storage, ctypes.POINTER(wintypes.LPVOID))[0]
        if not sid:
            raise OSError("Native token has no required security identity")
        return self.sid_text(sid)

    def set_file_dacl(self, handle: int, sddl: str) -> None:
        self._set_object_dacl(handle, sddl, 1)  # SE_FILE_OBJECT

    def _set_object_dacl(self, handle: int, sddl: str, object_type: int) -> None:
        descriptor, acl = wintypes.LPVOID(), wintypes.LPVOID()
        self.checked(self.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None))
        try:
            present, defaulted = wintypes.BOOL(), wintypes.BOOL()
            self.checked(self.security.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present),
                                                                 ctypes.byref(acl), ctypes.byref(defaulted)))
            if not present or not acl:
                raise OSError("Native output DACL is unavailable")
            self.status(self.security.SetSecurityInfo(handle, object_type, 0x80000004, None, None, acl, None))
        finally:
            self.kernel.LocalFree(descriptor)

    def _require_unimpersonated_thread(self) -> None:
        token = wintypes.HANDLE()
        if self.security.OpenThreadToken(self.kernel.GetCurrentThread(), 8, True, ctypes.byref(token)):
            self.kernel.CloseHandle(token)
            raise OSError("Native registry setup requires the creator's own identity")
        if ctypes.get_last_error() != 1008:  # ERROR_NO_TOKEN
            raise ctypes.WinError(ctypes.get_last_error())

    @contextmanager
    def _registry_roots(self, child: int, sid: wintypes.LPVOID, pins: ExitStack) -> Iterator[list[tuple[int, int]]]:
        """Map only this suspended child's unique profile through userenv."""
        self._require_unimpersonated_thread()
        package = self.sid_text(sid)
        token, thread_token = wintypes.HANDLE(), wintypes.HANDLE()
        impersonated = False
        try:
            self.checked(self.security.OpenProcessToken(child, 0xA, ctypes.byref(token)))
            if self._token_sid(token, 31) != package:  # TokenAppContainerSid
                raise OSError("Native registry child identity does not match its profile")
            self.checked(self.security.ImpersonateLoggedOnUser(token))
            impersonated = True
            self.checked(self.security.OpenThreadToken(self.kernel.GetCurrentThread(), 8, True,
                                                       ctypes.byref(thread_token)))
            if self._token_sid(thread_token, 31) != package:
                raise OSError("Native registry thread identity does not match its profile")
            roots = []
            for view in (0x100, 0x200):  # Explicit 64-bit and 32-bit views.
                key = wintypes.HANDLE()
                self.status(self.userenv.GetAppContainerRegistryLocation(0x60019 | view, ctypes.byref(key)))
                if key.value is None:
                    raise OSError("Native private registry is unavailable")
                pins.callback(self.security.RegCloseKey, key.value)
                roots.append((int(key.value), view))
            yield roots
        finally:
            if impersonated:
                # A pool worker must never return with the child's token.
                # Microsoft requires terminating the process on revert failure;
                # the existing atomic Job and durable profile receipt recover.
                restored = bool(self.security.RevertToSelf())
                if restored:
                    try:
                        self._require_unimpersonated_thread()
                    except OSError:
                        restored = False
                if not restored:
                    try:
                        log.critical("Не удалось восстановить права потока после настройки native media")
                    finally:
                        os._exit(126)
            if thread_token:
                self.kernel.CloseHandle(thread_token)
            if token:
                self.kernel.CloseHandle(token)

    def seal_private_registry(self, child: int, sid: wintypes.LPVOID) -> None:
        """Seal a newly owned profile before its primary thread can execute."""
        user, package = self.parent_user(), self.sid_text(sid)
        with ExitStack() as pins:
            objects: list[int] = []
            # Default private keys may grant WRITE_DAC only to the package.
            # Open/pin the whole bounded inventory under that verified token;
            # restore the parent identity before applying any DACL.
            with self._registry_roots(child, sid, pins) as roots:
                try:
                    pending = [(key, view, 0) for key, view in roots]
                    while pending:
                        key, view, depth = pending.pop()
                        kind, size = wintypes.DWORD(), wintypes.DWORD()
                        status = self.security.RegQueryValueExW(key, "SymbolicLinkValue", None,
                            ctypes.byref(kind), None, ctypes.byref(size))
                        if status == 0 and kind.value == 6:  # REG_LINK: never follow a registry redirect.
                            raise _UnsafeRegistryError("Native private registry contains a redirected key")
                        if status != 2:  # ERROR_FILE_NOT_FOUND is normal for an ordinary key.
                            self.status(status)
                        objects.append(key)
                        index = 0
                        while True:
                            name, length = ctypes.create_unicode_buffer(256), wintypes.DWORD(256)
                            status = self.security.RegEnumKeyExW(key, index, name, ctypes.byref(length),
                                                                 None, None, None, None)
                            if status == 259:  # ERROR_NO_MORE_ITEMS
                                break
                            self.status(status)
                            if depth >= _MAX_PRIVATE_DEPTH or len(pending) + len(objects) >= _MAX_PRIVATE_OBJECTS:
                                # Unvisited keys may hide a link; treat as unsafe.
                                raise _UnsafeRegistryError("Native private registry exceeds its inventory budget")
                            nested = wintypes.HANDLE()
                            self.status(self.security.RegOpenKeyExW(key, name.value, 8, 0x60019 | view,
                                                                   ctypes.byref(nested)))  # REG_OPTION_OPEN_LINK
                            if nested.value is None:
                                raise OSError("Native private registry key is unavailable")
                            pins.callback(self.security.RegCloseKey, nested.value)
                            pending.append((int(nested.value), view, depth + 1))
                            index += 1
                except _UnsafeRegistryError:
                    raise
                except OSError as error:
                    # An incomplete inventory may hide a link that the
                    # OS profile deletion would follow: retain, never delete.
                    raise _UnsafeRegistryError("Native private registry inventory is incomplete") from error
            sddl = (f"D:P(A;CI;KA;;;SY)(A;CI;KA;;;BA)(A;CI;KA;;;{user})"
                    f"(A;CI;RC;;;OW)(A;CI;KR;;;{package})")
            for key in reversed(objects):
                self._set_object_dacl(key, sddl, 4)  # SE_REGISTRY_KEY
        log.debug("Частный реестр native media закрыт для записи: %s ключей", len(objects))

    def seal_private_storage(self, sid: wintypes.LPVOID) -> None:
        """Seal only a newly registered, unlaunched profile; never shared data."""
        package, user = self.sid_text(sid), self.parent_user()
        folder = wintypes.LPWSTR()
        try:
            self.status(self.userenv.GetAppContainerFolderPath(package, ctypes.byref(folder)))
            if not folder.value:
                raise OSError("Native private storage is unavailable")
            root = Path(folder.value)
        finally:
            if folder:
                self.ole.CoTaskMemFree(ctypes.cast(folder, wintypes.LPVOID))
        if (not root.is_absolute() or root.anchor.startswith("\\\\")
                or root.parent == root or len(str(root)) > 32767):
            raise OSError("Native private storage is not a local profile")
        # No child exists yet. Pin every enumerated object without DELETE
        # sharing, reject redirection/hardlinks, then seal children first.
        # Bound pending entries as they are read, not after materialization.
        with ExitStack() as pins:
            pending, objects = [(root, 0)], []
            while pending:
                path, depth = pending.pop()
                # Metadata-only opens do not participate in all Windows
                # sharing checks. Include READ_DATA/LIST_DIRECTORY so the
                # omitted DELETE share actually pins the object's name.
                handle = self.kernel.CreateFileW(str(path), 0x60081, 3, None, 3, 0x02200000, None)
                if handle in (None, _INVALID_HANDLE):
                    raise ctypes.WinError(ctypes.get_last_error())
                pins.callback(self.kernel.CloseHandle, handle)
                tags, standard = _AttributeTag(), _FileStandard()
                self.checked(self.kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(tags), ctypes.sizeof(tags)))
                self.checked(self.kernel.GetFileInformationByHandleEx(
                    handle, 1, ctypes.byref(standard), ctypes.sizeof(standard)))
                directory = bool(tags.attributes & 0x10)
                if (self.kernel.GetFileType(handle) != 1 or tags.attributes & 0x400 or standard.deleting
                        or (depth == 0 and not directory)
                        or directory != bool(standard.directory) or (not directory and standard.links != 1)):
                    raise OSError("Native private storage contains a redirected object")
                objects.append((int(handle), directory))
                if directory:
                    with os.scandir(path) as entries:
                        for entry in entries:
                            if depth >= _MAX_PRIVATE_DEPTH or len(pending) + len(objects) >= _MAX_PRIVATE_OBJECTS:
                                raise OSError("Native private storage exceeds its inventory budget")
                            pending.append((Path(entry.path), depth + 1))
            for handle, directory in reversed(objects):
                inheritance, access = ("OICI", "FRFX") if directory else ("", "FR")
                self.set_file_dacl(handle,
                    f"D:P(A;{inheritance};FA;;;SY)(A;{inheritance};FA;;;BA)"
                    f"(A;{inheritance};FA;;;{user})(A;{inheritance};RC;;;OW)"
                    f"(A;{inheritance};{access};;;{package})")
        log.debug("Частное файловое хранилище native media закрыто для записи: %s объектов", len(objects))

    def output_grant(self, handle: int, sid: wintypes.LPVOID, *, grant: bool) -> None:
        # Read the current ACL, never restore a pre-launch snapshot. Our lock
        # serializes MDA edits; Windows exposes no DACL CAS against arbitrary
        # external WRITE_DAC holders. Preserve detectable concurrent changes.
        with self.file_security(handle) as (_owner, acl):
            header = ctypes.string_at(acl, 8)
            original = ctypes.string_at(acl, int.from_bytes(header[2:4], "little"))
            entries: list[bytes] = []
            for index in range(int.from_bytes(header[4:6], "little")):
                entry = wintypes.LPVOID()
                self.checked(self.security.GetAce(acl, index, ctypes.byref(entry)))
                prefix = ctypes.string_at(entry, 8)
                size = int.from_bytes(prefix[2:4], "little")
                if (prefix[0] == 0 and size >= 12
                        and self.security.EqualSid(ctypes.c_void_p(int(entry.value or 0) + 8), sid)):
                    continue
                entries.append(ctypes.string_at(entry, size))
            if not grant and len(entries) == int.from_bytes(header[4:6], "little"):
                return
            size = 8 + sum(map(len, entries)) + (128 if grant else 0)
            if size > 65535:
                raise OSError("Native output ACL exceeds its budget")
            replacement = ctypes.create_string_buffer(size)
            self.checked(self.security.InitializeAcl(replacement, size, 4))
            for entry_bytes in entries:
                entry_buffer = ctypes.create_string_buffer(entry_bytes)
                self.checked(self.security.AddAce(replacement, 4, 0xFFFFFFFF, entry_buffer, len(entry_bytes)))
            if grant:
                self.checked(self.security.AddAccessAllowedAceEx(
                    replacement, 4, 0, _FILE_GENERIC_READ | _FILE_GENERIC_WRITE, sid))
            with self.file_security(handle) as (_latest_owner, latest_acl):
                latest_header = ctypes.string_at(latest_acl, 8)
                if ctypes.string_at(latest_acl, int.from_bytes(latest_header[2:4], "little")) != original:
                    raise OSError("Native output ACL changed during retirement")
            self.status(self.security.SetSecurityInfo(handle, 1, 4, None, None, replacement, None))

    def environment(self) -> str:
        windows = ctypes.create_unicode_buffer(32768)
        count = self.kernel.GetWindowsDirectoryW(windows, len(windows))
        if not 0 < count < len(windows):
            raise OSError("Windows system directory is unavailable")
        # CreateProcess needs LOCALAPPDATA to resolve its AppContainer profile
        # and rewrites it to the package's own storage. Obtain its initial
        # value from the OS known-folder API, not mutable parent environment.
        folder_id = _Guid.from_buffer_copy(uuid.UUID("F1B32785-6FBA-4FCF-9D55-7B8E7F157091").bytes_le)
        local = wintypes.LPWSTR()
        try:
            self.status(self.shell.SHGetKnownFolderPath(ctypes.byref(folder_id), 0x4000, None,
                                                        ctypes.byref(local)))  # KF_FLAG_DONT_VERIFY
            if not local.value or not Path(local.value).is_absolute():
                raise OSError("Windows local application directory is unavailable")
            values = {"SystemRoot": windows.value, "WINDIR": windows.value, "LOCALAPPDATA": local.value}
        finally:
            if local:
                self.ole.CoTaskMemFree(ctypes.cast(local, wintypes.LPVOID))
        # No parent PATH, USERPROFILE, proxy settings, tokens or FFREPORT.
        return "\0".join(f"{key}={value}" for key, value in sorted(values.items(), key=lambda item: item[0].upper())) + "\0\0"

    def system_directory(self) -> str:
        directory = ctypes.create_unicode_buffer(32768)
        count = self.kernel.GetSystemDirectoryW(directory, len(directory))
        if not 0 < count < len(directory):
            raise OSError("Windows public runtime directory is unavailable")
        return directory.value

    @contextmanager
    def _amf_capabilities(self, sid: wintypes.LPVOID) -> Iterator[_Capabilities]:
        base = ctypes.WinDLL("kernelbase", use_last_error=True, winmode=0x800)
        derive = base.DeriveCapabilitySidsFromName
        sid_array = ctypes.POINTER(wintypes.LPVOID)
        derive.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(sid_array), ctypes.POINTER(wintypes.DWORD),
                           ctypes.POINTER(sid_array), ctypes.POINTER(wintypes.DWORD)]
        derive.restype = wintypes.BOOL
        groups, capabilities = sid_array(), sid_array()
        group_count, count = wintypes.DWORD(), wintypes.DWORD()
        self.checked(derive("registryRead", ctypes.byref(groups), ctypes.byref(group_count),
                            ctypes.byref(capabilities), ctypes.byref(count)))
        with ExitStack() as allocated:
            for sids, length in ((groups, group_count.value), (capabilities, count.value)):
                if sids:
                    allocated.callback(self.kernel.LocalFree, ctypes.cast(sids, wintypes.LPVOID))
                    for index in range(length):
                        allocated.callback(self.kernel.LocalFree, sids[index])
            if count.value != 1 or not capabilities or not capabilities[0]:
                raise OSError("Windows did not return the registryRead SID")
            entry = _SidAndAttributes(capabilities[0], 4)  # SE_GROUP_ENABLED
            yield _Capabilities(sid, ctypes.cast(ctypes.pointer(entry), wintypes.LPVOID), 1, 0)

    @contextmanager
    def attributes(self, sid: wintypes.LPVOID, handles: list[int], job: int | None = None, *,
                   amf: bool = False) -> Iterator[Any]:
        with ExitStack() as stack:
            capabilities = (stack.enter_context(self._amf_capabilities(sid)) if amf
                            else _Capabilities(sid, None, 0, 0))
            values = [
                (creation.HANDLE_LIST, (wintypes.HANDLE * len(handles))(*handles)),
                (0x00020009, capabilities),
                (0x0002000E, wintypes.DWORD(1)),  # No descendant process creation.
                (0x0002000F, wintypes.DWORD(1)),  # LPAC: opt out of ALL APPLICATION PACKAGES access.
            ]
            if job is not None:
                values.append((creation.JOB_LIST, (wintypes.HANDLE * 1)(job)))
            yield stack.enter_context(self.attribute_list(values))


def _output_location(path: Path) -> list[Path]:
    """Only new outputs in the application's owned preparation staging area."""
    root = paths.temp_root().absolute()
    if (not 0 < len(str(path)) <= 1024 or "\0" in str(path)
            or not path.is_absolute() or path.anchor.startswith("\\\\")
            or ":" in str(path)[len(path.drive):] or path.is_reserved()):
        raise OSError("Native output must be a local regular staging path")
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise OSError("Native output is outside its staging area") from exc
    if not 1 <= len(relative.parts) <= 32 or any(part in (".", "..") for part in relative.parts):
        raise OSError("Native output is outside its staging area")
    directories = [*reversed(path.parent.parents), path.parent]
    for directory in directories:
        try:
            item = directory.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(item.st_mode) or getattr(item, "st_file_attributes", 0) & 0x400:
            raise OSError("Native output ancestry must not contain reparse points")
    return [root, *(root.joinpath(*relative.parts[:index]) for index in range(1, len(relative.parts)))]


class _OutputFile:
    """Pin one new file and retire only its unique package grant after drain."""

    def __init__(self, api: _Windows, path: Path, *, create: bool) -> None:
        self._api = api
        self.path = path
        self.handle: int | None = None
        self._directories: list[int] = []
        try:
            for directory in _output_location(path):
                handle = api.kernel.CreateFileW(str(directory), 0x80, 3, None, 3, 0x02200000, None)
                if handle in (None, _INVALID_HANDLE):
                    raise ctypes.WinError(ctypes.get_last_error())
                self._directories.append(int(handle))
                self._tags(int(handle), directory=True)
            handle = api.kernel.CreateFileW(
                str(path), (_FILE_GENERIC_READ | _FILE_GENERIC_WRITE | 0x40000) if create else 0x60180,
                3, None, 1 if create else 3, 0x00200000, None,
            )
            if handle in (None, _INVALID_HANDLE):
                raise ctypes.WinError(ctypes.get_last_error())
            self.handle = int(handle)
            self._tags(self.handle, directory=False)
            identity, standard = _FileIdentity(), _FileStandard()
            api.checked(api.kernel.GetFileInformationByHandleEx(
                self.handle, 18, ctypes.byref(identity), ctypes.sizeof(identity)))
            api.checked(api.kernel.GetFileInformationByHandleEx(
                self.handle, 1, ctypes.byref(standard), ctypes.sizeof(standard)))
            if standard.links != 1 or standard.deleting or standard.directory:
                raise OSError("Native output must be one ordinary file")
            self.identity = {"path": str(path), "volume": int(identity.volume), "file": bytes(identity.file).hex()}
            if create:
                api.protect_new_output(self.handle)
        except BaseException:
            self.close()
            raise

    def _tags(self, handle: int, *, directory: bool) -> None:
        tags = _AttributeTag()
        self._api.checked(self._api.kernel.GetFileInformationByHandleEx(
            handle, 9, ctypes.byref(tags), ctypes.sizeof(tags)))
        if tags.attributes & 0x400 or bool(tags.attributes & 0x10) != directory:
            raise OSError("Native output pin is not an ordinary filesystem object")

    def grant(self, sid: wintypes.LPVOID, *, enable: bool) -> None:
        if self.handle is None:
            raise OSError("Native output pin is closed")
        if not enable:
            # Recheck the untrusted writer's object through our original pin.
            # RW includes WRITE_ATTRIBUTES: a child can set READONLY and make
            # ordinary failed-preparation rmtree silently leave its file.
            self._tags(self.handle, directory=False)
            standard, basic = _FileStandard(), _FileBasic()
            self._api.checked(self._api.kernel.GetFileInformationByHandleEx(
                self.handle, 1, ctypes.byref(standard), ctypes.sizeof(standard)))
            if standard.links != 1 or standard.deleting or standard.directory:
                raise OSError("Native output is no longer one ordinary file")
            self._api.checked(self._api.kernel.GetFileInformationByHandleEx(
                self.handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)))
            if basic.attributes & 1:
                change = _FileBasic()  # zero times preserve the current timestamps
                change.attributes = (basic.attributes & ~1) or 0x80
                self._api.checked(self._api.kernel.SetFileInformationByHandle(
                    self.handle, 0, ctypes.byref(change), ctypes.sizeof(change)))
        self._api.output_grant(self.handle, sid, grant=enable)

    def close(self) -> None:
        if self.handle is not None:
            self._api.kernel.CloseHandle(self.handle)
            self.handle = None
        for handle in reversed(self._directories):
            self._api.kernel.CloseHandle(handle)
        self._directories.clear()


def _recover_output(api: _Windows, value: dict[str, Any]) -> None:
    if "output" not in value:
        return
    expected = value["output"]
    try:
        output = _OutputFile(api, Path(expected["path"]), create=False)
    except FileNotFoundError:
        return  # Preparation cleanup already removed this owned staging file.
    try:
        if output.identity != expected:
            raise OSError("Native output identity changed; preserving recovery intent")
        sid = wintypes.LPVOID()
        api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(value["profile"], ctypes.byref(sid)))
        try:
            output.grant(sid, enable=False)
        finally:
            if sid:
                api.security.FreeSid(sid)
    finally:
        output.close()


def profile_records_root() -> Path:
    """Persistent intents must survive cache cleanup and abnormal shutdown."""
    return paths.app_data_dir() / "recovery" / "media-profiles"


def _profile_entries(*, create: bool = False) -> list[Path]:
    root = profile_records_root()
    if create:
        root.parent.mkdir(parents=True, exist_ok=True)
    for directory in (root.parent, root):
        try:
            item = directory.lstat()
        except FileNotFoundError:
            if directory == root and create:
                directory.mkdir()
                item = directory.lstat()
            elif not create:
                return []
            else:
                raise
        if not stat.S_ISDIR(item.st_mode) or getattr(item, "st_file_attributes", 0) & 0x400:
            raise OSError("Native profile journal must not be a reparse directory")
    entries: list[Path] = []
    with os.scandir(root) as stream:
        for entry in stream:
            if len(entries) >= _MAX_PROFILE_RECORDS:
                raise OSError("Native profile recovery journal is full")
            entries.append(Path(entry.path))
    return entries


def _profile_record_stat(record: Path) -> os.stat_result:
    item = record.lstat()
    if (not stat.S_ISREG(item.st_mode) or getattr(item, "st_file_attributes", 0) & 0x400
            or item.st_size > _MAX_PROFILE_BYTES):
        raise OSError("Unsafe native profile record")
    return item


def _read_profile_record(record: Path) -> tuple[dict[str, Any], tuple[int, int]]:
    if _PROFILE_RECORD.fullmatch(record.name) is None:
        raise ValueError("Unknown native profile record")
    item = _profile_record_stat(record)
    with record.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino) != (item.st_dev, item.st_ino):
            raise ValueError("Replaced native profile record")
        content = stream.read(_MAX_PROFILE_BYTES + 1)
    if len(content) > _MAX_PROFILE_BYTES:
        raise ValueError("Oversized native profile record")
    value = json.loads(content)
    if (not isinstance(value, dict) or value.get("signature") != _PROFILE_SIGNATURE
            or type(value.get("version")) is not int or value["version"] != 1
            or value.get("profile") != f"{PROFILE_NAME[:30]}.{record.stem}"):
        raise ValueError("Invalid native profile ownership")
    for pid_key, born_key in (("pid", "born"), ("child_pid", "child_started")):
        if pid_key == "child_pid" and pid_key not in value and born_key not in value:
            continue
        pid, born = value.get(pid_key), value.get(born_key)
        if (type(pid) is not int or not 0 < pid <= 0xFFFFFFFF
                or not isinstance(born, (int, float)) or isinstance(born, bool)
                or not 0 < born < 1e12 or not math.isfinite(born)):
            raise ValueError("Invalid native profile process identity")
    if "retained" in value and value["retained"] is not True:
        raise ValueError("Invalid native profile retention")
    if "output" in value:
        output = value["output"]
        if (not isinstance(output, dict) or set(output) != {"path", "volume", "file"}
                or not isinstance(output["path"], str) or not 0 < len(output["path"]) <= 1024
                or type(output["volume"]) is not int or not 0 <= output["volume"] <= (1 << 64) - 1
                or not isinstance(output["file"], str) or re.fullmatch(r"[0-9a-f]{32}", output["file"]) is None):
            raise ValueError("Invalid native output recovery ownership")
        _output_location(Path(output["path"]))
    return value, (item.st_dev, item.st_ino)


def _identity_live(pid: int, born: float) -> bool:
    try:
        return psutil.Process(pid).create_time() == born
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:
        # An unreadable identity is not permission to delete its profile.
        return True


def _recover_profiles(api: _Windows) -> bool:
    complete = True
    groups: dict[str, list[Path]] = {}
    for record in _profile_entries():
        groups.setdefault(record.stem, []).append(record)
    for records in groups.values():
        try:
            # An interrupted update can leave both versions. A live child in
            # either record vetoes deletion; directory iteration order must
            # never make the earlier, child-less intent win that decision.
            loaded = [_read_profile_record(record) for record in records]
            values = [value for value, _identity in loaded]
            if any(_identity_live(value["pid"], value["born"])
                   or ("child_pid" in value and _identity_live(value["child_pid"], value["child_started"]))
                   for value in values):
                complete = False
                continue
            outputs = [value for value in values if "output" in value]
            if outputs:
                if any(value["output"] != outputs[0]["output"] for value in outputs):
                    raise OSError("Conflicting native output ownership records")
                _recover_output(api, outputs[0])
            if any(value.get("retained") for value in values):
                # Deletion would follow its detected registry redirect.
                log.warning(_RETAINED_PROFILE)
            else:
                # This also retries an interrupted/partially successful
                # deletion; the native API treats an absent profile as success.
                api.status(api.userenv.DeleteAppContainerProfile(values[0]["profile"]))
            for record, (_value, identity) in zip(records, loaded, strict=True):
                item = _profile_record_stat(record)
                if (item.st_dev, item.st_ino) != identity:
                    raise OSError("Replaced native profile ownership record")
                record.unlink(missing_ok=True)
        except (OSError, ValueError, UnicodeError, RecursionError):
            complete = False
            log.warning("Запись восстановления изоляции медиа сохранена для следующего запуска")
    return complete


def recover_profiles() -> bool:
    """Recover validated, dead-owner native profiles, never foreign names."""
    with _PROFILE_LOCK:
        try:
            return _recover_profiles(_Windows())
        except OSError:
            log.warning("Не удалось восстановить профили изоляции медиа")
            return False


class _ProfileLease:
    """A launch resource, retired by the existing Job owner after native exit."""

    def __init__(self, api: _Windows) -> None:
        self._api = api
        self.sid = wintypes.LPVOID()
        self._child: int | None = None
        self._record: Path | None = None
        self._owns_record = False
        self._record_identity: tuple[int, int] | None = None
        self._may_own = False
        self._retained = False
        self._closed = False
        self._value: dict[str, Any] = {}
        self._output: _OutputFile | None = None
        self.output_retired = True

    def _persist(self, *, initial: bool = False) -> None:
        assert self._record is not None
        content = json.dumps(self._value, allow_nan=False, ensure_ascii=False)
        if len(content.encode("utf-8")) > _MAX_PROFILE_BYTES:
            raise OSError("Native profile record exceeds its budget")
        if initial:
            # Reserve the final name exclusively. No profile can exist until
            # this entire intent has been flushed; a collision never replaces
            # another launch's ownership record.
            with self._record.open("x", encoding="utf-8") as stream:
                self._owns_record = True
                item = os.fstat(stream.fileno())
                self._record_identity = item.st_dev, item.st_ino
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            return
        temporary = self._record.with_suffix(".tmp")
        created = False
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                created = True
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
                item = os.fstat(stream.fileno())
                identity = item.st_dev, item.st_ino
            previous = _profile_record_stat(self._record)
            if (previous.st_dev, previous.st_ino) != self._record_identity:
                raise OSError("Replaced native profile ownership record")
            state_file.replace(temporary, self._record)
            self._record_identity = identity
        finally:
            if created:
                temporary.unlink(missing_ok=True)

    def __enter__(self) -> _ProfileLease:
        with _PROFILE_LOCK:
            try:
                _recover_profiles(self._api)
                if len(_profile_entries(create=True)) >= _MAX_PROFILE_RECORDS - 1:
                    raise OSError("Native profile recovery journal is full")
                key = uuid.uuid4().hex
                self._record = profile_records_root() / f"{key}.json"
                self._value = {
                    "version": 1, "signature": _PROFILE_SIGNATURE,
                    "profile": f"{PROFILE_NAME[:30]}.{key}",
                    "pid": os.getpid(), "born": psutil.Process().create_time(),
                }
                # Durable ownership precedes the OS-side allocation. A crash
                # even inside CreateAppContainerProfile remains recoverable.
                self._persist(initial=True)
                self._may_own = True
                code = self._api.userenv.CreateAppContainerProfile(
                    self._value["profile"], "MDA media", "Isolated native media operation",
                    None, 0, ctypes.byref(self.sid),
                )
                if code & 0xFFFFFFFF == 0x800700B7:
                    # A collision never authorizes deriving/deleting that
                    # pre-existing identity, even though UUIDs make it rare.
                    self._may_own = False
                self._api.status(code)
                if not self.sid:
                    raise OSError("Native media identity is unavailable")
                self._api.seal_private_storage(self.sid)
                log.debug("Создан отдельный профиль изоляции native media")
                return self
            except BaseException:
                self.close()
                raise

    def bind_child(self, handle: int, pid: int) -> None:
        with _PROFILE_LOCK:
            if self._closed or self._child is not None or not self._may_own:
                raise OSError("Native media profile is not available for a child")
            self._child = self._api.duplicate(handle, 0x00101000, inherit=False)
            # Pessimistic until the registry is verified link-free: a crash
            # or fatal revert during the seal must not let recovery delete
            # through a link. Only registry_sealed() withdraws the marker.
            self._value.update(child_pid=pid, child_started=psutil.Process(pid).create_time(),
                               retained=True)
            self._persist()

    def retain_profile(self) -> None:
        """Keep an unverified OS profile; its durable marker is already set."""
        with _PROFILE_LOCK:
            self._retained = True

    def registry_sealed(self) -> None:
        """A verified link-free, sealed registry makes OS deletion safe."""
        with _PROFILE_LOCK:
            self._value.pop("retained", None)
            self._persist()

    def prepare_output(self, path: Path) -> None:
        with _PROFILE_LOCK:
            if self._closed or self._output is not None or not self.sid:
                raise OSError("Native output requires a live unique profile")
            self._output = _OutputFile(self._api, path, create=True)
            self.output_retired = False
            self._value["output"] = self._output.identity
            self._persist()  # durable exact identity precedes the package grant
            self._output.grant(self.sid, enable=True)

    def close(self) -> None:
        with _PROFILE_LOCK:
            if self._closed:
                return
            self._closed = True
            try:
                if self._child is not None and self._api.kernel.WaitForSingleObject(self._child, 5000) != 0:
                    log.warning("Профиль изоляции сохранён до завершения native media")
                    return
                if self._output is not None:
                    self._output.grant(self.sid, enable=False)
                    self.output_retired = True
                if self._retained:
                    log.warning(_RETAINED_PROFILE)
                elif self._may_own:
                    self._api.status(self._api.userenv.DeleteAppContainerProfile(self._value["profile"]))
                if self._record is not None and self._owns_record:
                    try:
                        item = _profile_record_stat(self._record)
                    except FileNotFoundError:
                        return
                    if (item.st_dev, item.st_ino) != self._record_identity:
                        raise OSError("Replaced native profile ownership record")
                    self._record.unlink()
            except OSError:
                log.warning("Не удалён профиль изоляции медиа; сохранена запись восстановления")
            finally:
                if self._output is not None:
                    self._output.close()
                    self._output = None
                if self._child is not None:
                    self._api.kernel.CloseHandle(self._child)
                    self._child = None
                if self.sid:
                    self._api.security.FreeSid(self.sid)
                    self.sid = wintypes.LPVOID()

    def __exit__(self, *_: object) -> None:
        self.close()


class _NativeResources(ExitStack):
    """The existing owner's stack also retains the output retirement outcome."""

    profile: _ProfileLease | None = None

    @property
    def retired(self) -> bool:
        return self.profile is None or self.profile.output_retired


class _SandboxedPopen(subprocess.Popen[Any]):
    def __init__(self, *args: Any, trusted_executable: Path, _owned_job: int | None = None,
                 output_path: Path | None = None, player_channels: bool = False, second_input: bool = False,
                 amf: bool = False, **kwargs: Any) -> None:
        self._sandbox_executable = trusted_executable
        self._sandbox_api = _Windows()
        if _owned_job is not None and (type(_owned_job) is not int or _owned_job <= 0):
            raise ValueError("Sandbox Job must be a valid native handle")
        self._sandbox_job = _owned_job
        if output_path is not None and _owned_job is None:
            raise ValueError("Native output requires an atomic owned job")
        if player_channels and _owned_job is None:
            raise ValueError("Sandbox player channels require an atomic owned job")
        self._sandbox_output = output_path
        self._player_channels = player_channels
        self._second_input = second_input
        self._amf = amf
        self._owned_resources = _NativeResources()
        try:
            super().__init__(*args, **kwargs)
        except BaseException:
            self._owned_resources.close()
            raise

    def _execute_child(self, args: Any, executable: Any, preexec_fn: Any, close_fds: bool,
                       pass_fds: Any, cwd: Any, env: Any, startupinfo: Any, creationflags: int,
                       shell: bool, p2cread: Any, p2cwrite: Any, c2pread: Any, c2pwrite: Any,
                       errread: Any, errwrite: Any, unused_restore_signals: Any, unused_gid: Any,
                       unused_gids: Any, unused_uid: Any, unused_umask: Any,
                       unused_start_new_session: Any, unused_process_group: Any) -> None:
        # Popen's POSIX-only parameters are already rejected/ignored on
        # Windows. Parent environment is deliberately replaced, never merged.
        del env, unused_restore_signals, unused_gid, unused_gids, unused_uid
        del unused_umask, unused_start_new_session, unused_process_group
        api = self._sandbox_api
        handles: list[int] = []
        try:
            if shell or preexec_fn is not None or pass_fds or not close_fds or startupinfo is not None:
                raise ValueError("Sandbox requires a closed standard-handle launch")
            if not creationflags & _SUSPENDED:
                raise ValueError("Sandbox requires the existing suspended Job owner")
            allowed = _SUSPENDED | _NO_WINDOW | _DETACHED | 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
            if creationflags & ~allowed:
                raise ValueError("Unsupported sandbox process creation flags")
            if not isinstance(args, (list, tuple)) or not args or not all(isinstance(arg, str) for arg in args):
                raise ValueError("Sandbox requires explicit string arguments")
            binary = self._sandbox_executable
            if Path(args[0]).resolve(strict=True) != binary:
                raise ValueError("Sandbox requires its trusted executable")
            if executable is not None and Path(executable).resolve(strict=True) != binary:
                raise ValueError("Sandbox executable override is forbidden")
            if cwd is not None:
                raise ValueError("Sandbox current directory override is forbidden")
            if self._player_channels:
                api.require_player_duplex(int(p2cread), int(c2pwrite))
                input_access = output_access = _FILE_GENERIC_READ | _FILE_GENERIC_WRITE
            else:
                api.require_regular_input(int(p2cread))
                input_access, output_access = _FILE_GENERIC_READ, _FILE_GENERIC_WRITE
            if self._second_input:
                api.require_separate_input_cursor(int(p2cread), int(c2pwrite))
                output_access = _FILE_GENERIC_READ
            pipes = (errwrite,) if self._second_input else (c2pwrite, errwrite)
            if any(api.kernel.GetFileType(int(handle)) != _FILE_TYPE_PIPE for handle in pipes):
                raise ValueError("Sandbox output must use captured pipes")
            handles.append(api.duplicate(int(p2cread), input_access))
            handles.append(api.duplicate(int(c2pwrite), output_access))
            handles.append(api.duplicate(int(errwrite), _FILE_GENERIC_WRITE))
            command = subprocess.list2cmdline(args)
            if len(command) >= 32767:
                raise ValueError("Sandbox command exceeds the Windows limit")
            environment = api.environment()
            # The per-user install directory need not be readable by the
            # AppContainer. Use public OS runtime as cwd, without granting
            # directory access or exposing a user-controlled DLL search path.
            directory = api.system_directory()
            sys.audit("subprocess.Popen", str(binary), command, directory, {"sandbox": "LPAC"})
            with ExitStack() as pending_child:
                with ExitStack() as setup:
                    lease = None
                    if self._sandbox_job is not None:
                        lease = self._owned_resources.enter_context(_ProfileLease(api))
                        self._owned_resources.profile = lease
                        sid = lease.sid
                        if self._sandbox_output is not None:
                            lease.prepare_output(self._sandbox_output)
                    else:
                        sid = setup.enter_context(api.profile())
                    setup.enter_context(api.executable(binary))
                    attribute_options = {"amf": True} if self._amf else {}
                    attributes = setup.enter_context(api.attributes(sid, handles, self._sandbox_job,
                                                                     **attribute_options))
                    # No hidden console host: the native no-child policy
                    # would reject ConsoleInitialize before codec startup.
                    flags = (creationflags & ~_NO_WINDOW) | _DETACHED
                    process = pending_child.enter_context(api.created(str(binary), command, flags=flags,
                        environment=environment, directory=directory, attributes=attributes,
                        stdio=(handles[0], handles[1], handles[2]), inherit_handles=True))
                    if lease is not None:
                        lease.bind_child(int(process.process), int(process.pid))
                        try:
                            api.seal_private_registry(int(process.process), sid)
                        except _UnsafeRegistryError:
                            lease.retain_profile()
                            raise
                        lease.registry_sealed()
                # Transfer only after creation setup has finished successfully.
                api.transfer(process, self)
            log.debug("Native media создан в Windows LPAC: capabilities=%d, stdio_handles=3, output=%s",
                      int(self._amf), self._sandbox_output is not None)
        finally:
            for handle in handles:
                api.kernel.CloseHandle(handle)
            cast(Any, self)._close_pipe_fds(p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite)


def popen_factory(
    trusted_executable: Path, *, output_path: Path | None = None, player_channels: bool = False,
    second_input: bool = False, amf: bool = False,
) -> Callable[..., subprocess.Popen[Any]]:
    """Return a suspended Popen factory; caller must authenticate this binary.

    This does not resolve PATH or authenticate vendor integrity itself. The
    integration supplies the application's selected executable, rather than
    an executable name supplied by a room. Arbitrary media must never be supplied as
    ``trusted_executable``. Calling the factory without the Job's suspended
    flag fails instead of producing an unowned running process.
    """
    if not trusted_executable.is_absolute():
        raise ValueError("Sandbox executable must be an absolute bundled path")
    binary = trusted_executable.resolve(strict=True)
    if not binary.is_file():
        raise ValueError("Sandbox executable must be a regular bundled file")
    if type(player_channels) is not bool:
        raise ValueError("Sandbox player channels selection must be a boolean")
    if player_channels and output_path is not None:
        raise ValueError("Sandbox player channels cannot grant a file output")
    if type(second_input) is not bool or (second_input and output_path is None):
        raise ValueError("Sandbox second input requires an exact file output")
    if type(amf) is not bool or (amf and output_path is None):
        raise ValueError("Sandbox hardware encoding requires an exact file output")

    def create(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        if player_channels:
            control, media = kwargs.get("stdin"), kwargs.get("stdout")
            if (type(control) is not int or type(media) is not int or min(control, media) < 0
                    or control == media or kwargs.get("stderr") != subprocess.PIPE):
                raise ValueError("Sandbox player requires two preconnected descriptors and captured stderr")
        return _SandboxedPopen(*args, trusted_executable=binary, output_path=output_path,
                               player_channels=player_channels, second_input=second_input, amf=amf, **kwargs)

    return create
