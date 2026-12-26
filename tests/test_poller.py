"""Unit tests for the hands-free match poller state machine."""

from __future__ import annotations

import unittest
from typing import List, Optional

from app.api import ApiError, ApiResult
from app.cache import ApiResponseCache
from app.constants import (
    HIDDEN_REVEAL_DELAY_SECONDS,
    MATCH_LOAD_WAIT_SECONDS,
    MATCH_LOADING_MAX_RETRIES,
    MATCH_LOADING_RETRY_SECONDS,
    POLL_GAME_CLOSED_SECONDS,
    POLL_IN_GAME_EARLY_SECONDS,
    POLL_IN_GAME_HEARTBEAT_SECONDS,
    POLL_LOBBY_AFK_SECONDS,
    POLL_LOBBY_IDLE_SECONDS,
    POLL_LOBBY_SECONDS,
    POLL_OFFLINE_LONG_SECONDS,
    POLL_OFFLINE_SECONDS,
    POLL_QUEUE_LONG_SECONDS,
    POLL_QUEUE_SECONDS,
    POLL_RATE_LIMIT_BASE_SECONDS,
    POLL_TURNSTILE_PAUSE_SECONDS,
    build_rank_info,
)
from app.detector import LocalDetection
from app.models import (
    LiveGame,
    LiveMember,
    LiveTeam,
    PlayerProfileExtras,
    PlayerRecentSummary,
    PlayerStatus,
    PlayerSummary,
)
from app.poller import AppState, LivePollerWorker, MatchPollerEngine, RecentMatchEnricher


class FakeDetector:
    def __init__(self, game_running: bool = False, uid: Optional[str] = None) -> None:
        self.game_running = game_running
        self.uid = uid

    def detect(self) -> LocalDetection:
        return LocalDetection(game_running=self.game_running, uid=self.uid, source="chat.txt", timestamp=1.0)


class FakeApi:
    def __init__(self) -> None:
        self.player_calls: List[str] = []
        self.live_calls: List[str] = []
        self.player_response: ApiResult[PlayerSummary] = ApiResult(ok=False, error=ApiError("network", 0, "unset"))
        self.live_response: ApiResult[LiveGame] = ApiResult(ok=False, error=ApiError("not_in_game", 404, "not in game"))

    def fetch_player(self, uid: str, prefer_cache: bool = False) -> ApiResult[PlayerSummary]:
        self.player_calls.append(uid)
        return self.player_response

    def fetch_live(self, uid: str, fallback_start_time: Optional[int] = None) -> ApiResult[LiveGame]:
        self.live_calls.append(uid)
        return self.live_response

    def fetch_player_recent_matches(
        self, uid: str, max_games: int = 20, prefer_competitive: bool = True
    ) -> ApiResult[PlayerRecentSummary]:
        return ApiResult(
            ok=True,
            data=PlayerRecentSummary(
                uid=uid,
                matches_considered=0,
                competitive_only=False,
                heroes=(),
                fetched_at=1.0,
            ),
        )


def _make_player(uid: str, state: int, mode: Optional[int] = None, start_time: Optional[int] = None) -> PlayerSummary:
    return PlayerSummary(
        uid=uid,
        name=f"User_{uid}",
        level=50,
        icon_url="https://rivalsdata.com/assets/icons/30000001.webp",
        status=PlayerStatus(
            state=state,
            game_mode_id=mode,
            team_member_count=1,
            max_member=6,
            start_time_seconds=start_time,
        ),
    )


