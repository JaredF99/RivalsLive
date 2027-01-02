"""Nuanced ban recommendation, optimal team-assignment, head-to-head, and counter-pick engine.

Key principles:
1. Strict player/hero rating hierarchy:
   Peak Rank (all seasons) > Overall Competitive Winrate (game-count weighted)
   > Individual Hero Winrate & Play Rate (season + recent) > Party Status > Current Win/Loss Streak.
2. Each player can only play ONE hero at a time:
   Uses exact maximum-weight bipartite matching (Hungarian algorithm) to evaluate each team's
   optimal hero assignment before and after banning a hero, measuring true enemy dropoff vs.
   ally substitution cost sequentially across ban slots.
3. Counter Picks alternative ban line:
   Identifies high-priority enemy counter-pick heroes (e.g., Punisher vs Groot, Namor/The Thing
   vs dive, hitscan/Spider-Man/Angela vs flyers, Magneto vs Punisher) when our teammates have
   strong scores on the countered heroes.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .config import BanWeights
from .constants import (
    COUNTER_MATCHUPS,
    ENHANCED_TEAMUPS_BY_HERO,
    ETERNITY_BASE_SCORE,
    LORD_PROFICIENCY_LEVEL,
    RankInfo,
    avatar_url,
    canonical_ban_hero_id,
    get_hero,
)
from .models import LiveGame, LiveMember, PlayerProfileExtras, PlayerRecentSummary

# Empirical Bayes prior parameters
COMP_WR_PRIOR_GAMES = 8.0
SEASON_WR_PRIOR_GAMES = 6.0
RECENT_WR_PRIOR_GAMES = 4.0
PRIOR_WINRATE = 0.50

# Relative win-streak vs loss-streak penalty ratio
WEIGHT_WIN_STREAK_MAX = 3.5
WEIGHT_LOSS_STREAK_MAX = 2.0


@dataclass(frozen=True)
class _ResolvedWeights:
    peak_rank: float
    comp_wr: float
    hero_wr: float
    hero_pr: float
    hero_total: float
    hero_wr_share: float
    hero_pr_share: float
    party: float
    win_streak_max: float
    loss_streak_max: float
    base_weight_sum: float
    recent_share: float
    season_share: float
    hero_rating_mult: float
    enemy_dropoff: float
    ally_protection: float
    enhanced_teamup_max: float
    max_h2h_per_player: int
    teammate_hover_mode: str
    only_ban_displayed_top_heroes: bool

    @classmethod
    def from_ban_weights(cls, weights: Optional[BanWeights]) -> "_ResolvedWeights":
        w = (weights or BanWeights()).clamped()
        w_peak, w_comp, w_hero_wr, w_hero_pr, w_party, w_win = w.normalized_core()
        hero_total = w_hero_wr + w_hero_pr
        if hero_total > 1e-6:
            wr_share = w_hero_wr / hero_total
            pr_share = w_hero_pr / hero_total
        else:
            wr_share, pr_share = 0.62, 0.38
        w_loss = w_win * (WEIGHT_LOSS_STREAK_MAX / WEIGHT_WIN_STREAK_MAX)
        hero_mult, drop_mult, teamup_max, ally_mult = w.resolved_equity_multipliers()
        return cls(
            peak_rank=w_peak,
            comp_wr=w_comp,
            hero_wr=w_hero_wr,
            hero_pr=w_hero_pr,
            hero_total=hero_total,
            hero_wr_share=wr_share,
            hero_pr_share=pr_share,
            party=w_party,
            win_streak_max=w_win,
            loss_streak_max=w_loss,
            base_weight_sum=w_peak + w_comp + w_party + w_win,
            recent_share=w.recent_games_share,
            season_share=1.0 - w.recent_games_share,
            hero_rating_mult=hero_mult,
            enemy_dropoff=drop_mult,
            ally_protection=ally_mult,
            enhanced_teamup_max=teamup_max,
            max_h2h_per_player=w.max_h2h_per_player,
            teammate_hover_mode=w.teammate_hover_mode,
            only_ban_displayed_top_heroes=w.only_ban_displayed_top_heroes,
        )


# Thresholds
MIN_CANDIDATE_SCORE = 16.0
MIN_CONFLICT_ENEMY_SCORE = 20.0
TOP_ENEMY_CONFLICT_WINDOW = 6

ALLY_CONFLICT_SEASON_PR = 0.15
ALLY_CONFLICT_RECENT_PR = 0.20
ALLY_CONFLICT_WR_MIN = 55
ALLY_CONFLICT_SCORE_MIN = 25.0
ALLY_CONFLICT_PROF_MIN = 20

COUNTER_ALLY_MIN_RATING = 40.0
COUNTER_ENEMY_MIN_RATING = 38.0
COUNTER_MIN_BAN_SCORE = 30.0
COUNTER_ALLY_SWAP_MAX_LOSS = 8.0
COUNTER_ALLY_SWAP_HIGH_SCORE = 52.0
COUNTER_ALLY_SWAP_HIGH_MAX_LOSS = 12.0
COUNTER_ALLY_SUPERIOR_MARGIN = 12.0

TEAMUP_MIN_HERO_RATING = 42.0
TEAMUP_MAX_DELTA_FROM_BEST = 22.0
TEAMUP_FULL_RATING = 84.0


@dataclass(frozen=True)
class PlayerContext:
    member: LiveMember
    peak_rank_info: Optional[RankInfo]
    peak_rs: Optional[float]
    peak_season_label: Optional[str]
    comp_wins: int
    comp_losses: int
    comp_games: int
    comp_winrate: Optional[int]
    in_party: bool
    streak_type: Optional[str]
    streak_count: int
    peak_pts: float
    comp_wr_pts: float
    party_pts: float
    streak_pts: float
    player_base: float
    fallback_floor: float


@dataclass(frozen=True)
class PlayerHeroProfile:
    member: LiveMember
    is_self: bool
    hero_id: int
    hero_name: str
    icon_url: str
    roles: Tuple[str, ...]
    # Current season stats
    season_wins: int
    season_losses: int
    season_games: int
    season_total_games: int
    season_play_rate: Optional[float]  # 0.0..1.0
    season_winrate: Optional[int]  # 0..100
    season_score: float
    # Past recent games stats
    has_recent_data: bool
    recent_wins: int
    recent_losses: int
    recent_draws: int
    recent_games: int
    recent_total_games: int
    recent_play_rate: Optional[float]  # 0.0..1.0
    recent_winrate: Optional[int]  # 0..100
    recent_score: float
    # Fallback proficiency
    proficiency_level: Optional[int]
    # Combined 5-factor player-hero rating (0..100)
    impact_score: float
    effective_play_rate: Optional[float]
    effective_winrate: Optional[int]
    # Player-level factor context for transparent explanations
    peak_rank_label: Optional[str] = None
    comp_winrate: Optional[int] = None
    comp_games: int = 0
    in_party: bool = False
    streak_label: Optional[str] = None

    @property
    def season_summary_text(self) -> str:
        if self.season_games > 0:
            pr_txt = f"{round(self.season_play_rate * 100)}% PR" if self.season_play_rate is not None else "—"
            wr_txt = f"{self.season_winrate}% WR" if self.season_winrate is not None else "—"
            return f"{pr_txt} · {wr_txt} ({self.season_games}G)"
        if self.proficiency_level is not None:
            return f"Prof Lv {self.proficiency_level}"
        return "No season games"

    @property
    def recent_summary_text(self) -> str:
        if not self.has_recent_data:
            return "—"
        if self.recent_games <= 0:
            return f"0/{self.recent_total_games}G"
        pr_txt = f"{round(self.recent_play_rate * 100)}% PR" if self.recent_play_rate is not None else "—"
        wr_txt = f"{self.recent_winrate}% WR" if self.recent_winrate is not None else "—"
        return f"{pr_txt} · {wr_txt} ({self.recent_games}/{self.recent_total_games}G)"


@dataclass(frozen=True)
class HeroHeadToHead:
    hero_id: int
    hero_name: str
    icon_url: str
    roles: Tuple[str, ...]
    ally_players: Tuple[PlayerHeroProfile, ...]
    enemy_players: Tuple[PlayerHeroProfile, ...]
    ally_score: float
    enemy_score: float
    adjusted_score: float
    impact_diff: float  # enemy_score - ally_score (>0 enemy favored, <0 ally favored)
    season_pr_diff_pp: Optional[int]
    season_wr_diff_pp: Optional[int]
    recent_pr_diff_pp: Optional[int]
    recent_wr_diff_pp: Optional[int]
    effective_pr_diff_pp: Optional[int]
    effective_wr_diff_pp: Optional[int]
    season_games_diff: int
    raw_enemy_rank: int
    final_ban_rank: Optional[int]
    verdict: str  # "avoid" | "contested" | "ban_enemy_diff" | "ban_ally_flex"
    verdict_label: str
    reason: str
    enemy_dropoff: float = 0.0
    ally_dropoff: float = 0.0
    enemy_backup_name: Optional[str] = None
    ally_backup_name: Optional[str] = None

    @property
    def primary_ally(self) -> PlayerHeroProfile:
        return self.ally_players[0]

    @property
    def primary_enemy(self) -> PlayerHeroProfile:
        return self.enemy_players[0]


@dataclass(frozen=True)
class TeamUpSynergy:
    receiver_hero_id: int
    receiver_hero_name: str
    partner_hero_id: int
    partner_hero_name: str
    ability_name: str
    receiver_player: PlayerHeroProfile
    partner_player: PlayerHeroProfile
    synergy_strength: float  # 0.0..1.0 based on both enemy players' ratings
    bonus_points: float      # weighted ban-equity contribution


@dataclass(frozen=True)
class BanRecommendation:
    hero_id: int
    hero_name: str
    icon_url: str
    roles: Tuple[str, ...]
    enemy_players: Tuple[PlayerHeroProfile, ...]
    enemy_score: float
    adjusted_score: float
    raw_rank: int
    final_rank: int
    promoted: bool
    head_to_head: Optional[HeroHeadToHead]
    status_tag: str  # "UNCONTESTED" | "↑ PROMOTED #N" | "ENEMY DIFF" | "ALLY FLEX" | "CONTESTED"
    adjustment_note: str
    enemy_dropoff: float = 0.0
    ally_dropoff: float = 0.0
    enemy_backup_name: Optional[str] = None
    ally_backup_name: Optional[str] = None
    teamup_synergies: Tuple[TeamUpSynergy, ...] = ()
    teamup_bonus: float = 0.0
    hovered_by_allies: Tuple[str, ...] = ()
    hover_warning: bool = False

    @property
    def primary_enemy(self) -> PlayerHeroProfile:
        return self.enemy_players[0]


@dataclass(frozen=True)
class CounterMatchup:
    ally_profile: PlayerHeroProfile
    enemy_profile: PlayerHeroProfile
    relation_label: str
    pair_score: float


@dataclass(frozen=True)
class CounterPickBan:
    hero_id: int
    hero_name: str
    icon_url: str
    roles: Tuple[str, ...]
    score: float
    enemy_players: Tuple[PlayerHeroProfile, ...]
    matchups: Tuple[CounterMatchup, ...]
    enemy_dropoff: float
    ally_dropoff: float
    reason: str
    hovered_by_allies: Tuple[str, ...] = ()
    hover_warning: bool = False

    @property
    def primary_enemy(self) -> PlayerHeroProfile:
        return self.enemy_players[0]

    @property
    def primary_matchup(self) -> CounterMatchup:
        return self.matchups[0]


@dataclass(frozen=True)
class BanAnalysis:
    primary_bans: Tuple[BanRecommendation, ...]
    backup_bans: Tuple[BanRecommendation, ...]
    head_to_heads: Tuple[HeroHeadToHead, ...]
    has_recent_data: bool
    players_with_recent: int
    total_tracked_players: int
    counter_bans: Tuple[CounterPickBan, ...] = ()
    avoided_hover_heroes: Tuple[Tuple[int, str, Tuple[str, ...]], ...] = ()

    @property
    def has_recommendations(self) -> bool:
        return len(self.primary_bans) > 0 or len(self.head_to_heads) > 0 or len(self.counter_bans) > 0


# ----------------------------------------------------------------------
# Exact Maximum-Weight Bipartite Matching (Hungarian / Kuhn-Munkres)
# ----------------------------------------------------------------------


def _solve_max_weight_matching(weights: Sequence[Sequence[float]]) -> Tuple[float, List[int]]:
    """Exact O(N^2 * M) Hungarian solver maximizing sum(weights[i][col_i]) for N <= M."""
    n = len(weights)
    if n == 0:
        return (0.0, [])
    m = len(weights[0])
    if m == 0:
        return (0.0, [-1] * n)

    # Convert maximization to minimization with non-negative costs
    max_w = max(max(row) for row in weights)
    cost = [[max_w - w for w in row] for row in weights]

    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)

    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [float("inf")] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = float("inf")
            j1 = 0
            row_i0 = cost[i0 - 1]
            for j in range(1, m + 1):
                if not used[j]:
                    cur = row_i0[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    assignment = [-1] * n
    for j in range(1, m + 1):
        if p[j] > 0:
            assignment[p[j] - 1] = j - 1

    total = sum(weights[i][assignment[i]] for i in range(n) if assignment[i] >= 0)
    return (total, assignment)


def _optimal_team_assignment(
    player_keys: Sequence[str],
    player_pools: Mapping[str, Mapping[int, PlayerHeroProfile]],
    player_fallbacks: Mapping[str, float],
    banned_ids: Set[int],
) -> Tuple[float, Dict[str, Optional[int]], Dict[str, float]]:
    """Assign each player on a team to at most one distinct unbanned hero (or personal fallback)."""
    n = len(player_keys)
    if n == 0:
        return (0.0, {}, {})

    hero_set: Set[int] = set()
    for pk in player_keys:
        for hid, prof in player_pools.get(pk, {}).items():
            if hid not in banned_ids and prof.impact_score > 0.0:
                hero_set.add(hid)

    hero_cols = sorted(hero_set)
    num_heroes = len(hero_cols)
    num_cols = num_heroes + n  # last n columns are unique personal fallback slots

    NEG_INF = -1e6
    weights: List[List[float]] = []
    for i, pk in enumerate(player_keys):
        pool = player_pools.get(pk, {})
        fb = player_fallbacks.get(pk, 16.0)
        row = [NEG_INF] * num_cols
        for c_idx, hid in enumerate(hero_cols):
            prof = pool.get(hid)
            if prof is not None and prof.impact_score > 0.0:
                row[c_idx] = prof.impact_score
        row[num_heroes + i] = fb
        weights.append(row)

    total_val, col_for_row = _solve_max_weight_matching(weights)
    assigned_hero: Dict[str, Optional[int]] = {}
    assigned_val: Dict[str, float] = {}
    for i, pk in enumerate(player_keys):
        col = col_for_row[i]
        if 0 <= col < num_heroes:
            hid = hero_cols[col]
            assigned_hero[pk] = hid
            assigned_val[pk] = weights[i][col]
        else:
            assigned_hero[pk] = None
            assigned_val[pk] = player_fallbacks.get(pk, 16.0)
    return (total_val, assigned_hero, assigned_val)


def _describe_backup_hero(
    player_key: str,
    banned_hid: int,
    before_assign: Mapping[str, Optional[int]],
    after_assign: Mapping[str, Optional[int]],
    player_pools: Mapping[str, Mapping[int, PlayerHeroProfile]],
) -> Optional[str]:
    """Return the hero name a player shifts to when banned_hid is removed (or 'Fill')."""
    if before_assign.get(player_key) != banned_hid:
        # Player wasn't even assigned banned_hid in optimal lineup — show what they stay on
        stayed = after_assign.get(player_key)
        if stayed is not None and stayed in player_pools.get(player_key, {}):
            return player_pools[player_key][stayed].hero_name
        return None
    shifted = after_assign.get(player_key)
    if shifted is not None and shifted in player_pools.get(player_key, {}):
        return player_pools[player_key][shifted].hero_name
    return "Off-hero"


# ----------------------------------------------------------------------
# 5-Factor Player Context & Hero Rating Calculation
# ----------------------------------------------------------------------


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _rank_to_rs(level: int, score: Optional[float]) -> float:
    if score is not None and score > 0:
        if level >= 23:
            return max(5350.0, score)
        return score
    if level >= 23:
        return 5400.0
    return float(ETERNITY_BASE_SCORE - (22 - level) * 100 + 50)


def _resolve_player_peak(
    member: LiveMember,
    extras: Optional[PlayerProfileExtras],
) -> Tuple[Optional[RankInfo], Optional[float], Optional[str]]:
    best_info: Optional[RankInfo] = None
    best_rs: Optional[float] = None
    best_season: Optional[str] = None

    candidates: List[Tuple[Optional[RankInfo], Optional[float], Optional[str]]] = [
        (extras.peak_rank_info if extras else None, extras.peak_rank_score if extras else None, extras.peak_season_label if extras else None),
        (member.peak_rank_info, member.peak_rank_score, member.peak_season_label),
        (member.rank_info, member.rank_score, None),
    ]
    for info, raw_score, season in candidates:
        if info is None:
            continue
        rs = _rank_to_rs(info.level, raw_score)
        if best_rs is None or rs > best_rs or (rs == best_rs and best_info is not None and info.level > best_info.level):
            best_info = info
            best_rs = rs
            best_season = season
    return (best_info, best_rs, best_season)


def _resolve_player_comp_wl(
    member: LiveMember,
    extras: Optional[PlayerProfileExtras],
) -> Tuple[int, int]:
    if member.wins + member.losses > 0:
        return (member.wins, member.losses)
    if extras is not None and extras.comp_wins is not None and extras.comp_losses is not None:
        if extras.comp_wins + extras.comp_losses > 0:
            return (extras.comp_wins, extras.comp_losses)
    return (0, 0)


def _build_player_contexts(
    members: Sequence[LiveMember],
    recent_map: Mapping[str, PlayerRecentSummary],
    profiles_map: Mapping[str, PlayerProfileExtras],
    weights: _ResolvedWeights,
) -> Dict[str, PlayerContext]:
    prelim: List[Tuple[LiveMember, Optional[RankInfo], Optional[float], Optional[str], int, int, Optional[PlayerRecentSummary]]] = []
    peak_rs_values: List[float] = []
    comp_game_counts: List[int] = []

    for m in members:
        if m.is_ai:
            continue
        extras = profiles_map.get(m.uid) if m.uid else None
        recent = recent_map.get(m.uid) if m.uid else None
        peak_info, peak_rs, peak_season = _resolve_player_peak(m, extras)
        cw, cl = _resolve_player_comp_wl(m, extras)
        cg = cw + cl
        if peak_rs is not None:
            peak_rs_values.append(peak_rs)
        if cg > 0:
            comp_game_counts.append(cg)
        prelim.append((m, peak_info, peak_rs, peak_season, cw, cl, recent))

    lobby_peak_rs = statistics.median(peak_rs_values) if peak_rs_values else 4700.0
    lobby_avg_games = (
        _clamp(sum(comp_game_counts) / len(comp_game_counts), 12.0, 60.0)
        if comp_game_counts
        else 25.0
    )

    base_ratio = weights.base_weight_sum / 75.0
    contexts: Dict[str, PlayerContext] = {}
    for m, peak_info, peak_rs, peak_season, cw, cl, recent in prelim:
        cg = cw + cl
        comp_wr_pct = round((cw / cg) * 100) if cg > 0 else None

        # 1. Peak Rank
        if peak_rs is not None:
            delta_rs = peak_rs - lobby_peak_rs
            rel_norm = _clamp(0.50 + delta_rs / 620.0, 0.0, 1.0)
            abs_norm = _clamp((peak_rs - 3600.0) / 1800.0, 0.0, 1.0)
            peak_norm = 0.82 * rel_norm + 0.18 * abs_norm
        else:
            peak_norm = 0.45
        peak_pts = peak_norm * weights.peak_rank

        # 2. Overall Competitive Winrate with comparative game-count weighting
        if cg > 0:
            adj_comp_wr = (cw + PRIOR_WINRATE * COMP_WR_PRIOR_GAMES) / (cg + COMP_WR_PRIOR_GAMES)
            vol_rel = min(1.0, cg / max(15.0, lobby_avg_games * 0.80))
            weighted_comp_wr = 0.50 + (adj_comp_wr - 0.50) * (0.78 + 0.22 * vol_rel)
            comp_wr_norm = _clamp((weighted_comp_wr - 0.32) / 0.46, 0.0, 1.0)
        else:
            comp_wr_norm = 0.40
        comp_wr_pts = comp_wr_norm * weights.comp_wr

        # 4. Party Status
        in_party = m.party_color is not None
        party_pts = weights.party if in_party else 0.0

        # 5. Current Win/Loss Streak
        st_type = recent.streak_type if recent is not None else None
        st_cnt = recent.streak_count if recent is not None else 0
        if st_type == "W" and st_cnt > 0 and weights.win_streak_max > 0:
            streak_pts = min(weights.win_streak_max, st_cnt * (weights.win_streak_max / 5.0))
        elif st_type == "L" and st_cnt > 0 and weights.loss_streak_max > 0:
            streak_pts = -min(weights.loss_streak_max, st_cnt * (weights.loss_streak_max / 4.0))
        else:
            streak_pts = 0.0

        player_base = max(8.0 * base_ratio, peak_pts + comp_wr_pts + party_pts + streak_pts)
        # Off-hero fallback represents playing an unpracticed fill hero at this player's rank/skill
        fallback_floor = max(12.0 + 8.0 * base_ratio, player_base * 0.66)

        contexts[m.entry_key] = PlayerContext(
            member=m,
            peak_rank_info=peak_info,
            peak_rs=peak_rs,
            peak_season_label=peak_season,
            comp_wins=cw,
            comp_losses=cl,
            comp_games=cg,
            comp_winrate=comp_wr_pct,
            in_party=in_party,
            streak_type=st_type,
            streak_count=st_cnt,
            peak_pts=peak_pts,
            comp_wr_pts=comp_wr_pts,
            party_pts=party_pts,
            streak_pts=streak_pts,
            player_base=player_base,
            fallback_floor=fallback_floor,
        )

    return contexts


def _hero_window_norm(
    play_rate: float,
    wins: int,
    decided_games: int,
    total_hero_games: int,
    prior_games: float,
    full_conf_games: float,
    wr_share: float = 0.62,
    pr_share: float = 0.38,
) -> float:
    """Return 0..1 individual hero effectiveness combining smoothed WR and play rate."""
    if total_hero_games <= 0 or play_rate <= 0.0:
        return 0.0
    adj_wr = (wins + PRIOR_WINRATE * prior_games) / (decided_games + prior_games)
    wr_norm = _clamp((adj_wr - 0.30) / 0.45, 0.0, 1.0)
    pr_norm = _clamp(play_rate / 0.50, 0.0, 1.0)
    rel = 0.42 + 0.58 * min(1.0, total_hero_games / full_conf_games)
    score = (wr_share * wr_norm + pr_share * pr_norm) * rel
    if adj_wr < 0.44 and wr_share > 0.0:
        drag_scale = min(1.0, wr_share / 0.62)
        score *= max(0.65, 1.0 - (0.44 - adj_wr) * 1.6 * drag_scale)
    return _clamp(score, 0.0, 1.0)


def _extract_member_hero_profiles(
    ctx: PlayerContext,
    current_uid: str,
    recent_summary: Optional[PlayerRecentSummary],
    weights: _ResolvedWeights,
) -> Dict[int, PlayerHeroProfile]:
    """Compute 5-factor PlayerHeroProfiles for all canonical heroes in a player's pool."""
    member = ctx.member
    season_buckets: Dict[int, List[int]] = {}
    source_season = member.season_heroes if member.season_heroes else tuple(
        h for h in member.top_heroes if h.games > 0 or h.winrate is not None
    )
    for h in source_season:
        cid = canonical_ban_hero_id(h.hero_id)
        b = season_buckets.setdefault(cid, [0, 0])
        b[0] += max(0, h.wins)
        b[1] += max(0, h.losses)

    sum_season_games = sum(w + l for w, l in season_buckets.values())
    season_total_games = max(member.games, ctx.comp_games, sum_season_games)

    prof_buckets: Dict[int, int] = {}
    source_prof = member.proficiency_heroes if member.proficiency_heroes else tuple(
        h for h in member.top_heroes if h.proficiency_level is not None
    )
    for h in source_prof:
        if h.proficiency_level is None:
            continue
        cid = canonical_ban_hero_id(h.hero_id)
        if h.proficiency_level > prof_buckets.get(cid, -1):
            prof_buckets[cid] = h.proficiency_level

    has_recent = recent_summary is not None and recent_summary.matches_considered > 0
    recent_total_games = recent_summary.matches_considered if recent_summary is not None else 0
    recent_buckets: Dict[int, List[int]] = {}
    if has_recent and recent_summary is not None:
        for rh in recent_summary.heroes:
            cid = canonical_ban_hero_id(rh.hero_id)
            b = recent_buckets.setdefault(cid, [0, 0, 0])
            b[0] += max(0, rh.wins)
            b[1] += max(0, rh.losses)
            b[2] += max(0, rh.draws)

    all_hero_ids = set(season_buckets.keys()) | set(recent_buckets.keys()) | set(prof_buckets.keys())
    profiles: Dict[int, PlayerHeroProfile] = {}
    is_self = member.uid is not None and member.uid == str(current_uid)
    peak_lbl = ctx.peak_rank_info.display_name if ctx.peak_rank_info is not None else None
    streak_lbl = (
        f"{ctx.streak_type}{ctx.streak_count}"
        if (ctx.streak_type in ("W", "L") and ctx.streak_count > 0)
        else None
    )

    for cid in all_hero_ids:
        meta = get_hero(cid)
        hero_name = meta.name if meta else f"Hero {cid}"
        prof_lvl = prof_buckets.get(cid)
        is_lord = prof_lvl is not None and prof_lvl >= LORD_PROFICIENCY_LEVEL
        icon_url = meta.icon_for(lord=is_lord) if meta else avatar_url(None)
        roles = meta.roles if meta else ()

        s_wins, s_losses = season_buckets.get(cid, [0, 0])
        s_games = s_wins + s_losses
        s_pr: Optional[float] = (s_games / season_total_games) if (s_games > 0 and season_total_games > 0) else None
        s_wr: Optional[int] = round((s_wins / s_games) * 100) if s_games > 0 else None
        s_norm = (
            _hero_window_norm(
                s_pr or 0.0,
                s_wins,
                s_games,
                s_games,
                SEASON_WR_PRIOR_GAMES,
                8.0,
                wr_share=weights.hero_wr_share,
                pr_share=weights.hero_pr_share,
            )
            if s_games > 0
            else 0.0
        )

        r_wins, r_losses, r_draws = recent_buckets.get(cid, [0, 0, 0])
        r_games = r_wins + r_losses + r_draws
        r_decided = r_wins + r_losses
        r_pr: Optional[float] = (r_games / recent_total_games) if (has_recent and recent_total_games > 0) else None
        r_wr: Optional[int] = round((r_wins / r_decided) * 100) if r_decided > 0 else None
        r_norm = (
            _hero_window_norm(
                r_pr or 0.0,
                r_wins,
                r_decided,
                r_games,
                RECENT_WR_PRIOR_GAMES,
                4.0,
                wr_share=weights.hero_wr_share,
                pr_share=weights.hero_pr_share,
            )
            if (has_recent and r_games > 0)
            else 0.0
        )

        recent_share = weights.recent_share
        season_share = weights.season_share

        # Combine Season & Recent hero effectiveness + participation gate
        if s_games == 0 and r_games == 0:
            if prof_lvl is not None and prof_lvl >= 15:
                prof_norm = _clamp((prof_lvl - 12.0) / 36.0, 0.0, 0.72)
                hero_norm = prof_norm * 0.65
                play_gate = 0.45 + 0.25 * prof_norm
                if has_recent and recent_share > 0.0:
                    play_gate *= max(0.50, 1.0 - 0.20 * (recent_share / 0.45))
                rating = _clamp((ctx.player_base + hero_norm * weights.hero_total) * play_gate, 0.0, 100.0)
            else:
                hero_norm = 0.0
                rating = 0.0
        else:
            if not has_recent or recent_share <= 1e-6:
                hero_norm = s_norm
            else:
                rec_w = min(1.0, recent_total_games / 3.0)
                if s_games > 0 and r_games > 0:
                    blended = season_share * s_norm + recent_share * r_norm
                    hero_norm = s_norm * (1.0 - rec_w) + blended * rec_w
                elif s_games > 0 and r_games == 0:
                    # Stale season main not touched in recent games -> cool down proportionally to recent_share
                    cool_factor = _clamp(1.0 - 0.32 * (recent_share / 0.45), 0.25, 1.0)
                    cooled = cool_factor * s_norm
                    hero_norm = s_norm * (1.0 - rec_w) + cooled * rec_w
                else:
                    # Hot recent pick outside /live top-4 season heroes
                    hot_mult = _clamp(0.88 * (recent_share / 0.45), 0.15, 1.0)
                    hero_norm = hot_mult * r_norm

            # Participation gate: full player-strength transfer on regular picks, dampened on 1-game flukes
            eff_r_weight = 1.25 * (recent_share / 0.45) if recent_share > 0 else 0.0
            eff_games = s_games + eff_r_weight * r_games
            max_pr = max(
                s_pr or 0.0,
                ((r_pr or 0.0) if (r_games > 0 and recent_share > 0.0) else 0.0),
            )
            games_factor = min(1.0, (eff_games + 1.5) / 8.0)
            pr_factor = min(1.0, 0.52 + (max_pr / 0.25) * 0.48)
            play_gate = _clamp(0.62 * games_factor + 0.38 * pr_factor, 0.28, 1.0)

            if s_games == 0 and r_games > 0:
                if recent_share <= 1e-6:
                    play_gate = 0.0
                else:
                    play_gate = max(play_gate, min(0.95, 0.52 + r_games * 0.09))
            elif s_games > 0 and has_recent and r_games == 0 and recent_share > 0.0:
                rec_w = min(1.0, recent_total_games / 3.0)
                cool_gate = _clamp(1.0 - 0.20 * (recent_share / 0.45) * rec_w, 0.45, 1.0)
                play_gate *= cool_gate

            # Mild drag if individual hero WR is very weak despite high games
            adj_eff_wr: Optional[float] = None
            if s_games > 0 and r_decided > 0 and recent_share > 0.0:
                sw_adj = (s_wins + 0.5 * SEASON_WR_PRIOR_GAMES) / (s_games + SEASON_WR_PRIOR_GAMES)
                rw_adj = (r_wins + 0.5 * RECENT_WR_PRIOR_GAMES) / (r_decided + RECENT_WR_PRIOR_GAMES)
                adj_eff_wr = season_share * sw_adj + recent_share * rw_adj
            elif s_games > 0:
                adj_eff_wr = (s_wins + 0.5 * SEASON_WR_PRIOR_GAMES) / (s_games + SEASON_WR_PRIOR_GAMES)
            elif r_decided > 0 and recent_share > 0.0:
                adj_eff_wr = (r_wins + 0.5 * RECENT_WR_PRIOR_GAMES) / (r_decided + RECENT_WR_PRIOR_GAMES)

            hero_wr_drag = 1.0
            if adj_eff_wr is not None and adj_eff_wr < 0.44 and weights.hero_wr > 0.0:
                wr_drag_scale = min(1.3, weights.hero_wr / 15.5)
                hero_wr_drag = max(0.50, 1.0 - (0.44 - adj_eff_wr) * 2.2 * wr_drag_scale)

            raw_rating = (ctx.player_base + hero_norm * weights.hero_total) * play_gate * hero_wr_drag
            rating = _clamp(raw_rating, 0.0, 100.0)

        # Effective play rate & winrate for unified H2H diffs
        if s_pr is not None and r_pr is not None:
            eff_pr: Optional[float] = season_share * s_pr + recent_share * r_pr
        elif s_pr is not None:
            eff_pr = s_pr
        elif r_pr is not None and r_games > 0:
            eff_pr = r_pr
        else:
            eff_pr = None

        if s_wr is not None and r_wr is not None:
            eff_wr: Optional[int] = round(season_share * s_wr + recent_share * r_wr)
        elif s_wr is not None:
            eff_wr = s_wr
        elif r_wr is not None:
            eff_wr = r_wr
        else:
            eff_wr = None

        profiles[cid] = PlayerHeroProfile(
            member=member,
            is_self=is_self,
            hero_id=cid,
            hero_name=hero_name,
            icon_url=icon_url,
            roles=roles,
            season_wins=s_wins,
            season_losses=s_losses,
            season_games=s_games,
            season_total_games=season_total_games,
            season_play_rate=s_pr,
            season_winrate=s_wr,
            season_score=round(s_norm * 100.0, 1),
            has_recent_data=has_recent,
            recent_wins=r_wins,
            recent_losses=r_losses,
            recent_draws=r_draws,
            recent_games=r_games,
            recent_total_games=recent_total_games,
            recent_play_rate=r_pr,
            recent_winrate=r_wr,
            recent_score=round(r_norm * 100.0, 1),
            proficiency_level=prof_lvl,
            impact_score=round(rating, 1),
            effective_play_rate=eff_pr,
            effective_winrate=eff_wr,
            peak_rank_label=peak_lbl,
            comp_winrate=ctx.comp_winrate,
            comp_games=ctx.comp_games,
            in_party=ctx.in_party,
            streak_label=streak_lbl,
        )

    return profiles


