"""Simple JSON config persistence for window geometry, text scaling, ban weights, and counter picks."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from .constants import (
    COUNTER_MATCHUPS,
    canonical_ban_hero_id,
    default_counter_label,
    default_counter_matchups,
    resolve_app_data_dir,
)

CounterMatchupMap = Dict[int, Dict[int, Tuple[str, float]]]

TEXT_SCALE_MIN = 0.80
TEXT_SCALE_MAX = 1.50
DEFAULT_TEXT_SCALE = 1.00
DEFAULT_ENHANCED_TEAMUP_BASE_PTS = 9.5  # Matches default individual hero play rate (9.5)
MAX_H2H_PER_PLAYER_MIN = 0
MAX_H2H_PER_PLAYER_MAX = 20
DEFAULT_MAX_H2H_PER_PLAYER = 1
TEAMMATE_HOVER_MODES: Tuple[str, ...] = ("avoid", "warn", "ignore")
DEFAULT_TEAMMATE_HOVER_MODE = "warn"


def _normalize_hover_mode(val: Any) -> str:
    txt = str(val or "").strip().lower()
    return txt if txt in TEAMMATE_HOVER_MODES else DEFAULT_TEAMMATE_HOVER_MODE


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _safe_float(val: Any, default: float) -> float:
    try:
        num = float(val)
        if num != num:  # NaN check
            return default
        return num
    except (TypeError, ValueError):
        return default


@dataclass
class BanWeights:
    """User-tunable weights for Step 1 (Hero Rating) and Step 2 (Final Ban Equity Split)."""

    # Step 1: Core player & hero rating factors (normalized to 100%, defaults sum to 100.0)
    peak_rank: float = 34.0
    comp_winrate: float = 30.0
    hero_winrate: float = 15.5
    hero_playrate: float = 9.5
    party_status: float = 7.5
    win_loss_streak: float = 3.5
    recent_games_share: float = 0.45  # 0.0 (Season only) .. 1.0 (Recent only) inside Step 1

    # Step 2: Final Ban Equity split across the 4 pillars (normalized to 100%, defaults sum to 100.0)
    hero_rating_weight: float = 50.0  # 50% default -> 0.80x Hero Rating
    enemy_dropoff: float = 20.0       # 20% default -> 0.50x Enemy Dropoff
    enhanced_teamup: float = 10.0     # 10% default -> up to +9.5 Team-Up bonus
    ally_protection: float = 20.0     # 20% default -> 1.00x Ally Cost
    max_h2h_per_player: int = DEFAULT_MAX_H2H_PER_PLAYER
    teammate_hover_mode: str = DEFAULT_TEAMMATE_HOVER_MODE
    only_ban_displayed_top_heroes: bool = True

    def clamped(self) -> "BanWeights":
        return BanWeights(
            peak_rank=round(_clamp(self.peak_rank, 0.0, 100.0), 2),
            comp_winrate=round(_clamp(self.comp_winrate, 0.0, 100.0), 2),
            hero_winrate=round(_clamp(self.hero_winrate, 0.0, 100.0), 2),
            hero_playrate=round(_clamp(self.hero_playrate, 0.0, 100.0), 2),
            party_status=round(_clamp(self.party_status, 0.0, 100.0), 2),
            win_loss_streak=round(_clamp(self.win_loss_streak, 0.0, 100.0), 2),
            recent_games_share=round(_clamp(self.recent_games_share, 0.0, 1.0), 3),
            hero_rating_weight=round(_clamp(self.hero_rating_weight, 0.0, 100.0), 2),
            enemy_dropoff=round(_clamp(self.enemy_dropoff, 0.0, 100.0), 2),
            enhanced_teamup=round(_clamp(self.enhanced_teamup, 0.0, 100.0), 2),
            ally_protection=round(_clamp(self.ally_protection, 0.0, 100.0), 2),
            max_h2h_per_player=int(
                _clamp(round(_safe_float(self.max_h2h_per_player, DEFAULT_MAX_H2H_PER_PLAYER)), MAX_H2H_PER_PLAYER_MIN, MAX_H2H_PER_PLAYER_MAX)
            ),
            teammate_hover_mode=_normalize_hover_mode(self.teammate_hover_mode),
            only_ban_displayed_top_heroes=bool(self.only_ban_displayed_top_heroes),
        )

    def normalized_core(self) -> Tuple[float, float, float, float, float, float]:
        """Return the 6 Step 1 rating weights normalized to sum to 100.0."""
        c = self.clamped()
        vals = (
            c.peak_rank,
            c.comp_winrate,
            c.hero_winrate,
            c.hero_playrate,
            c.party_status,
            c.win_loss_streak,
        )
        total = sum(vals)
        if total <= 1e-6:
            return (34.0, 30.0, 15.5, 9.5, 7.5, 3.5)
        scale = 100.0 / total
        return tuple(v * scale for v in vals)  # type: ignore[return-value]

    def normalized_equity(self) -> Tuple[float, float, float, float]:
        """Return the 4 Step 2 equity split weights normalized to sum to 100.0."""
        c = self.clamped()
        vals = (
            c.hero_rating_weight,
            c.enemy_dropoff,
            c.enhanced_teamup,
            c.ally_protection,
        )
        total = sum(vals)
        if total <= 1e-6:
            return (50.0, 20.0, 10.0, 20.0)
        scale = 100.0 / total
        return tuple(v * scale for v in vals)  # type: ignore[return-value]

    def resolved_equity_multipliers(self) -> Tuple[float, float, float, float]:
        """Map Step 2 normalized shares (50/20/10/20 default) to engine multipliers (0.80, 0.50, 9.5, 1.00)."""
        s_hero, s_drop, s_tu, s_ally = self.normalized_equity()
        if s_hero <= 50.0:
            hero_mult = 0.80 * (s_hero / 50.0)
        else:
            hero_mult = 0.80 + 0.20 * ((s_hero - 50.0) / 50.0)
        drop_mult = min(2.0, 0.50 * (s_drop / 20.0))
        teamup_max = min(60.0, DEFAULT_ENHANCED_TEAMUP_BASE_PTS * (s_tu / 10.0))
        ally_mult = min(3.0, 1.00 * (s_ally / 20.0))
        return (hero_mult, drop_mult, teamup_max, ally_mult)

    def to_dict(self) -> Dict[str, Any]:
        c = self.clamped()
        return {
            "peak_rank": c.peak_rank,
            "comp_winrate": c.comp_winrate,
            "hero_winrate": c.hero_winrate,
            "hero_playrate": c.hero_playrate,
            "party_status": c.party_status,
            "win_loss_streak": c.win_loss_streak,
            "recent_games_share": c.recent_games_share,
            "hero_rating_weight": c.hero_rating_weight,
            "enemy_dropoff": c.enemy_dropoff,
            "enhanced_teamup": c.enhanced_teamup,
            "ally_protection": c.ally_protection,
            "max_h2h_per_player": c.max_h2h_per_player,
            "teammate_hover_mode": c.teammate_hover_mode,
            "only_ban_displayed_top_heroes": c.only_ban_displayed_top_heroes,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "BanWeights":
        if not isinstance(raw, Mapping):
            return cls()
        defaults = cls()
        if "hero_rating_weight" in raw:
            hero_rating_w = _safe_float(raw.get("hero_rating_weight"), defaults.hero_rating_weight)
            enemy_drop_w = _safe_float(raw.get("enemy_dropoff"), defaults.enemy_dropoff)
            teamup_w = _safe_float(raw.get("enhanced_teamup"), defaults.enhanced_teamup)
            ally_w = _safe_float(raw.get("ally_protection"), defaults.ally_protection)
        else:
            # Migrate legacy multiplier-based Step 2 weights cleanly into the 50/20/10/20 equity split
            hero_rating_w = defaults.hero_rating_weight
            raw_drop = _safe_float(raw.get("enemy_dropoff"), 0.50)
            enemy_drop_w = raw_drop * 40.0 if raw_drop <= 2.0 else raw_drop
            raw_tu = _safe_float(raw.get("enhanced_teamup"), 1.0)
            if raw_tu > 2.0:
                teamup_w = (raw_tu / DEFAULT_ENHANCED_TEAMUP_BASE_PTS) * 10.0
            else:
                teamup_w = raw_tu * 10.0
            raw_ally = _safe_float(raw.get("ally_protection"), 1.0)
            ally_w = raw_ally * 20.0 if raw_ally <= 2.5 else raw_ally
        return cls(
            peak_rank=_safe_float(raw.get("peak_rank"), defaults.peak_rank),
            comp_winrate=_safe_float(raw.get("comp_winrate"), defaults.comp_winrate),
            hero_winrate=_safe_float(raw.get("hero_winrate"), defaults.hero_winrate),
            hero_playrate=_safe_float(raw.get("hero_playrate"), defaults.hero_playrate),
            party_status=_safe_float(raw.get("party_status"), defaults.party_status),
            win_loss_streak=_safe_float(raw.get("win_loss_streak"), defaults.win_loss_streak),
            recent_games_share=_safe_float(raw.get("recent_games_share"), defaults.recent_games_share),
            hero_rating_weight=hero_rating_w,
            enemy_dropoff=enemy_drop_w,
            enhanced_teamup=teamup_w,
            ally_protection=ally_w,
            max_h2h_per_player=int(
                round(_safe_float(raw.get("max_h2h_per_player"), defaults.max_h2h_per_player))
            ),
            teammate_hover_mode=_normalize_hover_mode(raw.get("teammate_hover_mode")),
            only_ban_displayed_top_heroes=bool(
                raw.get("only_ban_displayed_top_heroes", defaults.only_ban_displayed_top_heroes)
            ),
        ).clamped()


def serialize_counter_matchups(
    matchups: Optional[Mapping[int, Mapping[int, Tuple[str, float]]]],
) -> Optional[Dict[str, Dict[str, Dict[str, Any]]]]:
    if matchups is None:
        return None
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for cid in sorted(matchups.keys()):
        targets = matchups[cid]
        if not targets:
            continue
        inner: Dict[str, Dict[str, Any]] = {}
        for tid in sorted(targets.keys()):
            if tid == cid:
                continue
            label, weight = targets[tid]
            clean_label = str(label).strip() or default_counter_label(cid, tid)
            clean_weight = round(_clamp(_safe_float(weight, 1.0), 0.25, 2.0), 2)
            inner[str(tid)] = {"label": clean_label, "weight": clean_weight}
        if inner:
            out[str(cid)] = inner
    return out


def deserialize_counter_matchups(raw: Any) -> Optional[CounterMatchupMap]:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        return None
    result: CounterMatchupMap = {}
    for raw_cid, raw_targets in raw.items():
        try:
            cid = canonical_ban_hero_id(int(raw_cid))
        except (TypeError, ValueError):
            continue
        if not isinstance(raw_targets, Mapping):
            continue
        bucket = result.setdefault(cid, {})
        for raw_tid, entry in raw_targets.items():
            try:
                tid = canonical_ban_hero_id(int(raw_tid))
            except (TypeError, ValueError):
                continue
            if tid == cid:
                continue
            if isinstance(entry, Mapping):
                label = str(entry.get("label") or "").strip() or default_counter_label(cid, tid)
                weight = round(_clamp(_safe_float(entry.get("weight"), 1.0), 0.25, 2.0), 2)
            elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                label = str(entry[0] or "").strip() or default_counter_label(cid, tid)
                weight = round(_clamp(_safe_float(entry[1], 1.0), 0.25, 2.0), 2)
            else:
                label = default_counter_label(cid, tid)
                weight = 1.0
            bucket[tid] = (label, weight)
        if not bucket:
            result.pop(cid, None)
    return result


def matchups_equal_default(matchups: Optional[Mapping[int, Mapping[int, Tuple[str, float]]]]) -> bool:
    if matchups is None:
        return True
    norm_a = serialize_counter_matchups(matchups)
    norm_b = serialize_counter_matchups(COUNTER_MATCHUPS)
    return norm_a == norm_b


@dataclass
class AppConfig:
    geometry: str = "920x680"
    always_on_top: bool = False
    manual_uid: Optional[str] = None
    auto_detect: bool = True
    auto_scan_scoreboard: bool = True
    show_ban_recommendations: bool = True
    text_scale: float = DEFAULT_TEXT_SCALE
    ban_weights: BanWeights = field(default_factory=BanWeights)
    counter_matchups: Optional[CounterMatchupMap] = None

    def effective_counter_matchups(self) -> CounterMatchupMap:
        if self.counter_matchups is None:
            return default_counter_matchups()
        return {
            cid: {tid: (label, float(weight)) for tid, (label, weight) in targets.items()}
            for cid, targets in self.counter_matchups.items()
        }

    def settings_signature(self) -> Tuple[object, ...]:
        """Hashable signature for cache/redraw invalidation when user settings change."""
        w = self.ban_weights.clamped()
        weights_sig = tuple(sorted(w.to_dict().items()))
        if self.counter_matchups is None:
            counters_sig: object = "default"
        else:
            counters_sig = tuple(
                (cid, tuple((tid, lbl, wt) for tid, (lbl, wt) in sorted(targets.items())))
                for cid, targets in sorted(self.counter_matchups.items())
            )
        return (round(self.text_scale, 3), bool(self.show_ban_recommendations), weights_sig, counters_sig)


class ConfigManager:
    def __init__(self, path: Optional[Path] = None) -> None:
        if path is None:
            path = resolve_app_data_dir() / "config.json"
        self.path = path

    def load(self) -> AppConfig:
        if not self.path.exists():
            return AppConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return AppConfig()
            text_scale = round(
                _clamp(_safe_float(raw.get("text_scale"), DEFAULT_TEXT_SCALE), TEXT_SCALE_MIN, TEXT_SCALE_MAX),
                2,
            )
            return AppConfig(
                geometry=str(raw.get("geometry") or "920x680"),
                always_on_top=bool(raw.get("always_on_top", False)),
                manual_uid=(str(raw["manual_uid"]).strip() if raw.get("manual_uid") else None),
                auto_detect=bool(raw.get("auto_detect", True)),
                auto_scan_scoreboard=bool(raw.get("auto_scan_scoreboard", True)),
                show_ban_recommendations=bool(raw.get("show_ban_recommendations", True)),
                text_scale=text_scale,
                ban_weights=BanWeights.from_dict(raw.get("ban_weights")),
                counter_matchups=deserialize_counter_matchups(raw.get("counter_matchups")),
            )
        except Exception:
            return AppConfig()

    def save(self, config: AppConfig) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            serialized_counters = (
                None
                if matchups_equal_default(config.counter_matchups)
                else serialize_counter_matchups(config.counter_matchups)
            )
            payload: Dict[str, Any] = {
                "geometry": config.geometry,
                "always_on_top": bool(config.always_on_top),
                "manual_uid": config.manual_uid,
                "auto_detect": bool(config.auto_detect),
                "auto_scan_scoreboard": bool(config.auto_scan_scoreboard),
                "show_ban_recommendations": bool(config.show_ban_recommendations),
                "text_scale": round(_clamp(config.text_scale, TEXT_SCALE_MIN, TEXT_SCALE_MAX), 2),
                "ban_weights": config.ban_weights.to_dict(),
                "counter_matchups": serialized_counters,
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass
