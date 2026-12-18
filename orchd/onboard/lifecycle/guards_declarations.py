"""guards 的文档声明与落地预检叶域（自 guards.py 拆出）。"""
from __future__ import annotations
from pathlib import Path
from typing import Any
from orchd.contracts.responses import HINT_KEY, TASK_ID_KEY
from orchd.errors import ErrorCode, NotApplicableError, OrchdError
from orchd.gitops import GUARD_STATUS_FAILED, GUARD_STATUS_NOT_APPLICABLE, main_worktree_root

def _wrap(name):
    def call(*a, **k):
        from orchd.onboard.lifecycle import guards as _m
        return getattr(_m, name)(*a, **k)
    return call

_git_baseline_measurable = _wrap("_git_baseline_measurable")
_docs_changed_paths = _wrap("_docs_changed_paths")

def _surface_landing_guidance(
    project_root: Path,
    task_id: str,
) -> tuple[str, str, str]:
    """按 surfaces 注册表生成 E039 落地提示、目标路径与修复命令。"""
    from orchd import surfaces

    entry = "python .orchd/__main__.py"
    fallback_path = "CHANGELOG.md"
    try:
        specs = surfaces.load_surfaces(project_root)
    except (OrchdError, OSError):
        # 注册表非法/不可读：无非是配置问题，回退旧提示即可（不吞真实编程错误）。
        specs = {}
    spec = specs.get("changelog")
    if spec is None:
        hint = (
            f"落地面 changelog 配置缺失或不可读：先运行 `{entry} surfaces validate` 排查配置；"
            f"若仍使用默认 {fallback_path}，在本任务分支 `[Unreleased]` 分区补一行含 `{task_id}` "
            "的语义化条目后重跑 done（本预检先于 验证与自动提交，未产生任何提交）。"
        )
        command = f"{entry} surfaces validate"
        return hint, fallback_path, command

    path = spec.path or fallback_path
    if spec.mode == "generated":
        display = surfaces.generator_command(spec.generator) or "注册表声明的生成器"
        hint = (
            f"落地面 `{path}` 为 generated 模式（由 `{display}` 生成，禁止手改）："
            f"先运行生成器并提交生成结果（使 `{task_id}` 在册）后重跑 done"
            "（本预检先于 验证与自动提交，未产生任何提交）。"
        )
        command = surfaces.declaration_fix_command(
            task_id, mode="generated", path=path,
            generator=spec.generator, entry=entry)
        return hint, path, command
    if spec.mode != "fragments":
        # amend 必须回主工作树（worktree 内无 _master.json），走单一源命令生成器。
        try:
            main_wt = str(main_worktree_root(project_root))
        except Exception:  # noqa: BLE001 - 指引降级：给出占位路径即可
            main_wt = "<主工作树路径>"
        if spec.mode == "snapshot":
            fix_body = surfaces.declaration_fix_command(
                task_id, mode="snapshot", path=path,
                delta_dir=spec.delta_dir, entry=entry)
            command = f'cd "{main_wt}"; {fix_body}'
            delta_dir = (spec.delta_dir or ".orchd/shared/deps.d").rstrip("/")
            target = f"{delta_dir}/{task_id}.json"
            hint = (
                f"落地面 `{path}` 为 snapshot 模式：任务分支只写增量 `{target}`（不改 `{path}`），"
                f"并确保该增量在 files_to_edit 声明后重跑 done；若尚未声明，先在主工作树执行 "
                f"`{command}` 再补内容（本预检先于 验证与自动提交，未产生任何提交）。"
            )
            return hint, path, command
        try:
            from orchd.guide import amend_mainwt_command

            amend_cmd = amend_mainwt_command(task_id, main_wt, files=[path])
        except Exception:  # noqa: BLE001 - 指引降级：给出占位路径即可
            amend_cmd = (
                f'cd "{main_wt}"; {entry} amend --task {task_id} '
                f"--files-to-edit {path}"
            )
        hint = (
            f"落地面 `{path}` 为 {spec.mode} 模式：在本任务分支更新 `{path}` "
            f"使 `{task_id}` 在册后重跑 done；该共享面未在 files_to_edit 声明时，先在主工作树执行 "
            f"`{amend_cmd}` 再补内容（本预检先于 验证与自动提交，未产生任何提交）。"
        )
        return hint, path, amend_cmd

    fragment_dir = spec.dir or "changelog.d"
    filename = spec.filename or "{task_id}.{category}.md"
    rendered_name = filename.replace("{task_id}", task_id).replace(
        "{category}", "<category>")
    fragment_path = f"{fragment_dir}/{rendered_name}"
    entry_template = spec.entry or "- {task_id}：{summary}"
    entry_line = entry_template.replace("{task_id}", task_id).replace("{summary}", "<摘要>")
    categories = "、".join(spec.categories or ())
    payload = (
        '{"surface":"changelog","category":"<category>","summary":"<摘要>"}'
    )
    entry_example = (
        f"{entry} done --task {task_id} --surface-entry '{payload}'"
    )
    command = (
        f'{entry} done --task {task_id} --changelog-category <category> '
        '--changelog-summary "<摘要>"'
    )
    hint = (
        f"落地面 `{path}` 为 fragments 模式（片段目录 `{fragment_dir}`，每次 done 写一条片段）："
        f"在本任务分支写片段 `{fragment_path}`，内容为单行 `{entry_line}`"
        f"（分类：{categories}）；或直接 `{command}`（等价 "
        f"`{entry_example}`）让引擎写片段。不要手工编辑 {path}，汇总由 "
        f"`{entry} surfaces assemble` 完成；本预检先于 验证与自动提交，"
        "未产生任何提交。"
    )
    return hint, path, command


