#!/usr/bin/env python3
"""
Game Library Aggregator (Steam + Heroic Games Launcher)
Aggregates owned games from Steam and Heroic (Epic, GOG, Amazon, Sideloaded),
enriches them with IGDB (critic score, user score, genres, themes),
Steam User Reviews, Steam Deck Verified status, and ProtonDB tiers,
and generates an interactive offline HTML dashboard + CSV export.

Uses Python 3 standard library only (zero pip dependencies).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime as dt
import html
import json
import os
import pathlib
import re
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

USER_AGENT = "GameLibraryAggregator/1.0 (Linux; Python stdlib)"
SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_CACHE_TTL_DAYS = 30

# Known non-game Steam tools / runtimes / redistributables to skip in local mode
STEAM_SKIP_APPIDS = {
    228980,   # Steamworks Common Redistributables
    1070560,  # Steam Linux Runtime 1.0 (scout)
    1391110,  # Steam Linux Runtime 2.0 (soldier)
    1628350,  # Steam Linux Runtime 3.0 (sniper)
    1493710,  # Proton Experimental
    2180100,  # Proton Hotfix
    1887720,  # Proton 7.0
    2348590,  # Proton 8.0
    2805730,  # Proton 9.0
    3658110,  # Proton 10.0
    1580130,  # Proton EasyAntiCheat Runtime
    1161040,  # Proton BattlEye Runtime
}

STEAM_SKIP_NAME_PATTERNS = (
    re.compile(r"^proton(\s+\d|\s+experimental|\s+hotfix|\s+easyanticheat|\s+battleye)", re.I),
    re.compile(r"^steam linux runtime", re.I),
    re.compile(r"^steamworks common redistributables$", re.I),
    re.compile(r"\b(public\s+test(ing)?|test\s*(server|branch)|experimental\s*server|dedicated\s*server|ptr)\)?$", re.I),
    re.compile(r":\s*test$", re.I),
    re.compile(r"\b(tech|balance|testing|open|closed|endless)\s*beta\b", re.I),
    re.compile(r"\s[-–—]\s*unstable$", re.I),
    re.compile(r"\bsixense\s+perceptual\s+pack$", re.I),
    re.compile(r"\bdemo$", re.I),
    re.compile(r"\b(original\s+)?soundtrack$", re.I),
    re.compile(r"\b(digital\s+)?art\s*book$", re.I),
    re.compile(r"\b(dlc|season\s+pass|expansion\s+pack)$", re.I),
)

HEROIC_SKIP_APP_NAMES = {
    "gog-redist",
}

HEROIC_SKIP_TITLE_PATTERNS = (
    re.compile(r"common redistributables$", re.I),
    re.compile(r"\b(original\s+)?soundtrack\b$", re.I),
    re.compile(r"\b(digital\s+)?art\s*book\b$", re.I),
    re.compile(r"\bdedicated server\b$", re.I),
    re.compile(r"\bmod\s*(kit|tools?)\b$", re.I),
    re.compile(r"\bredkit$", re.I),
    re.compile(r"\bcontent$", re.I),
    re.compile(r"\b(hd\s+)?wallpapers?$", re.I),
    re.compile(r"\b(dlc|season\s+pass|expansion\s+pack)$", re.I),
    re.compile(r"\b(public\s+test(ing)?|test\s*(server|branch)|experimental\s*server|ptr)\)?$", re.I),
    re.compile(r"\b(tech|balance|testing|open|closed|endless)\s*beta\b", re.I),
    re.compile(r"\bdemo$", re.I),
)

EDITION_SUFFIX_RE = re.compile(
    r"\s*[-:–—]?\s*\b("
    r"game of the year|goty|definitive|complete|ultimate|deluxe|enhanced|"
    r"director'?s cut|gold|standard|special|collector'?s|anniversary|"
    r"legendary|royal|premium|digital|classic|remastered|remaster|redux|"
    r"hd|legacy|master crafted|re-?elected|warmastered|deathinitive|"
    r"20 year celebration|farewell|extended|expanded|final cut"
    r")\s*(edition|version|collection|bundle|pack|cut)?\s*$",
    re.I,
)

PAREN_YEAR_RE = re.compile(r"\s*\([^)]*\b(19[7-9]\d|20[0-3]\d)\b[^)]*\)\s*$")
ROMAN_TOKEN_MAP = {
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "x": "10",
}
IGDB_SCHEMA_VERSION = 2
IGDB_MAIN_GAME_TYPES = (0, 4, 8, 9, 10, 11)
IGDB_EXTENDED_GAME_TYPES = (0, 2, 3, 4, 8, 9, 10, 11)
IGDB_INHERIT_PARENT_TYPES = {3, 8, 9, 10, 11}
STEAM_SKIP_EXT_NAME_RE = re.compile(r"\b(playtest|demo|beta|test\s*server|dedicated\s*server|soundtrack|ost)\b", re.I)


VALID_RATINGS = ("liked", "mixed", "not_liked")
RATING_LABELS = {
    "liked": "Liked",
    "mixed": "Mixed",
    "not_liked": "Not Liked",
}


@dataclass
class GameEntry:
    title: str
    stores: set[str] = field(default_factory=set)
    steam_appid: int | None = None
    heroic_ids: dict[str, str] = field(default_factory=dict)
    is_installed: bool = False
    cover_wide: str | None = None
    cover_tall: str | None = None

    # IGDB / Critic metadata
    igdb_id: int | None = None
    igdb_name: str | None = None
    igdb_url: str | None = None
    critic_score: int | None = None
    critic_count: int = 0
    critic_source: str | None = None    # "IGDB" | "Metacritic"
    metacritic_url: str | None = None
    igdb_user_score: int | None = None
    igdb_user_count: int = 0
    genres: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)

    # Steam Reviews metadata
    steam_user_score: int | None = None
    steam_user_count: int = 0
    steam_review_desc: str | None = None

    # Compatibility
    deck_status: str | None = None      # Verified | Playable | Unsupported | Unknown
    protondb_tier: str | None = None    # Native | Platinum | Gold | Silver | Bronze | Borked

    # Personal played/rating status (from optional played_status.json)
    played: bool = False
    user_rating: str | None = None      # "liked" | "mixed" | "not_liked" | None
    status_updated_at: int = 0

    @property
    def user_score(self) -> int | None:
        if self.steam_user_score is not None:
            return self.steam_user_score
        return self.igdb_user_score

    @property
    def user_score_source(self) -> str | None:
        if self.steam_user_score is not None:
            return "Steam"
        if self.igdb_user_score is not None:
            return "IGDB"
        return None

    @property
    def user_review_count(self) -> int:
        if self.steam_user_score is not None:
            return self.steam_user_count
        if self.igdb_user_score is not None:
            return self.igdb_user_count
        return 0

    @property
    def steam_url(self) -> str | None:
        if self.steam_appid:
            return f"https://store.steampowered.com/app/{self.steam_appid}/"
        return None


# ---------------------------------------------------------------------------
# Environment / Config helpers
# ---------------------------------------------------------------------------

def load_dotenv(env_path: pathlib.Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def get_cfg(key: str, dotenv: dict[str, str], default: str = "") -> str:
    return os.environ.get(key) or dotenv.get(key) or default


def extract_title_year(title: str) -> int | None:
    m = PAREN_YEAR_RE.search(title.strip())
    if m:
        return int(m.group(1))
    return None


def normalize_title(title: str, strip_edition: bool = False, normalize_roman: bool = False) -> str:
    s = title.strip()
    s = s.replace("®", "").replace("™", "").replace("©", "")
    # Leading symbol quirk like ">observer_"
    s = s.lstrip(">_ ").rstrip("_ ")
    if strip_edition:
        prev = None
        while prev != s:
            prev = s
            s = PAREN_YEAR_RE.sub("", s).strip()
            s = EDITION_SUFFIX_RE.sub("", s).strip()
    s = re.sub(r"['’`]", "", s)
    s = re.sub(r"[^a-zA-Z0-9]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    if normalize_roman and s:
        s = " ".join(ROMAN_TOKEN_MAP.get(tok, tok) for tok in s.split())
    return s


def clean_search_title(title: str) -> str:
    s = title.strip()
    s = s.replace("®", "").replace("™", "").replace("©", "")
    s = s.lstrip(">_ ").rstrip("_ ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def strip_edition_and_year(title: str) -> str:
    s = clean_search_title(title)
    prev = None
    while prev != s:
        prev = s
        s = PAREN_YEAR_RE.sub("", s).strip()
        s = EDITION_SUFFIX_RE.sub("", s).strip()
        s = s.rstrip("-:–— ").strip()
    return s


# ---------------------------------------------------------------------------
# HTTP helper with retry/backoff
# ---------------------------------------------------------------------------

def http_request_json(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = 20,
    max_retries: int = 3,
    allow_404: bool = False,
) -> Any:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)

    for attempt in range(max_retries):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if allow_404 and exc.code == 404:
                return None
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < max_retries:
                retry_after = exc.headers.get("Retry-After")
                wait = float(retry_after) if (retry_after and retry_after.isdigit()) else (1.5 * (2 ** attempt))
                time.sleep(min(wait, 12.0))
                continue
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {exc.code} for {url}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            if attempt + 1 < max_retries:
                time.sleep(1.5 * (2 ** attempt))
                continue
            raise RuntimeError(f"Request failed for {url}: {exc}") from exc
    return None


# ---------------------------------------------------------------------------
# SQLite Cache
# ---------------------------------------------------------------------------

class MetadataCache:
    def __init__(self, db_path: pathlib.Path, ttl_days: int = DEFAULT_CACHE_TTL_DAYS):
        self.db_path = db_path
        self.ttl_seconds = ttl_days * 86400
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self._init_tables()

    def _init_tables(self) -> None:
        with self.lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cache (
                    namespace TEXT NOT NULL,
                    key TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    fetched_at REAL NOT NULL,
                    PRIMARY KEY (namespace, key)
                );
                """
            )
            self.conn.commit()

    def get(self, namespace: str, key: str, ignore_ttl: bool = False) -> tuple[bool, Any]:
        with self.lock:
            row = self.conn.execute(
                "SELECT payload, fetched_at FROM cache WHERE namespace = ? AND key = ?",
                (namespace, str(key)),
            ).fetchone()
        if not row:
            return False, None
        payload_str, fetched_at = row
        if not ignore_ttl and (time.time() - fetched_at) > self.ttl_seconds:
            return False, None
        try:
            return True, json.loads(payload_str)
        except json.JSONDecodeError:
            return False, None

    def set(self, namespace: str, key: str, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        now = time.time()
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO cache (namespace, key, payload, fetched_at) VALUES (?, ?, ?, ?)",
                (namespace, str(key), payload, now),
            )
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()


# ---------------------------------------------------------------------------
# Library Discovery: Heroic Games Launcher
# ---------------------------------------------------------------------------

def find_heroic_dir(override: str = "") -> pathlib.Path | None:
    candidates = []
    if override:
        candidates.append(pathlib.Path(override).expanduser())
    home = pathlib.Path.home()
    candidates.extend([
        home / ".var/app/com.heroicgameslauncher.hgl/config/heroic",
        home / ".config/heroic",
    ])
    for path in candidates:
        if (path / "store_cache").is_dir() or (path / "sideload_apps").is_dir():
            return path
    return None


def _should_skip_heroic(app_name: str, title: str) -> bool:
    if app_name.lower() in HEROIC_SKIP_APP_NAMES:
        return True
    for pat in HEROIC_SKIP_TITLE_PATTERNS:
        if pat.search(title):
            return True
    return False


def load_heroic_games(heroic_dir: pathlib.Path) -> list[GameEntry]:
    games: list[GameEntry] = []
    store_cache = heroic_dir / "store_cache"

    sources = [
        (store_cache / "legendary_library.json", "Epic", ("library", "games")),
        (store_cache / "gog_library.json", "GOG", ("games", "library")),
        (store_cache / "nile_library.json", "Amazon", ("library", "games")),
        (heroic_dir / "sideload_apps" / "library.json", "Sideloaded", ("games", "library")),
    ]

    for json_path, store_label, list_keys in sources:
        if not json_path.exists():
            continue
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[warn] Could not parse {json_path}: {exc}", file=sys.stderr)
            continue

        items: list[dict[str, Any]] = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            for k in list_keys:
                if isinstance(raw.get(k), list):
                    items = raw[k]
                    break

        count = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            title = (item.get("title") or "").strip()
            app_name = str(item.get("app_name") or "").strip()
            if not title:
                continue
            install_meta = item.get("install") if isinstance(item.get("install"), dict) else {}
            if item.get("is_dlc") or install_meta.get("is_dlc"):
                continue
            if _should_skip_heroic(app_name, title):
                continue
            is_installed = bool(item.get("is_installed", False))
            art_cover = (item.get("art_cover") or "").strip() or None
            art_square = (item.get("art_square") or "").strip() or None
            entry = GameEntry(
                title=title,
                stores={store_label},
                heroic_ids={store_label: app_name} if app_name else {},
                is_installed=is_installed,
                cover_wide=art_cover,
                cover_tall=art_square or art_cover,
            )
            games.append(entry)
            count += 1
        print(f"  Heroic ({store_label}): found {count} games")

    return games


# ---------------------------------------------------------------------------
# Library Discovery: Steam
# ---------------------------------------------------------------------------

def find_steam_dir(override: str = "") -> pathlib.Path | None:
    candidates = []
    if override:
        candidates.append(pathlib.Path(override).expanduser())
    home = pathlib.Path.home()
    candidates.extend([
        home / ".local/share/Steam",
        home / ".steam/steam",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ])
    for path in candidates:
        if (path / "steamapps").is_dir():
            return path
    return None


def detect_steam_id(steam_dir: pathlib.Path | None) -> str | None:
    if not steam_dir:
        return None
    loginusers = steam_dir / "config" / "loginusers.vdf"
    if not loginusers.exists():
        return None
    txt = loginusers.read_text(encoding="utf-8", errors="ignore")
    # Match user blocks to prefer MostRecent "1"
    blocks = re.finditer(r'"(7656119\d{10})"\s*\{([^}]*)\}', txt, re.S)
    fallback_id = None
    for m in blocks:
        sid = m.group(1)
        body = m.group(2)
        if fallback_id is None:
            fallback_id = sid
        if re.search(r'"MostRecent"\s*"1"', body, re.I):
            return sid
    return fallback_id


def _should_skip_steam(appid: int, name: str) -> bool:
    if appid in STEAM_SKIP_APPIDS:
        return True
    for pat in STEAM_SKIP_NAME_PATTERNS:
        if pat.search(name):
            return True
    return False


def load_steam_games_api(api_key: str, steam_id: str) -> list[GameEntry]:
    params = urllib.parse.urlencode({
        "key": api_key,
        "steamid": steam_id,
        "include_appinfo": "1",
        "include_played_free_games": "1",
        "format": "json",
    })
    url = f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?{params}"
    data = http_request_json(url)
    raw_games = (data or {}).get("response", {}).get("games", [])
    if not raw_games:
        print(
            "[warn] Steam Web API returned 0 games. Make sure your Steam Profile's "
            "'Game details' privacy setting is set to Public.",
            file=sys.stderr,
        )
        return []

    games: list[GameEntry] = []
    for item in raw_games:
        appid = int(item["appid"])
        name = (item.get("name") or f"Steam App {appid}").strip()
        if _should_skip_steam(appid, name):
            continue
        games.append(GameEntry(title=name, stores={"Steam"}, steam_appid=appid))
    print(f"  Steam (Web API): found {len(games)} owned games")
    return games


def _parse_binary_vdf(
    buf: bytes,
    pos: int,
    end_limit: int | None = None,
    string_table: list[str] | None = None,
) -> tuple[dict[str, Any], int]:
    obj: dict[str, Any] = {}
    lim = len(buf) if end_limit is None else end_limit
    while pos < lim:
        t = buf[pos]
        pos += 1
        if t == 8:
            break
        if string_table is not None:
            idx = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
            key = string_table[idx]
        else:
            e = buf.index(b"\x00", pos)
            key = buf[pos:e].decode("utf-8", errors="replace")
            pos = e + 1

        if t == 0:
            val, pos = _parse_binary_vdf(buf, pos, end_limit, string_table)
        elif t == 1:
            e = buf.index(b"\x00", pos)
            val = buf[pos:e].decode("utf-8", errors="replace")
            pos = e + 1
        elif t == 2:
            val = struct.unpack_from("<i", buf, pos)[0]
            pos += 4
        elif t == 3:
            val = struct.unpack_from("<f", buf, pos)[0]
            pos += 4
        elif t == 7:
            val = struct.unpack_from("<Q", buf, pos)[0]
            pos += 8
        else:
            raise ValueError(f"Unsupported binary VDF type {t} at offset {pos}")
        obj[key] = val
    return obj, pos


