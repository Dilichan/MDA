"""Процессы: запуск дочерних и вопросы о своём. Всё платформенное — здесь.

Флаг «без консольного окна» был записан в семи модулях тремя способами:
литералом ``0x08000000``, через ``getattr`` с запасным нулём и через
``hasattr`` с тем же литералом. Одна копия уже разошлась по смыслу, а
перенос на другую систему потребовал бы семи правок — и одну из них
пропустили бы молча. Теперь о флагах знает этот модуль, остальные просят
у него ключи.

Модуль платформенный намеренно и вписан в список таких модулей в
``scripts/check_conventions.py``: слои ниже интерфейса о системе не
знают, а он — знает за них.
"""

from __future__ import annotations

import logging
import math
import os
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import psutil

log = logging.getLogger(__name__)
MAX_RESOURCE_PROCESSES = 64
RESOURCE_GAP_SECONDS = 120.0
_OWNERSHIP_VARIABLE = "MDA_PROCESS_OWNER"
_OWNED_LOCK = threading.Lock()
_OWNED: weakref.WeakKeyDictionary[subprocess.Popen[Any], _ProcessOwner] = weakref.WeakKeyDictionary()


@dataclass(frozen=True, slots=True)
class ProcessLimits:
    """Windows Job committed memory and per-process user CPU, not RSS/wall time."""

    memory_bytes: int
    cpu_seconds: int

    def __post_init__(self) -> None:
        for name, value, maximum in (
            ("memory_bytes", self.memory_bytes, (1 << 63) - 1),
            ("cpu_seconds", self.cpu_seconds, ((1 << 63) - 1) // 10_000_000),
        ):
            if type(value) is not int or not 0 < value <= maximum:
                raise ValueError(f"Invalid process limit: {name}")


class _WindowsJob:
    """A kernel-owned tree, assigned before its first instruction executes."""

    _kernel: Any
    _handle: Any
    _limits_type: Any

    def __init__(self, *, resource_limits: ProcessLimits | None = None) -> None:
        if sys.platform != "win32":
            raise OSError("Windows job objects are unavailable")
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                ("flags", wintypes.DWORD), ("working_min", ctypes.c_size_t),
                ("working_max", ctypes.c_size_t), ("processes", wintypes.DWORD),
                ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                ("scheduling", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "read_operations", "write_operations", "other_operations",
                "read_bytes", "write_bytes", "other_bytes",
            )]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("basic", BasicLimits), ("io", IoCounters),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        kernel.IsProcessInJob.restype = wintypes.BOOL
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.TerminateJobObject.restype = wintypes.BOOL
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenThread.restype = wintypes.HANDLE
        kernel.ResumeThread.argtypes = [wintypes.HANDLE]
        kernel.ResumeThread.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        kernel.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ]
        kernel.QueryInformationJobObject.restype = wintypes.BOOL
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        self._limits_type = ExtendedLimits
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, no breakaway.
        if resource_limits is not None:
            if resource_limits.memory_bytes > ctypes.c_size_t(-1).value:
                raise ValueError("Memory limit exceeds the native pointer size")
            # Job-wide commit and per-process user CPU match the probe's
            # no-child policy. Windows checks CPU limits periodically; the
            # caller's wall deadline is still required. Configure before
            # creation and assignment/resume.
            limits.basic.flags |= 0x0202  # JOB_MEMORY | PROCESS_TIME
            limits.job_memory = resource_limits.memory_bytes
            limits.basic.process_time = resource_limits.cpu_seconds * 10_000_000
        self._kernel = kernel
        self._handle = kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.SetInformationJobObject(self._handle, 9, ctypes.byref(limits),
                                              ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign_and_resume(self, process: subprocess.Popen[Any], *, atomic_job: bool = False) -> None:
        if sys.platform != "win32":
            raise OSError("Windows job objects are unavailable")
        import ctypes

        # Popen retains this exact native process handle; reopening its numeric
        # PID would lose that identity. Its primary thread is still suspended.
        handle = getattr(process, "_handle", None)
        if handle is None:
            raise OSError("Native process identity unavailable")
        if atomic_job:
            from ctypes import wintypes

            assigned = wintypes.BOOL()
            if not self._kernel.IsProcessInJob(handle, self._handle, ctypes.byref(assigned)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not assigned.value:
                raise OSError("Native process was not created in its required Job")
        elif not self._kernel.AssignProcessToJobObject(self._handle, handle):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            threads = psutil.Process(process.pid).threads()
        except psutil.Error as error:
            raise OSError("Suspended process thread unavailable") from error
        if len(threads) != 1:
            raise OSError("Suspended process has no unique primary thread")
        handle = self._kernel.OpenThread(0x0002, False, threads[0].id)  # THREAD_SUSPEND_RESUME
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if self._kernel.ResumeThread(handle) != 1:
                raise OSError("Primary process thread did not resume")
        finally:
            self._kernel.CloseHandle(handle)

    def wait_for_exit(self, process: subprocess.Popen[Any], timeout: float) -> None:
        """Confirm physical exit even if Popen cached an early exit code."""
        import ctypes

        handle = getattr(process, "_handle", None)
        if handle is None:
            raise OSError("Native process identity unavailable")
        status = self._kernel.WaitForSingleObject(handle, max(0, math.ceil(timeout * 1000)))
        if status == 258:
            raise subprocess.TimeoutExpired(process.args, timeout)
        if status != 0:
            raise ctypes.WinError(ctypes.get_last_error())
        process.wait(timeout=0)

    def stop(self) -> None:
        if sys.platform != "win32":
            return
        if self._handle and not self._kernel.TerminateJobObject(self._handle, 1):
            import ctypes

            raise ctypes.WinError(ctypes.get_last_error())

    def retire(self, process: subprocess.Popen[Any], deadline: float) -> None:
        """Freeze births, capture exact live members, terminate and await each.

        ActiveProcesses can reach zero before a terminated member's process
        object is signalled, so the counter is not a physical receipt. An
        ACTIVE_PROCESS limit first makes the member list final: any later
        creation fails (ERROR_NOT_ENOUGH_QUOTA). Every process alive at that
        freeze is then awaited by its own handle. Members that exited on their
        own before the freeze are not awaited individually.
        """
        if sys.platform != "win32":
            raise OSError("Windows job objects are unavailable")
        import ctypes
        from ctypes import wintypes

        class Members(ctypes.Structure):
            _fields_ = [("assigned", wintypes.DWORD), ("listed", wintypes.DWORD),
                        ("ids", ctypes.c_size_t * MAX_RESOURCE_PROCESSES)]

        kernel, job = self._kernel, self._handle
        if not job:
            raise OSError("Owned Job is already closed")
        limits = self._limits_type()
        if not kernel.QueryInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits), None):
            raise ctypes.WinError(ctypes.get_last_error())
        limits.basic.flags |= 0x0008  # JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        limits.basic.processes = 1
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        members = Members()
        if not kernel.QueryInformationJobObject(job, 3, ctypes.byref(members), ctypes.sizeof(members), None):
            raise ctypes.WinError(ctypes.get_last_error())  # Includes ERROR_MORE_DATA overflow.
        if members.listed != members.assigned:
            raise OSError("Owned Job member list is incomplete")
        root = getattr(process, "_handle", None)
        if root is None:
            raise OSError("Native process identity unavailable")
        handles: list[int] = []
        try:
            for index in range(members.listed):
                handle = kernel.OpenProcess(0x00101000, False, members.ids[index])  # SYNCHRONIZE | QUERY_LIMITED
                if not handle:
                    if ctypes.get_last_error() == 87:  # The member's process object no longer exists.
                        continue
                    raise ctypes.WinError(ctypes.get_last_error())
                handles.append(handle)
                inside = wintypes.BOOL()
                if not kernel.IsProcessInJob(handle, job, ctypes.byref(inside)):
                    raise ctypes.WinError(ctypes.get_last_error())
                if not inside.value:
                    # The listed member is gone and its PID was reused.
                    kernel.CloseHandle(handles.pop())
            if not kernel.TerminateJobObject(job, 1):
                raise ctypes.WinError(ctypes.get_last_error())
            for handle in (*handles, int(root)):
                remaining = max(0, math.ceil((deadline - time.monotonic()) * 1000))
                status = kernel.WaitForSingleObject(handle, remaining)
                if status == 258:
                    raise OSError("Owned process tree exit was not confirmed in time")
                if status != 0:
                    raise ctypes.WinError(ctypes.get_last_error())
            process.wait(timeout=0)
        finally:
            for handle in handles:
                kernel.CloseHandle(handle)

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