def _surface_landing_hint(
    project_root: Path,
    task_id: str,
) -> tuple[str, str]:
    """按 surfaces 注册表生成 E039 落地提示（task-shared-surface-guard-hint）。"""
    hint, path, _command = _surface_landing_guidance(project_root, task_id)
    return hint, path

def _prevalidate_task_fragments(project_root: Path, task_id: str) -> tuple[str, ...]:
    """done 前置：本任务已存在的片段先跑 ``validate_fragment``（D5-1 片段单入口）。

    引擎渲染通道本来就在 ``write_fragment`` 里校验，但 agent **手写**的
    ``changelog.d/<task>.<category>.md`` 此前没有任何校验：超长/缺前缀/多行会被
    扫描器记为 invalid → ``recorded=False`` → done 只抛 E039「将不在册」，真实原因
    被吞。这里在任何「是否在册」判定之前先逐行校验本任务片段，失败按既有 E007
    抛出并带 ``path`` / ``line`` / ``reason``（E039 判据本身不改）。
    """
    from orchd import surfaces

    try:
        specs = surfaces.load_surfaces(project_root)
    except (OrchdError, OSError):
        # 注册表不可读本身由其它门禁报错；此处只做片段预校验，不吞真实编程错误。
        return ()
    checked: list[str] = []
    for spec in specs.values():
        checked.extend(surfaces.validate_task_fragments(project_root, spec, task_id))
    return tuple(checked)

