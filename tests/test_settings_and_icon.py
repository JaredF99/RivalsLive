"""Unit tests for Settings persistence, custom ban weights, custom counter picks, and app icon assets."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image

from app.bans import analyze_bans
from app.config import (
    AppConfig,
    BanWeights,
    ConfigManager,
    TEXT_SCALE_MAX,
    TEXT_SCALE_MIN,
)
from app.constants import (
    ASSETS_DIR,
    CANONICAL_HEROES,
    COUNTER_MATCHUPS,
    ENHANCED_TEAMUPS,
    avatar_url,
    build_rank_info,
    get_hero,
    resolve_app_data_dir,
    resolve_assets_dir,
    resolve_bundle_dir,
)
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


def _member(
    uid: str,
    name: str,
    side: int,
    games: int,
    wins: int,
    losses: int,
    season_heroes: Tuple[TopHeroStat, ...],
    rank_level: int = 19,
    rank_score: float = 4850.0,
    party_color: Optional[str] = None,
) -> LiveMember:
    return LiveMember(
        entry_key=uid,
        uid=uid,
        name=name,
        icon_url=avatar_url(None),
        side=side,
        rank_info=build_rank_info(rank_level, rank_score),
        rank_score=rank_score,
        qp_rank_info=None,
        qp_score=None,
        wins=wins,
        losses=losses,
        games=games,
        party_team_id="p1" if party_color else None,
        party_color=party_color,
        is_ai=False,
        is_wintrader=False,
        primary_role="Duelist",
        top_heroes=season_heroes[:4],
        season_heroes=season_heroes,
        proficiency_heroes=(),
    )


def _profile(uid: str, level: int, score: float) -> PlayerProfileExtras:
    return PlayerProfileExtras(
        uid=uid,
        peak_rank_info=build_rank_info(level, score),
        peak_rank_score=score,
        peak_season_label="S10.5",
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


def _live_game(allies: List[LiveMember], enemies: List[LiveMember]) -> LiveGame:
    return LiveGame(
        uid="1",
        start_time_seconds=1798000000,
        teams=(
            LiveTeam("Your Team", 0, tuple(allies), 4850.0, 0),
            LiveTeam("Enemy Team", 1, tuple(enemies), 4850.0, 0),
        ),
        has_hidden_players=False,
        fetched_at=1798000030.0,
    )


class TestSettingsAndIcon(unittest.TestCase):
    def test_config_roundtrip_legacy_clamping_and_custom_counters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"

            # Legacy config without new fields should load cleanly with defaults
            cfg_path.write_text(
                json.dumps({"geometry": "900x700+10+20", "always_on_top": True, "auto_detect": False}),
                encoding="utf-8",
            )
            mgr = ConfigManager(path=cfg_path)
            loaded_legacy = mgr.load()
            self.assertEqual(loaded_legacy.text_scale, 1.0)
            self.assertTrue(loaded_legacy.show_ban_recommendations)
            self.assertEqual(loaded_legacy.ban_weights, BanWeights())
            self.assertEqual(loaded_legacy.ban_weights.max_h2h_per_player, 1)
            self.assertTrue(loaded_legacy.ban_weights.only_ban_displayed_top_heroes)
            self.assertIsNone(loaded_legacy.counter_matchups)
            self.assertTrue(loaded_legacy.always_on_top)

            # Save custom text scale, custom weights, and custom counter picks
            custom_counters = {
                1049: {1027: ("Shreds Groot", 1.25), 1011: ("Anti-tank", 1.0)},
            }
            cfg = AppConfig(
                geometry="1024x768+50+50",
                always_on_top=False,
                manual_uid="123456",
                auto_detect=False,
                show_ban_recommendations=False,
                text_scale=1.30,
                ban_weights=BanWeights(
                    peak_rank=10.0,
                    comp_winrate=15.0,
                    hero_winrate=45.0,
                    hero_playrate=20.0,
                    party_status=5.0,
                    win_loss_streak=5.0,
                    recent_games_share=0.75,
                    hero_rating_weight=35.0,
                    enemy_dropoff=30.0,
                    enhanced_teamup=20.0,
                    ally_protection=15.0,
                    max_h2h_per_player=3,
                    only_ban_displayed_top_heroes=False,
                ),
                counter_matchups=custom_counters,
            )
            mgr.save(cfg)

            reloaded = mgr.load()
            self.assertAlmostEqual(reloaded.text_scale, 1.30)
            self.assertFalse(reloaded.show_ban_recommendations)
            self.assertEqual(reloaded.ban_weights.hero_winrate, 45.0)
            self.assertEqual(reloaded.ban_weights.recent_games_share, 0.75)
            self.assertEqual(reloaded.ban_weights.hero_rating_weight, 35.0)
            self.assertEqual(reloaded.ban_weights.enemy_dropoff, 30.0)
            self.assertEqual(reloaded.ban_weights.enhanced_teamup, 20.0)
            self.assertEqual(reloaded.ban_weights.ally_protection, 15.0)
            self.assertEqual(reloaded.ban_weights.max_h2h_per_player, 3)
            self.assertFalse(reloaded.ban_weights.only_ban_displayed_top_heroes)
            self.assertEqual(reloaded.counter_matchups, custom_counters)

            # Explicitly empty counter map {} must persist as empty, not revert to defaults
            cfg.counter_matchups = {}
            mgr.save(cfg)
            reloaded_empty = mgr.load()
            self.assertEqual(reloaded_empty.counter_matchups, {})
            self.assertEqual(reloaded_empty.effective_counter_matchups(), {})

            # Out-of-range values get clamped safely on load
            cfg_path.write_text(
                json.dumps({
                    "text_scale": 9.5,
                    "ban_weights": {
                        "peak_rank": -50,
                        "hero_rating_weight": 250.0,
                        "ally_protection": 999.0,
                        "max_h2h_per_player": 99,
                    },
                }),
                encoding="utf-8",
            )
            clamped = mgr.load()
            self.assertEqual(clamped.text_scale, TEXT_SCALE_MAX)
            self.assertEqual(clamped.ban_weights.peak_rank, 0.0)
            self.assertEqual(clamped.ban_weights.hero_rating_weight, 100.0)
            self.assertEqual(clamped.ban_weights.ally_protection, 100.0)
            self.assertEqual(clamped.ban_weights.max_h2h_per_player, 20)

            cfg_path.write_text(json.dumps({"text_scale": 0.1}), encoding="utf-8")
            self.assertEqual(mgr.load().text_scale, TEXT_SCALE_MIN)

    def test_custom_ban_weights_shift_priority_between_peak_rank_and_hero_winrate(self) -> None:
        allies = [_member("1", "Me", 0, 40, 20, 20, (_season_hero(1018, 15, 15, 40),))]
        enemies = [
            # High Peak Rank (One Above All) but moderate 52% hero WR on Hela (1024)
            _member("10", "PeakGod", 1, 40, 22, 18, (_season_hero(1024, 13, 12, 40),), rank_level=20, rank_score=4950.0),
            # Lower Peak Rank (Diamond 1) but insane 90% hero WR on Groot (1027)
            _member("11", "HeroWRGod", 1, 40, 22, 18, (_season_hero(1027, 18, 2, 40),), rank_level=15, rank_score=4450.0),
        ]
        profiles = {
            "1": _profile("1", 19, 4850.0),
            "10": _profile("10", 23, 5400.0),
            "11": _profile("11", 15, 4450.0),
        }

        peak_heavy = BanWeights(peak_rank=70.0, comp_winrate=15.0, hero_winrate=5.0, hero_playrate=5.0, party_status=3.0, win_loss_streak=2.0)
        res_peak = analyze_bans(_live_game(allies, enemies), profiles_by_uid=profiles, ban_weights=peak_heavy)
        self.assertEqual(res_peak.primary_bans[0].hero_id, 1024)

        hero_wr_heavy = BanWeights(peak_rank=0.0, comp_winrate=0.0, hero_winrate=85.0, hero_playrate=15.0, party_status=0.0, win_loss_streak=0.0)
        res_hero = analyze_bans(_live_game(allies, enemies), profiles_by_uid=profiles, ban_weights=hero_wr_heavy)
        self.assertEqual(res_hero.primary_bans[0].hero_id, 1027)

    def test_recent_games_share_and_ally_protection_weights(self) -> None:
        # Recent share = 0% keeps Season main (Hela 1024) over hot recent pick (Psylocke 1048)
        allies = [_member("1", "Me", 0, 30, 15, 15, (_season_hero(1018, 15, 15, 30),))]
        enemies = [_member("10", "EnemyShift", 1, 30, 16, 14, (_season_hero(1024, 12, 6, 30),))]
        recent_map: Dict[str, PlayerRecentSummary] = {
            "10": _recent("10", 15, [(1048, 10, 2)]),
        }

        season_only = BanWeights(recent_games_share=0.0, only_ban_displayed_top_heroes=False)
        res_season = analyze_bans(_live_game(allies, enemies), recent_by_uid=recent_map, ban_weights=season_only)
        self.assertEqual(res_season.primary_bans[0].hero_id, 1024)

        recent_only = BanWeights(recent_games_share=1.0, only_ban_displayed_top_heroes=False)
        res_recent = analyze_bans(_live_game(allies, enemies), recent_by_uid=recent_map, ban_weights=recent_only)
        self.assertEqual(res_recent.primary_bans[0].hero_id, 1048)

        # Ally protection = 0% ignores ally overlap and recommends banning Hela (1024) even if Ally is better
        allies_overlap = [_member("1", "MeHelaGod", 0, 40, 30, 10, (_season_hero(1024, 24, 4, 40),))]
        enemies_overlap = [
            _member("10", "EnemyHela", 1, 40, 26, 14, (_season_hero(1024, 18, 6, 40),)),
            _member("11", "EnemyOther", 1, 40, 20, 20, (_season_hero(1037, 8, 8, 40),)),
        ]
        default_res = analyze_bans(_live_game(allies_overlap, enemies_overlap))
        self.assertNotIn(1024, [b.hero_id for b in default_res.primary_bans])

        no_ally_prot = BanWeights(ally_protection=0.0)
        ignore_ally_res = analyze_bans(_live_game(allies_overlap, enemies_overlap), ban_weights=no_ally_prot)
        self.assertEqual(ignore_ally_res.primary_bans[0].hero_id, 1024)

    def test_custom_counter_matchups_override_defaults(self) -> None:
        allies = [
            _member("1", "AllyGroot", 0, 40, 26, 14, (_season_hero(1027, 22, 8, 40),)),
        ]
        enemies = [
            _member("10", "EnemyWolv", 1, 40, 26, 14, (_season_hero(1049, 20, 8, 40),)),   # Wolverine
            _member("11", "EnemyPunish", 1, 40, 26, 14, (_season_hero(1014, 20, 8, 40),)), # The Punisher
        ]

        # Default matchups have Punisher -> Groot, NOT Wolverine -> Groot
        default_res = analyze_bans(_live_game(allies, enemies), max_counter_bans=4)
        default_ids = {c.hero_id for c in default_res.counter_bans}
        self.assertIn(1014, default_ids)
        self.assertNotIn(1049, default_ids)

        # Custom matchup: Wolverine counters Groot (hard 1.25x), Punisher removed
        custom_map = {1049: {1027: ("Shreds Groot", 1.25)}}
        custom_res = analyze_bans(
            _live_game(allies, enemies),
            max_counter_bans=4,
            counter_matchups=custom_map,
        )
        self.assertEqual([c.hero_id for c in custom_res.counter_bans], [1049])
        self.assertIn("Shreds Groot", custom_res.counter_bans[0].reason)

        # Strength comparison: 1.25x scores higher than 0.75x
        soft_res = analyze_bans(
            _live_game(allies, enemies),
            max_counter_bans=4,
            counter_matchups={1049: {1027: ("Soft vs Groot", 0.75)}},
        )
        self.assertGreater(custom_res.counter_bans[0].score, soft_res.counter_bans[0].score)

        # Empty counter map yields zero counter bans
        empty_res = analyze_bans(_live_game(allies, enemies), counter_matchups={})
        self.assertEqual(empty_res.counter_bans, ())

    def test_app_icon_assets_exist_and_have_titlebar_and_taskbar_resolutions(self) -> None:
        ico_path = ASSETS_DIR / "app_icon.ico"
        png_path = ASSETS_DIR / "app_icon.png"
        self.assertTrue(ico_path.is_file(), "assets/app_icon.ico is missing")
        self.assertTrue(png_path.is_file(), "assets/app_icon.png is missing")

        with Image.open(png_path) as png:
            self.assertEqual(png.mode, "RGBA")
            self.assertGreaterEqual(png.width, 128)
            self.assertEqual(png.width, png.height)
            # Transparent corner confirms cutout applied cleanly
            self.assertEqual(png.getpixel((0, 0))[3], 0)

        with Image.open(ico_path) as ico:
            sizes = set(ico.info.get("sizes", ()))
            self.assertIn((16, 16), sizes)
            self.assertIn((32, 32), sizes)
            self.assertIn((48, 48), sizes)

    def test_the_hood_normal_icon_is_real_portrait_not_silhouette(self) -> None:
        hood_normal = ASSETS_DIR / "heroes" / "normal" / "the-hood.png"
        hood_lord = ASSETS_DIR / "heroes" / "lord" / "the-hood.png"
        self.assertTrue(hood_normal.is_file())
        self.assertTrue(hood_lord.is_file())
        self.assertGreater(hood_normal.stat().st_size, 25000)
        with Image.open(hood_normal) as img:
            self.assertEqual(img.size, (128, 128))
            self.assertEqual(img.mode, "RGBA")
            # Confirm vibrant red hood pixels exist (placeholder silhouette had only grey-blue)
            raw_bytes = img.tobytes()
            red_pixels = sum(
                1
                for i in range(0, len(raw_bytes), 4)
                if raw_bytes[i + 3] > 128 and raw_bytes[i] > 140 and raw_bytes[i + 1] < 80 and raw_bytes[i + 2] < 80
            )
            self.assertGreater(red_pixels, 500)

    def test_enhanced_teamups_cover_all_56_canonical_heroes_with_two_loadouts_each(self) -> None:
        canonical_ids = {h.id for h in CANONICAL_HEROES}
        self.assertEqual(len(canonical_ids), 56)
        self.assertEqual(len(ENHANCED_TEAMUPS), 112)
        per_receiver: Dict[int, int] = {}
        for recv_id, part_id, ability in ENHANCED_TEAMUPS:
            self.assertIn(recv_id, canonical_ids)
            self.assertIn(part_id, canonical_ids)
            self.assertNotEqual(recv_id, part_id)
            self.assertTrue(ability.strip())
            per_receiver[recv_id] = per_receiver.get(recv_id, 0) + 1
        self.assertEqual(set(per_receiver.keys()), canonical_ids)
        self.assertTrue(all(cnt == 2 for cnt in per_receiver.values()))
        # Default Step 2 equity split is 50 / 20 / 10 / 20 -> (0.80x, 0.50x, +9.5, 1.00x)
        defaults = BanWeights()
        self.assertEqual(defaults.normalized_equity(), (50.0, 20.0, 10.0, 20.0))
        hero_m, drop_m, tu_max, ally_m = defaults.resolved_equity_multipliers()
        self.assertAlmostEqual(hero_m, 0.80)
        self.assertAlmostEqual(drop_m, 0.50)
        self.assertAlmostEqual(tu_max, defaults.hero_playrate)
        self.assertAlmostEqual(ally_m, 1.00)

    def test_saved_user_counter_picks_are_built_in_defaults(self) -> None:
        self.assertEqual(len(COUNTER_MATCHUPS), 13)
        self.assertEqual(sum(len(t) for t in COUNTER_MATCHUPS.values()), 62)
        self.assertEqual(COUNTER_MATCHUPS[1014][1027], ("Counters Groot", 1.25))
        self.assertEqual(COUNTER_MATCHUPS[1037][1014], ("Counters The Punisher", 1.25))
        self.assertEqual(COUNTER_MATCHUPS[1036][1023], ("Counters Rocket Raccoon", 1.0))
        self.assertEqual(COUNTER_MATCHUPS[1041][1034], ("Counters Iron Man", 1.25))
        self.assertEqual(COUNTER_MATCHUPS[1042][1036], ("Anti-dive", 1.25))
        self.assertEqual(COUNTER_MATCHUPS[1053][1062], ("Counters Devil Dinosaur", 1.0))
        self.assertEqual(COUNTER_MATCHUPS[1059][1026], ("Anti-dive", 1.25))

    def test_enhanced_teamup_boosts_two_distinct_high_rated_enemies_and_not_single_player(self) -> None:
        allies = [_member("1", "Me", 0, 40, 20, 20, (_season_hero(1018, 15, 15, 40),))]

        # Scenario A: Enemy 1 plays The Hood (1066) and Enemy 2 plays Scarlet Witch (1038) -> Chaos Collision!
        # Enemy 3 plays a slightly higher-WR solo hero (Thor 1039) with NO enemy team-up partner.
        enemies_pair = [
            _member("10", "HoodMain", 1, 40, 26, 14, (_season_hero(1066, 17, 7, 40),)),   # 60% PR, 71% WR
            _member("11", "WandaMain", 1, 40, 26, 14, (_season_hero(1038, 17, 7, 40),)),  # 60% PR, 71% WR
            _member("12", "SoloThor", 1, 40, 27, 13, (_season_hero(1039, 18, 6, 40),)),   # 60% PR, 75% WR (slightly higher solo)
        ]

        # With team-ups disabled (weight 0), SoloThor (1039) beats The Hood (1066) & Scarlet Witch (1038)
        no_tu = analyze_bans(
            _live_game(allies, enemies_pair),
            ban_weights=BanWeights(enhanced_teamup=0.0),
        )
        self.assertEqual(no_tu.primary_bans[0].hero_id, 1039)
        self.assertEqual(no_tu.primary_bans[0].teamup_bonus, 0.0)

        # With default team-up weight (9.5 = hero_playrate), the Chaos Collision pair jumps above SoloThor!
        with_tu = analyze_bans(_live_game(allies, enemies_pair))
        self.assertIn(with_tu.primary_bans[0].hero_id, (1066, 1038))
        self.assertGreater(with_tu.primary_bans[0].teamup_bonus, 4.0)
        self.assertTrue(any(s.ability_name == "Chaos Collision" for s in with_tu.primary_bans[0].teamup_synergies))

        # Sequential ban check: once Ban #1 removes one half of Chaos Collision, Ban #2 picks SoloThor
        # because the other half's team-up is ALREADY broken!
        self.assertEqual(with_tu.primary_bans[1].hero_id, 1039)
        self.assertEqual(with_tu.primary_bans[1].teamup_bonus, 0.0)

        # Scenario B: A SINGLE enemy player who plays BOTH The Hood AND Scarlet Witch must get 0 team-up bonus!
        enemies_same_player = [
            _member(
                "10",
                "FlexOne",
                1,
                40,
                26,
                14,
                (_season_hero(1066, 14, 6, 40), _season_hero(1038, 14, 6, 40)),
            ),
            _member("12", "SoloThor", 1, 40, 26, 14, (_season_hero(1039, 18, 6, 40),)),
        ]
        same_player_res = analyze_bans(_live_game(allies, enemies_same_player))
        for rec in list(same_player_res.primary_bans) + list(same_player_res.backup_bans):
            self.assertEqual(rec.teamup_bonus, 0.0)
            self.assertEqual(rec.teamup_synergies, ())

        # Scenario C: Weak/low-rated partner on Scarlet Witch (e.g., 1W-6L) must NOT trigger team-up bonus
        enemies_weak_partner = [
            _member("10", "HoodMain", 1, 40, 26, 14, (_season_hero(1066, 17, 7, 40),)),
            _member("11", "WeakWanda", 1, 40, 14, 26, (_season_hero(1038, 1, 6, 40),)),
        ]
        weak_res = analyze_bans(_live_game(allies, enemies_weak_partner))
        hood_rec = next(b for b in weak_res.primary_bans if b.hero_id == 1066)
        self.assertEqual(hood_rec.teamup_bonus, 0.0)
        self.assertEqual(hood_rec.teamup_synergies, ())

    def test_step2_equity_split_shifts_priority_between_hero_rating_and_enemy_dropoff(self) -> None:
        allies = [_member("1", "Me", 0, 40, 20, 20, (_season_hero(1018, 15, 15, 40),))]
        enemies = [
            # FlexCarry: slightly higher rating on Hela (1024), AND strong backup Magneto (1037) -> tiny dropoff
            _member(
                "10",
                "FlexCarry",
                1,
                50,
                35,
                15,
                (_season_hero(1024, 17, 4, 50), _season_hero(1037, 15, 4, 50)),
                rank_level=20,
                rank_score=5000.0,
            ),
            # StrictOTP: slightly lower rating on Groot (1027), terrible backup Hulk (1011) -> huge dropoff
            _member(
                "11",
                "StrictOTP",
                1,
                50,
                30,
                20,
                (_season_hero(1027, 24, 8, 50), _season_hero(1011, 2, 10, 50)),
                rank_level=19,
                rank_score=4880.0,
            ),
        ]

        # 100% Hero Rating split favors FlexCarry's Hela (1024)
        rating_only = BanWeights(
            hero_rating_weight=100.0,
            enemy_dropoff=0.0,
            enhanced_teamup=0.0,
            ally_protection=0.0,
        )
        res_rating = analyze_bans(_live_game(allies, enemies), ban_weights=rating_only)
        self.assertEqual(res_rating.primary_bans[0].hero_id, 1024)

        # Heavy Enemy Dropoff split favors punishing StrictOTP's Groot (1027)
        dropoff_heavy = BanWeights(
            hero_rating_weight=20.0,
            enemy_dropoff=80.0,
            enhanced_teamup=0.0,
            ally_protection=0.0,
        )
        res_dropoff = analyze_bans(_live_game(allies, enemies), ban_weights=dropoff_heavy)
        self.assertEqual(res_dropoff.primary_bans[0].hero_id, 1027)

    def test_enhanced_teamup_weight_persists_and_migrates_legacy_schemas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            mgr = ConfigManager(path=cfg_path)
            cfg = AppConfig(
                ban_weights=BanWeights(
                    hero_rating_weight=40.0,
                    enemy_dropoff=25.0,
                    enhanced_teamup=20.0,
                    ally_protection=15.0,
                )
            )
            mgr.save(cfg)
            reloaded = mgr.load()
            self.assertEqual(reloaded.ban_weights.hero_rating_weight, 40.0)
            self.assertEqual(reloaded.ban_weights.enemy_dropoff, 25.0)
            self.assertEqual(reloaded.ban_weights.enhanced_teamup, 20.0)
            self.assertEqual(reloaded.ban_weights.ally_protection, 15.0)

            # Legacy points schema (enhanced_teamup=9.5, enemy_dropoff=0.5, ally_protection=1.0)
            cfg_path.write_text(
                json.dumps({"ban_weights": {"enhanced_teamup": 9.5, "enemy_dropoff": 0.5, "ally_protection": 1.0}}),
                encoding="utf-8",
            )
            migrated_pts = mgr.load().ban_weights
            self.assertEqual(migrated_pts.normalized_equity(), (50.0, 20.0, 10.0, 20.0))
            self.assertEqual(migrated_pts.resolved_equity_multipliers(), (0.80, 0.50, 9.5, 1.00))

            # Legacy multiplier schema (enhanced_teamup=1.0, enemy_dropoff=0.5, ally_protection=1.0)
            cfg_path.write_text(
                json.dumps({"ban_weights": {"enhanced_teamup": 1.0, "enemy_dropoff": 0.5, "ally_protection": 1.0}}),
                encoding="utf-8",
            )
            migrated_mult = mgr.load().ban_weights
            self.assertEqual(migrated_mult.normalized_equity(), (50.0, 20.0, 10.0, 20.0))

            # Legacy non-default multipliers migrate proportionally
            cfg_path.write_text(
                json.dumps({"ban_weights": {"enhanced_teamup": 1.5, "enemy_dropoff": 0.75, "ally_protection": 0.5}}),
                encoding="utf-8",
            )
            migrated_custom = mgr.load().ban_weights
            self.assertEqual(migrated_custom.hero_rating_weight, 50.0)
            self.assertEqual(migrated_custom.enemy_dropoff, 30.0)
            self.assertEqual(migrated_custom.enhanced_teamup, 15.0)
            self.assertEqual(migrated_custom.ally_protection, 10.0)

    def test_frozen_executable_path_resolution_separates_bundle_and_writable_data(self) -> None:
        import sys
        from unittest import mock

        from app.api import IconCache
        from app.cache import default_api_cache_path

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_meipass = tmp_path / "_MEI12345"
            (fake_meipass / "assets").mkdir(parents=True)
            fake_exe_dir = tmp_path / "install_dir"
            fake_exe_dir.mkdir(parents=True)
            fake_exe = fake_exe_dir / "Rivals Live.exe"

            # Verify --onefile layout (_MEIPASS in temp dir, writable data beside exe)
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
                sys, "_MEIPASS", str(fake_meipass), create=True
            ), mock.patch.object(sys, "executable", str(fake_exe)):
                self.assertEqual(resolve_bundle_dir(), fake_meipass)
                self.assertEqual(resolve_assets_dir(), fake_meipass / "assets")
                self.assertEqual(resolve_app_data_dir(), fake_exe_dir.resolve())
                self.assertEqual(ConfigManager().path, fake_exe_dir.resolve() / "config.json")
                self.assertEqual(default_api_cache_path(), fake_exe_dir.resolve() / "cache" / "api_cache.json")
                ic = IconCache()
                try:
                    self.assertEqual(ic.cache_dir, fake_exe_dir.resolve() / "cache" / "icons")
                finally:
                    ic.close()

            # Verify --onedir dist/ bundle layout (_MEIPASS at <exe_dir>/_internal)
            fake_internal = fake_exe_dir / "_internal"
            (fake_internal / "assets").mkdir(parents=True)
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
                sys, "_MEIPASS", str(fake_internal), create=True
            ), mock.patch.object(sys, "executable", str(fake_exe)):
                self.assertEqual(resolve_bundle_dir(), fake_internal)
                self.assertEqual(resolve_assets_dir(), fake_internal / "assets")
                self.assertEqual(resolve_app_data_dir(), fake_exe_dir.resolve())
                self.assertEqual(ConfigManager().path, fake_exe_dir.resolve() / "config.json")

    def test_settings_view_max_h2h_input_field_stepper_and_reset(self) -> None:
        import gc
        import tkinter as tk

        from app.api import IconCache
        from app.settings_view import SettingsView

        root = tk.Tk()
        root.withdraw()
        ic = IconCache()
        saved: List[AppConfig] = []
        view: Optional[SettingsView] = None
        try:
            view = SettingsView(
                parent=root,
                config=AppConfig(ban_weights=BanWeights(max_h2h_per_player=1)),
                icon_cache=ic,
                on_live_preview=lambda _c: None,
                on_save=saved.append,
                on_cancel=lambda _c: None,
                initial_tab="weights",
            )
            view.pack(fill="both", expand=True)
            root.update_idletasks()

            # Default value is 1
            self.assertEqual(view._h2h_var.get(), "1")
            self.assertEqual(view._draft.ban_weights.max_h2h_per_player, 1)

            # Typing "3" into the input field updates draft live
            view._h2h_var.set("3")
            root.update_idletasks()
            self.assertEqual(view._draft.ban_weights.max_h2h_per_player, 3)

            # Stepper buttons decrement & increment cleanly and clamp at 0
            view._step_max_h2h(-1)
            self.assertEqual(view._draft.ban_weights.max_h2h_per_player, 2)
            self.assertEqual(view._h2h_var.get(), "2")

            view._h2h_var.set("0")
            root.update_idletasks()
            self.assertEqual(view._draft.ban_weights.max_h2h_per_player, 0)
            view._step_max_h2h(-1)
            self.assertEqual(view._draft.ban_weights.max_h2h_per_player, 0)

            # Reset Weights restores default 1
            view._apply_weight_preset(BanWeights(), reset_h2h=True)
            self.assertEqual(view._draft.ban_weights.max_h2h_per_player, 1)
            self.assertEqual(view._h2h_var.get(), "1")

            # Typing 4 and saving emits updated config
            view._h2h_var.set("4")
            # Switching teammate hover mode updates draft and persists cleanly
            self.assertEqual(view._draft.ban_weights.teammate_hover_mode, "warn")
            view._set_teammate_hover_mode("avoid")
            self.assertEqual(view._draft.ban_weights.teammate_hover_mode, "avoid")
            view._set_teammate_hover_mode("ignore")
            self.assertEqual(view._draft.ban_weights.teammate_hover_mode, "ignore")
            # Top Heroes Only toggle defaults to True, toggles cleanly, and resets on Reset Weights
            self.assertTrue(view._draft.ban_weights.only_ban_displayed_top_heroes)
            view._toggle_only_displayed_top_heroes()
            self.assertFalse(view._draft.ban_weights.only_ban_displayed_top_heroes)
            # General tab exists with label "General" and Ban Recommendations toggle defaults to True
            self.assertEqual(view._tab_buttons["general"].cget("text"), "General")
            self.assertTrue(view._draft.show_ban_recommendations)
            view._toggle_ban_recommendations()
            self.assertFalse(view._draft.show_ban_recommendations)
            # Reset restores defaults
            view._apply_weight_preset(BanWeights(), reset_h2h=True)
            self.assertEqual(view._draft.ban_weights.teammate_hover_mode, "warn")
            self.assertTrue(view._draft.ban_weights.only_ban_displayed_top_heroes)
            view._h2h_var.set("4")
            view._set_teammate_hover_mode("avoid")
            view._toggle_only_displayed_top_heroes()
            view._handle_save()
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].ban_weights.max_h2h_per_player, 4)
            self.assertEqual(saved[0].ban_weights.teammate_hover_mode, "avoid")
            self.assertFalse(saved[0].ban_weights.only_ban_displayed_top_heroes)
            self.assertFalse(saved[0].show_ban_recommendations)
        finally:
            if view is not None:
                try:
                    view.cleanup()
                    view.destroy()
                except tk.TclError:
                    pass
                view = None
            ic.close()
            try:
                root.destroy()
            except tk.TclError:
                pass
            gc.collect()

    def test_ui_settings_button_height_ban_toggle_and_scroll_preservation(self) -> None:
        import gc
        from dataclasses import replace
        from unittest import mock

        from app.sample_data import build_sample_state
        from app.ui import RivalsLiveApp

        with tempfile.TemporaryDirectory() as tmp:
            mgr = ConfigManager(path=Path(tmp) / "config.json")
            mgr.save(AppConfig(geometry="920x620", text_scale=1.0, show_ban_recommendations=True))
            with mock.patch("app.ui.LivePollerWorker.start"), mock.patch(
                "app.ui.ScoreboardScannerWorker.start"
            ), mock.patch("app.ui.check_for_update_async"):
                app = RivalsLiveApp(config_manager=mgr)
                try:
                    # 1. Settings button matches height of adjacent buttons across text scales
                    for scale in (0.80, 1.00, 1.50):
                        app.config.text_scale = scale
                        app._apply_text_scale()
                        app.root.update()
                        heights = {
                            app.auto_btn.winfo_height(),
                            app.sample_btn.winfo_height(),
                            app.pin_btn.winfo_height(),
                            app.settings_btn.winfo_height(),
                        }
                        self.assertEqual(len(heights), 1, f"Button heights differed at scale {scale}: {heights}")
                        self.assertGreaterEqual(app.settings_btn.winfo_width(), 24)

                    # Restore 1.0 scale and load a live match so canvas is scrollable
                    app.config.text_scale = 1.0
                    app._apply_text_scale()
                    state1 = build_sample_state(now=1798180000.0)
                    app._apply_state(state1)
                    app.root.update()
                    self.assertTrue(app.canvas.find_withtag("jump_details"))
                    self.assertGreater(app._max_scroll_y(), 200)

                    # 2. Scroll down and verify scroll height is preserved when a NEW game starts
                    target_scroll = min(220, app._max_scroll_y())
                    app._scroll_to_y(target_scroll)
                    app.root.update()
                    self.assertAlmostEqual(app._current_scroll_y(), target_scroll, delta=3)

                    assert state1.live_game is not None
                    new_game = replace(
                        state1.live_game,
                        start_time_seconds=(state1.live_game.start_time_seconds or 0) + 600,
                        fetched_at=state1.live_game.fetched_at + 600.0,
                    )
                    state2 = replace(state1, live_game=new_game, last_updated=(state1.last_updated or 0.0) + 600.0)
                    app._apply_state(state2)
                    app.root.update()
                    self.assertAlmostEqual(app._current_scroll_y(), target_scroll, delta=3)

                    # 3. Simulate Cloudflare verification overlay hide/restore + refresh -> scroll preserved!
                    class _FakeVerificationView:
                        def __init__(self) -> None:
                            self.is_showing = True

                        def winfo_manager(self) -> str:
                            return ""

                        def hide_panel(self) -> None:
                            self.is_showing = False

                        def schedule_park_on_bridge(self, _origin: str) -> None:
                            pass

                        def cleanup(self) -> None:
                            pass

                    app._capture_scroll_position()
                    app.body_outer.pack_forget()
                    app._verification_view = _FakeVerificationView()  # type: ignore[assignment]
                    app.root.update()
                    with mock.patch.object(app.worker, "resume_after_verification"):
                        app._on_verification_complete("https://api.rivalsdata.com")
                    app.root.update()
                    state3 = replace(state2, last_updated=(state2.last_updated or 0.0) + 5.0)
                    app._apply_state(state3)
                    app.root.update()
                    self.assertAlmostEqual(app._current_scroll_y(), target_scroll, delta=3)

                    # 4. Toggling show_ban_recommendations OFF hides Top 4 Bans & Ban Decision Details
                    off_cfg = AppConfig(
                        text_scale=1.0,
                        show_ban_recommendations=False,
                        ban_weights=app.config.ban_weights,
                    )
                    app._apply_runtime_settings(off_cfg, redraw_lobby=True)
                    app.root.update()
                    self.assertFalse(app.canvas.find_withtag("jump_details"))
                    self.assertFalse(app.canvas.find_withtag("ban_tile_0"))
                finally:
                    app._on_close()
                    gc.collect()

    def test_deadpool_role_icons_are_distinct_across_vanguard_duelist_strategist(self) -> None:
        # Both normal and lord icon sets must have distinct role-badged portraits for 10571/10572/10573
        for kind in ("normal", "lord"):
            base_bytes = (ASSETS_DIR / "heroes" / kind / "deadpool.png").read_bytes()
            tank_bytes = (ASSETS_DIR / "heroes" / kind / "tankpool.png").read_bytes()
            dps_bytes = (ASSETS_DIR / "heroes" / kind / "dpspool.png").read_bytes()
            strat_bytes = (ASSETS_DIR / "heroes" / kind / "stratpool.png").read_bytes()
            unique_payloads = {base_bytes, tank_bytes, dps_bytes, strat_bytes}
            self.assertEqual(
                len(unique_payloads),
                4,
                f"Deadpool {kind} role variants must all be distinct images",
            )
            for slug in ("tankpool", "dpspool", "stratpool"):
                with Image.open(ASSETS_DIR / "heroes" / kind / f"{slug}.png") as im:
                    self.assertEqual(im.size, (128, 128))


if __name__ == "__main__":
    unittest.main()
