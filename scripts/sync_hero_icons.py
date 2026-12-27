"""One-time / on-demand asset sync script to save local normal + Lord hero icons and rank emblems.

Downloads static Marvel Rivals hero portraits (normal + Lord) and rank icons from rivalskins.com
into `assets/` so the desktop app loads them 100% locally with ZERO requests to rivalsdata.com.

Usage:
    python scripts/sync_hero_icons.py          # Download only missing assets
    python scripts/sync_hero_icons.py --force  # Re-download all assets
"""

from __future__ import annotations

import argparse
import html as htmllib
import io
import re
import sys
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageFilter

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.constants import ASSETS_DIR, DEFAULT_AVATAR_URL, SITE_BASE_URL, _HERO_LIST  # noqa: E402

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ICON_SIZE = 128

ROLE_EMBLEM_URLS: Dict[str, str] = {
    "vanguard": "https://rivalskins.com/wp-content/uploads/marvel-assets/ui/roles/vanguard.png",
    "duelist": "https://rivalskins.com/wp-content/uploads/marvel-assets/ui/roles/duelist.png",
    "strategist": "https://rivalskins.com/wp-content/uploads/marvel-assets/ui/roles/strategist.png",
}

DEADPOOL_ROLE_VARIANTS: Dict[int, Tuple[str, str]] = {
    10571: ("tankpool", "vanguard"),
    10572: ("dpspool", "duelist"),
    10573: ("stratpool", "strategist"),
}

RANK_ASSET_NAMES: Dict[str, str] = {
    "bronze": "1%20Bronze%20Rank.png",
    "silver": "2%20Silver%20Rank.png",
    "gold": "3%20Gold%20Rank.png",
    "platinum": "4%20Platinum%20Rank.png",
    "diamond": "5%20Diamond%20Rank.png",
    "grandmaster": "6%20Grandmaster%20Rank.png",
    "celestial": "7%20Celestial%20Rank.png",
    "eternity": "8%20Eternity%20Rank.png",
    "one-above-all": "9%20One%20Above%20All%20Rank.png",
}

# Direct portrait overrides for heroes whose rivalskins 0010 slot is a placeholder silhouette
NORMAL_ICON_URL_OVERRIDES: Dict[int, str] = {
    1066: "https://rivalskins.com/wp-content/uploads/marvel-assets/ui/heroes/avatar/the-hood_avatar.png",
}


