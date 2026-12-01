#!/usr/bin/env python3
"""换牌四幕演示：两组对向通行灯在换牌那几拍有没有同时受电？全程离线。

幕一：基线场——初始东灯亮，第4拍灭、西灯第7拍亮，独立常开线，合同暗2拍 -> 可开。
幕二：只把“点西灯”那一笔移到第3拍 -> 两组同亮，不能开。
幕三：恢复基线波形，仅把合同暗期改成4拍 -> 暗3拍，仍差一拍。
幕四：另一次正常交付 + 临时改接常闭联锁 + 同拍两笔连写 + 一笔并写 -> 验一张新场次单。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fwstack.analyzer import analyze
from fwstack.deliver import build_config, save_config
from fwstack.hooks import parse_hooks_file
from fwstack.interpreter import replay
from fwstack.model import SHARED
from fwstack.parser import parse_board_file, parse_program_file
from fwstack.permit import find_permit, run_session
from fwstack.cli import _print_assessment, _print_wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "build")
os.makedirs(OUT, exist_ok=True)
LEDGER = os.path.join(OUT, "permits.json")
CFG1 = os.path.join(OUT, "signctl_venue_shared.json")
CFG2 = os.path.join(OUT, "signctl2_venue_shared.json")


def hr(title: str) -> None:
    print("\n" + "=" * 76)
    print(title)
    print("=" * 76)


def deliver(prog_name: str, out_path: str) -> None:
    prog = parse_program_file(os.path.join(ROOT, "examples/programs", prog_name))
    board = parse_board_file(os.path.join(ROOT, "examples/boards/signboard.fwboard"), "VENUE")
    result = analyze(prog, board)
    if result.gaps:
        raise SystemExit(f"{prog_name} 在 VENUE 上存在缺口，无法交付: {result.gaps}")
    save_config(build_config(result, SHARED), out_path)
    print(f"已正常交付 {os.path.relpath(out_path, ROOT)}"
          f"（{prog_name} + VENUE，共享栈，指纹已绑定）")


def permit(session: str) -> dict:
    a = run_session(os.path.join(ROOT, "examples/sessions", session),
                    base_dir=ROOT, ledger_path=LEDGER)
    _print_assessment(a)
    return a


def main() -> None:
    if os.path.exists(LEDGER):
        os.remove(LEDGER)          # 演示从空台账开始，单号可复现

    hr("幕一：基线场——东灯第4拍灭、西灯第7拍亮，合同暗2拍")
    deliver("signctl.fw", CFG1)
    sheet = parse_hooks_file(os.path.join(ROOT, "examples/hooks/sign_base.fwhook"))
    import json
    with open(os.path.join(ROOT, "examples/events_sign.json"), encoding="utf-8") as fh:
        events = json.load(fh)
    import fwstack.deliver as d
    rep = replay(d.load_config(CFG1), events, mode="SIGN", base_dir=ROOT, hooks=sheet)
    print()
    _print_wave(rep.waveform)
    print()
    a1 = permit("sign_baseline.json")
    assert a1["status"] == "OPEN"
    print("\n>> 换牌那三拍（第4/5/6拍）两组通行灯均未同时受电，暗期3拍 >= 合同2拍，本场可开。")

    hr("幕二：只把“点西灯”那一笔移到第3拍（东灯仍第4拍才灭）")
    a2 = permit("sign_moved.json")
    assert a2["status"] == "REJECTED"
    print("\n>> 第3拍起两路输出同时为高，独立常开接法下两组同亮 -> 不能开。")

    hr("幕三：恢复基线波形，仅把本场合同暗期改成4拍")
    a3 = permit("sign_dark4.json")
    assert a3["status"] == "REJECTED"
    print("\n>> 暗期仍是3拍，合同要4拍，差一拍 -> 不能开。")

    hr("幕四：另一次正常交付 + 临时改接常闭联锁 + 同拍两笔连写 + 一笔并写")
    deliver("signctl2.fw", CFG2)
    a4 = permit("sign_nc.json")
    assert a4["status"] == "OPEN"
    print("\n>> 联锁接法下新场次核验通过，签发新开场单。")

    hr("交班复查：凭单号回看每一场的结论与最早失败点")
    for no in ("OPN-0001", "OPN-0002", "OPN-0003", "OPN-0004"):
        entry = find_permit(no, ledger_path=LEDGER)
        if entry is None:
            continue
        line = f"{no}  {entry['status']:<8}  {entry['session']}"
        f = entry.get("first_failure")
        if f:
            line += f"  | 最早失败: {f['detail']}"
        print(line)

    hr("演示结束")


if __name__ == "__main__":
    main()
