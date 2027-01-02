"""Static game metadata, rank formulas, status mappings, and theme constants matching rivalsdata.com."""

from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

API_BASE_URL = "https://api.rivalsdata.com"
SITE_BASE_URL = "https://rivalsdata.com"
CDN_BASE_URL = "https://cdn.rivalsdata.com"
DEFAULT_AVATAR_URL = f"{SITE_BASE_URL}/assets/icons/30000001.webp"

APP_VERSION = "1.1.2"
GITHUB_REPO = "JaredF99/RivalsLive"
GITHUB_RELEASES_LATEST_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
INSTALLED_MARKER_FILENAME = ".installed"


def _is_dir_writable(path: Path) -> bool:
    """Return True iff the current process can create and remove a file in `path`."""
    try:
        if not path.is_dir():
            return False
        probe = path / f".rivals_write_probe_{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def _installed_user_data_dir() -> Path:
    """Return per-user writable data directory for installed Windows builds."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "Rivals Live"
    return Path.home() / "AppData" / "Local" / "Rivals Live"


def resolve_bundle_dir() -> Path:
    """Return directory containing read-only bundled resources (source or PyInstaller frozen exe)."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resolve_app_data_dir() -> Path:
    """Return writable root directory for config.json and cache/.

    - Source runs: project root.
    - Installed Windows builds (installer marker present or read-only install folder such as
      Program Files): ``%LOCALAPPDATA%\\Rivals Live`` so settings and caches survive upgrades.
    - Portable frozen builds (zip / single-file exe in a writable folder): beside the executable.
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        is_installed = (
            (exe_dir / INSTALLED_MARKER_FILENAME).is_file()
            or (exe_dir / "unins000.exe").is_file()
        )
        if is_installed or not _is_dir_writable(exe_dir):
            return _installed_user_data_dir()
        return exe_dir
    return Path(__file__).resolve().parent.parent


def resolve_assets_dir() -> Path:
    """Return the bundled assets directory (falling back to writable app dir if unpacked externally)."""
    bundled = resolve_bundle_dir() / "assets"
    if bundled.is_dir():
        return bundled
    return resolve_app_data_dir() / "assets"


ASSETS_DIR = resolve_assets_dir()

# Proficiency level threshold unlocking Lord hero icons in Marvel Rivals
LORD_PROFICIENCY_LEVEL = 20

# Timing constants matching rivalsdata.com frontend behavior (in seconds)
MATCH_LOAD_WAIT_SECONDS = 20.0
MATCH_LOADING_RETRY_SECONDS = 10.0
MATCH_LOADING_MAX_RETRY_SECONDS = 45.0
MATCH_LOADING_MAX_RETRIES = 6
HIDDEN_REVEAL_DELAY_SECONDS = 245.0

# Adaptive polling intervals (in seconds) — balanced for responsiveness + low rate-limit risk
POLL_GAME_CLOSED_SECONDS = 5.0
POLL_LOBBY_SECONDS = 18.0
POLL_LOBBY_IDLE_SECONDS = 30.0
POLL_LOBBY_AFK_SECONDS = 45.0
POLL_OFFLINE_SECONDS = 45.0
POLL_OFFLINE_LONG_SECONDS = 60.0
POLL_QUEUE_SECONDS = 12.0
POLL_QUEUE_LONG_SECONDS = 15.0
POLL_IN_GAME_EARLY_SECONDS = 60.0
POLL_IN_GAME_EARLY_WINDOW_SECONDS = 240.0
POLL_IN_GAME_HEARTBEAT_SECONDS = 45.0
POLL_TURNSTILE_PAUSE_SECONDS = 120.0
POLL_RATE_LIMIT_BASE_SECONDS = 45.0
POLL_RATE_LIMIT_MAX_SECONDS = 300.0

# Status states returned by api.rivalsdata.com/player -> status.state
IN_GAME_STATES = frozenset({6, 10, 12, 13, 14})
ONLINE_GREEN_STATES = frozenset({1, 4, 5})
ACTIVE_BLUE_STATES = IN_GAME_STATES | frozenset({7, 9})

GAME_MODES: Dict[int, str] = {
    100: "Quick Play",
    200: "Competitive",
    300: "Custom Room",
    301: "Custom Room",
    600: "Practice Range",
}

ROLE_ORDER: Tuple[str, ...] = ("Vanguard", "Duelist", "Strategist")

PARTY_COLORS: Tuple[str, ...] = (
    "#60A5FA",  # Blue
    "#F472B6",  # Pink
    "#34D399",  # Emerald
    "#A78BFA",  # Purple
    "#FB923C",  # Orange
    "#2DD4BF",  # Teal
)

# Dark-mode palette inspired by rivalsdata.com
COLORS = {
    "bg": "#0F1117",
    "surface": "#161A23",
    "surface_alt": "#1C212D",
    "surface_hover": "#232A39",
    "header": "#12161F",
    "border": "#272E3F",
    "text_primary": "#F3F4F6",
    "text_secondary": "#9CA3AF",
    "text_tertiary": "#6B7280",
    "self_gold": "#FFD970",
    "green": "#4AAC4D",
    "blue": "#4F92DD",
    "orange": "#FB923C",
    "red": "#F87171",
    "amber_bg": "#3B2A14",
    "amber_fg": "#FBBF24",
    "error_bg": "#3A181C",
    "error_fg": "#FCA5A5",
    "team1_accent": "#4F92DD",
    "team2_accent": "#F87171",
    "ban_bg": "#24161A",
    "ban_border": "#5A2A32",
    "ally_bg": "#14261B",
    "ally_border": "#265536",
    "contested_bg": "#2A2214",
    "contested_border": "#5C4620",
    "counter_bg": "#142230",
    "counter_border": "#264B6B",
    "counter_accent": "#38BDF8",
    "badge_bg": "#232938",
}

# Season start timestamps matching rivalsdata.com
SEASONS: Tuple[Tuple[int, str, int], ...] = (
    (1, "0", 1729728000),
    (2, "1", 1736499600),
    (3, "1.5", 1740128400),
    (4, "2", 1744362000),
    (5, "2.5", 1748595600),
    (6, "3", 1752224400),
    (7, "3.5", 1754643600),
    (8, "4", 1757667600),
    (9, "4.5", 1760086800),
    (10, "5", 1763110800),
    (11, "5.5", 1765530000),
    (12, "6", 1768554000),
    (13, "6.5", 1770973200),
    (14, "7", 1773997200),
    (15, "7.5", 1776416400),
    (16, "8", 1778835600),
    (17, "8.5", 1781254800),
    (18, "9", 1783674000),
    (19, "9.5", 1786093200),
    (20, "10", 1789117200),
    (21, "10.5", 1791536400),
    (22, "11", 1794560400),
    (23, "11.5", 1796979600),
    (24, "12", 1799398799),
)

# Role-specific hero IDs that share a single hero slot in Competitive ban phase
CANONICAL_BAN_HERO_IDS: Dict[int, int] = {
    10571: 1057,  # Tankpool -> Deadpool
    10572: 1057,  # DPSpool -> Deadpool
    10573: 1057,  # Stratpool -> Deadpool
}


SEASON_LABELS: Dict[int, str] = {sid: f"S{label}" for sid, label, _ts in SEASONS}


def season_short_label(season_id: Optional[int]) -> Optional[str]:
    if season_id is None:
        return None
    return SEASON_LABELS.get(season_id)


def current_season_id(now_ts: Optional[float] = None) -> int:
    import time

    ts = time.time() if now_ts is None else now_ts
    active = SEASONS[0][0]
    for season_id, _label, starts_at in SEASONS:
        if starts_at <= ts:
            active = season_id
    return active


def canonical_ban_hero_id(hero_id: int) -> int:
    return CANONICAL_BAN_HERO_IDS.get(hero_id, hero_id)


# Counter-pick draft relationships: counter_hero_id -> tuple of (target_hero_id, reason_tag, weight)
DIVE_HERO_IDS: Tuple[int, ...] = (
    1036,  # Spider-Man
    1026,  # Black Panther
    1048,  # Psylocke
    1061,  # Black Cat
    1029,  # Magik
    1052,  # Iron Fist
    1035,  # Venom
    1022,  # Captain America
    1055,  # Daredevil
    1068,  # Nightcrawler
)

FLYER_HERO_IDS: Tuple[int, ...] = (
    1034,  # Iron Man
    1028,  # Ultron
    1015,  # Storm
    1017,  # Human Torch
)


def _build_counter_map() -> Dict[int, Dict[int, Tuple[str, float]]]:
    """Map counter_hero_id -> {target_hero_id: (label, strength_weight)}."""
    raw_defaults: Dict[int, Dict[int, Tuple[str, float]]] = {
        # The Punisher (1014)
        1014: {
            1015: ("Hitscan vs flyer", 1.0),
            1027: ("Counters Groot", 1.25),
            1028: ("Hitscan vs flyer", 1.0),
            1034: ("Hitscan vs flyer", 1.0),
        },
        # Hela (1024)
        1024: {
            1015: ("Hitscan vs flyer", 1.0),
            1017: ("Hitscan vs flyer", 1.0),
            1028: ("Hitscan vs flyer", 1.25),
            1034: ("Hitscan vs flyer", 1.25),
        },
        # Black Widow (1033)
        1033: {
            1015: ("Hitscan vs flyer", 1.0),
            1017: ("Hitscan vs flyer", 1.0),
            1028: ("Hitscan vs flyer", 1.0),
            1034: ("Hitscan vs flyer", 1.0),
        },
        # Spider-Man (1036)
        1036: {
            1015: ("Anti-air vs flyer", 1.0),
            1017: ("Anti-air vs flyer", 1.0),
            1023: ("Counters Rocket Raccoon", 1.0),
            1028: ("Anti-air vs flyer", 1.0),
            1034: ("Anti-air vs flyer", 1.0),
        },
        # Magneto (1037)
        1037: {
            1014: ("Counters The Punisher", 1.25),
        },
        # Winter Soldier (1041)
        1041: {
            1015: ("Counters Storm", 1.0),
            1017: ("Counters Human Torch", 0.75),
            1026: ("Counters Black Panther", 1.0),
            1028: ("Counters Ultron", 0.75),
            1034: ("Counters Iron Man", 1.25),
        },
        # Peni Parker (1042)
        1042: {
            1022: ("Anti-dive", 1.25),
            1026: ("Anti-dive", 1.25),
            1029: ("Anti-dive", 1.25),
            1035: ("Anti-dive", 1.0),
            1036: ("Anti-dive", 1.25),
            1048: ("Anti-dive", 1.0),
            1052: ("Anti-dive", 1.0),
            1055: ("Anti-dive", 1.25),
            1061: ("Anti-dive", 1.25),
        },
        # Namor (1045)
        1045: {
            1026: ("Anti-dive", 1.25),
            1029: ("Anti-dive", 1.25),
            1035: ("Anti-dive", 1.0),
            1036: ("Anti-dive", 1.25),
            1048: ("Anti-dive", 1.0),
            1052: ("Anti-dive", 1.0),
            1055: ("Anti-dive", 1.25),
            1061: ("Anti-dive", 1.25),
        },
        # The Thing (1051)
        1051: {
            1026: ("Anti-dive", 1.25),
            1029: ("Anti-dive", 1.0),
            1036: ("Anti-dive", 1.0),
            1048: ("Anti-dive", 1.0),
            1052: ("Anti-dive", 1.0),
            1055: ("Anti-dive", 1.0),
            1061: ("Anti-dive", 1.0),
        },
        # Emma Frost (1053)
        1053: {
            1062: ("Counters Devil Dinosaur", 1.0),
        },
        # Phoenix (1054)
        1054: {
            1015: ("Hitscan vs flyer", 1.0),
            1017: ("Hitscan vs flyer", 1.0),
            1028: ("Hitscan vs flyer", 1.25),
            1034: ("Hitscan vs flyer", 1.25),
        },
        # Angela (1056)
        1056: {
            1015: ("Anti-air vs flyer", 1.25),
            1017: ("Anti-air vs flyer", 0.75),
            1028: ("Anti-air vs flyer", 1.0),
            1034: ("Anti-air vs flyer", 1.25),
        },
        # Elsa Bloodstone (1059)
        1059: {
            1026: ("Anti-dive", 1.25),
            1029: ("Anti-dive", 1.0),
            1048: ("Anti-dive", 1.0),
            1052: ("Anti-dive", 1.0),
            1055: ("Anti-dive", 1.25),
            1061: ("Anti-dive", 1.0),
        },
    }
    return {
        cid: {tid: (label, weight) for tid, (label, weight) in targets.items() if tid != cid}
        for cid, targets in raw_defaults.items()
    }


COUNTER_MATCHUPS: Dict[int, Dict[int, Tuple[str, float]]] = _build_counter_map()


def default_counter_matchups() -> Dict[int, Dict[int, Tuple[str, float]]]:
    """Return a fresh mutable copy of the built-in counter-pick matchup map."""
    return {
        cid: {tid: (label, float(weight)) for tid, (label, weight) in targets.items()}
        for cid, targets in COUNTER_MATCHUPS.items()
    }


def default_counter_label(counter_id: int, target_id: int) -> str:
    """Return built-in matchup label if present, else a sensible default label."""
    built_in = COUNTER_MATCHUPS.get(counter_id, {}).get(target_id)
    if built_in is not None:
        return built_in[0]
    target = get_hero(target_id)
    if target is not None:
        return f"Counters {target.name}"
    return "Counter pick"


# Enhanced Team-Up loadouts (Season 9+ / 11.5):
# Each entry is (receiver_hero_id, partner_hero_id, ability_name).
# When two distinct teammates play receiver_hero_id and partner_hero_id,
# receiver_hero_id unlocks the Enhanced Effect of ability_name.
ENHANCED_TEAMUPS: Tuple[Tuple[int, int, str], ...] = (
    # Hulk (1011)
    (1011, 1022, "Savage Slam"),
    (1011, 1049, "Gamma Fastball"),
    # The Punisher (1014)
    (1014, 1023, "Ammo Overload"),
    (1014, 1055, "Bestial Hunt"),
    # Storm (1015)
    (1015, 1039, "God of Thunder"),
    (1015, 1047, "Jaws of Fate"),
    # Loki (1016)
    (1016, 1020, "Vibrant Vitality"),
    (1016, 1024, "Villain's Illusion"),
    # Human Torch (1017)
    (1017, 1015, "Storming Ignition"),
    (1017, 1064, "Fiery Sparks"),
    # Doctor Strange (1018)
    (1018, 1011, "Gamma Maelstrom"),
    (1018, 1050, "Psionic Vortex"),
    # Mantis (1020)
    (1020, 1043, "Star Blossom"),
    (1020, 1046, "Vitality Pact"),
    # Hawkeye (1021)
    (1021, 1025, "Moonlit Slash"),
    (1021, 1048, "Senbonzakura Strike"),
    # Captain America (1022)
    (1022, 1039, "Voltaic Union"),
    (1022, 1041, "Stars Aligned"),
    # Rocket Raccoon (1023)
    (1023, 1027, "Planet X Pals"),
    (1023, 1032, "Mammalian Bond"),
    # Hela (1024)
    (1024, 1035, "Hel Tendrils"),
    (1024, 1045, "Deep Wrath"),
    # Cloak & Dagger (1025)
    (1025, 1031, "Frozen Haven"),
    (1025, 1066, "Oblivion Shroud"),
    # Black Panther (1026)
    (1026, 1015, "Damisa-Yao"),
    (1026, 1029, "Dimensional Shortcut"),
    # Groot (1027)
    (1027, 1020, "Wild Wall"),
    (1027, 1047, "Bubble Buddies"),
    # Ultron (1028)
    (1028, 1034, "Stark Protocol"),
    (1028, 1042, "SP//DR Sync"),
    # Magik (1029)
    (1029, 1018, "Chain of Cyttorak"),
    (1029, 1066, "Void Pentagram"),
    # Moon Knight (1030)
    (1030, 1025, "Luminous Moon"),
    (1030, 1059, "Blood Moon"),
    # Luna Snow (1031)
    (1031, 1046, "Duality Dance"),
    (1031, 1060, "Atlas Bond"),
    # Squirrel Girl (1032)
    (1032, 1034, "Squirrel Missile"),
    (1032, 1036, "ESU Alumnus"),
    # Black Widow (1033)
    (1033, 1021, "Allied Agents"),
    (1033, 1054, "Burning Bullets"),
    # Iron Man (1034)
    (1034, 1011, "Gamma Charge"),
    (1034, 1039, "Thunder Overdrive"),
    # Venom (1035)
    (1035, 1044, "Blood Leech"),
    (1035, 1054, "Abyssal Flames"),
    # Spider-Man (1036)
    (1036, 1035, "Symbiote Bond"),
    (1036, 1042, "Parker Power-Up"),
    # Magneto (1037)
    (1037, 1038, "Metallic Chaos"),
    (1037, 1053, "Magnetic Resonance"),
    # Scarlet Witch (1038)
    (1038, 1018, "Sorcerers Supreme"),
    (1038, 1064, "Hex Fireworks"),
    # Thor (1039)
    (1039, 1024, "Ragnarok Rebirth"),
    (1039, 1056, "Divine Armory"),
    # Mister Fantastic (1040)
    (1040, 1023, "Fantastic Amplifier"),
    (1040, 1051, "Clobberin' Research Dept."),
    # Winter Soldier (1041)
    (1041, 1014, "Timeless Veterans"),
    (1041, 1059, "Expert Instinct"),
    # Peni Parker (1042)
    (1042, 1023, "Rocket Network"),
    (1042, 1026, "Vibranium Mech"),
    # Star-Lord (1043)
    (1043, 1027, "Flora Munitions"),
    (1043, 1046, "Star-Soul"),
    # Blade (1044)
    (1044, 1022, "Bleed for Battle"),
    (1044, 1030, "Blade of Khonshu"),
    # Namor (1045)
    (1045, 1011, "Gamma Monstro"),
    (1045, 1031, "Chilling Charisma"),
    # Adam Warlock (1046)
    (1046, 1015, "Cosmic Cyclone"),
    (1046, 1028, "Flawless Design"),
    # Jeff the Land Shark (1047)
    (1047, 1035, "Guardian of the Deep"),
    (1047, 1057, "Mr. Pool's Interdimensional Toy Box"),
    # Psylocke (1048)
    (1048, 1025, "Light & Dark Darts"),
    (1048, 1053, "Mental Projection"),
    # Wolverine (1049)
    (1049, 1058, "Pair of Threes"),
    (1049, 1063, "Blast Slash"),
    # Invisible Woman (1050)
    (1050, 1017, "United Siblings"),
    (1050, 1040, "First Family"),
    # The Thing (1051)
    (1051, 1017, "Two-in-One"),
    (1051, 1050, "Unbreakable Forces"),
    # Iron Fist (1052)
    (1052, 1051, "Iron & Stone"),
    (1052, 1060, "Kumiho Palm"),
    # Emma Frost (1053)
    (1053, 1020, "Spirit Breaker"),
    (1053, 1031, "Iced Out Diamond"),
    # Phoenix (1054)
    (1054, 1024, "Circle of Life"),
    (1054, 1065, "Telekinetic Beatdown"),
    # Daredevil (1055)
    (1055, 1033, "Devilish Affair"),
    (1055, 1052, "Comprehensive Defense"),
    # Angela (1056)
    (1056, 1016, "Odin's Unacknowledged"),
    (1056, 1043, "Asgardians of the Galaxy"),
    # Deadpool (1057)
    (1057, 1024, "Hel-Yeah, Honey"),
    (1057, 1058, "Gumbo Chimichangas"),
    # Gambit (1058)
    (1058, 1037, "Favorable Odds"),
    (1058, 1064, "Sparkling Staff"),
    # Elsa Bloodstone (1059)
    (1059, 1057, "Loudmouth Mercs"),
    (1059, 1062, "Prehistoric Trap"),
    # White Fox (1060)
    (1060, 1048, "Psionic Fox"),
    (1060, 1061, "Lucky Loan"),
    # Black Cat (1061)
    (1061, 1026, "Feline Alliance"),
    (1061, 1036, "Binding Ties"),
    # Devil Dinosaur (1062)
    (1062, 1014, "Primal Punishment"),
    (1062, 1047, "Surf & Turf"),
    # Cyclops (1063)
    (1063, 1054, "Slim and Red"),
    (1063, 1058, "Kinetic Kin"),
    # Jubilee (1064)
    (1064, 1044, "Vampiric Kin"),
    (1064, 1066, "Hellfire Sparks"),
    # Rogue (1065)
    (1065, 1037, "Explosive Entanglement"),
    (1065, 1058, "Mr. & Mrs. X"),
    # The Hood (1066)
    (1066, 1030, "New Moon's Shadow"),
    (1066, 1038, "Chaos Collision"),
    # Gorr (1067)
    (1067, 1024, "Ragnarök"),
    (1067, 1035, "Hive Mind"),
    # Nightcrawler (1068)
    (1068, 1029, "Hope & Soul"),
    (1068, 1065, "Time Crystal"),
    # Dracula (1071)
    (1071, 1018, "Vampiric Verses"),
    (1071, 1049, "Feast of Fangs"),
)


def _build_teamups_by_hero() -> Dict[int, Tuple[Tuple[int, int, str], ...]]:
    """Index all enhanced team-ups involving hero_id (as either receiver or partner)."""
    by_hero: Dict[int, List[Tuple[int, int, str]]] = {}
    for recv_id, part_id, ability in ENHANCED_TEAMUPS:
        entry = (recv_id, part_id, ability)
        by_hero.setdefault(recv_id, []).append(entry)
        if part_id != recv_id:
            by_hero.setdefault(part_id, []).append(entry)
    return {hid: tuple(items) for hid, items in by_hero.items()}


ENHANCED_TEAMUPS_BY_HERO: Dict[int, Tuple[Tuple[int, int, str], ...]] = _build_teamups_by_hero()


def proficiency_color(level: int) -> str:
    if level >= 50:
        return "#F22C3F"
    if level >= 45:
        return "#FF46EF"
    if level >= 40:
        return "#F78B57"
    if level >= 35:
        return "#C96BFF"
    if level >= 30:
        return "#74B3DD"
    if level >= 25:
        return "#8DCCD5"
    if level >= 20:
        return "#D8AD62"
    return "#96C2CA"


# Rank tiers matching rivalsdata.com ranks module
RANK_LEVEL_TO_SLUG: Dict[int, str] = {
    23: "one-above-all",
    22: "eternity",
    21: "celestial",
    20: "celestial",
    19: "celestial",
    18: "grandmaster",
    17: "grandmaster",
    16: "grandmaster",
    15: "diamond",
    14: "diamond",
    13: "diamond",
    12: "platinum",
    11: "platinum",
    10: "platinum",
    9: "gold",
    8: "gold",
    7: "gold",
    6: "silver",
    5: "silver",
    4: "silver",
    3: "bronze",
    2: "bronze",
    1: "bronze",
}

RANK_SHORT_CODES: Dict[str, str] = {
    "bronze": "B",
    "silver": "S",
    "gold": "G",
    "platinum": "P",
    "diamond": "D",
    "grandmaster": "GM",
    "celestial": "C",
    "eternity": "E",
    "one-above-all": "OAA",
}

ETERNITY_BASE_SCORE = 5100
DIVISION_STEP = 100
ETERNITY_LEVEL = 22


@dataclass(frozen=True)
class RankInfo:
    level: int
    slug: str
    display_name: str
    short_name: str
    division: Optional[int]
    score_label: str
    icon_url: str


def rank_level_from_score(score: float, max_level: int = ETERNITY_LEVEL) -> int:
    if score >= ETERNITY_BASE_SCORE:
        return max(max_level, ETERNITY_LEVEL)
    return max(1, ETERNITY_LEVEL - math.ceil((ETERNITY_BASE_SCORE - score) / DIVISION_STEP))


def build_rank_info(level: Optional[int], score: Optional[float]) -> Optional[RankInfo]:
    if level is None or level not in RANK_LEVEL_TO_SLUG:
        return None
    slug = RANK_LEVEL_TO_SLUG[level]
    is_apex = level in (22, 23)
    division = None if is_apex else 3 - ((level - 1) % 3)
    pretty = " ".join(part.capitalize() for part in slug.split("-"))
    display_name = pretty if division is None else f"{pretty} {division}"
    short_base = RANK_SHORT_CODES.get(slug, slug[:1].upper())
    short_name = short_base if division is None else f"{short_base}{division}"

    score_label = "0 RS"
    if score is not None and math.isfinite(score):
        if is_apex:
            score_label = f"{math.floor(score - ETERNITY_BASE_SCORE + 30)} RS"
        else:
            tier_floor = ETERNITY_BASE_SCORE - (ETERNITY_LEVEL - level) * DIVISION_STEP
            score_label = f"{math.floor(score - tier_floor)} RS"

    return RankInfo(
        level=level,
        slug=slug,
        display_name=display_name,
        short_name=short_name,
        division=division,
        score_label=score_label,
        icon_url=f"local://ranks/{slug}.png",
    )


def format_status_label(
    state: Optional[int],
    game_mode_id: Optional[int] = None,
    team_member_count: Optional[int] = None,
    max_member: Optional[int] = None,
) -> str:
    if state == 1:
        return "Online"
    if state == 2:
        return "Away"
    if state == 3:
        return "Invisible"
    if state == 4:
        if team_member_count is not None and max_member is not None:
            return f"In team ({team_member_count}/{max_member})"
        return "In team"
    if state == 5:
        return "In custom room"
    if state == 7:
        return "In queue"
    if state == 8:
        return "Post-game"
    if state == 9:
        return "Spectating"
    if state is not None and state in IN_GAME_STATES:
        mode = GAME_MODES.get(game_mode_id) if game_mode_id is not None else None
        return f"In game ({mode})" if mode else "In game"
    return "Offline"


def status_color(state: Optional[int]) -> str:
    if state in ONLINE_GREEN_STATES:
        return COLORS["green"]
    if state in ACTIVE_BLUE_STATES:
        return COLORS["blue"]
    if state == 8:
        return COLORS["orange"]
    return COLORS["text_tertiary"]


@dataclass(frozen=True)
class HeroMeta:
    id: int
    name: str
    slug: str
    roles: Tuple[str, ...]

    @property
    def icon_url(self) -> str:
        return f"local://heroes/normal/{quote(self.slug)}.png"

    @property
    def lord_icon_url(self) -> str:
        return f"local://heroes/lord/{quote(self.slug)}.png"

    def icon_for(self, lord: bool = False) -> str:
        return self.lord_icon_url if lord else self.icon_url


def _slugify(name: str) -> str:
    import re

    slug = name.lower()
    slug = re.sub(r"\s*&\s*", "-", slug)
    slug = re.sub(r"[^a-z0-9-]+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug


def _h(hero_id: int, name: str, roles: Tuple[str, ...], slug: Optional[str] = None) -> HeroMeta:
    return HeroMeta(id=hero_id, name=name, slug=slug or _slugify(name), roles=roles)


_HERO_LIST: List[HeroMeta] = [
    _h(1011, "Hulk", ("Vanguard",), "bruce-banner"),
    _h(1014, "The Punisher", ("Duelist",)),
    _h(1015, "Storm", ("Duelist",)),
    _h(1016, "Loki", ("Strategist",)),
    _h(1017, "Human Torch", ("Duelist",)),
    _h(1018, "Doctor Strange", ("Vanguard",)),
    _h(1020, "Mantis", ("Strategist",)),
    _h(1021, "Hawkeye", ("Duelist",)),
    _h(1022, "Captain America", ("Vanguard",)),
    _h(1023, "Rocket Raccoon", ("Strategist",)),
    _h(1024, "Hela", ("Duelist",)),
    _h(1025, "Cloak & Dagger", ("Strategist",)),
    _h(1026, "Black Panther", ("Duelist",)),
    _h(1027, "Groot", ("Vanguard",)),
    _h(1028, "Ultron", ("Strategist",)),
    _h(1029, "Magik", ("Duelist",)),
    _h(1030, "Moon Knight", ("Duelist",)),
    _h(1031, "Luna Snow", ("Strategist",)),
    _h(1032, "Squirrel Girl", ("Duelist",)),
    _h(1033, "Black Widow", ("Duelist",)),
    _h(1034, "Iron Man", ("Duelist",)),
    _h(1035, "Venom", ("Vanguard",)),
    _h(1036, "Spider-Man", ("Duelist",)),
    _h(1037, "Magneto", ("Vanguard",)),
    _h(1038, "Scarlet Witch", ("Duelist",)),
    _h(1039, "Thor", ("Vanguard",)),
    _h(1040, "Mister Fantastic", ("Duelist",)),
    _h(1041, "Winter Soldier", ("Duelist",)),
    _h(1042, "Peni Parker", ("Vanguard",)),
    _h(1043, "Star-Lord", ("Duelist",)),
    _h(1044, "Blade", ("Duelist",)),
    _h(1045, "Namor", ("Duelist",)),
    _h(1046, "Adam Warlock", ("Strategist",)),
    _h(1047, "Jeff the Land Shark", ("Strategist",)),
    _h(1048, "Psylocke", ("Duelist",)),
    _h(1049, "Wolverine", ("Duelist",)),
    _h(1050, "Invisible Woman", ("Strategist",)),
    _h(1051, "The Thing", ("Vanguard",)),
    _h(1052, "Iron Fist", ("Duelist",)),
    _h(1053, "Emma Frost", ("Vanguard",)),
    _h(1054, "Phoenix", ("Duelist",)),
    _h(1055, "Daredevil", ("Duelist",)),
    _h(1056, "Angela", ("Vanguard",)),
    _h(1057, "Deadpool", ("Vanguard", "Duelist", "Strategist")),
    _h(10571, "Tankpool", ("Vanguard",)),
    _h(10572, "DPSpool", ("Duelist",)),
    _h(10573, "Stratpool", ("Strategist",)),
    _h(1058, "Gambit", ("Strategist",)),
    _h(1059, "Elsa Bloodstone", ("Duelist",)),
    _h(1060, "White Fox", ("Strategist",)),
    _h(1061, "Black Cat", ("Duelist",)),
    _h(1062, "Devil Dinosaur", ("Vanguard",)),
    _h(1063, "Cyclops", ("Duelist",)),
    _h(1064, "Jubilee", ("Strategist",)),
    _h(1065, "Rogue", ("Vanguard",)),
    _h(1066, "The Hood", ("Vanguard",)),
    _h(1067, "Gorr", ("Duelist",)),
    _h(1068, "Nightcrawler", ("Strategist",)),
    _h(1071, "Dracula", ("Vanguard",)),
]

HEROES_BY_ID: Dict[int, HeroMeta] = {h.id: h for h in _HERO_LIST}

CANONICAL_HEROES: Tuple[HeroMeta, ...] = tuple(
    sorted(
        (h for h in _HERO_LIST if h.id not in CANONICAL_BAN_HERO_IDS),
        key=lambda h: h.name.lower(),
    )
)


def get_hero(hero_id: Optional[int]) -> Optional[HeroMeta]:
    if hero_id is None:
        return None
    return HEROES_BY_ID.get(hero_id)


def avatar_url(icon_id: Optional[str]) -> str:
    if not icon_id:
        return DEFAULT_AVATAR_URL
    cleaned = str(icon_id).strip()
    if not cleaned:
        return DEFAULT_AVATAR_URL
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        return cleaned
    if cleaned.startswith("/"):
        return f"{SITE_BASE_URL}{cleaned}"
    return f"{CDN_BASE_URL}/assets/icons/{quote(cleaned)}.webp"
