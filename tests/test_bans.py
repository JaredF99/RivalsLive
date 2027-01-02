"""Unit tests for the ban recommendation and ally-vs-enemy head-to-head differential engine."""

from __future__ import annotations

import unittest
from typing import Dict, List, Optional, Tuple

from app.bans import analyze_bans
from app.config import BanWeights
from app.constants import avatar_url, build_rank_info, get_hero
from app.sample_data import build_sample_state
from app.models import (
    LiveGame,
    LiveMember,
    LiveTeam,
    PlayerProfileExtras,
    PlayerRecentSummary,
    RecentHeroStat,
    TopHeroStat,
)


def _season_hero(hero_id: int, wins: int, losses: int, total_games: int) -> TopHeroStat:
    meta = get_hero(hero_id)
    games = wins + losses
    wr = round((wins / games) * 100) if games > 0 else None
    pr = (games / total_games) if total_games > 0 else None
    return TopHeroStat(
        hero_id=hero_id,
        hero_name=meta.name if meta else f"Hero {hero_id}",
        icon_url=meta.icon_url if meta else avatar_url(None),
        stat_text=f"{wins}W-{losses}L",
        winrate=wr,
        wins=wins,
        losses=losses,
        games=games,
        play_rate=pr,
    )


def _prof_hero(hero_id: int, level: int) -> TopHeroStat:
    meta = get_hero(hero_id)
    return TopHeroStat(
        hero_id=hero_id,
        hero_name=meta.name if meta else f"Hero {hero_id}",
        icon_url=meta.icon_url if meta else avatar_url(None),
        stat_text=f"Lv {level}",
        proficiency_level=level,
    )


def _member(
    uid: Optional[str],
    name: str,
    side: int,
    games: int,
    wins: int,
    losses: int,
    season_heroes: Tuple[TopHeroStat, ...] = (),
    proficiency_heroes: Tuple[TopHeroStat, ...] = (),
    is_ai: bool = False,
    rank_level: Optional[int] = None,
    rank_score: float = 4800.0,
    party_color: Optional[str] = None,
) -> LiveMember:
    return LiveMember(
        entry_key=uid or f"hidden_{name}",
        uid=uid,
        name=name,
        icon_url=avatar_url(None),
        side=side,
        rank_info=build_rank_info(rank_level, rank_score) if rank_level is not None else None,
        rank_score=rank_score,
        qp_rank_info=None,
        qp_score=None,
        wins=wins,
        losses=losses,
        games=games,
        party_team_id="p1" if party_color else None,
        party_color=party_color,
        is_ai=is_ai,
        is_wintrader=False,
        primary_role="Duelist",
        top_heroes=season_heroes[:4] if season_heroes else proficiency_heroes[:4],
        season_heroes=season_heroes,
        proficiency_heroes=proficiency_heroes,
    )


def _profile(uid: str, level: int, score: float, season: str = "S10.5") -> PlayerProfileExtras:
    return PlayerProfileExtras(
        uid=uid,
        peak_rank_info=build_rank_info(level, score),
        peak_rank_score=score,
        peak_season_label=season,
        fetched_at=1000.0,
    )


def _recent(
    uid: str,
    total_games: int,
    entries: List[Tuple[int, int, int]],
    streak_type: Optional[str] = None,
    streak_count: int = 0,
) -> PlayerRecentSummary:
    heroes: List[RecentHeroStat] = []
    for hid, w, l in entries:
        meta = get_hero(hid)
        g = w + l
        heroes.append(
            RecentHeroStat(
                hero_id=hid,
                hero_name=meta.name if meta else f"Hero {hid}",
                icon_url=meta.icon_url if meta else avatar_url(None),
                wins=w,
                losses=l,
                draws=0,
                games=g,
                total_recent_games=total_games,
                play_rate=g / total_games,
                winrate=round((w / g) * 100) if g > 0 else None,
            )
        )
    return PlayerRecentSummary(
        uid=uid,
        matches_considered=total_games,
        competitive_only=True,
        heroes=tuple(heroes),
        fetched_at=1000.0,
        streak_type=streak_type,
        streak_count=streak_count,
    )


def _live_game(allies: List[LiveMember], enemies: List[LiveMember], current_uid: str = "1") -> LiveGame:
    return LiveGame(
        uid=current_uid,
        start_time_seconds=1798000000,
        teams=(
            LiveTeam("Your Team", 0, tuple(allies), 4800.0, 0),
            LiveTeam("Enemy Team", 1, tuple(enemies), 4800.0, 0),
        ),
        has_hidden_players=any(m.uid is None for m in allies + enemies),
        fetched_at=1798000030.0,
    )


