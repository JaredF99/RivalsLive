"""Passive external Tab-scoreboard hero detector (100% anti-cheat safe).

Uses strictly read-only Windows desktop GDI capture (BitBlt on desktop DC, identical to
OBS/Snipping Tool), pure-Pillow alpha-masked ZNCC portrait matching (normal + 1.5x zoomed
Lord portraits, ACE-ribbon & dimmed/dead invariant), and Windows built-in WinRT OCR
(Windows.Media.Ocr) to align scoreboard rows with live lobby members.

Never opens the game process, never reads process memory, never installs keyboard hooks,
and never injects DLLs.
"""

from __future__ import annotations

import ctypes
import itertools
import json
import math
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from operator import itemgetter
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from PIL import Image

from .constants import ASSETS_DIR, CANONICAL_BAN_HERO_IDS, HEROES_BY_ID, HeroMeta
from .models import LiveGame, LiveMember, LiveTeam

# ---------------------------------------------------------------------------
# Reference 1920x1080 Marvel Rivals Tab-scoreboard geometry (verified on live 1080p capture)
# ---------------------------------------------------------------------------

REF_W = 1920.0
REF_H = 1080.0

NUM_ROWS = 6
ROW_Y0 = 296.0
ROW_H = 70.0
ROW_STRIDE = 72.0

YOUR_PORTRAIT_X = (207.0, 277.0)
ENEMY_PORTRAIT_X = (994.0, 1064.0)

YOUR_ROLE_X = (174.0, 204.0)
ENEMY_ROLE_X = (961.0, 991.0)
ROLE_Y_OFF = (19.0, 51.0)

DEADPOOL_HERO_ID = 1057
DEADPOOL_ROLE_TO_HERO_ID: Dict[str, int] = {
    "vanguard": 10571,
    "duelist": 10572,
    "strategist": 10573,
}

PICK_BAN_HEADER_KEYWORDS: Tuple[str, ...] = (
    "pre-select",
    "preselect",
    "ban phase",
    "ban hero",
    "hero ban",
    "vote to ban",
    "banning",
    "pick phase",
    "select hero",
    "select your hero",
    "protect phase",
)

YOUR_NAME_X = (480.0, 755.0)
ENEMY_NAME_X = (1198.0, 1535.0)
NAME_Y_OFF = (16.0, 54.0)

YOUR_TINT_X = (600.0, 750.0)
ENEMY_TINT_X = (1350.0, 1530.0)
TINT_Y_OFF = 56.0

HEADER_DIVIDER_Y = 287.0
HEADER_DIVIDER_LEFT_X = (220.0, 760.0)
HEADER_DIVIDER_RIGHT_X = (1010.0, 1550.0)

# Scoreboard region covering header divider + all 6 rows of both teams (34% of screen area)
SCOREBOARD_CROP_REF = (170.0, 280.0, 1750.0, 735.0)

# Portrait matching constants
TEMPLATE_SIZE = 16
LORD_ZOOM_CROP = (0.15, 0.15, 0.81, 0.81)      # ~1.5x centered zoom used for Lord icons on Tab
LORD_TOP_ZOOM_CROP = (0.15, 0.07, 0.81, 0.73)  # ~1.5x slightly higher crop for tall/top-framed Lord icons
# Dual-form Cloak & Dagger crops (in-game Tab shows Dagger or Cloak individually rather than both together)
CLOAK_DAGGER_EXTRA_CROPS: Tuple[Tuple[bool, Tuple[float, float, float, float]], ...] = (
    (True, (0.41, 0.12, 1.08, 0.79)),   # Lord Dagger (right half of lord/cloak-dagger.png)
    (True, (-0.08, 0.08, 0.59, 0.75)),  # Lord Cloak (left half of lord/cloak-dagger.png)
    (False, (-0.06, 0.04, 0.62, 0.72)), # Normal Dagger (left half of normal/cloak-dagger.png)
    (False, (0.38, 0.08, 1.06, 0.76)),  # Normal Cloak (right half of normal/cloak-dagger.png)
)
MIN_MATCH_SCORE = 0.56
MIN_CHANNEL_SCORE = 0.50
MIN_MATCH_MARGIN = 0.10

# Composite OCR strip layout
OCR_SLOT_H = 72
OCR_OUT_W = 680

# Special Latin letters + Cyrillic/Greek lookalike homoglyphs commonly used in gamer tags (e.g. 'аpollo')
_LATIN_TRANSLATE = str.maketrans(
    {
        # Extended Latin
        "ł": "l", "Ł": "l",
        "ø": "o", "Ø": "o",
        "đ": "d", "Đ": "d",
        "ð": "d", "Ð": "d",
        "þ": "th", "Þ": "th",
        "ß": "ss",
        "æ": "ae", "Æ": "ae",
        "œ": "oe", "Œ": "oe",
        "ı": "i", "İ": "i",
        # Cyrillic visual homoglyphs
        "а": "a", "А": "a",
        "в": "b", "В": "b",
        "с": "c", "С": "c",
        "е": "e", "Е": "e",
        "ё": "e", "Ё": "e",
        "н": "h", "Н": "h",
        "і": "i", "І": "i",
        "ї": "i", "Ї": "i",
        "ј": "j", "Ј": "j",
        "к": "k", "К": "k",
        "м": "m", "М": "m",
        "о": "o", "О": "o",
        "р": "p", "Р": "p",
        "ѕ": "s", "Ѕ": "s",
        "т": "t", "Т": "t",
        "у": "y", "У": "y",
        "х": "x", "Х": "x",
        "ѵ": "v", "Ѵ": "v",
        # Greek visual homoglyphs
        "α": "a", "Α": "a",
        "β": "b", "Β": "b",
        "ε": "e", "Ε": "e",
        "ζ": "z", "Ζ": "z",
        "η": "n", "Η": "h",
        "ι": "i", "Ι": "i",
        "κ": "k", "Κ": "k",
        "μ": "m", "Μ": "m",
        "ν": "v", "Ν": "n",
        "ο": "o", "Ο": "o",
        "ρ": "p", "Ρ": "p",
        "τ": "t", "Τ": "t",
        "υ": "u", "Υ": "y",
        "χ": "x", "Χ": "x",
    }
)


# ---------------------------------------------------------------------------
# Public Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HeroMatch:
    hero_id: int
    hero_name: str
    slug: str
    score: float
    channel_score: float
    margin: float
    is_lord: bool = False


@dataclass(frozen=True)
class CurrentHeroPick:
    hero_id: int
    source: str  # "auto" | "manual"
    updated_at: float
    is_lord: bool = False
    confidence: float = 1.0


@dataclass(frozen=True)
class ScoreboardRowScan:
    team_side: str  # "your" | "enemy"
    row_index: int
    ocr_name: str
    hero_match: Optional[HeroMatch]


@dataclass(frozen=True)
class ScoreboardScanResult:
    match_key: Tuple[str, Optional[int]]
    scoreboard_visible: bool
    rows: Tuple[ScoreboardRowScan, ...]
    mapped_picks: Dict[str, CurrentHeroPick]
    row_map: Dict[Tuple[str, int], str]
    detected_count: int
    ocr_used: bool
    elapsed_ms: float
    timestamp: float
    note: str = ""
    mode: str = "scoreboard"  # "scoreboard" | "pick_ban"
    teammate_hovers: Dict[str, CurrentHeroPick] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Center-Anchored UE5 Coordinate Projection (16:9, 16:10, 21:9, 720p..4K)
# ---------------------------------------------------------------------------


def _scale_params(img_w: int, img_h: int) -> Tuple[float, float, float]:
    scale = min(img_w / REF_W, img_h / REF_H)
    cx = img_w * 0.5
    cy = img_h * 0.5
    return (scale, cx, cy)


def project_box(
    ref_x0: float,
    ref_y0: float,
    ref_x1: float,
    ref_y1: float,
    img_w: int,
    img_h: int,
    crop_origin: Tuple[int, int] = (0, 0),
    crop_size: Optional[Tuple[int, int]] = None,
) -> Tuple[int, int, int, int]:
    """Project a 1920x1080 reference box into target image pixels using UE5 center-anchored DPI scaling.

    When analyzing a pre-cropped sub-rectangle of the game client area, pass the full game
    (img_w, img_h) alongside crop_origin=(ox, oy) and crop_size=(cw, ch) so coordinates stay exact.
    """
    scale, cx, cy = _scale_params(img_w, img_h)
    ox, oy = crop_origin
    bw, bh = crop_size if crop_size is not None else (img_w, img_h)
    x0 = int(round(cx + (ref_x0 - REF_W * 0.5) * scale)) - ox
    y0 = int(round(cy + (ref_y0 - REF_H * 0.5) * scale)) - oy
    x1 = int(round(cx + (ref_x1 - REF_W * 0.5) * scale)) - ox
    y1 = int(round(cy + (ref_y1 - REF_H * 0.5) * scale)) - oy
    x0 = max(0, min(bw - 1, x0))
    y0 = max(0, min(bh - 1, y0))
    x1 = max(x0 + 1, min(bw, x1))
    y1 = max(y0 + 1, min(bh, y1))
    return (x0, y0, x1, y1)


def portrait_box(
    team_side: str,
    row_index: int,
    img_w: int,
    img_h: int,
    crop_origin: Tuple[int, int] = (0, 0),
    crop_size: Optional[Tuple[int, int]] = None,
) -> Tuple[int, int, int, int]:
    px0, px1 = YOUR_PORTRAIT_X if team_side == "your" else ENEMY_PORTRAIT_X
    y0 = ROW_Y0 + row_index * ROW_STRIDE
    return project_box(px0, y0, px1, y0 + ROW_H, img_w, img_h, crop_origin=crop_origin, crop_size=crop_size)


def role_box(
    team_side: str,
    row_index: int,
    img_w: int,
    img_h: int,
    crop_origin: Tuple[int, int] = (0, 0),
    crop_size: Optional[Tuple[int, int]] = None,
) -> Tuple[int, int, int, int]:
    rx0, rx1 = YOUR_ROLE_X if team_side == "your" else ENEMY_ROLE_X
    y0 = ROW_Y0 + row_index * ROW_STRIDE
    return project_box(
        rx0,
        y0 + ROLE_Y_OFF[0],
        rx1,
        y0 + ROLE_Y_OFF[1],
        img_w,
        img_h,
        crop_origin=crop_origin,
        crop_size=crop_size,
    )