def load_steam_games_local_owned(steam_dir: pathlib.Path) -> list[GameEntry]:
    """
    Reads the full owned Steam library directly from local Steam cache files
    (appcache/packageinfo.vdf + appcache/appinfo.vdf) — no Steam API key needed!
    """
    pkg_path = steam_dir / "appcache" / "packageinfo.vdf"
    app_path = steam_dir / "appcache" / "appinfo.vdf"
    if not pkg_path.exists() or not app_path.exists():
        return []

    # 1. Collect owned AppIDs from packageinfo.vdf (skip package 0 = Steam default/Spacewar)
    pb = pkg_path.read_bytes()
    pmagic, _ = struct.unpack_from("<II", pb, 0)
    pos = 8
    owned_appids: set[int] = set()
    while pos + 4 <= len(pb):
        pid = struct.unpack_from("<I", pb, pos)[0]
        pos += 4
        if pid == 0xFFFFFFFF:
            break
        pos += 32 if pmagic >= 0x06565528 else 24
        kv, pos = _parse_binary_vdf(pb, pos)
        if pid == 0:
            continue
        inner = next(iter(kv.values()), {}) if isinstance(kv, dict) else {}
        apps = inner.get("appids", {}) if isinstance(inner, dict) else {}
        for v in apps.values():
            if isinstance(v, int):
                owned_appids.add(v)

    # 2. Resolve AppID -> name & type from appinfo.vdf, keeping type == "game"
    ab = app_path.read_bytes()
    amagic, _ = struct.unpack_from("<II", ab, 0)
    pos = 8
    string_table: list[str] | None = None
    if amagic >= 0x07564429:
        st_offset = struct.unpack_from("<q", ab, pos)[0]
        pos += 8
        sp = st_offset
        st_count = struct.unpack_from("<I", ab, sp)[0]
        sp += 4
        string_table = []
        for _ in range(st_count):
            e = ab.index(b"\x00", sp)
            string_table.append(ab[sp:e].decode("utf-8", errors="replace"))
            sp = e + 1

    app_names: dict[int, str] = {}
    while pos + 4 <= len(ab):
        aid = struct.unpack_from("<I", ab, pos)[0]
        pos += 4
        if aid == 0:
            break
        sz = struct.unpack_from("<I", ab, pos)[0]
        pos += 4
        entry_end = pos + sz
        if aid in owned_appids:
            hdr = 60 if amagic >= 0x07564428 else 40
            kv, _ = _parse_binary_vdf(ab, pos + hdr, entry_end, string_table)
            common = kv.get("appinfo", {}).get("common", {})
            if isinstance(common, dict) and str(common.get("type", "")).lower() == "game":
                name = str(common.get("name") or "").strip()
                if name:
                    app_names[aid] = name
        pos = entry_end

    # Also detect installed AppIDs so we can mark is_installed accurately
    installed_ids = {g.steam_appid for g in load_steam_games_local(steam_dir, quiet=True) if g.steam_appid}

    games: list[GameEntry] = []
    for aid, name in sorted(app_names.items(), key=lambda kv: kv[1].lower()):
        if _should_skip_steam(aid, name):
            continue
        games.append(
            GameEntry(
                title=name,
                stores={"Steam"},
                steam_appid=aid,
                is_installed=(aid in installed_ids),
            )
        )
    print(f"  Steam (local packageinfo/appinfo): found {len(games)} owned games")
    return games


def load_steam_games_local(steam_dir: pathlib.Path, quiet: bool = False) -> list[GameEntry]:
    lib_vdf = steam_dir / "steamapps" / "libraryfolders.vdf"
    library_paths: list[pathlib.Path] = [steam_dir]
    if lib_vdf.exists():
        txt = lib_vdf.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'"path"\s*"([^"]+)"', txt):
            p = pathlib.Path(m.group(1).replace("\\\\", "\\"))
            if p not in library_paths and (p / "steamapps").is_dir():
                library_paths.append(p)

    seen_appids: set[int] = set()
    games: list[GameEntry] = []
    for lib in library_paths:
        steamapps = lib / "steamapps"
        if not steamapps.is_dir():
            continue
        for acf in sorted(steamapps.glob("appmanifest_*.acf")):
            txt = acf.read_text(encoding="utf-8", errors="ignore")
            m_id = re.search(r'"appid"\s*"(\d+)"', txt)
            m_name = re.search(r'"name"\s*"([^"]+)"', txt)
            if not m_id or not m_name:
                continue
            appid = int(m_id.group(1))
            name = m_name.group(1).strip()
            if appid in seen_appids or _should_skip_steam(appid, name):
                continue
            seen_appids.add(appid)
            games.append(
                GameEntry(title=name, stores={"Steam"}, steam_appid=appid, is_installed=True)
            )
    if not quiet:
        print(f"  Steam (local installed): found {len(games)} games")
    return games


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------

def merge_entries(target: GameEntry, incoming: GameEntry) -> None:
    target.stores.update(incoming.stores)
    target.heroic_ids.update(incoming.heroic_ids)
    target.is_installed = target.is_installed or incoming.is_installed
    if target.steam_appid is None and incoming.steam_appid is not None:
        target.steam_appid = incoming.steam_appid
    if target.cover_wide is None and incoming.cover_wide:
        target.cover_wide = incoming.cover_wide
    if target.cover_tall is None and incoming.cover_tall:
        target.cover_tall = incoming.cover_tall
    # Prefer cleaner title if one has weird leading symbol
    if target.title.startswith(">") and not incoming.title.startswith(">"):
        target.title = incoming.title


def deduplicate_games(games: list[GameEntry]) -> list[GameEntry]:
    by_steam_id: dict[int, GameEntry] = {}
    by_norm_title: dict[str, GameEntry] = {}
    result: list[GameEntry] = []

    for g in games:
        existing: GameEntry | None = None
        if g.steam_appid is not None and g.steam_appid in by_steam_id:
            existing = by_steam_id[g.steam_appid]
        else:
            norm = normalize_title(g.title, strip_edition=False)
            if norm and norm in by_norm_title:
                existing = by_norm_title[norm]

        if existing is not None:
            merge_entries(existing, g)
            if existing.steam_appid is not None:
                by_steam_id[existing.steam_appid] = existing
        else:
            result.append(g)
            if g.steam_appid is not None:
                by_steam_id[g.steam_appid] = g
            norm = normalize_title(g.title, strip_edition=False)
            if norm:
                by_norm_title[norm] = g

    return result


def deduplicate_after_enrichment(games: list[GameEntry]) -> list[GameEntry]:
    """Merge Heroic + Steam entries that IGDB resolved to the same IGDB ID or Steam AppID."""
    by_igdb: dict[int, GameEntry] = {}
    by_steam: dict[int, GameEntry] = {}
    merged: list[GameEntry] = []

    for g in games:
        existing: GameEntry | None = None
        if g.steam_appid and g.steam_appid in by_steam:
            existing = by_steam[g.steam_appid]
        elif g.igdb_id and g.igdb_id in by_igdb:
            existing = by_igdb[g.igdb_id]

        if existing is not None:
            merge_entries(existing, g)
            # Keep richer metadata if target missed any
            if existing.igdb_id is None and g.igdb_id is not None:
                existing.igdb_id = g.igdb_id
                existing.igdb_name = g.igdb_name
                existing.igdb_url = g.igdb_url
                existing.critic_score = g.critic_score
                existing.critic_count = g.critic_count
                existing.critic_source = g.critic_source
                existing.metacritic_url = g.metacritic_url
                existing.igdb_user_score = g.igdb_user_score
                existing.igdb_user_count = g.igdb_user_count
                existing.genres = g.genres
                existing.themes = g.themes
            elif existing.critic_score is None and g.critic_score is not None:
                existing.critic_score = g.critic_score
                existing.critic_count = g.critic_count
                existing.critic_source = g.critic_source
                existing.metacritic_url = g.metacritic_url
            if existing.steam_appid:
                by_steam[existing.steam_appid] = existing
            if existing.igdb_id:
                by_igdb[existing.igdb_id] = existing
        else:
            merged.append(g)
            if g.steam_appid:
                by_steam[g.steam_appid] = g
            if g.igdb_id:
                by_igdb[g.igdb_id] = g

    return merged


# ---------------------------------------------------------------------------
# IGDB Client (Twitch OAuth + v4 API)
# ---------------------------------------------------------------------------

class IGDBClient:
    BASE_URL = "https://api.igdb.com/v4"
    TOKEN_URL = "https://id.twitch.tv/oauth2/token"
    GAME_FIELDS = (
        "fields id,name,url,game_type,first_release_date,"
        "aggregated_rating,aggregated_rating_count,"
        "rating,rating_count,genres.name,themes.name,platforms,"
        "external_games.external_game_source,external_games.uid,external_games.name,"
        "version_parent.id,version_parent.name,version_parent.url,"
        "version_parent.aggregated_rating,version_parent.aggregated_rating_count,"
        "version_parent.rating,version_parent.rating_count,"
        "version_parent.genres.name,version_parent.themes.name,"
        "version_parent.external_games.external_game_source,version_parent.external_games.uid,version_parent.external_games.name,"
        "parent_game.id,parent_game.name,parent_game.url,"
        "parent_game.aggregated_rating,parent_game.aggregated_rating_count,"
        "parent_game.rating,parent_game.rating_count,"
        "parent_game.genres.name,parent_game.themes.name,"
        "parent_game.external_games.external_game_source,parent_game.external_games.uid,parent_game.external_games.name;"
    )

    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token: str | None = None
        self._last_req = 0.0

    def authenticate(self) -> None:
        body = urllib.parse.urlencode({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "client_credentials",
        }).encode("utf-8")
        resp = http_request_json(
            self.TOKEN_URL,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=body,
        )
        token = (resp or {}).get("access_token")
        if not token:
            raise RuntimeError("Failed to obtain Twitch OAuth token for IGDB.")
        self.access_token = token

    def _throttle(self) -> None:
        # IGDB limit is 4 requests/sec; keep comfortable ~0.28s spacing
        elapsed = time.monotonic() - self._last_req
        if elapsed < 0.28:
            time.sleep(0.28 - elapsed)
        self._last_req = time.monotonic()

    def query(self, endpoint: str, apicalypse: str) -> list[dict[str, Any]]:
        if not self.access_token:
            self.authenticate()
        self._throttle()
        url = f"{self.BASE_URL}/{endpoint}"
        headers = {
            "Client-ID": self.client_id,
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "text/plain",
        }
        res = http_request_json(url, method="POST", headers=headers, data=apicalypse.encode("utf-8"))
        return res if isinstance(res, list) else []

    def batch_lookup_by_steam_appids(self, appids: list[int]) -> dict[int, dict[str, Any]]:
        """Return mapping steam_appid -> IGDB game dict using batched v4 queries."""
        steam_to_igdb_id: dict[int, int] = {}
        chunk_size = 80
        for i in range(0, len(appids), chunk_size):
            chunk = appids[i : i + chunk_size]
            uid_list = ",".join(f'"{aid}"' for aid in chunk)
            q = (
                f"fields game,uid,external_game_source; "
                f"where external_game_source = 1 & uid = ({uid_list}); "
                f"limit 500;"
            )
            rows = self.query("external_games", q)
            for r in rows:
                uid = str(r.get("uid") or "")
                gid = r.get("game")
                if uid.isdigit() and isinstance(gid, int):
                    # First match or overwrite cleanly
                    steam_to_igdb_id.setdefault(int(uid), gid)

        igdb_ids = sorted(set(steam_to_igdb_id.values()))
        igdb_games: dict[int, dict[str, Any]] = {}
        for i in range(0, len(igdb_ids), chunk_size):
            chunk = igdb_ids[i : i + chunk_size]
            id_list = ",".join(str(gid) for gid in chunk)
            q = f"{self.GAME_FIELDS} where id = ({id_list}); limit 500;"
            rows = self.query("games", q)
            for g in rows:
                if isinstance(g.get("id"), int):
                    igdb_games[g["id"]] = g

        result: dict[int, dict[str, Any]] = {}
        for aid, gid in steam_to_igdb_id.items():
            if gid in igdb_games:
                result[aid] = igdb_games[gid]
        return result

    def search_by_title(self, title: str) -> dict[str, Any] | None:
        cleaned = clean_search_title(title)
        if not cleaned:
            return None

        target_year = extract_title_year(title)
        stripped = strip_edition_and_year(title)
        query_variants: list[str] = []
        for variant in (cleaned, stripped):
            if variant and variant.lower() not in {v.lower() for v in query_variants}:
                query_variants.append(variant)
        # Also try removing middle installment number before colon (e.g. "Hitman 3: Contracts" -> "Hitman: Contracts")
        colon_num = re.sub(r"\s+\d+\s*:", ":", stripped)
        if colon_num and colon_num.lower() not in {v.lower() for v in query_variants}:
            query_variants.append(colon_num)

        all_candidates: dict[int, dict[str, Any]] = {}

        # 1. Exact case-insensitive name match first (avoids IGDB full-text stop-word issues like "For The King")
        for qtext in query_variants:
            for c in self._exact_name_query(qtext, IGDB_MAIN_GAME_TYPES):
                if isinstance(c.get("id"), int):
                    all_candidates[c["id"]] = c
        best = _pick_best_igdb_candidate(title, list(all_candidates.values()), target_year=target_year)
        if best is not None and (best.get("aggregated_rating") is not None or best.get("rating") is not None):
            return best

        # 2. Full-text search restricted to main games / remasters / remakes / ports (excludes skins/DLC packs)
        for qtext in query_variants:
            for c in self._search_raw(qtext, IGDB_MAIN_GAME_TYPES):
                if isinstance(c.get("id"), int):
                    all_candidates[c["id"]] = c
            best = _pick_best_igdb_candidate(title, list(all_candidates.values()), target_year=target_year)
            if best is not None:
                return best

        # 3. Fallback allowing expansions & bundles (e.g. standalone expansion / classic pack)
        for qtext in query_variants:
            for c in self._search_raw(qtext, IGDB_EXTENDED_GAME_TYPES):
                if isinstance(c.get("id"), int):
                    all_candidates[c["id"]] = c
        return _pick_best_igdb_candidate(title, list(all_candidates.values()), target_year=target_year)

    def _exact_name_query(self, query_text: str, game_types: tuple[int, ...]) -> list[dict[str, Any]]:
        escaped = query_text.replace("\\", "\\\\").replace('"', '\\"')
        gt_list = ",".join(str(x) for x in game_types)
        q = f'{self.GAME_FIELDS} where name ~ "{escaped}" & game_type = ({gt_list}); limit 15;'
        return self.query("games", q)

    def _search_raw(self, query_text: str, game_types: tuple[int, ...] = IGDB_MAIN_GAME_TYPES) -> list[dict[str, Any]]:
        escaped = query_text.replace("\\", "\\\\").replace('"', '\\"')
        gt_list = ",".join(str(x) for x in game_types)
        q = f'{self.GAME_FIELDS} search "{escaped}"; where game_type = ({gt_list}); limit 15;'
        return self.query("games", q)


def _pick_best_igdb_candidate(
    title: str,
    candidates: list[dict[str, Any]],
    target_year: int | None = None,
) -> dict[str, Any] | None:
    if not candidates:
        return None
    target_exact = normalize_title(title, strip_edition=False, normalize_roman=True)
    target_base = normalize_title(title, strip_edition=True, normalize_roman=True)
    target_colon_base = normalize_title(
        re.sub(r"\s+\d+\s*:", ":", strip_edition_and_year(title)),
        strip_edition=True,
        normalize_roman=True,
    )
    target_tokens = set(target_base.split())

    best_score = -1.0
    best_cand: dict[str, Any] | None = None

    for c in candidates:
        cname = c.get("name") or ""
        gt = c.get("game_type")
        # Never pick skins/packs/mods/episodes/updates
        if gt in (1, 5, 6, 7, 12, 13, 14):
            continue

        c_exact = normalize_title(cname, strip_edition=False, normalize_roman=True)
        c_base = normalize_title(cname, strip_edition=True, normalize_roman=True)
        c_tokens = set(c_base.split())

        score = 0.0
        if c_exact == target_exact:
            score += 100.0
        elif target_base and (c_base == target_base or c_exact == target_base):
            score += 90.0
        elif target_colon_base and (c_base == target_colon_base or c_exact == target_colon_base):
            score += 82.0
        elif target_base and len(target_tokens) >= 2 and c_base.startswith(target_base + " "):
            # Subtitle match, e.g. "El Hijo" -> "El Hijo: A Wild West Tale", "Fallout Tactics" -> "Fallout Tactics: Brotherhood of Steel"
            score += 72.0
        elif target_tokens and c_tokens:
            overlap = len(target_tokens & c_tokens) / max(len(target_tokens | c_tokens), 1)
            if overlap < 0.58:
                continue
            score += overlap * 65.0
        else:
            continue

        # Strongly prefer main games (0) over remakes/remasters/bundles/ports
        if gt == 0:
            score += 12.0
        elif gt in (4, 8, 9, 10):
            score += 5.0
        elif gt in (2, 3, 11):
            score += 1.0

        # Year tie-breaker when title includes release year like "DOOM (2016)" or "Beneath a Steel Sky (1994)"
        if target_year is not None and isinstance(c.get("first_release_date"), (int, float)):
            rel_year = dt.datetime.fromtimestamp(c["first_release_date"], tz=dt.timezone.utc).year
            if rel_year == target_year:
                score += 25.0
            elif abs(rel_year - target_year) == 1:
                score += 10.0
            else:
                score -= 10.0

        platforms = c.get("platforms") or []
        if 6 in platforms:  # PC (Microsoft Windows)
            score += 10.0
        if c.get("aggregated_rating") is not None:
            score += 6.0
        if c.get("rating") is not None:
            score += 3.0
        # Slight bonus if Steam external_game exists
        if _extract_steam_appid(c) is not None:
            score += 4.0

        if score > best_score:
            best_score = score
            best_cand = c

    return best_cand if best_score >= 50.0 else None


def _extract_steam_appid(raw: dict[str, Any] | None) -> int | None:
    if not isinstance(raw, dict):
        return None
    fallback_id: int | None = None
    for ext in raw.get("external_games") or []:
        if not isinstance(ext, dict) or ext.get("external_game_source") != 1:
            continue
        uid = str(ext.get("uid") or "")
        if not uid.isdigit():
            continue
        aid = int(uid)
        ext_name = str(ext.get("name") or "")
        if not STEAM_SKIP_EXT_NAME_RE.search(ext_name):
            return aid
        if fallback_id is None:
            fallback_id = aid
    return fallback_id


