---
guide:
  lesson_review: 1
---
# 经验回灌（lesson）命令入口

> 自 `.orchd/SKILL.md` 外置（task-audit-skill-slim-v2，2026-08-30）。

agent 在执行中可静默打点、人可在收尾统一审核（设计见 `design/lesson-feedback-design-20260828.md`）：

- `lesson stage --task <id> --trigger <key> --symptom "..." [--solution "..." --resolved] [--severity blocking|warning] [--scene <scene>] [--urgent]`：执行中**静默打点**至任务暂存区（带 task_id），不实时入库、不打断流程；`--urgent` 即时提示人工。
- `lesson review --task <id> [--approve-all | --reject <idx>]`：人工批量确认暂存建议（approve → `verified` 候选 / `proposed`；reject → 丢弃）。
- `lesson add / report / resolve / list / show / archive`：人工 / 事后路径（不经任务流程）；`report --guidance-flaw` 标记指引缺陷。
- 打点义务与自愈边界（含补丁 1-4、IDEAS vs lesson 分流）见 `.orchd/rules/recovery.md`「经验回灌（lesson）」小节。
- 纪律：执行中只打点不入库；`proposed → verified` 必须人工 `resolve --approve`；solution 只提示不代行；根因在引擎代码内走 `idea` 而非 `lesson`。
