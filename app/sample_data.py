"""Realistic 6v6 sample live-match state showcasing nuanced draft bans, flexibility & counter picks."""

from __future__ import annotations

import time
from typing import Any, Dict, List

from .constants import build_rank_info
from .models import (
    PlayerProfileExtras,
    parse_live_game,
    parse_player_summary,
    parse_recent_matches,
)
from .poller import AppState
from .scoreboard import CurrentHeroPick


def _ordered_matches(seq: List[tuple[int, bool]]) -> Dict[str, Any]:
    """Build a newest-first /player/matches/cached payload from [(hero_id, is_win), ...]."""
    return {
        "matches": [
            {
                "hero_id": hid,
                "is_win": is_win,
                "game_mode_id": 2,
                "winner_camp": 0 if is_win else 1,
            }
            for hid, is_win in seq
        ]
    }


def _profile(
    uid: str,
    level: int,
    score: float,
    season_label: str,
    ts: float,
    account_level: int = 50,
) -> PlayerProfileExtras:
    return PlayerProfileExtras(
        uid=uid,
        peak_rank_info=build_rank_info(level, score),
        peak_rank_score=score,
        peak_season_label=season_label,
        level=account_level,
        fetched_at=ts,
    )


def build_sample_state(now: float | None = None) -> AppState:
    """Return a rich 6v6 Competitive sample AppState with peak ranks, streaks, bans, H2H & counter picks."""
    ts = time.time() if now is None else now
    start_ts = int(ts) - 55

    live_raw: Dict[str, Any] = {
        "start_time": start_ts,
        "team_avg_rank": {"0": 4848, "1": 4822},
        "players": {
            # Your Team (side 0) — 2 Vanguards, 2 Duelists, 2 Strategists
            "1001": {
                "uid": "1001",
                "name": "You (Sample)",
                "side": 0,
                "rank": {"level": 19, "score": 4885},
                "qp": {"score": 4720},
                "wins": 29,
                "losses": 11,
                "games": 40,
                "team_id": "501",
                "top_heroes": [
                    {"hero_id": 1024, "wins": 20, "losses": 5},  # Hela: 63% PR, 80% WR (Avoided vs EnemyHela)
                    {"hero_id": 1034, "wins": 9, "losses": 3},   # Iron Man (Flyer — countered by Enemy hitscan!)
                    {"hero_id": 1041, "wins": 2, "losses": 3},   # Winter Soldier
                ],
                "proficiency": [
                    {"hero_id": 1024, "level": 28, "points": 900},  # Lord Hela
                    {"hero_id": 1034, "level": 12, "points": 320},  # Normal Iron Man
                    {"hero_id": 1041, "level": 8, "points": 140},   # Normal Winter Soldier
                ],
            },
            "1002": {
                "uid": "1002",
                "name": "AllyDiveDPS",
                "side": 0,
                "rank": {"level": 19, "score": 4860},
                "wins": 25,
                "losses": 15,
                "games": 40,
                "team_id": "501",
                "top_heroes": [
                    {"hero_id": 1048, "wins": 16, "losses": 7},  # Psylocke (Dive — countered by Enemy Namor!)
                    {"hero_id": 1036, "wins": 4, "losses": 5},   # Spider-Man (44% WR off-pick vs Enemy OTP)
                    {"hero_id": 1029, "wins": 5, "losses": 3},   # Magik
                ],
                "proficiency": [
                    {"hero_id": 1048, "level": 24, "points": 720},
                    {"hero_id": 1036, "level": 14, "points": 310},
                    {"hero_id": 1029, "level": 11, "points": 210},
                ],
            },
            "1003": {
                "uid": "1003",
                "name": "GrootMain",
                "side": 0,
                "rank": {"level": 19, "score": 4840},
                "wins": 24,
                "losses": 14,
                "games": 38,
                "top_heroes": [
                    {"hero_id": 1027, "wins": 17, "losses": 7},  # Groot (countered by Enemy Punisher!)
                    {"hero_id": 1018, "wins": 7, "losses": 7},   # Doctor Strange
                ],
                "proficiency": [
                    {"hero_id": 1027, "level": 31, "points": 980},
                    {"hero_id": 1018, "level": 16, "points": 410},
                ],
            },
            "1004": {
                "uid": "1004",
                "name": "OffTankFlex",
                "side": 0,
                "rank": {"level": 18, "score": 4790},
                "wins": 18,
                "losses": 17,
                "games": 35,
                "top_heroes": [
                    {"hero_id": 1053, "wins": 11, "losses": 9},  # Emma Frost
                    {"hero_id": 1035, "wins": 7, "losses": 8},   # Venom
                ],
                "proficiency": [
                    {"hero_id": 1053, "level": 18, "points": 490},
                    {"hero_id": 1035, "level": 15, "points": 360},
                ],
            },
            "1005": {
                "uid": "1005",
                "name": "FlexSupport",
                "side": 0,
                "rank": {"level": 19, "score": 4870},
                "wins": 26,
                "losses": 14,
                "games": 40,
                "top_heroes": [
                    # High rating on BOTH Luna Snow AND Invisible Woman (flexible!)
                    {"hero_id": 1031, "wins": 14, "losses": 6},  # Luna Snow
                    {"hero_id": 1050, "wins": 12, "losses": 6},  # Invisible Woman
                ],
                "proficiency": [
                    {"hero_id": 1031, "level": 27, "points": 840},
                    {"hero_id": 1050, "level": 23, "points": 690},
                ],
            },
            "1006": {
                "uid": "1006",
                "name": "LokiMain",
                "side": 0,
                "rank": {"level": 19, "score": 4840},
                "wins": 22,
                "losses": 14,
                "games": 36,
                "top_heroes": [
                    {"hero_id": 1016, "wins": 18, "losses": 8},  # Loki
                    {"hero_id": 1025, "wins": 4, "losses": 6},   # Cloak & Dagger
                ],
                "proficiency": [
                    {"hero_id": 1016, "level": 25, "points": 780},
                    {"hero_id": 1025, "level": 12, "points": 260},
                ],
            },
            # Enemy Team (side 1) — 2 Vanguards, 2 Duelists, 2 Strategists
            "2001": {
                "uid": "2001",
                "name": "ApexDiver",
                "side": 1,
                "rank": {"level": 20, "score": 4925},
                "wins": 33,
                "losses": 7,
                "games": 40,
                "team_id": "801",
                "top_heroes": [
                    # One Above All peak, 83% Comp WR across Spider-Man / Black Panther / Magik
                    {"hero_id": 1036, "wins": 15, "losses": 3},  # Spider-Man (83% WR)
                    {"hero_id": 1026, "wins": 10, "losses": 2},  # Black Panther (83% WR)
                    {"hero_id": 1029, "wins": 8, "losses": 2},   # Magik (80% WR)
                ],
                "proficiency": [
                    {"hero_id": 1036, "level": 34, "points": 1200},  # Lord Spider-Man
                    {"hero_id": 1026, "level": 22, "points": 610},   # Lord Black Panther
                    {"hero_id": 1029, "level": 14, "points": 400},   # Normal Magik
                ],
            },
            "2002": {
                "uid": "2002",
                "name": "MagnetoGod",
                "side": 1,
                "rank": {"level": 19, "score": 4845},
                "wins": 25,
                "losses": 11,
                "games": 36,
                "team_id": "801",
                "top_heroes": [
                    {"hero_id": 1037, "wins": 18, "losses": 6},  # Magneto (67% PR, 75% WR)
                    {"hero_id": 1011, "wins": 5, "losses": 3},   # Hulk
                    {"hero_id": 1018, "wins": 2, "losses": 2},   # Doctor Strange
                ],
                "proficiency": [
                    {"hero_id": 1037, "level": 26, "points": 850},  # Lord Magneto
                    {"hero_id": 1011, "level": 11, "points": 280},  # Normal Hulk
                    {"hero_id": 1018, "level": 9, "points": 190},   # Normal Strange
                ],
            },
            "2003": {
                "uid": "2003",
                "name": "CounterDPS",
                "side": 1,
                "rank": {"level": 19, "score": 4830},
                "wins": 24,
                "losses": 16,
                "games": 40,
                "top_heroes": [
                    {"hero_id": 1045, "wins": 11, "losses": 5},  # Namor (Anti-dive counter!)
                    {"hero_id": 1014, "wins": 9, "losses": 4},   # The Punisher (Counters Groot + Iron Man!)
                    {"hero_id": 1024, "wins": 4, "losses": 7},   # Hela (weaker than Ally Hela)
                ],
                "proficiency": [
                    {"hero_id": 1045, "level": 21, "points": 630},
                    {"hero_id": 1014, "level": 17, "points": 440},
                    {"hero_id": 1024, "level": 9, "points": 180},
                ],
            },
            "2004": {
                "uid": "2004",
                "name": "EnemyLunaOTP",
                "side": 1,
                "rank": {"level": 19, "score": 4835},
                "wins": 24,
                "losses": 16,
                "games": 40,
                "top_heroes": [
                    # Huge dropoff: great Luna Snow, weak Mantis!
                    {"hero_id": 1031, "wins": 21, "losses": 8},  # Luna Snow (73% PR, 72% WR)
                    {"hero_id": 1020, "wins": 3, "losses": 8},   # Mantis (27% WR)
                ],
                "proficiency": [
                    {"hero_id": 1031, "level": 29, "points": 960},  # Lord Luna Snow
                    {"hero_id": 1020, "level": 8, "points": 150},   # Normal Mantis
                ],
            },
            "2005": {
                "uid": "2005",
                "name": "EnemySueFlex",
                "side": 1,
                "rank": {"level": 19, "score": 4815},
                "wins": 20,
                "losses": 16,
                "games": 36,
                "top_heroes": [
                    # Smaller dropoff: Invisible Woman + solid Cloak & Dagger backup
                    {"hero_id": 1050, "wins": 12, "losses": 7},  # Invisible Woman
                    {"hero_id": 1025, "wins": 8, "losses": 9},   # Cloak & Dagger
                ],
                "proficiency": [
                    {"hero_id": 1050, "level": 19, "points": 540},
                    {"hero_id": 1025, "level": 14, "points": 320},
                ],
            },
            "2006": {
                "uid": None,
                "name": None,
                "side": 1,
                "rank": {"level": 18, "score": 4730},
                "wins": 2,
                "losses": 1,
                "games": 3,
                "proficiency": [
                    {"hero_id": 1051, "level": 36, "points": 820},  # The Thing
                    {"hero_id": 1027, "level": 24, "points": 410},  # Groot
                ],
            },
        },
    }

    live = parse_live_game(live_raw, current_uid="1001", fetched_at=ts)
    player = parse_player_summary(
        {
            "uid": "1001",
            "name": "You (Sample)",
            "level": 68,
            "icon": "30000001",
            "status": {
                "state": 6,
                "game_play_mode_id": 200,
                "team_member_count": 2,
                "max_member": 6,
                "start_time": start_ts,
            },
        },
        fallback_uid="1001",
    )

    recent_by_uid = {
        "1001": parse_recent_matches(
            _ordered_matches([
                (1024, True), (1034, True), (1024, True), (1024, True),
                (1024, False), (1034, True), (1024, True), (1034, True), (1024, False), (1024, True),
            ]),
            "1001",
            ts,
        ),
        "1002": parse_recent_matches(
            _ordered_matches([
                (1036, False), (1036, False), (1048, True), (1048, True),
                (1048, True), (1048, False), (1048, True), (1036, True), (1048, True), (1029, True),
            ]),
            "1002",
            ts,
        ),
        "1003": parse_recent_matches(
            _ordered_matches([
                (1027, True), (1027, True), (1018, False), (1027, True),
                (1027, True), (1018, False), (1027, True), (1018, True),
            ]),
            "1003",
            ts,
        ),
        "1004": parse_recent_matches(
            _ordered_matches([
                (1053, False), (1035, False), (1053, False), (1053, True),
                (1053, True), (1035, True), (1053, False), (1035, True),
            ]),
            "1004",
            ts,
        ),
        "1005": parse_recent_matches(
            _ordered_matches([
                (1031, True), (1050, True), (1031, False), (1050, True),
                (1031, True), (1050, True), (1031, True), (1050, False), (1031, True), (1050, True),
            ]),
            "1005",
            ts,
        ),
        "1006": parse_recent_matches(
            _ordered_matches([
                (1016, True), (1016, True), (1016, True), (1016, False),
                (1016, True), (1025, False), (1016, True), (1025, False),
            ]),
            "1006",
            ts,
        ),
        "2001": parse_recent_matches(
            _ordered_matches([
                (1036, True), (1026, True), (1036, True), (1029, True), (1036, True),
                (1026, False), (1036, True), (1029, True), (1026, True), (1036, True),
            ]),
            "2001",
            ts,
        ),
        "2002": parse_recent_matches(
            _ordered_matches([
                (1037, True), (1037, True), (1037, True), (1037, False),
                (1037, True), (1011, True), (1037, True), (1037, False), (1011, False), (1037, True),
            ]),
            "2002",
            ts,
        ),
        "2003": parse_recent_matches(
            _ordered_matches([
                (1045, True), (1014, True), (1045, False), (1014, True),
                (1045, True), (1014, True), (1045, True), (1024, False), (1045, True), (1014, False),
            ]),
            "2003",
            ts,
        ),
        "2004": parse_recent_matches(
            _ordered_matches([
                (1031, True), (1031, True), (1020, False), (1031, True),
                (1031, True), (1020, False), (1031, True), (1031, False), (1031, True), (1031, True),
            ]),
            "2004",
            ts,
        ),
        "2005": parse_recent_matches(
            _ordered_matches([
                (1050, False), (1025, True), (1050, True), (1050, True),
                (1025, False), (1050, True), (1025, True), (1050, False), (1025, True), (1050, True),
            ]),
            "2005",
            ts,
        ),
    }

    profiles_by_uid = {
        "1001": _profile("1001", 22, 5210.0, "S10.5", ts, account_level=68),  # Eternity
        "1002": _profile("1002", 21, 5045.0, "S11", ts, account_level=54),    # Celestial 1
        "1003": _profile("1003", 20, 4960.0, "S10", ts, account_level=72),    # Celestial 2
        "1004": _profile("1004", 19, 4880.0, "S9.5", ts, account_level=45),   # Celestial 3
        "1005": _profile("1005", 22, 5140.0, "S11", ts, account_level=81),    # Eternity
        "1006": _profile("1006", 20, 4920.0, "S10.5", ts, account_level=63),  # Celestial 2
        "2001": _profile("2001", 23, 5420.0, "S10.5", ts, account_level=94),  # One Above All
        "2002": _profile("2002", 22, 5180.0, "S11", ts, account_level=77),    # Eternity
        "2003": _profile("2003", 21, 5055.0, "S10", ts, account_level=58),    # Celestial 1
        "2004": _profile("2004", 21, 5075.0, "S11", ts, account_level=66),    # Celestial 1
        "2005": _profile("2005", 19, 4860.0, "S9", ts, account_level=49),     # Celestial 3
    }

    return AppState(
        game_running=True,
        auto_detect=True,
        uid="1001",
        uid_source="sample",
        player=player,
        live_game=live,
        live_is_stale=False,
        phase="in_game",
        status_message="Sample Preview · In game (Competitive)",
        banner_kind=None,
        banner_message=None,
        last_updated=ts,
        recent_by_uid=recent_by_uid,
        profiles_by_uid=profiles_by_uid,
        recent_status="ready",
        recent_loaded_count=len(recent_by_uid),
        recent_target_count=11,
    )