class _ProcessOwner:
    def __init__(self, *, job: _WindowsJob | None = None, token: str = "",
                 root_fd: int | None = None, resources: ExitStack | None = None) -> None:
        self._job = job
        self._token = token
        self._root_fd = root_fd
        self._resources = resources
        self._lock = threading.Lock()
        self._closed = False
        self.finalizer: weakref.finalize | None = None

    def _stop_locked(self) -> None:
        if self._closed:
            return
        if self._job is not None:
            self._job.stop()
            return
        if sys.platform == "win32":
            return
        if self._root_fd is not None:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(self._root_fd, signal.SIGKILL)
        deadline = time.monotonic() + 2.0
        while True:
            held: dict[tuple[int, float], int] = {}
            try:
                matched = self._signal_marked(held)
            finally:
                for descriptor in held.values():
                    os.close(descriptor)
            if not matched:
                return
            if time.monotonic() >= deadline:
                log.warning("Своё дерево процессов ещё завершается после SIGKILL")
                return
            time.sleep(0.01)

    def _signal_marked(self, held: dict[tuple[int, float], int]) -> bool:
        """SIGKILL every live marked process; keep each new exact pidfd."""
        # Reparenting and leader death do not change the inherited marker.
        # Open a pidfd, then recheck ownership: signalling a recycled PID is
        # never authorized by a stale Popen.pid or by an old process-group ID.
        matched = False
        if sys.platform == "win32":
            return matched  # Windows trees belong to their Job, never a marker scan.
        for candidate in psutil.process_iter():
            descriptor: int | None = None
            try:
                if candidate.environ().get(_OWNERSHIP_VARIABLE) != self._token:
                    continue
                identity = candidate.pid, candidate.create_time()
                if identity in held:
                    matched = True  # Already signalled; its pidfd reports the exit.
                    continue
                descriptor = os.pidfd_open(candidate.pid)
                if (candidate.environ().get(_OWNERSHIP_VARIABLE) != self._token
                        or candidate.create_time() != identity[1]):
                    continue
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                held[identity], descriptor = descriptor, None
                matched = True
            except (psutil.Error, OSError):
                continue
            finally:
                if descriptor is not None:
                    os.close(descriptor)
        return matched

    def _retire_marked_locked(self, deadline: float) -> None:
        """Strict Linux retirement for the current trusted-descendant contract.

        A pidfd becomes readable at exit; zombies no longer expose the marker.
        A descendant that cleared its own marker is outside this contract.
        """
        if sys.platform == "win32":
            raise OSError("Marker retirement is unavailable on Windows")
        held: dict[tuple[int, float], int] = {}
        try:
            if self._root_fd is not None:
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(self._root_fd, signal.SIGKILL)
            while True:
                self._signal_marked(held)
                waiting = [*held.values(), *(() if self._root_fd is None else (self._root_fd,))]
                poller = selectors.DefaultSelector()
                try:
                    for descriptor in waiting:
                        poller.register(descriptor, selectors.EVENT_READ)
                    remaining = deadline - time.monotonic()
                    ready = {key.fd for key, _ in poller.select(max(0.0, min(0.05, remaining)))}
                finally:
                    poller.close()
                if ready.issuperset(waiting) and not self._signal_marked(held):
                    return
                if time.monotonic() >= deadline:
                    raise OSError("Owned process tree exit was not confirmed in time")
        finally:
            for descriptor in held.values():
                os.close(descriptor)

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def retire(self, process: subprocess.Popen[Any], deadline: float) -> None:
        """Confirm physical tree exit; failure leaves this owner intact."""
        with self._lock:
            if self._closed:
                raise OSError("Owned process tree is already released")
            if self._job is not None:
                self._job.retire(process, deadline)
            elif sys.platform != "win32":
                self._retire_marked_locked(deadline)
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
            else:
                raise OSError("Owned process tree has no native owner")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._stop_locked()
            finally:
                self._closed = True
                try:
                    if self._job is not None:
                        self._job.close()
                    if self._root_fd is not None:
                        os.close(self._root_fd)
                        self._root_fd = None
                finally:
                    if self._resources is not None:
                        self._resources.close()
                        self._resources = None


