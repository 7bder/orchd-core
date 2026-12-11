---
# 显式未路由（安装协议走 BOOTSTRAP 专道，不进 guidance 场景）
guide: {}
---
# 安装规则（Agent 无感安装协议 + 初始化阶段）

> TL;DR: ① 初始化阶段自启动安装流程 ② --cleanup 安装后自动删除克隆源（无痕安装） ③ 安装/claim 流程自动启用仓库自带 `.githooks`（`core.hooksPath` 是本地配置、不随 clone 传播，**写入绝对值**——相对值在链接工作树内静默失效；已自定义为其他路径则仅提示不改写）

> 低频块外置自 `.orchd/SKILL.md`（task-skill-as-entry-docs，2026-08-15）：SKILL 仅留一句指针，本文件承载全文，零信息丢失。
> 适用场景：新项目首次进入（项目无 `.orchd/`）时阅读；已有 `.orchd/` 的项目无需每次读本文件。

## Agent 无感安装协议（task-121-docs，2026-08-15）

检测到**项目无 `.orchd/`**（初始化阶段前置）时，agent 按**通用协议**自行完成 orchd-core 安装，无需等待人或平台专属 skill 插件：
1. `git clone` orchd-core 源码仓库（通用安装协议见 `release/README.md`）。
2. 运行安装器 `python orchd-core/install.py <宿主路径> --agent --cleanup`（`--agent` 输出纯 JSON，便于无人值守解析；`--cleanup` 安装成功后自动删除克隆源 `orchd-core/`，宿主根零残留）。
3. 安装器组装出宿主 `.orchd/`（vendored 引擎 + 资源 + SKILL + 零根入口 + `shared/`/`proposals/` 骨架），随后进入下方初始化阶段。

> 约定：**不写平台专属 skill 插件**（如 `.claude/`、`.cursor/` 定制），统一走该通用安装协议，保证跨平台一致性。已存在 `.orchd/` 时如需升级，用 `python install.py <宿主路径> --update`（保留宿主数据；需保留克隆源以便升级则不加 `--cleanup`）。

## 安装产物：`.gitignore` 契约与工作区文档骨架（task-installer-layout-placement）

安装器组装完 `.orchd/` 后，另做两件布局相关的事（安装 / 升级 / 覆盖三种模式统一执行，幂等）：

**① `.gitignore` 契约按宿主布局生效**：源码根 `.gitignore` 随打包配置拷入 `.orchd/`，但它的规则按「本文件位于 git 根」编写（`.orchd/*` + 豁免集），在 `.orchd/` 内解析会变成 `.orchd/.orchd/*` 而**全部失效**——container 布局下 `.orchd/ROADMAP.md` 被 `roadmap-land` 误提交入库即此因。安装器因此把 `.orchd/.gitignore` 覆写为**布局无关的相对规则**（忽略 `.orchd/` 直接条目 + 豁免需入库项），flat（宿主根即 git 根）与 container（git 根在外层、项目在子目录）两种布局下契约一致：

| 路径 | 契约 |
|---|---|
| `.orchd/_master.json` / `shared/` / `rules/` / `__main__.py` | 入库（豁免） |
| `.orchd/IDEAS.md` / `IDEAS-archive.md` / `SKILL.md` | 入库（豁免） |
| 宿主根 `ROADMAP.md`（唯一源） | 入库（跟随宿主 .gitignore，默认被 git 跟踪） |
| `.orchd/` 下 `ROADMAP.md`（旧布局残留）与运行时（`_ledger.jsonl` / 锁 / `proposals/` 等） | **不入库**（被 `/*` 忽略，且引擎不读） |

宿主自有的 git 根 `.gitignore` **不被改写**（零侵入）；`.orchd/.gitignore` 已是规范形态时不再重写。

**② 工作区文档骨架直建**：`IDEAS.md` 模板建到 `.orchd/`（工作区文档根，引擎判定不变），`ROADMAP.md` 模板建到**宿主项目根**（唯一源，不在 `.orchd/`，见 `orchd/ledger.py::resolve_roadmap_path`）——宿主无需安装后人工补建；已存在则不动，`--update` 不覆盖宿主已写内容。

处置结果见安装 JSON 的 `skeleton`（`{"IDEAS.md": "created"|"exists", ...}`）与 `gitignore`（`written` / `exists`）字段。

> 校验：宿主项目根执行 `git check-ignore -v .orchd/ROADMAP.md` 应命中 `.orchd/.gitignore` 的 `/*`（即它**不应存在**）；`.orchd/IDEAS.md` 命中的规则应以 `!` 开头（豁免）；宿主根 `ROADMAP.md` 应可被 git 跟踪（入库）。注意 `git check-ignore` 对**否定规则同样返回退出码 0**，判「是否被忽略」须看命中规则是否以 `!` 开头，不能只看退出码。

