"""Direct ad-free HTTPS client for api.rivalsdata.com with keep-alive pooling,
shared rate-limit governance, in-flight deduplication, and deduplicated icon cache.
"""

from __future__ import annotations

import email.utils
import gzip
import hashlib
import http.client
import io
import json
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Deque, Dict, Generic, Mapping, Optional, Tuple, TypeVar

from PIL import Image

from .cache import ApiResponseCache
from .constants import (
    API_BASE_URL,
    ASSETS_DIR,
    DEFAULT_AVATAR_URL,
    POLL_RATE_LIMIT_BASE_SECONDS,
    POLL_RATE_LIMIT_MAX_SECONDS,
    POLL_TURNSTILE_PAUSE_SECONDS,
    SITE_BASE_URL,
    resolve_app_data_dir,
)
from .models import (
    LiveGame,
    PlayerProfileExtras,
    PlayerRecentSummary,
    PlayerSummary,
    parse_live_game,
    parse_player_summary,
    parse_recent_matches,
)

T = TypeVar("T")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Global pacing tuned for fast parallel match loading while avoiding burst 429s
DEFAULT_INTERACTIVE_SPACING_SECONDS = 0.12
DEFAULT_BACKGROUND_SPACING_SECONDS = 0.08
DEFAULT_BACKGROUND_JITTER_SECONDS = 0.03
DEFAULT_MAX_BG_REQUESTS_PER_MINUTE = 60
POOL_MAX_IDLE_PER_HOST = 8
POOL_IDLE_TTL_SECONDS = 45.0
ICON_RAW_MEM_LIMIT = 128


@dataclass(frozen=True)
class ApiError:
    kind: str  # not_in_game | match_loading | custom_game | turnstile_required | rate_limited | server_error | network | bad_request | cancelled
    status: int
    message: str
    raw: str = ""
    retry_after_seconds: Optional[float] = None
    challenge_kind: str = ""  # "" | "waf" | "turnstile"


@dataclass(frozen=True)
class ApiResult(Generic[T]):
    ok: bool
    data: Optional[T] = None
    error: Optional[ApiError] = None


def parse_retry_after_seconds(headers: Mapping[str, str], now_wall: Optional[float] = None) -> Optional[float]:
    """Extract Retry-After or X-RateLimit-Reset header as clamped seconds, if present."""
    now = time.time() if now_wall is None else now_wall
    low = {str(k).lower(): str(v).strip() for k, v in headers.items() if v is not None}

    raw_ra = low.get("retry-after")
    if raw_ra:
        try:
            secs = float(raw_ra)
            if secs > 0:
                return max(5.0, min(600.0, secs))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(raw_ra)
                if dt is not None:
                    delta = dt.timestamp() - now
                    if delta > 0:
                        return max(5.0, min(600.0, delta))
            except Exception:
                pass

    for key in ("x-ratelimit-reset", "ratelimit-reset"):
        raw_reset = low.get(key)
        if not raw_reset:
            continue
        try:
            val = float(raw_reset)
            delta = (val - now) if val > 1_000_000_000 else val
            if delta > 0:
                return max(5.0, min(600.0, delta))
        except ValueError:
            continue

    return None


def _decompress_body(raw_bytes: bytes, content_encoding: str) -> bytes:
    enc = content_encoding.strip().lower()
    if not raw_bytes or not enc or enc == "identity":
        return raw_bytes
    try:
        if "gzip" in enc:
            return gzip.decompress(raw_bytes)
        if "deflate" in enc:
            try:
                return zlib.decompress(raw_bytes)
            except zlib.error:
                return zlib.decompress(raw_bytes, -zlib.MAX_WBITS)
    except Exception:
        return raw_bytes
    return raw_bytes


