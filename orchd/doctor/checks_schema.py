"""master schema 版本检查（doctor 仓库面，orchd 1.7 v3-only）。

只读检查：宿主/CI 的 ``.orchd/_master.json`` 的 ``schema_version`` 是否为
orchd 1.7 唯一接受的整数 ``3``（``bool`` 不算整数）。结果只区分三种状态：

- v3 可用：``ok``；
- ``_master.json`` 缺席：非编排仓，跳过（``ok``）；
- v3 之外或缺失/不可解析：``fail``（不提供自动升级或版本回退，也不拼接任何
  已删除的迁移/升级命令；旧数据应停服归档后用 v3 重新初始化）。
"""

from __future__ import annotations

import json
from pathlib import Path

from orchd.doctor.runtime import _make_check

CHECK_NAME = "master_schema_version"
_ACCEPTED_SCHEMA_VERSION = 3


def _check_master_schema_version(project_root: Path) -> list[dict[str, str]]:
    """检查 master schema 版本是否为 v3（只读，不写盘、不建议已删除命令）。"""
    root = Path(project_root)
    try:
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
        data = json.loads(master_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [_make_check(
            CHECK_NAME, "fail",
            f"检测不可用（{type(exc).__name__}: {exc}）：master 不可解析，"
            "schema 版本无法判定")]

    version = data.get("schema_version") if isinstance(data, dict) else None
    if (
        not isinstance(version, bool)
        and isinstance(version, int)
        and version == _ACCEPTED_SCHEMA_VERSION
    ):
        return [_make_check(
            CHECK_NAME, "ok",
            f"master schema_version={version}（{master_path}）："
            "orchd 1.7 只接受 v3，校验通过")]
    return [_make_check(
        CHECK_NAME, "fail",
        f"master schema_version={version!r}（{master_path}）不可用："
        f"orchd 1.7 只接受 schema_version={_ACCEPTED_SCHEMA_VERSION}，"
        "不提供任务 schema 迁移或版本回退；"
        "旧数据应停服归档（整体移出运行目录并备份）后用 v3 重新初始化")]