def popen_owned(
    *args: Any, popen_factory: Callable[..., subprocess.Popen[Any]] | None = None,
    resource_limits: ProcessLimits | None = None,
    atomic_job: bool = False,
    **kwargs: Any,
) -> subprocess.Popen[Any]:
    """Spawn a tool with ownership of descendants until release_owned().

    Unlike PID-tree discovery at cancellation, ownership is established before
    the tool can create children. The caller must release in finally after
    draining/reaping; garbage collection is only the last-resort safety net.
    """
    if resource_limits is not None and sys.platform != "win32":
        raise OSError("Owned-process resource limits require a supported native policy")
    if type(atomic_job) is not bool:
        raise ValueError("Atomic Job selection must be a boolean")
    if atomic_job and sys.platform != "win32":
        raise OSError("Atomic Job creation requires Windows")
    if sys.platform == "win32":
        if popen_factory is None:
            from mediadl.utils.windows_process_creation import popen

            popen_factory = popen
            atomic_job = True
        elif not atomic_job:
            raise OSError("Custom Windows creation requires an atomic Job contract")
    job = None
    if sys.platform == "win32":
        job = _WindowsJob() if resource_limits is None else _WindowsJob(resource_limits=resource_limits)
    token = ""
    if sys.platform == "win32":
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x00000004  # CREATE_SUSPENDED
    else:
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            raise OSError("Owned process cancellation requires Linux pidfd support")
        # Fail before spawning on an old kernel or a sandbox denying pidfds.
        os.close(os.pidfd_open(os.getpid()))
        token = secrets.token_hex(32)
        kwargs["env"] = {**(os.environ if kwargs.get("env") is None else kwargs["env"]),
                         _OWNERSHIP_VARIABLE: token}
        kwargs["start_new_session"] = True
    process: subprocess.Popen[Any] | None = None
    owner: _ProcessOwner | None = None
    root_fd: int | None = None
    resources: ExitStack | None = None
    try:
        # A sandbox may specialize creation, while this owner remains solely
        # responsible for assignment/resume, cancellation and physical reap.
        factory = popen_factory if popen_factory is not None else subprocess.Popen
        if atomic_job:
            assert job is not None
            kwargs["_owned_job"] = int(job._handle)
        process = factory(*args, **kwargs)
        resources = getattr(process, "_owned_resources", None)
        if resources is not None and not isinstance(resources, ExitStack):
            raise TypeError("Owned native resources must be an ExitStack")
        if sys.platform == "win32":
            assert job is not None
            job.assign_and_resume(process, atomic_job=True)
        else:
            with suppress(ProcessLookupError):
                root_fd = os.pidfd_open(process.pid)
        owner = _ProcessOwner(job=job, token=token, root_fd=root_fd, resources=resources)
        with _OWNED_LOCK:
            _OWNED[process] = owner
            owner.finalizer = weakref.finalize(process, owner.close)
        return process
    except BaseException:
        cleanup_deadline = time.monotonic() + 2.0
        if job is not None:
            with suppress(OSError):
                job.stop()
            job.close()
        if root_fd is not None:
            os.close(root_fd)
        if process is not None:
            with suppress(OSError):
                process.kill()
            if token and owner is None:
                # A pidfd/setup failure can precede owner registration while
                # the real child already has descendants. Retire that token
                # through the same owner, after stopping the spawning leader.
                _ProcessOwner(token=token).stop()
            with suppress(OSError, subprocess.SubprocessError):
                process.communicate(timeout=max(0.0, cleanup_deadline - time.monotonic()))
            if job is not None:
                try:
                    # TerminateProcess can report access denied and let Popen
                    # cache GetExitCodeProcess before the handle is signalled.
                    # Neither that code nor communicate is physical reap proof.
                    job.wait_for_exit(process, max(0.0, cleanup_deadline - time.monotonic()))
                    process_handle = getattr(process, "_handle", None)
                    if process_handle is not None:
                        process_handle.Close()
                except (OSError, subprocess.SubprocessError):
                    log.error("Выход дочернего процесса после отказа запуска не подтверждён")
        if isinstance(resources, ExitStack):
            resources.close()
        raise


