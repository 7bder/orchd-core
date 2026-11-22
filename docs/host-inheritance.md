# 宿主特性等价（host feature parity）

> 任务卡 task-host-parity-contract 的交付文档：宿主安装面如何继承引擎特性清单，
> 等价冒烟跑在哪、降级特性如何「看得见原因」、清单门怎么拦「加卡不加冒烟」。

## 1. 真源与夹具

- 特性清单唯一真源：`orchd/features/manifest.py`（`FEATURES` + `FEATURE_MANIFEST_VERSION`）。
- 分发计划唯一真源：`.orchd/shared/package-plan.json`（tiers 三档）。
- 等价夹具：`tests/contract/test_host_parity.py` 的 `host` fixture——用**真安装器**
  （`release/install.py --agent`）把当前源码装进仓库外临时宿主，宿主拿到的分发面
  与真实用户逐字节一致（`repo_role=host`：无 `tests/`、无 `scripts/`，不依赖引擎
  登记测试面）。夹具离线运行（无网络、无外部服务）。

## 2. 逐特性冒烟矩阵

- 每个特性一个具名用例 `test_parity_feature_<id>`（id 中 `-`→`_`），共享判据
  `_assert_feature_host_face`：
  - **产物面**：`full` 特性声明的随包产物必须在宿主 `.orchd/` 就位（文件精确 /
    目录非空）；运行时供给产物（`shared/guards.json`、`shared/deps.json`、
    `proposals/`，见 `FEATURE_RUNTIME_PROVIDED`）由 `guards init` / `deps init` /
    draft compile 按需生成，安装期不要求。缺件即失败并报 **feature id + 期望路径**。
  - **命令面**：探针表 `_FEATURE_PROBES` 为每特性登记一条**只读**命令，宿主内执行
    后断言 stdout 讲同一 JSON 信封协议（命令存在 + 协议形态与引擎面一致）。写命令
    的 JSON 契约由 `tests/test_cli_contract.py` 在隔离 cwd 锁定，本面不重复。
- 探针表与清单一一对应由 `test_host_parity_probe_table_covers_every_feature`
  锁定（加卡漏探针 / 清单删卡留死探针都显式失败）。

## 3. 降级可验证（degraded / unsupported）

- 声明面：每条非 `full` 特性必须给 `host_reason`（原因）与 `host_alternative`
  （替代命令，首词必须命中 `orchd.cli.manifest` 登记）。
- 可见性：`orchd features check` 的 `declared_degraded` 段透出全部非 full 特性的
  `{id, host_behavior, host_reason, host_alternative}`；安装面同样随
  `.install-manifest.json` 的 `features` 段落盘（task-installer-manifest-driven），
  发版面由 `orchd release plan` 的 `features` 块透出非 full 特性 id。
- 断言：`test_host_parity_feature_degradation_visible` 在宿主内实跑
  `features check`，逐条对拍原因与替代命令。

## 4. 身份复合派生（identity 两对话互不 owning）

`test_parity_feature_identity` 在宿主内以两个宿主对话码（`ORCHD_CONVERSATION_ID`）
各 `session start` 一次：不同对话码 → 不同指纹；同对话复用 token → 指纹稳定；
跨对话指纹互异 ⇒ 归属/忙度/自审以指纹为主键的判定天然互不 owning（引擎侧
同卡语义详见 `.orchd/rules/session.md` 身份约定）。

## 5. 清单门（加卡必须加冒烟）

`orchd/package_closure.py::host_parity_gaps`（done 前置）在任务触及能力面时逐
特性检查 `test_parity_feature_<id>` 是否存在于
`tests/contract/test_host_parity.py`：**新增特性未加冒烟 ⇒ `parity_missing`
缺口 ⇒ done 阻断**（与既有 `HOST_PARITY_CAPABILITIES` 的 capability/dim 用例门
同判据、同错误码 `E-PKG-CLOSURE`）。

## 6. 运行入口

- **CI / 全量档**：`python -m pytest tests/contract/test_host_parity.py`（full-regression
  收集 `tests/contract/`，无需单独登记）。
- **check lane**：`orchd check` 在引擎仓自动并入 `host-parity` 项
  （`orchd/cli/commands/check.py::_append_host_parity_lane`，pytest 参数固定
  `-n 0 -p no:cacheprovider --basetemp=<系统临时目录>/orchd-check-parity`）；
  宿主根无 `tests/contract/test_host_parity.py` ⇒ 该项记 `not_applicable`
  （不把「没得跑」当成通过或失败）。
- **定向**：`python -m pytest tests/contract/test_host_parity.py -k "parity_feature" -q`。

## 7. 本批根因修复的宿主继承矩阵（task-host-inheritance-closeout-20261114）

> 每行：实现卡 → 变更面 → 宿主产物/可见行为 → 等价用例（`test_parity_*` 与
> 本文件的宿主冒烟同源）。五条能力已登记 `HOST_PARITY_CAPABILITIES`
> （residue-safety / docs-managed-landing / design-task-targets /
> runtime-contracts / hook-rebake），白名单计数不增（棘轮只降不升）。

