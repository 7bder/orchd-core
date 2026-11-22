"""orchd/lockfile.py — 统一排他文件锁原语（ExclusiveFileLock）。

提供进程级可重入的排他文件锁原语，封装跨平台 flock（POSIX）/ msvcrt（Windows）
差异，并内嵌「同进程 depth 登记」语义：同一进程（含不同实例）重复 acquire 同一锁
返回成功（depth+1），所有实例 release 到 0 才真正释放 flock；跨进程仍互斥。

设计要点：
- flock 为唯一互斥权威：acquire 成功 ⇔ 本进程真持锁，无 check-then-act 窗口。
  flock 由内核托管：fd 关闭（进程退出/崩溃）时内核自动释放，不会遗留僵死锁。
  仅覆盖本地文件系统；共享盘（NFS / SMB）不在当前支持范围，不宣称任何降级能力。
- _depth_registry 是路径级全局表：path -> (fd, total_depth)。
  每个实例维护 self._depth（本实例引用计数），total_depth 是所有实例之和。
  跨实例 acquire 共享同一 fd，跨实例 release 到 total_depth=0 才真正释放。

公平队列（task-lock-fair-queue）：
- 阻塞获取走 FIFO 票据队列：每个等待者取一张递增 seq 票据（ticket），按 seq 轮转，
  保证同进程内多线程争用下的先到先服务，不出现后到者抢先（starvation）。
- 退避：首轮 50ms（= ``lockfile.poll_interval_s``），之后指数退避 + 抖动，上限
  ``_BACKOFF_CAP_S``，避免惊群与忙等。
- 陈旧票据回收（stale ticket reclaim）：每轮刷新本票据 last_progress；若队首票据的
  last_progress 老旧超过 ``_TICKET_STALE_S``（其持有线程已死、不再刷新），则回收该
  陈旧票据、推进队列——覆盖「持锁线程崩溃、内核释放 flock 但队列残留死票据」导致的
  后续等待者永久阻塞（deadlock）场景。仅回收死票据，存活但慢的等待者不被误剔除。
- 超时来自 policy：``lockfile.default_timeout_s``；超时抛 E012，且详情携带
  ``position``（排队位次，1=队首）、``held_by``（当前持有者）、``queue_len``、
  ``ticket``、``waited_s``（本票据已等待秒数），便于调用方/监护人定位。
- Windows 共享冲突（task-lock-fair-queue）：他进程持锁期间，``os.open`` 该 ``.lock``
  文件可能抛 ``PermissionError``（EACCES/WinError 32），这是**瞬时忙态**而非硬错误。
  阻塞路径把 open 推迟进公平队列循环、按同一退避节奏重试；非阻塞路径归为 E012。
  不做此处理时，双进程争用会以「worker 崩溃 + 计数丢失」形式偶发失败。

依赖方向：lockfile.py → errors.py（不导入 ledger / spec / onboard）。
"""

from __future__ import annotations

import errno
import os
import random
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchd import policy
from orchd.errors import ErrorCode, OrchdError

#: 阻塞获取时的轮询间隔默认值（真源 = ``orchd.policy`` 的 ``lockfile.poll_interval_s``）。
#: 同时作为公平队列退避的基数（50ms）。
_POLL_INTERVAL_S = policy.value("lockfile.poll_interval_s")
#: 指数退避上限（秒）：退避不超过 1.0s，避免长尾等待。
_BACKOFF_CAP_S = 1.0
#: 陈旧票据阈值（秒）：队首票据 last_progress 老旧超过该值即视为持有线程已死，
#: 回收并推进队列。取 5s —— 远小于默认超时（10s），保证死票据在超时前被回收，
#: 又不误伤存活但慢的等待者（存活者每轮刷新 last_progress）。
_TICKET_STALE_S = 5.0


def _retry_after_s() -> float:
    """E012 退避建议（秒）：真源 ``policy.value("lockfile.retry_after_s")``。

    单一取值点：错误详情、hint 文本与幂等自动重试的等待间隔都用它，
    避免三处各写一个字面量。
    """
    try:
        return float(policy.value("lockfile.retry_after_s"))
    except Exception:  # noqa: BLE001 - 策略不可读时退回保守值，不阻断回收/写路径
        return 5.0

# 进程级 depth 登记：路径 → (fd, total_depth)。
# 同一进程内所有 ExclusiveFileLock 实例共享，保证跨实例重入语义与释放安全。
# total_depth 是路径级总引用计数，实例各自维护 self._depth（本实例引用数）。
# B6（task-gate-cleanup-batch）：登记表读写经 _REGISTRY_LOCK 串行——多线程同
# 进程并发 acquire/release 时 depth 计数不错乱、fd 不泄漏/双 close。
_depth_registry: dict[str, tuple[int, int]] = {}
_REGISTRY_LOCK = threading.Lock()

# 进程级公平队列登记表：路径 → _WaitQueue。仅序列化同进程内多线程争用顺序，
# 跨进程互斥仍由底层 flock 保证（OS 层 first-come-first-served）。
_wait_queues: dict[str, "_WaitQueue"] = {}
_WAITQ_LOCK = threading.Lock()


@dataclass(eq=False)
class _Ticket:
    """公平队列票据：单调递增 seq + 入队/最近活跃时间戳。

    ``eq=False`` → 按对象身份比较（代码中统一用 ``is`` 判等），同时使票据可哈希，
    便于测试用 ``set`` 断言回收集合。
    """

    seq: int
    enqueued_at: float
    last_progress: float


class _WaitQueue:
    """单锁路径的 FIFO 等待队列（同进程内多线程争用串行化）。

    公平语义由 seq 单调递增保证：先 enqueue 者 seq 小、先到队首。仅做顺序仲裁，
    不直接参与 flock 互斥（跨进程互斥由底层 flock 承担）。线程安全。
    """

    def __init__(self) -> None:
        self._seq = 0
        self._deque: deque[_Ticket] = deque()
        self._lock = threading.Lock()

    def enqueue(self, now: float) -> _Ticket:
        with self._lock:
            self._seq += 1
            ticket = _Ticket(self._seq, now, now)
            self._deque.append(ticket)
            return ticket

    def position(self, ticket: _Ticket) -> int | None:
        """返回票据在队列中的位次（1=队首）；已不在队列返回 None。"""
        with self._lock:
            for i, t in enumerate(self._deque):
                if t is ticket:
                    return i + 1
            return None

    def size(self) -> int:
        with self._lock:
            return len(self._deque)

    def is_front(self, ticket: _Ticket) -> bool:
        with self._lock:
            return bool(self._deque) and self._deque[0] is ticket

    def remove(self, ticket: _Ticket) -> None:
        with self._lock:
            try:
                self._deque.remove(ticket)
            except ValueError:
                pass

    def touch(self, ticket: _Ticket, now: float) -> None:
        """刷新本票据的最近活跃时间（存活信号）。"""
        with self._lock:
            ticket.last_progress = now

    def reclaim_stale(self, now: float, stale_s: float, skip: _Ticket) -> list[_Ticket]:
        """从队首回收陈旧（持有线程已死）票据，推进队列。

        仅剔除队首且 last_progress 老旧超过 ``stale_s`` 的票据，且跳过 ``skip``
        （本调用方自身票据，绝不自删）。存活但慢的等待者持续刷新 last_progress，
        不会被误剔除。返回被回收的票据列表。
        """
        removed: list[_Ticket] = []
        with self._lock:
            while self._deque:
                head = self._deque[0]
                if head is skip:
                    break
                if (now - head.last_progress) > stale_s:
                    self._deque.popleft()
                    removed.append(head)
                else:
                    break
        return removed