## 新 clone 后 hooks 如何生效（task-decl-hooks-autoset）

仓库自带 `.githooks/`（如 `pre-push` 发版同步保护）**随 clone 检出**，但 `core.hooksPath` 是 **git 本地仓库配置**（写在 `.git/config`），**不随 clone 传播**——新 clone 检出后 `.githooks/` 不生效，质量门禁形同虚设。

**安装流程自动启用**（`python install.py <宿主> [--update|--force]`，含 `--agent` 无感安装）：安装器装好 `.orchd/` 后检查宿主仓库，按下表处置（幂等）：

| 仓库状态 | 处置 |
|---|---|
| 非 git 仓库 / 仓库内无 `.githooks/` | 不动（`not_a_git_repo` / `hooks_dir_missing`；此时 L3 hook 落全工作树共享的 `.git/hooks`，天然可达） |
| `core.hooksPath` 未设置或为空 | 自动设为 `.githooks` 的**绝对路径** |
| 已指向 `.githooks` 且为绝对路径 | 幂等跳过，不重复改写（`already_set`） |
| 已指向 `.githooks` 但为**相对**路径 | 升级为绝对路径（`upgraded_to_absolute`，只改形态不改指向） |
| 已为绝对路径但目录不存在、末级名是 `.githooks`（仓库被移动 / 改名） | 重写为当前绝对目标（`reinstalled_stale`） |
| 已指向其他路径（用户显式自定义） | **不改写**，仅提示手动改法；不覆盖用户配置 |

> **为什么必须绝对**：git 把**相对** `core.hooksPath` 按**当前工作树顶层**解析。`git worktree add` 出的链接工作树里没有 `.githooks/` 目录时，git **静默跳过** hook（fail-open）——实测（git 2.55，同一仓库同一 hook 内容）：相对值下主工作树提交触发 hook、链接工作树提交**不触发**；绝对值下两者都触发。orchd 的任务实现正发生在链接工作树，故相对值等于交付一套「对任务分支不存在」的 L3 强制层（E020 提交范围门 + `reference-transaction`）。旧文档把相对值写成多 worktree 下的正确形态，与实测相反，已更正（task-worktree-hooks-path-reachability）。

处置结果见安装 JSON 的 `hooks_path` 字段（`reason` ∈ `set` / `already_set` / `upgraded_to_absolute` / `reinstalled_stale` / `custom_hooks_path` / `hooks_dir_missing` / `not_a_git_repo`）；非 `--agent` 模式另在 stdout 打印一行人类可读提示。

**claim 期兜底**：任务 `claim` 安装 L3 pre-commit hook 前，引擎执行同一检查（`orchd/gitops/hook._ensure_hooks_path`，best-effort，先于 hooks 目录解析），保证 pre-commit 落到 `core.hooksPath` 指向的目录而非回退 `.git/hooks`；结果附在 `hook_install` 返回的 `hooks_path` 字段。既有 hooksPath **读取**语义（相对 → 相对仓库根 / 绝对 → 原样 / 缺省 → `.git/hooks`）不变；**写入**一律为绝对值，并会把已有的相对等价值升级掉（`upgraded_to_absolute`）——安装器与引擎两处实现同语义，调整须同步。

**owner-aware 跳过（task-hook-owner-aware-install）**：`core.hooksPath` 可能指向宿主自定义目录（`.husky` / lint-staged 等），此时该目录下的 `pre-commit` 是**宿主自有文件**。安装前按生成物首部归属标记（`# orchd L3 pre-commit hook`）探测，只动本引擎生成物：

| 目标 `pre-commit` 状态 | 处置 |
|---|---|
| 不存在 | 写入本引擎生成物（`installed=true`） |
| 含归属标记（本引擎生成物，含重装） | 照旧覆盖安装（幂等） |
| 不含归属标记（宿主自有：husky / lint-staged / 手写） | **跳过**，不写不删：`installed=false` / `reason=foreign_hook_present`（附 `hint` 指向该路径），并落 stderr 留痕 `orchd ▸ [hook]`；claim 不因此阻断 |

`hook_uninstall` 同口径：只删含归属标记的生成物，宿主 hook 一律保留（返回 `foreign_hook_present` 与不删原因）。

**手动启用（未走安装器时）**：

```bash
# 绝对路径形态：相对值在链接工作树内静默失效（见上方「为什么必须绝对」）
git config core.hooksPath "$(git rev-parse --show-toplevel)/.githooks"
git config --get core.hooksPath         # 校验：应为绝对路径，且该目录存在
```