| 实现卡 | 变更面 | 宿主产物 / 可见行为 | 等价用例 |
|---|---|---|---|
| task-doctor-residue-safety | doctor 残留处置单一判据 `is_auto_executable` + registry 取证对齐 + 会话 JSON 形状守卫 | 宿主 `doctor` 对含真实内容/无 registry 证据的残留目录恒 manual（不自动删除）；损坏 `sessions/*.json` 使检测降级而非崩溃；`shared/guards.json`/`shared/deps.json` 仍为运行时供给 | `test_parity_residue_safety_failure_semantics`、`tests/test_doctor_residue_disposition.py`（引擎面） |
| task-docs-engine-managed-landing | docs done 产物受管写集（`done_sync_document_paths`）+ E010/E039 预检豁免 + 修复命令单一真源 | 宿主 `docs write --changed` 产出的 `docs/user-manual.md` 等 done 产物可在任务分支落地并被 done 自动提交；`docs check` 零漂移；serial 面（`SKILL.md`）仍禁写 | `test_parity_docs_managed_landing_docs_validation`、`tests/test_docs_managed_landing.py`（引擎面） |
| task-design-amend-single-source | `design check --task` 目标解析（design_refs / 业务拒绝）+ 表面修复命令 helper + retract 枚举真源 + deps reroute 告警 | 宿主 `design check --task`：实现卡按 `design_refs` 检查，无 refs 给 `design_task_not_design_card`（附 `design link` / `design note` 修复命令）；`policy waive`/`amend` 修复命令与准入闸门同源 | `test_parity_design_task_targets_command_availability`、`tests/test_design_task_targets.py`（引擎面） |
| task-runtime-cli-contracts | done `--response-file`、`policy waive --from-report`、`status --task` 单卡纯读、draft verify `-n 4` | 宿主 `done --response-file` 成功/失败路径均原子落盘完整响应；`policy waive --from-report` 从 census 报告自动填 target/old/new；单卡 `status` 零副作用 | `test_parity_runtime_contracts_structured_output`、`tests/test_done_response_file.py`（引擎面） |
| task-hook-e039-preflight | hook 模板哈希烘焙（`orchd-template-hash` + engine 版本）+ claim/done/merge 前置 `ensure_hook_current` + E039 claim/amend 预检（warning） | 宿主安装的 pre-commit 头部携带模板指纹；模板演进后 claim/done 前置自动 owner-aware 重烘焙（宿主自有 hook 不写不删）；claim/amend 提前收到 E039 覆盖缺口 warning（done 仍硬阻断） | `test_parity_hook_rebake_upgrade_idempotency`、`tests/test_hook_rebake.py`（引擎面） |
| task-delta-integrity | done 自动提交清单并入本任务增量（`surfaces.task_delta_files`）+ materialize 零增量对拍（只报不写） | 宿主任务写 `.orchd/shared/deps.d/<task>.json` 不声明也能随 done 落入任务分支提交（`commit.delta_committed` 可见），merge 点零增量时快照漂移退化为观测不写盘；两角色共用同一段代码（无 `is_engine_repo` 分支） | `test_parity_delta_integrity_structured_output`、`test_parity_delta_integrity_failure_semantics`、`tests/test_delta_integrity.py`（引擎面） |

宿主冒烟入口（同一分发面）：

- `python .orchd/__main__.py features check` / `docs write --changed …` + `docs check` /
  `package closure --check` / `validate` 在临时宿主内全绿（见
  `tests/contract/test_package_manifests.py`）；
- 安装清单双入口：`release/install.py --check-manifest` 与
  `scripts/sync_orchd_core.sh --check-manifest`（装配清单 vs 特性清单不漂移）。

### 证据归属与基线红登记（收口 AC4/AC5）

- **宿主面断言**（`tests/contract/test_package_manifests.py` + 五条 `test_parity_*`）：
  清单双入口、宿主四门禁（features/docs/closure/validate）、模板指纹同源、安装清单特性
  摘要、residue manual 保护（宿主 vendored 引擎实测 auto_clean 不移走）。
- **引擎面等价断言**（宿主 vendored 引擎与源码同源，行为等价由下列用例锁定）：
  - hook 模板「哈希不同 → 重烘焙」：`tests/test_hook_rebake.py::test_stale_hash_rebakes_with_current_template`
    （宿主面 `test_parity_hook_rebake_upgrade_idempotency` 锁指纹同源 + 同哈希幂等）；
  - draft verify `-n 4`：`tests/test_draft_verify_template.py`；
  - 非对象 session JSON 形状守卫：`tests/test_doctor_residue_disposition.py`。
- **基线红归属**（非本卡引入，逐项登记）：
  - `docs check` 的 `deps-conventions` 块漂移：main 基线即存在（块内计数落后于
    `deps.json`，serial 面 merge 点物化，见 task-feature-manifest 记录）；
  - `docs/_generated/dependency-graph.md`：`sync=merge` 产物，任务分支不写、
    merge 点由引擎重生成（本卡代码行数变动引发的登记差异随 merge 物化自愈）；
  - `tests/test_pkg_contract.py` 32 项、`test_onboard` 8 项等：见各卡交接记录的
    「main 同红」归属，均不在本卡声明域。