def build_sample_current_picks(now: float | None = None) -> Dict[str, CurrentHeroPick]:
    """Return realistic sample currently-played heroes for Sample UI preview."""
    ts = time.time() if now is None else now
    return {
        # Your Team (all 6 detected via Tab)
        "1001": CurrentHeroPick(hero_id=1024, source="auto", updated_at=ts, is_lord=True, confidence=0.95),
        "1002": CurrentHeroPick(hero_id=1048, source="auto", updated_at=ts, is_lord=False, confidence=0.94),
        "1003": CurrentHeroPick(hero_id=1027, source="auto", updated_at=ts, is_lord=False, confidence=0.96),
        "1004": CurrentHeroPick(hero_id=1053, source="auto", updated_at=ts, is_lord=False, confidence=0.92),
        "1005": CurrentHeroPick(hero_id=1031, source="auto", updated_at=ts, is_lord=False, confidence=0.93),
        "1006": CurrentHeroPick(hero_id=1016, source="auto", updated_at=ts, is_lord=False, confidence=0.95),
        # Enemy Team (5 detected, 1 hidden player left undetected)
        "2001": CurrentHeroPick(hero_id=1036, source="auto", updated_at=ts, is_lord=True, confidence=0.91),
        "2002": CurrentHeroPick(hero_id=1037, source="auto", updated_at=ts, is_lord=True, confidence=0.92),
        "2003": CurrentHeroPick(hero_id=1014, source="auto", updated_at=ts, is_lord=False, confidence=0.95),
        "2004": CurrentHeroPick(hero_id=1031, source="auto", updated_at=ts, is_lord=True, confidence=0.90),
        "2005": CurrentHeroPick(hero_id=1050, source="auto", updated_at=ts, is_lord=False, confidence=0.94),
    }


def build_sample_teammate_hovers(now: float | None = None) -> Dict[str, CurrentHeroPick]:
    """Return realistic sample Pick/Ban teammate hovers (showcasing Ban #1 & #4 hover warnings/avoidance)."""
    ts = time.time() if now is None else now
    return {
        "1002": CurrentHeroPick(hero_id=1036, source="hover", updated_at=ts, is_lord=False, confidence=0.93),  # AllyDiveDPS hovering Spider-Man
        "1005": CurrentHeroPick(hero_id=1031, source="hover", updated_at=ts, is_lord=False, confidence=0.94),  # FlexSupport hovering Luna Snow
    }
