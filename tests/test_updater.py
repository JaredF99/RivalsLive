"""Unit tests for the zero-API GitHub Release update checker."""

from __future__ import annotations

import http.server
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import List, Optional, Tuple
from unittest import mock

from app.constants import APP_VERSION
from app.updater import (
    DEFAULT_UPDATE_CHECK_INTERVAL_SECONDS,
    FAILED_CHECK_RETRY_INTERVAL_SECONDS,
    check_for_update,
    default_update_cache_path,
    extract_tag_from_redirect_location,
    fetch_latest_release_tag,
    is_newer_version,
    parse_version,
)


class TestUpdater(unittest.TestCase):
    def test_version_parsing_and_comparison(self) -> None:
        self.assertEqual(parse_version("v1.0.0"), ((1,), 1, ""))
        self.assertEqual(parse_version("1.0"), ((1,), 1, ""))
        self.assertIsNone(parse_version("not-a-version"))
        self.assertIsNone(parse_version(None))

        self.assertTrue(is_newer_version("v1.0.1", "1.0.0"))
        self.assertTrue(is_newer_version("v1.1.0", "1.0.9"))
        self.assertTrue(is_newer_version("v2.0", "1.9.9"))
        self.assertTrue(is_newer_version("1.1.0", "1.1.0-beta.1"))
        self.assertTrue(is_newer_version("v1.1.0-beta.1", "1.0.0"))

        self.assertFalse(is_newer_version("v1.0.0", "1.0.0"))
        self.assertFalse(is_newer_version("1.0", "1.0.0"))
        self.assertFalse(is_newer_version("v0.9.9", "1.0.0"))
        self.assertFalse(is_newer_version("v1.0.0-rc.1", "1.0.0"))
        self.assertFalse(is_newer_version("nightly", "1.0.0"))

    def test_extract_tag_from_redirect_location(self) -> None:
        self.assertEqual(
            extract_tag_from_redirect_location("https://github.com/JaredF99/RivalsLive/releases/tag/v1.2.0"),
            "v1.2.0",
        )
        self.assertEqual(
            extract_tag_from_redirect_location("/JaredF99/RivalsLive/releases/tag/v2.0.0-rc.1?foo=bar"),
            "v2.0.0-rc.1",
        )
        # No releases yet redirects to /releases without /tag/
        self.assertIsNone(extract_tag_from_redirect_location("https://github.com/JaredF99/RivalsLive/releases"))
        self.assertIsNone(extract_tag_from_redirect_location(None))

    def test_fetch_latest_release_tag_uses_single_head_request_without_following_redirect(self) -> None:
        requests_seen: List[Tuple[str, str]] = []
        redirect_target = "/JaredF99/RivalsLive/releases/tag/v1.2.3"

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self) -> None:
                requests_seen.append(("HEAD", self.path))
                if self.path == "/JaredF99/RivalsLive/releases/latest":
                    self.send_response(302)
                    self.send_header("Location", redirect_target)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()

            def do_GET(self) -> None:
                requests_seen.append(("GET", self.path))
                self.send_response(500)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}/JaredF99/RivalsLive/releases/latest"
            with mock.patch("urllib.request.getproxies", return_value={}):
                res = fetch_latest_release_tag(latest_url=url, timeout=3.0)
            self.assertEqual(res, ("v1.2.3", f"http://127.0.0.1:{port}/JaredF99/RivalsLive/releases/tag/v1.2.3"))
            self.assertEqual(requests_seen, [("HEAD", "/JaredF99/RivalsLive/releases/latest")])

            # When repo has no releases (redirects to /releases without /tag/), return None cleanly
            redirect_target = "/JaredF99/RivalsLive/releases"
            with mock.patch("urllib.request.getproxies", return_value={}):
                self.assertIsNone(fetch_latest_release_tag(latest_url=url, timeout=3.0))
        finally:
            server.shutdown()
            server.server_close()

    def test_check_for_update_caches_24h_and_backs_off_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "cache" / "update_check.json"
            calls = 0
            next_response: Optional[Tuple[str, str]] = (
                "v1.1.0",
                "https://github.com/JaredF99/RivalsLive/releases/tag/v1.1.0",
            )

            def fake_fetcher() -> Optional[Tuple[str, str]]:
                nonlocal calls
                calls += 1
                return next_response

            t0 = 1_800_000_000.0

            # 1. First launch performs 1 check and persists result
            info1 = check_for_update(current_version="1.0.0", cache_path=cache_file, now_wall=t0, fetcher=fake_fetcher)
            self.assertIsNotNone(info1)
            assert info1 is not None
            self.assertEqual(calls, 1)
            self.assertTrue(info1.update_available)
            self.assertFalse(info1.from_cache)
            self.assertEqual(info1.latest_tag, "v1.1.0")
            self.assertTrue(cache_file.is_file())

            # 2. Relaunch 2 hours later makes ZERO network calls and still shows update
            info2 = check_for_update(
                current_version="1.0.0", cache_path=cache_file, now_wall=t0 + 7200.0, fetcher=fake_fetcher
            )
            self.assertIsNotNone(info2)
            assert info2 is not None
            self.assertEqual(calls, 1)
            self.assertTrue(info2.update_available)
            self.assertTrue(info2.from_cache)

            # 3. After user upgrades to 1.1.0, cached result immediately reports up-to-date (0 calls)
            info3 = check_for_update(
                current_version="1.1.0", cache_path=cache_file, now_wall=t0 + 7300.0, fetcher=fake_fetcher
            )
            self.assertIsNotNone(info3)
            assert info3 is not None
            self.assertEqual(calls, 1)
            self.assertFalse(info3.update_available)
            self.assertTrue(info3.from_cache)

            # 4. After 24h TTL expires, performs a fresh check and picks up v1.2.0
            next_response = ("v1.2.0", "https://github.com/JaredF99/RivalsLive/releases/tag/v1.2.0")
            t1 = t0 + DEFAULT_UPDATE_CHECK_INTERVAL_SECONDS + 10.0
            info4 = check_for_update(current_version="1.1.0", cache_path=cache_file, now_wall=t1, fetcher=fake_fetcher)
            self.assertIsNotNone(info4)
            assert info4 is not None
            self.assertEqual(calls, 2)
            self.assertTrue(info4.update_available)
            self.assertFalse(info4.from_cache)
            self.assertEqual(info4.latest_tag, "v1.2.0")

            # 5. Offline failure after next 24h backs off for 1h while keeping last known tag
            next_response = None
            t2 = t1 + DEFAULT_UPDATE_CHECK_INTERVAL_SECONDS + 10.0
            info5 = check_for_update(current_version="1.1.0", cache_path=cache_file, now_wall=t2, fetcher=fake_fetcher)
            self.assertEqual(calls, 3)
            self.assertIsNotNone(info5)
            assert info5 is not None
            self.assertTrue(info5.from_cache)
            self.assertEqual(info5.latest_tag, "v1.2.0")

            # Inside 1h failed backoff -> 0 extra network calls
            check_for_update(
                current_version="1.1.0",
                cache_path=cache_file,
                now_wall=t2 + FAILED_CHECK_RETRY_INTERVAL_SECONDS - 60.0,
                fetcher=fake_fetcher,
            )
            self.assertEqual(calls, 3)

            # Past 1h failed backoff -> retries once
            check_for_update(
                current_version="1.1.0",
                cache_path=cache_file,
                now_wall=t2 + FAILED_CHECK_RETRY_INTERVAL_SECONDS + 5.0,
                fetcher=fake_fetcher,
            )
            self.assertEqual(calls, 4)

    def test_update_cache_path_uses_writable_app_dir_when_frozen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe_dir = Path(tmp) / "Rivals Live"
            exe_dir.mkdir(parents=True)
            fake_exe = exe_dir / "Rivals Live.exe"
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
                sys, "executable", str(fake_exe)
            ):
                self.assertEqual(default_update_cache_path(), exe_dir.resolve() / "cache" / "update_check.json")

    def test_build_exe_version_matches_app_version(self) -> None:
        from scripts.build_exe import _render_version_info

        rendered = _render_version_info(APP_VERSION)
        self.assertIn(f"StringStruct('FileVersion', '{APP_VERSION}.0')", rendered)
        self.assertIn(f"StringStruct('ProductVersion', '{APP_VERSION}.0')", rendered)


if __name__ == "__main__":
    unittest.main()
