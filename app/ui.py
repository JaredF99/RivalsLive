"""Lightweight, ad-free, dark-mode tkinter UI for second-monitor hands-free live game tracking.

Uses a custom dark scrollbar and single-HWND double-buffered Canvas rendering for the scrollable
body to eliminate Windows child-HWND scroll lag and tearing.
"""

from __future__ import annotations

import queue
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Dict, List, Optional, Set, Tuple

from PIL import Image, ImageTk

from .api import ApiRateGovernor, IconCache, RivalsDataClient
from .cache import ApiResponseCache, default_api_cache_path
from .bans import (
    BanAnalysis,
    BanRecommendation,
    CounterPickBan,
    HeroHeadToHead,
    PlayerHeroProfile,
    analyze_bans,
)
from .config import AppConfig, ConfigManager
from .constants import APP_VERSION, ASSETS_DIR, COLORS, SITE_BASE_URL, RankInfo, proficiency_color
from .detector import LocalGameDetector
from .models import LiveMember, LiveTeam, PlayerProfileExtras
from .poller import AppState, LivePollerWorker, MatchPollerEngine
from .sample_data import build_sample_state
from .settings_view import SettingsView
from .updater import UpdateInfo, check_for_update_async
from .ui_helpers import (
    CustomScrollbar,
    apply_window_icon,
    destroy_win32_icons,
    enable_dark_titlebar,
    enable_windows_dpi_awareness,
    render_cog_icon,
    set_button_colors,
    set_windows_app_id,
)

APP_ICON_ICO = ASSETS_DIR / "app_icon.ico"
APP_ICON_PNG = ASSETS_DIR / "app_icon.png"

_BASE_FONT_SPECS: Dict[str, Tuple[str, int]] = {
    "h1": ("Segoe UI Semibold", 14),
    "h2": ("Segoe UI Semibold", 11),
    "h3": ("Segoe UI Semibold", 10),
    "body_b": ("Segoe UI Semibold", 9),
    "body": ("Segoe UI", 9),
    "small_b": ("Segoe UI Semibold", 8),
    "small": ("Segoe UI", 8),
    "tiny_b": ("Segoe UI Semibold", 7),
    "tiny": ("Segoe UI", 7),
    "score": ("Segoe UI Semibold", 12),
}

ROLE_BAR_COLORS = {
    "Vanguard": "#60A5FA",
    "Duelist": "#F87171",
    "Strategist": "#34D399",
}


def _compact_rank_name(info: RankInfo, allow_full: bool = True) -> str:
    if allow_full:
        if info.slug == "grandmaster" and info.division is not None:
            return f"GM {info.division}"
        if info.slug == "one-above-all":
            return "One Above All"
        return info.display_name
    return info.short_name


def _resolve_peak_rank(
    member: LiveMember,
    extras: Optional[PlayerProfileExtras],
) -> Tuple[Optional[RankInfo], Optional[str]]:
    """Return best all-season peak rank (never lower than current rank) and season tag."""
    best_info: Optional[RankInfo] = None
    best_level = -1
    best_score = -1.0
    best_season: Optional[str] = None

    candidates: List[Tuple[Optional[RankInfo], Optional[float], Optional[str]]] = [
        (extras.peak_rank_info if extras else None, extras.peak_rank_score if extras else None, extras.peak_season_label if extras else None),
        (member.peak_rank_info, member.peak_rank_score, member.peak_season_label),
    ]
    for info, score, season in candidates:
        if info is None:
            continue
        sc = score if score is not None else -1.0
        if info.level > best_level or (info.level == best_level and sc > best_score):
            best_info = info
            best_level = info.level
            best_score = sc
            best_season = season

    # Ensure peak rank is at least current rank if current rank exceeds cached peak
    if member.rank_info is not None and best_info is not None:
        cur_sc = member.rank_score if member.rank_score is not None else -1.0
        if member.rank_info.level > best_level or (member.rank_info.level == best_level and cur_sc > best_score):
            return (member.rank_info, "Now")

    return (best_info, best_season)


def _resolve_comp_record(
    member: LiveMember,
    extras: Optional[PlayerProfileExtras],
) -> Tuple[int, int, Optional[int]]:
    """Return seasonal competitive (wins, losses, winrate_pct)."""
    if member.wins + member.losses > 0:
        w, l = member.wins, member.losses
        return (w, l, round((w / (w + l)) * 100))
    if extras is not None and extras.comp_wins is not None and extras.comp_losses is not None:
        total = extras.comp_wins + extras.comp_losses
        if total > 0:
            return (extras.comp_wins, extras.comp_losses, round((extras.comp_wins / total) * 100))
    return (0, 0, None)