@dataclass(frozen=True, slots=True)
class MediaFilePolicy:
    popen_factory: Callable[..., subprocess.Popen[Any]]
    input_arguments: tuple[str, ...]
    descriptor_protocol: bool
    resource_limits: ProcessLimits | None = None
    output_arguments: tuple[str, ...] = ()
    atomic_job: bool = False
    output_to_stdout: bool = False
    second_input_arguments: tuple[str, ...] = ()
    input_to_stdout: bool = False


def recover_media_profiles() -> bool:
    """Retire persisted native identities before profile removal/startup work."""
    if sys.platform == "win32":
        from mediadl.utils.windows_media_sandbox import recover_profiles

        return recover_profiles()
    return True


def media_probe_policy(executable: Path) -> MediaFilePolicy:
    """One native launch/input policy; failure never authorizes a weaker retry."""
    if sys.platform == "win32":
        from mediadl.utils.windows_media_sandbox import popen_factory

        return MediaFilePolicy(
            popen_factory(executable), ("-fd", "0", "fd:"), True,
            ProcessLimits(memory_bytes=512 * 1024 * 1024, cpu_seconds=60),
            atomic_job=True,
        )
    if sys.platform.startswith("linux"):
        from mediadl.utils.linux_media_sandbox import popen_factory as linux_factory

        return MediaFilePolicy(linux_factory(executable), ("-threads", "1", "/proc/self/fd/0"), False)
    raise OSError("Native media isolation is unavailable on this platform")


def media_remux_policy(
    executable: Path, *, output_limit: int, output_path: Path | None = None, second_input: bool = False,
) -> MediaFilePolicy:
    """Copy video and audio through the native file policy, with optional soft subtitles."""
    return _media_output_policy(executable, output_limit=output_limit, output_path=output_path,
                                encode_cpu_seconds=None, second_input=second_input, amf=False, muxer="mp4")


def media_encoding_cpu_budget(duration: float) -> int:
    """Budget total CPU against the probed duration within the launcher range."""
    seconds = math.ceil(duration) if math.isfinite(duration) else 0
    return min((1 << 31) - 1, max(60, 16 * seconds))


def media_encode_policy(
    executable: Path, *, output_limit: int, output_path: Path, cpu_seconds: int, second_input: bool = False,
    amf: bool = False, muxer: str = "mp4",
) -> MediaFilePolicy:
    """Isolate encoding of one source file with an explicit CPU budget."""
    if type(cpu_seconds) is not int or not 0 < cpu_seconds < (1 << 31):
        raise ValueError("Invalid media encoding CPU limit")
    return _media_output_policy(executable, output_limit=output_limit, output_path=output_path,
                                encode_cpu_seconds=cpu_seconds, second_input=second_input, amf=amf, muxer=muxer)


def _media_output_policy(
    executable: Path, *, output_limit: int, output_path: Path | None, encode_cpu_seconds: int | None,
    second_input: bool, amf: bool, muxer: str,
) -> MediaFilePolicy:
    if sys.platform == "win32":
        from mediadl.utils.windows_media_sandbox import popen_factory

        if output_path is None:
            raise ValueError("Protected Windows media requires an exact output")
        memory_mb = 512 if encode_cpu_seconds is None else 1536
        return MediaFilePolicy(
            popen_factory(executable, output_path=output_path, second_input=second_input, amf=amf),
            ("-fd", "0", "fd:"), True,
            ProcessLimits(memory_bytes=memory_mb * 1024 * 1024, cpu_seconds=encode_cpu_seconds or 60),
            output_arguments=("-f", muxer, str(output_path)), atomic_job=True,
            second_input_arguments=("-fd", "1", "fd:") if second_input else (), input_to_stdout=second_input,
        )
    if amf:
        raise OSError("Windows AMF isolation is unavailable on this platform")
    if sys.platform.startswith("linux"):
        from mediadl.utils.linux_media_sandbox import popen_factory

        inherited_input = ("-threads", "1", "/proc/self/fd/0")
        return MediaFilePolicy(
            popen_factory(executable, output_limit=output_limit, encode_cpu_seconds=encode_cpu_seconds),
            inherited_input, False,
            output_arguments=("-f", muxer, "/proc/self/fd/1"),
            output_to_stdout=True, second_input_arguments=inherited_input if second_input else (),
        )
    raise OSError("Native media output isolation is unavailable on this platform")


def release_owned(process: subprocess.Popen[Any]) -> None:
    """Close the lease, native handles and remaining owned descendants once."""
    with _OWNED_LOCK:
        owner = _OWNED.pop(process, None)
    if owner is not None and owner.finalizer is not None:
        owner.finalizer()


def retire_owned(process: subprocess.Popen[Any], *, timeout: float) -> None:
    """Confirm physical exit of the exact owned tree, then release it.

    Raises OSError without releasing: the same owner, its handles and
    resources stay for an explicit retry. Never call on the Qt thread.
    """
    with _OWNED_LOCK:
        owner = _OWNED.get(process)
    if owner is None:
        raise OSError("Process is not owned or was already released")
    owner.retire(process, time.monotonic() + timeout)
    release_owned(process)


