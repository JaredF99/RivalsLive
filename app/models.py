"""Typed data models and pure parsers for rivalsdata.com /player and /live JSON payloads."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    IN_GAME_STATES,
    LORD_PROFICIENCY_LEVEL,
    PARTY_COLORS,
    ROLE_ORDER,
    RankInfo,
    avatar_url,
    build_rank_info,
    canonical_ban_hero_id,
    current_season_id,
    format_status_label,
    get_hero,
    rank_level_from_score,
    season_short_label,
    status_color,
)


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip()
    if not s:
        return None
    try:
        num = float(s)
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def _to_int(val: Any) -> Optional[int]:
    f = _to_float(val)
    return int(math.floor(f)) if f is not None else None


def _to_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


@dataclass(frozen=True)
class PlayerStatus:
    state: int
    game_mode_id: Optional[int]
    team_member_count: Optional[int]
    max_member: Optional[int]
    start_time_seconds: Optional[int]

    @property
    def in_game(self) -> bool:
        return self.state in IN_GAME_STATES

    @property
    def in_queue(self) -> bool:
        return self.state == 7

    @property
    def is_custom_room(self) -> bool:
        return self.game_mode_id in (300, 301)

    @property
    def is_practice_range(self) -> bool:
        return self.game_mode_id == 600

    @property
    def label(self) -> str:
        return format_status_label(
            self.state,
            self.game_mode_id,
            self.team_member_count,
            self.max_member,
        )

    @property
    def color(self) -> str:
        return status_color(self.state)


@dataclass(frozen=True)
class PlayerSummary:
    uid: str
    name: str
    level: Optional[int]
    icon_url: str
    status: Optional[PlayerStatus]
    presence_hidden: bool = False
    peak_rank_info: Optional[RankInfo] = None
    peak_rank_score: Optional[float] = None
    peak_season_label: Optional[str] = None
    comp_wins: Optional[int] = None
    comp_losses: Optional[int] = None


@dataclass(frozen=True)
class PlayerProfileExtras:
    uid: str
    peak_rank_info: Optional[RankInfo]
    peak_rank_score: Optional[float]
    peak_season_label: Optional[str]
    comp_wins: Optional[int] = None
    comp_losses: Optional[int] = None
    level: Optional[int] = None
    fetched_at: float = 0.0


@dataclass(frozen=True)
class TopHeroStat:
    hero_id: int
    hero_name: str
    icon_url: str
    stat_text: str
    winrate: Optional[int] = None
    proficiency_level: Optional[int] = None
    wins: int = 0
    losses: int = 0
    games: int = 0
    play_rate: Optional[float] = None

    @property
    def is_lord(self) -> bool:
        return self.proficiency_level is not None and self.proficiency_level >= LORD_PROFICIENCY_LEVEL


@dataclass(frozen=True)
class RecentHeroStat:
    hero_id: int
    hero_name: str
    icon_url: str
    wins: int
    losses: int
    draws: int
    games: int
    total_recent_games: int
    play_rate: float
    winrate: Optional[int] = None


@dataclass(frozen=True)
class PlayerRecentSummary:
    uid: str
    matches_considered: int
    competitive_only: bool
    heroes: Tuple[RecentHeroStat, ...]
    fetched_at: float
    streak_type: Optional[str] = None  # "W" | "L" | None
    streak_count: int = 0

    @property
    def streak_label(self) -> Optional[str]:
        if self.streak_type in ("W", "L") and self.streak_count > 0:
            return f"{self.streak_type}{self.streak_count}"
        return None


@dataclass(frozen=True)
class LiveMember:
    entry_key: str
    uid: Optional[str]
    name: str
    icon_url: str
    side: int
    rank_info: Optional[RankInfo]
    rank_score: Optional[float]
    qp_rank_info: Optional[RankInfo]
    qp_score: Optional[float]
    wins: int
    losses: int
    games: int
    party_team_id: Optional[str]
    party_color: Optional[str]
    is_ai: bool
    is_wintrader: bool
    primary_role: str
    top_heroes: Tuple[TopHeroStat, ...] = field(default_factory=tuple)
    season_heroes: Tuple[TopHeroStat, ...] = field(default_factory=tuple)
    proficiency_heroes: Tuple[TopHeroStat, ...] = field(default_factory=tuple)
    peak_rank_info: Optional[RankInfo] = None
    peak_rank_score: Optional[float] = None
    peak_season_label: Optional[str] = None
    level: Optional[int] = None

    @property
    def winrate(self) -> Optional[int]:
        total = self.wins + self.losses
        if total <= 0:
            return None
        return round((self.wins / total) * 100)


@dataclass(frozen=True)
class LiveTeam:
    label: str
    side: int
    members: Tuple[LiveMember, ...]
    average_rank_score: Optional[float]
    average_rs_diff: Optional[int]

    @property
    def average_rs_int(self) -> Optional[int]:
        if self.average_rank_score is None:
            return None
        return round(self.average_rank_score)


@dataclass(frozen=True)
class LiveGame:
    uid: str
    start_time_seconds: Optional[int]
    teams: Tuple[LiveTeam, ...]
    has_hidden_players: bool
    fetched_at: float


def parse_player_status(raw: Any) -> Optional[PlayerStatus]:
    if not isinstance(raw, dict):
        return None
    state = _to_int(raw.get("state"))
    if state is None:
        return None
    return PlayerStatus(
        state=state,
        game_mode_id=_to_int(raw.get("game_play_mode_id")),
        team_member_count=_to_int(raw.get("team_member_count")),
        max_member=_to_int(raw.get("max_member")),
        start_time_seconds=_to_int(raw.get("start_time")),
    )


def parse_rank_game_season(
    raw: Any,
    cur_season_id: Optional[int] = None,
) -> Tuple[Optional[RankInfo], Optional[float], Optional[str], Optional[int], Optional[int]]:
    """Extract all-season peak rank and current-season competitive W/L from /player rank_game_season."""
    if not isinstance(raw, dict):
        return (None, None, None, None, None)
    rgs = raw.get("rank_game_season")
    if not isinstance(rgs, dict):
        return (None, None, None, None, None)

    active_season = current_season_id() if cur_season_id is None else cur_season_id

    best_level: int = -1
    best_score: float = -1.0
    best_season: Optional[int] = None

    cur_wins: Optional[int] = None
    cur_losses: Optional[int] = None
    cur_battles: int = -1

    for raw_key, entry in rgs.items():
        if not isinstance(entry, dict):
            continue
        key_int = _to_int(raw_key)
        if key_int is None:
            continue
        platform = key_int // 1_000_000
        if platform not in (1, 2, 4):
            continue
        season_id = (key_int % 1_000_000) - 1000
        if season_id < 1:
            continue

        unranked = entry.get("fixed_finished") == 0 or entry.get("unranked") is True
        lvl = _to_int(entry.get("level"))
        score = _to_float(entry.get("rank_score"))
        max_lvl = _to_int(entry.get("max_level"))
        max_score = _to_float(entry.get("max_rank_score"))
        win_count = _to_int(entry.get("win_count"))
        battle_count = _to_int(entry.get("battle_count"))

        games_played = battle_count if (battle_count is not None and battle_count > 0) else (win_count or 0)

        # Peak rank across all seasons
        eff_level = max_lvl if (max_lvl is not None and max_lvl > 0) else (lvl if (lvl is not None and lvl > 0 and not unranked) else None)
        eff_score = max_score if (max_score is not None and max_score > 0) else score

        if eff_level is not None and (games_played > 0 or not unranked):
            cmp_score = eff_score if eff_score is not None else -1.0
            if (eff_level > best_level) or (eff_level == best_level and cmp_score > best_score):
                best_level = eff_level
                best_score = cmp_score
                best_season = season_id

        # Current season competitive W/L (pick platform with most games if multiple)
        if season_id == active_season and battle_count is not None and battle_count > 0 and win_count is not None:
            if battle_count > cur_battles:
                cur_battles = battle_count
                w_clamped = max(0, min(win_count, battle_count))
                cur_wins = w_clamped
                cur_losses = max(0, battle_count - w_clamped)

    peak_info: Optional[RankInfo] = None
    peak_score_out: Optional[float] = None
    peak_label: Optional[str] = None
    if best_level > 0:
        peak_score_out = best_score if best_score >= 0.0 else None
        peak_info = build_rank_info(best_level, peak_score_out)
        peak_label = season_short_label(best_season)

    return (peak_info, peak_score_out, peak_label, cur_wins, cur_losses)


def parse_player_summary(raw: Any, fallback_uid: str) -> PlayerSummary:
    if not isinstance(raw, dict):
        return PlayerSummary(
            uid=str(fallback_uid),
            name=f"Player {fallback_uid}",
            level=None,
            icon_url=avatar_url(None),
            status=None,
        )
    uid = _to_str(raw.get("uid")) or str(fallback_uid)
    name = _to_str(raw.get("name")) or f"Player {uid}"
    peak_info, peak_score, peak_label, comp_wins, comp_losses = parse_rank_game_season(raw)
    return PlayerSummary(
        uid=uid,
        name=name,
        level=_to_int(raw.get("level")),
        icon_url=avatar_url(_to_str(raw.get("icon"))),
        status=parse_player_status(raw.get("status")),
        presence_hidden=raw.get("presence_hidden") is True,
        peak_rank_info=peak_info,
        peak_rank_score=peak_score,
        peak_season_label=peak_label,
        comp_wins=comp_wins,
        comp_losses=comp_losses,
    )


def _parse_rank_block(raw: Any) -> Tuple[Optional[RankInfo], Optional[float]]:
    if not isinstance(raw, dict):
        return (None, None)
    level = _to_int(raw.get("level"))
    score = _to_float(raw.get("score"))
    if score is None:
        score = _to_float(raw.get("elo_score"))
    if level is None:
        return (None, score)
    return (build_rank_info(level, score), score)


def _parse_qp_block(raw: Any) -> Tuple[Optional[RankInfo], Optional[float]]:
    if not isinstance(raw, dict):
        return (None, None)
    score = _to_float(raw.get("score"))
    if score is None:
        return (None, None)
    level = rank_level_from_score(score, 22)
    return (build_rank_info(level, score), score)


def _parse_top_heroes_and_role(
    raw_player: Dict[str, Any], max_heroes: int = 4
) -> Tuple[Tuple[TopHeroStat, ...], Tuple[TopHeroStat, ...], Tuple[TopHeroStat, ...], str]:
    games = _to_int(raw_player.get("games")) or 0
    raw_top = raw_player.get("top_heroes")
    raw_prof = raw_player.get("proficiency")

    top_entries: List[Tuple[int, int, int]] = []
    if isinstance(raw_top, list):
        for item in raw_top:
            if not isinstance(item, dict):
                continue
            hid = _to_int(item.get("hero_id"))
            w = _to_int(item.get("wins"))
            l = _to_int(item.get("losses"))
            if hid is not None and w is not None and l is not None:
                top_entries.append((hid, max(0, w), max(0, l)))

    prof_entries: List[Tuple[int, int, int]] = []
    if isinstance(raw_prof, list):
        for item in raw_prof:
            if not isinstance(item, dict):
                continue
            hid = _to_int(item.get("hero_id"))
            lvl = _to_int(item.get("level"))
            pts = _to_int(item.get("points"))
            if hid is not None and lvl is not None and pts is not None:
                prof_entries.append((hid, max(0, lvl), max(0, pts)))

    prof_by_hero: Dict[int, int] = {}
    for hid, lvl, _pts in prof_entries:
        if lvl > prof_by_hero.get(hid, -1):
            prof_by_hero[hid] = lvl

    sum_top_games = sum(w + l for _hid, w, l in top_entries)
    total_games_denom = max(games, sum_top_games)

    season_stats: List[TopHeroStat] = []
    for hid, w, l in top_entries:
        meta = get_hero(hid)
        total = w + l
        wr = round((w / total) * 100) if total > 0 else None
        pr = (total / total_games_denom) if (total_games_denom > 0 and total > 0) else None
        prof_lvl = prof_by_hero.get(hid)
        if prof_lvl is None:
            prof_lvl = prof_by_hero.get(canonical_ban_hero_id(hid))
        is_lord = prof_lvl is not None and prof_lvl >= LORD_PROFICIENCY_LEVEL
        season_stats.append(
            TopHeroStat(
                hero_id=hid,
                hero_name=meta.name if meta else f"Hero {hid}",
                icon_url=meta.icon_for(lord=is_lord) if meta else avatar_url(None),
                stat_text=f"{w}W-{l}L",
                winrate=wr,
                proficiency_level=prof_lvl,
                wins=w,
                losses=l,
                games=total,
                play_rate=pr,
            )
        )

    prof_sorted = sorted(prof_entries, key=lambda x: (x[1], x[2]), reverse=True)
    prof_stats: List[TopHeroStat] = []
    for hid, lvl, _pts in prof_sorted:
        meta = get_hero(hid)
        is_lord = lvl >= LORD_PROFICIENCY_LEVEL
        prof_stats.append(
            TopHeroStat(
                hero_id=hid,
                hero_name=meta.name if meta else f"Hero {hid}",
                icon_url=meta.icon_for(lord=is_lord) if meta else avatar_url(None),
                stat_text=f"Lv {lvl}",
                proficiency_level=lvl,
            )
        )

    use_top = games >= 5 and len(season_stats) > 0
    role_weights: Dict[str, float] = {r: 0.0 for r in ROLE_ORDER}

    if use_top:
        for hid, w, l in top_entries:
            meta = get_hero(hid)
            if meta:
                for r in meta.roles:
                    if r in role_weights:
                        role_weights[r] += w + l
        hero_stats = season_stats[:max_heroes]
    else:
        for hid, lvl, pts in prof_sorted:
            meta = get_hero(hid)
            if meta:
                for r in meta.roles:
                    if r in role_weights:
                        role_weights[r] += max(1, lvl) * 1000 + pts
        hero_stats = prof_stats[:max_heroes]

    primary_role = "Duelist"
    best_weight = -1.0
    for role in ROLE_ORDER:
        if role_weights[role] > best_weight and role_weights[role] > 0:
            best_weight = role_weights[role]
            primary_role = role

    return (tuple(hero_stats), tuple(season_stats), tuple(prof_stats), primary_role)


def parse_recent_matches(
    raw: Any,
    uid: str,
    fetched_at: float,
    max_games: int = 20,
    prefer_competitive: bool = True,
) -> PlayerRecentSummary:
    """Parse POST /player/matches/cached response into per-hero recent play/win stats."""
    if not isinstance(raw, dict):
        return PlayerRecentSummary(
            uid=str(uid),
            matches_considered=0,
            competitive_only=False,
            heroes=(),
            fetched_at=fetched_at,
        )

    raw_matches = raw.get("matches")
    if not isinstance(raw_matches, list):
        return PlayerRecentSummary(
            uid=str(uid),
            matches_considered=0,
            competitive_only=False,
            heroes=(),
            fetched_at=fetched_at,
        )

    valid_matches: List[Tuple[int, bool, bool, Optional[int]]] = []
    for item in raw_matches:
        if not isinstance(item, dict):
            continue
        hid = _to_int(item.get("hero_id"))
        if hid is None:
            continue
        is_win = item.get("is_win") is True
        winner_camp = _to_int(item.get("winner_camp"))
        is_draw = winner_camp == 12
        mode_id = _to_int(item.get("game_mode_id"))
        valid_matches.append((hid, is_win, is_draw, mode_id))

    comp_matches = [m for m in valid_matches if m[3] == 2]
    if prefer_competitive and len(comp_matches) > 0:
        selected = comp_matches[:max_games]
        competitive_only = True
    else:
        selected = valid_matches[:max_games]
        competitive_only = False

    total_matches = len(selected)
    if total_matches == 0:
        return PlayerRecentSummary(
            uid=str(uid),
            matches_considered=0,
            competitive_only=competitive_only,
            heroes=(),
            fetched_at=fetched_at,
        )

    # Compute current win/loss streak from newest match forward (stops at first draw or flip)
    streak_type: Optional[str] = None
    streak_count = 0
    for _hid, is_win, is_draw, _mode in selected:
        if is_draw:
            break
        cur_kind = "W" if is_win else "L"
        if streak_type is None:
            streak_type = cur_kind
            streak_count = 1
        elif cur_kind == streak_type:
            streak_count += 1
        else:
            break

    agg: Dict[int, List[int]] = {}  # hero_id -> [wins, losses, draws]
    for hid, is_win, is_draw, _mode in selected:
        bucket = agg.setdefault(hid, [0, 0, 0])
        if is_draw:
            bucket[2] += 1
        elif is_win:
            bucket[0] += 1
        else:
            bucket[1] += 1

    heroes: List[RecentHeroStat] = []
    for hid, (w, l, d) in agg.items():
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
                total_recent_games=total_matches,
                play_rate=g / total_matches,
                winrate=wr,
            )
        )

    heroes.sort(key=lambda h: (h.games, h.winrate if h.winrate is not None else -1, h.hero_name), reverse=True)
    return PlayerRecentSummary(
        uid=str(uid),
        matches_considered=total_matches,
        competitive_only=competitive_only,
        heroes=tuple(heroes),
        fetched_at=fetched_at,
        streak_type=streak_type,
        streak_count=streak_count,
    )


def _extract_member_uid(entry_key: str, raw_player: Dict[str, Any]) -> Optional[str]:
    if "uid" in raw_player:
        val = _to_str(raw_player.get("uid"))
        if val is None or val.lower() in ("null", "none", "undefined"):
            return None
        return val
    key = _to_str(entry_key)
    if key is None or key.lower() in ("null", "none", "undefined"):
        return None
    return key if key.isdigit() else None


def parse_live_game(
    raw: Any,
    current_uid: str,
    fetched_at: float,
    fallback_start_time: Optional[int] = None,
) -> LiveGame:
    """Parse POST /live response into ordered teams matching rivalsdata.com."""
    if not isinstance(raw, dict):
        return LiveGame(
            uid=str(current_uid),
            start_time_seconds=fallback_start_time,
            teams=(),
            has_hidden_players=False,
            fetched_at=fetched_at,
        )

    players_obj = raw.get("players")
    team_avg_raw = raw.get("team_avg_rank")
    start_time = _to_int(raw.get("start_time"))
    if start_time is None:
        start_time = fallback_start_time

    if not isinstance(players_obj, dict):
        return LiveGame(
            uid=str(current_uid),
            start_time_seconds=start_time,
            teams=(),
            has_hidden_players=False,
            fetched_at=fetched_at,
        )

    # First pass: collect raw members & count party team_ids
    prelim: List[Dict[str, Any]] = []
    party_counts: Dict[str, int] = {}

    for entry_key, pdata in players_obj.items():
        if not isinstance(pdata, dict):
            continue
        side = _to_int(pdata.get("side"))
        if side is None:
            continue
        party_id = _to_str(pdata.get("team_id"))
        if party_id == "0":
            party_id = None
        if party_id:
            party_counts[party_id] = party_counts.get(party_id, 0) + 1
        prelim.append({"entry_key": str(entry_key), "side": side, "party_id": party_id, "data": pdata})

    # Assign deterministic party colors to groups with >= 2 players
    multi_party_ids = sorted(pid for pid, count in party_counts.items() if count >= 2)
    party_color_map: Dict[str, str] = {
        pid: PARTY_COLORS[idx % len(PARTY_COLORS)] for idx, pid in enumerate(multi_party_ids)
    }

    by_side: Dict[int, List[LiveMember]] = {}
    has_hidden = False

    for item in prelim:
        entry_key = item["entry_key"]
        side = item["side"]
        party_id = item["party_id"]
        pdata = item["data"]

        uid = _extract_member_uid(entry_key, pdata)
        is_ai = pdata.get("ai") in (True, 1, "1")
        is_wintrader = pdata.get("wintrader") is True
        if uid is None and not is_ai:
            has_hidden = True

        rank_info, rank_score = _parse_rank_block(pdata.get("rank"))
        qp_rank_info, qp_score = _parse_qp_block(pdata.get("qp"))
        peak_rank_info, peak_rank_score = _parse_rank_block(pdata.get("peak_rank"))
        peak_season_label = _to_str(pdata.get("peak_season"))
        top_heroes, season_heroes, proficiency_heroes, primary_role = _parse_top_heroes_and_role(pdata)

        name = _to_str(pdata.get("name")) or ("Hidden player" if uid is None else f"Player {uid}")

        member = LiveMember(
            entry_key=entry_key,
            uid=uid,
            name=name,
            icon_url=avatar_url(_to_str(pdata.get("icon"))),
            side=side,
            rank_info=rank_info,
            rank_score=rank_score,
            qp_rank_info=qp_rank_info,
            qp_score=qp_score,
            wins=_to_int(pdata.get("wins")) or 0,
            losses=_to_int(pdata.get("losses")) or 0,
            games=_to_int(pdata.get("games")) or 0,
            party_team_id=party_id,
            party_color=party_color_map.get(party_id) if party_id else None,
            is_ai=is_ai,
            is_wintrader=is_wintrader,
            primary_role=primary_role,
            top_heroes=top_heroes,
            season_heroes=season_heroes,
            proficiency_heroes=proficiency_heroes,
            peak_rank_info=peak_rank_info,
            peak_rank_score=peak_rank_score,
            peak_season_label=peak_season_label,
            level=_to_int(pdata.get("level")),
        )
        by_side.setdefault(side, []).append(member)

    # Order sides so the tracked player's team is always first ("Your Team")
    sides = sorted(by_side.keys())
    target_uid = str(current_uid)
    for idx, side in enumerate(sides):
        if any(m.uid is not None and m.uid == target_uid for m in by_side[side]):
            if idx != 0:
                sides.insert(0, sides.pop(idx))
            break

    # Parse server-supplied team average rank scores if provided
    server_avg: Dict[int, float] = {}
    if isinstance(team_avg_raw, dict):
        for k, v in team_avg_raw.items():
            sk = _to_int(k)
            sv = _to_float(v)
            if sk is not None and sv is not None:
                server_avg[sk] = sv

    # Compute average score per ordered side
    avg_by_side: Dict[int, Optional[float]] = {}
    for side in sides:
        if side in server_avg:
            avg_by_side[side] = server_avg[side]
        else:
            scores = [m.rank_score for m in by_side[side] if m.rank_score is not None]
            avg_by_side[side] = (sum(scores) / len(scores)) if scores else None

    role_idx = {r: i for i, r in enumerate(ROLE_ORDER)}
    teams: List[LiveTeam] = []
    for idx, side in enumerate(sides):
        sorted_members = sorted(
            by_side[side],
            key=lambda m: (role_idx.get(m.primary_role, 1), -(m.rank_score or -1.0), m.name.lower()),
        )
        my_avg = avg_by_side.get(side)
        opp_avg = avg_by_side.get(sides[1 if idx == 0 else 0]) if len(sides) > 1 else None
        diff = round(my_avg - opp_avg) if (my_avg is not None and opp_avg is not None) else None
        label = "Your Team" if idx == 0 else ("Enemy Team" if idx == 1 else f"Team {idx + 1}")
        teams.append(
            LiveTeam(
                label=label,
                side=side,
                members=tuple(sorted_members),
                average_rank_score=my_avg,
                average_rs_diff=diff,
            )
        )

    return LiveGame(
        uid=str(current_uid),
        start_time_seconds=start_time,
        teams=tuple(teams),
        has_hidden_players=has_hidden,
        fetched_at=fetched_at,
    )