def _flock_op(fd: int, op: str) -> None:
    """跨平台 flock 操作单点（收敛 msvcrt/fcntl 重复分支）。

    op:
      - "lock_nb": 非阻塞排他锁
      - "unlock": 解锁
    """
    if sys.platform == "win32":
        import msvcrt
        if op == "lock_nb":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        elif op == "unlock":
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        if op == "lock_nb":
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif op == "unlock":
            fcntl.flock(fd, fcntl.LOCK_UN)


#: 「打开锁文件」可瞬时失败的 errno 集合（视为「锁忙」而非硬错误）：
#: POSIX 上 flock 不阻止 open，但 Windows 上他进程持锁/杀软扫描窗口会让
#: ``os.open`` 抛 EACCES/EPERM/EBUSY（errno 13/1/16），属**瞬时**状态，
#: 必须当忙重试，不能冒泡成调用方崩溃（task-lock-fair-queue 定向档暴露出
#: 的双进程互斥 flake 根因）。
_TRANSIENT_LOCK_OPEN_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EBUSY})
#: Windows 共享冲突 / 拒绝访问的 WinError 码（3=路径不存在不在此列）。
_TRANSIENT_LOCK_OPEN_WINERRORS = frozenset({5, 32, 33})


def _is_transient_lock_open_error(exc: OSError) -> bool:
    """判断「打开锁文件」失败是否属于瞬时共享冲突（= 锁忙，可重试）。"""
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, "errno", None) in _TRANSIENT_LOCK_OPEN_ERRNOS:
        return True
    return getattr(exc, "winerror", None) in _TRANSIENT_LOCK_OPEN_WINERRORS


#: 包装层（storage Store 锁 / intake 准入锁）重构造 E012 时必须原样透传的字段。
#: **单一真源**：底层新增定位字段时只改这里，避免「底层有、包装层白名单漏加」
#: 造成的静默字段丢失（task-lock-fair-queue 复审实测：``waited_s`` 曾被
#: ``storage/filesystem.py`` 与 ``ledger/locks.py`` 两处白名单同时丢弃）。
E012_PROPAGATED_FIELDS = ("position", "held_by", "queue_len", "ticket", "waited_s")


def _backoff_sleep_s(attempt: int, base: float, cap: float) -> float:
    """公平队列退避时长（秒）：50ms 起，指数退避 + 抖动，封顶 cap。

    纯函数，便于单测：``sleep = min(cap, base * 2**attempt) + uniform(0, base)``。
    抖动区间 ``[0, base]`` 打散同级等待者，避免多等待者同步退避（惊群）。
    """
    return min(cap, base * (2 ** attempt)) + random.uniform(0.0, base)


def wait_queue_len(lock_path: Path | str) -> int:
    """返回某锁路径当前的公平等待队列长度（无队列返回 0）。

    仅统计本进程内登记的等待者（跨进程队列不可见），故是「本进程争用热度」
    信号，非全局精确计数。供 watchdog / 调用方观测阻塞热度。
    """
    key = str(Path(lock_path).resolve())
    wq = _wait_queues.get(key)
    return wq.size() if wq else 0