def _guard_landing_precheck(
    project_root: Path | None,
    task_id: str,
    degraded_guards: list[dict[str, Any]],
) -> None:
    """落地台账预检（task-engine-defect-fix-unified-u9，done 前置，E039 通道）。

    判据与 merge 后审计**同源**：一律经 ``orchd.report.audit._changelog_landing_gaps``
    这唯一 helper（禁止本处复制 CHANGELOG / git 遍历判据）。区别只在时点与投影：
    本预检在 验证与自动提交**之前**跑，把「合入后 CHANGELOG 缺行」提前到 done
    前暴露（u4 事务语义：预检失败不产生任何提交）。

    只判「本任务」缺口（``incoming_missing``）；历史落地缺口不在此阻断——存量欠账
    若也拦，会让全部任务被历史锁死，历史面由 merge 审计注解 + 收口卡清算。

    走 E039 通道 + ``details.rule="landing_precheck"`` 分流（drift_closure /
    subpackage_entry 的既有先例：不新增错误码）。

    D5-1：在判「是否在册」之前先校验本任务片段（``_prevalidate_task_fragments``），
    手写片段的超长/缺前缀/多行因此报 E007 + 行号与真实原因，而不是退化成 E039。
    """
    if project_root is None:
        return
    _prevalidate_task_fragments(Path(project_root), task_id)
    from orchd.report.audit import _changelog_landing_gaps

    gaps = _changelog_landing_gaps(project_root, incoming_task_id=task_id)
    pending = [g for g in gaps if g.get("incoming_missing")]
    if not pending:
        return
    gap = pending[0]
    hint, surface_path, command = _surface_landing_guidance(project_root, task_id)
    raise OrchdError(
        ErrorCode.E039,
        f"landing_precheck: 落地任务 '{task_id}' 将不在 {surface_path} 在册",
        [{
            TASK_ID_KEY: task_id,
            "rule": "landing_precheck",
            "path": gap.get("path"),
            "task_ids": gap.get("task_ids", []),
            "command": command,
            HINT_KEY: hint,
        }],
    )


