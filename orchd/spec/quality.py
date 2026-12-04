"""orchd/spec/quality.py — 质量校验与终态告警豁免域（W4-S3 拆分，纯搬移）。

来源：``orchd/spec/__init__.py``（起点 204aaa5a）的 L375-774：validate_quality /
终态豁免表 / 告警过滤
拆分记录见 design/file-split-program-20261015.md §4.5.3。

依赖方向：quality.py → errors.py / spec.declarations / spec.schema / spec.structure /
spec.quality_terms / spec.verify_cmd。
"""

from typing import Any

from orchd.contracts.task_schema import (
    ACCEPTANCE_CRITERIA_FIELD,
    BRIEF_FIELD,
    DESIGN_ID_FIELD,
    DESIGN_TIER_EFFECTIVE_FIELD,
    DESIGN_TIER_FIELD,
    ESTIMATED_HOURS_FIELD,
    EXEMPT_FILES_FIELD,
    FILES_TO_EDIT_FIELD,
    FILES_TO_READ_FIELD,
    ID_FIELD,
    KIND_FIELD,
    RISK_FLAGS_FIELD,
    VERIFY_COMMAND_FIELD,
)
from orchd.errors import ErrorCode, OrchdError
from orchd.spec.declarations import (
    PATH_STATE_EXISTS,
    PATH_STATE_GHOST,
    PATH_STATE_TRACKED_DELETED,
    declared_path_exists,
    derive_related_test_files_wide,
    git_tracked_files,
    path_state,
)
from orchd.spec.quality_terms import (
    _DECL_COUNT_RE,
    _FACE_AC_MAX_CHARS,
    _FACE_AC_TARGET_CHARS,
    _FACE_MIN_BRIEF_CHARS_L1,
    _GRANULARITY_MAX_AC,
    _GRANULARITY_MAX_FILES,
    _GRANULARITY_MAX_HOURS,
    _STRUCTURAL_TERM_ALLOWLIST,
    _STRUCTURAL_TERM_RE,
    _VAGUE_WORDS,
    _VAGUE_WORDS_WHITELIST,
    _ac_repo_claim,
    _build_term_corpus,
    _is_doc_task,
    _project_root_from_master,
    _tests_root_from_master,
    _verify_command_path_tokens,
    _verify_has_grep,
    _verify_has_repo_grep,
    _verify_has_run_ref,
)
from orchd.spec.schema import jsonschema_available
from orchd.spec.structure import Master, ValidationError
from orchd.spec.verify_cmd import (
    _basetemp_platform_issues,
    _runs_pytest,
    _verify_unsafe_reasons,
)


def _face_effective_tier(task: dict[str, Any]) -> str:
    """卡面告警用的生效分级：``max(compute_tier(写集), 声明值)``。

    只在 brief 检查里用；分级判据本身仍归 ``orchd.design.policy``（这里不复制
    阈值，只复用函数），局部 import 避免 quality → design → quality 的环。
    """
    from orchd.design.policy import compute_tier

    computed = compute_tier(
        task.get(FILES_TO_EDIT_FIELD) or [],
        task.get(RISK_FLAGS_FIELD) or (),
    )
    declared = str(
        task.get(DESIGN_TIER_FIELD)
        or task.get(DESIGN_TIER_EFFECTIVE_FIELD)
        or ""
    ).strip().upper()
    rank = {"L1": 1, "L2": 2, "L3": 3}
    return max((computed, declared), key=lambda tier: rank.get(tier, 0))


