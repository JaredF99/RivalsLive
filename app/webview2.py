"""Native Windows Microsoft Edge WebView2 host and thread-safe HTTP transport.

Uses Python's standard-library ``ctypes`` COM interop directly against the Windows-installed
Evergreen Edge WebView2 Runtime (``EmbeddedBrowserWebView.dll`` or ``WebView2Loader.dll``),
requiring zero external pip packages or bundled binaries.

Responsibilities:
- Embed an interactive Edge WebView2 surface inside a tkinter Frame HWND so the user can
  complete Cloudflare verification directly inside the application window.
- Block third-party ad & analytics domains via ``WebResourceRequested`` so verification stays
  fast and ad-free without ever interfering with Cloudflare or rivalsdata.com resources.
- Route ``RivalsDataClient`` JSON API POST requests through the verified WebView2 session
  (matching Chromium's TLS/HTTP2 fingerprint and ``cf_clearance`` cookies) even while the
  WebView2 widget is hidden behind the native dark-mode tkinter lobby UI.
"""

from __future__ import annotations

import ctypes
import itertools
import json
import os
import platform
import queue
import sys
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .constants import API_BASE_URL, SITE_BASE_URL, resolve_app_data_dir, resolve_bundle_dir

if sys.platform == "win32":
    import ctypes.wintypes as wt
    import winreg
else:
    wt = None  # type: ignore[assignment]
    winreg = None  # type: ignore[assignment]

WEBVIEW2_RUNTIME_DOWNLOAD_URL = "https://developer.microsoft.com/en-us/microsoft-edge/webview2/"

# EdgeUpdate client GUIDs searched in Microsoft's official WebView2Loader priority order
_EDGE_CLIENT_GUIDS: Tuple[str, ...] = (
    "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",  # Evergreen WebView2 Runtime (primary)
    "{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}",  # Microsoft Edge Stable
    "{2CD8A007-E189-409D-A2C8-9AF4EF3C72AA}",  # Microsoft Edge Beta
    "{0D50BFEC-CD6A-4F9A-964C-C7416E3ACB10}",  # Microsoft Edge Dev
    "{65C35B14-6C1D-4122-AC46-7148CC9D6497}",  # Microsoft Edge Canary
)

# Hosts explicitly allowed (never blocked by the ad filter)
_ALLOWED_HOST_SUFFIXES: Tuple[str, ...] = (
    "rivalsdata.com",
    "cloudflare.com",
    "cloudflare.net",
    "cloudflareinsights.com",
    "cf-assets.com",
    "hcaptcha.com",
    "localhost",
    "127.0.0.1",
)

# Known third-party ad & analytics domains blocked inside WebView2
_BLOCKED_AD_HOST_SUFFIXES: Tuple[str, ...] = (
    "vntsm.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "google-analytics.com",
    "googletagmanager.com",
    "googletagservices.com",
    "adnxs.com",
    "rubiconproject.com",
    "pubmatic.com",
    "openx.net",
    "criteo.com",
    "criteo.net",
    "casalemedia.com",
    "amazon-adsystem.com",
    "taboola.com",
    "outbrain.com",
    "scorecardresearch.com",
    "quantserve.com",
    "adsrvr.org",
    "indexww.com",
    "smartadserver.com",
    "33across.com",
    "sharethrough.com",
    "mediavine.com",
    "playwire.com",
    "nitropay.com",
    "adtrafficquality.google",
    "fundingchoicesmessages.google.com",
    "facebook.net",
    "tiktok.com",
    "clarity.ms",
    "hotjar.com",
    "sentry.io",
)

# Forbidden or browser-managed headers stripped before calling JS fetch()
_FORBIDDEN_FETCH_HEADERS = frozenset(
    {
        "accept-encoding",
        "connection",
        "content-length",
        "cookie",
        "host",
        "origin",
        "referer",
        "user-agent",
    }
)

# WebView2 COM interface IIDs
_IID_CONTROLLER2 = "{C979903E-D4CA-4228-92EB-47EE3FA96EAB}"
_IID_WEBVIEW2_2 = "{9E8F0CF8-E670-4B5E-B2BC-73E061E3184C}"
_IID_NAV_COMPLETED_ARGS2 = "{FDF8B738-EE1E-4DB2-A329-8D7D7B74D792}"

# Local synthetic same-origin document served after an empty-body 404 on api.rivalsdata.com/
_BRIDGE_PATH = "/__rivals_live_bridge__"
_BRIDGE_HTML = (
    b"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Rivals Live</title></head>"
    b"<body style='margin:0;background:#0f1117'></body></html>"
)
_BRIDGE_ALLOWED_HOSTS: Tuple[str, ...] = (
    "api.rivalsdata.com",
    "rivalsdata.com",
    "127.0.0.1",
    "localhost",
)

# Read-only DOM inspection script used to check whether Cloudflare verification is actively shown.
# IMPORTANT: Do NOT match `<script src="/cdn-cgi/challenge-platform/...">` because Cloudflare injects
# its invisible background JSD script into EVERY normal 200 OK page even when no verification is active!
_DOM_INSPECT_JS = """(() => {
  const title = (document.title || "");
  const lowTitle = title.toLowerCase();
  const isVisible = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 10 && r.height > 10;
  };
  const wafChallenge = Boolean(
    window._cf_chl_opt ||
    document.getElementById("challenge-running") ||
    document.getElementById("challenge-stage") ||
    document.getElementById("challenge-form") ||
    document.getElementById("turnstile-wrapper") ||
    lowTitle.includes("just a moment") ||
    lowTitle.includes("attention required") ||
    lowTitle.includes("checking your browser")
  );
  const widgets = Array.from(
    document.querySelectorAll('iframe[src*="challenges.cloudflare.com"], .cf-turnstile')
  );
  const hasVisibleTurnstile = widgets.some(isVisible);
  return {
    href: location.href || "",
    origin: location.origin || "",
    title: title,
    isChallenge: wafChallenge || hasVisibleTurnstile,
    hasWafChallenge: wafChallenge,
    hasVisibleTurnstile: hasVisibleTurnstile
  };
})()"""