def extract_igdb_summary(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not raw:
        return None

    # Candidate parent objects to inherit missing scores/metadata from (for editions/remasters/ports)
    parents: list[dict[str, Any]] = []
    vp = raw.get("version_parent")
    if isinstance(vp, dict):
        parents.append(vp)
    pg = raw.get("parent_game")
    if isinstance(pg, dict) and raw.get("game_type") in IGDB_INHERIT_PARENT_TYPES:
        parents.append(pg)

    steam_appid = _extract_steam_appid(raw)
    if steam_appid is None:
        for p in parents:
            steam_appid = _extract_steam_appid(p)
            if steam_appid is not None:
                break

    genres = [g["name"] for g in (raw.get("genres") or []) if isinstance(g, dict) and g.get("name")]
    themes = [t["name"] for t in (raw.get("themes") or []) if isinstance(t, dict) and t.get("name")]
    for p in parents:
        if not genres:
            genres = [g["name"] for g in (p.get("genres") or []) if isinstance(g, dict) and g.get("name")]
        if not themes:
            themes = [t["name"] for t in (p.get("themes") or []) if isinstance(t, dict) and t.get("name")]

    agg = raw.get("aggregated_rating")
    agg_count = int(raw.get("aggregated_rating_count") or 0)
    if not isinstance(agg, (int, float)):
        for p in parents:
            p_agg = p.get("aggregated_rating")
            if isinstance(p_agg, (int, float)):
                agg = p_agg
                agg_count = int(p.get("aggregated_rating_count") or 0)
                break

    usr = raw.get("rating")
    usr_count = int(raw.get("rating_count") or 0)
    if not isinstance(usr, (int, float)):
        for p in parents:
            p_usr = p.get("rating")
            if isinstance(p_usr, (int, float)):
                usr = p_usr
                usr_count = int(p.get("rating_count") or 0)
                break

    return {
        "schema": IGDB_SCHEMA_VERSION,
        "igdb_id": raw.get("id"),
        "igdb_name": raw.get("name"),
        "igdb_url": raw.get("url"),
        "critic_score": round(agg) if isinstance(agg, (int, float)) else None,
        "critic_count": agg_count,
        "igdb_user_score": round(usr) if isinstance(usr, (int, float)) else None,
        "igdb_user_count": usr_count,
        "genres": genres,
        "themes": themes,
        "steam_appid": steam_appid,
    }


def apply_igdb_summary(game: GameEntry, summary: dict[str, Any] | None, fill_missing_only: bool = False) -> None:
    if not summary or summary.get("miss"):
        return
    if not fill_missing_only:
        game.igdb_id = summary.get("igdb_id")
        game.igdb_name = summary.get("igdb_name")
        game.igdb_url = summary.get("igdb_url")
    elif game.igdb_id is None:
        game.igdb_id = summary.get("igdb_id")
        game.igdb_name = summary.get("igdb_name")
        game.igdb_url = summary.get("igdb_url")

    if summary.get("critic_score") is not None and (not fill_missing_only or game.critic_score is None):
        game.critic_score = summary.get("critic_score")
        game.critic_count = int(summary.get("critic_count") or 0)
        game.critic_source = "IGDB"
    if summary.get("igdb_user_score") is not None and (not fill_missing_only or game.igdb_user_score is None):
        game.igdb_user_score = summary.get("igdb_user_score")
        game.igdb_user_count = int(summary.get("igdb_user_count") or 0)
    if summary.get("genres") and (not fill_missing_only or not game.genres):
        game.genres = list(summary.get("genres") or [])
    if summary.get("themes") and (not fill_missing_only or not game.themes):
        game.themes = list(summary.get("themes") or [])
    if game.steam_appid is None and summary.get("steam_appid"):
        game.steam_appid = int(summary["steam_appid"])


# ---------------------------------------------------------------------------
# Steam Reviews, Steam Deck Verified & ProtonDB Enrichment
# ---------------------------------------------------------------------------

DECK_CATEGORY_MAP = {
    3: "Verified",
    2: "Playable",
    1: "Unsupported",
    0: "Unknown",
}

PROTONDB_TIER_MAP = {
    "native": "Native",
    "platinum": "Platinum",
    "gold": "Gold",
    "silver": "Silver",
    "bronze": "Bronze",
    "borked": "Borked",
}


def fetch_steam_store_batch(appids: list[int]) -> dict[int, dict[str, Any]]:
    """
    Batch-fetch Steam User Reviews + Steam Deck compatibility via Valve's
    official IStoreBrowseService/GetItems/v1 WebAPI (no API key required).
    """
    results: dict[int, dict[str, Any]] = {}
    chunk_size = 50
    for i in range(0, len(appids), chunk_size):
        chunk = appids[i : i + chunk_size]
        payload = json.dumps({
            "ids": [{"appid": aid} for aid in chunk],
            "context": {"language": "english", "country_code": "US", "steam_realm": 1},
            "data_request": {"include_reviews": True, "include_platforms": True},
        })
        url = (
            "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?"
            + urllib.parse.urlencode({"input_json": payload})
        )
        data = http_request_json(url, timeout=20)
        items = (data or {}).get("response", {}).get("store_items") or []
        by_id = {int(it["appid"]): it for it in items if isinstance(it, dict) and it.get("appid")}

        for aid in chunk:
            it = by_id.get(aid) or {}
            rev_summary = (
                (it.get("reviews") or {}).get("summary_filtered")
                or (it.get("reviews") or {}).get("summary_unfiltered")
                or {}
            )
            total = int(rev_summary.get("review_count") or 0)
            pct = rev_summary.get("percent_positive")
            score = int(pct) if (total > 0 and isinstance(pct, (int, float))) else None
            desc = rev_summary.get("review_score_label") or None

            deck_cat = (it.get("platforms") or {}).get("steam_deck_compat_category")
            deck_status = DECK_CATEGORY_MAP.get(deck_cat, "Unknown") if isinstance(deck_cat, int) else None

            results[aid] = {
                "reviews": {"score": score, "total": total, "desc": desc},
                "deck": deck_status,
            }
        if i + chunk_size < len(appids):
            time.sleep(0.25)
    return results


def fetch_protondb_tier(appid: int) -> str | None:
    url = f"https://www.protondb.com/api/v1/reports/summaries/{appid}.json"
    data = http_request_json(url, timeout=15, allow_404=True)
    if not isinstance(data, dict):
        return None
    raw_tier = (data.get("tier") or "").strip().lower()
    return PROTONDB_TIER_MAP.get(raw_tier)


def fetch_steam_metacritic(appid: int) -> dict[str, Any] | None:
    url = f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=metacritic"
    data = http_request_json(url, timeout=15, max_retries=2)
    if not isinstance(data, dict):
        return None
    entry = data.get(str(appid))
    if not isinstance(entry, dict) or not entry.get("success"):
        return None
    mc = (entry.get("data") or {}).get("metacritic")
    if isinstance(mc, dict) and isinstance(mc.get("score"), (int, float)):
        return {
            "score": round(mc["score"]),
            "url": mc.get("url") or None,
        }
    return None


def _needs_igdb_v2_upgrade(cached: Any, require_steam: bool = False) -> bool:
    if cached is None:
        return True
    if not isinstance(cached, dict):
        return True
    if int(cached.get("schema") or 1) >= IGDB_SCHEMA_VERSION:
        return False
    # Re-fetch old v1 cache entries that were missing critic score, user score, or steam_appid
    if cached.get("critic_score") is None or cached.get("igdb_user_score") is None:
        return True
    if require_steam and cached.get("steam_appid") is None:
        return True
    return False


def enrich_igdb(
    games: list[GameEntry],
    igdb: IGDBClient,
    cache: MetadataCache,
    refresh: bool = False,
) -> None:
    # 1. Batch lookup Steam-AppID games not yet cached (or needing v2 parent inheritance)
    steam_to_fetch: list[int] = []
    for g in games:
        if g.steam_appid is None:
            continue
        hit, cached = cache.get("igdb_steam", str(g.steam_appid), ignore_ttl=False)
        if hit and not refresh and not _needs_igdb_v2_upgrade(cached, require_steam=False):
            apply_igdb_summary(g, cached)
        else:
            steam_to_fetch.append(g.steam_appid)

    steam_to_fetch = sorted(set(steam_to_fetch))
    if steam_to_fetch:
        print(f"Fetching IGDB metadata for {len(steam_to_fetch)} Steam games (batched)...")
        found = igdb.batch_lookup_by_steam_appids(steam_to_fetch)
        for aid in steam_to_fetch:
            summary = extract_igdb_summary(found.get(aid))
            cache.set("igdb_steam", str(aid), summary if summary is not None else {"schema": IGDB_SCHEMA_VERSION, "miss": True})
        for g in games:
            if g.steam_appid in steam_to_fetch:
                _, cached = cache.get("igdb_steam", str(g.steam_appid), ignore_ttl=True)
                if isinstance(cached, dict) and not cached.get("miss"):
                    apply_igdb_summary(g, cached)

    # 2. Title lookup for games without IGDB match yet (Heroic titles + any Steam appids missing in external_games)
    title_targets: list[GameEntry] = []
    for g in games:
        if g.igdb_id is not None:
            continue
        key = normalize_title(g.title, strip_edition=False)
        if not key:
            continue
        hit, cached = cache.get("igdb_title", key, ignore_ttl=False)
        if hit and not refresh and not _needs_igdb_v2_upgrade(cached, require_steam=True):
            if isinstance(cached, dict) and not cached.get("miss"):
                apply_igdb_summary(g, cached)
        else:
            title_targets.append(g)

    if title_targets:
        print(f"Searching IGDB by title for {len(title_targets)} games...")
        for idx, g in enumerate(title_targets, 1):
            key = normalize_title(g.title, strip_edition=False)
            # Check again in case duplicate normalized title was fetched earlier in loop
            hit, cached = cache.get("igdb_title", key, ignore_ttl=False)
            if hit and not refresh and not _needs_igdb_v2_upgrade(cached, require_steam=True):
                if isinstance(cached, dict) and not cached.get("miss"):
                    apply_igdb_summary(g, cached)
                continue
            try:
                raw = igdb.search_by_title(g.title)
                summary = extract_igdb_summary(raw)
                cache.set("igdb_title", key, summary if summary is not None else {"schema": IGDB_SCHEMA_VERSION, "miss": True})
                apply_igdb_summary(g, summary)
            except Exception as exc:
                print(f"  [warn] IGDB lookup failed for '{g.title}': {exc}", file=sys.stderr)
            if idx % 20 == 0 or idx == len(title_targets):
                print(f"  IGDB title progress: {idx}/{len(title_targets)}")

    # 3. Base-title fallback for editions/remasters that still lack critic or user scores on IGDB
    base_targets: list[tuple[GameEntry, str, str]] = []
    for g in games:
        if g.critic_score is not None and (g.igdb_user_score is not None or g.steam_appid is not None):
            continue
        cleaned = clean_search_title(g.title)
        base_title = strip_edition_and_year(g.title)
        if not base_title or base_title.lower() == cleaned.lower():
            continue
        base_key = normalize_title(base_title, strip_edition=False, normalize_roman=True)
        if not base_key:
            continue
        hit, cached = cache.get("igdb_base_v2", base_key, ignore_ttl=False)
        if hit and not refresh:
            if isinstance(cached, dict) and not cached.get("miss"):
                apply_igdb_summary(g, cached, fill_missing_only=True)
        else:
            base_targets.append((g, base_title, base_key))

    if base_targets:
        print(f"Checking IGDB base titles for {len(base_targets)} editions/remasters missing scores...")
        for idx, (g, base_title, base_key) in enumerate(base_targets, 1):
            hit, cached = cache.get("igdb_base_v2", base_key, ignore_ttl=False)
            if hit and not refresh:
                if isinstance(cached, dict) and not cached.get("miss"):
                    apply_igdb_summary(g, cached, fill_missing_only=True)
                continue
            try:
                raw = igdb.search_by_title(base_title)
                summary = extract_igdb_summary(raw)
                cache.set("igdb_base_v2", base_key, summary if summary is not None else {"schema": IGDB_SCHEMA_VERSION, "miss": True})
                apply_igdb_summary(g, summary, fill_missing_only=True)
            except Exception as exc:
                print(f"  [warn] IGDB base lookup failed for '{base_title}': {exc}", file=sys.stderr)
            if idx % 20 == 0 or idx == len(base_targets):
                print(f"  IGDB base title progress: {idx}/{len(base_targets)}")


def enrich_steam_metacritic(
    games: list[GameEntry],
    cache: MetadataCache,
    refresh: bool = False,
) -> None:
    """
    Fill missing critic scores using Steam Store's Metacritic field for Steam-linked games.
    Prioritizes most popular games first and caches results in SQLite.
    """
    missing = [g for g in games if g.steam_appid is not None and g.critic_score is None]
    if not missing:
        return

    # Sort by Steam user review count descending so popular games are checked first
    missing.sort(key=lambda x: -(x.steam_user_count or 0))
    seen_ids: set[int] = set()
    to_fetch: list[int] = []

    for g in missing:
        aid = g.steam_appid
        assert aid is not None
        if aid in seen_ids:
            continue
        seen_ids.add(aid)
        hit, _ = cache.get("steam_metacritic", str(aid))
        if refresh or not hit:
            to_fetch.append(aid)

    if to_fetch:
        print(f"Checking Steam Metacritic fallback for {len(to_fetch)} games without IGDB critic score...")
        found_count = 0
        for idx, aid in enumerate(to_fetch, 1):
            try:
                val = fetch_steam_metacritic(aid)
                cache.set("steam_metacritic", str(aid), val)
                if val is not None:
                    found_count += 1
            except Exception as exc:
                msg = str(exc)
                if "HTTP 429" in msg:
                    print(
                        f"  [warn] Steam appdetails rate limit reached after {idx - 1}/{len(to_fetch)} "
                        f"checks (saved {found_count} Metacritic scores; re-run later to check remaining).",
                        file=sys.stderr,
                    )
                    break
                print(f"  [warn] Steam Metacritic failed for AppID {aid}: {exc}", file=sys.stderr)
            if idx < len(to_fetch):
                time.sleep(0.32)
            if idx % 40 == 0 or idx == len(to_fetch):
                print(f"  Steam Metacritic progress: {idx}/{len(to_fetch)} ({found_count} scores found)")

    for g in games:
        if g.steam_appid is None or g.critic_score is not None:
            continue
        hit, mc = cache.get("steam_metacritic", str(g.steam_appid), ignore_ttl=True)
        if hit and isinstance(mc, dict) and isinstance(mc.get("score"), int):
            g.critic_score = mc["score"]
            g.critic_source = "Metacritic"
            g.metacritic_url = mc.get("url")


def enrich_steam_and_compat(
    games: list[GameEntry],
    cache: MetadataCache,
    refresh: bool = False,
    include_compat: bool = True,
) -> None:
    appids = sorted({g.steam_appid for g in games if g.steam_appid is not None})
    if not appids:
        return

    need_steam_store: list[int] = []
    need_proton: list[int] = []

    for aid in appids:
        hit_r, _ = cache.get("steam_reviews", str(aid))
        hit_d, _ = cache.get("steam_deck", str(aid))
        if refresh or not hit_r or (include_compat and not hit_d):
            need_steam_store.append(aid)
        if include_compat:
            hit_p, _ = cache.get("protondb", str(aid))
            if refresh or not hit_p:
                need_proton.append(aid)

    if need_steam_store:
        print(f"Fetching Steam Reviews & Deck status for {len(need_steam_store)} games (batched)...")
        try:
            batch_data = fetch_steam_store_batch(need_steam_store)
            for aid, info in batch_data.items():
                cache.set("steam_reviews", str(aid), info["reviews"])
                if include_compat:
                    cache.set("steam_deck", str(aid), info["deck"])
        except Exception as exc:
            print(f"  [warn] Steam batch lookup failed: {exc}", file=sys.stderr)

    def _run_pool(label: str, items: list[int], fn, ns: str, workers: int = 4, delay: float = 0.08) -> None:
        if not items:
            return
        print(f"Fetching {label} for {len(items)} games...")
        done = 0
        lock = threading.Lock()

        def worker(aid: int) -> None:
            nonlocal done
            try:
                val = fn(aid)
                cache.set(ns, str(aid), val)
            except Exception as exc:
                print(f"  [warn] {label} failed for AppID {aid}: {exc}", file=sys.stderr)
            time.sleep(delay)
            with lock:
                done += 1
                if done % 40 == 0 or done == len(items):
                    print(f"  {label} progress: {done}/{len(items)}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(worker, items))

    if include_compat:
        _run_pool("ProtonDB tiers", need_proton, fetch_protondb_tier, "protondb", workers=4, delay=0.10)

    # Apply cached values to GameEntry objects
    for g in games:
        if g.steam_appid is None:
            continue
        aid_str = str(g.steam_appid)
        hit_r, rev = cache.get("steam_reviews", aid_str, ignore_ttl=True)
        if hit_r and isinstance(rev, dict):
            g.steam_user_score = rev.get("score")
            g.steam_user_count = int(rev.get("total") or 0)
            g.steam_review_desc = rev.get("desc")
        if include_compat:
            hit_d, deck = cache.get("steam_deck", aid_str, ignore_ttl=True)
            if hit_d and isinstance(deck, str):
                g.deck_status = deck
            hit_p, pdb = cache.get("protondb", aid_str, ignore_ttl=True)
            if hit_p and isinstance(pdb, str):
                g.protondb_tier = pdb


# ---------------------------------------------------------------------------
# Personal Played & Rating Status (optional JSON seed/backup)
# ---------------------------------------------------------------------------

def game_status_key(g: GameEntry) -> str:
    if g.steam_appid is not None:
        return f"steam:{g.steam_appid}"
    if g.igdb_id is not None:
        return f"igdb:{g.igdb_id}"
    if g.heroic_ids:
        first_store = sorted(g.heroic_ids.keys())[0]
        return f"heroic:{first_store.lower()}:{g.heroic_ids[first_store]}"
    norm = normalize_title(g.title, strip_edition=False)
    return f"title:{norm or g.title.strip().lower()}"


GIST_FILENAME = "played_status.json"


def _parse_status_payload(raw: Any) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    if not isinstance(raw, dict):
        return {}, {}
    entries = raw.get("games") if isinstance(raw.get("games"), dict) else raw
    if not isinstance(entries, dict):
        entries = {}

    cleaned: dict[str, dict[str, Any]] = {}
    for key, val in entries.items():
        if not isinstance(val, dict):
            continue
        rating = val.get("rating")
        if rating not in VALID_RATINGS:
            rating = None
        played = bool(val.get("played")) or (rating is not None)
        if not played:
            continue
        cleaned[str(key)] = {
            "played": True,
            "rating": rating,
            "title": str(val.get("title") or ""),
            "updatedAt": int(val.get("updatedAt") or 0),
        }

    removed: dict[str, int] = {}
    raw_removed = raw.get("removed")
    if isinstance(raw_removed, dict):
        for k, ts in raw_removed.items():
            if isinstance(ts, (int, float)) and ts > 0:
                removed[str(k)] = int(ts)
    return cleaned, removed


def load_user_status(status_path: pathlib.Path) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    if not status_path.exists():
        return {}, {}
    try:
        raw = json.loads(status_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[warn] Could not parse status file {status_path}: {exc}", file=sys.stderr)
        return {}, {}
    return _parse_status_payload(raw)


def save_user_status_file(
    status_path: pathlib.Path,
    status_map: dict[str, dict[str, Any]],
    removed_map: dict[str, int] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "version": 1,
        "exportedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "games": status_map,
    }
    if removed_map:
        payload["removed"] = removed_map
    status_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def merge_status_maps(
    local_games: dict[str, dict[str, Any]],
    local_removed: dict[str, int],
    remote_games: dict[str, dict[str, Any]],
    remote_removed: dict[str, int],
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    all_keys = set(local_games) | set(remote_games) | set(local_removed) | set(remote_removed)
    merged_games: dict[str, dict[str, Any]] = {}
    merged_removed: dict[str, int] = {}

    for k in all_keys:
        lg = local_games.get(k)
        rg = remote_games.get(k)
        rem_ts = max(int(local_removed.get(k, 0)), int(remote_removed.get(k, 0)))

        best_game: dict[str, Any] | None = None
        if lg and rg:
            best_game = rg if int(rg.get("updatedAt") or 0) >= int(lg.get("updatedAt") or 0) else lg
        else:
            best_game = rg or lg

        game_ts = int(best_game.get("updatedAt") or 0) if best_game else 0
        if best_game and game_ts >= rem_ts:
            merged_games[k] = dict(best_game)
        elif rem_ts > 0:
            merged_removed[k] = rem_ts

    return merged_games, merged_removed


def fetch_gist_status(token: str, gist_id: str) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    data = http_request_json(f"https://api.github.com/gists/{gist_id}", headers=headers, timeout=20)
    files = (data or {}).get("files") or {}
    file_obj = files.get(GIST_FILENAME)
    if not isinstance(file_obj, dict):
        return {}, {}
    content = file_obj.get("content")
    if file_obj.get("truncated") and file_obj.get("raw_url"):
        req = urllib.request.Request(file_obj["raw_url"], headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as resp:
            content = resp.read().decode("utf-8", errors="replace")
    if not content:
        return {}, {}
    return _parse_status_payload(json.loads(content))


def push_gist_status(
    token: str,
    gist_id: str,
    status_map: dict[str, dict[str, Any]],
    removed_map: dict[str, int] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "version": 1,
        "exportedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "games": status_map,
    }
    if removed_map:
        payload["removed"] = removed_map
    content = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    if gist_id:
        body = json.dumps({"files": {GIST_FILENAME: {"content": content}}}).encode("utf-8")
        resp = http_request_json(
            f"https://api.github.com/gists/{gist_id}",
            method="PATCH",
            headers=headers,
            data=body,
            timeout=20,
        )
        return str((resp or {}).get("id") or gist_id)
    body = json.dumps({
        "description": "Game Library Aggregator — Played Games & Ratings Backup",
        "public": False,
        "files": {GIST_FILENAME: {"content": content}},
    }).encode("utf-8")
    resp = http_request_json(
        "https://api.github.com/gists",
        method="POST",
        headers=headers,
        data=body,
        timeout=20,
    )
    new_id = str((resp or {}).get("id") or "")
    if not new_id:
        raise RuntimeError("GitHub Gist creation returned no Gist ID.")
    return new_id


def apply_user_status(games: list[GameEntry], status_map: dict[str, dict[str, Any]]) -> int:
    if not status_map:
        return 0
    by_norm_title: dict[str, dict[str, Any]] = {}
    for item in status_map.values():
        t = normalize_title(item.get("title") or "", strip_edition=False)
        if t and t not in by_norm_title:
            by_norm_title[t] = item

    applied = 0
    for g in games:
        key = game_status_key(g)
        item = status_map.get(key)
        if item is None:
            norm = normalize_title(g.title, strip_edition=False)
            if norm:
                item = by_norm_title.get(norm)
        if item:
            g.played = bool(item.get("played"))
            rating = item.get("rating")
            g.user_rating = rating if (g.played and rating in VALID_RATINGS) else None
            g.status_updated_at = int(item.get("updatedAt") or 0)
            applied += 1
    return applied


# ---------------------------------------------------------------------------
# Export: CSV
# ---------------------------------------------------------------------------

def write_csv(games: list[GameEntry], out_path: pathlib.Path) -> None:
    fieldnames = [
        "Title",
        "Stores",
        "Genres",
        "Themes",
        "Critic Score",
        "Critic Source",
        "Critic Reviews",
        "User Score",
        "User Score Source",
        "User Reviews",
        "Steam Deck",
        "ProtonDB",
        "Played",
        "My Rating",
        "Steam AppID",
        "IGDB URL",
        "Steam URL",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for g in sorted(games, key=lambda x: (x.critic_score is None, -(x.critic_score or 0), x.title.lower())):
            writer.writerow({
                "Title": g.title,
                "Stores": ", ".join(sorted(g.stores)),
                "Genres": ", ".join(g.genres),
                "Themes": ", ".join(g.themes),
                "Critic Score": g.critic_score if g.critic_score is not None else "",
                "Critic Source": (g.critic_source or "IGDB") if g.critic_score is not None else "",
                "Critic Reviews": g.critic_count if (g.critic_score is not None and g.critic_count) else "",
                "User Score": g.user_score if g.user_score is not None else "",
                "User Score Source": g.user_score_source or "",
                "User Reviews": g.user_review_count if g.user_score is not None else "",
                "Steam Deck": g.deck_status or "",
                "ProtonDB": g.protondb_tier or "",
                "Played": "Yes" if g.played else "No",
                "My Rating": RATING_LABELS.get(g.user_rating or "", "") if g.played else "",
                "Steam AppID": g.steam_appid or "",
                "IGDB URL": g.igdb_url or "",
                "Steam URL": g.steam_url or "",
            })


# ---------------------------------------------------------------------------
# Export: Interactive Self-Contained HTML Dashboard
# ---------------------------------------------------------------------------

def write_html(games: list[GameEntry], out_path: pathlib.Path, gist_id: str = "") -> None:
    generated_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    records = []
    for g in games:
        steam_tall = (
            f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{g.steam_appid}/library_600x900.jpg"
            if g.steam_appid
            else None
        )
        steam_wide = (
            f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{g.steam_appid}/header.jpg"
            if g.steam_appid
            else None
        )
        cover_tall = steam_tall or g.cover_tall or g.cover_wide
        cover_wide = steam_wide or g.cover_wide or g.cover_tall
        cover_fallback = steam_wide if steam_tall else (g.cover_wide if g.cover_wide != cover_tall else None)

        records.append({
            "id": game_status_key(g),
            "title": g.title,
            "stores": sorted(g.stores),
            "genres": g.genres,
            "themes": g.themes,
            "critic": g.critic_score,
            "criticCount": g.critic_count,
            "criticSource": (g.critic_source or "IGDB") if g.critic_score is not None else None,
            "metacriticUrl": g.metacritic_url,
            "user": g.user_score,
            "userSource": g.user_score_source,
            "userCount": g.user_review_count,
            "deck": g.deck_status,
            "proton": g.protondb_tier,
            "steamUrl": g.steam_url,
            "igdbUrl": g.igdb_url,
            "steamAppId": g.steam_appid,
            "coverTall": cover_tall,
            "coverWide": cover_wide,
            "coverFallback": cover_fallback,
            "played": bool(g.played),
            "myRating": g.user_rating if (g.played and g.user_rating in VALID_RATINGS) else None,
            "statusUpdatedAt": g.status_updated_at,
        })

    # Escape </script> safely inside embedded JSON
    payload_json = json.dumps(records, ensure_ascii=False).replace("</", "<\\/")
    default_gist_id_json = json.dumps(gist_id or "")

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Game Library Aggregator</title>
<style>
  :root {{
    --bg: #0f1218;
    --panel: #171c26;
    --panel-2: #1e2533;
    --border: #2a3345;
    --text: #e7ecf5;
    --muted: #93a0b8;
    --accent: #66c0f4;
    --good: #34d399;
    --mid: #fbbf24;
    --bad: #f87171;
    --chip: #252f42;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: system-ui, -apple-system, Segoe UI, Roboto, Ubuntu, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }}
  .wrap {{
    max-width: 1440px;
    margin: 0 auto;
    padding: 20px 20px 48px;
  }}
  header {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-end;
    gap: 12px;
    margin-bottom: 18px;
  }}
  h1 {{
    margin: 0;
    font-size: 1.55rem;
    letter-spacing: -0.02em;
  }}
  .subtitle {{
    color: var(--muted);
    font-size: 0.88rem;
    margin-top: 2px;
  }}
  .stats {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 10px;
    margin-bottom: 16px;
  }}
  .stat {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 14px;
  }}
  .stat .num {{
    font-size: 1.35rem;
    font-weight: 700;
  }}
  .stat .lbl {{
    font-size: 0.78rem;
    color: var(--muted);
  }}
  .controls {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px;
    margin-bottom: 16px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .ctrl-row {{
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
  }}
  input[type="search"], select {{
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 11px;
    font-size: 0.9rem;
    outline: none;
  }}
  input[type="search"] {{
    flex: 1 1 240px;
  }}
  input[type="search"]:focus, select:focus {{
    border-color: var(--accent);
  }}
  .btn {{
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 12px;
    font-size: 0.86rem;
    cursor: pointer;
  }}
  .btn:hover {{
    border-color: var(--accent);
  }}
  .btn.primary {{
    background: #1b3650;
    border-color: #366a99;
    color: #dbeeff;
  }}
  .pills {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }}
  .pill {{
    background: var(--chip);
    border: 1px solid var(--border);
    color: var(--muted);
    border-radius: 999px;
    padding: 4px 11px;
    font-size: 0.8rem;
    cursor: pointer;
    user-select: none;
  }}
  .pill.active {{
    background: #1d4363;
    border-color: var(--accent);
    color: #fff;
  }}
  .table-wrap {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    overflow-x: auto;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.9rem;
  }}
  thead th {{
    position: sticky;
    top: 0;
    background: #141923;
    border-bottom: 1px solid var(--border);
    text-align: left;
    padding: 11px 12px;
    font-size: 0.8rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
    white-space: nowrap;
  }}
  thead th.sortable {{
    cursor: pointer;
    user-select: none;
  }}
  thead th.sortable:hover {{
    color: var(--text);
  }}
  thead th.sorted {{
    color: var(--accent);
  }}
  tbody td {{
    border-bottom: 1px solid #1f2634;
    padding: 10px 12px;
    vertical-align: middle;
  }}
  tbody tr:hover {{
    background: #1b2230;
  }}
  .game-title {{
    font-weight: 600;
  }}
  .game-title a {{
    color: var(--text);
    text-decoration: none;
  }}
  .game-title a:hover {{
    color: var(--accent);
    text-decoration: underline;
  }}
  .links {{
    display: inline-flex;
    gap: 6px;
    margin-left: 6px;
    font-size: 0.72rem;
  }}
  .links a {{
    color: var(--muted);
    text-decoration: none;
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 1px 5px;
  }}
  .links a:hover {{
    color: var(--accent);
    border-color: var(--accent);
  }}
  .badge-list {{
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
  }}
  .badge {{
    display: inline-block;
    font-size: 0.74rem;
    padding: 2px 7px;
    border-radius: 6px;
    background: var(--chip);
    border: 1px solid var(--border);
    color: #cbd5e1;
    white-space: nowrap;
  }}
  .badge.clickable {{
    cursor: pointer;
  }}
  .badge.clickable:hover {{
    border-color: var(--accent);
    color: #fff;
  }}
  .store-Steam {{ background: #162e45; border-color: #2c5b85; color: #b9e0ff; }}
  .store-Epic {{ background: #26262b; border-color: #4f4f5c; color: #e4e4e7; }}
  .store-GOG {{ background: #311d3f; border-color: #6b3b8a; color: #e9d5ff; }}
  .store-Amazon {{ background: #332714; border-color: #8a6423; color: #fde68a; }}
  .store-Sideloaded {{ background: #1d3228; border-color: #356e52; color: #bbf7d0; }}

  .score-cell {{
    white-space: nowrap;
  }}
  .score-pill {{
    display: inline-block;
    min-width: 42px;
    text-align: center;
    font-weight: 700;
    padding: 3px 8px;
    border-radius: 7px;
    font-size: 0.88rem;
  }}
  .score-high {{ background: rgba(52, 211, 153, 0.16); color: #6ee7b7; border: 1px solid rgba(52, 211, 153, 0.35); }}
  .score-mid  {{ background: rgba(251, 191, 36, 0.16); color: #fcd34d; border: 1px solid rgba(251, 191, 36, 0.35); }}
  .score-low  {{ background: rgba(248, 113, 113, 0.16); color: #fca5a5; border: 1px solid rgba(248, 113, 113, 0.35); }}
  .score-none {{ color: #64748b; font-weight: 500; }}
  .meta-sub {{
    display: block;
    font-size: 0.72rem;
    color: var(--muted);
    margin-top: 2px;
  }}

  .deck-Verified {{ background: rgba(34, 197, 94, 0.16); border-color: rgba(34, 197, 94, 0.4); color: #86efac; }}
  .deck-Playable {{ background: rgba(234, 179, 8, 0.16); border-color: rgba(234, 179, 8, 0.4); color: #fde047; }}
  .deck-Unsupported {{ background: rgba(239, 68, 68, 0.15); border-color: rgba(239, 68, 68, 0.4); color: #fca5a5; }}
  .deck-Unknown {{ background: #202736; border-color: #364156; color: #94a3b8; }}

  .pdb-Native   {{ background: rgba(56, 189, 248, 0.16); border-color: rgba(56, 189, 248, 0.45); color: #7dd3fc; }}
  .pdb-Platinum {{ background: rgba(196, 181, 253, 0.16); border-color: rgba(196, 181, 253, 0.45); color: #ddd6fe; }}
  .pdb-Gold     {{ background: rgba(250, 204, 21, 0.16); border-color: rgba(250, 204, 21, 0.45); color: #fef08a; }}
  .pdb-Silver   {{ background: rgba(203, 213, 225, 0.15); border-color: rgba(203, 213, 225, 0.4); color: #e2e8f0; }}
  .pdb-Bronze   {{ background: rgba(217, 119, 6, 0.18); border-color: rgba(217, 119, 6, 0.45); color: #fdba74; }}
  .pdb-Borked   {{ background: rgba(239, 68, 68, 0.16); border-color: rgba(239, 68, 68, 0.45); color: #fca5a5; }}

  .empty {{
    text-align: center;
    padding: 36px;
    color: var(--muted);
  }}
  .header-actions {{
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
  }}
  .view-toggle {{
    display: inline-flex;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 2px;
  }}
  .view-toggle button {{
    background: transparent;
    border: none;
    color: var(--muted);
    padding: 6px 12px;
    border-radius: 6px;
    font-size: 0.84rem;
    cursor: pointer;
    font-weight: 600;
  }}
  .view-toggle button.active {{
    background: #1d4363;
    color: #fff;
  }}

  /* Table thumbnail */
  .title-cell {{
    display: flex;
    align-items: center;
    gap: 11px;
    min-width: 240px;
  }}
  .thumb-wrap {{
    width: 92px;
    height: 43px;
    flex: 0 0 92px;
    border-radius: 6px;
    overflow: hidden;
    background: linear-gradient(135deg, #1b2434, #26344d);
    border: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: center;
  }}
  .thumb-wrap img {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }}
  .thumb-fallback {{
    font-size: 0.66rem;
    color: var(--muted);
    text-align: center;
    padding: 2px 4px;
    overflow: hidden;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
  }}

  /* Steam-style Grid View */
  .grid-wrap {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(215px, 1fr));
    gap: 16px;
  }}
  .game-card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 11px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    transition: transform 0.16s ease, border-color 0.16s ease, box-shadow 0.16s ease;
  }}
  .game-card:hover {{
    transform: translateY(-3px);
    border-color: var(--accent);
    box-shadow: 0 10px 24px rgba(0, 0, 0, 0.45);
  }}
  .cover-box {{
    position: relative;
    width: 100%;
    aspect-ratio: 2 / 3;
    background: linear-gradient(150deg, #1a2333 0%, #0f1622 100%);
    overflow: hidden;
    display: block;
  }}
  .cover-box img {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
    transition: transform 0.25s ease;
  }}
  .game-card:hover .cover-box img {{
    transform: scale(1.04);
  }}
  .cover-placeholder {{
    position: absolute;
    inset: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    text-align: center;
    padding: 16px;
    font-weight: 700;
    font-size: 0.98rem;
    color: #cbd5e1;
    background: radial-gradient(circle at 30% 20%, #263650, #131924 75%);
  }}
  .cover-overlay-top {{
    position: absolute;
    top: 8px;
    left: 8px;
    right: 8px;
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 4px;
    pointer-events: none;
  }}
  .cover-overlay-top .badge {{
    backdrop-filter: blur(6px);
    box-shadow: 0 2px 6px rgba(0,0,0,0.45);
  }}
  .cover-overlay-bottom {{
    position: absolute;
    left: 0;
    right: 0;
    bottom: 0;
    padding: 26px 8px 8px;
    background: linear-gradient(to top, rgba(10,13,19,0.95) 20%, rgba(10,13,19,0.55) 65%, transparent 100%);
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    gap: 6px;
  }}
  .mini-score {{
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 1px;
  }}
  .mini-score.right {{
    align-items: flex-end;
  }}
  .mini-score .lbl {{
    font-size: 0.64rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: #cbd5e1;
  }}
  .mini-score .score-pill {{
    padding: 2px 7px;
    font-size: 0.82rem;
    min-width: 36px;
  }}
  .card-body {{
    padding: 10px 11px 12px;
    display: flex;
    flex-direction: column;
    gap: 7px;
    flex: 1;
  }}
  .card-title {{
    font-weight: 650;
    font-size: 0.92rem;
    line-height: 1.28;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }}
  .card-title a {{
    color: var(--text);
    text-decoration: none;
  }}
  .card-title a:hover {{
    color: var(--accent);
  }}
  .card-footer {{
    margin-top: auto;
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding-top: 4px;
  }}
  .card-links {{
    display: flex;
    gap: 5px;
    font-size: 0.72rem;
  }}
  .card-links a {{
    color: var(--muted);
    text-decoration: none;
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 1px 6px;
  }}
  .card-links a:hover {{
    color: var(--accent);
    border-color: var(--accent);
  }}
  /* Played & Personal Rating controls */
  .game-card.is-played {{
    border-color: #36506e;
  }}
  .game-card.is-played.rating-liked {{
    border-color: rgba(52, 211, 153, 0.45);
  }}
  .game-card.is-played.rating-mixed {{
    border-color: rgba(251, 191, 36, 0.45);
  }}
  .game-card.is-played.rating-not_liked {{
    border-color: rgba(248, 113, 113, 0.45);
  }}
  .status-badge {{
    font-weight: 600;
  }}
  .status-played {{
    background: rgba(29, 67, 99, 0.88);
    border-color: rgba(102, 192, 244, 0.65);
    color: #dbeeff;
  }}
  .status-liked {{
    background: rgba(16, 74, 54, 0.9);
    border-color: rgba(52, 211, 153, 0.65);
    color: #6ee7b7;
  }}
  .status-mixed {{
    background: rgba(87, 63, 14, 0.9);
    border-color: rgba(251, 191, 36, 0.65);
    color: #fcd34d;
  }}
  .status-not_liked {{
    background: rgba(88, 28, 33, 0.9);
    border-color: rgba(248, 113, 113, 0.65);
    color: #fca5a5;
  }}
  .card-status {{
    border-top: 1px solid #222b3b;
    padding-top: 8px;
    margin-top: 2px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }}
  .table-status {{
    display: flex;
    flex-direction: column;
    gap: 5px;
    min-width: 170px;
  }}
  .played-btn {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    width: 100%;
    background: var(--panel-2);
    color: var(--muted);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 5px 8px;
    font-size: 0.78rem;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
  }}
  .played-btn:hover {{
    border-color: var(--accent);
    color: var(--text);
  }}
  .played-btn.active {{
    background: #1b3650;
    border-color: var(--accent);
    color: #e0f2fe;
  }}
  .played-btn.picking {{
    background: rgba(102, 192, 244, 0.12);
    border-color: var(--accent);
    border-style: dashed;
    color: #bae6fd;
  }}
  .rating-group {{
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
  }}
  .rate-btn {{
    flex: 1 1 auto;
    background: var(--panel-2);
    color: var(--muted);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 4px 5px;
    font-size: 0.71rem;
    font-weight: 600;
    cursor: pointer;
    white-space: nowrap;
    text-align: center;
    transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
  }}
  .rate-btn:hover {{
    color: var(--text);
    border-color: #4a5a78;
  }}
  .rate-btn.rate-liked.active {{
    background: rgba(52, 211, 153, 0.18);
    border-color: rgba(52, 211, 153, 0.65);
    color: #6ee7b7;
  }}
  .rate-btn.rate-mixed.active {{
    background: rgba(251, 191, 36, 0.18);
    border-color: rgba(251, 191, 36, 0.65);
    color: #fcd34d;
  }}
  .rate-btn.rate-not_liked.active {{
    background: rgba(248, 113, 113, 0.18);
    border-color: rgba(248, 113, 113, 0.65);
    color: #fca5a5;
  }}
  .toast {{
    position: fixed;
    right: 20px;
    bottom: 20px;
    background: #1b2a3d;
    color: #e7ecf5;
    border: 1px solid var(--accent);
    border-radius: 9px;
    padding: 10px 14px;
    font-size: 0.85rem;
    box-shadow: 0 8px 24px rgba(0,0,0,0.5);
    z-index: 1000;
    opacity: 0;
    pointer-events: none;
    transform: translateY(8px);
    transition: opacity 0.18s ease, transform 0.18s ease;
  }}
  .toast.show {{
    opacity: 1;
    transform: translateY(0);
  }}
  /* GitHub Gist Sync button & modal */
  .sync-btn {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }}
  .sync-dot {{
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #64748b;
    display: inline-block;
  }}
  .sync-dot.synced {{ background: var(--good); }}
  .sync-dot.syncing {{ background: var(--mid); }}
  .sync-dot.error {{ background: var(--bad); }}
  .modal-backdrop {{
    position: fixed;
    inset: 0;
    background: rgba(5, 8, 13, 0.76);
    backdrop-filter: blur(4px);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 16px;
    z-index: 1100;
  }}
  .modal-card {{
    width: 100%;
    max-width: 470px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 20px;
    box-shadow: 0 20px 50px rgba(0,0,0,0.6);
    display: flex;
    flex-direction: column;
    gap: 12px;
  }}
  .modal-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
  }}
  .modal-head h2 {{
    margin: 0;
    font-size: 1.08rem;
  }}
  .field {{
    display: flex;
    flex-direction: column;
    gap: 5px;
  }}
  .field label {{
    font-size: 0.8rem;
    color: var(--muted);
    font-weight: 600;
  }}
  .field input[type="text"], .field input[type="password"] {{
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
    font-size: 0.88rem;
    outline: none;
  }}
  .field input:focus {{
    border-color: var(--accent);
  }}
  .field-hint {{
    font-size: 0.74rem;
    color: var(--muted);
    line-height: 1.35;
  }}
  .field-hint a {{
    color: var(--accent);
  }}
  .check-row {{
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 0.84rem;
    color: var(--text);
    cursor: pointer;
  }}
  .modal-status {{
    font-size: 0.8rem;
    padding: 8px 10px;
    border-radius: 8px;
    background: var(--panel-2);
    border: 1px solid var(--border);
    color: var(--muted);
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  .modal-status a {{
    color: var(--accent);
    text-decoration: none;
  }}
  .modal-status a:hover {{
    text-decoration: underline;
  }}
  .modal-actions {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    justify-content: flex-end;
    margin-top: 2px;
  }}
  .btn.danger {{
    border-color: rgba(248, 113, 113, 0.45);
    color: #fca5a5;
  }}
  .btn.danger:hover {{
    border-color: var(--bad);
  }}
  .hidden {{ display: none !important; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Game Library Aggregator</h1>
      <div class="subtitle">Steam + Heroic (Epic / GOG / Amazon) &bull; IGDB + Steam Reviews + Deck &amp; ProtonDB &bull; Generated {html.escape(generated_at)}</div>
    </div>
    <div class="header-actions">
      <div class="view-toggle" role="group" aria-label="View mode">
        <button id="viewGridBtn" class="active">Tiles</button>
        <button id="viewTableBtn">Table</button>
      </div>
      <button class="btn sync-btn" id="gistSyncBtn" title="Sync played &amp; ratings to a Secret GitHub Gist"><span class="sync-dot" id="gistSyncDot"></span><span id="gistSyncLabel">Gist Sync</span></button>
      <button class="btn" id="exportStatusBtn" title="Download your played &amp; ratings backup (played_status.json)">Save Status</button>
      <button class="btn" id="importStatusBtn" title="Import played &amp; ratings from a JSON backup">Import Status</button>
      <input type="file" id="importStatusInput" accept=".json,application/json" class="hidden" />
      <button class="btn primary" id="exportCsvBtn">Export Filtered CSV</button>
    </div>
  </header>

  <div class="stats" id="statsBar"></div>

  <div class="controls">
    <div class="ctrl-row">
      <input type="search" id="searchInput" placeholder="Search title, genre, or theme..." />
      <select id="sortSelect" title="Sort by">
        <option value="critic">Sort: Critic Score</option>
        <option value="user">Sort: User Score</option>
        <option value="compat">Sort: Deck / ProtonDB</option>
        <option value="status">Sort: My Status / Rating</option>
        <option value="title">Sort: Title (A-Z)</option>
      </select>
      <button class="btn" id="sortDirBtn" title="Toggle sort direction">↓ Desc</button>
      <select id="playedFilter">
        <option value="">All Played Status</option>
        <option value="unplayed">Unplayed Only</option>
        <option value="played">Played (All)</option>
        <option value="liked">Played: Liked</option>
        <option value="mixed">Played: Mixed</option>
        <option value="not_liked">Played: Not Liked</option>
      </select>
      <select id="genreSelect"><option value="">All Genres</option></select>
      <select id="themeSelect"><option value="">All Themes</option></select>
      <select id="compatSelect">
        <option value="">All Deck / ProtonDB</option>
        <option value="deck_verified">Steam Deck: Verified</option>
        <option value="deck_playable_plus">Steam Deck: Verified or Playable</option>
        <option value="pdb_plat_plus">ProtonDB: Native or Platinum</option>
        <option value="pdb_gold_plus">ProtonDB: Gold or better</option>
      </select>
      <select id="criticFilter">
        <option value="">All Critic Status</option>
        <option value="has">Has Critic Score</option>
        <option value="missing">No Critic Score (Niche / Unrated)</option>
      </select>
      <button class="btn" id="resetBtn">Reset</button>
    </div>
    <div class="ctrl-row">
      <span style="font-size:0.8rem;color:var(--muted);">Storefront:</span>
      <div class="pills" id="storePills"></div>
    </div>
  </div>

  <div id="gridView" class="grid-wrap"></div>

  <div id="tableView" class="table-wrap hidden">
    <table>
      <thead>
        <tr>
          <th class="sortable" data-sort="title">Title</th>
          <th>Store(s)</th>
          <th>Genres</th>
          <th>Themes</th>
          <th class="sortable" data-sort="compat">Deck / ProtonDB</th>
          <th class="sortable" data-sort="critic">Critic Score</th>
          <th class="sortable" data-sort="user">User Score</th>
          <th class="sortable" data-sort="status">My Status</th>
        </tr>
      </thead>
      <tbody id="tableBody"></tbody>
    </table>
  </div>
</div>
<div id="toast" class="toast" role="status" aria-live="polite"></div>

<div id="gistModal" class="modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="gistModalTitle">
  <div class="modal-card">
    <div class="modal-head">
      <h2 id="gistModalTitle">Secret GitHub Gist Backup</h2>
      <button type="button" class="btn" id="gistCloseBtn" style="padding:4px 9px;">✕</button>
    </div>
    <div class="modal-status" id="gistModalStatus">
      <span id="gistStatusText">Not connected</span>
      <a id="gistOpenLink" class="hidden" href="#" target="_blank" rel="noopener">Open Gist ↗</a>
    </div>
    <div class="field">
      <label for="gistTokenInput">GitHub Personal Access Token (<code>gist</code> scope)</label>
      <input type="password" id="gistTokenInput" placeholder="ghp_... or github_pat_..." autocomplete="off" />
      <div class="field-hint">Stored only in this browser&apos;s localStorage (never embedded in <code>games.html</code> or committed to git). <a href="https://github.com/settings/tokens/new?scopes=gist&amp;description=Game+Library+Aggregator+Gist+Sync" target="_blank" rel="noopener">Create gist-only token ↗</a></div>
    </div>
    <div class="field">
      <label for="gistIdInput">Secret Gist ID</label>
      <input type="text" id="gistIdInput" placeholder="Leave blank to auto-create a new Secret Gist" autocomplete="off" />
      <div class="field-hint">Your <code>played_status.json</code> lives privately in this Secret Gist while your repository stays public.</div>
    </div>
    <label class="check-row">
      <input type="checkbox" id="gistAutoSyncCheck" checked />
      <span>Auto-sync to Secret Gist whenever I rate or unmark a game</span>
    </label>
    <div class="modal-actions">
      <button type="button" class="btn danger hidden" id="gistDisconnectBtn">Disconnect</button>
      <button type="button" class="btn" id="gistPullBtn">Pull Only</button>
      <button type="button" class="btn primary" id="gistSaveSyncBtn">Save &amp; Sync Now</button>
    </div>
  </div>
</div>

<script>
const GAMES = {payload_json};
const GAME_BY_ID = new Map(GAMES.map(g => [g.id, g]));
const DEFAULT_GIST_ID = {default_gist_id_json};

const STATUS_STORAGE_KEY = "gla_played_status_v1";
const GIST_CONFIG_KEY = "gla_gist_config_v1";
const GIST_FILENAME = "played_status.json";
const VALID_RATINGS = new Set(["liked", "mixed", "not_liked"]);
const RATING_META = {{
  liked: {{ label: "Liked", icon: "👍" }},
  mixed: {{ label: "Mixed", icon: "😐" }},
  not_liked: {{ label: "Not Liked", icon: "👎" }},
}};
const STATUS_RANK = {{ liked: 4, mixed: 3, not_liked: 2, played: 1 }};

function normTitle(t) {{
  return String(t || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
}}

let removedStatus = {{}};

function loadUserStatus() {{
  const map = {{}};
  const rem = {{}};
  let stored = null;
  try {{
    const raw = localStorage.getItem(STATUS_STORAGE_KEY);
    if (raw) {{
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && parsed.removed && typeof parsed.removed === "object") {{
        for (const [k, ts] of Object.entries(parsed.removed)) {{
          if (Number(ts) > 0) rem[k] = Number(ts);
        }}
      }}
      stored = (parsed && typeof parsed === "object" && parsed.games && typeof parsed.games === "object")
        ? parsed.games
        : parsed;
    }}
  }} catch (_err) {{
    stored = null;
  }}

  const storedByTitle = new Map();
  if (stored && typeof stored === "object") {{
    for (const [k, v] of Object.entries(stored)) {{
      if (!v || typeof v !== "object") continue;
      const rating = VALID_RATINGS.has(v.rating) ? v.rating : null;
      const played = Boolean(v.played) || rating !== null;
      const ts = Number(v.updatedAt) || 0;
      if (!played) {{
        if (ts > (rem[k] || 0)) rem[k] = ts || Date.now();
        continue;
      }}
      const clean = {{
        played: true,
        rating,
        title: String(v.title || ""),
        updatedAt: ts,
      }};
      map[k] = clean;
      const nt = normTitle(clean.title);
      if (nt && !storedByTitle.has(nt)) storedByTitle.set(nt, clean);
    }}
  }}

  // Reconcile embedded seed data (from played_status.json / Gist) & title fallback
  for (const g of GAMES) {{
    if (!map[g.id] && !rem[g.id]) {{
      const byTitle = storedByTitle.get(normTitle(g.title));
      if (byTitle) {{
        map[g.id] = {{ ...byTitle, title: g.title }};
      }}
    }}
    if (g.played) {{
      const seedTs = Number(g.statusUpdatedAt) || 0;
      const remTs = rem[g.id] || 0;
      const existing = map[g.id];
      if (remTs > seedTs) continue;
      if (!existing || (seedTs > 0 && seedTs > (existing.updatedAt || 0))) {{
        delete rem[g.id];
        map[g.id] = {{
          played: true,
          rating: VALID_RATINGS.has(g.myRating) ? g.myRating : null,
          title: g.title,
          updatedAt: seedTs || Date.now(),
        }};
      }}
    }}
  }}
  removedStatus = rem;
  return map;
}}

let userStatus = loadUserStatus();

function buildStatusPayload() {{
  const gamesOut = {{}};
  for (const [k, v] of Object.entries(userStatus)) {{
    if (!v || !v.played) continue;
    const g = GAME_BY_ID.get(k);
    gamesOut[k] = {{
      played: true,
      rating: VALID_RATINGS.has(v.rating) ? v.rating : null,
      title: v.title || (g ? g.title : ""),
      updatedAt: Number(v.updatedAt) || Date.now(),
    }};
  }}
  const remOut = {{}};
  for (const [k, ts] of Object.entries(removedStatus)) {{
    if (!gamesOut[k] && Number(ts) > 0) remOut[k] = Number(ts);
  }}
  const payload = {{ version: 1, exportedAt: new Date().toISOString(), games: gamesOut }};
  if (Object.keys(remOut).length) payload.removed = remOut;
  return payload;
}}

function saveUserStatus() {{
  const payload = buildStatusPayload();
  userStatus = payload.games;
  removedStatus = payload.removed || {{}};
  try {{
    localStorage.setItem(STATUS_STORAGE_KEY, JSON.stringify({{ version: 1, games: userStatus, removed: removedStatus }}));
  }} catch (_err) {{
    // Ignore storage quota or private-mode errors
  }}
}}

function getStatus(g) {{
  const s = userStatus[g.id];
  if (!s || !s.played) return {{ played: false, rating: null }};
  return {{ played: true, rating: VALID_RATINGS.has(s.rating) ? s.rating : null }};
}}

function statusRank(g) {{
  const st = getStatus(g);
  if (!st.played) return null;
  if (st.rating && STATUS_RANK[st.rating]) return STATUS_RANK[st.rating];
  return STATUS_RANK.played;
}}

let toastTimer = null;
function showToast(msg) {{
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}}

const state = {{
  view: "grid",
  search: "",
  store: "ALL",
  genre: "",
  theme: "",
  compat: "",
  criticFilter: "",
  playedFilter: "",
  sortBy: "critic",
  sortDir: "desc",
}};

function handleImgError(img) {{
  const fb = img.dataset.fallback;
  if (fb && img.src !== fb) {{
    img.dataset.fallback = "";
    img.src = fb;
    return;
  }}
  const parent = img.parentElement;
  if (!parent) return;
  img.remove();
  const ph = document.createElement("div");
  ph.className = img.dataset.placeholderClass || "cover-placeholder";
  ph.textContent = img.alt || "";
  parent.prepend(ph);
}}

const DECK_RANK = {{ Verified: 4, Playable: 3, Unknown: 2, Unsupported: 1 }};
const PDB_RANK = {{ Native: 6, Platinum: 5, Gold: 4, Silver: 3, Bronze: 2, Borked: 1 }};

function compatRank(g) {{
  const p = PDB_RANK[g.proton] || 0;
  const d = DECK_RANK[g.deck] || 0;
  if (!p && !d) return null;
  return d * 10 + p;
}}

function fmtCount(n) {{
  if (!n) return "";
  if (n >= 1000000) return (n / 1000000).toFixed(1) + "M";
  if (n >= 1000) return (n / 1000).toFixed(1) + "k";
  return String(n);
}}

function scoreClass(val) {{
  if (val === null || val === undefined) return "score-none";
  if (val >= 80) return "score-high";
  if (val >= 60) return "score-mid";
  return "score-low";
}}

function esc(s) {{
  return String(s).replace(/[&<>"']/g, c => ({{ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }}[c]));
}}

function populateFilters() {{
  const stores = new Set();
  const genres = new Set();
  const themes = new Set();
  for (const g of GAMES) {{
    g.stores.forEach(s => stores.add(s));
    g.genres.forEach(x => genres.add(x));
    g.themes.forEach(x => themes.add(x));
  }}

  const pillsEl = document.getElementById("storePills");
  ["ALL", ...Array.from(stores).sort()].forEach(st => {{
    const btn = document.createElement("button");
    btn.className = "pill" + (st === state.store ? " active" : "");
    btn.textContent = st === "ALL" ? "All Stores" : st;
    btn.dataset.store = st;
    btn.addEventListener("click", () => {{
      state.store = st;
      pillsEl.querySelectorAll(".pill").forEach(p => p.classList.toggle("active", p.dataset.store === st));
      render();
    }});
    pillsEl.appendChild(btn);
  }});

  const gSel = document.getElementById("genreSelect");
  Array.from(genres).sort().forEach(x => {{
    const opt = document.createElement("option");
    opt.value = x;
    opt.textContent = x;
    gSel.appendChild(opt);
  }});

  const tSel = document.getElementById("themeSelect");
  Array.from(themes).sort().forEach(x => {{
    const opt = document.createElement("option");
    opt.value = x;
    opt.textContent = x;
    tSel.appendChild(opt);
  }});
}}

let pendingPlayId = null;

function matchesFilters(g, q) {{
  if (state.store !== "ALL" && !g.stores.includes(state.store)) return false;
  if (state.genre && !g.genres.includes(state.genre)) return false;
  if (state.theme && !g.themes.includes(state.theme)) return false;
  if (state.criticFilter === "has" && g.critic === null) return false;
  if (state.criticFilter === "missing" && g.critic !== null) return false;

  if (state.playedFilter) {{
    const st = getStatus(g);
    if (state.playedFilter === "unplayed" && st.played) return false;
    if (state.playedFilter === "played" && !st.played) return false;
    if (state.playedFilter === "liked" && (!st.played || st.rating !== "liked")) return false;
    if (state.playedFilter === "mixed" && (!st.played || st.rating !== "mixed")) return false;
    if (state.playedFilter === "not_liked" && (!st.played || st.rating !== "not_liked")) return false;
  }}

  if (state.compat === "deck_verified" && g.deck !== "Verified") return false;
  if (state.compat === "deck_playable_plus" && !["Verified", "Playable"].includes(g.deck)) return false;
  if (state.compat === "pdb_plat_plus" && !["Native", "Platinum"].includes(g.proton)) return false;
  if (state.compat === "pdb_gold_plus" && !["Native", "Platinum", "Gold"].includes(g.proton)) return false;

  if (q) {{
    const hay = (g.title + " " + g.genres.join(" ") + " " + g.themes.join(" ")).toLowerCase();
    if (!hay.includes(q)) return false;
  }}
  return true;
}}

function getFiltered() {{
  const q = state.search.trim().toLowerCase();
  return GAMES.filter(g => matchesFilters(g, q));
}}

function sortGames(list) {{
  const dir = state.sortDir === "asc" ? 1 : -1;
  return list.slice().sort((a, b) => {{
    if (state.sortBy === "title") {{
      return a.title.localeCompare(b.title) * dir;
    }}
    let av = null, bv = null;
    if (state.sortBy === "critic") {{ av = a.critic; bv = b.critic; }}
    else if (state.sortBy === "user") {{ av = a.user; bv = b.user; }}
    else if (state.sortBy === "compat") {{ av = compatRank(a); bv = compatRank(b); }}
    else if (state.sortBy === "status") {{ av = statusRank(a); bv = statusRank(b); }}

    // Always keep missing values at the bottom regardless of sort direction
    if (av === null && bv === null) return a.title.localeCompare(b.title);
    if (av === null) return 1;
    if (bv === null) return -1;
    if (av !== bv) return (av - bv) * dir;
    // Tie-breaker by review count for user/critic
    if (state.sortBy === "user" && a.userCount !== b.userCount) {{
      return (a.userCount - b.userCount) * dir;
    }}
    if (state.sortBy === "critic" && a.criticCount !== b.criticCount) {{
      return (a.criticCount - b.criticCount) * dir;
    }}
    return a.title.localeCompare(b.title);
  }});
}}

function renderStats(filtered) {{
  const withCritic = filtered.filter(g => g.critic !== null).length;
  const withUser = filtered.filter(g => g.user !== null).length;
  const deckGood = filtered.filter(g => ["Verified", "Playable"].includes(g.deck)).length;
  const pdbGood = filtered.filter(g => ["Native", "Platinum", "Gold"].includes(g.proton)).length;
  let playedCount = 0, likedCount = 0, mixedCount = 0, notLikedCount = 0;
  for (const g of filtered) {{
    const st = getStatus(g);
    if (st.played) {{
      playedCount++;
      if (st.rating === "liked") likedCount++;
      else if (st.rating === "mixed") mixedCount++;
      else if (st.rating === "not_liked") notLikedCount++;
    }}
  }}
  const playedSub = playedCount > 0
    ? `Played (👍 ${{likedCount}} · 😐 ${{mixedCount}} · 👎 ${{notLikedCount}})`
    : "Played";
  document.getElementById("statsBar").innerHTML = `
    <div class="stat"><div class="num">${{filtered.length}} <span style="font-size:0.8rem;color:var(--muted);font-weight:400">/ ${{GAMES.length}}</span></div><div class="lbl">Games Shown</div></div>
    <div class="stat"><div class="num">${{playedCount}}</div><div class="lbl">${{playedSub}}</div></div>
    <div class="stat"><div class="num">${{withCritic}}</div><div class="lbl">With Critic Score</div></div>
    <div class="stat"><div class="num">${{withUser}}</div><div class="lbl">With User Score</div></div>
    <div class="stat"><div class="num">${{deckGood}}</div><div class="lbl">Deck Verified / Playable</div></div>
    <div class="stat"><div class="num">${{pdbGood}}</div><div class="lbl">ProtonDB Gold+</div></div>
  `;
}}

function renderStatusBadgeHtml(st) {{
  if (!st.played) return "";
  if (st.rating && RATING_META[st.rating]) {{
    const m = RATING_META[st.rating];
    return `<span class="badge status-badge status-${{st.rating}}">${{m.icon}} ${{m.label}}</span>`;
  }}
  return `<span class="badge status-badge status-played">✓ Played</span>`;
}}

function renderStatusControlsHtml(g, st) {{
  const idAttr = esc(g.id);
  const isPicking = !st.played && pendingPlayId === g.id;
  if (!st.played && !isPicking) {{
    return `<button type="button" class="played-btn" data-action="start-play" data-game-id="${{idAttr}}" aria-expanded="false">○ Mark Played</button>`;
  }}
  const topBtn = isPicking
    ? `<button type="button" class="played-btn picking" data-action="cancel-play" data-game-id="${{idAttr}}" title="Cancel">Pick opinion… ✕</button>`
    : `<button type="button" class="played-btn active" data-action="unmark-played" data-game-id="${{idAttr}}" aria-pressed="true" title="Click to mark as unplayed">✓ Played</button>`;
  const ratingBtns = ["liked", "mixed", "not_liked"].map(r => {{
    const m = RATING_META[r];
    const active = st.played && st.rating === r;
    return `<button type="button" class="rate-btn rate-${{r}}${{active ? " active" : ""}}" data-action="rate" data-rating="${{r}}" data-game-id="${{idAttr}}" aria-pressed="${{active ? "true" : "false"}}" title="Mark played &amp; rate as ${{m.label}}">${{m.icon}} ${{m.label}}</button>`;
  }}).join("");
  return `${{topBtn}}<div class="rating-group">${{ratingBtns}}</div>`;
}}

function findGameDomNode(gameId) {{
  const escId = CSS.escape ? CSS.escape(gameId) : gameId.replace(/["\\\\]/g, "\\\\$&");
  return state.view === "grid"
    ? document.querySelector(`#gridView .game-card[data-game-id="${{escId}}"]`)
    : document.querySelector(`#tableBody tr[data-game-id="${{escId}}"]`);
}}

function updateGameStatusInPlace(g, refreshStats = true) {{
  const st = getStatus(g);
  const node = findGameDomNode(g.id);
  if (node) {{
    if (state.view === "grid") {{
      node.classList.toggle("is-played", st.played);
      node.classList.remove("rating-liked", "rating-mixed", "rating-not_liked");
      if (st.played && st.rating) node.classList.add("rating-" + st.rating);
      const badgeSlot = node.querySelector("[data-status-badge-slot]");
      if (badgeSlot) badgeSlot.innerHTML = renderStatusBadgeHtml(st);
    }}
    const ctrlSlot = node.querySelector("[data-status-controls]");
    if (ctrlSlot) ctrlSlot.innerHTML = renderStatusControlsHtml(g, st);
  }}
  if (refreshStats) renderStats(getFiltered());
}}

function setPendingPlay(gameId) {{
  const prevId = pendingPlayId;
  pendingPlayId = gameId || null;
  if (prevId && prevId !== pendingPlayId) {{
    const prevGame = GAME_BY_ID.get(prevId);
    if (prevGame) updateGameStatusInPlace(prevGame, false);
  }}
  if (pendingPlayId) {{
    const g = GAME_BY_ID.get(pendingPlayId);
    if (g) updateGameStatusInPlace(g, false);
  }}
}}

function applyGameStatusChange(gameId, updater) {{
  const g = GAME_BY_ID.get(gameId);
  if (!g) return;
  if (pendingPlayId === gameId) pendingPlayId = null;
  const cur = getStatus(g);
  const next = updater(cur);
  const nowTs = Date.now();
  if (next.played) {{
    if (!VALID_RATINGS.has(next.rating)) return;
    delete removedStatus[g.id];
    userStatus[g.id] = {{
      played: true,
      rating: next.rating,
      title: g.title,
      updatedAt: nowTs,
    }};
  }} else {{
    delete userStatus[g.id];
    removedStatus[g.id] = nowTs;
  }}
  saveUserStatus();
  scheduleGistAutoSync();

  if (state.sortBy === "status") {{
    render();
    return;
  }}

  const q = state.search.trim().toLowerCase();
  if (matchesFilters(g, q)) {{
    updateGameStatusInPlace(g, true);
  }} else {{
    const node = findGameDomNode(g.id);
    if (node) node.remove();
    const remaining = getFiltered();
    if (!remaining.length) {{
      render();
    }} else {{
      renderStats(remaining);
    }}
    if (next.played && RATING_META[next.rating]) {{
      const m = RATING_META[next.rating];
      showToast(`${{m.icon}} Marked "${{g.title}}" as ${{m.label}}`);
    }} else {{
      showToast(`Marked "${{g.title}}" as Unplayed`);
    }}
  }}
}}

function render() {{
  const filtered = sortGames(getFiltered());
  renderStats(filtered);

  document.getElementById("sortSelect").value = state.sortBy;
  document.getElementById("sortDirBtn").textContent = state.sortDir === "asc" ? "↑ Asc" : "↓ Desc";
  document.getElementById("viewGridBtn").classList.toggle("active", state.view === "grid");
  document.getElementById("viewTableBtn").classList.toggle("active", state.view === "table");
  document.getElementById("gridView").classList.toggle("hidden", state.view !== "grid");
  document.getElementById("tableView").classList.toggle("hidden", state.view !== "table");

  document.querySelectorAll("thead th.sortable").forEach(th => {{
    const active = th.dataset.sort === state.sortBy;
    th.classList.toggle("sorted", active);
    const base = th.textContent.replace(/ [▲▼]$/, "");
    th.textContent = active ? base + (state.sortDir === "asc" ? " ▲" : " ▼") : base;
  }});

  if (state.view === "grid") {{
    renderGrid(filtered);
  }} else {{
    renderTable(filtered);
  }}
}}

function renderGrid(filtered) {{
  const grid = document.getElementById("gridView");
  if (!filtered.length) {{
    grid.innerHTML = '<div class="empty" style="grid-column:1/-1;">No games match the current filters.</div>';
    return;
  }}

  const cards = filtered.map(g => {{
    const mainUrl = g.steamUrl || g.igdbUrl;
    const coverImg = g.coverTall
      ? `<img src="${{esc(g.coverTall)}}" data-fallback="${{esc(g.coverFallback || "")}}" data-placeholder-class="cover-placeholder" alt="${{esc(g.title)}}" loading="lazy" decoding="async" onerror="handleImgError(this)" />`
      : `<div class="cover-placeholder">${{esc(g.title)}}</div>`;

    const storesHtml = g.stores.map(s => `<span class="badge store-${{esc(s)}}">${{esc(s)}}</span>`).join("");

    const criticOverlay = g.critic !== null
      ? `<div class="mini-score"><span class="lbl">${{esc(g.criticSource === "Metacritic" ? "Metacritic" : "Critic")}}</span><span class="score-pill ${{scoreClass(g.critic)}}">${{g.critic}}</span></div>`
      : `<div class="mini-score"><span class="lbl">Critic</span><span class="score-pill score-none" style="background:rgba(15,18,24,0.75);border:1px solid var(--border);">—</span></div>`;

    const userOverlay = g.user !== null
      ? `<div class="mini-score right"><span class="lbl">${{esc(g.userSource || "User")}}${{g.userCount ? " · " + fmtCount(g.userCount) : ""}}</span><span class="score-pill ${{scoreClass(g.user)}}">${{g.user}}%</span></div>`
      : `<div class="mini-score right"><span class="lbl">User</span><span class="score-pill score-none" style="background:rgba(15,18,24,0.75);border:1px solid var(--border);">—</span></div>`;

    const compatBadges = [];
    if (g.deck) compatBadges.push(`<span class="badge deck-${{esc(g.deck)}}">Deck: ${{esc(g.deck)}}</span>`);
    if (g.proton) compatBadges.push(`<span class="badge pdb-${{esc(g.proton)}}">PDB: ${{esc(g.proton)}}</span>`);

    const tags = [
      ...g.genres.slice(0, 3).map(x => `<span class="badge clickable" data-filter-genre="${{esc(x)}}">${{esc(x)}}</span>`),
      ...g.themes.slice(0, 2).map(x => `<span class="badge clickable" style="opacity:0.85;" data-filter-theme="${{esc(x)}}">${{esc(x)}}</span>`),
    ];

    const extLinks = [];
    if (g.steamUrl) extLinks.push(`<a href="${{esc(g.steamUrl)}}" target="_blank" rel="noopener">Steam</a>`);
    if (g.igdbUrl) extLinks.push(`<a href="${{esc(g.igdbUrl)}}" target="_blank" rel="noopener">IGDB</a>`);
    if (g.metacriticUrl) extLinks.push(`<a href="${{esc(g.metacriticUrl)}}" target="_blank" rel="noopener">MC</a>`);
    if (g.steamAppId) extLinks.push(`<a href="https://www.protondb.com/app/${{g.steamAppId}}" target="_blank" rel="noopener">PDB</a>`);

    const st = getStatus(g);
    const statusBadgeHtml = renderStatusBadgeHtml(st);
    const cardClasses = ["game-card"];
    if (st.played) {{
      cardClasses.push("is-played");
      if (st.rating) cardClasses.push("rating-" + st.rating);
    }}

    const coverTag = mainUrl
      ? `<a class="cover-box" href="${{esc(mainUrl)}}" target="_blank" rel="noopener">${{coverImg}}<div class="cover-overlay-top"><div class="badge-list">${{storesHtml}}</div><div data-status-badge-slot>${{statusBadgeHtml}}</div></div><div class="cover-overlay-bottom">${{criticOverlay}}${{userOverlay}}</div></a>`
      : `<div class="cover-box">${{coverImg}}<div class="cover-overlay-top"><div class="badge-list">${{storesHtml}}</div><div data-status-badge-slot>${{statusBadgeHtml}}</div></div><div class="cover-overlay-bottom">${{criticOverlay}}${{userOverlay}}</div></div>`;

    const titleHtml = mainUrl
      ? `<a href="${{esc(mainUrl)}}" target="_blank" rel="noopener" title="${{esc(g.title)}}">${{esc(g.title)}}</a>`
      : esc(g.title);

    return `<article class="${{cardClasses.join(" ")}}" data-game-id="${{esc(g.id)}}">
      ${{coverTag}}
      <div class="card-body">
        <div class="card-title">${{titleHtml}}</div>
        ${{compatBadges.length ? `<div class="badge-list">${{compatBadges.join("")}}</div>` : ""}}
        ${{tags.length ? `<div class="badge-list">${{tags.join("")}}</div>` : ""}}
        <div class="card-footer">
          ${{extLinks.length ? `<div class="card-links">${{extLinks.join("")}}</div>` : ""}}
          <div class="card-status" data-status-controls>${{renderStatusControlsHtml(g, st)}}</div>
        </div>
      </div>
    </article>`;
  }});

  grid.innerHTML = cards.join("");
}}

function renderTable(filtered) {{
  const tbody = document.getElementById("tableBody");
  if (!filtered.length) {{
    tbody.innerHTML = '<tr><td colspan="8" class="empty">No games match the current filters.</td></tr>';
    return;
  }}

  const rows = filtered.map(g => {{
    const mainUrl = g.steamUrl || g.igdbUrl;
    const titleHtml = mainUrl
      ? `<a href="${{esc(mainUrl)}}" target="_blank" rel="noopener">${{esc(g.title)}}</a>`
      : esc(g.title);

    const thumbHtml = g.coverWide
      ? `<div class="thumb-wrap"><img src="${{esc(g.coverWide)}}" data-fallback="${{esc(g.coverTall || "")}}" data-placeholder-class="thumb-fallback" alt="${{esc(g.title)}}" loading="lazy" decoding="async" onerror="handleImgError(this)" /></div>`
      : `<div class="thumb-wrap"><div class="thumb-fallback">${{esc(g.title)}}</div></div>`;

    const extLinks = [];
    if (g.steamUrl) extLinks.push(`<a href="${{esc(g.steamUrl)}}" target="_blank" rel="noopener">Steam</a>`);
    if (g.igdbUrl) extLinks.push(`<a href="${{esc(g.igdbUrl)}}" target="_blank" rel="noopener">IGDB</a>`);
    if (g.metacriticUrl) extLinks.push(`<a href="${{esc(g.metacriticUrl)}}" target="_blank" rel="noopener">MC</a>`);
    if (g.steamAppId) extLinks.push(`<a href="https://www.protondb.com/app/${{g.steamAppId}}" target="_blank" rel="noopener">PDB</a>`);

    const storesHtml = g.stores.map(s => `<span class="badge store-${{esc(s)}}">${{esc(s)}}</span>`).join("");
    const genresHtml = g.genres.length
      ? g.genres.map(x => `<span class="badge clickable" data-filter-genre="${{esc(x)}}">${{esc(x)}}</span>`).join("")
      : '<span class="score-none">—</span>';
    const themesHtml = g.themes.length
      ? g.themes.map(x => `<span class="badge clickable" data-filter-theme="${{esc(x)}}">${{esc(x)}}</span>`).join("")
      : '<span class="score-none">—</span>';

    const compatBadges = [];
    if (g.deck) compatBadges.push(`<span class="badge deck-${{esc(g.deck)}}" title="Steam Deck Compatibility">Deck: ${{esc(g.deck)}}</span>`);
    if (g.proton) compatBadges.push(`<span class="badge pdb-${{esc(g.proton)}}" title="ProtonDB Tier">PDB: ${{esc(g.proton)}}</span>`);
    const compatHtml = compatBadges.length ? `<div class="badge-list">${{compatBadges.join("")}}</div>` : '<span class="score-none">—</span>';

    const criticSub = g.criticSource === "Metacritic"
      ? "Metacritic"
      : (g.criticCount ? g.criticCount + " critics" : "IGDB");
    const criticHtml = g.critic !== null
      ? `<span class="score-pill ${{scoreClass(g.critic)}}">${{g.critic}}</span><span class="meta-sub">${{esc(criticSub)}}</span>`
      : '<span class="score-none">—</span>';

    const userHtml = g.user !== null
      ? `<span class="score-pill ${{scoreClass(g.user)}}">${{g.user}}%</span><span class="meta-sub">${{esc(g.userSource || "")}}${{g.userCount ? " · " + fmtCount(g.userCount) : ""}}</span>`
      : '<span class="score-none">—</span>';

    const st = getStatus(g);

    return `<tr data-game-id="${{esc(g.id)}}">
      <td><div class="title-cell">${{thumbHtml}}<div><div class="game-title">${{titleHtml}}</div><div class="links" style="margin-left:0;margin-top:3px;">${{extLinks.join("")}}</div></div></div></td>
      <td><div class="badge-list">${{storesHtml}}</div></td>
      <td><div class="badge-list">${{genresHtml}}</div></td>
      <td><div class="badge-list">${{themesHtml}}</div></td>
      <td>${{compatHtml}}</td>
      <td class="score-cell">${{criticHtml}}</td>
      <td class="score-cell">${{userHtml}}</td>
      <td><div class="table-status" data-status-controls>${{renderStatusControlsHtml(g, st)}}</div></td>
    </tr>`;
  }});

  tbody.innerHTML = rows.join("");
}}

function exportFilteredCsv() {{
  const rows = sortGames(getFiltered());
  const header = ["Title","Stores","Genres","Themes","Critic Score","Critic Source","Critic Reviews","User Score","User Source","User Reviews","Steam Deck","ProtonDB","Played","My Rating","Steam URL","IGDB URL"];
  const csvEsc = v => '"' + String(v ?? "").replace(/"/g, '""') + '"';
  const lines = [header.map(csvEsc).join(",")];
  for (const g of rows) {{
    const st = getStatus(g);
    const ratingLabel = (st.played && st.rating && RATING_META[st.rating]) ? RATING_META[st.rating].label : "";
    lines.push([
      g.title, g.stores.join("; "), g.genres.join("; "), g.themes.join("; "),
      g.critic ?? "", g.critic !== null ? (g.criticSource ?? "IGDB") : "", g.critic !== null && g.criticCount ? g.criticCount : "",
      g.user ?? "", g.userSource ?? "", g.user !== null ? g.userCount : "",
      g.deck ?? "", g.proton ?? "",
      st.played ? "Yes" : "No", ratingLabel,
      g.steamUrl ?? "", g.igdbUrl ?? ""
    ].map(csvEsc).join(","));
  }}
  const blob = new Blob([lines.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "games_filtered.csv";
  a.click();
}}

function exportStatusJson() {{
  const payloadObj = buildStatusPayload();
  const count = Object.keys(payloadObj.games).length;
  const payload = JSON.stringify(payloadObj, null, 2);
  const blob = new Blob([payload], {{ type: "application/json;charset=utf-8;" }});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "played_status.json";
  a.click();
  showToast(`Saved status for ${{count}} played game${{count === 1 ? "" : "s"}}`);
}}

// ---------------------------------------------------------------------------
// Secret GitHub Gist Cloud Sync
// ---------------------------------------------------------------------------
function loadGistConfig() {{
  let cfg = {{ token: "", gistId: DEFAULT_GIST_ID || "", autoSync: true, lastSyncedAt: 0 }};
  try {{
    const raw = localStorage.getItem(GIST_CONFIG_KEY);
    if (raw) {{
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object") {{
        cfg.token = String(parsed.token || "");
        cfg.gistId = String(parsed.gistId || DEFAULT_GIST_ID || "");
        cfg.autoSync = parsed.autoSync !== false;
        cfg.lastSyncedAt = Number(parsed.lastSyncedAt) || 0;
      }}
    }}
  }} catch (_err) {{}}
  return cfg;
}}

let gistConfig = loadGistConfig();
let gistSyncTimer = null;
let gistSyncBusy = false;

function saveGistConfig() {{
  try {{
    localStorage.setItem(GIST_CONFIG_KEY, JSON.stringify(gistConfig));
  }} catch (_err) {{}}
}}

function setGistUiState(mode, detailText) {{
  const dot = document.getElementById("gistSyncDot");
  const lbl = document.getElementById("gistSyncLabel");
  const stText = document.getElementById("gistStatusText");
  const openLink = document.getElementById("gistOpenLink");
  const discBtn = document.getElementById("gistDisconnectBtn");
  if (!dot || !lbl) return;

  dot.classList.remove("synced", "syncing", "error");
  if (mode === "synced") {{
    dot.classList.add("synced");
    lbl.textContent = "Gist Synced";
  }} else if (mode === "syncing") {{
    dot.classList.add("syncing");
    lbl.textContent = "Syncing…";
  }} else if (mode === "error") {{
    dot.classList.add("error");
    lbl.textContent = "Sync Error";
  }} else {{
    lbl.textContent = "Gist Sync";
  }}

  if (stText) {{
    if (detailText) {{
      stText.textContent = detailText;
    }} else if (gistConfig.token && gistConfig.gistId) {{
      const when = gistConfig.lastSyncedAt ? new Date(gistConfig.lastSyncedAt).toLocaleString() : "not yet";
      stText.textContent = `Connected · Last synced: ${{when}}`;
    }} else if (gistConfig.gistId) {{
      stText.textContent = "Enter your GitHub token to enable auto-backup";
    }} else {{
      stText.textContent = "Not connected";
    }}
  }}
  if (openLink) {{
    if (gistConfig.gistId) {{
      openLink.href = `https://gist.github.com/${{encodeURIComponent(gistConfig.gistId)}}`;
      openLink.classList.remove("hidden");
    }} else {{
      openLink.classList.add("hidden");
    }}
  }}
  if (discBtn) {{
    discBtn.classList.toggle("hidden", !gistConfig.token);
  }}
}}

function parseRemoteStatusText(text) {{
  const parsed = JSON.parse(String(text || "{{}}"));
  const entries = (parsed && typeof parsed === "object" && parsed.games && typeof parsed.games === "object")
    ? parsed.games
    : parsed;
  const gamesMap = {{}};
  const remMap = {{}};
  if (entries && typeof entries === "object") {{
    for (const [k, v] of Object.entries(entries)) {{
      if (!v || typeof v !== "object") continue;
      const rating = VALID_RATINGS.has(v.rating) ? v.rating : null;
      const played = Boolean(v.played) || rating !== null;
      if (!played) continue;
      gamesMap[k] = {{
        played: true,
        rating,
        title: String(v.title || ""),
        updatedAt: Number(v.updatedAt) || 0,
      }};
    }}
  }}
  if (parsed && typeof parsed === "object" && parsed.removed && typeof parsed.removed === "object") {{
    for (const [k, ts] of Object.entries(parsed.removed)) {{
      if (Number(ts) > 0) remMap[k] = Number(ts);
    }}
  }}
  return {{ games: gamesMap, removed: remMap }};
}}

function mergeRemoteIntoLocal(remoteGames, remoteRemoved) {{
  const byNormTitle = new Map(GAMES.map(g => [normTitle(g.title), g]));
  // Normalize remote keys to current library IDs when matched by title
  const normRemoteGames = {{}};
  for (const [k, v] of Object.entries(remoteGames)) {{
    let targetKey = GAME_BY_ID.has(k) ? k : null;
    if (!targetKey && v.title) {{
      const m = byNormTitle.get(normTitle(v.title));
      if (m) targetKey = m.id;
    }}
    normRemoteGames[targetKey || k] = v;
  }}

  const allKeys = new Set([
    ...Object.keys(userStatus),
    ...Object.keys(removedStatus),
    ...Object.keys(normRemoteGames),
    ...Object.keys(remoteRemoved),
  ]);

  let changedLocal = false;
  let needsPush = false;
  const nextGames = {{}};
  const nextRemoved = {{}};

  for (const k of allKeys) {{
    const lg = userStatus[k] && userStatus[k].played ? userStatus[k] : null;
    const rg = normRemoteGames[k] || null;
    const lRem = Number(removedStatus[k] || 0);
    const rRem = Number(remoteRemoved[k] || 0);
    const maxRem = Math.max(lRem, rRem);

    let best = null;
    if (lg && rg) {{
      best = (rg.updatedAt || 0) >= (lg.updatedAt || 0) ? rg : lg;
    }} else {{
      best = rg || lg;
    }}
    const bestTs = best ? (Number(best.updatedAt) || 0) : 0;

    if (best && bestTs >= maxRem) {{
      nextGames[k] = {{
        played: true,
        rating: VALID_RATINGS.has(best.rating) ? best.rating : null,
        title: (GAME_BY_ID.get(k)?.title) || best.title || "",
        updatedAt: bestTs || Date.now(),
      }};
      if (!lg || lg.rating !== nextGames[k].rating || (lg.updatedAt || 0) !== nextGames[k].updatedAt) {{
        changedLocal = true;
      }}
      if (!rg || rg.rating !== nextGames[k].rating || (rg.updatedAt || 0) !== nextGames[k].updatedAt) {{
        needsPush = true;
      }}
    }} else if (maxRem > 0) {{
      nextRemoved[k] = maxRem;
      if (lg || lRem !== maxRem) changedLocal = true;
      if (rg || rRem !== maxRem) needsPush = true;
    }}
  }}

  userStatus = nextGames;
  removedStatus = nextRemoved;
  saveUserStatus();
  return {{ changedLocal, needsPush }};
}}

async function gistFetchJson(url, options = {{}}) {{
  const headers = {{
    "Authorization": `Bearer ${{gistConfig.token}}`,
    "Accept": "application/vnd.github+json",
    ...(options.headers || {{}}),
  }};
  const resp = await fetch(url, {{ ...options, headers }});
  if (!resp.ok) {{
    const body = await resp.text().catch(() => "");
    throw new Error(`GitHub HTTP ${{resp.status}}${{body ? ": " + body.slice(0, 120) : ""}}`);
  }}
  return resp.json();
}}

async function pushToGist({{ silent = false }} = {{}}) {{
  if (!gistConfig.token) return false;
  gistSyncBusy = true;
  setGistUiState("syncing", "Saving to Secret Gist…");
  try {{
    const payload = buildStatusPayload();
    const content = JSON.stringify(payload, null, 2) + "\\n";
    let res;
    if (gistConfig.gistId) {{
      res = await gistFetchJson(`https://api.github.com/gists/${{encodeURIComponent(gistConfig.gistId)}}`, {{
        method: "PATCH",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ files: {{ [GIST_FILENAME]: {{ content }} }} }}),
      }});
    }} else {{
      res = await gistFetchJson("https://api.github.com/gists", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{
          description: "Game Library Aggregator — Played Games & Ratings Backup",
          public: false,
          files: {{ [GIST_FILENAME]: {{ content }} }},
        }}),
      }});
      if (res && res.id) {{
        gistConfig.gistId = res.id;
        const idInp = document.getElementById("gistIdInput");
        if (idInp) idInp.value = res.id;
      }}
    }}
    gistConfig.lastSyncedAt = Date.now();
    saveGistConfig();
    const n = Object.keys(payload.games).length;
    setGistUiState("synced", `Synced ${{n}} played games · ${{new Date(gistConfig.lastSyncedAt).toLocaleTimeString()}}`);
    if (!silent) showToast(`☁ Backed up ${{n}} played games to Secret Gist`);
    return true;
  }} catch (err) {{
    setGistUiState("error", `Sync failed: ${{err.message}}`);
    if (!silent) showToast(`Gist sync error: ${{err.message}}`);
    return false;
  }} finally {{
    gistSyncBusy = false;
  }}
}}

async function syncWithGist({{ pullOnly = false, silent = false }} = {{}}) {{
  if (!gistConfig.token) return;
  if (gistSyncBusy) return;
  gistSyncBusy = true;
  setGistUiState("syncing", "Checking Secret Gist…");
  try {{
    let needsPush = !gistConfig.gistId;
    let changedLocal = false;
    if (gistConfig.gistId) {{
      const gist = await gistFetchJson(`https://api.github.com/gists/${{encodeURIComponent(gistConfig.gistId)}}`);
      const fileObj = gist && gist.files && gist.files[GIST_FILENAME];
      if (fileObj) {{
        let content = fileObj.content;
        if (fileObj.truncated && fileObj.raw_url) {{
          const rawResp = await fetch(fileObj.raw_url);
          content = await rawResp.text();
        }}
        const remote = parseRemoteStatusText(content);
        const res = mergeRemoteIntoLocal(remote.games, remote.removed);
        changedLocal = res.changedLocal;
        needsPush = res.needsPush;
      }} else {{
        needsPush = true;
      }}
    }}
    if (changedLocal) render();
    gistSyncBusy = false;

    if (!pullOnly && needsPush) {{
      await pushToGist({{ silent }});
    }} else {{
      gistConfig.lastSyncedAt = Date.now();
      saveGistConfig();
      const n = Object.keys(userStatus).length;
      setGistUiState("synced", `Up to date (${{n}} played games) · ${{new Date(gistConfig.lastSyncedAt).toLocaleTimeString()}}`);
      if (!silent) showToast(changedLocal ? `☁ Synced ${{n}} played games from Secret Gist` : "☁ Already up to date with Secret Gist");
    }}
  }} catch (err) {{
    gistSyncBusy = false;
    setGistUiState("error", `Sync failed: ${{err.message}}`);
    if (!silent) showToast(`Gist sync error: ${{err.message}}`);
  }}
}}

function scheduleGistAutoSync() {{
  if (!gistConfig.token || !gistConfig.autoSync) return;
  setGistUiState("syncing", "Pending auto-backup…");
  clearTimeout(gistSyncTimer);
  gistSyncTimer = setTimeout(() => {{
    pushToGist({{ silent: true }});
  }}, 1200);
}}

function openGistModal() {{
  document.getElementById("gistTokenInput").value = gistConfig.token || "";
  document.getElementById("gistIdInput").value = gistConfig.gistId || DEFAULT_GIST_ID || "";
  document.getElementById("gistAutoSyncCheck").checked = gistConfig.autoSync !== false;
  setGistUiState(gistConfig.token && gistConfig.gistId ? "synced" : "idle");
  document.getElementById("gistModal").classList.remove("hidden");
}}

function closeGistModal() {{
  document.getElementById("gistModal").classList.add("hidden");
}}

function importStatusJson(file) {{
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {{
    try {{
      const parsed = JSON.parse(String(reader.result || "{{}}"));
      const entries = (parsed && typeof parsed === "object" && parsed.games && typeof parsed.games === "object")
        ? parsed.games
        : parsed;
      if (!entries || typeof entries !== "object") throw new Error("Invalid format");

      const byNormTitle = new Map(GAMES.map(g => [normTitle(g.title), g]));
      let imported = 0;
      for (const [key, val] of Object.entries(entries)) {{
        if (!val || typeof val !== "object") continue;
        const rating = VALID_RATINGS.has(val.rating) ? val.rating : null;
        const played = Boolean(val.played) || rating !== null;
        if (!played) continue;

        let targetId = GAME_BY_ID.has(key) ? key : null;
        if (!targetId && val.title) {{
          const match = byNormTitle.get(normTitle(val.title));
          if (match) targetId = match.id;
        }}
        const finalKey = targetId || key;
        delete removedStatus[finalKey];
        userStatus[finalKey] = {{
          played: true,
          rating,
          title: (GAME_BY_ID.get(finalKey)?.title) || String(val.title || ""),
          updatedAt: Number(val.updatedAt) || Date.now(),
        }};
        imported++;
      }}
      saveUserStatus();
      scheduleGistAutoSync();
      render();
      showToast(`Imported status for ${{imported}} game${{imported === 1 ? "" : "s"}}`);
    }} catch (_err) {{
      showToast("Could not import status JSON (invalid file)");
    }}
  }};
  reader.readAsText(file);
}}

populateFilters();
render();
setGistUiState(gistConfig.token && gistConfig.gistId ? "synced" : "idle");
if (gistConfig.token && gistConfig.gistId) {{
  syncWithGist({{ silent: true }});
}}

document.getElementById("viewGridBtn").addEventListener("click", () => {{ state.view = "grid"; render(); }});
document.getElementById("viewTableBtn").addEventListener("click", () => {{ state.view = "table"; render(); }});
document.getElementById("sortSelect").addEventListener("change", e => {{
  state.sortBy = e.target.value;
  state.sortDir = state.sortBy === "title" ? "asc" : "desc";
  render();
}});
document.getElementById("sortDirBtn").addEventListener("click", () => {{
  state.sortDir = state.sortDir === "desc" ? "asc" : "desc";
  render();
}});
document.getElementById("searchInput").addEventListener("input", e => {{ state.search = e.target.value; render(); }});
document.getElementById("playedFilter").addEventListener("change", e => {{ state.playedFilter = e.target.value; render(); }});
document.getElementById("genreSelect").addEventListener("change", e => {{ state.genre = e.target.value; render(); }});
document.getElementById("themeSelect").addEventListener("change", e => {{ state.theme = e.target.value; render(); }});
document.getElementById("compatSelect").addEventListener("change", e => {{ state.compat = e.target.value; render(); }});
document.getElementById("criticFilter").addEventListener("change", e => {{ state.criticFilter = e.target.value; render(); }});
document.getElementById("exportCsvBtn").addEventListener("click", exportFilteredCsv);
document.getElementById("gistSyncBtn").addEventListener("click", openGistModal);
document.getElementById("gistCloseBtn").addEventListener("click", closeGistModal);
document.getElementById("gistModal").addEventListener("click", e => {{
  if (e.target === e.currentTarget) closeGistModal();
}});
document.getElementById("gistSaveSyncBtn").addEventListener("click", () => {{
  const tok = document.getElementById("gistTokenInput").value.trim();
  const gid = document.getElementById("gistIdInput").value.trim();
  const auto = document.getElementById("gistAutoSyncCheck").checked;
  if (!tok) {{
    showToast("Please paste a GitHub token with 'gist' scope");
    return;
  }}
  gistConfig.token = tok;
  gistConfig.gistId = gid;
  gistConfig.autoSync = auto;
  saveGistConfig();
  syncWithGist({{ pullOnly: false, silent: false }});
}});
document.getElementById("gistPullBtn").addEventListener("click", () => {{
  const tok = document.getElementById("gistTokenInput").value.trim();
  const gid = document.getElementById("gistIdInput").value.trim();
  if (!tok || !gid) {{
    showToast("Enter both your GitHub token and Secret Gist ID to pull");
    return;
  }}
  gistConfig.token = tok;
  gistConfig.gistId = gid;
  gistConfig.autoSync = document.getElementById("gistAutoSyncCheck").checked;
  saveGistConfig();
  syncWithGist({{ pullOnly: true, silent: false }});
}});
document.getElementById("gistDisconnectBtn").addEventListener("click", () => {{
  gistConfig.token = "";
  gistConfig.lastSyncedAt = 0;
  saveGistConfig();
  document.getElementById("gistTokenInput").value = "";
  setGistUiState("idle", "Disconnected (local ratings kept)");
  showToast("Disconnected GitHub Gist sync");
}});
document.getElementById("exportStatusBtn").addEventListener("click", exportStatusJson);
document.getElementById("importStatusBtn").addEventListener("click", () => {{
  const inp = document.getElementById("importStatusInput");
  inp.value = "";
  inp.click();
}});
document.getElementById("importStatusInput").addEventListener("change", e => {{
  importStatusJson(e.target.files && e.target.files[0]);
}});
document.getElementById("resetBtn").addEventListener("click", () => {{
  state.search = ""; state.store = "ALL"; state.genre = ""; state.theme = ""; state.compat = ""; state.criticFilter = ""; state.playedFilter = "";
  document.getElementById("searchInput").value = "";
  document.getElementById("playedFilter").value = "";
  document.getElementById("genreSelect").value = "";
  document.getElementById("themeSelect").value = "";
  document.getElementById("compatSelect").value = "";
  document.getElementById("criticFilter").value = "";
  document.querySelectorAll("#storePills .pill").forEach(p => p.classList.toggle("active", p.dataset.store === "ALL"));
  render();
}});

document.querySelectorAll("thead th.sortable").forEach(th => {{
  th.addEventListener("click", () => {{
    const key = th.dataset.sort;
    if (state.sortBy === key) {{
      state.sortDir = state.sortDir === "desc" ? "asc" : "desc";
    }} else {{
      state.sortBy = key;
      state.sortDir = key === "title" ? "asc" : "desc";
    }}
    render();
  }});
}});

function handleInteractiveClick(e) {{
  const startBtn = e.target.closest("[data-action='start-play']");
  if (startBtn) {{
    e.preventDefault();
    setPendingPlay(startBtn.dataset.gameId);
    return;
  }}
  const cancelBtn = e.target.closest("[data-action='cancel-play']");
  if (cancelBtn) {{
    e.preventDefault();
    setPendingPlay(null);
    return;
  }}
  const unmarkBtn = e.target.closest("[data-action='unmark-played']");
  if (unmarkBtn) {{
    e.preventDefault();
    applyGameStatusChange(unmarkBtn.dataset.gameId, () => ({{ played: false, rating: null }}));
    return;
  }}
  const rateBtn = e.target.closest("[data-action='rate']");
  if (rateBtn) {{
    e.preventDefault();
    const gameId = rateBtn.dataset.gameId;
    const rating = rateBtn.dataset.rating;
    applyGameStatusChange(gameId, () => ({{ played: true, rating }}));
    return;
  }}
  const gBadge = e.target.closest("[data-filter-genre]");
  if (gBadge) {{
    state.genre = gBadge.dataset.filterGenre;
    document.getElementById("genreSelect").value = state.genre;
    render();
    return;
  }}
  const tBadge = e.target.closest("[data-filter-theme]");
  if (tBadge) {{
    state.theme = tBadge.dataset.filterTheme;
    document.getElementById("themeSelect").value = state.theme;
    render();
  }}
}}
document.getElementById("tableBody").addEventListener("click", handleInteractiveClick);
document.getElementById("gridView").addEventListener("click", handleInteractiveClick);
document.addEventListener("keydown", e => {{
  if (e.key === "Escape") {{
    const modal = document.getElementById("gistModal");
    if (modal && !modal.classList.contains("hidden")) {{
      closeGistModal();
      return;
    }}
    if (pendingPlayId) setPendingPlay(null);
  }}
}});
</script>
</body>
</html>
"""
    out_path.write_text(html_doc, encoding="utf-8")


# ---------------------------------------------------------------------------
# Main CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Aggregate Steam & Heroic libraries with IGDB, Steam Reviews, Deck & ProtonDB metadata."
    )
    p.add_argument("--env", type=pathlib.Path, default=SCRIPT_DIR / ".env", help="Path to .env config file")
    p.add_argument("--output-dir", type=pathlib.Path, default=SCRIPT_DIR / "output", help="Directory for games.html and games.csv")
    p.add_argument("--cache", type=pathlib.Path, default=SCRIPT_DIR / "cache.db", help="Path to SQLite metadata cache")
    p.add_argument("--status-file", type=pathlib.Path, default=SCRIPT_DIR / "played_status.json", help="Optional JSON file with played/rating status")
    p.add_argument("--gist-id", type=str, default="", help="Secret GitHub Gist ID for played/rating backup (overrides GITHUB_GIST_ID)")
    p.add_argument("--no-gist", action="store_true", help="Skip syncing played/rating status with GitHub Gist")
    p.add_argument("--push-gist", action="store_true", help="Push merged played/rating status to Secret GitHub Gist")
    p.add_argument("--steam-local", action="store_true", help="Read installed Steam games locally instead of Steam Web API")
    p.add_argument("--skip-steam", action="store_true", help="Skip Steam library")
    p.add_argument("--skip-heroic", action="store_true", help="Skip Heroic library")
    p.add_argument("--no-compat", action="store_true", help="Skip Steam Deck & ProtonDB lookups")
    p.add_argument("--refresh", action="store_true", help="Force re-fetching cached metadata")
    p.add_argument("--limit", type=int, default=0, help="Limit total games processed (useful for quick testing)")
    p.add_argument("--dry-run", action="store_true", help="Discover and deduplicate libraries without calling external APIs")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    dotenv = load_dotenv(args.env)

    print("1. Discovering libraries...")
    all_games: list[GameEntry] = []

    if not args.skip_heroic:
        heroic_dir = find_heroic_dir(get_cfg("HEROIC_CONFIG_DIR", dotenv))
        if heroic_dir:
            print(f"  Using Heroic config: {heroic_dir}")
            all_games.extend(load_heroic_games(heroic_dir))
        else:
            print("  [warn] Heroic config directory not found.", file=sys.stderr)

    if not args.skip_steam:
        steam_dir = find_steam_dir(get_cfg("STEAM_DIR", dotenv))
        steam_api_key = get_cfg("STEAM_API_KEY", dotenv)
        steam_id = get_cfg("STEAM_ID", dotenv) or detect_steam_id(steam_dir)

        if not args.steam_local and steam_api_key and steam_id:
            print(f"  Using Steam Web API (SteamID64: {steam_id})")
            try:
                all_games.extend(load_steam_games_api(steam_api_key, steam_id))
            except Exception as exc:
                print(f"  [warn] Steam Web API failed ({exc}); falling back to local Steam cache.", file=sys.stderr)
                if steam_dir:
                    owned = load_steam_games_local_owned(steam_dir)
                    all_games.extend(owned if owned else load_steam_games_local(steam_dir))
        else:
            if steam_dir:
                owned: list[GameEntry] = []
                if not args.steam_local:
                    try:
                        owned = load_steam_games_local_owned(steam_dir)
                    except Exception as exc:
                        print(f"  [warn] Local packageinfo/appinfo parse failed ({exc}); using installed games.", file=sys.stderr)
                all_games.extend(owned if owned else load_steam_games_local(steam_dir))
            else:
                print("  [warn] Steam directory not found.", file=sys.stderr)

    games = deduplicate_games(all_games)
    print(f"Total unique games after initial deduplication: {len(games)}")

    if args.limit > 0:
        games = games[: args.limit]
        print(f"Limiting to first {len(games)} games (--limit {args.limit}).")

    if not games:
        print("No games found. Exiting.")
        return 1

    if args.dry_run:
        print("\nDry run sample (first 15 games):")
        for g in games[:15]:
            stores = ", ".join(sorted(g.stores))
            sid = f" [Steam:{g.steam_appid}]" if g.steam_appid else ""
            print(f"  - {g.title} ({stores}){sid}")
        return 0

    cache = MetadataCache(args.cache)
    try:
        igdb_id = get_cfg("IGDB_CLIENT_ID", dotenv)
        igdb_secret = get_cfg("IGDB_CLIENT_SECRET", dotenv)

        print("\n2. Enriching metadata...")
        if igdb_id and igdb_secret:
            igdb = IGDBClient(igdb_id, igdb_secret)
            enrich_igdb(games, igdb, cache, refresh=args.refresh)
            before = len(games)
            games = deduplicate_after_enrichment(games)
            if len(games) < before:
                print(f"  Merged {before - len(games)} cross-store duplicates matched via IGDB.")
        else:
            print(
                "  [warn] IGDB_CLIENT_ID / IGDB_CLIENT_SECRET not set in .env — skipping IGDB\n"
                "         (Critic Scores, Genres, Themes, and Heroic->Steam matching need IGDB keys).\n"
                "         See README.md for 2-minute free Twitch/IGDB setup."
            )

        enrich_steam_and_compat(
            games,
            cache,
            refresh=args.refresh,
            include_compat=not args.no_compat,
        )
        enrich_steam_metacritic(games, cache, refresh=args.refresh)
    finally:
        cache.close()

    status_map, removed_map = load_user_status(args.status_file)
    gist_token = get_cfg("GITHUB_GIST_TOKEN", dotenv)
    gist_id = args.gist_id or get_cfg("GITHUB_GIST_ID", dotenv)

    if not args.no_gist and gist_token and (gist_id or args.push_gist):
        remote_games: dict[str, dict[str, Any]] = {}
        remote_removed: dict[str, int] = {}
        if gist_id:
            try:
                remote_games, remote_removed = fetch_gist_status(gist_token, gist_id)
                print(f"\nFetched {len(remote_games)} played games from Secret GitHub Gist ({gist_id[:8]}...).")
            except Exception as exc:
                print(f"\n[warn] Could not fetch Secret GitHub Gist: {exc}", file=sys.stderr)
        merged_games, merged_removed = merge_status_maps(status_map, removed_map, remote_games, remote_removed)
        if merged_games != status_map or merged_removed != removed_map:
            save_user_status_file(args.status_file, merged_games, merged_removed)
            print(f"  Updated local backup {args.status_file} ({len(merged_games)} played games).")
        if args.push_gist or (gist_id and (merged_games != remote_games or merged_removed != remote_removed)):
            try:
                gist_id = push_gist_status(gist_token, gist_id, merged_games, merged_removed)
                print(f"  Synced {len(merged_games)} played games to Secret GitHub Gist ({gist_id[:8]}...).")
            except Exception as exc:
                print(f"  [warn] Could not push to Secret GitHub Gist: {exc}", file=sys.stderr)
        status_map, removed_map = merged_games, merged_removed

    if status_map:
        matched = apply_user_status(games, status_map)
        print(f"Applied played/rating status for {matched} games.")

    print("\n3. Writing outputs...")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    html_path = args.output_dir / "games.html"
    csv_path = args.output_dir / "games.csv"
    write_html(games, html_path, gist_id=gist_id)
    write_csv(games, csv_path)

    print(f"\nDone! Generated:")
    print(f"  HTML dashboard: {html_path}")
    print(f"  CSV export:     {csv_path}")
    print(f"  Metadata cache: {args.cache}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