def validate_quality(
    master: Master,
    terminal_ids: frozenset[str] | None = None,
) -> list[ValidationError]:
    """任务定义质量校验（弱 LLM 兜底）。

    加法式校验：不改变 validate_structure / validate_references 的既有行为，
    仅在它们之后追加质量层面的告警。

    校验项：
    1. E022 —— verify_command 缺失（warning；代码类任务在 amend 注册点按
       ``_is_doc_task`` 判定阻断，文档/基础设施类仅 warning）。
    2. E023 —— acceptance_criteria 含模糊词（warning），白名单豁免常见可验证语义。
    3. E037 —— verify_command 引用的仓库内路径既未声明（files_to_edit /
       exempt_files）又不存在 → 阻断级：声明口径一致性（task-decl-consistency-error-code；
       终态任务由调用方按 TERMINAL_EXEMPT_QUALITY_CODES 豁免）。
    4. E038 —— brief 的「files_to_edit 控 N」与实际声明数不一致 → warning
       （同任务；**非拆分建议**，专用码从 E029 拆出）。
    5. E040 —— AC 声称「零残留 / 全仓」可判定性质但 verify_command 无对应
       grep 覆盖 → warning（全仓声称要求 repo 级 grep，文件级不算；manual 类跳过）。
    6. E024 / E026 / E029 其余项 —— 见各代码块内注释（basetemp / 测试连带 / 粒度锚点）。
    7. E061 —— ``files_to_read`` 中 ``priority=must_read`` 条目缺 ``hint`` → warning
       （卡面完备性；``reference`` 条目不查，终态豁免。task-card-face-warnings）。
    8. E062 —— kind=implementation 且生效分级 L1 的 ``brief`` 去空白后不足 80 字 →
       warning（L2/L3 有设计文档承载，不查；终态豁免。task-card-face-warnings）。
    9. D7-4 —— jsonschema 缺依赖时结构校验 fail-closed：本函数入口即抛 E003
       阻断（不再记 E030 warning 跳过；依赖见 pyproject.toml 的 jsonschema>=4.20，
       宿主机须 pip install jsonschema 或 pip install -e .）。

    Args:
        master: 任务池 master。
        terminal_ids: 终态（completed/cancelled）任务 id 集合（P2-2 模式，
            task-validate-terminal-quiet）：集合内任务跳过 E026/E027（已关闭
            任务的缺陷不再重复上报）；为 None/空时行为与旧版完全一致。其余
            终态豁免码（E023/E029/E037/E038）仍由调用方经
            :func:`filter_terminal_quality_warnings` 处理，本函数不扩大口径。

    Returns:
        ValidationError 列表（E022/E023/E024/E026/E027/E029/E037/E038/E040…）；
        合法时返回空列表。

    Raises:
        OrchdError: E003 —— jsonschema 缺依赖（fail-closed，见校验项 7）。
    """
    # D7-4（task-error-envelope-semantics）：结构校验 fail-closed。
    # jsonschema 是引擎运行依赖（pyproject.toml 声明 jsonschema>=4.20），缺失时
    # validate_structure 会跳过整段 schema 校验——此前的 E030 warning 降级让
    # 「校验没在跑」与「校验通过」在响应里长得一样。改为阻断：质量校验一进场即
    # 抛 E003（schema 校验不可用），validate CLI 因此非零退出、amend 注册门禁
    # 同样被挡，宿主须先装依赖（pip install jsonschema 或 pip install -e .）。
    # 检测点仍是 ``jsonschema_available``，单测可 monkeypatch 模拟缺库。
    if not jsonschema_available():
        raise OrchdError(
            ErrorCode.E003,
            "结构校验不可用：jsonschema 缺依赖（fail-closed 阻断，不再降级跳过）",
            [{
                "reason": "structure_check_unavailable",
                "hint": (
                    "jsonschema 是引擎运行依赖（pyproject.toml 已声明）："
                    "pip install jsonschema（或 pip install -e .）后重跑同一命令"
                ),
                "command": "pip install jsonschema",
                "path": "$.schema_version",
            }],
        )
    errors: list[ValidationError] = []
    tasks = master.tasks
    # 声明路径存在性的解析基准（校验①用）：与 E026 的 tests/ 推导同源，单一真源。
    project_root = _project_root_from_master(master)

    # task-ac-term-resolvability：结构术语候选预扫描（纯正则、零 IO）。无候选时
    # 不建语料、不走文件系统，行为与旧版逐字一致。
    _term_candidates: dict[tuple[int, int], list[str]] = {}
    for _i, _t in enumerate(tasks):
        for _j, _ac in enumerate(_t.get(ACCEPTANCE_CRITERIA_FIELD, []) or []):
            if not isinstance(_ac, str):
                continue
            _seen: set[str] = set()
            _uniq: list[str] = []
            for _h in _STRUCTURAL_TERM_RE.findall(_ac):
                if _h not in _seen:
                    _seen.add(_h)
                    _uniq.append(_h)
            if _uniq:
                _term_candidates[(_i, _j)] = _uniq
    _term_corpus: str | None = None

    def _corpus() -> str:
        nonlocal _term_corpus
        if _term_corpus is None:
            _term_corpus = _build_term_corpus(project_root) if _term_candidates else ""
        return _term_corpus

    # task-engine-defect-fix-unified-u1 AC3：E026 消费 declarations.path_state 的
    # 单一四态分类——tracked-deleted（声明的是删除目标）不要求配套测试；ghost
    # （磁盘不存在且未被跟踪）保持预警并附撤回出路。"跟踪索引"只在首次遇到磁盘
    # 缺失的声明路径时拉一次（git 子进程开销量级与一次校验相同），全存在时零开销；
    # git 不可用则降级为 exists/ghost 两态（tracked-deleted 退化为 ghost，仍有提示）。
    _decl_tracked: set[str] | None = None
    _decl_tracked_ready = False

    def _decl_state(decl_path: str) -> str:
        nonlocal _decl_tracked, _decl_tracked_ready
        if declared_path_exists(decl_path, project_root):
            return PATH_STATE_EXISTS
        if not _decl_tracked_ready:
            _decl_tracked_ready = True
            _decl_tracked = git_tracked_files(project_root)
        return path_state(decl_path, project_root, tracked_files=_decl_tracked)

    for i, t in enumerate(tasks):
        tid = t.get(ID_FIELD, "")
        # F6（task-validate-terminal-quiet，P2-2 同式）：终态任务跳过 E026/E027。
        terminal = tid in (terminal_ids or frozenset())

        # E022: verify_command 必填
        # R5（task-constraint-quality-checks）：缺 verify_command 是否阻断，取决于任务类型。
        #   代码类（files_to_edit 含非文档文件）→ amend 注册点阻断；
        #   文档/基础设施类（全部文档后缀）→ 维持 warning。
        verify_cmd = t.get(VERIFY_COMMAND_FIELD)
        if not verify_cmd or (isinstance(verify_cmd, str)
                              and not verify_cmd.strip()):
            is_code = not _is_doc_task(t)
            errors.append(
                ValidationError(
                    code=ErrorCode.E022,
                    path=f"$.tasks[{i}].verify_command",
                    message=
                    (f"task '{tid}' missing verify_command (required for automated validation)"
                     +
                     ("" if not is_code else "；代码类任务缺 verify_command，注册被阻断")),
                ))

        # R4（task-constraint-quality-checks）：任务拆解粒度启发式越界（warning 级）。
        # 越界即提示拆分，不做注册阻断（触碰 §9.2 内容域，硬阻断留待人工决策）。
        files_edit = [
            f for f in (t.get(FILES_TO_EDIT_FIELD) or []) if isinstance(f, str)
        ]
        if len(files_edit) > _GRANULARITY_MAX_FILES:
            errors.append(
                ValidationError(
                    code=ErrorCode.E029,
                    path=f"$.tasks[{i}].files_to_edit",
                    message=
                    (f"task '{tid}' files_to_edit 数量 {len(files_edit)} 超过粒度锚点 "
                     f"{_GRANULARITY_MAX_FILES}（建议拆分，warning 不阻断）"),
                ))
        # E038（task-decl-consistency-error-code）：brief 的数量口径
        # 「files_to_edit 控 N」与实际声明数不一致 → warning（不阻断，**非拆分建议**）。
        # 专用码从 E029 拆出，避免与「粒度越界/建议拆分」语义串味。
        brief_text = t.get(BRIEF_FIELD)
        if isinstance(brief_text, str) and brief_text:
            count_m = _DECL_COUNT_RE.search(brief_text)
            if count_m and int(count_m.group(1)) != len(files_edit):
                errors.append(
                    ValidationError(
                        code=ErrorCode.E038,
                        path=f"$.tasks[{i}].brief",
                        message=(
                            f"task '{tid}' brief 声明的 files_to_edit 数量口径 "
                            f"{count_m.group(1)} 与实际声明 {len(files_edit)} 不一致"
                            "（warning 不阻断；此处非拆分建议：请对齐 brief 文案与声明集合）"),
                    ))

        est_hours = t.get(ESTIMATED_HOURS_FIELD)
        if isinstance(est_hours,
                      (int, float)) and est_hours > _GRANULARITY_MAX_HOURS:
            errors.append(
                ValidationError(
                    code=ErrorCode.E029,
                    path=f"$.tasks[{i}].estimated_hours",
                    message=(
                        f"task '{tid}' estimated_hours {est_hours} 超过粒度锚点 "
                        f"{_GRANULARITY_MAX_HOURS}（建议拆分，warning 不阻断）"),
                ))
        ac_list2 = [
            a for a in (t.get(ACCEPTANCE_CRITERIA_FIELD) or [])
            if isinstance(a, str)
        ]
        if len(ac_list2) > _GRANULARITY_MAX_AC:
            errors.append(
                ValidationError(
                    code=ErrorCode.E029,
                    path=f"$.tasks[{i}].acceptance_criteria",
                    message=
                    (f"task '{tid}' acceptance_criteria 数量 {len(ac_list2)} 超过粒度锚点 "
                     f"{_GRANULARITY_MAX_AC}（建议拆分，warning 不阻断）"),
                ))

        # E029 家族·内容密度（task-card-face-warnings）：AC 条数不超也可能写成
        # 千字长文。600 是目标线、800 是异常线，故只在超 800 时告警。
        ac_chars = sum(len(a.strip()) for a in ac_list2)
        if ac_chars > _FACE_AC_MAX_CHARS:
            errors.append(
                ValidationError(
                    code=ErrorCode.E029,
                    path=f"$.tasks[{i}].acceptance_criteria",
                    message=
                    (f"task '{tid}' acceptance_criteria 总长 {ac_chars} 字超过异常线 "
                     f"{_FACE_AC_MAX_CHARS}（目标 ≤{_FACE_AC_TARGET_CHARS}；超线须在 brief 说明不可拆理由，"
                     "warning 不阻断）"),
                ))

        # E061（task-card-face-warnings）：``must_read`` 是「必须读」的投影面，
        # 缺 hint 等于让执行者自己猜「为什么读」；``reference`` 属可选补充，不查。
        for j, read_entry in enumerate(t.get(FILES_TO_READ_FIELD) or []):
            if not isinstance(read_entry, dict):
                continue
            if str(read_entry.get("priority") or "") != "must_read":
                continue
            if str(read_entry.get("hint") or "").strip():
                continue
            errors.append(
                ValidationError(
                    code=ErrorCode.E061,
                    path=f"$.tasks[{i}].files_to_read[{j}].hint",
                    message=
                    (f"task '{tid}' files_to_read[{j}] 是 must_read 但缺 hint"
                     "（说明这份文件在卡里承担什么；warning 不阻断）"),
                ))

        # E062（task-card-face-warnings）：L1 没有设计文档兜底，brief 是唯一
        # 说明「做什么」的载体；不足 80 字按卡面过薄计。判据是「brief 字段存在
        # 且为字符串」，纯空白串同样计入（全空白能绕过 schema 的 minLength=1，
        # 若先按真值短路就漏判）。
        raw_brief = t.get(BRIEF_FIELD)
        brief_text = str(raw_brief if raw_brief is not None else "").strip()
        if (isinstance(raw_brief, str)
                and str(t.get(KIND_FIELD) or "implementation")
                == "implementation"
                and _face_effective_tier(t) == "L1"
                and len(brief_text) < _FACE_MIN_BRIEF_CHARS_L1):
            errors.append(
                ValidationError(
                    code=ErrorCode.E062,
                    path=f"$.tasks[{i}].brief",
                    message=
                    (f"task '{tid}' brief 仅 {len(brief_text)} 字，低于 L1 卡面下限 "
                     f"{_FACE_MIN_BRIEF_CHARS_L1}（补齐问题/做法/边界；warning 不阻断）"),
                ))

        # E023: acceptance_criteria 模糊词检测
        ac_list = t.get(ACCEPTANCE_CRITERIA_FIELD, [])
        for j, ac in enumerate(ac_list):
            if not isinstance(ac, str):
                continue
            # 检查白名单豁免
            if any(phrase in ac for phrase in _VAGUE_WORDS_WHITELIST):
                continue
            # 检查模糊词
            for vague in _VAGUE_WORDS:
                if vague in ac:
                    errors.append(
                        ValidationError(
                            code=ErrorCode.E023,
                            path=f"$.tasks[{i}].acceptance_criteria[{j}]",
                            message=
                            f"task '{tid}' acceptance_criteria[{j}] contains vague term '{vague}' (use quantifiable criteria)",
                        ))
                    break  # 一条 AC 只报一次
            else:
                # 无模糊词命中 → 结构术语可解析性（task-ac-term-resolvability，
                # 并入 E023 家族：同一条 AC 只报一次，去重不叠加）。
                for _term in _term_candidates.get((i, j), []):
                    if _term in _STRUCTURAL_TERM_ALLOWLIST:
                        continue
                    if _term in _corpus():
                        continue
                    errors.append(
                        ValidationError(
                            code=ErrorCode.E023,
                            path=f"$.tasks[{i}].acceptance_criteria[{j}]",
                            message=(
                                f"task '{tid}' acceptance_criteria[{j}] contains "
                                f"undefined structural term '{_term}' (no definition "
                                "found in repo docs; define it or register in "
                                "shared/conventions.md glossary)"
                            ),
                        ))
                    break

        # E040（task-ac-verify-coverage）：AC 若声称「零残留 / 全仓」可判定性质，
        # 则 verify_command 必须真有对应检查手段（grep 族；全仓声称要求 repo 级
        # grep，文件级 grep 不算覆盖）——否则声称与验证脱节。warning 不阻断；
        # 终态由调用方经 TERMINAL_EXEMPT_QUALITY_CODES / filter_terminal_quality_warnings
        # 豁免（与 E023/E029/E037/E038 同口径）。
        if verify_cmd and not _verify_has_run_ref(verify_cmd):
            for j, ac in enumerate(ac_list):
                claimed, repo_wide = _ac_repo_claim(ac)
                if not claimed:
                    continue
                covered = (
                    _verify_has_repo_grep(verify_cmd)
                    if repo_wide else _verify_has_grep(verify_cmd)
                )
                if covered:
                    continue
                need = (
                    "请补 repo 级 grep（如 grep -r / rg / git grep）到 verify_command"
                    if repo_wide
                    else "请补 grep 族检查到 verify_command"
                )
                errors.append(
                    ValidationError(
                        code=ErrorCode.E040,
                        path=f"$.tasks[{i}].acceptance_criteria[{j}]",
                        message=(
                            f"task '{tid}' acceptance_criteria[{j}] 声称"
                            f"「{'全仓' if repo_wide else ''}零残留 / 全仓可判定」性质，"
                            f"但 verify_command 缺乏对应覆盖：{need}；"
                            "或把该 AC 降级为文件级 / manual 并明确标注"
                        ),
                    ))

        # E024: verify_command 含 pytest 但缺 --basetemp（沙箱坑，warning）
        # 2026-08-06 实踩 3 例：pytest 默认落 C:\Temp 触发 SAFE_DELETE_BULK_CONFIRM_REQUIRED → E014
        # 2026-08-08 精确化：仅匹配"真正执行 pytest 子进程"的命令段
        # （python -m pytest / pytest 命令行），python -c 内容断言（字符串含
        # pytest 字样但不跑 pytest）不再命中。
        if verify_cmd and _runs_pytest(
                verify_cmd) and "--basetemp" not in verify_cmd:
            errors.append(
                ValidationError(
                    code=ErrorCode.E024,
                    path=f"$.tasks[{i}].verify_command",
                    message=
                    (f"task '{tid}' verify_command 含 pytest 但缺 --basetemp"
                     "（pytest 默认落系统 Temp 触发沙箱拦截 → done E014；"
                     "按 SKILL.md 自检约定加 --basetemp=\"${TMPDIR:-/tmp}/orchd-vf-$$\"）"
                     ),
                ))

        # E027: verify_command 不安全/不兼容（warning，amend 注册点阻断）
        # 2026-08-08 实踩 task-release-pipeline 三类：
        #   a) cmd 不兼容分隔符（; 或 2>&1;）——Windows cmd shell=True 下 ; 非分隔符
        #   b) 重命令段（python -m build / pip install / venv / 全量 pytest 无 -k/-p）
        #      ——引擎 verify 上限 120s，build+venv 段实测 144.7s 超时
        #   c) 嵌套 python -c "..."——JSON→cmd→shell 三层转义易失效 SyntaxError
        if verify_cmd:
            unsafe_reasons = _verify_unsafe_reasons(verify_cmd)
            # 2026-08-12（task-cross-platform-validation）：--basetemp 路径平台性校验。
            # 与 E027 同源（不安全/不兼容），计入 unsafe_reasons 一并上报。
            unsafe_reasons += _basetemp_platform_issues(verify_cmd)
            # F6（task-validate-terminal-quiet）：终态任务跳过 E027。
            if unsafe_reasons and not terminal:
                errors.append(
                    ValidationError(
                        code=ErrorCode.E027,
                        path=f"$.tasks[{i}].verify_command",
                        message=(f"task '{tid}' verify_command 含不安全/不兼容段"
                                 f"（{'；'.join(unsafe_reasons)}）"),
                    ))

            # E037（task-decl-consistency-error-code）：声明口径一致性——
            # verify_command 引用的仓库内路径必须 ∈ files_to_edit ∪ exempt_files，或
            # 磁盘已存在。两者皆不满足时 verify 在 done 期必然失败（引用已删除/拼错的
            # 文件），属**确定性错误**，注册点即拒。终态任务由调用方按
            # TERMINAL_EXEMPT_QUALITY_CODES 豁免。
            declared_paths = {
                f
                for f in (t.get(FILES_TO_EDIT_FIELD) or []) if isinstance(f, str)
            } | {
                f
                for f in (t.get(EXEMPT_FILES_FIELD) or []) if isinstance(f, str)
            }
            missing_refs = sorted({
                tok
                for tok in _verify_command_path_tokens(verify_cmd)
                if tok not in declared_paths and not (project_root /
                                                      tok).exists()
            })
            if missing_refs:
                errors.append(
                    ValidationError(
                        code=ErrorCode.E037,
                        path=f"$.tasks[{i}].verify_command",
                        message=(
                            f"task '{tid}' verify_command 引用的路径既未声明、也不存在："
                            f"{missing_refs}（声明口径一致性：请将路径加入 files_to_edit / "
                            "exempt_files，或把 verify_command 改指向实际存在的文件）"),
                    ))

        # E026: 引擎源码变更但对应测试未声明（warning，intake 期预警）
        # 2026-08-08 实踩：errors.py 新增错误码必然连带 tests/test_errors.py 计数断言，
        # 但该文件不在 files_to_edit 被 E020 拦截——声明 exempt_files 或加入 files_to_edit 即消除。
        # task-decl-concession-autoregister：同名测试推导收敛到单一来源
        # derive_related_test_file（与 done 越界分诊 is_concession_file 共用，防双写漂移）。
        # task-roadmap-section-parse-fix（AC6）：存在性兜底——tests/ 下实际不存在的
        # 派生测试文件（如 orchd/gitops_ops.py → tests/test_gitops_ops.py 不存在）不产生
        # 无法满足的预警（E026 跳过）；tests/ 目录缺失时同样跳过（无从验证即不预警）。
        files_edit = [
            f for f in (t.get(FILES_TO_EDIT_FIELD) or []) if isinstance(f, str)
        ]
        exempts = [
            f for f in (t.get(EXEMPT_FILES_FIELD) or []) if isinstance(f, str)
        ]
        tests_root = _tests_root_from_master(master)
        # F6（task-validate-terminal-quiet）：终态任务跳过 E026。
        # 其余终态豁免码（E023/E029/E037/E038）口径不变，仍由调用方过滤。
        if terminal:
            continue
        for fe in files_edit:
            # task-engine-defect-fix-unified-u1 AC3：删除目标（tracked-deleted）
            # 不要求配套测试——声明删除的文件无需 test_ 连带；ghost 仍提示。
            _fe_state = _decl_state(fe)
            if _fe_state == PATH_STATE_TRACKED_DELETED:
                continue
            # task-e026-related-test-candidates：同 stem 全部候选逐一预警——
            # 任一未声明即一条 warning（control.py 域声明 test_cli_control.py
            # 后仍提示 test_control.py），同域多候选不再漏报。
            # task-decl-subpackage-test-anchor：E026 用**宽口径**（窄两档 + 父包链/
            # 一级包回退）——拆包后的子包文件其真实覆盖在域级测试里，宽口径负责把
            # 「该声明哪个测试」在事前提示出来；而 done 自动放行仍走窄口径
            # （is_concession_file 不放宽，红线 #3 护栏不下降）。
            for expect_test in derive_related_test_files_wide(fe, tests_root):
                if (expect_test not in files_edit
                        and expect_test not in exempts
                        and any(f.startswith("tests/") for f in files_edit)):
                    _ghost_hint = (
                        "；该声明路径在磁盘不存在且未被 git 跟踪——若是待新建文件"
                        "可忽略，否则可用 amend 撤回 ghost 声明"
                        "（--remove-files-to-edit <path>）"
                        if _fe_state == PATH_STATE_GHOST else "")
                    errors.append(
                        ValidationError(
                            code=ErrorCode.E026,
                            path=f"$.tasks[{i}].exempt_files",
                            message=(
                                f"task '{tid}' 修改 {fe} 但对应测试 {expect_test} 未在 "
                                "files_to_edit 或 exempt_files 声明（必要连带文件须声明，"
                                "否则 E020 hook 会拦截）" + _ghost_hint),
                        ))

    # 设计绑定 register 门禁（design §8.1 / §13）：质量面只做全仓告警（E003 + 语义
    # 标签），不抛 A 通道异常——全仓视图会把尚未开工的后续卡判红；
    # 硬阻断由 amend_persist 按本批 new/updated scope 承担。
    errors.extend(design_register_gate(master))

    return errors


