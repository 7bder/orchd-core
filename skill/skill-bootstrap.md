# BOOTSTRAP mode（新项目，自启动安装）

> 自 `.orchd/SKILL.md` 外置（task-audit-skill-slim-v2，2026-08-30）。

宿主无 `.orchd/` 时，agent 凭本文件即可自我启动：

```bash
git clone https://github.com/7bder/orchd-core.git   # 国内镜像：git clone https://gitee.com/QQ7bder/orchd-core.git
python orchd-core/install.py . --agent --cleanup    # --cleanup 安装后自动删除克隆源 orchd-core/（无痕安装）
python .orchd/__main__.py bootstrap
```

安装后按 `bootstrap` 输出写 `.orchd/_master.json` → `validate` → `init`，项目即就绪，进入 WORKER 模式。
