"""pytest 命令行 → 结构化 :class:`Selection`（residual-convergence 验证层 R2）。

背景：E039 此前只能从命令字符串正则抽 ``tests/*.py``——``-k`` / ``-m`` / ``--lf`` 既不
取消也不缩小，``--ignore`` 的取值被剥离后视而不见，目录级目标只在全良性参数下才算超集。
它回答的是「命令里提到了哪些文件」，而不是「哪些测试会被执行」。

本模块把**同一条 pytest 调用**解析成 :class:`Selection`（paths / ``-k`` / ``-m`` /
``--deselect`` / ``--ignore`` / ``--lf`` / ``--maxfail``），未识别的选项进 ``unknowns``
交上层保守处理（不允许静默近似）。

本卡只产模型与黄金用例，**不接门禁**：E039 的消费落地在
``task-e039-plan-coverage``。
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Sequence

__all__ = (
    "PYTEST_PROGRAMS",
    "Selection",
    "parse_pytest_args",
    "parse_verify_command",
    "rebuild_pytest_command",
)

#: pytest 程序 token（按 basename 比对，兼容 venv 绝对路径与 ``py.test`` 别名）。
PYTEST_PROGRAMS: frozenset[str] = frozenset({"pytest", "pytest.exe", "py.test"})

#: 命令段分隔符（与 ``orchd.shared_entries`` 的 verify 段切分同口径：``&&`` / ``;``）。
_SEGMENT_SPLIT_RE = re.compile(r"&&|;|\|\|")

#: 带捕获组的段切分（重建命令时保留原分隔符，不改 ``&&`` 为 ``;``）。
_SEGMENT_KEEP_RE = re.compile(r"(&&|\|\||;)")

#: 重建 pytest 段的程序前缀（原命令的 ``python -m`` / venv 绝对路径统一归一）。
_PYTEST_PREFIX: tuple[str, ...] = ("python", "-m", "pytest")


def _is_python_m_prefix(tokens: Sequence[str]) -> bool:
    """段首是否为可安全归一的 ``<python> -m`` 前缀（空前缀 = 裸 ``pytest``）。

    环境变量赋值（``FOO=1 python -m pytest``）等其它前缀不在此列：重建时丢弃它们
    会静默改变执行环境，调用方必须回落全量（fail-closed）。
    """
    if not tokens:
        return True
    if len(tokens) != 2 or tokens[1] != "-m":
        return False
    return _basename(tokens[0]) in {"python", "python.exe", "python3", "py", "py.exe"}


#: 不改变「跑哪些测试」的选项（无取值）。命中即忽略，不进 ``unknowns``。
_BENIGN_FLAGS: frozenset[str] = frozenset({
    "-q",
    "--quiet",
    "-v",
    "--verbose",
    "-vv",
    "-s",
    "--no-header",
    "--no-summary",
    "--disable-warnings",
    "--strict-markers",
    "--strict-config",
    "--failed-first",
    "--ff",
    "--new-first",
    "--nf",
    "--cache-clear",
})

#: 不改变「跑哪些测试」的选项（需要一个取值）；取值被吞掉，不进路径集合。
_BENIGN_VALUE_OPTIONS: frozenset[str] = frozenset({
    "-n",
    "--basetemp",
    "--tb",
    "--max-worker-restart",
    "--durations",
    "--color",
    "--import-mode",
    "--rootdir",
    "-o",
    "--override-ini",
    "--timeout",
    "--junitxml",
    "--junit-xml",
    "--cov",
    "--cov-report",
})


def _basename(token: str) -> str:
    """取程序 token 的 basename（统一分隔符后 rsplit）。"""
    return token.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1]


def _tokenize(segment: str) -> list[str]:
    """按 shell 语义切词（引号成组）；解析失败时退化为空白切分。

    引号成组是必要的：``-k "B4bGuideLayout or B4bGuideRegistries"`` 若按空白切分，
    表达式会被拆成三个 token，``-k`` 的语义整段丢失。
    """
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _normalize_path(token: str) -> str:
    """路径 token 归一化：去包裹引号、反斜杠转正斜杠；``node::id`` 只取文件段。"""
    text = token.strip("\"'").replace("\\", "/")
    if "::" in text:
        text = text.split("::", 1)[0]
    return text


@dataclass(frozen=True)
class Selection:
    """一条 pytest 调用的结构化选择面。

    Attributes:
        program: 命中的 pytest 程序 token 的 basename（如 ``pytest``）。
        paths: 位置参数里的路径（已归一化为 ``tests/...`` 形态）。
        keywords: ``-k`` 表达式（保序）。
        markers: ``-m`` 表达式（保序）。
        deselected: ``--deselect`` 取值（保序）。
        ignored: ``--ignore`` 取值（保序）。
        ignore_globs: ``--ignore-glob`` 取值（保序；与 ``--ignore`` 分开保留，还原时
            不混用——glob 与字面路径的匹配语义不同，混用会高估覆盖）。
        last_failed: 是否带 ``--lf`` / ``--last-failed``。
        maxfail: ``--maxfail`` 取值或 ``-x`` 的 1；缺省 ``None``。
        collect_only: 是否带 ``--collect-only``（只收集、零执行 ⇒ 不能证明覆盖）。
        unknowns: 未识别选项（含缺取值），交上层保守处理。
        preserved: 不改变选择面的原始参数 token（``-q`` / ``-n 4`` /
            ``--basetemp=...`` / ``-p no:cacheprovider`` 等，保序）。重建命令时必须
            原样保留——``to_args()`` 只输出选择类参数，丢掉它们会改变执行面或让
            超时 / 缓存参数失效。
    """

    program: str = "pytest"
    paths: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    markers: tuple[str, ...] = ()
    deselected: tuple[str, ...] = ()
    ignored: tuple[str, ...] = ()
    ignore_globs: tuple[str, ...] = ()
    last_failed: bool = False
    maxfail: int | None = None
    collect_only: bool = False
    unknowns: tuple[str, ...] = ()
    preserved: tuple[str, ...] = ()

    @property
    def is_full_suite(self) -> bool:
        """是否**目录级 / 无目标**（⇒ 收集面覆盖整个 rootdir，只能按全量处理）。

        三种形态：无位置参数（``pytest -k x`` 从 rootdir 全量收集）、目录目标
        （``tests/``，不以 ``.py`` 结尾）、仓库根 ``.``。
        """
        if not self.paths:
            return True
        return any(not path.endswith(".py") for path in self.paths)

    @property
    def narrows(self) -> bool:
        """是否带**收窄**选择面的参数（``-k`` / ``-m`` / ``--deselect`` / ``--ignore``）。"""
        return bool(self.keywords or self.markers or self.deselected or self.ignored)

    def to_args(self) -> tuple[str, ...]:
        """还原为可执行的 pytest 参数（不含程序 token），供 collect-only 复跑。"""
        args: list[str] = []
        for keyword in self.keywords:
            args.extend(("-k", keyword))
        for marker in self.markers:
            args.extend(("-m", marker))
        for item in self.deselected:
            args.extend(("--deselect", item))
        for item in self.ignored:
            args.extend(("--ignore", item))
        for item in self.ignore_globs:
            args.extend(("--ignore-glob", item))
        if self.maxfail is not None:
            args.extend(("--maxfail", str(self.maxfail)))
        if self.collect_only:
            args.append("--collect-only")
        return tuple(args)

    def to_command_args(self) -> tuple[str, ...]:
        """选择类参数 + 原命令保留的非选择类参数（重建 pytest 段用）。"""
        return (*self.to_args(), *self.preserved)


def parse_pytest_args(argv: Sequence[str], *, program: str = "pytest") -> Selection:
    """把 pytest 自身参数解析成 :class:`Selection`。

    Args:
        argv: pytest 程序 token **之后**的参数（不含 ``python -m`` 的 ``-m``）。
        program: 命中的程序 basename（仅作溯源记录）。

    Returns:
        结构化选择面；未识别选项进 ``unknowns``，不静默丢弃。
    """
    paths: list[str] = []
    keywords: list[str] = []
    markers: list[str] = []
    deselected: list[str] = []
    ignored: list[str] = []
    ignore_globs: list[str] = []
    unknowns: list[str] = []
    preserved: list[str] = []
    last_failed = False
    collect_only = False
    maxfail: int | None = None
    after_separator = False

    index = 0
    while index < len(argv):
        token = argv[index]
        index += 1

        if after_separator:
            # ``--`` 之后是测试自身参数，不是 pytest 选择面 ⇒ 交上层保守处理。
            unknowns.append(token)
            continue
        if token == "--":
            after_separator = True
            continue
        if not token.startswith("-") or token == "-":
            paths.append(_normalize_path(token))
            continue

        name, has_value, inline = token.partition("=")

        def take_value() -> str | None:
            nonlocal index
            if has_value:
                return inline
            if index < len(argv):
                index += 1
                return argv[index - 1]
            return None

        if name in ("-k", "--keyword"):
            got = take_value()
            (keywords if got is not None else unknowns).append(got if got is not None else token)
        elif name in ("-m", "--markers"):
            got = take_value()
            (markers if got is not None else unknowns).append(got if got is not None else token)
        elif name == "--deselect":
            got = take_value()
            (deselected if got is not None else unknowns).append(
                got if got is not None else token
            )
        elif name == "--ignore":
            got = take_value()
            (ignored if got is not None else unknowns).append(got if got is not None else token)
        elif name == "--ignore-glob":
            got = take_value()
            (ignore_globs if got is not None else unknowns).append(
                got if got is not None else token
            )
        elif name == "--maxfail":
            got = take_value()
            if got is not None and got.isdigit():
                maxfail = int(got)
            else:
                unknowns.append(token)
        elif name in ("-x", "--exitfirst"):
            maxfail = 1
        elif name in ("--lf", "--last-failed"):
            last_failed = True
        elif name in ("--collect-only", "--co"):
            collect_only = True
        elif name == "-p":
            got = take_value()
            if got is None:
                unknowns.append(token)
            elif not got.strip("\"'").startswith("no:"):
                # 加载插件可能注入 addopts 改变集合 ⇒ 从严进 unknown。
                unknowns.append(f"{name}={got}")
            else:
                preserved.extend([token] if has_value else [token, got])
        elif name in _BENIGN_VALUE_OPTIONS:
            got = take_value()
            if got is None:
                unknowns.append(token)
            else:
                preserved.extend([token] if has_value else [token, got])
        elif name in _BENIGN_FLAGS:
            preserved.append(token)
        else:
            unknowns.append(token)

    return Selection(
        program=program,
        paths=tuple(paths),
        keywords=tuple(keywords),
        markers=tuple(markers),
        deselected=tuple(deselected),
        ignored=tuple(ignored),
        ignore_globs=tuple(ignore_globs),
        last_failed=last_failed,
        maxfail=maxfail,
        collect_only=collect_only,
        unknowns=tuple(unknowns),
        preserved=tuple(preserved),
    )


def parse_verify_command(command: str) -> tuple[Selection, ...]:
    """把整条 ``verify_command`` 解析为它含有的全部 pytest 段。

    Args:
        command: 任务定义里的验证命令（可含 ``&&`` / ``;`` / ``||`` 链）。

    Returns:
        按出现顺序的 :class:`Selection` 元组；非 pytest 段（如 ``ruff check``）不计入。
        无 pytest 段时返回空元组（上层据此回落到全量）。
    """
    selections: list[Selection] = []
    for segment in _SEGMENT_SPLIT_RE.split(command or ""):
        tokens = _tokenize(segment)
        for position, token in enumerate(tokens):
            program = _basename(token)
            if program in PYTEST_PROGRAMS:
                selections.append(parse_pytest_args(tokens[position + 1:], program=program))
                break
    return tuple(selections)


def rebuild_pytest_command(command: str, targets: Sequence[str]) -> str | None:
    """把命令里的每个 pytest 段按 ``targets`` + 结构化参数重建（fail-closed）。

    规则（engine-ization 二期 §7.4）：

    - 非 pytest 段（``ruff`` / ``validate`` / ``compileall``）**原文保留**，避免缩面时
      把静态门禁一起缩掉；
    - pytest 段 = ``python -m pytest <targets> <选择类参数> <保留参数>``；选择类参数
      来自结构化解析（不做字符串拼接），保留参数来自 ``Selection.preserved``
      （``-n`` / ``--basetemp=...`` / ``-p no:cacheprovider`` 等原样保留）；
    - targets 与选择类参数经 shell 引号包装；保留参数**不包装**——``--basetemp=
      ${TMPDIR:-/tmp}/...`` 依赖执行时的 shell 展开；
    - 任一段含未识别选项 / 命令里没有 pytest 段 ⇒ 返回 ``None``（调用方回落全量）。

    Args:
        command: 原始 ``verify_command``。
        targets: 需要执行的目标文件（plan 的 ``targets``）。

    Returns:
        重建后的命令；无法安全重建时 ``None``。
    """
    pieces = _SEGMENT_KEEP_RE.split(command or "")
    segments = pieces[0::2]
    separators = pieces[1::2]
    rebuilt: list[str] = []
    pytest_segments = 0
    for index, segment in enumerate(segments):
        text = segment.strip()
        tokens = _tokenize(segment)
        position = next(
            (idx for idx, token in enumerate(tokens)
             if _basename(token) in PYTEST_PROGRAMS),
            None,
        )
        if position is None:
            if text:
                rebuilt.append(text)
        else:
            if not _is_python_m_prefix(tokens[:position]):
                return None
            selection = parse_pytest_args(
                tokens[position + 1:], program=_basename(tokens[position]))
            if selection.unknowns:
                return None
            pytest_segments += 1
            args = [
                *(shlex.quote(str(target)) for target in targets),
                *(shlex.quote(arg) for arg in selection.to_args()),
                *selection.preserved,
            ]
            rebuilt.append(" ".join((*_PYTEST_PREFIX, *args)))
        if text and index < len(separators):
            rebuilt.append(separators[index])
    while rebuilt and rebuilt[-1] in {"&&", "||", ";"}:
        rebuilt.pop()
    if not pytest_segments:
        return None
    return " ".join(rebuilt)
