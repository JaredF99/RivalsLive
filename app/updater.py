"""Zero-API-quota GitHub Release update checker with 24-hour disk caching.

Avoids GitHub's REST API (`api.github.com`) completely by issuing a single
non-redirecting `HEAD` request to `https://github.com/<owner>/<repo>/releases/latest`
and reading the target release tag directly from the HTTP `Location` header
(0 bytes of response body, 0 API rate-limit usage).

Results are cached locally in `cache/update_check.json` for 24 hours so repeated
app launches make zero network requests while still immediately showing any
previously discovered update until installed.
"""

from __future__ import annotations

import http.client
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple

from .constants import APP_VERSION, GITHUB_RELEASES_LATEST_URL, resolve_app_data_dir

UPDATE_CACHE_SCHEMA_VERSION = 1
DEFAULT_UPDATE_CHECK_INTERVAL_SECONDS = 86400.0  # 24 hours
FAILED_CHECK_RETRY_INTERVAL_SECONDS = 3600.0  # 1 hour backoff on offline/network error
DEFAULT_UPDATE_TIMEOUT_SECONDS = 5.0

_TAG_PATH_RE = re.compile(r"/releases/tag/([^/?#]+)")
_SEMVER_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


@dataclass(frozen=True)
class UpdateInfo:
    current_version: str
    latest_version: str
    latest_tag: str
    release_url: str
    update_available: bool
    from_cache: bool = False


def default_update_cache_path() -> Path:
    return resolve_app_data_dir() / "cache" / "update_check.json"


def parse_version(raw: Optional[str]) -> Optional[Tuple[Tuple[int, ...], int, str]]:
    """Parse a version tag like 'v1.2.3' or '1.2.3-beta.1' into a comparable tuple.

    Returns `(numeric_parts, is_stable, prerelease_str)` where `is_stable` is `1`
    for stable releases and `0` for pre-releases so `1.2.0 > 1.2.0-beta.1`.
    Trailing zeros in numeric parts are normalized so `1.0` equals `1.0.0`.
    """
    if not raw or not isinstance(raw, str):
        return None
    m = _SEMVER_RE.match(raw.strip())
    if not m:
        return None
    nums = [int(part) for part in m.group(1).split(".")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    prerelease = m.group(2) or ""
    is_stable = 0 if prerelease else 1
    return (tuple(nums), is_stable, prerelease.lower())


def normalize_version_str(raw: str) -> str:
    return raw.strip().lstrip("vV")


def is_newer_version(candidate_tag: Optional[str], current_version: str) -> bool:
    """Return True iff `candidate_tag` represents a strictly newer version than `current_version`."""
    cand = parse_version(candidate_tag)
    curr = parse_version(current_version)
    if cand is None or curr is None:
        return False
    return cand > curr


def extract_tag_from_redirect_location(location: Optional[str]) -> Optional[str]:
    """Extract the release tag from a GitHub `/releases/tag/<tag>` redirect Location header."""
    if not location:
        return None
    m = _TAG_PATH_RE.search(location.strip())
    if not m:
        return None
    tag = urllib.parse.unquote(m.group(1)).strip()
    return tag or None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop at the first 3xx redirect so `Location` can be inspected without fetching the page."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def fetch_latest_release_tag(
    latest_url: str = GITHUB_RELEASES_LATEST_URL,
    timeout: float = DEFAULT_UPDATE_TIMEOUT_SECONDS,
    user_agent: str = f"RivalsLive/{APP_VERSION}",
) -> Optional[Tuple[str, str]]:
    """Resolve the latest GitHub Release `(tag, release_url)` via a single non-redirecting HEAD request.

    Uses zero GitHub REST API quota and downloads zero response body bytes.
    Returns `(tag, release_url)` on success, or `None` if unavailable/offline/no releases.
    """
    parsed = urllib.parse.urlsplit(latest_url)
    host = parsed.hostname
    if not host:
        return None
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
        "Connection": "close",
    }

    location: Optional[str] = None
    proxies = urllib.request.getproxies()

    if proxies:
        opener = urllib.request.build_opener(_NoRedirectHandler())
        req = urllib.request.Request(latest_url, headers=headers, method="HEAD")
        try:
            with opener.open(req, timeout=timeout) as resp:
                location = resp.headers.get("Location")
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400 and exc.headers:
                location = exc.headers.get("Location")
            else:
                return None
        except Exception:
            return None
    else:
        conn: Optional[http.client.HTTPConnection] = None
        try:
            if parsed.scheme.lower() == "https":
                ctx = ssl.create_default_context()
                conn = http.client.HTTPSConnection(host, parsed.port or 443, timeout=timeout, context=ctx)
            else:
                conn = http.client.HTTPConnection(host, parsed.port or 80, timeout=timeout)
            conn.request("HEAD", path, headers=headers)
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                location = resp.getheader("Location")
        except Exception:
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    if not location:
        return None
    resolved_url = urllib.parse.urljoin(latest_url, location.strip())
    tag = extract_tag_from_redirect_location(resolved_url)
    if not tag:
        return None
    return (tag, resolved_url)


