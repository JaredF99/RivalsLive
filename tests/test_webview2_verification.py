"""Unit and local end-to-end tests for in-app Edge WebView2 Cloudflare verification."""

from __future__ import annotations

import http.server
import json
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Dict, List, Optional

from app.api import ApiError, ApiRateGovernor, ApiResult, RivalsDataClient
from app.constants import API_BASE_URL, SITE_BASE_URL
from app.detector import LocalDetection
from app.models import LiveGame, LiveMember, LiveTeam, PlayerStatus, PlayerSummary
from app.poller import AppState, LivePollerWorker, MatchPollerEngine
from app.webview2 import (
    WebView2Transport,
    classify_page_challenge,
    is_api_data_url,
    is_blocked_ad_url,
    is_synthetic_bridge_url,
    is_webview2_available,
)


class TestWebView2HelpersAndTransport(unittest.TestCase):
    def test_ad_url_blocker_blocks_ads_but_never_rivalsdata_or_cloudflare(self) -> None:
        # Must block known ad & tracker networks
        for ad_url in (
            "https://hb.vntsm.com/v4/live/vms/sites/rivalsdata.com/index.js",
            "https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js",
            "https://securepubads.g.doubleclick.net/tag/js/gpt.js",
            "https://www.googletagmanager.com/gtag/js?id=G-12345",
            "https://www.google-analytics.com/g/collect",
            "https://static.criteo.net/js/ld/publishertag.js",
        ):
            self.assertTrue(is_blocked_ad_url(ad_url), f"Expected ad URL to be blocked: {ad_url}")

        # Must NEVER block rivalsdata.com, Cloudflare challenge assets, or local schemes
        for safe_url in (
            "https://rivalsdata.com/",
            "https://api.rivalsdata.com/player",
            "https://cdn.rivalsdata.com/assets/icons/30000001.webp",
            "https://challenges.cloudflare.com/turnstile/v0/api.js",
            "https://static.cloudflareinsights.com/beacon.min.js",
            "https://rivalsdata.com/cdn-cgi/challenge-platform/scripts/jsd/main.js",
            "about:blank",
            "blob:https://api.rivalsdata.com/1234",
            "http://127.0.0.1:8080/player",
        ):
            self.assertFalse(is_blocked_ad_url(safe_url), f"Safe URL should never be blocked: {safe_url}")

    def test_classify_page_challenge_states(self) -> None:
        # Active Cloudflare WAF challenge
        self.assertEqual(
            classify_page_challenge(
                {"href": "https://api.rivalsdata.com/", "origin": "https://api.rivalsdata.com", "title": "Just a moment...", "isChallenge": True},
                http_status=403,
                has_cf_clearance=False,
            ),
            "challenge",
        )
        # In-page Turnstile widget on HTTP 200 rivalsdata.com
        self.assertEqual(
            classify_page_challenge(
                {"href": "https://rivalsdata.com/", "origin": "https://rivalsdata.com", "title": "RivalsData", "isChallenge": True},
                http_status=200,
                has_cf_clearance=False,
            ),
            "challenge",
        )
        # Verified API root returning 404 JSON after Cloudflare cleared
        self.assertEqual(
            classify_page_challenge(
                {"href": "https://api.rivalsdata.com/", "origin": "https://api.rivalsdata.com", "title": "", "isChallenge": False},
                http_status=404,
                has_cf_clearance=True,
            ),
            "verified",
        )
        # Verified site returning 200 with no challenge widget
        self.assertEqual(
            classify_page_challenge(
                {"href": "https://rivalsdata.com/", "origin": "https://rivalsdata.com", "title": "RivalsData", "isChallenge": False},
                http_status=200,
                has_cf_clearance=False,
            ),
            "verified",
        )
        # 403 without cf_clearance and without markers stays challenge
        self.assertEqual(
            classify_page_challenge(
                {"href": "https://api.rivalsdata.com/", "origin": "https://api.rivalsdata.com", "title": "", "isChallenge": False},
                http_status=403,
                has_cf_clearance=False,
            ),
            "challenge",
        )
        # 403 solved in-place once cf_clearance appears
        self.assertEqual(
            classify_page_challenge(
                {"href": "https://api.rivalsdata.com/", "origin": "https://api.rivalsdata.com", "title": "", "isChallenge": False},
                http_status=403,
                has_cf_clearance=True,
            ),
            "verified",
        )
        # Empty-body 404 on api.rivalsdata.com causes Chromium chrome-error:// -> triggers synthetic bridge!
        self.assertEqual(
            classify_page_challenge(
                {"href": "chrome-error://chromewebdata/", "origin": "null", "title": "", "isChallenge": False},
                http_status=404,
                has_cf_clearance=True,
                nav_url="https://api.rivalsdata.com/",
            ),
            "needs_bridge",
        )
        # Synthetic same-origin bridge document -> verified!
        self.assertTrue(is_synthetic_bridge_url("https://api.rivalsdata.com/__rivals_live_bridge__"))
        self.assertFalse(is_synthetic_bridge_url("https://evil.example.com/__rivals_live_bridge__"))
        self.assertEqual(
            classify_page_challenge(
                {
                    "href": "https://api.rivalsdata.com/__rivals_live_bridge__",
                    "origin": "https://api.rivalsdata.com",
                    "title": "Rivals Live",
                    "isChallenge": False,
                },
                http_status=200,
                has_cf_clearance=True,
                nav_url="https://api.rivalsdata.com/__rivals_live_bridge__",
            ),
            "verified",
        )
        # On rivalsdata.com SPA with require_api_confirmation=True, 200 OK HTML waits for API confirmation
        self.assertEqual(
            classify_page_challenge(
                {
                    "href": "https://rivalsdata.com/player/1031103807",
                    "origin": "https://rivalsdata.com",
                    "title": "RivalsData",
                    "isChallenge": False,
                },
                http_status=200,
                has_cf_clearance=True,
                nav_url="https://rivalsdata.com/player/1031103807",
                require_api_confirmation=True,
            ),
            "awaiting_api",
        )
        # is_api_data_url matches only protected player/live endpoints
        self.assertTrue(is_api_data_url("https://api.rivalsdata.com/player"))
        self.assertTrue(is_api_data_url("https://api.rivalsdata.com/live"))
        self.assertTrue(is_api_data_url("https://api.rivalsdata.com/player/matches/cached"))
        self.assertFalse(is_api_data_url("https://api.rivalsdata.com/"))
        self.assertFalse(is_api_data_url("https://api.rivalsdata.com/__rivals_live_bridge__"))
        self.assertFalse(is_api_data_url("https://api.rivalsdata.com/health"))
        self.assertFalse(is_api_data_url("https://rivalsdata.com/player/100"))

        # Real network/DNS failure (http_status=0) stays error
        self.assertEqual(
            classify_page_challenge(
                {"href": "chrome-error://chromewebdata/", "origin": "null", "title": "", "isChallenge": False},
                http_status=0,
                has_cf_clearance=False,
                nav_url="https://api.rivalsdata.com/",
            ),
            "error",
        )
        # Unrelated external host
        self.assertEqual(
            classify_page_challenge(
                {"href": "https://example.com/", "origin": "https://example.com", "title": "Example", "isChallenge": False},
                http_status=200,
                has_cf_clearance=False,
            ),
            "unknown",
        )

    def test_transport_roundtrip_strips_forbidden_headers_and_close_unblocks_worker(self) -> None:
        dispatched_scripts: List[str] = []

        def fake_exec(script: str) -> bool:
            dispatched_scripts.append(script)
            return True

        transport = WebView2Transport(script_executor=fake_exec)
        transport.set_ready(True, origin=API_BASE_URL)

        out: List[object] = []

        def _worker() -> None:
            res = transport.request(
                "POST",
                f"{API_BASE_URL}/player",
                headers={
                    "User-Agent": "FakeUA",
                    "Origin": SITE_BASE_URL,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body=b'{"uid":100}',
                timeout=3.0,
            )
            out.append(res)

        t = threading.Thread(target=_worker)
        t.start()

        deadline = time.monotonic() + 2.0
        while not dispatched_scripts and time.monotonic() < deadline:
            transport.drain_on_ui_thread()
            time.sleep(0.01)

        self.assertEqual(len(dispatched_scripts), 1)
        script = dispatched_scripts[0]
        self.assertIn('"/player"', script)  # same-origin relative path
        self.assertNotIn("User-Agent", script)
        self.assertNotIn("FakeUA", script)
        self.assertIn("application/json", script)

        consumed = transport.handle_web_message(
            json.dumps(
                {
                    "__rivals_http__": True,
                    "id": "r1",
                    "ok": True,
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": '{"uid":100,"name":"BridgeHero"}',
                }
            )
        )
        self.assertTrue(consumed)
        t.join(timeout=2.0)
        self.assertEqual(len(out), 1)
        status, hdrs, raw = out[0]  # type: ignore[misc]
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["content-type"], "application/json")
        self.assertIn(b"BridgeHero", raw)

        # Unrelated message is ignored cleanly
        self.assertFalse(transport.handle_web_message('{"other":1}'))

        # close() immediately unblocks a waiting worker thread
        err_holder: List[Exception] = []

        def _blocked_worker() -> None:
            try:
                transport.request("POST", f"{API_BASE_URL}/live", headers={}, body=b"{}", timeout=10.0)
            except Exception as exc:
                err_holder.append(exc)

        t2 = threading.Thread(target=_blocked_worker)
        t2.start()
        time.sleep(0.05)
        t0 = time.monotonic()
        transport.close()
        t2.join(timeout=2.0)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(len(err_holder), 1)
        self.assertIsInstance(err_holder[0], ConnectionError)

    def test_client_switches_to_browser_transport_and_retriggers_turnstile_on_403(self) -> None:
        class FakePool:
            def __init__(self) -> None:
                self.calls = 0

            def request(self, *args: object, **kwargs: object) -> tuple:
                self.calls += 1
                return (
                    403,
                    {"Cf-Mitigated": "challenge", "Content-Type": "text/html; charset=UTF-8"},
                    b"<html><title>Just a moment...</title></html>",
                )

            def close(self) -> None:
                pass

        class FakeBrowserTransport:
            def __init__(self) -> None:
                self.ready = False
                self.calls = 0
                self.next_resp = (
                    200,
                    {"content-type": "application/json"},
                    b'{"uid":100,"name":"BrowserHero","status":{"state":1}}',
                )

            def is_ready(self) -> bool:
                return self.ready

            def set_ready(self, val: bool) -> None:
                self.ready = val

            def request(self, *args: object, **kwargs: object) -> tuple:
                self.calls += 1
                return self.next_resp

        pool = FakePool()
        bt = FakeBrowserTransport()
        gov = ApiRateGovernor(min_interactive_spacing=0.0, min_bg_spacing=0.0, bg_jitter=0.0, max_bg_per_minute=0)
        client = RivalsDataClient(governor=gov, pool=pool, browser_transport=bt)  # type: ignore[arg-type]

        # 1. Before verification: uses pool -> hits WAF 403 challenge
        r1 = client.fetch_player("100")
        self.assertFalse(r1.ok)
        assert r1.error is not None
        self.assertEqual(r1.error.kind, "turnstile_required")
        self.assertEqual(r1.error.challenge_kind, "waf")
        self.assertEqual(pool.calls, 1)
        self.assertEqual(bt.calls, 0)

        # 2. After in-app verification: clear cooldown & mark transport ready -> routes through WebView2!
        client.clear_cooldown()
        bt.set_ready(True)
        r2 = client.fetch_player("100")
        self.assertTrue(r2.ok)
        assert r2.data is not None
        self.assertEqual(r2.data.name, "BrowserHero")
        self.assertEqual(pool.calls, 1)
        self.assertEqual(bt.calls, 1)

        # 3. Later JSON Turnstile challenge via browser transport -> marks transport not-ready & sets challenge_kind="turnstile"
        bt.next_resp = (403, {"content-type": "application/json"}, b'{"error":"Turnstile required"}')
        r3 = client.fetch_player("100")
        self.assertFalse(r3.ok)
        assert r3.error is not None
        self.assertEqual(r3.error.kind, "turnstile_required")
        self.assertEqual(r3.error.challenge_kind, "turnstile")
        self.assertFalse(bt.is_ready())

    def test_poller_turnstile_seq_and_instant_resume_clears_mid_match_banner(self) -> None:
        class FakeDet:
            def detect(self) -> LocalDetection:
                return LocalDetection(game_running=True, uid="100", source="chat")

        class FakeApi:
            def __init__(self) -> None:
                self.cooldown_cleared = False
                self.player_res: ApiResult[PlayerSummary] = ApiResult(
                    ok=True,
                    data=PlayerSummary(
                        uid="100",
                        name="Hero",
                        level=50,
                        icon_url="local://default_avatar.png",
                        status=PlayerStatus(
                            state=6,
                            game_mode_id=200,
                            team_member_count=1,
                            max_member=6,
                            start_time_seconds=1000,
                        ),
                    ),
                )
                member = LiveMember(
                    entry_key="100",
                    uid="100",
                    name="Hero",
                    icon_url="local://default_avatar.png",
                    side=0,
                    rank_info=None,
                    rank_score=4500.0,
                    qp_rank_info=None,
                    qp_score=None,
                    wins=10,
                    losses=5,
                    games=15,
                    party_team_id=None,
                    party_color=None,
                    is_ai=False,
                    is_wintrader=False,
                    primary_role="Duelist",
                )
                self.live_res: ApiResult[LiveGame] = ApiResult(
                    ok=True,
                    data=LiveGame(
                        uid="100",
                        start_time_seconds=1000,
                        teams=(LiveTeam("Your Team", 0, (member,), 4500.0, 0),),
                        has_hidden_players=False,
                        fetched_at=1030.0,
                    ),
                )

            def fetch_player(self, _uid: str) -> ApiResult[PlayerSummary]:
                return self.player_res

            def fetch_live(self, _uid: str, **_kw: object) -> ApiResult[LiveGame]:
                return self.live_res

            def clear_cooldown(self) -> None:
                self.cooldown_cleared = True

        api = FakeApi()
        states: List[AppState] = []
        engine = MatchPollerEngine(FakeDet(), api, states.append)  # type: ignore[arg-type]
        worker = LivePollerWorker(engine, enable_recent_enrichment=False)

        # Load active match first
        engine.step(now_mono=10.0, now_wall=1030.0)
        self.assertEqual(states[-1].phase, "in_game")
        self.assertIsNone(states[-1].banner_kind)

        # Mid-match heartbeat hits Cloudflare WAF challenge -> turnstile_seq == 1
        api.player_res = ApiResult(
            ok=False,
            error=ApiError("turnstile_required", 403, "Cloudflare verification required", challenge_kind="waf"),
        )
        engine.step(now_mono=200.0, now_wall=1220.0)
        self.assertEqual(states[-1].banner_kind, "turnstile")
        self.assertEqual(states[-1].banner_detail, "waf")
        self.assertEqual(states[-1].turnstile_seq, 1)

        # Repeated poll while still in same challenge keeps turnstile_seq == 1
        engine.step(now_mono=350.0, now_wall=1370.0)
        self.assertEqual(states[-1].turnstile_seq, 1)

        # Verification succeeds -> resume_after_verification clears cooldown and mid-match banner!
        api.player_res = ApiResult(
            ok=True,
            data=PlayerSummary(
                uid="100",
                name="Hero",
                level=50,
                icon_url="local://default_avatar.png",
                status=PlayerStatus(
                    state=6,
                    game_mode_id=200,
                    team_member_count=1,
                    max_member=6,
                    start_time_seconds=1000,
                ),
            ),
        )
        worker.resume_after_verification()
        self.assertTrue(api.cooldown_cleared)
        engine.step(now_mono=351.0, now_wall=1371.0)
        self.assertIsNone(states[-1].banner_kind)

        # A NEW challenge later increments turnstile_seq to 2
        api.player_res = ApiResult(
            ok=False,
            error=ApiError("turnstile_required", 403, "Cloudflare verification required", challenge_kind="turnstile"),
        )
        engine.step(now_mono=500.0, now_wall=1520.0)
        self.assertEqual(states[-1].banner_kind, "turnstile")
        self.assertEqual(states[-1].banner_detail, "turnstile")
        self.assertEqual(states[-1].turnstile_seq, 2)

    def test_parallel_match_enrichment_loads_all_12_peak_ranks_and_recent_together_fast(self) -> None:
        from app.constants import build_rank_info
        from app.models import PlayerProfileExtras, PlayerRecentSummary
        from app.poller import RecentMatchEnricher

        call_order: List[str] = []
        call_lock = threading.Lock()
        done = threading.Event()
        batches: List[tuple] = []

        class FastParallelApi:
            def __init__(self) -> None:
                self.governor = ApiRateGovernor(
                    min_interactive_spacing=0.0,
                    min_bg_spacing=0.03,
                    bg_jitter=0.0,
                    max_bg_per_minute=60,
                )

            def fetch_player_recent_matches(
                self,
                uid: str,
                stop_event: Optional[threading.Event] = None,
                min_spacing_override: Optional[float] = None,
            ) -> ApiResult[PlayerRecentSummary]:
                err = self.governor.acquire(
                    priority="background",
                    stop_event=stop_event,
                    min_spacing_override=min_spacing_override,
                )
                if err is not None:
                    return ApiResult(ok=False, error=err)
                with call_lock:
                    call_order.append(f"recent:{uid}")
                time.sleep(0.08)
                return ApiResult(
                    ok=True,
                    data=PlayerRecentSummary(
                        uid=uid,
                        matches_considered=5,
                        competitive_only=True,
                        heroes=(),
                        fetched_at=time.time(),
                        streak_type="W",
                        streak_count=2,
                    ),
                )

            def fetch_player_profile_extras(
                self,
                uid: str,
                stop_event: Optional[threading.Event] = None,
                min_spacing_override: Optional[float] = None,
            ) -> ApiResult[PlayerProfileExtras]:
                err = self.governor.acquire(
                    priority="background",
                    stop_event=stop_event,
                    min_spacing_override=min_spacing_override,
                )
                if err is not None:
                    return ApiResult(ok=False, error=err)
                with call_lock:
                    call_order.append(f"profile:{uid}")
                time.sleep(0.08)
                return ApiResult(
                    ok=True,
                    data=PlayerProfileExtras(
                        uid=uid,
                        peak_rank_info=build_rank_info(22, 5150.0),
                        peak_rank_score=5150.0,
                        peak_season_label="S10.5",
                        fetched_at=time.time(),
                    ),
                )

        def _mk(uid: str, side: int) -> LiveMember:
            return LiveMember(
                entry_key=uid,
                uid=uid,
                name=f"P{uid}",
                icon_url="local://default_avatar.png",
                side=side,
                rank_info=None,
                rank_score=4600.0,
                qp_rank_info=None,
                qp_score=None,
                wins=12,
                losses=8,
                games=20,
                party_team_id=None,
                party_color=None,
                is_ai=False,
                is_wintrader=False,
                primary_role="Duelist",
            )

        allies = tuple(_mk(str(100 + i), 0) for i in range(6))
        enemies = tuple(_mk(str(200 + i), 1) for i in range(6))
        live = LiveGame(
            uid="100",
            start_time_seconds=2000,
            teams=(
                LiveTeam("Your Team", 0, allies, 4600.0, 0),
                LiveTeam("Enemy Team", 1, enemies, 4600.0, 0),
            ),
            has_hidden_players=False,
            fetched_at=2025.0,
        )

        def _on_batch(rec: dict, prof: dict, status: str, loaded: int, target: int) -> None:
            batches.append((len(rec), len(prof), status, loaded, target))
            if status == "ready":
                done.set()

        enricher = RecentMatchEnricher(
            api=FastParallelApi(),  # type: ignore[arg-type]
            on_update=lambda *_a: None,
            on_batch_update=_on_batch,
            request_spacing=0.03,
            max_workers=6,
        )
        t0 = time.monotonic()
        enricher.ensure_for_game(live)
        self.assertTrue(done.wait(timeout=8.0), "Expected all 12 players (24 lookups) to complete rapidly")
        elapsed = time.monotonic() - t0
        enricher.stop()

        # All 24 requests (12 peak ranks + 12 recent matches) completed in ~1s instead of >60s!
        self.assertLess(elapsed, 2.5)
        # Delivered together in a single atomic batch with all 12 recent + all 12 peak profiles!
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0], (12, 12, "ready", 12, 12))
        # All 12 Enemy lookups launched BEFORE any Ally lookup
        first_ally_idx = next(i for i, tag in enumerate(call_order) if tag.endswith((":100", ":101", ":102", ":103", ":104", ":105")))
        self.assertEqual(first_ally_idx, 12)


