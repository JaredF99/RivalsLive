"""Embedded dark-mode Cloudflare verification view hosted inside the main tkinter window."""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from typing import Callable, Dict, Optional

from .constants import API_BASE_URL, COLORS, SITE_BASE_URL
from .ui_helpers import set_button_colors
from .webview2 import WEBVIEW2_RUNTIME_DOWNLOAD_URL, WebView2Host, WebView2Transport

API_VERIFY_URL = f"{API_BASE_URL}/player"
SITE_VERIFY_URL = f"{SITE_BASE_URL}/"
_POLL_INSPECT_MS = 1500


class VerificationView(tk.Frame):
    """In-app Cloudflare verification panel embedding Microsoft Edge WebView2."""

    def __init__(
        self,
        parent: tk.Misc,
        fonts: Dict[str, tkfont.Font],
        transport: WebView2Transport,
        on_verified: Callable[[str], None],
        on_hide: Callable[[], None],
        on_manual_resume: Optional[Callable[[], None]] = None,
        on_challenge_needed: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(parent, bg=COLORS["bg"])
        self._fonts = fonts
        self._transport = transport
        self._on_verified = on_verified
        self._on_hide = on_hide
        self._on_manual_resume = on_manual_resume
        self._on_challenge_needed = on_challenge_needed

        self._showing: bool = False
        self._silent_mode: bool = False
        self._target_url: str = API_VERIFY_URL
        self._active_uid: Optional[str] = None
        self._inspect_after_id: Optional[str] = None
        self._drain_after_id: Optional[str] = None
        self._park_after_id: Optional[str] = None
        self._silent_fallback_after_id: Optional[str] = None
        self._verified_notified_for_cycle: bool = False
        self._fallback_frame: Optional[tk.Frame] = None

        self._build_ui()

        self.host = WebView2Host(
            parent_widget=self.webview_host,
            transport=self._transport,
            on_ready=self._on_webview_ready,
            on_error=self._on_webview_error,
            on_navigation_state=self._on_navigation_state,
            on_challenge_needed=self._handle_challenge_needed,
            on_new_window=self._on_new_window,
        )

    @property
    def is_showing(self) -> bool:
        return self._showing

    @property
    def target_url(self) -> str:
        return self._target_url

    def _build_ui(self) -> None:
        # Subtle amber top accent strip
        tk.Frame(self, bg=COLORS["amber_fg"], height=2).pack(fill="x", side="top")

        bar = tk.Frame(self, bg=COLORS["header"], padx=12, pady=8)
        bar.pack(fill="x", side="top")

        # Row 1: Action buttons packed FIRST on the right so they NEVER clip at 1.5x text scale!
        top_row = tk.Frame(bar, bg=COLORS["header"])
        top_row.pack(fill="x", side="top")

        right = tk.Frame(top_row, bg=COLORS["header"])
        right.pack(side="right", padx=(8, 0))

        self._switch_btn = tk.Button(
            right,
            text="API",
            command=self._toggle_target_url,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            self._switch_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            hover_bg="#2B3447",
            hover_fg=COLORS["text_primary"],
        )
        self._switch_btn.pack(side="left", padx=(0, 5))

        self._reload_btn = tk.Button(
            right,
            text="Reload",
            command=self._reload_page,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            self._reload_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_primary"],
            hover_bg="#2B3447",
            hover_fg="#FFFFFF",
        )
        self._reload_btn.pack(side="left", padx=(0, 5))

        self._reset_btn = tk.Button(
            right,
            text="Reset",
            command=self._reset_session,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            self._reset_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["amber_fg"],
            hover_bg="#3B2A14",
            hover_fg="#FDE68A",
        )
        self._reset_btn.pack(side="left", padx=(0, 5))

        self._resume_btn = tk.Button(
            right,
            text="Resume",
            command=self._manual_check_and_resume,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            self._resume_btn,
            bg="#1D3624",
            fg=COLORS["green"],
            hover_bg="#274A31",
            hover_fg="#6EE771",
        )
        self._resume_btn.pack(side="left", padx=(0, 5))

        self._hide_btn = tk.Button(
            right,
            text="Hide",
            command=self._on_hide,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            self._hide_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            hover_bg="#2B3447",
            hover_fg=COLORS["text_primary"],
        )
        self._hide_btn.pack(side="left")

        title_row = tk.Frame(top_row, bg=COLORS["header"])
        title_row.pack(side="left", fill="x", expand=True)

        self._status_dot = tk.Label(
            title_row,
            text="●",
            bg=COLORS["header"],
            fg=COLORS["amber_fg"],
            font=self._fonts["body_b"],
        )
        self._status_dot.pack(side="left", padx=(0, 6))

        self._title_lbl = tk.Label(
            title_row,
            text="Cloudflare Verification",
            bg=COLORS["header"],
            fg=COLORS["text_primary"],
            font=self._fonts["h3"],
            anchor="w",
        )
        self._title_lbl.pack(side="left", fill="x")

        # Row 2: Full-width subtitle that wraps cleanly and never pushes buttons off-screen
        self._subtitle_lbl = tk.Label(
            bar,
            text="Complete the verification box below — live tracking resumes automatically.",
            bg=COLORS["header"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small"],
            anchor="w",
            justify="left",
        )
        self._subtitle_lbl.pack(fill="x", side="top", pady=(4, 0))
        bar.bind(
            "<Configure>",
            lambda e: self._subtitle_lbl.configure(wraplength=max(260, int(e.width) - 24)),
        )

        tk.Frame(self, bg=COLORS["border"], height=1).pack(fill="x", side="top")

        # Native Win32 HWND host container for Edge WebView2
        self.webview_host = tk.Frame(self, bg=COLORS["bg"], highlightthickness=0, bd=0)
        self.webview_host.pack(fill="both", expand=True)
        self.webview_host.bind("<Configure>", self._on_host_configure)
        self._update_switch_button_label()

    def _site_verify_url(self) -> str:
        if self._active_uid and self._active_uid.isdigit():
            return f"{SITE_BASE_URL}/player/{self._active_uid}"
        return SITE_VERIFY_URL

    def _update_switch_button_label(self) -> None:
        if self._target_url.lower().startswith(API_BASE_URL.lower()):
            self._switch_btn.configure(text="Site")
        else:
            self._switch_btn.configure(text="API")

    def _set_status(self, dot_color: str, title: str, subtitle: str) -> None:
        try:
            self._status_dot.configure(fg=dot_color)
            self._title_lbl.configure(text=title)
            self._subtitle_lbl.configure(text=subtitle)
        except tk.TclError:
            pass

    def _clear_fallback(self) -> None:
        if self._fallback_frame is not None:
            try:
                self._fallback_frame.destroy()
            except tk.TclError:
                pass
            self._fallback_frame = None

    def _show_fallback(self, reason: str) -> None:
        self._clear_fallback()
        self._set_status(COLORS["red"], "Embedded Verification Unavailable", reason)
        card_wrap = tk.Frame(self.webview_host, bg=COLORS["bg"])
        card_wrap.place(relx=0.5, rely=0.45, anchor="center")
        self._fallback_frame = card_wrap

        card = tk.Frame(
            card_wrap,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            padx=24,
            pady=20,
        )
        card.pack()

        tk.Label(
            card,
            text="Could not open embedded Cloudflare verification",
            bg=COLORS["surface"],
            fg=COLORS["text_primary"],
            font=self._fonts["h2"],
        ).pack(anchor="center")

        tk.Label(
            card,
            text=reason,
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self._fonts["body"],
            wraplength=520,
            justify="center",
        ).pack(anchor="center", pady=(8, 16))

        btns = tk.Frame(card, bg=COLORS["surface"])
        btns.pack(anchor="center")

        install_btn = tk.Button(
            btns,
            text="Install Edge WebView2 Runtime",
            command=lambda: webbrowser.open(WEBVIEW2_RUNTIME_DOWNLOAD_URL),
            relief="flat",
            bd=0,
            padx=12,
            pady=6,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            install_btn,
            bg="#1D3D5C",
            fg=COLORS["counter_accent"],
            hover_bg="#265078",
            hover_fg="#FFFFFF",
        )
        install_btn.pack(side="left", padx=(0, 8))

        ext_btn = tk.Button(
            btns,
            text="Open rivalsdata.com in Browser",
            command=lambda: webbrowser.open(SITE_VERIFY_URL),
            relief="flat",
            bd=0,
            padx=12,
            pady=6,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            ext_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_primary"],
            hover_bg="#2B3447",
            hover_fg="#FFFFFF",
        )
        ext_btn.pack(side="left")

    def start_silent_handshake(self, url: Optional[str] = None, uid: Optional[str] = None) -> None:
        """Start Edge WebView2 hidden in the background and only reveal if Cloudflare asks for interaction."""
        if uid and uid.isdigit():
            self._active_uid = uid
        self._cancel_park()
        self._cancel_silent_fallback()
        target = url or API_VERIFY_URL
        self._target_url = target
        self._update_switch_button_label()
        self._verified_notified_for_cycle = False
        self._showing = False
        self._silent_mode = True
        self._clear_fallback()

        self.update_idletasks()
        self._start_drain_loop()
        self.host.set_visible(False)
        if not self.host.is_initialized:
            self.host.start(initial_url=target)
        else:
            self.host.navigate(target)
        # If no Cloudflare challenge appears within 4s on rivalsdata.com, hand transport to poller
        if target.lower().startswith(SITE_BASE_URL.lower()):
            self._schedule_silent_fallback(4000)

    def show_for_url(
        self,
        url: Optional[str] = None,
        force_navigate: bool = True,
        uid: Optional[str] = None,
        reset_cookies: bool = False,
    ) -> None:
        """Display the verification surface inside the app and navigate to *url*."""
        if uid and uid.isdigit():
            self._active_uid = uid
        self._cancel_park()
        self._cancel_silent_fallback()
        target = url or self._target_url or API_VERIFY_URL
        url_changed = target.rstrip("/") != self._target_url.rstrip("/")
        self._target_url = target
        self._update_switch_button_label()
        self._verified_notified_for_cycle = False
        self._showing = True
        self._silent_mode = False
        self._clear_fallback()

        is_site = target.lower().startswith(SITE_BASE_URL.lower())
        host_label = "rivalsdata.com" if is_site else "api.rivalsdata.com"
        self._set_status(
            COLORS["amber_fg"],
            "Cloudflare Verification",
            f"Loading {host_label} — complete the verification box below to resume live tracking.",
        )

        self.update_idletasks()
        self._start_drain_loop()
        self.host.set_visible(True)
        if not self.host.is_initialized:
            self.host.start(initial_url=target)
        elif reset_cookies:
            self.host.clear_cookies_and_navigate(target)
        elif force_navigate or url_changed:
            self.host.navigate(target)
        else:
            self.host.inspect_verification_state()
        self.host.resize_to_host()
        self._schedule_inspect_poll()

    def reveal_existing_session(self) -> None:
        """Reveal an already-loaded silent WebView2 session without reloading the active Cloudflare box."""
        self._cancel_park()
        self._cancel_silent_fallback()
        self._showing = True
        self._silent_mode = False
        self._set_status(
            COLORS["amber_fg"],
            "Cloudflare Verification",
            "Complete the verification box below — live tracking resumes automatically.",
        )
        self.update_idletasks()
        self.host.set_visible(True)
        self.host.resize_to_host()
        self._schedule_inspect_poll()

    def _schedule_silent_fallback(self, delay_ms: int) -> None:
        self._cancel_silent_fallback()
        try:
            self._silent_fallback_after_id = self.after(delay_ms, self._on_silent_fallback)
        except tk.TclError:
            self._silent_fallback_after_id = None

    def _cancel_silent_fallback(self) -> None:
        if self._silent_fallback_after_id is not None:
            try:
                self.after_cancel(self._silent_fallback_after_id)
            except tk.TclError:
                pass
            self._silent_fallback_after_id = None

    def _on_silent_fallback(self) -> None:
        self._silent_fallback_after_id = None
        if not self._silent_mode or self._verified_notified_for_cycle:
            return
        if not self.host.is_initialized:
            return
        cur = (self.host.current_url or "").lower()
        if cur.startswith(SITE_BASE_URL.lower()) and not self.host._saw_api_403:
            self._silent_mode = False
            self._verified_notified_for_cycle = True
            self._transport.set_ready(True, origin=SITE_BASE_URL)
            self._on_verified(SITE_BASE_URL)

    def _handle_challenge_needed(self, reason: str) -> None:
        self._cancel_silent_fallback()
        if self._silent_mode and not self._showing:
            self._silent_mode = False
            if self._on_challenge_needed is not None:
                self._on_challenge_needed(reason)

    def _start_drain_loop(self) -> None:
        if self._drain_after_id is None:
            self._drain_after_id = self.after(20, self._drain_tick)

    def _drain_tick(self) -> None:
        self._drain_after_id = None
        if self.host._destroyed:
            return
        self.host.drain_events()
        self._transport.drain_on_ui_thread()
        try:
            self._drain_after_id = self.after(20, self._drain_tick)
        except tk.TclError:
            self._drain_after_id = None

    def _cancel_park(self) -> None:
        if self._park_after_id is not None:
            try:
                self.after_cancel(self._park_after_id)
            except tk.TclError:
                pass
            self._park_after_id = None

    def schedule_park_on_bridge(self, origin: str) -> None:
        """Unload heavy rivalsdata.com SPA DOM shortly after hiding so background CPU stays near 0%."""
        self._cancel_park()
        if not origin.lower().startswith(SITE_BASE_URL.lower()):
            return
        try:
            self._park_after_id = self.after(450, lambda: self._run_park(origin))
        except tk.TclError:
            self._park_after_id = None

    def _run_park(self, origin: str) -> None:
        self._park_after_id = None
        if not self._showing and self.host.is_initialized:
            self.host.park_on_bridge(origin)

    def drain_now(self) -> None:
        """Immediately pump pending WebView2 COM events and queued API fetch requests."""
        self.host.drain_events()
        self._transport.drain_on_ui_thread()

    def hide_panel(self) -> None:
        """Hide the WebView2 visually while keeping the verified Chromium session alive."""
        self._showing = False
        self._silent_mode = False
        self._cancel_inspect_poll()
        self._cancel_silent_fallback()
        self.host.set_visible(False)

    def notify_parent_moved(self) -> None:
        if self._showing:
            self.host.notify_parent_moved()

    def _on_host_configure(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._showing:
            self.host.resize_to_host()

    def _reload_page(self) -> None:
        self._verified_notified_for_cycle = False
        self._clear_fallback()
        self._set_status(
            COLORS["amber_fg"],
            "Reloading Cloudflare Verification...",
            "Waiting for Cloudflare verification box to load...",
        )
        self.host.set_visible(True)
        if self.host.is_initialized:
            self.host.navigate(self._target_url)
        else:
            self.host.start(initial_url=self._target_url)
        self._schedule_inspect_poll()

    def _toggle_target_url(self) -> None:
        next_url = (
            self._site_verify_url()
            if self._target_url.lower().startswith(API_BASE_URL.lower())
            else API_VERIFY_URL
        )
        self.show_for_url(next_url, force_navigate=True)

    def _reset_session(self) -> None:
        self._verified_notified_for_cycle = False
        self._clear_fallback()
        self._set_status(
            COLORS["amber_fg"],
            "Resetting Cloudflare Session...",
            "Clearing stale cookies and requesting a fresh Cloudflare verification box...",
        )
        self.host.set_visible(True)
        if self.host.is_initialized:
            self.host.clear_cookies_and_navigate(self._target_url)
        else:
            self.host.start(initial_url=self._target_url)
        self._schedule_inspect_poll()

    def _manual_check_and_resume(self) -> None:
        if self.host.is_initialized:
            self.host.inspect_verification_state()
        if self._on_manual_resume is not None:
            self._on_manual_resume()

    def _on_webview_ready(self) -> None:
        if self._showing:
            self.host.set_visible(True)
            self.host.resize_to_host()

    def _on_webview_error(self, message: str) -> None:
        self._cancel_inspect_poll()
        self._cancel_silent_fallback()
        if self._silent_mode and self._on_challenge_needed is not None:
            self._silent_mode = False
            self._on_challenge_needed("webview_error")
        self._show_fallback(message)

    def _on_new_window(self, uri: str) -> None:
        if uri.startswith(("http://", "https://")):
            webbrowser.open(uri)

    def _on_navigation_state(self, state: str, origin_or_url: str, http_status: int, has_cookie: bool) -> None:
        if state == "verified":
            self._cancel_inspect_poll()
            self._cancel_silent_fallback()
            self._silent_mode = False
            self._set_status(
                COLORS["green"],
                "Cloudflare Verification Complete",
                "Verified session active — resuming live tracking...",
            )
            if not self._verified_notified_for_cycle:
                self._verified_notified_for_cycle = True
                self._on_verified(origin_or_url)
        elif state == "challenge":
            if self._showing:
                self._set_status(
                    COLORS["amber_fg"],
                    "Cloudflare Verification",
                    "Complete the verification box below — live tracking resumes automatically.",
                )
                self._schedule_inspect_poll()
        elif state == "awaiting_api":
            if self._silent_mode and not self._active_uid:
                # Bare homepage loaded cleanly with no challenge and no UID yet -> let poller probe directly
                self._on_silent_fallback()
                return
            if self._showing:
                msg = (
                    "Checking rivalsdata.com — if no verification box appears, click Resume or Reset."
                    if self._active_uid
                    else "Search any player below (or click Reset) to trigger verification, or click Resume."
                )
                self._set_status(COLORS["amber_fg"], "Waiting for Verification Check", msg)
                self._schedule_inspect_poll()
        elif state == "error":
            if self._silent_mode and self._on_challenge_needed is not None:
                self._silent_mode = False
                self._on_challenge_needed("nav_error")
            if self._showing:
                self._set_status(
                    COLORS["red"],
                    "Could Not Load Verification Page",
                    "Check your internet connection and click Reload.",
                )
        else:
            if self._showing:
                self._schedule_inspect_poll()

    def _schedule_inspect_poll(self) -> None:
        self._cancel_inspect_poll()
        if not self._showing:
            return
        try:
            self._inspect_after_id = self.after(_POLL_INSPECT_MS, self._poll_verification_state)
        except tk.TclError:
            self._inspect_after_id = None

    def _cancel_inspect_poll(self) -> None:
        if self._inspect_after_id is not None:
            try:
                self.after_cancel(self._inspect_after_id)
            except tk.TclError:
                pass
            self._inspect_after_id = None

    def _poll_verification_state(self) -> None:
        self._inspect_after_id = None
        if not self._showing or self._verified_notified_for_cycle:
            return
        if self.host.is_initialized:
            self.host.inspect_verification_state()
        self._schedule_inspect_poll()

    def cleanup(self) -> None:
        self._showing = False
        self._silent_mode = False
        self._cancel_inspect_poll()
        self._cancel_park()
        self._cancel_silent_fallback()
        if self._drain_after_id is not None:
            try:
                self.after_cancel(self._drain_after_id)
            except tk.TclError:
                pass
            self._drain_after_id = None
        self.host.destroy()
