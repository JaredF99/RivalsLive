"""Embedded dark-mode Settings view rendered directly inside the main application window."""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from copy import deepcopy
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageTk

from .api import IconCache
from .config import (
    AppConfig,
    BanWeights,
    CounterMatchupMap,
    DEFAULT_MAX_H2H_PER_PLAYER,
    DEFAULT_TEAMMATE_HOVER_MODE,
    DEFAULT_TEXT_SCALE,
    MAX_H2H_PER_PLAYER_MAX,
    MAX_H2H_PER_PLAYER_MIN,
    TEXT_SCALE_MAX,
    TEXT_SCALE_MIN,
    matchups_equal_default,
)
from .constants import (
    APP_VERSION,
    CANONICAL_HEROES,
    COLORS,
    DIVE_HERO_IDS,
    FLYER_HERO_IDS,
    HeroMeta,
    default_counter_label,
    default_counter_matchups,
    get_hero,
)
from .ui_helpers import CustomScrollbar, DarkSlider, set_button_colors

ROLE_COLORS = {
    "Vanguard": "#60A5FA",
    "Duelist": "#F87171",
    "Strategist": "#34D399",
}

STRENGTH_TIERS: Tuple[Tuple[str, float, str, str, str], ...] = (
    # (label, weight, bg, hover_bg, fg)
    ("Normal", 1.0, "#1B354D", "#254969", "#38BDF8"),
    ("Hard", 1.25, "#451B24", "#5E2330", "#F87171"),
    ("Soft", 0.75, "#232938", "#313A4F", "#9CA3AF"),
)

WEIGHT_PRESETS: Tuple[Tuple[str, BanWeights], ...] = (
    ("Default Hierarchy", BanWeights()),
    (
        "Hero Stats Focus",
        BanWeights(
            peak_rank=18.0,
            comp_winrate=20.0,
            hero_winrate=34.0,
            hero_playrate=20.0,
            party_status=5.0,
            win_loss_streak=3.0,
            recent_games_share=0.55,
            hero_rating_weight=50.0,
            enemy_dropoff=20.0,
            enhanced_teamup=10.0,
            ally_protection=20.0,
        ),
    ),
    (
        "Rank & Comp WR",
        BanWeights(
            peak_rank=42.0,
            comp_winrate=38.0,
            hero_winrate=10.0,
            hero_playrate=5.0,
            party_status=3.0,
            win_loss_streak=2.0,
            recent_games_share=0.30,
            hero_rating_weight=55.0,
            enemy_dropoff=15.0,
            enhanced_teamup=10.0,
            ally_protection=20.0,
        ),
    ),
    (
        "OTP Hunter",
        BanWeights(
            peak_rank=28.0,
            comp_winrate=26.0,
            hero_winrate=22.0,
            hero_playrate=16.0,
            party_status=5.0,
            win_loss_streak=3.0,
            recent_games_share=0.50,
            hero_rating_weight=35.0,
            enemy_dropoff=35.0,
            enhanced_teamup=10.0,
            ally_protection=20.0,
        ),
    ),
)


def _strength_tier_for(weight: float) -> Tuple[str, float, str, str, str]:
    if weight >= 1.12:
        return STRENGTH_TIERS[1]  # Hard
    if weight <= 0.87:
        return STRENGTH_TIERS[2]  # Soft
    return STRENGTH_TIERS[0]  # Normal


def _next_strength(weight: float) -> float:
    if weight < 0.88:
        return 1.0
    if weight < 1.12:
        return 1.25
    return 0.75


def _clone_config(cfg: AppConfig) -> AppConfig:
    return AppConfig(
        geometry=cfg.geometry,
        always_on_top=cfg.always_on_top,
        manual_uid=cfg.manual_uid,
        auto_detect=cfg.auto_detect,
        auto_scan_scoreboard=cfg.auto_scan_scoreboard,
        show_ban_recommendations=cfg.show_ban_recommendations,
        text_scale=cfg.text_scale,
        ban_weights=BanWeights(**cfg.ban_weights.to_dict()),
        counter_matchups=(
            None if cfg.counter_matchups is None else deepcopy(cfg.counter_matchups)
        ),
    )