Windows 下同样用正斜杠（`c:/path/to/repo/.githooks`）；每台机器 / 每个 clone 各需设置一次。

> `core.hooksPath` 属本地配置，不入库、不共享；若仓库已自定义为别的 hooks 目录，请沿用自定义目录，不要强行改为 `.githooks`。

## 宿主身份注入（会话身份复合派生）

宿主接入层必须为每个**实现对话**注入 `ORCHD_SESSION_ID`（值 = `orchd session start` 返回的 `session_token`）；写命令 runtime 硬校验，缺失 / 停用 / 过期分别 E033 `session_not_found` / `session_inactive` / `session_expired`。

**推荐做法（按可用性降级）**

1. 显式对话码：注入 `ORCHD_CONVERSATION_ID`（每对话唯一，最高优先）。
2. 宿主原生对话码：让引擎读取默认 allowlist `CODEBUDDY_SESSION_ID` → `CLAUDE_SESSION_ID`（首个非空）；自定义变量名用 `ORCHD_HOST_CONV_ENVS`（逗号分隔）运行时追加，不改默认清单。
3. 无对话码：引擎退回 workspace 级身份（`identity_scope=workspace` + `identity_scope_unscoped` 告警，不阻断）；多个并行对话共享项目级码会造成归属混淆 / E011 忙度冲突 / E016 自审纠缠，发现后应在接入层补齐每对话码。

**回滚与验证**：`ORCHD_IDENTITY_DERIVE=auto`（默认）/ `host` / `legacy`（回滚旧公式），非法值按 auto 继续并报 `identity_derive_invalid` 告警。装好后跑：

```bash
python .orchd/__main__.py session current   # 检查 identity_source / identity_scope / host_conversation_id / legacy_token_fingerprint 与 warnings
```

**宿主与开发仓等价**：同一 `(ORCHD_SESSION_ID, host_conv_id)` 在开发仓与安装后的宿主 `.orchd` 下必须得到逐字节一致的 `session_id` / `fingerprint`；无对话码时等于旧公式。契约测试 `tests/contract/test_identity_host_parity.py` 覆盖该双跑等价与 installed 面完整性（宿主未注入对话码时输出显式 `{"skipped": "identity_scope_unscoped", ...}`，不得静默跳过）。

## 初始化阶段 (first agent in a new project)

1. Read `requirements.md`; run `python .orchd/__main__.py bootstrap` — outputs master schema, architect prompt, decomposition guide
2. Create `.orchd/_master.json` following the schema (write `.orchd/shared/architecture.md` + `conventions.md` before validate if `shared` declared, E005)
3. Run `python .orchd/__main__.py validate`, then `python .orchd/__main__.py init` (snapshots + empty ledger)
4. Project ready. Exit. Next session enters 日常阶段 automatically.

## shipped 文件所有权与 `--update` 备份（task-installer-shipped-ownership，2026-11-01）

> 根因：rules/engine 由安装器管理却同时被宿主 git 跟踪，`--update` 直接覆盖宿主修改（无备份无告警）；用户手册/runtime-spec 不在发布清单，宿主无从查阅。

**谁管理什么**

| 路径 | 所有权 | `--update` 行为 |
|---|---|---|
| `.orchd/orchd/`、`schema/`、`templates/`、`rules/`、`docs/`、`SKILL.md`、`__main__.py`、打包配置 | 安装器（shipped） | 覆盖为随包版本 |
| `.orchd/shared/`、`proposals/`、`_master.json`、`IDEAS*.md`、账本/checkpoint/session 锁 | 宿主（用户数据） | 保留，不动 |
| `.orchd/.install-manifest.json` | 安装器 | 每次安装/更新后重写 |
| `.githooks/` | 宿主仓库 | **不随包**：安装器只配置 `core.hooksPath`，不写 hook 内容；pre-push 全量门禁不自动安装 |

**覆盖前备份**：`--update` 读 `.install-manifest.json` 的 sha256 清单，逐文件比对；宿主改过的 shipped 文件先完整备份到 `.orchd/.doctor-backup/install-<UTC>/<相对路径>`，再覆盖。安装 JSON 返回 `modified_shipped_files`（相对路径数组）与 `backup_dir`（无改动时为 `[]` / `null`，不产生备份）。首次安装（或从无清单的旧版本首次 `--update`）只建立基线、不误判为宿主改动；清单文件损坏按「无基线」处理（同样不备份）——再跑一次 `--update` 即重建清单，**不要用 `--force` 修清单**（它会清空 `.orchd/` 用户数据）；`--force` 是显式销毁语义，不做备份。

