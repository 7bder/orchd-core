"""master schema 版本检查（doctor 仓库面，task-schema-upgrade-gate）。

只读检查：宿主/CI 的 ``.orchd/_master.json`` 是否停留在旧 schema（引擎已支持
v3 而 master 仍是 v1/v2）。落后记为 ``warn``（非阻断，不翻 ``repo_ok``），
但提示里带精确升级命令，避免「能跑就一直不升」的静默停留；master 版本**高于**
引擎支持版本时记 ``fail``（引擎无法正确读写更新的 master，必须升级引擎）。

版本真源复用 ``orchd.migrate``（``LATEST_SCHEMA_VERSION`` 与
``master_schema_report``），本模块不复制版本常量。
"""

from __future__ import annotations

from pathlib import Path

from orchd.doctor.runtime import _make_check

CHECK_NAME = "master_schema_version"
_FALLBACK_COMMAND = "python .orchd/__main__.py upgrade"


def _check_master_schema_version(project_root: Path) -> list[dict[str, str]]:
    """检查 master schema 版本与引擎支持版本的关系（只读）。"""
    root = Path(project_root)
    try:
        from orchd.migrate import master_schema_report
        from orchd.worktree import resolve_master_path_from_dir
    except Exception as exc:  # noqa: BLE001 - 检测不可用必须显式失败
        return [_make_check(
            CHECK_NAME, "fail",
            f"检测不可用（{type(exc).__name__}: {exc}）：schema 版本检查未运行，"
            "结果不可信（可能漏报）")]

    try:
        master_path = resolve_master_path_from_dir(root / ".orchd")
    except Exception as exc:  # noqa: BLE001
        return [_make_check(
            CHECK_NAME, "fail",
            f"检测不可用（{type(exc).__name__}: {exc}）：无法解析 master 路径")]

    if not master_path.is_file():
        return [_make_check(
            CHECK_NAME, "ok",
            "未发现 .orchd/_master.json（非编排仓），schema 版本检查跳过")]

    try:
        report = master_schema_report(master_path)
    except Exception as exc:  # noqa: BLE001
        return [_make_check(
            CHECK_NAME, "fail",
            f"检测不可用（{type(exc).__name__}: {exc}）：master 不可解析，"
            "schema 版本无法判定")]

    current = report["current"]
    latest = report["latest"]
    if report.get("ahead"):
        return [_make_check(
            CHECK_NAME, "fail",
            f"master schema v{current} 高于引擎支持的 v{latest}"
            f"（{master_path}）：请升级 orchd 引擎后重试；继续使用旧引擎可能写坏 master")]
    if report.get("behind"):
        return [_make_check(
            CHECK_NAME, "warn",
            f"master schema v{current} 落后引擎支持的 v{latest}"
            f"（{master_path}）：运行 `{_FALLBACK_COMMAND}` 前移"
            "（--check 只报告不写盘）")]
    return [_make_check(
        CHECK_NAME, "ok",
        f"master schema v{current} 与引擎支持的 v{latest} 一致")]