class SettingsView(tk.Frame):
    """In-window tabbed Settings panel with live header preview, rollback on Cancel, and persistence on Save."""

    def __init__(
        self,
        parent: tk.Widget,
        config: AppConfig,
        icon_cache: IconCache,
        on_live_preview: Callable[[AppConfig], None],
        on_save: Callable[[AppConfig], None],
        on_cancel: Callable[[AppConfig], None],
        initial_tab: str = "general",
    ) -> None:
        super().__init__(parent, bg=COLORS["bg"])
        self._icon_cache = icon_cache
        self._on_live_preview = on_live_preview
        self._on_save = on_save
        self._on_cancel = on_cancel

        self._original = _clone_config(config)
        self._draft = _clone_config(config)
        self._counters: CounterMatchupMap = self._draft.effective_counter_matchups()

        self._closed = False
        self._preview_after_id: Optional[str] = None
        self._hero_photos: Dict[int, ImageTk.PhotoImage] = {}
        self._blank_hero_photo: Optional[ImageTk.PhotoImage] = None

        # Counter Picks tab UI state
        self._cp_mode: str = "counter"
        self._cp_selected_hero_id: int = 1045  # Namor by default
        self._cp_left_role: str = "All"
        self._cp_right_role: str = "All"
        # Left rows: (y0, y1, hero_id, rect_id, base_fill, hover_fill)
        self._cp_left_rows: List[Tuple[int, int, int, int, str, str]] = []
        self._cp_left_hovered: Optional[Tuple[int, str]] = None  # (rect_id, base_fill)
        # Right hitboxes: (x0, y0, x1, y1, action, hero_id, rect_id, base_fill, hover_fill, base_outline, hover_outline)
        self._cp_right_hitboxes: List[Tuple[int, int, int, int, str, int, int, str, str, str, str]] = []
        self._cp_right_hovered: Optional[Tuple[int, str, str]] = None  # (rect_id, base_fill, base_outline)
        self._cp_left_total_h: int = 0
        self._cp_right_total_h: int = 0

        self._fonts = {
            "title": tkfont.Font(family="Segoe UI Semibold", size=12),
            "tab": tkfont.Font(family="Segoe UI Semibold", size=9),
            "h2": tkfont.Font(family="Segoe UI Semibold", size=10),
            "body_b": tkfont.Font(family="Segoe UI Semibold", size=9),
            "body": tkfont.Font(family="Segoe UI", size=9),
            "small_b": tkfont.Font(family="Segoe UI Semibold", size=8),
            "small": tkfont.Font(family="Segoe UI", size=8),
            "tiny_b": tkfont.Font(family="Segoe UI Semibold", size=7),
            "tiny": tkfont.Font(family="Segoe UI", size=7),
        }

        self._tab_buttons: Dict[str, tk.Button] = {}
        self._tab_frames: Dict[str, tk.Frame] = {}
        normalized_tab = "general" if initial_tab == "text" else initial_tab
        self._active_tab: str = normalized_tab

        self._build_shell()
        self._build_general_tab()
        self._build_weights_tab()
        self._build_counters_tab()
        self._select_tab(normalized_tab)

    @property
    def active_tab(self) -> str:
        return self._active_tab

    def save_and_close(self) -> None:
        self._handle_save()

    def cancel_and_close(self) -> None:
        self._handle_cancel()

    def cleanup(self) -> None:
        self._closed = True
        if self._preview_after_id is not None:
            try:
                self.after_cancel(self._preview_after_id)
            except tk.TclError:
                pass
            self._preview_after_id = None

    # ------------------------------------------------------------------
    # Outer Panel Shell (Sub-header + Tabs + Body + Footer)
    # ------------------------------------------------------------------

    def _build_shell(self) -> None:
        top_band = tk.Frame(self, bg=COLORS["surface"], padx=14, pady=8)
        top_band.pack(fill="x", side="top")

        title_row = tk.Frame(top_band, bg=COLORS["surface"])
        title_row.pack(fill="x")

        left_titles = tk.Frame(title_row, bg=COLORS["surface"])
        left_titles.pack(side="left", fill="x", expand=True)

        tk.Label(
            left_titles,
            text="Settings",
            bg=COLORS["surface"],
            fg=COLORS["text_primary"],
            font=self._fonts["title"],
        ).pack(side="left")

        tk.Label(
            left_titles,
            text=f"  ·  v{APP_VERSION}  ·  General display, ban decision weights, and counter-pick matchups",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small"],
        ).pack(side="left", pady=(2, 0))

        back_btn = tk.Button(
            title_row,
            text="← Back to Lobby",
            command=self._handle_save,
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            back_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_primary"],
            hover_bg="#2B3447",
            hover_fg=COLORS["self_gold"],
        )
        back_btn.pack(side="right")

        # Tab strip
        tab_bar = tk.Frame(self, bg=COLORS["surface"], padx=12)
        tab_bar.pack(fill="x", side="top")

        for key, label in (
            ("general", "General"),
            ("weights", "Ban Weights"),
            ("counters", "Counter Picks"),
        ):
            btn = tk.Button(
                tab_bar,
                text=label,
                command=lambda k=key: self._select_tab(k),
                relief="flat",
                bd=0,
                padx=14,
                pady=6,
                font=self._fonts["tab"],
                cursor="hand2",
            )
            btn.pack(side="left", padx=(0, 4))
            self._tab_buttons[key] = btn

        tk.Frame(self, bg=COLORS["border"], height=1).pack(fill="x", side="top")

        # Footer (packed bottom first so body expands cleanly)
        tk.Frame(self, bg=COLORS["border"], height=1).pack(fill="x", side="bottom")
        footer = tk.Frame(self, bg=COLORS["header"], padx=14, pady=9)
        footer.pack(fill="x", side="bottom")

        reset_all_btn = tk.Button(
            footer,
            text="Reset All to Defaults",
            command=self._reset_all_defaults,
            relief="flat",
            bd=0,
            padx=12,
            pady=5,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            reset_all_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            hover_bg="#3A1E24",
            hover_fg=COLORS["error_fg"],
        )
        reset_all_btn.pack(side="left")

        save_btn = tk.Button(
            footer,
            text="Save & Close",
            command=self._handle_save,
            relief="flat",
            bd=0,
            padx=16,
            pady=5,
            font=self._fonts["body_b"],
            cursor="hand2",
        )
        set_button_colors(
            save_btn,
            bg="#1D4ED8",
            fg="#FFFFFF",
            hover_bg="#2563EB",
            hover_fg="#FFFFFF",
            active_bg="#1E40AF",
        )
        save_btn.pack(side="right")

        cancel_btn = tk.Button(
            footer,
            text="Cancel",
            command=self._handle_cancel,
            relief="flat",
            bd=0,
            padx=14,
            pady=5,
            font=self._fonts["body"],
            cursor="hand2",
        )
        set_button_colors(
            cancel_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_primary"],
            hover_bg="#2B3447",
            hover_fg="#FFFFFF",
        )
        cancel_btn.pack(side="right", padx=(0, 8))

        # Main tab body host
        self._body_host = tk.Frame(self, bg=COLORS["bg"])
        self._body_host.pack(fill="both", expand=True)

    def _select_tab(self, key: str) -> None:
        if key == "text":
            key = "general"
        if key not in self._tab_frames:
            key = "general"
        self._active_tab = key
        for k, btn in self._tab_buttons.items():
            if k == key:
                set_button_colors(
                    btn,
                    bg=COLORS["bg"],
                    fg=COLORS["self_gold"],
                    hover_bg="#151923",
                    hover_fg=COLORS["self_gold"],
                )
            else:
                set_button_colors(
                    btn,
                    bg=COLORS["surface"],
                    fg=COLORS["text_secondary"],
                    hover_bg=COLORS["surface_hover"],
                    hover_fg=COLORS["text_primary"],
                )
        for k, frame in self._tab_frames.items():
            if k == key:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()

        if key == "counters":
            self.after_idle(self._redraw_counter_panes)
        elif key == "weights":
            self.after_idle(self._sync_weights_scroll)
        elif key == "general":
            self.after_idle(self._sync_general_scroll)
            self.after_idle(self._redraw_text_preview)

    # ------------------------------------------------------------------
    # Tab 1: General
    # ------------------------------------------------------------------

    def _build_general_tab(self) -> None:
        outer = tk.Frame(self._body_host, bg=COLORS["bg"])
        self._tab_frames["general"] = outer

        self._g_canvas = tk.Canvas(outer, bg=COLORS["bg"], highlightthickness=0, bd=0)
        self._g_scroll = CustomScrollbar(outer, command=self._g_canvas.yview, width=12, bg=COLORS["bg"])
        self._g_canvas.configure(yscrollcommand=self._g_scroll.set)
        self._g_scroll.pack(side="right", fill="y")
        self._g_canvas.pack(side="left", fill="both", expand=True)

        frame = tk.Frame(self._g_canvas, bg=COLORS["bg"], padx=16, pady=12)
        self._g_inner = frame
        self._g_win_id = self._g_canvas.create_window((0, 0), window=frame, anchor="nw")
        self._g_inner.bind("<Configure>", lambda _e: self._sync_general_scroll())
        self._g_canvas.bind("<Configure>", self._on_general_canvas_configure)
        self._g_canvas.bind("<MouseWheel>", self._on_general_mousewheel)

        # Tab Scoreboard Auto-Scan Card
        scan_card = tk.Frame(
            frame,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            padx=18,
            pady=10,
        )
        scan_card.pack(fill="x")

        scan_left = tk.Frame(scan_card, bg=COLORS["surface"])
        scan_left.pack(side="left", fill="x", expand=True)

        tk.Label(
            scan_left,
            text="In-Match Hero Detection (Tab Scoreboard)",
            bg=COLORS["surface"],
            fg=COLORS["text_primary"],
            font=self._fonts["body_b"],
        ).pack(anchor="w")

        tk.Label(
            scan_left,
            text="Passively captures your game monitor when you press Tab in a match to show every player's current hero (100% external, anti-cheat safe).",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small"],
            wraplength=520,
            justify="left",
        ).pack(anchor="w", pady=(2, 0))

        self._scan_toggle_btn = tk.Button(
            scan_card,
            text="",
            command=self._toggle_auto_scan,
            relief="flat",
            bd=0,
            padx=12,
            pady=5,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        self._scan_toggle_btn.pack(side="right", padx=(12, 0))
        self._refresh_scan_toggle_btn()

        # Ban Recommendations Visibility Card
        ban_card = tk.Frame(
            frame,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            padx=18,
            pady=10,
        )
        ban_card.pack(fill="x", pady=(10, 0))

        ban_left = tk.Frame(ban_card, bg=COLORS["surface"])
        ban_left.pack(side="left", fill="x", expand=True)

        tk.Label(
            ban_left,
            text="Ban Recommendations",
            bg=COLORS["surface"],
            fg=COLORS["text_primary"],
            font=self._fonts["body_b"],
        ).pack(anchor="w")

        tk.Label(
            ban_left,
            text="Show Top 4 Bans, Counter Picks, and Ban Decision Details (including Head-to-Head conflicts) in the live lobby view.",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small"],
            wraplength=520,
            justify="left",
        ).pack(anchor="w", pady=(2, 0))

        self._ban_recs_toggle_btn = tk.Button(
            ban_card,
            text="",
            command=self._toggle_ban_recommendations,
            relief="flat",
            bd=0,
            padx=12,
            pady=5,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        self._ban_recs_toggle_btn.pack(side="right", padx=(12, 0))
        self._refresh_ban_recs_toggle_btn()

        # Interface Text Size Card
        card = tk.Frame(
            frame,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            padx=18,
            pady=14,
        )
        card.pack(fill="x", pady=(10, 0))

        top_row = tk.Frame(card, bg=COLORS["surface"])
        top_row.pack(fill="x")

        left_lbls = tk.Frame(top_row, bg=COLORS["surface"])
        left_lbls.pack(side="left", fill="x", expand=True)

        tk.Label(
            left_lbls,
            text="Interface Text Size",
            bg=COLORS["surface"],
            fg=COLORS["text_primary"],
            font=self._fonts["h2"],
        ).pack(anchor="w")

        tk.Label(
            left_lbls,
            text="Scales fonts and row spacing across the header, team tables, ban cards, and head-to-head panels.",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small"],
        ).pack(anchor="w", pady=(2, 0))

        pct_holder = tk.Frame(top_row, bg=COLORS["surface"], width=84, height=34)
        pct_holder.pack(side="right", padx=(12, 0))
        pct_holder.pack_propagate(False)
        self._text_pct_lbl = tk.Label(
            pct_holder,
            text=f"{round(self._draft.text_scale * 100)}%",
            bg=COLORS["surface"],
            fg=COLORS["self_gold"],
            font=("Segoe UI Semibold", 16),
            anchor="e",
        )
        self._text_pct_lbl.pack(fill="both", expand=True)

        slider_row = tk.Frame(card, bg=COLORS["surface"])
        slider_row.pack(fill="x", pady=(12, 10))

        tk.Label(
            slider_row,
            text="80%",
            bg=COLORS["surface"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["small_b"],
        ).pack(side="left", padx=(0, 8))

        self._text_slider = DarkSlider(
            slider_row,
            min_val=int(round(TEXT_SCALE_MIN * 100)),
            max_val=int(round(TEXT_SCALE_MAX * 100)),
            value=int(round(self._draft.text_scale * 100)),
            step=5,
            accent=COLORS["self_gold"],
            bg=COLORS["surface"],
            width=420,
            height=28,
            on_change=self._on_text_slider_changed,
        )
        self._text_slider.pack(side="left", fill="x", expand=True)

        tk.Label(
            slider_row,
            text="150%",
            bg=COLORS["surface"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["small_b"],
        ).pack(side="left", padx=(8, 0))

        presets_row = tk.Frame(card, bg=COLORS["surface"])
        presets_row.pack(fill="x", pady=(2, 0))
        tk.Label(
            presets_row,
            text="Presets:",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small_b"],
        ).pack(side="left", padx=(0, 8))

        self._text_preset_btns: Dict[int, tk.Button] = {}
        for label, pct in (
            ("Compact (85%)", 85),
            ("Default (100%)", 100),
            ("Medium (115%)", 115),
            ("Large (130%)", 130),
            ("XL (145%)", 145),
        ):
            btn = tk.Button(
                presets_row,
                text=label,
                command=lambda p=pct: self._apply_text_pct(p),
                relief="flat",
                bd=0,
                padx=10,
                pady=4,
                font=self._fonts["small_b"],
                cursor="hand2",
            )
            btn.pack(side="left", padx=(0, 6))
            self._text_preset_btns[pct] = btn

        # Live Preview Card
        preview_card = tk.Frame(
            frame,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            padx=18,
            pady=12,
        )
        preview_card.pack(fill="both", expand=True, pady=(10, 0))

        tk.Label(
            preview_card,
            text="LIVE PREVIEW",
            bg=COLORS["surface"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["tiny_b"],
        ).pack(anchor="w", pady=(0, 8))

        self._preview_canvas = tk.Canvas(
            preview_card,
            bg=COLORS["bg"],
            height=190,
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            bd=0,
        )
        self._preview_canvas.pack(fill="both", expand=True)
        self._preview_canvas.bind("<Configure>", lambda _e: self._redraw_text_preview())

        self._bind_mousewheel_recursive(self._g_inner, self._on_general_mousewheel)
        self._refresh_text_controls()

    def _on_general_canvas_configure(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        w = max(400, event.width)
        self._g_canvas.itemconfigure(self._g_win_id, width=w)
        self._sync_general_scroll()

    def _sync_general_scroll(self) -> None:
        try:
            self._g_canvas.configure(scrollregion=self._g_canvas.bbox("all"))
            lo, hi = self._g_canvas.yview()
            self._g_scroll.set(lo, hi)
        except tk.TclError:
            pass

    def _on_general_mousewheel(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._active_tab != "general":
            return
        if not self._g_scroll.scrollable:
            return
        units = -int(round(event.delta / 40.0))
        self._g_canvas.yview_scroll(units, "units")
        self._sync_general_scroll()

    def _on_text_slider_changed(self, val: float) -> None:
        self._draft.text_scale = round(max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, val / 100.0)), 2)
        self._refresh_text_controls()
        self._schedule_live_preview()

    def _apply_text_pct(self, pct: int) -> None:
        self._text_slider.set(pct, notify=False)
        self._draft.text_scale = round(pct / 100.0, 2)
        self._refresh_text_controls()
        self._schedule_live_preview()

    def _toggle_auto_scan(self) -> None:
        self._draft.auto_scan_scoreboard = not self._draft.auto_scan_scoreboard
        self._refresh_scan_toggle_btn()
        self._schedule_live_preview()

    def _toggle_ban_recommendations(self) -> None:
        self._draft.show_ban_recommendations = not self._draft.show_ban_recommendations
        self._refresh_ban_recs_toggle_btn()
        self._schedule_live_preview()

    def _refresh_ban_recs_toggle_btn(self) -> None:
        if not hasattr(self, "_ban_recs_toggle_btn"):
            return
        if self._draft.show_ban_recommendations:
            self._ban_recs_toggle_btn.configure(text="Ban Recommendations: ON")
            set_button_colors(
                self._ban_recs_toggle_btn,
                bg="#1D3624",
                fg=COLORS["green"],
                hover_bg="#274A31",
                hover_fg="#6EE771",
            )
        else:
            self._ban_recs_toggle_btn.configure(text="Ban Recommendations: OFF")
            set_button_colors(
                self._ban_recs_toggle_btn,
                bg=COLORS["surface_alt"],
                fg=COLORS["text_secondary"],
                hover_bg="#2B3447",
                hover_fg=COLORS["text_primary"],
            )

    def _refresh_scan_toggle_btn(self) -> None:
        if not hasattr(self, "_scan_toggle_btn"):
            return
        if self._draft.auto_scan_scoreboard:
            self._scan_toggle_btn.configure(text="Auto-Scan on Tab: ON")
            set_button_colors(
                self._scan_toggle_btn,
                bg="#1D3624",
                fg=COLORS["green"],
                hover_bg="#274A31",
                hover_fg="#6EE771",
            )
        else:
            self._scan_toggle_btn.configure(text="Auto-Scan on Tab: OFF")
            set_button_colors(
                self._scan_toggle_btn,
                bg=COLORS["surface_alt"],
                fg=COLORS["text_secondary"],
                hover_bg="#2B3447",
                hover_fg=COLORS["text_primary"],
            )

    def _refresh_text_controls(self) -> None:
        pct = int(round(self._draft.text_scale * 100))
        self._text_pct_lbl.configure(text=f"{pct}%")
        for p, btn in self._text_preset_btns.items():
            if p == pct:
                set_button_colors(
                    btn,
                    bg="#332B14",
                    fg=COLORS["self_gold"],
                    hover_bg="#473B1C",
                    hover_fg="#FFE594",
                )
            else:
                set_button_colors(
                    btn,
                    bg=COLORS["surface_alt"],
                    fg=COLORS["text_secondary"],
                    hover_bg="#2B3447",
                    hover_fg=COLORS["text_primary"],
                )
        self._redraw_text_preview()

    def _redraw_text_preview(self) -> None:
        c = self._preview_canvas
        c.delete("all")
        w = max(420, c.winfo_width())
        s = self._draft.text_scale

        def fsize(base: int) -> int:
            return max(6, int(round(base * s)))

        f_h2 = ("Segoe UI Semibold", fsize(11))
        f_h3 = ("Segoe UI Semibold", fsize(10))
        f_body_b = ("Segoe UI Semibold", fsize(9))
        f_body = ("Segoe UI", fsize(9))
        f_small_b = ("Segoe UI Semibold", fsize(8))
        f_small = ("Segoe UI", fsize(8))
        f_tiny_b = ("Segoe UI Semibold", fsize(7))

        pad = 14
        row_h = max(32, int(round(36 * s)))
        hdr_h = max(24, int(round(28 * s)))

        y = 12
        card_w = w - 2 * pad
        c.create_rectangle(pad, y, pad + card_w, y + hdr_h + 2 * row_h + 4, fill=COLORS["surface"], outline=COLORS["border"])
        c.create_rectangle(pad + 1, y + 1, pad + card_w - 1, y + 3, fill=COLORS["team2_accent"], outline="")
        c.create_rectangle(pad + 1, y + 3, pad + card_w - 1, y + 3 + hdr_h, fill=COLORS["header"], outline="")
        c.create_text(pad + 12, y + 3 + hdr_h // 2, text="Enemy Team   Avg 4940 (+85)", fill=COLORS["text_primary"], font=f_h3, anchor="w")
        c.create_text(pad + int(card_w * 0.56), y + 3 + hdr_h // 2, text="Comp WR", fill=COLORS["text_secondary"], font=f_small_b, anchor="center")
        c.create_text(pad + int(card_w * 0.78), y + 3 + hdr_h // 2, text="Ban Equity", fill=COLORS["text_secondary"], font=f_small_b, anchor="center")

        rows = [
            ("EnemyHelaOTP", "Eternity · S10.5", "74%", "28W-10L", "86", COLORS["red"], COLORS["surface"]),
            ("DiveMain99", "Celestial 2", "58%", "22W-16L", "71", COLORS["orange"], COLORS["surface_alt"]),
        ]
        ry = y + 4 + hdr_h
        for name, rank_txt, wr_txt, wl_txt, eq_txt, eq_col, rbg in rows:
            c.create_rectangle(pad + 1, ry, pad + card_w - 1, ry + row_h, fill=rbg, outline="")
            c.create_text(pad + 14, ry + row_h * 0.34, text=name, fill=COLORS["text_primary"], font=f_body_b, anchor="w")
            c.create_text(pad + 14, ry + row_h * 0.72, text=rank_txt, fill=COLORS["self_gold"] if "Eternity" in rank_txt else COLORS["text_secondary"], font=f_small, anchor="w")
            c.create_text(pad + int(card_w * 0.56), ry + row_h * 0.34, text=wr_txt, fill=COLORS["green"], font=f_body_b, anchor="center")
            c.create_text(pad + int(card_w * 0.56), ry + row_h * 0.72, text=wl_txt, fill=COLORS["text_secondary"], font=f_tiny_b, anchor="center")
            c.create_text(pad + int(card_w * 0.78), ry + row_h * 0.50, text=eq_txt, fill=eq_col, font=f_h2, anchor="center")
            ry += row_h

        note_y = ry + 16
        c.create_text(
            pad + 2, note_y,
            text="BAN #1 Hela  ·  Peak Eternity · Comp 74% (38G) · Season 62% PR · 78% WR",
            fill=COLORS["text_secondary"], font=f_body, anchor="w",
        )

    # ------------------------------------------------------------------
    # Tab 2: Ban Weights
    # ------------------------------------------------------------------

    def _build_weights_tab(self) -> None:
        frame = tk.Frame(self._body_host, bg=COLORS["bg"])
        self._tab_frames["weights"] = frame

        self._w_canvas = tk.Canvas(frame, bg=COLORS["bg"], highlightthickness=0, bd=0)
        self._w_scroll = CustomScrollbar(frame, command=self._w_canvas.yview, width=12, bg=COLORS["bg"])
        self._w_canvas.configure(yscrollcommand=self._w_scroll.set)
        self._w_scroll.pack(side="right", fill="y")
        self._w_canvas.pack(side="left", fill="both", expand=True)

        self._w_inner = tk.Frame(self._w_canvas, bg=COLORS["bg"], padx=16, pady=12)
        self._w_win_id = self._w_canvas.create_window((0, 0), window=self._w_inner, anchor="nw")

        self._w_inner.bind("<Configure>", lambda _e: self._sync_weights_scroll())
        self._w_canvas.bind("<Configure>", self._on_weights_canvas_configure)
        self._w_canvas.bind("<MouseWheel>", self._on_weights_mousewheel)

        # Presets + Reset strip
        top_strip = tk.Frame(self._w_inner, bg=COLORS["bg"])
        top_strip.pack(fill="x", pady=(0, 10))

        tk.Label(
            top_strip,
            text="Presets:",
            bg=COLORS["bg"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small_b"],
        ).pack(side="left", padx=(0, 8))

        self._weight_preset_btns: List[Tuple[tk.Button, BanWeights]] = []
        for pname, pweights in WEIGHT_PRESETS:
            pbtn = tk.Button(
                top_strip,
                text=pname,
                command=lambda pw=pweights: self._apply_weight_preset(pw),
                relief="flat",
                bd=0,
                padx=9,
                pady=4,
                font=self._fonts["small_b"],
                cursor="hand2",
            )
            pbtn.pack(side="left", padx=(0, 6))
            self._weight_preset_btns.append((pbtn, pweights))

        reset_w_btn = tk.Button(
            top_strip,
            text="Reset Weights",
            command=lambda: self._apply_weight_preset(BanWeights(), reset_h2h=True),
            relief="flat",
            bd=0,
            padx=9,
            pady=4,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            reset_w_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            hover_bg="#3A1E24",
            hover_fg=COLORS["error_fg"],
        )
        reset_w_btn.pack(side="right")

        # 2-Step Formula Overview Banner explaining how Step 1 and Step 2 combine into Final Ban Equity
        formula_card = tk.Frame(
            self._w_inner,
            bg="#131926",
            highlightthickness=1,
            highlightbackground="#28344B",
            padx=14,
            pady=10,
        )
        formula_card.pack(fill="x", pady=(0, 12))

        tk.Label(
            formula_card,
            text="HOW BAN SCORE IS CALCULATED (2-STEP PIPELINE)",
            bg="#131926",
            fg=COLORS["self_gold"],
            font=self._fonts["tiny_b"],
        ).pack(anchor="w")

        self._formula_summary_lbl = tk.Label(
            formula_card,
            text="",
            bg="#131926",
            fg=COLORS["text_primary"],
            font=self._fonts["small_b"],
            anchor="w",
            justify="left",
        )
        self._formula_summary_lbl.pack(anchor="w", pady=(3, 0))

        self._formula_sub_lbl = tk.Label(
            formula_card,
            text="Step 1 scores each player's 0–100 Hero Rating (normalized to 100%). Step 2 splits Final Ban Equity across Hero Rating, Enemy Dropoff, Enhanced Team-Ups, and Ally Cost (also normalized to 100%).",
            bg="#131926",
            fg=COLORS["text_secondary"],
            font=self._fonts["tiny"],
            anchor="w",
            justify="left",
            wraplength=760,
        )
        self._formula_sub_lbl.pack(anchor="w", pady=(2, 0))

        # Card 1: Step 1 — Core Player & Hero Rating Statistics
        core_card = tk.Frame(
            self._w_inner,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            padx=14,
            pady=12,
        )
        core_card.pack(fill="x", pady=(0, 12))

        tk.Label(
            core_card,
            text="Step 1 · Player & Hero Rating Weights (Normalized to 100%)",
            bg=COLORS["surface"],
            fg=COLORS["text_primary"],
            font=self._fonts["h2"],
        ).pack(anchor="w")
        tk.Label(
            core_card,
            text="Determines each player's 0–100 Hero Rating, which feeds into Step 2's Hero Rating pillar and backup dropoff calculations.",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small"],
        ).pack(anchor="w", pady=(1, 8))

        self._dist_bar = tk.Canvas(core_card, height=12, bg=COLORS["bg"], highlightthickness=0, bd=0)
        self._dist_bar.pack(fill="x", pady=(0, 10))
        self._dist_bar.bind("<Configure>", lambda _e: self._redraw_dist_bar())

        self._core_weight_specs: Tuple[Tuple[str, str, str, str], ...] = (
            ("peak_rank", "Peak Rank (All Seasons)", "Highest career rank relative to lobby median + absolute tier", "#FFD970"),
            ("comp_winrate", "Competitive Win Rate", "Overall seasonal comp win rate (weighted by games played)", "#4AAC4D"),
            ("hero_winrate", "Individual Hero Win Rate", "Win rate on the specific hero across season & recent games", "#F87171"),
            ("hero_playrate", "Individual Hero Play Rate", "Share of games played on this hero (one-trick / main frequency)", "#38BDF8"),
            ("party_status", "Party / Stack Status", "Extra priority against enemies queued together in a party", "#A78BFA"),
            ("win_loss_streak", "Current Win / Loss Streak", "Momentum bonus on win streaks and mild dip on loss streaks", "#FB923C"),
        )

        self._core_sliders: Dict[str, DarkSlider] = {}
        self._core_val_labels: Dict[str, tk.Label] = {}

        # Fixed-pixel grid columns eliminate ANY horizontal shifting while dragging sliders!
        for field_name, title, desc, color in self._core_weight_specs:
            row = tk.Frame(core_card, bg=COLORS["surface"])
            row.pack(fill="x", pady=5)
            row.columnconfigure(0, weight=1, minsize=240)
            row.columnconfigure(1, weight=0, minsize=230)
            row.columnconfigure(2, weight=0, minsize=184)

            info = tk.Frame(row, bg=COLORS["surface"])
            info.grid(row=0, column=0, sticky="ew")

            hdr_r = tk.Frame(info, bg=COLORS["surface"])
            hdr_r.pack(anchor="w")

            dot = tk.Canvas(hdr_r, width=9, height=9, bg=COLORS["surface"], highlightthickness=0, bd=0)
            dot.create_oval(1, 1, 8, 8, fill=color, outline="")
            dot.pack(side="left", padx=(0, 6))

            tk.Label(
                hdr_r,
                text=title,
                bg=COLORS["surface"],
                fg=COLORS["text_primary"],
                font=self._fonts["body_b"],
            ).pack(side="left")

            tk.Label(
                info,
                text=desc,
                bg=COLORS["surface"],
                fg=COLORS["text_tertiary"],
                font=self._fonts["tiny"],
            ).pack(anchor="w", padx=(15, 0))

            slider_wrap = tk.Frame(row, bg=COLORS["surface"], width=230, height=28)
            slider_wrap.grid(row=0, column=1, sticky="ew")
            slider_wrap.pack_propagate(False)
            slider = DarkSlider(
                slider_wrap,
                min_val=0.0,
                max_val=100.0,
                value=float(getattr(self._draft.ban_weights, field_name)),
                step=0.5,
                accent=color,
                bg=COLORS["surface"],
                width=210,
                height=24,
                on_change=lambda v, fn=field_name: self._on_core_weight_changed(fn, v),
            )
            slider.pack(fill="x", padx=10, pady=2)
            self._core_sliders[field_name] = slider

            val_wrap = tk.Frame(row, bg=COLORS["surface"], width=184, height=28)
            val_wrap.grid(row=0, column=2, sticky="e")
            val_wrap.pack_propagate(False)
            lbl = tk.Label(
                val_wrap,
                text="",
                anchor="e",
                bg=COLORS["surface"],
                fg=color,
                font=self._fonts["small_b"],
            )
            lbl.pack(fill="both", expand=True)
            self._core_val_labels[field_name] = lbl

            # Place Recent Games Blend directly below the Win Rate sliders (Competitive WR + Individual Hero WR)
            if field_name == "hero_winrate":
                blend_bg = "#131823"
                blend_row = tk.Frame(
                    core_card,
                    bg=blend_bg,
                    highlightthickness=1,
                    highlightbackground="#222A3C",
                    padx=8,
                    pady=5,
                )
                blend_row.pack(fill="x", pady=(2, 6))
                blend_row.columnconfigure(0, weight=1, minsize=231)
                blend_row.columnconfigure(1, weight=0, minsize=230)
                blend_row.columnconfigure(2, weight=0, minsize=175)

                b_info = tk.Frame(blend_row, bg=blend_bg)
                b_info.grid(row=0, column=0, sticky="ew")

                tk.Label(
                    b_info,
                    text="↳ Recent Games Blend (Season vs. Recent)",
                    bg=blend_bg,
                    fg="#7DD3FC",
                    font=self._fonts["small_b"],
                ).pack(anchor="w")

                tk.Label(
                    b_info,
                    text="Controls how Individual Hero WR & Play Rate balance recent matches vs. full season (0% = season only)",
                    bg=blend_bg,
                    fg=COLORS["text_tertiary"],
                    font=self._fonts["tiny"],
                ).pack(anchor="w", padx=(12, 0))

                b_slider_wrap = tk.Frame(blend_row, bg=blend_bg, width=230, height=28)
                b_slider_wrap.grid(row=0, column=1, sticky="ew")
                b_slider_wrap.pack_propagate(False)
                self._recent_blend_slider = DarkSlider(
                    b_slider_wrap,
                    min_val=0.0,
                    max_val=100.0,
                    value=float(self._draft.ban_weights.recent_games_share) * 100.0,
                    step=5.0,
                    accent="#38BDF8",
                    bg=blend_bg,
                    width=210,
                    height=24,
                    on_change=self._on_recent_blend_changed,
                )
                self._recent_blend_slider.pack(fill="x", padx=10, pady=2)

                b_val_wrap = tk.Frame(blend_row, bg=blend_bg, width=175, height=34)
                b_val_wrap.grid(row=0, column=2, sticky="e")
                b_val_wrap.pack_propagate(False)
                self._recent_blend_val_lbl = tk.Label(
                    b_val_wrap,
                    text="",
                    anchor="e",
                    bg=blend_bg,
                    fg="#38BDF8",
                    font=self._fonts["small_b"],
                )
                self._recent_blend_val_lbl.pack(fill="x")
                self._recent_blend_sub_lbl = tk.Label(
                    b_val_wrap,
                    text="",
                    anchor="e",
                    bg=blend_bg,
                    fg=COLORS["text_tertiary"],
                    font=self._fonts["tiny"],
                )
                self._recent_blend_sub_lbl.pack(fill="x")

        # Card 2: Step 2 — Final Ban Equity Split (Normalized to 100%)
        strat_card = tk.Frame(
            self._w_inner,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            padx=14,
            pady=12,
        )
        strat_card.pack(fill="x")

        tk.Label(
            strat_card,
            text="Step 2 · Final Ban Equity Split (Normalized to 100%)",
            bg=COLORS["surface"],
            fg=COLORS["text_primary"],
            font=self._fonts["h2"],
        ).pack(anchor="w")
        tk.Label(
            strat_card,
            text="Adjust how Final Ban Equity is split between Step 1 Hero Rating, Enemy Dropoff, Enhanced Team-Ups, and Ally Cost.",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small"],
        ).pack(anchor="w", pady=(1, 8))

        self._equity_dist_bar = tk.Canvas(strat_card, height=12, bg=COLORS["bg"], highlightthickness=0, bd=0)
        self._equity_dist_bar.pack(fill="x", pady=(0, 10))
        self._equity_dist_bar.bind("<Configure>", lambda _e: self._redraw_dist_bars())

        self._equity_specs: Tuple[Tuple[str, str, str, str], ...] = (
            (
                "hero_rating_weight",
                "Hero Rating (From Step 1)",
                "Base carry threat from Step 1's 0–100 Player & Hero Rating (default 50% → 0.80×)",
                "#60A5FA",
            ),
            (
                "enemy_dropoff",
                "Enemy Dropoff (OTP Impact)",
                "Bonus priority for banning one-tricks whose rating drops sharply on backup heroes (default 20% → 0.50×)",
                "#F87171",
            ),
            (
                "enhanced_teamup",
                "Enhanced Team-Ups (Enemy Pairs)",
                "Bonus priority when 2 high-rated enemies unlock an enhanced team-up (default 10% → up to +9.5)",
                "#2DD4BF",
            ),
            (
                "ally_protection",
                "Ally Cost (Teammate Protection)",
                "Penalty for banning heroes your own teammates play (default 20% → 1.00×; 0 = ignore allies)",
                "#4AAC4D",
            ),
        )

        self._equity_sliders: Dict[str, DarkSlider] = {}
        self._equity_val_labels: Dict[str, tk.Label] = {}
        self._equity_impact_labels: Dict[str, tk.Label] = {}

        for field_name, title, desc, color in self._equity_specs:
            row = tk.Frame(strat_card, bg=COLORS["surface"])
            row.pack(fill="x", pady=6)
            row.columnconfigure(0, weight=1, minsize=240)
            row.columnconfigure(1, weight=0, minsize=230)
            row.columnconfigure(2, weight=0, minsize=184)

            info = tk.Frame(row, bg=COLORS["surface"])
            info.grid(row=0, column=0, sticky="ew")

            hdr_r = tk.Frame(info, bg=COLORS["surface"])
            hdr_r.pack(anchor="w")

            dot = tk.Canvas(hdr_r, width=9, height=9, bg=COLORS["surface"], highlightthickness=0, bd=0)
            dot.create_oval(1, 1, 8, 8, fill=color, outline="")
            dot.pack(side="left", padx=(0, 6))

            tk.Label(
                hdr_r,
                text=title,
                bg=COLORS["surface"],
                fg=COLORS["text_primary"],
                font=self._fonts["body_b"],
            ).pack(side="left")

            tk.Label(
                info,
                text=desc,
                bg=COLORS["surface"],
                fg=COLORS["text_tertiary"],
                font=self._fonts["tiny"],
            ).pack(anchor="w", padx=(15, 0))

            slider_wrap = tk.Frame(row, bg=COLORS["surface"], width=230, height=32)
            slider_wrap.grid(row=0, column=1, sticky="ew")
            slider_wrap.pack_propagate(False)
            slider = DarkSlider(
                slider_wrap,
                min_val=0.0,
                max_val=100.0,
                value=float(getattr(self._draft.ban_weights, field_name)),
                step=0.5,
                accent=color,
                bg=COLORS["surface"],
                width=210,
                height=24,
                on_change=lambda v, fn=field_name: self._on_equity_weight_changed(fn, v),
            )
            slider.pack(fill="x", padx=10, pady=4)
            self._equity_sliders[field_name] = slider

            val_wrap = tk.Frame(row, bg=COLORS["surface"], width=184, height=34)
            val_wrap.grid(row=0, column=2, sticky="e")
            val_wrap.pack_propagate(False)

            lbl = tk.Label(
                val_wrap,
                text="",
                anchor="e",
                bg=COLORS["surface"],
                fg=color,
                font=self._fonts["small_b"],
            )
            lbl.pack(fill="x")
            self._equity_val_labels[field_name] = lbl

            imp_lbl = tk.Label(
                val_wrap,
                text="",
                anchor="e",
                bg=COLORS["surface"],
                fg=COLORS["text_tertiary"],
                font=self._fonts["tiny"],
            )
            imp_lbl.pack(fill="x")
            self._equity_impact_labels[field_name] = imp_lbl

            # Place Enemy Displayed Top Heroes Only toggle directly below Step 2 Hero Rating
            if field_name == "hero_rating_weight":
                top_bg = "#131823"
                top_row = tk.Frame(
                    strat_card,
                    bg=top_bg,
                    highlightthickness=1,
                    highlightbackground="#222A3C",
                    padx=8,
                    pady=6,
                )
                top_row.pack(fill="x", pady=(2, 6))
                top_row.columnconfigure(0, weight=1, minsize=231)
                top_row.columnconfigure(1, weight=0, minsize=230)
                top_row.columnconfigure(2, weight=0, minsize=175)

                t_info = tk.Frame(top_row, bg=top_bg)
                t_info.grid(row=0, column=0, sticky="ew")

                tk.Label(
                    t_info,
                    text="↳ Enemy Displayed Top Heroes Only",
                    bg=top_bg,
                    fg="#93C5FD",
                    font=self._fonts["small_b"],
                ).pack(anchor="w")

                tk.Label(
                    t_info,
                    text="Only recommend bans for heroes shown in the enemies' Top Heroes column",
                    bg=top_bg,
                    fg=COLORS["text_tertiary"],
                    font=self._fonts["tiny"],
                ).pack(anchor="w", padx=(12, 0))

                t_ctrl_wrap = tk.Frame(top_row, bg=top_bg, width=230, height=30)
                t_ctrl_wrap.grid(row=0, column=1, sticky="ew")
                t_ctrl_wrap.pack_propagate(False)

                self._top_heroes_only_btn = tk.Button(
                    t_ctrl_wrap,
                    text="",
                    command=self._toggle_only_displayed_top_heroes,
                    relief="flat",
                    bd=0,
                    padx=12,
                    pady=3,
                    font=self._fonts["small_b"],
                    cursor="hand2",
                )
                self._top_heroes_only_btn.pack(anchor="center", pady=2)

                t_val_wrap = tk.Frame(top_row, bg=top_bg, width=175, height=34)
                t_val_wrap.grid(row=0, column=2, sticky="e")
                t_val_wrap.pack_propagate(False)

                self._top_heroes_only_val_lbl = tk.Label(
                    t_val_wrap,
                    text="",
                    anchor="e",
                    bg=top_bg,
                    fg="#60A5FA",
                    font=self._fonts["small_b"],
                )
                self._top_heroes_only_val_lbl.pack(fill="x")
                self._top_heroes_only_sub_lbl = tk.Label(
                    t_val_wrap,
                    text="",
                    anchor="e",
                    bg=top_bg,
                    fg=COLORS["text_tertiary"],
                    font=self._fonts["tiny"],
                )
                self._top_heroes_only_sub_lbl.pack(fill="x")

            # Place Max Head-to-Heads Per Player input directly beneath Ally Cost (Teammate Protection)
            if field_name == "ally_protection":
                h2h_bg = "#131823"
                h2h_row = tk.Frame(
                    strat_card,
                    bg=h2h_bg,
                    highlightthickness=1,
                    highlightbackground="#222A3C",
                    padx=8,
                    pady=6,
                )
                h2h_row.pack(fill="x", pady=(2, 4))
                h2h_row.columnconfigure(0, weight=1, minsize=231)
                h2h_row.columnconfigure(1, weight=0, minsize=230)
                h2h_row.columnconfigure(2, weight=0, minsize=175)

                h_info = tk.Frame(h2h_row, bg=h2h_bg)
                h_info.grid(row=0, column=0, sticky="ew")

                tk.Label(
                    h_info,
                    text="↳ Max Head-to-Heads Per Player",
                    bg=h2h_bg,
                    fg="#86EFAC",
                    font=self._fonts["small_b"],
                ).pack(anchor="w")

                tk.Label(
                    h_info,
                    text="Caps H2H matchups per teammate, chosen by largest rating gap vs. any enemy (0 = disable H2H)",
                    bg=h2h_bg,
                    fg=COLORS["text_tertiary"],
                    font=self._fonts["tiny"],
                ).pack(anchor="w", padx=(12, 0))

                ctrl_wrap = tk.Frame(h2h_row, bg=h2h_bg, width=230, height=30)
                ctrl_wrap.grid(row=0, column=1, sticky="ew")
                ctrl_wrap.pack_propagate(False)

                ctrl_inner = tk.Frame(ctrl_wrap, bg=h2h_bg)
                ctrl_inner.pack(anchor="center", pady=2)

                self._h2h_dec_btn = tk.Button(
                    ctrl_inner,
                    text="−",
                    command=lambda: self._step_max_h2h(-1),
                    relief="flat",
                    bd=0,
                    width=3,
                    pady=1,
                    font=self._fonts["body_b"],
                    cursor="hand2",
                )
                set_button_colors(
                    self._h2h_dec_btn,
                    bg=COLORS["surface_alt"],
                    fg=COLORS["text_primary"],
                    hover_bg="#2B3447",
                    hover_fg="#FFFFFF",
                )
                self._h2h_dec_btn.pack(side="left", padx=(0, 6))

                self._h2h_var = tk.StringVar(value=str(self._draft.ban_weights.max_h2h_per_player))
                self._h2h_syncing = False
                self._h2h_var.trace_add("write", self._on_max_h2h_text_changed)

                vcmd = (self.register(self._validate_h2h_digits), "%P")
                self._h2h_entry = tk.Entry(
                    ctrl_inner,
                    textvariable=self._h2h_var,
                    validate="key",
                    validatecommand=vcmd,
                    width=5,
                    justify="center",
                    bg=COLORS["surface"],
                    fg=COLORS["text_primary"],
                    insertbackground=COLORS["text_primary"],
                    relief="flat",
                    highlightthickness=1,
                    highlightbackground=COLORS["border"],
                    highlightcolor="#4AAC4D",
                    font=self._fonts["body_b"],
                )
                self._h2h_entry.pack(side="left", ipady=2)
                self._h2h_entry.bind("<FocusOut>", lambda _e: self._commit_max_h2h_entry())
                self._h2h_entry.bind("<Return>", lambda _e: self._commit_max_h2h_entry())

                self._h2h_inc_btn = tk.Button(
                    ctrl_inner,
                    text="+",
                    command=lambda: self._step_max_h2h(1),
                    relief="flat",
                    bd=0,
                    width=3,
                    pady=1,
                    font=self._fonts["body_b"],
                    cursor="hand2",
                )
                set_button_colors(
                    self._h2h_inc_btn,
                    bg=COLORS["surface_alt"],
                    fg=COLORS["text_primary"],
                    hover_bg="#2B3447",
                    hover_fg="#FFFFFF",
                )
                self._h2h_inc_btn.pack(side="left", padx=(6, 0))

                h_val_wrap = tk.Frame(h2h_row, bg=h2h_bg, width=175, height=34)
                h_val_wrap.grid(row=0, column=2, sticky="e")
                h_val_wrap.pack_propagate(False)

                self._h2h_val_lbl = tk.Label(
                    h_val_wrap,
                    text="",
                    anchor="e",
                    bg=h2h_bg,
                    fg="#4AAC4D",
                    font=self._fonts["small_b"],
                )
                self._h2h_val_lbl.pack(fill="x")
                self._h2h_sub_lbl = tk.Label(
                    h_val_wrap,
                    text="Default: 1 per player",
                    anchor="e",
                    bg=h2h_bg,
                    fg=COLORS["text_tertiary"],
                    font=self._fonts["tiny"],
                )
                self._h2h_sub_lbl.pack(fill="x")

                # Teammate Hover Handling (Pick/Ban Phase) right below Max H2H Per Player
                hover_row = tk.Frame(
                    strat_card,
                    bg=h2h_bg,
                    highlightthickness=1,
                    highlightbackground="#222A3C",
                    padx=8,
                    pady=6,
                )
                hover_row.pack(fill="x", pady=(2, 4))
                hover_row.columnconfigure(0, weight=1, minsize=220)
                hover_row.columnconfigure(1, weight=0, minsize=250)
                hover_row.columnconfigure(2, weight=0, minsize=165)

                hv_info = tk.Frame(hover_row, bg=h2h_bg)
                hv_info.grid(row=0, column=0, sticky="ew")

                tk.Label(
                    hv_info,
                    text="↳ Teammate Hovers (Pick/Ban Phase)",
                    bg=h2h_bg,
                    fg="#FBBF24",
                    font=self._fonts["small_b"],
                ).pack(anchor="w")

                tk.Label(
                    hv_info,
                    text="How recommended bans handle heroes your teammates hover during Pick/Ban",
                    bg=h2h_bg,
                    fg=COLORS["text_tertiary"],
                    font=self._fonts["tiny"],
                ).pack(anchor="w", padx=(12, 0))

                hv_btns_wrap = tk.Frame(hover_row, bg=h2h_bg)
                hv_btns_wrap.grid(row=0, column=1, sticky="ew")

                hv_btns_inner = tk.Frame(hv_btns_wrap, bg=h2h_bg)
                hv_btns_inner.pack(anchor="center", pady=2)

                self._hover_mode_btns: Dict[str, tk.Button] = {}
                for mode_key, mode_lbl in (
                    ("avoid", "Don't Ban"),
                    ("warn", "Warn Icon"),
                    ("ignore", "Ignore"),
                ):
                    mbtn = tk.Button(
                        hv_btns_inner,
                        text=mode_lbl,
                        command=lambda mk=mode_key: self._set_teammate_hover_mode(mk),
                        relief="flat",
                        bd=0,
                        padx=8,
                        pady=3,
                        font=self._fonts["small_b"],
                        cursor="hand2",
                    )
                    mbtn.pack(side="left", padx=(0, 5))
                    self._hover_mode_btns[mode_key] = mbtn

                hv_val_wrap = tk.Frame(hover_row, bg=h2h_bg, width=165, height=34)
                hv_val_wrap.grid(row=0, column=2, sticky="e")
                hv_val_wrap.pack_propagate(False)

                self._hover_mode_val_lbl = tk.Label(
                    hv_val_wrap,
                    text="",
                    anchor="e",
                    bg=h2h_bg,
                    fg=COLORS["amber_fg"],
                    font=self._fonts["small_b"],
                )
                self._hover_mode_val_lbl.pack(fill="x")
                self._hover_mode_sub_lbl = tk.Label(
                    hv_val_wrap,
                    text="",
                    anchor="e",
                    bg=h2h_bg,
                    fg=COLORS["text_tertiary"],
                    font=self._fonts["tiny"],
                )
                self._hover_mode_sub_lbl.pack(fill="x")

        self._bind_mousewheel_recursive(self._w_inner, self._on_weights_mousewheel)
        self._refresh_weight_readouts()

    def _on_weights_canvas_configure(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        w = max(400, event.width)
        self._w_canvas.itemconfigure(self._w_win_id, width=w)
        try:
            wrap = max(360, w - 64)
            self._formula_summary_lbl.configure(wraplength=wrap)
            self._formula_sub_lbl.configure(wraplength=wrap)
        except tk.TclError:
            pass
        self._sync_weights_scroll()

    def _sync_weights_scroll(self) -> None:
        try:
            self._w_canvas.configure(scrollregion=self._w_canvas.bbox("all"))
            lo, hi = self._w_canvas.yview()
            self._w_scroll.set(lo, hi)
        except tk.TclError:
            pass

    def _on_weights_mousewheel(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._active_tab != "weights":
            return
        units = -int(round(event.delta / 40.0))
        self._w_canvas.yview_scroll(units, "units")
        self._sync_weights_scroll()

    def _on_core_weight_changed(self, field_name: str, val: float) -> None:
        setattr(self._draft.ban_weights, field_name, round(val, 2))
        self._refresh_weight_readouts()
        self._schedule_live_preview()

    def _on_recent_blend_changed(self, pct_val: float) -> None:
        self._draft.ban_weights.recent_games_share = round(pct_val / 100.0, 3)
        self._refresh_weight_readouts()
        self._schedule_live_preview()

    def _on_equity_weight_changed(self, field_name: str, val: float) -> None:
        setattr(self._draft.ban_weights, field_name, round(val, 2))
        self._refresh_weight_readouts()
        self._schedule_live_preview()

    @staticmethod
    def _validate_h2h_digits(proposed: str) -> bool:
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 2)

    def _on_max_h2h_text_changed(self, *_args: object) -> None:
        if getattr(self, "_h2h_syncing", False):
            return
        raw = self._h2h_var.get().strip()
        if not raw or not raw.isdigit():
            return
        clamped = max(MAX_H2H_PER_PLAYER_MIN, min(MAX_H2H_PER_PLAYER_MAX, int(raw)))
        if clamped != self._draft.ban_weights.max_h2h_per_player:
            self._draft.ban_weights.max_h2h_per_player = clamped
            self._refresh_weight_readouts()
            self._schedule_live_preview()

    def _commit_max_h2h_entry(self) -> None:
        raw = self._h2h_var.get().strip()
        if raw and raw.isdigit():
            val = max(MAX_H2H_PER_PLAYER_MIN, min(MAX_H2H_PER_PLAYER_MAX, int(raw)))
        else:
            val = self._draft.ban_weights.max_h2h_per_player
        self._set_max_h2h(val)

    def _step_max_h2h(self, delta: int) -> None:
        cur = self._draft.ban_weights.max_h2h_per_player
        nxt = max(MAX_H2H_PER_PLAYER_MIN, min(MAX_H2H_PER_PLAYER_MAX, cur + delta))
        self._set_max_h2h(nxt)

    def _set_max_h2h(self, value: int) -> None:
        clamped = max(MAX_H2H_PER_PLAYER_MIN, min(MAX_H2H_PER_PLAYER_MAX, int(value)))
        changed = clamped != self._draft.ban_weights.max_h2h_per_player
        self._draft.ban_weights.max_h2h_per_player = clamped
        self._h2h_syncing = True
        try:
            self._h2h_var.set(str(clamped))
        finally:
            self._h2h_syncing = False
        self._refresh_weight_readouts()
        if changed:
            self._schedule_live_preview()

    def _set_teammate_hover_mode(self, mode: str) -> None:
        cleaned = mode if mode in ("avoid", "warn", "ignore") else DEFAULT_TEAMMATE_HOVER_MODE
        changed = cleaned != self._draft.ban_weights.teammate_hover_mode
        self._draft.ban_weights.teammate_hover_mode = cleaned
        self._refresh_weight_readouts()
        if changed:
            self._schedule_live_preview()

    def _toggle_only_displayed_top_heroes(self) -> None:
        self._draft.ban_weights.only_ban_displayed_top_heroes = (
            not self._draft.ban_weights.only_ban_displayed_top_heroes
        )
        self._refresh_weight_readouts()
        self._schedule_live_preview()

    def _apply_weight_preset(self, preset: BanWeights, reset_h2h: bool = False) -> None:
        preserved_h2h = (
            DEFAULT_MAX_H2H_PER_PLAYER
            if reset_h2h
            else self._draft.ban_weights.max_h2h_per_player
        )
        preserved_hover = (
            DEFAULT_TEAMMATE_HOVER_MODE
            if reset_h2h
            else self._draft.ban_weights.teammate_hover_mode
        )
        preserved_top_only = (
            True
            if reset_h2h
            else self._draft.ban_weights.only_ban_displayed_top_heroes
        )
        self._draft.ban_weights = BanWeights(**preset.to_dict())
        self._draft.ban_weights.max_h2h_per_player = preserved_h2h
        self._draft.ban_weights.teammate_hover_mode = preserved_hover
        self._draft.ban_weights.only_ban_displayed_top_heroes = preserved_top_only
        for fn, slider in self._core_sliders.items():
            slider.set(float(getattr(self._draft.ban_weights, fn)), notify=False)
        self._recent_blend_slider.set(float(self._draft.ban_weights.recent_games_share) * 100.0, notify=False)
        for fn, slider in self._equity_sliders.items():
            slider.set(float(getattr(self._draft.ban_weights, fn)), notify=False)
        self._h2h_syncing = True
        try:
            self._h2h_var.set(str(self._draft.ban_weights.max_h2h_per_player))
        finally:
            self._h2h_syncing = False
        self._refresh_weight_readouts()
        self._schedule_live_preview()

    def _refresh_weight_readouts(self) -> None:
        w = self._draft.ban_weights.clamped()
        norm_core = w.normalized_core()
        norm_eq = w.normalized_equity()
        hero_mult, drop_mult, tu_max, ally_mult = w.resolved_equity_multipliers()
        hero_share_pct = round(norm_core[2] + norm_core[3])

        # Step 1 readouts (shows raw, % of Step 1, and live max Ban Equity via current Step 2 hero_mult)
        for (fn, _t, _d, _c), share in zip(self._core_weight_specs, norm_core):
            raw_v = float(getattr(w, fn))
            raw_txt = f"{raw_v:.1f}".rstrip("0").rstrip(".")
            eq_pts = share * hero_mult
            eq_txt = f"{eq_pts:.1f}".rstrip("0").rstrip(".")
            self._core_val_labels[fn].configure(text=f"{raw_txt}  ({round(share)}% · up to {eq_txt} eq)")

        rec_pct = int(round(w.recent_games_share * 100.0))
        self._recent_blend_val_lbl.configure(text=f"{rec_pct}% rec / {100 - rec_pct}% ssn")
        self._recent_blend_sub_lbl.configure(text=f"Blends Hero WR+PR ({hero_share_pct}% of Step 1)")

        # Step 2 readouts (normalized % split across Hero Rating, Enemy Dropoff, Team-Up, Ally Cost)
        eq_impacts = {
            "hero_rating_weight": (
                "Off (0.00× Hero Rating)" if hero_mult <= 1e-6 else f"{hero_mult:.2f}× Hero Rating (up to {round(hero_mult * 100)} eq)"
            ),
            "enemy_dropoff": (
                "Off (+0 Ban Equity)"
                if drop_mult <= 1e-6
                else f"+{drop_mult:.2f}× drop (+{f'{20.0 * drop_mult:.1f}'.rstrip('0').rstrip('.')} / 20pt)"
            ),
            "enhanced_teamup": (
                "Off (+0 Ban Equity)"
                if tu_max <= 1e-6
                else f"Up to +{f'{tu_max:.1f}'.rstrip('0').rstrip('.')} Ban Equity"
            ),
            "ally_protection": (
                "Ignores ally overlap"
                if ally_mult <= 1e-6
                else f"-{ally_mult:.2f}× ally (-{f'{19.0 * ally_mult:.1f}'.rstrip('0').rstrip('.')} / 20pt)"
            ),
        }
        for (fn, _t, _d, _c), share in zip(self._equity_specs, norm_eq):
            raw_v = float(getattr(w, fn))
            raw_txt = f"{raw_v:.1f}".rstrip("0").rstrip(".")
            self._equity_val_labels[fn].configure(text=f"{raw_txt}  ({round(share)}%)")
            self._equity_impact_labels[fn].configure(text=eq_impacts[fn])

        if hasattr(self, "_top_heroes_only_btn"):
            if w.only_ban_displayed_top_heroes:
                self._top_heroes_only_btn.configure(text="Top Heroes Only: ON")
                set_button_colors(
                    self._top_heroes_only_btn,
                    bg="#173320",
                    fg=COLORS["green"],
                    hover_bg="#214A2E",
                    hover_fg="#6EE771",
                )
                self._top_heroes_only_val_lbl.configure(text="Displayed top heroes", fg="#60A5FA")
                self._top_heroes_only_sub_lbl.configure(text="Default: ON")
            else:
                self._top_heroes_only_btn.configure(text="Top Heroes Only: OFF")
                set_button_colors(
                    self._top_heroes_only_btn,
                    bg=COLORS["surface_alt"],
                    fg=COLORS["text_secondary"],
                    hover_bg="#2B3447",
                    hover_fg=COLORS["text_primary"],
                )
                self._top_heroes_only_val_lbl.configure(text="All enemy heroes", fg=COLORS["text_tertiary"])
                self._top_heroes_only_sub_lbl.configure(text="Includes recent & prof")

        if hasattr(self, "_h2h_val_lbl"):
            h2h_cap = w.max_h2h_per_player
            if h2h_cap <= 0:
                self._h2h_val_lbl.configure(text="0 / player (H2H off)", fg=COLORS["text_tertiary"])
            elif h2h_cap == 1:
                self._h2h_val_lbl.configure(text="1 / player (largest gap)", fg="#4AAC4D")
            else:
                self._h2h_val_lbl.configure(text=f"{h2h_cap} / player (top {h2h_cap} gaps)", fg="#4AAC4D")

        if hasattr(self, "_hover_mode_btns"):
            cur_hm = w.teammate_hover_mode
            mode_styles = {
                "avoid": ("#173320", COLORS["green"], "#214A2E", "#6EE771"),
                "warn": (COLORS["amber_bg"], COLORS["amber_fg"], "#4D3719", "#FDE68A"),
                "ignore": ("#273042", COLORS["text_primary"], "#334057", "#FFFFFF"),
            }
            for mk, mbtn in self._hover_mode_btns.items():
                if mk == cur_hm:
                    bg_c, fg_c, hbg_c, hfg_c = mode_styles[mk]
                    set_button_colors(mbtn, bg=bg_c, fg=fg_c, hover_bg=hbg_c, hover_fg=hfg_c)
                else:
                    set_button_colors(
                        mbtn,
                        bg=COLORS["surface_alt"],
                        fg=COLORS["text_secondary"],
                        hover_bg="#2B3447",
                        hover_fg=COLORS["text_primary"],
                    )
            if cur_hm == "avoid":
                self._hover_mode_val_lbl.configure(text="Don't ban hovers", fg=COLORS["green"])
                self._hover_mode_sub_lbl.configure(text="Skips & promotes next ban")
            elif cur_hm == "warn":
                self._hover_mode_val_lbl.configure(text="Show warning icon", fg=COLORS["amber_fg"])
                self._hover_mode_sub_lbl.configure(text="Flags hovered bans with ⚠")
            else:
                self._hover_mode_val_lbl.configure(text="Ignore hovers", fg=COLORS["text_tertiary"])
                self._hover_mode_sub_lbl.configure(text="No hover adjustment")

        tu_pts_txt = f"{tu_max:.1f}".rstrip("0").rstrip(".")
        self._formula_summary_lbl.configure(
            text=(
                f"Final Ban Equity  =  {hero_mult:.2f}× Hero Rating ({round(norm_eq[0])}%)"
                f"  +  {drop_mult:.2f}× Enemy Dropoff ({round(norm_eq[1])}%)"
                f"  +  Team-Up ({round(norm_eq[2])}%, +{tu_pts_txt})"
                f"  −  {ally_mult:.2f}× Ally Cost ({round(norm_eq[3])}%)"
            )
        )

        # Highlight matching preset button (ignoring per-player H2H cap, hover mode, & top-hero filter so presets stay highlighted)
        ignored_preset_keys = ("max_h2h_per_player", "teammate_hover_mode", "only_ban_displayed_top_heroes")
        cur_dict = {k: v for k, v in w.to_dict().items() if k not in ignored_preset_keys}
        for pbtn, pweights in self._weight_preset_btns:
            p_dict = {k: v for k, v in pweights.to_dict().items() if k not in ignored_preset_keys}
            if p_dict == cur_dict:
                set_button_colors(
                    pbtn,
                    bg="#332B14",
                    fg=COLORS["self_gold"],
                    hover_bg="#473B1C",
                    hover_fg="#FFE594",
                )
            else:
                set_button_colors(
                    pbtn,
                    bg=COLORS["surface_alt"],
                    fg=COLORS["text_primary"],
                    hover_bg="#2B3447",
                    hover_fg=COLORS["self_gold"],
                )

        self._redraw_dist_bars()

    def _redraw_dist_bar(self) -> None:
        self._redraw_dist_bars()

    def _redraw_dist_bars(self) -> None:
        # Step 1 stacked bar
        c1 = self._dist_bar
        c1.delete("all")
        w1 = max(100, c1.winfo_width())
        h1 = max(10, c1.winfo_height())
        x = 0.0
        for (_fn, _t, _d, color), share in zip(self._core_weight_specs, self._draft.ban_weights.normalized_core()):
            seg_w = (share / 100.0) * w1
            if seg_w >= 1.0:
                c1.create_rectangle(x, 0, x + seg_w, h1, fill=color, outline="")
            x += seg_w

        # Step 2 stacked bar
        c2 = self._equity_dist_bar
        c2.delete("all")
        w2 = max(100, c2.winfo_width())
        h2 = max(10, c2.winfo_height())
        x = 0.0
        for (_fn, _t, _d, color), share in zip(self._equity_specs, self._draft.ban_weights.normalized_equity()):
            seg_w = (share / 100.0) * w2
            if seg_w >= 1.0:
                c2.create_rectangle(x, 0, x + seg_w, h2, fill=color, outline="")
            x += seg_w

    # ------------------------------------------------------------------
    # Tab 3: Counter Picks Editor
    # ------------------------------------------------------------------

    def _build_counters_tab(self) -> None:
        frame = tk.Frame(self._body_host, bg=COLORS["bg"], padx=14, pady=10)
        self._tab_frames["counters"] = frame

        top_bar = tk.Frame(frame, bg=COLORS["bg"])
        top_bar.pack(fill="x", pady=(0, 8))

        self._cp_mode_counter_btn = tk.Button(
            top_bar,
            text="Counter Hero → Targets",
            command=lambda: self._set_cp_mode("counter"),
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        self._cp_mode_counter_btn.pack(side="left", padx=(0, 6))

        self._cp_mode_target_btn = tk.Button(
            top_bar,
            text="Target Hero ← Countered By",
            command=lambda: self._set_cp_mode("target"),
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        self._cp_mode_target_btn.pack(side="left")

        reset_cp_btn = tk.Button(
            top_bar,
            text="Reset Counters to Defaults",
            command=self._reset_counters_default,
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=self._fonts["small_b"],
            cursor="hand2",
        )
        set_button_colors(
            reset_cp_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            hover_bg="#3A1E24",
            hover_fg=COLORS["error_fg"],
        )
        reset_cp_btn.pack(side="right")

        self._cp_summary_lbl = tk.Label(
            top_bar,
            text="",
            bg=COLORS["bg"],
            fg=COLORS["text_secondary"],
            font=self._fonts["small"],
        )
        self._cp_summary_lbl.pack(side="right", padx=(0, 12))

        panes = tk.Frame(frame, bg=COLORS["bg"])
        panes.pack(fill="both", expand=True)

        # LEFT PANE: Hero Selector
        left_pane = tk.Frame(
            panes,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            width=255,
        )
        left_pane.pack(side="left", fill="y", padx=(0, 10))
        left_pane.pack_propagate(False)

        left_hdr = tk.Frame(left_pane, bg=COLORS["header"], padx=10, pady=8)
        left_hdr.pack(fill="x")

        self._cp_left_title = tk.Label(
            left_hdr,
            text="Select Counter Hero",
            bg=COLORS["header"],
            fg=COLORS["text_primary"],
            font=self._fonts["body_b"],
        )
        self._cp_left_title.pack(anchor="w")

        left_search_row = tk.Frame(left_hdr, bg=COLORS["header"])
        left_search_row.pack(fill="x", pady=(6, 6))
        tk.Label(
            left_search_row,
            text="Find:",
            bg=COLORS["header"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["tiny_b"],
        ).pack(side="left", padx=(0, 6))

        self._cp_left_search_var = tk.StringVar()
        self._cp_left_search_var.trace_add("write", lambda *_a: self._redraw_left_list(reset_scroll=True))
        tk.Entry(
            left_search_row,
            textvariable=self._cp_left_search_var,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_primary"],
            insertbackground=COLORS["text_primary"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            highlightcolor=COLORS["blue"],
            font=self._fonts["small"],
        ).pack(side="left", fill="x", expand=True, ipady=2)

        left_roles = tk.Frame(left_hdr, bg=COLORS["header"])
        left_roles.pack(fill="x")
        self._cp_left_role_btns: Dict[str, tk.Button] = {}
        for rkey, rlbl in (("All", "All"), ("Vanguard", "Van"), ("Duelist", "Duel"), ("Strategist", "Strat")):
            b = tk.Button(
                left_roles,
                text=rlbl,
                command=lambda rk=rkey: self._set_left_role(rk),
                relief="flat",
                bd=0,
                padx=7,
                pady=2,
                font=self._fonts["tiny_b"],
                cursor="hand2",
            )
            b.pack(side="left", padx=(0, 4))
            self._cp_left_role_btns[rkey] = b

        tk.Frame(left_pane, bg=COLORS["border"], height=1).pack(fill="x")

        left_list_wrap = tk.Frame(left_pane, bg=COLORS["surface"])
        left_list_wrap.pack(fill="both", expand=True)

        self._cp_left_canvas = tk.Canvas(
            left_list_wrap, bg=COLORS["surface"], highlightthickness=0, bd=0, yscrollincrement=1
        )
        self._cp_left_scroll = CustomScrollbar(
            left_list_wrap, command=self._cp_left_scroll_cmd, width=10, bg=COLORS["surface"]
        )
        self._cp_left_canvas.configure(yscrollcommand=self._cp_left_scroll.set)
        self._cp_left_scroll.pack(side="right", fill="y")
        self._cp_left_canvas.pack(side="left", fill="both", expand=True)
        self._cp_left_canvas.bind("<Configure>", lambda _e: self._redraw_left_list(reset_scroll=False))
        self._cp_left_canvas.bind("<Button-1>", self._on_left_click)
        self._cp_left_canvas.bind("<Motion>", self._on_left_motion)
        self._cp_left_canvas.bind("<Leave>", self._on_left_leave)
        self._cp_left_canvas.bind("<MouseWheel>", self._on_left_mousewheel)

        # RIGHT PANE: Target / Counter Matchup Checklist
        right_pane = tk.Frame(
            panes,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        right_pane.pack(side="left", fill="both", expand=True)

        right_hdr = tk.Frame(right_pane, bg=COLORS["header"], padx=12, pady=8)
        right_hdr.pack(fill="x")

        rtop = tk.Frame(right_hdr, bg=COLORS["header"])
        rtop.pack(fill="x")

        self._cp_sel_icon_lbl = tk.Label(rtop, bg=COLORS["header"], width=28, height=28, bd=0)
        self._cp_sel_icon_lbl.pack(side="left", padx=(0, 8))

        self._cp_right_title = tk.Label(
            rtop,
            text="",
            bg=COLORS["header"],
            fg=COLORS["text_primary"],
            font=self._fonts["h2"],
        )
        self._cp_right_title.pack(side="left")

        self._cp_quick_frame = tk.Frame(rtop, bg=COLORS["header"])
        self._cp_quick_frame.pack(side="right")

        self._cp_add_dive_btn = tk.Button(
            self._cp_quick_frame,
            text="+ Dive",
            command=lambda: self._add_target_group(DIVE_HERO_IDS, "Anti-dive"),
            relief="flat",
            bd=0,
            padx=7,
            pady=2,
            font=self._fonts["tiny_b"],
            cursor="hand2",
        )
        set_button_colors(
            self._cp_add_dive_btn,
            bg=COLORS["counter_bg"],
            fg=COLORS["counter_accent"],
            hover_bg="#1E3D5A",
            hover_fg="#7DD3FC",
        )
        self._cp_add_dive_btn.pack(side="left", padx=(0, 4))

        self._cp_add_flyer_btn = tk.Button(
            self._cp_quick_frame,
            text="+ Flyers",
            command=lambda: self._add_target_group(FLYER_HERO_IDS, "Anti-air vs flyer"),
            relief="flat",
            bd=0,
            padx=7,
            pady=2,
            font=self._fonts["tiny_b"],
            cursor="hand2",
        )
        set_button_colors(
            self._cp_add_flyer_btn,
            bg=COLORS["counter_bg"],
            fg=COLORS["counter_accent"],
            hover_bg="#1E3D5A",
            hover_fg="#7DD3FC",
        )
        self._cp_add_flyer_btn.pack(side="left", padx=(0, 4))

        clear_btn = tk.Button(
            self._cp_quick_frame,
            text="Clear",
            command=self._clear_selected_hero_counters,
            relief="flat",
            bd=0,
            padx=7,
            pady=2,
            font=self._fonts["tiny_b"],
            cursor="hand2",
        )
        set_button_colors(
            clear_btn,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            hover_bg=COLORS["error_bg"],
            hover_fg=COLORS["error_fg"],
        )
        clear_btn.pack(side="left")

        rfilter = tk.Frame(right_hdr, bg=COLORS["header"])
        rfilter.pack(fill="x", pady=(6, 0))

        tk.Label(
            rfilter,
            text="Find:",
            bg=COLORS["header"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["tiny_b"],
        ).pack(side="left", padx=(0, 5))

        self._cp_right_search_var = tk.StringVar()
        self._cp_right_search_var.trace_add("write", lambda *_a: self._redraw_right_list(reset_scroll=True))
        tk.Entry(
            rfilter,
            textvariable=self._cp_right_search_var,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_primary"],
            insertbackground=COLORS["text_primary"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            highlightcolor=COLORS["blue"],
            font=self._fonts["small"],
            width=16,
        ).pack(side="left", ipady=2, padx=(0, 8))

        self._cp_right_role_btns: Dict[str, tk.Button] = {}
        for rkey, rlbl in (("All", "All"), ("Vanguard", "Van"), ("Duelist", "Duel"), ("Strategist", "Strat")):
            b = tk.Button(
                rfilter,
                text=rlbl,
                command=lambda rk=rkey: self._set_right_role(rk),
                relief="flat",
                bd=0,
                padx=7,
                pady=2,
                font=self._fonts["tiny_b"],
                cursor="hand2",
            )
            b.pack(side="left", padx=(0, 4))
            self._cp_right_role_btns[rkey] = b

        tk.Label(
            rfilter,
            text="Click hero to toggle · Click tier for strength",
            bg=COLORS["header"],
            fg=COLORS["text_tertiary"],
            font=self._fonts["tiny"],
        ).pack(side="right")

        tk.Frame(right_pane, bg=COLORS["border"], height=1).pack(fill="x")

        right_list_wrap = tk.Frame(right_pane, bg=COLORS["surface"])
        right_list_wrap.pack(fill="both", expand=True)

        self._cp_right_canvas = tk.Canvas(
            right_list_wrap, bg=COLORS["surface"], highlightthickness=0, bd=0, yscrollincrement=1
        )
        self._cp_right_scroll = CustomScrollbar(
            right_list_wrap, command=self._cp_right_scroll_cmd, width=10, bg=COLORS["surface"]
        )
        self._cp_right_canvas.configure(yscrollcommand=self._cp_right_scroll.set)
        self._cp_right_scroll.pack(side="right", fill="y")
        self._cp_right_canvas.pack(side="left", fill="both", expand=True)
        self._cp_right_canvas.bind("<Configure>", lambda _e: self._redraw_right_list(reset_scroll=False))
        self._cp_right_canvas.bind("<Button-1>", self._on_right_click)
        self._cp_right_canvas.bind("<Motion>", self._on_right_motion)
        self._cp_right_canvas.bind("<Leave>", self._on_right_leave)
        self._cp_right_canvas.bind("<MouseWheel>", self._on_right_mousewheel)

        self._style_cp_controls()

    def _get_hero_photo(self, hero_id: int) -> ImageTk.PhotoImage:
        cached = self._hero_photos.get(hero_id)
        if cached is not None:
            return cached
        meta = get_hero(hero_id)
        if meta is not None:
            pil = self._icon_cache.get_image(meta.icon_url, (24, 24))
            if pil is not None:
                photo = ImageTk.PhotoImage(pil)
                self._hero_photos[hero_id] = photo
                return photo
        if self._blank_hero_photo is None:
            self._blank_hero_photo = ImageTk.PhotoImage(Image.new("RGBA", (24, 24), (28, 33, 45, 255)))
        return self._blank_hero_photo

    def _set_cp_mode(self, mode: str) -> None:
        if mode == self._cp_mode:
            return
        self._cp_mode = mode
        self._style_cp_controls()
        self._redraw_counter_panes(reset_scroll=True)

    def _set_left_role(self, role: str) -> None:
        self._cp_left_role = role
        self._style_cp_controls()
        self._redraw_left_list(reset_scroll=True)

    def _set_right_role(self, role: str) -> None:
        self._cp_right_role = role
        self._style_cp_controls()
        self._redraw_right_list(reset_scroll=True)

    def _style_cp_controls(self) -> None:
        for btn, active in (
            (self._cp_mode_counter_btn, self._cp_mode == "counter"),
            (self._cp_mode_target_btn, self._cp_mode == "target"),
        ):
            if active:
                set_button_colors(
                    btn,
                    bg=COLORS["counter_bg"],
                    fg=COLORS["counter_accent"],
                    hover_bg="#1E3D5A",
                    hover_fg="#7DD3FC",
                )
            else:
                set_button_colors(
                    btn,
                    bg=COLORS["surface_alt"],
                    fg=COLORS["text_secondary"],
                    hover_bg="#2B3447",
                    hover_fg=COLORS["text_primary"],
                )

        self._cp_left_title.configure(
            text="Select Counter Hero" if self._cp_mode == "counter" else "Select Target Hero"
        )
        if self._cp_mode == "counter":
            if not self._cp_add_dive_btn.winfo_ismapped():
                self._cp_add_dive_btn.pack(side="left", padx=(0, 4))
            if not self._cp_add_flyer_btn.winfo_ismapped():
                self._cp_add_flyer_btn.pack(side="left", padx=(0, 4))
        else:
            self._cp_add_dive_btn.pack_forget()
            self._cp_add_flyer_btn.pack_forget()

        for role_dict, cur_role in (
            (self._cp_left_role_btns, self._cp_left_role),
            (self._cp_right_role_btns, self._cp_right_role),
        ):
            for rk, btn in role_dict.items():
                if rk == cur_role:
                    fg = ROLE_COLORS.get(rk, COLORS["self_gold"])
                    set_button_colors(
                        btn,
                        bg=COLORS["surface_hover"],
                        fg=fg,
                        hover_bg="#2F384C",
                        hover_fg=fg,
                    )
                else:
                    set_button_colors(
                        btn,
                        bg=COLORS["surface_alt"],
                        fg=COLORS["text_tertiary"],
                        hover_bg="#2B3447",
                        hover_fg=COLORS["text_primary"],
                    )

    def _count_for_hero_in_mode(self, hero_id: int) -> int:
        if self._cp_mode == "counter":
            return len(self._counters.get(hero_id, {}))
        return sum(1 for targets in self._counters.values() if hero_id in targets)

    def _get_relation(self, counter_id: int, target_id: int) -> Optional[Tuple[str, float]]:
        return self._counters.get(counter_id, {}).get(target_id)

    def _set_relation(self, counter_id: int, target_id: int, enabled: bool, label: Optional[str] = None, weight: float = 1.0) -> None:
        if counter_id == target_id:
            return
        if enabled:
            bucket = self._counters.setdefault(counter_id, {})
            lbl = (label or "").strip() or default_counter_label(counter_id, target_id)
            bucket[target_id] = (lbl, round(max(0.25, min(2.0, weight)), 2))
        else:
            bucket = self._counters.get(counter_id)
            if bucket is not None:
                bucket.pop(target_id, None)
                if not bucket:
                    self._counters.pop(counter_id, None)
        self._sync_draft_counters()

    def _sync_draft_counters(self) -> None:
        if matchups_equal_default(self._counters):
            self._draft.counter_matchups = None
        else:
            self._draft.counter_matchups = deepcopy(self._counters)
        self._schedule_live_preview()

    def _add_target_group(self, group_ids: Tuple[int, ...], label: str) -> None:
        if self._cp_mode != "counter":
            return
        cid = self._cp_selected_hero_id
        for tid in group_ids:
            if tid != cid and self._get_relation(cid, tid) is None:
                self._set_relation(cid, tid, True, label=label, weight=1.0)
        self._redraw_counter_panes(reset_scroll=False)

    def _clear_selected_hero_counters(self) -> None:
        sid = self._cp_selected_hero_id
        if self._cp_mode == "counter":
            self._counters.pop(sid, None)
        else:
            for cid in list(self._counters.keys()):
                self._counters[cid].pop(sid, None)
                if not self._counters[cid]:
                    self._counters.pop(cid, None)
        self._sync_draft_counters()
        self._redraw_counter_panes(reset_scroll=False)

    def _reset_counters_default(self) -> None:
        self._counters = default_counter_matchups()
        self._draft.counter_matchups = None
        self._schedule_live_preview()
        self._redraw_counter_panes(reset_scroll=False)

    def _filter_heroes(self, query: str, role: str) -> List[HeroMeta]:
        q = query.strip().lower()
        out: List[HeroMeta] = []
        for h in CANONICAL_HEROES:
            if role != "All" and role not in h.roles:
                continue
            if q and q not in h.name.lower():
                continue
            out.append(h)
        return out

    def _redraw_counter_panes(self, reset_scroll: bool = False) -> None:
        total_pairs = sum(len(t) for t in self._counters.values())
        active_counters = len(self._counters)
        self._cp_summary_lbl.configure(
            text=f"{total_pairs} counter rules across {active_counters} heroes"
        )
        self._redraw_left_list(reset_scroll=reset_scroll)
        self._redraw_right_list(reset_scroll=reset_scroll)

    def _redraw_left_list(self, reset_scroll: bool = False) -> None:
        c = self._cp_left_canvas
        prev_y = 0 if reset_scroll else self._canvas_scroll_y(c, self._cp_left_total_h)
        c.delete("all")
        self._cp_left_rows.clear()
        self._cp_left_hovered = None

        w = max(180, c.winfo_width())
        heroes = self._filter_heroes(self._cp_left_search_var.get(), self._cp_left_role)
        heroes.sort(key=lambda h: (0 if self._count_for_hero_in_mode(h.id) > 0 else 1, h.name.lower()))

        row_h = 34
        y = 2
        for h in heroes:
            is_sel = h.id == self._cp_selected_hero_id
            cnt = self._count_for_hero_in_mode(h.id)
            base_bg = "#1D2C44" if is_sel else COLORS["surface"]
            hover_bg = "#253856" if is_sel else COLORS["surface_hover"]
            rect_id = c.create_rectangle(
                2, y, w - 2, y + row_h - 1,
                fill=base_bg, outline=COLORS["blue"] if is_sel else "", width=1 if is_sel else 0,
            )

            role_col = ROLE_COLORS.get(h.roles[0] if h.roles else "", COLORS["text_tertiary"])
            c.create_rectangle(4, y + 6, 7, y + row_h - 6, fill=role_col, outline="")

            photo = self._get_hero_photo(h.id)
            c.create_image(12, y + (row_h - 24) // 2, image=photo, anchor="nw")

            c.create_text(
                42, y + row_h // 2,
                text=h.name,
                fill=COLORS["self_gold"] if is_sel else COLORS["text_primary"],
                font=self._fonts["body_b"] if is_sel else self._fonts["body"],
                anchor="w",
            )

            if cnt > 0:
                badge_txt = str(cnt)
                bw = max(20, self._fonts["tiny_b"].measure(badge_txt) + 10)
                bx0 = w - bw - 8
                c.create_rectangle(bx0, y + 9, bx0 + bw, y + row_h - 9, fill=COLORS["counter_bg"], outline=COLORS["counter_border"])
                c.create_text(bx0 + bw // 2, y + row_h // 2, text=badge_txt, fill=COLORS["counter_accent"], font=self._fonts["tiny_b"], anchor="center")

            self._cp_left_rows.append((y, y + row_h, h.id, rect_id, base_bg, hover_bg))
            y += row_h

        self._cp_left_total_h = max(y + 6, c.winfo_height())
        c.configure(scrollregion=(0, 0, w, self._cp_left_total_h))
        self._restore_canvas_scroll(c, self._cp_left_scroll, prev_y, self._cp_left_total_h)

    def _redraw_right_list(self, reset_scroll: bool = False) -> None:
        sel = get_hero(self._cp_selected_hero_id)
        sel_name = sel.name if sel else f"Hero {self._cp_selected_hero_id}"
        sel_photo = self._get_hero_photo(self._cp_selected_hero_id)
        self._cp_sel_icon_lbl.configure(image=sel_photo)
        self._cp_sel_icon_lbl._photo_ref = sel_photo  # type: ignore[attr-defined]

        cnt = self._count_for_hero_in_mode(self._cp_selected_hero_id)
        if self._cp_mode == "counter":
            self._cp_right_title.configure(text=f"{sel_name} counters ({cnt})")
        else:
            self._cp_right_title.configure(text=f"{sel_name} is countered by ({cnt})")

        c = self._cp_right_canvas
        prev_y = 0 if reset_scroll else self._canvas_scroll_y(c, self._cp_right_total_h)
        c.delete("all")
        self._cp_right_hitboxes.clear()
        self._cp_right_hovered = None

        w = max(300, c.winfo_width())
        candidates = [
            h for h in self._filter_heroes(self._cp_right_search_var.get(), self._cp_right_role)
            if h.id != self._cp_selected_hero_id
        ]

        active_list: List[Tuple[HeroMeta, Tuple[str, float]]] = []
        inactive_list: List[HeroMeta] = []
        for h in candidates:
            cid, tid = (self._cp_selected_hero_id, h.id) if self._cp_mode == "counter" else (h.id, self._cp_selected_hero_id)
            rel = self._get_relation(cid, tid)
            if rel is not None:
                active_list.append((h, rel))
            else:
                inactive_list.append(h)

        y = 8
        row_h = 36

        sec1_lbl = (
            f"CURRENTLY COUNTERS ({len(active_list)})"
            if self._cp_mode == "counter"
            else f"CURRENTLY COUNTERED BY ({len(active_list)})"
        )
        c.create_text(12, y + 6, text=sec1_lbl, fill=COLORS["counter_accent"], font=self._fonts["tiny_b"], anchor="w")
        y += 20

        if not active_list:
            c.create_text(
                14, y + 12,
                text="None configured yet — click any hero below to add a counter matchup.",
                fill=COLORS["text_tertiary"],
                font=self._fonts["small"],
                anchor="w",
            )
            y += 28
        else:
            for h, (rel_label, rel_weight) in active_list:
                rx0, rx1 = 8, w - 8
                cby = y + (row_h - 3) // 2
                row_rect = c.create_rectangle(
                    rx0, y, rx1, y + row_h - 3,
                    fill=COLORS["counter_bg"], outline=COLORS["counter_border"],
                )

                role_col = ROLE_COLORS.get(h.roles[0] if h.roles else "", COLORS["text_tertiary"])
                c.create_rectangle(rx0 + 3, y + 5, rx0 + 6, y + row_h - 8, fill=role_col, outline="")

                photo = self._get_hero_photo(h.id)
                c.create_image(rx0 + 12, y + (row_h - 3 - 24) // 2, image=photo, anchor="nw")

                name_x = rx0 + 44
                c.create_text(name_x, y + 11, text=h.name, fill=COLORS["text_primary"], font=self._fonts["body_b"], anchor="w")
                c.create_text(name_x, y + 24, text=rel_label, fill=COLORS["text_secondary"], font=self._fonts["tiny"], anchor="w")

                rm_w = 24
                rm_x1 = rx1 - 8
                rm_x0 = rm_x1 - rm_w
                rm_rect = c.create_rectangle(rm_x0, cby - 10, rm_x1, cby + 10, fill="#2A1C22", outline="#5A2A32")
                c.create_text((rm_x0 + rm_x1) // 2, cby, text="✕", fill=COLORS["error_fg"], font=self._fonts["small_b"], anchor="center")

                tier_name, _tw, t_bg, t_hover_bg, t_fg = _strength_tier_for(rel_weight)
                tier_txt = f"{tier_name} ({rel_weight:g}x)"
                tw_px = max(78, self._fonts["tiny_b"].measure(tier_txt) + 14)
                tx1 = rm_x0 - 6
                tx0 = tx1 - tw_px
                tier_rect = c.create_rectangle(tx0, cby - 10, tx1, cby + 10, fill=t_bg, outline=COLORS["border"])
                c.create_text((tx0 + tx1) // 2, cby, text=tier_txt, fill=t_fg, font=self._fonts["tiny_b"], anchor="center")

                # Hitboxes checked in order: specific pills first, then row body
                self._cp_right_hitboxes.append(
                    (tx0, cby - 10, tx1, cby + 10, "strength", h.id, tier_rect, t_bg, t_hover_bg, COLORS["border"], t_fg)
                )
                self._cp_right_hitboxes.append(
                    (rm_x0, cby - 10, rm_x1, cby + 10, "toggle", h.id, rm_rect, "#2A1C22", "#52202A", "#5A2A32", COLORS["red"])
                )
                self._cp_right_hitboxes.append(
                    (rx0, y, rx1, y + row_h - 3, "toggle", h.id, row_rect, COLORS["counter_bg"], "#1B2F42", COLORS["counter_border"], COLORS["counter_accent"])
                )
                y += row_h

        y += 8
        c.create_line(10, y, w - 10, y, fill=COLORS["border"])
        y += 12
        sec2_lbl = (
            f"ADD TARGET HEROES ({len(inactive_list)})"
            if self._cp_mode == "counter"
            else f"ADD COUNTER HEROES ({len(inactive_list)})"
        )
        c.create_text(12, y + 6, text=sec2_lbl, fill=COLORS["text_tertiary"], font=self._fonts["tiny_b"], anchor="w")
        y += 20

        gap = 6
        cols = 2 if w >= 380 else 1
        col_w = (w - 16 - (cols - 1) * gap) // cols
        inact_row_h = 34
        for idx, h in enumerate(inactive_list):
            col = idx % cols
            if col == 0 and idx > 0:
                y += inact_row_h
            rx0 = 8 + col * (col_w + gap)
            rx1 = rx0 + col_w
            cby = y + (inact_row_h - 4) // 2

            tile_rect = c.create_rectangle(
                rx0, y, rx1, y + inact_row_h - 4,
                fill=COLORS["surface_alt"], outline=COLORS["border"],
            )

            role_col = ROLE_COLORS.get(h.roles[0] if h.roles else "", COLORS["text_tertiary"])
            c.create_rectangle(rx0 + 2, y + 5, rx0 + 5, y + inact_row_h - 9, fill=role_col, outline="")

            photo = self._get_hero_photo(h.id)
            c.create_image(rx0 + 10, y + (inact_row_h - 4 - 24) // 2, image=photo, anchor="nw")

            c.create_text(rx0 + 40, cby, text=h.name, fill=COLORS["text_primary"], font=self._fonts["small_b"], anchor="w")
            c.create_text(rx1 - 10, cby, text="+", fill=COLORS["text_tertiary"], font=self._fonts["body_b"], anchor="e")

            self._cp_right_hitboxes.append(
                (rx0, y, rx1, y + inact_row_h - 4, "toggle", h.id, tile_rect, COLORS["surface_alt"], "#263044", COLORS["border"], COLORS["counter_accent"])
            )

        if inactive_list:
            y += inact_row_h

        self._cp_right_total_h = max(y + 10, c.winfo_height())
        c.configure(scrollregion=(0, 0, w, self._cp_right_total_h))
        self._restore_canvas_scroll(c, self._cp_right_scroll, prev_y, self._cp_right_total_h)

    def _on_left_motion(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        cy = self._cp_left_canvas.canvasy(event.y)
        hit = None
        for y0, y1, _hid, rect_id, base_bg, hover_bg in self._cp_left_rows:
            if y0 <= cy <= y1:
                hit = (rect_id, base_bg, hover_bg)
                break

        prev = self._cp_left_hovered
        if hit is not None:
            rect_id, base_bg, hover_bg = hit
            if prev is None or prev[0] != rect_id:
                if prev is not None:
                    self._cp_left_canvas.itemconfigure(prev[0], fill=prev[1])
                self._cp_left_canvas.itemconfigure(rect_id, fill=hover_bg)
                self._cp_left_hovered = (rect_id, base_bg)
            self._cp_left_canvas.configure(cursor="hand2")
        else:
            if prev is not None:
                self._cp_left_canvas.itemconfigure(prev[0], fill=prev[1])
                self._cp_left_hovered = None
            self._cp_left_canvas.configure(cursor="")

    def _on_left_leave(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._cp_left_hovered is not None:
            try:
                self._cp_left_canvas.itemconfigure(self._cp_left_hovered[0], fill=self._cp_left_hovered[1])
            except tk.TclError:
                pass
            self._cp_left_hovered = None
        self._cp_left_canvas.configure(cursor="")

    def _on_right_motion(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        cx = self._cp_right_canvas.canvasx(event.x)
        cy = self._cp_right_canvas.canvasy(event.y)
        hit = None
        for x0, y0, x1, y1, _action, _hid, rect_id, base_fill, hover_fill, base_out, hover_out in self._cp_right_hitboxes:
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                hit = (rect_id, base_fill, hover_fill, base_out, hover_out)
                break

        prev = self._cp_right_hovered
        if hit is not None:
            rect_id, base_fill, hover_fill, base_out, hover_out = hit
            if prev is None or prev[0] != rect_id:
                if prev is not None:
                    self._cp_right_canvas.itemconfigure(prev[0], fill=prev[1], outline=prev[2])
                self._cp_right_canvas.itemconfigure(rect_id, fill=hover_fill, outline=hover_out)
                self._cp_right_hovered = (rect_id, base_fill, base_out)
            self._cp_right_canvas.configure(cursor="hand2")
        else:
            if prev is not None:
                self._cp_right_canvas.itemconfigure(prev[0], fill=prev[1], outline=prev[2])
                self._cp_right_hovered = None
            self._cp_right_canvas.configure(cursor="")

    def _on_right_leave(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._cp_right_hovered is not None:
            try:
                self._cp_right_canvas.itemconfigure(
                    self._cp_right_hovered[0],
                    fill=self._cp_right_hovered[1],
                    outline=self._cp_right_hovered[2],
                )
            except tk.TclError:
                pass
            self._cp_right_hovered = None
        self._cp_right_canvas.configure(cursor="")

    def _on_left_click(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        cy = self._cp_left_canvas.canvasy(event.y)
        for y0, y1, hid, _rect_id, _base_bg, _hover_bg in self._cp_left_rows:
            if y0 <= cy <= y1:
                if hid != self._cp_selected_hero_id:
                    self._cp_selected_hero_id = hid
                    self._redraw_left_list(reset_scroll=False)
                    self._redraw_right_list(reset_scroll=True)
                break

    def _on_right_click(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        cx = self._cp_right_canvas.canvasx(event.x)
        cy = self._cp_right_canvas.canvasy(event.y)
        for x0, y0, x1, y1, action, other_hid, *_rest in self._cp_right_hitboxes:
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                cid, tid = (
                    (self._cp_selected_hero_id, other_hid)
                    if self._cp_mode == "counter"
                    else (other_hid, self._cp_selected_hero_id)
                )
                cur = self._get_relation(cid, tid)
                if action == "strength" and cur is not None:
                    lbl, wt = cur
                    self._set_relation(cid, tid, True, label=lbl, weight=_next_strength(wt))
                elif action == "toggle":
                    if cur is not None:
                        self._set_relation(cid, tid, False)
                    else:
                        self._set_relation(cid, tid, True)
                self._redraw_counter_panes(reset_scroll=False)
                break

    def _cp_left_scroll_cmd(self, *args: object) -> None:
        self._cp_left_canvas.yview(*args)
        lo, hi = self._cp_left_canvas.yview()
        self._cp_left_scroll.set(lo, hi)

    def _cp_right_scroll_cmd(self, *args: object) -> None:
        self._cp_right_canvas.yview(*args)
        lo, hi = self._cp_right_canvas.yview()
        self._cp_right_scroll.set(lo, hi)

    def _on_left_mousewheel(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        self._scroll_canvas_px(self._cp_left_canvas, self._cp_left_scroll, self._cp_left_total_h, -event.delta / 120.0 * 48.0)

    def _on_right_mousewheel(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        self._scroll_canvas_px(self._cp_right_canvas, self._cp_right_scroll, self._cp_right_total_h, -event.delta / 120.0 * 48.0)

    @staticmethod
    def _canvas_scroll_y(canvas: tk.Canvas, total_h: int) -> int:
        if total_h <= 0:
            return 0
        lo, _hi = canvas.yview()
        return int(round(lo * total_h))

    @staticmethod
    def _restore_canvas_scroll(canvas: tk.Canvas, scrollbar: CustomScrollbar, target_y: int, total_h: int) -> None:
        max_y = max(0, total_h - canvas.winfo_height())
        clamped = max(0, min(max_y, target_y))
        if total_h > 0:
            canvas.yview_moveto(clamped / total_h)
        lo, hi = canvas.yview()
        scrollbar.set(lo, hi)

    def _scroll_canvas_px(self, canvas: tk.Canvas, scrollbar: CustomScrollbar, total_h: int, delta_px: float) -> None:
        cur = self._canvas_scroll_y(canvas, total_h)
        self._restore_canvas_scroll(canvas, scrollbar, int(round(cur + delta_px)), total_h)

    @staticmethod
    def _bind_mousewheel_recursive(widget: tk.Widget, handler: Callable[..., None]) -> None:
        widget.bind("<MouseWheel>", handler, add="+")
        for child in widget.winfo_children():
            SettingsView._bind_mousewheel_recursive(child, handler)

    # ------------------------------------------------------------------
    # Live Preview, Reset, Save & Cancel Lifecycle
    # ------------------------------------------------------------------

    def _schedule_live_preview(self) -> None:
        if self._closed:
            return
        if self._preview_after_id is not None:
            try:
                self.after_cancel(self._preview_after_id)
            except tk.TclError:
                pass
        self._preview_after_id = self.after(35, self._emit_live_preview)

    def _emit_live_preview(self) -> None:
        self._preview_after_id = None
        if not self._closed:
            self._on_live_preview(_clone_config(self._draft))

    def _reset_all_defaults(self) -> None:
        self._draft.text_scale = DEFAULT_TEXT_SCALE
        self._draft.auto_scan_scoreboard = True
        self._draft.show_ban_recommendations = True
        self._text_slider.set(int(round(DEFAULT_TEXT_SCALE * 100)), notify=False)
        self._refresh_text_controls()
        self._refresh_scan_toggle_btn()
        self._refresh_ban_recs_toggle_btn()

        self._apply_weight_preset(BanWeights(), reset_h2h=True)

        self._counters = default_counter_matchups()
        self._draft.counter_matchups = None
        self._redraw_counter_panes(reset_scroll=False)

        self._schedule_live_preview()

    def _handle_save(self) -> None:
        if self._closed:
            return
        self.cleanup()
        self._on_save(_clone_config(self._draft))

    def _handle_cancel(self) -> None:
        if self._closed:
            return
        self.cleanup()
        self._on_cancel(_clone_config(self._original))