def _guard_docs_declarations(
    project_root: Path | None,
    task_def: dict[str, Any],
    task_id: str,
    files_to_edit: list[str],
    degraded_guards: list[dict[str, Any]],
    changed: list[str] | None = None,
) -> None:
    """生成产物声明门禁（task-docsgen-gate，done 前置，E039 通道）。

    判据（只对 ``sync=done`` 的产物；``merge`` 产物由合并入口单写，done 不抢写）：

    * 真源命中改动集 ⇒ 临时重生成并与磁盘比对（``block`` 只比生成区段）；
    * 内容变化且产物未在 ``files_to_edit`` 声明 ⇒ ``gate=hard`` 阻断（E039
      ``rule="docs_declaration"``），``gate=warn`` 只记 ``degraded_guards``；
    * 内容未变但产物已声明 ⇒ 记 warning「建议移除声明」（防幽灵声明）；
    * 生成器/产物读取异常 ⇒ 降级留痕（E030），不阻断 done（fail-open 同族纪律）。

    只消费 ``changed``（分支 diff ∪ 工作树改动），不写盘、不起子进程。
    """
    if project_root is None:
        return
    from orchd.repo_role import is_engine_repo

    # 引擎仓门禁（同 drift / generated 家族口径）：宿主/测试临时仓没有生成器真源
    # 目录结构，硬套会把普通任务误判为「产物未声明」；宿主文档走只读快照 check。
    if not is_engine_repo(Path(project_root)):
        return
    try:
        from orchd import docs_manifest
        from orchd.docsgen import blocks

        entries, problems = docs_manifest.resolve_manifest()
    except Exception as exc:  # noqa: BLE001 - 清单不可读 ⇒ 降级留痕不阻断
        from orchd.gitops import GUARD_STATUS_FAILED, record_degraded_guard

        record_degraded_guard(
            degraded_guards,
            guard_name="docs_declaration",
            status=GUARD_STATUS_FAILED,
            reason="文档产物清单不可读，本次未做声明判定",
            error=f"{type(exc).__name__}: {exc}",
            context={TASK_ID_KEY: task_id},
            hint="确认 orchd.docs_manifest 可导入后重试 done",
        )
        return
    from orchd.gitops import (
        GUARD_STATUS_FAILED,
        record_degraded_guard,
    )
    from orchd.pool import _is_path_covered

    if problems:
        record_degraded_guard(
            degraded_guards,
            guard_name="docs_declaration",
            status=GUARD_STATUS_FAILED,
            reason="文档产物清单配置非法，本次未做声明判定",
            context={TASK_ID_KEY: task_id, "problems": problems},
            hint="修正 orchd/docs_manifest.py 后重试 done",
        )
        return
    if changed is None:
        changed, measurable = _docs_changed_paths(Path(project_root), task_id)
        if not measurable:
            # 不可测（无 git 且快照基线缺失 / 后端异常）：回退声明并留痕，禁止静默放行。
            changed = list(files_to_edit or ())
            record_degraded_guard(
                degraded_guards,
                guard_name="docs_declaration",
                status=GUARD_STATUS_NOT_APPLICABLE,
                reason="改动集不可测（无 git/快照基线），回退声明的 files_to_edit 判定",
                context={TASK_ID_KEY: task_id, "fallback": "files_to_edit"},
                hint="确认任务基线（claim 快照或 git 分支）可解析后重试 done",
            )
    declared = {
        str(path).replace("\\", "/").strip().removeprefix("./")
        for path in (files_to_edit or ())
    }
    root = Path(project_root)
    for entry in entries:
        if docs_manifest.sync_point(entry) != "done":
            continue
        if not docs_manifest.matches_sources(entry, changed):
            continue
        is_declared = any(_is_path_covered(path, entry.artifact) for path in declared)
        try:
            expected = docs_manifest.generator_for(entry.generator)
            expected_text = expected() if callable(expected) else None
            if expected_text is None:
                raise RuntimeError(f"生成器不可用：{entry.generator}")
            path = root / entry.artifact
            disk = path.read_text(encoding="utf-8") if path.is_file() else None
            if entry.kind == "block" and disk is not None:
                try:
                    actual = blocks.extract_block(disk, entry.id)
                except blocks.BlockError:
                    # 标记非法 = 产物不可用 ⇒ 按「与生成结果不同」处理（走声明/档位判定）。
                    actual = None
            else:
                actual = disk if entry.kind == "file" else None
        except Exception as exc:  # noqa: BLE001 - 单产物求值/读取异常降级留痕
            record_degraded_guard(
                degraded_guards,
                guard_name="docs_declaration",
                status=GUARD_STATUS_FAILED,
                reason=f"产物 {entry.artifact} 重生成比对失败，本次未判定",
                error=f"{type(exc).__name__}: {exc}",
                context={TASK_ID_KEY: task_id, "artifact_id": entry.id},
                hint="确认生成器可导入且产物可读后重试 done",
            )
            continue
        if actual != expected_text:
            if is_declared:
                continue
            detail = {
                TASK_ID_KEY: task_id,
                "rule": "docs_declaration",
                "artifact_id": entry.id,
                "artifact": entry.artifact,
                "gate": entry.gate,
                HINT_KEY: (
                    f"真源已变更且 {entry.artifact} 重生成结果不同；先运行 "
                    f"`python .orchd/__main__.py docs write --changed <真源路径>` 写回，"
                    "再在主工作树用 amend 把该产物补进 files_to_edit 后重试 done"
                ),
            }
            if entry.gate == "hard":
                raise OrchdError(
                    ErrorCode.E039,
                    "docs_declaration_gap: 真源已变更但生成产物未声明",
                    [detail],
                )
            record_degraded_guard(
                degraded_guards,
                guard_name="docs_declaration",
                status=GUARD_STATUS_NOT_APPLICABLE,
                reason=f"G1 产物 {entry.artifact} 变化未声明（warn 档：仅提示）",
                context=detail,
                hint=detail[HINT_KEY],
            )
            continue
        if is_declared:
            record_degraded_guard(
                degraded_guards,
                guard_name="docs_declaration",
                status=GUARD_STATUS_NOT_APPLICABLE,
                reason=f"声明了 {entry.artifact} 但重生成结果与磁盘一致，建议移除该声明",
                context={
                    TASK_ID_KEY: task_id,
                    "artifact_id": entry.id,
                    "artifact": entry.artifact,
                },
                hint="该产物无内容变化；移除 files_to_edit 中的幽灵声明可减少无谓 diff",
            )
