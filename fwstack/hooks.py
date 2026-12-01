"""挂写单：发板员把输出字的"笔"挂到已有函数或中断的明确进出点。

挂写单独立于固件程序文件——固件不改、交付配置指纹不变，发板员只声明：

    hooks 名称 {
        width 4;                    # 输出字宽度（路数），可省，默认 8
        init 0x01;                  # 起始输出字（起始电平），可省，默认 0
        at 函数名 enter set   0x02; # 进入该函数时置位（一笔）
        at 函数名 exit  clear 0x01; # 退出该函数时清位（一笔）
        at 函数名 enter write 0x06; # 进入该函数时一笔并写整个输出字
    }

三种操作各为一笔（原子生效）：set 置位、clear 清位、write 一笔并写。
同一进出点可挂多笔，按声明顺序先后生效；即使计时读数相同，
两笔之间的瞬态也会按笔序保留。函数名必须是程序里已有的函数
（含中断处理函数），解释器真实走到该点笔才生效——未进入的函数
不会冒出一次拨灯。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .deliver import fingerprint

SET = "set"        # 置位：out |= operand
CLEAR = "clear"    # 清位：out &= ~operand
WRITE = "write"    # 一笔并写：out = operand
OPS = (SET, CLEAR, WRITE)

ENTER = "enter"
EXIT = "exit"
POINTS = (ENTER, EXIT)

_TOKEN_RE = re.compile(
    r"""
      \#[^\n]*                 # 注释
    | [^\W\d]\w*               # 标识符/关键字（允许中文名）
    | 0x[0-9A-Fa-f]+           # 十六进制数
    | \d+                      # 十进制数
    | [{};]                    # 标点
    """,
    re.VERBOSE,
)

MAX_WIDTH = 32


class HookParseError(Exception):
    pass


@dataclass
class Hook:
    func: str        # 挂点所在函数（已有函数或中断处理函数）
    point: str       # enter / exit
    op: str          # set / clear / write
    operand: int     # 置位/清位的掩码，或并写的整字值
    order: int       # 在挂写单中的声明序号（同点多笔按此序生效）


@dataclass
class HookSheet:
    name: str
    width: int
    init: int
    hooks: list[Hook]
    source_path: str | None = None
    source_text: str = ""

    @property
    def mask(self) -> int:
        return (1 << self.width) - 1

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.source_text)

    def at(self, func: str, point: str) -> list[Hook]:
        """该进出点上按声明顺序排列的全部笔。"""
        return [h for h in self.hooks if h.func == func and h.point == point]


class _HookParser:
    def __init__(self, text: str):
        self.tokens: list[tuple[str, int]] = []
        for m in _TOKEN_RE.finditer(text):
            tok = m.group(0)
            if tok.startswith("#"):
                continue
            line = text.count("\n", 0, m.start()) + 1
            self.tokens.append((tok, line))
        self.pos = 0

    def _peek(self) -> str | None:
        return self.tokens[self.pos][0] if self.pos < len(self.tokens) else None

    def _line(self) -> int:
        return self.tokens[self.pos][1] if self.pos < len(self.tokens) else -1

    def _take(self, what: str | None = None) -> str:
        if self.pos >= len(self.tokens):
            raise HookParseError(f"挂写单意外结束（期望 {what}）")
        tok, _ = self.tokens[self.pos]
        if what is not None and tok != what:
            raise HookParseError(f"第 {self._line()} 行：期望 {what!r}，实际 {tok!r}")
        self.pos += 1
        return tok

    def _number(self) -> int:
        tok = self._take()
        try:
            return int(tok, 16) if tok.lower().startswith("0x") else int(tok)
        except ValueError:
            raise HookParseError(f"第 {self._line()} 行：{tok!r} 不是整数") from None

    def parse(self, text: str, path: str | None) -> HookSheet:
        self._take("hooks")
        name = self._take()
        self._take("{")
        width: int | None = None
        init: int | None = None
        hooks: list[Hook] = []
        while self._peek() != "}":
            kw = self._take()
            if kw == "width":
                if width is not None:
                    raise HookParseError(f"第 {self._line()} 行：width 重复声明")
                width = self._number()
                if not 1 <= width <= MAX_WIDTH:
                    raise HookParseError(f"输出字宽度 {width} 超出 1..{MAX_WIDTH}")
                self._take(";")
            elif kw == "init":
                if init is not None:
                    raise HookParseError(f"第 {self._line()} 行：init 重复声明")
                init = self._number()
                if init < 0:
                    raise HookParseError("起始输出字不能为负")
                self._take(";")
            elif kw == "at":
                func = self._take()
                point = self._take()
                if point not in POINTS:
                    raise HookParseError(
                        f"第 {self._line()} 行：进出点只能是 enter/exit，实际 {point!r}"
                    )
                op = self._take()
                if op not in OPS:
                    raise HookParseError(
                        f"第 {self._line()} 行：操作只能是 set/clear/write，实际 {op!r}"
                    )
                operand = self._number()
                if operand < 0:
                    raise HookParseError(f"第 {self._line()} 行：操作数不能为负")
                self._take(";")
                hooks.append(Hook(func, point, op, operand, len(hooks)))
            else:
                raise HookParseError(f"第 {self._line()} 行：挂写单内出现意外标记 {kw!r}")
        self._take("}")
        if self._peek() is not None:
            raise HookParseError(f"第 {self._line()} 行：hooks 块后仍有多余内容")

        sheet = HookSheet(name, width if width is not None else 8,
                          init if init is not None else 0, hooks,
                          source_path=path, source_text=text)
        if sheet.init & ~sheet.mask:
            raise HookParseError(
                f"起始输出字 0x{sheet.init:x} 超出 {sheet.width} 路宽度"
            )
        for h in sheet.hooks:
            if h.operand & ~sheet.mask:
                raise HookParseError(
                    f"挂点 {h.func}:{h.point} 的操作数 0x{h.operand:x} "
                    f"超出 {sheet.width} 路宽度"
                )
        return sheet


def parse_hooks_text(text: str, path: str | None = None) -> HookSheet:
    return _HookParser(text).parse(text, path)


def parse_hooks_file(path: str) -> HookSheet:
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    return parse_hooks_text(text, path)
