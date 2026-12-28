"""跨平台进程内存水位冷读闸门（ColdReadGate）与单线程后台回填池（BackfillWorkerPool）。

纯 Python 3.12 标准库实现，提供进程内存水位保护与后台流控：
- get_process_memory_bytes(): Windows ctypes GetProcessMemoryInfo、Linux /proc/self/statm、macOS resource.getrusage
- ColdReadGate: 单并发串行泵 + foreground 优先插队于 background + 内存水位 >= 2/3 拒绝冷读 + 排队上限 64
- BackfillWorkerPool: 单一懒启动后台 threading.Thread、队列上限 32、2000 行流控切片 time.sleep(0) 让出 GIL、空闲 20 秒自动回收、支持 shutdown()
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Literal, TypeVar

from ..contracts import (
    COLD_READ_HIGH_WATER,
    COLD_READ_MAX_WAITING,
    COLD_READ_MEM_LIMIT_BYTES,
    FOLD_WORKER_CHUNK_LINES,
    FOLD_WORKER_IDLE_SECONDS,
    FOLD_WORKER_MAX_QUEUE,
)

T = TypeVar("T")
ColdReadPriority = Literal["foreground", "background"]


# ---------------------------------------------------------------------------
# 跨平台进程常驻内存读取（零外部依赖）
# ---------------------------------------------------------------------------


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_process_memory_bytes() -> int:
    """获取当前进程常驻工作集内存字节数（失败时 fail-open 返回 0）。"""
    try:
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            handle = kernel32.GetCurrentProcess()
            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            get_mem_info = getattr(kernel32, "K32GetProcessMemoryInfo", None)
            if get_mem_info is None:
                psapi = ctypes.windll.psapi
                get_mem_info = psapi.GetProcessMemoryInfo
            get_mem_info.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(_ProcessMemoryCounters),
                ctypes.c_uint32,
            ]
            get_mem_info.restype = ctypes.c_int
            ok = get_mem_info(handle, ctypes.byref(counters), counters.cb)
            if ok:
                return int(counters.WorkingSetSize)
            return 0

        if sys.platform.startswith("linux"):
            try:
                with open("/proc/self/statm", "r", encoding="ascii") as fh:
                    parts = fh.read().split()
                if len(parts) >= 2:
                    rss_pages = int(parts[1])
                    page_size = os.sysconf("SC_PAGE_SIZE")
                    return max(0, rss_pages * page_size)
            except OSError:
                pass
            import resource

            return max(0, int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024)

        if sys.platform == "darwin":
            import resource

            # macOS 下 ru_maxrss 单位本身为字节
            return max(0, int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))

        import resource

        return max(0, int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024)
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# 内存水位冷读闸门（ColdReadGate）
# ---------------------------------------------------------------------------


@dataclass
class _ColdReadWaiter:
    priority: ColdReadPriority
    event: threading.Event = field(default_factory=threading.Event)


class ColdReadGate:
    """单并发串行冷读闸门：前台优先插队、内存高水位（>= 2/3）拒绝、等待上限 64。"""

    def __init__(
        self,
        mem_reader: Callable[[], int | tuple[int, int]] | None = None,
        mem_limit_bytes: int = COLD_READ_MEM_LIMIT_BYTES,
        high_water: float = COLD_READ_HIGH_WATER,
        max_waiting: int = COLD_READ_MAX_WAITING,
    ) -> None:
        self._mem_reader = mem_reader
        self._mem_limit_bytes = max(1, int(mem_limit_bytes))
        self._high_water = float(high_water)
        self._max_waiting = max(1, int(max_waiting))
        self._lock = threading.Lock()
        self._running = False
        self._waiting: list[_ColdReadWaiter] = []
        self._rejected_high_water = 0
        self._rejected_queue_full = 0

    def _read_usage(self) -> tuple[int, int]:
        try:
            if self._mem_reader is None:
                return (get_process_memory_bytes(), self._mem_limit_bytes)
            reading = self._mem_reader()
            if isinstance(reading, tuple) and len(reading) == 2:
                return (int(reading[0]), int(reading[1]))
            return (int(reading), self._mem_limit_bytes)
        except Exception:
            return (0, self._mem_limit_bytes)

    def is_memory_clear(self) -> bool:
        """检查当前进程内存是否低于高水位（严格小于 limit * high_water）。"""
        used, limit = self._read_usage()
        if limit <= 0 or used < 0:
            return True
        return used < (limit * self._high_water)

    @property
    def waiting_count(self) -> int:
        with self._lock:
            return len(self._waiting)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def stats(self) -> dict[str, Any]:
        used, limit = self._read_usage()
        with self._lock:
            waiting = len(self._waiting)
            running = self._running
            rej_hw = self._rejected_high_water
            rej_qf = self._rejected_queue_full
        return {
            "running": running,
            "waiting": waiting,
            "usedBytes": used,
            "limitBytes": limit,
            "highWater": self._high_water,
            "rejectedHighWater": rej_hw,
            "rejectedQueueFull": rej_qf,
        }

    def _release_slot(self) -> None:
        with self._lock:
            if not self._waiting:
                self._running = False
                return
            # 前台任务优先插队
            pick_idx = 0
            for idx, waiter in enumerate(self._waiting):
                if waiter.priority == "foreground":
                    pick_idx = idx
                    break
            next_waiter = self._waiting.pop(pick_idx)
            # 保持 _running = True，将槽位原子移交给被唤醒的线程
            next_waiter.event.set()

    def admit(
        self,
        read_fn: Callable[[], T],
        priority: ColdReadPriority = "foreground",
    ) -> T | None:
        """申请执行一次冷读操作。

        - 若等待队列已满（>= max_waiting）直接返回 None；
        - 若轮到执行时进程内存 >= limit * high_water 直接拒绝并返回 None；
        - 保证同一时刻最多 1 个冷读任务在执行，且 foreground 优先于 background。
        """
        waiter: _ColdReadWaiter | None = None
        with self._lock:
            if not self._running:
                self._running = True
            else:
                if len(self._waiting) >= self._max_waiting:
                    self._rejected_queue_full += 1
                    return None
                waiter = _ColdReadWaiter(priority=priority)
                self._waiting.append(waiter)

        if waiter is not None:
            waiter.event.wait()

        try:
            if not self.is_memory_clear():
                with self._lock:
                    self._rejected_high_water += 1
                return None
            return read_fn()
        finally:
            self._release_slot()


# ---------------------------------------------------------------------------
# 分块流式读取辅助（2,000 行切片 + time.sleep(0) 让出 GIL）
# ---------------------------------------------------------------------------


def iter_lines_chunked(
    binary_stream: Any,
    chunk_lines: int = FOLD_WORKER_CHUNK_LINES,
    yield_gil: bool = True,
) -> Iterator[bytes]:
    """按 chunk_lines 行流式迭代二进制文件行，每片结束调用 time.sleep(0) 让出 GIL。"""
    step = max(1, int(chunk_lines))
    count = 0
    while True:
        raw_line = binary_stream.readline()
        if not raw_line:
            break
        yield raw_line
        count += 1
        if yield_gil and (count % step == 0):
            time.sleep(0)


# ---------------------------------------------------------------------------
# 单一懒启动后台回填线程池（BackfillWorkerPool）
# ---------------------------------------------------------------------------


@dataclass
class _BackfillTask:
    key: str | None
    fn: Callable[[], Any]
    future: Future[Any]


class BackfillWorkerPool:
    """单一懒启动后台回填线程：队列上限 32、空闲 20s 自动退出回收、支持 shutdown()。"""

    def __init__(
        self,
        max_queue: int = FOLD_WORKER_MAX_QUEUE,
        idle_seconds: float = FOLD_WORKER_IDLE_SECONDS,
        chunk_lines: int = FOLD_WORKER_CHUNK_LINES,
    ) -> None:
        self._max_queue = max(1, int(max_queue))
        self._idle_seconds = float(idle_seconds)
        self.chunk_lines = max(1, int(chunk_lines))

        self._cond = threading.Condition()
        self._queue: deque[_BackfillTask] = deque()
        self._pending_by_key: dict[str, Future[Any]] = {}
        self._active_key: str | None = None
        self._active = False
        self._thread: threading.Thread | None = None
        self._shutdown = False

    def is_thread_alive(self) -> bool:
        with self._cond:
            return self._thread is not None and self._thread.is_alive()

    def is_active(self) -> bool:
        with self._cond:
            return self._active or bool(self._queue)

    @property
    def pending_count(self) -> int:
        with self._cond:
            return len(self._queue)

    def submit(
        self,
        fn: Callable[[], T],
        key: str | None = None,
    ) -> Future[T] | None:
        """提交后台回填任务；队列满或已关闭返回 None；相同 key 已在队列中则复用其 Future。"""
        with self._cond:
            if self._shutdown:
                return None
            if key is not None:
                existing = self._pending_by_key.get(key)
                if existing is not None:
                    return existing
            if len(self._queue) >= self._max_queue:
                return None

            fut: Future[Any] = Future()
            task = _BackfillTask(key=key, fn=fn, future=fut)
            self._queue.append(task)
            if key is not None:
                self._pending_by_key[key] = fut

            if self._thread is None or not self._thread.is_alive():
                t = threading.Thread(
                    target=self._worker_loop,
                    name="agy-usage-backfill",
                    daemon=True,
                )
                self._thread = t
                t.start()
            self._cond.notify()
            return fut

    def _worker_loop(self) -> None:
        while True:
            task: _BackfillTask | None = None
            with self._cond:
                if not self._queue and not self._shutdown:
                    if self._idle_seconds >= 0:
                        self._cond.wait(timeout=self._idle_seconds)
                    else:
                        self._cond.wait()
                if self._shutdown:
                    if self._thread is threading.current_thread():
                        self._thread = None
                    self._active = False
                    self._active_key = None
                    return
                if not self._queue:
                    # 空闲超时自动回收工作线程
                    if self._thread is threading.current_thread():
                        self._thread = None
                    self._active = False
                    self._active_key = None
                    return
                task = self._queue.popleft()
                if task.key is not None:
                    self._pending_by_key.pop(task.key, None)
                self._active = True
                self._active_key = task.key

            if task is not None:
                if task.future.set_running_or_notify_cancel():
                    try:
                        res = task.fn()
                    except Exception as exc:
                        task.future.set_exception(exc)
                    else:
                        task.future.set_result(res)
                # 任务之间主动让出 GIL，确保前台 RPC 低延迟
                time.sleep(0)
                with self._cond:
                    self._active = False
                    self._active_key = None

    def shutdown(self, wait: bool = True, timeout: float = 5.0) -> None:
        """优雅关闭后台线程并取消队列中尚未执行的任务。"""
        thread_to_join: threading.Thread | None = None
        cancelled: list[Future[Any]] = []
        with self._cond:
            self._shutdown = True
            while self._queue:
                t = self._queue.popleft()
                cancelled.append(t.future)
            self._pending_by_key.clear()
            thread_to_join = self._thread
            self._cond.notify_all()

        for fut in cancelled:
            fut.cancel()

        if wait and thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=timeout)
            with self._cond:
                if self._thread is thread_to_join and not thread_to_join.is_alive():
                    self._thread = None
