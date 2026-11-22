"""gitops hook 域：pre-commit / reference-transaction hook 的路径、模板与安装。

域：templates（W6-C8 从 orchd/gitops/hook.py 纯搬移，函数体零改动）。
"""

from __future__ import annotations

from orchd.contracts.events import (
    EVENT_CLAIMED,
    EVENT_DONE,
    EVENT_RETRACT,
    EVENT_REVIEW_CLAIMED,
    EVENT_REVIEW_SUBMITTED,
)



# hook 归属标记（owner-aware 判定）：宿主自有 hook 不含该标记，引擎只覆盖自己生成的。
_HOOK_MARKER = "# orchd L3 pre-commit hook"

# 生成物 shebang：缺失会让 git 无法运行该 hook（事故形态：首行被误改 / 截断）。
_HOOK_SHEBANG = "#!/bin/sh"

# 归属标记只扫首部 N 行：避免把正文里偶然提到标记串的宿主 hook 误判。
_HOOK_MARKER_SCAN_LINES = 5

# 专属标记：归属判定仍复用 _HOOK_MARKER，本标记供回读自检与人工辨识。
_REF_TX_HOOK_MARKER = "# orchd ref-transaction hook (red line #1/#2 enforcement)"



# 动态解析任务写集的内嵌 python：argv = [git_common_dir, task_id]，stdout 每行一个
# 路径。用 % 格式化（而非 f-string），避免插入 hook 模板时花括号被二次解析。
_HOOK_PY_RESOLVER = """\
import json
import os
import subprocess
import sys

# 强制 UTF-8 输出：hook 其余部分（MSYS sh echo）产出 UTF-8，若此处按 Windows
# locale(gbk) 写中文诊断会造成混合编码，git/调用方按 UTF-8 解码时失败。
# newline="\\n"（CRLF 回归）：Windows 文本模式会把 print 的 \\n 翻成 \\r\\n，shell
# 侧 while read 得到的路径带尾 \\r，与 staged 路径精确/前缀判定永不命中——只有
# 最后一行因命令替换吞掉尾部 CRLF 而幸免，表现为「允许列表里明明有却判越界」。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", newline="\\n")
    except Exception:
        pass

_common = (sys.argv[1] or ".git").replace("\\\\", "/")
_task = sys.argv[2]
_ref = sys.argv[3] if len(sys.argv) > 3 else ""
if _common == ".git":
    _root = "."
elif _common.endswith("/.git"):
    _root = _common[:-5] or "/"
else:
    _root = os.path.dirname(_common) or "."
# `_root` 来自 --git-common-dir：linked worktree（任务 worktree）下它指向**主工作树**
# 根，而本地检出 / deps 增量 / 片段都是当前 worktree 的内容。两者混用会导致
# task_engine_writes 在错误根下找不到 `.orchd/shared/deps.d/<task>.json`（E020 误报
# 越界），并让 `git diff --cached` 读主工作树的索引。故单独解析当前 worktree 根。
try:
    _wt_proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, encoding="utf-8", errors="replace",
    )
    _wt = (_wt_proc.stdout or "").strip() if _wt_proc.returncode == 0 else ""
except Exception:
    _wt = ""
if not _wt:
    _wt = os.getcwd()
_wt = os.path.realpath(_wt)
_master = os.path.join(_wt, ".orchd", "_master.json")
if not os.path.isfile(_master):
    # 任务 worktree 未必带 master（未跟踪 / 稀疏检出 / 回收中）；主工作树检出是权威兜底
    _master = os.path.join(_root, ".orchd", "_master.json")


def _load_tasks(_text):
    _parsed = json.loads(_text)
    _tbl = _parsed.get("tasks") if isinstance(_parsed, dict) else None
    if not isinstance(_tbl, list):
        raise ValueError("tasks 表缺失")
    return _tbl


# task-hook-flat-resolver：权威来源 = default 分支 blob；本地检出是 claim 快照，
# amend 补登后陈旧（会误判 E020）。blob 不可读 → 回退本地 + degraded 留痕。
_tasks = None
if _ref:
    try:
        _proc = subprocess.run(
            ["git", "-C", _root, "show", _ref + ":.orchd/_master.json"],
            capture_output=True, encoding="utf-8", errors="replace",
        )
        if _proc.returncode == 0 and (_proc.stdout or "").strip():
            _tasks = _load_tasks(_proc.stdout)
        else:
            print(
                "[orchd E020] 动态解析降级：git show %s:.orchd/_master.json 不可读"
                "（%s）→ 回退本地检出" % (_ref, (_proc.stderr or "").strip()[:200]),
                file=sys.stderr,
            )
    except Exception as _exc:
        print(
            "[orchd E020] 动态解析降级：git show 异常（%s）→ 回退本地检出" % _exc,
            file=sys.stderr,
        )
if _tasks is None:
    try:
        with open(_master, encoding="utf-8") as _fh:
            _tasks = _load_tasks(_fh.read())
    except Exception as _exc:
        print("[orchd E020] 动态解析失败：无法读取 %s：%s" % (_master, _exc), file=sys.stderr)
        sys.exit(2)
_match = [t for t in _tasks if t.get("id") == _task]
if not _match:
    print("[orchd E020] 动态解析失败：%s 中无任务 %s" % (_master, _task), file=sys.stderr)
    sys.exit(3)
_def = _match[0]


# task-snapshot-write-guard：禁写集合单一真源 orchd.surfaces.snapshot_blocked_paths
# （与 done 自动提交、越界守卫同源）；引擎定位沿用候选链，失败保持原判定强度。
_blocked = None
_frag_prefixes, _frag_allowed, _frag_assembled = (), (), ()
_task_writes = ()
for _cand in (os.environ.get("ORCHD_SRC_DIR", ""), os.path.join(_wt, ".orchd"),
              _wt, os.path.join(_root, ".orchd"), _root):
    if not (_cand and os.path.isdir(os.path.join(_cand, "orchd"))):
        continue
    if _cand not in sys.path:
        sys.path.insert(0, _cand)
    try:
        from orchd.surfaces import is_snapshot_blocked, snapshot_blocked_paths
        _blocked = snapshot_blocked_paths(_wt)
    except Exception as _exc:
        print("[orchd E020] 快照禁写集合不可用：%s" % _exc, file=sys.stderr)
    # task-fragment-scope-consistency：片段允许面由 surfaces 注册表按当前任务号
    # 现算，不依赖 master 声明是否已落 default 分支（Phase 0 实测的时序倒置）。
    try:
        from orchd.surfaces import hook_fragment_scope
        _frag_prefixes, _frag_allowed, _frag_assembled = hook_fragment_scope(_wt, _task)
    except Exception as _exc:
        print("[orchd E020] 片段允许面派生不可用：%s" % _exc, file=sys.stderr)
    # task-gate-delta-selfconsistent：本任务引擎增量（精确 <delta_dir>/<task>.json）
    # 由 done 自动提交，必须在允许面内；只放行本任务，不放行目录前缀/他任务增量。
    try:
        from orchd.surfaces import task_engine_writes
        _task_writes = task_engine_writes(_wt, _task)
    except Exception as _exc:
        print("[orchd E020] 本任务引擎增量允许面派生不可用：%s" % _exc, file=sys.stderr)
    break

# 允许面 = files_to_edit ∪ surface_refresh；exempt_files 不免面（快照/serial 面照拦），
# 其语义只是「测试等连带文件不受 E020 越界限制」。files_to_edit 与 surface_refresh
# 分别过 register 面准入 / amend 申报矩阵；exempt_files 没有这道准入，若一并免面过滤，
# 「exempt_files 塞 .orchd/shared/deps.json / conventions.md」就是绕过 E020 → done →
# merge 的越权通道。故这里对 exempt_files 保留 is_snapshot_blocked 过滤。
def _is_frag_decl(_p):
    # 片段目录式声明（changelog.d/）、他人片段显式声明、装配主文件（CHANGELOG.md）
    # 一律从允许面剔除；本任务片段改由 _frag_allowed 精确放行（AC3 负控）。
    return bool(_frag_prefixes) and (
        any(_p == _pre.rstrip("/") or _p.startswith(_pre) for _pre in _frag_prefixes)
        or _p in _frag_assembled
    )

_fte = [p for p in (_def.get("files_to_edit") or []) if p and not _is_frag_decl(p)]
_exempt = [p for p in (_def.get("exempt_files") or []) if p and not _is_frag_decl(p)]
# task-surface-refresh-channel：generated 面刷新声明的路径必须进动态写集（否则
# 生成物刷新被 E020 判越界），surface_refresh 单独放行。
_refresh = [_item.get("path") for _item in (_def.get("surface_refresh") or [])
            if isinstance(_item, dict) and _item.get("path")
            and not _is_frag_decl(_item.get("path"))]
_surface_allowed = (_fte + [p for p in _refresh if p] + list(_frag_allowed)
                    + list(_task_writes))
_exempt_allowed = list(_exempt)
if _blocked:
    _exempt_allowed = [p for p in _exempt if not is_snapshot_blocked(p, _blocked)]
    _staged = []
    try:
        _proc = subprocess.run(
            ["git", "-C", _wt, "diff", "--cached", "--name-only", "--no-renames", "-z"],
            capture_output=True, encoding="utf-8", errors="replace",
        )
        if _proc.returncode == 0:
            _staged = [x for x in (_proc.stdout or "").split(chr(0)) if x]
    except Exception:
        _staged = []
    for _p in _fte + _exempt + _surface_allowed + _staged:
        # 只提示不在允许面内的 snapshot/serial 路径（exempt_files 不免面）。
        if _p and is_snapshot_blocked(_p, _blocked) and _p not in _surface_allowed:
            print("[orchd E020] 快照/serial/证据面禁写路径被拒绝提交：%s；请改写为增量 "
                  ".orchd/shared/deps.d/%s.json 或 .orchd/shared/census.d/%s.json，"
                  "serial 面用 depends_on 串行，刷新走 surface_refresh，"
                  "证据文件只允许 release 点写" % (_p, _task, _task), file=sys.stderr)
for _p in dict.fromkeys(_surface_allowed + _exempt_allowed):
    if _p:
        print(_p)
"""