def name_box(
    team_side: str,
    row_index: int,
    img_w: int,
    img_h: int,
    crop_origin: Tuple[int, int] = (0, 0),
    crop_size: Optional[Tuple[int, int]] = None,
) -> Tuple[int, int, int, int]:
    nx0, nx1 = YOUR_NAME_X if team_side == "your" else ENEMY_NAME_X
    y0 = ROW_Y0 + row_index * ROW_STRIDE
    return project_box(
        nx0,
        y0 + NAME_Y_OFF[0],
        nx1,
        y0 + NAME_Y_OFF[1],
        img_w,
        img_h,
        crop_origin=crop_origin,
        crop_size=crop_size,
    )


# ---------------------------------------------------------------------------
# Scoreboard Visibility Detector
# ---------------------------------------------------------------------------


def _sample_strip_rgb(img: Image.Image, box: Tuple[int, int, int, int]) -> Tuple[float, float, float]:
    crop = img.crop(box)
    raw = crop.tobytes()
    n = len(raw) // 3
    if n <= 0:
        return (0.0, 0.0, 0.0)
    r = sum(raw[0::3]) / n
    g = sum(raw[1::3]) / n
    b = sum(raw[2::3]) / n
    return (r, g, b)


def _mean_luma(rgb: Tuple[float, float, float]) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def is_scoreboard_visible(
    img: Image.Image,
    crop_origin: Tuple[int, int] = (0, 0),
    full_size: Optional[Tuple[int, int]] = None,
) -> Tuple[bool, str]:
    """Return (visible, reason) verifying the Marvel Rivals Tab scoreboard is open."""
    cw, ch = img.size
    w, h = full_size if full_size is not None else (cw, ch)
    if w < 640 or h < 360 or cw < 300 or ch < 150:
        return (False, "image_too_small")

    rgb_img = img if img.mode == "RGB" else img.convert("RGB")

    left_samples: List[Tuple[float, float, float]] = []
    right_samples: List[Tuple[float, float, float]] = []
    left_blue = 0
    right_red = 0

    for row in range(NUM_ROWS):
        y_ref = ROW_Y0 + row * ROW_STRIDE + TINT_Y_OFF
        l_box = project_box(YOUR_TINT_X[0], y_ref - 1.5, YOUR_TINT_X[1], y_ref + 1.5, w, h, crop_origin, (cw, ch))
        r_box = project_box(ENEMY_TINT_X[0], y_ref - 1.5, ENEMY_TINT_X[1], y_ref + 1.5, w, h, crop_origin, (cw, ch))
        lc = _sample_strip_rgb(rgb_img, l_box)
        rc = _sample_strip_rgb(rgb_img, r_box)
        left_samples.append(lc)
        right_samples.append(rc)
        if (lc[2] - lc[0]) >= 14.0 and lc[2] >= 40.0:
            left_blue += 1
        if (rc[0] - rc[2]) >= 14.0 and rc[0] >= 40.0:
            right_red += 1

    # Standard default Marvel Rivals blue-left / red-right scoreboard
    if left_blue >= 4 and right_red >= 4:
        return (True, "standard_tint")

    # Colorblind / custom team colors fallback: check bright horizontal header divider
    # + consistent distinct left vs right row tint bands across the 6 rows.
    l_div = _mean_luma(_sample_strip_rgb(rgb_img, project_box(HEADER_DIVIDER_LEFT_X[0], HEADER_DIVIDER_Y - 1.0, HEADER_DIVIDER_LEFT_X[1], HEADER_DIVIDER_Y + 1.0, w, h, crop_origin, (cw, ch))))
    l_abv = _mean_luma(_sample_strip_rgb(rgb_img, project_box(HEADER_DIVIDER_LEFT_X[0], HEADER_DIVIDER_Y - 5.0, HEADER_DIVIDER_LEFT_X[1], HEADER_DIVIDER_Y - 3.0, w, h, crop_origin, (cw, ch))))
    l_bel = _mean_luma(_sample_strip_rgb(rgb_img, project_box(HEADER_DIVIDER_LEFT_X[0], HEADER_DIVIDER_Y + 3.0, HEADER_DIVIDER_LEFT_X[1], HEADER_DIVIDER_Y + 5.0, w, h, crop_origin, (cw, ch))))

    r_div = _mean_luma(_sample_strip_rgb(rgb_img, project_box(HEADER_DIVIDER_RIGHT_X[0], HEADER_DIVIDER_Y - 1.0, HEADER_DIVIDER_RIGHT_X[1], HEADER_DIVIDER_Y + 1.0, w, h, crop_origin, (cw, ch))))
    r_abv = _mean_luma(_sample_strip_rgb(rgb_img, project_box(HEADER_DIVIDER_RIGHT_X[0], HEADER_DIVIDER_Y - 5.0, HEADER_DIVIDER_RIGHT_X[1], HEADER_DIVIDER_Y - 3.0, w, h, crop_origin, (cw, ch))))
    r_bel = _mean_luma(_sample_strip_rgb(rgb_img, project_box(HEADER_DIVIDER_RIGHT_X[0], HEADER_DIVIDER_Y + 3.0, HEADER_DIVIDER_RIGHT_X[1], HEADER_DIVIDER_Y + 5.0, w, h, crop_origin, (cw, ch))))

    has_divider = (l_div - max(l_abv, l_bel) >= 14.0) and (r_div - max(r_abv, r_bel) >= 14.0)
    if has_divider:
        l_mean = tuple(sum(c[i] for c in left_samples) / NUM_ROWS for i in range(3))
        r_mean = tuple(sum(c[i] for c in right_samples) / NUM_ROWS for i in range(3))
        l_std = math.sqrt(
            sum(sum((c[i] - l_mean[i]) ** 2 for i in range(3)) for c in left_samples) / (NUM_ROWS * 3)
        )
        r_std = math.sqrt(
            sum(sum((c[i] - r_mean[i]) ** 2 for i in range(3)) for c in right_samples) / (NUM_ROWS * 3)
        )
        lr_dist = math.sqrt(sum((l_mean[i] - r_mean[i]) ** 2 for i in range(3)))
        if l_std <= 28.0 and r_std <= 28.0 and lr_dist >= 25.0:
            return (True, "divider_and_bands")

    return (False, f"no_scoreboard(blue={left_blue},red={right_red})")


# ---------------------------------------------------------------------------
# Fast Alpha-Masked ZNCC Hero Portrait Matcher (Pure Python + Pillow)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CompiledTemplate:
    hero_id: int
    hero_name: str
    slug: str
    is_lord: bool
    n: int
    inv_n: float
    inv_3n: float
    getter: Callable[[Sequence[int]], Tuple[int, ...]]
    nr: Tuple[float, ...]
    ng: Tuple[float, ...]
    nb: Tuple[float, ...]
    ar: Tuple[float, ...]
    ag: Tuple[float, ...]
    ab: Tuple[float, ...]


def _zero_mean_unit(vals: List[float]) -> Optional[Tuple[float, ...]]:
    n = len(vals)
    if n < 12:
        return None
    mean = sum(vals) / n
    centered = [v - mean for v in vals]
    norm_sq = math.sumprod(centered, centered)
    if norm_sq < 1e-6:
        return None
    inv = 1.0 / math.sqrt(norm_sq)
    return tuple(v * inv for v in centered)


def _compile_template(
    hero: HeroMeta,
    path: Path,
    is_lord: bool,
    crop_box: Optional[Tuple[float, float, float, float]] = None,
) -> Optional[_CompiledTemplate]:
    try:
        im = Image.open(path).convert("RGBA")
    except Exception:
        return None
    if crop_box is not None:
        aw, ah = im.size
        im = im.crop((crop_box[0] * aw, crop_box[1] * ah, crop_box[2] * aw, crop_box[3] * ah))
    im = im.resize((TEMPLATE_SIZE, TEMPLATE_SIZE), Image.Resampling.BILINEAR)
    raw = im.tobytes()

    ace_cutoff = int(TEMPLATE_SIZE * 0.68)
    badge_x_max = int(TEMPLATE_SIZE * 0.30)
    badge_y_min = int(TEMPLATE_SIZE * 0.70)
    mask: List[int] = []
    tr: List[float] = []
    tg: List[float] = []
    tb: List[float] = []

    for idx in range(TEMPLATE_SIZE * TEMPLATE_SIZE):
        x = idx % TEMPLATE_SIZE
        y = idx // TEMPLATE_SIZE
        if x == 0 or y == 0 or x == TEMPLATE_SIZE - 1 or y == TEMPLATE_SIZE - 1:
            continue
        if (x + y) < ace_cutoff:
            continue  # Exclude top-left ACE diagonal ribbon region
        if x < badge_x_max and y >= badge_y_min:
            continue  # Exclude bottom-left Team-Up / seasonal anchor badge
        off = idx * 4
        if raw[off + 3] < 200:
            continue  # Exclude transparent background (invariant to team color / Lord glow)
        mask.append(idx)
        tr.append(float(raw[off]))
        tg.append(float(raw[off + 1]))
        tb.append(float(raw[off + 2]))

    n = len(mask)
    if n < 12:
        return None
    nr = _zero_mean_unit(tr)
    ng = _zero_mean_unit(tg)
    nb = _zero_mean_unit(tb)
    nall = _zero_mean_unit(tr + tg + tb)
    if nr is None or ng is None or nb is None or nall is None:
        return None

    return _CompiledTemplate(
        hero_id=hero.id,
        hero_name=hero.name,
        slug=hero.slug,
        is_lord=is_lord,
        n=n,
        inv_n=1.0 / n,
        inv_3n=1.0 / (3.0 * n),
        getter=itemgetter(*mask),
        nr=nr,
        ng=ng,
        nb=nb,
        ar=nall[:n],
        ag=nall[n : 2 * n],
        ab=nall[2 * n :],
    )


