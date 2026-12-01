"""fwstack：完全离线的固件栈检查与装板工具（仅依赖 Python 标准库）。"""
from .analyzer import analyze
from .deliver import build_config, load_config, save_config, verify_fingerprints
from .hooks import parse_hooks_file, parse_hooks_text
from .interpreter import ReplayError, replay
from .parser import parse_board_file, parse_program_file
from .permit import find_permit, run_session
from .waveform import Contract, check_waveform
from .wiring import parse_wiring_file, parse_wiring_text

__all__ = [
    "analyze",
    "build_config",
    "load_config",
    "save_config",
    "verify_fingerprints",
    "replay",
    "ReplayError",
    "parse_board_file",
    "parse_program_file",
    "parse_hooks_file",
    "parse_hooks_text",
    "parse_wiring_file",
    "parse_wiring_text",
    "Contract",
    "check_waveform",
    "run_session",
    "find_permit",
]