def _fetch_bytes(url: str, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _scrape_asset_map(page_url: str) -> Dict[str, str]:
    body = _fetch_bytes(page_url).decode("utf-8", errors="replace")
    raw_urls = sorted(
        set(re.findall(r'https://rivalskins\.com/wp-content/uploads/marvel-assets/assets/[^"\'\s<>]+\.(?:png|webp)', body))
    )
    return {htmllib.unescape(u).rsplit("/", 1)[-1]: htmllib.unescape(u) for u in raw_urls}


def _save_square_png(raw_bytes: bytes, dest: Path, size: int = ICON_SIZE) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(raw_bytes)) as opened:
        img = opened.convert("RGBA")
    w, h = img.size
    if w != h:
        side = max(w, h)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(img, ((side - w) // 2, (side - h) // 2), img)
        img = canvas
    if img.size != (size, size):
        img = img.resize((size, size), Image.Resampling.LANCZOS)
    tmp = dest.with_suffix(".png.tmp")
    img.save(tmp, format="PNG", optimize=True)
    tmp.replace(dest)


def _composite_role_badge(base_rgba: Image.Image, role_rgba: Image.Image) -> Image.Image:
    """Overlay a crisp white comic-outlined role emblem in the bottom-right corner."""
    bw, bh = base_rgba.size
    badge_sz = int(round(bw * 0.48))
    glyph = role_rgba.resize((badge_sz, badge_sz), Image.Resampling.LANCZOS)
    alpha = glyph.getchannel("A")
    outline_mask = alpha.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.MaxFilter(5))
    pad = 10
    canvas = Image.new("RGBA", (badge_sz + pad * 2, badge_sz + pad * 2), (0, 0, 0, 0))
    outline_layer = Image.new("RGBA", (badge_sz, badge_sz), (15, 17, 23, 255))
    outline_layer.putalpha(outline_mask)
    white_layer = Image.new("RGBA", (badge_sz, badge_sz), (255, 255, 255, 255))
    white_layer.putalpha(alpha)
    canvas.paste(outline_layer, (pad, pad), outline_layer)
    canvas.paste(white_layer, (pad, pad), white_layer)
    out = base_rgba.copy()
    out.alpha_composite(canvas, (bw - badge_sz - pad + 4, bh - badge_sz - pad + 4))
    return out


def sync_assets(force: bool = False) -> Tuple[int, int, List[str]]:
    normal_dir = ASSETS_DIR / "heroes" / "normal"
    lord_dir = ASSETS_DIR / "heroes" / "lord"
    ranks_dir = ASSETS_DIR / "ranks"
    roles_dir = ASSETS_DIR / "roles"
    for d in (normal_dir, lord_dir, ranks_dir, roles_dir):
        d.mkdir(parents=True, exist_ok=True)

    normal_map = _scrape_asset_map("https://rivalskins.com/assets/hero-icons-avatars/")
    lord_map = _scrape_asset_map("https://rivalskins.com/assets/lord-icons/")
    rank_map = _scrape_asset_map("https://rivalskins.com/assets/rank-logos/")

    downloaded = 0
    skipped = 0
    errors: List[str] = []

    mem_raw: Dict[str, bytes] = {}

    def _download_one(url: Optional[str], dest: Path, label: str, size: Optional[int] = ICON_SIZE) -> None:
        nonlocal downloaded, skipped
        if not force and dest.is_file():
            skipped += 1
            return
        if not url:
            errors.append(f"Missing URL for {label}")
            return
        try:
            raw = mem_raw.get(url)
            if raw is None:
                raw = _fetch_bytes(url)
                mem_raw[url] = raw
            if size is None:
                with Image.open(io.BytesIO(raw)) as opened:
                    img = opened.convert("RGBA")
                tmp = dest.with_suffix(".png.tmp")
                img.save(tmp, format="PNG", optimize=True)
                tmp.replace(dest)
            else:
                _save_square_png(raw, dest, size=size)
            downloaded += 1
        except Exception as exc:
            errors.append(f"{label}: {exc}")

    _download_one(DEFAULT_AVATAR_URL, ASSETS_DIR / "default_avatar.png", "default_avatar")

    for role_name, role_url in ROLE_EMBLEM_URLS.items():
        _download_one(role_url, roles_dir / f"{role_name}.png", f"role:{role_name}", size=None)

    for hero in _HERO_LIST:
        if hero.id in DEADPOOL_ROLE_VARIANTS:
            # Handled after base Deadpool icon so role badges are distinct per role
            continue
        base_id = hero.id
        normal_key = (
            f"img_squarehead_{base_id}0011_avatar.png"
            if base_id == 1011
            else f"img_squarehead_{base_id}0010_avatar.png"
        )
        lord_candidates = [
            f"item_herohead_2{base_id}021.png" if base_id == 1011 else f"item_herohead_2{base_id}020.png",
            f"img_squarehead_2{base_id}020_avatar.png",
        ]
        normal_url = NORMAL_ICON_URL_OVERRIDES.get(base_id) or normal_map.get(normal_key)
        lord_url = next((lord_map[k] for k in lord_candidates if k in lord_map), None)

        _download_one(normal_url, normal_dir / f"{hero.slug}.png", f"normal:{hero.slug}")
        _download_one(lord_url, lord_dir / f"{hero.slug}.png", f"lord:{hero.slug}")

    # Deadpool role-specific icons (10571 Tankpool, 10572 DPSpool, 10573 Stratpool)
    base_dp_normal = normal_dir / "deadpool.png"
    for _hid, (slug, role_name) in DEADPOOL_ROLE_VARIANTS.items():
        lord_dest = lord_dir / f"{slug}.png"
        _download_one(f"{SITE_BASE_URL}/assets/heroes/{slug}.webp", lord_dest, f"lord:{slug}")

        norm_dest = normal_dir / f"{slug}.png"
        if not force and norm_dest.is_file():
            skipped += 1
        elif base_dp_normal.is_file() and (roles_dir / f"{role_name}.png").is_file():
            try:
                with Image.open(base_dp_normal) as dp_im, Image.open(roles_dir / f"{role_name}.png") as r_im:
                    badged = _composite_role_badge(dp_im.convert("RGBA"), r_im.convert("RGBA"))
                tmp = norm_dest.with_suffix(".png.tmp")
                badged.save(tmp, format="PNG", optimize=True)
                tmp.replace(norm_dest)
                downloaded += 1
            except Exception as exc:
                errors.append(f"normal:{slug}: {exc}")
        else:
            errors.append(f"Missing base deadpool or role emblem for normal:{slug}")

    for rank_slug, fname in RANK_ASSET_NAMES.items():
        _download_one(rank_map.get(fname), ranks_dir / f"{rank_slug}.png", f"rank:{rank_slug}")

    return (downloaded, skipped, errors)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync local normal + Lord Marvel Rivals hero icons.")
    parser.add_argument("--force", action="store_true", help="Re-download existing PNG assets.")
    args = parser.parse_args()

    downloaded, skipped, errors = sync_assets(force=args.force)
    print(f"Assets synced: {downloaded} saved, {skipped} already present, {len(errors)} errors.")
    for err in errors:
        print("  ERROR:", err)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
