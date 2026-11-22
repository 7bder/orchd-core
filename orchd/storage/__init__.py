"""storage 端口（task-storage-port-adapter-split）。

端口 / 适配器物理分层（为大目标端口化铺路，与 registry 域同法）：本模块
**只含端口** —— ``StorageBackend``（ABC，Store 通过其访问 ledger / checkpoint /
lock 的全部 I/O）。文件适配器见 ``orchd.storage.filesystem``（一适配器一模块）。

依赖方向：本模块仅标准库（typing / json / pathlib）；适配器反向依赖本模块
（无顶层 import 环）。

归档共享（task-ledger-archive-compact）：``_ledger.archive.jsonl`` 为跨后端
共享的归档文件格式（JSONL 全量事件体，与活跃文件同编码/容错语义）。
本模块承载与后端无关的归档原语；两适配器各自接线（读合并/计数/迁移），
Store 侧（compact 操作与中断恢复）见 ``orchd.ledger``。
"""

from __future__ import annotations

from orchd.names import (
    LEDGER_ARCHIVE_FILE,
    LEDGER_SQLITE_FILE,
)


import json
import os
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Literal, overload

#: 归档文件名（账本根下，与 ``_ledger.jsonl`` 同级）。
ARCHIVE_FILENAME = LEDGER_ARCHIVE_FILE

#: 中断恢复标记（compact 三写中途崩溃的唯一可观测痕迹，见 Store.compact_archive）。
COMPACT_JOURNAL_FILENAME = ".compact-journal.json"

#: 账本 sqlite 库文件名（单一真源 = ``orchd.names.LEDGER_SQLITE_FILE``；
#: 消费方一律经 :func:`sqlite_db_path` 派生，禁止再写字面量）。
SQLITE_DB_FILENAME = LEDGER_SQLITE_FILE

#: sqlite 库文件的伴生文件后缀（-wal / -shm / -journal；迁移/探针/排除前缀共用）。
SQLITE_DB_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

#: 归档解析缓存的逃生开关：设为 1/true/yes/on 时禁用进程内缓存。
ARCHIVE_CACHE_ENV = "ORCHD_DISABLE_ARCHIVE_CACHE"

#: 小文件快路径阈值（字节）：≤ 该值仍整读（保留既有 ``splitlines`` 行切分语义
#: 与 ``Path.read_text`` 的可注入契约）；更大文件逐行流式，避免「文本 + splitlines
#: + 事件体」三份同时驻留（task-archive-read-streaming，D5-3）。
SMALL_ARCHIVE_BYTES = 1 << 20

#: 单条进程内缓存（task-ledger-archive-cache）：``(key, events, corrupt)``。
#: 只缓存「文件存在且解析成功」的结果；缺失/不可读走负结果不缓存路径，
#: 避免把瞬时故障固化成长期空归档。
_ARCHIVE_CACHE: (
    tuple[tuple[str, int, int, int], list[dict[str, Any]], list[dict[str, Any]]]
    | None
) = None
_ARCHIVE_CACHE_LOCK = threading.Lock()


