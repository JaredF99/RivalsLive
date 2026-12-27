"""Tests for Tab-scoreboard hero detection, row matching, manual override, and UI layout."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw, ImageEnhance

from app.config import AppConfig, ConfigManager
from app.constants import ASSETS_DIR, get_hero
from app.models import parse_live_game
from app.sample_data import build_sample_current_picks, build_sample_state
from app.scoreboard import (
    ENEMY_PORTRAIT_X,
    LORD_ZOOM_CROP,
    NUM_ROWS,
    ROW_H,
    ROW_STRIDE,
    ROW_Y0,
    SCOREBOARD_CROP_REF,
    YOUR_PORTRAIT_X,
    CurrentHeroPick,
    HeroMatch,
    HeroPortraitMatcher,
    ScoreboardAnalyzer,
    ScoreboardScanResult,
    ScoreboardScannerWorker,
    assign_team_rows_to_members,
    capture_scoreboard_frame,
    is_marvel_rivals_window_title,
    is_scoreboard_visible,
    name_similarity,
    normalize_player_name,
    portrait_box,
    project_box,
)


def _composite_hero(slug: str, kind: str, bg_rgb: tuple[int, int, int], zoomed_lord: bool = False, ace: bool = False) -> Image.Image:
    path = ASSETS_DIR / "heroes" / kind / f"{slug}.png"
    src = Image.open(path).convert("RGBA")
    if zoomed_lord:
        aw, ah = src.size
        src = src.crop((LORD_ZOOM_CROP[0] * aw, LORD_ZOOM_CROP[1] * ah, LORD_ZOOM_CROP[2] * aw, LORD_ZOOM_CROP[3] * ah))
    src = src.resize((70, 70), Image.Resampling.BILINEAR)
    bg = Image.new("RGBA", (70, 70), bg_rgb + (255,))
    out = Image.alpha_composite(bg, src).convert("RGB")
    if ace:
        draw = ImageDraw.Draw(out)
        draw.polygon([(0, 0), (36, 0), (0, 36)], fill=(235, 190, 65))
    return out


def _make_unknown_tile(ace: bool = False) -> Image.Image:
    tile = Image.new("RGB", (70, 70), (96, 42, 27))
    draw = ImageDraw.Draw(tile)
    draw.ellipse((18, 12, 52, 46), fill=(72, 28, 18))
    draw.rectangle((14, 44, 56, 69), fill=(72, 28, 18))
    draw.text((31, 22), "?", fill=(145, 102, 85))
    if ace:
        draw.polygon([(0, 0), (36, 0), (0, 36)], fill=(235, 190, 65))
    return tile


def _build_synthetic_scoreboard(
    your_slots: list[tuple[str, str, bool, bool]],
    enemy_slots: list[tuple[str, str, bool, bool] | None],
    left_rgb: tuple[int, int, int] = (38, 46, 74),
    right_rgb: tuple[int, int, int] = (76, 44, 40),
) -> Image.Image:
    img = Image.new("RGB", (1920, 1080), (14, 16, 20))
    draw = ImageDraw.Draw(img)
    # Header divider line at y=287
    draw.rectangle((173, 286, 1747, 288), fill=(110, 118, 125))
    for row in range(NUM_ROWS):
        y0 = int(ROW_Y0 + row * ROW_STRIDE)
        y1 = y0 + int(ROW_H) - 1
        draw.rectangle((173, y0, 955, y1), fill=left_rgb)
        draw.rectangle((960, y0, 1747, y1), fill=right_rgb)
        if row < len(your_slots):
            slug, kind, zoomed, ace = your_slots[row]
            bg = (195, 138, 68) if kind == "lord" else left_rgb
            img.paste(_composite_hero(slug, kind, bg, zoomed_lord=zoomed, ace=ace), (int(YOUR_PORTRAIT_X[0]), y0))
        if row < len(enemy_slots):
            spec = enemy_slots[row]
            if spec is None:
                img.paste(_make_unknown_tile(ace=(row == 1)), (int(ENEMY_PORTRAIT_X[0]), y0))
            else:
                slug, kind, zoomed, ace = spec
                bg = (195, 138, 68) if kind == "lord" else right_rgb
                img.paste(_composite_hero(slug, kind, bg, zoomed_lord=zoomed, ace=ace), (int(ENEMY_PORTRAIT_X[0]), y0))
    return img


class ScoreboardMatcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.matcher = HeroPortraitMatcher()
        cls.matcher.ensure_loaded()

    def test_matches_normal_portraits_on_both_team_backgrounds(self) -> None:
        for slug, expected_id in [
            ("bruce-banner", 1011),
            ("winter-soldier", 1041),
            ("psylocke", 1048),
            ("nightcrawler", 1068),
            ("luna-snow", 1031),
        ]:
            for bg in ((38, 46, 74), (76, 44, 40)):
                crop = _composite_hero(slug, "normal", bg)
                m = self.matcher.match_portrait(crop)
                self.assertIsNotNone(m, f"Failed to match {slug} on bg={bg}")
                assert m is not None
                self.assertEqual(m.hero_id, expected_id)
                self.assertGreaterEqual(m.score, 0.80)

    def test_matches_zoomed_lord_portraits_with_ace_ribbon_and_gold_bg(self) -> None:
        for slug, expected_id in [
            ("doctor-strange", 1018),
            ("deadpool", 1057),
            ("hela", 1024),
            ("spider-man", 1036),
        ]:
            crop = _composite_hero(slug, "lord", (215, 150, 70), zoomed_lord=True, ace=True)
            m = self.matcher.match_portrait(crop)
            self.assertIsNotNone(m, f"Failed to match Lord+ACE {slug}")
            assert m is not None
            self.assertEqual(m.hero_id, expected_id)
            self.assertTrue(m.is_lord)

    def test_matches_dimmed_desaturated_dead_portraits(self) -> None:
        for slug, kind, zoomed, expected_id in [
            ("bruce-banner", "normal", False, 1011),
            ("doctor-strange", "lord", True, 1018),
            ("winter-soldier", "normal", False, 1041),
            ("deadpool", "lord", True, 1057),
        ]:
            crop = _composite_hero(slug, kind, (38, 46, 74), zoomed_lord=zoomed, ace=(kind == "lord"))
            dead = ImageEnhance.Color(ImageEnhance.Brightness(crop).enhance(0.45)).enhance(0.25)
            m = self.matcher.match_portrait(dead)
            self.assertIsNotNone(m, f"Failed to match dead {slug}")
            assert m is not None
            self.assertEqual(m.hero_id, expected_id)

    def test_rejects_unrevealed_question_mark_tiles_including_ace(self) -> None:
        for ace in (False, True):
            tile = _make_unknown_tile(ace=ace)
            self.assertIsNone(self.matcher.match_portrait(tile))

    def test_visibility_standard_colorblind_and_non_scoreboard(self) -> None:
        sb = _build_synthetic_scoreboard(
            [("bruce-banner", "normal", False, False)] * 6,
            [None] * 6,
        )
        ok, reason = is_scoreboard_visible(sb)
        self.assertTrue(ok)
        self.assertEqual(reason, "standard_tint")

        # Colorblind palette (green left, purple right — neither blue-left nor red-right)
        cb = _build_synthetic_scoreboard(
            [("bruce-banner", "normal", False, False)] * 6,
            [None] * 6,
            left_rgb=(40, 100, 45),
            right_rgb=(95, 45, 110),
        )
        ok_cb, reason_cb = is_scoreboard_visible(cb)
        self.assertTrue(ok_cb)
        self.assertEqual(reason_cb, "divider_and_bands")

        # Dark gameplay / menu frame without scoreboard
        dark = Image.new("RGB", (1920, 1080), (18, 22, 26))
        ok_dark, _ = is_scoreboard_visible(dark)
        self.assertFalse(ok_dark)

    def test_center_anchored_projection_scales_1440p_and_ultrawide(self) -> None:
        # 1920x1080 matches reference 1:1
        self.assertEqual(portrait_box("your", 0, 1920, 1080), (207, 296, 277, 366))
        # 2560x1440 scales by 4/3
        b1440 = portrait_box("your", 0, 2560, 1440)
        self.assertEqual(b1440, (276, 395, 369, 488))
        # 3440x1440 ultrawide centers horizontally (+440px shift compared to 2560x1440)
        buw = portrait_box("your", 0, 3440, 1440)
        self.assertEqual(buw[1], b1440[1])
        self.assertEqual(buw[3], b1440[3])
        self.assertEqual(buw[0] - b1440[0], (3440 - 2560) // 2)
        self.assertEqual(project_box(960, 540, 960, 540, 3440, 1440)[:2], (1720, 720))


class ScoreboardAssignmentTests(unittest.TestCase):
    def _sample_live(self) -> object:
        raw = {
            "start_time": 1798365000,
            "players": {
                "1": {"uid": "1", "name": "goblinsarereal", "side": 0, "rank": {"level": 19, "score": 4890}, "top_heroes": [{"hero_id": 1011, "wins": 10, "losses": 4}]},
                "2": {"uid": "2", "name": "Kìryü", "side": 0, "rank": {"level": 19, "score": 4860}, "top_heroes": [{"hero_id": 1018, "wins": 12, "losses": 6}]},
                "3": {"uid": "3", "name": "BlackFatigue", "side": 0, "rank": {"level": 19, "score": 4850}, "top_heroes": [{"hero_id": 1041, "wins": 14, "losses": 5}]},
                "4": {"uid": "4", "name": "Doki Darling.", "side": 0, "rank": {"level": 19, "score": 4840}, "top_heroes": [{"hero_id": 1048, "wins": 10, "losses": 6}]},
                "5": {"uid": "5", "name": "Mc Gabbz", "side": 0, "rank": {"level": 19, "score": 4830}, "top_heroes": [{"hero_id": 1057, "wins": 9, "losses": 6}]},
                "6": {"uid": "6", "name": "Motavia", "side": 0, "rank": {"level": 19, "score": 4820}, "top_heroes": [{"hero_id": 1068, "wins": 8, "losses": 5}]},
                "11": {"uid": "11", "name": "Joored_", "side": 1, "rank": {"level": 19, "score": 4880}, "top_heroes": [{"hero_id": 1037, "wins": 10, "losses": 5}]},
                "12": {"uid": "12", "name": "Łęlouch", "side": 1, "rank": {"level": 19, "score": 4870}, "top_heroes": [{"hero_id": 1036, "wins": 12, "losses": 4}]},
                "13": {"uid": "13", "name": "yssupaggin", "side": 1, "rank": {"level": 19, "score": 4860}, "top_heroes": [{"hero_id": 1024, "wins": 11, "losses": 5}]},
                "14": {"uid": "14", "name": "Doughboy1017", "side": 1, "rank": {"level": 19, "score": 4850}, "top_heroes": [{"hero_id": 1031, "wins": 10, "losses": 5}]},
                "15": {"uid": None, "name": None, "side": 1, "rank": {"level": 19, "score": 4840}, "proficiency": [{"hero_id": 1051, "level": 34, "points": 820}]},
                "16": {"uid": None, "name": None, "side": 1, "rank": {"level": 19, "score": 4830}, "proficiency": [{"hero_id": 1050, "level": 28, "points": 640}]},
            },
        }
        return parse_live_game(raw, current_uid="3", fetched_at=1000.0)

    def test_unicode_normalization_and_fuzzy_similarity(self) -> None:
        self.assertEqual(normalize_player_name("Łęlouch"), "lelouch")
        self.assertEqual(normalize_player_name("Doki Darling."), "dokidarling")
        # Cyrillic visual homoglyph ('аpollo' with Cyrillic U+0430) must match ASCII 'apollo'!
        self.assertEqual(normalize_player_name("\u0430pollo"), "apollo")
        self.assertEqual(name_similarity("apollo", "\u0430pollo"), 1.0)
        self.assertEqual(name_similarity("Lelouch", "Łęlouch"), 1.0)
        self.assertGreaterEqual(name_similarity("IQryü", "Kìryü"), 0.50)

    def test_swapped_team_orientation_quick_play_backfill_and_lord_cloak_dagger(self) -> None:
        # Mirrors real Bifrost Garden QP backfill where user replaced HollowBle on side 2,
        # so /live placed side 1 in teams[0] and side 2 (apollo/Leviathan 4K/etc.) in teams[1]!
        raw = {
            "start_time": 1798367700,
            "players": {
                "1": {"uid": "101", "name": "fwValid", "side": 1, "rank": {"level": 8, "score": 3700}},
                "2": {"uid": "102", "name": "Thanklessjob", "side": 1, "rank": {"level": 11, "score": 4000}},
                "3": {"uid": "103", "name": "Espada -6", "side": 1, "rank": {"level": 15, "score": 4400}},
                "4": {"uid": "104", "name": "GojosPocketPet", "side": 1, "rank": {"level": 9, "score": 3800}},
                "5": {"uid": "105", "name": "Cxnjurings<3", "side": 1, "rank": {"level": 4, "score": 3300}},
                "6": {"uid": "106", "name": "Topper57", "side": 1, "rank": {"level": 12, "score": 4100}},
                "7": {"uid": "201", "name": "Leviathan 4K", "side": 2, "rank": {"level": 12, "score": 4100}},
                "8": {"uid": "202", "name": "scxrxcs", "side": 2, "rank": {"level": 17, "score": 4600}},
                "9": {"uid": "203", "name": "tulip<3.", "side": 2, "rank": {"level": 1, "score": 3000}},
                "10": {"uid": "204", "name": "HollowBle", "side": 2, "rank": {"level": 7, "score": 3600}},
                "11": {"uid": "205", "name": "goodgirls.", "side": 2, "rank": {"level": 13, "score": 4200}},
                "12": {"uid": "206", "name": "\u0430pollo", "side": 2, "rank": {"level": 8, "score": 3700}},
            },
        }
        live = parse_live_game(raw, current_uid="999999999", fetched_at=1000.0)

        # Build scoreboard where YOUR TEAM (left) has side 2 players (incl. apollo on Hela + ACE,
        # Leviathan 4K on Lord Dagger solo portrait!) and ENEMY TEAM (right) has side 1 players!
        sb = _build_synthetic_scoreboard(
            [
                ("emma-frost", "normal", False, False),
                ("hela", "normal", False, True),
                ("magik", "normal", False, False),
                ("psylocke", "normal", False, False),
                ("cloak-dagger", "lord", False, False),
                ("jubilee", "lord", True, False),
            ],
            [None] * 6,
        )
        # Paste Lord Dagger solo sub-crop onto YOUR row 4 (Leviathan 4K) matching real in-game Tab
        cd_lord = Image.open(ASSETS_DIR / "heroes" / "lord" / "cloak-dagger.png").convert("RGBA")
        aw, ah = cd_lord.size
        dagger_sub = cd_lord.crop((0.41 * aw, 0.12 * ah, 1.08 * aw, 0.79 * ah)).resize((70, 70), Image.Resampling.BILINEAR)
        bg = Image.new("RGBA", (70, 70), (38, 46, 74, 255))
        sb.paste(Image.alpha_composite(bg, dagger_sub).convert("RGB"), (int(YOUR_PORTRAIT_X[0]), int(ROW_Y0 + 4 * ROW_STRIDE)))

        ocr_map = {
            ("your", 0): "BlackFatigue",
            ("your", 1): "apollo",
            ("your", 2): "goodgirls.",
            ("your", 3): "tulip<3.",
            ("your", 4): "Leviathan 4K",
            ("your", 5): "scxrxcs",
            ("enemy", 0): "Thanklessjob",
            ("enemy", 1): "Espada -6",
            ("enemy", 2): "Topper57",
            ("enemy", 3): "fwValid",
            ("enemy", 4): "GojosPocketPet",
            ("enemy", 5): "Cxnjurings<3",
        }
        analyzer = ScoreboardAnalyzer(ocr_fn=lambda _img: ocr_map)
        res = analyzer.analyze_image(sb, live, now=500.0)
        self.assertTrue(res.scoreboard_visible)
        self.assertTrue(analyzer._teams_swapped)
        self.assertEqual(len(res.row_map), 12)
        self.assertEqual(res.mapped_picks["12"].hero_id, 1024)  # аpollo -> Hela!
        self.assertEqual(res.mapped_picks["7"].hero_id, 1025)   # Leviathan 4K -> Cloak & Dagger!
        self.assertEqual(res.mapped_picks["11"].hero_id, 1029)  # goodgirls. -> Magik!
        self.assertEqual(res.mapped_picks["9"].hero_id, 1048)   # tulip<3. -> Psylocke!
        self.assertEqual(res.mapped_picks["8"].hero_id, 1064)   # scxrxcs -> Jubilee!
        self.assertEqual(res.mapped_picks["10"].hero_id, 1053)  # backfill row 0 -> HollowBle slot!

    def test_optimal_assignment_with_unicode_ocr_typos_and_hidden_players(self) -> None:
        live = self._sample_live()
        your_team, enemy_team = live.teams[0], live.teams[1]

        your_ocr = {
            0: "goblinsarereal",
            1: "IQryü",
            2: "BlackFatigue",
            3: "Doki Darling.",
            4: "Mc Gabbz",
            5: "Motavia",
        }
        your_map = assign_team_rows_to_members(your_team.members, your_ocr, {})
        self.assertEqual(your_map, {0: "1", 1: "2", 2: "3", 3: "4", 4: "5", 5: "6"})

        # Enemy team has 2 hidden players (15=The Thing, 16=Invisible Woman) disambiguated by hero affinity
        enemy_ocr = {
            0: "Joored_",
            1: "Lelouch",
            2: "yssupaggin",
            3: "Doughboy1017",
            4: "HiddenOne",
            5: "HiddenTwo",
        }
        enemy_heroes = {
            4: HeroMatch(1050, "Invisible Woman", "invisible-woman", 0.92, 0.91, 0.45),
            5: HeroMatch(1051, "The Thing", "the-thing", 0.93, 0.92, 0.46),
        }
        enemy_map = assign_team_rows_to_members(enemy_team.members, enemy_ocr, enemy_heroes)
        self.assertEqual(enemy_map[0], "11")
        self.assertEqual(enemy_map[1], "12")
        self.assertEqual(enemy_map[2], "13")
        self.assertEqual(enemy_map[3], "14")
        self.assertEqual(enemy_map[4], "16")  # Invisible Woman affinity -> entry 16
        self.assertEqual(enemy_map[5], "15")  # The Thing affinity -> entry 15

    def test_analyzer_runs_ocr_every_frame_and_tracks_midmatch_row_reshuffles(self) -> None:
        live = self._sample_live()
        ocr_calls = 0

        # Frame 1 row order: goblinsarereal, Kìryü, BlackFatigue, Doki Darling., Mc Gabbz, Motavia
        ocr_frame_1 = {
            ("your", 0): "goblinsarereal",
            ("your", 1): "IQryü",
            ("your", 2): "BlackFatigue",
            ("your", 3): "Doki Darling.",
            ("your", 4): "Mc Gabbz",
            ("your", 5): "Motavia",
            ("enemy", 0): "Joored_",
            ("enemy", 1): "Lelouch",
            ("enemy", 2): "yssupaggin",
            ("enemy", 3): "Doughboy1017",
            ("enemy", 4): "SecretA",
            ("enemy", 5): "SecretB",
        }
        # Frame 2 row order: Marvel Rivals re-sorts rows after role/hero swaps (cyclic shift
        # across rows 1/2/3/4 matching the Bowom / Mc Gabbz / BlackFatigue swap scenario!)
        ocr_frame_2 = {
            ("your", 0): "goblinsarereal",
            ("your", 1): "Mc Gabbz",
            ("your", 2): "Doki Darling.",
            ("your", 3): "BlackFatigue",
            ("your", 4): "IQryü",
            ("your", 5): "Motavia",
            ("enemy", 0): "yssupaggin",
            ("enemy", 1): "Joored_",
            ("enemy", 2): "Lelouch",
            ("enemy", 3): "Doughboy1017",
            ("enemy", 4): "SecretA",
            ("enemy", 5): "SecretB",
        }
        active_ocr = {"map": ocr_frame_1}

        def fake_ocr(_img: Image.Image) -> dict[tuple[str, int], str]:
            nonlocal ocr_calls
            ocr_calls += 1
            return active_ocr["map"]

        analyzer = ScoreboardAnalyzer(ocr_fn=fake_ocr)

        # Scan 1: enemies still unrevealed (?) except Your Team
        sb1 = _build_synthetic_scoreboard(
            [
                ("bruce-banner", "normal", False, False),
                ("doctor-strange", "lord", True, True),
                ("winter-soldier", "normal", False, False),
                ("psylocke", "normal", False, False),
                ("deadpool", "lord", True, False),
                ("nightcrawler", "normal", False, False),
            ],
            [None] * 6,
        )
        res1 = analyzer.analyze_image(sb1, live, now=100.0)
        self.assertTrue(res1.scoreboard_visible)
        self.assertTrue(res1.ocr_used)
        self.assertEqual(ocr_calls, 1)
        self.assertEqual(res1.mapped_picks["1"].hero_id, 1011)
        self.assertEqual(res1.mapped_picks["2"].hero_id, 1018)
        self.assertTrue(res1.mapped_picks["2"].is_lord)
        self.assertEqual(res1.mapped_picks["3"].hero_id, 1041)
        self.assertEqual(res1.mapped_picks["5"].hero_id, 1057)
        self.assertNotIn("11", res1.mapped_picks)

        # Scan 2: Roles change -> rows reshuffle + enemies reveal! Every player MUST match their
        # OWN name on THAT row (never reusing Scan 1's cached row indices!).
        active_ocr["map"] = ocr_frame_2
        sb2 = _build_synthetic_scoreboard(
            [
                ("bruce-banner", "normal", False, False),  # row 0: goblinsarereal -> Hulk
                ("iron-fist", "normal", False, False),     # row 1: Mc Gabbz -> Iron Fist
                ("psylocke", "normal", False, False),      # row 2: Doki Darling. -> Psylocke
                ("winter-soldier", "normal", False, False),# row 3: BlackFatigue -> Winter Soldier
                ("hela", "lord", True, True),              # row 4: Kìryü -> Lord+ACE Hela
                ("nightcrawler", "normal", False, False),  # row 5: Motavia -> Nightcrawler
            ],
            [
                ("hela", "normal", False, False),          # row 0: yssupaggin -> Hela
                ("magneto", "normal", False, False),       # row 1: Joored_ -> Magneto
                ("spider-man", "lord", True, True),        # row 2: Łęlouch -> Lord+ACE Spider-Man
                ("luna-snow", "normal", False, False),     # row 3: Doughboy1017 -> Luna Snow
                ("invisible-woman", "normal", False, False),
                ("the-thing", "normal", False, False),
            ],
        )
        res2 = analyzer.analyze_image(sb2, live, now=125.0)
        self.assertTrue(res2.scoreboard_visible)
        self.assertTrue(res2.ocr_used)
        self.assertEqual(ocr_calls, 2)
        self.assertEqual(res2.detected_count, 12)
        # Verify reordered Your Team matches by name, NOT stale Scan 1 row index!
        self.assertEqual(res2.mapped_picks["1"].hero_id, 1011)   # goblinsarereal -> Hulk
        self.assertEqual(res2.mapped_picks["5"].hero_id, 1052)   # Mc Gabbz -> Iron Fist
        self.assertEqual(res2.mapped_picks["4"].hero_id, 1048)   # Doki Darling. -> Psylocke
        self.assertEqual(res2.mapped_picks["3"].hero_id, 1041)   # BlackFatigue -> Winter Soldier
        self.assertEqual(res2.mapped_picks["2"].hero_id, 1024)   # Kìryü -> Hela (Lord)
        self.assertTrue(res2.mapped_picks["2"].is_lord)
        self.assertEqual(res2.mapped_picks["6"].hero_id, 1068)   # Motavia -> Nightcrawler
        # Verify reordered Enemy Team matches by name too!
        self.assertEqual(res2.mapped_picks["13"].hero_id, 1024)  # yssupaggin -> Hela
        self.assertEqual(res2.mapped_picks["11"].hero_id, 1037)  # Joored_ -> Magneto
        self.assertEqual(res2.mapped_picks["12"].hero_id, 1036)  # Łęlouch -> Lord+ACE Spider-Man
        self.assertEqual(res2.mapped_picks["14"].hero_id, 1031)  # Doughboy1017 -> Luna Snow

        # Scan 3: Even after all 12 rows mapped previously, OCR STILL runs on every frame!
        res3 = analyzer.analyze_image(sb2, live, now=140.0)
        self.assertTrue(res3.ocr_used)
        self.assertEqual(ocr_calls, 3)
        self.assertEqual(res3.detected_count, 12)

        # Scan 4: If OCR transiently returns empty {}, analyzer MUST NOT guess stale rows!
        active_ocr["map"] = {}
        res4 = analyzer.analyze_image(sb2, live, now=155.0)
        self.assertTrue(res4.scoreboard_visible)
        self.assertEqual(res4.mapped_picks, {})


class ScannerWorkerAndConfigTests(unittest.TestCase):
    def test_config_persists_auto_scan_scoreboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = ConfigManager(Path(tmp) / "config.json")
            cfg = AppConfig(auto_scan_scoreboard=False, text_scale=1.5)
            mgr.save(cfg)
            loaded = mgr.load()
            self.assertFalse(loaded.auto_scan_scoreboard)
            self.assertEqual(loaded.text_scale, 1.5)

    def test_worker_continuously_scans_all_game_without_requiring_tab_key_and_detects_swaps(self) -> None:
        sample_state = build_sample_state()
        assert sample_state.live_game is not None
        got_first = threading.Event()
        got_swap = threading.Event()
        results: list[ScoreboardScanResult] = []

        dark = Image.new("RGB", (1920, 1080), (14, 16, 20))
        sb_hela = _build_synthetic_scoreboard(
            [("hela", "lord", True, False)] * 6,
            [None] * 6,
        )
        sb_ironman = _build_synthetic_scoreboard(
            [("iron-man", "normal", False, False)] * 6,
            [None] * 6,
        )

        # Also exercise pre-cropped scoreboard region coordinates!
        crop_box = project_box(*SCOREBOARD_CROP_REF, 1920, 1080)
        origin = (crop_box[0], crop_box[1])

        def _crop_frame(full_img: Image.Image) -> tuple[Image.Image, tuple[int, int], tuple[int, int]]:
            return (full_img.crop(crop_box), origin, (1920, 1080))

        screen_state = {"frame": _crop_frame(dark)}

        analyzer = ScoreboardAnalyzer(
            ocr_fn=lambda _img: {("your", 0): "You (Sample)"}
        )

        def _on_res(r: ScoreboardScanResult) -> None:
            results.append(r)
            if r.mapped_picks.get("1001") and r.mapped_picks["1001"].hero_id == 1024:
                got_first.set()
            if r.mapped_picks.get("1001") and r.mapped_picks["1001"].hero_id == 1034:
                got_swap.set()

        # tab_down_fn ALWAYS returns False (simulating elevated game / UIPI or rebound scoreboard key!)
        worker = ScoreboardScannerWorker(
            on_result=_on_res,
            analyzer=analyzer,
            frame_capture_fn=lambda: screen_state["frame"],
            tab_down_fn=lambda: False,
            enabled=True,
            poll_interval=0.06,
            rescan_interval=0.25,
        )
        worker.update_live_context(sample_state.live_game, active_match=True)
        worker.start()
        try:
            # Gameplay frame (no scoreboard) -> should emit zero results
            time.sleep(0.18)
            self.assertEqual(len(results), 0)

            # Tab scoreboard appears on monitor -> detected automatically WITHOUT VK_TAB!
            screen_state["frame"] = _crop_frame(sb_hela)
            self.assertTrue(got_first.wait(timeout=2.5))
            self.assertEqual(results[-1].mapped_picks["1001"].hero_id, 1024)

            # Scoreboard closes, player swaps to Iron Man, scoreboard re-opens -> detected immediately!
            screen_state["frame"] = _crop_frame(dark)
            time.sleep(0.14)
            screen_state["frame"] = _crop_frame(sb_ironman)
            self.assertTrue(got_swap.wait(timeout=2.5))
            self.assertEqual(results[-1].mapped_picks["1001"].hero_id, 1034)
        finally:
            worker.stop()

    def test_window_title_filter_excludes_browsers_and_live_gdi_capture_returns_image(self) -> None:
        self.assertTrue(is_marvel_rivals_window_title("Marvel Rivals  "))
        self.assertTrue(is_marvel_rivals_window_title("Marvel Rivals"))
        self.assertFalse(is_marvel_rivals_window_title("Rivals Data - Marvel Rivals Tracker - Google Chrome"))
        self.assertFalse(is_marvel_rivals_window_title("Rivals Live"))

        # Verify 64-bit Win32 GDI scoreboard capture works cleanly on Windows
        import os

        if os.name == "nt":
            frame = capture_scoreboard_frame()
            self.assertIsNotNone(frame)
            assert frame is not None
            img, origin, full_sz = frame
            self.assertGreater(img.width, 300)
            self.assertGreater(img.height, 150)
            self.assertGreaterEqual(full_sz[0], 640)
            self.assertGreaterEqual(full_sz[1], 360)


class LivePicksUiIntegrationTests(unittest.TestCase):
    def test_ui_renders_instantly_without_picker_at_820_and_920_at_150_scale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = ConfigManager(Path(tmp) / "config.json")
            mgr.save(AppConfig(geometry="920x700+2040+40", text_scale=1.5, auto_scan_scoreboard=True))

            with mock.patch("app.ui.LivePollerWorker") as mock_poller_cls, \
                 mock.patch("app.ui.ScoreboardScannerWorker") as mock_scanner_cls, \
                 mock.patch("app.ui.check_for_update_async"):
                mock_poller_cls.return_value = mock.MagicMock()
                mock_scanner_cls.return_value = mock.MagicMock()

                from app.ui import RivalsLiveApp

                app = RivalsLiveApp(config_manager=mgr)
                try:
                    sample_state = build_sample_state()
                    assert sample_state.live_game is not None

                    # Apply live match state: no picker buttons ('+'), read-only '-' when undetected
                    app._apply_state(sample_state)
                    app.root.update()
                    plus_items = [
                        iid for iid in app.canvas.find_all()
                        if app.canvas.type(iid) == "text" and app.canvas.itemcget(iid, "text") == "+"
                    ]
                    self.assertEqual(len(plus_items), 0, "Now column should not render clickable '+' picker slots")

                    # Incoming Tab auto-scan populates picks & paints ALL local hero icons synchronously (0 pending!)
                    match_key = (sample_state.live_game.uid, sample_state.live_game.start_time_seconds)
                    scan = ScoreboardScanResult(
                        match_key=match_key,
                        scoreboard_visible=True,
                        rows=(),
                        mapped_picks={
                            "1001": CurrentHeroPick(hero_id=1024, source="auto", updated_at=time.time()),
                            "1002": CurrentHeroPick(hero_id=1048, source="auto", updated_at=time.time()),
                            "2001": CurrentHeroPick(hero_id=1036, source="auto", updated_at=time.time(), is_lord=True),
                        },
                        row_map={},
                        detected_count=3,
                        ocr_used=True,
                        elapsed_ms=90.0,
                        timestamp=time.time(),
                    )
                    app._handle_scan_result(scan)
                    self.assertEqual(app._real_current_picks["1001"].hero_id, 1024)
                    self.assertEqual(app._real_current_picks["1002"].hero_id, 1048)
                    self.assertEqual(app._real_current_picks["2001"].hero_id, 1036)

                    # Every local:// hero portrait must be synchronously cached on frame 1 (zero placeholder delay!)
                    pending_local = [k for k in app._pending_canvas_icons if k[0].startswith("local://")]
                    self.assertEqual(pending_local, [])

                    # Hero swap updates immediately on next scan
                    swap_scan = ScoreboardScanResult(
                        match_key=match_key,
                        scoreboard_visible=True,
                        rows=(),
                        mapped_picks={
                            "1001": CurrentHeroPick(hero_id=1034, source="auto", updated_at=time.time()),
                        },
                        row_map={},
                        detected_count=1,
                        ocr_used=False,
                        elapsed_ms=45.0,
                        timestamp=time.time(),
                    )
                    app._handle_scan_result(swap_scan)
                    self.assertEqual(app._real_current_picks["1001"].hero_id, 1034)
                    self.assertEqual(app._real_current_picks["1002"].hero_id, 1048)  # unaffected slot retained

                    # Verify counter-pick lookup for live enemy Spider-Man (1036)
                    counters = app._counter_names_for_hero(1036)
                    self.assertTrue(len(counters) > 0)

                    # Verify canvas renders cleanly at 820px and 920px widths with text_scale=1.5
                    # including player level pills ('Lv68', 'Lv94', etc.) right of player names without colliding with Now
                    for w in (820, 920):
                        app.root.geometry(f"{w}x700+2040+40")
                        app.root.update()
                        app._redraw_canvas(preserve_scroll=False)
                        app.root.update()
                        self.assertGreater(len(app.canvas.find_all()), 50)
                        # Confirm player account levels render to the right of player names & left of Now
                        now_hdr_ids = [
                            iid for iid in app.canvas.find_all()
                            if app.canvas.type(iid) == "text" and app.canvas.itemcget(iid, "text") == "Now"
                        ]
                        self.assertGreaterEqual(len(now_hdr_ids), 2)
                        now_bb = app.canvas.bbox(now_hdr_ids[0])
                        assert now_bb is not None
                        now_center_x = (now_bb[0] + now_bb[2]) // 2
                        now_slot_left = now_center_x - 19

                        lvl_items = [
                            iid for iid in app.canvas.find_all()
                            if app.canvas.type(iid) == "text"
                            and app.canvas.itemcget(iid, "text") in ("Lv68", "Lv54", "Lv94", "Lv77")
                        ]
                        self.assertGreaterEqual(len(lvl_items), 4, f"Missing player level pills at width={w}")
                        for lid in lvl_items:
                            lbb = app.canvas.bbox(lid)
                            assert lbb is not None
                            self.assertLess(
                                lbb[2],
                                now_slot_left,
                                f"Level pill {app.canvas.itemcget(lid, 'text')} overlaps Now slot at width={w}",
                            )

                        # Confirm Top Heroes shows hero proficiency level directly below winrate (e.g. 80% over Lv28)
                        wr_80 = [
                            iid for iid in app.canvas.find_all()
                            if app.canvas.type(iid) == "text" and app.canvas.itemcget(iid, "text") == "80%"
                        ]
                        lv_28 = [
                            iid for iid in app.canvas.find_all()
                            if app.canvas.type(iid) == "text" and app.canvas.itemcget(iid, "text") == "Lv28"
                        ]
                        self.assertGreaterEqual(len(wr_80), 1)
                        self.assertGreaterEqual(len(lv_28), 1)
                        bb_wr = app.canvas.bbox(wr_80[0])
                        bb_lv = app.canvas.bbox(lv_28[0])
                        assert bb_wr is not None and bb_lv is not None
                        self.assertAlmostEqual(bb_wr[0], bb_lv[0], delta=4)
                        self.assertGreater(bb_lv[1], bb_wr[1])

                        hdr_items = [
                            iid for iid in app.canvas.find_all()
                            if app.canvas.type(iid) == "text"
                            and app.canvas.itemcget(iid, "text") in ("Now", "Current Rank", "Rank", "Peak (All)", "Peak", "Comp WR", "WR", "Streak", "Top Heroes")
                        ]
                        by_y: dict[int, list[tuple[int, int, str]]] = {}
                        for iid in hdr_items:
                            bb = app.canvas.bbox(iid)
                            if bb is None:
                                continue
                            y_key = round(bb[1] / 10) * 10
                            by_y.setdefault(y_key, []).append((bb[0], bb[2], app.canvas.itemcget(iid, "text")))
                        self.assertGreaterEqual(len(by_y), 2)
                        for row_boxes in by_y.values():
                            row_boxes.sort()
                            for a, b in zip(row_boxes, row_boxes[1:]):
                                self.assertLess(
                                    a[1],
                                    b[0],
                                    f"Header overlap at width={w} scale=1.5: {a} overlaps {b}",
                                )

                    # Verify Sample UI pre-populates sample picks & hovers and renders hover warning badges
                    app._toggle_sample_mode()
                    self.assertEqual(len(app._current_picks), len(build_sample_current_picks()))
                    self.assertGreaterEqual(len(app._teammate_hovers), 2)
                    # Default mode is "warn" -> warning triangle badge tag should appear on Ban #1 (Spider-Man)
                    warn_items = app.canvas.find_withtag("hover_warn_0")
                    self.assertGreater(len(warn_items), 0, "Expected hover warning badge on Ban #1 in Sample UI")

                    # Switching to "avoid" hides Spider-Man from Top 4 Bans & clears hover_warn_0
                    app.config.ban_weights.teammate_hover_mode = "avoid"
                    app._redraw_canvas(preserve_scroll=False)
                    self.assertEqual(len(app.canvas.find_withtag("hover_warn_0")), 0)
                    app.config.ban_weights.teammate_hover_mode = "warn"

                    app._toggle_sample_mode()
                    self.assertEqual(app._current_picks["1001"].hero_id, 1034)

                    # Verify match change clears live picks and hovers
                    new_state = build_sample_state(now=time.time() + 600)
                    app._apply_state(new_state)
                    self.assertEqual(len(app._real_current_picks), 0)
                    self.assertEqual(len(app._current_picks), 0)
                    self.assertEqual(len(app._real_teammate_hovers), 0)
                    self.assertEqual(len(app._teammate_hovers), 0)
                finally:
                    app._on_close()

    def test_deadpool_tab_role_emblem_and_pick_ban_hover_detection(self) -> None:
        sample_state = build_sample_state()
        assert sample_state.live_game is not None
        live = sample_state.live_game

        # 1. Verify Deadpool role emblem classification on Tab (Vanguard->10571, Duelist->10572, Strategist->10573)
        sb_dp = _build_synthetic_scoreboard(
            [
                ("deadpool", "normal", False, False),
                ("deadpool", "lord", True, False),
                ("deadpool", "lord", True, False),
                ("psylocke", "normal", False, False),
                ("luna-snow", "normal", False, False),
                ("loki", "normal", False, False),
            ],
            [None] * 6,
        )
        # Paste official white-tinted role emblems in the exact Tab left role column (x=174..204, y=y0+19..y0+51)
        for row_idx, role_name in ((0, "vanguard"), (1, "duelist"), (2, "strategist")):
            role_im = Image.open(ASSETS_DIR / "roles" / f"{role_name}.png").convert("RGBA").resize((30, 32), Image.Resampling.BILINEAR)
            bg = Image.new("RGBA", (30, 32), (38, 46, 74, 255))
            # Tint emblem light blue like in-game Your Team row
            tinted = Image.new("RGBA", (30, 32), (140, 175, 255, 255))
            tinted.putalpha(role_im.getchannel("A"))
            comp = Image.alpha_composite(bg, tinted).convert("RGB")
            sb_dp.paste(comp, (174, int(ROW_Y0 + row_idx * ROW_STRIDE + 19)))

        ocr_dp = {
            ("your", 0): "GrootMain",
            ("your", 1): "OffTankFlex",
            ("your", 2): "You (Sample)",
            ("your", 3): "AllyDiveDPS",
            ("your", 4): "FlexSupport",
            ("your", 5): "LokiMain",
        }
        an = ScoreboardAnalyzer(ocr_fn=lambda _im: ocr_dp)
        res_dp = an.analyze_image(sb_dp, live, now=100.0)
        self.assertEqual(res_dp.mapped_picks["1003"].hero_id, 10571)  # Tankpool
        self.assertEqual(res_dp.mapped_picks["1004"].hero_id, 10572)  # DPSpool
        self.assertEqual(res_dp.mapped_picks["1001"].hero_id, 10573)  # Stratpool

        # 2. Verify Pick/Ban screen detection & OCR-anchored teammate hover recognition
        pb_img = Image.new("RGB", (1920, 1080), (16, 20, 30))
        # Paste Spider-Man (1036) next to AllyDiveDPS and Luna Snow (1031) next to FlexSupport
        spidey_tile = _composite_hero("spider-man", "normal", (28, 36, 56)).resize((72, 72), Image.Resampling.BILINEAR)
        luna_tile = _composite_hero("luna-snow", "normal", (28, 36, 56)).resize((72, 72), Image.Resampling.BILINEAR)
        pb_img.paste(spidey_tile, (72, 270))
        pb_img.paste(luna_tile, (72, 380))

        fake_lines = [
            (840, 42, 1080, 82, "BAN PHASE"),
            (154, 294, 310, 318, "AllyDiveDPS"),
            (154, 404, 305, 428, "FlexSupport"),
            (154, 514, 290, 538, "GrootMain"),  # No hover portrait beside GrootMain
        ]
        pb_res = an.analyze_pick_ban_image(pb_img, live, now=110.0, lines_fn=lambda _im: fake_lines)
        self.assertTrue(pb_res.scoreboard_visible)
        self.assertEqual(pb_res.mode, "pick_ban")
        self.assertEqual(pb_res.teammate_hovers["1002"].hero_id, 1036)  # AllyDiveDPS -> Spider-Man
        self.assertEqual(pb_res.teammate_hovers["1005"].hero_id, 1031)  # FlexSupport -> Luna Snow
        self.assertNotIn("1003", pb_res.teammate_hovers)

        # Normal gameplay frame with no Pick/Ban header or stacked names -> ignored cleanly
        dark_res = an.analyze_pick_ban_image(Image.new("RGB", (1920, 1080), (14, 16, 20)), live, lines_fn=lambda _im: [])
        self.assertFalse(dark_res.scoreboard_visible)
        self.assertEqual(dark_res.teammate_hovers, {})


if __name__ == "__main__":
    unittest.main()