def _read_cache(cache_path: Optional[Path]) -> Optional[dict]:
    if cache_path is None or not cache_path.is_file():
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("v") == UPDATE_CACHE_SCHEMA_VERSION:
            return raw
    except Exception:
        pass
    return None


def _write_cache(cache_path: Optional[Path], payload: dict) -> None:
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp.replace(cache_path)
    except OSError:
        pass


def check_for_update(
    current_version: str = APP_VERSION,
    cache_path: Optional[Path] = None,
    check_interval: float = DEFAULT_UPDATE_CHECK_INTERVAL_SECONDS,
    failed_retry_interval: float = FAILED_CHECK_RETRY_INTERVAL_SECONDS,
    now_wall: Optional[float] = None,
    fetcher: Callable[[], Optional[Tuple[str, str]]] = fetch_latest_release_tag,
) -> Optional[UpdateInfo]:
    """Check whether a newer GitHub Release exists, honoring the 24h local cache.

    Returns an `UpdateInfo` when a valid release tag is known (cached or freshly fetched),
    or `None` when offline / no releases found and no cached tag is available.
    """
    now = time.time() if now_wall is None else now_wall
    cached = _read_cache(cache_path)

    cached_tag: Optional[str] = None
    cached_url: Optional[str] = None
    if cached is not None:
        raw_tag = cached.get("latest_tag")
        raw_url = cached.get("release_url")
        if isinstance(raw_tag, str) and raw_tag.strip():
            cached_tag = raw_tag.strip()
        if isinstance(raw_url, str) and raw_url.strip():
            cached_url = raw_url.strip()

        last_checked = cached.get("last_checked")
        last_ok = cached.get("ok") is True
        if isinstance(last_checked, (int, float)):
            age = now - float(last_checked)
            ttl = check_interval if last_ok else failed_retry_interval
            if 0.0 <= age < ttl:
                if cached_tag is not None:
                    return UpdateInfo(
                        current_version=normalize_version_str(current_version),
                        latest_version=normalize_version_str(cached_tag),
                        latest_tag=cached_tag,
                        release_url=cached_url or GITHUB_RELEASES_LATEST_URL,
                        update_available=is_newer_version(cached_tag, current_version),
                        from_cache=True,
                    )
                return None

    fetched = fetcher()
    if fetched is not None:
        tag, release_url = fetched
        _write_cache(
            cache_path,
            {
                "v": UPDATE_CACHE_SCHEMA_VERSION,
                "last_checked": round(now, 1),
                "ok": True,
                "latest_tag": tag,
                "release_url": release_url,
            },
        )
        return UpdateInfo(
            current_version=normalize_version_str(current_version),
            latest_version=normalize_version_str(tag),
            latest_tag=tag,
            release_url=release_url,
            update_available=is_newer_version(tag, current_version),
            from_cache=False,
        )

    # Record failed attempt timestamp so repeated offline restarts don't retry every time,
    # while preserving any previously discovered tag.
    _write_cache(
        cache_path,
        {
            "v": UPDATE_CACHE_SCHEMA_VERSION,
            "last_checked": round(now, 1),
            "ok": False,
            "latest_tag": cached_tag,
            "release_url": cached_url,
        },
    )
    if cached_tag is not None:
        return UpdateInfo(
            current_version=normalize_version_str(current_version),
            latest_version=normalize_version_str(cached_tag),
            latest_tag=cached_tag,
            release_url=cached_url or GITHUB_RELEASES_LATEST_URL,
            update_available=is_newer_version(cached_tag, current_version),
            from_cache=True,
        )
    return None


def check_for_update_async(
    on_result: Callable[[UpdateInfo], None],
    current_version: str = APP_VERSION,
    cache_path: Optional[Path] = None,
) -> threading.Thread:
    """Run `check_for_update` once on a daemon thread and invoke `on_result` if an update exists."""
    resolved_cache = cache_path if cache_path is not None else default_update_cache_path()

    def _worker() -> None:
        try:
            info = check_for_update(current_version=current_version, cache_path=resolved_cache)
            if info is not None and info.update_available:
                on_result(info)
        except Exception:
            pass

    thread = threading.Thread(target=_worker, name="RivalsLiveUpdater", daemon=True)
    thread.start()
    return thread