def design_register_gate(master: Master) -> list[ValidationError]:
    """注册期设计绑定门禁（design §8.1，质量视图）。

    - ``L2/L3`` 缺 ``design_refs`` / ``L1`` 缺 ``design_note`` 只以 ``E003`` 全仓告警
      呈现（message 带 ``[design]`` 前缀与 §13 语义标签），不抛 A 通道异常；
      全仓视图会把尚未开工、尚未绑定的后续卡判红，故不在此阻断；
    - 硬阻断只由 :func:`orchd.split.amend_persist._design_register_gate_blocking`
      按本批 new/updated scope 承担；
    - B 通道 E056-E058 仍以 ``ValidationError`` 返回，交由 ``design check`` /
      ``validate`` 呈现。
    """
    from orchd.design import check as design_check
    from orchd.design import meta as design_meta
    from orchd.design.policy import DEFAULT_POLICY, DesignPolicy, PolicyError, load_policy

    project_root = _project_root_from_master(master)
    orchd_dir = project_root / ".orchd"
    if not orchd_dir.is_dir():
        orchd_dir = master.source_path.parent
    issues: list[ValidationError] = []
    try:
        policy = load_policy(orchd_dir)
    except PolicyError as exc:
        issues.append(ValidationError(
            code=ErrorCode.E056, path="$.design", message=str(exc)))
        policy = DesignPolicy(dict(DEFAULT_POLICY))

    tasks = master.tasks
    for index, task in enumerate(tasks):
        if task.get(KIND_FIELD) != "design":
            continue
        expected = str(policy.doc_path(str(task.get(DESIGN_ID_FIELD) or ""))).replace(
            "\\", "/")
        for declared in task.get(FILES_TO_EDIT_FIELD) or []:
            if not isinstance(declared, str) or not declared.endswith(".md"):
                continue
            if declared.replace("\\", "/") != expected:
                issues.append(ValidationError(
                    code=ErrorCode.E058,
                    path=f"$.tasks[{index}].files_to_edit",
                    message=(f"task '{task.get(ID_FIELD)}' 设计文档路径不符合 "
                             f"design_dir/naming：{declared} != {expected}"),
                ))

    documents = design_check.design_documents(project_root, tasks, policy)
    for design_id, text in documents.items():
        try:
            design_meta.parse_meta(text)
        except design_meta.DesignFormatError as exc:
            issues.append(ValidationError(
                code=ErrorCode.E057, path=f"design/{design_id}.md",
                message=f"设计文档 meta 不合法：{exc.message}"))

    # 门禁档位（design §12.4/§12.5）：质量面只做告警可见（off/warn/hard 同呈现），
    # 注册硬阻断由 amend_admission → validate_structure 的设计字段校验承担
    # （validate 是全仓视图，不能因迁移期存量卡把全部 amend 判红）。
    gate_issues = design_check.gate_register(tasks, policy)
    level = design_check.gate_level(policy, "register")
    for issue in gate_issues:
        issues.append(ValidationError(
            code=ErrorCode.E003, path=f"$.tasks.design_gate:{issue.path}",
            message=(f"[design] design_gate_warning({issue.label}, "
                     f"enforce={level}): {issue.message}")))
    return issues