def _team_hero_score(players: Sequence[PlayerHeroProfile]) -> float:
    if not players:
        return 0.0
    ordered = sorted(players, key=lambda p: (p.impact_score, p.season_games + p.recent_games), reverse=True)
    primary = ordered[0].impact_score
    secondary = sum(p.impact_score for p in ordered[1:])
    return round(min(100.0, primary + 0.20 * secondary), 1)


def _is_ally_conflict_player(p: PlayerHeroProfile) -> bool:
    if p.season_play_rate is not None and p.season_play_rate >= ALLY_CONFLICT_SEASON_PR:
        return True
    if p.recent_play_rate is not None and p.recent_games >= 1 and p.recent_play_rate >= ALLY_CONFLICT_RECENT_PR:
        return True
    if p.season_games >= 3 and p.season_winrate is not None and p.season_winrate >= ALLY_CONFLICT_WR_MIN:
        return True
    if p.recent_games >= 2 and p.recent_winrate is not None and p.recent_winrate >= ALLY_CONFLICT_WR_MIN:
        return True
    if p.impact_score >= ALLY_CONFLICT_SCORE_MIN:
        return True
    if p.season_games == 0 and p.recent_games == 0 and p.proficiency_level is not None and p.proficiency_level >= ALLY_CONFLICT_PROF_MIN:
        return True
    return False


