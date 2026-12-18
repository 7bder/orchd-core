"""L1 卡 design_note v2：六行前缀码块的解析与校验（唯一真源）。

格式（固定六行、固定顺序、固定前缀）::

    C: 一句话决定（≤80，陈述句，含对象与动作）
    W: 触发条件/失败模式（≤140，含路径或数量）
    R: 选项A — 选它会怎样; 选项B — 选它会怎样（1–3 条，≤200）
    B: 不做什么; 不碰什么（1–3 条，≤120）
    F: 什么可观测证据会推翻它（≤140，含路径/命令/指标）
    U: 回退动作（≤100，禁单词 revert/回滚）

语义：C claim / W why / R rejected / B boundary / F falsifier / U undo；
``;`` 分条，``—`` 分因。设计目标是把 note 从「散文」压成「可判定的断言」：
每行都有长度上限，R 必须写否决理由，F 必须给可观测的证伪条件。

旧四段 JSON 对象（problem/decision/alternatives/rollback）只读兼容：解析器
不接受它，写入通道拒绝它，``spec.structure`` 的校验对存量对象按 v1 放行。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

PREFIX_ORDER: tuple[str, ...] = ("C", "W", "R", "B", "F", "U")
MAX_LEN: dict[str, int] = {
    "C": 80, "W": 140, "R": 200, "B": 120, "F": 140, "U": 100,
}
TOTAL_MAX_CHARS = 560

_LINE_RE = re.compile(r"^([CWRBFU]):\s*(.+)$")
_DASHES = ("—", "--", "－")
_BOILERPLATE_UNDO = frozenset({"revert", "回滚", "回退", "回退提交", "revert 本卡提交"})
NOTE_TEMPLATE = (
    "C: 一句话决定\n"
    "W: 触发条件或失败模式\n"
    "R: 选项A — 选它会导致的具体后果; 选项B — 选它会导致的具体后果\n"
    "B: 不做什么; 不碰什么\n"
    "F: 什么可观测证据会推翻它\n"
    "U: 可执行的回退动作"
)


class NoteFormatError(ValueError):
    """六行块格式错误；``line`` 为 1-based 行号（0 表示整体错误）。"""

    def __init__(self, line: int, message: str) -> None:
        self.line = line
        self.message = message
        body = f"design_note 第 {line} 行：{message}" if line else f"design_note：{message}"
        super().__init__(f"{body}\n模板：\n{NOTE_TEMPLATE}")


@dataclass(frozen=True)
class Note:
    claim: str
    why: str
    rejected: tuple[str, ...]
    boundary: tuple[str, ...]
    falsifier: str
    undo: str
    text: str

    def as_dict(self) -> dict[str, object]:
        return {
            "claim": self.claim,
            "why": self.why,
            "rejected": list(self.rejected),
            "boundary": list(self.boundary),
            "falsifier": self.falsifier,
            "undo": self.undo,
        }


def _split_items(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[;；]", value) if item.strip()]


def _check_item_with_reason(item: str, line: int) -> None:
    for dash in _DASHES:
        if dash in item:
            reason = item.split(dash, 1)[1].strip()
            if len(reason) >= 8:
                return
            raise NoteFormatError(line, f"否决理由过短（≥8 字）：{item!r}")
    raise NoteFormatError(line, f"选项缺否决理由（用 — 分隔）：{item!r}")


def parse(text: str) -> Note:
    """解析六行块；任何结构问题抛 :class:`NoteFormatError`（带行号）。"""
    raw = str(text or "").strip()
    if not raw:
        raise NoteFormatError(0, "不能为空")
    if len(raw) > TOTAL_MAX_CHARS:
        raise NoteFormatError(0, f"总长 {len(raw)} 超过预算 {TOTAL_MAX_CHARS}")
    lines = raw.splitlines()
    if len(lines) != 6:
        raise NoteFormatError(0, f"必须是 6 行（C/W/R/B/F/U），实际 {len(lines)} 行")

    values: dict[str, str] = {}
    for index, (line, prefix) in enumerate(zip(lines, PREFIX_ORDER), 1):
        match = _LINE_RE.match(line.strip())
        if match is None:
            raise NoteFormatError(index, f"应以 {prefix}: 开头")
        actual, body = match.group(1), match.group(2).strip()
        if actual != prefix:
            raise NoteFormatError(index, f"前缀顺序错误：期望 {prefix}，实际 {actual}")
        if not body:
            raise NoteFormatError(index, f"{prefix} 行不能为空")
        limit = MAX_LEN[prefix]
        if len(body) > limit:
            raise NoteFormatError(index, f"{prefix} 行 {len(body)} 字超过上限 {limit}")
        values[prefix] = body

    rejected = _split_items(values["R"])
    if not 1 <= len(rejected) <= 3:
        raise NoteFormatError(3, "R 行须为 1–3 条（用 ; 分隔）")
    for item in rejected:
        _check_item_with_reason(item, 3)

    boundary = _split_items(values["B"])
    if not 1 <= len(boundary) <= 3:
        raise NoteFormatError(4, "B 行须为 1–3 条（用 ; 分隔）")

    undo_key = values["U"].strip().strip("。.")
    if undo_key.lower() in _BOILERPLATE_UNDO:
        raise NoteFormatError(6, "U 行不得只写 revert/回滚，须给可执行动作")

    return Note(
        claim=values["C"],
        why=values["W"],
        rejected=tuple(rejected),
        boundary=tuple(boundary),
        falsifier=values["F"],
        undo=values["U"],
        text=raw,
    )


def validate(text: str, *, brief: str | None = None) -> list[str]:
    """收集全部格式问题（供结构校验逐条上报）；空列表表示合法。"""
    problems: list[str] = []
    try:
        note = parse(text)
    except NoteFormatError as exc:
        return [str(exc)]
    if brief is not None and note.claim.strip() == str(brief).strip():
        problems.append("design_note 第 1 行：C 不能照抄 brief")
    if note.falsifier.strip() == note.claim.strip():
        problems.append("design_note 第 5 行：F 不能与 C 相同")
    return problems


def is_v2(value: object) -> bool:
    return isinstance(value, str)