# 终态任务质量告警豁免口径（task-amend-quality-warning-terminal-filter，单一真源）：
# 质量类告警 E023/E026/E027/E029/E037/E038/E040 对终态（completed/cancelled）任务
# 一律豁免——拆分/改写终态任务定义无意义（E007 终态保护无法改写）。validate 与
# amend 共用；E022（代码类缺 verify_command 注册阻断）与 E024 不在豁免之列。
TERMINAL_EXEMPT_QUALITY_CODES = frozenset({ErrorCode.E023.name, ErrorCode.E026.name, ErrorCode.E027.name, ErrorCode.E029.name, ErrorCode.E037.name, ErrorCode.E038.name, ErrorCode.E040.name, ErrorCode.E061.name, ErrorCode.E062.name})


def _quality_warning_code_name(w: Any) -> str:
    """质量告警条目的错误码名（兼容 ValidationError 与 dict 两种形态）。"""
    code = w.code if hasattr(w, "code") else w.get("code")
    name = code.name if hasattr(code, "name") else str(code)
    return name.split(".")[-1]


def _quality_warning_task_index(path: Any) -> int | None:
    """告警 path（$.tasks[i]…）的任务下标；非任务级路径返回 None。"""
    if not isinstance(path, str) or not path.startswith("$.tasks["):
        return None
    head, sep, _ = path[len("$.tasks["):].partition("]")
    return int(head) if sep and head.isdigit() else None