def _diff_pr_pp(enemy_pr: Optional[float], ally_pr: Optional[float]) -> Optional[int]:
    if enemy_pr is None or ally_pr is None:
        return None
    return round((enemy_pr - ally_pr) * 100)


def _diff_int(enemy_val: Optional[int], ally_val: Optional[int]) -> Optional[int]:
    if enemy_val is None or ally_val is None:
        return None
    return enemy_val - ally_val


# ----------------------------------------------------------------------
# Counter-Pick Alternative Ban Line
# ----------------------------------------------------------------------


def _ally_can_swap_around_counter(
    ally_key: str,
    counter_hid: int,
    ally_keys: Sequence[str],
    ally_pools: Mapping[str, Mapping[int, PlayerHeroProfile]],
    ally_fallbacks: Mapping[str, float],
    base_ally_val: float,
    counter_matchups: Mapping[int, Mapping[int, Tuple[str, float]]],
) -> bool:
    """Return True if the ally can pivot to another high-score un-countered hero with minimal team loss."""
    countered_targets = set(counter_matchups.get(counter_hid, {}).keys())
    if not countered_targets:
        return False

    orig_pool = ally_pools.get(ally_key, {})
    filtered_pool = {hid: prof for hid, prof in orig_pool.items() if hid not in countered_targets}
    if not filtered_pool:
        return False

    mod_pools: Dict[str, Mapping[int, PlayerHeroProfile]] = dict(ally_pools)
    mod_pools[ally_key] = filtered_pool
    swapped_val, swapped_assign, swapped_ratings = _optimal_team_assignment(
        ally_keys, mod_pools, ally_fallbacks, set()
    )
    swapped_hero = swapped_assign.get(ally_key)
    if swapped_hero is None:
        return False

    swap_loss = max(0.0, round(base_ally_val - swapped_val, 1))
    swapped_rating = swapped_ratings.get(ally_key, 0.0)
    if swap_loss <= COUNTER_ALLY_SWAP_MAX_LOSS and swapped_rating >= COUNTER_ALLY_MIN_RATING:
        return True
    if swapped_rating >= COUNTER_ALLY_SWAP_HIGH_SCORE and swap_loss <= COUNTER_ALLY_SWAP_HIGH_MAX_LOSS:
        return True
    return False


