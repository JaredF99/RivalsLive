"""Adaptive hands-free polling state machine and rate-limit-safe background worker."""

from __future__ import annotations

import inspect
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, List, Optional, Set, Tuple

from .api import ApiError, ApiResult, RivalsDataClient
from .cache import ApiResponseCache, GamesFingerprint
from .constants import (
    HIDDEN_REVEAL_DELAY_SECONDS,
    MATCH_LOAD_WAIT_SECONDS,
    MATCH_LOADING_MAX_RETRIES,
    MATCH_LOADING_MAX_RETRY_SECONDS,
    MATCH_LOADING_RETRY_SECONDS,
    POLL_GAME_CLOSED_SECONDS,
    POLL_IN_GAME_EARLY_SECONDS,
    POLL_IN_GAME_EARLY_WINDOW_SECONDS,
    POLL_IN_GAME_HEARTBEAT_SECONDS,
    POLL_LOBBY_AFK_SECONDS,
    POLL_LOBBY_IDLE_SECONDS,
    POLL_LOBBY_SECONDS,
    POLL_OFFLINE_LONG_SECONDS,
    POLL_OFFLINE_SECONDS,
    POLL_QUEUE_LONG_SECONDS,
    POLL_QUEUE_SECONDS,
    POLL_RATE_LIMIT_BASE_SECONDS,
    POLL_RATE_LIMIT_MAX_SECONDS,
    POLL_TURNSTILE_PAUSE_SECONDS,
    canonical_ban_hero_id,
)
from .detector import LocalDetection, LocalGameDetector
from .models import LiveGame, LiveMember, PlayerProfileExtras, PlayerRecentSummary, PlayerSummary

RECENT_PAUSE_COOLDOWN_SECONDS = 120.0
RECENT_REQUEST_SPACING_SECONDS = 0.08
RECENT_QUICKPLAY_SPACING_SECONDS = 0.10
ENRICHMENT_MAX_WORKERS = 8

MatchKey = Tuple[str, Optional[int]]


@dataclass(frozen=True)
class AppState:
    game_running: bool = False
    auto_detect: bool = True
    uid: Optional[str] = None
    uid_source: Optional[str] = None
    player: Optional[PlayerSummary] = None
    live_game: Optional[LiveGame] = None
    live_is_stale: bool = False
    phase: str = "waiting_for_game"  # waiting_for_game | no_uid | idle | in_queue | match_loading | in_game | unsupported_mode
    status_message: str = "Waiting for Marvel Rivals..."
    banner_kind: Optional[str] = None  # turnstile | warning | error | None
    banner_message: Optional[str] = None
    banner_detail: Optional[str] = None  # e.g. "waf" | "turnstile"
    turnstile_seq: int = 0
    last_updated: Optional[float] = None
    recent_by_uid: Dict[str, PlayerRecentSummary] = field(default_factory=dict)
    profiles_by_uid: Dict[str, PlayerProfileExtras] = field(default_factory=dict)
    recent_status: str = "idle"  # idle | loading | ready | paused
    recent_loaded_count: int = 0
    recent_target_count: int = 0


def _call_with_supported_kwargs(fn: Callable[..., object], *args: object, **kwargs: object) -> object:
    """Invoke fn passing only keyword args it accepts (keeps test fakes simple and decoupled)."""
    try:
        sig = inspect.signature(fn)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_varkw:
            return fn(*args, **kwargs)
        filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
        return fn(*args, **filtered)
    except (TypeError, ValueError):
        return fn(*args)