class RivalsLiveApp:
    """Main desktop application window."""

    def __init__(self, config_manager: Optional[ConfigManager] = None) -> None:
        set_windows_app_id()
        enable_windows_dpi_awareness()

        self.config_manager = config_manager or ConfigManager()
        self.config: AppConfig = self.config_manager.load()

        self.root = tk.Tk()
        # Keep window withdrawn until dark titlebar, app icon, and layout are ready
        self.root.withdraw()
        self.root.title("Rivals Live")
        self.root.configure(bg=COLORS["bg"])
        self.root.minsize(820, 540)
        try:
            self.root.geometry(self.config.geometry)
        except tk.TclError:
            self.root.geometry("940x700")
        self.root.attributes("-topmost", self.config.always_on_top)

        self._win32_icons: List[int] = apply_window_icon(
            self.root, APP_ICON_ICO, APP_ICON_PNG, is_root=True
        )
        self._settings_view: Optional[SettingsView] = None
        self._last_settings_tab: str = "text"
        self._cog_icons = {
            "normal": render_cog_icon(16, "#9CA3AF"),
            "hover": render_cog_icon(16, "#F3F4F6"),
            "active": render_cog_icon(16, "#FFD970"),
        }

        self._governor = ApiRateGovernor()
        self._api_cache = ApiResponseCache(path=default_api_cache_path())
        self.icon_cache = IconCache(governor=self._governor)
        self._icon_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="IconFetch")
        self._photo_cache: Dict[Tuple[str, int, int], ImageTk.PhotoImage] = {}
        self._pending_label_icons: Dict[Tuple[str, int, int], List[tk.Label]] = {}
        self._pending_canvas_icons: Dict[Tuple[str, int, int], List[int]] = {}
        self._inflight_icon_keys: Set[Tuple[str, int, int]] = set()
        self._icon_queue: queue.Queue[Tuple[str, int, int, Optional[Image.Image]]] = queue.Queue()
        self._state_queue: queue.Queue[AppState] = queue.Queue()
        self._update_queue: queue.Queue[UpdateInfo] = queue.Queue()
        self._available_update: Optional[UpdateInfo] = None
        self._update_dismissed: bool = False

        self._last_state: Optional[AppState] = None
        self._real_last_state: Optional[AppState] = None
        self._sample_mode: bool = False
        self._rendered_sig: Optional[Tuple[object, ...]] = None
        self._last_canvas_width: int = 0
        self._resize_after_id: Optional[str] = None
        self._last_geometry_save: float = 0.0

        # Smooth coalesced scrolling state
        self._scroll_total_h: int = 0
        self._scroll_pending_px: float = 0.0
        self._scroll_after_id: Optional[str] = None
        self._details_y: int = 0
        self._counters_y: int = 0
        self._tooltip_items: List[int] = []

        # Cached Tk Font objects scaled dynamically by config.text_scale
        self._fonts: Dict[str, tkfont.Font] = {
            name: tkfont.Font(
                family=family,
                size=max(6, int(round(base_sz * self.config.text_scale))),
            )
            for name, (family, base_sz) in _BASE_FONT_SPECS.items()
        }

        self._build_layout()

        # Apply dark titlebar & Win32 taskbar/titlebar icons before first paint
        enable_dark_titlebar(self.root, force_repaint=False)
        self.root.deiconify()
        enable_dark_titlebar(self.root, force_repaint=True)
        self.root.after(20, lambda: enable_dark_titlebar(self.root, force_repaint=True))
        self.root.after(25, self._refresh_win32_icon)

        detector = LocalGameDetector()
        api = RivalsDataClient(governor=self._governor, cache=self._api_cache)
        engine = MatchPollerEngine(
            detector=detector,
            api=api,
            on_state=self._enqueue_state,
            auto_detect=self.config.auto_detect,
            manual_uid=self.config.manual_uid,
        )
        self.worker = LivePollerWorker(engine, cache=self._api_cache)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Configure>", self._on_configure)
        self.root.bind("<Control-comma>", lambda _e: self._toggle_settings())
        self.root.bind("<Escape>", self._on_escape)

        self.worker.start()
        self.root.after(120, self._drain_queues)
        self.root.after(1500, self._start_update_check)

    def _refresh_win32_icon(self) -> None:
        destroy_win32_icons(self._win32_icons)
        self._win32_icons = apply_window_icon(
            self.root, APP_ICON_ICO, APP_ICON_PNG, is_root=True
        )

    def _sy(self, px: float) -> int:
        return max(1, int(round(px * self.config.text_scale)))

    def _apply_text_scale(self) -> None:
        s = self.config.text_scale
        for name, (_family, base_sz) in _BASE_FONT_SPECS.items():
            self._fonts[name].configure(size=max(6, int(round(base_sz * s))))
        self.header_frame.configure(height=max(56, int(round(58 * max(0.95, s)))))

    def run(self) -> None:
        self.root.mainloop()

    # ------------------------------------------------------------------
    # Layout construction
    # ------------------------------------------------------------------

    def _build_layout(self) -> None:
        # 1. Compact Fixed Header Bar
        header_h = max(56, int(round(58 * max(0.95, self.config.text_scale))))
        self.header_frame = tk.Frame(self.root, bg=COLORS["header"], height=header_h, padx=14, pady=9)
        self.header_frame.pack(fill="x", side="top")
        self.header_frame.pack_propagate(False)
        header = self.header_frame

        left = tk.Frame(header, bg=COLORS["header"])
        left.pack(side="left", fill="y")

        self.avatar_label = tk.Label(
            left,
            bg=COLORS["header"],
            width=36,
            height=36,
            bd=0,
        )
        self.avatar_label.pack(side="left", padx=(0, 10))
        self._set_default_header_icon()

        identity = tk.Frame(left, bg=COLORS["header"])
        identity.pack(side="left", fill="y")

        top_id_row = tk.Frame(identity, bg=COLORS["header"])
        top_id_row.pack(anchor="w")

        self.player_name_lbl = tk.Label(
            top_id_row,
            text="Rivals Live",
            bg=COLORS["header"],
            fg=COLORS["text_primary"],
            font=self._fonts["h2"],
        )
        self.player_name_lbl.pack(side="left")

        self.uid_lbl = tk.Label(
            top_id_row,
            text="",
            bg=COLORS["header"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["body"],
            padx=8,
        )
        self.uid_lbl.pack(side="left", pady=(1, 0))

        status_row = tk.Frame(identity, bg=COLORS["header"])
        status_row.pack(anchor="w")

        self.status_dot = tk.Label(
            status_row,
            text="●",
            bg=COLORS["header"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["body"],
        )
        self.status_dot.pack(side="left", padx=(0, 4))

        self.status_text_lbl = tk.Label(
            status_row,
            text="Waiting for Marvel Rivals...",
            bg=COLORS["header"],
            fg=COLORS["text_secondary"],
            font=self._fonts["body"],
        )
        self.status_text_lbl.pack(side="left")

        right = tk.Frame(header, bg=COLORS["header"])
        right.pack(side="right", fill="y")

        controls = tk.Frame(right, bg=COLORS["header"])
        controls.pack(anchor="e")

        self.mode_var = tk.BooleanVar(value=self.config.auto_detect)
        self.auto_btn = tk.Button(
            controls,
            text="Auto UID",
            command=self._toggle_auto_mode,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        self.auto_btn.pack(side="left", padx=(0, 6))

        self.uid_entry_var = tk.StringVar(value=self.config.manual_uid or "")
        self.uid_entry = tk.Entry(
            controls,
            textvariable=self.uid_entry_var,
            width=13,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_primary"],
            insertbackground=COLORS["text_primary"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            highlightcolor=COLORS["blue"],
            font=self._fonts["body"],
        )
        self.uid_entry.bind("<Return>", lambda _e: self._apply_manual_uid())
        if not self.config.auto_detect:
            self.uid_entry.pack(side="left", padx=(0, 6), ipady=2)

        self.sample_btn = tk.Button(
            controls,
            text="Sample UI",
            command=self._toggle_sample_mode,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        self.sample_btn.pack(side="left", padx=(0, 6))

        self.pin_var = tk.BooleanVar(value=self.config.always_on_top)
        self.pin_btn = tk.Button(
            controls,
            text="Pin",
            command=self._toggle_pin,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        self.pin_btn.pack(side="left", padx=(0, 6))

        self.settings_btn = tk.Button(
            controls,
            image=self._cog_icons["normal"],
            command=self._toggle_settings,
            relief="flat",
            bd=0,
            padx=6,
            pady=4,
            cursor="hand2",
        )
        self.settings_btn.pack(side="left")
        self.settings_btn.bind("<Enter>", self._on_settings_btn_enter)
        self.settings_btn.bind("<Leave>", self._on_settings_btn_leave)

        self.updated_lbl = tk.Label(
            right,
            text="Ad-free · Hands-free",
            bg=COLORS["header"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["small"],
        )
        self.updated_lbl.pack(anchor="e", pady=(2, 0))

        self._style_header_buttons()

        self.header_divider = tk.Frame(self.root, bg=COLORS["border"], height=1)
        self.header_divider.pack(fill="x")

        # 2a. Optional Dismissible Update Bar (shown only when a newer GitHub Release exists)
        self.update_frame = tk.Frame(self.root, bg=COLORS["counter_bg"], padx=14, pady=6)
        self.update_lbl = tk.Label(
            self.update_frame,
            text="",
            bg=COLORS["counter_bg"],
            fg="#E0F2FE",
            font=self._fonts["body"],
            anchor="w",
        )
        self.update_lbl.pack(side="left", fill="x", expand=True)

        self.update_download_btn = tk.Button(
            self.update_frame,
            text="Download",
            command=self._open_update_release,
            relief="flat",
            bd=0,
            padx=10,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            self.update_download_btn,
            bg="#1D3D5C",
            fg=COLORS["counter_accent"],
            hover_bg="#265078",
            hover_fg="#FFFFFF",
        )
        self.update_download_btn.pack(side="right", padx=(6, 0))

        self.update_dismiss_btn = tk.Button(
            self.update_frame,
            text="×",
            command=self._dismiss_update_banner,
            relief="flat",
            bd=0,
            padx=7,
            pady=2,
            font=self._fonts["body_b"],
            cursor="hand2",
        )
        set_button_colors(
            self.update_dismiss_btn,
            bg=COLORS["counter_bg"],
            fg=COLORS["text_secondary"],
            hover_bg="#1F3448",
            hover_fg=COLORS["text_primary"],
        )
        self.update_dismiss_btn.pack(side="right", padx=(6, 0))

        # 2b. Optional Status / Warning Banner Area
        self.banner_frame = tk.Frame(self.root, bg=COLORS["amber_bg"], padx=14, pady=7)
        self.banner_lbl = tk.Label(
            self.banner_frame,
            text="",
            bg=COLORS["amber_bg"],
            fg=COLORS["amber_fg"],
            font=self._fonts["body"],
            anchor="w",
        )
        self.banner_lbl.pack(side="left", fill="x", expand=True)

        self.banner_action_btn = tk.Button(
            self.banner_frame,
            text="Open rivalsdata.com",
            command=lambda: webbrowser.open(SITE_BASE_URL),
            relief="flat",
            bd=0,
            padx=10,
            pady=3,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            self.banner_action_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_primary"],
            hover_bg="#2B3447",
            hover_fg="#FFFFFF",
        )

        # 3. Single-HWND Tear-Free Scrollable Canvas + Custom Dark Scrollbar
        self.body_outer = tk.Frame(self.root, bg=COLORS["bg"])
        self.body_outer.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(
            self.body_outer,
            bg=COLORS["bg"],
            highlightthickness=0,
            bd=0,
            yscrollincrement=1,
        )
        self.scrollbar = CustomScrollbar(self.body_outer, command=self._scrollbar_command, width=12, bg=COLORS["bg"])
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.root.bind_all("<MouseWheel>", self._on_mousewheel)
        self.root.bind("<Prior>", lambda _e: self._lobby_key_scroll(-320))
        self.root.bind("<Next>", lambda _e: self._lobby_key_scroll(320))
        self.root.bind("<Up>", lambda _e: self._lobby_key_scroll(-48))
        self.root.bind("<Down>", lambda _e: self._lobby_key_scroll(48))
        self.root.bind("<Home>", lambda _e: self._lobby_key_scroll_to(0))
        self.root.bind("<End>", lambda _e: self._lobby_key_scroll_to(self._scroll_total_h))

        self._last_state = AppState(auto_detect=self.config.auto_detect)
        self.root.update_idletasks()
        self._redraw_canvas(preserve_scroll=False)

    def _style_header_buttons(self) -> None:
        if self.mode_var.get():
            self.auto_btn.configure(text="Auto UID: ON")
            set_button_colors(
                self.auto_btn,
                bg="#1D3624",
                fg=COLORS["green"],
                hover_bg="#274A31",
                hover_fg="#6EE771",
            )
        else:
            self.auto_btn.configure(text="Manual UID")
            set_button_colors(
                self.auto_btn,
                bg="#1C2A44",
                fg=COLORS["blue"],
                hover_bg="#26395C",
                hover_fg="#7CB3F0",
            )

        if self._sample_mode:
            self.sample_btn.configure(text="Sample: ON")
            set_button_colors(
                self.sample_btn,
                bg="#2E2045",
                fg="#C4B5FD",
                hover_bg="#3E2B5E",
                hover_fg="#E2D9FE",
            )
        else:
            self.sample_btn.configure(text="Sample UI")
            set_button_colors(
                self.sample_btn,
                bg=COLORS["surface_alt"],
                fg=COLORS["text_secondary"],
                hover_bg="#2B3447",
                hover_fg=COLORS["text_primary"],
            )

        if self.pin_var.get():
            self.pin_btn.configure(text="Pinned")
            set_button_colors(
                self.pin_btn,
                bg="#332B14",
                fg=COLORS["self_gold"],
                hover_bg="#473B1C",
                hover_fg="#FFE594",
            )
        else:
            self.pin_btn.configure(text="Pin on Top")
            set_button_colors(
                self.pin_btn,
                bg=COLORS["surface_alt"],
                fg=COLORS["text_secondary"],
                hover_bg="#2B3447",
                hover_fg=COLORS["text_primary"],
            )

        settings_open = self._settings_view is not None
        hovered = bool(getattr(self.settings_btn, "_cog_hovered", False))
        if settings_open:
            self.settings_btn.configure(
                image=self._cog_icons["active"],
                bg="#473B1C" if hovered else "#332B14",
                activebackground="#524420",
            )
        else:
            self.settings_btn.configure(
                image=self._cog_icons["hover"] if hovered else self._cog_icons["normal"],
                bg="#2B3447" if hovered else COLORS["surface_alt"],
                activebackground=COLORS["surface_hover"],
            )

    def _on_settings_btn_enter(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        self.settings_btn._cog_hovered = True  # type: ignore[attr-defined]
        if self._settings_view is not None:
            self.settings_btn.configure(image=self._cog_icons["active"], bg="#473B1C")
        else:
            self.settings_btn.configure(image=self._cog_icons["hover"], bg="#2B3447")

    def _on_settings_btn_leave(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        self.settings_btn._cog_hovered = False  # type: ignore[attr-defined]
        if self._settings_view is not None:
            self.settings_btn.configure(image=self._cog_icons["active"], bg="#332B14")
        else:
            self.settings_btn.configure(image=self._cog_icons["normal"], bg=COLORS["surface_alt"])

    def _set_default_header_icon(self) -> None:
        if APP_ICON_PNG.is_file():
            self._bind_label_icon(self.avatar_label, "local://app_icon.png", 36, 36)
        else:
            self._set_blank_label_icon(self.avatar_label, 36, 36)

    def _toggle_settings(self) -> None:
        if self._settings_view is not None:
            self._settings_view.save_and_close()
            return
        self._open_settings()

    def _open_settings(self, tab: Optional[str] = None) -> None:
        if self._settings_view is not None:
            if tab is not None:
                self._settings_view._select_tab(tab)
            return
        self._clear_tooltip()
        self.body_outer.pack_forget()
        self._settings_view = SettingsView(
            parent=self.root,
            config=self.config,
            icon_cache=self.icon_cache,
            on_live_preview=self._on_settings_live_preview,
            on_save=self._on_settings_save,
            on_cancel=self._on_settings_cancel,
            initial_tab=tab or self._last_settings_tab,
        )
        self._settings_view.pack(fill="both", expand=True)
        self._style_header_buttons()

    def _close_settings_view(self) -> None:
        if self._settings_view is not None:
            self._last_settings_tab = self._settings_view.active_tab
            self._settings_view.cleanup()
            self._settings_view.pack_forget()
            self._settings_view.destroy()
            self._settings_view = None
        if not self.body_outer.winfo_ismapped():
            self.body_outer.pack(fill="both", expand=True)
            self.root.update_idletasks()
        self._style_header_buttons()

    def _on_escape(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._settings_view is not None:
            self._settings_view.cancel_and_close()

    def _apply_runtime_settings(self, updated: AppConfig, redraw_lobby: bool = True) -> None:
        self.config.text_scale = updated.text_scale
        self.config.ban_weights = updated.ban_weights
        self.config.counter_matchups = updated.counter_matchups
        self._apply_text_scale()
        self._rendered_sig = None
        if redraw_lobby and self._settings_view is None:
            self._redraw_canvas(preserve_scroll=True)

    def _on_settings_live_preview(self, draft_cfg: AppConfig) -> None:
        self._apply_runtime_settings(draft_cfg, redraw_lobby=False)

    def _on_settings_save(self, saved_cfg: AppConfig) -> None:
        self._close_settings_view()
        self._apply_runtime_settings(saved_cfg, redraw_lobby=True)
        self.config_manager.save(self.config)

    def _on_settings_cancel(self, original_cfg: AppConfig) -> None:
        self._close_settings_view()
        self._apply_runtime_settings(original_cfg, redraw_lobby=True)

    def _toggle_auto_mode(self) -> None:
        new_auto = not self.mode_var.get()
        self.mode_var.set(new_auto)
        self.config.auto_detect = new_auto
        if new_auto:
            self.uid_entry.pack_forget()
            self.worker.set_mode(True, self.config.manual_uid)
        else:
            self.uid_entry.pack(side="left", padx=(0, 6), ipady=2, before=self.sample_btn)
            self.uid_entry.focus_set()
            uid_txt = self.uid_entry_var.get().strip()
            self.config.manual_uid = uid_txt or None
            self.worker.set_mode(False, self.config.manual_uid)
        self._style_header_buttons()
        self.config_manager.save(self.config)

    def _apply_manual_uid(self) -> None:
        uid_txt = self.uid_entry_var.get().strip()
        if uid_txt and uid_txt.isdigit():
            self.mode_var.set(False)
            self.config.auto_detect = False
            self.config.manual_uid = uid_txt
            self._style_header_buttons()
            self.config_manager.save(self.config)
            self.worker.set_mode(False, uid_txt)

    def _toggle_sample_mode(self) -> None:
        if self._settings_view is not None:
            self._settings_view.save_and_close()
        self._sample_mode = not self._sample_mode
        self._style_header_buttons()
        self._rendered_sig = None
        if self._sample_mode:
            self._apply_state(build_sample_state(), reset_scroll=True)
        else:
            restore = self._real_last_state or AppState(auto_detect=self.config.auto_detect)
            self._apply_state(restore, reset_scroll=True)

    def _toggle_pin(self) -> None:
        pinned = not self.pin_var.get()
        self.pin_var.set(pinned)
        self.config.always_on_top = pinned
        self.root.attributes("-topmost", pinned)
        self._style_header_buttons()
        self.config_manager.save(self.config)

    # ------------------------------------------------------------------
    # Queue & Event Handling
    # ------------------------------------------------------------------

    def _enqueue_state(self, state: AppState) -> None:
        self._state_queue.put(state)

    def _drain_queues(self) -> None:
        latest_state: Optional[AppState] = None
        while True:
            try:
                latest_state = self._state_queue.get_nowait()
            except queue.Empty:
                break

        if latest_state is not None:
            self._real_last_state = latest_state
            if not self._sample_mode:
                self._apply_state(latest_state)

        while True:
            try:
                upd = self._update_queue.get_nowait()
            except queue.Empty:
                break
            self._show_update_banner(upd)

        for _ in range(48):
            try:
                url, w, h, pil_img = self._icon_queue.get_nowait()
            except queue.Empty:
                break
            key = (url, w, h)
            self._inflight_icon_keys.discard(key)
            lbl_targets = self._pending_label_icons.pop(key, [])
            cvs_targets = self._pending_canvas_icons.pop(key, [])
            if pil_img is None:
                continue
            photo = ImageTk.PhotoImage(pil_img)
            self._photo_cache[key] = photo
            for lbl in lbl_targets:
                try:
                    if lbl.winfo_exists():
                        lbl.configure(image=photo)
                        lbl._photo_ref = photo  # type: ignore[attr-defined]
                except tk.TclError:
                    pass
            for item_id in cvs_targets:
                try:
                    self.canvas.itemconfigure(item_id, image=photo)
                except tk.TclError:
                    pass

        self.root.after(120, self._drain_queues)

    def _apply_state(self, state: AppState, reset_scroll: bool = False) -> None:
        prev_live_key = (
            (self._last_state.live_game.uid, self._last_state.live_game.start_time_seconds)
            if (self._last_state and self._last_state.live_game)
            else None
        )
        new_live_key = (
            (state.live_game.uid, state.live_game.start_time_seconds)
            if state.live_game
            else None
        )
        self._last_state = state

        # Update header identity
        if state.player is not None:
            self.player_name_lbl.configure(text=state.player.name)
            uid_extra = f"UID {state.player.uid}"
            if state.uid_source == "sample":
                uid_extra = "DEBUG SAMPLE"
            elif state.uid_source and state.auto_detect:
                uid_extra += " · auto"
            self.uid_lbl.configure(text=uid_extra)
            self._bind_label_icon(self.avatar_label, state.player.icon_url, 36, 36)
            dot_color = state.player.status.color if state.player.status is not None else COLORS["text_tertiary"]
        else:
            self.player_name_lbl.configure(text="Rivals Live")
            self.uid_lbl.configure(text=f"UID {state.uid}" if state.uid else "")
            self._set_default_header_icon()
            dot_color = COLORS["green"] if state.game_running else COLORS["text_tertiary"]

        self.status_dot.configure(fg=dot_color)
        self.status_text_lbl.configure(text=state.status_message)

        if state.last_updated:
            ts_str = datetime.fromtimestamp(state.last_updated).strftime("%I:%M:%S %p").lstrip("0")
            self.updated_lbl.configure(text=f"Updated {ts_str} · Ad-free")

        self._update_banner(state)

        if state.live_game is not None and len(state.live_game.teams) > 0:
            sig: Tuple[object, ...] = (
                "live",
                state.live_game.uid,
                state.live_game.start_time_seconds,
                state.live_game.fetched_at,
                state.live_is_stale,
                state.phase,
                state.recent_status,
                state.recent_loaded_count,
                state.recent_target_count,
                tuple(sorted((u, s.matches_considered, s.streak_label) for u, s in state.recent_by_uid.items())),
                tuple(
                    sorted(
                        (u, p.peak_rank_info.display_name if p.peak_rank_info else None, p.peak_season_label)
                        for u, p in state.profiles_by_uid.items()
                    )
                ),
                self.config.settings_signature(),
            )
        else:
            sig = ("empty", state.phase, state.uid, state.status_message, round(self.config.text_scale, 3))

        if sig != self._rendered_sig:
            if self._settings_view is not None:
                self._rendered_sig = None
            else:
                self._rendered_sig = sig
                match_changed = reset_scroll or (new_live_key != prev_live_key)
                self._redraw_canvas(preserve_scroll=not match_changed)

    def _start_update_check(self) -> None:
        check_for_update_async(
            on_result=self._update_queue.put,
            current_version=APP_VERSION,
        )

    def _show_update_banner(self, info: UpdateInfo) -> None:
        if self._update_dismissed or not info.update_available:
            return
        self._available_update = info
        self.update_lbl.configure(
            text=f"Update available: {info.latest_tag}  (installed v{info.current_version})"
        )
        self.update_download_btn.configure(text=f"Download {info.latest_tag}")
        if not self.update_frame.winfo_ismapped():
            self.update_frame.pack(fill="x", after=self.header_divider)

    def _open_update_release(self) -> None:
        if self._available_update is not None:
            webbrowser.open(self._available_update.release_url)

    def _dismiss_update_banner(self) -> None:
        self._update_dismissed = True
        if self.update_frame.winfo_ismapped():
            self.update_frame.pack_forget()

    def _update_banner(self, state: AppState) -> None:
        anchor_widget = self.update_frame if self.update_frame.winfo_ismapped() else self.header_divider
        if state.banner_kind == "turnstile" and state.banner_message:
            self.banner_frame.configure(bg=COLORS["amber_bg"])
            self.banner_lbl.configure(bg=COLORS["amber_bg"], fg=COLORS["amber_fg"], text=state.banner_message)
            self.banner_action_btn.pack(side="right", padx=(8, 0))
            if not self.banner_frame.winfo_ismapped():
                self.banner_frame.pack(fill="x", after=anchor_widget)
        elif state.banner_kind in ("warning", "error") and state.banner_message:
            bg = COLORS["error_bg"] if state.banner_kind == "error" else COLORS["amber_bg"]
            fg = COLORS["error_fg"] if state.banner_kind == "error" else COLORS["amber_fg"]
            self.banner_frame.configure(bg=bg)
            self.banner_lbl.configure(bg=bg, fg=fg, text=state.banner_message)
            self.banner_action_btn.pack_forget()
            if not self.banner_frame.winfo_ismapped():
                self.banner_frame.pack(fill="x", after=anchor_widget)
        else:
            self.banner_action_btn.pack_forget()
            if self.banner_frame.winfo_ismapped():
                self.banner_frame.pack_forget()

    # ------------------------------------------------------------------
    # Single-HWND Canvas Rendering (Zero Child HWNDs = Zero Scroll Tearing)
    # ------------------------------------------------------------------

    def _redraw_canvas(self, preserve_scroll: bool = True) -> None:
        state = self._last_state
        if state is None:
            return

        prev_top_y = self._current_scroll_y() if preserve_scroll else 0
        self._clear_tooltip()
        self._pending_canvas_icons.clear()
        self.canvas.delete("all")

        cw = self.canvas.winfo_width()
        if cw < 200:
            cw = max(780, self.root.winfo_width() - 14)
        self._last_canvas_width = cw

        pad_x = 12
        card_w = max(760, cw - 2 * pad_x)
        x0 = pad_x
        y = 10

        if state.live_game is not None and len(state.live_game.teams) > 0:
            y = self._draw_live_game(state, x0, y, card_w)
        else:
            y = self._draw_empty_state(state, x0, y, card_w)

        total_h = max(y + 14, self.canvas.winfo_height())
        self._scroll_total_h = total_h
        self.canvas.configure(scrollregion=(0, 0, cw, total_h))

        if preserve_scroll and prev_top_y > 0:
            self._scroll_to_y(prev_top_y)
        else:
            self.canvas.yview_moveto(0.0)
        self._sync_scrollbar()

    def _draw_empty_state(self, state: AppState, x0: int, y: int, w: int) -> int:
        y += 20
        box_h = max(148, self._sy(158))
        self.canvas.create_rectangle(
            x0, y, x0 + w, y + box_h,
            fill=COLORS["surface"], outline=COLORS["border"], width=1,
        )

        title_map = {
            "waiting_for_game": "Waiting for Marvel Rivals",
            "no_uid": "Detecting Active Account",
            "idle": "Not Currently In a Match",
            "in_queue": "In Queue — Standing By",
            "match_loading": "New Match Detected — Loading Lobby",
            "unsupported_mode": state.status_message,
        }
        title = title_map.get(state.phase, "Standing By")
        subtitle = state.status_message
        if state.phase == "waiting_for_game" and state.uid:
            subtitle = f"Launch Marvel Rivals to start auto-tracking (last detected UID: {state.uid})."
        elif state.phase in ("idle", "in_queue"):
            subtitle = "Leave this window open on your second monitor — the live lobby will appear automatically when your match begins."

        cx = x0 + w // 2
        self.canvas.create_text(
            cx, y + int(box_h * 0.28),
            text=title, fill=COLORS["text_primary"], font=self._fonts["h1"], anchor="center",
        )
        self.canvas.create_text(
            cx, y + int(box_h * 0.56),
            text=subtitle, fill=COLORS["text_secondary"], font=self._fonts["body"],
            anchor="center", width=min(620, w - 48), justify="center",
        )
        self.canvas.create_text(
            cx, y + int(box_h * 0.82),
            text="Tip: Click 'Sample UI' in the top bar anytime to preview a full 6v6 lobby & ban analysis.",
            fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="center",
        )
        return y + box_h

    def _draw_live_game(self, state: AppState, x0: int, y: int, w: int) -> int:
        assert state.live_game is not None
        live = state.live_game
        analysis: BanAnalysis = analyze_bans(
            live,
            state.recent_by_uid,
            state.profiles_by_uid,
            max_primary_bans=2,
            max_backup_bans=2,
            max_counter_bans=4,
            ban_weights=self.config.ban_weights,
            counter_matchups=self.config.effective_counter_matchups(),
        )

        # Optional stale/previous match pill
        if state.live_is_stale:
            pill_h = max(26, self._sy(28))
            self.canvas.create_rectangle(
                x0, y, x0 + w, y + pill_h,
                fill=COLORS["surface_alt"], outline=COLORS["border"], width=1,
            )
            note = (
                f"Previous Match  ·  {state.status_message}"
                if state.phase == "match_loading"
                else f"Last Match  ·  {state.status_message}"
            )
            fg = COLORS["blue"] if state.phase in ("in_queue", "match_loading") else COLORS["text_secondary"]
            self.canvas.create_text(
                x0 + 12, y + pill_h // 2, text=note, fill=fg, font=self._fonts["body_b"], anchor="w",
            )
            y += pill_h + 8

        # ------------------------------------------------------------------
        # DEFAULT VIEW TOP: 1) Compact Top 4 Bans + Counter Picks (Icon + Score)
        # ------------------------------------------------------------------
        y = self._draw_compact_top_bans(state, analysis, x0, y, w)
        y += 8

        # ------------------------------------------------------------------
        # DEFAULT VIEW MAIN: 2) Your Team vs Enemy Team Roster Tables
        # ------------------------------------------------------------------
        for idx, team in enumerate(live.teams):
            y = self._draw_team_table(state, team, current_uid=live.uid, is_first=(idx == 0), x0=x0, y=y, w=w)
            y += 8

        if live.has_hidden_players and not state.live_is_stale:
            self.canvas.create_text(
                x0 + 2, y + 4,
                text="Some players have hidden names — will auto-refresh once reveal timer passes.",
                fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="w",
            )
            y += max(16, self._sy(16))

        # ------------------------------------------------------------------
        # SCROLL DOWN: 3) Detailed Ban Decisions, Counter Picks & Head-to-Head
        # ------------------------------------------------------------------
        y += 6
        self._details_y = max(0, y - 6)
        self._counters_y = self._details_y
        y = self._draw_ban_details_section(state, analysis, x0, y, w)
        return y

    def _draw_compact_top_bans(
        self,
        state: AppState,
        analysis: BanAnalysis,
        x0: int,
        y: int,
        w: int,
    ) -> int:
        has_counters = len(analysis.counter_bans) > 0
        row1_h = max(46, self._sy(48))
        row2_h = max(40, self._sy(42)) if has_counters else 0
        bar_h = 2 + row1_h + (1 + row2_h if has_counters else 0)

        self.canvas.create_rectangle(
            x0, y, x0 + w, y + bar_h,
            fill=COLORS["surface"], outline=COLORS["border"], width=1,
        )
        # Tactical orange top accent
        self.canvas.create_rectangle(x0 + 1, y + 1, x0 + w - 1, y + 3, fill=COLORS["orange"], outline="")

        # Row 1: TOP 4 BANS (just icon and score)
        r1_top = y + 2
        self.canvas.create_text(
            x0 + 12, r1_top + int(row1_h * 0.34), text="TOP 4 BANS",
            fill=COLORS["text_primary"], font=self._fonts["body_b"], anchor="w",
        )
        if analysis.head_to_heads:
            avoided = sum(1 for h in analysis.head_to_heads if h.verdict == "avoid")
            sub = f"{len(analysis.head_to_heads)} H2H ({avoided} avoided)" if avoided else f"{len(analysis.head_to_heads)} H2H adjusted"
            sub_fg = COLORS["amber_fg"]
        elif state.recent_status == "loading":
            sub = f"Recent {state.recent_loaded_count}/{state.recent_target_count}…"
            sub_fg = COLORS["blue"]
        elif analysis.has_recent_data:
            sub = "Season + Recent"
            sub_fg = COLORS["green"]
        else:
            sub = "Season stats"
            sub_fg = COLORS["text_tertiary"]

        self.canvas.create_text(
            x0 + 12, r1_top + int(row1_h * 0.70), text=sub,
            fill=sub_fg, font=self._fonts["tiny_b"], anchor="w",
        )

        # Right "Details ↓" button
        btn_w = max(82, self._fonts["small_b"].measure("Details ↓") + 20, self._fonts["tiny_b"].measure("Counters ↓") + 20)
        btn_h = max(24, self._sy(24))
        bx0 = x0 + w - btn_w - 10
        by0 = r1_top + (row1_h - btn_h) // 2
        btn_tag = "jump_details"
        btn_bg = self.canvas.create_rectangle(
            bx0, by0, bx0 + btn_w, by0 + btn_h,
            fill=COLORS["surface_alt"], outline=COLORS["border"], width=1, tags=(btn_tag,),
        )
        btn_txt = self.canvas.create_text(
            bx0 + btn_w // 2, by0 + btn_h // 2,
            text="Details ↓", fill=COLORS["text_secondary"], font=self._fonts["small_b"],
            anchor="center", tags=(btn_tag,),
        )
        self.canvas.tag_bind(btn_tag, "<Button-1>", lambda _e: self._scroll_to_y(self._details_y))
        self.canvas.tag_bind(btn_tag, "<Enter>", lambda _e, r=btn_bg, t=btn_txt: (
            self.canvas.itemconfigure(r, fill="#2B3447", outline="#475569"),
            self.canvas.itemconfigure(t, fill=COLORS["text_primary"]),
            self.canvas.configure(cursor="hand2"),
        ))
        self.canvas.tag_bind(btn_tag, "<Leave>", lambda _e, r=btn_bg, t=btn_txt: (
            self.canvas.itemconfigure(r, fill=COLORS["surface_alt"], outline=COLORS["border"]),
            self.canvas.itemconfigure(t, fill=COLORS["text_secondary"]),
            self.canvas.configure(cursor=""),
        ))

        top_four: List[BanRecommendation] = (list(analysis.primary_bans) + list(analysis.backup_bans))[:4]
        left_col_w = max(
            148,
            self._fonts["body_b"].measure("TOP 4 BANS") + 24,
            self._fonts["tiny_b"].measure(sub) + 24,
            self._fonts["small_b"].measure("COUNTER PICKS") + 24,
        )
        area_x0 = x0 + left_col_w
        area_x1 = bx0 - 12
        area_w = max(240, area_x1 - area_x0)
        gap = 10
        tile_w = min(142, max(88, (area_w - 3 * gap) // 4))

        if not top_four:
            self.canvas.create_text(
                area_x0 + 8, r1_top + row1_h // 2,
                text="Not enough enemy hero data yet for ban recommendations",
                fill=COLORS["text_tertiary"], font=self._fonts["body"], anchor="w",
            )
        else:
            tile_h = max(34, row1_h - 12)
            total_tiles_w = len(top_four) * tile_w + max(0, len(top_four) - 1) * gap
            start_x = area_x0 + max(0, (area_w - total_tiles_w) // 2)
            ty0 = r1_top + (row1_h - tile_h) // 2

            for idx, rec in enumerate(top_four):
                tx0 = start_x + idx * (tile_w + gap)
                is_primary = idx < 2
                is_contested = rec.head_to_head is not None and rec.head_to_head.verdict == "contested"
                is_flex = rec.head_to_head is not None and rec.head_to_head.verdict == "ban_ally_flex"

                if is_contested:
                    t_bg, t_border, score_fg, rank_fg = COLORS["contested_bg"], COLORS["contested_border"], COLORS["amber_fg"], COLORS["amber_fg"]
                elif is_primary:
                    t_bg, t_border, score_fg, rank_fg = COLORS["ban_bg"], COLORS["ban_border"], COLORS["red"], COLORS["error_fg"]
                elif is_flex:
                    t_bg, t_border, score_fg, rank_fg = COLORS["counter_bg"], COLORS["counter_border"], COLORS["blue"], COLORS["blue"]
                else:
                    t_bg, t_border, score_fg, rank_fg = COLORS["surface_alt"], COLORS["border"], COLORS["text_primary"], COLORS["text_tertiary"]

                tag = f"ban_tile_{idx}"
                rect_id = self.canvas.create_rectangle(
                    tx0, ty0, tx0 + tile_w, ty0 + tile_h,
                    fill=t_bg, outline=t_border, width=1, tags=(tag,),
                )
                rank_lbl = f"#{rec.final_rank}"
                self.canvas.create_text(
                    tx0 + 7, ty0 + tile_h // 2,
                    text=rank_lbl, fill=rank_fg, font=self._fonts["tiny_b"], anchor="w", tags=(tag,),
                )
                icon_x = tx0 + max(25, 11 + self._fonts["tiny_b"].measure(rank_lbl))
                self._draw_canvas_icon(icon_x, ty0 + (tile_h - 28) // 2, rec.icon_url, 28, 28, tags=(tag,))

                score_val = round(rec.adjusted_score)
                self.canvas.create_text(
                    tx0 + tile_w - 8, ty0 + tile_h // 2,
                    text=str(score_val), fill=score_fg, font=self._fonts["score"], anchor="e", tags=(tag,),
                )

                tip_txt = f"#{rec.final_rank} {rec.hero_name} · {rec.primary_enemy.member.name} · Score {score_val}"
                if rec.teamup_synergies:
                    top_tu = rec.teamup_synergies[0]
                    tip_txt += f" · Team-Up +{round(rec.teamup_bonus)} ({top_tu.ability_name})"
                tip_txt += " (click for details)"
                self.canvas.tag_bind(tag, "<Button-1>", lambda _e: self._scroll_to_y(self._details_y))
                self.canvas.tag_bind(
                    tag,
                    "<Enter>",
                    lambda _e, r=rect_id, cx=tx0 + tile_w // 2, by=ty0 + tile_h + 4, txt=tip_txt: (
                        self.canvas.itemconfigure(r, outline=COLORS["orange"]),
                        self.canvas.configure(cursor="hand2"),
                        self._show_tooltip(cx, by, txt),
                    ),
                )
                self.canvas.tag_bind(
                    tag,
                    "<Leave>",
                    lambda _e, r=rect_id, orig=t_border: (
                        self.canvas.itemconfigure(r, outline=orig),
                        self.canvas.configure(cursor=""),
                        self._clear_tooltip(),
                    ),
                )

        # Row 2: COUNTER PICKS alternative ban line (just icon + score, clickable to Counter Picks details)
        if has_counters:
            div_y = r1_top + row1_h
            self.canvas.create_line(x0 + 10, div_y, x0 + w - 10, div_y, fill=COLORS["border"])
            r2_top = div_y + 1

            self.canvas.create_text(
                x0 + 12, r2_top + int(row2_h * 0.34), text="COUNTER PICKS",
                fill=COLORS["counter_accent"], font=self._fonts["small_b"], anchor="w",
            )
            self.canvas.create_text(
                x0 + 12, r2_top + int(row2_h * 0.72), text="Alt ban line",
                fill=COLORS["text_tertiary"], font=self._fonts["tiny"], anchor="w",
            )

            counters = list(analysis.counter_bans)[:4]
            c_tile_h = max(30, row2_h - 10)
            total_c_w = len(counters) * tile_w + max(0, len(counters) - 1) * gap
            c_start_x = area_x0 + max(0, (area_w - total_c_w) // 2)
            cty0 = r2_top + (row2_h - c_tile_h) // 2

            for c_idx, cban in enumerate(counters):
                tx0 = c_start_x + c_idx * (tile_w + gap)
                ctag = f"counter_tile_{c_idx}"
                c_rect = self.canvas.create_rectangle(
                    tx0, cty0, tx0 + tile_w, cty0 + c_tile_h,
                    fill=COLORS["counter_bg"], outline=COLORS["counter_border"], width=1, tags=(ctag,),
                )
                c_lbl = f"C{c_idx + 1}"
                self.canvas.create_text(
                    tx0 + 7, cty0 + c_tile_h // 2,
                    text=c_lbl, fill=COLORS["counter_accent"], font=self._fonts["tiny_b"], anchor="w", tags=(ctag,),
                )
                c_icon_x = tx0 + max(25, 11 + self._fonts["tiny_b"].measure(c_lbl))
                self._draw_canvas_icon(c_icon_x, cty0 + (c_tile_h - 26) // 2, cban.icon_url, 26, 26, tags=(ctag,))
                c_score = round(cban.score)
                self.canvas.create_text(
                    tx0 + tile_w - 8, cty0 + c_tile_h // 2,
                    text=str(c_score), fill=COLORS["counter_accent"], font=self._fonts["h2"], anchor="e", tags=(ctag,),
                )

                ctip = f"Counter Pick: {cban.hero_name} ({c_score}) · {cban.reason}"
                self.canvas.tag_bind(ctag, "<Button-1>", lambda _e: self._scroll_to_y(self._counters_y))
                self.canvas.tag_bind(
                    ctag,
                    "<Enter>",
                    lambda _e, r=c_rect, cx=tx0 + tile_w // 2, by=cty0 + c_tile_h + 4, txt=ctip: (
                        self.canvas.itemconfigure(r, outline=COLORS["counter_accent"]),
                        self.canvas.configure(cursor="hand2"),
                        self._show_tooltip(cx, by, txt),
                    ),
                )
                self.canvas.tag_bind(
                    ctag,
                    "<Leave>",
                    lambda _e, r=c_rect: (
                        self.canvas.itemconfigure(r, outline=COLORS["counter_border"]),
                        self.canvas.configure(cursor=""),
                        self._clear_tooltip(),
                    ),
                )

            # Right-side subtle Counter jump pill
            cbtn_tag = "jump_counters"
            cbtn_h = max(22, self._sy(22))
            cby0 = r2_top + (row2_h - cbtn_h) // 2
            cbtn_rect = self.canvas.create_rectangle(
                bx0, cby0, bx0 + btn_w, cby0 + cbtn_h,
                fill=COLORS["counter_bg"], outline=COLORS["counter_border"], width=1, tags=(cbtn_tag,),
            )
            cbtn_txt = self.canvas.create_text(
                bx0 + btn_w // 2, cby0 + cbtn_h // 2,
                text="Counters ↓", fill=COLORS["counter_accent"], font=self._fonts["tiny_b"],
                anchor="center", tags=(cbtn_tag,),
            )
            self.canvas.tag_bind(cbtn_tag, "<Button-1>", lambda _e: self._scroll_to_y(self._counters_y))
            self.canvas.tag_bind(cbtn_tag, "<Enter>", lambda _e, r=cbtn_rect, t=cbtn_txt: (
                self.canvas.itemconfigure(r, fill="#1E3D5A", outline=COLORS["counter_accent"]),
                self.canvas.itemconfigure(t, fill="#7DD3FC"),
                self.canvas.configure(cursor="hand2"),
            ))
            self.canvas.tag_bind(cbtn_tag, "<Leave>", lambda _e, r=cbtn_rect, t=cbtn_txt: (
                self.canvas.itemconfigure(r, fill=COLORS["counter_bg"], outline=COLORS["counter_border"]),
                self.canvas.itemconfigure(t, fill=COLORS["counter_accent"]),
                self.canvas.configure(cursor=""),
            ))

        return y + bar_h

    def _draw_team_table(
        self,
        state: AppState,
        team: LiveTeam,
        current_uid: str,
        is_first: bool,
        x0: int,
        y: int,
        w: int,
    ) -> int:
        accent = COLORS["team1_accent"] if is_first else COLORS["team2_accent"]
        hdr_h = max(26, self._sy(28))
        two_line_min = self._fonts["small_b"].metrics("linespace") + self._fonts["tiny"].metrics("linespace") + 10
        row_h = max(33, self._sy(35), two_line_min)
        total_h = 2 + hdr_h + 1 + max(1, len(team.members)) * row_h

        # Outer card background + border
        self.canvas.create_rectangle(
            x0, y, x0 + w, y + total_h,
            fill=COLORS["surface"], outline=COLORS["border"], width=1,
        )
        # Top team accent strip
        self.canvas.create_rectangle(x0 + 1, y + 1, x0 + w - 1, y + 3, fill=accent, outline="")

        # Column x-coordinates (responsive to width)
        c_player = x0 + 10
        c_rank = x0 + int(w * 0.235)
        c_peak = x0 + int(w * 0.380)
        c_wr = x0 + int(w * 0.560)      # centered
        c_streak = x0 + int(w * 0.655)  # centered
        c_heroes = x0 + int(w * 0.705)

        rank_col_w = c_peak - c_rank
        peak_col_w = (c_wr - 44) - c_peak
        player_max_px = max(90, c_rank - c_player - 58)

        # Header band
        hy = y + 3
        self.canvas.create_rectangle(x0 + 1, hy, x0 + w - 1, hy + hdr_h, fill=COLORS["header"], outline="")
        hcy = hy + hdr_h // 2

        self.canvas.create_text(
            c_player, hcy, text=team.label,
            fill=COLORS["text_primary"], font=self._fonts["h3"], anchor="w",
        )
        if team.average_rs_int is not None:
            lbl_w = self._fonts["h3"].measure(team.label)
            avg_x = c_player + lbl_w + 8
            avg_txt = f"Avg {team.average_rs_int}"
            diff_txt = ""
            diff_col = COLORS["text_secondary"]
            if team.average_rs_diff is not None and team.average_rs_diff != 0:
                sign = "+" if team.average_rs_diff > 0 else ""
                diff_col = COLORS["green"] if team.average_rs_diff > 0 else COLORS["red"]
                diff_txt = f"({sign}{team.average_rs_diff})"
            full_avg_w = self._fonts["small_b"].measure(avg_txt) + (
                4 + self._fonts["small_b"].measure(diff_txt) if diff_txt else 0
            )
            if avg_x + full_avg_w > c_rank - 8:
                avg_txt = str(team.average_rs_int)
                full_avg_w = self._fonts["small_b"].measure(avg_txt) + (
                    4 + self._fonts["small_b"].measure(diff_txt) if diff_txt else 0
                )
            if avg_x + self._fonts["small_b"].measure(avg_txt) <= c_rank - 6:
                self.canvas.create_text(
                    avg_x, hcy, text=avg_txt,
                    fill=COLORS["text_secondary"], font=self._fonts["small_b"], anchor="w",
                )
                if diff_txt and (avg_x + full_avg_w <= c_rank - 6):
                    diff_x = avg_x + self._fonts["small_b"].measure(avg_txt) + 4
                    self.canvas.create_text(
                        diff_x, hcy, text=diff_txt,
                        fill=diff_col, font=self._fonts["small_b"], anchor="w",
                    )

        self.canvas.create_text(c_rank, hcy, text="Current Rank", fill=COLORS["text_secondary"], font=self._fonts["small_b"], anchor="w")
        self.canvas.create_text(c_peak, hcy, text="Peak (All)", fill=COLORS["text_secondary"], font=self._fonts["small_b"], anchor="w")
        self.canvas.create_text(c_wr, hcy, text="Comp WR", fill=COLORS["text_secondary"], font=self._fonts["small_b"], anchor="center")
        self.canvas.create_text(c_streak, hcy, text="Streak", fill=COLORS["text_secondary"], font=self._fonts["small_b"], anchor="center")
        self.canvas.create_text(c_heroes, hcy, text="Top Heroes", fill=COLORS["text_secondary"], font=self._fonts["small_b"], anchor="w")

        # Divider below header
        div_y = hy + hdr_h
        self.canvas.create_line(x0 + 1, div_y, x0 + w - 1, div_y, fill=COLORS["border"])

        ry = div_y + 1
        top_line_off = int(round(row_h * 0.32))
        bot_line_off = int(round(row_h * 0.72))
        for r_idx, member in enumerate(team.members):
            row_bg = COLORS["surface"] if r_idx % 2 == 0 else COLORS["surface_alt"]
            self.canvas.create_rectangle(x0 + 1, ry, x0 + w - 1, ry + row_h, fill=row_bg, outline="")
            cy = ry + row_h // 2

            extras = state.profiles_by_uid.get(member.uid) if member.uid else None
            recent = state.recent_by_uid.get(member.uid) if member.uid else None
            is_self = member.uid is not None and member.uid == current_uid

            # Col 1: Role bar + Avatar + Name + Badges
            role_col = ROLE_BAR_COLORS.get(member.primary_role, COLORS["text_tertiary"])
            self.canvas.create_rectangle(c_player, ry + 5, c_player + 3, ry + row_h - 5, fill=role_col, outline="")
            self._draw_canvas_icon(c_player + 8, ry + (row_h - 24) // 2, member.icon_url, 24, 24)

            name_x = c_player + 38
            name_fg = COLORS["self_gold"] if is_self else (
                COLORS["text_tertiary"] if member.uid is None else COLORS["text_primary"]
            )
            name_font = self._fonts["body_b"] if is_self else self._fonts["body"]
            disp_name = self._truncate_text(member.name, name_font, player_max_px)
            self.canvas.create_text(name_x, cy, text=disp_name, fill=name_fg, font=name_font, anchor="w")

            badge_x = name_x + name_font.measure(disp_name) + 5
            if member.party_color:
                self.canvas.create_oval(
                    badge_x, cy - 3, badge_x + 7, cy + 4,
                    fill=member.party_color, outline="",
                )
                badge_x += 11
            if member.is_ai:
                bw = self._draw_badge(badge_x, cy, "BOT", COLORS["border"], COLORS["text_secondary"])
                badge_x += bw + 4
            if member.is_wintrader:
                self._draw_badge(badge_x, cy, "WT", COLORS["error_bg"], COLORS["error_fg"])

            # Col 2: Current Rank
            if member.rank_info is not None:
                self._draw_canvas_icon(c_rank, ry + (row_h - 22) // 2, member.rank_info.icon_url, 22, 22)
                r_txt_x = c_rank + 27
                r_name = _compact_rank_name(member.rank_info, allow_full=(rank_col_w >= 112))
                r_name = self._truncate_text(r_name, self._fonts["small_b"], max(40, rank_col_w - 30))
                self.canvas.create_text(
                    r_txt_x, ry + top_line_off, text=r_name,
                    fill=COLORS["text_primary"], font=self._fonts["small_b"], anchor="w",
                )
                self.canvas.create_text(
                    r_txt_x, ry + bot_line_off, text=member.rank_info.score_label,
                    fill=COLORS["text_secondary"], font=self._fonts["tiny"], anchor="w",
                )
            else:
                self.canvas.create_text(
                    c_rank, cy, text="Unranked",
                    fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="w",
                )

            # Col 3: Peak Rank (All Seasons)
            peak_info, peak_season = _resolve_peak_rank(member, extras)
            if peak_info is not None:
                self._draw_canvas_icon(c_peak, ry + (row_h - 22) // 2, peak_info.icon_url, 22, 22)
                p_txt_x = c_peak + 27
                p_name = _compact_rank_name(peak_info, allow_full=(peak_col_w >= 96))
                p_name = self._truncate_text(p_name, self._fonts["small_b"], max(40, peak_col_w - 28))
                self.canvas.create_text(
                    p_txt_x, ry + top_line_off, text=p_name,
                    fill=COLORS["self_gold"] if peak_info.level >= 22 else COLORS["text_primary"],
                    font=self._fonts["small_b"], anchor="w",
                )
                p_sub = peak_season or "Peak"
                if peak_info.level >= 22 and peak_info.score_label != "0 RS":
                    p_sub = f"{p_sub} · {peak_info.score_label}" if peak_season else peak_info.score_label
                p_sub = self._truncate_text(p_sub, self._fonts["tiny"], max(40, peak_col_w - 28))
                self.canvas.create_text(
                    p_txt_x, ry + bot_line_off, text=p_sub,
                    fill=COLORS["text_secondary"], font=self._fonts["tiny"], anchor="w",
                )
            else:
                peak_fallback = "…" if (member.uid and not member.is_ai and state.recent_status == "loading") else "-"
                self.canvas.create_text(
                    c_peak + 10, cy, text=peak_fallback,
                    fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="w",
                )

            # Col 4: Seasonal Competitive Winrate
            cw_w, cw_l, wr = _resolve_comp_record(member, extras)
            if wr is not None:
                wr_col = COLORS["green"] if wr >= 50 else COLORS["red"]
                self.canvas.create_text(
                    c_wr, ry + top_line_off, text=f"{wr}%",
                    fill=wr_col, font=self._fonts["body_b"], anchor="center",
                )
                self.canvas.create_text(
                    c_wr, ry + bot_line_off, text=f"{cw_w}W-{cw_l}L",
                    fill=COLORS["text_secondary"], font=self._fonts["tiny"], anchor="center",
                )
            else:
                self.canvas.create_text(
                    c_wr, cy, text="-",
                    fill=COLORS["text_tertiary"], font=self._fonts["body"], anchor="center",
                )

            # Col 5: Current Win or Loss Streak
            streak_lbl = recent.streak_label if recent is not None else None
            if streak_lbl is not None and recent is not None:
                if recent.streak_type == "W":
                    s_bg = "#173320" if recent.streak_count >= 3 else "#16261C"
                    s_fg = COLORS["green"]
                    s_bd = "#265936" if recent.streak_count >= 3 else "#203D2A"
                else:
                    s_bg = "#36191E" if recent.streak_count >= 3 else "#29171B"
                    s_fg = COLORS["red"]
                    s_bd = "#632B34" if recent.streak_count >= 3 else "#452329"
                pw = max(34, self._fonts["small_b"].measure(streak_lbl) + 12)
                ph = max(18, self._fonts["small_b"].metrics("linespace") + 6)
                self.canvas.create_rectangle(
                    c_streak - pw // 2, cy - ph // 2, c_streak + pw // 2, cy + ph // 2,
                    fill=s_bg, outline=s_bd, width=1,
                )
                self.canvas.create_text(
                    c_streak, cy, text=streak_lbl,
                    fill=s_fg, font=self._fonts["small_b"], anchor="center",
                )
            else:
                s_fallback = "…" if (member.uid and not member.is_ai and state.recent_status == "loading") else "-"
                self.canvas.create_text(
                    c_streak, cy, text=s_fallback,
                    fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="center",
                )

            # Col 6: Top Heroes (up to 4 inline)
            if member.top_heroes:
                hx = c_heroes
                hero_area_end = x0 + w - 8
                stat_sample_w = self._fonts["tiny_b"].measure("100%")
                min_slot = max(54, 28 + stat_sample_w + 6)
                slot_step = max(min_slot, (hero_area_end - c_heroes) // 4)
                for hero in member.top_heroes[:4]:
                    if hx + min_slot - 4 > hero_area_end:
                        break
                    self._draw_canvas_icon(hx, ry + (row_h - 24) // 2, hero.icon_url, 24, 24)
                    if hero.winrate is not None:
                        stat_fg = COLORS["green"] if hero.winrate >= 50 else COLORS["red"]
                        stat_txt = f"{hero.winrate}%"
                    elif hero.proficiency_level is not None:
                        stat_fg = proficiency_color(hero.proficiency_level)
                        stat_txt = f"Lv{hero.proficiency_level}"
                    else:
                        stat_fg = COLORS["text_secondary"]
                        stat_txt = hero.stat_text
                    self.canvas.create_text(
                        hx + 27, cy, text=stat_txt,
                        fill=stat_fg, font=self._fonts["tiny_b"], anchor="w",
                    )
                    hx += slot_step
            else:
                self.canvas.create_text(
                    c_heroes, cy, text="-",
                    fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="w",
                )

            ry += row_h

        return y + total_h

    def _draw_ban_details_section(
        self,
        state: AppState,
        analysis: BanAnalysis,
        x0: int,
        y: int,
        w: int,
    ) -> int:
        # First compute body items height cleanly by drawing onto canvas inside a card frame
        card_top = y
        hdr_h = max(32, self._sy(34))
        # Placeholder outer rect (we update its bottom coordinate after laying out body)
        outer_rect = self.canvas.create_rectangle(
            x0, card_top, x0 + w, card_top + 100,
            fill=COLORS["surface"], outline=COLORS["border"], width=1,
        )
        self.canvas.create_rectangle(x0 + 1, card_top + 1, x0 + w - 1, card_top + 3, fill=COLORS["orange"], outline="")

        hy = card_top + 3
        self.canvas.create_rectangle(x0 + 1, hy, x0 + w - 1, hy + hdr_h, fill=COLORS["header"], outline="")
        hcy = hy + hdr_h // 2

        title_txt = "Ban Decision Details"
        self.canvas.create_text(
            x0 + 12, hcy, text=title_txt,
            fill=COLORS["text_primary"], font=self._fonts["h3"], anchor="w",
        )
        if analysis.head_to_heads:
            avoided_count = sum(1 for h in analysis.head_to_heads if h.verdict == "avoid")
            c_txt = f"· {len(analysis.head_to_heads)} Head-to-Head"
            if avoided_count > 0:
                c_txt += f" ({avoided_count} avoided)"
            tx = x0 + 12 + self._fonts["h3"].measure(title_txt) + 8
            self.canvas.create_text(tx, hcy, text=c_txt, fill=COLORS["amber_fg"], font=self._fonts["small_b"], anchor="w")

        # Right status + Back to Top button
        top_btn_w = max(64, self._fonts["tiny_b"].measure("Top ↑") + 20)
        top_btn_h = max(22, self._sy(22))
        tbx0 = x0 + w - top_btn_w - 10
        tby0 = hcy - top_btn_h // 2
        top_tag = "jump_top"
        tb_rect = self.canvas.create_rectangle(
            tbx0, tby0, tbx0 + top_btn_w, tby0 + top_btn_h,
            fill=COLORS["surface_alt"], outline=COLORS["border"], width=1, tags=(top_tag,),
        )
        tb_txt = self.canvas.create_text(
            tbx0 + top_btn_w // 2, hcy, text="Top ↑",
            fill=COLORS["text_secondary"], font=self._fonts["tiny_b"], anchor="center", tags=(top_tag,),
        )
        self.canvas.tag_bind(top_tag, "<Button-1>", lambda _e: self._scroll_to_y(0))
        self.canvas.tag_bind(top_tag, "<Enter>", lambda _e, r=tb_rect, t=tb_txt: (
            self.canvas.itemconfigure(r, fill="#2B3447", outline="#475569"),
            self.canvas.itemconfigure(t, fill=COLORS["text_primary"]),
            self.canvas.configure(cursor="hand2"),
        ))
        self.canvas.tag_bind(top_tag, "<Leave>", lambda _e, r=tb_rect, t=tb_txt: (
            self.canvas.itemconfigure(r, fill=COLORS["surface_alt"], outline=COLORS["border"]),
            self.canvas.itemconfigure(t, fill=COLORS["text_secondary"]),
            self.canvas.configure(cursor=""),
        ))

        if state.recent_status == "loading" and state.recent_target_count > 0:
            src_txt = f"Season + Recent ({state.recent_loaded_count}/{state.recent_target_count} loading…)"
            src_fg = COLORS["blue"]
        elif state.recent_status == "paused":
            src_txt = (
                f"Season + Recent ({analysis.players_with_recent}/{analysis.total_tracked_players} · paused)"
                if analysis.has_recent_data
                else "Season stats (recent paused)"
            )
            src_fg = COLORS["text_tertiary"]
        elif analysis.has_recent_data:
            src_txt = f"Season + Recent ({analysis.players_with_recent}/{analysis.total_tracked_players})"
            src_fg = COLORS["green"]
        else:
            src_txt = "Current Season stats"
            src_fg = COLORS["text_secondary"]

        self.canvas.create_text(
            tbx0 - 10, hcy, text=src_txt,
            fill=src_fg, font=self._fonts["small"], anchor="e",
        )

        div_y = hy + hdr_h
        self.canvas.create_line(x0 + 1, div_y, x0 + w - 1, div_y, fill=COLORS["border"])

        cur_y = div_y + 12
        inner_x = x0 + 12
        inner_w = w - 24
        subhdr_step = max(22, self._sy(22))

        if not analysis.has_recommendations:
            self.canvas.create_text(
                inner_x, cur_y + 8,
                text="Not enough enemy hero history yet to explain ban recommendations.",
                fill=COLORS["text_secondary"], font=self._fonts["body"], anchor="w",
            )
            cur_y += max(30, self._sy(30))
        else:
            # 1) Top 4 Recommended Ban Detail Cards (2 columns × up to 2 rows)
            all_recs: List[BanRecommendation] = (list(analysis.primary_bans) + list(analysis.backup_bans))[:4]
            if all_recs:
                gap = 10
                col_w = (inner_w - gap) // 2
                for row_start in range(0, len(all_recs), 2):
                    pair = all_recs[row_start : row_start + 2]
                    row_has_tu = any(bool(r.teamup_synergies) and r.teamup_bonus > 0.0 for r in pair)
                    row_max_h = 0
                    for c_idx, rec in enumerate(pair):
                        cx = inner_x + c_idx * (col_w + gap)
                        ch = self._draw_ban_detail_card(
                            rec,
                            state.recent_status,
                            cx,
                            cur_y,
                            col_w,
                            is_primary=(row_start == 0),
                            reserve_teamup_row=row_has_tu,
                        )
                        row_max_h = max(row_max_h, ch)
                    cur_y += row_max_h + 10
            else:
                self.canvas.create_text(
                    inner_x, cur_y + 6,
                    text="All top enemy heroes are favored for Your Team — see Head-to-Head conflicts below.",
                    fill=COLORS["green"], font=self._fonts["body_b"], anchor="w",
                )
                cur_y += max(26, self._sy(26))

            # 2) Counter Picks (Alternative Ban Line)
            if analysis.counter_bans:
                self.canvas.create_line(inner_x, cur_y + 2, inner_x + inner_w, cur_y + 2, fill=COLORS["border"])
                cur_y += 14
                self._counters_y = max(0, cur_y - 10)

                c_lbl = "COUNTER PICKS (ALTERNATIVE BAN LINE)"
                self.canvas.create_text(
                    inner_x, cur_y + 6, text=c_lbl,
                    fill=COLORS["counter_accent"], font=self._fonts["small_b"], anchor="w",
                )
                sub_x = inner_x + self._fonts["small_b"].measure(c_lbl) + 10
                if sub_x + 120 < inner_x + inner_w:
                    self.canvas.create_text(
                        sub_x, cur_y + 6,
                        text=self._truncate_text(
                            "Enemy counter-picks targeting your teammates' strongest heroes",
                            self._fonts["small"],
                            inner_x + inner_w - sub_x,
                        ),
                        fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="w",
                    )
                cur_y += subhdr_step

                gap = 10
                col_w = (inner_w - gap) // 2
                c_list = list(analysis.counter_bans)[:4]
                for row_start in range(0, len(c_list), 2):
                    pair = c_list[row_start : row_start + 2]
                    row_max_h = 0
                    for c_idx, cban in enumerate(pair):
                        cx = inner_x + c_idx * (col_w + gap)
                        ch = self._draw_counter_pick_card(cban, cx, cur_y, col_w, rank_num=row_start + c_idx + 1)
                        row_max_h = max(row_max_h, ch)
                    cur_y += row_max_h + 9

            # 3) Head-to-Head Conflicts Breakdown
            if analysis.head_to_heads:
                self.canvas.create_line(inner_x, cur_y + 2, inner_x + inner_w, cur_y + 2, fill=COLORS["border"])
                cur_y += 14

                h_lbl = "HEAD-TO-HEAD CONFLICTS"
                self.canvas.create_text(
                    inner_x, cur_y + 6, text=h_lbl,
                    fill=COLORS["amber_fg"], font=self._fonts["small_b"], anchor="w",
                )
                h_sub_x = inner_x + self._fonts["small_b"].measure(h_lbl) + 10
                if h_sub_x + 120 < inner_x + inner_w:
                    self.canvas.create_text(
                        h_sub_x, cur_y + 6,
                        text=self._truncate_text(
                            "Your Team vs Enemy Team — accounts for optimal backup pivots & hero dropoff",
                            self._fonts["small"],
                            inner_x + inner_w - h_sub_x,
                        ),
                        fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="w",
                    )
                cur_y += subhdr_step

                for h2h in analysis.head_to_heads[:6]:
                    hh = self._draw_h2h_card(h2h, state.recent_status, inner_x, cur_y, inner_w)
                    cur_y += hh + 9

        card_bottom = cur_y + 4
        self.canvas.coords(outer_rect, x0, card_top, x0 + w, card_bottom)
        return card_bottom

    def _draw_ban_detail_card(
        self,
        rec: BanRecommendation,
        recent_status: str,
        x: int,
        y: int,
        w: int,
        is_primary: bool,
        reserve_teamup_row: bool = False,
    ) -> int:
        is_contested = rec.head_to_head is not None and rec.head_to_head.verdict == "contested"
        is_flex = rec.head_to_head is not None and rec.head_to_head.verdict == "ban_ally_flex"
        if is_contested:
            bg, border = COLORS["contested_bg"], COLORS["contested_border"]
            slot_bg, slot_fg = COLORS["amber_bg"], COLORS["amber_fg"]
        elif is_primary:
            bg, border = COLORS["ban_bg"], COLORS["ban_border"]
            slot_bg, slot_fg = "#4B1C24", COLORS["red"]
        elif is_flex:
            bg, border = COLORS["counter_bg"], COLORS["counter_border"]
            slot_bg, slot_fg = "#1C2A44", COLORS["blue"]
        else:
            bg, border = COLORS["surface_alt"], COLORS["border"]
            slot_bg, slot_fg = COLORS["badge_bg"], COLORS["text_secondary"]

        line_h = max(16, self._fonts["small"].metrics("linespace") + 4)
        top_h = max(44, self._fonts["h2"].metrics("linespace") + self._fonts["small"].metrics("linespace") + 14)
        y_factor = y + top_h + int(line_h * 0.45)
        y_season = y_factor + line_h
        y_recent = y_season + line_h
        has_teamup = len(rec.teamup_synergies) > 0 and rec.teamup_bonus > 0.0
        y_teamup = y_recent + line_h if has_teamup else y_recent
        y_note = (y_recent + 2 * line_h + 2) if (has_teamup or reserve_teamup_row) else (y_recent + line_h + 2)
        h = (y_note - y) + int(line_h * 0.85) + 4

        self.canvas.create_rectangle(x, y, x + w, y + h, fill=bg, outline=border, width=1)

        # Top row: Slot badge + Hero icon + Name/Target + Status Tag & Score
        slot_txt = f"BAN #{rec.final_rank}" if is_primary else f"BACKUP #{rec.final_rank}"
        sw = self._fonts["tiny_b"].measure(slot_txt) + 12
        badge_h = max(18, self._fonts["tiny_b"].metrics("linespace") + 6)
        self.canvas.create_rectangle(x + 10, y + 10, x + 10 + sw, y + 10 + badge_h, fill=slot_bg, outline="")
        self.canvas.create_text(
            x + 10 + sw // 2, y + 10 + badge_h // 2, text=slot_txt,
            fill=slot_fg, font=self._fonts["tiny_b"], anchor="center",
        )

        ix = x + 10 + sw + 8
        self._draw_canvas_icon(ix, y + 8, rec.icon_url, 34, 34)

        # Status badge + score (right aligned)
        if rec.promoted or is_flex:
            tag_bg, tag_fg = "#1C2A44", COLORS["blue"]
        elif is_contested:
            tag_bg, tag_fg = COLORS["amber_bg"], COLORS["amber_fg"]
        elif rec.head_to_head is not None:
            tag_bg, tag_fg = "#4B1C24", COLORS["error_fg"]
        else:
            tag_bg, tag_fg = COLORS["badge_bg"], COLORS["text_secondary"]

        tw = self._fonts["tiny_b"].measure(rec.status_tag) + 12
        tag_h = max(16, self._fonts["tiny_b"].metrics("linespace") + 5)
        self.canvas.create_rectangle(x + w - 10 - tw, y + 10, x + w - 10, y + 10 + tag_h, fill=tag_bg, outline="")
        self.canvas.create_text(
            x + w - 10 - tw // 2, y + 10 + tag_h // 2, text=rec.status_tag,
            fill=tag_fg, font=self._fonts["tiny_b"], anchor="center",
        )
        score_txt = f"Equity {round(rec.adjusted_score)}"
        score_w = max(tw, self._fonts["small"].measure(score_txt))
        self.canvas.create_text(
            x + w - 10, y + 10 + tag_h + max(9, self._fonts["small"].metrics("linespace") // 2 + 2),
            text=score_txt, fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="e",
        )

        nx = ix + 42
        name_max_w = max(60, (x + w - 16 - score_w) - nx)
        self.canvas.create_text(
            nx, y + int(top_h * 0.36), text=self._truncate_text(rec.hero_name, self._fonts["h2"], name_max_w),
            fill=COLORS["text_primary"], font=self._fonts["h2"], anchor="w",
        )

        pe = rec.primary_enemy
        role_name = rec.roles[0] if rec.roles else ""
        role_fg = ROLE_BAR_COLORS.get(role_name, COLORS["text_tertiary"])
        target_name = pe.member.name if len(pe.member.name) <= 15 else pe.member.name[:14] + "…"
        if len(rec.enemy_players) > 1:
            target_name += f" +{len(rec.enemy_players) - 1}"

        sub_x = nx
        sub_y = y + int(top_h * 0.76)
        if role_name:
            self.canvas.create_text(sub_x, sub_y, text=role_name, fill=role_fg, font=self._fonts["small_b"], anchor="w")
            sub_x += self._fonts["small_b"].measure(role_name)
            self.canvas.create_text(sub_x, sub_y, text=" · ", fill=COLORS["text_tertiary"], font=self._fonts["small"], anchor="w")
            sub_x += self._fonts["small"].measure(" · ")
        rem_sub = max(30, (x + w - 16 - score_w) - sub_x)
        self.canvas.create_text(
            sub_x, sub_y, text=self._truncate_text(target_name, self._fonts["small"], rem_sub),
            fill=COLORS["text_secondary"], font=self._fonts["small"], anchor="w",
        )

        # Player-strength factor summary (Peak Rank · Comp WR · Party · Streak)
        factor_parts: List[str] = []
        if pe.peak_rank_label:
            factor_parts.append(f"Peak {pe.peak_rank_label}")
        if pe.comp_winrate is not None:
            factor_parts.append(f"Comp {pe.comp_winrate}% ({pe.comp_games}G)")
        if pe.in_party:
            factor_parts.append("Party")
        if pe.streak_label:
            factor_parts.append(pe.streak_label)
        if factor_parts:
            self.canvas.create_text(
                x + 10, y_factor,
                text=self._truncate_text(" · ".join(factor_parts), self._fonts["tiny_b"], w - 20),
                fill=COLORS["self_gold"] if (pe.peak_rank_label in ("Eternity", "One Above All")) else COLORS["text_secondary"],
                font=self._fonts["tiny_b"], anchor="w",
            )

        # Season & Recent lines
        self._draw_stat_line(x + 10, y_season, "Season:", pe, is_recent=False, recent_status=recent_status)
        self._draw_stat_line(x + 10, y_recent, "Recent:", pe, is_recent=True, recent_status=recent_status)

        if has_teamup:
            top_tu = rec.teamup_synergies[0]
            other_name = (
                top_tu.partner_hero_name
                if top_tu.receiver_hero_id == rec.hero_id
                else top_tu.receiver_hero_name
            )
            extra_tu = f" (+{len(rec.teamup_synergies) - 1})" if len(rec.teamup_synergies) > 1 else ""
            tu_txt = f"Team-Up +{round(rec.teamup_bonus)}: {top_tu.ability_name} w/ {other_name}{extra_tu}"
            self.canvas.create_text(
                x + 10, y_teamup,
                text=self._truncate_text(tu_txt, self._fonts["small_b"], w - 20),
                fill="#2DD4BF", font=self._fonts["small_b"], anchor="w",
            )

        note_fg = (
            COLORS["amber_fg"]
            if is_contested
            else (COLORS["blue"] if (rec.promoted or is_flex) else (COLORS["error_fg"] if rec.head_to_head else COLORS["text_secondary"]))
        )
        self.canvas.create_text(
            x + 10, y_note, text=self._truncate_text(rec.adjustment_note, self._fonts["small"], w - 20),
            fill=note_fg, font=self._fonts["small"], anchor="w",
        )

        return h

    def _draw_counter_pick_card(
        self,
        cban: CounterPickBan,
        x: int,
        y: int,
        w: int,
        rank_num: int,
    ) -> int:
        bg, border = COLORS["counter_bg"], COLORS["counter_border"]
        line_h = max(18, self._fonts["small"].metrics("linespace") + 6)
        top_h = max(44, self._fonts["h2"].metrics("linespace") + self._fonts["small"].metrics("linespace") + 14)
        y_match = y + top_h + max(13, line_h // 2 + 2)
        y_bot = y_match + max(24, line_h + 4)
        h = (y_bot - y) + int(line_h * 0.75) + 4
        self.canvas.create_rectangle(x, y, x + w, y + h, fill=bg, outline=border, width=1)

        # Top row: C# badge + Counter Hero Icon + Name + Score
        slot_txt = f"COUNTER #{rank_num}"
        sw = self._fonts["tiny_b"].measure(slot_txt) + 12
        badge_h = max(16, self._fonts["tiny_b"].metrics("linespace") + 5)
        self.canvas.create_rectangle(x + 10, y + 10, x + 10 + sw, y + 10 + badge_h, fill="#1B354D", outline="")
        self.canvas.create_text(
            x + 10 + sw // 2, y + 10 + badge_h // 2, text=slot_txt,
            fill=COLORS["counter_accent"], font=self._fonts["tiny_b"], anchor="center",
        )

        ix = x + 10 + sw + 8
        self._draw_canvas_icon(ix, y + 8, cban.icon_url, 32, 32)

        nx = ix + 40
        score_str = str(round(cban.score))
        score_pad = self._fonts["score"].measure(score_str) + 18
        self.canvas.create_text(
            nx, y + int(top_h * 0.36),
            text=self._truncate_text(cban.hero_name, self._fonts["h2"], max(50, w - (nx - x) - score_pad)),
            fill=COLORS["text_primary"], font=self._fonts["h2"], anchor="w",
        )

        pe = cban.primary_enemy
        enemy_sub = f"Enemy: {pe.member.name} ({round(pe.impact_score)})"
        if pe.peak_rank_label:
            enemy_sub += f" · {pe.peak_rank_label}"
        self.canvas.create_text(
            nx, y + int(top_h * 0.74),
            text=self._truncate_text(enemy_sub, self._fonts["small"], max(50, w - (nx - x) - score_pad)),
            fill=COLORS["text_secondary"], font=self._fonts["small"], anchor="w",
        )

        self.canvas.create_text(
            x + w - 10, y + int(top_h * 0.5), text=score_str,
            fill=COLORS["counter_accent"], font=self._fonts["score"], anchor="e",
        )

        # Matchup line: who on Your Team gets countered
        top_m = cban.primary_matchup
        self._draw_canvas_icon(x + 10, y_match - 11, top_m.ally_profile.icon_url, 22, 22)
        m_txt = f"{top_m.relation_label} → protects {top_m.ally_profile.member.name}'s {top_m.ally_profile.hero_name} ({round(top_m.ally_profile.impact_score)})"
        if len(cban.matchups) > 1:
            m_txt += f" +{len(cban.matchups) - 1}"
        self.canvas.create_text(
            x + 38, y_match, text=self._truncate_text(m_txt, self._fonts["small_b"], w - 48),
            fill=COLORS["text_primary"], font=self._fonts["small_b"], anchor="w",
        )

        # Bottom summary: Enemy hero Season/Recent + dropoff info
        e_stat = f"{pe.season_summary_text}" if pe.season_games > 0 else f"Recent {pe.recent_summary_text}"
        parts = [e_stat]
        if round(cban.enemy_dropoff) > 0:
            parts.append(f"Enemy drop -{round(cban.enemy_dropoff)}")
        if round(cban.ally_dropoff) > 0:
            parts.append(f"Ally cost -{round(cban.ally_dropoff)}")
        self.canvas.create_text(
            x + 10, y_bot, text=self._truncate_text("  ·  ".join(parts), self._fonts["small"], w - 20),
            fill=COLORS["text_secondary"], font=self._fonts["small"], anchor="w",
        )
        return h

    def _draw_h2h_card(
        self,
        h2h: HeroHeadToHead,
        recent_status: str,
        x: int,
        y: int,
        w: int,
    ) -> int:
        if h2h.verdict == "avoid":
            bg, border = COLORS["ally_bg"], COLORS["ally_border"]
            pill_bg, pill_fg = "#1D3B27", COLORS["green"]
            rank_txt = f"Enemy #{h2h.raw_enemy_rank} → Avoided"
            rank_fg = COLORS["green"]
        elif h2h.verdict == "ban_ally_flex":
            bg, border = COLORS["counter_bg"], COLORS["counter_border"]
            pill_bg, pill_fg = "#1C2A44", COLORS["blue"]
            dest = (
                f"Ban #{h2h.final_ban_rank}"
                if (h2h.final_ban_rank and h2h.final_ban_rank <= 2)
                else (
                    f"Backup #{h2h.final_ban_rank}"
                    if (h2h.final_ban_rank and h2h.final_ban_rank <= 4)
                    else (f"Rank #{h2h.final_ban_rank}" if h2h.final_ban_rank else "Outside Top 4")
                )
            )
            rank_txt = f"Enemy #{h2h.raw_enemy_rank} → {dest}"
            rank_fg = COLORS["blue"]
        elif h2h.verdict == "contested":
            bg, border = COLORS["contested_bg"], COLORS["contested_border"]
            pill_bg, pill_fg = COLORS["amber_bg"], COLORS["amber_fg"]
            dest = (
                f"Ban #{h2h.final_ban_rank}"
                if (h2h.final_ban_rank and h2h.final_ban_rank <= 2)
                else (
                    f"Backup #{h2h.final_ban_rank}"
                    if (h2h.final_ban_rank and h2h.final_ban_rank <= 4)
                    else (f"Rank #{h2h.final_ban_rank}" if h2h.final_ban_rank else "Outside Top 4")
                )
            )
            rank_txt = f"Enemy #{h2h.raw_enemy_rank} → {dest}"
            rank_fg = COLORS["amber_fg"]
        else:
            bg, border = COLORS["ban_bg"], COLORS["ban_border"]
            pill_bg, pill_fg = "#4B1C24", COLORS["error_fg"]
            dest = (
                f"Ban #{h2h.final_ban_rank}"
                if (h2h.final_ban_rank and h2h.final_ban_rank <= 2)
                else (
                    f"Backup #{h2h.final_ban_rank}"
                    if (h2h.final_ban_rank and h2h.final_ban_rank <= 4)
                    else (f"Rank #{h2h.final_ban_rank}" if h2h.final_ban_rank else "Outside Top 4")
                )
            )
            rank_txt = f"Enemy #{h2h.raw_enemy_rank} → {dest}"
            rank_fg = COLORS["error_fg"]

        diff_rows: List[Tuple[str, int]] = []
        if h2h.season_pr_diff_pp is not None:
            diff_rows.append(("Season PR", h2h.season_pr_diff_pp))
        if h2h.season_wr_diff_pp is not None:
            diff_rows.append(("Season WR", h2h.season_wr_diff_pp))
        if h2h.recent_pr_diff_pp is not None:
            diff_rows.append(("Recent PR", h2h.recent_pr_diff_pp))
        if h2h.recent_wr_diff_pp is not None:
            diff_rows.append(("Recent WR", h2h.recent_wr_diff_pp))

        has_backup_line = (h2h.ally_backup_name is not None) or (h2h.enemy_backup_name is not None)
        hdr_h = max(39, self._sy(40))
        line_h = max(16, self._fonts["small"].metrics("linespace") + 3)
        pill_h = max(20, self._fonts["small_b"].metrics("linespace") + 6)
        side_h = line_h * (5 if has_backup_line else 4) + 14
        mid_h = line_h * (1 + len(diff_rows) + (1 if has_backup_line else 0)) + pill_h + 14
        body_h = max(side_h, mid_h)
        total_h = hdr_h + body_h + 6

        self.canvas.create_rectangle(x, y, x + w, y + total_h, fill=bg, outline=border, width=1)

        # Top header bar
        hcy = y + hdr_h // 2
        self._draw_canvas_icon(x + 10, hcy - 13, h2h.icon_url, 26, 26)
        self.canvas.create_text(
            x + 44, hcy, text=h2h.hero_name,
            fill=COLORS["text_primary"], font=self._fonts["h3"], anchor="w",
        )
        px = x + 44 + self._fonts["h3"].measure(h2h.hero_name) + 10
        pw = self._fonts["tiny_b"].measure(h2h.verdict_label) + 12
        vph = max(16, self._fonts["tiny_b"].metrics("linespace") + 5)
        self.canvas.create_rectangle(px, hcy - vph // 2, px + pw, hcy + vph // 2, fill=pill_bg, outline="")
        self.canvas.create_text(
            px + pw // 2, hcy, text=h2h.verdict_label,
            fill=pill_fg, font=self._fonts["tiny_b"], anchor="center",
        )
        self.canvas.create_text(
            x + w - 10, hcy, text=rank_txt,
            fill=rank_fg, font=self._fonts["small_b"], anchor="e",
        )

        self.canvas.create_line(x + 10, y + hdr_h - 1, x + w - 10, y + hdr_h - 1, fill=border)

        by = y + hdr_h + 8
        ally = h2h.primary_ally
        enemy = h2h.primary_enemy

        y_tag = by + 4
        y_name = y_tag + line_h + 2
        y_season = y_name + line_h + 2
        y_recent = y_season + line_h
        y_backup = y_recent + line_h + 1

        # Left column: YOUR TEAM
        lx = x + 12
        ally_tag = "YOUR TEAM"
        self.canvas.create_text(lx, y_tag, text=ally_tag, fill=COLORS["team1_accent"], font=self._fonts["tiny_b"], anchor="w")
        if ally.member.rank_info is not None:
            ax = lx + self._fonts["tiny_b"].measure(ally_tag)
            self.canvas.create_text(ax, y_tag, text=f" · {ally.member.rank_info.short_name}", fill=COLORS["text_tertiary"], font=self._fonts["tiny"], anchor="w")

        ally_name = ally.member.name if len(ally.member.name) <= 18 else ally.member.name[:17] + "…"
        if len(h2h.ally_players) > 1:
            ally_name += f" (+{len(h2h.ally_players) - 1})"
        self.canvas.create_text(
            lx, y_name, text=ally_name,
            fill=COLORS["self_gold"] if ally.is_self else COLORS["text_primary"],
            font=self._fonts["body_b"], anchor="w",
        )
        self._draw_stat_line(lx, y_season, "Season:", ally, is_recent=False, recent_status=recent_status)
        self._draw_stat_line(lx, y_recent, "Recent:", ally, is_recent=True, recent_status=recent_status)
        if h2h.ally_backup_name:
            a_drop_str = f"team -{round(h2h.ally_dropoff)}" if round(h2h.ally_dropoff) > 0 else "team 0"
            self.canvas.create_text(
                lx, y_backup,
                text=f"Backup: {h2h.ally_backup_name} ({a_drop_str})",
                fill=COLORS["blue"] if h2h.ally_dropoff <= 8 else COLORS["text_secondary"],
                font=self._fonts["tiny_b"], anchor="w",
            )

        # Center column: DIFFERENTIAL
        cx = x + w // 2
        self.canvas.create_text(cx, y_tag, text="DIFFERENTIAL", fill=COLORS["text_tertiary"], font=self._fonts["tiny_b"], anchor="center")
        dy = y_tag + line_h
        for lbl, val in diff_rows:
            if val < 0:
                val_txt, val_fg = f"Ally +{abs(val)}%", COLORS["green"]
            elif val > 0:
                val_txt, val_fg = f"Enemy +{val}%", COLORS["red"]
            else:
                val_txt, val_fg = "Even", COLORS["text_tertiary"]

            full_prefix = f"{lbl}: "
            w_pre = self._fonts["small"].measure(full_prefix)
            w_val = self._fonts["small_b"].measure(val_txt)
            sx = cx - (w_pre + w_val) // 2
            self.canvas.create_text(sx, dy, text=full_prefix, fill=COLORS["text_secondary"], font=self._fonts["small"], anchor="w")
            self.canvas.create_text(sx + w_pre, dy, text=val_txt, fill=val_fg, font=self._fonts["small_b"], anchor="w")
            dy += line_h

        if has_backup_line:
            ed_s = f"-{round(h2h.enemy_dropoff)}" if round(h2h.enemy_dropoff) > 0 else "0"
            ad_s = f"-{round(h2h.ally_dropoff)}" if round(h2h.ally_dropoff) > 0 else "0"
            drop_txt = f"Dropoff: Enemy {ed_s} vs Ally {ad_s}"
            drop_fg = COLORS["red"] if h2h.enemy_dropoff > h2h.ally_dropoff + 6 else (
                COLORS["green"] if h2h.ally_dropoff > h2h.enemy_dropoff + 6 else COLORS["text_secondary"]
            )
            self.canvas.create_text(cx, dy, text=drop_txt, fill=drop_fg, font=self._fonts["tiny_b"], anchor="center")
            dy += line_h

        diff_val = round(h2h.impact_diff)
        if diff_val < 0:
            imp_txt, imp_fg = f"Ally +{abs(diff_val)} Rating", COLORS["green"]
        elif diff_val > 0:
            imp_txt, imp_fg = f"Enemy +{diff_val} Rating", COLORS["red"]
        else:
            imp_txt, imp_fg = "Even Rating", COLORS["text_secondary"]
        iw = self._fonts["small_b"].measure(imp_txt) + 16
        self.canvas.create_rectangle(cx - iw // 2, dy + 2, cx + iw // 2, dy + 2 + pill_h, fill=COLORS["header"], outline="")
        self.canvas.create_text(cx, dy + 2 + pill_h // 2, text=imp_txt, fill=imp_fg, font=self._fonts["small_b"], anchor="center")

        # Right column: ENEMY TEAM
        rx = x + w - 12
        enemy_tag = "ENEMY TEAM"
        self.canvas.create_text(rx, y_tag, text=enemy_tag, fill=COLORS["team2_accent"], font=self._fonts["tiny_b"], anchor="e")
        if enemy.member.rank_info is not None:
            ex = rx - self._fonts["tiny_b"].measure(enemy_tag)
            self.canvas.create_text(ex, y_tag, text=f"{enemy.member.rank_info.short_name} · ", fill=COLORS["text_tertiary"], font=self._fonts["tiny"], anchor="e")

        enemy_name = enemy.member.name if len(enemy.member.name) <= 18 else enemy.member.name[:17] + "…"
        if len(h2h.enemy_players) > 1:
            enemy_name += f" (+{len(h2h.enemy_players) - 1})"
        self.canvas.create_text(rx, y_name, text=enemy_name, fill=COLORS["text_primary"], font=self._fonts["body_b"], anchor="e")
        self._draw_stat_line(rx, y_season, "Season:", enemy, is_recent=False, recent_status=recent_status, align_right=True)
        self._draw_stat_line(rx, y_recent, "Recent:", enemy, is_recent=True, recent_status=recent_status, align_right=True)
        if h2h.enemy_backup_name:
            e_drop_str = f"team -{round(h2h.enemy_dropoff)}" if round(h2h.enemy_dropoff) > 0 else "team 0"
            self.canvas.create_text(
                rx, y_backup,
                text=f"Fallback: {h2h.enemy_backup_name} ({e_drop_str})",
                fill=COLORS["error_fg"] if h2h.enemy_dropoff >= 14 else COLORS["text_secondary"],
                font=self._fonts["tiny_b"], anchor="e",
            )

        return total_h

    def _draw_stat_line(
        self,
        anchor_x: int,
        y: int,
        label: str,
        profile: PlayerHeroProfile,
        is_recent: bool,
        recent_status: str,
        align_right: bool = False,
    ) -> None:
        segments: List[Tuple[str, str, tkfont.Font]] = [(f"{label} ", COLORS["text_tertiary"], self._fonts["small"])]

        if not is_recent:
            if profile.season_games > 0:
                pr_pct = round(profile.season_play_rate * 100) if profile.season_play_rate is not None else 0
                wr = profile.season_winrate
                wr_fg = (COLORS["green"] if wr >= 50 else COLORS["red"]) if wr is not None else COLORS["text_secondary"]
                segments.append((f"{pr_pct}% PR", COLORS["text_primary"], self._fonts["small_b"]))
                segments.append((" · ", COLORS["text_tertiary"], self._fonts["small"]))
                segments.append((f"{wr}% WR" if wr is not None else "—", wr_fg, self._fonts["small_b"]))
                segments.append((f" ({profile.season_wins}W-{profile.season_losses}L)", COLORS["text_secondary"], self._fonts["small"]))
            elif profile.proficiency_level is not None:
                segments.append((f"Prof Lv {profile.proficiency_level}", proficiency_color(profile.proficiency_level), self._fonts["small_b"]))
            else:
                segments.append(("No season games", COLORS["text_tertiary"], self._fonts["small"]))
        else:
            if profile.has_recent_data:
                if profile.recent_games > 0:
                    pr_pct = round(profile.recent_play_rate * 100) if profile.recent_play_rate is not None else 0
                    wr = profile.recent_winrate
                    wr_fg = (COLORS["green"] if wr >= 50 else COLORS["red"]) if wr is not None else COLORS["text_secondary"]
                    segments.append((f"{pr_pct}% PR", COLORS["text_primary"], self._fonts["small_b"]))
                    segments.append((" · ", COLORS["text_tertiary"], self._fonts["small"]))
                    segments.append((f"{wr}% WR" if wr is not None else "—", wr_fg, self._fonts["small_b"]))
                    segments.append((f" ({profile.recent_games}/{profile.recent_total_games}G)", COLORS["text_secondary"], self._fonts["small"]))
                else:
                    segments.append((f"0/{profile.recent_total_games} recent", COLORS["text_tertiary"], self._fonts["small"]))
            else:
                fallback = "Loading…" if recent_status == "loading" else "No recent data"
                segments.append((fallback, COLORS["text_tertiary"], self._fonts["small"]))

        total_w = sum(f.measure(t) for t, _c, f in segments)
        cur_x = (anchor_x - total_w) if align_right else anchor_x
        for txt, color, font in segments:
            self.canvas.create_text(cur_x, y, text=txt, fill=color, font=font, anchor="w")
            cur_x += font.measure(txt)

    def _draw_badge(self, x: int, cy: int, text: str, bg: str, fg: str) -> int:
        bw = self._fonts["tiny_b"].measure(text) + 8
        bh = max(14, self._fonts["tiny_b"].metrics("linespace") + 3)
        self.canvas.create_rectangle(x, cy - bh // 2, x + bw, cy + bh // 2, fill=bg, outline="")
        self.canvas.create_text(x + bw // 2, cy, text=text, fill=fg, font=self._fonts["tiny_b"], anchor="center")
        return bw

    def _truncate_text(self, text: str, font: tkfont.Font, max_px: int) -> str:
        if font.measure(text) <= max_px:
            return text
        ellipsis = "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(text[:mid] + ellipsis) <= max_px:
                lo = mid
            else:
                hi = mid - 1
        return text[: max(1, lo)] + ellipsis

    def _show_tooltip(self, cx: int, top_y: int, text: str) -> None:
        self._clear_tooltip()
        tw = self._fonts["small_b"].measure(text) + 16
        th = max(24, self._fonts["small_b"].metrics("linespace") + 8)
        cw = max(400, self.canvas.winfo_width())
        x0 = max(10, min(cw - tw - 10, cx - tw // 2))
        y0 = top_y
        r = self.canvas.create_rectangle(
            x0, y0, x0 + tw, y0 + th,
            fill="#0B0E14", outline=COLORS["border"], width=1,
        )
        t = self.canvas.create_text(
            x0 + tw // 2, y0 + th // 2, text=text,
            fill=COLORS["text_primary"], font=self._fonts["small_b"], anchor="center",
        )
        self._tooltip_items = [r, t]

    def _clear_tooltip(self) -> None:
        for item_id in self._tooltip_items:
            try:
                self.canvas.delete(item_id)
            except tk.TclError:
                pass
        self._tooltip_items = []

    # ------------------------------------------------------------------
    # Async Icon Loading (Labels in Header + Canvas Image Items in Body)
    # ------------------------------------------------------------------

    def _get_blank_photo(self, w: int, h: int) -> ImageTk.PhotoImage:
        key = ("__blank__", w, h)
        photo = self._photo_cache.get(key)
        if photo is None:
            img = Image.new("RGBA", (w, h), (24, 29, 39, 255))
            photo = ImageTk.PhotoImage(img)
            self._photo_cache[key] = photo
        return photo

    def _set_blank_label_icon(self, lbl: tk.Label, w: int, h: int) -> None:
        photo = self._get_blank_photo(w, h)
        lbl.configure(image=photo)
        lbl._photo_ref = photo  # type: ignore[attr-defined]

    def _bind_label_icon(self, lbl: tk.Label, url: str, w: int, h: int) -> None:
        key = (url, w, h)
        cached = self._photo_cache.get(key)
        if cached is not None:
            lbl.configure(image=cached)
            lbl._photo_ref = cached  # type: ignore[attr-defined]
            return
        already_queued = (
            (key in self._inflight_icon_keys)
            or (key in self._pending_label_icons)
            or (key in self._pending_canvas_icons)
        )
        self._pending_label_icons.setdefault(key, []).append(lbl)
        if not already_queued:
            self._inflight_icon_keys.add(key)
            self._submit_icon_fetch(url, w, h)

    def _draw_canvas_icon(
        self,
        x: int,
        y: int,
        url: str,
        w: int,
        h: int,
        tags: Tuple[str, ...] = (),
    ) -> int:
        key = (url, w, h)
        cached = self._photo_cache.get(key)
        if cached is not None:
            return self.canvas.create_image(x, y, image=cached, anchor="nw", tags=tags)
        blank = self._get_blank_photo(w, h)
        item_id = self.canvas.create_image(x, y, image=blank, anchor="nw", tags=tags)
        already_queued = (
            (key in self._inflight_icon_keys)
            or (key in self._pending_label_icons)
            or (key in self._pending_canvas_icons)
        )
        self._pending_canvas_icons.setdefault(key, []).append(item_id)
        if not already_queued:
            self._inflight_icon_keys.add(key)
            self._submit_icon_fetch(url, w, h)
        return item_id

    def _submit_icon_fetch(self, url: str, w: int, h: int) -> None:
        def _fetch() -> None:
            pil_img = self.icon_cache.get_image(url, (w, h))
            self._icon_queue.put((url, w, h, pil_img))

        self._icon_executor.submit(_fetch)

    # ------------------------------------------------------------------
    # Smooth Coalesced Scrolling & Window Resize / Persistence
    # ------------------------------------------------------------------

    def _current_scroll_y(self) -> int:
        if self._scroll_total_h <= 0:
            return 0
        lo, _hi = self.canvas.yview()
        return int(round(lo * self._scroll_total_h))

    def _max_scroll_y(self) -> int:
        return max(0, self._scroll_total_h - self.canvas.winfo_height())

    def _scroll_to_y(self, target_y: int) -> None:
        max_y = self._max_scroll_y()
        clamped = max(0, min(max_y, target_y))
        if self._scroll_total_h > 0:
            self.canvas.yview_moveto(clamped / self._scroll_total_h)
        self._sync_scrollbar()

    def _scrollbar_command(self, *args: object) -> None:
        self._scroll_pending_px = 0.0
        self.canvas.yview(*args)
        self._sync_scrollbar()

    def _sync_scrollbar(self) -> None:
        lo, hi = self.canvas.yview()
        self.scrollbar.set(lo, hi)

    def _lobby_key_scroll(self, delta_px: float) -> None:
        if self._settings_view is not None:
            return
        self._queue_scroll_delta(delta_px)

    def _lobby_key_scroll_to(self, target_y: int) -> None:
        if self._settings_view is not None:
            return
        self._scroll_to_y(target_y)

    def _on_mousewheel(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._settings_view is not None:
            return
        try:
            if event.widget is not None and event.widget.winfo_toplevel() is not self.root:
                return
        except tk.TclError:
            return
        if self._max_scroll_y() <= 0:
            return
        # 56px per standard notch (event.delta == 120), smooth on high-res mice/trackpads
        delta_px = -float(event.delta) / 120.0 * 56.0
        self._queue_scroll_delta(delta_px)

    def _queue_scroll_delta(self, delta_px: float) -> None:
        if self._max_scroll_y() <= 0:
            return
        self._scroll_pending_px += delta_px
        if self._scroll_after_id is None:
            self._scroll_after_id = self.root.after(12, self._flush_scroll)

    def _flush_scroll(self) -> None:
        self._scroll_after_id = None
        if abs(self._scroll_pending_px) < 0.5:
            self._scroll_pending_px = 0.0
            return
        # Apply coalesced pixel delta cleanly in one atomic Canvas shift
        step = int(round(self._scroll_pending_px))
        self._scroll_pending_px -= step
        if step != 0:
            self._scroll_to_y(self._current_scroll_y() + step)
        if abs(self._scroll_pending_px) >= 0.5:
            self._scroll_after_id = self.root.after(12, self._flush_scroll)
        else:
            self._scroll_pending_px = 0.0

    def _on_canvas_configure(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if abs(event.width - self._last_canvas_width) >= 2:
            if self._resize_after_id is not None:
                self.root.after_cancel(self._resize_after_id)
            self._resize_after_id = self.root.after(30, self._handle_debounced_resize)
        else:
            self._sync_scrollbar()

    def _handle_debounced_resize(self) -> None:
        self._resize_after_id = None
        self._redraw_canvas(preserve_scroll=True)

    def _on_configure(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if event.widget is not self.root:
            return
        now = time.monotonic()
        if now - self._last_geometry_save >= 1.5:
            self._last_geometry_save = now
            self.config.geometry = self.root.geometry()
            self.config_manager.save(self.config)

    def _on_close(self) -> None:
        if self._settings_view is not None:
            self._settings_view.cleanup()
            self._settings_view = None
        try:
            self.config.geometry = self.root.geometry()
            self.config_manager.save(self.config)
        except Exception:
            pass
        destroy_win32_icons(self._win32_icons)
        self.worker.stop()
        self.icon_cache.close()
        self._api_cache.flush()
        self._icon_executor.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def main() -> None:
    app = RivalsLiveApp()
    app.run()
