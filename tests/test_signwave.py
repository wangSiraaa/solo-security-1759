"""换牌波形 / 接线单 / 开场单的单元测试：python3 -m unittest discover -s tests。"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from fwstack.analyzer import analyze
from fwstack.cli import main as cli_main
from fwstack.deliver import build_config, save_config
from fwstack.hooks import HookParseError, parse_hooks_file, parse_hooks_text
from fwstack.interpreter import ReplayError, replay
from fwstack.model import SHARED
from fwstack.parser import parse_board_file, parse_program_file
from fwstack.permit import find_permit, run_session
from fwstack.waveform import Contract, check_waveform
from fwstack.wiring import WireParseError, parse_wiring_file, parse_wiring_text

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIGNCTL = os.path.join(ROOT, "examples/programs/signctl.fw")
SIGNCTL2 = os.path.join(ROOT, "examples/programs/signctl2.fw")
SIGNBOARD = os.path.join(ROOT, "examples/boards/signboard.fwboard")
SAMPLER = os.path.join(ROOT, "examples/programs/sampler.fw")
BOARDS = os.path.join(ROOT, "examples/boards/boards.fwboard")
HOOK_BASE = os.path.join(ROOT, "examples/hooks/sign_base.fwhook")
HOOK_MOVED = os.path.join(ROOT, "examples/hooks/sign_moved.fwhook")
HOOK_NC = os.path.join(ROOT, "examples/hooks/sign_nc.fwhook")
WIRE_NO = os.path.join(ROOT, "examples/wiring/venue_no.fwwire")
WIRE_NC = os.path.join(ROOT, "examples/wiring/venue_nc.fwwire")
EVENTS_SIGN = os.path.join(ROOT, "examples/events_sign.json")

CONTRACT2 = Contract(tick_us=1000, min_dark_ticks=2)


def sign_cfg(prog_path=SIGNCTL):
    prog = parse_program_file(prog_path)
    board = parse_board_file(SIGNBOARD, "VENUE")
    return build_config(analyze(prog, board), SHARED)


def sign_events():
    with open(EVENTS_SIGN, encoding="utf-8") as fh:
        return json.load(fh)


def wave_for(sheet_path, cfg=None, events=None):
    cfg = cfg or sign_cfg()
    sheet = parse_hooks_file(sheet_path)
    rep = replay(cfg, sign_events() if events is None else events,
                 mode="SIGN", base_dir=ROOT, hooks=sheet)
    return rep


class HookParserTests(unittest.TestCase):
    def test_parses_sheet(self):
        sheet = parse_hooks_file(HOOK_BASE)
        self.assertEqual(sheet.width, 2)
        self.assertEqual(sheet.init, 0x1)
        self.assertEqual(len(sheet.hooks), 2)
        h = sheet.at("east_hold", "exit")[0]
        self.assertEqual((h.op, h.operand), ("clear", 0x1))

    def test_rejects_bad_op_and_point(self):
        with self.assertRaises(HookParseError):
            parse_hooks_text("hooks t { at f enter poke 0x1; }")
        with self.assertRaises(HookParseError):
            parse_hooks_text("hooks t { at f middle set 0x1; }")

    def test_rejects_operand_overflow(self):
        with self.assertRaises(HookParseError):
            parse_hooks_text("hooks t { width 2; at f enter set 0x4; }")
        with self.assertRaises(HookParseError):
            parse_hooks_text("hooks t { width 2; init 0x4; }")


class WiringTests(unittest.TestCase):
    def test_no_nc_series_parallel(self):
        w = parse_wiring_text("""
        wiring t {
            group A { branch L0 & !L1; branch L2; }
            group B { branch L1; }
            oppose A B;
        }""")
        # L0 高且 L1 低 -> A 经支路1受电；L2 高 -> A 经并联支路2受电（一牌多路）
        self.assertTrue(w.energized(0b001)["A"])
        self.assertFalse(w.energized(0b011)["A"])   # L1 高，常闭触点断开
        self.assertTrue(w.energized(0b100)["A"])
        self.assertFalse(w.energized(0b000)["A"])
        self.assertEqual(w.max_line(), 2)

    def test_series_requires_all(self):
        w = parse_wiring_text("wiring t { group A { branch L0 & L2; } }")
        self.assertFalse(w.energized(0b001)["A"])
        self.assertFalse(w.energized(0b100)["A"])
        self.assertTrue(w.energized(0b101)["A"])

    def test_rejects_bad_contact_and_undeclared_oppose(self):
        with self.assertRaises(WireParseError):
            parse_wiring_text("wiring t { group A { branch X1; } }")
        with self.assertRaises(WireParseError):
            parse_wiring_text("wiring t { group A { branch L0; } oppose A B; }")


class WaveformTests(unittest.TestCase):
    def test_baseline_wave(self):
        rep = wave_for(HOOK_BASE)
        self.assertTrue(rep.ok, rep.violations)
        wave = rep.waveform
        self.assertIsNotNone(wave)
        # 每笔按实际生效先后记录：第4拍灭东、第7拍亮西
        self.assertEqual([(w.seq, w.t, w.op, w.after) for w in wave.writes],
                         [(0, 4000, "clear", 0x0), (1, 7000, "set", 0x2)])
        # 起始电平 / 结束时刻 / 所属配置
        self.assertEqual(wave.init, 0x1)
        self.assertEqual(wave.finished_at, rep.finished_at)
        self.assertIn("signctl", wave.config)
        self.assertTrue(wave.cfg_id)
        # 逐线电平与持续时间
        seg0 = wave.line_segments(0)
        self.assertEqual([(s.level, s.start, s.end) for s in seg0],
                         [(1, 0, 4000), (0, 4000, rep.finished_at)])
        seg1 = wave.line_segments(1)
        self.assertEqual([(s.level, s.start, s.end) for s in seg1],
                         [(0, 0, 7000), (1, 7000, rep.finished_at)])
        # 换牌那三拍（第4/5/6拍）两组都未受电
        wiring = parse_wiring_file(WIRE_NO)
        report = check_waveform(wiring, CONTRACT2, wave)
        self.assertTrue(report.ok, [v.detail for v in report.violations])
        self.assertEqual(len(report.transitions), 1)
        tr = report.transitions[0]
        self.assertEqual((tr.to_side, tr.t, tr.dark_us), ("WEST", 7000, 3000))

    def test_same_tick_two_writes_keep_transient(self):
        # 同拍两笔连写：先亮西后灭东，中间瞬态两组同亮（即使没走过一拍也算）
        sheet = parse_hooks_text("""
        hooks t { width 2; init 0x1;
                  at east_hold exit set 0x2;
                  at east_hold exit clear 0x1; }""")
        rep = replay(sign_cfg(), sign_events(), mode="SIGN", base_dir=ROOT, hooks=sheet)
        wave = rep.waveform
        self.assertEqual([(w.seq, w.t, w.after) for w in wave.writes],
                         [(0, 4000, 0x3), (1, 4000, 0x2)])
        wiring = parse_wiring_file(WIRE_NO)
        report = check_waveform(wiring, CONTRACT2, wave)
        self.assertFalse(report.ok)
        first = report.first
        self.assertEqual(first.kind, "simultaneous")
        self.assertEqual((first.t, first.write_seq), (4000, 0))
        # 顺序反过来（先灭东后亮西）就没有同亮，但暗期为 0 拍
        sheet2 = parse_hooks_text("""
        hooks t { width 2; init 0x1;
                  at east_hold exit clear 0x1;
                  at east_hold exit set 0x2; }""")
        wave2 = replay(sign_cfg(), sign_events(), mode="SIGN",
                       base_dir=ROOT, hooks=sheet2).waveform
        report2 = check_waveform(wiring, CONTRACT2, wave2)
        self.assertFalse(report2.ok)
        self.assertEqual(report2.first.kind, "dark_gap")
        self.assertEqual(report2.first.dark_us, 0)
        # 合同允许 0 拍暗期时，同拍先灭后亮可过
        report3 = check_waveform(wiring, Contract(1000, 0), wave2)
        self.assertTrue(report3.ok, [v.detail for v in report3.violations])

    def test_combined_write_is_atomic(self):
        # 一笔并写：灭东与亮西同笔原子生效，不产生同亮瞬态
        sheet = parse_hooks_text("""
        hooks t { width 2; init 0x1; at east_hold exit write 0x2; }""")
        wave = replay(sign_cfg(), sign_events(), mode="SIGN",
                      base_dir=ROOT, hooks=sheet).waveform
        self.assertEqual([(w.seq, w.after) for w in wave.writes], [(0, 0x2)])
        wiring = parse_wiring_file(WIRE_NO)
        report = check_waveform(wiring, Contract(1000, 0), wave)
        self.assertTrue(report.ok, [v.detail for v in report.violations])
        # 但暗期为 0，合同要 2 拍时不许开
        report2 = check_waveform(wiring, CONTRACT2, wave)
        self.assertFalse(report2.ok)
        self.assertEqual(report2.first.kind, "dark_gap")

    def test_nc_interlock_changes_energizing(self):
        # 同一波形（两路输出同时为高）：独立常开下两组同亮，联锁常闭下两组都不受电
        sheet = parse_hooks_text("""
        hooks t { width 2; init 0x1;
                  at east_hold exit set 0x2;
                  at east_hold exit set 0x1; }""")
        wave = replay(sign_cfg(), sign_events(), mode="SIGN",
                      base_dir=ROOT, hooks=sheet).waveform
        self.assertEqual(wave.writes[-1].after, 0x3)
        no = check_waveform(parse_wiring_file(WIRE_NO), CONTRACT2, wave)
        self.assertFalse(no.ok)
        self.assertEqual(no.first.kind, "simultaneous")
        nc = check_waveform(parse_wiring_file(WIRE_NC), CONTRACT2, wave)
        self.assertTrue(nc.ok, [v.detail for v in nc.violations])

    def test_never_entered_functions_never_toggle(self):
        # spare 从未被调用；没有 low 事件时 lo_isr 从未进入——都不得拨灯
        sheet = parse_hooks_text("""
        hooks t { width 2; init 0x1;
                  at spare enter set 0x2;
                  at lo_isr exit set 0x2; }""")
        rep = replay(sign_cfg(), [{"at": 500, "level": "high"}],
                     mode="SIGN", base_dir=ROOT, hooks=sheet)
        self.assertEqual(rep.waveform.writes, [])
        seg = rep.waveform.line_segments(1)
        self.assertEqual([(s.level, s.duration) for s in seg],
                         [(0, rep.finished_at)])

    def test_old_course_without_hooks_still_samples(self):
        # 旧课（无输出接线）：不挂写单，正常开机出采样，不带波形
        prog = parse_program_file(SAMPLER)
        board = parse_board_file(BOARDS, "NANO")
        cfg = build_config(analyze(prog, board), SHARED)
        rep = replay(cfg, [{"at": 1000, "level": "low"}], mode="SAMPLE", base_dir=ROOT)
        self.assertTrue(rep.ok, rep.violations)
        self.assertIsNone(rep.waveform)
        self.assertEqual(len(rep.records), 1)

    def test_hook_on_unknown_function_rejected(self):
        sheet = parse_hooks_text("hooks t { at nosuch enter set 0x1; }")
        with self.assertRaises(ReplayError):
            replay(sign_cfg(), [], mode="SIGN", base_dir=ROOT, hooks=sheet)

    def test_same_side_relight_is_not_direction_change(self):
        # 东灯灭又亮回东灯：不算换向，合同暗期再长也不触发
        sheet = parse_hooks_text("""
        hooks t { width 2; init 0x1;
                  at east_hold exit clear 0x1;
                  at dark_gap exit set 0x1; }""")
        wave = replay(sign_cfg(), sign_events(), mode="SIGN",
                      base_dir=ROOT, hooks=sheet).waveform
        report = check_waveform(parse_wiring_file(WIRE_NO), Contract(1000, 10), wave)
        self.assertTrue(report.ok, [v.detail for v in report.violations])
        self.assertEqual(report.transitions, [])

    def test_initial_both_on_is_violation(self):
        sheet = parse_hooks_text("hooks t { width 2; init 0x3; }")
        wave = replay(sign_cfg(), [], mode="SIGN", base_dir=ROOT, hooks=sheet).waveform
        report = check_waveform(parse_wiring_file(WIRE_NO), CONTRACT2, wave)
        self.assertFalse(report.ok)
        self.assertEqual(report.first.kind, "simultaneous")
        self.assertIsNone(report.first.write_seq)   # 起始电平即同亮


class PermitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ledger = os.path.join(self.tmp, "permits.json")
        self.cfg1 = os.path.join(self.tmp, "signctl.json")
        self.cfg2 = os.path.join(self.tmp, "signctl2.json")
        save_config(sign_cfg(), self.cfg1)
        save_config(sign_cfg(SIGNCTL2), self.cfg2)

    def _session(self, name, contract, wiring, replays):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({
                "schema": "fwstack/session/v1",
                "name": name,
                "contract": contract,
                "wiring": wiring,
                "replays": replays,
            }, fh, ensure_ascii=False)
        return path

    def _spec(self, cfg, hooks):
        return {"config": cfg, "events": EVENTS_SIGN, "hooks": hooks, "mode": "SIGN"}

    def test_baseline_session_opens(self):
        # 初始东灯亮，第4拍灭、西灯第7拍亮，独立常开线，合同暗2拍 -> 可开
        path = self._session("基线场", {"tick_us": 1000, "min_dark_ticks": 2},
                             WIRE_NO, [self._spec(self.cfg1, HOOK_BASE)])
        a = run_session(path, base_dir=ROOT, ledger_path=self.ledger)
        self.assertEqual(a["status"], "OPEN")
        self.assertEqual(a["permit_no"], "OPN-0001")
        self.assertIsNone(a["first_failure"])
        entry = find_permit("OPN-0001", ledger_path=self.ledger)
        self.assertEqual(entry["status"], "OPEN")
        self.assertEqual(entry["replays"][0]["finished_at"], 10100)

    def test_moved_west_light_rejected_simultaneous(self):
        # 西灯提前到第3拍而东灯第4拍才灭 -> 同亮，不能开
        path = self._session("西灯提前场", {"tick_us": 1000, "min_dark_ticks": 2},
                             WIRE_NO, [self._spec(self.cfg1, HOOK_MOVED)])
        a = run_session(path, base_dir=ROOT, ledger_path=self.ledger)
        self.assertEqual(a["status"], "REJECTED")
        f = a["first_failure"]
        self.assertEqual(f["kind"], "simultaneous")
        self.assertEqual((f["write_seq"], f["t"]), (0, 3000))
        self.assertIn("mark_b", f["point"])

    def test_dark4_contract_rejected_by_one_tick(self):
        # 恢复基线波形，仅把合同暗期改成4拍 -> 暗3拍，仍差一拍
        path = self._session("暗期4拍场", {"tick_us": 1000, "min_dark_ticks": 4},
                             WIRE_NO, [self._spec(self.cfg1, HOOK_BASE)])
        a = run_session(path, base_dir=ROOT, ledger_path=self.ledger)
        self.assertEqual(a["status"], "REJECTED")
        f = a["first_failure"]
        self.assertEqual(f["kind"], "dark_gap")
        self.assertEqual(f["deficit_ticks"], 1)
        self.assertEqual((f["write_seq"], f["t"]), (1, 7000))

    def test_nc_session_from_another_delivery_opens(self):
        # 另一次正常交付 + 临时改接常闭联锁 + 同拍两笔连写 + 一笔并写 -> 新场次单
        path = self._session("联锁新场", {"tick_us": 1000, "min_dark_ticks": 2},
                             WIRE_NC, [self._spec(self.cfg2, HOOK_NC)])
        a = run_session(path, base_dir=ROOT, ledger_path=self.ledger)
        self.assertEqual(a["status"], "OPEN")
        writes = a["replays"][0]["writes"]
        # 同拍两笔（t=4000）先后有序，第7拍一笔并写
        self.assertEqual([(w["seq"], w["t"], w["op"]) for w in writes],
                         [(0, 4000, "clear"), (1, 4000, "set"), (2, 7000, "write")])

    def test_ledger_numbers_and_recheck(self):
        for name, hooks, wiring in (
                ("基线场", HOOK_BASE, WIRE_NO),
                ("西灯提前场", HOOK_MOVED, WIRE_NO)):
            path = self._session(name, {"tick_us": 1000, "min_dark_ticks": 2},
                                 wiring, [self._spec(self.cfg1, hooks)])
            run_session(path, base_dir=ROOT, ledger_path=self.ledger)
        first = find_permit("OPN-0001", ledger_path=self.ledger)
        second = find_permit("OPN-0002", ledger_path=self.ledger)
        self.assertEqual(first["status"], "OPEN")
        self.assertEqual(second["status"], "REJECTED")
        # 凭单号复查：最早坏在哪次写
        self.assertEqual(second["first_failure"]["write_seq"], 0)
        self.assertIsNone(find_permit("OPN-0003", ledger_path=self.ledger))

    def test_stale_config_fails_session(self):
        # 交付配置指纹失效（程序已变动）-> 该份预定回放不过关，整场拒单
        with open(self.cfg1, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["program"]["fingerprint"] = "0" * 16
        stale = os.path.join(self.tmp, "stale.json")
        save_config(cfg, stale)
        path = self._session("失效场", {"tick_us": 1000, "min_dark_ticks": 2},
                             WIRE_NO, [self._spec(stale, HOOK_BASE)])
        a = run_session(path, base_dir=ROOT, ledger_path=self.ledger)
        self.assertEqual(a["status"], "REJECTED")
        self.assertEqual(a["first_failure"]["kind"], "replay")
        self.assertIn("指纹失配", a["first_failure"]["detail"])

    def test_every_scheduled_replay_must_pass(self):
        # 两份预定回放：第二份（西灯提前）不过关 -> 整场拒单
        path = self._session("双回放场", {"tick_us": 1000, "min_dark_ticks": 2},
                             WIRE_NO, [self._spec(self.cfg1, HOOK_BASE),
                                       self._spec(self.cfg1, HOOK_MOVED)])
        a = run_session(path, base_dir=ROOT, ledger_path=self.ledger)
        self.assertEqual(a["status"], "REJECTED")
        self.assertTrue(a["replays"][0]["ok"])
        self.assertFalse(a["replays"][1]["ok"])
        self.assertEqual(a["first_failure"]["replay_index"], 1)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ledger = os.path.join(self.tmp, "permits.json")
        self.cfg = os.path.join(self.tmp, "signctl.json")
        save_config(sign_cfg(), self.cfg)

    def _run_cli(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(argv)
        return code, buf.getvalue()

    def _session(self, name, hooks):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({
                "schema": "fwstack/session/v1",
                "name": name,
                "contract": {"tick_us": 1000, "min_dark_ticks": 2},
                "wiring": WIRE_NO,
                "replays": [{"config": self.cfg, "events": EVENTS_SIGN,
                             "hooks": hooks, "mode": "SIGN"}],
            }, fh, ensure_ascii=False)
        return path

    def test_wave_cli_emits_json(self):
        out = os.path.join(self.tmp, "wave.json")
        code, text = self._run_cli([
            "wave", self.cfg, EVENTS_SIGN, "--hooks", HOOK_BASE,
            "--mode", "SIGN", "--base-dir", ROOT, "--json-out", out])
        self.assertEqual(code, 0)
        self.assertIn("换牌波形", text)
        with open(out, encoding="utf-8") as fh:
            wave = json.load(fh)
        self.assertEqual(wave["schema"], "fwstack/wave/v1")
        self.assertEqual(wave["init"], 1)
        self.assertEqual([w["t"] for w in wave["writes"]], [4000, 7000])
        self.assertEqual(wave["lines"][0]["start_level"], 1)
        self.assertEqual(wave["lines"][0]["segments"][0]["duration"], 4000)

    def test_permit_and_show_cli(self):
        good = self._session("基线场.json", HOOK_BASE)
        code, text = self._run_cli(["permit", good, "--base-dir", ROOT,
                                    "--ledger", self.ledger])
        self.assertEqual(code, 0)
        self.assertIn("开场单 OPN-0001 已签发", text)

        bad = self._session("西灯提前场.json", HOOK_MOVED)
        code, text = self._run_cli(["permit", bad, "--base-dir", ROOT,
                                    "--ledger", self.ledger])
        self.assertEqual(code, 2)
        self.assertIn("拒单 OPN-0002", text)

        code, text = self._run_cli(["permit-show", "OPN-0002",
                                    "--ledger", self.ledger])
        self.assertEqual(code, 0)
        self.assertIn("同时受电", text)
        code, _ = self._run_cli(["permit-show", "OPN-9999",
                                 "--ledger", self.ledger])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