class MatchPollerEngine:
    """Pure, clock-injectable state machine driving hands-free UID and match refreshes."""

    def __init__(
        self,
        detector: LocalGameDetector,
        api: RivalsDataClient,
        on_state: Callable[[AppState], None],
        auto_detect: bool = True,
        manual_uid: Optional[str] = None,
    ) -> None:
        self.detector = detector
        self.api = api
        self.on_state = on_state

        self.auto_detect = auto_detect
        self.manual_uid = manual_uid

        self.state = AppState(auto_detect=auto_detect)
        self._active_uid: Optional[str] = None
        self._loaded_match_key: Optional[MatchKey] = None
        self._next_player_poll_mono: float = 0.0
        self._match_loading_retry_mono: float = 0.0
        self._match_loading_retries: int = 0
        self._pending_reveal_wall: Optional[float] = None
        self._backoff_seconds: float = 0.0
        self._force_refresh: bool = False
        self._status_signature: Optional[Tuple[Optional[int], Optional[int], bool]] = None
        self._status_since_mono: float = 0.0
        self._turnstile_seq: int = 0
        self._in_turnstile: bool = False
        self._last_turnstile_kind: str = ""

    def note_external_turnstile(self, err: ApiError) -> Tuple[int, str]:
        """Record a turnstile trigger encountered by background enrichment and return (seq, kind)."""
        challenge_kind = err.challenge_kind or "waf"
        if not self._in_turnstile or challenge_kind != self._last_turnstile_kind:
            self._turnstile_seq += 1
            self._in_turnstile = True
            self._last_turnstile_kind = challenge_kind
        return (self._turnstile_seq, challenge_kind)

    def force_refresh(self) -> None:
        """Clear error/turnstile backoff and schedule an immediate refresh on the next step."""
        self._force_refresh = True
        self._next_player_poll_mono = 0.0
        self._match_loading_retry_mono = 0.0
        self._backoff_seconds = 0.0
        self._in_turnstile = False
        self._last_turnstile_kind = ""

    def set_mode(self, auto_detect: bool, manual_uid: Optional[str] = None) -> None:
        cleaned = manual_uid.strip() if manual_uid else None
        changed = (auto_detect != self.auto_detect) or (cleaned != self.manual_uid)
        self.auto_detect = auto_detect
        self.manual_uid = cleaned
        if changed:
            # Avoid unnecessary immediate API refetch if switching mode keeps the exact same loaded UID
            same_uid_loaded = (
                self.state.player is not None
                and self._active_uid is not None
                and ((not auto_detect and cleaned == self._active_uid) or (auto_detect and self.state.game_running))
            )
            if not same_uid_loaded:
                self._force_refresh = True
                self._next_player_poll_mono = 0.0
                self._match_loading_retry_mono = 0.0
                self._backoff_seconds = 0.0

    def _emit(self, new_state: AppState) -> None:
        self.state = new_state
        self.on_state(new_state)

    def _shared_cooldown_error(self) -> Optional[ApiError]:
        fn = getattr(self.api, "cooldown_error", None)
        if callable(fn):
            try:
                err = fn()
                if isinstance(err, ApiError):
                    return err
            except Exception:
                pass
        return None

    def _fetch_live_compat(
        self,
        uid: str,
        fallback_start_time: Optional[int],
        bypass_cache: bool = False,
    ) -> ApiResult[LiveGame]:
        res = _call_with_supported_kwargs(
            self.api.fetch_live,
            uid,
            fallback_start_time=fallback_start_time,
            bypass_cache=bypass_cache,
        )
        return res  # type: ignore[return-value]

    def _reset_for_uid(self, new_uid: Optional[str], source: Optional[str], game_running: bool) -> None:
        self._active_uid = new_uid
        self._loaded_match_key = None
        self._next_player_poll_mono = 0.0
        self._match_loading_retry_mono = 0.0
        self._match_loading_retries = 0
        self._pending_reveal_wall = None
        self._backoff_seconds = 0.0
        self._status_signature = None
        self._status_since_mono = 0.0
        self._emit(
            AppState(
                game_running=game_running,
                auto_detect=self.auto_detect,
                uid=new_uid,
                uid_source=source,
                player=None,
                live_game=None,
                live_is_stale=False,
                phase="idle" if new_uid else "no_uid",
                status_message=f"Loading player {new_uid}..." if new_uid else "Waiting for account login...",
                banner_kind=None,
                banner_message=None,
                last_updated=self.state.last_updated,
            )
        )

    def _track_status_duration(self, player: PlayerSummary, now_mono: float) -> float:
        sig = (
            player.status.state if player.status is not None else None,
            player.status.game_mode_id if player.status is not None else None,
            player.presence_hidden,
        )
        if sig != self._status_signature:
            self._status_signature = sig
            self._status_since_mono = now_mono
            return 0.0
        return max(0.0, now_mono - self._status_since_mono)

    def _compute_idle_poll_interval(self, player: PlayerSummary, game_running: bool, unchanged_for: float) -> float:
        status = player.status
        if status is not None and status.in_queue:
            return POLL_QUEUE_LONG_SECONDS if unchanged_for >= 180.0 else POLL_QUEUE_SECONDS

        if player.presence_hidden:
            return POLL_OFFLINE_LONG_SECONDS

        if status is None or status.state in (0, 2, 3):
            return POLL_OFFLINE_LONG_SECONDS if unchanged_for >= 300.0 else POLL_OFFLINE_SECONDS

        if status.state == 5 or status.is_custom_room or status.is_practice_range:
            return POLL_LOBBY_AFK_SECONDS

        if not self.auto_detect and not game_running:
            return POLL_OFFLINE_LONG_SECONDS if unchanged_for >= 180.0 else POLL_LOBBY_IDLE_SECONDS

        if unchanged_for >= 600.0:
            return POLL_LOBBY_AFK_SECONDS
        if unchanged_for >= 180.0:
            return POLL_LOBBY_IDLE_SECONDS
        return POLL_LOBBY_SECONDS

    @staticmethod
    def _compute_in_game_heartbeat(start_time_seconds: Optional[int], now_wall: float) -> float:
        if start_time_seconds is not None:
            elapsed = now_wall - start_time_seconds
            if 0.0 <= elapsed < POLL_IN_GAME_EARLY_WINDOW_SECONDS:
                return POLL_IN_GAME_EARLY_SECONDS
        return POLL_IN_GAME_HEARTBEAT_SECONDS

    def _apply_error_backoff(self, err: ApiError, now_mono: float, now_wall: float) -> float:
        if err.kind == "turnstile_required":
            wait = max(POLL_TURNSTILE_PAUSE_SECONDS, err.retry_after_seconds or 0.0)
            wait = min(600.0, wait)
            self._next_player_poll_mono = now_mono + wait
            challenge_kind = err.challenge_kind or "waf"
            if not self._in_turnstile or challenge_kind != self._last_turnstile_kind:
                self._turnstile_seq += 1
                self._in_turnstile = True
                self._last_turnstile_kind = challenge_kind
            self._emit(
                AppState(
                    game_running=self.state.game_running,
                    auto_detect=self.auto_detect,
                    uid=self._active_uid,
                    uid_source=self.state.uid_source,
                    player=self.state.player,
                    live_game=self.state.live_game,
                    live_is_stale=self.state.live_is_stale,
                    phase=self.state.phase,
                    status_message=self.state.status_message,
                    banner_kind="turnstile",
                    banner_message=err.message,
                    banner_detail=challenge_kind,
                    turnstile_seq=self._turnstile_seq,
                    last_updated=now_wall,
                )
            )
            return wait

        if err.kind == "rate_limited":
            if self._backoff_seconds < POLL_RATE_LIMIT_BASE_SECONDS:
                next_backoff = POLL_RATE_LIMIT_BASE_SECONDS
            else:
                next_backoff = min(POLL_RATE_LIMIT_MAX_SECONDS, self._backoff_seconds * 2.0)
            wait = max(next_backoff, err.retry_after_seconds or 0.0)
            wait = min(600.0, wait)
            self._backoff_seconds = min(POLL_RATE_LIMIT_MAX_SECONDS, wait)
        else:
            if self._backoff_seconds <= 0.0:
                next_backoff = 20.0
            else:
                next_backoff = min(120.0, self._backoff_seconds * 2.0)
            wait = max(next_backoff, err.retry_after_seconds or 0.0)
            wait = min(300.0, wait)
            self._backoff_seconds = min(120.0, wait)

        self._next_player_poll_mono = now_mono + wait
        self._emit(
            AppState(
                game_running=self.state.game_running,
                auto_detect=self.auto_detect,
                uid=self._active_uid,
                uid_source=self.state.uid_source,
                player=self.state.player,
                live_game=self.state.live_game,
                live_is_stale=self.state.live_is_stale,
                phase=self.state.phase,
                status_message=self.state.status_message,
                banner_kind="warning" if err.kind in ("rate_limited", "network", "server_error") else "error",
                banner_message=f"{err.message} (retrying in {int(round(wait))}s)",
                last_updated=now_wall,
            )
        )
        return wait

    def step(self, now_mono: float, now_wall: float) -> float:
        """Advance state machine by one tick; returns recommended sleep duration in seconds."""
        detection: LocalDetection = self.detector.detect()
        game_running = detection.game_running

        if self.auto_detect:
            if not game_running:
                self._loaded_match_key = None
                self._pending_reveal_wall = None
                self._match_loading_retry_mono = 0.0
                self._match_loading_retries = 0
                self._emit(
                    AppState(
                        game_running=False,
                        auto_detect=True,
                        uid=detection.uid or self._active_uid,
                        uid_source=detection.source or self.state.uid_source,
                        player=self.state.player,
                        live_game=self.state.live_game,
                        live_is_stale=self.state.live_game is not None,
                        phase="waiting_for_game",
                        status_message="Waiting for Marvel Rivals to start...",
                        banner_kind=None,
                        banner_message=None,
                        last_updated=self.state.last_updated,
                    )
                )
                return POLL_GAME_CLOSED_SECONDS

            target_uid = detection.uid
            uid_source = detection.source
        else:
            target_uid = self.manual_uid
            uid_source = "manual"

        if not target_uid or not target_uid.isdigit():
            self._emit(
                AppState(
                    game_running=game_running,
                    auto_detect=self.auto_detect,
                    uid=None,
                    uid_source=None,
                    player=None,
                    live_game=None,
                    live_is_stale=False,
                    phase="no_uid",
                    status_message=(
                        "Marvel Rivals detected — waiting for account UID..."
                        if self.auto_detect
                        else "Enter a numeric UID to inspect a player."
                    ),
                    banner_kind=None,
                    banner_message=None,
                    last_updated=self.state.last_updated,
                )
            )
            return 3.0

        # Account switch detection
        if target_uid != self._active_uid:
            self._reset_for_uid(target_uid, uid_source, game_running)

        # Fetch /player when due (honoring shared global rate-limit/Turnstile cooldown)
        player = self.state.player
        need_player_poll = self._force_refresh or (player is None) or (now_mono >= self._next_player_poll_mono)
        did_player_poll = False
        if need_player_poll:
            cd_err = self._shared_cooldown_error()
            if cd_err is not None:
                return self._apply_error_backoff(cd_err, now_mono, now_wall)

            self._force_refresh = False
            res: ApiResult[PlayerSummary] = self.api.fetch_player(target_uid)
            if not res.ok or res.data is None:
                return self._apply_error_backoff(
                    res.error or ApiError("network", 0, "Failed to fetch player"),
                    now_mono,
                    now_wall,
                )
            self._backoff_seconds = 0.0
            self._in_turnstile = False
            self._last_turnstile_kind = ""
            player = res.data
            did_player_poll = True

        assert player is not None
        status = player.status
        unchanged_for = self._track_status_duration(player, now_mono)

        # Not in game (lobby, queue, online, post-game, offline, presence hidden)
        if status is None or not status.in_game:
            self._loaded_match_key = None
            self._pending_reveal_wall = None
            self._match_loading_retry_mono = 0.0
            self._match_loading_retries = 0
            in_queue = bool(status and status.in_queue)
            wait = self._compute_idle_poll_interval(player, game_running, unchanged_for)
            if did_player_poll or now_mono >= self._next_player_poll_mono:
                self._next_player_poll_mono = now_mono + wait
            else:
                wait = max(1.0, self._next_player_poll_mono - now_mono)
            phase = "in_queue" if in_queue else "idle"
            if player.presence_hidden:
                msg = "Presence hidden — checking periodically..."
            else:
                label = status.label if status else "Offline"
                msg = f"{label} — waiting for next match..."
            self._emit(
                AppState(
                    game_running=game_running,
                    auto_detect=self.auto_detect,
                    uid=target_uid,
                    uid_source=uid_source,
                    player=player,
                    live_game=self.state.live_game,
                    live_is_stale=self.state.live_game is not None,
                    phase=phase,
                    status_message=msg,
                    banner_kind=None,
                    banner_message=None,
                    last_updated=now_wall if did_player_poll else self.state.last_updated,
                )
            )
            return wait

        # Unsupported modes (Custom Room / Practice Range)
        if status.is_custom_room or status.is_practice_range:
            self._match_loading_retries = 0
            wait = POLL_LOBBY_AFK_SECONDS
            if did_player_poll or now_mono >= self._next_player_poll_mono:
                self._next_player_poll_mono = now_mono + wait
            else:
                wait = max(1.0, self._next_player_poll_mono - now_mono)
            msg = "Custom games are not supported" if status.is_custom_room else "In Practice Range"
            self._emit(
                AppState(
                    game_running=game_running,
                    auto_detect=self.auto_detect,
                    uid=target_uid,
                    uid_source=uid_source,
                    player=player,
                    live_game=self.state.live_game,
                    live_is_stale=self.state.live_game is not None,
                    phase="unsupported_mode",
                    status_message=msg,
                    banner_kind=None,
                    banner_message=None,
                    last_updated=now_wall if did_player_poll else self.state.last_updated,
                )
            )
            return wait

        # Player is in a standard live match!
        match_key: MatchKey = (target_uid, status.start_time_seconds)
        heartbeat_wait = self._compute_in_game_heartbeat(status.start_time_seconds, now_wall)

        # Case A: New match (not yet loaded)
        if self._loaded_match_key != match_key:
            # Respect rivalsdata.com's initial 20s match-loading window after start_time
            if status.start_time_seconds is not None:
                ready_wall = status.start_time_seconds + MATCH_LOAD_WAIT_SECONDS
                if now_wall < ready_wall:
                    remaining = max(1.0, min(MATCH_LOAD_WAIT_SECONDS, ready_wall - now_wall))
                    self._next_player_poll_mono = now_mono + heartbeat_wait
                    self._emit(
                        AppState(
                            game_running=game_running,
                            auto_detect=self.auto_detect,
                            uid=target_uid,
                            uid_source=uid_source,
                            player=player,
                            live_game=self.state.live_game,
                            live_is_stale=self.state.live_game is not None,
                            phase="match_loading",
                            status_message=f"New match detected — loading lobby ({int(remaining)}s)...",
                            banner_kind=None,
                            banner_message=None,
                            last_updated=now_wall,
                        )
                    )
                    return remaining

            if now_mono < self._match_loading_retry_mono:
                return max(1.0, self._match_loading_retry_mono - now_mono)

            cd_err = self._shared_cooldown_error()
            if cd_err is not None:
                return self._apply_error_backoff(cd_err, now_mono, now_wall)

            live_res = self._fetch_live_compat(
                target_uid,
                fallback_start_time=status.start_time_seconds,
                bypass_cache=False,
            )
            if live_res.ok and live_res.data is not None:
                self._backoff_seconds = 0.0
                self._in_turnstile = False
                self._last_turnstile_kind = ""
                self._loaded_match_key = match_key
                self._match_loading_retry_mono = 0.0
                self._match_loading_retries = 0
                live_game = live_res.data

                # Schedule automatic hidden-player reveal refresh if any non-AI player is anonymous
                self._pending_reveal_wall = None
                effective_start = live_game.start_time_seconds or status.start_time_seconds
                if live_game.has_hidden_players and effective_start is not None:
                    reveal_at = effective_start + HIDDEN_REVEAL_DELAY_SECONDS
                    if now_wall < reveal_at:
                        self._pending_reveal_wall = reveal_at
                    elif (now_wall - live_game.fetched_at) > 30.0:
                        # Cached /live from before reveal window passed; schedule one immediate unmask check
                        self._pending_reveal_wall = now_wall

                self._next_player_poll_mono = now_mono + self._compute_in_game_heartbeat(effective_start, now_wall)
                self._emit(
                    AppState(
                        game_running=game_running,
                        auto_detect=self.auto_detect,
                        uid=target_uid,
                        uid_source=uid_source,
                        player=player,
                        live_game=live_game,
                        live_is_stale=False,
                        phase="in_game",
                        status_message=status.label,
                        banner_kind=None,
                        banner_message=None,
                        last_updated=now_wall,
                    )
                )
                return self._compute_in_game_sleep(now_mono, now_wall)

            err = live_res.error or ApiError("network", 0, "Failed to fetch live game")
            if err.kind == "match_loading":
                retry_delay = min(
                    MATCH_LOADING_MAX_RETRY_SECONDS,
                    MATCH_LOADING_RETRY_SECONDS + self._match_loading_retries * 5.0,
                )
                self._match_loading_retries += 1

                if self._match_loading_retries > MATCH_LOADING_MAX_RETRIES:
                    # Stop hammering /live for an unloadable match until the next match begins
                    self._loaded_match_key = match_key
                    self._match_loading_retry_mono = 0.0
                    self._next_player_poll_mono = now_mono + heartbeat_wait
                    self._emit(
                        AppState(
                            game_running=game_running,
                            auto_detect=self.auto_detect,
                            uid=target_uid,
                            uid_source=uid_source,
                            player=player,
                            live_game=self.state.live_game,
                            live_is_stale=self.state.live_game is not None,
                            phase="in_game",
                            status_message=f"{status.label} — live lobby unavailable",
                            banner_kind=None,
                            banner_message=None,
                            last_updated=now_wall,
                        )
                    )
                    return heartbeat_wait

                self._match_loading_retry_mono = now_mono + retry_delay
                self._next_player_poll_mono = max(self._next_player_poll_mono, now_mono + heartbeat_wait)
                self._emit(
                    AppState(
                        game_running=game_running,
                        auto_detect=self.auto_detect,
                        uid=target_uid,
                        uid_source=uid_source,
                        player=player,
                        live_game=self.state.live_game,
                        live_is_stale=self.state.live_game is not None,
                        phase="match_loading",
                        status_message=f"Match is still loading — retrying in {int(retry_delay)}s...",
                        banner_kind=None,
                        banner_message=None,
                        last_updated=now_wall,
                    )
                )
                return retry_delay

            if err.kind == "custom_game":
                self._loaded_match_key = match_key
                self._match_loading_retries = 0
                self._next_player_poll_mono = now_mono + POLL_LOBBY_AFK_SECONDS
                self._emit(
                    AppState(
                        game_running=game_running,
                        auto_detect=self.auto_detect,
                        uid=target_uid,
                        uid_source=uid_source,
                        player=player,
                        live_game=self.state.live_game,
                        live_is_stale=self.state.live_game is not None,
                        phase="unsupported_mode",
                        status_message="Custom games are not supported",
                        banner_kind=None,
                        banner_message=None,
                        last_updated=now_wall,
                    )
                )
                return POLL_LOBBY_AFK_SECONDS

            if err.kind == "not_in_game":
                self._match_loading_retries = 0
                self._next_player_poll_mono = now_mono + POLL_LOBBY_SECONDS
                self._emit(
                    AppState(
                        game_running=game_running,
                        auto_detect=self.auto_detect,
                        uid=target_uid,
                        uid_source=uid_source,
                        player=player,
                        live_game=self.state.live_game,
                        live_is_stale=self.state.live_game is not None,
                        phase="idle",
                        status_message="Player is not currently in game",
                        banner_kind=None,
                        banner_message=None,
                        last_updated=now_wall,
                    )
                )
                return POLL_LOBBY_SECONDS

            return self._apply_error_backoff(err, now_mono, now_wall)

        # Case B: Match already loaded — check if delayed hidden-player reveal is due
        if self._pending_reveal_wall is not None and now_wall >= self._pending_reveal_wall:
            cd_err = self._shared_cooldown_error()
            if cd_err is not None:
                return self._apply_error_backoff(cd_err, now_mono, now_wall)

            self._pending_reveal_wall = None
            reveal_res = self._fetch_live_compat(
                target_uid,
                fallback_start_time=status.start_time_seconds,
                bypass_cache=True,
            )
            if reveal_res.ok and reveal_res.data is not None:
                self._backoff_seconds = 0.0
                self._in_turnstile = False
                self._last_turnstile_kind = ""
                # Successful /live proves the match is still active — skip redundant /player heartbeat
                self._next_player_poll_mono = now_mono + heartbeat_wait
                self._emit(
                    AppState(
                        game_running=game_running,
                        auto_detect=self.auto_detect,
                        uid=target_uid,
                        uid_source=uid_source,
                        player=player,
                        live_game=reveal_res.data,
                        live_is_stale=False,
                        phase="in_game",
                        status_message=status.label,
                        banner_kind=None,
                        banner_message=None,
                        last_updated=now_wall,
                    )
                )
                return self._compute_in_game_sleep(now_mono, now_wall)

            if reveal_res.error is not None:
                if reveal_res.error.kind in ("rate_limited", "turnstile_required"):
                    return self._apply_error_backoff(reveal_res.error, now_mono, now_wall)
                if reveal_res.error.kind == "not_in_game":
                    self._loaded_match_key = None
                    self._next_player_poll_mono = now_mono + POLL_LOBBY_SECONDS
                    self._emit(
                        AppState(
                            game_running=game_running,
                            auto_detect=self.auto_detect,
                            uid=target_uid,
                            uid_source=uid_source,
                            player=player,
                            live_game=self.state.live_game,
                            live_is_stale=self.state.live_game is not None,
                            phase="idle",
                            status_message="Match ended — waiting for next match...",
                            banner_kind=None,
                            banner_message=None,
                            last_updated=now_wall,
                        )
                    )
                    return POLL_LOBBY_SECONDS

        if did_player_poll and self.state.banner_kind is not None:
            self._emit(
                AppState(
                    game_running=game_running,
                    auto_detect=self.auto_detect,
                    uid=target_uid,
                    uid_source=uid_source,
                    player=player,
                    live_game=self.state.live_game,
                    live_is_stale=False,
                    phase="in_game",
                    status_message=status.label,
                    banner_kind=None,
                    banner_message=None,
                    last_updated=now_wall,
                )
            )

        if did_player_poll or now_mono >= self._next_player_poll_mono:
            self._next_player_poll_mono = now_mono + heartbeat_wait
        return self._compute_in_game_sleep(now_mono, now_wall)

    def _compute_in_game_sleep(self, now_mono: float, now_wall: float) -> float:
        wait = max(1.0, self._next_player_poll_mono - now_mono)
        if self._pending_reveal_wall is not None:
            reveal_in = max(1.0, self._pending_reveal_wall - now_wall)
            wait = min(wait, reveal_in)
        return wait