def filter_terminal_quality_warnings(
    warnings: list[Any],
    tasks: list[dict[str, Any]],
    terminal_ids: set[str] | None,
) -> tuple[list[Any], int]:
    """过滤终态任务的质量类告警（validate/amend 共用，task-amend-quality-warning-terminal-filter）。

    Args:
        warnings: ValidationError 列表或同形 dict 列表（{"code", "path"}，
            code 接受 ErrorCode.E026.name 或 "ErrorCode.E026" 两种形态）。
        tasks: path 下标对应的任务定义列表（顺序须与判据产出一致，
            即 master.tasks 顺序）。
        terminal_ids: 终态任务 id 集合；为 None 时（ledger 不可用/replay 失败）
            不过滤（回退现行为）。

    Returns:
        (kept, exempted_count)：保留条目与本次豁免条数（调用方负责可见输出，
        不得静默吞掉计数）。
    """
    if terminal_ids is None:
        return list(warnings), 0
    kept: list[Any] = []
    exempted = 0
    for w in warnings:
        if _quality_warning_code_name(w) not in TERMINAL_EXEMPT_QUALITY_CODES:
            kept.append(w)
            continue
        path = w.path if hasattr(
            w, "path") else (w.get("path") if isinstance(w, dict) else None)
        idx = _quality_warning_task_index(path)
        tid = tasks[idx].get(
            ID_FIELD) if idx is not None and 0 <= idx < len(tasks) else None
        if tid is not None and tid in terminal_ids:
            exempted += 1
            continue
        kept.append(w)
    return kept, exempted