# 无 jsonl 时查任务态/审查态的内嵌 python（task-hook-sqlite-python-fallback）。
# argv = [task_id, engine_dir]；stdout 两行（任务态 / 审查态）或 EMPTY / NO_LEDGER。
# 约束（与 _HOOK_PY_RESOLVER 同源）：经 hook 模板 f-string 插入，故体内不得含
# 花括号（用 % 格式化）；TASK_ID 只经 argv 传递，不做模板插值（注入面）。
# 引擎导入不依赖 hook cwd：先把安装期烘入的 engine_dir 插到 sys.path 再 import。
_HOOK_PY_LEDGER_STATE = """\
import sys
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", newline="\\n")
    except Exception:
        pass
# 引擎定位：候选链 + orchd/ 目录存在性判；定位失败输出 NO_ENGINE + exit 0。
from pathlib import Path as _OrchdPath

_src_root = ""
for _c in [str(a).strip().strip('"').strip("'")
           for a in (sys.argv[2] if len(sys.argv) > 2 else "", ".orchd", ".") if a]:
    try:
        _p = _OrchdPath(_c)
        if (_p / "orchd").is_dir():
            _src_root = str(_p.resolve())
            break
    except Exception:
        continue
if _src_root and _src_root not in sys.path:
    sys.path.insert(0, _src_root)
if not _src_root:
    print("[orchd E020] 引擎不可定位（烘焙路径与当前仓候选均无 orchd 包）", file=sys.stderr)
    print("NO_ENGINE")
    print("NO_ENGINE")
    sys.exit(0)
try:
    from orchd.ledger import Store, resolve_store_dir
    from orchd.storage import ARCHIVE_FILENAME, SQLITE_DB_FILENAME
except Exception as _exc:
    print("[orchd E020] ledger-state 查询不可用（引擎不可定位）：%s" % _exc, file=sys.stderr)
    print("NO_ENGINE")
    print("NO_ENGINE")
    sys.exit(0)
_task = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    _sdir = resolve_store_dir(_OrchdPath(".orchd"))
    _has = False
    for _name in ("_ledger.jsonl", SQLITE_DB_FILENAME, ARCHIVE_FILENAME):
        if (_sdir / _name).is_file():
            _has = True
            break
    if not _has:
        print("NO_LEDGER")
        print("NO_LEDGER")
        sys.exit(0)
    _store = Store(_OrchdPath(".orchd"))
    _events = _store.backend.read_events()
except SystemExit:
    raise
except Exception as _exc:
    print("[orchd E020] ledger-state 查询失败：%s" % _exc, file=sys.stderr)
    sys.exit(5)
_task_types = (__ORCHD_TASK_EVENT_TYPES__)
_review_types = (__ORCHD_REVIEW_EVENT_TYPES__)
_last_task = "EMPTY"
_last_review = "EMPTY"
for _ev in _events:
    if not isinstance(_ev, dict):
        continue
    if _ev.get("task_id") != _task:
        continue
    _t = _ev.get("type")
    if _t in _task_types:
        _last_task = _t
    if _t in _review_types:
        _last_review = _t
print(_last_task)
print(_last_review)
"""
_HOOK_PY_LEDGER_STATE = _HOOK_PY_LEDGER_STATE.replace(
    "__ORCHD_TASK_EVENT_TYPES__",
    ", ".join(
        f'"{_name}"'
        for _name in (
            EVENT_CLAIMED,
            EVENT_REVIEW_CLAIMED,
            EVENT_DONE,
            EVENT_RETRACT,
            EVENT_REVIEW_SUBMITTED,
        )
    ),
).replace(
    "__ORCHD_REVIEW_EVENT_TYPES__",
    ", ".join(
        f'"{_name}"'
        for _name in (EVENT_REVIEW_CLAIMED, EVENT_REVIEW_SUBMITTED, EVENT_RETRACT)
    ),
)


