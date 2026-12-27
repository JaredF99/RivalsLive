"""Persistent disk + memory cache for rivalsdata.com API responses.

Minimizes redundant API calls across matches, hidden-player reveals, and app restarts:
- All-season peak rank profiles (PlayerProfileExtras): 24h TTL (6h when comp W/L fallback needed,
  30m negative cache when player profile is private/unavailable).
- Recent matches (PlayerRecentSummary): fingerprint-aware TTL — stays valid up to 60m when a
  player's (wins, losses, games) count from /live is unchanged, refreshes after 5m if new games
  were played, or uses a 20m fallback TTL when no game-count fingerprint is available.
- Live match snapshots (raw /live payload): 45m TTL keyed by (uid, start_time_seconds),
  eliminating redundant /live calls on mid-match restarts or Auto/Manual toggles.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .constants import avatar_url, build_rank_info, get_hero, resolve_app_data_dir
from .models import (
    LiveGame,
    PlayerProfileExtras,
    PlayerRecentSummary,
    RecentHeroStat,
    parse_live_game,
)

CACHE_SCHEMA_VERSION = 2

# TTLs in seconds
PROFILE_CACHE_TTL_SECONDS = 86400.0  # 24h — all-season peak rank rarely changes
PROFILE_FALLBACK_WL_TTL_SECONDS = 21600.0  # 6h — when /live lacks seasonal comp W/L
PROFILE_NEGATIVE_TTL_SECONDS = 1800.0  # 30m — private/unranked/error negative cache

RECENT_CACHE_TTL_SECONDS = 1200.0  # 20m default when no game-count fingerprint
RECENT_UNCHANGED_TTL_SECONDS = 3600.0  # 60m when (wins, losses, games) unchanged
RECENT_MIN_REFRESH_SECONDS = 300.0  # 5m floor even if game count changed
RECENT_NEGATIVE_TTL_SECONDS = 1800.0  # 30m negative cache when 0 matches / unavailable

LIVE_GAME_CACHE_TTL_SECONDS = 2700.0  # 45m — single match never exceeds this

MAX_PROFILE_ENTRIES = 600
MAX_RECENT_ENTRIES = 400
MAX_LIVE_ENTRIES = 4

GamesFingerprint = Tuple[int, int, int]


def default_api_cache_path() -> Path:
    return resolve_app_data_dir() / "cache" / "api_cache.json"


class ApiResponseCache:
    """Thread-safe, atomically persisted JSON cache for profile, recent-match, and live responses."""

    def __init__(self, path: Optional[Path] = None, auto_flush_interval: float = 5.0) -> None:
        self.path = path
        self.auto_flush_interval = auto_flush_interval
        self._lock = threading.Lock()
        self._dirty = False
        self._last_flush_mono = 0.0

        # uid -> (fetched_wall, PlayerProfileExtras, is_negative)
        self._profiles: Dict[str, Tuple[float, PlayerProfileExtras, bool]] = {}
        # uid -> (fetched_wall, PlayerRecentSummary, Optional[GamesFingerprint], is_negative)
        self._recent: Dict[str, Tuple[float, PlayerRecentSummary, Optional[GamesFingerprint], bool]] = {}
        # "<uid>:<start_time>" -> (saved_wall, raw_dict)
        self._live_raw: Dict[str, Tuple[float, Dict[str, Any]]] = {}

        if self.path is not None:
            self._load_from_disk()

    # ------------------------------------------------------------------
    # Profile Extras (All-Season Peak Rank + Fallback Comp W/L)
    # ------------------------------------------------------------------

    def get_profile(
        self,
        uid: str,
        now_wall: Optional[float] = None,
        need_comp_wl: bool = False,
        allow_expired: bool = False,
    ) -> Optional[PlayerProfileExtras]:
        now = time.time() if now_wall is None else now_wall
        with self._lock:
            entry = self._profiles.get(uid)
            if entry is None:
                return None
            fetched_wall, extras, is_negative = entry
            if allow_expired:
                return extras
            age = now - fetched_wall
            if age < 0.0:
                return None
            if is_negative:
                ttl = PROFILE_NEGATIVE_TTL_SECONDS
            elif need_comp_wl:
                ttl = PROFILE_FALLBACK_WL_TTL_SECONDS
            else:
                ttl = PROFILE_CACHE_TTL_SECONDS
            return extras if age < ttl else None

    def put_profile(
        self,
        extras: PlayerProfileExtras,
        now_wall: Optional[float] = None,
        is_negative: bool = False,
        flush_now: bool = False,
    ) -> None:
        now = time.time() if now_wall is None else now_wall
        with self._lock:
            self._profiles[extras.uid] = (now, extras, is_negative)
            self._prune_dict(self._profiles, MAX_PROFILE_ENTRIES)
            self._dirty = True
            should_flush = flush_now or (
                self.path is not None and (time.monotonic() - self._last_flush_mono) >= self.auto_flush_interval
            )
        if should_flush:
            self.flush()

    # ------------------------------------------------------------------
    # Recent Matches (with Game-Count Fingerprint Smart Invalidation)
    # ------------------------------------------------------------------

    def get_recent(
        self,
        uid: str,
        games_fingerprint: Optional[GamesFingerprint] = None,
        now_wall: Optional[float] = None,
        allow_expired: bool = False,
    ) -> Optional[PlayerRecentSummary]:
        now = time.time() if now_wall is None else now_wall
        with self._lock:
            entry = self._recent.get(uid)
            if entry is None:
                return None
            fetched_wall, summary, cached_fp, is_negative = entry
            if allow_expired:
                return summary
            age = now - fetched_wall
            if age < 0.0:
                return None

            if games_fingerprint is not None and cached_fp is not None:
                if games_fingerprint == cached_fp:
                    ttl = RECENT_UNCHANGED_TTL_SECONDS
                else:
                    ttl = RECENT_MIN_REFRESH_SECONDS
            elif is_negative:
                ttl = RECENT_NEGATIVE_TTL_SECONDS
            else:
                ttl = RECENT_CACHE_TTL_SECONDS

            return summary if age < ttl else None

    def put_recent(
        self,
        summary: PlayerRecentSummary,
        games_fingerprint: Optional[GamesFingerprint] = None,
        now_wall: Optional[float] = None,
        is_negative: bool = False,
        flush_now: bool = False,
    ) -> None:
        now = time.time() if now_wall is None else now_wall
        with self._lock:
            self._recent[summary.uid] = (now, summary, games_fingerprint, is_negative)
            self._prune_dict(self._recent, MAX_RECENT_ENTRIES)
            self._dirty = True
            should_flush = flush_now or (
                self.path is not None and (time.monotonic() - self._last_flush_mono) >= self.auto_flush_interval
            )
        if should_flush:
            self.flush()

    # ------------------------------------------------------------------
    # Live Match Payload Cache (Avoids duplicate /live on restarts)
    # ------------------------------------------------------------------

    @staticmethod
    def _live_key(uid: str, start_time_seconds: int) -> str:
        return f"{uid}:{int(start_time_seconds)}"

    def get_live_game(
        self,
        uid: str,
        start_time_seconds: Optional[int],
        now_wall: Optional[float] = None,
    ) -> Optional[LiveGame]:
        if start_time_seconds is None:
            return None
        now = time.time() if now_wall is None else now_wall
        key = self._live_key(uid, start_time_seconds)
        with self._lock:
            entry = self._live_raw.get(key)
            if entry is None:
                return None
            saved_wall, raw_dict = entry
            age = now - saved_wall
            if age < 0.0 or age >= LIVE_GAME_CACHE_TTL_SECONDS:
                return None
        return parse_live_game(
            raw_dict,
            current_uid=uid,
            fetched_at=saved_wall,
            fallback_start_time=start_time_seconds,
        )

    def put_live_raw(
        self,
        uid: str,
        start_time_seconds: Optional[int],
        raw_payload: Any,
        now_wall: Optional[float] = None,
        flush_now: bool = True,
    ) -> None:
        if start_time_seconds is None or not isinstance(raw_payload, dict):
            return
        now = time.time() if now_wall is None else now_wall
        key = self._live_key(uid, start_time_seconds)
        with self._lock:
            self._live_raw[key] = (now, raw_payload)
            self._prune_dict(self._live_raw, MAX_LIVE_ENTRIES)
            self._dirty = True
        if flush_now:
            self.flush()

    # ------------------------------------------------------------------
    # Serialization & Atomic Disk Persistence
    # ------------------------------------------------------------------

    @staticmethod
    def _prune_dict(bucket: Dict[str, Tuple[Any, ...]], max_items: int) -> None:
        if len(bucket) <= max_items:
            return
        ordered = sorted(bucket.items(), key=lambda kv: kv[1][0], reverse=True)
        keep = dict(ordered[:max_items])
        bucket.clear()
        bucket.update(keep)

    def flush(self) -> None:
        if self.path is None:
            return
        with self._lock:
            if not self._dirty:
                return
            now = time.time()
            payload = self._serialize_locked(now)
            self._dirty = False
            self._last_flush_mono = time.monotonic()

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            with self._lock:
                self._dirty = True

    def _serialize_locked(self, now_wall: float) -> Dict[str, Any]:
        profiles_out: Dict[str, Any] = {}
        for uid, (ts, extras, is_neg) in self._profiles.items():
            if (now_wall - ts) >= PROFILE_CACHE_TTL_SECONDS:
                continue
            profiles_out[uid] = {
                "t": round(ts, 1),
                "n": is_neg,
                "pl": extras.peak_rank_info.level if extras.peak_rank_info else None,
                "ps": extras.peak_rank_score,
                "sn": extras.peak_season_label,
                "cw": extras.comp_wins,
                "cl": extras.comp_losses,
                "lv": extras.level,
            }

        recent_out: Dict[str, Any] = {}
        for uid, (ts, summary, fp, is_neg) in self._recent.items():
            if (now_wall - ts) >= RECENT_UNCHANGED_TTL_SECONDS:
                continue
            recent_out[uid] = {
                "t": round(ts, 1),
                "n": is_neg,
                "fp": list(fp) if fp is not None else None,
                "mc": summary.matches_considered,
                "co": summary.competitive_only,
                "st": summary.streak_type,
                "sc": summary.streak_count,
                "h": [[h.hero_id, h.wins, h.losses, h.draws] for h in summary.heroes],
            }

        live_out: Dict[str, Any] = {}
        for key, (ts, raw) in self._live_raw.items():
            if (now_wall - ts) >= LIVE_GAME_CACHE_TTL_SECONDS:
                continue
            live_out[key] = {"t": round(ts, 1), "r": raw}

        return {
            "v": CACHE_SCHEMA_VERSION,
            "profiles": profiles_out,
            "recent": recent_out,
            "live": live_out,
        }

    def _load_from_disk(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict) or raw.get("v") != CACHE_SCHEMA_VERSION:
            return

        now = time.time()

        raw_profiles = raw.get("profiles")
        if isinstance(raw_profiles, dict):
            for uid, item in raw_profiles.items():
                if not isinstance(item, dict):
                    continue
                ts = item.get("t")
                if not isinstance(ts, (int, float)) or (now - float(ts)) >= PROFILE_CACHE_TTL_SECONDS:
                    continue
                pl = item.get("pl")
                ps = item.get("ps")
                peak_level = int(pl) if isinstance(pl, int) else None
                peak_score = float(ps) if isinstance(ps, (int, float)) else None
                peak_info = build_rank_info(peak_level, peak_score) if peak_level is not None else None
                extras = PlayerProfileExtras(
                    uid=str(uid),
                    peak_rank_info=peak_info,
                    peak_rank_score=peak_score,
                    peak_season_label=str(item["sn"]) if isinstance(item.get("sn"), str) else None,
                    comp_wins=int(item["cw"]) if isinstance(item.get("cw"), int) else None,
                    comp_losses=int(item["cl"]) if isinstance(item.get("cl"), int) else None,
                    level=int(item["lv"]) if isinstance(item.get("lv"), int) else None,
                    fetched_at=float(ts),
                )
                self._profiles[str(uid)] = (float(ts), extras, bool(item.get("n", False)))

        raw_recent = raw.get("recent")
        if isinstance(raw_recent, dict):
            for uid, item in raw_recent.items():
                if not isinstance(item, dict):
                    continue
                ts = item.get("t")
                if not isinstance(ts, (int, float)) or (now - float(ts)) >= RECENT_UNCHANGED_TTL_SECONDS:
                    continue
                mc = int(item.get("mc", 0)) if isinstance(item.get("mc"), int) else 0
                co = bool(item.get("co", False))
                st = item.get("st") if item.get("st") in ("W", "L") else None
                sc = int(item.get("sc", 0)) if isinstance(item.get("sc"), int) else 0

                fp_raw = item.get("fp")
                fp: Optional[GamesFingerprint] = None
                if isinstance(fp_raw, list) and len(fp_raw) == 3 and all(isinstance(x, int) for x in fp_raw):
                    fp = (fp_raw[0], fp_raw[1], fp_raw[2])

                heroes: List[RecentHeroStat] = []
                raw_h = item.get("h")
                if isinstance(raw_h, list) and mc > 0:
                    for row in raw_h:
                        if not isinstance(row, list) or len(row) != 4 or not all(isinstance(x, int) for x in row):
                            continue
                        hid, w, l, d = row
                        g = w + l + d
                        decided = w + l
                        wr = round((w / decided) * 100) if decided > 0 else None
                        meta = get_hero(hid)
                        heroes.append(
                            RecentHeroStat(
                                hero_id=hid,
                                hero_name=meta.name if meta else f"Hero {hid}",
                                icon_url=meta.icon_url if meta else avatar_url(None),
                                wins=w,
                                losses=l,
                                draws=d,
                                games=g,
                                total_recent_games=mc,
                                play_rate=g / mc,
                                winrate=wr,
                            )
                        )

                summary = PlayerRecentSummary(
                    uid=str(uid),
                    matches_considered=mc,
                    competitive_only=co,
                    heroes=tuple(heroes),
                    fetched_at=float(ts),
                    streak_type=st,
                    streak_count=sc,
                )
                self._recent[str(uid)] = (float(ts), summary, fp, bool(item.get("n", False)))

        raw_live = raw.get("live")
        if isinstance(raw_live, dict):
            for key, item in raw_live.items():
                if not isinstance(item, dict):
                    continue
                ts = item.get("t")
                raw_dict = item.get("r")
                if (
                    isinstance(ts, (int, float))
                    and isinstance(raw_dict, dict)
                    and (now - float(ts)) < LIVE_GAME_CACHE_TTL_SECONDS
                ):
                    self._live_raw[str(key)] = (float(ts), raw_dict)