def owned_resources_released(process: subprocess.Popen[Any]) -> bool:
    """Whether optional native resources retired after the owner's drain.

    Some native cleanup failures retain a durable recovery intent rather
    than raising inside a watchdog/finalizer. Such output cannot be published.
    """
    resources = getattr(process, "_owned_resources", None)
    return getattr(resources, "retired", True) is True


def iter_bounded_lines(stream: IO[str], *, max_chars: int) -> Iterator[tuple[str, bool]]:
    """Yield bounded tails of physical lines, with an explicit truncation flag.

    A tool can emit indefinitely without a newline. Slicing after iteration
    is too late: TextIO has already allocated the complete line. Keep at
    most max_chars here; never treat a truncated tail as a protocol record.
    Ownership, cancellation and deadlines remain with the stream's caller.
    """
    if type(max_chars) is not int or max_chars <= 0:
        raise ValueError("Line limit must be a positive integer")
    tail = ""
    truncated = False
    while chunk := stream.readline(min(max_chars, 64 * 1024)):
        combined = tail + chunk
        if len(combined) > max_chars:
            tail = combined[-max_chars:]
            truncated = True
        else:
            tail = combined
        if chunk.endswith("\n"):
            yield tail, truncated
            tail, truncated = "", False
    if tail:
        yield tail, truncated


class OutputLimitError(OSError):
    """A captured tool exceeded its explicit stdout or stderr byte budget."""


def _windows_pipe_peeker() -> Callable[[int], int]:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.PeekNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
    kernel.PeekNamedPipe.restype = wintypes.BOOL

    def available(descriptor: int) -> int:
        count = wintypes.DWORD()
        if not kernel.PeekNamedPipe(msvcrt.get_osfhandle(descriptor), None, 0, None, ctypes.byref(count), None):
            error = ctypes.get_last_error()
            if error in {109, 232}:
                return -1
            raise ctypes.WinError(error)
        return count.value

    return available


class PipeReader:
    """One owned binary pipe, with a nonblocking bounded read and explicit EOF."""

    def __init__(self, stream: IO[bytes]) -> None:
        self.stream = stream
        self._descriptor = stream.fileno()
        self._peek = _windows_pipe_peeker() if sys.platform == "win32" else None
        if self._peek is None:
            os.set_blocking(self._descriptor, False)

    def read(self, limit: int) -> bytes | None:
        if not 0 < limit <= 64 * 1024:
            raise ValueError("Pipe read size is outside its byte budget")
        if self.stream.closed:
            return b""
        if self._peek is not None:
            available = self._peek(self._descriptor)
            if available < 0:
                return b""
            if not available:
                return None
            limit = min(limit, available)
        try:
            return os.read(self._descriptor, limit)
        except BlockingIOError:
            return None

    def close(self) -> None:
        self.stream.close()