class ApiRateGovernor:
    """Thread-safe shared pacing, rolling-window budget, and 429/Turnstile circuit breaker."""

    def __init__(
        self,
        min_interactive_spacing: float = DEFAULT_INTERACTIVE_SPACING_SECONDS,
        min_bg_spacing: float = DEFAULT_BACKGROUND_SPACING_SECONDS,
        bg_jitter: float = DEFAULT_BACKGROUND_JITTER_SECONDS,
        max_bg_per_minute: int = DEFAULT_MAX_BG_REQUESTS_PER_MINUTE,
        clock: Any = time.monotonic,
    ) -> None:
        self.min_interactive_spacing = max(0.0, min_interactive_spacing)
        self.min_bg_spacing = max(0.0, min_bg_spacing)
        self.bg_jitter = max(0.0, bg_jitter)
        self.max_bg_per_minute = max(0, max_bg_per_minute)
        self._clock = clock

        self._lock = threading.Lock()
        self._next_slot_mono: float = 0.0
        self._recent_timestamps: Deque[float] = deque()
        self._cooldown_until_mono: float = 0.0
        self._cooldown_error: Optional[ApiError] = None
        self._consecutive_rate_limits: int = 0
        self._consecutive_turnstiles: int = 0

    def cooldown_remaining(self, now_mono: Optional[float] = None) -> float:
        now = self._clock() if now_mono is None else now_mono
        with self._lock:
            return max(0.0, self._cooldown_until_mono - now)

    def cooldown_error(self, now_mono: Optional[float] = None) -> Optional[ApiError]:
        now = self._clock() if now_mono is None else now_mono
        with self._lock:
            rem = self._cooldown_until_mono - now
            if rem <= 0.0 or self._cooldown_error is None:
                return None
            base = self._cooldown_error
            return ApiError(
                kind=base.kind,
                status=base.status,
                message=base.message,
                raw=base.raw,
                retry_after_seconds=rem,
                challenge_kind=base.challenge_kind,
            )

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_rate_limits = 0
            self._consecutive_turnstiles = 0
            self._cooldown_error = None
            self._cooldown_until_mono = 0.0

    def clear_cooldown(self) -> None:
        """Immediately clear active 429/Turnstile cooldown (e.g. right after in-app verification)."""
        self.record_success()

    def record_error(self, err: ApiError, now_mono: Optional[float] = None) -> float:
        """Record a server rate-limit or Turnstile error; returns applied cooldown duration."""
        now = self._clock() if now_mono is None else now_mono
        if err.kind not in ("rate_limited", "turnstile_required"):
            return 0.0

        with self._lock:
            if err.kind == "turnstile_required":
                self._consecutive_turnstiles += 1
                base = min(
                    POLL_RATE_LIMIT_MAX_SECONDS,
                    POLL_TURNSTILE_PAUSE_SECONDS * (2 ** min(2, self._consecutive_turnstiles - 1)),
                )
            else:
                self._consecutive_rate_limits += 1
                base = min(
                    POLL_RATE_LIMIT_MAX_SECONDS,
                    POLL_RATE_LIMIT_BASE_SECONDS * (2 ** min(3, self._consecutive_rate_limits - 1)),
                )

            wait = max(base, err.retry_after_seconds or 0.0)
            wait = min(600.0, wait)
            until = now + wait
            if until > self._cooldown_until_mono:
                self._cooldown_until_mono = until
                self._cooldown_error = ApiError(
                    kind=err.kind,
                    status=err.status,
                    message=err.message,
                    raw=err.raw,
                    retry_after_seconds=wait,
                    challenge_kind=err.challenge_kind,
                )
            return max(0.0, self._cooldown_until_mono - now)

    def acquire(
        self,
        priority: str = "interactive",
        stop_event: Optional[threading.Event] = None,
        min_spacing_override: Optional[float] = None,
    ) -> Optional[ApiError]:
        """Reserve a request slot, sleeping politely if needed.

        Returns an ApiError (without making any network call) if a global cooldown is active
        or if cancelled via stop_event while waiting.
        """
        is_bg = priority == "background"

        while True:
            with self._lock:
                now = self._clock()

                # Never hit the network while a 429 or Turnstile cooldown is active
                rem = self._cooldown_until_mono - now
                if rem > 0.0 and self._cooldown_error is not None:
                    base = self._cooldown_error
                    return ApiError(
                        kind=base.kind,
                        status=base.status,
                        message=base.message,
                        raw=base.raw,
                        retry_after_seconds=rem,
                        challenge_kind=base.challenge_kind,
                    )

                # Prune timestamps older than 60s
                cutoff = now - 60.0
                while self._recent_timestamps and self._recent_timestamps[0] <= cutoff:
                    self._recent_timestamps.popleft()

                wait_for = max(0.0, self._next_slot_mono - now)

                # Soft rolling-minute ceiling applies to background enrichment only
                if is_bg and self.max_bg_per_minute > 0 and len(self._recent_timestamps) >= self.max_bg_per_minute:
                    window_wait = max(0.0, (self._recent_timestamps[0] + 60.0) - now)
                    wait_for = max(wait_for, window_wait)

                if wait_for <= 0.001:
                    if min_spacing_override is not None:
                        spacing = max(0.0, min_spacing_override)
                    elif is_bg:
                        spacing = self.min_bg_spacing
                    else:
                        spacing = self.min_interactive_spacing

                    jitter = (
                        random.uniform(0.0, self.bg_jitter)
                        if (is_bg and spacing > 0.0 and self.bg_jitter > 0.0)
                        else 0.0
                    )
                    self._next_slot_mono = max(self._next_slot_mono, now) + spacing + jitter
                    self._recent_timestamps.append(now)
                    return None

            if stop_event is not None:
                if stop_event.wait(timeout=wait_for):
                    return ApiError(kind="cancelled", status=0, message="Request cancelled")
            else:
                time.sleep(wait_for)