def _archive_cache_disabled() -> bool:
    """缓存逃生开关是否开启（每次调用读环境变量，便于测试与现场排障）。"""
    raw = os.environ.get(ARCHIVE_CACHE_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def clear_archive_cache() -> None:
    """清空归档解析缓存（测试隔离与 compact 写后显式失效）。"""
    global _ARCHIVE_CACHE
    with _ARCHIVE_CACHE_LOCK:
        _ARCHIVE_CACHE = None


def archive_path(store_dir: Path | str) -> Path:
    """归档文件路径（跨后端共享；不存在即无归档）。"""
    return Path(store_dir) / ARCHIVE_FILENAME


def compact_journal_path(store_dir: Path | str) -> Path:
    """compact 中断恢复标记路径。"""
    return Path(store_dir) / COMPACT_JOURNAL_FILENAME


def sqlite_db_path(store_dir: Path | str) -> Path:
    """账本 sqlite 库文件路径（task-layout-paths-converge 单一真源）。

    库文件恒位于账本根（:func:`orchd.ledger.resolve_store_dir` 的返回值）
    之下：container 布局即 ``<容器>/.orchd-runtime/`` ＋ ``SQLITE_DB_FILENAME``，
    flat 即 ``<主工作树>/.orchd/`` ＋ 同一文件名。本函数只做拼接：不判存在、
    不建库、不迁移。
    """
    return Path(store_dir) / SQLITE_DB_FILENAME


def _archive_cache_key(path: Path) -> tuple[str, int, int, int] | None:
    """缓存键：解析后路径 + inode + mtime_ns + size；缺失/不可 stat 返回 None。"""
    if not path.is_file():
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (
        str(path.resolve()),
        int(getattr(st, "st_ino", 0)),
        st.st_mtime_ns,
        st.st_size,
    )


def _copy_archive_events(
    events: list[dict[str, Any]], corrupt: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """逐条 dict 浅拷贝：调用方修改返回值（含事件体）不污染缓存。"""
    return [dict(ev) for ev in events], [dict(entry) for entry in corrupt]


def _cached_archive(
    key: tuple[str, int, int, int],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """命中返回缓存中的原始列表（调用方必须再拷贝后才能外传）。"""
    with _ARCHIVE_CACHE_LOCK:
        cached = _ARCHIVE_CACHE
    if cached is not None and cached[0] == key:
        return cached[1], cached[2]
    return None


def _store_archive_cache(
    key: tuple[str, int, int, int],
    events: list[dict[str, Any]],
    corrupt: list[dict[str, Any]],
) -> None:
    """写入单条缓存（后写覆盖先写；只存解析成功结果）。"""
    global _ARCHIVE_CACHE
    with _ARCHIVE_CACHE_LOCK:
        _ARCHIVE_CACHE = (key, events, corrupt)


class _ArchiveReadError(Exception):
    """归档读取失败（OSError / MemoryError 归一为同一处置：archive_unreadable）。"""


def _unreadable_entry(path: Path, exc: BaseException) -> dict[str, Any]:
    """归档不可读的 E030 warning 条目（与 OSError 分支同形，kind 不变）。"""
    detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return {
        "code": "E030",
        "severity": "warning",
        "message": f"归档文件存在但不可读，已按无归档继续：{detail}",
        "line": None,
        "path": str(path),
        "kind": "archive_unreadable",
    }


def _iter_archive_lines(path: Path) -> Any:
    """逐行产出 ``(物理行号, 原始行)``（task-archive-read-streaming）。

    小文件（≤ :data:`SMALL_ARCHIVE_BYTES`）走既有 ``read_text`` + ``splitlines``，
    语义逐字保留；大文件走 ``open`` + 迭代，峰值内存只与单行长度相关，不再
    同时持有整份文本与行列表。读取期 OSError / MemoryError 统一抛
    :class:`_ArchiveReadError`，由调用方降级为 ``archive_unreadable``。
    """
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise _ArchiveReadError(exc) from exc
    if size <= SMALL_ARCHIVE_BYTES:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, MemoryError) as exc:
            raise _ArchiveReadError(exc) from exc
        for lineno, line in enumerate(lines, start=1):
            yield lineno, line
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                yield lineno, line
    except (OSError, MemoryError) as exc:
        raise _ArchiveReadError(exc) from exc


def _accumulate_archive_event(
    events: list[dict[str, Any]],
    count: int,
    ev: dict[str, Any],
    retain: bool,
) -> int:
    """累积单条去重后的事件：``retain`` 保留事件体，否则只累加计数。

    独立成函数是**降级线的单一入口**：解析期（``json.loads``）与累积期
    （``events.append``）的 MemoryError 都落在 ``_scan_archive_file`` 的同一条
    ``except (OSError, MemoryError)`` 上；同时便于 OOM 注入用例精确打点
    （task-archive-read-streaming）。
    """
    if retain:
        events.append(ev)
        return count
    return count + 1


@overload
def _scan_archive_file(
    path: Path, *, retain: Literal[True]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]: ...


@overload
def _scan_archive_file(
    path: Path, *, retain: Literal[False]
) -> tuple[int, list[dict[str, Any]]]: ...


def _scan_archive_file(
    path: Path, *, retain: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | tuple[int, list[dict[str, Any]]]:
    """流式扫描归档：``retain=True`` 收集事件体，``retain=False`` 只计数。

    计数口径与 ``read_archive_events`` 一致（event_id 去重后成功解析条目数），
    但不保留事件体，故 4MB 级归档的 RSS 增量只与去重 id 集合相关。
    """
    events: list[dict[str, Any]] = []
    corrupt: list[dict[str, Any]] = []
    seen: set[str] = set()
    count = 0
    if not path.is_file():
        return (events, corrupt) if retain else (count, corrupt)
    try:
        for lineno, line in _iter_archive_lines(path):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                ev = json.loads(stripped)
            except json.JSONDecodeError:
                corrupt.append({
                    "code": "E030",
                    "severity": "warning",
                    "message": (
                        f"归档第 {lineno} 行 JSON 解析失败，已跳过"
                    ),
                    "line": lineno,
                    "path": str(path),
                    "kind": "archive_torn_line",
                    "snippet": stripped[:80],
                })
                continue
            if not isinstance(ev, dict):
                corrupt.append({
                    "code": "E030",
                    "severity": "warning",
                    "message": f"归档第 {lineno} 行非 JSON 对象，已跳过",
                    "line": lineno,
                    "path": str(path),
                    "kind": "archive_torn_line",
                    "snippet": stripped[:80],
                })
                continue
            eid = ev.get("event_id", "")
            if eid and eid in seen:
                continue
            if eid:
                seen.add(eid)
            count = _accumulate_archive_event(events, count, ev, retain)
    except _ArchiveReadError as exc:
        # 不可读 = 无归档 + 留痕（不返回半截结果，避免调用方误判规模）。
        corrupt.append(_unreadable_entry(path, exc.__cause__ or exc))
        events.clear()
        count = 0
    except (OSError, MemoryError) as exc:
        # 读取层之外的分配失败（json.loads 解析期 / events.append 累积期）同口径
        # 降级：done 读到 archive_unreadable 后按 E030 warning 继续，不冒 E999
        # （task-archive-read-streaming review blocking#1）。
        corrupt.append(_unreadable_entry(path, exc))
        events.clear()
        count = 0
    return (events, corrupt) if retain else (count, corrupt)


def _parse_archive_file(
    path: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """解析归档文件（不做缓存）；错误/损坏条目语义见 read_archive_events。"""
    parsed = _scan_archive_file(path, retain=True)
    return parsed  # type: ignore[return-value]



def read_archive_events(
    store_dir: Path | str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """读取归档事件（去重保序）与损坏条目（task-ledger-archive-compact）。

    - 按 event_id 去重（保留首次出现）：中断崩溃可能导致同一事件体同时落在
      归档与活跃文件，读侧去重使重跑天然幂等；
    - 损坏行跳过 + 结构化条目（行号为归档文件内物理行号，调用方叠加偏移上报，
      与 ``corrupt_lines`` 同形）；
    - 文件不存在 → ([], [])；
    - 文件存在但不可读（OSError）→ ([], [archive_unreadable 条目])：调用侧
      无从区分「无归档」与「归档不可读」会误判规模（task-enforcement-
      degrade-audit-trail），故不可读单独留痕（E030 warning，不抛异常，
      不改放行语义；双后端原样透传进 ``corrupt_lines``）。

    进程内单条缓存（task-ledger-archive-cache）：以「解析后路径 + inode +
    mtime_ns + size」为键，同一进程内重复读取同一未变化的归档只解析一次
    （status 一次调用会读 9 遍）。命中时返回**逐条 dict 浅拷贝**，调用方修改
    返回值不会污染缓存；缺失/不可读等负结果不缓存，避免固化瞬时故障。
    ``ORCHD_DISABLE_ARCHIVE_CACHE=1`` 可整体关闭缓存，``clear_archive_cache()``
    供测试与 compact 写后显式失效。

    Returns:
        ``(events, corrupt)``。
    """
    path = archive_path(store_dir)
    key = _archive_cache_key(path)
    if key is not None and not _archive_cache_disabled():
        cached = _cached_archive(key)
        if cached is not None:
            try:
                return _copy_archive_events(cached[0], cached[1])
            except MemoryError as exc:
                # 外传拷贝期 OOM 与解析期同口径降级（不返回半截结果）。
                return [], [_unreadable_entry(path, exc)]
    events, corrupt = _parse_archive_file(path)
    unreadable = any(entry.get("kind") == "archive_unreadable"
                     for entry in corrupt)
    if key is not None and not unreadable and not _archive_cache_disabled():
        _store_archive_cache(key, events, corrupt)
    # 统一整份浅拷贝外传：缓存与调用方互不污染（拷贝同时是本函数的峰值来源，
    # 流式解析已把「文本 + splitlines」两份驻留消除，见 SMALL_ARCHIVE_BYTES）。
    try:
        return _copy_archive_events(events, corrupt)
    except MemoryError as exc:
        return [], [_unreadable_entry(path, exc)]


def archive_event_count(store_dir: Path | str) -> int:
    """归档解析成功事件数（逻辑行号基数；损坏行不计）。

    流式口径（task-archive-read-streaming）：命中进程内缓存时直接取缓存长度；
    未命中则**只计数不保留事件体**（``_scan_archive_file(retain=False)``），
    4MB / 1300+ 事件归档的 RSS 增量与事件体总量解耦。计数真值与
    ``len(read_archive_events(...)[0])`` 恒等（同去重、同损坏跳过）。
    """
    path = archive_path(store_dir)
    key = _archive_cache_key(path)
    if key is not None and not _archive_cache_disabled():
        cached = _cached_archive(key)
        if cached is not None:
            return len(cached[0])
    count, _corrupt = _scan_archive_file(path, retain=False)
    return int(count)


def write_archive_events(
    store_dir: Path | str, events: list[dict[str, Any]]
) -> Path:
    """原子重写归档文件（task-ledger-archive-compact，compact 专用）。

    全量重写（非追加）：compact 每次按当前逻辑前缀重算归档内容，幂等；
    tmp + os.replace 原子替换。行格式与活跃文件一致。

    耐久档（task-os-replace-hardening-io-batch 批次 1b）：本站起点已含
    flush + os.fsync，本批**只补两项**——``ledger._atomic_replace``（WinError
    5/32 有界重试，耗尽抛结构化 E007）与 ``_fsync_dir(父目录)``；不得重复加
    刷盘，也不得把 open(...)+fsync 降级回 write_text。归档是 events 全量
    重写，rename 未完成即不得破坏既有归档。经惰性导入复用账本实现：
    storage 为底层（ledger 在模块级导入本包），模块级反向导入会成环。
    """
    from orchd.ledger import _atomic_replace, _fsync_dir

    path = archive_path(store_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False,
                               separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    _atomic_replace(tmp_path, path)
    _fsync_dir(path.parent)
    clear_archive_cache()
    return path


class StorageBackend(ABC):
    """存储后端抽象：Store 通过本接口访问 ledger / checkpoint / lock 的全部 I/O。

    引入目的（task-storage-backend-interface，roadmap:snapshotstore-m-p0）：
    将 Store 与底层存储位置解耦，为 ORCHD_HOME 账本根重定向、并行化 / 远程化
    打地基。默认实现 :class:`orchd.storage.filesystem.FilesystemBackend`
    保持当前行为与路径不变。

    接口暴露十个方法：append_event / read_events / event_count /
    load_checkpoint / save_checkpoint / acquire_lock / release_lock /
    ledger_exists / create_empty_ledger / replace_active_events。
    """

    @abstractmethod
    def append_event(self, event: dict[str, Any]) -> None:
        """以 append 模式写一条事件到 ledger（追加 + fsync）。"""

    @abstractmethod
    def read_events(
        self, from_line: int = 1, to_line: int | None = None
    ) -> list[dict[str, Any]]:
        """读取 ledger 事件（``from_line`` / ``to_line`` 为 1-based **物理行号**）。

        容错语义：末行损坏跳过 + warning，中间行损坏降级跳过 + E030 warning
        （task-audit-ledger-write-atomicity AC4，不再抛 E002 中断引擎）。
        ``from_line`` 必须在文件层先跳过前 ``from_line-1`` 行再解析——保证
        checkpoint 之前（已被快照覆盖）的损坏行不会被解析（B-1 修复，
        恢复增量 replay 的容错语义）。

        ``to_line``（L-11）：只解析到第 ``to_line`` 物理行（含）。checkpoint 的
        ``ledger_line`` 是物理行号，撕裂/损坏行会让「解析事件序号」与「物理行号」
        错位——按序号切片会多带一条事件，进而把引擎自身的撕裂行误报成篡改。

        损坏行同时以结构化条目收集到 ``self.corrupt_lines``（每次调用重置），
        供 :meth:`Store.check_integrity` 汇总进 integrity_warnings / guidance（L-12）。
        """

    @abstractmethod
    def event_count(self) -> int:
        """返回 ledger 事件总数（逻辑口径：归档解析成功数 + 活跃载体数）。

        权威契约（task-counter-cache-reconcile D1）：**真实源是事件实体本身**——
        文件后端每次全数行（自证权威）；sqlite 后端本方法是 meta 表加速缓存
        （O(1) 读），缓存只许加速、不许单独说了算，归位经
        :meth:`recalibrate_event_count`（接触即纠）。任何把本返回值当权威判据
        的新消费点，须先经 :meth:`Store.reconcile_counters
        <orchd.ledger.Store.reconcile_counters>` 或本方法取真值。
        """

    @abstractmethod
    def load_checkpoint(self) -> dict[str, Any] | None:
        """读取 checkpoint。文件不存在或解析失败返回 None。"""

    @abstractmethod
    def save_checkpoint(self, data: dict[str, Any]) -> None:
        """原子写入 checkpoint（write-tmp + os.replace）。"""

    @abstractmethod
    def acquire_lock(self) -> None:
        """获取排他文件锁，指数退避重试（~3.55s 总窗口），全部失败抛 E012。"""

    @abstractmethod
    def release_lock(self) -> None:
        """释放文件锁。"""

    @abstractmethod
    def ledger_exists(self) -> bool:
        """账本是否存在（文件后端=账本文件存在；其它后端=其持久载体存在）。

        ``Store.ledger_exists`` 委托本方法——不用 ``ledger_path`` 判存在（各后端
        逻辑同名、非其真实载体），否则 sqlite 后端会被误判为「无账本」。
        """

    @abstractmethod
    def create_empty_ledger(self) -> str | None:
        """创建空账本（幂等初始化用）；返回创建的工件名，无需创建时返回 None。"""

    @abstractmethod
    def replace_active_events(self, events: list[dict[str, Any]]) -> None:
        """全量替换活跃事件（task-ledger-archive-compact，compact/sync 重建专用）。

        调用方须已持 store 锁。文件后端原子重写活跃文件（tmp + os.replace）；
        sqlite 后端单事务 DELETE + 按序重插（rowid 重排稠密）并同步计数器
        （逻辑总数 = 归档解析成功数 + 本次重插活跃数）。
        """

    # -- 计数缓存对账通道（task-counter-cache-reconcile D1/D2） ----------------

    def recalibrate_event_count(self) -> dict[str, Any] | None:
        """比较持久计数缓存与实体重算真值；漂移则归位，返回结构化明细。

        端口默认实现：**无缓存层的后端（文件端自数即真值）无事可做 → None**。
        有缓存层的后端（sqlite meta 计数）覆写本方法，契约：

        - 返回 ``None``：缓存与实体一致，或后端无缓存层；
        - 返回 dict：``{"from": 漂移缓存值, "to": 实体真值, "repaired": bool}``——
          ``repaired=True`` 仅当本调用已把 ``to`` 原子写回持久缓存；
          只读通道（``readonly`` 后端）无法写回，返回 ``repaired=False``，
          供消费方（check_integrity / doctor）改用 ``to`` 作比较口径——
          **漂移被命名与归位，永不成「篡改」判据的一部分**；
        - **本方法绝不修改事件实体**，只动计数缓存与其观测键。
        """
        return None

    def counter_reconcile_stats(self) -> dict[str, Any]:
        """计数缓存纠偏历史（D4 哨兵观测面）：累计次数 + 末次明细。

        端口默认：无缓存层后端恒返回 ``{"count": 0, "last": None}``。
        """
        return {"count": 0, "last": None}
