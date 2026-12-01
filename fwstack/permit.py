"""开场单：本场实际接线下，每份预定回放都过关才签发；交班可凭单号复查。

场次单（JSON，schema fwstack/session/v1）：

    {
      "schema": "fwstack/session/v1",
      "name": "东西向换牌·基线场",
      "contract": {"tick_us": 1000, "min_dark_ticks": 2},
      "wiring": "../wiring/venue_no.fwwire",        # 本场实际接线（接线单）
      "replays": [                                   # 每份预定回放
        {"config": "../../build/signctl_venue_shared.json",
         "events": "../events_sign.json",
         "hooks":  "../hooks/sign_base.fwhook",
         "mode":    "SIGN"}
      ]
    }

每份预定回放都要：回放本身达标（采样承诺不破）＋ 换牌核验通过
（对向灯组不同时受电、换向暗期够拍），才给本场实际接线签发开场单。
每次核验（无论签发还是拒单）都记入台账并分配单号；拒单记录最早坏在
哪次写或差几拍，交班凭单号即可复查。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict

from .deliver import fingerprint, load_config
from .hooks import HookParseError, parse_hooks_file
from .interpreter import ReplayError, replay
from .waveform import Contract, check_waveform
from .wiring import parse_wiring_file

SESSION_SCHEMA = "fwstack/session/v1"
LEDGER_SCHEMA = "fwstack/permits/v1"
DEFAULT_LEDGER = "permits.json"


class SessionError(Exception):
    pass


# ---------------------------------------------------------------- 场次单

def load_session(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        try:
            session = json.load(fh)
        except json.JSONDecodeError as exc:
            raise SessionError(f"{path}: 场次单不是合法 JSON：{exc}") from None
    if session.get("schema") != SESSION_SCHEMA:
        raise SessionError(f"{path}: 不支持的场次单格式 {session.get('schema')!r}")
    contract = session.get("contract")
    if not isinstance(contract, dict):
        raise SessionError(f"{path}: 缺少 contract（合同：拍长与换向暗期）")
    tick_us = contract.get("tick_us")
    min_dark = contract.get("min_dark_ticks")
    if not isinstance(tick_us, int) or tick_us <= 0:
        raise SessionError(f"{path}: contract.tick_us 应为正整数（微秒）")
    if not isinstance(min_dark, int) or min_dark < 0:
        raise SessionError(f"{path}: contract.min_dark_ticks 应为非负整数（拍）")
    if not session.get("wiring"):
        raise SessionError(f"{path}: 缺少 wiring（本场实际接线的接线单）")
    replays = session.get("replays")
    if not isinstance(replays, list) or not replays:
        raise SessionError(f"{path}: 至少需要一份预定回放（replays）")
    for i, spec in enumerate(replays):
        if not isinstance(spec, dict) or not spec.get("config") or not spec.get("hooks"):
            raise SessionError(f"{path}: 第 {i} 份回放缺少 config 或 hooks")
    return session


def _join(base: str, ref: str) -> str:
    return ref if os.path.isabs(ref) else os.path.join(base, ref)


# ---------------------------------------------------------------- 核验

def _check_one_replay(spec: dict, sdir: str, base_dir: str,
                      wiring, contract: Contract) -> dict:
    """跑一份预定回放并核验换牌安全；返回该回放的核验明细。"""
    cfg_path = _join(sdir, spec["config"])
    hooks_path = _join(sdir, spec["hooks"])
    events_path = _join(sdir, spec["events"]) if spec.get("events") else None
    result = {
        "config": spec["config"],
        "hooks": spec["hooks"],
        "events": spec.get("events"),
        "mode": spec.get("mode"),
        "ok": False,
        "error": None,
        "sampling_violations": [],
        "lamp_violations": [],
        "transitions": [],
        "writes": [],
        "finished_at": None,
        "wave": None,
    }
    try:
        cfg = load_config(cfg_path)
        sheet = parse_hooks_file(hooks_path)
        event_list = []
        if events_path:
            with open(events_path, "r", encoding="utf-8") as fh:
                event_list = json.load(fh)
        rep = replay(cfg, event_list, mode=spec.get("mode"),
                     base_dir=base_dir, hooks=sheet)
    except (ReplayError, SessionError, HookParseError, ValueError, OSError) as exc:
        result["error"] = str(exc)
        return result

    wave = rep.waveform
    result["mode"] = rep.mode
    result["finished_at"] = rep.finished_at
    result["sampling_violations"] = list(rep.violations)
    result["writes"] = [asdict(w) for w in wave.writes]
    result["wave"] = wave.to_json()

    lamp_violations: list[str] = []
    if wiring.max_line() >= wave.width:
        lamp_violations.append(
            f"接线单引用了 L{wiring.max_line()}，但挂写单输出字只有 {wave.width} 路"
        )
    report = check_waveform(wiring, contract, wave)
    lamp_violations += [v.detail for v in report.violations]
    result["lamp_violations"] = lamp_violations
    result["transitions"] = [asdict(t) for t in report.transitions]
    result["_report"] = report          # 内部用，落台账前剔除
    result["ok"] = rep.ok and not lamp_violations
    return result


def run_session(session_path: str, base_dir: str = ".",
                ledger_path: str | None = None) -> dict:
    """核验一场：每份预定回放都过关才签发开场单；结果记入台账。"""
    session = load_session(session_path)
    sdir = os.path.dirname(os.path.abspath(session_path))
    with open(session_path, "r", encoding="utf-8") as fh:
        session_fp = fingerprint(fh.read())
    wiring_path = _join(sdir, session["wiring"])
    wiring = parse_wiring_file(wiring_path)
    contract = Contract(session["contract"]["tick_us"],
                        session["contract"]["min_dark_ticks"])

    replays = [
        _check_one_replay(spec, sdir, base_dir, wiring, contract)
        for spec in session["replays"]
    ]
    ok = all(r["ok"] for r in replays)

    # 最早失败：先按回放次序，再按 (时刻, 笔序)
    first_failure = None
    for idx, r in enumerate(replays):
        if r["ok"]:
            continue
        if r["error"] is not None:
            first_failure = {"replay_index": idx, "kind": "replay",
                             "detail": r["error"]}
        elif r["sampling_violations"]:
            first_failure = {"replay_index": idx, "kind": "sampling",
                             "detail": r["sampling_violations"][0]}
        else:
            report = r.get("_report")
            if report is not None and report.first is not None:
                v = report.first
                first_failure = {
                    "replay_index": idx, "kind": v.kind, "t": v.t,
                    "write_seq": v.write_seq, "point": v.point,
                    "deficit_ticks": v.deficit_ticks, "detail": v.detail,
                }
        break

    assessment = {
        "permit_no": None,      # 落台账时分配
        "status": "OPEN" if ok else "REJECTED",
        "session": session.get("name", os.path.basename(session_path)),
        "session_path": session_path,
        "session_fingerprint": session_fp,
        "contract": dict(session["contract"]),
        "wiring": {"path": session["wiring"], "name": wiring.name,
                   "fingerprint": wiring.fingerprint},
        "replays": [
            {k: v for k, v in r.items() if not k.startswith("_")}
            for r in replays
        ],
        "first_failure": first_failure,
    }
    no = _append_ledger(ledger_path or DEFAULT_LEDGER, assessment)
    assessment["permit_no"] = no
    return assessment


# ---------------------------------------------------------------- 台账

def _load_ledger(path: str) -> dict:
    if not os.path.exists(path):
        return {"schema": LEDGER_SCHEMA, "next_no": 1, "entries": []}
    with open(path, "r", encoding="utf-8") as fh:
        ledger = json.load(fh)
    if ledger.get("schema") != LEDGER_SCHEMA:
        raise SessionError(f"{path}: 不支持的开场单台账格式 {ledger.get('schema')!r}")
    return ledger


def _append_ledger(path: str, assessment: dict) -> str:
    ledger = _load_ledger(path)
    no = f"OPN-{ledger['next_no']:04d}"
    ledger["next_no"] += 1
    entry = dict(assessment)
    entry["permit_no"] = no
    ledger["entries"].append(entry)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(ledger, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return no


def find_permit(permit_no: str, ledger_path: str = DEFAULT_LEDGER) -> dict | None:
    """凭单号复查台账记录。"""
    ledger = _load_ledger(ledger_path)
    for entry in ledger["entries"]:
        if entry["permit_no"] == permit_no:
            return entry
    return None
