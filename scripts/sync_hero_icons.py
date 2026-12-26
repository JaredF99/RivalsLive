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

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.constants import ASSETS_DIR, DEFAULT_AVATAR_URL, _HERO_LIST  # noqa: E402

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ICON_SIZE = 128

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


def sync_assets(force: bool = False) -> Tuple[int, int, List[str]]:
    normal_dir = ASSETS_DIR / "heroes" / "normal"
    lord_dir = ASSETS_DIR / "heroes" / "lord"
    ranks_dir = ASSETS_DIR / "ranks"
    for d in (normal_dir, lord_dir, ranks_dir):
        d.mkdir(parents=True, exist_ok=True)

    normal_map = _scrape_asset_map("https://rivalskins.com/assets/hero-icons-avatars/")
    lord_map = _scrape_asset_map("https://rivalskins.com/assets/lord-icons/")
    rank_map = _scrape_asset_map("https://rivalskins.com/assets/rank-logos/")

    downloaded = 0
    skipped = 0
    errors: List[str] = []

    # Cache downloaded raw bytes by base URL so Deadpool role variants reuse 1 download
    mem_raw: Dict[str, bytes] = {}

    def _download_one(url: Optional[str], dest: Path, label: str) -> None:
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
            _save_square_png(raw, dest)
            downloaded += 1
        except Exception as exc:
            errors.append(f"{label}: {exc}")

    _download_one(DEFAULT_AVATAR_URL, ASSETS_DIR / "default_avatar.png", "default_avatar")

    for hero in _HERO_LIST:
        base_id = 1057 if hero.id in (10571, 10572, 10573) else hero.id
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
