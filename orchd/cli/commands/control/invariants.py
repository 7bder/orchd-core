"""注册期仓库级不变式：closeout 清单覆盖、提案 schema 字段、verify 既有红归因。

本模块只做「纯规则 + 受控写盘」，不含 CLI 解析、不 import 上层命令模块，避免与
declarations / register 形成循环。调用方是 ``declarations._register_invariant_gate``：

* **清单覆盖**：注册 ``*-closeout`` 时按 source 生成/补齐
  ``.orchd/shared/<slug>-manifest.json``，并把 closeout 追加进清单
  ``tasks[].depends_on``；判据与 ``tests/contract/test_package_manifests.py``
  完全一致（``closeout`` ∪ ``legacy_closeouts``），因此派生路径下契约测试恒绿，
  关闭连带生成（``ORCHD_NO_COMPANION=1``）时以 warning 显式暴露缺口。
* **schema 字段**：提案里出现 ``TASK_FIELDS`` 未登记的字段一律拒绝，给出
  ``$.tasks[<id>].<field>`` 路径与修复建议——宁可注册期报错，也不把未知字段
  静默写进 ``.orchd/_master.json``。
* **既有红**：注册期 dry-run 已对 verify_command 做现状跑批（``preview_verify_command``
  真实执行），本模块只做归因——失败落点若由**别的**任务 ``files_to_edit`` 持有，
  则列为 ``verify_preexisting_red``（含失败断言摘要与欠红方）并放行注册；无人持有
  的失败仍按 E028 原判据阻断，防止把历史红塞进新卡来「借绿」。

写盘一律原子（统一 ``orchd.ledger.atomic._write_text_atomic`` 入口）、LF、尾换行、
幂等：同一输入重复执行字节不变。
"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Iterable, Mapping

from orchd.contracts.task_schema import TASK_FIELDS

CLOSEOUT_SUFFIX = "-closeout"
MANIFEST_DIR = ".orchd/shared"
MANIFEST_GLOB = "*-manifest.json"
SCHEMA_VERSION = 1
NO_COMPANION_ENV = "ORCHD_NO_COMPANION"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_PATH_SUFFIXES = (".py", ".md", ".json", ".toml", ".yaml", ".yml",
                  ".cfg", ".ini", ".txt", ".sh", ".ps1")


# ── 开关 / 命名 ──────────────────────────────────────────────────────

def companion_enabled(environ: dict[str, str] | None = None) -> bool:
    """连带清单生成是否开启（``ORCHD_NO_COMPANION`` 视为关闭）。"""
    env = os.environ if environ is None else environ
    return str(env.get(NO_COMPANION_ENV, "")).strip().lower() not in _TRUE_VALUES


def slug_for_source(source: Any) -> str:
    """``idea:guard-drift-x-closeout`` → ``guard-drift-x-closeout``（文件名安全）。"""
    text = str(source or "").strip()
    if ":" in text:
        text = text.split(":", 1)[1]
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip().lower())
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return text or "package"


def manifest_relpath(source: Any) -> str:
    return f"{MANIFEST_DIR}/{slug_for_source(source)}-manifest.json"


# ── 清单读写 ────────────────────────────────────────────────────────

def normalize_manifest_tasks(tasks: Iterable[Any]) -> list[dict[str, Any]]:
    """把任务列表收敛为清单 entries（contract 要求 ``id`` + ``wave``）。"""
    entries: list[dict[str, Any]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "").strip()
        if not task_id:
            continue
        entry: dict[str, Any] = {
            "id": task_id,
            "wave": str(task.get("wave") or task.get("phase") or "W1"),
        }
        name = task.get("name")
        if name:
            entry["name"] = str(name)
        entries.append(entry)
    return entries


def covered_closeouts(manifest: dict[str, Any]) -> set[str]:
    """与 ``tests/contract/test_package_manifests.py`` 同语义的覆盖集合。"""
    covered: set[str] = set()
    closeout = manifest.get("closeout")
    if isinstance(closeout, str) and closeout.strip():
        covered.add(closeout.strip())
    legacy = manifest.get("legacy_closeouts")
    if isinstance(legacy, list):
        covered.update(str(item).strip() for item in legacy if str(item).strip())
    return covered


def load_package_manifests(project_root: Path | None) -> list[dict[str, Any]]:
    """读取全部包清单；坏文件不炸注册（由契约测试负责全红），此处跳过。"""
    if project_root is None:
        return []
    directory = Path(project_root) / MANIFEST_DIR
    if not directory.is_dir():
        return []
    manifests: list[dict[str, Any]] = []
    for path in sorted(directory.glob(MANIFEST_GLOB)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        manifest = dict(data)
        manifest.setdefault("_path", f"{MANIFEST_DIR}/{path.name}")
        manifests.append(manifest)
    return manifests


def uncovered_closeouts(
    tasks: Iterable[Any], manifests: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """master 里每个 ``*-closeout`` 是否被某份清单覆盖；未覆盖即缺口。"""
    covered: set[str] = set()
    for manifest in manifests:
        if isinstance(manifest, dict):
            covered.update(covered_closeouts(manifest))
    gaps: list[dict[str, Any]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "").strip()
        if not task_id.endswith(CLOSEOUT_SUFFIX) or task_id in covered:
            continue
        source = str(task.get("source") or "").strip()
        relpath = manifest_relpath(source) if source else ""
        fix = (
            f"补 .orchd/shared/{slug_for_source(source)}-manifest.json，"
            f"closeout 置为 {task_id}" if source else
            "该 closeout 缺 source：先补 source 再注册（清单靠 source 归组）")
        gaps.append({
            "kind": "uncovered_closeout",
            "task_id": task_id,
            "source": source,
            "path": relpath,
            "fix_command": fix,
        })
    return gaps


def _atomic_write_text(path: Path, text: str) -> None:
    """LF + UTF-8 + 统一原子写入口：不产生 CRLF、不暴露半截文件。"""
    from orchd.ledger import _write_text_atomic

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = text.replace("\r\n", "\n")
    _write_text_atomic(path, payload)


def write_manifest(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _existing_manifest_for_source(
    manifests: Iterable[dict[str, Any]], source: str,
) -> tuple[dict[str, Any] | None, str]:
    target = source.strip()
    for manifest in manifests:
        if str(manifest.get("source") or "").strip() == target:
            return manifest, str(manifest.get("_path") or "")
    fallback = manifest_relpath(source)
    for manifest in manifests:
        if str(manifest.get("_path") or "") == fallback:
            return manifest, fallback
    return None, fallback


def ensure_closeout_manifest(
    *,
    tasks: Iterable[Any],
    project_root: Path | None,
    closeout_id: str,
) -> dict[str, Any]:
    """注册 ``closeout_id`` 时派生/补齐清单，并回写其 ``depends_on``。

    返回审计报告（``action`` ∈ created/updated/covered/missing_source/
    cross_source/unknown_dependency/empty_depends_on/skipped）。只做必要变更：已覆盖且任务集合未变时不写盘
    （幂等，字节不变）。

    清单成员优先取 closeout 已声明的 ``depends_on``（契约测试要求清单任务集合
    与 ``depends_on`` 双向相等）；只有 ``depends_on`` 为空时才按同 source 的
    兄弟任务推导。跨 source 的依赖无法塞进单 source 清单，此时不写盘，返回
    ``cross_source`` 由调用方转成告警。
    """
    task_list = [task for task in tasks if isinstance(task, dict)]
    by_id = {str(task.get("id") or ""): task for task in task_list}
    closeout = by_id.get(closeout_id)
    report: dict[str, Any] = {
        "type": "closeout_manifest",
        "task_id": closeout_id,
        "source": "",
        "path": "",
        "action": "skipped",
        "added_tasks": [],
        "appended_depends_on": [],
    }
    if closeout is None:
        report["action"] = "missing_task"
        return report
    source = str(closeout.get("source") or "").strip()
    if not source:
        report["action"] = "missing_source"
        report["hint"] = "closeout 缺 source，无法按 source 归组生成清单"
        return report
    report["source"] = source
    if project_root is None:
        report["action"] = "skipped"
        report["hint"] = "project_root 缺失，跳过清单派生"
        return report

    siblings = [
        task for task in task_list
        if task is not closeout
        and str(task.get("source") or "").strip() == source
        and not str(task.get("id") or "").endswith(CLOSEOUT_SUFFIX)
    ]
    declared = [
        str(item).strip() for item in (closeout.get("depends_on") or [])
        if str(item).strip()
    ] if isinstance(closeout.get("depends_on"), list) else []
    members: list[dict[str, Any]] = []
    if declared:
        cross_source: list[str] = []
        unresolved: list[str] = []
        for task_id in declared:
            task = by_id.get(task_id)
            if task is None:
                unresolved.append(task_id)
                continue
            if task is closeout:
                continue
            if task_id.endswith(CLOSEOUT_SUFFIX):
                # 依赖另一张 closeout 会把两张包的收口缠在一起：既无法用单 source
                # 清单对账，也让 depends_on 失去「成员集合」的含义。
                unresolved.append(task_id)
                continue
            if str(task.get("source") or "").strip() != source:
                cross_source.append(task_id)
                continue
            members.append(task)
        if unresolved:
            report["action"] = "unknown_dependency"
            report["unknown_tasks"] = unresolved
            report["fix_command"] = (
                f"python .orchd/__main__.py amend --task {closeout_id} "
                + " ".join(f"--remove-depends-on {task_id}" for task_id in unresolved)
            )
            report["hint"] = (
                f"{closeout_id} 的 depends_on 含未注册 id 或别的 closeout "
                f"{unresolved}：清单成员必须取自已注册的同 source 任务；"
                "amend 可用 --remove-depends-on 撤回未注册/错拼 id，"
                "或修正拆分提案后重新登记 closeout")
            return report
        if cross_source:
            report["action"] = "cross_source"
            report["cross_source_tasks"] = cross_source
            report["hint"] = (
                f"{closeout_id} 的 depends_on 含跨 source 任务 {cross_source}，"
                "单 source 清单无法表达；请把该 closeout 登记到相关清单的 "
                "legacy_closeouts 白名单")
            return report
    chosen = members or siblings
    if not chosen:
        # 空清单违反契约（tests/contract/test_package_manifests.py 判 "tasks 为空"），
        # 且派生后仍会红——此处不写盘，把缺口交给调用方阻断并给修复命令。
        report["action"] = "empty_depends_on"
        report["hint"] = (
            f"{closeout_id} 既无 depends_on，也没有同 source 的兄弟任务可推导；"
            "空 tasks 清单会被契约测试判红")
        report["fix_command"] = (
            f"python .orchd/__main__.py amend --task {closeout_id} "
            "--depends-on <至少一个同 source 任务>")
        return report
    # 按 id 保序去重：同一任务被重复声明时清单只能出现一次。
    unique: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for task in chosen:
        task_id = str(task.get("id"))
        if task_id in seen_ids:
            continue
        seen_ids.add(task_id)
        unique.append(task)
    chosen = unique
    # 声明集合可能带重复 id（depends_on 无 uniqueItems 约束）或自指：清单
    # tasks 必须 id 唯一且不含 closeout 自身，否则
    # tests/contract/test_package_manifests.py 的 _structural_violations 判红。
    member_ids = list(dict.fromkeys(str(task.get("id")) for task in chosen))
    manifests = load_package_manifests(project_root)
    manifest, relpath = _existing_manifest_for_source(manifests, source)
    report["path"] = relpath

    if manifest is None:
        data: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "package": slug_for_source(source),
            "source": source,
            "closeout": closeout_id,
            "legacy_closeouts": [],
            "tasks": normalize_manifest_tasks(chosen),
        }
        report["action"] = "created"
        report["added_tasks"] = list(member_ids)
        write_manifest(Path(project_root) / relpath, data)
    else:
        data = {
            key: value for key, value in manifest.items() if not key.startswith("_")
        }
        before = json.dumps(data, ensure_ascii=False, sort_keys=True)
        primary = str(data.get("closeout") or "").strip()
        if primary in ("", closeout_id):
            # 本 closeout 是清单主 closeout：tasks 必须恰等于声明集合（否则
            # closeout.depends_on 与清单出现「缺/多」漂移，契约测试判红）。
            data["closeout"] = closeout_id
            data["tasks"] = normalize_manifest_tasks(chosen)
            data["legacy_closeouts"] = [
                item for item in (data.get("legacy_closeouts") or [])
                if str(item) != closeout_id
            ]
            report["added_tasks"] = list(member_ids)
            report["action"] = "updated"
        else:
            # 清单已有别的主 closeout：tasks 必须恰等于主 closeout.depends_on，
            # 追加本 closeout 的成员会让契约判「缺」，而主 closeout 不在本次变更集里
            # 无法同步——因此只登记 legacy_closeouts 白名单（覆盖判据认它），不动 tasks。
            legacy = data.setdefault("legacy_closeouts", [])
            if not isinstance(legacy, list):
                legacy = data["legacy_closeouts"] = []
            if closeout_id not in legacy:
                legacy.append(closeout_id)
            report["action"] = "updated"
        if json.dumps(data, ensure_ascii=False, sort_keys=True) != before:
            write_manifest(Path(project_root) / relpath, data)
        elif report["action"] == "updated":
            report["action"] = "covered"

    depends_on = closeout.get("depends_on")
    if not isinstance(depends_on, list):
        depends_on = closeout["depends_on"] = []
    cleaned: list[str] = []
    removed: list[str] = []
    for item in depends_on:
        task_id = str(item).strip()
        if not task_id or task_id == closeout_id or task_id in cleaned:
            removed.append(task_id or str(item))
            continue
        cleaned.append(task_id)
    if removed:
        # 回写集合必须与清单 tasks 恰等：重复项会让契约判「depends_on 多」，
        # 自指则永远无法成为清单成员。就地归一并在报告里留痕。
        depends_on[:] = cleaned
        report["normalized_depends_on"] = removed
    for task_id in member_ids:
        if task_id not in depends_on:
            depends_on.append(task_id)
            report["appended_depends_on"].append(task_id)
    return report


# ── 提案 schema 字段 ────────────────────────────────────────────────

def unknown_task_fields(tasks: Iterable[Any]) -> list[dict[str, Any]]:
    """提案里 ``TASK_FIELDS`` 未登记的字段（注册期 E007，不得写盘）。"""
    gaps: list[dict[str, Any]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "").strip()
        for field in sorted(str(key) for key in task):
            if field in TASK_FIELDS:
                continue
            gaps.append({
                "kind": "unknown_field",
                "task_id": task_id,
                "field": field,
                "path": f"$.tasks[{task_id}].{field}",
                "reason": (f"字段 {field!r} 未在 orchd/contracts/task_schema.py "
                           "TASK_FIELDS 与 schema/v3/_master.schema.json 登记"),
                "allowed_fields": sorted(TASK_FIELDS),
                "fix_command": (f"从提案删除 {field!r}（先确认提示词拼写），"
                                "或先在该卡写集内登记字段与 schema"),
            })
    return gaps


# ── verify 既有红归因 ──────────────────────────────────────────────

def _token_paths(command: str, project_root: Path | None) -> list[str]:
    text = str(command or "").strip()
    if not text:
        return []
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        tokens = text.split()
    paths: list[str] = []
    for token in tokens:
        if not token or token.startswith("-") or "://" in token:
            continue
        norm = token.replace("\\", "/").lstrip("./")
        if not norm.lower().endswith(_PATH_SUFFIXES):
            continue
        if project_root is not None and not (Path(project_root) / norm).exists():
            continue
        if norm not in paths:
            paths.append(norm)
    return paths


def _owner_index(tasks: Iterable[Any]) -> dict[str, list[str]]:
    """路径 → 声明持有者。归属只认 ``files_to_edit``：只读参考该测试的任务不是欠红方。"""
    index: dict[str, list[str]] = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "").strip()
        if not task_id:
            continue
        for raw in task.get("files_to_edit") or ():
            key = str(raw or "").replace("\\", "/").lstrip("./").strip()
            if key:
                index.setdefault(key, []).append(task_id)
    return index


def _failing_paths(preview: Mapping[str, Any]) -> list[str]:
    """从 pytest 输出里提取失败落点（FAILED/ERROR 行）。"""
    paths: list[str] = []
    for text in (str(preview.get("stdout") or ""), str(preview.get("stderr") or "")):
        for line in text.splitlines():
            match = re.match(r"^(?:FAILED|ERROR)\s+([^:\s]+)", line.strip())
            if not match:
                continue
            path = match.group(1).replace("\\", "/").lstrip("./")
            if path and path not in paths:
                paths.append(path)
    return paths


def failure_summary(preview: Mapping[str, Any], *, limit: int = 5) -> list[str]:
    """失败的断言摘要（FAILED/ERROR 头行 + pytest 的 E 断言行，去重截断）。"""
    lines: list[str] = []
    for text in (str(preview.get("stdout") or ""), str(preview.get("stderr") or "")):
        for raw in text.splitlines():
            line = raw.strip()
            if not (line.startswith("FAILED ") or line.startswith("ERROR ")
                    or re.match(r"^E\s{2,}\S", line)):
                continue
            if line not in lines:
                lines.append(line)
    return lines[:limit]


def attribute_preexisting_red(
    *,
    task_id: str,
    verify_command: str,
    preview: Mapping[str, Any],
    tasks: Iterable[Any],
    project_root: Path | None = None,
) -> dict[str, Any] | None:
    """dry-run 失败归因：失败落点由别任务 ``files_to_edit`` 持有时产出既有红 warning。

    无主失败（含新引入失败）返回 ``None``——调用方按 E028 原判据阻断。
    """
    if preview.get("ok"):
        return None
    failure_class = str(preview.get("classification") or "").strip()
    if not failure_class:
        return None
    task_list = [task for task in tasks if isinstance(task, dict)]
    candidates = _failing_paths(preview) or _token_paths(verify_command, project_root)
    index = _owner_index(task_list)
    own = {
        str(raw or "").replace("\\", "/").lstrip("./").strip()
        for task in task_list
        if str(task.get("id") or "").strip() == task_id
        for raw in (task.get("files_to_edit") or ())
    }
    owners = sorted({
        owner
        for path in candidates
        if path not in own
        for owner in index.get(path, [])
        if owner != task_id
    })
    if not owners:
        return None
    return {
        "type": "verify_preexisting_red",
        "task_id": task_id,
        "path": candidates[0] if candidates else "",
        "paths": candidates,
        "owed_by": owners,
        "failure_class": failure_class,
        "exit_code": preview.get("exit_code"),
        "assertion_summary": failure_summary(preview),
        "message": (f"verify 现状跑批失败（{failure_class}），落点 {', '.join(candidates)} "
                    f"由 {', '.join(owners)} 持有；新卡不得用别人的红充当本卡验收"),
        "hint": ("该红登记为 verify_preexisting_red 后不阻塞注册；修复归欠红任务。"
                 "若本轮改动引入新失败（落点无人持有），仍按 E028 阻断"),
    }