class ExclusiveFileLock:
    """进程级可重入的排他文件锁原语。

    用法::

        lock = ExclusiveFileLock(path)
        lock.acquire()   # 首次：获取 flock，depth=1
        lock.acquire()   # 同进程重入（同实例或跨实例）：depth=2，返回成功
        lock.release()   # depth=1，仍持锁
        lock.release()   # depth=0，真正释放 flock
    """

    def __init__(self, lock_path: Path | str) -> None:
        self._lock_path = Path(lock_path)
        self._fd: int | None = None
        self._depth: int = 0

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def depth(self) -> int:
        return self._depth

    def wait_queue_len(self) -> int:
        """本进程内该锁路径的公平等待队列长度（0 表示无等待者）。"""
        return wait_queue_len(self._lock_path)

    def acquire(
        self, *, blocking: bool = False, timeout_s: float | None = None,
        idempotent: bool = False,
    ) -> bool:
        """获取排他锁。

        - 同进程已持锁（任一实例）：共享 fd，本实例 depth+1，全局 depth+1，立即返回 True。
        - 跨进程竞争：
          - ``blocking=False``（默认）：非阻塞尝试，失败抛 E012（含排队位次/持有者）。
          - ``blocking=True``：走 FIFO 票据队列公平等待，超时抛 E012。
        - ``timeout_s=None``（默认）：取 ``policy.value("lockfile.default_timeout_s")``；
          显式传值仍按调用方给的优先级（调用点可覆盖，默认值不得就地写字面量）。

        ``idempotent=True``（D2 / AC6）：E012 超时后按 ``retry_after_s``（policy
        ``lockfile.retry_after_s``，上限 10s）自动**再试一次**，仅对确属幂等的命令
        接线；重试仍失败时保留原 E012 并把 ``auto_retry`` 记入 details，非幂等路径
        不重试（避免「两个写者各重试一次」放大竞争）。

        Returns:
            True 表示成功获取（含重入）。

        Raises:
            OrchdError: E012 获取失败（被其他进程持有且未在超时内释放）。
        """
        if timeout_s is None:
            timeout_s = policy.value("lockfile.default_timeout_s")
        attempts = 2 if idempotent else 1
        last_error: OrchdError | None = None
        for attempt in range(attempts):
            try:
                return self._acquire_once(
                    blocking=blocking, timeout_s=timeout_s)
            except OrchdError as exc:
                if exc.code != ErrorCode.E012:
                    raise
                last_error = exc
                if attempt + 1 >= attempts:
                    break
                time.sleep(min(_retry_after_s(), 10.0))
        assert last_error is not None
        if idempotent:
            for detail in last_error.details or []:
                if isinstance(detail, dict):
                    detail["auto_retry"] = {
                        "attempts": attempts,
                        "retry_after_s": _retry_after_s(),
                        "exhausted": True,
                    }
        raise last_error

    def _acquire_once(self, *, blocking: bool, timeout_s: float) -> bool:
        """单次获取（不含幂等自动重试；:meth:`acquire` 的唯一实现体）。"""
        key = str(self._lock_path.resolve())

        # B6（task-gate-cleanup-batch）：登记表读写经 _REGISTRY_LOCK 串行。
        # 同进程已持锁 → 直接共享 fd，不进公平队列（重入优先）。
        with _REGISTRY_LOCK:
            if key in _depth_registry:
                fd, depth = _depth_registry[key]
                self._fd = fd
                self._depth += 1
                _depth_registry[key] = (fd, depth + 1)
                return True

        # 新获取：打开 fd（不在登记表锁内，避免持锁睡眠）。
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        if blocking:
            # 阻塞路径把 open 推迟进公平队列循环：Windows 上他进程持锁时 open
            # 可能瞬时 EACCES，属「锁忙」——就地退避重试，而非崩到调用方。
            return self._acquire_fair(key, timeout_s)

        try:
            fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR)
        except OSError as exc:
            if not _is_transient_lock_open_error(exc):
                raise
            # 非阻塞语义 = 只试一次：共享冲突即视为锁忙，走统一 E012。
            raise self._lock_timeout_error(key, None, None, timeout_s) from exc
        return self._acquire_nonblocking(fd, key)

    def _acquire_nonblocking(self, fd: int, key: str) -> bool:
        """非阻塞获取 flock，失败抛 E012（含排队位次/持有者）。

        同进程多线程并发时，「另一线程刚持锁但未登记」/「登记后立刻释放」
        的窄窗口会让 flock 瞬时失败；这不是外部持有者，按登记表复核后
        复用同 fd（重入），或在极短退避内重试，避免把本进程竞争误报 E012。
        """
        last_exc: OSError | IOError | None = None
        for attempt in range(3):
            try:
                _flock_op(fd, "lock_nb")
            except (OSError, IOError) as exc:
                last_exc = exc
                with _REGISTRY_LOCK:
                    entry = _depth_registry.get(key)
                    if entry is not None:
                        sfd, sdepth = entry
                        os.close(fd)
                        self._fd = sfd
                        self._depth = 1
                        _depth_registry[key] = (sfd, sdepth + 1)
                        return True
                if attempt < 2:
                    time.sleep(_POLL_INTERVAL_S * (attempt + 1))
            else:
                last_exc = None
                break
        if last_exc is not None:
            os.close(fd)
            raise self._lock_timeout_error(key, None, None, None) from last_exc
        # 成功：登记 fd
        self._fd = fd
        self._depth = 1
        with _REGISTRY_LOCK:
            if key in _depth_registry:
                # 极窄窗口：另一同进程实例刚持锁 → 复用其 fd，避免双持
                sfd, sdepth = _depth_registry[key]
                os.close(fd)
                self._fd = sfd
                _depth_registry[key] = (sfd, sdepth + 1)
            else:
                _depth_registry[key] = (fd, 1)
        return True

    def _acquire_fair(self, key: str, timeout_s: float) -> bool:
        """FIFO 票据队列公平阻塞获取（task-lock-fair-queue）。

        流程：enqueue ticket → 每轮 touch(刷新存活) → reclaim_stale(回收死票据)
        → 若本票据到队首且 flock NB 成功则获取 → 否则指数退避+抖动 → 超时抛 E012。
        finally 确保本票据出队、未获取时关闭 fd，不残留死票据/句柄泄漏。

        fd 走**惰性打开**：Windows 上他进程持锁时 ``os.open`` 可能抛 EACCES
        （共享冲突），这不是硬错误而是「忙」，应当在同一退避节奏下重试
        （见 :func:`_is_transient_lock_open_error`）。
        """
        wq = self._get_wait_queue(key)
        now = time.monotonic()
        ticket = wq.enqueue(now)
        base = _POLL_INTERVAL_S
        cap = _BACKOFF_CAP_S
        stale_s = _TICKET_STALE_S
        deadline = now + timeout_s
        attempt = 0
        fd: int | None = None
        acquired = False
        try:
            while True:
                now = time.monotonic()
                wq.touch(ticket, now)
                # 回收队首死票据（持有线程已崩溃）：推进队列，避免后续等待者永久阻塞
                wq.reclaim_stale(now, stale_s, skip=ticket)
                if wq.is_front(ticket):
                    if fd is None:
                        try:
                            fd = os.open(
                                str(self._lock_path), os.O_CREAT | os.O_RDWR
                            )
                        except OSError as exc:
                            if not _is_transient_lock_open_error(exc):
                                raise
                            fd = None  # 瞬时共享冲突 → 视忙，按既有退避重试
                    if fd is not None:
                        try:
                            _flock_op(fd, "lock_nb")
                        except (OSError, IOError):
                            pass  # 仍被持有 → 退避后重试
                        else:
                            # 成功获取：登记 fd 并出队
                            self._fd = fd
                            self._depth = 1
                            with _REGISTRY_LOCK:
                                if key in _depth_registry:
                                    sfd, sdepth = _depth_registry[key]
                                    os.close(fd)
                                    self._fd = sfd
                                    _depth_registry[key] = (sfd, sdepth + 1)
                                else:
                                    _depth_registry[key] = (fd, 1)
                            acquired = True
                            return True
                if now >= deadline:
                    raise self._lock_timeout_error(key, wq, ticket, timeout_s)
                time.sleep(_backoff_sleep_s(attempt, base, cap))
                attempt += 1
        finally:
            if fd is not None and not acquired:
                try:
                    os.close(fd)
                except OSError:
                    pass
            wq.remove(ticket)

    def _get_wait_queue(self, key: str) -> "_WaitQueue":
        with _WAITQ_LOCK:
            wq = _wait_queues.get(key)
            if wq is None:
                wq = _WaitQueue()
                _wait_queues[key] = wq
            return wq

    def _peek_position(self, key: str) -> int:
        """非阻塞路径的排队位次估算（当前等待者数 + 1）。"""
        wq = _wait_queues.get(key)
        return (wq.size() + 1) if wq else 1

    def _lock_timeout_error(
        self,
        key: str,
        wq: "_WaitQueue | None",
        ticket: "_Ticket | None",
        timeout_s: float | None,
    ) -> OrchdError:
        """构造 E012 超时错误，详情携带排队位次与持有者（task-lock-fair-queue）。"""
        if wq is not None and ticket is not None:
            position = wq.position(ticket)
            queue_len = wq.size()
            ticket_seq = ticket.seq
        else:
            position = self._peek_position(key)
            queue_len = max(0, position - 1)
            ticket_seq = None
        held_by = "current_process" if key in _depth_registry else "external_unknown"
        # waited_s：本票据从入队到超时实际等待时长（秒），便于定位阻塞时长
        if ticket is not None:
            waited_s = round(time.monotonic() - ticket.enqueued_at, 3)
        else:
            waited_s = None
        details: list[dict[str, Any]] = [{
            "path": str(self._lock_path),
            "position": position,
            "held_by": held_by,
            "queue_len": queue_len,
            "ticket": ticket_seq,
            "waited_s": waited_s,
            "timeout_s": timeout_s,
            # D2 / AC6：锁超时带机器可读退避——旧响应只有散文式 hint「稍后重试」，
            # agent 只能猜间隔。retry_after_s 取自 policy（lockfile.retry_after_s）。
            "retry_after_s": _retry_after_s(),
            "retryable": True,
            "hint": (
                "锁被占用且等待超时。position 为你在等待队列中的位次"
                f"（1=队首，当前队列长度 {queue_len}）；held_by 为当前持有者"
                f"（{held_by}）；waited_s 为你已等待的秒数。"
                f"幂等命令会自动等待 retry_after_s={_retry_after_s()}s 后重试一次；"
                "非幂等命令请人工确认持有者状态后再重试，或检查僵死锁（watchdog）。"
            ),
        }]
        return OrchdError(
            ErrorCode.E012,
            "lock_timeout: failed to acquire lock",
            details,
        )

    def release(self) -> bool:
        """释放排他锁。

        - 本实例 depth > 1：本实例 depth-1，全局 depth-1，仍持锁，返回 False。
        - 本实例 depth == 1 且全局 depth > 1：本实例释放引用，全局仍持锁，返回 False。
        - 全局 depth == 1：真正释放 flock + close fd + 清理登记，返回 True。

        Returns:
            True 表示全局锁已真正释放；False 表示仍持锁（全局 depth > 0）。
        """
        key = str(self._lock_path.resolve())

        if self._fd is None or self._depth <= 0:
            return True

        self._depth -= 1

        with _REGISTRY_LOCK:
            if key in _depth_registry:
                fd, depth = _depth_registry[key]
                if depth > 1:
                    _depth_registry[key] = (fd, depth - 1)
                    if self._depth == 0:
                        self._fd = None
                    return False
                # 全局 depth == 1 → 释放后归零，真正释放
                self._release_flock(fd)
                _depth_registry.pop(key, None)

        if self._depth == 0:
            self._fd = None
        return True

    def write_text(self, content: str, encoding: str = "utf-8") -> None:
        """通过持锁 fd 覆写文件内容（Windows msvcrt 字节锁下避免新句柄写入冲突）。

        仅在持锁（fd 非 None）时可用；写后截断到精确长度并 seek 回 0，
        保证 msvcrt LK_UNLCK 从文件头解锁命中锁定区域。
        """
        if self._fd is None:
            raise OSError("ExclusiveFileLock not held")
        data = content.encode(encoding)
        os.lseek(self._fd, 0, os.SEEK_SET)
        view = memoryview(data)
        total = 0
        while total < len(view):
            total += os.write(self._fd, view[total:])
        os.ftruncate(self._fd, total)
        os.fsync(self._fd)
        os.lseek(self._fd, 0, os.SEEK_SET)

    def read_text(self, encoding: str = "utf-8") -> str:
        """通过持锁 fd 读取文件内容（Windows msvcrt 字节锁下避免新句柄读取冲突）。

        仅在持锁（fd 非 None）时可用；读后 seek 回 0，保持后续写入/解锁位置一致。
        """
        if self._fd is None:
            raise OSError("ExclusiveFileLock not held")
        os.lseek(self._fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(self._fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        os.lseek(self._fd, 0, os.SEEK_SET)
        return b"".join(chunks).decode(encoding)

    def _release_flock(self, fd: int) -> None:
        """释放 flock 并 close fd（best-effort）。"""
        try:
            _flock_op(fd, "unlock")
        except (OSError, IOError):
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def check(self) -> dict[str, Any]:
        """检查锁状态（不阻塞）。

        fail-closed（task-lock-probe-fail-closed）：探测过程异常（os.open 抛
        OSError，如权限不足 / 路径瞬断）时**保守视为可能持有**，返回
        ``{"held": True, "by_current_process": False, "uncertain": True}``，
        调用方据 ``held`` 跳过删除/接管，不再误判为未持有。

        Returns:
            ``{"held": True, "by_current_process": bool, "depth": int}``
            当前进程任一实例持锁时 by_current_process=True。
            ``{"held": False}`` 未被持有（文件不存在或非阻塞获取成功）。
            ``{"held": True, "by_current_process": False, "uncertain": True}``
            探测异常，保守视为持有。
        """
        key = str(self._lock_path.resolve())

        # 同进程任一实例持锁 → by_current_process=True
        with _REGISTRY_LOCK:
            entry = _depth_registry.get(key)
        if entry is not None and entry[1] > 0:
            return {"held": True, "by_current_process": True, "depth": entry[1],
                    "wait_queue_len": self.wait_queue_len()}

        # 尝试非阻塞获取：成功=未持有（我们刚拿到），失败=被其他进程持有
        if not self._lock_path.exists():
            return {"held": False, "wait_queue_len": self.wait_queue_len()}
        try:
            fd = os.open(str(self._lock_path), os.O_RDWR)
            try:
                _flock_op(fd, "lock_nb")
                # 获取成功 → 原无持有者
                self._release_flock(fd)
                return {"held": False, "wait_queue_len": self.wait_queue_len()}
            except (OSError, IOError):
                os.close(fd)
                return {"held": True, "by_current_process": False,
                        "wait_queue_len": self.wait_queue_len()}
        except OSError as exc:
            # fail-closed：探测路径异常无法判定 → 保守视为可能持有，
            # 调用方跳过删除/接管（绝不误判为未持有）。
            return {
                "held": True,
                "by_current_process": False,
                "uncertain": True,
                "error": f"{type(exc).__name__}: {exc}",
                "wait_queue_len": self.wait_queue_len(),
            }

    def clear(self) -> None:
        """强制清理（best-effort）：释放 flock、close fd、清理登记。

        用于 watchdog 接管僵死锁。不抛异常。
        注意：clear 释放全局锁，不管理各实例引用计数；调用后所有实例的 fd 失效。
        """
        key = str(self._lock_path.resolve())
        with _REGISTRY_LOCK:
            if key in _depth_registry:
                fd, _ = _depth_registry[key]
                self._release_flock(fd)
                _depth_registry.pop(key, None)
        self._fd = None
        self._depth = 0


def read_locked_text(lock_path: Path | str, encoding: str = "utf-8") -> str | None:
    """读取本进程持有的锁文件内容（Windows msvcrt 字节锁阻止新句柄读取）。

    仅当本进程正持有该锁（``_depth_registry`` 有登记）时可用；否则返回 None。
    供 session_lock_check / intake_lock_check 在持锁进程内读取 JSON 标记，
    避免 Windows 下字节锁导致的新句柄读取 Permission denied。
    """
    key = str(Path(lock_path).resolve())
    with _REGISTRY_LOCK:
        entry = _depth_registry.get(key)
    if entry is None:
        return None
    fd, _ = entry
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return b"".join(chunks).decode(encoding)
