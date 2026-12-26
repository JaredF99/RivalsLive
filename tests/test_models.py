"""Unit tests for rivalsdata.com player and live lobby JSON parsers."""

from __future__ import annotations

import unittest

from app.models import parse_live_game, parse_player_summary, parse_rank_game_season, parse_recent_matches


class TestModels(unittest.TestCase):
    def test_parse_player_summary_in_game_status(self) -> None:
        payload = {
            "uid": 1031103807,
            "name": "TestHero",
            "level": 58,
            "icon": "31029211",
            "status": {
                "state": 6,
                "game_play_mode_id": 200,
                "team_member_count": 2,
                "max_member": 6,
                "start_time": 1798000000,
            },
        }
        summary = parse_player_summary(payload, fallback_uid="1031103807")
        self.assertEqual(summary.uid, "1031103807")
        self.assertEqual(summary.name, "TestHero")
        self.assertIsNotNone(summary.status)
        assert summary.status is not None
        self.assertTrue(summary.status.in_game)
        self.assertEqual(summary.status.label, "In game (Competitive)")
        self.assertEqual(summary.status.start_time_seconds, 1798000000)

    def test_parse_live_game_orders_self_team_first_and_computes_parties_roles_and_diff(self) -> None:
        payload = {
            "start_time": 1798000100,
            "team_avg_rank": {"0": 4600, "1": 4750},
            "players": {
                "111": {
                    "uid": "111",
                    "name": "EnemyTank",
                    "side": 0,
                    "rank": {"level": 18, "score": 4720},
                    "wins": 20,
                    "losses": 10,
                    "games": 30,
                    "team_id": "900",
                    "top_heroes": [{"hero_id": 1037, "wins": 15, "losses": 5}],  # Magneto (Vanguard)
                },
                "222": {
                    "uid": None,
                    "name": None,
                    "side": 0,
                    "rank": {"level": 17, "score": 4620},
                    "wins": 1,
                    "losses": 2,
                    "games": 3,
                    "team_id": "900",
                    "ai": False,
                    "proficiency": [{"hero_id": 1031, "level": 35, "points": 900}],  # Luna Snow (Strategist)
                },
                "1031103807": {
                    "uid": "1031103807",
                    "name": "MePlayer",
                    "side": 1,
                    "rank": {"level": 19, "score": 4845},
                    "wins": 30,
                    "losses": 20,
                    "games": 50,
                    "team_id": "0",
                    "top_heroes": [{"hero_id": 1024, "wins": 20, "losses": 10}],  # Hela (Duelist)
                },
                "333": {
                    "uid": "333",
                    "name": "AllyTank",
                    "side": 1,
                    "rank": {"level": 18, "score": 4755},
                    "qp": {"score": 4650},
                    "wins": 10,
                    "losses": 10,
                    "games": 20,
                    "ai": 1,
                    "wintrader": True,
                    "top_heroes": [{"hero_id": 1018, "wins": 8, "losses": 7}],  # Doctor Strange (Vanguard)
                },
            },
        }

        game = parse_live_game(payload, current_uid="1031103807", fetched_at=1798000130.0)
        self.assertTrue(game.has_hidden_players)
        self.assertEqual(len(game.teams), 2)

        # Side 1 (self's team) must come first as "Your Team"
        team1, team2 = game.teams
        self.assertEqual(team1.label, "Your Team")
        self.assertEqual(team1.side, 1)
        self.assertEqual(team1.average_rs_int, 4750)
        self.assertEqual(team1.average_rs_diff, 150)

        self.assertEqual(team2.label, "Enemy Team")
        self.assertEqual(team2.side, 0)
        self.assertEqual(team2.average_rs_diff, -150)

        # Team 1 sorted by primary role: Vanguard (AllyTank) before Duelist (MePlayer)
        self.assertEqual([m.name for m in team1.members], ["AllyTank", "MePlayer"])
        self.assertTrue(team1.members[0].is_ai)
        self.assertTrue(team1.members[0].is_wintrader)
        self.assertIsNotNone(team1.members[0].qp_rank_info)
        self.assertEqual(team1.members[1].winrate, 60)

        # Team 2 party color shared by both players in team_id=900, hidden player uses proficiency fallback
        self.assertIsNotNone(team2.members[0].party_color)
        self.assertEqual(team2.members[0].party_color, team2.members[1].party_color)
        hidden = next(m for m in team2.members if m.uid is None)
        self.assertEqual(hidden.name, "Hidden player")
        self.assertEqual(hidden.top_heroes[0].stat_text, "Lv 35")
        self.assertEqual(hidden.primary_role, "Strategist")
        # Season heroes populate wins, losses, games, and play_rate
        enemy_tank = next(m for m in team2.members if m.uid == "111")
        self.assertEqual(len(enemy_tank.season_heroes), 1)
        self.assertEqual(enemy_tank.season_heroes[0].wins, 15)
        self.assertEqual(enemy_tank.season_heroes[0].losses, 5)
        self.assertEqual(enemy_tank.season_heroes[0].games, 20)
        self.assertAlmostEqual(enemy_tank.season_heroes[0].play_rate or 0.0, 20 / 30, places=3)

    def test_parse_recent_matches_prefers_competitive_and_handles_draws(self) -> None:
        payload = {
            "matches": [
                {"hero_id": 1024, "is_win": True, "game_mode_id": 2, "winner_camp": 0},
                {"hero_id": 1024, "is_win": True, "game_mode_id": 2, "winner_camp": 1},
                {"hero_id": 1024, "is_win": False, "game_mode_id": 2, "winner_camp": 12},  # draw
                {"hero_id": 1036, "is_win": False, "game_mode_id": 2, "winner_camp": 0},
                {"hero_id": 1031, "is_win": True, "game_mode_id": 1, "winner_camp": 0},  # quickplay ignored
            ]
        }
        summary = parse_recent_matches(payload, uid="687416102", fetched_at=100.0)
        self.assertTrue(summary.competitive_only)
        self.assertEqual(summary.matches_considered, 4)
        self.assertEqual(len(summary.heroes), 2)
        hela = summary.heroes[0]
        self.assertEqual(hela.hero_id, 1024)
        self.assertEqual(hela.wins, 2)
        self.assertEqual(hela.losses, 0)
        self.assertEqual(hela.draws, 1)
        self.assertEqual(hela.games, 3)
        self.assertAlmostEqual(hela.play_rate, 0.75, places=3)
        self.assertEqual(hela.winrate, 100)  # draws excluded from winrate denominator
        self.assertEqual(summary.streak_type, "W")
        self.assertEqual(summary.streak_count, 2)
        self.assertEqual(summary.streak_label, "W2")

    def test_parse_recent_matches_loss_streak_and_draw_reset(self) -> None:
        loss_payload = {
            "matches": [
                {"hero_id": 1036, "is_win": False, "game_mode_id": 2, "winner_camp": 1},
                {"hero_id": 1036, "is_win": False, "game_mode_id": 2, "winner_camp": 1},
                {"hero_id": 1036, "is_win": False, "game_mode_id": 2, "winner_camp": 1},
                {"hero_id": 1036, "is_win": True, "game_mode_id": 2, "winner_camp": 0},
            ]
        }
        loss_summary = parse_recent_matches(loss_payload, uid="1", fetched_at=10.0)
        self.assertEqual(loss_summary.streak_label, "L3")

        draw_first = {
            "matches": [
                {"hero_id": 1024, "is_win": False, "game_mode_id": 2, "winner_camp": 12},
                {"hero_id": 1024, "is_win": True, "game_mode_id": 2, "winner_camp": 0},
            ]
        }
        draw_summary = parse_recent_matches(draw_first, uid="2", fetched_at=10.0)
        self.assertIsNone(draw_summary.streak_label)

    def test_parse_rank_game_season_extracts_all_season_peak_and_current_comp_wl(self) -> None:
        raw = {
            "uid": "687416102",
            "name": "PeakTester",
            "rank_game_season": {
                # Platform 1 (PC), Season 19 (S9.5): Celestial 1 peak
                "1001019": {
                    "level": 20,
                    "rank_score": 4950,
                    "max_level": 21,
                    "max_rank_score": 5060,
                    "win_count": 40,
                    "battle_count": 70,
                },
                # Platform 1 (PC), Season 21 (S10.5): Eternity peak (highest across all seasons!)
                "1001021": {
                    "level": 21,
                    "rank_score": 5020,
                    "max_level": 22,
                    "max_rank_score": 5240,
                    "win_count": 55,
                    "battle_count": 90,
                },
                # Platform 1 (PC), Season 23 (S11.5 current): Celestial 2 current, 25W-15L
                "1001023": {
                    "level": 20,
                    "rank_score": 4940,
                    "max_level": 20,
                    "max_rank_score": 4970,
                    "win_count": 25,
                    "battle_count": 40,
                },
            },
        }
        peak_info, peak_score, peak_season, cw, cl = parse_rank_game_season(raw, cur_season_id=23)
        self.assertIsNotNone(peak_info)
        assert peak_info is not None
        self.assertEqual(peak_info.display_name, "Eternity")
        self.assertEqual(peak_score, 5240.0)
        self.assertEqual(peak_season, "S10.5")
        self.assertEqual(cw, 25)
        self.assertEqual(cl, 15)

    def test_ai_bot_with_null_uid_does_not_trigger_hidden_player_reveal(self) -> None:
        payload = {
            "start_time": 1798000500,
            "players": {
                "100": {"uid": "100", "name": "RealPlayer", "side": 0, "ai": False},
                "bot_1": {"uid": None, "name": "BotHero", "side": 1, "ai": True},
            },
        }
        game = parse_live_game(payload, current_uid="100", fetched_at=1798000530.0)
        self.assertFalse(game.has_hidden_players)

    def test_lord_icon_used_at_proficiency_level_20_and_normal_icon_below_20(self) -> None:
        from app.bans import analyze_bans

        payload = {
            "start_time": 1798000600,
            "players": {
                "100": {
                    "uid": "100",
                    "name": "Me",
                    "side": 0,
                    "wins": 10,
                    "losses": 10,
                    "games": 20,
                    "top_heroes": [{"hero_id": 1018, "wins": 10, "losses": 10}],
                },
                "200": {
                    "uid": "200",
                    "name": "EnemyLord",
                    "side": 1,
                    "wins": 30,
                    "losses": 10,
                    "games": 40,
                    "top_heroes": [
                        {"hero_id": 1024, "wins": 20, "losses": 5},  # Hela (Lv 25 -> Lord)
                        {"hero_id": 1036, "wins": 10, "losses": 5},  # Spider-Man (Lv 12 -> Normal)
                    ],
                    "proficiency": [
                        {"hero_id": 1024, "level": 25, "points": 900},
                        {"hero_id": 1036, "level": 12, "points": 300},
                    ],
                },
            },
        }
        game = parse_live_game(payload, current_uid="100", fetched_at=1798000630.0)
        enemy = game.teams[1].members[0]
        hela = next(h for h in enemy.top_heroes if h.hero_id == 1024)
        spidey = next(h for h in enemy.top_heroes if h.hero_id == 1036)

        self.assertTrue(hela.is_lord)
        self.assertEqual(hela.icon_url, "local://heroes/lord/hela.png")
        self.assertFalse(spidey.is_lord)
        self.assertEqual(spidey.icon_url, "local://heroes/normal/spider-man.png")

        analysis = analyze_bans(game)
        self.assertEqual(analysis.primary_bans[0].hero_id, 1024)
        self.assertEqual(analysis.primary_bans[0].icon_url, "local://heroes/lord/hela.png")
        self.assertEqual(analysis.primary_bans[1].hero_id, 1036)
        self.assertEqual(analysis.primary_bans[1].icon_url, "local://heroes/normal/spider-man.png")


if __name__ == "__main__":
    unittest.main()
