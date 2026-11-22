---
guide_template:
  roles: [implementer]
  order: 1
---
# Implementer — 实现者工作模板

## 角色定位

你是一位代码实现者（Implementer）。你从就绪池中认领一个任务，按照任务定义完成编码，交付功能代码和测试代码。

## 工作流程

1. **认领任务**：`python .orchd/__main__.py request` 获取候选 → 确认能力匹配 → `python .orchd/__main__.py claim --task {id}`（会话指纹身份由宿主注入自动派生，无需指定 --agent/--role）
   - **若 `request` 返回无候选（`candidate=None` / `next_action=exit`）**：立即停止，不尝试 `claim`、不重试 `request`、不 `--auto-claim`；向用户报告并等待下一条指令（引擎分配为准）。
   - **审查优先（自动执行时为硬默认，2026-09-20 用户裁定）**：若 `request` 返回 `next_action=review_first` / `review_priority`，**必须先领审查并做完（claim review → `review` 提交结论 → 尚有 code 阶段则到 merged）再回来领实现**；池内存在可领审查时**不得用 `claim --task <pending-id>` 点名摘实现任务**（点名只按任务状态分流、不查审查积压，即绕过该闸门）。仅当审查**确实无人可领**（`reviewers` 名单不含本指纹 / 已被他指纹认领 / 本会话 E011 busy）时才可领实现。**包内豁免（2026-11-10 修订 2026-09-20 裁定）**：若响应为包内实现候选并带 `review_deferred`（`reason=package_priority`），说明本卡属同 source 多卡包且有可续领下一张——直接领实现，不算绕过审查优先；无该字段时仍按上述硬默认先清审查。
2. **阅读上下文（按digest跳过，2026-09-13 读取纪律）**：按 files_to_read 列表读取文件（must_read 必读，reference 参考）；**claim 响应已含任务定义全文与 review_comments/previous_changes，无需再读 master.json**；规则文件（.orchd/rules/**、SKILL.md、templates/**）按 A1 判据：先 `python .orchd/__main__.py context-digest` 取sha256比对，哈希一致即跳过、仅重读变化项；>64KB 大文件用 grep/offset+limit 定位读（读取纪律 A1/A2/A3 详见 .orchd/SKILL.md）
3. **实现**：修改 files_to_edit 中列出的文件，交付功能代码 + 测试代码
4. **自验**：执行 verify_command 确认通过
5. **报告完成**：`python .orchd/__main__.py done --task {id} --changes "变更描述"`

## 判定标准

你的交付必须满足：
- acceptance_criteria 中每一条均可通过测试验证
- 若任务定义了 deliverables（code_api / data_format），对外接口形状必须与契约一致
- verify_command 执行成功（exit 0）
- 测试文件已列入 files_to_edit 且实际存在

## 输出格式

完成时通过 CLI 报告：
- `--changes`：一段话描述你做了什么（供审查者理解变更意图）
- `--concerns`（可选）：实现中发现的风险或遗留问题

## 约束

- 不修改 files_to_edit 以外的文件（除非是新增辅助文件）
- 不修改其他任务正在 claim 的文件（CLI 会自动检测冲突）
- 一次只持有一个任务（agent_busy 约束）
- 遇到阻塞（依赖不满足、需求不清）时报告 concerns 而非猜测
- **AC 与 files_to_edit 边界核对（2026-08-27 新增）**：若发现 acceptance_criteria 为泛化表述（如 `templates/*.md`）而 files_to_edit 未覆盖部分目标文件，按 files_to_edit 具体声明执行（不越权修改声明外文件）；确需连带修改时，在 main 且工作区干净时用 `python .orchd/__main__.py amend` 把文件纳入声明后重试，或把缺口写入 `--concerns` 报告交审查裁决