class HeroPortraitMatcher:
    """Matches cropped Tab-scoreboard hero portraits against bundled normal & Lord assets."""

    def __init__(self, assets_dir: Optional[Path] = None) -> None:
        self._assets_dir = assets_dir if assets_dir is not None else ASSETS_DIR
        self._lock = threading.Lock()
        self._normal_templates: Optional[Tuple[_CompiledTemplate, ...]] = None
        self._extra_templates: Optional[Tuple[_CompiledTemplate, ...]] = None
        self._role_templates: Optional[Dict[str, Tuple[float, ...]]] = None

    def _ensure_role_templates(self) -> Dict[str, Tuple[float, ...]]:
        if self._role_templates is not None:
            return self._role_templates
        with self._lock:
            if self._role_templates is not None:
                return self._role_templates
            loaded: Dict[str, Tuple[float, ...]] = {}
            roles_dir = self._assets_dir / "roles"
            for role_name in ("vanguard", "duelist", "strategist"):
                p = roles_dir / f"{role_name}.png"
                if not p.is_file():
                    continue
                try:
                    with Image.open(p) as opened:
                        im = opened.convert("RGBA").resize((TEMPLATE_SIZE, TEMPLATE_SIZE), Image.Resampling.BILINEAR)
                    alpha_bytes = im.getchannel("A").tobytes()
                    vec = _zero_mean_unit([float(b) for b in alpha_bytes])
                    if vec is not None:
                        loaded[role_name] = vec
                except Exception:
                    continue
            self._role_templates = loaded
            return loaded

    def classify_role_emblem(
        self,
        crop: Image.Image,
        min_score: float = 0.48,
        min_margin: float = 0.08,
    ) -> Optional[str]:
        """Classify a Tab role emblem crop into 'vanguard', 'duelist', or 'strategist'."""
        tpls = self._ensure_role_templates()
        if not tpls:
            return None
        gray = crop.convert("L").resize((TEMPLATE_SIZE, TEMPLATE_SIZE), Image.Resampling.BILINEAR)
        vals = [float(b) for b in gray.tobytes()]
        n = len(vals)
        if n == 0:
            return None
        mean = sum(vals) / n
        centered = [v - mean for v in vals]
        norm_sq = math.sumprod(centered, centered)
        if norm_sq < 1e-6:
            return None
        inv_norm = 1.0 / math.sqrt(norm_sq)

        best_role: Optional[str] = None
        best_sc = -2.0
        second_sc = -2.0
        for role_name, tpl_vec in tpls.items():
            sc = math.sumprod(centered, tpl_vec) * inv_norm
            if sc > best_sc:
                second_sc = best_sc
                best_sc = sc
                best_role = role_name
            elif sc > second_sc:
                second_sc = sc

        margin = best_sc - second_sc if second_sc > -1.5 else 1.0
        if best_role is None or best_sc < min_score or margin < min_margin:
            return None
        return best_role

    def ensure_loaded(self) -> Tuple[_CompiledTemplate, ...]:
        if self._normal_templates is not None and self._extra_templates is not None:
            return self._normal_templates + self._extra_templates
        with self._lock:
            if self._normal_templates is not None and self._extra_templates is not None:
                return self._normal_templates + self._extra_templates
            normal_list: List[_CompiledTemplate] = []
            extra_list: List[_CompiledTemplate] = []
            heroes_dir = self._assets_dir / "heroes"
            normal_dir = heroes_dir / "normal"
            lord_dir = heroes_dir / "lord"

            for hero in HEROES_BY_ID.values():
                if hero.id in CANONICAL_BAN_HERO_IDS:
                    continue
                np = normal_dir / f"{hero.slug}.png"
                if np.is_file():
                    t = _compile_template(hero, np, is_lord=False, crop_box=None)
                    if t is not None:
                        normal_list.append(t)
                lp = lord_dir / f"{hero.slug}.png"
                if lp.is_file():
                    t_zoom = _compile_template(hero, lp, is_lord=True, crop_box=LORD_ZOOM_CROP)
                    if t_zoom is not None:
                        extra_list.append(t_zoom)
                    t_top = _compile_template(hero, lp, is_lord=True, crop_box=LORD_TOP_ZOOM_CROP)
                    if t_top is not None:
                        extra_list.append(t_top)
                    t_full = _compile_template(hero, lp, is_lord=True, crop_box=None)
                    if t_full is not None:
                        extra_list.append(t_full)

                # Dual-form heroes (Cloak & Dagger show Dagger or Cloak solo on Tab)
                if hero.slug == "cloak-dagger":
                    for is_l, box in CLOAK_DAGGER_EXTRA_CROPS:
                        src_p = lp if is_l else np
                        if src_p.is_file():
                            t_sub = _compile_template(hero, src_p, is_lord=is_l, crop_box=box)
                            if t_sub is not None:
                                extra_list.append(t_sub)

            self._normal_templates = tuple(normal_list)
            self._extra_templates = tuple(extra_list)
            return self._normal_templates + self._extra_templates

    @staticmethod
    def _eval_templates(
        templates: Tuple[_CompiledTemplate, ...],
        rs: bytes,
        gs: bytes,
        bs: bytes,
        best_by_hero: Dict[int, Tuple[float, float, _CompiledTemplate]],
    ) -> None:
        sumprod = math.sumprod
        sqrt = math.sqrt
        for tpl in templates:
            cr = tpl.getter(rs)
            cg = tpl.getter(gs)
            cb = tpl.getter(bs)

            sr = sum(cr)
            sg = sum(cg)
            sb = sum(cb)
            sqr = sumprod(cr, cr)
            sqg = sumprod(cg, cg)
            sqb = sumprod(cb, cb)

            vr = sqr - sr * sr * tpl.inv_n
            vg = sqg - sg * sg * tpl.inv_n
            vb = sqb - sb * sb * tpl.inv_n

            zr = (sumprod(cr, tpl.nr) / sqrt(vr)) if vr > 1e-6 else 0.0
            zg = (sumprod(cg, tpl.ng) / sqrt(vg)) if vg > 1e-6 else 0.0
            zb = (sumprod(cb, tpl.nb) / sqrt(vb)) if vb > 1e-6 else 0.0
            s_ch = (zr + zg + zb) * (1.0 / 3.0)

            s3 = sr + sg + sb
            v3 = (sqr + sqg + sqb) - s3 * s3 * tpl.inv_3n
            if v3 > 1e-6:
                s_rgb = (
                    sumprod(cr, tpl.ar) + sumprod(cg, tpl.ag) + sumprod(cb, tpl.ab)
                ) / sqrt(v3)
            else:
                s_rgb = 0.0

            score = 0.75 * s_ch + 0.25 * s_rgb
            prev = best_by_hero.get(tpl.hero_id)
            if prev is None or score > prev[0]:
                best_by_hero[tpl.hero_id] = (score, s_ch, tpl)

    @staticmethod
    def _top_two(
        best_by_hero: Dict[int, Tuple[float, float, _CompiledTemplate]],
    ) -> Tuple[float, float, Optional[_CompiledTemplate], float]:
        top_score = -2.0
        top_ch = -2.0
        top_tpl: Optional[_CompiledTemplate] = None
        second_score = -2.0
        for sc, ch, tpl in best_by_hero.values():
            if sc > top_score:
                second_score = top_score
                top_score = sc
                top_ch = ch
                top_tpl = tpl
            elif sc > second_score:
                second_score = sc
        margin = top_score - second_score if second_score > -1.5 else 1.0
        return (top_score, top_ch, top_tpl, margin)

    def match_portrait(
        self,
        crop: Image.Image,
        min_score: float = MIN_MATCH_SCORE,
        min_channel_score: float = MIN_CHANNEL_SCORE,
        min_margin: float = MIN_MATCH_MARGIN,
    ) -> Optional[HeroMatch]:
        """Return best HeroMatch or None if the slot is unrevealed (?) or ambiguous."""
        self.ensure_loaded()
        normal_tpls = self._normal_templates or ()
        extra_tpls = self._extra_templates or ()
        if not normal_tpls and not extra_tpls:
            return None

        rgb = crop if crop.mode == "RGB" else crop.convert("RGB")
        small = rgb.resize((TEMPLATE_SIZE, TEMPLATE_SIZE), Image.Resampling.BILINEAR)
        raw = small.tobytes()
        rs = raw[0::3]
        gs = raw[1::3]
        bs = raw[2::3]

        # Fast tier 1: evaluate standard normal portraits first; early-exit on clear lock (>= 0.85)
        best_by_hero: Dict[int, Tuple[float, float, _CompiledTemplate]] = {}
        self._eval_templates(normal_tpls, rs, gs, bs, best_by_hero)
        top_score, top_ch, top_tpl, margin = self._top_two(best_by_hero)

        if not (top_tpl is not None and top_score >= 0.85 and top_ch >= 0.82 and margin >= 0.25):
            # Tier 2: evaluate Lord zoomed/top/full and dual-form Cloak & Dagger templates
            self._eval_templates(extra_tpls, rs, gs, bs, best_by_hero)
            top_score, top_ch, top_tpl, margin = self._top_two(best_by_hero)

        if top_tpl is None:
            return None

        if top_score < min_score or top_ch < min_channel_score or margin < min_margin:
            return None

        return HeroMatch(
            hero_id=top_tpl.hero_id,
            hero_name=top_tpl.hero_name,
            slug=top_tpl.slug,
            score=round(top_score, 4),
            channel_score=round(top_ch, 4),
            margin=round(margin, 4),
            is_lord=top_tpl.is_lord,
        )


# ---------------------------------------------------------------------------
# Persistent Built-In Windows OCR Helper (Windows.Media.Ocr)
# ---------------------------------------------------------------------------

_OCR_WORKER_PS = r"""
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    $langs = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
    if ($langs.Count -gt 0) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langs[0])
    }
}
Write-Output '{"ready":true}'
[Console]::Out.Flush()
while ($true) {
    $path = [Console]::In.ReadLine()
    if ($null -eq $path -or $path -eq '__QUIT__') { break }
    $path = $path.Trim()
    if (-not $path) { continue }
    try {
        if ($null -eq $engine) {
            Write-Output '{"lines":[]}'
        } else {
            $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
            $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
            try {
                $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
                $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
                try {
                    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                    $items = New-Object System.Collections.ArrayList
                    foreach ($line in $result.Lines) {
                        $x0 = 999999.0; $y0 = 999999.0; $x1 = 0.0; $y1 = 0.0
                        foreach ($w in $line.Words) {
                            $r = $w.BoundingRect
                            if ($r.X -lt $x0) { $x0 = $r.X }
                            if ($r.Y -lt $y0) { $y0 = $r.Y }
                            if (($r.X + $r.Width) -gt $x1) { $x1 = $r.X + $r.Width }
                            if (($r.Y + $r.Height) -gt $y1) { $y1 = $r.Y + $r.Height }
                        }
                        if ($x0 -gt $x1) { $x0 = 0.0; $y0 = 0.0; $x1 = 0.0; $y1 = 0.0 }
                        $yAvg = ($y0 + $y1) * 0.5
                        [void]$items.Add(@([int][Math]::Round($yAvg), [string]$line.Text, [int][Math]::Round($x0), [int][Math]::Round($y0), [int][Math]::Round($x1), [int][Math]::Round($y1)))
                    }
                    $payload = @{ lines = $items } | ConvertTo-Json -Compress -Depth 4
                    Write-Output $payload
                } finally {
                    $bitmap.Dispose()
                }
            } finally {
                $stream.Dispose()
            }
        }
    } catch {
        Write-Output '{"lines":[]}'
    }
    [Console]::Out.Flush()
}
"""