def _host_matches_suffix(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith(f".{suffix}")


def is_blocked_ad_url(url: str) -> bool:
    """Return True if *url* belongs to a known third-party ad/analytics domain."""
    if not url:
        return False
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().strip(".")
    if not host:
        return False
    for allowed in _ALLOWED_HOST_SUFFIXES:
        if _host_matches_suffix(host, allowed):
            return False
    for blocked in _BLOCKED_AD_HOST_SUFFIXES:
        if _host_matches_suffix(host, blocked):
            return True
    return False


def is_synthetic_bridge_url(url: str) -> bool:
    """Return True if *url* is our local synthetic same-origin bridge page."""
    if not url:
        return False
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return False
    if parsed.path != _BRIDGE_PATH:
        return False
    host = (parsed.hostname or "").lower().strip(".")
    return any(_host_matches_suffix(host, allowed) for allowed in _BRIDGE_ALLOWED_HOSTS)


def is_api_data_url(url: str) -> bool:
    """Return True if *url* is a protected api.rivalsdata.com player/live data endpoint."""
    if not url:
        return False
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower().strip(".")
    if host != "api.rivalsdata.com":
        return False
    path = (parsed.path or "/").rstrip("/")
    return path in ("/player", "/live") or path.startswith("/player/")


def classify_page_challenge(
    info: Mapping[str, Any],
    http_status: int,
    has_cf_clearance: bool,
    nav_url: str = "",
    require_api_confirmation: bool = False,
    allowed_hosts: Tuple[str, ...] = _BRIDGE_ALLOWED_HOSTS,
) -> str:
    """Classify a loaded WebView2 page as ``'challenge'``, ``'verified'``, ``'awaiting_api'``, ``'needs_bridge'``, ``'error'``, or ``'unknown'``."""
    href = str(info.get("href") or "")
    origin = str(info.get("origin") or "")

    # Synthetic same-origin bridge page loaded cleanly after verification cleared an empty-body 404
    if is_synthetic_bridge_url(href):
        return "verified"

    if not href or href.startswith("chrome-error://") or origin in ("", "null"):
        # Empty-body HTTP 404/405/400 from api.rivalsdata.com causes Chromium to show an internal
        # chrome-error:// page even though Cloudflare already let the request reach the origin!
        nav_parsed = urllib.parse.urlsplit(nav_url)
        nav_host = (nav_parsed.hostname or "").lower().strip(".")
        if (
            nav_parsed.scheme in ("http", "https")
            and any(_host_matches_suffix(nav_host, allowed) for allowed in allowed_hosts)
            and http_status > 0
            and http_status not in (403, 503)
        ):
            return "needs_bridge"
        return "error"

    if href.startswith("about:"):
        return "unknown"

    if bool(info.get("isChallenge")):
        return "challenge"

    host = (urllib.parse.urlsplit(origin).hostname or "").lower()
    if not any(_host_matches_suffix(host, allowed) for allowed in allowed_hosts):
        return "unknown"

    if http_status in (403, 503):
        return "verified" if (has_cf_clearance and not require_api_confirmation) else "challenge"

    # On the main rivalsdata.com SPA, HTTP 200 HTML loads *before* JS fetches api.rivalsdata.com
    # and opens any Turnstile modal — wait for a real 2xx api.rivalsdata.com response before closing!
    if require_api_confirmation and host == "rivalsdata.com":
        return "awaiting_api"

    if has_cf_clearance or (http_status > 0 and http_status not in (403, 503)):
        return "verified"

    return "challenge"


def default_webview2_user_data_dir() -> Path:
    """Persistent WebView2 profile directory inside the app's writable cache folder."""
    return resolve_app_data_dir() / "cache" / "webview2"


def _arch_subdir() -> str:
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        return "x86"
    mach = (platform.machine() or "").lower()
    if "arm" in mach:
        return "arm64"
    return "x64"


def _version_sort_key(name: str) -> Tuple[int, ...]:
    parts: List[int] = []
    for p in name.split("."):
        if p.isdigit():
            parts.append(int(p))
        else:
            return ()
    return tuple(parts)


def _find_embedded_dll_under(base_dir: Path, arch: str, preferred_version: Optional[str] = None) -> Optional[Path]:
    if not base_dir.is_dir():
        return None
    if preferred_version:
        candidate = base_dir / preferred_version / "EBWebView" / arch / "EmbeddedBrowserWebView.dll"
        if candidate.is_file():
            return candidate
    try:
        subdirs = [d for d in base_dir.iterdir() if d.is_dir() and _version_sort_key(d.name)]
    except OSError:
        return None
    subdirs.sort(key=lambda d: _version_sort_key(d.name), reverse=True)
    for sub in subdirs:
        candidate = sub / "EBWebView" / arch / "EmbeddedBrowserWebView.dll"
        if candidate.is_file():
            return candidate
    return None


def find_webview2_runtime() -> Optional[Tuple[str, Path]]:
    """Locate Microsoft Edge WebView2 runtime on Windows.

    Returns ``("loader", Path)`` if ``WebView2Loader.dll`` is bundled beside the app,
    ``("embedded", Path)`` for the system Evergreen WebView2 / Edge ``EmbeddedBrowserWebView.dll``,
    or ``None`` if WebView2 is not installed.
    """
    if sys.platform != "win32" or winreg is None:
        return None

    # 1. Optional bundled WebView2Loader.dll beside the app
    for root in (resolve_bundle_dir(), resolve_app_data_dir()):
        loader = root / "WebView2Loader.dll"
        if loader.is_file():
            return ("loader", loader)

    arch = _arch_subdir()

    # 2. Official EdgeUpdate registry keys (Evergreen WebView2 Runtime, then Edge channels)
    hives = (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER)
    views = (winreg.KEY_READ | winreg.KEY_WOW64_32KEY, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
    for guid in _EDGE_CLIENT_GUIDS:
        subkey = rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"
        for hive in hives:
            for access in views:
                try:
                    with winreg.OpenKey(hive, subkey, 0, access) as key:
                        try:
                            pv, _ = winreg.QueryValueEx(key, "pv")
                        except OSError:
                            pv = ""
                        pv_str = str(pv or "").strip()
                        if not pv_str or pv_str == "0.0.0.0":
                            continue
                        try:
                            loc, _ = winreg.QueryValueEx(key, "location")
                        except OSError:
                            loc = ""
                        if loc:
                            found = _find_embedded_dll_under(Path(str(loc)), arch, preferred_version=pv_str)
                            if found is not None:
                                return ("embedded", found)
                except OSError:
                    continue

    # 3. Standard Windows installation directories fallback
    candidate_bases: List[Path] = []
    for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData"):
        val = os.environ.get(env_key)
        if not val:
            continue
        root = Path(val)
        candidate_bases.append(root / "Microsoft" / "EdgeWebView" / "Application")
        candidate_bases.append(root / "Microsoft" / "Edge" / "Application")

    for base in candidate_bases:
        found = _find_embedded_dll_under(base, arch)
        if found is not None:
            return ("embedded", found)

    return None


def is_webview2_available() -> bool:
    return find_webview2_runtime() is not None


# ----------------------------------------------------------------------
# Thread-Safe HTTP Transport Bridge (Worker Threads <-> UI STA WebView2)
# ----------------------------------------------------------------------


@dataclass
class _PendingHttpRequest:
    req_id: str
    method: str
    url: str
    headers: Dict[str, str]
    body: Optional[str]
    event: threading.Event = field(default_factory=threading.Event)
    result: Optional[Tuple[int, Dict[str, str], bytes]] = None
    error: Optional[Exception] = None


def _build_fetch_script(req: _PendingHttpRequest, page_origin: str) -> str:
    """Build an async JavaScript IIFE that executes fetch() inside WebView2 and posts the response."""
    parsed = urllib.parse.urlsplit(req.url)
    req_origin = f"{parsed.scheme}://{parsed.netloc}".lower() if parsed.scheme and parsed.netloc else ""
    same_origin = bool(page_origin and req_origin and page_origin.lower() == req_origin)
    if same_origin:
        fetch_target = parsed.path or "/"
        if parsed.query:
            fetch_target = f"{fetch_target}?{parsed.query}"
    else:
        fetch_target = req.url

    safe_headers = {
        k: v for k, v in req.headers.items() if k.lower() not in _FORBIDDEN_FETCH_HEADERS
    }
    cfg_json = json.dumps(
        {
            "id": req.req_id,
            "url": fetch_target,
            "method": req.method,
            "headers": safe_headers,
            "body": req.body,
            "sameOrigin": same_origin,
        },
        separators=(",", ":"),
    )
    return (
        f"(async () => {{\n"
        f"  const cfg = {cfg_json};\n"
        f"  try {{\n"
        f"    const opts = {{ method: cfg.method, headers: cfg.headers, cache: 'no-store' }};\n"
        f"    if (cfg.body !== null && cfg.method !== 'GET' && cfg.method !== 'HEAD') {{\n"
        f"      opts.body = cfg.body;\n"
        f"    }}\n"
        f"    opts.credentials = cfg.sameOrigin ? 'same-origin' : 'include';\n"
        f"    let resp;\n"
        f"    try {{\n"
        f"      resp = await fetch(cfg.url, opts);\n"
        f"    }} catch (firstErr) {{\n"
        f"      if (!cfg.sameOrigin) {{\n"
        f"        opts.credentials = 'omit';\n"
        f"        resp = await fetch(cfg.url, opts);\n"
        f"      }} else {{\n"
        f"        throw firstErr;\n"
        f"      }}\n"
        f"    }}\n"
        f"    const text = await resp.text();\n"
        f"    const hdrs = {{}};\n"
        f"    resp.headers.forEach((v, k) => {{ hdrs[k] = v; }});\n"
        f"    window.chrome.webview.postMessage({{\n"
        f"      __rivals_http__: true,\n"
        f"      id: cfg.id,\n"
        f"      ok: true,\n"
        f"      status: resp.status,\n"
        f"      headers: hdrs,\n"
        f"      body: text\n"
        f"    }});\n"
        f"  }} catch (err) {{\n"
        f"    window.chrome.webview.postMessage({{\n"
        f"      __rivals_http__: true,\n"
        f"      id: cfg.id,\n"
        f"      ok: false,\n"
        f"      error: String(err && err.message ? err.message : err)\n"
        f"    }});\n"
        f"  }}\n"
        f"}})();"
    )


class WebView2Transport:
    """Thread-safe HTTP request transport backed by an embedded WebView2 browser session."""

    def __init__(self, script_executor: Optional[Callable[[str], bool]] = None) -> None:
        self._executor = script_executor
        self._lock = threading.Lock()
        self._ready = False
        self._closed = False
        self._origin: str = ""
        self._counter = itertools.count(1)
        self._queue: "queue.Queue[_PendingHttpRequest]" = queue.Queue()
        self._pending: Dict[str, _PendingHttpRequest] = {}

    def set_executor(self, script_executor: Optional[Callable[[str], bool]]) -> None:
        with self._lock:
            self._executor = script_executor

    def set_ready(self, ready: bool, origin: Optional[str] = None) -> None:
        with self._lock:
            if self._closed:
                self._ready = False
                return
            self._ready = bool(ready)
            if origin is not None:
                self._origin = origin.rstrip("/")

    def is_ready(self) -> bool:
        with self._lock:
            return self._ready and not self._closed and self._executor is not None

    @property
    def origin(self) -> str:
        with self._lock:
            return self._origin

    def request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes] = None,
        timeout: float = 15.0,
    ) -> Tuple[int, Dict[str, str], bytes]:
        """Execute an HTTP request from any worker thread via the verified WebView2 session."""
        with self._lock:
            if self._closed:
                raise ConnectionError("Browser session closed")
            if not self._ready or self._executor is None:
                raise ConnectionError("Browser verification session is not active")
            req_id = f"r{next(self._counter)}"
            body_text = body.decode("utf-8", errors="replace") if body is not None else None
            pending = _PendingHttpRequest(
                req_id=req_id,
                method=method.upper(),
                url=url,
                headers=dict(headers),
                body=body_text,
            )
            self._pending[req_id] = pending
            self._queue.put(pending)

        if not pending.event.wait(timeout=max(1.0, float(timeout))):
            with self._lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"Browser request timed out after {timeout:.1f}s")

        if pending.error is not None:
            raise pending.error
        if pending.result is None:
            raise ConnectionError("Browser request completed without response")
        return pending.result

    def drain_on_ui_thread(self) -> int:
        """Dispatch queued worker requests onto the WebView2 UI STA thread. Returns count dispatched."""
        dispatched = 0
        while True:
            try:
                req = self._queue.get_nowait()
            except queue.Empty:
                break

            with self._lock:
                executor = self._executor
                origin = self._origin
                closed = self._closed
                still_pending = req.req_id in self._pending

            if not still_pending:
                continue
            if closed or executor is None:
                self._fail_request(req.req_id, ConnectionError("Browser session unavailable"))
                continue

            script = _build_fetch_script(req, origin)
            try:
                ok = executor(script)
            except Exception as exc:
                self._fail_request(req.req_id, ConnectionError(f"WebView2 script error: {exc}"))
                continue
            if not ok:
                self._fail_request(req.req_id, ConnectionError("WebView2 could not execute fetch script"))
                continue
            dispatched += 1
        return dispatched

    def handle_web_message(self, raw_json: str) -> bool:
        """Process a ``WebMessageReceived`` payload from WebView2. Returns True if consumed."""
        try:
            data = json.loads(raw_json)
        except Exception:
            return False
        if not isinstance(data, dict) or data.get("__rivals_http__") is not True:
            return False

        req_id = str(data.get("id") or "")
        with self._lock:
            pending = self._pending.pop(req_id, None)
        if pending is None:
            return True

        if data.get("ok") is True:
            status = int(data.get("status") or 0)
            raw_hdrs = data.get("headers")
            headers: Dict[str, str] = {}
            if isinstance(raw_hdrs, dict):
                headers = {str(k): str(v) for k, v in raw_hdrs.items()}
            body_str = str(data.get("body") or "")
            pending.result = (status, headers, body_str.encode("utf-8"))
        else:
            err_msg = str(data.get("error") or "Browser fetch failed")
            pending.error = ConnectionError(err_msg)
        pending.event.set()
        return True

    def _fail_request(self, req_id: str, exc: Exception) -> None:
        with self._lock:
            pending = self._pending.pop(req_id, None)
        if pending is not None:
            pending.error = exc
            pending.event.set()

    def close(self) -> None:
        """Close the transport and immediately unblock any waiting worker threads."""
        with self._lock:
            self._closed = True
            self._ready = False
            self._executor = None
            waiting = list(self._pending.values())
            self._pending.clear()
        while True:
            try:
                req = self._queue.get_nowait()
                if req not in waiting:
                    waiting.append(req)
            except queue.Empty:
                break
        for req in waiting:
            req.error = ConnectionError("Browser session closed")
            req.event.set()