def _compute_counter_bans(
    ally_keys: Sequence[str],
    enemy_keys: Sequence[str],
    ally_pools: Mapping[str, Mapping[int, PlayerHeroProfile]],
    enemy_pools: Mapping[str, Mapping[int, PlayerHeroProfile]],
    ally_by_hero: Mapping[int, Sequence[PlayerHeroProfile]],
    ally_fallbacks: Mapping[str, float],
    enemy_fallbacks: Mapping[str, float],
    base_ally_val: float,
    base_enemy_val: float,
    base_ally_assign: Mapping[str, Optional[int]],
    max_counter_bans: int,
    counter_matchups: Mapping[int, Mapping[int, Tuple[str, float]]],
    weights: _ResolvedWeights,
    allowed_enemy_hero_ids: Optional[Set[int]] = None,
) -> Tuple[CounterPickBan, ...]:
    # Collect active/strong ally hero picks (either optimally assigned or within 12 pts of their best)
    strong_ally_picks: List[Tuple[PlayerHeroProfile, bool]] = []
    for ak in ally_keys:
        pool = ally_pools.get(ak, {})
        if not pool:
            continue
        best_r = max((p.impact_score for p in pool.values()), default=0.0)
        assigned_h = base_ally_assign.get(ak)
        for hid, prof in pool.items():
            if prof.impact_score < COUNTER_ALLY_MIN_RATING:
                continue
            is_primary_pick = (hid == assigned_h) or (prof.impact_score >= best_r - 12.0)
            if is_primary_pick:
                strong_ally_picks.append((prof, hid == assigned_h))

    if not strong_ally_picks:
        return ()

    # Match against enemy players with strong scores on counter heroes
    by_counter_hero: Dict[int, List[CounterMatchup]] = {}
    enemy_players_by_counter: Dict[int, Dict[str, PlayerHeroProfile]] = {}
    can_swap_cache: Dict[Tuple[str, int], bool] = {}

    for ek in enemy_keys:
        for cid, e_prof in enemy_pools.get(ek, {}).items():
            if allowed_enemy_hero_ids is not None and cid not in allowed_enemy_hero_ids:
                continue
            if e_prof.impact_score < COUNTER_ENEMY_MIN_RATING:
                continue
            targets = counter_matchups.get(cid)
            if not targets:
                continue
            for a_prof, ally_is_assigned in strong_ally_picks:
                rel = targets.get(a_prof.hero_id)
                if rel is None:
                    continue
                ak = a_prof.member.entry_key
                cache_key = (ak, cid)
                if cache_key not in can_swap_cache:
                    can_swap_cache[cache_key] = _ally_can_swap_around_counter(
                        ak,
                        cid,
                        ally_keys,
                        ally_pools,
                        ally_fallbacks,
                        base_ally_val,
                        counter_matchups,
                    )
                # Rule 1: Skip if the teammate can simply swap to another high-score un-countered hero
                if can_swap_cache[cache_key]:
                    continue

                rel_label, rel_weight = rel
                pair = (0.56 * e_prof.impact_score + 0.44 * a_prof.impact_score) * rel_weight
                if ally_is_assigned:
                    pair += 4.5
                by_counter_hero.setdefault(cid, []).append(
                    CounterMatchup(
                        ally_profile=a_prof,
                        enemy_profile=e_prof,
                        relation_label=rel_label,
                        pair_score=round(min(100.0, pair), 1),
                    )
                )
                enemy_players_by_counter.setdefault(cid, {})[ek] = e_prof

    results: List[CounterPickBan] = []
    for cid, matchups in by_counter_hero.items():
        # Deduplicate keeping best matchup per ally player
        best_per_ally: Dict[str, CounterMatchup] = {}
        for m in matchups:
            akey = m.ally_profile.member.entry_key
            prev = best_per_ally.get(akey)
            if prev is None or m.pair_score > prev.pair_score:
                best_per_ally[akey] = m
        ordered_matchups = sorted(best_per_ally.values(), key=lambda m: m.pair_score, reverse=True)

        e_players = sorted(
            enemy_players_by_counter[cid].values(),
            key=lambda p: (p.impact_score, p.season_games + p.recent_games),
            reverse=True,
        )

        # Rule 2: Do not recommend banning a counter hero if the best enemy on it is
        # significantly worse than a teammate on that same character.
        best_enemy_on_counter = e_players[0].impact_score
        best_ally_on_counter = max((p.impact_score for p in ally_by_hero.get(cid, [])), default=0.0)
        if weights.ally_protection > 0.0 and (best_ally_on_counter - best_enemy_on_counter >= COUNTER_ALLY_SUPERIOR_MARGIN):
            continue

        # Check optimal team dropoffs for banning this counter hero
        e_val_after, _ea, _ev = _optimal_team_assignment(enemy_keys, enemy_pools, enemy_fallbacks, {cid})
        a_val_after, _aa, _av = _optimal_team_assignment(ally_keys, ally_pools, ally_fallbacks, {cid})
        e_drop = max(0.0, round(base_enemy_val - e_val_after, 1))
        a_drop = max(0.0, round(base_ally_val - a_val_after, 1))

        primary_pair = ordered_matchups[0].pair_score
        multi_ally_bonus = sum(m.pair_score * 0.16 for m in ordered_matchups[1:])
        multi_enemy_bonus = sum(p.impact_score * 0.10 for p in e_players[1:])
        raw_score = (
            primary_pair
            + multi_ally_bonus
            + multi_enemy_bonus
            + 0.18 * (weights.enemy_dropoff / 0.50) * e_drop
            - 0.65 * weights.ally_protection * a_drop
        )
        final_score = round(_clamp(raw_score, 0.0, 100.0), 1)
        if final_score < COUNTER_MIN_BAN_SCORE:
            continue

        top_m = ordered_matchups[0]
        extra = f" (+{len(ordered_matchups) - 1} more)" if len(ordered_matchups) > 1 else ""
        reason = (
            f"{top_m.relation_label}: {top_m.enemy_profile.member.name} ({round(top_m.enemy_profile.impact_score)}) "
            f"counters {top_m.ally_profile.member.name}'s {top_m.ally_profile.hero_name} ({round(top_m.ally_profile.impact_score)}){extra}"
        )

        results.append(
            CounterPickBan(
                hero_id=cid,
                hero_name=e_players[0].hero_name,
                icon_url=e_players[0].icon_url,
                roles=e_players[0].roles,
                score=final_score,
                enemy_players=tuple(e_players),
                matchups=tuple(ordered_matchups),
                enemy_dropoff=e_drop,
                ally_dropoff=a_drop,
                reason=reason,
            )
        )

    results.sort(key=lambda c: (c.score, c.primary_enemy.impact_score, c.hero_name), reverse=True)
    return tuple(results[:max_counter_bans])


