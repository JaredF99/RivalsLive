"""Local Marvel Rivals process and multi-account active UID detector."""

from __future__ import annotations

import ctypes
import json
import os
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

# Actual Unreal Engine game executable names (deliberately excludes launcher).
GAME_PROCESS_NAMES: Set[str] = {
    "marvel-win64-shipping.exe",
    "marvelrivals.exe",
    "marvel_rivals.exe",
}


@dataclass(frozen=True)
class LocalDetection:
    game_running: bool
    uid: Optional[str]
    source: Optional[str] = None
    timestamp: float = 0.0


def default_marvel_saved_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "Marvel" / "Saved"
    return Path.home() / "AppData" / "Local" / "Marvel" / "Saved"


def is_marvel_rivals_running() -> bool:
    """Return True if the Marvel Rivals game process is currently running (Win32 Toolhelp32)."""
    if os.name != "nt":
        return False

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(wintypes.ULONG)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE or not snapshot:
        return False

    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return False
        while True:
            exe_name = entry.szExeFile.lower()
            if exe_name in GAME_PROCESS_NAMES:
                return True
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
        return False
    finally:
        kernel32.CloseHandle(snapshot)


def _is_valid_uid(value: str) -> bool:
    return value.isdigit() and 5 <= len(value) <= 15


def _scan_chat_txt(saved_dir: Path) -> Dict[str, Tuple[float, str]]:
    """Parse chat.txt for per-UID login/activity timestamps (unread_ts in ms)."""
    results: Dict[str, Tuple[float, str]] = {}
    chat_file = saved_dir / "chat.txt"
    if not chat_file.is_file():
        return results
    try:
        raw = json.loads(chat_file.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return results
    if not isinstance(raw, dict):
        return results

    for uid_str, info in raw.items():
        if not _is_valid_uid(str(uid_str)) or not isinstance(info, dict):
            continue
        ts = info.get("unread_ts")
        if isinstance(ts, (int, float)) and ts > 0:
            ts_sec = float(ts) / 1000.0 if ts > 1e11 else float(ts)
            results[str(uid_str)] = (ts_sec, "chat.txt")
    return results


def _scan_saved_config_uids(saved_dir: Path) -> Dict[str, Tuple[float, str]]:
    """Inspect Saved/Config/<UID>/MarvelUserSetting.json modification times."""
    results: Dict[str, Tuple[float, str]] = {}
    cfg_root = saved_dir / "Saved" / "Config"
    if not cfg_root.is_dir():
        return results
    try:
        for child in cfg_root.iterdir():
            if not child.is_dir() or not _is_valid_uid(child.name):
                continue
            latest_mtime = 0.0
            try:
                for sub in child.iterdir():
                    if sub.is_file():
                        mt = sub.stat().st_mtime
                        if mt > latest_mtime:
                            latest_mtime = mt
            except OSError:
                continue
            if latest_mtime > 0:
                results[child.name] = (latest_mtime, "Saved/Config")
    except OSError:
        return results
    return results


def _scan_user_configs_uids(saved_dir: Path) -> Dict[str, Tuple[float, str]]:
    """Inspect user_configs/<UID>/* modification times."""
    results: Dict[str, Tuple[float, str]] = {}
    uc_root = saved_dir / "user_configs"
    if not uc_root.is_dir():
        return results
    try:
        for child in uc_root.iterdir():
            if not child.is_dir() or not _is_valid_uid(child.name):
                continue
            latest_mtime = 0.0
            try:
                for sub in child.iterdir():
                    if sub.is_file():
                        mt = sub.stat().st_mtime
                        if mt > latest_mtime:
                            latest_mtime = mt
            except OSError:
                continue
            if latest_mtime > 0:
                results[child.name] = (latest_mtime, "user_configs")
    except OSError:
        return results
    return results


def detect_active_uid(saved_dir: Optional[Path] = None) -> Tuple[Optional[str], Optional[str], float]:
    """Return (uid, source, timestamp) for the most recently active local Marvel Rivals account."""
    root = saved_dir if saved_dir is not None else default_marvel_saved_dir()
    if not root.exists():
        return (None, None, 0.0)

    best_by_uid: Dict[str, Tuple[float, str]] = {}
    for scanner in (_scan_chat_txt, _scan_saved_config_uids, _scan_user_configs_uids):
        for uid, (ts, src) in scanner(root).items():
            prev = best_by_uid.get(uid)
            if prev is None or ts > prev[0]:
                best_by_uid[uid] = (ts, src)

    if not best_by_uid:
        return (None, None, 0.0)

    winner_uid, (winner_ts, winner_src) = max(best_by_uid.items(), key=lambda kv: kv[1][0])
    return (winner_uid, winner_src, winner_ts)


class LocalGameDetector:
    """Combines Win32 process check with local Marvel Rivals UID discovery."""

    def __init__(self, saved_dir: Optional[Path] = None) -> None:
        self.saved_dir = saved_dir if saved_dir is not None else default_marvel_saved_dir()

    def detect(self) -> LocalDetection:
        running = is_marvel_rivals_running()
        uid, source, ts = detect_active_uid(self.saved_dir)
        return LocalDetection(game_running=running, uid=uid, source=source, timestamp=ts)
