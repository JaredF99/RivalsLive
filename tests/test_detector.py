"""Unit tests for local Marvel Rivals UID detection."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from app.detector import detect_active_uid


class TestDetector(unittest.TestCase):
    def test_missing_directory_returns_none(self) -> None:
        uid, src, ts = detect_active_uid(Path(tempfile.gettempdir()) / "nonexistent_marvel_saved_xyz")
        self.assertIsNone(uid)
        self.assertIsNone(src)
        self.assertEqual(ts, 0.0)

    def test_picks_newest_uid_from_chat_txt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = {
                "1031103807": {"version": 0, "unread_ts": 1798007908052},
                "733244495": {"version": 0, "unread_ts": 1797349525499},
                "1985465866": {"version": 0, "unread_ts": 0},
            }
            (root / "chat.txt").write_text(json.dumps(chat), encoding="utf-8")

            uid, src, ts = detect_active_uid(root)
            self.assertEqual(uid, "1031103807")
            self.assertEqual(src, "chat.txt")
            self.assertAlmostEqual(ts, 1798007908.052, places=3)

    def test_prefers_newer_saved_config_over_older_chat_txt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "chat.txt").write_text(
                json.dumps({"1031103807": {"unread_ts": 1700000000000}}),
                encoding="utf-8",
            )
            cfg_file = root / "Saved" / "Config" / "733244495" / "MarvelUserSetting.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text("{}", encoding="utf-8")
            os.utime(cfg_file, (1750000000, 1750000000))

            uid, src, ts = detect_active_uid(root)
            self.assertEqual(uid, "733244495")
            self.assertEqual(src, "Saved/Config")
            self.assertEqual(ts, 1750000000.0)

    def test_account_switch_updates_winner_from_user_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_a = root / "Saved" / "Config" / "1031103807" / "MarvelUserSetting.json"
            cfg_a.parent.mkdir(parents=True)
            cfg_a.write_text("{}", encoding="utf-8")
            os.utime(cfg_a, (1750000000, 1750000000))

            uc_b = root / "user_configs" / "2052732535" / "navigation_red_dot"
            uc_b.parent.mkdir(parents=True)
            uc_b.write_text("data", encoding="utf-8")
            os.utime(uc_b, (1760000000, 1760000000))

            uid, src, _ts = detect_active_uid(root)
            self.assertEqual(uid, "2052732535")
            self.assertEqual(src, "user_configs")

    def test_handles_corrupt_chat_txt_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "chat.txt").write_text("{not valid json", encoding="utf-8")
            uc = root / "user_configs" / "620059241" / "navigation_red_dot"
            uc.parent.mkdir(parents=True)
            uc.write_text("ok", encoding="utf-8")

            uid, src, _ts = detect_active_uid(root)
            self.assertEqual(uid, "620059241")
            self.assertEqual(src, "user_configs")


if __name__ == "__main__":
    unittest.main()