# ----------------------------------------------------------------------
# Enhanced Team-Up Synergy Evaluation (Two Distinct High-Rated Enemies)
# ----------------------------------------------------------------------


def _eval_enemy_teamup_bonus(
    hid: int,
    banned_set: Set[int],
    enemy_by_hero: Mapping[int, Sequence[PlayerHeroProfile]],
    best_unbanned_by_enemy: Mapping[str, float],
    teamup_max_pts: float,
) -> Tuple[float, Tuple[TeamUpSynergy, ...]]:
    """Compute ban-equity bonus for breaking enhanced team-ups formed by 2 distinct high-rated enemies."""
    if teamup_max_pts <= 1e-6 or hid in banned_set:
        return (0.0, ())

    entries = ENHANCED_TEAMUPS_BY_HERO.get(hid)
    if not entries:
        return (0.0, ())

    def _plausible_players(hero_id: int) -> List[PlayerHeroProfile]:
        out: List[PlayerHeroProfile] = []
        for prof in enemy_by_hero.get(hero_id, ()):
            best_r = best_unbanned_by_enemy.get(prof.member.entry_key, 0.0)
            min_needed = max(TEAMUP_MIN_HERO_RATING, best_r - TEAMUP_MAX_DELTA_FROM_BEST)
            if prof.impact_score >= min_needed:
                out.append(prof)
        return out

    found: List[TeamUpSynergy] = []
    seen_keys: Set[Tuple[int, int, str]] = set()
    for recv_id, part_id, ability_name in entries:
        if recv_id == part_id or recv_id in banned_set or part_id in banned_set:
            continue
        key = (recv_id, part_id, ability_name)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        recv_candidates = _plausible_players(recv_id)
        part_candidates = _plausible_players(part_id)
        if not recv_candidates or not part_candidates:
            continue

        best_pair: Optional[Tuple[float, PlayerHeroProfile, PlayerHeroProfile]] = None
        for r_prof in recv_candidates:
            for p_prof in part_candidates:
                if r_prof.member.entry_key == p_prof.member.entry_key:
                    continue  # Must be TWO DISTINCT enemy players!
                min_r = min(r_prof.impact_score, p_prof.impact_score)
                avg_r = 0.5 * (r_prof.impact_score + p_prof.impact_score)
                eff_r = 0.60 * min_r + 0.40 * avg_r
                if best_pair is None or eff_r > best_pair[0]:
                    best_pair = (eff_r, r_prof, p_prof)

        if best_pair is None:
            continue

        eff_r, best_recv, best_part = best_pair
        strength = _clamp(
            0.25 + 0.75 * ((eff_r - TEAMUP_MIN_HERO_RATING) / (TEAMUP_FULL_RATING - TEAMUP_MIN_HERO_RATING)),
            0.25,
            1.0,
        )
        found.append(
            TeamUpSynergy(
                receiver_hero_id=recv_id,
                receiver_hero_name=best_recv.hero_name,
                partner_hero_id=part_id,
                partner_hero_name=best_part.hero_name,
                ability_name=ability_name,
                receiver_player=best_recv,
                partner_player=best_part,
                synergy_strength=round(strength, 3),
                bonus_points=0.0,
            )
        )

    if not found:
        return (0.0, ())

    found.sort(
        key=lambda s: (
            s.synergy_strength,
            s.receiver_player.impact_score + s.partner_player.impact_score,
            s.ability_name,
        ),
        reverse=True,
    )

    # Primary synergy gets full weight; extra distinct enhanced team-ups on the same anchor add 30% each (capped at 1.45x)
    cap_pts = teamup_max_pts * 1.45
    total_pts = 0.0
    weighted: List[TeamUpSynergy] = []
    for idx, syn in enumerate(found):
        raw_pts = syn.synergy_strength * teamup_max_pts * (1.0 if idx == 0 else 0.30)
        applied = max(0.0, min(raw_pts, cap_pts - total_pts))
        total_pts += applied
        weighted.append(
            TeamUpSynergy(
                receiver_hero_id=syn.receiver_hero_id,
                receiver_hero_name=syn.receiver_hero_name,
                partner_hero_id=syn.partner_hero_id,
                partner_hero_name=syn.partner_hero_name,
                ability_name=syn.ability_name,
                receiver_player=syn.receiver_player,
                partner_player=syn.partner_player,
                synergy_strength=syn.synergy_strength,
                bonus_points=round(applied, 1),
            )
        )

    return (round(total_pts, 1), tuple(weighted))


# ----------------------------------------------------------------------
# Main Entry Point: Sequential Optimal-Assignment Ban Analysis
# ----------------------------------------------------------------------


