"""Unit tests for persistent API caching, rate governance, HTTP keep-alive, and icon dedup."""

from __future__ import annotations

import gzip
import http.server
import io
import json
import socketserver
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Dict, List

from PIL import Image

from app.api import (
    ApiError,
    ApiRateGovernor,
    IconCache,
    RivalsDataClient,
    parse_retry_after_seconds,
)
from app.cache import (
    ApiResponseCache,
    PROFILE_CACHE_TTL_SECONDS,
    RECENT_MIN_REFRESH_SECONDS,
    RECENT_UNCHANGED_TTL_SECONDS,
)
from app.constants import build_rank_info
from app.models import PlayerProfileExtras, PlayerRecentSummary, RecentHeroStat


class TestApiCacheAndGovernor(unittest.TestCase):
    def test_disk_cache_persists_profiles_recent_with_fingerprint_and_live_game(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "api_cache.json"
            now = time.time()

            cache1 = ApiResponseCache(path=cache_path)
            extras = PlayerProfileExtras(
                uid="200",
                peak_rank_info=build_rank_info(22, 5240.0),
                peak_rank_score=5240.0,
                peak_season_label="S10.5",
                comp_wins=30,
                comp_losses=15,
                level=74,
                fetched_at=now,
            )
            cache1.put_profile(extras, now_wall=now)

            recent = PlayerRecentSummary(
                uid="200",
                matches_considered=10,
                competitive_only=True,
                heroes=(
                    RecentHeroStat(
                        hero_id=1024,
                        hero_name="Hela",
                        icon_url="https://rivalsdata.com/assets/heroes/hela.webp",
                        wins=7,
                        losses=3,
                        draws=0,
                        games=10,
                        total_recent_games=10,
                        play_rate=1.0,
                        winrate=70,
                    ),
                ),
                fetched_at=now,
                streak_type="W",
                streak_count=3,
            )
            cache1.put_recent(recent, games_fingerprint=(30, 15, 45), now_wall=now)
            cache1.put_live_raw(
                "100",
                1798000100,
                {
                    "start_time": 1798000100,
                    "players": {
                        "100": {"uid": "100", "name": "Me", "side": 0, "wins": 10, "losses": 5, "games": 15},
                    },
                },
                now_wall=now,
            )
            cache1.flush()

            # Reload from disk into a fresh cache instance (simulates app restart)
            cache2 = ApiResponseCache(path=cache_path)

            # Profile stays fresh for 24h when comp W/L isn't needed
            p = cache2.get_profile("200", now_wall=now + PROFILE_CACHE_TTL_SECONDS - 10.0, need_comp_wl=False)
            self.assertIsNotNone(p)
            assert p is not None
            self.assertEqual(p.peak_rank_info.display_name, "Eternity")  # type: ignore[union-attr]
            self.assertEqual(p.peak_season_label, "S10.5")
            self.assertEqual(p.level, 74)

            # Recent matches stay valid up to 60m when (wins, losses, games) fingerprint is UNCHANGED
            r_same = cache2.get_recent(
                "200",
                games_fingerprint=(30, 15, 45),
                now_wall=now + RECENT_UNCHANGED_TTL_SECONDS - 60.0,
            )
            self.assertIsNotNone(r_same)
            assert r_same is not None
            self.assertEqual(r_same.streak_label, "W3")
            self.assertEqual(r_same.heroes[0].hero_id, 1024)

            # When fingerprint CHANGES (player finished a new match), refreshes after 5m floor
            r_changed_soon = cache2.get_recent(
                "200",
                games_fingerprint=(31, 15, 46),
                now_wall=now + RECENT_MIN_REFRESH_SECONDS - 10.0,
            )
            self.assertIsNotNone(r_changed_soon)
            r_changed_later = cache2.get_recent(
                "200",
                games_fingerprint=(31, 15, 46),
                now_wall=now + RECENT_MIN_REFRESH_SECONDS + 10.0,
            )
            self.assertIsNone(r_changed_later)

            # Live match cached across restart -> 0 /live calls needed
            live = cache2.get_live_game("100", 1798000100, now_wall=now + 120.0)
            self.assertIsNotNone(live)
            assert live is not None
            self.assertEqual(live.uid, "100")
            self.assertEqual(live.teams[0].members[0].name, "Me")

    def test_parse_retry_after_numeric_http_date_and_ratelimit_reset(self) -> None:
        self.assertEqual(parse_retry_after_seconds({"Retry-After": "75"}), 75.0)
        # Clamped to minimum 5s and maximum 600s
        self.assertEqual(parse_retry_after_seconds({"retry-after": "2"}), 5.0)
        self.assertEqual(parse_retry_after_seconds({"Retry-After": "9999"}), 600.0)
        # X-RateLimit-Reset epoch timestamp
        now = 1798000000.0
        self.assertAlmostEqual(
            parse_retry_after_seconds({"X-RateLimit-Reset": str(int(now + 42))}, now_wall=now) or 0.0,
            42.0,
            places=1,
        )

    def test_rate_governor_cooldown_escalation_short_circuits_and_resets_on_success(self) -> None:
        fake_now = [100.0]
        gov = ApiRateGovernor(
            min_interactive_spacing=0.0,
            min_bg_spacing=0.0,
            bg_jitter=0.0,
            max_bg_per_minute=0,
            clock=lambda: fake_now[0],
        )

        # First 429 with Retry-After=90s -> blocks acquire() without sleeping
        w1 = gov.record_error(ApiError("rate_limited", 429, "Rate limited", retry_after_seconds=90.0))
        self.assertEqual(w1, 90.0)
        blocked = gov.acquire("background")
        self.assertIsNotNone(blocked)
        assert blocked is not None
        self.assertEqual(blocked.kind, "rate_limited")

        # Advance past cooldown -> allowed again, and success resets escalation
        fake_now[0] += 95.0
        self.assertIsNone(gov.acquire("interactive"))
        gov.record_success()
        self.assertEqual(gov.cooldown_remaining(), 0.0)

    def test_client_keepalive_gzip_coalescing_live_cache_and_429_circuit_breaker(self) -> None:
        request_counts: Dict[str, int] = {"/player": 0, "/live": 0, "/rate": 0}
        count_lock = threading.Lock()
        barrier_started = threading.Event()
        release_player = threading.Event()

        class TestHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt: str, *_args: object) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _raw = self.rfile.read(length)
                with count_lock:
                    request_counts[self.path] = request_counts.get(self.path, 0) + 1

                if self.path == "/player":
                    barrier_started.set()
                    release_player.wait(timeout=2.0)
                    payload = json.dumps({"uid": 100, "name": "GzipHero", "status": {"state": 1}}).encode("utf-8")
                    gz = gzip.compress(payload)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(gz)))
                    self.end_headers()
                    self.wfile.write(gz)
                    return

                if self.path == "/live":
                    payload = json.dumps(
                        {
                            "start_time": 1798000900,
                            "players": {"100": {"uid": "100", "name": "LiveHero", "side": 0}},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if self.path == "/player/matches/cached":
                    payload = json.dumps({"error": "Too Many Requests"}).encode("utf-8")
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Retry-After", "65")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                cache = ApiResponseCache(path=Path(tmp) / "cache.json")
                gov = ApiRateGovernor(
                    min_interactive_spacing=0.0,
                    min_bg_spacing=0.0,
                    bg_jitter=0.0,
                    max_bg_per_minute=0,
                )
                client = RivalsDataClient(base_url=f"http://127.0.0.1:{port}", governor=gov, cache=cache)

                # 1. In-flight POST coalescing + gzip decompression: two concurrent /player calls -> 1 HTTP POST
                results: List[object] = []

                def _call_player() -> None:
                    results.append(client.fetch_player("100"))

                t1 = threading.Thread(target=_call_player)
                t2 = threading.Thread(target=_call_player)
                t1.start()
                self.assertTrue(barrier_started.wait(timeout=2.0))
                t2.start()
                time.sleep(0.05)
                release_player.set()
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)

                self.assertEqual(len(results), 2)
                self.assertEqual(request_counts["/player"], 1)
                self.assertEqual(results[0].data.name, "GzipHero")  # type: ignore[union-attr]
                self.assertEqual(results[1].data.name, "GzipHero")  # type: ignore[union-attr]

                # 2. /live response cached -> second fetch for same (uid, start_time) makes 0 network calls!
                r1 = client.fetch_live("100", fallback_start_time=1798000900)
                r2 = client.fetch_live("100", fallback_start_time=1798000900)
                self.assertTrue(r1.ok and r2.ok)
                self.assertEqual(request_counts["/live"], 1)
                # bypass_cache=True (e.g. hidden reveal) fetches fresh
                r3 = client.fetch_live("100", fallback_start_time=1798000900, bypass_cache=True)
                self.assertTrue(r3.ok)
                self.assertEqual(request_counts["/live"], 2)

                # 3. 429 Retry-After activates shared circuit breaker -> subsequent call does NOT hit server!
                err_res = client.fetch_player_recent_matches("100")
                self.assertFalse(err_res.ok)
                assert err_res.error is not None
                self.assertEqual(err_res.error.kind, "rate_limited")
                self.assertGreaterEqual(err_res.error.retry_after_seconds or 0.0, 65.0)
                self.assertEqual(request_counts["/player/matches/cached"], 1)

                blocked_res = client.fetch_player("100")
                self.assertFalse(blocked_res.ok)
                assert blocked_res.error is not None
                self.assertEqual(blocked_res.error.kind, "rate_limited")
                self.assertEqual(request_counts["/player"], 1)  # Still 1 — short-circuited!

                client.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_icon_cache_deduplicates_concurrent_multi_size_requests(self) -> None:
        img_buf = io.BytesIO()
        Image.new("RGBA", (64, 64), (255, 0, 0, 255)).save(img_buf, format="PNG")
        png_bytes = img_buf.getvalue()

        hits = [0]
        hit_lock = threading.Lock()
        first_started = threading.Event()
        release = threading.Event()

        class IconHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt: str, *_args: object) -> None:
                pass

            def do_GET(self) -> None:
                with hit_lock:
                    hits[0] += 1
                first_started.set()
                release.wait(timeout=2.0)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_bytes)))
                self.end_headers()
                self.wfile.write(png_bytes)

        class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        server = ThreadingHTTPServer(("127.0.0.1", 0), IconHandler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                ic = IconCache(cache_dir=Path(tmp) / "icons")
                url = f"http://127.0.0.1:{port}/hero.png"
                outputs: List[Image.Image] = []
                out_lock = threading.Lock()

                def _fetch(sz: tuple) -> None:
                    im = ic.get_image(url, sz)
                    if im is not None:
                        with out_lock:
                            outputs.append(im)

                sizes = [(24, 24), (28, 28), (34, 34), (26, 26)]
                threads = [threading.Thread(target=_fetch, args=(sz,)) for sz in sizes]
                threads[0].start()
                self.assertTrue(first_started.wait(timeout=2.0))
                for t in threads[1:]:
                    t.start()
                time.sleep(0.05)
                release.set()
                for t in threads:
                    t.join(timeout=2.0)

                # All 4 sizes returned cleanly, yet ONLY 1 HTTP GET was made!
                self.assertEqual(len(outputs), 4)
                self.assertEqual(sorted(im.size for im in outputs), sorted(sizes))
                self.assertEqual(hits[0], 1)

                # Fresh IconCache pointing at the same disk dir loads from disk -> still 1 HTTP GET total!
                ic2 = IconCache(cache_dir=Path(tmp) / "icons")
                disk_im = ic2.get_image(url, (22, 22))
                self.assertIsNotNone(disk_im)
                self.assertEqual(hits[0], 1)

                ic.close()
                ic2.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_bundled_normal_lord_hero_and_rank_icons_load_with_zero_network_calls(self) -> None:
        from app.constants import (
            DEFAULT_AVATAR_URL,
            RANK_LEVEL_TO_SLUG,
            SITE_BASE_URL,
            _HERO_LIST,
            build_rank_info,
        )

        class NoNetworkPool:
            def request(self, *args: object, **kwargs: object) -> object:
                raise AssertionError(f"Unexpected network request for bundled icon: {args} {kwargs}")

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            ic = IconCache(cache_dir=Path(tmp) / "icons", pool=NoNetworkPool())  # type: ignore[arg-type]

            # Every hero normal & lord icon loads locally with 0 network calls
            for hero in _HERO_LIST:
                img_n = ic.get_image(hero.icon_url, (24, 24))
                img_l = ic.get_image(hero.lord_icon_url, (24, 24))
                self.assertIsNotNone(img_n, f"Missing local normal icon for {hero.slug}")
                self.assertIsNotNone(img_l, f"Missing local lord icon for {hero.slug}")
                assert img_n is not None and img_l is not None
                self.assertEqual(img_n.size, (24, 24))
                self.assertEqual(img_l.size, (24, 24))

            # Legacy remote rivalsdata.com hero & rank URLs also resolve locally with 0 network calls
            self.assertIsNotNone(ic.get_image(f"{SITE_BASE_URL}/assets/heroes/hela.webp", (28, 28)))
            self.assertIsNotNone(ic.get_image(f"{SITE_BASE_URL}/assets/ranks/eternity.webp", (22, 22)))
            self.assertIsNotNone(ic.get_image(DEFAULT_AVATAR_URL, (36, 36)))

            # Every rank tier icon loads locally with 0 network calls
            for lvl in set(RANK_LEVEL_TO_SLUG.keys()):
                rinfo = build_rank_info(lvl, 4800.0)
                self.assertIsNotNone(rinfo)
                assert rinfo is not None
                img_r = ic.get_image(rinfo.icon_url, (22, 22))
                self.assertIsNotNone(img_r, f"Missing local rank icon for {rinfo.slug}")


if __name__ == "__main__":
    unittest.main()