def _ordered_enrichment_members(live: LiveGame) -> List[LiveMember]:
    """Return non-hidden, non-AI LiveMembers ordered: Enemy Team first, then overlapping Allies, then rest."""
    if len(live.teams) == 0:
        return []
    ally_members: List[LiveMember] = list(live.teams[0].members) if len(live.teams) >= 1 else []
    enemy_members: List[LiveMember] = []
    for team in live.teams[1:]:
        enemy_members.extend(team.members)

    enemy_hero_ids: Set[int] = set()
    for m in enemy_members:
        for h in m.season_heroes or m.top_heroes:
            enemy_hero_ids.add(canonical_ban_hero_id(h.hero_id))

    def _valid(members: List[LiveMember]) -> List[LiveMember]:
        return [m for m in members if m.uid and m.uid.isdigit() and not m.is_ai]

    enemies_sorted = sorted(_valid(enemy_members), key=lambda m: (-m.games, -(m.rank_score or -1.0)))

    def _ally_overlap(m: LiveMember) -> int:
        heroes = m.season_heroes or m.top_heroes
        return 1 if any(canonical_ban_hero_id(h.hero_id) in enemy_hero_ids for h in heroes) else 0

    allies_sorted = sorted(
        _valid(ally_members),
        key=lambda m: (-_ally_overlap(m), -m.games, -(m.rank_score or -1.0)),
    )

    seen: Set[str] = set()
    ordered: List[LiveMember] = []
    for m in enemies_sorted + allies_sorted:
        assert m.uid is not None
        if m.uid not in seen:
            seen.add(m.uid)
            ordered.append(m)
    return ordered