# ----------------------------------------------------------------------
# Low-Level Win32 / COM WebView2 Host
# ----------------------------------------------------------------------


if sys.platform == "win32":
    _OLE32 = ctypes.windll.ole32
    _USER32 = ctypes.windll.user32
    _SHLWAPI = ctypes.windll.shlwapi
    _SHLWAPI.SHCreateMemStream.argtypes = [ctypes.c_char_p, ctypes.c_uint]
    _SHLWAPI.SHCreateMemStream.restype = ctypes.c_void_p
    _HRESULT = ctypes.c_long
    _VOIDP = ctypes.c_void_p

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, text: str) -> "_GUID":
            guid = cls()
            _OLE32.IIDFromString(ctypes.c_wchar_p(text), ctypes.byref(guid))
            return guid

    class _WV2_COLOR(ctypes.Structure):
        _fields_ = [
            ("A", ctypes.c_ubyte),
            ("R", ctypes.c_ubyte),
            ("G", ctypes.c_ubyte),
            ("B", ctypes.c_ubyte),
        ]

    _QI_FUNC = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, ctypes.POINTER(_GUID), ctypes.POINTER(_VOIDP))
    _ADDREF_FUNC = ctypes.WINFUNCTYPE(ctypes.c_ulong, _VOIDP)
    _RELEASE_FUNC = ctypes.WINFUNCTYPE(ctypes.c_ulong, _VOIDP)

    def _vcall(ptr: int, slot: int, restype: Any, argtypes: List[Any], *args: Any) -> Any:
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(_VOIDP))).contents
        fn = ctypes.WINFUNCTYPE(restype, _VOIDP, *argtypes)(vtbl[slot])
        return fn(ptr, *args)

    def _com_addref(ptr: Optional[int]) -> None:
        if ptr:
            _vcall(ptr, 1, ctypes.c_ulong, [])

    def _com_release(ptr: Optional[int]) -> None:
        if ptr:
            try:
                _vcall(ptr, 2, ctypes.c_ulong, [])
            except Exception:
                pass

    def _com_qi(ptr: int, iid_str: str) -> Optional[int]:
        iid = _GUID.from_str(iid_str)
        out = _VOIDP()
        hr = _vcall(
            ptr,
            0,
            _HRESULT,
            [ctypes.POINTER(_GUID), ctypes.POINTER(_VOIDP)],
            ctypes.byref(iid),
            ctypes.byref(out),
        )
        if hr == 0 and out.value:
            return int(out.value)
        return None

    def _make_com_handler(
        invoke_argtypes: List[Any],
        py_invoke: Callable[..., Optional[int]],
    ) -> Tuple[Any, Any, int]:
        inv_type = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, *invoke_argtypes)

        class _Vtbl(ctypes.Structure):
            _fields_ = [
                ("qi", _QI_FUNC),
                ("addref", _ADDREF_FUNC),
                ("release", _RELEASE_FUNC),
                ("invoke", inv_type),
            ]

        class _Obj(ctypes.Structure):
            _fields_ = [("lpVtbl", ctypes.POINTER(_Vtbl))]

        refcount = [1]

        def _qi(this: int, _riid: Any, ppv: Any) -> int:
            ppv[0] = this
            refcount[0] += 1
            return 0

        def _addref(_this: int) -> int:
            refcount[0] += 1
            return refcount[0]

        def _release(_this: int) -> int:
            refcount[0] -= 1
            return max(0, refcount[0])

        def _invoke(_this: int, *args: Any) -> int:
            try:
                res = py_invoke(*args)
                return int(res) if res is not None else 0
            except Exception:
                return 0

        vtbl = _Vtbl(_QI_FUNC(_qi), _ADDREF_FUNC(_addref), _RELEASE_FUNC(_release), inv_type(_invoke))
        obj = _Obj(ctypes.pointer(vtbl))
        return (obj, vtbl, ctypes.addressof(obj))