@unittest.skipUnless(sys.platform == "win32" and is_webview2_available(), "Requires Windows Edge WebView2 Runtime")
class TestLiveWebView2EndToEnd(unittest.TestCase):
    def tearDown(self) -> None:
        import gc

        gc.collect()

    def test_embedded_verification_view_detects_challenge_clears_and_fetches_while_hidden(self) -> None:
        import tkinter as tk
        import tkinter.font as tkfont

        from app.verification_view import VerificationView

        server_state = {"cleared": False, "seen_cookie": ""}

        class LocalChallengeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt: str, *_args: object) -> None:
                pass

            def do_GET(self) -> None:
                if not server_state["cleared"]:
                    body = b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body><div id='challenge-stage'>Verify you are human</div></body></html>"
                    self.send_response(403)
                    self.send_header("Cf-Mitigated", "challenge")
                    self.send_header("Content-Type", "text/html; charset=UTF-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                # Return an EMPTY-BODY 404 (exact real-world behavior of api.rivalsdata.com/
                # after Cloudflare clears!), which makes Chromium load chrome-error://chromewebdata/
                # until WebView2Host automatically redirects to our local synthetic same-origin bridge.
                self.send_response(404)
                self.send_header("Set-Cookie", "cf_clearance=local_verified_token; Path=/; HttpOnly")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _raw = self.rfile.read(length)
                server_state["seen_cookie"] = self.headers.get("Cookie", "")
                if "cf_clearance=local_verified_token" not in server_state["seen_cookie"]:
                    body = b"<html><title>Just a moment...</title></html>"
                    self.send_response(403)
                    self.send_header("Cf-Mitigated", "challenge")
                    self.send_header("Content-Type", "text/html; charset=UTF-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                body = json.dumps({"uid": 100, "name": "VerifiedPlayer", "status": {"state": 1}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class ThreadingSrv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        srv = ThreadingSrv(("127.0.0.1", 0), LocalChallengeHandler)
        port = srv.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        root = tk.Tk()
        root.geometry("560x420")
        fonts = {
            "h2": tkfont.Font(family="Segoe UI Semibold", size=11),
            "h3": tkfont.Font(family="Segoe UI Semibold", size=10),
            "body_b": tkfont.Font(family="Segoe UI Semibold", size=9),
            "body": tkfont.Font(family="Segoe UI", size=9),
            "small_b": tkfont.Font(family="Segoe UI Semibold", size=8),
            "small": tkfont.Font(family="Segoe UI", size=8),
        }

        transport = WebView2Transport()
        events: Dict[str, object] = {"verified_origin": None, "player_result": None, "saw_challenge": False}

        with tempfile.TemporaryDirectory(prefix="rivals_wv2_e2e_", ignore_cleanup_errors=True) as tmp_dir:
            view = VerificationView(
                parent=root,
                fonts=fonts,
                transport=transport,
                on_verified=lambda origin: _on_verified(origin),
                on_hide=lambda: None,
            )
            view.host._user_data_dir = Path(tmp_dir)
            orig_on_nav = view._on_navigation_state

            def _wrapped_nav(state: str, origin: str, status: int, has_cookie: bool) -> None:
                orig_on_nav(state, origin, status, has_cookie)
                if state == "challenge" and not events["saw_challenge"]:
                    events["saw_challenge"] = True
                    # Simulate user completing the verification box and server issuing cf_clearance
                    server_state["cleared"] = True
                    root.after(150, lambda: view.host.navigate(f"{base_url}/"))

            view._on_navigation_state = _wrapped_nav  # type: ignore[method-assign]
            view.host._on_navigation_state = _wrapped_nav

            gov = ApiRateGovernor(min_interactive_spacing=0.0, min_bg_spacing=0.0, bg_jitter=0.0, max_bg_per_minute=0)
            client = RivalsDataClient(base_url=base_url, governor=gov, browser_transport=transport)

            done_evt = threading.Event()

            def _fetch_in_worker() -> None:
                events["player_result"] = client.fetch_player("100")
                done_evt.set()

            def _on_verified(origin: str) -> None:
                events["verified_origin"] = origin
                # Hide the WebView2 panel just like RivalsLiveApp does, then call API from worker thread!
                view.hide_panel()
                view.pack_forget()
                root.update_idletasks()
                threading.Thread(target=_fetch_in_worker, daemon=True).start()

            def _watch_done() -> None:
                if done_evt.is_set():
                    root.quit()
                    return
                root.after(25, _watch_done)

            try:
                view.pack(fill="both", expand=True)
                root.update_idletasks()
                view.show_for_url(f"{base_url}/", force_navigate=True)
                root.after(25, _watch_done)
                root.after(20000, root.quit)
                root.mainloop()
            finally:
                transport.close()
                view.cleanup()
                client.close()
                root.destroy()
                srv.shutdown()
                srv.server_close()

        self.assertTrue(events["saw_challenge"], "Expected embedded view to detect initial 403 challenge page")
        self.assertEqual(events["verified_origin"], base_url)
        res = events["player_result"]
        self.assertIsNotNone(res)
        assert isinstance(res, ApiResult)
        self.assertTrue(res.ok, f"Expected fetch_player via hidden WebView2 to succeed, got {res.error}")
        assert res.data is not None
        self.assertEqual(res.data.name, "VerifiedPlayer")
        self.assertIn("cf_clearance=local_verified_token", server_state["seen_cookie"])


if __name__ == "__main__":
    unittest.main()