def _member_games_fingerprint(member: LiveMember) -> Optional[GamesFingerprint]:
    if member.games > 0 or (member.wins + member.losses) > 0:
        return (member.wins, member.losses, member.games)
    return None


def _member_has_inline_profile(member: LiveMember) -> bool:
    """Return True if /live already supplied both all-season peak rank and seasonal comp W/L."""
    return member.peak_rank_info is not None and (member.wins + member.losses) > 0


class RecentMatchEnricher:
    """Rate-limit-safe background fetcher for cached recent matches and all-season peak ranks.

    Efficiency guarantees:
    - Persistent smart cache (24h peak profiles, 60m unchanged game-count recent matches).
    - Per-match once-only tracking: never re-fetches a UID during the same match, even if >20m long.
    - Skips profile calls when /live already provides peak rank + comp W/L, or when seeded by /player.
    - Cooperates with the shared ApiRateGovernor cooldown and cancels immediately on match end.
    """

    def __init__(
        self,
        api: RivalsDataClient,
        on_update: Callable[[Dict[str, PlayerRecentSummary], str, int, int], None],
        on_profile_update: Optional[Callable[[Dict[str, PlayerProfileExtras]], None]] = None,
        on_batch_update: Optional[
            Callable[[Dict[str, PlayerRecentSummary], Dict[str, PlayerProfileExtras], str, int, int], None]
        ] = None,
        request_spacing: float = RECENT_REQUEST_SPACING_SECONDS,
        pause_cooldown: float = RECENT_PAUSE_COOLDOWN_SECONDS,
        cache: Optional[ApiResponseCache] = None,
        max_workers: int = ENRICHMENT_MAX_WORKERS,
    ) -> None:
        self.api = api
        self.on_update = on_update
        self.on_profile_update = on_profile_update
        self.on_batch_update = on_batch_update
        self.request_spacing = request_spacing
        self.pause_cooldown = pause_cooldown
        self.cache = cache if cache is not None else ApiResponseCache(path=None)
        self.max_workers = max(1, int(max_workers))

        self._lock = threading.Lock()
        self._paused_until_mono: float = 0.0
        self._generation: int = 0
        self._active_key: Optional[Tuple[str, Optional[int], Tuple[str, ...]]] = None
        self._enriched_recent_for_match: Dict[MatchKey, Set[str]] = {}
        self._enriched_profiles_for_match: Dict[MatchKey, Set[str]] = {}
        self._stop = threading.Event()
        self._cancel_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _is_paused_locked(self, now_mono: float) -> bool:
        if now_mono < self._paused_until_mono:
            return True
        fn = getattr(self.api, "cooldown_remaining", None)
        if callable(fn):
            try:
                if float(fn()) > 0.0:
                    return True
            except Exception:
                pass
        return False

    def seed_player_summary(self, player: Optional[PlayerSummary]) -> None:
        """Cache peak rank / seasonal comp stats already returned by the poller's /player call."""
        if player is None or not player.uid:
            return
        if player.peak_rank_info is None and player.comp_wins is None and player.level is None:
            return
        extras = PlayerProfileExtras(
            uid=player.uid,
            peak_rank_info=player.peak_rank_info,
            peak_rank_score=player.peak_rank_score,
            peak_season_label=player.peak_season_label,
            comp_wins=player.comp_wins,
            comp_losses=player.comp_losses,
            level=player.level,
            fetched_at=time.time(),
        )
        self.cache.put_profile(extras, is_negative=False)

    def _mark_match_uid_locked(self, store: Dict[MatchKey, Set[str]], match_id: MatchKey, uid: str) -> None:
        bucket = store.setdefault(match_id, set())
        bucket.add(uid)
        if len(store) > 4:
            oldest_key = next(iter(store))
            if oldest_key != match_id:
                store.pop(oldest_key, None)

    def snapshot_profiles_for_game(
        self,
        live: Optional[LiveGame],
        allow_expired: bool = False,
    ) -> Dict[str, PlayerProfileExtras]:
        if live is None:
            return {}
        members = _ordered_enrichment_members(live)
        match_id: MatchKey = (live.uid, live.start_time_seconds)
        now_wall = time.time()
        with self._lock:
            done_for_match = set(self._enriched_profiles_for_match.get(match_id, ()))

        out: Dict[str, PlayerProfileExtras] = {}
        for m in members:
            assert m.uid is not None
            need_comp_wl = (m.wins + m.losses) == 0
            cached = self.cache.get_profile(
                m.uid,
                now_wall=now_wall,
                need_comp_wl=need_comp_wl,
                allow_expired=allow_expired or (m.uid in done_for_match),
            )
            if cached is not None:
                out[m.uid] = cached
        return out

    def snapshot_for_game(
        self,
        live: Optional[LiveGame],
        allow_expired: bool = False,
    ) -> Tuple[Dict[str, PlayerRecentSummary], str, int, int]:
        if live is None:
            return ({}, "idle", 0, 0)
        members = _ordered_enrichment_members(live)
        match_id: MatchKey = (live.uid, live.start_time_seconds)
        now_wall = time.time()
        now_mono = time.monotonic()

        with self._lock:
            done_for_match = set(self._enriched_recent_for_match.get(match_id, ()))
            paused = self._is_paused_locked(now_mono)

        result: Dict[str, PlayerRecentSummary] = {}
        for m in members:
            assert m.uid is not None
            fp = _member_games_fingerprint(m)
            cached = self.cache.get_recent(
                m.uid,
                games_fingerprint=fp,
                now_wall=now_wall,
                allow_expired=allow_expired or (m.uid in done_for_match),
            )
            if cached is not None:
                result[m.uid] = cached

        target = len(members)
        loaded = len(result)
        if target == 0 or loaded >= target:
            status = "ready"
        elif allow_expired:
            status = "ready" if loaded > 0 else "idle"
        elif paused:
            status = "paused"
        else:
            status = "loading"
        return (result, status, loaded, target)

    def _profiles_needed(self, live: LiveGame) -> List[LiveMember]:
        if (
            (self.on_profile_update is None and self.on_batch_update is None)
            or not hasattr(self.api, "fetch_player_profile_extras")
        ):
            return []
        members = _ordered_enrichment_members(live)
        match_id: MatchKey = (live.uid, live.start_time_seconds)
        now_wall = time.time()
        with self._lock:
            done_for_match = set(self._enriched_profiles_for_match.get(match_id, ()))

        needed: List[LiveMember] = []
        for m in members:
            assert m.uid is not None
            if m.uid in done_for_match or _member_has_inline_profile(m):
                continue
            need_comp_wl = (m.wins + m.losses) == 0
            if self.cache.get_profile(m.uid, now_wall=now_wall, need_comp_wl=need_comp_wl) is None:
                needed.append(m)
        return needed

    def ensure_for_game(
        self,
        live: Optional[LiveGame],
        is_quickplay: bool = False,
    ) -> Tuple[Dict[str, PlayerRecentSummary], str, int, int]:
        if live is None:
            self.cancel()
            return ({}, "idle", 0, 0)

        members = _ordered_enrichment_members(live)
        uids = [m.uid for m in members if m.uid is not None]
        key = (live.uid, live.start_time_seconds, tuple(uids))
        snap, status, loaded, target = self.snapshot_for_game(live)
        need_profiles = len(self._profiles_needed(live)) > 0

        with self._lock:
            if status == "paused" or (status == "ready" and not need_profiles):
                self._active_key = key
                return (snap, status, loaded, target)
            if self._active_key == key and self._thread is not None and self._thread.is_alive():
                return (snap, status, loaded, target)
            self._generation += 1
            gen = self._generation
            self._active_key = key
            self._cancel_evt.set()
            cancel_evt = threading.Event()
            self._cancel_evt = cancel_evt

        spacing = (
            max(self.request_spacing, RECENT_QUICKPLAY_SPACING_SECONDS)
            if (is_quickplay and self.request_spacing > 0.0)
            else self.request_spacing
        )

        self._thread = threading.Thread(
            target=self._run_enrichment,
            args=(gen, live, members, cancel_evt, spacing),
            name="RivalsRecentEnricher",
            daemon=True,
        )
        self._thread.start()
        return (snap, status, loaded, target)

    def clear_pause(self) -> None:
        with self._lock:
            self._paused_until_mono = 0.0

    def cancel(self) -> None:
        with self._lock:
            self._generation += 1
            self._active_key = None
            self._cancel_evt.set()

    def stop(self) -> None:
        self._stop.set()
        self.cancel()
        self.cache.flush()

    def _emit_snapshots(self, live: LiveGame, status: str, target: int) -> None:
        snap, _st, loaded, _tgt = self.snapshot_for_game(live)
        p_snap = self.snapshot_profiles_for_game(live)
        if self.on_batch_update is not None:
            self.on_batch_update(snap, p_snap, status, loaded, target)
            return
        self.on_update(snap, status, loaded, target)
        if self.on_profile_update is not None:
            self.on_profile_update(p_snap)

    @staticmethod
    def _split_enrichment_waves(live: LiveGame, members: List[LiveMember]) -> List[List[LiveMember]]:
        """Group ordered members into Wave 1 (Enemy Team) and Wave 2 (Ally Team)."""
        if len(live.teams) <= 1:
            return [members] if members else []
        ally_uids = {m.uid for m in live.teams[0].members if m.uid}
        enemies = [m for m in members if m.uid not in ally_uids]
        allies = [m for m in members if m.uid in ally_uids]
        waves: List[List[LiveMember]] = []
        if enemies:
            waves.append(enemies)
        if allies:
            waves.append(allies)
        return waves

    def _run_enrichment(
        self,
        gen: int,
        live: LiveGame,
        members: List[LiveMember],
        cancel_evt: threading.Event,
        spacing: float,
    ) -> None:
        match_id: MatchKey = (live.uid, live.start_time_seconds)
        target = len(members)
        want_profiles = (
            (self.on_profile_update is not None or self.on_batch_update is not None)
            and hasattr(self.api, "fetch_player_profile_extras")
        )
        wave_paused = threading.Event()
        waves = self._split_enrichment_waves(live, members)

        def _fetch_one(kind: str, member: LiveMember) -> None:
            assert member.uid is not None
            uid = member.uid
            if self._stop.is_set() or cancel_evt.is_set() or wave_paused.is_set():
                return
            with self._lock:
                if gen != self._generation:
                    return
                if self._is_paused_locked(time.monotonic()):
                    wave_paused.set()
                    return

            if kind == "profile":
                pres = _call_with_supported_kwargs(
                    self.api.fetch_player_profile_extras,
                    uid,
                    stop_event=cancel_evt,
                    min_spacing_override=spacing,
                )
                assert isinstance(pres, ApiResult)
                now_after_mono = time.monotonic()
                now_after_wall = time.time()
                with self._lock:
                    if gen != self._generation or self._stop.is_set() or cancel_evt.is_set():
                        return
                if pres.error is not None and pres.error.kind == "cancelled":
                    return
                if pres.ok and pres.data is not None:
                    is_neg = (
                        pres.data.peak_rank_info is None
                        and pres.data.comp_wins is None
                        and pres.data.level is None
                    )
                    self.cache.put_profile(pres.data, now_wall=now_after_wall, is_negative=is_neg)
                    with self._lock:
                        self._mark_match_uid_locked(self._enriched_profiles_for_match, match_id, uid)
                elif pres.error is not None and pres.error.kind in ("turnstile_required", "rate_limited"):
                    cooldown = max(self.pause_cooldown, pres.error.retry_after_seconds or 0.0)
                    with self._lock:
                        self._paused_until_mono = max(self._paused_until_mono, now_after_mono + cooldown)
                    wave_paused.set()
                else:
                    self.cache.put_profile(
                        PlayerProfileExtras(
                            uid=uid,
                            peak_rank_info=None,
                            peak_rank_score=None,
                            peak_season_label=None,
                            fetched_at=now_after_wall,
                        ),
                        now_wall=now_after_wall,
                        is_negative=True,
                    )
                    with self._lock:
                        self._mark_match_uid_locked(self._enriched_profiles_for_match, match_id, uid)
                return

            # kind == "recent"
            fp = _member_games_fingerprint(member)
            res = _call_with_supported_kwargs(
                self.api.fetch_player_recent_matches,
                uid,
                stop_event=cancel_evt,
                min_spacing_override=spacing,
            )
            assert isinstance(res, ApiResult)
            now_after_mono = time.monotonic()
            now_after_wall = time.time()
            with self._lock:
                if gen != self._generation or self._stop.is_set() or cancel_evt.is_set():
                    return
            if res.error is not None and res.error.kind == "cancelled":
                return
            if res.ok and res.data is not None:
                is_neg = res.data.matches_considered == 0
                self.cache.put_recent(res.data, games_fingerprint=fp, now_wall=now_after_wall, is_negative=is_neg)
                with self._lock:
                    self._mark_match_uid_locked(self._enriched_recent_for_match, match_id, uid)
            elif res.error is not None and res.error.kind in ("turnstile_required", "rate_limited"):
                cooldown = max(self.pause_cooldown, res.error.retry_after_seconds or 0.0)
                with self._lock:
                    self._paused_until_mono = max(self._paused_until_mono, now_after_mono + cooldown)
                wave_paused.set()
            else:
                self.cache.put_recent(
                    PlayerRecentSummary(
                        uid=uid,
                        matches_considered=0,
                        competitive_only=False,
                        heroes=(),
                        fetched_at=now_after_wall,
                    ),
                    games_fingerprint=fp,
                    now_wall=now_after_wall,
                    is_negative=True,
                )
                with self._lock:
                    self._mark_match_uid_locked(self._enriched_recent_for_match, match_id, uid)

        try:
            start_mono = time.monotonic()
            for wave_idx, wave_members in enumerate(waves):
                if self._stop.is_set() or cancel_evt.is_set() or wave_paused.is_set():
                    break
                with self._lock:
                    if gen != self._generation:
                        return
                    if self._is_paused_locked(time.monotonic()):
                        wave_paused.set()
                        break

                profile_tasks: List[Tuple[str, LiveMember]] = []
                recent_tasks: List[Tuple[str, LiveMember]] = []
                for member in wave_members:
                    assert member.uid is not None
                    uid = member.uid
                    # Prioritize /player profiles (Peak Rank + Account Level) first in each wave
                    if want_profiles:
                        if _member_has_inline_profile(member):
                            with self._lock:
                                self._mark_match_uid_locked(self._enriched_profiles_for_match, match_id, uid)
                        else:
                            with self._lock:
                                prof_done = uid in self._enriched_profiles_for_match.get(match_id, ())
                            if not prof_done:
                                need_comp_wl = (member.wins + member.losses) == 0
                                if self.cache.get_profile(uid, need_comp_wl=need_comp_wl) is not None:
                                    with self._lock:
                                        self._mark_match_uid_locked(self._enriched_profiles_for_match, match_id, uid)
                                else:
                                    profile_tasks.append(("profile", member))

                    fp = _member_games_fingerprint(member)
                    with self._lock:
                        rec_done = uid in self._enriched_recent_for_match.get(match_id, ())
                    if not rec_done:
                        if self.cache.get_recent(uid, games_fingerprint=fp) is not None:
                            with self._lock:
                                self._mark_match_uid_locked(self._enriched_recent_for_match, match_id, uid)
                        else:
                            recent_tasks.append(("recent", member))

                tasks = profile_tasks + recent_tasks

                if tasks:
                    workers = min(self.max_workers, len(tasks))
                    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="RivalsEnrich") as pool:
                        futures = [pool.submit(_fetch_one, kind, m) for kind, m in tasks]
                        for fut in as_completed(futures):
                            try:
                                fut.result()
                            except Exception:
                                pass

                if wave_paused.is_set():
                    break

                # If Wave 1 took >1.8s on a slow link and Wave 2 remains, show Wave 1 right away;
                # otherwise wait ~1s more so ALL 12 players' peak ranks & recent stats pop in together!
                if wave_idx == 0 and len(waves) > 1 and (time.monotonic() - start_mono) >= 1.8:
                    with self._lock:
                        if gen != self._generation or self._stop.is_set() or cancel_evt.is_set():
                            return
                    self._emit_snapshots(live, "loading", target)

            with self._lock:
                if gen != self._generation or self._stop.is_set() or cancel_evt.is_set():
                    return
            final_status = "paused" if wave_paused.is_set() else "ready"
            self._emit_snapshots(live, final_status, target)
        finally:
            self.cache.flush()