class WindowsNameOcr:
    """Lazy persistent hidden PowerShell WinRT OCR bridge for fast batch player-name recognition."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._script_path: Optional[Path] = None
        self._temp_dir = Path(tempfile.gettempdir()) / "rivals_live_ocr"
        self._closed = False
        self._unavailable = os.name != "nt"
        self._primed = False

    def _ensure_started(self) -> bool:
        if self._closed or self._unavailable:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._stop_proc()
        try:
            self._temp_dir.mkdir(parents=True, exist_ok=True)
            script_path = self._temp_dir / f"ocr_worker_{os.getpid()}.ps1"
            script_path.write_text(_OCR_WORKER_PS, encoding="utf-8")
            self._script_path = script_path

            ps_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            ps_cmd = str(ps_exe) if ps_exe.is_file() else "powershell"

            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            proc = subprocess.Popen(
                [
                    ps_cmd,
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation_flags,
            )
            # Wait for ready banner (with a bounded wait on a helper thread)
            ready = self._readline_with_timeout(proc, timeout=8.0)
            if ready and '"ready":true' in ready:
                self._proc = proc
                return True
            try:
                proc.kill()
            except Exception:
                pass
            return False
        except Exception:
            self._unavailable = True
            return False

    @staticmethod
    def _readline_with_timeout(proc: subprocess.Popen[str], timeout: float) -> Optional[str]:
        if proc.stdout is None:
            return None
        out_q: queue.Queue[Optional[str]] = queue.Queue(maxsize=1)

        def _reader() -> None:
            try:
                line = proc.stdout.readline()  # type: ignore[union-attr]
                out_q.put(line)
            except Exception:
                out_q.put(None)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        try:
            return out_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def warm_up(self) -> bool:
        """Pre-start the hidden Windows OCR worker & prime WinRT model so first Tab press is instant."""
        with self._lock:
            if not self._ensure_started():
                return False
            if self._primed or self._proc is None or self._proc.stdin is None:
                return True
            tmp_img = self._temp_dir / f"warmup_{uuid.uuid4().hex[:10]}.bmp"
            try:
                Image.new("RGB", (96, 32), (12, 16, 28)).save(tmp_img, format="BMP")
                self._proc.stdin.write(str(tmp_img) + "\n")
                self._proc.stdin.flush()
                raw_line = self._readline_with_timeout(self._proc, timeout=8.0)
                if raw_line:
                    self._primed = True
                    return True
                self._stop_proc()
                return False
            except Exception:
                self._stop_proc()
                return False
            finally:
                try:
                    tmp_img.unlink(missing_ok=True)
                except OSError:
                    pass

    def read_scoreboard_names(
        self,
        img: Image.Image,
        crop_origin: Tuple[int, int] = (0, 0),
        full_size: Optional[Tuple[int, int]] = None,
    ) -> Dict[Tuple[str, int], str]:
        """Extract all 12 scoreboard player names in a single batched Windows OCR pass."""
        with self._lock:
            if not self._ensure_started() or self._proc is None or self._proc.stdin is None:
                return {}

            cw, ch = img.size
            w, h = full_size if full_size is not None else (cw, ch)
            rgb = img if img.mode == "RGB" else img.convert("RGB")

            slots: List[Tuple[str, int]] = []
            sheet = Image.new("RGB", (OCR_OUT_W, 12 * OCR_SLOT_H), (12, 16, 28))
            slot_idx = 0
            for side in ("your", "enemy"):
                for row in range(NUM_ROWS):
                    slots.append((side, row))
                    box = name_box(side, row, w, h, crop_origin=crop_origin, crop_size=(cw, ch))
                    crop = rgb.crop(box)
                    scale_y = min(1.8, (OCR_SLOT_H - 12) / max(1, crop.height))
                    nw = max(1, min(OCR_OUT_W - 20, int(round(crop.width * scale_y))))
                    nh = max(1, min(OCR_SLOT_H - 8, int(round(crop.height * scale_y))))
                    up = crop.resize((nw, nh), Image.Resampling.BICUBIC)
                    sheet.paste(up, (10, slot_idx * OCR_SLOT_H + (OCR_SLOT_H - nh) // 2))
                    slot_idx += 1

            tmp_img = self._temp_dir / f"scan_{uuid.uuid4().hex[:12]}.bmp"
            try:
                sheet.save(tmp_img, format="BMP")
                self._proc.stdin.write(str(tmp_img) + "\n")
                self._proc.stdin.flush()
                raw_line = self._readline_with_timeout(self._proc, timeout=6.0)
            except Exception:
                self._stop_proc()
                return {}
            finally:
                try:
                    tmp_img.unlink(missing_ok=True)
                except OSError:
                    pass

            if not raw_line:
                self._stop_proc()
                return {}
            self._primed = True

            try:
                payload = json.loads(raw_line)
            except Exception:
                return {}

            lines = payload.get("lines")
            if not isinstance(lines, list):
                return {}

            # PowerShell ConvertTo-Json unwraps a single-element list into [y, text, ...]
            if len(lines) >= 2 and isinstance(lines[0], (int, float)) and isinstance(lines[1], str):
                lines = [lines]

            grouped: Dict[int, List[str]] = {}
            for item in lines:
                if not isinstance(item, list) or len(item) < 2:
                    continue
                try:
                    y_pos = int(item[0])
                except (TypeError, ValueError):
                    continue
                txt = str(item[1]).strip()
                if not txt:
                    continue
                idx = max(0, min(11, y_pos // OCR_SLOT_H))
                grouped.setdefault(idx, []).append(txt)

            results: Dict[Tuple[str, int], str] = {}
            for idx, parts in grouped.items():
                results[slots[idx]] = " ".join(parts).strip()
            return results

    def read_image_lines(
        self,
        img: Image.Image,
    ) -> List[Tuple[int, int, int, int, str]]:
        """Run one WinRT OCR pass on img and return [(x0, y0, x1, y1, text), ...] in img coordinates."""
        with self._lock:
            if not self._ensure_started() or self._proc is None or self._proc.stdin is None:
                return []
            rgb = img if img.mode == "RGB" else img.convert("RGB")
            tmp_img = self._temp_dir / f"pb_{uuid.uuid4().hex[:12]}.bmp"
            try:
                rgb.save(tmp_img, format="BMP")
                self._proc.stdin.write(str(tmp_img) + "\n")
                self._proc.stdin.flush()
                raw_line = self._readline_with_timeout(self._proc, timeout=6.0)
            except Exception:
                self._stop_proc()
                return []
            finally:
                try:
                    tmp_img.unlink(missing_ok=True)
                except OSError:
                    pass

            if not raw_line:
                self._stop_proc()
                return []
            self._primed = True

            try:
                payload = json.loads(raw_line)
            except Exception:
                return []

            lines = payload.get("lines")
            if not isinstance(lines, list):
                return []
            if len(lines) >= 2 and isinstance(lines[0], (int, float)) and isinstance(lines[1], str):
                lines = [lines]

            out: List[Tuple[int, int, int, int, str]] = []
            for item in lines:
                if not isinstance(item, list) or len(item) < 2:
                    continue
                txt = str(item[1]).strip()
                if not txt:
                    continue
                if len(item) >= 6:
                    try:
                        out.append((int(item[2]), int(item[3]), int(item[4]), int(item[5]), txt))
                    except (TypeError, ValueError):
                        continue
                else:
                    try:
                        y_pos = int(item[0])
                        out.append((0, max(0, y_pos - 12), rgb.width, y_pos + 12, txt))
                    except (TypeError, ValueError):
                        continue
            return out

    def _stop_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._primed = False
        if proc is not None:
            try:
                if proc.stdin is not None and proc.poll() is None:
                    proc.stdin.write("__QUIT__\n")
                    proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop_proc()
            if self._script_path is not None:
                try:
                    self._script_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self._script_path = None


# ---------------------------------------------------------------------------
# Player Name Fuzzy Normalization & Optimal 1-to-1 Team Row Assignment
# ---------------------------------------------------------------------------


def normalize_player_name(name: str) -> str:
    """Fold accents/special Latin glyphs and strip punctuation for OCR-tolerant matching."""
    if not name:
        return ""
    translated = name.translate(_LATIN_TRANSLATE)
    decomposed = unicodedata.normalize("NFKD", translated)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", stripped.lower())


def name_similarity(ocr_name: str, member_name: str) -> float:
    """Return OCR-tolerant name similarity in [0.0, 1.0]."""
    a = normalize_player_name(ocr_name)
    b = normalize_player_name(member_name)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    # Bonus when one string is a clear substring/suffix (e.g. truncated prefix/diacritic drop)
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 3 and short in long_:
        ratio = max(ratio, 0.72 + 0.25 * (len(short) / len(long_)))
    # Shared suffix bonus helps stylized prefix glyphs like 'Kìryü' vs 'IQryü'
    common_suffix = 0
    for ca, cb in zip(reversed(a), reversed(b)):
        if ca == cb:
            common_suffix += 1
        else:
            break
    if common_suffix >= 3:
        ratio = max(ratio, min(0.88, ratio + 0.12 * (common_suffix / max(len(a), len(b)))))
    return min(1.0, ratio)


def _member_hero_affinity(member: LiveMember, hero_id: Optional[int]) -> float:
    """Return small [0.0..0.35] tiebreaker when a row's detected hero matches a member's hero pool."""
    if hero_id is None:
        return 0.0
    for idx, th in enumerate(member.top_heroes[:5]):
        if th.hero_id == hero_id:
            return 0.35 - idx * 0.04
    for idx, ph in enumerate(member.proficiency_heroes[:5]):
        if ph.hero_id == hero_id:
            return 0.22 - idx * 0.02
    return 0.0


def _is_hidden_member(member: LiveMember) -> bool:
    if member.uid is None:
        return True
    norm = normalize_player_name(member.name)
    return norm in ("", "hidden", "hiddenplayer", "unknown", "anonymous")


def assign_team_rows_to_members(
    members: Sequence[LiveMember],
    ocr_names: Mapping[int, str],
    hero_matches: Mapping[int, Optional[HeroMatch]],
    existing_map: Optional[Mapping[int, str]] = None,
) -> Dict[int, str]:
    """Compute optimal 1-to-1 assignment from scoreboard row_index (0..5) -> member.entry_key.

    Uses exact global maximum-weight bipartite matching (<= 6! = 720 permutations), so a fuzzy
    name never steals another player's exact match, and handles Hidden Players cleanly via
    process-of-elimination and hero-pool affinity.
    """
    if not members:
        return {}

    valid_entry_keys = {m.entry_key for m in members}
    n_members = min(NUM_ROWS, len(members))
    member_list = list(members[:n_members])

    has_any_ocr = any(bool((ocr_names.get(r) or "").strip()) for r in range(NUM_ROWS))
    has_visible_members = any(not _is_hidden_member(m) for m in member_list)
    if not has_any_ocr and has_visible_members and not existing_map:
        return {}

    # Build weight table: weight[row][m_idx]
    name_scores: List[List[float]] = [[0.0] * n_members for _ in range(NUM_ROWS)]
    total_weights: List[List[float]] = [[0.0] * n_members for _ in range(NUM_ROWS)]

    for r in range(NUM_ROWS):
        ocr_txt = (ocr_names.get(r) or "").strip()
        hm = hero_matches.get(r)
        hid = hm.hero_id if hm is not None else None
        prev_key = existing_map.get(r) if existing_map else None

        for m_idx, member in enumerate(member_list):
            hidden = _is_hidden_member(member)
            ns = 0.0 if (hidden or not ocr_txt) else name_similarity(ocr_txt, member.name)
            name_scores[r][m_idx] = ns

            w = ns * 2.0
            if ns >= 0.999:
                w += 1.0  # Strong exact-match lock
            # Subtle continuity tiebreaker if we already mapped this row in an earlier Tab scan
            if prev_key == member.entry_key and prev_key in valid_entry_keys:
                w += 0.25 if not ocr_txt else 0.15
            # Hero affinity tiebreaker (helps match Hidden Players when names aren't visible in /live)
            aff = _member_hero_affinity(member, hid)
            if hidden or not ocr_txt:
                w += aff
            else:
                w += aff * 0.20
            total_weights[r][m_idx] = w

    # Exact max-weight assignment of member indices to distinct rows (0..5)
    best_weight = -1.0
    best_perm: Optional[Tuple[int, ...]] = None
    row_indices = range(NUM_ROWS)
    for perm in itertools.permutations(row_indices, n_members):
        w_sum = 0.0
        for m_idx, r in enumerate(perm):
            w_sum += total_weights[r][m_idx]
        if w_sum > best_weight:
            best_weight = w_sum
            best_perm = perm

    if best_perm is None:
        return {}

    # Accept confident matches first
    assigned: Dict[int, str] = {}
    used_rows = set()
    used_members = set()

    for m_idx, r in enumerate(best_perm):
        member = member_list[m_idx]
        ns = name_scores[r][m_idx]
        prev_ok = existing_map is not None and existing_map.get(r) == member.entry_key
        has_ocr = bool((ocr_names.get(r) or "").strip())

        if ns >= 0.48:
            assigned[r] = member.entry_key
            used_rows.add(r)
            used_members.add(m_idx)
        elif prev_ok and (not has_ocr or _is_hidden_member(member)):
            assigned[r] = member.entry_key
            used_rows.add(r)
            used_members.add(m_idx)

    # Process of elimination: if exactly 1 member remains unmatched and there are active rows
    # (or 1 remaining row out of n_members rows with either OCR name or hero portrait), lock it in!
    remaining_members = [i for i in range(n_members) if i not in used_members]
    active_rows = [
        r
        for r in range(NUM_ROWS)
        if r not in used_rows and (bool((ocr_names.get(r) or "").strip()) or hero_matches.get(r) is not None)
    ]

    if len(remaining_members) == 1 and len(active_rows) == 1:
        m_idx = remaining_members[0]
        r = active_rows[0]
        # Guard: only eliminate if at least some other members matched (or lobby has 1 player)
        if len(assigned) >= max(1, n_members - 1) or n_members == 1:
            assigned[r] = member_list[m_idx].entry_key
            used_rows.add(r)
            used_members.add(m_idx)
    elif remaining_members and active_rows:
        # Handle multiple hidden players or OCR-garbled rows: keep optimal permutation pairs
        # that have meaningful name similarity (>= 0.30) or hero affinity (> 0.15)
        for m_idx in list(remaining_members):
            r = best_perm[m_idx]
            if r not in active_rows:
                continue
            member = member_list[m_idx]
            ns = name_scores[r][m_idx]
            hm = hero_matches.get(r)
            aff = _member_hero_affinity(member, hm.hero_id if hm is not None else None)
            if ns >= 0.30 or (_is_hidden_member(member) and aff >= 0.18):
                assigned[r] = member.entry_key
                used_rows.add(r)
                used_members.add(m_idx)

        # Final 1-left elimination pass if the above narrowed it down to 1 remaining pair
        rem_m2 = [i for i in range(n_members) if i not in used_members]
        rem_r2 = [
            r
            for r in range(NUM_ROWS)
            if r not in used_rows and (bool((ocr_names.get(r) or "").strip()) or hero_matches.get(r) is not None)
        ]
        if len(rem_m2) == 1 and len(rem_r2) == 1 and len(assigned) >= max(1, n_members - 1):
            assigned[rem_r2[0]] = member_list[rem_m2[0]].entry_key

    return assigned


# ---------------------------------------------------------------------------
# End-to-End Scoreboard Analyzer (Testable Pure Logic + Pluggable OCR)
# ---------------------------------------------------------------------------


def _resolve_your_and_enemy_teams(live: LiveGame) -> Tuple[Optional[LiveTeam], Optional[LiveTeam]]:
    if not live.teams:
        return (None, None)
    your_team: Optional[LiveTeam] = None
    enemy_team: Optional[LiveTeam] = None
    for idx, team in enumerate(live.teams):
        lbl = team.label.lower()
        if "your" in lbl:
            your_team = team
        elif "enemy" in lbl:
            enemy_team = team
        elif idx == 0 and your_team is None:
            your_team = team
        elif enemy_team is None:
            enemy_team = team
    return (your_team, enemy_team)


def _score_team_name_alignment(
    team: Optional[LiveTeam],
    ocr_by_row: Mapping[int, str],
) -> float:
    """Sum best OCR name similarity for each row against non-hidden members of a team."""
    if team is None or not team.members:
        return 0.0
    visible_members = [m for m in team.members if not _is_hidden_member(m)]
    if not visible_members:
        return 0.0
    total = 0.0
    for r in range(NUM_ROWS):
        txt = (ocr_by_row.get(r) or "").strip()
        if not txt:
            continue
        best = max(name_similarity(txt, m.name) for m in visible_members)
        if best >= 0.45:
            total += best
    return total


class ScoreboardAnalyzer:
    """Combines visibility check, portrait matching, cached OCR row mapping, and live roster alignment."""

    def __init__(
        self,
        matcher: Optional[HeroPortraitMatcher] = None,
        ocr: Optional[WindowsNameOcr] = None,
        ocr_fn: Optional[Callable[[Image.Image], Dict[Tuple[str, int], str]]] = None,
        pick_ban_lines_fn: Optional[Callable[[Image.Image], List[Tuple[int, int, int, int, str]]]] = None,
    ) -> None:
        self.matcher = matcher if matcher is not None else HeroPortraitMatcher()
        self._ocr = ocr if (ocr is not None or ocr_fn is not None) else WindowsNameOcr()
        self._ocr_fn = ocr_fn
        self._pick_ban_lines_fn = pick_ban_lines_fn
        self._cached_match_key: Optional[Tuple[str, Optional[int]]] = None
        self._cached_row_map: Dict[Tuple[str, int], str] = {}
        self._cached_had_hidden: bool = False
        self._teams_swapped: bool = False

    def reset_cache(self) -> None:
        self._cached_match_key = None
        self._cached_row_map.clear()
        self._cached_had_hidden = False
        self._teams_swapped = False

    def close(self) -> None:
        if self._ocr is not None:
            self._ocr.close()

    def warm_up(self) -> None:
        self.matcher.ensure_loaded()
        if self._ocr is not None and self._ocr_fn is None:
            self._ocr.warm_up()

    def analyze_image(
        self,
        img: Image.Image,
        live: LiveGame,
        force_ocr: bool = False,
        now: Optional[float] = None,
        crop_origin: Tuple[int, int] = (0, 0),
        full_size: Optional[Tuple[int, int]] = None,
    ) -> ScoreboardScanResult:
        t0 = time.perf_counter()
        ts = time.time() if now is None else now
        match_key = (live.uid, live.start_time_seconds)

        if self._cached_match_key != match_key:
            self._cached_match_key = match_key
            self._cached_row_map = {}
            self._cached_had_hidden = live.has_hidden_players
            self._teams_swapped = False

        # Re-run OCR if hidden players just revealed on /live
        if self._cached_had_hidden and not live.has_hidden_players:
            force_ocr = True
            self._cached_had_hidden = False

        visible, vis_reason = is_scoreboard_visible(img, crop_origin=crop_origin, full_size=full_size)
        if not visible:
            return ScoreboardScanResult(
                match_key=match_key,
                scoreboard_visible=False,
                rows=(),
                mapped_picks={},
                row_map=dict(self._cached_row_map),
                detected_count=0,
                ocr_used=False,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                timestamp=ts,
                note=vis_reason,
            )

        rgb = img if img.mode == "RGB" else img.convert("RGB")
        rgb.load()  # Materialize pixel buffer before concurrent portrait matching + OCR
        cw, ch = rgb.size
        w, h = full_size if full_size is not None else (cw, ch)

        your_team, enemy_team = _resolve_your_and_enemy_teams(live)

        # Step 1 & 2 (concurrent): Always read THIS frame's player names via OCR in parallel
        # with matching all 12 hero portraits. Marvel Rivals re-sorts Tab rows by role whenever
        # players swap heroes mid-match, so matching names per-frame prevents row/hero swaps!
        ocr_box: List[Dict[Tuple[str, int], str]] = [{}]

        def _run_ocr() -> None:
            try:
                if self._ocr_fn is not None:
                    ocr_box[0] = dict(self._ocr_fn(rgb))
                elif self._ocr is not None:
                    ocr_box[0] = self._ocr.read_scoreboard_names(
                        rgb,
                        crop_origin=crop_origin,
                        full_size=(w, h),
                    )
            except Exception:
                ocr_box[0] = {}

        ocr_thread = threading.Thread(target=_run_ocr, name="ScoreboardOcrStep", daemon=True)
        ocr_thread.start()

        hero_matches: Dict[str, Dict[int, Optional[HeroMatch]]] = {"your": {}, "enemy": {}}
        for side in ("your", "enemy"):
            for row in range(NUM_ROWS):
                box = portrait_box(side, row, w, h, crop_origin=crop_origin, crop_size=(cw, ch))
                crop = rgb.crop(box)
                hm = self.matcher.match_portrait(crop)
                if hm is not None and hm.hero_id == DEADPOOL_HERO_ID:
                    r_box = role_box(side, row, w, h, crop_origin=crop_origin, crop_size=(cw, ch))
                    r_role = self.matcher.classify_role_emblem(rgb.crop(r_box))
                    if r_role is not None and r_role in DEADPOOL_ROLE_TO_HERO_ID:
                        role_hid = DEADPOOL_ROLE_TO_HERO_ID[r_role]
                        role_meta = HEROES_BY_ID.get(role_hid)
                        if role_meta is not None:
                            hm = HeroMatch(
                                hero_id=role_meta.id,
                                hero_name=role_meta.name,
                                slug=role_meta.slug,
                                score=hm.score,
                                channel_score=hm.channel_score,
                                margin=hm.margin,
                                is_lord=hm.is_lord,
                            )
                hero_matches[side][row] = hm

        ocr_thread.join()
        ocr_names_flat = ocr_box[0]
        ocr_used = True

        # Auto-detect swapped team orientation (happens in Quick Play backfills where
        # the user replaced a leaver and /live placed Your Team in teams[1]!)
        if your_team is not None and enemy_team is not None and ocr_names_flat:
            ocr_left = {r: ocr_names_flat.get(("your", r), "") for r in range(NUM_ROWS)}
            ocr_right = {r: ocr_names_flat.get(("enemy", r), "") for r in range(NUM_ROWS)}
            normal_score = _score_team_name_alignment(your_team, ocr_left) + _score_team_name_alignment(enemy_team, ocr_right)
            swapped_score = _score_team_name_alignment(enemy_team, ocr_left) + _score_team_name_alignment(your_team, ocr_right)
            if swapped_score > normal_score + 0.50:
                self._teams_swapped = True
            elif normal_score > swapped_score + 0.50:
                self._teams_swapped = False

        team_by_side: Dict[str, Optional[LiveTeam]] = (
            {"your": enemy_team, "enemy": your_team}
            if self._teams_swapped
            else {"your": your_team, "enemy": enemy_team}
        )

        # Step 3: Assign THIS frame's rows -> LiveMember entry_keys strictly from THIS frame's OCR
        rows_out: List[ScoreboardRowScan] = []
        mapped_picks: Dict[str, CurrentHeroPick] = {}
        frame_row_map: Dict[Tuple[str, int], str] = {}

        for side in ("your", "enemy"):
            team = team_by_side[side]
            side_ocr = {r: ocr_names_flat.get((side, r), "") for r in range(NUM_ROWS)}

            if team is not None and team.members:
                side_map = assign_team_rows_to_members(
                    members=team.members,
                    ocr_names=side_ocr,
                    hero_matches=hero_matches[side],
                    existing_map=None,
                )
                for r, ek in side_map.items():
                    frame_row_map[(side, r)] = ek

                for r in range(NUM_ROWS):
                    hm = hero_matches[side].get(r)
                    rows_out.append(
                        ScoreboardRowScan(
                            team_side=side,
                            row_index=r,
                            ocr_name=side_ocr.get(r, ""),
                            hero_match=hm,
                        )
                    )
                    ek = side_map.get(r)
                    if ek is not None and hm is not None:
                        mapped_picks[ek] = CurrentHeroPick(
                            hero_id=hm.hero_id,
                            source="auto",
                            updated_at=ts,
                            is_lord=hm.is_lord,
                            confidence=hm.score,
                        )
            else:
                for r in range(NUM_ROWS):
                    rows_out.append(
                        ScoreboardRowScan(
                            team_side=side,
                            row_index=r,
                            ocr_name=side_ocr.get(r, ""),
                            hero_match=hero_matches[side].get(r),
                        )
                    )

        self._cached_row_map = frame_row_map
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ScoreboardScanResult(
            match_key=match_key,
            scoreboard_visible=True,
            rows=tuple(rows_out),
            mapped_picks=mapped_picks,
            row_map=dict(frame_row_map),
            detected_count=len(mapped_picks),
            ocr_used=ocr_used,
            elapsed_ms=elapsed_ms,
            timestamp=ts,
            note=vis_reason,
            mode="scoreboard",
        )

    def analyze_pick_ban_image(
        self,
        img: Image.Image,
        live: LiveGame,
        now: Optional[float] = None,
        lines_fn: Optional[Callable[[Image.Image], List[Tuple[int, int, int, int, str]]]] = None,
    ) -> ScoreboardScanResult:
        """Detect teammate hero hovers during the Competitive Pick/Ban (Pre-Select) phase.

        Uses OCR bounding-box anchoring on the top phase banner and left teammate roster strip,
        matching hero portraits adjacent to each recognized teammate name (100% external & anti-cheat safe).
        """
        t0 = time.perf_counter()
        ts = time.time() if now is None else now
        match_key = (live.uid, live.start_time_seconds)

        rgb = img if img.mode == "RGB" else img.convert("RGB")
        w, h = rgb.size
        if w < 640 or h < 360:
            return ScoreboardScanResult(
                match_key=match_key,
                scoreboard_visible=False,
                rows=(),
                mapped_picks={},
                row_map={},
                detected_count=0,
                ocr_used=False,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                timestamp=ts,
                note="image_too_small",
                mode="pick_ban",
            )

        # Never misclassify an open Tab scoreboard as Pick/Ban
        tab_vis, _tab_reason = is_scoreboard_visible(rgb)
        if tab_vis:
            return ScoreboardScanResult(
                match_key=match_key,
                scoreboard_visible=False,
                rows=(),
                mapped_picks={},
                row_map={},
                detected_count=0,
                ocr_used=False,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                timestamp=ts,
                note="tab_scoreboard_open",
                mode="pick_ban",
            )

        # Build composite OCR image combining top phase banner + left teammate column (keeps OCR fast!)
        scale = min(w / REF_W, h / REF_H)
        top_box = (int(w * 0.12), 0, int(w * 0.88), int(h * 0.20))
        left_box = (0, int(h * 0.14), int(w * 0.42), int(h * 0.94))

        active_lines_fn = lines_fn or self._pick_ban_lines_fn
        top_lines: List[Tuple[int, int, int, int, str]] = []
        left_lines: List[Tuple[int, int, int, int, str]] = []

        if active_lines_fn is not None:
            all_lines = list(active_lines_fn(rgb))
            for lx0, ly0, lx1, ly1, txt in all_lines:
                cy = (ly0 + ly1) * 0.5
                cx = (lx0 + lx1) * 0.5
                if cy <= h * 0.22:
                    top_lines.append((lx0, ly0, lx1, ly1, txt))
                if cx <= w * 0.45 and cy >= h * 0.12:
                    left_lines.append((lx0, ly0, lx1, ly1, txt))
        elif self._ocr is not None:
            top_crop = rgb.crop(top_box)
            left_crop = rgb.crop(left_box)
            comp_w = max(top_crop.width, left_crop.width)
            gap_y = 24
            comp = Image.new("RGB", (comp_w, top_crop.height + gap_y + left_crop.height), (12, 16, 28))
            comp.paste(top_crop, (0, 0))
            left_y_off = top_crop.height + gap_y
            comp.paste(left_crop, (0, left_y_off))
            for lx0, ly0, lx1, ly1, txt in self._ocr.read_image_lines(comp):
                cy = (ly0 + ly1) * 0.5
                if cy < top_crop.height + gap_y * 0.5:
                    top_lines.append((lx0 + top_box[0], ly0 + top_box[1], lx1 + top_box[0], ly1 + top_box[1], txt))
                else:
                    left_lines.append(
                        (
                            lx0 + left_box[0],
                            ly0 - left_y_off + left_box[1],
                            lx1 + left_box[0],
                            ly1 - left_y_off + left_box[1],
                            txt,
                        )
                    )

        top_text_joined = " ".join(txt for *_b, txt in top_lines).lower()
        has_phase_header = any(kw in top_text_joined for kw in PICK_BAN_HEADER_KEYWORDS)

        your_team, enemy_team = _resolve_your_and_enemy_teams(live)
        ally_team = enemy_team if (self._teams_swapped and enemy_team is not None) else your_team
        if ally_team is None or not ally_team.members:
            return ScoreboardScanResult(
                match_key=match_key,
                scoreboard_visible=False,
                rows=(),
                mapped_picks={},
                row_map={},
                detected_count=0,
                ocr_used=True,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                timestamp=ts,
                note="no_ally_team",
                mode="pick_ban",
            )

        visible_allies = [m for m in ally_team.members if not _is_hidden_member(m)]
        # Match left-column OCR lines to Your Team members (greedy 1-to-1 best similarity >= 0.62)
        pair_scores: List[Tuple[float, LiveMember, Tuple[int, int, int, int, str]]] = []
        for member in visible_allies:
            for line in left_lines:
                sim = name_similarity(line[4], member.name)
                if sim >= 0.62:
                    pair_scores.append((sim, member, line))
        pair_scores.sort(key=lambda item: item[0], reverse=True)

        matched_allies: List[Tuple[LiveMember, Tuple[int, int, int, int, str]]] = []
        used_keys: set[str] = set()
        used_lines: set[int] = set()
        for _sim, member, line in pair_scores:
            lid = id(line)
            if member.entry_key in used_keys or lid in used_lines:
                continue
            used_keys.add(member.entry_key)
            used_lines.add(lid)
            matched_allies.append((member, line))

        # Gate: require either Pick/Ban header + >=1 teammate name, OR >=3 vertically-stacked teammate names on left
        is_pick_ban = (has_phase_header and len(matched_allies) >= 1) or (len(matched_allies) >= 3)
        if not is_pick_ban:
            return ScoreboardScanResult(
                match_key=match_key,
                scoreboard_visible=False,
                rows=(),
                mapped_picks={},
                row_map={},
                detected_count=0,
                ocr_used=True,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                timestamp=ts,
                note="not_pick_ban",
                mode="pick_ban",
            )

        self.matcher.ensure_loaded()
        teammate_hovers: Dict[str, CurrentHeroPick] = {}

        # Check OCR-anchored candidate portrait boxes adjacent to each teammate's name
        base_sizes = (int(round(72 * scale)), int(round(88 * scale)))
        pad_gap = max(6, int(round(10 * scale)))

        for member, (nx0, ny0, nx1, ny1, _txt) in matched_allies:
            ncx = (nx0 + nx1) // 2
            ncy = (ny0 + ny1) // 2
            best_hm: Optional[HeroMatch] = None
            best_box: Optional[Tuple[int, int, int, int]] = None

            for sz in base_sizes:
                if sz < 28:
                    continue
                half = sz // 2
                candidates = [
                    # Portrait directly to the left of teammate name (standard Ban/Pre-Select row)
                    (nx0 - pad_gap - sz, ncy - half, nx0 - pad_gap, ncy - half + sz),
                    (nx0 - pad_gap - sz - int(round(12 * scale)), ncy - half, nx0 - pad_gap - int(round(12 * scale)), ncy - half + sz),
                    # Portrait slightly above-left of name (name sits in lower half of teammate card)
                    (nx0 - pad_gap - sz, ny1 - sz, nx0 - pad_gap, ny1),
                    # Portrait directly above teammate name (vertical card variant)
                    (ncx - half, ny0 - pad_gap - sz, ncx - half + sz, ny0 - pad_gap),
                    # Portrait directly right of teammate name (mirrored card variant)
                    (nx1 + pad_gap, ncy - half, nx1 + pad_gap + sz, ncy - half + sz),
                ]
                for bx0, by0, bx1, by1 in candidates:
                    if bx0 < 0 or by0 < 0 or bx1 > w or by1 > h or (bx1 - bx0) < 24 or (by1 - by0) < 24:
                        continue
                    hm = self.matcher.match_portrait(
                        rgb.crop((bx0, by0, bx1, by1)),
                        min_score=0.60,
                        min_channel_score=0.54,
                        min_margin=0.12,
                    )
                    if hm is not None and (best_hm is None or hm.score > best_hm.score):
                        best_hm = hm
                        best_box = (bx0, by0, bx1, by1)
                if best_hm is not None and best_hm.score >= 0.80:
                    break

            if best_hm is not None:
                # If Deadpool is hovered and a role emblem is immediately left of portrait, resolve variant
                final_hid = best_hm.hero_id
                if final_hid == DEADPOOL_HERO_ID and best_box is not None:
                    rx1 = best_box[0] - max(2, int(round(3 * scale)))
                    rx0 = rx1 - max(18, int(round(30 * scale)))
                    rcy = (best_box[1] + best_box[3]) // 2
                    rhalf = max(10, int(round(16 * scale)))
                    if rx0 >= 0 and (rcy - rhalf) >= 0 and (rcy + rhalf) <= h:
                        r_role = self.matcher.classify_role_emblem(rgb.crop((rx0, rcy - rhalf, rx1, rcy + rhalf)))
                        if r_role in DEADPOOL_ROLE_TO_HERO_ID:
                            final_hid = DEADPOOL_ROLE_TO_HERO_ID[r_role]

                teammate_hovers[member.entry_key] = CurrentHeroPick(
                    hero_id=final_hid,
                    source="hover",
                    updated_at=ts,
                    is_lord=best_hm.is_lord,
                    confidence=best_hm.score,
                )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ScoreboardScanResult(
            match_key=match_key,
            scoreboard_visible=True,
            rows=(),
            mapped_picks={},
            row_map={},
            detected_count=len(teammate_hovers),
            ocr_used=True,
            elapsed_ms=elapsed_ms,
            timestamp=ts,
            note="pick_ban_header" if has_phase_header else "pick_ban_roster",
            mode="pick_ban",
            teammate_hovers=teammate_hovers,
        )


# ---------------------------------------------------------------------------
# Passive Win32 Desktop Screen Capture & Continuous All-Game Watcher (Anti-Cheat Safe)
# ---------------------------------------------------------------------------

VK_TAB = 0x09
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
BI_RGB = 0

_EXCLUDED_WINDOW_MARKERS = (
    "chrome",
    "edge",
    "firefox",
    "opera",
    "brave",
    "vivaldi",
    "rivals data",
    "rivals live",
    "youtube",
    "twitch",
    "discord",
    "visual studio",
    "antigravity",
)


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


_WIN32_LOCK = threading.Lock()
_USER32: Optional[ctypes.WinDLL] = None
_GDI32: Optional[ctypes.WinDLL] = None
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM) if os.name == "nt" else None


def _win32_dlls() -> Tuple[Optional[ctypes.WinDLL], Optional[ctypes.WinDLL]]:
    """Return private, explicitly 64-bit typed user32 & gdi32 WinDLL handles."""
    global _USER32, _GDI32
    if os.name != "nt":
        return (None, None)
    if _USER32 is not None and _GDI32 is not None:
        return (_USER32, _GDI32)
    with _WIN32_LOCK:
        if _USER32 is not None and _GDI32 is not None:
            return (_USER32, _GDI32)
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        g32 = ctypes.WinDLL("gdi32", use_last_error=True)

        # Explicit 64-bit safe argtypes/restype (prevents handle truncation > 0x7FFFFFFF!)
        u32.GetDC.argtypes = [wintypes.HWND]
        u32.GetDC.restype = wintypes.HDC
        u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u32.ReleaseDC.restype = ctypes.c_int
        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetClientRect.restype = wintypes.BOOL
        u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u32.ClientToScreen.restype = wintypes.BOOL
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int
        u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u32.GetAsyncKeyState.restype = ctypes.c_short
        if _WNDENUMPROC is not None:
            u32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
            u32.EnumWindows.restype = wintypes.BOOL

        g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g32.CreateCompatibleDC.restype = wintypes.HDC
        g32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        g32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g32.SelectObject.restype = wintypes.HGDIOBJ
        g32.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        g32.BitBlt.restype = wintypes.BOOL
        g32.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.UINT,
        ]
        g32.GetDIBits.restype = ctypes.c_int
        g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g32.DeleteObject.restype = wintypes.BOOL
        g32.DeleteDC.argtypes = [wintypes.HDC]
        g32.DeleteDC.restype = wintypes.BOOL

        _USER32 = u32
        _GDI32 = g32
        return (_USER32, _GDI32)


def is_marvel_rivals_window_title(title: str) -> bool:
    """Return True if a desktop window title belongs to the Marvel Rivals game (not a browser tab)."""
    cleaned = title.strip().lower()
    if not cleaned:
        return False
    if cleaned == "marvel rivals":
        return True
    if "marvel rivals" not in cleaned:
        return False
    return not any(marker in cleaned for marker in _EXCLUDED_WINDOW_MARKERS)


def _window_title(hwnd: int) -> str:
    user32, _gdi32 = _win32_dlls()
    if user32 is None or not hwnd:
        return ""
    try:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value
    except Exception:
        return ""


def is_marvel_rivals_foreground() -> bool:
    """Return True if the foreground desktop window is Marvel Rivals (read-only window title check)."""
    user32, _gdi32 = _win32_dlls()
    if user32 is None:
        return False
    try:
        hwnd = user32.GetForegroundWindow()
        return is_marvel_rivals_window_title(_window_title(hwnd))
    except Exception:
        return False


def is_tab_key_down() -> bool:
    """Passive async key state hint for VK_TAB (no global keyboard hook; optional accelerator only)."""
    user32, _gdi32 = _win32_dlls()
    if user32 is None:
        return False
    try:
        return bool(user32.GetAsyncKeyState(VK_TAB) & 0x8000)
    except Exception:
        return False


def find_marvel_rivals_client_rect() -> Optional[Tuple[int, int, int, int]]:
    """Find the screen-space client rectangle (x, y, w, h) of the Marvel Rivals game window."""
    user32, _gdi32 = _win32_dlls()
    if user32 is None or _WNDENUMPROC is None:
        return None
    exact_matches: List[Tuple[int, int, int, int]] = []
    fuzzy_matches: List[Tuple[int, int, int, int]] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            raw_title = _window_title(hwnd)
            if not is_marvel_rivals_window_title(raw_title):
                return True
            crect = wintypes.RECT()
            if not user32.GetClientRect(hwnd, ctypes.byref(crect)):
                return True
            cw = int(crect.right - crect.left)
            ch = int(crect.bottom - crect.top)
            if cw < 640 or ch < 360:
                return True
            pt = wintypes.POINT(0, 0)
            if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
                return True
            rect = (int(pt.x), int(pt.y), cw, ch)
            if raw_title.strip().lower() == "marvel rivals":
                exact_matches.append(rect)
                return False
            fuzzy_matches.append(rect)
            return True
        except Exception:
            return True

    try:
        user32.EnumWindows(_WNDENUMPROC(_cb), 0)
    except Exception:
        return None
    if exact_matches:
        return exact_matches[0]
    return fuzzy_matches[0] if fuzzy_matches else None


def capture_desktop_rect(x: int, y: int, width: int, height: int) -> Optional[Image.Image]:
    """Capture a desktop rectangle via read-only 64-bit Win32 GDI BitBlt (never touches game processes)."""
    user32, gdi32 = _win32_dlls()
    if user32 is None or gdi32 is None or width <= 0 or height <= 0:
        return None

    hdc_screen = user32.GetDC(None)
    if not hdc_screen:
        return None

    hdc_mem = None
    hbmp = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            return None
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
        if not hbmp:
            return None
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        ok = gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, x, y, SRCCOPY)
        if not ok:
            return None

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf_size = width * height * 4
        buf = ctypes.create_string_buffer(buf_size)
        lines = gdi32.GetDIBits(
            hdc_mem,
            hbmp,
            0,
            height,
            buf,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
        )
        if lines != height:
            return None
        return Image.frombuffer("RGB", (width, height), buf.raw, "raw", "BGRX", 0, 1).copy()
    except Exception:
        return None
    finally:
        if hdc_mem and old_obj:
            try:
                gdi32.SelectObject(hdc_mem, old_obj)
            except Exception:
                pass
        if hbmp:
            try:
                gdi32.DeleteObject(hbmp)
            except Exception:
                pass
        if hdc_mem:
            try:
                gdi32.DeleteDC(hdc_mem)
            except Exception:
                pass
        try:
            user32.ReleaseDC(None, hdc_screen)
        except Exception:
            pass


def _resolve_capture_client_rect() -> Optional[Tuple[int, int, int, int]]:
    rect = find_marvel_rivals_client_rect()
    if rect is not None:
        return rect
    user32, _gdi32 = _win32_dlls()
    if user32 is None:
        return None
    try:
        pw = int(user32.GetSystemMetrics(0))
        ph = int(user32.GetSystemMetrics(1))
        if pw >= 640 and ph >= 360:
            return (0, 0, pw, ph)
    except Exception:
        return None
    return None


def capture_marvel_rivals_screen() -> Optional[Image.Image]:
    """Capture the full Marvel Rivals window client area (or primary monitor fallback)."""
    rect = _resolve_capture_client_rect()
    if rect is None:
        return None
    return capture_desktop_rect(*rect)


def capture_scoreboard_frame() -> Optional[Tuple[Image.Image, Tuple[int, int], Tuple[int, int]]]:
    """Capture only the scoreboard bounding region of the game window in a single fast BitBlt.

    Returns (cropped_image, crop_origin=(ox, oy), full_size=(cw, ch)), reducing capture bandwidth
    by ~65% while preserving pixel-exact UE5 coordinates for visibility, portrait matching, and OCR.
    """
    rect = _resolve_capture_client_rect()
    if rect is None:
        return None
    gx, gy, gw, gh = rect
    sx0, sy0, sx1, sy1 = project_box(*SCOREBOARD_CROP_REF, gw, gh)
    img = capture_desktop_rect(gx + sx0, gy + sy0, sx1 - sx0, sy1 - sy0)
    if img is None:
        return None
    return (img, (sx0, sy0), (gw, gh))


# ---------------------------------------------------------------------------
# Background Continuous All-Game Scoreboard Scanner Worker Thread
# ---------------------------------------------------------------------------


class ScoreboardScannerWorker:
    """Continuously watches the game monitor all match for the Tab scoreboard (anti-cheat safe).

    Does NOT depend on GetAsyncKeyState(VK_TAB) — works even if Marvel Rivals runs elevated
    (Windows UIPI), even if the scoreboard key is rebound, and even on brief Tab glances.
    """

    def __init__(
        self,
        on_result: Callable[[ScoreboardScanResult], None],
        analyzer: Optional[ScoreboardAnalyzer] = None,
        capture_fn: Optional[Callable[[], Optional[Image.Image]]] = None,
        frame_capture_fn: Optional[
            Callable[[], Optional[Tuple[Image.Image, Tuple[int, int], Tuple[int, int]]]]
        ] = None,
        pick_ban_capture_fn: Optional[Callable[[], Optional[Image.Image]]] = None,
        foreground_fn: Optional[Callable[[], bool]] = None,
        tab_down_fn: Optional[Callable[[], bool]] = None,
        enabled: bool = True,
        poll_interval: float = 0.14,
        rescan_interval: float = 0.75,
        pick_ban_interval: float = 1.25,
    ) -> None:
        self._on_result = on_result
        self._analyzer = analyzer if analyzer is not None else ScoreboardAnalyzer()
        self._capture_fn = capture_fn
        self._frame_capture_fn = frame_capture_fn
        self._pick_ban_capture_fn = pick_ban_capture_fn
        self._foreground_fn = foreground_fn
        self._tab_down_fn = tab_down_fn if tab_down_fn is not None else is_tab_key_down
        self._poll_interval = max(0.04, float(poll_interval))
        self._rescan_interval = max(0.20, float(rescan_interval))
        self._pick_ban_interval = max(0.25, float(pick_ban_interval))

        self._lock = threading.Lock()
        self._enabled: bool = bool(enabled)
        self._live_game: Optional[LiveGame] = None
        self._active_match: bool = False
        self._manual_scan_event = threading.Event()
        self._manual_force_ocr: bool = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._warmed_up: bool = False
        self._scoreboard_was_visible: bool = False
        self._last_analysis_mono: float = 0.0
        self._last_pick_ban_mono: float = 0.0
        self._seen_in_game_tab_picks: bool = False
        self._last_poll_mono: float = 0.0
        self._last_detected_count: int = 0
        self._confirm_pending: bool = False
        self._tab_was_down: bool = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="TabScoreboardScanner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._manual_scan_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._analyzer.close()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = bool(enabled)

    def update_live_context(self, live_game: Optional[LiveGame], active_match: bool) -> None:
        with self._lock:
            prev_key = (
                (self._live_game.uid, self._live_game.start_time_seconds)
                if self._live_game is not None
                else None
            )
            new_key = (
                (live_game.uid, live_game.start_time_seconds)
                if live_game is not None
                else None
            )
            self._live_game = live_game
            self._active_match = bool(active_match and live_game is not None)
            if new_key != prev_key:
                self._analyzer.reset_cache()
                self._scoreboard_was_visible = False
                self._last_analysis_mono = 0.0
                self._last_pick_ban_mono = 0.0
                self._seen_in_game_tab_picks = False

    def request_scan(self, force_ocr: bool = True) -> None:
        """Trigger an immediate one-shot scan on the worker thread."""
        with self._lock:
            self._manual_force_ocr = bool(force_ocr)
        self._manual_scan_event.set()

    def _capture_next_frame(self) -> Optional[Tuple[Image.Image, Tuple[int, int], Tuple[int, int]]]:
        if self._frame_capture_fn is not None:
            return self._frame_capture_fn()
        if self._capture_fn is not None:
            img = self._capture_fn()
            if img is None:
                return None
            return (img, (0, 0), img.size)
        return capture_scoreboard_frame()

    def _capture_pick_ban_frame(self) -> Optional[Image.Image]:
        if self._pick_ban_capture_fn is not None:
            return self._pick_ban_capture_fn()
        if self._frame_capture_fn is not None or self._capture_fn is not None:
            return None
        return capture_marvel_rivals_screen()

    def _in_pick_ban_window(self, live: LiveGame) -> bool:
        if self._seen_in_game_tab_picks:
            return False
        if live.start_time_seconds is None:
            return True
        return (time.time() - live.start_time_seconds) <= 210.0

    def _run(self) -> None:
        while not self._stop_event.is_set():
            # 1) Explicit manual "Scan Now" request runs immediately
            if self._manual_scan_event.is_set():
                self._manual_scan_event.clear()
                with self._lock:
                    live = self._live_game
                    force_ocr = self._manual_force_ocr
                    self._manual_force_ocr = False
                if live is not None:
                    self._perform_scan(live, force_ocr=force_ocr, emit_when_hidden=True)
                continue

            with self._lock:
                enabled = self._enabled
                active = self._active_match
                live = self._live_game

            if not enabled or not active or live is None:
                self._scoreboard_was_visible = False
                self._tab_was_down = False
                self._stop_event.wait(0.25)
                continue

            # Non-blocking pre-warm of hero templates + Windows OCR on match entry
            if not self._warmed_up:
                self._warmed_up = True
                threading.Thread(
                    target=self._background_warm_up,
                    name="TabScannerWarmUp",
                    daemon=True,
                ).start()

            # Optional fast-path hint: if Tab key happens to be readable and transitions down,
            # wake up right after the scoreboard fade-in (~90ms) instead of waiting a full tick.
            now_m = time.monotonic()
            tab_down = False
            try:
                tab_down = bool(self._tab_down_fn())
            except Exception:
                tab_down = False

            tab_just_pressed = tab_down and not self._tab_was_down
            self._tab_was_down = tab_down

            if tab_just_pressed:
                self._stop_event.wait(0.09)
                if self._stop_event.is_set():
                    break
                self._last_poll_mono = time.monotonic()
                self._poll_once(live)
                continue

            if (now_m - self._last_poll_mono) >= self._poll_interval:
                self._last_poll_mono = now_m
                self._poll_once(live)
                continue

            # Sleep in short slices so manual scans and Tab hints stay super responsive
            self._stop_event.wait(min(0.035, self._poll_interval))

    def _background_warm_up(self) -> None:
        try:
            self._analyzer.warm_up()
        except Exception:
            pass

    def _poll_once(self, live: LiveGame) -> None:
        try:
            frame = self._capture_next_frame()
            if frame is None:
                return
            img, crop_origin, full_size = frame
            visible, _reason = is_scoreboard_visible(img, crop_origin=crop_origin, full_size=full_size)
            if not visible:
                self._scoreboard_was_visible = False
                self._confirm_pending = False
                now_m = time.monotonic()
                if (
                    self._in_pick_ban_window(live)
                    and (now_m - self._last_pick_ban_mono) >= self._pick_ban_interval
                ):
                    self._last_pick_ban_mono = now_m
                    pb_img = self._capture_pick_ban_frame()
                    if pb_img is not None:
                        pb_res = self._analyzer.analyze_pick_ban_image(pb_img, live)
                        if pb_res.scoreboard_visible:
                            self._on_result(pb_res)
                return

            now_m = time.monotonic()
            # Scan immediately when scoreboard first opens; if a fade-in frame captured fewer than
            # all 12 picks, run one fast confirm scan ~200ms later so all slots fill together.
            effective_interval = 0.20 if self._confirm_pending else self._rescan_interval
            if (not self._scoreboard_was_visible) or ((now_m - self._last_analysis_mono) >= effective_interval):
                was_open = self._scoreboard_was_visible
                self._scoreboard_was_visible = True
                self._last_analysis_mono = now_m
                result = self._analyzer.analyze_image(
                    img,
                    live,
                    force_ocr=False,
                    crop_origin=crop_origin,
                    full_size=full_size,
                )
                if result.detected_count > 0:
                    self._seen_in_game_tab_picks = True
                self._confirm_pending = (not was_open) and (result.detected_count < 12)
                self._last_detected_count = result.detected_count
                self._on_result(result)
        except Exception:
            pass

    def _perform_scan(self, live: LiveGame, force_ocr: bool, emit_when_hidden: bool = True) -> None:
        try:
            frame = self._capture_next_frame()
            if frame is None:
                return
            img, crop_origin, full_size = frame
            result = self._analyzer.analyze_image(
                img,
                live,
                force_ocr=force_ocr,
                crop_origin=crop_origin,
                full_size=full_size,
            )
            if result.scoreboard_visible:
                self._scoreboard_was_visible = True
                self._last_analysis_mono = time.monotonic()
                if result.detected_count > 0:
                    self._seen_in_game_tab_picks = True
                self._on_result(result)
            else:
                pb_img = self._capture_pick_ban_frame()
                if pb_img is not None:
                    pb_res = self._analyzer.analyze_pick_ban_image(pb_img, live)
                    if pb_res.scoreboard_visible:
                        self._last_pick_ban_mono = time.monotonic()
                        self._on_result(pb_res)
                        return
                if emit_when_hidden:
                    self._scoreboard_was_visible = False
                    self._on_result(result)
        except Exception:
            pass
