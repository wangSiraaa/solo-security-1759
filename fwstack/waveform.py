"""换牌波形：解释器每生效一笔记一条，逐线给出电平与持续时间，并做安全核验。

记录约定：
- 每笔（置位/清位/一笔并写）原子生效，分配全局笔序 seq；
- 两笔顺序写即使计时读数相同，也按笔序保留先后瞬态；
- 波形附起始电平（init）、场次结束时刻（finished_at）与所属配置。

安全核验（按接线单判定受电后）：
- 对向灯组在任何状态（含同刻两笔之间的零宽瞬态）都不得同时受电；
- 由一侧转到另一侧时，首次亮新侧之前必须连续全暗至少合同整拍数；
  单侧息灭后又亮回同侧不算换向，不触发暗期要求。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from .hooks import CLEAR, SET, WRITE, HookSheet
from .wiring import Wiring


def config_id(cfg: dict) -> str:
    """交付配置的内容指纹（与路径无关，配置内容一变即变）。"""
    payload = json.dumps(cfg, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def config_summary(cfg: dict) -> str:
    p, b = cfg["program"], cfg["board"]
    return (f"{p['name']}@{p['fingerprint']}+{b['name']}@{b['fingerprint']}"
            f"/{cfg['stack_model']}")


# ---------------------------------------------------------------- 波形记录

@dataclass
class Write:
    """一笔：一次原子生效的输出字写。"""
    seq: int         # 全局笔序（同刻多笔按此区分先后）
    t: int           # 生效时刻（微秒）
    point: str       # 挂点，如 "east_hold:exit"
    op: str          # set / clear / write
    operand: int
    before: int      # 写前输出字
    after: int       # 写后输出字


@dataclass
class LevelSegment:
    level: int       # 0 / 1
    start: int
    end: int         # 最后一段的 end 为场次结束时刻

    @property
    def duration(self) -> int:
        return self.end - self.start


class WaveRecorder:
    """挂在解释器帧进出点上的记录器；hooks 为 None 时解释器不创建它。"""

    def __init__(self, sheet: HookSheet):
        self.sheet = sheet
        self.out = sheet.init & sheet.mask
        self.seq = 0
        self.writes: list[Write] = []
        self._index: dict[tuple[str, str], list] = {}
        for h in sheet.hooks:
            self._index.setdefault((h.func, h.point), []).append(h)
        for lst in self._index.values():
            lst.sort(key=lambda h: h.order)

    def fire(self, func: str, point: str, t: int) -> None:
        """函数进出点触发：该点上的每一笔按声明顺序原子生效。"""
        for h in self._index.get((func, point), ()):
            before = self.out
            if h.op == SET:
                after = before | h.operand
            elif h.op == CLEAR:
                after = before & ~h.operand
            elif h.op == WRITE:
                after = h.operand
            else:  # pragma: no cover - 解析期已拦截
                raise ValueError(f"未知操作 {h.op!r}")
            after &= self.sheet.mask
            self.writes.append(Write(self.seq, t, f"{func}:{point}",
                                     h.op, h.operand, before, after))
            self.out = after
            self.seq += 1

    def to_session(self, cfg: dict, mode: str, finished_at: int) -> "WaveSession":
        return WaveSession(
            config=config_summary(cfg),
            cfg_id=config_id(cfg),
            hooks_name=self.sheet.name,
            hooks_id=self.sheet.fingerprint,
            mode=mode,
            width=self.sheet.width,
            init=self.sheet.init & self.sheet.mask,
            finished_at=finished_at,
            writes=list(self.writes),
        )


@dataclass
class WaveSession:
    """一场回放的换牌波形：附起始电平、场次结束时刻与所属配置。"""
    config: str          # 所属配置（人读摘要）
    cfg_id: str          # 所属配置内容指纹
    hooks_name: str
    hooks_id: str        # 挂写单指纹
    mode: str
    width: int
    init: int            # 起始输出字（起始电平）
    finished_at: int     # 场次结束时刻（微秒）
    writes: list[Write]

    def start_level(self, line: int) -> int:
        return (self.init >> line) & 1

    def line_changes(self, line: int) -> list[tuple[int, int, int]]:
        """该线每次翻转的 (时刻, 笔序, 新电平)，按实际生效先后排列。"""
        out: list[tuple[int, int, int]] = []
        cur = self.start_level(line)
        for w in self.writes:
            lvl = (w.after >> line) & 1
            if lvl != cur:
                out.append((w.t, w.seq, lvl))
                cur = lvl
        return out

    def line_segments(self, line: int) -> list[LevelSegment]:
        """该线的电平分段；同刻两笔之间的零宽瞬态也保留（duration==0）。"""
        segs: list[LevelSegment] = []
        lvl, start = self.start_level(line), 0
        for t, _seq, nl in self.line_changes(line):
            segs.append(LevelSegment(lvl, start, t))
            lvl, start = nl, t
        segs.append(LevelSegment(lvl, start, self.finished_at))
        return segs

    def to_json(self) -> dict:
        return {
            "schema": "fwstack/wave/v1",
            "config": self.config,
            "config_id": self.cfg_id,
            "hooks": {"name": self.hooks_name, "fingerprint": self.hooks_id},
            "mode": self.mode,
            "width": self.width,
            "init": self.init,
            "finished_at": self.finished_at,
            "writes": [w.__dict__ for w in self.writes],
            "lines": [
                {
                    "line": line,
                    "start_level": self.start_level(line),
                    "changes": [
                        {"t": t, "seq": seq, "level": lvl}
                        for t, seq, lvl in self.line_changes(line)
                    ],
                    "segments": [
                        {"level": s.level, "start": s.start,
                         "end": s.end, "duration": s.duration}
                        for s in self.line_segments(line)
                    ],
                }
                for line in range(self.width)
            ],
        }


# ---------------------------------------------------------------- 安全核验

@dataclass
class Contract:
    """场次合同：拍长与换向所需的最少连续全暗整拍数。"""
    tick_us: int
    min_dark_ticks: int

    @property
    def min_dark_us(self) -> int:
        return self.tick_us * self.min_dark_ticks


@dataclass
class Violation:
    kind: str                    # simultaneous / dark_gap
    pair: tuple[str, str]
    t: int                       # 发生时刻（微秒）
    write_seq: int | None        # 引发它的笔序（None=起始电平）
    point: str | None            # 引发它的挂点
    detail: str
    dark_us: int | None = None
    required_us: int | None = None
    deficit_ticks: int | None = None


@dataclass
class Transition:
    """一次换向记录（无论是否达标）。"""
    pair: tuple[str, str]
    to_side: str
    t: int
    write_seq: int | None
    dark_us: int
    required_us: int
    ok: bool


@dataclass
class CheckReport:
    ok: bool
    violations: list[Violation] = field(default_factory=list)
    transitions: list[Transition] = field(default_factory=list)

    @property
    def first(self) -> Violation | None:
        """最早坏掉的一处（按时刻、笔序）。"""
        if not self.violations:
            return None
        return min(self.violations,
                   key=lambda v: (v.t, -1 if v.write_seq is None else v.write_seq))


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def check_waveform(wiring: Wiring, contract: Contract, wave: WaveSession) -> CheckReport:
    """按接线单逐状态（含同刻瞬态）核验一份换牌波形。"""
    # 状态序列：起始电平 + 每笔之后；同刻多笔按笔序，零宽瞬态不丢
    states: list[tuple[int, int | None, int, Write | None]] = [
        (0, None, wave.init, None)
    ]
    states += [(w.t, w.seq, w.after, w) for w in wave.writes]

    violations: list[Violation] = []
    transitions: list[Transition] = []

    # 1) 对向灯组同时受电：每一个状态都查，哪怕两笔之间没有走过一拍
    for t, seq, out, w in states:
        en = wiring.energized(out)
        for a, b in wiring.oppose:
            if en.get(a) and en.get(b):
                if w is None:
                    detail = f"起始电平 0x{out:x} 已使对向灯组 {a}/{b} 同时受电"
                else:
                    detail = (f"第 {w.seq} 笔（{w.point}，t={t}us）生效后，"
                              f"对向灯组 {a}/{b} 同时受电")
                violations.append(Violation(
                    "simultaneous", (a, b), t, seq, w.point if w else None, detail,
                ))

    # 2) 换向暗期：首次亮新侧之前，连续全暗须 >= 合同整拍数
    for a, b in wiring.oppose:
        last_side: str | None = None   # 最近单独受电的一侧
        dark_start: int | None = None  # 当前连续全暗段的起点
        for t, seq, out, w in states:
            en = wiring.energized(out)
            on_a, on_b = en[a], en[b]
            if on_a and on_b:
                dark_start = None        # 同亮另由 simultaneous 报告
                continue
            if on_a or on_b:
                side = a if on_a else b
                if last_side is not None and side != last_side:
                    dark = 0 if dark_start is None else t - dark_start
                    ok = dark >= contract.min_dark_us
                    transitions.append(Transition(
                        (a, b), side, t, seq, dark, contract.min_dark_us, ok,
                    ))
                    if not ok:
                        deficit = _ceil_div(contract.min_dark_us - dark,
                                            contract.tick_us)
                        dark_ticks = dark // contract.tick_us
                        violations.append(Violation(
                            "dark_gap", (a, b), t, seq, w.point if w else None,
                            (f"换向 {last_side}→{side} 前连续全暗仅 {dark}us"
                             f"（{dark_ticks} 拍），合同要求 {contract.min_dark_ticks} 拍"
                             f"（{contract.min_dark_us}us），差 {deficit} 拍"
                             + (f"（第 {seq} 笔 {w.point}，t={t}us）" if w else "")),
                            dark_us=dark, required_us=contract.min_dark_us,
                            deficit_ticks=deficit,
                        ))
                last_side = side
                dark_start = None
            else:
                if dark_start is None:
                    dark_start = t

    violations.sort(key=lambda v: (v.t, -1 if v.write_seq is None else v.write_seq))
    return CheckReport(ok=not violations, violations=violations,
                       transitions=transitions)
