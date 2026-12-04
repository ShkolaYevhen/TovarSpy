import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from config import infer_cod_category

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cache_entries (
    cache_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    query TEXT NOT NULL,
    countries_json TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    total_count INTEGER NOT NULL,
    winners_count INTEGER NOT NULL,
    reports_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watchlist (
    product_key TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    target_market TEXT NOT NULL,
    opportunity_score REAL NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tg_channels (
    handle TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS yml_feeds (
    url TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_count INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cod_sites (
    domain TEXT PRIMARY KEY,
    root_domain TEXT NOT NULL DEFAULT '',
    tld TEXT NOT NULL DEFAULT '',
    landing_url TEXT NOT NULL DEFAULT '',
    ad_count INTEGER NOT NULL DEFAULT 0,
    max_active_days INTEGER NOT NULL DEFAULT 0,
    sample_ad_url TEXT NOT NULL DEFAULT '',
    sample_ad_title TEXT NOT NULL DEFAULT '',
    fb_pixel TEXT NOT NULL DEFAULT '',
    source_query TEXT NOT NULL DEFAULT '',
    is_cod_lander INTEGER NOT NULL DEFAULT 0,
    cod_score INTEGER NOT NULL DEFAULT 0,
    cod_signals TEXT NOT NULL DEFAULT '[]',
    title TEXT NOT NULL DEFAULT '',
    price REAL,
    currency TEXT NOT NULL DEFAULT '',
    image_url TEXT NOT NULL DEFAULT '',
    probe_status TEXT NOT NULL DEFAULT 'unprobed',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    est_spend_14d_usd REAL NOT NULL DEFAULT 0.0,
    est_spend_total_usd REAL NOT NULL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_cod_sites_rank
    ON cod_sites (root_domain, cod_score DESC, ad_count DESC);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    landing TEXT NOT NULL,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    bundle TEXT NOT NULL DEFAULT '',
    utm_json TEXT NOT NULL DEFAULT '{}',
    crm_status TEXT NOT NULL DEFAULT 'skipped',
    crm_order_id TEXT NOT NULL DEFAULT '',
    crm_error TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_created_at
    ON orders (created_at DESC, id DESC);
"""

_ORDERS_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("utm_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("crm_status", "TEXT NOT NULL DEFAULT 'skipped'"),
    ("crm_order_id", "TEXT NOT NULL DEFAULT ''"),
    ("crm_error", "TEXT NOT NULL DEFAULT ''"),
)


@contextmanager
def _connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | Path) -> None:
    """Create SQLite tables if they do not exist and migrate missing order columns."""
    with _connect(db_path) as conn:
        conn.executescript(_SCHEMA_SQL)
        existing_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        for col_name, col_def in _ORDERS_EXTRA_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {col_name} {col_def}")


def normalize_tg_handle(raw: str) -> str:
    """Normalize @handle or t.me/s/handle URL to bare Telegram channel handle."""
    cleaned = raw.strip()
    cleaned = re.sub(r"^https?://(www\.)?t\.me/(s/)?", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^t\.me/(s/)?", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.lstrip("@").split("?")[0].strip("/")
    if "/" in cleaned:
        cleaned = cleaned.split("/")[0]
    if not cleaned:
        raise ValueError("Telegram channel handle cannot be empty")
    return cleaned.lower()


def get_cache(db_path: str | Path, key: str, ttl_seconds: int = 21600) -> Any | None:
    """Fetch cached JSON payload if present and within TTL."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT payload_json, updated_at FROM cache_entries WHERE cache_key = ?",
            (key,),
        ).fetchone()
    if row is None:
        return None
    if (time.time() - float(row["updated_at"])) > ttl_seconds:
        return None
    return json.loads(row["payload_json"])


def set_cache(db_path: str | Path, key: str, value: Any) -> None:
    """Upsert JSON-serializable payload into SQLite cache."""
    init_db(db_path)
    payload = json.dumps(value, ensure_ascii=False)
    now_ts = time.time()
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO cache_entries (cache_key, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (key, payload, now_ts),
        )


def save_scan(
    db_path: str | Path,
    query: str,
    countries: list[str],
    sources: list[str],
    total_count: int,
    winners_count: int,
    reports: list[dict[str, Any]],
) -> int:
    """Persist a completed scan run and return its row ID."""
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO scan_history (
                created_at, query, countries_json, sources_json,
                total_count, winners_count, reports_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso,
                query,
                json.dumps(countries),
                json.dumps(sources),
                int(total_count),
                int(winners_count),
                json.dumps(reports, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid)


def list_scans(db_path: str | Path, limit: int = 20) -> list[dict[str, Any]]:
    """Return recent scan history metadata ordered newest first."""
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, query, countries_json, sources_json, total_count, winners_count
            FROM scan_history
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "created_at": r["created_at"],
            "query": r["query"],
            "countries": json.loads(r["countries_json"]),
            "sources": json.loads(r["sources_json"]),
            "total_count": int(r["total_count"]),
            "winners_count": int(r["winners_count"]),
        }
        for r in rows
    ]


def get_scan(db_path: str | Path, scan_id: int) -> Optional[dict[str, Any]]:
    """Return full persisted scan record including reports payload."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM scan_history WHERE id = ?",
            (scan_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "query": row["query"],
        "countries": json.loads(row["countries_json"]),
        "sources": json.loads(row["sources_json"]),
        "total_count": int(row["total_count"]),
        "winners_count": int(row["winners_count"]),
        "reports": json.loads(row["reports_json"]),
    }


def upsert_watchlist(
    db_path: str | Path,
    product_key: str,
    title: str,
    target_market: str,
    opportunity_score: float,
    report: dict[str, Any],
) -> None:
    """Insert or update a product in the user's watchlist."""
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO watchlist (
                product_key, title, target_market, opportunity_score, report_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(product_key) DO UPDATE SET
                title = excluded.title,
                target_market = excluded.target_market,
                opportunity_score = excluded.opportunity_score,
                report_json = excluded.report_json
            """,
            (
                product_key,
                title,
                target_market,
                float(opportunity_score),
                json.dumps(report, ensure_ascii=False),
                now_iso,
            ),
        )


def list_watchlist(db_path: str | Path) -> list[dict[str, Any]]:
    """List saved watchlist products sorted by opportunity score descending."""
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM watchlist ORDER BY opportunity_score DESC, created_at DESC"
        ).fetchall()
    return [
        {
            "product_key": r["product_key"],
            "title": r["title"],
            "target_market": r["target_market"],
            "opportunity_score": float(r["opportunity_score"]),
            "report": json.loads(r["report_json"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def remove_watchlist(db_path: str | Path, product_key: str) -> bool:
    """Delete a product from the watchlist, returning True if removed."""
    init_db(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute("DELETE FROM watchlist WHERE product_key = ?", (product_key,))
        return cur.rowcount > 0


def seed_default_channels(db_path: str | Path, handles: list[str]) -> None:
    """Seed default Telegram drop channels once without overwriting user edits."""
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        count_row = conn.execute("SELECT COUNT(*) AS cnt FROM tg_channels").fetchone()
        if count_row and int(count_row["cnt"]) > 0:
            return
        for raw in handles:
            try:
                norm = normalize_tg_handle(raw)
            except ValueError:
                continue
            conn.execute(
                """
                INSERT OR IGNORE INTO tg_channels (handle, label, enabled, added_at)
                VALUES (?, ?, 1, ?)
                """,
                (norm, norm, now_iso),
            )


def list_tg_channels(db_path: str | Path, enabled_only: bool = False) -> list[dict[str, Any]]:
    """List configured Ukrainian Telegram drop channels."""
    init_db(db_path)
    sql = "SELECT * FROM tg_channels"
    if enabled_only:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY handle ASC"
    with _connect(db_path) as conn:
        rows = conn.execute(sql).fetchall()
    return [
        {
            "handle": r["handle"],
            "label": r["label"],
            "enabled": bool(r["enabled"]),
            "added_at": r["added_at"],
        }
        for r in rows
    ]


def upsert_tg_channel(
    db_path: str | Path,
    handle: str,
    label: str = "",
    enabled: bool = True,
) -> dict[str, Any]:
    """Add or update a Telegram drop channel."""
    init_db(db_path)
    norm = normalize_tg_handle(handle)
    clean_label = label.strip() or norm
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO tg_channels (handle, label, enabled, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(handle) DO UPDATE SET
                label = excluded.label,
                enabled = excluded.enabled
            """,
            (norm, clean_label, 1 if enabled else 0, now_iso),
        )
    return {
        "handle": norm,
        "label": clean_label,
        "enabled": bool(enabled),
        "added_at": now_iso,
    }


def delete_tg_channel(db_path: str | Path, handle: str) -> bool:
    """Remove a Telegram channel by handle or URL."""
    init_db(db_path)
    norm = normalize_tg_handle(handle)
    with _connect(db_path) as conn:
        cur = conn.execute("DELETE FROM tg_channels WHERE handle = ?", (norm,))
        return cur.rowcount > 0


def list_yml_feeds(db_path: str | Path, enabled_only: bool = False) -> list[dict[str, Any]]:
    """List configured Ukrainian YML/XML dropship & wholesale feeds."""
    init_db(db_path)
    sql = "SELECT * FROM yml_feeds"
    if enabled_only:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY added_at DESC, url ASC"
    with _connect(db_path) as conn:
        rows = conn.execute(sql).fetchall()
    return [
        {
            "url": r["url"],
            "label": r["label"],
            "enabled": bool(r["enabled"]),
            "last_count": int(r["last_count"]),
            "added_at": r["added_at"],
        }
        for r in rows
    ]


def upsert_yml_feed(
    db_path: str | Path,
    url: str,
    label: str = "",
    enabled: bool = True,
    last_count: Optional[int] = None,
) -> dict[str, Any]:
    """Add or update a YML/XML wholesale feed URL."""
    clean_url = (url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        raise ValueError("YML feed URL must start with http:// or https://")
    init_db(db_path)
    clean_label = label.strip() or clean_url.split("/")[2]
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        existing = conn.execute("SELECT last_count FROM yml_feeds WHERE url = ?", (clean_url,)).fetchone()
        cnt = int(last_count) if last_count is not None else (int(existing["last_count"]) if existing else 0)
        conn.execute(
            """
            INSERT INTO yml_feeds (url, label, enabled, last_count, added_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                label = excluded.label,
                enabled = excluded.enabled,
                last_count = excluded.last_count
            """,
            (clean_url, clean_label, 1 if enabled else 0, cnt, now_iso),
        )
    return {
        "url": clean_url,
        "label": clean_label,
        "enabled": bool(enabled),
        "last_count": cnt,
        "added_at": now_iso,
    }


def delete_yml_feed(db_path: str | Path, url: str) -> bool:
    """Delete a YML/XML wholesale feed by URL."""
    init_db(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute("DELETE FROM yml_feeds WHERE url = ?", ((url or "").strip(),))
        return cur.rowcount > 0


_DEFAULT_DB_PATH = "output/tovarspy.db"


def _row_to_cod_site(row: sqlite3.Row) -> dict[str, Any]:
    raw_signals = row["cod_signals"] or "[]"
    try:
        signals = json.loads(raw_signals) if isinstance(raw_signals, str) else list(raw_signals)
    except ValueError:
        signals = []
    title = row["title"] or ""
    sample_ad_title = row["sample_ad_title"] or ""
    source_query = row["source_query"] or ""
    domain = row["domain"] or ""
    landing_url = row["landing_url"] or ""
    return {
        "domain": domain,
        "root_domain": row["root_domain"],
        "tld": row["tld"],
        "landing_url": landing_url,
        "ad_count": int(row["ad_count"] or 0),
        "max_active_days": int(row["max_active_days"] or 0),
        "sample_ad_url": row["sample_ad_url"],
        "sample_ad_title": sample_ad_title,
        "fb_pixel": row["fb_pixel"],
        "source_query": source_query,
        "category": infer_cod_category(title, sample_ad_title, source_query, domain, landing_url),
        "is_cod_lander": bool(row["is_cod_lander"]),
        "cod_score": int(row["cod_score"] or 0),
        "cod_signals": signals,
        "title": title,
        "price": row["price"],
        "currency": row["currency"],
        "image_url": row["image_url"],
        "probe_status": row["probe_status"],
        "first_seen_at": row["first_seen_at"],
        "last_seen_at": row["last_seen_at"],
        "est_spend_14d_usd": float(row["est_spend_14d_usd"] or 0.0),
        "est_spend_total_usd": float(row["est_spend_total_usd"] or 0.0),
    }


def upsert_cod_site(site: dict[str, Any], db_path: Optional[str | Path] = None) -> dict[str, Any]:
    """Insert or merge a discovered COD dropship landing page into the persistent SQLite catalog."""
    target_db = db_path or _DEFAULT_DB_PATH
    domain = str(site.get("domain") or "").strip().lower()
    if not domain:
        raise ValueError("cod_sites entry requires non-empty 'domain'")
    init_db(target_db)
    now_iso = datetime.now(timezone.utc).isoformat()

    raw_sig = site.get("cod_signals")
    if isinstance(raw_sig, list):
        sig_list = [str(s) for s in raw_sig if str(s).strip()]
    elif isinstance(raw_sig, str) and raw_sig.strip():
        try:
            sig_list = json.loads(raw_sig)
        except ValueError:
            sig_list = [raw_sig.strip()]
    else:
        sig_list = []

    with _connect(target_db) as conn:
        existing = conn.execute("SELECT * FROM cod_sites WHERE domain = ?", (domain,)).fetchone()
        if existing is not None:
            old = _row_to_cod_site(existing)
            first_seen = old["first_seen_at"]
            root_domain = str(site.get("root_domain") or "").strip() or old["root_domain"]
            tld = str(site.get("tld") or "").strip() or old["tld"]
            landing_url = str(site.get("landing_url") or "").strip() or old["landing_url"]
            ad_count = max(old["ad_count"], int(site.get("ad_count") or 0))
            max_active_days = max(old["max_active_days"], int(site.get("max_active_days") or 0))
            sample_ad_url = str(site.get("sample_ad_url") or "").strip() or old["sample_ad_url"]
            sample_ad_title = str(site.get("sample_ad_title") or "").strip() or old["sample_ad_title"]
            fb_pixel = str(site.get("fb_pixel") or "").strip() or old["fb_pixel"]
            source_query = str(site.get("source_query") or "").strip() or old["source_query"]
            new_probe = str(site.get("probe_status") or "").strip()
            if new_probe and new_probe != "unprobed":
                probe_status = new_probe
                is_cod = bool(site.get("is_cod_lander"))
                cod_score = int(site.get("cod_score") or 0) if is_cod else old["cod_score"]
                merged_signals = sig_list or old["cod_signals"]
            else:
                probe_status = old["probe_status"]
                is_cod = old["is_cod_lander"] or bool(site.get("is_cod_lander"))
                cod_score = max(old["cod_score"], int(site.get("cod_score") or 0))
                merged_signals = sig_list or old["cod_signals"]
            title = str(site.get("title") or "").strip() or old["title"]
            price = site.get("price") if site.get("price") is not None else old["price"]
            currency = str(site.get("currency") or "").strip() or old["currency"]
            image_url = str(site.get("image_url") or "").strip() or old["image_url"]
            spend_14d = max(old["est_spend_14d_usd"], float(site.get("est_spend_14d_usd") or 0.0))
            spend_total = max(old["est_spend_total_usd"], float(site.get("est_spend_total_usd") or 0.0))
        else:
            first_seen = str(site.get("first_seen_at") or now_iso)
            root_domain = str(site.get("root_domain") or "").strip()
            tld = str(site.get("tld") or "").strip()
            landing_url = str(site.get("landing_url") or f"https://{domain}").strip()
            ad_count = max(0, int(site.get("ad_count") or 0))
            max_active_days = max(0, int(site.get("max_active_days") or 0))
            sample_ad_url = str(site.get("sample_ad_url") or "").strip()
            sample_ad_title = str(site.get("sample_ad_title") or "").strip()
            fb_pixel = str(site.get("fb_pixel") or "").strip()
            source_query = str(site.get("source_query") or "").strip()
            probe_status = str(site.get("probe_status") or "unprobed").strip() or "unprobed"
            is_cod = bool(site.get("is_cod_lander"))
            cod_score = int(site.get("cod_score") or 0)
            merged_signals = sig_list
            title = str(site.get("title") or "").strip()
            price = site.get("price")
            currency = str(site.get("currency") or "").strip()
            image_url = str(site.get("image_url") or "").strip()
            spend_14d = float(site.get("est_spend_14d_usd") or 0.0)
            spend_total = float(site.get("est_spend_total_usd") or 0.0)

        signals_json = json.dumps(merged_signals, ensure_ascii=False)
        conn.execute(
            """
            INSERT INTO cod_sites (
                domain, root_domain, tld, landing_url, ad_count, max_active_days,
                sample_ad_url, sample_ad_title, fb_pixel, source_query,
                is_cod_lander, cod_score, cod_signals, title, price, currency,
                image_url, probe_status, first_seen_at, last_seen_at,
                est_spend_14d_usd, est_spend_total_usd
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                root_domain = excluded.root_domain,
                tld = excluded.tld,
                landing_url = excluded.landing_url,
                ad_count = excluded.ad_count,
                max_active_days = excluded.max_active_days,
                sample_ad_url = excluded.sample_ad_url,
                sample_ad_title = excluded.sample_ad_title,
                fb_pixel = excluded.fb_pixel,
                source_query = excluded.source_query,
                is_cod_lander = excluded.is_cod_lander,
                cod_score = excluded.cod_score,
                cod_signals = excluded.cod_signals,
                title = excluded.title,
                price = excluded.price,
                currency = excluded.currency,
                image_url = excluded.image_url,
                probe_status = excluded.probe_status,
                last_seen_at = excluded.last_seen_at,
                est_spend_14d_usd = excluded.est_spend_14d_usd,
                est_spend_total_usd = excluded.est_spend_total_usd
            """,
            (
                domain, root_domain, tld, landing_url, ad_count, max_active_days,
                sample_ad_url, sample_ad_title, fb_pixel, source_query,
                1 if is_cod else 0, cod_score, signals_json, title, price, currency,
                image_url, probe_status, first_seen, now_iso, spend_14d, spend_total,
            ),
        )
        saved = conn.execute("SELECT * FROM cod_sites WHERE domain = ?", (domain,)).fetchone()
    return _row_to_cod_site(saved)


def _sort_cod_items(items: list[dict[str, Any]], sort_by: str) -> list[dict[str, Any]]:
    key_name = (sort_by or "cod_score").strip().lower()
    if key_name == "spend":
        return sorted(
            items,
            key=lambda r: (float(r.get("est_spend_14d_usd") or 0.0), int(r.get("ad_count") or 0), int(r.get("cod_score") or 0)),
            reverse=True,
        )
    if key_name == "days":
        return sorted(
            items,
            key=lambda r: (int(r.get("max_active_days") or 0), float(r.get("est_spend_14d_usd") or 0.0), int(r.get("cod_score") or 0)),
            reverse=True,
        )
    if key_name == "ads":
        return sorted(
            items,
            key=lambda r: (int(r.get("ad_count") or 0), float(r.get("est_spend_14d_usd") or 0.0), int(r.get("cod_score") or 0)),
            reverse=True,
        )
    if key_name == "price_asc":
        return sorted(
            items,
            key=lambda r: (
                0 if r.get("price") is not None and float(r["price"]) > 0 else 1,
                float(r["price"]) if r.get("price") is not None else float("inf"),
                -int(r.get("cod_score") or 0),
            ),
        )
    if key_name == "price_desc":
        return sorted(
            items,
            key=lambda r: (
                1 if r.get("price") is not None and float(r["price"]) > 0 else 0,
                float(r["price"]) if r.get("price") is not None else -1.0,
                int(r.get("cod_score") or 0),
            ),
            reverse=True,
        )
    if key_name == "recent":
        return sorted(
            items,
            key=lambda r: (str(r.get("last_seen_at") or ""), int(r.get("cod_score") or 0)),
            reverse=True,
        )
    return sorted(
        items,
        key=lambda r: (
            1 if r.get("is_cod_lander") else 0,
            int(r.get("cod_score") or 0),
            float(r.get("est_spend_14d_usd") or 0.0),
            int(r.get("ad_count") or 0),
            str(r.get("last_seen_at") or ""),
        ),
        reverse=True,
    )


def query_cod_catalog(
    db_path: Optional[str | Path] = None,
    *,
    search: str = "",
    category: str = "",
    tld: str = "",
    cod_only: bool = False,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    min_spend: Optional[float] = None,
    min_days: Optional[int] = None,
    min_ads: Optional[int] = None,
    min_cod_score: Optional[int] = None,
    sort_by: str = "cod_score",
    limit: int = 500,
    include_junk: bool = False,
) -> dict[str, Any]:
    """Query COD sites with full Unicode search, multi-facet filters, sorting, and category facets."""
    target_db = db_path or _DEFAULT_DB_PATH
    init_db(target_db)
    clauses: list[str] = []
    params: list[Any] = []
    if not include_junk:
        clauses.append("probe_status != 'filtered_junk'")
    if cod_only:
        clauses.append("is_cod_lander = 1")
    clean_tld = (tld or "").strip().lower()
    if clean_tld:
        if not clean_tld.startswith("."):
            clean_tld = f".{clean_tld}"
        clauses.append("LOWER(tld) = ?")
        params.append(clean_tld)
    if min_price is not None:
        clauses.append("price IS NOT NULL AND price >= ?")
        params.append(float(min_price))
    if max_price is not None:
        clauses.append("price IS NOT NULL AND price <= ?")
        params.append(float(max_price))
    if min_spend is not None and float(min_spend) > 0:
        clauses.append("est_spend_14d_usd >= ?")
        params.append(float(min_spend))
    if min_days is not None and int(min_days) > 0:
        clauses.append("max_active_days >= ?")
        params.append(int(min_days))
    if min_ads is not None and int(min_ads) > 0:
        clauses.append("ad_count >= ?")
        params.append(int(min_ads))
    if min_cod_score is not None and int(min_cod_score) > 0:
        clauses.append("cod_score >= ?")
        params.append(int(min_cod_score))

    sql = "SELECT * FROM cod_sites"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)

    with _connect(target_db) as conn:
        raw_rows = conn.execute(sql, tuple(params)).fetchall()

    decoded = [_row_to_cod_site(r) for r in raw_rows]
    clean_search = (search or "").strip().casefold()
    if clean_search:
        decoded = [
            r for r in decoded
            if clean_search in " ".join([
                str(r.get("domain") or ""),
                str(r.get("root_domain") or ""),
                str(r.get("title") or ""),
                str(r.get("sample_ad_title") or ""),
                str(r.get("source_query") or ""),
                str(r.get("fb_pixel") or ""),
                str(r.get("category") or ""),
            ]).casefold()
        ]

    cat_counts: dict[str, int] = {}
    for r in decoded:
        c = str(r.get("category") or "General COD")
        cat_counts[c] = cat_counts.get(c, 0) + 1
    categories = dict(sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0])))

    clean_cat = (category or "").strip().casefold()
    if clean_cat:
        decoded = [r for r in decoded if str(r.get("category") or "").strip().casefold() == clean_cat]

    sorted_rows = _sort_cod_items(decoded, sort_by)
    total_matching = len(sorted_rows)
    capped = sorted_rows[: max(1, int(limit))]
    return {
        "items": capped,
        "categories": categories,
        "total": total_matching,
    }


def list_cod_sites(
    db_path: Optional[str | Path] = None,
    search: str = "",
    tld: str = "",
    cod_only: bool = False,
    limit: int = 500,
    include_junk: bool = False,
    *,
    category: str = "",
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    min_spend: Optional[float] = None,
    min_days: Optional[int] = None,
    min_ads: Optional[int] = None,
    min_cod_score: Optional[int] = None,
    sort_by: str = "cod_score",
) -> list[dict[str, Any]]:
    """Query discovered COD websites from SQLite ordered by COD quality, spend & ad scale."""
    return query_cod_catalog(
        db_path,
        search=search,
        category=category,
        tld=tld,
        cod_only=cod_only,
        min_price=min_price,
        max_price=max_price,
        min_spend=min_spend,
        min_days=min_days,
        min_ads=min_ads,
        min_cod_score=min_cod_score,
        sort_by=sort_by,
        limit=limit,
        include_junk=include_junk,
    )["items"]


def get_cod_catalog_stats(db_path: Optional[str | Path] = None) -> dict[str, Any]:
    """Return aggregate statistics for the persistent COD lander catalog."""
    target_db = db_path or _DEFAULT_DB_PATH
    init_db(target_db)
    with _connect(target_db) as conn:
        agg = conn.execute(
            """
            SELECT
                COUNT(*) AS total_sites,
                SUM(CASE WHEN is_cod_lander = 1 THEN 1 ELSE 0 END) AS confirmed_cod_sites,
                COUNT(DISTINCT NULLIF(root_domain, '')) AS root_farms,
                COALESCE(SUM(ad_count), 0) AS total_ads_seen,
                COALESCE(SUM(est_spend_14d_usd), 0) AS total_est_spend_14d_usd,
                MAX(last_seen_at) AS last_seen_at
            FROM cod_sites
            WHERE probe_status != 'filtered_junk'
            """
        ).fetchone()
        tld_rows = conn.execute(
            "SELECT tld, COUNT(*) AS cnt FROM cod_sites WHERE tld != '' AND probe_status != 'filtered_junk' GROUP BY tld ORDER BY cnt DESC LIMIT 12"
        ).fetchall()
    return {
        "total_sites": int(agg["total_sites"] or 0),
        "confirmed_cod_sites": int(agg["confirmed_cod_sites"] or 0),
        "root_farms": int(agg["root_farms"] or 0),
        "total_ads_seen": int(agg["total_ads_seen"] or 0),
        "total_est_spend_14d_usd": round(float(agg["total_est_spend_14d_usd"] or 0.0), 2),
        "by_tld": {r["tld"]: int(r["cnt"]) for r in tld_rows},
        "last_seen_at": agg["last_seen_at"],
    }


def cleanup_cod_sites_junk(
    db_path: Optional[str | Path] = None,
    *,
    dry_run: bool = True,
    delete: bool = False,
) -> dict[str, Any]:
    """Scan cod_sites without API calls and mark or delete non-UA/Shopify/charity/Russian junk."""
    from tyver_client import classify_ua_cod_junk

    target_db = db_path or _DEFAULT_DB_PATH
    init_db(target_db)
    with _connect(target_db) as conn:
        raw_rows = conn.execute("SELECT * FROM cod_sites").fetchall()

    rows = [_row_to_cod_site(r) for r in raw_rows]
    by_reason: dict[str, int] = {}
    samples: list[dict[str, Any]] = []
    matched_domains: list[str] = []
    kept_count = 0

    for row in rows:
        status = str(row.get("probe_status") or "")
        if status == "filtered_junk":
            if delete:
                matched_domains.append(row["domain"])
                by_reason["already_filtered_junk"] = by_reason.get("already_filtered_junk", 0) + 1
                if len(samples) < 50:
                    samples.append({
                        "domain": row["domain"],
                        "landing_url": row.get("landing_url", ""),
                        "title": row.get("title") or row.get("sample_ad_title") or "",
                        "currency": row.get("currency", ""),
                        "probe_status": status,
                        "reason": "already_filtered_junk",
                    })
            continue

        reason = classify_ua_cod_junk(
            domain=row["domain"],
            sample_url=row.get("landing_url") or row.get("sample_ad_url") or "",
            title=row.get("title") or "",
            text=row.get("sample_ad_title") or "",
            currency=row.get("currency") or "",
            is_cod_lander=bool(row.get("is_cod_lander")),
            cod_signals=row.get("cod_signals") or [],
        )
        if reason is not None:
            matched_domains.append(row["domain"])
            by_reason[reason] = by_reason.get(reason, 0) + 1
            if len(samples) < 50:
                samples.append({
                    "domain": row["domain"],
                    "landing_url": row.get("landing_url", ""),
                    "title": row.get("title") or row.get("sample_ad_title") or "",
                    "currency": row.get("currency", ""),
                    "probe_status": status,
                    "reason": reason,
                })
        else:
            kept_count += 1

    if not dry_run and matched_domains:
        with _connect(target_db) as conn:
            for start in range(0, len(matched_domains), 400):
                chunk = matched_domains[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                if delete:
                    conn.execute(f"DELETE FROM cod_sites WHERE domain IN ({placeholders})", tuple(chunk))
                else:
                    conn.execute(
                        f"UPDATE cod_sites SET probe_status = 'filtered_junk', is_cod_lander = 0 WHERE domain IN ({placeholders})",
                        tuple(chunk),
                    )

    return {
        "scanned_total": len(rows),
        "junk_count": len(matched_domains),
        "kept_count": kept_count,
        "by_reason": by_reason,
        "samples": samples,
        "applied": not dry_run,
        "mode": "delete" if delete else "mark_filtered_junk",
        "stats": get_cod_catalog_stats(target_db),
    }


def save_order(
    db_path: str | Path | None = None,
    *,
    landing: str,
    name: str,
    phone: str,
    bundle: str = "",
    utm_json: str = "{}",
    ip: str = "",
    user_agent: str = "",
) -> dict[str, Any]:
    """Persist a landing page COD order lead and return the created row."""
    target_db = db_path or _DEFAULT_DB_PATH
    init_db(target_db)
    created_at = datetime.now(timezone.utc).isoformat()
    clean_landing = str(landing or "").strip()
    clean_name = str(name or "").strip()
    clean_phone = str(phone or "").strip()
    clean_bundle = str(bundle or "").strip()
    clean_utm = str(utm_json or "{}").strip() or "{}"
    clean_ip = str(ip or "").strip()[:120]
    clean_ua = str(user_agent or "").strip()[:300]
    with _connect(target_db) as conn:
        cursor = conn.execute(
            """
            INSERT INTO orders (landing, name, phone, bundle, utm_json, ip, user_agent, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (clean_landing, clean_name, clean_phone, clean_bundle, clean_utm, clean_ip, clean_ua, created_at),
        )
        order_id = int(cursor.lastrowid or 0)
    return {
        "id": order_id,
        "landing": clean_landing,
        "name": clean_name,
        "phone": clean_phone,
        "bundle": clean_bundle,
        "utm_json": clean_utm,
        "crm_status": "skipped",
        "crm_order_id": "",
        "crm_error": "",
        "ip": clean_ip,
        "user_agent": clean_ua,
        "created_at": created_at,
    }


def update_order_crm_status(
    db_path: str | Path | None = None,
    order_id: int = 0,
    crm_status: str = "skipped",
    crm_order_id: str = "",
    crm_error: str = "",
) -> None:
    """Update CRM sync status fields for an existing COD order."""
    if not order_id:
        return
    target_db = db_path or _DEFAULT_DB_PATH
    init_db(target_db)
    with _connect(target_db) as conn:
        conn.execute(
            """
            UPDATE orders
            SET crm_status = ?, crm_order_id = ?, crm_error = ?
            WHERE id = ?
            """,
            (
                str(crm_status or "skipped").strip()[:32],
                str(crm_order_id or "").strip()[:120],
                str(crm_error or "").strip()[:400],
                int(order_id),
            ),
        )


def list_orders(
    db_path: str | Path | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return recent landing page COD orders newest-first."""
    target_db = db_path or _DEFAULT_DB_PATH
    init_db(target_db)
    safe_limit = max(1, min(int(limit), 1000))
    with _connect(target_db) as conn:
        rows = conn.execute(
            """
            SELECT id, landing, name, phone, bundle, utm_json, crm_status, crm_order_id, crm_error, ip, user_agent, created_at
            FROM orders
            ORDER BY id DESC
            LIMIT ?
            """,
            (safe_limit,),
        ).fetchall()
    return [dict(r) for r in rows]
