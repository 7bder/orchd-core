from __future__ import annotations
from orchd.surfaces_refresh import SurfaceSpec
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_ENTRY_CHARS = 150
COLLISION_ERROR = "error"
COLLISION_REPLACE = "replace"
COLLISION_APPEND = "append"
COLLISION_POLICIES: tuple[str, ...] = (
    COLLISION_ERROR,
    COLLISION_REPLACE,
    COLLISION_APPEND,
)
COLLISION_AUDIT_FILENAME = "surface-collisions.jsonl"
FRAGMENT_ENCODING = "utf-8"

def _wrap(name):
    def call(*a, **k):
        from orchd import surfaces as _m
        return getattr(_m, name)(*a, **k)
    return call

_check_task_id = _wrap("_check_task_id")
_error = _wrap("_error")
_existing_fragment_for = _wrap("_existing_fragment_for")
fragment_path = _wrap("fragment_path")
fragment_rel_path = _wrap("fragment_rel_path")
load_surfaces = _wrap("load_surfaces")
surface = _wrap("surface")

def hook_fragment_scope(
    project_root: Path | str, task_id: str
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """由落地面注册表派生 hook 的片段判定三元组。

    Returns:
        ``(dir_prefixes, allowed_fragment_paths, assembled_paths)``：

        - ``dir_prefixes``：所有 fragments 面的片段目录（带尾 ``/``）；
        - ``allowed_fragment_paths``：**本任务**在各合法 category 下的精确片段路径；
        - ``assembled_paths``：装配主文件路径（如 ``CHANGELOG.md``），恒不禁写由
          调用方决定，此处只提供真源。

    设计动因（Phase 0 实测）：``done`` 的 ``_merge_surface_exempt`` 只把片段路径
    并入**内存** ``task_def.exempt_files``，而 pre-commit 的 dynamic resolver 读的是
    default 分支 ``_master.json`` blob —— 自动提交发生在声明落 default 分支之前，
    于是同一片段「第一次提交 E020、done 之后手工提交放行」。放行不是偶然，而是
    **声明落地时序**决定的规则。把片段路径改由注册表按 ``task_id`` 现算，就不依赖
    任何声明落地时机，也避免 hook 内硬编码 ``changelog.d`` 前缀。
    """
    try:
        specs = load_surfaces(project_root)
    except Exception:
        return (), (), ()
    prefixes: list[str] = []
    allowed: list[str] = []
    assembled: list[str] = []
    for spec in specs.values():
        if spec.mode != "fragments" or not spec.dir:
            continue
        prefixes.append(spec.dir.rstrip("/") + "/")
        assembled.append(spec.path)
        for category in spec.categories:
            try:
                allowed.append(fragment_path(spec, task_id, category))
            except Exception:  # noqa: BLE001 - 非法 task_id/分类不派生，不制造放行
                continue
    return tuple(prefixes), tuple(dict.fromkeys(allowed)), tuple(assembled)


def is_fragment_scope_path(
    project_root: Path | str, task_id: str, rel_path: str
) -> bool:
    """该路径是否落在任一 fragments 面的目录或装配主文件内。

    hook 用它把「片段目录式声明」「他人片段命名声明」从允许面**剔除**：目录式
    声明 ``changelog.d/`` 会把整个片段目录前缀放行（含他人任务片段），显式声明
    ``changelog.d/task-other.added.md`` 同样不该放行。二者都属 AC3 负控对象。
    """
    prefixes, _allowed, assembled = hook_fragment_scope(project_root, task_id)
    if not prefixes:
        return False
    return (
        any(
            rel_path == prefix.rstrip("/") or rel_path.startswith(prefix)
            for prefix in prefixes
        )
        or rel_path in assembled
    )


def normalize_hook_scope_paths(
    project_root: Path | str, task_id: str, declared: list[str]
) -> list[str]:
    """把任务声明允许面归一为「非片段声明 ∪ 本任务派生精确片段路径」。

    ``declared`` 里落在片段目录/装配主文件内的条目全部剔除（含目录式声明与他人
    片段显式声明），再追加注册表为本任务现算的精确路径。顺序稳定、去重。
    """
    _prefixes, allowed, _assembled = hook_fragment_scope(project_root, task_id)
    if not _prefixes:
        return list(dict.fromkeys(declared))
    kept = [
        p for p in declared
        if p and not is_fragment_scope_path(project_root, task_id, p)
    ]
    return list(dict.fromkeys([*kept, *allowed]))

def _check_category(spec: SurfaceSpec, category: Any) -> str:
    if not isinstance(category, str) or category not in spec.categories:
        raise _error(
            f"落地面 '{spec.name}' 的分类非法：{category!r}"
            f"（可选：{', '.join(spec.categories)}）",
            surface=spec.name,
            category=str(category),
        )
    return category

def normalize_summary(summary: Any) -> str:
    """规整摘要：去首尾空白、内部空白折叠为单空格（片段必须单行）。"""
    if summary is None:
        return ""
    return " ".join(str(summary).split())

def render_line(spec: SurfaceSpec, task_id: str, summary: str) -> str:
    """按 entry 模板渲染单行片段（``- <task_id>：<summary>``）。

    验收 API 名（AC2）为 ``render_line``；旧名 ``render_entry`` 保留为别名。

    前缀去重（``task-changelog-collision-contract`` AC2）：``summary`` 已以
    ``- <task_id>：`` 开头时不再叠加第二份前缀。最终行在渲染后立即按
    :data:`MAX_ENTRY_CHARS` 预检，超长直接 ``E007`` 并给出超长字符数
    （显式摘要不做静默截断）。
    """
    tid = _check_task_id(task_id)
    text = normalize_summary(summary)
    if not text:
        raise _error(f"落地面 '{spec.name}' 的摘要不能为空", surface=spec.name, task_id=tid)
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", tid)
    if prefix and text.startswith(prefix):
        # 用户把整行（含前缀）传进来：只保留摘要部分，避免 ``- t：- t：...``。
        text = text[len(prefix):].strip()
        if not text:
            raise _error(
                f"落地面 '{spec.name}' 的摘要去掉前缀后为空",
                surface=spec.name,
                task_id=tid,
            )
    line = spec.entry.replace("{task_id}", tid).replace("{summary}", text)
    if len(line) > MAX_ENTRY_CHARS:
        overflow = len(line) - MAX_ENTRY_CHARS
        raise _error(
            f"片段行超过 {MAX_ENTRY_CHARS} 字符上限：{len(line)}（超出 {overflow}）",
            surface=spec.name,
            task_id=tid,
            code="changelog_line_too_long",
            length=len(line),
            limit=MAX_ENTRY_CHARS,
            overflow=overflow,
        )
    return line

def truncate_summary(spec: SurfaceSpec, task_id: str, summary: str) -> str:
    """把（默认来源的）摘要安全截断到片段行 ≤150 字符，供 ``done`` 兜底摘要使用。

    显式 ``--changelog-summary`` 不做截断（超长直接 ``E007``）；只有由
    ``--changes`` 首行 / 任务名派生的默认摘要才走本函数（AC4「默认 summary 可安全截断」）。
    """
    tid = _check_task_id(task_id)
    text = normalize_summary(summary)
    if not text:
        return text
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", tid)
    budget = MAX_ENTRY_CHARS - len(prefix)
    if budget <= 0:
        return text[:0]
    if len(text) <= budget:
        return text
    return text[:budget].rstrip()

def surface_descriptor(spec: SurfaceSpec) -> dict[str, Any]:
    """落地面描述（审计 / 报告用的稳定只读投影）。"""
    return {
        "name": spec.name,
        "mode": spec.mode,
        "path": spec.path,
        "dir": spec.dir or "",
    }


def _entry_prefix_variants(prefix: str) -> tuple[str, ...]:
    """模板前缀的分隔符变体：ASCII ``:`` 与全角 ``：`` 等价（D6）。"""
    variants = {prefix}
    if "：" in prefix:
        variants.add(prefix.replace("：", ":", 1))
    if ":" in prefix:
        variants.add(prefix.replace(":", "：", 1))
    return tuple(sorted(variants, key=len, reverse=True))


def normalize_entry_line(spec: SurfaceSpec, task_id: str, line: str) -> str:
    """把片段行的任务分隔符归一为目标面模板的主流写法（历史行不动）。"""
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", task_id)
    for variant in _entry_prefix_variants(prefix):
        if line.startswith(variant):
            line = prefix + line[len(variant):]
            break
    return line


def validate_fragment(spec: SurfaceSpec, task_id: str, line: str) -> None:
    """校验单行片段：单行、模板前缀、≤150 字符。

    验收 API 名（AC2）为 ``validate_fragment``；旧名 ``validate_entry`` 保留为别名。
    task-contract-format-single（D3）：**删除全角分号黑名单**——分号只是中文标点，
    把它当「多个变更点」的判据属字符黑名单，既误伤正常文案（``已完成；下一步…``），
    也不是结构判据。片段只保留结构性规则：非空 / 单行 / 模板前缀（ASCII 与全角冒号
   等价，见 :func:`normalize_entry_line`）/ 长度上限。
    """
    if not isinstance(line, str) or not line:
        raise _error("片段内容不能为空", surface=spec.name, task_id=task_id)
    if "\n" in line or "\r" in line:
        raise _error(
            "片段必须单行（一行一变更点）", surface=spec.name, task_id=task_id, detail=line[:80]
        )
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", task_id)
    if not any(line.startswith(variant) for variant in _entry_prefix_variants(prefix)):
        raise _error(
            f"片段行不符合模板前缀 {prefix!r}（ASCII/全角冒号均可）",
            surface=spec.name,
            task_id=task_id,
            detail=line[:80],
        )
    if len(line) > MAX_ENTRY_CHARS:
        raise _error(
            f"片段行超过 {MAX_ENTRY_CHARS} 字符上限：{len(line)}",
            surface=spec.name,
            task_id=task_id,
            detail=line[:80],
        )
# 旧名兼容（内部与既有调用仍可用；验收面以上方 canonical 名为准）。
render_entry = render_line
validate_entry = validate_fragment
def _atomic_write_text(path: Path, text: str) -> None:
    """经 ledger 原子写入口落盘（tmp + fsync + ``_atomic_replace`` + 目录 fsync）。
    片段与主文件的写盘统一走 ``orchd.ledger._write_text_atomic``，不再自持裸
    ``os.replace`` / 裸耐久写实现：该入口带 Windows 句柄争用有界重试，且已登记在
    ``tests/test_control_amend_atomic.py`` 的裸写登记面内（收敛而非新增落点）。
    """
    from orchd.ledger import _write_text_atomic
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(path, text)
def normalize_collision(policy: str | None) -> str:
    """归一 collision 策略：``None``/空 → ``error``；未知值 → ``E007``。"""
    value = str(policy or COLLISION_ERROR).strip().lower()
    if value not in COLLISION_POLICIES:
        raise _error(
            f"非法的 collision 策略：{policy!r}（可选：{', '.join(COLLISION_POLICIES)}）",
            code="changelog_collision_policy",
            policy=str(policy),
            allowed=list(COLLISION_POLICIES),
        )
    return value
def resolve_collision_policy(explicit: Any, allow_legacy: bool = False) -> str:
    """done 参数 → 策略：显式 ``--changelog-collision`` 优先，旧布尔旗标等价 replace。"""
    if explicit:
        return normalize_collision(explicit)
    return COLLISION_REPLACE if allow_legacy else COLLISION_ERROR
def _collision_command(task_id: str, action: str) -> str:
    if action == COLLISION_REPLACE:
        return (
            f"python .orchd/__main__.py done --task {task_id} "
            "--allow-changelog-collision"
        )
    return (
        f"python .orchd/__main__.py done --task {task_id} "
        f"--changelog-collision {action}"
    )
def _record_collision(
    project_root: Path | str,
    *,
    task_id: str,
    surface: str,
    action: str,
    path: str,
    existing: str | None = None,
    desired: str | None = None,
) -> None:
    """把 collision 处理动作写入审计流（JSONL，追加式；失败不阻断 done）。"""
    try:
        from orchd.ledger import resolve_store_dir
        store_dir = resolve_store_dir(Path(project_root) / ".orchd")
        record = {
            "event": "surface_collision",
            "task_id": task_id,
            "surface": surface,
            "action": action,
            "path": path,
            "existing": existing,
            "desired": desired,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        store_dir.mkdir(parents=True, exist_ok=True)
        with (store_dir / COLLISION_AUDIT_FILENAME).open(
            "a", encoding="utf-8", newline="\n"
        ) as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - 审计留痕失败不得阻断片段写入
        return
def _merge_append_line(spec: SurfaceSpec, task_id: str, existing: str, desired: str) -> str:
    """append 策略：把新摘要追加到既有行尾，只保留一份任务前缀。"""
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", task_id)
    tail = desired[len(prefix):].strip() if desired.startswith(prefix) else desired.strip()
    merged = f"{existing.rstrip()} {tail}".strip()
    if len(merged) > MAX_ENTRY_CHARS:
        overflow = len(merged) - MAX_ENTRY_CHARS
        raise _error(
            f"片段行超过 {MAX_ENTRY_CHARS} 字符上限：{len(merged)}（超出 {overflow}）",
            surface=spec.name,
            task_id=task_id,
            code="changelog_line_too_long",
            length=len(merged),
            limit=MAX_ENTRY_CHARS,
            overflow=overflow,
        )
    validate_fragment(spec, task_id, merged)
    return merged
def write_fragment(
    project_root: Path | str,
    spec: SurfaceSpec,
    task_id: str,
    category: str,
    summary: str,
    *,
    collision: str | None = COLLISION_ERROR,
) -> dict[str, Any]:
    """写一条片段（幂等：同内容视为已存在；冲突按 ``collision`` 策略处理）。
    ``collision``（``task-changelog-collision-contract``）：
    - ``error``（默认）：同分类不同内容 → ``E007``（字段级 code + 冲突路径 +
      可执行命令）；跨分类始终 ``E007``（同任务同落地面唯一，AC3 不变）。
    - ``replace``：重写既有片段为本内容（幂等，仅当内容不同才落盘）。
    - ``append``：把新摘要追加到既有行尾（单行、只保留一份任务前缀），
      合并后仍受 150 字符上限约束。
    Returns:
        ``{"path": 仓库相对路径, "created": 是否新写, "line": 片段行,
        "action": created|idempotent|replace|append}``。
    """
    policy = normalize_collision(collision)
    tid = _check_task_id(task_id)
    rel_path = fragment_rel_path(spec, tid, category)
    line = render_entry(spec, tid, summary)
    validate_entry(spec, tid, line)
    root = Path(project_root)
    path = root / rel_path
    # 同任务同 fragments 面唯一（设计 §5）：同内容幂等，跨分类/不同内容按策略。
    existing = _existing_fragment_for(root, spec, tid)
    if existing is not None:
        if existing.category == category and existing.line.strip() == line.strip():
            return {
                "path": existing.rel_path,
                "created": False,
                "line": line,
                "action": "idempotent",
            }
        if existing.category != category:
            # D7-2（task-error-envelope-semantics）：落地面冲突独立判别键 +
            # 可执行 hint。分类由 done 单通道决定（rules/surfaces.md §3 禁手改/
            # 手删片段），hint 给出按既有分类重跑的完整命令，避免调用方把本码
            # 误判为状态机 E007（通用模板含 <current>/<event_type> 等占位符）。
            redirect = (
                f"python .orchd/__main__.py done --task {tid} "
                f"--changelog-category {existing.category} "
                "--allow-changelog-collision"
            )
            raise _error(
                f"同一任务在每个落地面只能有一条片段：{tid} 已有 {existing.rel_path}"
                f"（分类 {existing.category}），不能再写 {rel_path}（分类 {category}）",
                code="changelog_landing_conflict",
                reason="changelog_landing_conflict",
                hint=(
                    f"片段分类由 done 单通道决定：本任务已落在分类 {existing.category}"
                    f"（{existing.rel_path}），按既有分类重跑即可写入——{redirect}；"
                    "若既有片段分类确属错误，禁止手写/手改/手删片段文件"
                    "（rules/surfaces.md §3），由引擎侧处置后再 done"
                ),
                command=redirect,
                path=rel_path,
                existing=existing.rel_path,
                existing_category=existing.category,
                desired_category=category,
            )
        return _handle_collision(
            root,
            spec,
            tid,
            existing.rel_path,
            existing.line.strip(),
            line,
            policy,
            category=category,
        )
    if path.exists():
        try:
            current = path.read_text(encoding=FRAGMENT_ENCODING)
        except (OSError, UnicodeDecodeError) as exc:
            raise _error(f"既有片段不可读：{rel_path}", path=rel_path, detail=str(exc)) from exc
        current_line = current.strip()
        if current == line + "\n" or current.strip() == line.strip():
            return {"path": rel_path, "created": False, "line": line, "action": "idempotent"}
        return _handle_collision(
            root,
            spec,
            tid,
            rel_path,
            current_line,
            line,
            policy,
            category=category,
            raw=current,
        )
    _atomic_write_text(path, line + "\n")
    return {"path": rel_path, "created": True, "line": line, "action": "created"}
def _handle_collision(
    root: Path,
    spec: SurfaceSpec,
    task_id: str,
    rel_path: str,
    existing: str,
    desired: str,
    policy: str,
    *,
    category: str,
    raw: str | None = None,
) -> dict[str, Any]:
    """既有片段与本次内容不同时按策略处理（审计 + 落盘）。"""
    if policy == COLLISION_ERROR:
        _record_collision(
            root,
            task_id=task_id,
            surface=spec.name,
            action="error",
            path=rel_path,
            existing=existing,
            desired=desired,
        )
        raise _error(
            f"片段已存在且内容不同：{rel_path}",
            code="changelog_collision",
            path=rel_path,
            existing=existing,
            desired=desired,
            command=_collision_command(task_id, COLLISION_REPLACE),
            hint=(
                "选择处理策略：--allow-changelog-collision（等价 replace）重写；"
                "--changelog-collision append 追加到既有行尾；"
                "保持默认 error 则先手工确认既有片段"
            ),
        )
    if raw is not None and raw.strip().count("\n") > 0:
        # 既有片段本身多行/非法：append 无法保证单行契约，要求 replace。
        raise _error(
            f"既有片段格式非法，append 无法合并：{rel_path}",
            code="changelog_collision_invalid",
            path=rel_path,
            existing=existing[:120],
            command=_collision_command(task_id, COLLISION_REPLACE),
        )
    target = desired
    action = COLLISION_REPLACE
    if policy == COLLISION_APPEND:
        target = _merge_append_line(spec, task_id, existing, desired)
        action = COLLISION_APPEND
    path = Path(root) / rel_path
    previous = raw
    if previous is None:
        try:
            previous = path.read_text(encoding=FRAGMENT_ENCODING)
        except (OSError, UnicodeDecodeError):  # pragma: no cover - 读取失败退回已知行
            previous = existing + "\n"
    _atomic_write_text(path, target + "\n")
    _record_collision(
        Path(root),
        task_id=task_id,
        surface=spec.name,
        action=action,
        path=rel_path,
        existing=existing,
        desired=target,
    )
    return {
        "path": rel_path,
        "created": False,
        "line": target,
        "action": action,
        "category": category,
        "previous": previous,
    }