### 返工实测证据（第 2–3 轮，2026-11-15）

- **宿主 docs check 实测**（`release/install.py --agent` → `init` → `session start` →
  `deps init` 的临时宿主）：`ok=true, checked=13, skipped=8, drift=[]`；`checked`
  = 5 个预生成 file 快照 + 3 条正文块条目（user-manual / runtime-spec 两块的同文件条目）
  + 5 个 `rules/*.md`（`host-required`：surfaces / git / review / intake / session，
  清单键 `.orchd/` 前缀归一后命中；后两条由 task-write-conflict-a5-host-inherit 补齐）。
- **分档缺失回归**（`tests/contract/test_package_manifests.py::TestHostDocsMissingTiering`，
  临时宿主副本内破坏式验证）：删 `host-optional` 快照 → 退出码 0、`skipped` 含该产物、
  `warnings[*].reason=host_optional_missing`、`checked` 减 1（不计入比对）；
  删 `host-required`（`.orchd/rules/surfaces.md`，required 列表按注册序
  surfaces / git / review，用例取首个）→ 退出码 1、drift 记 `artifact_missing`。
- **引擎仓 docs check 与合并点收口**：`ok=false, checked=19, skipped=0, drift=2` ——
  `dependency-graph`（`sync=merge` 产物，本卡代码行数变动；merge 点 `merge_run`
  materialize 重生成并提交后自愈）与 `deps-conventions`（main 基线红，同哈希复现）；
  `commands` 产物不在 drift 列表（E030 软告警为路径级共变提示，内容等价）。
  **merge 后收口步骤**（deps-conventions 是 serial 面，任务分支禁写）：
  ① 合并落 main 后执行 `python .orchd/__main__.py docs write --changed
  .orchd/shared/deps.json`（或 `docs sync --point done`）刷新
  `.orchd/shared/conventions.md` 并提交；② dependency-graph 已由 merge materialize
  重生成；③ 再跑 `python .orchd/__main__.py docs check` 预期 `drift=[]`（全绿）。
  本条即 merge 收口检查单的 docs 步骤，由收口/merge 点执行。
- **发行组装覆盖（code 审查阻断项修复）**：`docs/host-inheritance.md` 作为
  `package-plan.resource_files` 随包下发，已同步登记 `scripts/sync_orchd_core.sh` 的
  `CORE_DOCS` 与 `docs/release-manifest.md` 映射表/发布版开放列表；
  `tests/contract/test_release_self_contained.py::TestCoreAssemblyCoverage` 对账
  `package-plan × sync 脚本 × release-manifest`，防止 resource_files 未进 core 组装
  导致「sync 产出的安装包缺件、安装 WinError 2」的同类回归。
- **定向 verify**：`ruff check` 通过；`pytest tests/contract/test_package_manifests.py
  tests/contract/test_release_self_contained.py tests/test_docs.py
  tests/test_docs_manifest.py -q -n 0` = **102 passed / 1 deselected**
  （新增 3 例 + 移除命令表 deselect 后由 98 增至 102；唯一 deselect
  `test_skill_slim_v2_size_and_external_links` 为 main 基线红
  `7713 > 7200`；`test_command_table_matches_manifest_purpose` 已回 verify，
  HEAD 实跑 1 passed）。
- **宿主 parity 定向**：`tests/contract/test_host_parity.py` = **62 passed / 1 failed**，
  唯一失败 `test_parity_package_closure_docs_validation` 源于引擎仓上述 `docs check`
  两项（merge 产物 + main 基线红），非宿主行为差异；merge 收口后自愈。
- **全量回归口径**：按引擎红线「全量 pytest 禁入 verify_command」（只留在发版门），
  本卡全量项**按发版门政策豁免、待发版门执行**：任务分支不跑全量，`.orchd/_full_regression.json`
  仍为 2026-11-10 / `3836064a` 的发布窗记录，本卡 HEAD 的全量结果由发版门补记。
  baseline red 逐项见上节与本节的 deselect / drift 清单。
- **E030 降级项逐项归属**：① `docs.py → docs/_generated/commands.md 未同步`：
  `commands.md` 只由 `parser._actions` 顶层命令名生成，本卡未改 `parser.py`；引擎仓
  `docs check` 实测 `commands` 无 `content_drift` ⇒ 告警为软档共变提示、非真实漂移。
  ② 共享入口 `tests/test_docs.py` / `tests/test_docs_manifest.py 未同步`：同为 warning
  档，且两者已在本任务 `verify_command` 内实际运行（102 passed），缺口为登记顺序
  提示而非覆盖缺失。
- **旗标与生成块**：`orchd/cli/manifest.py` 的 `done --response-file` /
  `policy … --from-report` 已恢复登记，并由 `docs write --changed
  orchd/cli/manifest.py` 同步 `docs/user-manual.md` / `docs/runtime-spec.md` /
  `README.md` 三处生成块（本卡声明域内，随 done 自动提交）。
