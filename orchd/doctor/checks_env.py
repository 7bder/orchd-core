"""doctor 环境能力预检矩阵（task-exec-capability-preflight，R6 环境面 issue 17/18）。

R6（``design/residual-convergence-design.md`` §R6）：环境执行器（hook shell /
ops_bash / PowerShell）没有能力预检——引擎发货了代码，宿主可能缺执行器而没有任何
诊断会在宿主侧失败（issue 17/18 实测形态：msys 0xC0000022 令 sh 不可用，pre-commit
被 git 静默跳过，L3 越界校验 E020 fail-open 而无任何显式信号）。

本模块向 doctor checks 面输出**能力矩阵**：每项能力 ``ok`` / ``warn``（degraded）/
``fail``（missing）三态 + 可执行修复命令：

- ``hook_shell``：pre-commit hook 解释器（``ORCHD_HOOK_SHELL`` → PATH sh → Windows
  Git for Windows 候选）。判定复用 ``gitops.hook`` 域的单一真源
  :func:`probe_hook_runtime`（sh -c 'exit 0' 冒烟）；missing → fail（E020 强制层
  核心依赖）；存在 degraded 认领记录（探测可用但 hook 未重装重烘焙）→ warn；
- ``git_bash``：verify_command / POSIX 构造兜底执行器（复用 :func:`subproc.find_bash`
  单一真源，含「PATH bash 须为 Git for Windows」判定）；missing → warn（degraded：
  引擎侧 verify 兜底降级，仓库完整性不受影响）；
- ``pwsh``：PowerShell 版本与模式（Core ≥7 → ok；仅 Windows PowerShell 5.1 或双双
  缺失 → warn，管道 UTF-16LE / heredoc 陷阱见 ``.orchd/rules/windows.md``）；
- ``ops_bash``：宿主 bash 执行器探针（``ops_bash`` / ``winuxcmd`` 任一在 PATH →
  ok；均缺 → warn，宿主对话需自证执行能力，引擎侧零根入口不受影响）。

平台分支：``git_bash`` / ``pwsh`` / ``ops_bash`` 仅 Windows 检出（POSIX 天然具备
sh 且无 PowerShell 编码陷阱，不产项以保持 doctor 输出跨平台稳定）；``hook_shell``
全平台探测。探针异常按 INV-4a「检测不可用」口径转 :func:`_make_check_unavailable`
（fail + ``unavailable`` 标记），不以空结果伪装健康。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from orchd.doctor.runtime import _make_check, _make_check_unavailable

#: pwsh 版本探测的超时（秒）：版本查询是纯注册表读取级操作，10s 足够并防挂起。
_PWSH_VERSION_TIMEOUT_S = 10.0

#: 宿主 bash 执行器候选名（按序探测，任一在 PATH 即判可用）。
_HOST_BASH_EXEC_NAMES: tuple[str, ...] = ("ops_bash", "winuxcmd")

#: 能力项名（doctor checks 面锚点；tests/test_doctor_env.py 断言依赖）。
CAPABILITY_HOOK_SHELL = "hook_shell"
CAPABILITY_GIT_BASH = "git_bash"
CAPABILITY_PWSH = "pwsh"
CAPABILITY_OPS_BASH = "ops_bash"


def _is_windows() -> bool:
    """平台分支锚点：测试经 monkeypatch 本函数模拟 Windows / POSIX 分支。"""
    return sys.platform == "win32"


def _pwsh_version(pwsh_path: str) -> str:
    """探测 pwsh（PowerShell Core）版本号；探测失败返回空串（降级为仅模式判定）。"""
    try:
        proc = subprocess.run(
            [pwsh_path, "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"],
            capture_output=True, encoding="utf-8", errors="replace",
            timeout=_PWSH_VERSION_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def _check_hook_shell(project_root: Path | None) -> dict[str, str]:
    """hook 解释器能力项：missing → fail；degraded 记录 → warn；可用 → ok。

    路径解析与 :func:`orchd.subproc.resolve_hook_shell` **同源**（设计 D2：subproc /
    doctor / conftest 三处共用单一 resolver，不再各自枚举 PATH / Git 候选路径）；
    :func:`probe_hook_runtime` 只负责「解析到的解释器能否真正执行」的冒烟，两者
    职责不重叠、无重复探测分支。
    """
    try:
        from orchd.gitops.hook.content import probe_hook_runtime
        from orchd.gitops.hook.paths import read_hook_runtime_degraded
        from orchd.subproc import resolve_hook_shell

        resolved_path, source = resolve_hook_shell()
        probe = probe_hook_runtime()
        degraded = (
            read_hook_runtime_degraded(Path(project_root))
            if project_root is not None else None
        )
    except Exception as exc:  # noqa: BLE001 - INV-4a：探测异常转不可用项
        return _make_check_unavailable(CAPABILITY_HOOK_SHELL, exc, "hook 运行时探测")
    shell = probe.get("shell")
    # resolver 与 probe 同源：命中路径优先取 probe 的冒烟结果，source 补诊断。
    resolved = resolved_path or shell or ""
    if not probe.get("ok"):
        if shell:
            # 解析到了解释器但冒烟失败：能力存在但不可靠 → degraded（warn 档）。
            return _make_check(
                CAPABILITY_HOOK_SHELL, "warn",
                f"hook 解释器 degraded（{shell}，source={source}）：{probe.get('error', '')}"
                "；L3 越界校验（E020）不可靠。修复：设置 ORCHD_HOOK_SHELL 指向可用 sh"
                "或重装 Git Bash 后重新 claim 重烘焙")
        return _make_check(
            CAPABILITY_HOOK_SHELL, "fail",
            f"hook 解释器 missing（source={source}；PATH 无 sh 且未设置 ORCHD_HOOK_SHELL）："
            "pre-commit 无法执行，L3 越界校验（E020）fail-open。修复：安装 Git for Windows "
            "并确保 sh 在 PATH，或设置 ORCHD_HOOK_SHELL=<sh 路径>")
    if degraded is not None:
        return _make_check(
            CAPABILITY_HOOK_SHELL, "warn",
            f"hook 解释器可用（{resolved}，source={source}），但存在 degraded 认领记录"
            f"（task={degraded.get('task_id')}，recorded_at="
            f"{degraded.get('recorded_at')}）：hook 未重装重烘焙，E020 校验仍按声明降级。"
            "修复：重新 claim 任意任务即重烘焙并清除记录")
    return _make_check(
        CAPABILITY_HOOK_SHELL, "ok",
        f"hook 解释器可用（{resolved}，source={source}）")


def _check_git_bash() -> dict[str, str]:
    """Git Bash 能力项（仅 Windows）：missing → warn（verify 兜底降级）。"""
    try:
        from orchd.subproc import find_bash

        bash = find_bash()
    except Exception as exc:  # noqa: BLE001 - INV-4a：探测异常转不可用项
        return _make_check_unavailable(CAPABILITY_GIT_BASH, exc, "Git Bash 探测")
    if bash:
        return _make_check(CAPABILITY_GIT_BASH, "ok", f"Git Bash 可用（{bash}）")
    return _make_check(
        CAPABILITY_GIT_BASH, "warn",
        "Git Bash missing（PATH 无 Git for Windows bash，常见安装路径亦未命中）："
        "verify_command 等含 POSIX 构造的引擎命令失去兜底执行器。修复：安装 "
        "Git for Windows，或把 bash.exe 所在目录加入 PATH")


def _check_powershell() -> dict[str, str]:
    """PowerShell 版本与模式（仅 Windows）：Core ≥7 → ok；仅 5.1 / 双缺 → warn。"""
    try:
        pwsh = shutil.which("pwsh")
        winps = shutil.which("powershell")
    except Exception as exc:  # noqa: BLE001 - INV-4a：探测异常转不可用项
        return _make_check_unavailable(CAPABILITY_PWSH, exc, "PowerShell 探测")
    if pwsh:
        version = _pwsh_version(pwsh)
        mode = f"pwsh {version}" if version else "pwsh（Core）"
        return _make_check(
            CAPABILITY_PWSH, "ok", f"PowerShell 可用：mode={mode}（{pwsh}）")
    if winps:
        return _make_check(
            CAPABILITY_PWSH, "warn",
            "PowerShell degraded：仅有 Windows PowerShell 5.1（mode=windows-powershell），"
            "管道 UTF-16LE / `>` 落盘 BOM / heredoc 缺失等陷阱见 .orchd/rules/windows.md。"
            "修复：安装 PowerShell 7（pwsh），或一律改走 Git Bash / 零根入口")
    return _make_check(
        CAPABILITY_PWSH, "warn",
        "PowerShell missing（pwsh 与 powershell 均不在 PATH）：涉及 PowerShell 的手工"
        "步骤不可执行。修复：安装 PowerShell 7（pwsh）或 Git for Windows（改走 Git Bash）")


def _check_host_bash_exec() -> dict[str, str]:
    """宿主 bash 执行器探针（仅 Windows）。

    task-doctor-host-bash-single-source：先走单一真源 ``subproc.find_bash()``
    （Git for Windows 候选路径 + WSL 排除逻辑）；命中即 ok，并与 ``git_bash`` 项
    同源同结论，不再出现「git_bash ok / ops_bash warn」的自相矛盾。``find_bash``
    未命中时才退回探测 ``ops_bash`` / ``winuxcmd``。
    """
    try:
        from orchd.subproc import find_bash

        bash = find_bash()
    except Exception as exc:  # noqa: BLE001 - INV-4a：探测异常转不可用项
        return _make_check_unavailable(CAPABILITY_OPS_BASH, exc, "宿主 bash 执行器探测")
    if bash:
        return _make_check(
            CAPABILITY_OPS_BASH, "ok", f"宿主 bash 执行器可用（Git Bash = {bash}）")
    try:
        found = {name: shutil.which(name) for name in _HOST_BASH_EXEC_NAMES}
    except Exception as exc:  # noqa: BLE001 - INV-4a：探测异常转不可用项
        return _make_check_unavailable(CAPABILITY_OPS_BASH, exc, "宿主 bash 执行器探测")
    for name, path in found.items():
        if path:
            return _make_check(
                CAPABILITY_OPS_BASH, "ok", f"宿主 bash 执行器可用（{name} = {path}）")
    return _make_check(
        CAPABILITY_OPS_BASH, "warn",
        "宿主 bash 执行器 missing（Git Bash 与 ops_bash / winuxcmd 均未找到）：宿主"
        "对话执行 POSIX 命令的能力未检出，需宿主侧自证；引擎侧命令统一走零根入口 "
        "python .orchd/__main__.py，不受影响。修复：把 Git for Windows 的 bash.exe"
        " 加入 PATH，或由宿主提供 bash 执行器（ops_bash）")


def check_env(project_root: Path | None = None) -> list[dict[str, str]]:
    """环境能力矩阵（doctor checks 面新增通道）。

    Args:
        project_root: 仓库根（``.orchd`` 所在层）；用于定位 degraded 认领记录，
            None 时 hook_shell 项不做记录检查。

    Returns:
        检查项列表（``_make_check`` 形态）：``hook_shell`` 全平台；Windows 下追加
        ``git_bash`` / ``pwsh`` / ``ops_bash``。
    """
    checks = [_check_hook_shell(project_root)]
    if _is_windows():
        checks.extend((_check_git_bash(), _check_powershell(), _check_host_bash_exec()))
    return checks