def analyze_bans(
    live_game: LiveGame,
    recent_by_uid: Optional[Mapping[str, PlayerRecentSummary]] = None,
    profiles_by_uid: Optional[Mapping[str, PlayerProfileExtras]] = None,
    max_primary_bans: int = 2,
    max_backup_bans: int = 2,
    max_counter_bans: int = 4,
    ban_weights: Optional[BanWeights] = None,
    counter_matchups: Optional[Mapping[int, Mapping[int, Tuple[str, float]]]] = None,
    teammate_hovers: Optional[Mapping[int, Sequence[str]]] = None,
) -> BanAnalysis:
    """Compute nuanced ban recommendations, sequential substitution equity, H2H conflicts, and Counter Picks."""
    if len(live_game.teams) < 2:
        return BanAnalysis(
            primary_bans=(),
            backup_bans=(),
            head_to_heads=(),
            has_recent_data=False,
            players_with_recent=0,
            total_tracked_players=0,
            counter_bans=(),
        )

    weights = _ResolvedWeights.from_ban_weights(ban_weights)
    hover_mode = weights.teammate_hover_mode
    normalized_hovers: Dict[int, Tuple[str, ...]] = {}
    if teammate_hovers and hover_mode != "ignore":
        temp_hovers: Dict[int, List[str]] = {}
        for raw_hid, raw_names in teammate_hovers.items():
            cid = canonical_ban_hero_id(int(raw_hid))
            bucket = temp_hovers.setdefault(cid, [])
            for nm in raw_names:
                clean = str(nm).strip()
                if clean and clean not in bucket:
                    bucket.append(clean)
            if not bucket:
                bucket.append("Teammate")
        normalized_hovers = {cid: tuple(names) for cid, names in temp_hovers.items()}
    active_counters: Mapping[int, Mapping[int, Tuple[str, float]]] = (
        COUNTER_MATCHUPS if counter_matchups is None else counter_matchups
    )
    recent_map: Mapping[str, PlayerRecentSummary] = recent_by_uid or {}
    profiles_map: Mapping[str, PlayerProfileExtras] = profiles_by_uid or {}

    ally_members = [m for m in live_game.teams[0].members if not m.is_ai]
    enemy_members: List[LiveMember] = []
    for team in live_game.teams[1:]:
        enemy_members.extend(m for m in team.members if not m.is_ai)

    all_members = ally_members + enemy_members
    trackable = [m for m in all_members if m.uid and m.uid.isdigit()]
    players_with_recent = sum(
        1 for m in trackable if m.uid in recent_map and recent_map[m.uid].matches_considered > 0
    )

    contexts = _build_player_contexts(all_members, recent_map, profiles_map, weights)

    ally_keys = [m.entry_key for m in ally_members]
    enemy_keys = [m.entry_key for m in enemy_members]

    ally_pools: Dict[str, Dict[int, PlayerHeroProfile]] = {}
    enemy_pools: Dict[str, Dict[int, PlayerHeroProfile]] = {}
    ally_fallbacks: Dict[str, float] = {}
    enemy_fallbacks: Dict[str, float] = {}

    ally_by_hero: Dict[int, List[PlayerHeroProfile]] = {}
    enemy_by_hero: Dict[int, List[PlayerHeroProfile]] = {}

    for m in ally_members:
        ctx = contexts[m.entry_key]
        ally_fallbacks[m.entry_key] = ctx.fallback_floor
        r_sum = recent_map.get(m.uid) if m.uid else None
        profs = _extract_member_hero_profiles(ctx, live_game.uid, r_sum, weights)
        ally_pools[m.entry_key] = profs
        for hid, prof in profs.items():
            if prof.impact_score > 0:
                ally_by_hero.setdefault(hid, []).append(prof)

    for m in enemy_members:
        ctx = contexts[m.entry_key]
        enemy_fallbacks[m.entry_key] = ctx.fallback_floor
        r_sum = recent_map.get(m.uid) if m.uid else None
        profs = _extract_member_hero_profiles(ctx, live_game.uid, r_sum, weights)
        enemy_pools[m.entry_key] = profs
        for hid, prof in profs.items():
            if prof.impact_score > 0:
                enemy_by_hero.setdefault(hid, []).append(prof)

    for bucket in enemy_by_hero.values():
        bucket.sort(key=lambda p: (p.impact_score, p.season_games + p.recent_games, p.member.name.lower()), reverse=True)
    for bucket in ally_by_hero.values():
        bucket.sort(key=lambda p: (p.impact_score, p.season_games + p.recent_games, p.member.name.lower()), reverse=True)

    # Baseline optimal 1-hero-per-player assignments (with no bans yet)
    base_enemy_val, base_enemy_assign, _ev0 = _optimal_team_assignment(enemy_keys, enemy_pools, enemy_fallbacks, set())
    base_ally_val, base_ally_assign, _av0 = _optimal_team_assignment(ally_keys, ally_pools, ally_fallbacks, set())

    def _best_unbanned_enemy_ratings(banned_set: Set[int]) -> Dict[str, float]:
        return {
            ek: max(
                (prof.impact_score for h_id, prof in enemy_pools.get(ek, {}).items() if h_id not in banned_set),
                default=0.0,
            )
            for ek in enemy_keys
        }

    base_enemy_best = _best_unbanned_enemy_ratings(set())

    enemy_displayed_top_hero_ids: Set[int] = {
        canonical_ban_hero_id(h.hero_id)
        for m in enemy_members
        for h in m.top_heroes[:4]
    }
    allowed_enemy_ban_ids: Optional[Set[int]] = (
        enemy_displayed_top_hero_ids if weights.only_ban_displayed_top_heroes else None
    )

    # Evaluate raw unadjusted enemy threat for every candidate hero
    raw_candidates: List[Tuple[int, float, float, Optional[str], List[PlayerHeroProfile]]] = []
    for hid, e_players in enemy_by_hero.items():
        if allowed_enemy_ban_ids is not None and hid not in allowed_enemy_ban_ids:
            continue
        e_score = _team_hero_score(e_players)
        if e_score < MIN_CANDIDATE_SCORE:
            continue
        e_val_after, e_assign_after, _ = _optimal_team_assignment(enemy_keys, enemy_pools, enemy_fallbacks, {hid})
        e_drop = max(0.0, round(base_enemy_val - e_val_after, 1))
        e_backup = _describe_backup_hero(e_players[0].member.entry_key, hid, base_enemy_assign, e_assign_after, enemy_pools)
        tu_bonus0, _tu_syns0 = _eval_enemy_teamup_bonus(
            hid, set(), enemy_by_hero, base_enemy_best, weights.enhanced_teamup_max
        )
        # Raw enemy ban value combines direct carry threat + dropoff differential + enhanced team-up synergy
        raw_enemy_value = round(min(100.0, weights.hero_rating_mult * e_score + weights.enemy_dropoff * e_drop + tu_bonus0), 1)
        raw_candidates.append((hid, raw_enemy_value, e_drop, e_backup, e_players))

    raw_candidates.sort(
        key=lambda item: (item[1], item[2], item[4][0].impact_score, item[4][0].hero_name),
        reverse=True,
    )
    raw_rank_by_hero: Dict[int, int] = {item[0]: idx for idx, item in enumerate(raw_candidates, start=1)}
    raw_info_by_hero: Dict[int, Tuple[float, float, Optional[str], List[PlayerHeroProfile]]] = {
        item[0]: (item[1], item[2], item[3], item[4]) for item in raw_candidates
    }

    # Select up to `weights.max_h2h_per_player` allowed H2H heroes per ally player
    # ranked by the largest rating gap |ally - enemy| against any enemy on that hero.
    def _allowed_h2h_heroes_by_ally(banned_set: Set[int]) -> Dict[str, Set[int]]:
        cap = weights.max_h2h_per_player
        if cap <= 0:
            return {}
        per_ally: Dict[str, List[Tuple[float, float, int, int]]] = {}
        for hid, _raw_val, _e_drop0, _e_bk0, e_players in raw_candidates:
            if hid in banned_set:
                continue
            e_score = _team_hero_score(e_players)
            raw_rank = raw_rank_by_hero[hid]
            if not ((raw_rank <= TOP_ENEMY_CONFLICT_WINDOW) or (e_score >= MIN_CONFLICT_ENEMY_SCORE)):
                continue
            for a_prof in ally_by_hero.get(hid, ()):
                if not _is_ally_conflict_player(a_prof):
                    continue
                largest_gap = max(abs(a_prof.impact_score - e_prof.impact_score) for e_prof in e_players)
                peak_rating = max(a_prof.impact_score, e_players[0].impact_score)
                per_ally.setdefault(a_prof.member.entry_key, []).append(
                    (round(largest_gap, 3), peak_rating, -raw_rank, hid)
                )
        allowed: Dict[str, Set[int]] = {}
        for ak, items in per_ally.items():
            items.sort(key=lambda t: (t[0], t[1], t[2], -t[3]), reverse=True)
            allowed[ak] = {t[3] for t in items[:cap]}
        return allowed

    # Helper: evaluate banning hero `hid` given an already-selected `banned_set`
    def _eval_marginal(
        hid: int,
        banned_set: Set[int],
        cur_enemy_val: float,
        cur_enemy_assign: Mapping[str, Optional[int]],
        cur_ally_val: float,
        cur_ally_assign: Mapping[str, Optional[int]],
        cur_enemy_best: Mapping[str, float],
        allowed_h2h_by_ally: Mapping[str, Set[int]],
    ) -> Tuple[float, float, float, Optional[str], Optional[str], str, bool, List[PlayerHeroProfile], float, Tuple[TeamUpSynergy, ...]]:
        e_players = enemy_by_hero[hid]
        e_score = _team_hero_score(e_players)
        next_bans = banned_set | {hid}

        e_after_val, e_after_assign, _ = _optimal_team_assignment(enemy_keys, enemy_pools, enemy_fallbacks, next_bans)
        a_after_val, a_after_assign, _ = _optimal_team_assignment(ally_keys, ally_pools, ally_fallbacks, next_bans)

        e_drop = max(0.0, round(cur_enemy_val - e_after_val, 1))
        a_drop = max(0.0, round(cur_ally_val - a_after_val, 1))
        e_backup = _describe_backup_hero(e_players[0].member.entry_key, hid, cur_enemy_assign, e_after_assign, enemy_pools)
        tu_bonus, tu_synergies = _eval_enemy_teamup_bonus(
            hid, banned_set, enemy_by_hero, cur_enemy_best, weights.enhanced_teamup_max
        )

        matching_allies = [
            p
            for p in ally_by_hero.get(hid, [])
            if _is_ally_conflict_player(p) and hid in allowed_h2h_by_ally.get(p.member.entry_key, ())
        ]
        raw_rank = raw_rank_by_hero[hid]
        in_conflict_window = (raw_rank <= TOP_ENEMY_CONFLICT_WINDOW) or (e_score >= MIN_CONFLICT_ENEMY_SCORE)

        enemy_val = weights.hero_rating_mult * e_score + weights.enemy_dropoff * e_drop + tu_bonus
        ally_prot = weights.ally_protection

        if matching_allies and in_conflict_window:
            primary_a = matching_allies[0]
            a_score = _team_hero_score(matching_allies)
            a_backup = _describe_backup_hero(primary_a.member.entry_key, hid, cur_ally_assign, a_after_assign, ally_pools)
            impact_diff = round(e_score - a_score, 1)
            drop_diff = round(e_drop - a_drop, 1)

            # Ally has a strong backup if their team loses almost nothing when hid is banned
            ally_has_strong_backup = (a_drop <= 8.0) and (e_drop >= a_drop + 8.0)
            ally_favored = (
                (ally_prot > 0.0)
                and (not ally_has_strong_backup)
                and (
                    (a_drop > e_drop + 4.0 and a_score >= e_score - 6.0)
                    or (impact_diff <= -5.0 and a_drop >= e_drop - 2.0)
                    or (a_score >= e_score and a_drop >= 10.0)
                )
            )
            # Enemy dominance is when the enemy player's hero rating itself clearly outclasses the ally
            enemy_dominant = impact_diff >= 16.0 and drop_diff >= -4.0

            if ally_favored:
                verdict = "avoid"
                ally_cost = (0.12 * a_score + 0.95 * a_drop) * ally_prot
                adj = round(_clamp(enemy_val - ally_cost, 0.0, 100.0), 1)
                return (adj, e_drop, a_drop, e_backup, a_backup, verdict, True, matching_allies, tu_bonus, tu_synergies)

            if enemy_dominant:
                verdict = "ban_enemy_diff"
                ally_eff_wr = primary_a.effective_winrate
                raw_w = 0.04 if (ally_eff_wr is not None and ally_eff_wr < 50) else 0.10
                drop_w = 0.45 if (ally_eff_wr is not None and ally_eff_wr < 50) else 0.70
                ally_cost = (raw_w * a_score + drop_w * a_drop) * ally_prot
                adj = round(_clamp(enemy_val - ally_cost, 0.0, 100.0), 1)
                return (adj, e_drop, a_drop, e_backup, a_backup, verdict, False, matching_allies, tu_bonus, tu_synergies)

            if ally_has_strong_backup:
                verdict = "ban_ally_flex"
                ally_cost = (0.02 * a_score + 0.95 * a_drop) * ally_prot
                adj = round(_clamp(enemy_val - ally_cost, 0.0, 100.0), 1)
                return (adj, e_drop, a_drop, e_backup, a_backup, verdict, False, matching_allies, tu_bonus, tu_synergies)

            verdict = "contested"
            ally_cost = (0.20 * a_score + 0.90 * a_drop) * ally_prot
            adj = round(_clamp(enemy_val - ally_cost, 0.0, 100.0), 1)
            return (adj, e_drop, a_drop, e_backup, a_backup, verdict, False, matching_allies, tu_bonus, tu_synergies)

        # Uncontested hero (still subtract any minor ally_drop in case an ally below conflict threshold used it)
        adj = round(_clamp(enemy_val - 0.50 * ally_prot * a_drop, 0.0, 100.0), 1)
        return (adj, e_drop, a_drop, e_backup, None, "uncontested", False, [], tu_bonus, tu_synergies)

    # Helper to construct a HeroHeadToHead record cleanly
    def _build_h2h_record(
        hid: int,
        e_players: Sequence[PlayerHeroProfile],
        m_allies: Sequence[PlayerHeroProfile],
        adj_val: float,
        e_drop: float,
        a_drop: float,
        e_bk: Optional[str],
        a_bk: Optional[str],
        verdict: str,
        v_label: str,
        reason: str,
        final_ban_rank: Optional[int] = None,
    ) -> HeroHeadToHead:
        primary_e = e_players[0]
        primary_a = m_allies[0]
        e_score = _team_hero_score(e_players)
        a_score = _team_hero_score(m_allies)
        impact_diff = round(e_score - a_score, 1)
        raw_rank = raw_rank_by_hero[hid]
        return HeroHeadToHead(
            hero_id=hid,
            hero_name=primary_e.hero_name,
            icon_url=primary_e.icon_url,
            roles=primary_e.roles,
            ally_players=tuple(m_allies),
            enemy_players=tuple(e_players),
            ally_score=a_score,
            enemy_score=e_score,
            adjusted_score=adj_val,
            impact_diff=impact_diff,
            season_pr_diff_pp=_diff_pr_pp(primary_e.season_play_rate, primary_a.season_play_rate),
            season_wr_diff_pp=_diff_int(primary_e.season_winrate, primary_a.season_winrate),
            recent_pr_diff_pp=_diff_pr_pp(
                primary_e.recent_play_rate if primary_e.has_recent_data else None,
                primary_a.recent_play_rate if primary_a.has_recent_data else None,
            ),
            recent_wr_diff_pp=_diff_int(primary_e.recent_winrate, primary_a.recent_winrate),
            effective_pr_diff_pp=_diff_pr_pp(primary_e.effective_play_rate, primary_a.effective_play_rate),
            effective_wr_diff_pp=_diff_int(primary_e.effective_winrate, primary_a.effective_winrate),
            season_games_diff=primary_e.season_games - primary_a.season_games,
            raw_enemy_rank=raw_rank,
            final_ban_rank=final_ban_rank,
            verdict=verdict,
            verdict_label=v_label,
            reason=reason,
            enemy_dropoff=e_drop,
            ally_dropoff=a_drop,
            enemy_backup_name=e_bk,
            ally_backup_name=a_bk,
        )

    # Step 1: Record baseline Head-to-Head conflicts (evaluated at B=∅ first, updated as sequential bans lock in)
    base_allowed_h2h = _allowed_h2h_heroes_by_ally(set())
    h2h_by_hero: Dict[int, HeroHeadToHead] = {}
    for hid, _raw_val, _e_drop0, _e_bk0, e_players in raw_candidates:
        adj0, e_drop, a_drop, e_bk, a_bk, verdict, _avoid, m_allies, _tu_b0, _tu_s0 = _eval_marginal(
            hid, set(), base_enemy_val, base_enemy_assign, base_ally_val, base_ally_assign, base_enemy_best, base_allowed_h2h
        )
        if not m_allies:
            continue
        primary_e = e_players[0]
        primary_a = m_allies[0]
        e_score = _team_hero_score(e_players)
        a_score = _team_hero_score(m_allies)
        impact_diff = round(e_score - a_score, 1)

        if verdict == "avoid":
            v_label = "AVOID BAN · ALLY FAVORED"
            reason = f"{primary_a.member.name} outperforms {primary_e.member.name} (Ally +{abs(round(impact_diff))}, Ally drop -{round(a_drop)})"
        elif verdict == "ban_ally_flex":
            v_label = "BAN · ALLY HAS BACKUP"
            bk_txt = f" to {a_bk}" if a_bk else ""
            reason = f"{primary_a.member.name} pivots{bk_txt} (-{round(a_drop)}) while {primary_e.member.name} drops -{round(e_drop)}"
        elif verdict == "ban_enemy_diff":
            v_label = "STILL BAN · ENEMY DIFF"
            reason = f"{primary_e.member.name} outclasses {primary_a.member.name} (Enemy +{round(impact_diff)}, drop -{round(e_drop)})"
        else:
            v_label = "CONTESTED · REDUCED PRIORITY"
            reason = f"Close matchup ({primary_e.member.name} vs {primary_a.member.name}, Enemy drop -{round(e_drop)} vs Ally -{round(a_drop)})"

        h2h_by_hero[hid] = _build_h2h_record(
            hid, e_players, m_allies, adj0, e_drop, a_drop, e_bk, a_bk, verdict, v_label, reason
        )

    # Step 2: Sequential greedy optimal selection across Ban #1..#(max_primary + max_backup).
    # Ban #1 is evaluated on an empty ban set; Ban #2 and alternative backups (#3..#4) are evaluated
    # conditioned on prior locked primary bans up to slot (max_primary_bans - 1) so:
    # - Ban #2 never strips a flexible teammate's last remaining hero after Ban #1, and
    # - Backup #3/#4 represent true alternatives to Ban #2 with naturally monotonic equity scores.
    total_slots = max_primary_bans + max_backup_bans
    avoided_hover_list: List[Tuple[int, str, Tuple[str, ...]]] = []
    if hover_mode == "avoid" and normalized_hovers:
        remaining_ids = []
        for item in raw_candidates:
            cid = item[0]
            if cid in normalized_hovers:
                avoided_hover_list.append((cid, item[4][0].hero_name, normalized_hovers[cid]))
            else:
                remaining_ids.append(cid)
    else:
        remaining_ids = [item[0] for item in raw_candidates]
    locked_context_bans: Set[int] = set()
    recommendations: List[BanRecommendation] = []

    for slot_idx in range(1, total_slots + 1):
        active_bans = set(locked_context_bans)
        cur_e_val, cur_e_assign, _ = _optimal_team_assignment(enemy_keys, enemy_pools, enemy_fallbacks, active_bans)
        cur_a_val, cur_a_assign, _ = _optimal_team_assignment(ally_keys, ally_pools, ally_fallbacks, active_bans)
        cur_e_best = _best_unbanned_enemy_ratings(active_bans)
        cur_allowed_h2h = base_allowed_h2h if not active_bans else _allowed_h2h_heroes_by_ally(active_bans)

        scored_round: List[Tuple[float, int, float, int, float, float, Optional[str], Optional[str], str, List[PlayerHeroProfile], float, Tuple[TeamUpSynergy, ...]]] = []
        for hid in remaining_ids:
            adj, e_drop, a_drop, e_bk, a_bk, verdict, is_avoid, m_allies, tu_bonus, tu_syns = _eval_marginal(
                hid, active_bans, cur_e_val, cur_e_assign, cur_a_val, cur_a_assign, cur_e_best, cur_allowed_h2h
            )
            # If banning a second hero would now strip an ally's last backup, record/update its H2H verdict to avoid!
            if is_avoid:
                if active_bans and m_allies:
                    if hid in h2h_by_hero:
                        prev_h = h2h_by_hero[hid]
                        if prev_h.final_ban_rank is None:
                            h2h_by_hero[hid] = HeroHeadToHead(
                                **{
                                    **prev_h.__dict__,
                                    "adjusted_score": adj,
                                    "ally_dropoff": a_drop,
                                    "ally_backup_name": a_bk,
                                    "verdict": "avoid",
                                    "verdict_label": "AVOID BAN · PROTECT BACKUP",
                                    "reason": f"After Ban #1, banning {prev_h.hero_name} would leave {prev_h.primary_ally.member.name} without a backup (-{round(a_drop)})",
                                }
                            )
                    else:
                        e_players = enemy_by_hero[hid]
                        h2h_by_hero[hid] = _build_h2h_record(
                            hid,
                            e_players,
                            m_allies,
                            adj,
                            e_drop,
                            a_drop,
                            e_bk,
                            a_bk,
                            "avoid",
                            "AVOID BAN · PROTECT BACKUP",
                            f"After Ban #1, banning {e_players[0].hero_name} would leave {m_allies[0].member.name} without a backup (-{round(a_drop)})",
                        )
                continue
            if adj < MIN_CANDIDATE_SCORE:
                continue
            uncontested_tiebreak = 1 if not m_allies else 0
            e_score = _team_hero_score(enemy_by_hero[hid])
            scored_round.append((adj, uncontested_tiebreak, e_score, hid, e_drop, a_drop, e_bk, a_bk, verdict, m_allies, tu_bonus, tu_syns))

        if not scored_round:
            break

        scored_round.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
        adj, _ut, e_score, best_hid, e_drop, a_drop, e_bk, a_bk, verdict, m_allies, tu_bonus, tu_syns = scored_round[0]
        remaining_ids.remove(best_hid)
        if slot_idx < max_primary_bans:
            locked_context_bans.add(best_hid)

        e_players = enemy_by_hero[best_hid]
        primary_e = e_players[0]
        raw_rank = raw_rank_by_hero[best_hid]
        promoted = slot_idx < raw_rank

        updated_h2h: Optional[HeroHeadToHead] = None
        if best_hid in h2h_by_hero or m_allies:
            if verdict == "ban_ally_flex":
                v_label = f"BAN #{slot_idx} · ALLY FLEX" if slot_idx <= max_primary_bans else f"BACKUP #{slot_idx} · ALLY FLEX"
            elif verdict == "ban_enemy_diff":
                v_label = f"BAN #{slot_idx} · ENEMY DIFF" if slot_idx <= max_primary_bans else f"BACKUP #{slot_idx} · ALLY OVERLAP"
            else:
                v_label = f"CONTESTED · BAN #{slot_idx}" if slot_idx <= max_primary_bans else f"CONTESTED · DEMOTED #{slot_idx}"
            if best_hid in h2h_by_hero:
                prev_h = h2h_by_hero[best_hid]
                updated_h2h = HeroHeadToHead(
                    **{
                        **prev_h.__dict__,
                        "adjusted_score": adj,
                        "final_ban_rank": slot_idx,
                        "verdict": verdict,
                        "verdict_label": v_label,
                        "enemy_dropoff": e_drop,
                        "ally_dropoff": a_drop,
                        "enemy_backup_name": e_bk,
                        "ally_backup_name": a_bk,
                    }
                )
            else:
                primary_a = m_allies[0]
                a_score = _team_hero_score(m_allies)
                impact_diff = round(e_score - a_score, 1)
                reason = f"{primary_e.member.name} vs {primary_a.member.name} (Enemy {impact_diff:+.0f}, drop -{round(e_drop)})"
                updated_h2h = _build_h2h_record(
                    best_hid, e_players, m_allies, adj, e_drop, a_drop, e_bk, a_bk, verdict, v_label, reason, final_ban_rank=slot_idx
                )
            h2h_by_hero[best_hid] = updated_h2h

        if updated_h2h is not None:
            if verdict == "ban_ally_flex":
                status_tag = "ALLY FLEX"
                bk_txt = f" → {a_bk}" if a_bk else ""
                note = f"{updated_h2h.primary_ally.member.name} pivots{bk_txt} (-{round(a_drop)}) · Enemy drop -{round(e_drop)}"
            elif verdict == "contested":
                status_tag = "CONTESTED"
                note = f"Contested vs {updated_h2h.primary_ally.member.name} (Enemy -{round(e_drop)} vs Ally -{round(a_drop)})"
            else:
                status_tag = "ENEMY DIFF"
                drop_part = f" · Enemy drop -{round(e_drop)}" if round(e_drop) > 0 else ""
                note = f"Enemy +{round(updated_h2h.impact_diff)} vs {updated_h2h.primary_ally.member.name}{drop_part}"
        elif promoted:
            status_tag = f"↑ PROMOTED #{raw_rank}"
            bk_part = f" · Enemy drops -{round(e_drop)} ({e_bk})" if (e_drop >= 8.0 and e_bk) else ""
            note = f"Promoted from #{raw_rank} after ally conflict{bk_part}"
        else:
            status_tag = "UNCONTESTED"
            if e_drop >= 10.0 and e_bk:
                note = f"Enemy drops -{round(e_drop)} to {e_bk}"
            elif tu_syns:
                top_tu = tu_syns[0]
                note = f"Breaks {top_tu.ability_name} ({top_tu.receiver_hero_name} + {top_tu.partner_hero_name})"
            else:
                note = "High-equity enemy carry pick"

        hover_allies = normalized_hovers.get(best_hid, ())
        is_hover_warn = hover_mode == "warn" and len(hover_allies) > 0

        recommendations.append(
            BanRecommendation(
                hero_id=best_hid,
                hero_name=primary_e.hero_name,
                icon_url=primary_e.icon_url,
                roles=primary_e.roles,
                enemy_players=tuple(e_players),
                enemy_score=e_score,
                adjusted_score=adj,
                raw_rank=raw_rank,
                final_rank=slot_idx,
                promoted=promoted,
                head_to_head=updated_h2h,
                status_tag=status_tag,
                adjustment_note=note,
                enemy_dropoff=e_drop,
                ally_dropoff=a_drop,
                enemy_backup_name=e_bk,
                ally_backup_name=a_bk,
                teamup_synergies=tu_syns,
                teamup_bonus=tu_bonus,
                hovered_by_allies=hover_allies,
                hover_warning=is_hover_warn,
            )
        )

    primary_bans = tuple(recommendations[:max_primary_bans])
    backup_bans = tuple(recommendations[max_primary_bans : max_primary_bans + max_backup_bans])
    ordered_h2hs = tuple(sorted(h2h_by_hero.values(), key=lambda h: (h.raw_enemy_rank, -h.enemy_score)))

    # Step 3: Counter Picks Alternative Ban Line
    raw_counter_bans = _compute_counter_bans(
        ally_keys=ally_keys,
        enemy_keys=enemy_keys,
        ally_pools=ally_pools,
        enemy_pools=enemy_pools,
        ally_by_hero=ally_by_hero,
        ally_fallbacks=ally_fallbacks,
        enemy_fallbacks=enemy_fallbacks,
        base_ally_val=base_ally_val,
        base_enemy_val=base_enemy_val,
        base_ally_assign=base_ally_assign,
        max_counter_bans=max_counter_bans + (len(normalized_hovers) if hover_mode == "avoid" else 0),
        counter_matchups=active_counters,
        weights=weights,
        allowed_enemy_hero_ids=allowed_enemy_ban_ids,
    )
    filtered_counters: List[CounterPickBan] = []
    for cban in raw_counter_bans:
        cid = canonical_ban_hero_id(cban.hero_id)
        if hover_mode == "avoid" and cid in normalized_hovers:
            continue
        c_allies = normalized_hovers.get(cid, ())
        c_warn = hover_mode == "warn" and len(c_allies) > 0
        if c_warn:
            cban = CounterPickBan(
                **{
                    **cban.__dict__,
                    "hovered_by_allies": c_allies,
                    "hover_warning": True,
                }
            )
        filtered_counters.append(cban)
        if len(filtered_counters) >= max_counter_bans:
            break

    return BanAnalysis(
        primary_bans=primary_bans,
        backup_bans=backup_bans,
        head_to_heads=ordered_h2hs,
        has_recent_data=players_with_recent > 0,
        players_with_recent=players_with_recent,
        total_tracked_players=len(trackable),
        counter_bans=tuple(filtered_counters),
        avoided_hover_heroes=tuple(avoided_hover_list),
    )