# merge 操作状态 / 父侧带入集：内联 import orchd.gitops.commit 的实现（单一真源）。
# argv = [engine_src, flag_path, list_path]；异常降级为「非 merge、无带入」（fail-closed）。
_PRE_COMMIT_HOOK_PY_MERGE_STATE = """\
import os
import subprocess
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", newline="")
    except Exception:
        pass

_engine_src = sys.argv[1] if len(sys.argv) > 1 else ""
_flag_path = sys.argv[2] if len(sys.argv) > 2 else ""
_list_path = sys.argv[3] if len(sys.argv) > 3 else ""
if _engine_src and os.path.isdir(_engine_src) and _engine_src not in sys.path:
    sys.path.insert(0, _engine_src)


def _write_text(path, value):
    if not path:
        return
    try:
        # 显式 newline：Windows 文本模式会把换行翻成 CRLF，逐行匹配失效（E020）。
        with open(path, "w", encoding="utf-8", newline="\\n") as handle:
            handle.write(value)
    except Exception:
        pass


def _repo_root():
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, encoding="utf-8", errors="replace",
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip()
    return text or None


try:
    from orchd.gitops.commit import _merge_parent_side_paths, merge_in_progress
except Exception as exc:
    print(
        "[orchd E020] merge 操作状态判定不可用：%s（父侧带入分档未生效，越界判定保持原强度）"
        % exc,
        file=sys.stderr,
    )
    _write_text(_flag_path, "no")
    sys.exit(0)

root = _repo_root()
if root is None:
    _write_text(_flag_path, "no")
    sys.exit(0)
try:
    merging = merge_in_progress(root)
except Exception as exc:
    print(
        "[orchd E020] merge 操作状态判定异常：%s（父侧带入分档未生效，越界判定保持原强度）"
        % exc,
        file=sys.stderr,
    )
    merging = False
if not merging:
    _write_text(_flag_path, "no")
    sys.exit(0)
_write_text(_flag_path, "yes")
try:
    paths = sorted(_merge_parent_side_paths(root))
except Exception as exc:
    print(
        "[orchd E020] merge 父侧带入集解析异常：%s（按无带入处理，越界判定保持原强度）"
        % exc,
        file=sys.stderr,
    )
    sys.exit(0)
_write_text(_list_path, "".join(path + chr(10) for path in paths))
for path in paths:
    if path:
        sys.stdout.write(path + chr(0))
sys.stdout.flush()
"""


def _manifest_docs_patterns() -> str:
    """manifest 中 ``docs/`` 根整文件产物的 bound 豁免 case pattern（单一真源派生）。

    只取 ``kind=file`` 且父目录为 ``docs`` 的产物（``docs/_generated/*`` 已由模板
    目录通配覆盖）；同时给出宿主 ``.orchd/docs/`` 镜像路径。返回值以 ``|`` 开头，
    供模板追加在既有通配之后（空串时 case 语法仍合法）。
    """
    try:
        from orchd.docs_manifest import artifacts
    except Exception:  # noqa: BLE001 - 清单不可读时沿用既有目录豁免
        return ""
    patterns: list[str] = []
    for artifact in artifacts():
        rel = str(artifact.artifact).replace("\\", "/")
        if artifact.kind != "file" or rel.rsplit("/", 1)[0] != "docs":
            continue
        patterns.extend((rel, f".orchd/{rel}"))
    return "".join(f"|{item}" for item in dict.fromkeys(patterns))