def _make_live_game(uid: str, start_time: int, has_hidden: bool = False) -> LiveGame:
    member = LiveMember(
        entry_key=uid,
        uid=None if has_hidden else uid,
        name="Hidden player" if has_hidden else f"User_{uid}",
        icon_url="https://rivalsdata.com/assets/icons/30000001.webp",
        side=0,
        rank_info=None,
        rank_score=4700.0,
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
    return LiveGame(
        uid=uid,
        start_time_seconds=start_time,
        teams=(LiveTeam("Your Team", 0, (member,), 4700.0, 0),),
        has_hidden_players=has_hidden,
        fetched_at=float(start_time + 25),
    )


class TestPoller(unittest.TestCase):
    def test_game_closed_makes_zero_api_calls(self) -> None:
        det = FakeDetector(game_running=False, uid="1031103807")
        api = FakeApi()
        states: List[AppState] = []
        engine = MatchPollerEngine(det, api, states.append)  # type: ignore[arg-type]

        sleep_s = engine.step(now_mono=10.0, now_wall=1000.0)
        self.assertEqual(sleep_s, POLL_GAME_CLOSED_SECONDS)
        self.assertEqual(api.player_calls, [])
        self.assertEqual(api.live_calls, [])
        self.assertEqual(states[-1].phase, "waiting_for_game")

    def test_full_lifecycle_queue_loading_retry_loaded_reveal_and_new_game(self) -> None:
        det = FakeDetector(game_running=True, uid="1031103807")
        api = FakeApi()
        states: List[AppState] = []
        engine = MatchPollerEngine(det, api, states.append)  # type: ignore[arg-type]

        # 1. In queue
        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=7))
        sleep_s = engine.step(now_mono=100.0, now_wall=2000.0)
        self.assertEqual(sleep_s, POLL_QUEUE_SECONDS)
        self.assertEqual(states[-1].phase, "in_queue")
        self.assertEqual(api.live_calls, [])

        # 2. Match starts at wall=2005 (only 5s elapsed -> waits for 20s loading window)
        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=6, mode=200, start_time=2005))
        t_match_detect = 100.0 + POLL_QUEUE_SECONDS
        sleep_s = engine.step(now_mono=t_match_detect, now_wall=2010.0)
        self.assertEqual(states[-1].phase, "match_loading")
        self.assertAlmostEqual(sleep_s, MATCH_LOAD_WAIT_SECONDS - 5.0, places=1)
        self.assertEqual(api.live_calls, [])

        # 3. Past 20s window, /live returns "match still loading" -> retries after 10s
        api.live_response = ApiResult(ok=False, error=ApiError("match_loading", 404, "Match is loading..."))
        sleep_s = engine.step(now_mono=t_match_detect + 15.0, now_wall=2026.0)
        self.assertEqual(states[-1].phase, "match_loading")
        self.assertEqual(sleep_s, MATCH_LOADING_RETRY_SECONDS)
        self.assertEqual(len(api.live_calls), 1)

        # 4. Retry succeeds with hidden players -> schedules reveal at start_time + 245s
        api.live_response = ApiResult(ok=True, data=_make_live_game("1031103807", start_time=2005, has_hidden=True))
        engine.step(now_mono=t_match_detect + 25.0, now_wall=2036.0)
        self.assertEqual(states[-1].phase, "in_game")
        self.assertIsNotNone(states[-1].live_game)
        self.assertTrue(states[-1].live_game.has_hidden_players)  # type: ignore[union-attr]
        self.assertEqual(len(api.live_calls), 2)

        # 5. Reveal time arrives (2005 + 245 = 2250) -> silently refreshes /live and unmasks names
        api.live_response = ApiResult(ok=True, data=_make_live_game("1031103807", start_time=2005, has_hidden=False))
        engine.step(now_mono=345.0, now_wall=2005.0 + HIDDEN_REVEAL_DELAY_SECONDS + 1.0)
        self.assertEqual(len(api.live_calls), 3)
        self.assertFalse(states[-1].live_game.has_hidden_players)  # type: ignore[union-attr]

        # 6. Player enters a NEW match (start_time changes from 2005 -> 3500) -> auto-fetches new lobby
        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=6, mode=200, start_time=3500))
        api.live_response = ApiResult(ok=True, data=_make_live_game("1031103807", start_time=3500, has_hidden=False))
        engine.step(now_mono=400.0, now_wall=3525.0)
        self.assertEqual(len(api.live_calls), 4)
        self.assertEqual(states[-1].live_game.start_time_seconds, 3500)  # type: ignore[union-attr]

    def test_account_switch_resets_and_tracks_new_uid(self) -> None:
        det = FakeDetector(game_running=True, uid="1031103807")
        api = FakeApi()
        states: List[AppState] = []
        engine = MatchPollerEngine(det, api, states.append)  # type: ignore[arg-type]

        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=6, mode=200, start_time=1000))
        api.live_response = ApiResult(ok=True, data=_make_live_game("1031103807", start_time=1000))
        engine.step(now_mono=10.0, now_wall=1030.0)
        self.assertEqual(states[-1].uid, "1031103807")
        self.assertEqual(states[-1].phase, "in_game")

        # Switch local account to a different UID
        det.uid = "733244495"
        api.player_response = ApiResult(ok=True, data=_make_player("733244495", state=1))
        engine.step(now_mono=15.0, now_wall=1035.0)
        self.assertEqual(states[-1].uid, "733244495")
        self.assertEqual(states[-1].phase, "idle")
        self.assertIsNone(states[-1].live_game)

    def test_turnstile_pauses_and_sets_banner(self) -> None:
        det = FakeDetector(game_running=True, uid="1031103807")
        api = FakeApi()
        states: List[AppState] = []
        engine = MatchPollerEngine(det, api, states.append)  # type: ignore[arg-type]

        api.player_response = ApiResult(
            ok=False,
            error=ApiError("turnstile_required", 403, "Cloudflare verification required"),
        )
        sleep_s = engine.step(now_mono=10.0, now_wall=1000.0)
        self.assertEqual(sleep_s, POLL_TURNSTILE_PAUSE_SECONDS)
        self.assertEqual(states[-1].banner_kind, "turnstile")

    def test_recent_enricher_prioritizes_enemies_caches_and_pauses_on_turnstile(self) -> None:
        import threading

        calls: List[str] = []
        done = threading.Event()
        updates: List[tuple] = []

        class EnrichApi:
            def __init__(self, fail_on: Optional[str] = None) -> None:
                self.fail_on = fail_on

            def fetch_player_recent_matches(self, uid: str, **_kw: object) -> ApiResult[PlayerRecentSummary]:
                calls.append(uid)
                if uid == self.fail_on:
                    return ApiResult(
                        ok=False,
                        error=ApiError("turnstile_required", 403, "Turnstile required"),
                    )
                return ApiResult(
                    ok=True,
                    data=PlayerRecentSummary(
                        uid=uid,
                        matches_considered=5,
                        competitive_only=True,
                        heroes=(),
                        fetched_at=1.0,
                    ),
                )

        def on_upd(snap: object, status: str, loaded: int, target: int) -> None:
            updates.append((status, loaded, target))
            if status in ("ready", "paused"):
                done.set()

        ally = _make_live_game("100", 1000).teams[0].members[0]
        enemy = LiveMember(
            entry_key="200",
            uid="200",
            name="Enemy1",
            icon_url=ally.icon_url,
            side=1,
            rank_info=None,
            rank_score=4800.0,
            qp_rank_info=None,
            qp_score=None,
            wins=15,
            losses=5,
            games=20,
            party_team_id=None,
            party_color=None,
            is_ai=False,
            is_wintrader=False,
            primary_role="Duelist",
        )
        live = LiveGame(
            uid="100",
            start_time_seconds=1000,
            teams=(
                LiveTeam("Your Team", 0, (ally,), 4700.0, 0),
                LiveTeam("Enemy Team", 1, (enemy,), 4800.0, 0),
            ),
            has_hidden_players=False,
            fetched_at=1025.0,
        )

        # Enemy ("200") must be fetched BEFORE Ally ("100"), and turnstile aborts cleanly
        enricher = RecentMatchEnricher(
            api=EnrichApi(fail_on="100"),  # type: ignore[arg-type]
            on_update=on_upd,
            request_spacing=0.0,
        )
        enricher.ensure_for_game(live)
        self.assertTrue(done.wait(timeout=3.0))
        self.assertEqual(calls, ["200", "100"])
        self.assertEqual(updates[-1][0], "paused")
        enricher.stop()

    def test_recent_enricher_fetches_peak_profiles_after_recent_matches(self) -> None:
        import threading

        done = threading.Event()
        got_profiles: List[dict] = []

        class FullEnrichApi:
            def fetch_player_recent_matches(self, uid: str, **_kw: object) -> ApiResult[PlayerRecentSummary]:
                return ApiResult(
                    ok=True,
                    data=PlayerRecentSummary(
                        uid=uid, matches_considered=4, competitive_only=True, heroes=(), fetched_at=1.0,
                        streak_type="W", streak_count=3,
                    ),
                )

            def fetch_player_profile_extras(self, uid: str) -> ApiResult[PlayerProfileExtras]:
                return ApiResult(
                    ok=True,
                    data=PlayerProfileExtras(
                        uid=uid,
                        peak_rank_info=build_rank_info(22, 5200.0),
                        peak_rank_score=5200.0,
                        peak_season_label="S10.5",
                        fetched_at=1.0,
                    ),
                )

        def on_prof(pmap: dict) -> None:
            got_profiles.append(dict(pmap))
            if "200" in pmap:
                done.set()

        live = _make_live_game("100", 1000)
        ally = live.teams[0].members[0]
        enemy = LiveMember(
            entry_key="200", uid="200", name="Enemy1", icon_url=ally.icon_url, side=1,
            rank_info=None, rank_score=4800.0, qp_rank_info=None, qp_score=None,
            wins=15, losses=5, games=20, party_team_id=None, party_color=None,
            is_ai=False, is_wintrader=False, primary_role="Duelist",
        )
        two_team = LiveGame(
            uid="100", start_time_seconds=1000,
            teams=(LiveTeam("Your Team", 0, (ally,), 4700.0, 0), LiveTeam("Enemy Team", 1, (enemy,), 4800.0, 0)),
            has_hidden_players=False, fetched_at=1025.0,
        )

        enricher = RecentMatchEnricher(
            api=FullEnrichApi(),  # type: ignore[arg-type]
            on_update=lambda *_a: None,
            on_profile_update=on_prof,
            request_spacing=0.0,
        )
        # Seed self ("100") from /player poller so only enemy ("200") needs profile lookup
        enricher.seed_player_summary(
            PlayerSummary(
                uid="100", name="Me", level=50, icon_url=ally.icon_url, status=None,
                peak_rank_info=build_rank_info(21, 5050.0), peak_rank_score=5050.0, peak_season_label="S11",
            )
        )
        enricher.ensure_for_game(two_team)
        self.assertTrue(done.wait(timeout=3.0))
        self.assertIn("100", got_profiles[-1])
        self.assertIn("200", got_profiles[-1])
        self.assertEqual(got_profiles[-1]["200"].peak_rank_info.display_name, "Eternity")
        enricher.stop()

    def test_adaptive_polling_backs_off_in_lobby_queue_offline_and_early_game(self) -> None:
        det = FakeDetector(game_running=True, uid="1031103807")
        api = FakeApi()
        states: List[AppState] = []
        engine = MatchPollerEngine(det, api, states.append)  # type: ignore[arg-type]

        # Lobby active -> 18s, after 3m -> 30s, after 10m -> 45s
        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=1))
        self.assertEqual(engine.step(now_mono=100.0, now_wall=1000.0), POLL_LOBBY_SECONDS)
        self.assertEqual(engine.step(now_mono=290.0, now_wall=1190.0), POLL_LOBBY_IDLE_SECONDS)
        self.assertEqual(engine.step(now_mono=710.0, now_wall=1610.0), POLL_LOBBY_AFK_SECONDS)

        # In queue -> 12s initially, 15s after 3m unchanged
        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=7))
        self.assertEqual(engine.step(now_mono=800.0, now_wall=1700.0), POLL_QUEUE_SECONDS)
        self.assertEqual(engine.step(now_mono=990.0, now_wall=1890.0), POLL_QUEUE_LONG_SECONDS)

        # Offline -> 45s initially, 60s after 5m unchanged
        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=0))
        self.assertEqual(engine.step(now_mono=1100.0, now_wall=2000.0), POLL_OFFLINE_SECONDS)
        self.assertEqual(engine.step(now_mono=1410.0, now_wall=2310.0), POLL_OFFLINE_LONG_SECONDS)

        # Early loaded match uses 60s heartbeat; after 4m uses 45s heartbeat
        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=6, mode=200, start_time=3000))
        api.live_response = ApiResult(ok=True, data=_make_live_game("1031103807", start_time=3000, has_hidden=False))
        self.assertEqual(engine.step(now_mono=1500.0, now_wall=3030.0), POLL_IN_GAME_EARLY_SECONDS)
        self.assertEqual(engine.step(now_mono=1760.0, now_wall=3300.0), POLL_IN_GAME_HEARTBEAT_SECONDS)

    def test_match_loading_retries_backoff_and_cap_without_infinite_polling(self) -> None:
        det = FakeDetector(game_running=True, uid="1031103807")
        api = FakeApi()
        states: List[AppState] = []
        engine = MatchPollerEngine(det, api, states.append)  # type: ignore[arg-type]

        api.player_response = ApiResult(ok=True, data=_make_player("1031103807", state=6, mode=200, start_time=1000))
        api.live_response = ApiResult(ok=False, error=ApiError("match_loading", 404, "Match is loading..."))

        now_m = 100.0
        now_w = 1030.0
        sleeps: List[float] = []
        for _ in range(MATCH_LOADING_MAX_RETRIES + 1):
            s = engine.step(now_mono=now_m, now_wall=now_w)
            sleeps.append(s)
            now_m += s + 1.0
            now_w += s + 1.0

        # Delays must increase progressively (10 -> 15 -> 20...) and cap at in-game heartbeat
        self.assertEqual(sleeps[0], MATCH_LOADING_RETRY_SECONDS)
        self.assertGreater(sleeps[1], sleeps[0])
        self.assertEqual(states[-1].phase, "in_game")
        live_count_after_cap = len(api.live_calls)
        # Subsequent ticks in the same match must NOT keep calling /live
        engine.step(now_mono=now_m + 60.0, now_wall=now_w + 60.0)
        self.assertEqual(len(api.live_calls), live_count_after_cap)

    def test_shared_cooldown_and_retry_after_halt_poller_without_network_call(self) -> None:
        det = FakeDetector(game_running=True, uid="1031103807")

        class CooldownFakeApi(FakeApi):
            def __init__(self) -> None:
                super().__init__()
                self._cd: Optional[ApiError] = None

            def cooldown_error(self) -> Optional[ApiError]:
                return self._cd

        api = CooldownFakeApi()
        states: List[AppState] = []
        engine = MatchPollerEngine(det, api, states.append)  # type: ignore[arg-type]

        # Simulate enricher triggering a 429 with Retry-After=95s
        api._cd = ApiError("rate_limited", 429, "Rate limited — backing off", retry_after_seconds=95.0)
        wait = engine.step(now_mono=10.0, now_wall=1000.0)
        self.assertEqual(wait, 95.0)
        self.assertEqual(api.player_calls, [])  # Zero outbound /player call made!
        self.assertEqual(states[-1].banner_kind, "warning")

        # Without Retry-After, 429 starts at POLL_RATE_LIMIT_BASE_SECONDS
        api._cd = None
        api.player_response = ApiResult(ok=False, error=ApiError("rate_limited", 429, "Rate limited"))
        engine2 = MatchPollerEngine(det, api, states.append)  # type: ignore[arg-type]
        wait2 = engine2.step(now_mono=10.0, now_wall=1000.0)
        self.assertEqual(wait2, POLL_RATE_LIMIT_BASE_SECONDS)

    def test_stale_match_and_closed_game_never_trigger_enrichment(self) -> None:
        det = FakeDetector(game_running=True, uid="100")
        recent_calls: List[str] = []
        profile_calls: List[str] = []

        class CountingApi(FakeApi):
            def fetch_player_recent_matches(self, uid: str, **_kw: object) -> ApiResult[PlayerRecentSummary]:
                recent_calls.append(uid)
                return ApiResult(
                    ok=True,
                    data=PlayerRecentSummary(uid=uid, matches_considered=2, competitive_only=True, heroes=(), fetched_at=1.0),
                )

            def fetch_player_profile_extras(self, uid: str) -> ApiResult[PlayerProfileExtras]:
                profile_calls.append(uid)
                return ApiResult(
                    ok=True,
                    data=PlayerProfileExtras(
                        uid=uid, peak_rank_info=build_rank_info(20, 4950.0), peak_rank_score=4950.0,
                        peak_season_label="S11", fetched_at=1.0,
                    ),
                )

        api = CountingApi()
        emitted: List[AppState] = []
        engine = MatchPollerEngine(det, api, emitted.append)  # type: ignore[arg-type]
        worker = LivePollerWorker(engine, enable_recent_enrichment=True, cache=ApiResponseCache(path=None))

        # Inject a stale state (game closed after a finished match) -> must make ZERO enrichment calls!
        live = _make_live_game("100", start_time=1000)
        worker._on_engine_state(
            AppState(
                game_running=False,
                auto_detect=True,
                uid="100",
                live_game=live,
                live_is_stale=True,
                phase="waiting_for_game",
                status_message="Waiting for Marvel Rivals to start...",
            )
        )
        worker._on_engine_state(
            AppState(
                game_running=True,
                auto_detect=True,
                uid="100",
                live_game=live,
                live_is_stale=True,
                phase="idle",
                status_message="Online — waiting for next match...",
            )
        )
        self.assertEqual(recent_calls, [])
        self.assertEqual(profile_calls, [])
        self.assertNotEqual(emitted[-1].recent_status, "loading")
        worker.stop()

    def test_enricher_skips_inline_peak_profiles_and_never_refetches_within_same_match(self) -> None:
        import threading

        recent_calls: List[str] = []
        profile_calls: List[str] = []
        done = threading.Event()

        class TrackingApi:
            def fetch_player_recent_matches(self, uid: str, **_kw: object) -> ApiResult[PlayerRecentSummary]:
                recent_calls.append(uid)
                return ApiResult(
                    ok=True,
                    data=PlayerRecentSummary(uid=uid, matches_considered=5, competitive_only=True, heroes=(), fetched_at=1.0),
                )

            def fetch_player_profile_extras(self, uid: str) -> ApiResult[PlayerProfileExtras]:
                profile_calls.append(uid)
                return ApiResult(
                    ok=True,
                    data=PlayerProfileExtras(
                        uid=uid, peak_rank_info=build_rank_info(21, 5050.0), peak_rank_score=5050.0,
                        peak_season_label="S11", fetched_at=1.0,
                    ),
                )

        # Member "100" already has inline peak_rank_info + wins/losses from /live -> must skip profile lookup!
        ally = LiveMember(
            entry_key="100", uid="100", name="InlinePeak", icon_url="https://rivalsdata.com/assets/icons/30000001.webp",
            side=0, rank_info=build_rank_info(19, 4850.0), rank_score=4850.0, qp_rank_info=None, qp_score=None,
            wins=15, losses=10, games=25, party_team_id=None, party_color=None, is_ai=False, is_wintrader=False,
            primary_role="Duelist", peak_rank_info=build_rank_info(21, 5050.0), peak_rank_score=5050.0,
            peak_season_label="S11",
        )
        enemy = LiveMember(
            entry_key="200", uid="200", name="NeedsPeak", icon_url=ally.icon_url, side=1,
            rank_info=build_rank_info(19, 4850.0), rank_score=4850.0, qp_rank_info=None, qp_score=None,
            wins=12, losses=8, games=20, party_team_id=None, party_color=None, is_ai=False, is_wintrader=False,
            primary_role="Duelist",
        )
        live = LiveGame(
            uid="100", start_time_seconds=5000,
            teams=(LiveTeam("Your Team", 0, (ally,), 4850.0, 0), LiveTeam("Enemy Team", 1, (enemy,), 4850.0, 0)),
            has_hidden_players=False, fetched_at=5025.0,
        )

        cache = ApiResponseCache(path=None)
        enricher = RecentMatchEnricher(
            api=TrackingApi(),  # type: ignore[arg-type]
            on_update=lambda *_a: None,
            on_profile_update=lambda pmap: done.set() if "200" in pmap else None,
            request_spacing=0.0,
            cache=cache,
        )
        enricher.ensure_for_game(live)
        self.assertTrue(done.wait(timeout=3.0))
        if enricher._thread is not None:
            enricher._thread.join(timeout=2.0)

        self.assertEqual(recent_calls, ["200", "100"])
        self.assertEqual(profile_calls, ["200"])  # "100" skipped because inline peak_rank_info was present!

        # Even if cache entries are artificially aged out, calling ensure_for_game on the SAME match
        # must NEVER re-fetch any UID already fetched during that match!
        for uid_k in list(cache._recent.keys()):
            ts, s, fp, neg = cache._recent[uid_k]
            cache._recent[uid_k] = (ts - 10000.0, s, fp, neg)
        snap, status, loaded, target = enricher.ensure_for_game(live)
        self.assertEqual(status, "ready")
        self.assertEqual(loaded, 2)
        self.assertEqual(target, 2)
        self.assertEqual(len(recent_calls), 2)
        self.assertEqual(len(profile_calls), 1)
        enricher.stop()


if __name__ == "__main__":
    unittest.main()