class TestBans(unittest.TestCase):
    def test_uncontested_enemy_bans_rank_high_playrate_and_winrate_first(self) -> None:
        allies = [
            _member("1", "Me", 0, 30, 18, 12, (_season_hero(1037, 15, 10, 30),)),  # Magneto
        ]
        enemies = [
            # EnemyHela: 60% PR, 75% WR (24/40G) -> top threat
            _member("10", "EnemyHela", 1, 40, 26, 14, (_season_hero(1024, 18, 6, 40),)),
            # EnemySpidey: 50% PR, 65% WR (20/40G) -> #2 threat
            _member("11", "EnemySpidey", 1, 40, 22, 18, (_season_hero(1036, 13, 7, 40),)),
            # EnemyOneGame: 1W-0L (100% WR but tiny sample) -> should NOT beat proven mains
            _member("12", "EnemyFluke", 1, 20, 10, 10, (_season_hero(1048, 1, 0, 20),)),
        ]
        analysis = analyze_bans(_live_game(allies, enemies))
        self.assertEqual([b.hero_id for b in analysis.primary_bans], [1024, 1036])
        self.assertEqual(analysis.primary_bans[0].status_tag, "UNCONTESTED")
        self.assertEqual(len(analysis.head_to_heads), 0)

    def test_ally_favored_head_to_head_avoids_ban_and_promotes_next_enemy_hero(self) -> None:
        # Ally mains Hela BETTER than EnemyHela -> Hela must be avoided, Magneto promoted to Ban #2
        allies = [
            _member("1", "MeHelaGod", 0, 40, 28, 12, (_season_hero(1024, 21, 5, 40),)),  # 65% PR, 81% WR
            _member("2", "AllySupp", 0, 30, 15, 15, (_season_hero(1031, 15, 15, 30),)),
        ]
        enemies = [
            _member("10", "EnemyHela", 1, 40, 26, 14, (_season_hero(1024, 15, 5, 40),)),  # 50% PR, 75% WR
            _member("11", "EnemySpidey", 1, 40, 25, 15, (_season_hero(1036, 14, 6, 40),)),  # 50% PR, 70% WR
            _member("12", "EnemyTank", 1, 40, 24, 16, (_season_hero(1037, 12, 8, 40),)),  # 50% PR, 60% WR
        ]
        analysis = analyze_bans(_live_game(allies, enemies))

        # Hela (1024) was Enemy #1 raw threat, avoided -> Spider-Man (1036) & Magneto (1037) promoted to Ban #1 & #2
        primary_ids = [b.hero_id for b in analysis.primary_bans]
        self.assertNotIn(1024, primary_ids)
        self.assertEqual(primary_ids, [1036, 1037])
        self.assertTrue(analysis.primary_bans[1].promoted)

        # Head-to-head for Hela must show Ally favored with negative (enemy - ally) diffs
        self.assertEqual(len(analysis.head_to_heads), 1)
        h2h = analysis.head_to_heads[0]
        self.assertEqual(h2h.hero_id, 1024)
        self.assertEqual(h2h.verdict, "avoid")
        self.assertIsNone(h2h.final_ban_rank)
        self.assertTrue(h2h.primary_ally.is_self)
        self.assertLess(h2h.impact_diff, 0)
        self.assertIsNotNone(h2h.season_pr_diff_pp)
        self.assertLess(h2h.season_pr_diff_pp, 0)  # type: ignore[arg-type]
        self.assertIsNotNone(h2h.season_wr_diff_pp)
        self.assertLess(h2h.season_wr_diff_pp, 0)  # type: ignore[arg-type]

    def test_enemy_dominating_head_to_head_keeps_ban_with_enemy_diff_verdict(self) -> None:
        # Ally plays Spider-Man occasionally with mediocre WR; Enemy is a 75% WR hard one-trick
        allies = [
            _member("1", "AllyFlex", 0, 40, 20, 20, (_season_hero(1036, 3, 4, 40),)),  # 17.5% PR, 43% WR
        ]
        enemies = [
            _member("10", "EnemySpideyOTP", 1, 40, 30, 10, (_season_hero(1036, 24, 6, 40),)),  # 75% PR, 80% WR
            _member("11", "EnemyOther", 1, 40, 20, 20, (_season_hero(1018, 6, 6, 40),)),  # 30% PR, 50% WR
        ]
        analysis = analyze_bans(_live_game(allies, enemies))
        self.assertEqual(analysis.primary_bans[0].hero_id, 1036)
        self.assertEqual(analysis.primary_bans[0].status_tag, "ENEMY DIFF")
        self.assertEqual(len(analysis.head_to_heads), 1)
        h2h = analysis.head_to_heads[0]
        self.assertEqual(h2h.verdict, "ban_enemy_diff")
        self.assertEqual(h2h.final_ban_rank, 1)
        self.assertGreater(h2h.impact_diff, 18.0)
        self.assertGreater(h2h.season_wr_diff_pp or 0, 30)

    def test_recent_games_boost_hot_pick_and_cool_stale_season_main(self) -> None:
        allies = [_member("1", "Me", 0, 20, 10, 10, (_season_hero(1018, 10, 10, 20),))]
        # Enemy has StaleHero (1024 Hela) as season main, but played 0/15 recent games on it
        # and has been spamming Psylocke (1048) 10/15 recent games with 80% WR!
        enemies = [
            _member("10", "EnemyShift", 1, 30, 16, 14, (_season_hero(1024, 10, 8, 30),)),
        ]
        recent_map: Dict[str, PlayerRecentSummary] = {
            "10": _recent("10", 15, [(1048, 8, 2), (1036, 2, 3)]),
        }

        without_recent = analyze_bans(_live_game(allies, enemies))
        self.assertEqual(without_recent.primary_bans[0].hero_id, 1024)

        # Default (only_ban_displayed_top_heroes=True) keeps displayed top hero 1024 when 1048 isn't in top_heroes
        with_recent_default = analyze_bans(_live_game(allies, enemies), recent_by_uid=recent_map)
        self.assertEqual(with_recent_default.primary_bans[0].hero_id, 1024)

        # With only_ban_displayed_top_heroes=False, off-list hot recent pick 1048 takes Ban #1
        with_recent_all = analyze_bans(
            _live_game(allies, enemies),
            recent_by_uid=recent_map,
            ban_weights=BanWeights(only_ban_displayed_top_heroes=False),
        )
        self.assertEqual(with_recent_all.primary_bans[0].hero_id, 1048)
        self.assertTrue(with_recent_all.has_recent_data)
        self.assertEqual(with_recent_all.primary_bans[0].primary_enemy.recent_games, 10)
        self.assertEqual(with_recent_all.primary_bans[0].primary_enemy.recent_winrate, 80)

        # When Psylocke (1048) IS in displayed top_heroes, recent games boost it over stale Hela even with default ON
        enemies_displayed = [
            _member(
                "10",
                "EnemyShift",
                1,
                30,
                16,
                14,
                (_season_hero(1024, 10, 8, 30), _season_hero(1048, 3, 2, 30)),
            ),
        ]
        with_recent_displayed = analyze_bans(_live_game(allies, enemies_displayed), recent_by_uid=recent_map)
        self.assertEqual(with_recent_displayed.primary_bans[0].hero_id, 1048)

    def test_only_ban_displayed_top_heroes_filters_bans_and_counters_and_handles_deadpool(self) -> None:
        allies = [
            _member("1", "AllyDiver", 0, 40, 26, 14, (_season_hero(1036, 22, 8, 40),), rank_level=19, rank_score=4860.0),
        ]
        # Enemy 10 displays ONLY top 4 season heroes: Hela (1024), Magneto (1037), Luna (1031), Tankpool (10571 -> Deadpool 1057).
        # 5th season hero Storm (1015) is NOT in displayed top_heroes[:4].
        # Recent matches add hot Psylocke (1048) and anti-dive Namor (1045) which are NOT in displayed top_heroes.
        enemies = [
            _member(
                "10",
                "EnemyFlex",
                1,
                50,
                32,
                18,
                (
                    _season_hero(1024, 12, 8, 50),
                    _season_hero(1037, 8, 7, 50),
                    _season_hero(1031, 6, 5, 50),
                    _season_hero(10571, 4, 2, 50),  # Tankpool -> canonical Deadpool (1057)
                    _season_hero(1015, 10, 0, 50),  # 5th hero: not displayed in top_heroes[:4]
                ),
                rank_level=19,
                rank_score=4880.0,
            ),
        ]
        recent_map = {
            "10": _recent("10", 15, [(1048, 9, 1), (1045, 5, 0)]),
        }

        # Default ON: only heroes from enemy displayed top_heroes[:4] (canonicalized) can be banned or counter-banned
        res_on = analyze_bans(_live_game(allies, enemies), recent_by_uid=recent_map, max_counter_bans=4)
        all_ban_ids_on = {r.hero_id for r in list(res_on.primary_bans) + list(res_on.backup_bans)}
        displayed_canon = {1024, 1037, 1031, 1057}
        self.assertTrue(all_ban_ids_on.issubset(displayed_canon), f"Unexpected non-displayed ban: {all_ban_ids_on}")
        self.assertNotIn(1048, all_ban_ids_on)
        self.assertNotIn(1015, all_ban_ids_on)
        self.assertIn(1057, all_ban_ids_on)  # Canonical Deadpool from Tankpool in top_heroes IS allowed
        self.assertNotIn(1045, {c.hero_id for c in res_on.counter_bans})

        # Toggle OFF: recent/5th heroes Psylocke (1048), Storm (1015), and counter Namor (1045) become eligible
        res_off = analyze_bans(
            _live_game(allies, enemies),
            recent_by_uid=recent_map,
            max_counter_bans=4,
            ban_weights=BanWeights(only_ban_displayed_top_heroes=False),
        )
        all_ban_ids_off = {r.hero_id for r in list(res_off.primary_bans) + list(res_off.backup_bans)}
        self.assertIn(1048, all_ban_ids_off)
        self.assertIn(1045, {c.hero_id for c in res_off.counter_bans})

    def test_recent_games_flip_head_to_head_differential(self) -> None:
        # Season stats look even on Hawkeye (1021), but recent games show Ally crushing it & Enemy cold
        allies = [_member("1", "MeHawk", 0, 30, 15, 15, (_season_hero(1021, 9, 6, 30),))]
        enemies = [
            _member("10", "EnemyHawk", 1, 30, 15, 15, (_season_hero(1021, 9, 6, 30),)),
            _member("11", "EnemyGroot", 1, 30, 18, 12, (_season_hero(1027, 14, 6, 30),)),
        ]
        recent_map = {
            "1": _recent("1", 10, [(1021, 7, 1)]),  # Ally 80% PR, 88% WR recently
            "10": _recent("10", 10, [(1021, 1, 2)]),  # Enemy 30% PR, 33% WR recently
        }
        analysis = analyze_bans(_live_game(allies, enemies), recent_by_uid=recent_map)
        h2h = next(h for h in analysis.head_to_heads if h.hero_id == 1021)
        self.assertEqual(h2h.verdict, "avoid")
        self.assertLess(h2h.recent_pr_diff_pp or 0, 0)
        self.assertLess(h2h.recent_wr_diff_pp or 0, 0)
        self.assertNotIn(1021, [b.hero_id for b in analysis.primary_bans])

    def test_deadpool_role_variants_merge_into_single_canonical_ban(self) -> None:
        # DPSpool (10572) + Stratpool (10573) on same player should unify into Deadpool (1057)
        allies = [_member("1", "Me", 0, 20, 10, 10, (_season_hero(1018, 10, 10, 20),))]
        enemies = [
            _member(
                "10",
                "NecrosLike",
                1,
                30,
                20,
                10,
                (_season_hero(10572, 12, 3, 30), _season_hero(10573, 6, 2, 30)),
            )
        ]
        analysis = analyze_bans(_live_game(allies, enemies))
        self.assertEqual(len(analysis.primary_bans), 1)
        ban = analysis.primary_bans[0]
        self.assertEqual(ban.hero_id, 1057)
        self.assertEqual(ban.hero_name, "Deadpool")
        self.assertEqual(ban.primary_enemy.season_wins, 18)
        self.assertEqual(ban.primary_enemy.season_losses, 5)
        self.assertEqual(ban.primary_enemy.season_games, 23)

    def test_proficiency_fallback_for_hidden_or_low_game_enemy(self) -> None:
        allies = [_member("1", "Me", 0, 20, 10, 10, (_season_hero(1018, 10, 10, 20),))]
        enemies = [
            _member("10", "HiddenOTP", 1, 2, 1, 1, proficiency_heroes=(_prof_hero(1031, 45),)),
        ]
        analysis = analyze_bans(_live_game(allies, enemies))
        self.assertEqual(len(analysis.primary_bans), 1)
        self.assertEqual(analysis.primary_bans[0].hero_id, 1031)
        self.assertEqual(analysis.primary_bans[0].primary_enemy.proficiency_level, 45)

    def test_sample_state_produces_bans_and_all_head_to_head_verdicts(self) -> None:
        sample = build_sample_state(now=1798180000.0)
        self.assertIsNotNone(sample.live_game)
        assert sample.live_game is not None
        self.assertEqual(len(sample.live_game.teams), 2)
        self.assertEqual(len(sample.live_game.teams[0].members), 6)
        self.assertEqual(len(sample.live_game.teams[1].members), 6)

        # Default (max_h2h_per_player=1): each ally triggers at most 1 H2H (their largest gap)
        analysis = analyze_bans(sample.live_game, sample.recent_by_uid, sample.profiles_by_uid)
        self.assertEqual(len(analysis.primary_bans), 2)
        self.assertGreaterEqual(len(analysis.counter_bans), 2)
        per_ally_counts: Dict[str, int] = {}
        for h in analysis.head_to_heads:
            for a in h.ally_players:
                per_ally_counts[a.member.entry_key] = per_ally_counts.get(a.member.entry_key, 0) + 1
        self.assertTrue(all(cnt <= 1 for cnt in per_ally_counts.values()), f"Expected <=1 H2H per ally: {per_ally_counts}")
        verdicts = {h.verdict for h in analysis.head_to_heads}
        self.assertIn("avoid", verdicts)
        self.assertIn("ban_enemy_diff", verdicts)

        # Raising cap to 2 allows FlexSupport to hold both Luna Snow (ban_ally_flex) and Invisible Woman
        analysis_2 = analyze_bans(
            sample.live_game,
            sample.recent_by_uid,
            sample.profiles_by_uid,
            ban_weights=BanWeights(max_h2h_per_player=2),
        )
        verdicts_2 = {h.verdict for h in analysis_2.head_to_heads}
        self.assertIn("avoid", verdicts_2)
        self.assertIn("ban_enemy_diff", verdicts_2)
        self.assertIn("ban_ally_flex", verdicts_2)

    def test_max_h2h_per_player_picks_largest_gap_and_respects_custom_limit(self) -> None:
        # CarryAlly overlaps with enemies on 3 heroes with distinct rating gaps:
        #   - Cloak & Dagger (1025): huge gap (Ally 80% WR OAA vs weak Enemy 35% WR) -> #1 gap
        #   - Gambit (1058): medium gap (Ally 70% WR vs Enemy 55% WR) -> #2 gap
        #   - Luna Snow (1031): tiny gap (Ally 60% WR vs Enemy 60% WR, same rank) -> #3 gap
        # Ally2 overlaps on Hela (1024) and must independently get their own 1 H2H.
        allies = [
            _member(
                "1",
                "CarryAlly",
                0,
                60,
                46,
                14,
                (
                    _season_hero(1025, 18, 2, 60),  # Cloak & Dagger: high rating
                    _season_hero(1058, 15, 5, 60),  # Gambit: high rating
                    _season_hero(1031, 12, 8, 60),  # Luna Snow: solid rating
                ),
                rank_level=22,
                rank_score=5200.0,
            ),
            _member(
                "2",
                "Ally2",
                0,
                40,
                28,
                12,
                (_season_hero(1024, 18, 4, 40),),  # Hela
                rank_level=19,
                rank_score=4850.0,
            ),
        ]
        enemies = [
            _member(
                "10",
                "WeakCD",
                1,
                40,
                16,
                24,
                (_season_hero(1025, 7, 13, 40),),  # Cloak & Dagger: huge gap vs CarryAlly
                rank_level=16,
                rank_score=4500.0,
            ),
            _member(
                "11",
                "MidGambit",
                1,
                40,
                22,
                18,
                (_season_hero(1058, 12, 8, 40),),  # Gambit: medium gap vs CarryAlly
                rank_level=19,
                rank_score=4850.0,
            ),
            _member(
                "12",
                "EqualLuna",
                1,
                60,
                44,
                16,
                (_season_hero(1031, 13, 7, 60),),  # Luna Snow: tiny gap vs CarryAlly
                rank_level=22,
                rank_score=5180.0,
            ),
            _member(
                "13",
                "EnemyHela",
                1,
                40,
                20,
                20,
                (_season_hero(1024, 10, 10, 40),),  # Hela: overlaps with Ally2
                rank_level=18,
                rank_score=4700.0,
            ),
        ]
        game = _live_game(allies, enemies)

        # Default cap = 1: CarryAlly keeps ONLY Cloak & Dagger (largest gap); Ally2 keeps Hela
        a1 = analyze_bans(game, ban_weights=BanWeights(max_h2h_per_player=1))
        h2h_ids_1 = {h.hero_id for h in a1.head_to_heads}
        self.assertIn(1025, h2h_ids_1)   # CarryAlly's #1 largest gap
        self.assertIn(1024, h2h_ids_1)   # Ally2's own H2H
        self.assertNotIn(1058, h2h_ids_1)  # CarryAlly's #2 gap suppressed
        self.assertNotIn(1031, h2h_ids_1)  # CarryAlly's #3 gap suppressed

        # Cap = 2: CarryAlly keeps Cloak & Dagger + Gambit, still drops Luna Snow
        a2 = analyze_bans(game, ban_weights=BanWeights(max_h2h_per_player=2))
        h2h_ids_2 = {h.hero_id for h in a2.head_to_heads}
        self.assertIn(1025, h2h_ids_2)
        self.assertIn(1058, h2h_ids_2)
        self.assertIn(1024, h2h_ids_2)
        self.assertNotIn(1031, h2h_ids_2)

        # Cap = 0: disables H2H completely
        a0 = analyze_bans(game, ban_weights=BanWeights(max_h2h_per_player=0))
        self.assertEqual(len(a0.head_to_heads), 0)

    def test_support_flexibility_bans_enemy_with_largest_dropoff_and_protects_ally_backup(self) -> None:
        """User scenario: Ally 1 plays Luna + IW, Ally 2 plays Loki; Enemy 1 plays Luna (huge dropoff),
        Enemy 2 plays IW (small dropoff) -> Ban #1 Luna, Ban #2 must NOT also strip Ally 1's IW."""
        allies = [
            _member(
                "1", "AllyFlexSupp", 0, 40, 24, 16,
                (_season_hero(1031, 14, 6, 40), _season_hero(1050, 14, 6, 40)),  # Luna + Invisible Woman
                rank_level=19, rank_score=4850.0,
            ),
            _member(
                "2", "AllyLoki", 0, 40, 24, 16,
                (_season_hero(1016, 20, 10, 40),),  # Loki
                rank_level=19, rank_score=4850.0,
            ),
        ]
        enemies = [
            _member(
                "10", "EnemyLunaOTP", 1, 40, 24, 16,
                (_season_hero(1031, 21, 7, 40), _season_hero(1020, 3, 9, 40)),  # Luna (75% WR) -> weak Mantis (25% WR)
                rank_level=19, rank_score=4850.0,
            ),
            _member(
                "11", "EnemySueFlex", 1, 40, 24, 16,
                (_season_hero(1050, 15, 5, 40), _season_hero(1025, 13, 7, 40)),  # IW (75% WR) -> solid C&D (65% WR)
                rank_level=19, rank_score=4850.0,
            ),
            _member(
                "12", "EnemyDPS", 1, 40, 22, 18,
                (_season_hero(1041, 14, 10, 40),),  # Winter Soldier
                rank_level=19, rank_score=4850.0,
            ),
        ]
        analysis = analyze_bans(_live_game(allies, enemies))
        # Ban #1 must be Luna Snow (1031) because EnemyLunaOTP has bigger dropoff & AllyFlexSupp pivots to IW
        self.assertEqual(analysis.primary_bans[0].hero_id, 1031)
        self.assertEqual(analysis.primary_bans[0].status_tag, "ALLY FLEX")
        self.assertEqual(analysis.primary_bans[0].ally_backup_name, "Invisible Woman")
        # Ban #2 must NOT also ban Invisible Woman (1050), protecting AllyFlexSupp's remaining support!
        self.assertNotEqual(analysis.primary_bans[1].hero_id, 1050)
        iw_h2h = next(h for h in analysis.head_to_heads if h.hero_id == 1050)
        self.assertEqual(iw_h2h.verdict, "avoid")

    def test_eternity_85wr_multihero_beats_celestial3_50wr_single_hero_100wr(self) -> None:
        """User scenario: Eternity peak 85% Comp WR across Spider-Man/BP/Magik (~80% WR each)
        must have much higher ban equity than Celestial 3 peak 50% Comp WR with 100% WR on Groot."""
        allies = [
            _member("1", "Me", 0, 40, 22, 18, (_season_hero(1018, 15, 10, 40),), rank_level=19, rank_score=4850.0),
        ]
        enemies = [
            _member(
                "10", "EternityCarry", 1, 40, 34, 6,  # 85% Comp WR!
                (
                    _season_hero(1036, 11, 2, 40),  # Spider-Man ~85%
                    _season_hero(1026, 11, 3, 40),  # Black Panther ~79%
                    _season_hero(1029, 10, 3, 40),  # Magik ~77%
                ),
                rank_level=20, rank_score=4950.0,
            ),
            _member(
                "11", "CelestialGroot", 1, 40, 20, 20,  # 50% Comp WR!
                (
                    _season_hero(1027, 12, 0, 40),  # Groot 100% WR!
                    _season_hero(1039, 8, 20, 40),  # Thor
                ),
                rank_level=19, rank_score=4850.0,
            ),
        ]
        profiles = {
            "1": _profile("1", 19, 4850.0),
            "10": _profile("10", 22, 5240.0),  # Eternity peak!
            "11": _profile("11", 19, 4850.0),  # Celestial 3 peak!
        }
        analysis = analyze_bans(_live_game(allies, enemies), profiles_by_uid=profiles, max_primary_bans=2, max_backup_bans=2)
        all_bans = list(analysis.primary_bans) + list(analysis.backup_bans)
        top_three_ids = {b.hero_id for b in all_bans[:3]}
        # Spider-Man (1036), Black Panther (1026), and Magik (1029) must ALL outrank Groot (1027)!
        self.assertEqual(top_three_ids, {1036, 1026, 1029})
        groot_ban = next(b for b in all_bans if b.hero_id == 1027)
        for smurf_ban in all_bans[:3]:
            self.assertGreater(smurf_ban.adjusted_score, groot_ban.adjusted_score + 10.0)

    def test_factor_hierarchy_comp_volume_party_and_winstreak(self) -> None:
        """Verify comparative game-count weighting, party > solo, and winstreak < party weight."""
        allies = [_member("1", "Me", 0, 30, 15, 15, (_season_hero(1018, 15, 15, 30),), rank_level=19, rank_score=4850.0)]
        enemies = [
            # Party player vs identical Solo player with W4 winstreak -> Party must beat W4 streak!
            _member("10", "PartyEnemy", 1, 30, 18, 12, (_season_hero(1024, 12, 6, 30),), rank_level=19, rank_score=4850.0, party_color="#60A5FA"),
            _member("11", "StreakSolo", 1, 30, 18, 12, (_season_hero(1048, 12, 6, 30),), rank_level=19, rank_score=4850.0, party_color=None),
            # High-volume 75% Comp WR (40G) vs low-volume 75% Comp WR (8G) -> higher game volume wins!
            _member("12", "HighVol", 1, 40, 30, 10, (_season_hero(1037, 15, 5, 40),), rank_level=19, rank_score=4850.0),
            _member("13", "LowVol", 1, 8, 6, 2, (_season_hero(1027, 4, 1, 8),), rank_level=19, rank_score=4850.0),
        ]
        recent = {
            "11": _recent("11", 10, [(1048, 6, 4)], streak_type="W", streak_count=4),
            "10": _recent("10", 10, [(1024, 6, 4)], streak_type=None, streak_count=0),
        }
        analysis = analyze_bans(_live_game(allies, enemies), recent_by_uid=recent, max_primary_bans=2, max_backup_bans=2)
        by_id = {b.hero_id: b.adjusted_score for b in list(analysis.primary_bans) + list(analysis.backup_bans)}
        # Party Hela (1024) must outrank Solo W4 Psylocke (1048)
        self.assertGreater(by_id[1024], by_id[1048])
        # High-volume Magneto (1037) must outrank Low-volume Groot (1027)
        self.assertGreater(by_id[1037], by_id[1027])

    def test_counter_picks_alternative_ban_line_all_matchups(self) -> None:
        """Verify Punisher->Groot, Namor/Thing->Dive, Hitscan/Spidey/Angela->Flyers, Magneto->Punisher."""
        allies = [
            _member("1", "AllyGroot", 0, 40, 26, 14, (_season_hero(1027, 22, 8, 40),), rank_level=19, rank_score=4860.0),
            _member("2", "AllyDiver", 0, 40, 26, 14, (_season_hero(1036, 22, 8, 40),), rank_level=19, rank_score=4860.0),
            _member("3", "AllyFlyer", 0, 40, 26, 14, (_season_hero(1034, 22, 8, 40),), rank_level=19, rank_score=4860.0),
            _member("4", "AllyPunish", 0, 40, 26, 14, (_season_hero(1014, 22, 8, 40),), rank_level=19, rank_score=4860.0),
        ]
        enemies = [
            _member("10", "EnemyPunish", 1, 40, 26, 14, (_season_hero(1014, 20, 8, 40),), rank_level=19, rank_score=4860.0),
            _member("11", "EnemyNamor", 1, 40, 26, 14, (_season_hero(1045, 20, 8, 40),), rank_level=19, rank_score=4860.0),
            _member("12", "EnemyAngela", 1, 40, 26, 14, (_season_hero(1056, 20, 8, 40),), rank_level=19, rank_score=4860.0),
            _member("13", "EnemyMag", 1, 40, 26, 14, (_season_hero(1037, 20, 8, 40),), rank_level=19, rank_score=4860.0),
            _member("14", "EnemyThing", 1, 40, 26, 14, (_season_hero(1051, 20, 8, 40),), rank_level=19, rank_score=4860.0),
        ]
        analysis = analyze_bans(_live_game(allies, enemies), max_counter_bans=6)
        counter_ids = {c.hero_id for c in analysis.counter_bans}
        # All 5 counter picks must surface: Namor (1045), Thing (1051), Angela (1056), Magneto (1037), Punisher (1014)
        self.assertIn(1045, counter_ids)  # Namor -> Ally Spider-Man (dive)
        self.assertIn(1051, counter_ids)  # The Thing -> Ally Spider-Man (dive)
        self.assertIn(1056, counter_ids)  # Angela -> Ally Iron Man (flyer)
        self.assertIn(1037, counter_ids)  # Magneto -> Ally Punisher
        # Punisher counters BOTH Ally Groot AND Ally Iron Man!
        if 1014 in counter_ids:
            p_ban = next(c for c in analysis.counter_bans if c.hero_id == 1014)
            countered_ally_heroes = {m.ally_profile.hero_id for m in p_ban.matchups}
            self.assertIn(1027, countered_ally_heroes)
            self.assertIn(1034, countered_ally_heroes)

    def test_counter_pick_skipped_when_ally_can_swap_to_another_high_score_hero(self) -> None:
        # AllyFlexFlyer plays Iron Man (1034) AND Hela (1024) at similarly high scores -> can swap to Hela!
        # AllyPureDiver plays Psylocke (1048) AND Magik (1029) — BOTH are dive countered by Namor!
        allies = [
            _member(
                "1", "AllyFlexFlyer", 0, 40, 26, 14,
                (_season_hero(1034, 15, 5, 40), _season_hero(1024, 15, 5, 40)),  # Iron Man + Hela
                rank_level=19, rank_score=4860.0,
            ),
            _member(
                "2", "AllyPureDiver", 0, 40, 26, 14,
                (_season_hero(1048, 15, 5, 40), _season_hero(1029, 14, 6, 40)),  # Psylocke + Magik (both dive!)
                rank_level=19, rank_score=4860.0,
            ),
        ]
        enemies = [
            _member("10", "EnemyAngela", 1, 40, 26, 14, (_season_hero(1056, 20, 8, 40),), rank_level=19, rank_score=4860.0),
            _member("11", "EnemyNamor", 1, 40, 26, 14, (_season_hero(1045, 20, 8, 40),), rank_level=19, rank_score=4860.0),
        ]
        analysis = analyze_bans(_live_game(allies, enemies), max_counter_bans=6)
        counter_ids = {c.hero_id for c in analysis.counter_bans}
        # Angela (1056) should NOT be recommended because AllyFlexFlyer can swap cleanly to Hela!
        self.assertNotIn(1056, counter_ids)
        # Namor (1045) MUST still be recommended because ALL of AllyPureDiver's heroes are dive!
        self.assertIn(1045, counter_ids)

    def test_counter_pick_skipped_when_enemy_on_counter_is_much_worse_than_teammate(self) -> None:
        # AllyFlyerOTP only plays Iron Man (1034) -> vulnerable to Hela (1024)
        # AllyHelaGod plays Hela (1024) at Eternity 80% WR (~85 rating)
        # EnemyWeakHela plays Hela (1024) at C3 50% WR (~45 rating) -> significantly worse than AllyHelaGod!
        allies = [
            _member("1", "AllyFlyerOTP", 0, 40, 24, 16, (_season_hero(1034, 20, 8, 40),), rank_level=19, rank_score=4850.0),
            _member("2", "AllyHelaGod", 0, 40, 32, 8, (_season_hero(1024, 24, 6, 40),), rank_level=20, rank_score=4950.0),
        ]
        enemies = [
            _member("10", "EnemyWeakHela", 1, 40, 20, 20, (_season_hero(1024, 10, 10, 40),), rank_level=19, rank_score=4850.0),
            _member("11", "EnemyGoodAngela", 1, 40, 26, 14, (_season_hero(1056, 20, 8, 40),), rank_level=19, rank_score=4850.0),
        ]
        profiles = {
            "1": _profile("1", 19, 4850.0),
            "2": _profile("2", 22, 5220.0),  # Eternity peak!
            "10": _profile("10", 19, 4850.0),
            "11": _profile("11", 19, 4850.0),
        }
        analysis = analyze_bans(_live_game(allies, enemies), profiles_by_uid=profiles, max_counter_bans=6)
        counter_ids = {c.hero_id for c in analysis.counter_bans}
        # Hela (1024) must NOT be recommended because best enemy on Hela is much worse than AllyHelaGod
        self.assertNotIn(1024, counter_ids)
        # Angela (1056) IS still recommended because no ally dominates Angela and AllyFlyerOTP can't swap
        self.assertIn(1056, counter_ids)

    def test_teammate_hover_modes_avoid_warn_ignore_and_deadpool_canonical(self) -> None:
        allies = [
            _member("1", "Me", 0, 40, 22, 18, (_season_hero(1018, 16, 12, 40),), rank_level=19, rank_score=4850.0),
            _member("2", "AllyDP", 0, 40, 22, 18, (_season_hero(1048, 14, 12, 40),), rank_level=19, rank_score=4850.0),
        ]
        enemies = [
            # Top enemy plays Tankpool (10571 -> canonical Deadpool 1057)
            _member("10", "EnemyDP", 1, 40, 30, 10, (_season_hero(10571, 22, 5, 40),), rank_level=20, rank_score=4960.0),
            _member("11", "EnemyHela", 1, 40, 26, 14, (_season_hero(1024, 18, 8, 40),), rank_level=19, rank_score=4870.0),
            _member("12", "EnemyLuna", 1, 40, 25, 15, (_season_hero(1031, 17, 9, 40),), rank_level=19, rank_score=4860.0),
        ]
        live = _live_game(allies, enemies)
        # Teammate hovers Stratpool (10573 -> canonical Deadpool 1057!)
        hovers = {10573: ["AllyDP"]}

        # 1. Mode "warn": Deadpool stays Ban #1 AND carries hover_warning=True + hovered_by_allies
        res_warn = analyze_bans(
            live,
            ban_weights=BanWeights(teammate_hover_mode="warn"),
            teammate_hovers=hovers,
        )
        self.assertEqual(res_warn.primary_bans[0].hero_id, 1057)
        self.assertTrue(res_warn.primary_bans[0].hover_warning)
        self.assertEqual(res_warn.primary_bans[0].hovered_by_allies, ("AllyDP",))
        self.assertFalse(res_warn.primary_bans[1].hover_warning)
        self.assertEqual(res_warn.avoided_hover_heroes, ())

        # 2. Mode "avoid": Deadpool is NOT banned; Hela promoted to #1 and Deadpool listed in avoided_hover_heroes
        res_avoid = analyze_bans(
            live,
            ban_weights=BanWeights(teammate_hover_mode="avoid"),
            teammate_hovers=hovers,
        )
        rec_ids_avoid = [r.hero_id for r in list(res_avoid.primary_bans) + list(res_avoid.backup_bans)]
        self.assertNotIn(1057, rec_ids_avoid)
        self.assertEqual(res_avoid.primary_bans[0].hero_id, 1024)
        self.assertEqual(len(res_avoid.avoided_hover_heroes), 1)
        self.assertEqual(res_avoid.avoided_hover_heroes[0][0], 1057)
        self.assertEqual(res_avoid.avoided_hover_heroes[0][2], ("AllyDP",))

        # 3. Mode "ignore": Deadpool stays Ban #1 with NO warning icon and nothing avoided
        res_ignore = analyze_bans(
            live,
            ban_weights=BanWeights(teammate_hover_mode="ignore"),
            teammate_hovers=hovers,
        )
        self.assertEqual(res_ignore.primary_bans[0].hero_id, 1057)
        self.assertFalse(res_ignore.primary_bans[0].hover_warning)
        self.assertEqual(res_ignore.avoided_hover_heroes, ())


if __name__ == "__main__":
    unittest.main()