class WebView2Host:
    """Manages an embedded Edge WebView2 control hosted inside a tkinter widget's HWND.

    All methods MUST be called on the Tk UI (STA) thread.
    """

    def __init__(
        self,
        parent_widget: Any,
        transport: WebView2Transport,
        user_data_dir: Optional[Path] = None,
        on_ready: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        on_navigation_state: Optional[Callable[[str, str, int, bool], None]] = None,
        on_challenge_needed: Optional[Callable[[str], None]] = None,
        on_new_window: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Parameters
        ----------
        on_navigation_state:
            Called with ``(state, origin_or_url, http_status, has_cf_clearance)`` after navigation
            inspection, where ``state`` is ``'challenge' | 'verified' | 'awaiting_api' | 'error' | 'unknown'``.
        on_challenge_needed:
            Called when a real interactive Cloudflare/Turnstile challenge is detected so a silent
            background handshake can immediately reveal the verification UI to the user.
        """
        self._widget = parent_widget
        self._transport = transport
        self._user_data_dir = user_data_dir or default_webview2_user_data_dir()
        self._on_ready = on_ready
        self._on_error = on_error
        self._on_navigation_state = on_navigation_state
        self._on_challenge_needed = on_challenge_needed
        self._on_new_window = on_new_window

        self._dll: Any = None
        self._env: Optional[int] = None
        self._ctrl: Optional[int] = None
        self._wv: Optional[int] = None
        self._cookie_mgr: Optional[int] = None

        self._callbacks: List[Any] = []
        self._oneshot_counter = itertools.count(1)
        self._oneshot_cbs: Dict[int, Any] = {}
        self._ui_event_queue: "queue.Queue[Tuple[Any, ...]]" = queue.Queue()
        self._hwnd: int = 0

        self._initialized: bool = False
        self._initializing: bool = False
        self._destroyed: bool = False
        self._visible: bool = False
        self._verifying: bool = False
        self._pending_url: Optional[str] = None
        self._current_url: str = ""
        self._last_http_status: int = 0
        self._require_api_confirmation: bool = False
        self._saw_api_success: bool = False
        self._saw_api_403: bool = False

    @property
    def is_initialized(self) -> bool:
        return self._initialized and not self._destroyed and self._wv is not None

    @property
    def current_url(self) -> str:
        return self._current_url

    def start(self, initial_url: Optional[str] = None) -> bool:
        """Asynchronously initialize Edge WebView2 inside ``parent_widget``. Returns False on immediate failure."""
        if self._destroyed:
            return False
        if initial_url:
            self._pending_url = initial_url
        if self._initialized:
            if initial_url:
                self.navigate(initial_url)
            return True
        if self._initializing:
            return True

        if sys.platform != "win32":
            self._report_error("Embedded WebView2 verification is only available on Windows.")
            return False

        runtime = find_webview2_runtime()
        if runtime is None:
            self._report_error("Microsoft Edge WebView2 Runtime was not found on this PC.")
            return False

        mode, dll_path = runtime
        self._initializing = True
        try:
            self._user_data_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        try:
            self._widget.update_idletasks()
            self._hwnd = int(self._widget.winfo_id())
            _OLE32.OleInitialize(None)
            self._dll = ctypes.WinDLL(str(dll_path))
            cb_env = _make_com_handler([_HRESULT, _VOIDP], self._on_env_created)
            self._callbacks.append(cb_env)

            if mode == "loader":
                fn = self._dll.CreateCoreWebView2EnvironmentWithOptions
                fn.argtypes = [wt.LPCWSTR, wt.LPCWSTR, _VOIDP, _VOIDP]
                fn.restype = _HRESULT
                hr = fn(None, str(self._user_data_dir), None, cb_env[2])
            else:
                fn = self._dll.CreateWebViewEnvironmentWithOptionsInternal
                fn.argtypes = [wt.BOOL, ctypes.c_int, wt.LPCWSTR, _VOIDP, _VOIDP]
                fn.restype = _HRESULT
                hr = fn(True, 0, str(self._user_data_dir), None, cb_env[2])

            if hr != 0:
                self._initializing = False
                self._report_error(f"Could not start Edge WebView2 (HRESULT 0x{hr & 0xFFFFFFFF:08X}).")
                return False
            return True
        except Exception as exc:
            self._initializing = False
            self._report_error(f"Could not initialize Edge WebView2: {exc}")
            return False

    def _report_error(self, message: str) -> None:
        if self._on_error is not None and not self._destroyed:
            self._on_error(message)

    def _register_oneshot(self, cb_tuple: Any) -> int:
        tok = next(self._oneshot_counter)
        self._oneshot_cbs[tok] = cb_tuple
        return tok

    def _release_oneshot(self, tok: int) -> None:
        self._oneshot_cbs.pop(tok, None)

    def drain_events(self) -> int:
        """Process queued WebView2 COM events safely on the Tk UI thread (never inside DispatchMessage)."""
        if self._destroyed:
            return 0
        count = 0
        while not self._destroyed:
            try:
                ev = self._ui_event_queue.get_nowait()
            except queue.Empty:
                break
            count += 1
            kind = ev[0]
            if kind == "env_created":
                self._handle_env_created(ev[1], ev[2])
            elif kind == "ctrl_created":
                self._handle_ctrl_created(ev[1], ev[2])
            elif kind == "nav_completed":
                self._handle_navigation_completed(ev[1], ev[2])
            elif kind == "api_response":
                self._handle_api_response(ev[1], ev[2])
            elif kind == "new_window":
                uri = str(ev[1] or "")
                if uri and self._on_new_window is not None:
                    self._on_new_window(uri)
            elif kind == "dom_done":
                tok, hr, val, callback = ev[1], ev[2], ev[3], ev[4]
                self._release_oneshot(tok)
                if not self._destroyed:
                    callback(hr, val)
            elif kind == "cookies_done":
                tok, found, callback = ev[1], ev[2], ev[3]
                self._release_oneshot(tok)
                if not self._destroyed:
                    callback(found)
        return count

    def _on_env_created(self, hr: int, env_ptr: int) -> int:
        # Pure COM/Python only — NEVER touch Tkinter inside a Win32 DispatchMessage COM callback!
        if not self._destroyed and hr == 0 and env_ptr:
            _com_addref(env_ptr)
        self._ui_event_queue.put(("env_created", int(hr), int(env_ptr or 0)))
        return 0

    def _handle_env_created(self, hr: int, env_ptr: int) -> None:
        if self._destroyed:
            if env_ptr:
                _com_release(env_ptr)
            return
        if hr != 0 or not env_ptr:
            self._initializing = False
            self._report_error(f"WebView2 environment failed (HRESULT 0x{hr & 0xFFFFFFFF:08X}).")
            return

        self._env = int(env_ptr)

        try:
            self._widget.update_idletasks()
            hwnd = int(self._widget.winfo_id()) or self._hwnd
            self._hwnd = hwnd
        except Exception as exc:
            self._initializing = False
            self._report_error(f"WebView2 host window unavailable: {exc}")
            return

        cb_ctrl = _make_com_handler([_HRESULT, _VOIDP], self._on_ctrl_created)
        self._callbacks.append(cb_ctrl)
        hr_c = _vcall(self._env, 3, _HRESULT, [wt.HWND, _VOIDP], hwnd, cb_ctrl[2])
        if hr_c != 0:
            self._initializing = False
            self._report_error(f"WebView2 controller creation failed (HRESULT 0x{hr_c & 0xFFFFFFFF:08X}).")

    def _on_ctrl_created(self, hr: int, ctrl_ptr: int) -> int:
        # Pure COM/Python only — defer Tk/COM setup to Tk's normal event loop via drain_events()
        if not self._destroyed and hr == 0 and ctrl_ptr:
            _com_addref(ctrl_ptr)
        self._ui_event_queue.put(("ctrl_created", int(hr), int(ctrl_ptr or 0)))
        return 0

    def _handle_ctrl_created(self, hr: int, ctrl_ptr: int) -> None:
        if self._destroyed:
            if ctrl_ptr:
                try:
                    _vcall(int(ctrl_ptr), 24, _HRESULT, [])
                except Exception:
                    pass
                _com_release(ctrl_ptr)
            return
        if hr != 0 or not ctrl_ptr:
            self._initializing = False
            self._report_error(f"WebView2 controller failed (HRESULT 0x{hr & 0xFFFFFFFF:08X}).")
            return

        self._ctrl = int(ctrl_ptr)

        # Match app dark background (#0F1117) so there is zero white flash
        ctrl2 = _com_qi(self._ctrl, _IID_CONTROLLER2)
        if ctrl2:
            try:
                _vcall(ctrl2, 27, _HRESULT, [_WV2_COLOR], _WV2_COLOR(255, 15, 17, 23))
            finally:
                _com_release(ctrl2)

        wv_out = _VOIDP()
        hr_wv = _vcall(self._ctrl, 25, _HRESULT, [ctypes.POINTER(_VOIDP)], ctypes.byref(wv_out))
        if hr_wv != 0 or not wv_out.value:
            self._initializing = False
            self._report_error("WebView2 core instance unavailable.")
            return
        self._wv = int(wv_out.value)

        # Configure clean embedded browser settings
        sett_out = _VOIDP()
        if _vcall(self._wv, 3, _HRESULT, [ctypes.POINTER(_VOIDP)], ctypes.byref(sett_out)) == 0 and sett_out.value:
            sett = int(sett_out.value)
            try:
                _vcall(sett, 4, _HRESULT, [wt.BOOL], True)   # put_IsScriptEnabled
                _vcall(sett, 6, _HRESULT, [wt.BOOL], True)   # put_IsWebMessageEnabled
                _vcall(sett, 8, _HRESULT, [wt.BOOL], False)  # put_AreDefaultScriptDialogsEnabled
                _vcall(sett, 10, _HRESULT, [wt.BOOL], False) # put_IsStatusBarEnabled
                _vcall(sett, 12, _HRESULT, [wt.BOOL], False) # put_AreDevToolsEnabled
                _vcall(sett, 18, _HRESULT, [wt.BOOL], False) # put_IsZoomControlEnabled
                _vcall(sett, 20, _HRESULT, [wt.BOOL], False) # put_IsBuiltInErrorPageEnabled
            finally:
                _com_release(sett)

        # Acquire CookieManager (slot 66) & listen for WebResourceResponseReceived (slot 61) via ICoreWebView2_2
        wv2 = _com_qi(self._wv, _IID_WEBVIEW2_2)
        if wv2:
            try:
                cm_out = _VOIDP()
                if _vcall(wv2, 66, _HRESULT, [ctypes.POINTER(_VOIDP)], ctypes.byref(cm_out)) == 0 and cm_out.value:
                    self._cookie_mgr = int(cm_out.value)
                cb_resp = _make_com_handler([_VOIDP, _VOIDP], self._on_web_resource_response_received)
                self._callbacks.append(cb_resp)
                tok_resp = ctypes.c_int64(0)
                _vcall(
                    wv2,
                    61,
                    _HRESULT,
                    [_VOIDP, ctypes.POINTER(ctypes.c_int64)],
                    cb_resp[2],
                    ctypes.byref(tok_resp),
                )
            finally:
                _com_release(wv2)

        # Block third-party ads/trackers via WebResourceRequested (slots 57 & 55)
        _vcall(self._wv, 57, _HRESULT, [wt.LPCWSTR, ctypes.c_int], "*", 0)
        cb_wrr = _make_com_handler([_VOIDP, _VOIDP], self._on_web_resource_requested)
        self._callbacks.append(cb_wrr)
        tok_wrr = ctypes.c_int64(0)
        _vcall(self._wv, 55, _HRESULT, [_VOIDP, ctypes.POINTER(ctypes.c_int64)], cb_wrr[2], ctypes.byref(tok_wrr))

        # Listen for WebMessageReceived (slot 34)
        cb_msg = _make_com_handler([_VOIDP, _VOIDP], self._on_web_message_received)
        self._callbacks.append(cb_msg)
        tok_msg = ctypes.c_int64(0)
        _vcall(self._wv, 34, _HRESULT, [_VOIDP, ctypes.POINTER(ctypes.c_int64)], cb_msg[2], ctypes.byref(tok_msg))

        # Listen for NavigationCompleted (slot 15)
        cb_nav = _make_com_handler([_VOIDP, _VOIDP], self._on_navigation_completed)
        self._callbacks.append(cb_nav)
        tok_nav = ctypes.c_int64(0)
        _vcall(self._wv, 15, _HRESULT, [_VOIDP, ctypes.POINTER(ctypes.c_int64)], cb_nav[2], ctypes.byref(tok_nav))

        # Intercept popups via NewWindowRequested (slot 44)
        cb_nw = _make_com_handler([_VOIDP, _VOIDP], self._on_new_window_requested)
        self._callbacks.append(cb_nw)
        tok_nw = ctypes.c_int64(0)
        _vcall(self._wv, 44, _HRESULT, [_VOIDP, ctypes.POINTER(ctypes.c_int64)], cb_nw[2], ctypes.byref(tok_nw))

        self._initialized = True
        self._initializing = False
        self._transport.set_executor(self.execute_script_fire_and_forget)

        self.set_visible(self._visible)
        self.resize_to_host()

        if self._on_ready is not None:
            self._on_ready()

        if self._pending_url:
            target = self._pending_url
            self._pending_url = None
            self.navigate(target)

    def _on_web_resource_requested(self, _sender: int, args: int) -> int:
        if self._destroyed or not self._env or not args:
            return 0
        req_out = _VOIDP()
        if _vcall(args, 3, _HRESULT, [ctypes.POINTER(_VOIDP)], ctypes.byref(req_out)) != 0 or not req_out.value:
            return 0
        req = int(req_out.value)
        try:
            uri_ptr = wt.LPWSTR()
            if _vcall(req, 3, _HRESULT, [ctypes.POINTER(wt.LPWSTR)], ctypes.byref(uri_ptr)) == 0 and uri_ptr.value:
                uri = str(uri_ptr.value)
                _OLE32.CoTaskMemFree(uri_ptr)
                if is_synthetic_bridge_url(uri):
                    stm = _SHLWAPI.SHCreateMemStream(_BRIDGE_HTML, len(_BRIDGE_HTML))
                    if stm:
                        try:
                            resp_out = _VOIDP()
                            hr_r = _vcall(
                                self._env,
                                4,
                                _HRESULT,
                                [_VOIDP, ctypes.c_int, wt.LPCWSTR, wt.LPCWSTR, ctypes.POINTER(_VOIDP)],
                                int(stm),
                                200,
                                "OK",
                                "Content-Type: text/html; charset=utf-8",
                                ctypes.byref(resp_out),
                            )
                            if hr_r == 0 and resp_out.value:
                                try:
                                    _vcall(args, 5, _HRESULT, [_VOIDP], int(resp_out.value))
                                finally:
                                    _com_release(int(resp_out.value))
                        finally:
                            _com_release(int(stm))
                elif is_blocked_ad_url(uri):
                    resp_out = _VOIDP()
                    hr_r = _vcall(
                        self._env,
                        4,
                        _HRESULT,
                        [_VOIDP, ctypes.c_int, wt.LPCWSTR, wt.LPCWSTR, ctypes.POINTER(_VOIDP)],
                        None,
                        204,
                        "Blocked",
                        "",
                        ctypes.byref(resp_out),
                    )
                    if hr_r == 0 and resp_out.value:
                        try:
                            _vcall(args, 5, _HRESULT, [_VOIDP], int(resp_out.value))
                        finally:
                            _com_release(int(resp_out.value))
        finally:
            _com_release(req)
        return 0

    def _on_web_resource_response_received(self, _sender: int, args: int) -> int:
        # Pure COM/Python only — watch real api.rivalsdata.com responses triggered by rivalsdata.com pages
        if self._destroyed or not args:
            return 0
        uri = ""
        req_out = _VOIDP()
        if _vcall(args, 3, _HRESULT, [ctypes.POINTER(_VOIDP)], ctypes.byref(req_out)) == 0 and req_out.value:
            req = int(req_out.value)
            try:
                up = wt.LPWSTR()
                if _vcall(req, 3, _HRESULT, [ctypes.POINTER(wt.LPWSTR)], ctypes.byref(up)) == 0 and up.value:
                    uri = str(up.value)
                    _OLE32.CoTaskMemFree(up)
            finally:
                _com_release(req)

        if not is_api_data_url(uri):
            return 0

        status = 0
        resp_out = _VOIDP()
        if _vcall(args, 4, _HRESULT, [ctypes.POINTER(_VOIDP)], ctypes.byref(resp_out)) == 0 and resp_out.value:
            resp = int(resp_out.value)
            try:
                sc = ctypes.c_int(0)
                # Verified ICoreWebView2WebResourceResponseView slot 4 = get_StatusCode
                if _vcall(resp, 4, _HRESULT, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(sc)) == 0:
                    status = int(sc.value)
            finally:
                _com_release(resp)

        if status > 0:
            self._ui_event_queue.put(("api_response", uri, status))
        return 0

    def _handle_api_response(self, uri: str, status: int) -> None:
        if self._destroyed:
            return
        if status == 403:
            self._saw_api_403 = True
            if self._verifying and self._on_challenge_needed is not None:
                self._on_challenge_needed("api_403")
            return
        # A real 2xx response from api.rivalsdata.com (e.g. POST /player on rivalsdata.com/player/<uid>)
        # proves Turnstile/Cloudflare verification has succeeded!
        if 200 <= status < 300 and (self._visible or self._verifying) and not self._saw_api_success:
            self._saw_api_success = True
            self._verifying = False
            parsed = urllib.parse.urlsplit(self._current_url)
            origin = (
                f"{parsed.scheme}://{parsed.netloc}"
                if parsed.scheme in ("http", "https") and parsed.netloc
                else SITE_BASE_URL
            )
            self._transport.set_ready(True, origin=origin)
            if self._on_navigation_state is not None:
                self._on_navigation_state("verified", origin, status, True)

    def _on_web_message_received(self, _sender: int, args: int) -> int:
        if self._destroyed or not args:
            return 0
        msg_ptr = wt.LPWSTR()
        if _vcall(args, 4, _HRESULT, [ctypes.POINTER(wt.LPWSTR)], ctypes.byref(msg_ptr)) == 0 and msg_ptr.value:
            raw = str(msg_ptr.value)
            _OLE32.CoTaskMemFree(msg_ptr)
            self._transport.handle_web_message(raw)
        return 0

    def _on_new_window_requested(self, _sender: int, args: int) -> int:
        if self._destroyed or not args:
            return 0
        # Prevent unmanaged Chromium popups; forward user-initiated external links if configured
        uri_ptr = wt.LPWSTR()
        uri = ""
        if _vcall(args, 3, _HRESULT, [ctypes.POINTER(wt.LPWSTR)], ctypes.byref(uri_ptr)) == 0 and uri_ptr.value:
            uri = str(uri_ptr.value)
            _OLE32.CoTaskMemFree(uri_ptr)
        _vcall(args, 6, _HRESULT, [wt.BOOL], True)  # put_Handled(TRUE)
        if uri:
            self._ui_event_queue.put(("new_window", uri))
        return 0

    def _on_navigation_completed(self, _sender: int, args: int) -> int:
        if self._destroyed or not self._wv or not args:
            return 0
        status = ctypes.c_int(0)
        args2 = _com_qi(int(args), _IID_NAV_COMPLETED_ARGS2)
        if args2:
            try:
                _vcall(args2, 6, _HRESULT, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(status))
            finally:
                _com_release(args2)

        src = ""
        src_ptr = wt.LPWSTR()
        if _vcall(self._wv, 4, _HRESULT, [ctypes.POINTER(wt.LPWSTR)], ctypes.byref(src_ptr)) == 0 and src_ptr.value:
            src = str(src_ptr.value)
            _OLE32.CoTaskMemFree(src_ptr)

        self._ui_event_queue.put(("nav_completed", int(status.value), src))
        return 0

    def _handle_navigation_completed(self, http_status: int, src: str) -> None:
        if self._destroyed:
            return
        self._last_http_status = http_status
        if src:
            self._current_url = src
        self.inspect_verification_state(http_status=self._last_http_status)

    def inspect_verification_state(self, http_status: Optional[int] = None) -> None:
        """Read-only inspection of current page DOM + cookies to determine if Cloudflare check cleared."""
        if not self.is_initialized or self._wv is None:
            return
        effective_status = self._last_http_status if http_status is None else http_status

        def _on_dom(hr: int, result_json: Optional[str]) -> None:
            if self._destroyed:
                return
            info: Dict[str, Any] = {}
            if hr == 0 and result_json:
                try:
                    parsed = json.loads(result_json)
                    if isinstance(parsed, dict):
                        info = parsed
                except Exception:
                    pass
            origin = str(info.get("origin") or "")
            cookie_uri = origin or self._current_url or f"{API_BASE_URL}/"
            self.check_cf_clearance_cookie(
                cookie_uri,
                lambda has_cookie: self._finish_inspection(info, effective_status, has_cookie),
            )

        self._execute_script_with_result(_DOM_INSPECT_JS, _on_dom)

    def _finish_inspection(self, info: Mapping[str, Any], http_status: int, has_cf_clearance: bool) -> None:
        if self._destroyed:
            return
        state = classify_page_challenge(
            info,
            http_status,
            has_cf_clearance,
            nav_url=self._current_url,
            require_api_confirmation=(self._require_api_confirmation and not self._saw_api_success),
        )
        origin = str(info.get("origin") or "")
        href = str(info.get("href") or self._current_url)

        if state == "needs_bridge":
            # Cloudflare passed and api.rivalsdata.com returned an empty-body 404; switch to
            # our local synthetic same-origin bridge document so fetch() runs cleanly on this origin.
            parsed = urllib.parse.urlsplit(self._current_url)
            if parsed.scheme in ("http", "https") and parsed.netloc and not is_synthetic_bridge_url(self._current_url):
                bridge_url = f"{parsed.scheme}://{parsed.netloc}{_BRIDGE_PATH}"
                self.navigate(bridge_url)
                return
            state = "error"

        if state == "verified" and origin.startswith(("http://", "https://")):
            self._verifying = False
            self._transport.set_ready(True, origin=origin)
        elif state in ("challenge", "error"):
            self._transport.set_ready(False)
            if state == "challenge" and self._verifying and self._on_challenge_needed is not None:
                self._on_challenge_needed("dom_challenge")

        if self._on_navigation_state is not None:
            self._on_navigation_state(state, origin or href, http_status, has_cf_clearance)

    def check_cf_clearance_cookie(self, uri: str, callback: Callable[[bool], None]) -> None:
        """Asynchronously check whether ``cf_clearance`` is present for *uri*."""
        if self._destroyed or not self._cookie_mgr:
            callback(False)
            return

        tok_box = [0]

        def _on_cookies(hr: int, clist_ptr: int) -> int:
            found = False
            if hr == 0 and clist_ptr:
                cnt = ctypes.c_uint32(0)
                if _vcall(clist_ptr, 3, _HRESULT, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(cnt)) == 0:
                    for i in range(int(cnt.value)):
                        ck_out = _VOIDP()
                        if (
                            _vcall(
                                clist_ptr,
                                4,
                                _HRESULT,
                                [ctypes.c_uint32, ctypes.POINTER(_VOIDP)],
                                i,
                                ctypes.byref(ck_out),
                            )
                            == 0
                            and ck_out.value
                        ):
                            ck = int(ck_out.value)
                            try:
                                name_ptr = wt.LPWSTR()
                                if (
                                    _vcall(ck, 3, _HRESULT, [ctypes.POINTER(wt.LPWSTR)], ctypes.byref(name_ptr)) == 0
                                    and name_ptr.value
                                ):
                                    if str(name_ptr.value) == "cf_clearance":
                                        found = True
                                    _OLE32.CoTaskMemFree(name_ptr)
                            finally:
                                _com_release(ck)
                        if found:
                            break
            self._ui_event_queue.put(("cookies_done", tok_box[0], found, callback))
            return 0

        cb = _make_com_handler([_HRESULT, _VOIDP], _on_cookies)
        tok_box[0] = self._register_oneshot(cb)
        hr = _vcall(self._cookie_mgr, 5, _HRESULT, [wt.LPCWSTR, _VOIDP], uri, cb[2])
        if hr != 0:
            self._release_oneshot(tok_box[0])
            callback(False)

    def _execute_script_with_result(self, script: str, callback: Callable[[int, Optional[str]], None]) -> None:
        if not self.is_initialized or self._wv is None:
            callback(-1, None)
            return
        tok_box = [0]

        def _on_done(hr: int, result_json: Optional[str]) -> int:
            val = str(result_json) if result_json is not None else None
            self._ui_event_queue.put(("dom_done", tok_box[0], int(hr), val, callback))
            return 0

        cb = _make_com_handler([_HRESULT, wt.LPCWSTR], _on_done)
        tok_box[0] = self._register_oneshot(cb)
        hr = _vcall(self._wv, 29, _HRESULT, [wt.LPCWSTR, _VOIDP], script, cb[2])
        if hr != 0:
            self._release_oneshot(tok_box[0])
            callback(int(hr), None)

    def execute_script_fire_and_forget(self, script: str) -> bool:
        if not self.is_initialized or self._wv is None:
            return False
        hr = _vcall(self._wv, 29, _HRESULT, [wt.LPCWSTR, _VOIDP], script, None)
        return hr == 0

    def navigate(self, url: str) -> None:
        self._current_url = url
        self._saw_api_success = False
        self._saw_api_403 = False
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower().strip(".")
        is_bridge = parsed.path == _BRIDGE_PATH
        self._verifying = not is_bridge
        self._require_api_confirmation = host == "rivalsdata.com" and not is_bridge
        self._transport.set_ready(False)
        if not self.is_initialized or self._wv is None:
            self._pending_url = url
            self.start(initial_url=url)
            return
        _vcall(self._wv, 5, _HRESULT, [wt.LPCWSTR], url)

    def park_on_bridge(self, origin: Optional[str] = None) -> None:
        """Park a hidden verified WebView2 on a tiny local same-origin page so heavy site JS stops."""
        if not self.is_initialized or self._wv is None or self._visible:
            return
        base = origin or self._current_url
        parsed = urllib.parse.urlsplit(base)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return
        if parsed.path == _BRIDGE_PATH:
            return
        bridge_url = f"{parsed.scheme}://{parsed.netloc}{_BRIDGE_PATH}"
        self._current_url = bridge_url
        self._verifying = False
        self._require_api_confirmation = False
        _vcall(self._wv, 5, _HRESULT, [wt.LPCWSTR], bridge_url)

    def clear_cookies_and_navigate(self, url: str) -> None:
        """Delete WebView2 cookies (e.g. stale cf_clearance) and navigate fresh to *url*."""
        if self._cookie_mgr and not self._destroyed:
            try:
                _vcall(self._cookie_mgr, 10, _HRESULT, [])  # DeleteAllCookies
            except Exception:
                pass
        self.navigate(url)

    def reload(self) -> None:
        if not self.is_initialized or self._wv is None:
            self.start(initial_url=self._current_url or f"{API_BASE_URL}/")
            return
        self._transport.set_ready(False)
        _vcall(self._wv, 31, _HRESULT, [])

    def set_visible(self, visible: bool) -> None:
        self._visible = bool(visible)
        if self._ctrl is not None and not self._destroyed:
            _vcall(self._ctrl, 4, _HRESULT, [wt.BOOL], self._visible)
            if self._visible:
                self.resize_to_host()

    def resize_to_host(self) -> None:
        if self._ctrl is None or self._destroyed or sys.platform != "win32":
            return
        try:
            hwnd = int(self._widget.winfo_id())
            rc = wt.RECT()
            if _USER32.GetClientRect(hwnd, ctypes.byref(rc)):
                w = max(0, int(rc.right - rc.left))
                h = max(0, int(rc.bottom - rc.top))
                if w > 0 and h > 0:
                    _vcall(self._ctrl, 6, _HRESULT, [wt.RECT], wt.RECT(0, 0, w, h))
        except Exception:
            pass

    def notify_parent_moved(self) -> None:
        if self._ctrl is not None and self._visible and not self._destroyed:
            try:
                _vcall(self._ctrl, 23, _HRESULT, [])
            except Exception:
                pass

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._initialized = False
        self._transport.close()
        if self._cookie_mgr:
            _com_release(self._cookie_mgr)
            self._cookie_mgr = None
        if self._ctrl:
            try:
                _vcall(self._ctrl, 24, _HRESULT, [])  # Close
            except Exception:
                pass
            _com_release(self._ctrl)
            self._ctrl = None
        if self._wv:
            _com_release(self._wv)
            self._wv = None
        if self._env:
            _com_release(self._env)
            self._env = None
        self._oneshot_cbs.clear()
        self._callbacks.clear()