class LivePollerWorker:
    """Runs MatchPollerEngine on a single low-overhead daemon thread with instant wakeup."""

    def __init__(
        self,
        engine: MatchPollerEngine,
        enable_recent_enrichment: bool = True,
        cache: Optional[ApiResponseCache] = None,
    ) -> None:
        self.engine = engine
        self._outer_on_state = engine.on_state
        self._enable_recent_enrichment = enable_recent_enrichment
        self._last_base_state: Optional[AppState] = None
        self._last_recent_map: Dict[str, PlayerRecentSummary] = {}
        self._last_profiles_map: Dict[str, PlayerProfileExtras] = {}
        self._last_recent_status: str = "idle"
        self._last_recent_loaded: int = 0
        self._last_recent_target: int = 0
        self._state_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

        shared_cache = cache if cache is not None else getattr(engine.api, "cache", None)
        self.enricher = RecentMatchEnricher(
            api=engine.api,
            on_update=self._on_recent_update,
            on_profile_update=self._on_profile_update,
            on_batch_update=self._on_batch_update,
            cache=shared_cache,
        )
        self.engine.on_state = self._on_engine_state

    def _on_engine_state(self, state: AppState) -> None:
        if state.player is not None:
            self.enricher.seed_player_summary(state.player)
        with self._state_lock:
            self._last_base_state = state

        if state.live_game is not None:
            active_live_match = (
                self._enable_recent_enrichment
                and state.phase == "in_game"
                and not state.live_is_stale
            )
            if active_live_match:
                is_qp = bool(
                    state.player is not None
                    and state.player.status is not None
                    and state.player.status.game_mode_id == 100
                )
                recent_map, recent_status, loaded, target = self.enricher.ensure_for_game(
                    state.live_game,
                    is_quickplay=is_qp,
                )
                profiles_map = self.enricher.snapshot_profiles_for_game(state.live_game)
            else:
                # Never fire network enrichment for finished/stale matches or when game is closed!
                self.enricher.cancel()
                recent_map, recent_status, loaded, target = self.enricher.snapshot_for_game(
                    state.live_game,
                    allow_expired=True,
                )
                profiles_map = self.enricher.snapshot_profiles_for_game(
                    state.live_game,
                    allow_expired=True,
                )

            with self._state_lock:
                self._last_recent_map = dict(recent_map)
                self._last_profiles_map = dict(profiles_map)
                self._last_recent_status = recent_status
                self._last_recent_loaded = loaded
                self._last_recent_target = target
            enriched = replace(
                state,
                recent_by_uid=dict(recent_map),
                profiles_by_uid=dict(profiles_map),
                recent_status=recent_status,
                recent_loaded_count=loaded,
                recent_target_count=target,
            )
            self._outer_on_state(enriched)
        else:
            self.enricher.cancel()
            self._outer_on_state(state)

    def _on_batch_update(
        self,
        recent_map: Dict[str, PlayerRecentSummary],
        profiles_map: Dict[str, PlayerProfileExtras],
        status: str,
        loaded: int,
        target: int,
    ) -> None:
        with self._state_lock:
            base = self._last_base_state
            self._last_recent_map = dict(recent_map)
            self._last_profiles_map = dict(profiles_map)
            self._last_recent_status = status
            self._last_recent_loaded = loaded
            self._last_recent_target = target
        if base is None or base.live_game is None or base.live_is_stale or base.phase != "in_game":
            return
        enriched = replace(
            base,
            recent_by_uid=dict(recent_map),
            profiles_by_uid=dict(profiles_map),
            recent_status=status,
            recent_loaded_count=loaded,
            recent_target_count=target,
        )
        if status == "paused" and enriched.banner_kind is None:
            cd_err = self.engine._shared_cooldown_error()
            if cd_err is not None and cd_err.kind == "turnstile_required":
                with self._lock:
                    seq, detail = self.engine.note_external_turnstile(cd_err)
                enriched = replace(
                    enriched,
                    banner_kind="turnstile",
                    banner_message=cd_err.message,
                    banner_detail=detail,
                    turnstile_seq=seq,
                )
        self._outer_on_state(enriched)

    def _on_recent_update(
        self,
        recent_map: Dict[str, PlayerRecentSummary],
        status: str,
        loaded: int,
        target: int,
    ) -> None:
        with self._state_lock:
            base = self._last_base_state
            self._last_recent_map = dict(recent_map)
            self._last_recent_status = status
            self._last_recent_loaded = loaded
            self._last_recent_target = target
            profiles_map = dict(self._last_profiles_map)
        if base is None or base.live_game is None or base.live_is_stale or base.phase != "in_game":
            return
        enriched = replace(
            base,
            recent_by_uid=dict(recent_map),
            profiles_by_uid=profiles_map,
            recent_status=status,
            recent_loaded_count=loaded,
            recent_target_count=target,
        )
        self._outer_on_state(enriched)

    def _on_profile_update(self, profiles_map: Dict[str, PlayerProfileExtras]) -> None:
        with self._state_lock:
            base = self._last_base_state
            self._last_profiles_map = dict(profiles_map)
            recent_map = dict(self._last_recent_map)
            status = self._last_recent_status
            loaded = self._last_recent_loaded
            target = self._last_recent_target
        if base is None or base.live_game is None or base.live_is_stale or base.phase != "in_game":
            return
        enriched = replace(
            base,
            recent_by_uid=recent_map,
            profiles_by_uid=dict(profiles_map),
            recent_status=status,
            recent_loaded_count=loaded,
            recent_target_count=target,
        )
        self._outer_on_state(enriched)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="RivalsLivePoller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.enricher.stop()
        close_fn = getattr(self.engine.api, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def set_mode(self, auto_detect: bool, manual_uid: Optional[str] = None) -> None:
        with self._lock:
            self.engine.set_mode(auto_detect, manual_uid)
        self._wake.set()

    def resume_after_verification(self) -> None:
        """Clear cooldowns/pauses and immediately wake the poller after Cloudflare verification."""
        clear_fn = getattr(self.engine.api, "clear_cooldown", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                pass
        self.enricher.clear_pause()
        with self._lock:
            self.engine.force_refresh()
        self._wake.set()

    def _sleep_with_local_watch(self, sleep_s: float) -> None:
        """Sleep up to sleep_s, waking early if local game process closes or UID switches (0 API calls)."""
        deadline = time.monotonic() + max(0.5, sleep_s)
        with self._lock:
            watch_local = self.engine.auto_detect
            last_running = self.engine.state.game_running
            last_uid = self.engine.state.uid

        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            chunk = min(remaining, POLL_GAME_CLOSED_SECONDS) if watch_local else remaining
            if self._wake.wait(timeout=chunk):
                return
            if self._stop.is_set():
                return
            if watch_local and (deadline - time.monotonic()) > 0.5:
                try:
                    det = self.engine.detector.detect()
                    if det.game_running != last_running or (det.game_running and det.uid != last_uid):
                        return
                except Exception:
                    pass

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                with self._lock:
                    sleep_s = self.engine.step(time.monotonic(), time.time())
            except Exception:
                sleep_s = 15.0
            self._sleep_with_local_watch(sleep_s)