class _HostConnectionPool:
    """Thread-safe persistent HTTP/HTTPS keep-alive connection pool using stdlib http.client."""

    def __init__(
        self,
        max_idle_per_host: int = POOL_MAX_IDLE_PER_HOST,
        idle_ttl: float = POOL_IDLE_TTL_SECONDS,
    ) -> None:
        self._max_idle = max_idle_per_host
        self._idle_ttl = idle_ttl
        self._ssl_ctx = ssl.create_default_context()
        self._lock = threading.Lock()
        # (scheme, host, port) -> deque of (last_used_mono, HTTPConnection)
        self._pools: Dict[Tuple[str, str, int], Deque[Tuple[float, http.client.HTTPConnection]]] = {}

    def _checkout(
        self, scheme: str, host: str, port: int, timeout: float
    ) -> Tuple[http.client.HTTPConnection, bool]:
        key = (scheme, host, port)
        now = time.monotonic()
        with self._lock:
            bucket = self._pools.get(key)
            while bucket:
                last_used, conn = bucket.pop()
                if (now - last_used) <= self._idle_ttl and conn.sock is not None:
                    conn.timeout = timeout
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass
                    return (conn, True)
                try:
                    conn.close()
                except Exception:
                    pass

        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return (conn, False)

    def _checkin(self, scheme: str, host: str, port: int, conn: http.client.HTTPConnection) -> None:
        key = (scheme, host, port)
        now = time.monotonic()
        with self._lock:
            bucket = self._pools.setdefault(key, deque())
            while len(bucket) >= self._max_idle:
                _ts, old = bucket.popleft()
                try:
                    old.close()
                except Exception:
                    pass
            bucket.append((now, conn))

    def request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes] = None,
        timeout: float = 15.0,
        max_redirects: int = 3,
    ) -> Tuple[int, Dict[str, str], bytes]:
        """Execute an HTTP(S) request over a pooled keep-alive connection (falls back to urllib if proxied)."""
        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "https").lower()

        # Respect system/environment HTTP(S) proxies cleanly via urllib fallback
        proxies = urllib.request.getproxies()
        if proxies.get(scheme) or proxies.get("all"):
            return self._urllib_fallback(method, url, headers, body, timeout)

        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        req_headers = dict(headers)
        req_headers.setdefault("Connection", "keep-alive")
        req_headers.setdefault("Accept-Encoding", "gzip, deflate")

        for attempt in range(2):
            conn, reused = self._checkout(scheme, host, port, timeout)
            try:
                conn.request(method, target, body=body, headers=req_headers)
                resp = conn.getresponse()
                raw_bytes = resp.read()
                resp_headers = {k: v for k, v in resp.getheaders()}
                status = int(resp.status)
                will_close = resp.will_close

                if not will_close and conn.sock is not None:
                    self._checkin(scheme, host, port, conn)
                else:
                    try:
                        conn.close()
                    except Exception:
                        pass

                # Follow GET redirects (e.g. CDN icon assets)
                if method == "GET" and status in (301, 302, 303, 307, 308) and max_redirects > 0:
                    loc = resp_headers.get("Location") or resp_headers.get("location")
                    if loc:
                        next_url = urllib.parse.urljoin(url, loc)
                        return self.request(
                            method,
                            next_url,
                            headers,
                            body=None,
                            timeout=timeout,
                            max_redirects=max_redirects - 1,
                        )

                content_enc = resp_headers.get("Content-Encoding") or resp_headers.get("content-encoding") or ""
                return (status, resp_headers, _decompress_body(raw_bytes, content_enc))

            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                ConnectionResetError,
                BrokenPipeError,
            ):
                try:
                    conn.close()
                except Exception:
                    pass
                # Retry ONCE only when a previously pooled idle keep-alive socket was closed by server
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise

        raise ConnectionError("Failed to execute HTTP request")

    @staticmethod
    def _urllib_fallback(
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> Tuple[int, Dict[str, str], bytes]:
        req_headers = dict(headers)
        req_headers.setdefault("Accept-Encoding", "gzip, deflate")
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
                resp_headers = dict(resp.headers.items())
                content_enc = resp_headers.get("Content-Encoding") or resp_headers.get("content-encoding") or ""
                return (int(resp.status), resp_headers, _decompress_body(raw_bytes, content_enc))
        except urllib.error.HTTPError as exc:
            raw_bytes = b""
            try:
                raw_bytes = exc.read()
            except Exception:
                pass
            resp_headers = dict(exc.headers.items()) if exc.headers else {}
            content_enc = resp_headers.get("Content-Encoding") or resp_headers.get("content-encoding") or ""
            return (int(exc.code), resp_headers, _decompress_body(raw_bytes, content_enc))

    def close(self) -> None:
        with self._lock:
            for bucket in self._pools.values():
                while bucket:
                    _ts, conn = bucket.popleft()
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._pools.clear()


class RivalsDataClient:
    """Lightweight keep-alive HTTPS JSON client for rivalsdata.com — never fetches ads or HTML."""

    def __init__(
        self,
        base_url: str = API_BASE_URL,
        timeout: float = 15.0,
        governor: Optional[ApiRateGovernor] = None,
        cache: Optional[ApiResponseCache] = None,
        pool: Optional[_HostConnectionPool] = None,
        browser_transport: Optional[Any] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.governor = governor or ApiRateGovernor()
        self.cache = cache
        self._pool = pool or _HostConnectionPool()
        self._owns_pool = pool is None
        self._transport_lock = threading.Lock()
        self._browser_transport = browser_transport

        # In-flight POST deduplication: (path, canonical_json) -> (Event, Optional[ApiResult])
        self._inflight_lock = threading.Lock()
        self._inflight: Dict[Tuple[str, str], Tuple[threading.Event, list]] = {}

    def set_browser_transport(self, transport: Optional[Any]) -> None:
        """Attach or clear a verified in-app browser HTTP transport (e.g. WebView2Transport)."""
        with self._transport_lock:
            self._browser_transport = transport

    def clear_cooldown(self) -> None:
        self.governor.clear_cooldown()

    def cooldown_remaining(self) -> float:
        return self.governor.cooldown_remaining()

    def cooldown_error(self) -> Optional[ApiError]:
        return self.governor.cooldown_error()

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()
        if self.cache is not None:
            self.cache.flush()

    def _post_json(
        self,
        path: str,
        payload: Dict[str, Any],
        timeout: Optional[float] = None,
        priority: str = "interactive",
        stop_event: Optional[threading.Event] = None,
        min_spacing_override: Optional[float] = None,
    ) -> ApiResult[Any]:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        dedup_key = (path, canonical)

        # Coalesce identical concurrent requests across threads into a single HTTP round-trip
        is_leader = False
        with self._inflight_lock:
            existing = self._inflight.get(dedup_key)
            if existing is None:
                evt = threading.Event()
                holder: list = []
                self._inflight[dedup_key] = (evt, holder)
                is_leader = True
            else:
                evt, holder = existing

        if not is_leader:
            evt.wait(timeout=(timeout or self.timeout) + 5.0)
            if holder:
                return holder[0]
            return ApiResult(
                ok=False,
                error=ApiError(kind="network", status=0, message="Coalesced request did not complete"),
            )

        try:
            result = self._execute_post_json(
                path=path,
                canonical_body=canonical,
                timeout=timeout,
                priority=priority,
                stop_event=stop_event,
                min_spacing_override=min_spacing_override,
            )
            holder.append(result)
            return result
        finally:
            with self._inflight_lock:
                self._inflight.pop(dedup_key, None)
            evt.set()

    def _execute_post_json(
        self,
        path: str,
        canonical_body: str,
        timeout: Optional[float],
        priority: str,
        stop_event: Optional[threading.Event],
        min_spacing_override: Optional[float],
    ) -> ApiResult[Any]:
        blocked_err = self.governor.acquire(
            priority=priority,
            stop_event=stop_event,
            min_spacing_override=min_spacing_override,
        )
        if blocked_err is not None:
            return ApiResult(ok=False, error=blocked_err)

        url = f"{self.base_url}{path}"
        body = canonical_body.encode("utf-8")
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": SITE_BASE_URL,
            "Referer": f"{SITE_BASE_URL}/",
        }
        with self._transport_lock:
            bt = self._browser_transport
        use_browser = bt is not None and callable(getattr(bt, "is_ready", None)) and bool(bt.is_ready())

        try:
            if use_browser:
                status, resp_headers, raw_bytes = bt.request(
                    method="POST",
                    url=url,
                    headers=headers,
                    body=body,
                    timeout=timeout or self.timeout,
                )
            else:
                status, resp_headers, raw_bytes = self._pool.request(
                    method="POST",
                    url=url,
                    headers=headers,
                    body=body,
                    timeout=timeout or self.timeout,
                )
            raw_text = raw_bytes.decode("utf-8", errors="replace")
            if 200 <= status < 300:
                self.governor.record_success()
                return ApiResult(ok=True, data=json.loads(raw_text))

            err = self._classify_http_status(status, resp_headers, raw_text)
            if (
                use_browser
                and status == 403
                and err.kind == "bad_request"
                and str(getattr(bt, "origin", "")).rstrip("/").lower() == self.base_url.lower()
            ):
                err = ApiError(
                    kind="turnstile_required",
                    status=status,
                    message="Cloudflare verification required on rivalsdata.com",
                    raw=err.raw,
                    retry_after_seconds=err.retry_after_seconds,
                    challenge_kind="turnstile",
                )
            if err.kind == "turnstile_required" and use_browser and callable(getattr(bt, "set_ready", None)):
                bt.set_ready(False)
            if err.kind in ("rate_limited", "turnstile_required"):
                applied_wait = self.governor.record_error(err)
                err = ApiError(
                    kind=err.kind,
                    status=err.status,
                    message=err.message,
                    raw=err.raw,
                    retry_after_seconds=applied_wait,
                    challenge_kind=err.challenge_kind,
                )
            return ApiResult(ok=False, error=err)
        except Exception as exc:
            return ApiResult(
                ok=False,
                error=ApiError(kind="network", status=0, message="Could not reach rivalsdata.com", raw=str(exc)),
            )

    @staticmethod
    def _classify_http_status(status: int, headers: Mapping[str, str], raw_body: str) -> ApiError:
        low_headers = {str(k).lower(): str(v) for k, v in headers.items()}
        cf_mitigated = low_headers.get("cf-mitigated", "").lower()
        content_type = low_headers.get("content-type", "").lower()
        retry_after = parse_retry_after_seconds(headers)

        raw_stripped = raw_body.strip()
        err_text = raw_stripped
        try:
            parsed = json.loads(raw_stripped)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                err_text = parsed["error"].strip()
        except Exception:
            pass

        low = err_text.lower()
        is_waf_challenge = cf_mitigated == "challenge" or (
            status in (403, 503) and ("text/html" in content_type or "just a moment" in low or "_cf_chl_opt" in low)
        )
        is_turnstile_json = status == 403 and "turnstile required" in low
        if is_waf_challenge or is_turnstile_json:
            return ApiError(
                kind="turnstile_required",
                status=status,
                message="Cloudflare verification required on rivalsdata.com",
                raw=err_text,
                retry_after_seconds=retry_after,
                challenge_kind="turnstile" if (is_turnstile_json and not is_waf_challenge) else "waf",
            )
        if status == 429:
            return ApiError(
                kind="rate_limited",
                status=status,
                message="Rate limited — backing off",
                raw=err_text,
                retry_after_seconds=retry_after,
            )
        if "match still loading" in low:
            return ApiError(kind="match_loading", status=status, message="Match is loading...", raw=err_text)
        if "custom games are not supported" in low:
            return ApiError(kind="custom_game", status=status, message="Custom games are not supported", raw=err_text)
        if status == 404:
            return ApiError(kind="not_in_game", status=status, message="Player is not currently in game", raw=err_text)
        if status >= 500:
            return ApiError(
                kind="server_error",
                status=status,
                message="rivalsdata.com server error",
                raw=err_text,
                retry_after_seconds=retry_after,
            )
        return ApiError(kind="bad_request", status=status, message=err_text or f"HTTP {status}", raw=err_text)

    def fetch_player(
        self,
        uid: str,
        prefer_cache: bool = False,
        priority: str = "interactive",
        stop_event: Optional[threading.Event] = None,
        min_spacing_override: Optional[float] = None,
    ) -> ApiResult[PlayerSummary]:
        payload: Dict[str, Any] = {"uid": int(uid)}
        if prefer_cache:
            payload["prefer_cache"] = 1
        res = self._post_json(
            "/player",
            payload,
            timeout=10.0,
            priority=priority,
            stop_event=stop_event,
            min_spacing_override=min_spacing_override,
        )
        if not res.ok:
            return ApiResult(ok=False, error=res.error)
        return ApiResult(ok=True, data=parse_player_summary(res.data, fallback_uid=uid))

    def fetch_player_profile_extras(
        self,
        uid: str,
        stop_event: Optional[threading.Event] = None,
        min_spacing_override: Optional[float] = None,
    ) -> ApiResult[PlayerProfileExtras]:
        res = self.fetch_player(
            uid,
            prefer_cache=True,
            priority="background",
            stop_event=stop_event,
            min_spacing_override=min_spacing_override,
        )
        if not res.ok or res.data is None:
            return ApiResult(ok=False, error=res.error)
        summary = res.data
        return ApiResult(
            ok=True,
            data=PlayerProfileExtras(
                uid=summary.uid,
                peak_rank_info=summary.peak_rank_info,
                peak_rank_score=summary.peak_rank_score,
                peak_season_label=summary.peak_season_label,
                comp_wins=summary.comp_wins,
                comp_losses=summary.comp_losses,
                level=summary.level,
                fetched_at=time.time(),
            ),
        )

    def fetch_live(
        self,
        uid: str,
        fallback_start_time: Optional[int] = None,
        bypass_cache: bool = False,
    ) -> ApiResult[LiveGame]:
        if not bypass_cache and self.cache is not None and fallback_start_time is not None:
            cached = self.cache.get_live_game(uid, fallback_start_time)
            if cached is not None:
                return ApiResult(ok=True, data=cached)

        res = self._post_json("/live", {"uid": int(uid)}, timeout=20.0, priority="interactive")
        if not res.ok:
            return ApiResult(ok=False, error=res.error)

        now_wall = time.time()
        live = parse_live_game(
            res.data,
            current_uid=uid,
            fetched_at=now_wall,
            fallback_start_time=fallback_start_time,
        )
        if self.cache is not None:
            effective_start = live.start_time_seconds or fallback_start_time
            self.cache.put_live_raw(uid, effective_start, res.data, now_wall=now_wall, flush_now=True)
        return ApiResult(ok=True, data=live)

    def fetch_player_recent_matches(
        self,
        uid: str,
        max_games: int = 20,
        prefer_competitive: bool = True,
        stop_event: Optional[threading.Event] = None,
        min_spacing_override: Optional[float] = None,
    ) -> ApiResult[PlayerRecentSummary]:
        res = self._post_json(
            "/player/matches/cached",
            {"uid": int(uid), "cursor": None},
            timeout=10.0,
            priority="background",
            stop_event=stop_event,
            min_spacing_override=min_spacing_override,
        )
        if not res.ok:
            return ApiResult(ok=False, error=res.error)
        summary = parse_recent_matches(
            res.data,
            uid=uid,
            fetched_at=time.time(),
            max_games=max_games,
            prefer_competitive=prefer_competitive,
        )
        return ApiResult(ok=True, data=summary)


class IconCache:
    """Bundled local-first + disk + in-memory PIL Image cache with per-URL dedup and keep-alive reuse."""

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        timeout: float = 10.0,
        governor: Optional[ApiRateGovernor] = None,
        pool: Optional[_HostConnectionPool] = None,
        assets_dir: Optional[Path] = None,
    ) -> None:
        if cache_dir is None:
            cache_dir = resolve_app_data_dir() / "cache" / "icons"
        self.cache_dir = cache_dir
        self.assets_dir = assets_dir if assets_dir is not None else ASSETS_DIR
        self.timeout = timeout
        self._governor = governor
        self._pool = pool or _HostConnectionPool(max_idle_per_host=2)
        self._owns_pool = pool is None

        self._raw_mem: "OrderedDict[str, Image.Image]" = OrderedDict()
        self._mem: Dict[Tuple[str, int, int], Image.Image] = {}
        self._failed: Dict[str, float] = {}
        self._inflight: Dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()

    def _disk_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        return self.cache_dir / f"{digest}.png"

    def _resolve_local_asset(self, url: str) -> Tuple[Optional[Path], Optional[str]]:
        """Map local:// URIs and known rivalsdata hero/rank/default URLs to bundled local assets.

        Returns (local_path_if_found, fallback_remote_url_if_not_found).
        """
        if url.startswith("local://"):
            rel = urllib.parse.unquote(url[len("local://") :]).lstrip("/")
            parts = Path(rel).parts
            if not parts or ".." in parts:
                return (None, None)
            candidate = self.assets_dir.joinpath(*parts)
            if candidate.is_file():
                return (candidate, None)

            # Fallback if a specific bundled file is missing (e.g. brand-new unreleased hero)
            if len(parts) == 3 and parts[0] == "heroes" and parts[1] in ("normal", "lord"):
                slug = Path(parts[2]).stem
                if parts[1] == "lord":
                    normal_fallback = self.assets_dir / "heroes" / "normal" / f"{slug}.png"
                    if normal_fallback.is_file():
                        return (normal_fallback, None)
                return (None, f"{SITE_BASE_URL}/assets/heroes/{urllib.parse.quote(slug)}.webp")
            if len(parts) == 2 and parts[0] == "ranks":
                slug = Path(parts[1]).stem
                return (None, f"{SITE_BASE_URL}/assets/ranks/{urllib.parse.quote(slug)}.webp")
            if rel == "default_avatar.png":
                return (None, DEFAULT_AVATAR_URL)
            return (None, None)

        # Also short-circuit remote rivalsdata.com hero/rank/default URLs straight to bundled local PNGs
        if url == DEFAULT_AVATAR_URL:
            candidate = self.assets_dir / "default_avatar.png"
            if candidate.is_file():
                return (candidate, None)
            return (None, url)

        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host == "rivalsdata.com":
            path_str = urllib.parse.unquote(parsed.path or "")
            if path_str.startswith("/assets/heroes/") and path_str.endswith(".webp"):
                slug = Path(path_str).stem
                candidate = self.assets_dir / "heroes" / "normal" / f"{slug}.png"
                if candidate.is_file():
                    return (candidate, None)
            elif path_str.startswith("/assets/ranks/") and path_str.endswith(".webp"):
                slug = Path(path_str).stem
                candidate = self.assets_dir / "ranks" / f"{slug}.png"
                if candidate.is_file():
                    return (candidate, None)

        return (None, url)

    def _put_raw_mem_locked(self, url: str, img: Image.Image) -> None:
        self._raw_mem[url] = img
        self._raw_mem.move_to_end(url)
        while len(self._raw_mem) > ICON_RAW_MEM_LIMIT:
            self._raw_mem.popitem(last=False)

    def _load_or_fetch_base(self, url: str) -> Optional[Image.Image]:
        # Fast path: in-memory raw image or recent failure or wait on an existing per-URL fetch
        while True:
            is_leader = False
            wait_evt: Optional[threading.Event] = None
            with self._lock:
                raw_cached = self._raw_mem.get(url)
                if raw_cached is not None:
                    self._raw_mem.move_to_end(url)
                    return raw_cached
                fail_ts = self._failed.get(url)
                if fail_ts is not None and (time.monotonic() - fail_ts) < 300.0:
                    return None
                existing_evt = self._inflight.get(url)
                if existing_evt is not None:
                    wait_evt = existing_evt
                else:
                    evt = threading.Event()
                    self._inflight[url] = evt
                    is_leader = True

            if wait_evt is not None:
                wait_evt.wait(timeout=self.timeout + 5.0)
                continue
            if is_leader:
                break

        img: Optional[Image.Image] = None
        try:
            # 1. Bundled local asset first (zero network calls!)
            local_asset, fetch_url = self._resolve_local_asset(url)
            if local_asset is not None:
                try:
                    with Image.open(local_asset) as opened:
                        img = opened.convert("RGBA")
                except Exception:
                    img = None

            # 2. Disk cache in cache/icons/ for dynamic assets (e.g. player avatars)
            disk = self._disk_path(fetch_url or url) if fetch_url else None
            if img is None and disk is not None and disk.is_file():
                try:
                    with Image.open(disk) as opened:
                        img = opened.convert("RGBA")
                except Exception:
                    img = None

            # 3. Network fetch ONLY when not bundled locally and not cached on disk
            if img is None and fetch_url is not None and fetch_url.startswith(("http://", "https://")):
                # Skip hitting rivalsdata.com while a global Turnstile/429 cooldown is active
                if (
                    self._governor is not None
                    and "rivalsdata.com" in fetch_url.lower()
                    and self._governor.cooldown_remaining() > 0.0
                ):
                    return None

                try:
                    status, _hdrs, raw_bytes = self._pool.request(
                        method="GET",
                        url=fetch_url,
                        headers={
                            "User-Agent": USER_AGENT,
                            "Referer": f"{SITE_BASE_URL}/",
                            "Accept": "image/webp,image/png,image/*,*/*;q=0.8",
                        },
                        timeout=self.timeout,
                    )
                    if 200 <= status < 300 and raw_bytes:
                        with Image.open(io.BytesIO(raw_bytes)) as opened:
                            img = opened.convert("RGBA")
                        if disk is not None:
                            try:
                                tmp = disk.with_name(f"{disk.name}.tmp.{threading.get_ident()}")
                                img.save(tmp, format="PNG")
                                tmp.replace(disk)
                            except OSError:
                                pass
                    else:
                        with self._lock:
                            self._failed[url] = time.monotonic()
                        return None
                except Exception:
                    with self._lock:
                        self._failed[url] = time.monotonic()
                    return None

            if img is None:
                return None

            with self._lock:
                self._put_raw_mem_locked(url, img)
                self._failed.pop(url, None)
            return img
        finally:
            with self._lock:
                done_evt = self._inflight.pop(url, None)
            if done_evt is not None:
                done_evt.set()

    def get_image(self, url: str, size: Tuple[int, int]) -> Optional[Image.Image]:
        key = (url, size[0], size[1])
        with self._lock:
            cached = self._mem.get(key)
            if cached is not None:
                return cached

        base = self._load_or_fetch_base(url)
        if base is None:
            return None

        resized = base.resize(size, Image.Resampling.LANCZOS)
        with self._lock:
            self._mem[key] = resized
        return resized
