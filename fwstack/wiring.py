"""接线单：场馆电工在场务机上填的实际接线，据此判断哪组灯真正受电。

    wiring 名称 {
        group EAST {
            branch L0 & !L1;    # 串联支路：L0 常开触点 与 L1 常闭触点同时导通
            branch L4;          # 并联支路：任一支路全导通则该组受电
        }
        group WEST {
            branch L1 & !L0;
        }
        oppose EAST WEST;       # 对向通行灯组（可多条），永不可同时受电
    }

触点写法：Ln 为第 n 路输出的常开触点（该路为高时导通），!Ln 为常闭触点
（该路为低时导通）。一块指示牌可取多路输出：组内多条 branch 互为并联；
支路内多个触点为串联。灯组受电与否完全由本接线单决定——同样一份输出
波形，改接常闭触点后受电结果可能不同（联锁接法即由此实现）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .deliver import fingerprint

_TOKEN_RE = re.compile(
    r"""
      \#[^\n]*                 # 注释
    | [^\W\d]\w*               # 标识符（触点写作 L0、L12 …；允许中文灯组名）
    | [{};&!]                  # 标点：& 串联，! 常闭
    """,
    re.VERBOSE,
)

_CONTACT_RE = re.compile(r"^L(\d+)$")


class WireParseError(Exception):
    pass


@dataclass
class Contact:
    line: int
    nc: bool = False   # True=常闭触点（该路为低时导通），False=常开

    def conducts(self, out: int) -> bool:
        bit = (out >> self.line) & 1
        return bit == 0 if self.nc else bit == 1


@dataclass
class Group:
    name: str
    branches: list[list[Contact]] = field(default_factory=list)  # 并联支路，支路内串联

    def energized(self, out: int) -> bool:
        return any(all(c.conducts(out) for c in branch) for branch in self.branches)


@dataclass
class Wiring:
    name: str
    groups: dict[str, Group]
    oppose: list[tuple[str, str]]
    source_path: str | None = None
    source_text: str = ""

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.source_text)

    def energized(self, out: int) -> dict[str, bool]:
        """当前输出字下各灯组是否真正受电。"""
        return {name: g.energized(out) for name, g in self.groups.items()}

    def max_line(self) -> int:
        """接线单引用到的最大路号（无触点时 -1），用于与输出字宽度核对。"""
        top = -1
        for g in self.groups.values():
            for branch in g.branches:
                for c in branch:
                    top = max(top, c.line)
        return top


class _WireParser:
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
            raise WireParseError(f"接线单意外结束（期望 {what}）")
        tok, _ = self.tokens[self.pos]
        if what is not None and tok != what:
            raise WireParseError(f"第 {self._line()} 行：期望 {what!r}，实际 {tok!r}")
        self.pos += 1
        return tok

    def _contact(self) -> Contact:
        nc = False
        if self._peek() == "!":
            self._take("!")
            nc = True
        tok = self._take()
        m = _CONTACT_RE.match(tok)
        if m is None:
            raise WireParseError(
                f"第 {self._line()} 行：触点 {tok!r} 应写作 Ln（常开）或 !Ln（常闭）"
            )
        return Contact(int(m.group(1)), nc)

    def parse(self, text: str, path: str | None) -> Wiring:
        self._take("wiring")
        name = self._take()
        self._take("{")
        groups: dict[str, Group] = {}
        oppose: list[tuple[str, str]] = []
        while self._peek() != "}":
            kw = self._take()
            if kw == "group":
                gname = self._take()
                if gname in groups:
                    raise WireParseError(f"第 {self._line()} 行：灯组 {gname} 重复定义")
                self._take("{")
                branches: list[list[Contact]] = []
                while self._peek() != "}":
                    self._take("branch")
                    branch = [self._contact()]
                    while self._peek() == "&":
                        self._take("&")
                        branch.append(self._contact())
                    self._take(";")
                    branches.append(branch)
                self._take("}")
                if not branches:
                    raise WireParseError(f"灯组 {gname} 至少声明一条 branch 支路")
                groups[gname] = Group(gname, branches)
            elif kw == "oppose":
                a = self._take()
                b = self._take()
                self._take(";")
                if a == b:
                    raise WireParseError(f"第 {self._line()} 行：对向灯组 {a} 与自身对向")
                pair = (a, b)
                if pair in oppose or (b, a) in oppose:
                    raise WireParseError(f"第 {self._line()} 行：对向关系 {a}/{b} 重复声明")
                oppose.append(pair)
            else:
                raise WireParseError(f"第 {self._line()} 行：wiring 块内出现意外标记 {kw!r}")
        self._take("}")
        if self._peek() is not None:
            raise WireParseError(f"第 {self._line()} 行：wiring 块后仍有多余内容")
        if not groups:
            raise WireParseError("接线单至少声明一个灯组")
        for a, b in oppose:
            for side in (a, b):
                if side not in groups:
                    raise WireParseError(f"对向灯组 {side} 未在接线单中声明")
        return Wiring(name, groups, oppose, source_path=path, source_text=text)


def parse_wiring_text(text: str, path: str | None = None) -> Wiring:
    return _WireParser(text).parse(text, path)


def parse_wiring_file(path: str) -> Wiring:
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    return parse_wiring_text(text, path)