def stderr_pipe_descriptor() -> int:
    """Duplicate only the inherited stderr pipe, including a windowed frozen app."""
    if sys.platform != "win32":
        descriptor = os.dup(2)
        try:
            if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
                raise OSError("Player stderr must be an inherited pipe")
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes, kernel.GetStdHandle.restype = [wintypes.DWORD], wintypes.HANDLE
    kernel.GetFileType.argtypes, kernel.GetFileType.restype = [wintypes.HANDLE], wintypes.DWORD
    kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], wintypes.HANDLE
    kernel.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.DuplicateHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    handle = kernel.GetStdHandle(wintypes.DWORD(-12))
    if kernel.GetFileType(handle) != 3:
        raise OSError("Player stderr must be an inherited pipe")
    duplicate, current = wintypes.HANDLE(), kernel.GetCurrentProcess()
    if not kernel.DuplicateHandle(current, handle, current, ctypes.byref(duplicate), 0, False, 2):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(int(duplicate.value or 0), os.O_WRONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(duplicate)
        raise


def set_windows_stderr_pipe_nonblocking(descriptor: int) -> None:
    """Set byte-pipe mode on captured stderr without querying read attributes."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    set_state = kernel.SetNamedPipeHandleState
    set_state.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
                          ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
    set_state.restype = wintypes.BOOL
    mode = wintypes.DWORD(1)  # PIPE_READMODE_BYTE | PIPE_NOWAIT
    if not set_state(msvcrt.get_osfhandle(descriptor), ctypes.byref(mode), None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def capture_bounded(
    process: subprocess.Popen[bytes], *, stdout_limit: int, stderr_limit: int,
    timeout: float, cancelled: Callable[[], bool] | None = None,
) -> tuple[bytes, bytes]:
    """Drain both binary pipes with bounded memory and no reader threads.

    This is their sole reader: do not call communicate/read concurrently.
    The caller still owns cancellation/kill/reap/release on every failure.
    Closing these private read ends never waits for another reader's lock.
    """
    stopped = cancelled or (lambda: False)
    buffers = [bytearray(), bytearray()]
    streams = (process.stdout, process.stderr)
    readers: dict[int, tuple[int, int]] = {}
    selector: selectors.BaseSelector | None = None
    peek: Callable[[int], int] | None = None
    try:
        if any(type(value) is not int or value < 0 for value in (stdout_limit, stderr_limit)):
            raise ValueError("Output byte limits must be nonnegative integers")
        if not math.isfinite(timeout) or timeout <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        if any(stream is None for stream in streams):
            raise ValueError("Both binary output pipes must be captured")
        deadline = time.monotonic() + timeout
        if sys.platform != "win32":
            selector = selectors.DefaultSelector()
        if sys.platform == "win32":
            peek = _windows_pipe_peeker()
        for index, (stream, limit) in enumerate(zip(streams, (stdout_limit, stderr_limit), strict=True)):
            assert stream is not None
            descriptor = stream.fileno()
            readers[descriptor] = (index, limit)
            if selector is not None:
                os.set_blocking(descriptor, False)
                selector.register(descriptor, selectors.EVENT_READ)
        while readers or process.poll() is None:
            if stopped():
                raise InterruptedError("Tool output capture cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            if selector is not None and readers:
                ready = [(key.fd, 64 * 1024) for key, _ in selector.select(min(0.05, remaining))]
            elif peek is not None:
                ready = [(descriptor, peek(descriptor)) for descriptor in readers]
            else:
                ready = []
            progressed = False
            for descriptor, available_bytes in ready:
                if not available_bytes:
                    continue
                index, limit = readers[descriptor]
                # Read at most the first excess byte, never an unbounded chunk.
                amount = min(64 * 1024, limit - len(buffers[index]) + 1)
                try:
                    data = b"" if available_bytes < 0 else os.read(descriptor, min(amount, available_bytes))
                except BlockingIOError:
                    continue
                progressed = True
                if not data:
                    if selector is not None:
                        selector.unregister(descriptor)
                    del readers[descriptor]
                    continue
                if len(buffers[index]) + len(data) > limit:
                    name = "stdout" if index == 0 else "stderr"
                    raise OutputLimitError(f"Tool {name} exceeds {limit} bytes")
                buffers[index].extend(data)
            if not progressed and (selector is None or not readers):
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        if stopped():
            raise InterruptedError("Tool output capture cancelled")
        return bytes(buffers[0]), bytes(buffers[1])
    finally:
        if selector is not None:
            selector.close()
        for stream in streams:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    log.debug("Не удалось закрыть вывод дочернего процесса", exc_info=True)


def run_owned(
    arguments: list[str], *, timeout: float,
    cancelled: Callable[[], bool] | None = None, **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """Capture one tool, polling cancellation; release only after reap.

    For blocking callers in a worker thread. The process tree belongs to
    this call, including descendants whose leader has already exited.
    """
    stopped = cancelled or (lambda: False)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Tool timeout must be finite and positive")
    if stopped():
        raise InterruptedError("Tool cancelled before launch")
    process = popen_owned(
        arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, **kwargs,
    )
    deadline = time.monotonic() + timeout
    completed = False
    try:
        while True:
            if stopped():
                raise InterruptedError("Tool cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(arguments, timeout)
            try:
                stdout, stderr = process.communicate(timeout=min(0.1, remaining))
            except subprocess.TimeoutExpired:
                continue
            completed = True
            if stopped():
                raise InterruptedError("Tool cancelled")
            return subprocess.CompletedProcess(arguments, process.returncode, stdout, stderr)
    finally:
        try:
            if not completed:
                try:
                    stop_tree(process)
                finally:
                    # Killing the owned tree does not reap its direct child.
                    # A retained exception traceback can keep Popen alive, so
                    # neither garbage collection nor its destructor is an ACK.
                    process.wait(timeout=2.0)
        finally:
            try:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError as exc:
                            log.debug("Не удалось закрыть поток дочернего процесса: %s", exc)
            finally:
                release_owned(process)


class ProcessSampler:
    """Дельты только своего дерева; PID без времени рождения не является идентичностью."""

    def __init__(self, root_pid: int | None = None) -> None:
        self._root_pid = os.getpid() if root_pid is None else root_pid
        self._previous: dict[tuple[int, float], tuple[float, int | None]] = {}
        self._last_at: float | None = None

    def reset(self) -> None:
        self._previous.clear()
        self._last_at = None

    def sample(self, now: float | None = None) -> dict[str, Any]:
        began = time.perf_counter()
        moment = time.monotonic() if now is None else now
        elapsed = moment - self._last_at if self._last_at is not None else None
        gap = elapsed is not None and (not math.isfinite(elapsed) or elapsed <= 0
                                      or elapsed > RESOURCE_GAP_SECONDS)
        previous = {} if gap else self._previous
        current: dict[tuple[int, float], tuple[float, int | None]] = {}
        rows: list[dict[str, Any]] = []
        tree_unavailable = False
        try:
            root = psutil.Process(self._root_pid)
            try:
                candidates = [root, *root.children(recursive=True)]
            except psutil.Error:
                candidates = [root]
                tree_unavailable = True
        except psutil.Error:
            candidates = []
            tree_unavailable = True
        truncated = tree_unavailable or len(candidates) > MAX_RESOURCE_PROCESSES
        seen: set[int] = set()
        for process in candidates[:MAX_RESOURCE_PROCESSES]:
            if process.pid in seen:
                continue
            seen.add(process.pid)
            row: dict[str, Any] = {
                "pid": process.pid, "create_time": None, "name": "",
                "cpu_percent": None, "rss_bytes": None, "threads": None,
                "fds": None, "handles": None, "io_bytes": None,
                "io_bytes_per_second": None, "status": "unavailable",
            }
            try:
                if not process.is_running():
                    raise psutil.NoSuchProcess(process.pid)
                with process.oneshot():
                    created = float(process.create_time())
                    row["create_time"] = created
                    row["name"] = process.name()[:64]
                    cpu = process.cpu_times()
                    seconds = float(cpu.user + cpu.system)
                    row["rss_bytes"] = max(0, int(process.memory_info().rss))
                    row["threads"] = max(0, int(process.num_threads()))
                    descriptor = "handles" if sys.platform == "win32" else "fds"
                    reader = process.num_handles if sys.platform == "win32" else process.num_fds
                    row[descriptor] = max(0, int(reader()))
                if not math.isfinite(created) or not math.isfinite(seconds):
                    raise ValueError("nonfinite process counters")
                total_io = io_bytes(process.pid)
                if not process.is_running():
                    raise psutil.NoSuchProcess(process.pid)
                row["io_bytes"] = total_io
                identity = (process.pid, created)
                before = previous.get(identity)
                if before is not None and elapsed is not None and elapsed > 0:
                    if seconds >= before[0]:
                        # 100% — одно полностью занятое ядро, не вся машина.
                        row["cpu_percent"] = round((seconds - before[0]) / elapsed * 100, 3)
                    if total_io is not None and before[1] is not None and total_io >= before[1]:
                        row["io_bytes_per_second"] = round((total_io - before[1]) / elapsed, 1)
                current[identity] = (seconds, total_io)
                row["status"] = "ok"
            except (psutil.Error, OSError, ValueError):
                for key in row:
                    if key == "name":
                        row[key] = ""
                    elif key not in {"pid", "status"}:
                        row[key] = None
            rows.append(row)
        if not candidates:
            rows.append({"pid": self._root_pid, "status": "unavailable"})
        self._previous = current
        self._last_at = moment if math.isfinite(moment) else None
        return {
            "sampled_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "elapsed_seconds": elapsed if elapsed is None or math.isfinite(elapsed) else None,
            "gap_reset": gap, "processes": rows, "truncated": truncated,
            "tree_unavailable": tree_unavailable,
            "sample_duration_ms": round((time.perf_counter() - began) * 1000, 3),
        }


def process_alive(pid: int) -> bool:
    """Сомнение означает «жив»: уборка не должна трогать чужой writer."""
    if pid <= 0:
        return False
    if pid > 0x7FFFFFFF:
        return True
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID отсутствует
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def quiet_kwargs(*, low_priority: bool = False, utf8: bool = False) -> dict[str, Any]:
    """Ключи ``subprocess.run`` и ``Popen`` для дочернего процесса без окна.

    ``low_priority`` — пониженный приоритет: FFmpeg на всех ядрах иначе
    душит интерфейс. ``utf8`` — просить ребёнка на Python писать UTF-8:
    Windows живёт в кодовой странице времён MS-DOS, и названия роликов на
    русском доезжали бы мусором.

    На чужой системе ключей нет вовсе: её ``Popen`` отвергает Windows-флаги
    как неизвестные.
    """
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW
        if low_priority:
            flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
        kwargs["creationflags"] = flags
    else:
        # Совместимость обычных Popen: живой лидер имеет свою группу.
        # Для владения после смерти лидера нужен popen_owned, а не один SID.
        kwargs["start_new_session"] = True
    if utf8:
        kwargs["env"] = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return kwargs


def stop_tree(process: subprocess.Popen[Any]) -> None:
    """Снять процесс вместе с детьми.

    Владение от popen_owned сохраняется после смерти лидера: native Job
    либо наследуемая метка с pidfd. Обычный Popen использует прежний
    ограниченный путь только при живом лидере; старый PID не даёт права
    снимать другую группу или искать заново назначенных ему потомков.
    """
    with _OWNED_LOCK:
        owner = _OWNED.get(process)
    if owner is not None:
        owner.stop()
        return
    if process.poll() is not None:
        return
    if sys.platform == "win32":
        taskkill = Path(os.environ.get("SYSTEMROOT", "C:\\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run(
                [str(taskkill), "/T", "/F", "/PID", str(process.pid)],
                capture_output=True,
                timeout=10,
                check=False,
                **quiet_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            log.debug("Дерево процесса %s снять не вышло: %s", process.pid, error)
        if process.poll() is None:
            process.kill()
        return
    _stop_group(process)


def _stop_group(process: subprocess.Popen[Any]) -> None:
    """Снять группу процессов ребёнка — его и внуков.

    Группа своя, только если ребёнок запущен с ключами `quiet_kwargs`
    (`start_new_session`). Иначе он в нашей группе, и снять её значило бы
    снять само приложение: тогда снимаем только его.
    """
    if sys.platform == "win32":
        return
    try:
        group = os.getpgid(process.pid)
        if group == os.getpgid(0):
            process.kill()
            return
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError as error:
        log.debug("Группу процесса %s снять не вышло: %s", process.pid, error)
        if process.poll() is None:
            process.kill()


# Переменные, которые приложение ставит себе само (`services/graphics`):
# программная отрисовка у нас — не повод рисовать так же файловому
# менеджеру или проигрывателю на Qt, которым мы отдаём файл.
_OWN_VARIABLES = ("QT_QUICK_BACKEND",)


def foreign_env() -> dict[str, str] | None:
    """Окружение для чужой программы: без того, что приложение ставило себе.

    Собранное PyInstaller приложение под Linux направляет LD_LIBRARY_PATH на
    свои библиотеки, а прежнее значение прячет в LD_LIBRARY_PATH_ORIG.
    Файловый менеджер или браузер, получив наш Qt вместо своего, падает или
    рисуется криво. ``None`` — менять нечего: Windows библиотеки так не
    ищет, а из исходников LD_LIBRARY_PATH принадлежит самому человеку.
    """
    if sys.platform == "win32":
        return None
    frozen = bool(getattr(sys, "frozen", False))
    own = [name for name in _OWN_VARIABLES if name in os.environ]
    if not frozen and not own:
        return None
    env = dict(os.environ)
    for name in own:
        env.pop(name)
    if frozen:
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is None:
            env.pop("LD_LIBRARY_PATH", None)
        else:
            env["LD_LIBRARY_PATH"] = original
        _drop_bundle_paths(env)
    return env


def _drop_bundle_paths(env: dict[str, str]) -> None:
    """Убрать из окружения пути внутрь нашей сборки.

    Хук PySide6 у PyInstaller направляет `QT_PLUGIN_PATH` и `QML2_IMPORT_PATH`
    на наши плагины Qt. `xdg-open` на KDE зовёт Qt-программу (`kde-open`,
    `kioclient`), та грузит наши плагины другой версии Qt и молча падает —
    «Открыть папку журналов» на SteamOS не делала ничего. Убираются только
    куски, указывающие внутрь сборки; остальное значение остаётся.
    """
    bundle = getattr(sys, "_MEIPASS", "")
    if not bundle:
        return
    root = Path(bundle)
    for name, value in list(env.items()):
        parts = value.split(os.pathsep)
        kept = [part for part in parts if not (part and Path(part).is_relative_to(root))]
        if len(kept) == len(parts):
            continue
        if any(kept):
            env[name] = os.pathsep.join(kept)
        else:
            env.pop(name)


def launch_detached(args: list[str], *, pass_fds: tuple[int, ...] = ()) -> None:
    """Запустить чужую программу и не ждать её.

    Открыть файл или папку — дело системы, а не приложения: ждать, пока
    обработчик доработает, интерфейсу незачем. ``OSError`` — программы нет.
    """
    kwargs = quiet_kwargs()
    if pass_fds:
        kwargs["pass_fds"] = pass_fds
    subprocess.Popen(
        args,
        env=foreign_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )


def _windows_process_ticks(handle: int) -> tuple[int, int]:
    import ctypes
    from ctypes import wintypes

    started, unused, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    get_times = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessTimes
    get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    get_times.restype = wintypes.BOOL
    if not get_times(handle, ctypes.byref(started), ctypes.byref(unused),
                     ctypes.byref(unused), ctypes.byref(user)):
        raise ctypes.WinError(ctypes.get_last_error())
    return ((started.dwHighDateTime << 32) | started.dwLowDateTime,
            (user.dwHighDateTime << 32) | user.dwLowDateTime)


def windows_user_cpu_exceeded(process: subprocess.Popen[Any], seconds: int) -> bool:
    """Check final user CPU on the retained handle between periodic Job checks."""
    if sys.platform != "win32":
        return False
    handle = getattr(process, "_handle", None)
    if handle is None:
        raise OSError("Native process identity unavailable")
    _, user = _windows_process_ticks(int(handle))
    return user > seconds * 10_000_000


def age_ms() -> int:
    """Сколько прошло от запуска процесса до этой секунды, в миллисекундах.

    Мера того, что человек ждёт до первой строки в журнале: распаковка
    упаковщика, загрузка Python и библиотек Qt. Своих окон в это время нет
    вовсе, и без числа спорить о «долго открывается» нечем.

    Не Windows — ноль: считать нечем, а гадать незачем.
    """
    if sys.platform != "win32":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        current_process = ctypes.windll.kernel32.GetCurrentProcess
        current_process.restype = wintypes.HANDLE
        ticks, _user = _windows_process_ticks(current_process())
        began = ticks / 10_000_000 - 11_644_473_600
        return max(0, int((time.time() - began) * 1000))
    except Exception as error:
        # Молчать нельзя: иначе отказ Windows не отличить от «мы не на
        # Windows», и число в журнале будет враньём без объяснения.
        log.debug("Возраст процесса узнать не удалось: %s", error)
        return 0


def io_bytes(pid: int) -> int | None:
    """Сколько байт процесс прочитал и записал за жизнь; ``None`` — не узнать.

    По этому счётчику сторож отличает долгую молчаливую работу — перенос
    индекса mp4 в начало многогигабайтного файла на медленном диске — от
    зависания: у процесса, застрявшего на отвалившемся сетевом диске, он
    стоит. Сравниваются только два значения одного процесса подряд.
    """
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _IoCounters(ctypes.Structure):
                _fields_ = [
                    (name, ctypes.c_ulonglong)
                    for name in (
                        "read_operations", "write_operations", "other_operations",
                        "read_bytes", "write_bytes", "other_bytes",
                    )
                ]

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = wintypes.HANDLE
            # PROCESS_QUERY_LIMITED_INFORMATION: своему дочернему процессу
            # этого права хватает всегда.
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return None
            try:
                counters = _IoCounters()
                if not kernel32.GetProcessIoCounters(handle, ctypes.byref(counters)):
                    return None
                return int(counters.read_bytes + counters.write_bytes)
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError) as error:
            log.debug("Счётчик ввода-вывода процесса недоступен: %s", error)
            return None
    try:
        text = Path(f"/proc/{int(pid)}/io").read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    fields = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
    try:
        return int(fields["rchar"]) + int(fields["wchar"])
    except (KeyError, ValueError):
        return None