**用户文档随包**：`docs/decomposition-guide.md`、`docs/user-manual.md`、`docs/runtime-spec.md` 三份随安装落宿主 `.orchd/docs/`，`scripts/sync_orchd_core.sh` 的 `CORE_DOCS` 同步维护（两处清单必须一致）。

> 校验：装好后先读 `.orchd/docs/user-manual.md`；`git check-ignore .orchd/.install-manifest.json` 应命中 `.orchd/.gitignore` 的 `/*`（即不入库）。

## 陈旧分发文件清理（task-installer-stale-prune，2026-12-11）

> 根因：旧 `_sync_tree` 的删除判据是 `rel in planned and rel not in shipped`，而 `planned` 来自本次 `package-plan`、`shipped` 来自同一份源——同版本同源，该条件只能命中「计划声明但源缺失」的破损分发；远端**删除**一个文件（计划与源一并移除）时它既不在 `planned` 也不在 `shipped`，永远不会被删，宿主的 `.orchd/` 因此留下与新版本并存、且已无任何清单登记的陈旧文件。

`--update` 在组装完成后，以**上一版** `.orchd/.install-manifest.json` 的 `files` 键为基线做差集：`陈旧 = 旧清单 − 本次 planned`。判定与处置：

- **归属只认清单**：只有旧清单登记过的路径才进入候选。无清单（首次安装、清单缺失或损坏）→ 零删除，安装 JSON 的 `stale_pruned.no_baseline` 为 `true`，人读模式打印「跳过陈旧文件清理」。宿主自建文件从未被旧清单登记，因此永不进入候选。
- **禁止用新版计划做范围闸**：「下架」的定义就是路径已移出新计划；若再要求候选命中新计划，待删文件会把自己排除掉。单文件型计划面（`resource_files` 的单篇文档、`skill_files`、`packaging_files`、RUNTIME_FILES 如 `scripts/*.py`）正是这样被漏掉的（spec 审查 AC1）。因此只排除宿主数据区 `shared/`（`_HOST_DATA_PREFIXES`），并要求文件仍存在。
- **`shared/` 恒跳过**：即使旧清单误登了该前缀，宿主数据区一律不动。
- **默认直接删除**（不备份）；若文件内容与旧清单登记的 sha256 不一致（即宿主改过），先备份到 `.orchd/.doctor-backup/install-<UTC>/<相对路径>` 再删除。
- 删除后自底向上回收空目录（不越过 `.orchd` 根）。安装 JSON 返回 `stale_pruned`：`deleted` / `backed_up_deleted` / `no_baseline` / `dirs_removed` / `backup_dir` / `skipped`（`install` / `force` 表示该模式不执行差集，`null` 表示已执行）；`host_extra_files` 不再包含本次清理掉的路径。读不到内容（`OSError`）的陈旧文件按「可能已改」处理，先备份再删，不裸删。
- **生效面只有 `--update`**：`--force` 是 `rmtree` 重建语义，本就不存在残留；首次安装没有可清理对象。
- `_sync_tree` 自此**只写不删**，删除职责统一由上述差集承担（避免两条删除路径互相掩盖）。

## 清理失败路径（task-installer-prune-failure-path，2026-12-11）

> 根因：清理失败只写进当轮 JSON，`_write_manifest` 又只登记本次 `planned`——失败文件既没删也没登记，下一轮 `.install-manifest.json` 里已无该键，归属证据丢失即永久脱管，还会被 `_host_extra_files` 当成宿主自加文件；删前备份抛 `OSError` 则直接冒泡，把整轮 `--update` 中断在半完成态。

- **失败文件留册**：`stale_pruned.failed` 里的路径由 `_write_manifest(carry_over=…)` 续登进新清单的 `files` 键，**登记值沿用上版 sha 而非磁盘当前哈希**。用旧值才能让下一轮继续判「宿主改过、需先备份」，宁可多一份备份副本也不裸删。
- **两类失败同栏**：`failed` 同时收「unlink 失败」（如 Windows 独占句柄）与「删前备份失败」；两者都保证原文件留在磁盘上。
- **备份失败不中断**：`_backup_to(errors=…)` 只收集失败路径并继续。该参数**只在删前备份路径使用**；覆盖前保护（`_backup_modified_shipped`）保持不传，仍然 fail-closed——备份没落盘就绝不覆盖宿主内容。
- **备份失败不删**：备份未成功的文件直接跳过 unlink，不因「有备份目录」就当作已保护。
- 下一轮 `--update` 会把留册路径重新算进差集：仍失败则继续留册，条件消失后正常删除。
- 已知限制（刻意不修）：`failed` 路径每轮都会重试，若宿主永远不释放句柄，它会长期留在清单里——这是「不静默丢件」的代价，比脱管后被误报成宿主自加可接受。