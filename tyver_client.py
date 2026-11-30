import asyncio
from collections import deque
from datetime import date, timedelta
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse
import weakref

import httpx

from config import (
    COD_DISCOVERY_SIGNALS,
    COD_LINK_FOOTPRINTS,
    DROPSHIP_CTAS,
    DROPSHIP_DOMAIN_TLDS,
    EST_DAILY_SPEND_PER_CREATIVE_USD,
    MARKETPLACE_BLOCKLIST,
    MAX_AD_AGE_DAYS,
    MIN_DURATION_DAYS,
    MIN_EST_SPEND_USD,
    SEED_COD_FARMS,
)
from product_matcher import (
    _token_overlap_score,
    build_stage3_search_phrases,
    is_valid_core_phrase,
    normalize_product_tokens,
)

logger = logging.getLogger(__name__)

TYVER_BASE_URL = "https://api.tyver.io/public/v1"
_TYVER_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()
_TYVER_CALL_WINDOWS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, deque[float]] = weakref.WeakKeyDictionary()
_TYVER_WINDOW_MAX_CALLS = 4
_TYVER_WINDOW_SECONDS = 10.3

_JUNK_STORE_DOMAINS: tuple[str, ...] = (
    "amazon.",
    "instagram.com",
    "facebook.com",
    "fb.me",
    "t.me",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "google.",
    "play.google.com",
    "apps.apple.com",
    "wa.me",
    "viber.com",
) + MARKETPLACE_BLOCKLIST

_COLLECTION_URL_HINTS: tuple[str, ...] = (
    "/collections",
    "/catalog",
    "/category",
    "/categories",
    "/filter",
    "/course",
    "/courses",
    "/webinar",
    "/afisha",
    "/ticket",
    "/kvytky",
    "/blog",
    "/news",
    "/search",
    "/cart",
)

_BINARY_URL_EXTENSIONS: tuple[str, ...] = (
    ".webm", ".mp4", ".mov", ".pdf", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".zip",
)

_NON_ECOM_KEYWORDS: tuple[str, ...] = (
    "casino", "казино", "slots", "aviator", "betting", "букмекер", "фриспин", "фріспін",
    "бонус на депозит", "1win", "pin-up", "pinup", "parimatch", "favbet", "vbet",
    "cosmolot", "vulkan", "вулкан", "клініка", "стоматолог", "вебінар", "таро", "астролог",
    "з нуля за", "курс ", "курси ", "навчання", "інтенсив", "майстер-клас", "тренінг",
    "афіша", "afisha", "квитки", "концерт", "вакансія", "оренда", "кредит", "позика",
)

_BLOCKED_FOREIGN_TLDS: tuple[str, ...] = (
    ".ru", ".su", ".by", ".kz", ".rf", ".nl", ".de", ".pl", ".fr", ".uk", ".us", ".eu",
    ".ca", ".au", ".es", ".it", ".cz", ".ro", ".bg", ".tr", ".il", ".ae", ".in", ".br",
    ".mx", ".lat", ".fund", ".charity", ".ngo", ".org", ".edu", ".gov", ".academy",
    ".university", ".school", ".church",
)

_FOREIGN_CURRENCIES: frozenset[str] = frozenset({
    "USD", "EUR", "GBP", "PLN", "RUB", "BYN", "KZT", "CAD", "AUD", "ILS", "TRY",
    "AED", "CHF", "SEK", "NOK", "DKK", "CZK", "RON", "HUF", "BRL", "MXN",
})

_KNOWN_UA_LANDER_HOSTS: tuple[str, ...] = tuple(
    dict.fromkeys(
        list(SEED_COD_FARMS)
        + [
            "pokupon.site", "domely.com.ua", "zario.space", "goodstorre.shop",
            "scaletools.site", "fason-plus.store", "testishop.shop", "vigidno.fun",
            "top-kitchen.store", "acroshop.store", "forvix.shop", "obii.com.ua",
            "anabo.com.ua", "horoshop.ua", "prom.ua", "lpmotor", "weblium", "wepster",
        ]
    )
)

_CYRILLIC_RE = re.compile(r"[а-яА-ЯіІїЇєЄґҐ]")
_ALPHA_RE = re.compile(r"[a-zA-Zа-яА-ЯіІїЇєЄґҐ]")
_RU_GEO_RE = re.compile(
    r"(?:москв|санкт-петербург|росси[яиюе]|доставка\s+по\s+рф|почта\s+россии|сдэк|wildberries|ozon\.ru|яндекс|рубл|\bруб\.?\b|₽|(?:^|[^\w])рф(?:$|[^\w]))",
    re.IGNORECASE,
)
_CHARITY_SCAM_EDU_RE = re.compile(
    r"(?:\bgaza\b|\bpalestine\b|humanitarian|\bdonate\b|\bdonation\b|fundrais|\bcharity\b|sadaqah|\bzakat\b"
    r"|\bcsgo\b|mycsgonet|roulette|searchstax|\buniversity\b|\bacademy\b|ai\s+creator|creatorka|englishvoice"
    r"|weightwatchers|physchemplaybook|coupons4him|framer\.website|/campaigns/)",
    re.IGNORECASE,
)
_UA_COD_TEXT_HINT_RE = re.compile(
    r"(?:нова\s+пошт|наклад|оплата\s+при\s+отриман|наложен|\+380|\bгрн\b|\buah\b|₴|замовити\s+зі\s+знижк|швидке\s+замовлення)",
    re.IGNORECASE,
)


def _is_ua_domain(host: str) -> bool:
    clean = (host or "").strip().lower().split(":")[0].removeprefix("www.")
    return bool(clean and (clean.endswith(".ua") or clean == "ua"))


def _is_known_ua_host(host: str) -> bool:
    clean = (host or "").strip().lower().split(":")[0].removeprefix("www.")
    return any(clean == h or clean.endswith(f".{h}") for h in _KNOWN_UA_LANDER_HOSTS)


def classify_ua_cod_junk(
    domain: str,
    sample_url: str = "",
    title: str = "",
    text: str = "",
    currency: str = "",
    cms_or_platform: str = "",
    countries: Optional[list[str]] = None,
    is_cod_lander: Any = 0,
    cod_signals: Any = "",
) -> Optional[str]:
    """Conservatively classify non-UA/Shopify/charity/Russian junk rows; return reason or None to keep."""
    raw_url = (sample_url or "").strip()
    parsed = urlparse(raw_url if "://" in raw_url else (f"https://{domain}" if domain else ""))
    host = (domain or parsed.netloc or "").strip().lower().split(":")[0].removeprefix("www.")
    if "/" in host:
        host = host.split("/", 1)[0]
    if not host:
        return "missing_domain"

    is_ua_tld = _is_ua_domain(host)
    if "myshopify.com" in host or ".shopify.com" in host:
        return "blocked_shopify_host"
    if not is_ua_tld and any(host.endswith(t) for t in _BLOCKED_FOREIGN_TLDS):
        return "blocked_tld"

    url_low = raw_url.lower()
    curr = str(currency or "").strip().upper()
    signals_str = ", ".join(str(s) for s in cod_signals) if isinstance(cod_signals, (list, tuple)) else str(cod_signals or "")
    combined_copy = " ".join(part for part in (title, text) if part).strip()
    has_cyr = bool(_CYRILLIC_RE.search(combined_copy))
    has_ua_sig = bool(
        _UA_COD_TEXT_HINT_RE.search(f"{combined_copy} {url_low} {signals_str}")
        or "cod_" in signals_str.lower()
        or "ua_cod" in signals_str.lower()
    )

    if countries:
        norm_c = {str(c).strip().upper() for c in countries if str(c).strip()}
        if norm_c:
            if "UA" not in norm_c:
                return "geo_non_ua"
            if "RU" in norm_c or "BY" in norm_c:
                return "geo_ru_by"
            if len(norm_c) > 3 and not is_ua_tld and not has_cyr and not has_ua_sig and curr != "UAH":
                return "geo_global_spray"

    full_blob = f"{host} {url_low} {combined_copy}".strip()
    if _RU_GEO_RE.search(full_blob):
        return "ru_geo"
    if _CHARITY_SCAM_EDU_RE.search(full_blob):
        return "junk_charity_edu_saas"
    if "telegram" in str(title or "").lower() and not is_ua_tld and not bool(is_cod_lander):
        return "junk_telegram_only"

    if curr in _FOREIGN_CURRENCIES and not is_ua_tld and not bool(is_cod_lander):
        return "foreign_currency"

    cms_low = str(cms_or_platform or "").strip().lower()
    is_shopify_footprint = (
        "myshopify" in full_blob
        or cms_low == "shopify"
        or "/products/" in url_low
        or "/collections/" in url_low
    )
    if is_shopify_footprint and not is_ua_tld:
        if curr != "UAH" and not has_cyr and not has_ua_sig:
            return "foreign_shopify"

    if (
        len(_ALPHA_RE.findall(combined_copy)) >= 4
        and not is_ua_tld
        and not _is_known_ua_host(host)
        and curr != "UAH"
        and not bool(is_cod_lander)
        and not has_ua_sig
        and not has_cyr
    ):
        return "non_ua_latin_no_uah"

    return None


def _auth_headers(api_key: str) -> dict[str, str]:
    return {"X-Tyver-Authorization": api_key.strip()}


def _get_tyver_semaphore() -> Optional[asyncio.Semaphore]:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sem = _TYVER_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _TYVER_SEMAPHORES[loop] = sem
    return sem


async def _pace_live_tyver_request() -> None:
    """Enforce Tyver's empirical 4 requests / 10s sliding window cleanly to prevent HTTP 429 stalls."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    win = _TYVER_CALL_WINDOWS.get(loop)
    if win is None:
        win = deque()
        _TYVER_CALL_WINDOWS[loop] = win
    now = time.monotonic()
    while win and (now - win[0]) >= _TYVER_WINDOW_SECONDS:
        win.popleft()
    if len(win) >= _TYVER_WINDOW_MAX_CALLS:
        wait = _TYVER_WINDOW_SECONDS - (now - win[0])
        if wait > 0:
            await asyncio.sleep(wait)
        now = time.monotonic()
        while win and (now - win[0]) >= _TYVER_WINDOW_SECONDS:
            win.popleft()
    win.append(now)


async def _tyver_get(
    path: str,
    api_key: str,
    params: Optional[list[tuple[str, Any]]] = None,
    client: Optional[httpx.AsyncClient] = None,
    proxy: Optional[str] = None,
    max_retries: int = 3,
) -> tuple[int, Any, str]:
    """Perform a rate-limited authenticated GET against Tyver with HTTP 429 exponential backoff."""
    url = f"{TYVER_BASE_URL}{path}"
    headers = _auth_headers(api_key)
    sem = _get_tyver_semaphore()

    async def _attempt_once(http_client: httpx.AsyncClient) -> tuple[int, Any, str, Optional[float]]:
        if not isinstance(getattr(http_client, "_transport", None), httpx.MockTransport):
            await _pace_live_tyver_request()
        resp = await http_client.get(url, headers=headers, params=params)
        text_preview = ""
        try:
            payload = resp.json()
        except ValueError:
            payload = None
            text_preview = resp.text[:240]
        retry_after: Optional[float] = None
        if resp.status_code == 429:
            raw_ra = resp.headers.get("Retry-After")
            if raw_ra:
                try:
                    retry_after = max(0.5, min(8.0, float(raw_ra)))
                except ValueError:
                    retry_after = None
        return resp.status_code, payload, text_preview, retry_after

    async def _run_with_backoff(http_client: httpx.AsyncClient) -> tuple[int, Any, str]:
        backoffs = (1.5, 3.0, 6.0)
        for attempt in range(max_retries + 1):
            status_code, payload, text_preview, retry_after = await _attempt_once(http_client)
            if status_code != 429 or attempt >= max_retries:
                return status_code, payload, text_preview
            delay = retry_after if retry_after is not None else backoffs[min(attempt, len(backoffs) - 1)]
            logger.info("Tyver HTTP 429 on %s; retrying in %.1fs (attempt %d/%d)", path, delay, attempt + 1, max_retries)
            await asyncio.sleep(delay)
        return 429, None, "Rate limited"

    try:
        if sem is not None:
            async with sem:
                if client is not None:
                    return await _run_with_backoff(client)
                async with httpx.AsyncClient(timeout=20.0, proxy=proxy, follow_redirects=True) as owned:
                    return await _run_with_backoff(owned)
        if client is not None:
            return await _run_with_backoff(client)
        async with httpx.AsyncClient(timeout=20.0, proxy=proxy, follow_redirects=True) as owned:
            return await _run_with_backoff(owned)
    except httpx.HTTPError as exc:
        logger.warning("Tyver request to %s failed: %s", path, type(exc).__name__)
        return 0, None, str(exc)


async def fetch_tyver_quota(
    api_key: str,
    client: Optional[httpx.AsyncClient] = None,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Check free GET /info/me for tariff and remaining view credits."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        return {
            "ok": False,
            "configured": False,
            "status": "missing_key",
            "tariff": None,
            "remainder_views": 0,
            "error": "TYVER_API_KEY is not configured.",
        }

    status_code, payload, err_text = await _tyver_get("/info/me", clean_key, client=client, proxy=proxy)
    if status_code == 200 and isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        return {
            "ok": True,
            "configured": True,
            "status": "active",
            "tariff": data.get("tariff"),
            "remainder_views": int(data.get("remainder_views") or 0),
            "error": None,
        }

    detail = (payload or {}).get("detail") if isinstance(payload, dict) else err_text
    return {
        "ok": False,
        "configured": True,
        "status": f"http_{status_code}" if status_code else "network_error",
        "tariff": None,
        "remainder_views": 0,
        "error": str(detail or f"Tyver returned HTTP {status_code}"),
    }


async def fetch_tyver_ai_filters(
    api_key: str,
    client: Optional[httpx.AsyncClient] = None,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch valid iGaming AI filter options from free GET /catalog/ai-filters."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        return {"ok": False, "filters": {}, "error": "TYVER_API_KEY is not configured."}

    status_code, payload, err_text = await _tyver_get("/catalog/ai-filters", clean_key, client=client, proxy=proxy)
    if status_code == 200 and isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        return {"ok": True, "filters": data, "error": None}
    return {"ok": False, "filters": {}, "error": err_text or f"HTTP {status_code}"}


def _pick_media(media_list: Any) -> tuple[Optional[str], Optional[str], str]:
    """Extract (thumbnail_url, video_url, media_type) from a Tyver PublicCreativeSchema media list."""
    if not isinstance(media_list, list) or not media_list:
        return None, None, "UNKNOWN"

    first = media_list[0] if isinstance(media_list[0], dict) else {}
    ctype = str(first.get("content_type") or "").lower()
    is_video = "video" in ctype or bool(first.get("video_preview") or first.get("video_image_preview_url"))

    thumb = None
    video_url = first.get("url") if is_video else None
    for entry in media_list:
        if not isinstance(entry, dict):
            continue
        e_ctype = str(entry.get("content_type") or "").lower()
        e_is_video = "video" in e_ctype or bool(entry.get("video_preview") or entry.get("video_image_preview_url"))
        candidate_thumb = (
            entry.get("compressed_video_image_preview_url")
            or entry.get("video_image_preview_url")
            or entry.get("compressed_image_url")
            or (entry.get("url") if not e_is_video else None)
        )
        if not candidate_thumb and isinstance(entry.get("video_preview"), dict):
            candidate_thumb = entry["video_preview"].get("url")
        if candidate_thumb:
            thumb = str(candidate_thumb).strip()
            break
    return thumb, video_url, ("VIDEO" if is_video else "IMAGE")


def normalize_tyver_creative(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a single Tyver creative record into a consistent dictionary."""
    bodies = [str(b).strip() for b in (raw.get("bodies") or []) if str(b).strip()]
    link_titles = [str(t).strip() for t in (raw.get("link_titles") or []) if str(t).strip()]
    link_descriptions = [str(d).strip() for d in (raw.get("link_descriptions") or []) if str(d).strip()]
    title = link_titles[0] if link_titles else (bodies[0][:100] if bodies else str(raw.get("provider_page_name") or "Tyver Creative"))
    text = "\n".join(bodies) if bodies else (link_descriptions[0] if link_descriptions else "")

    thumb, video_url, inferred_media = _pick_media(raw.get("media"))
    target_url = str(raw.get("target_url") or "").strip()
    domain = str(raw.get("domain") or "").strip()
    if not target_url and domain and "." in domain and not domain.replace(".", "").isdigit():
        target_url = f"https://{domain}"

    return {
        "id": str(raw.get("provider_id") or raw.get("id") or ""),
        "page_name": str(raw.get("provider_page_name") or "Unknown Advertiser"),
        "title": title[:160],
        "text": text[:600],
        "cta": raw.get("cta"),
        "target_domain": domain or None,
        "landing_url": target_url,
        "image_url": thumb,
        "video_url": video_url,
        "thumbnail_url": thumb,
        "media_type": raw.get("media_type") or inferred_media,
        "countries": [str(c).upper() for c in (raw.get("countries") or [])],
        "activity_days": int(raw.get("activity_days_amount") or 0),
        "is_active": bool(raw.get("is_active", True)),
        "creation_time": raw.get("creation_time"),
        "first_active_date": raw.get("first_active_date"),
        "last_active_date": raw.get("last_active_date"),
        "ai_category": raw.get("ai_category") or ("GAMBLING" if "GAMBLING" in (raw.get("verticals") or []) else None),
        "ai_angle": raw.get("ai_angle"),
        "ai_gambling_game_type": raw.get("ai_gambling_game_type"),
        "verticals": raw.get("verticals") or [],
        "cms": raw.get("cms"),
        "impressions": raw.get("impressions"),
        "raw_source": "tyver",
    }


async def fetch_tyver_creatives(
    api_key: str,
    mode: str = "ecom_ua",
    query: str = "",
    countries: Optional[list[str]] = None,
    ai_category: Optional[str] = None,
    ai_angle: Optional[str] = None,
    ai_gambling_game_type: Optional[str] = None,
    activity_days_amount_gte: Optional[int] = None,
    activity_days_amount_lte: Optional[int] = None,
    creation_date_gte: Optional[str] = None,
    languages: Optional[list[str]] = None,
    cta: Optional[str | list[str]] = None,
    cms: Optional[str | list[str]] = None,
    in_link: Optional[str] = None,
    sort: str = "activity_days_amount",
    cursor: Optional[str] = None,
    page: int = 1,
    page_size: int = 24,
    client: Optional[httpx.AsyncClient] = None,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Query GET /creatives/ on Tyver.io for either iGaming or Ukraine e-com ads."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        return {
            "ok": False,
            "mode": mode,
            "total": 0,
            "cursor": None,
            "items": [],
            "error": "TYVER_API_KEY is not configured.",
        }

    norm_mode = (mode or "ecom_ua").strip().lower()
    params: list[tuple[str, Any]] = [("sort", sort or "activity_days_amount")]

    target_countries = [c.strip().upper() for c in (countries or []) if c and c.strip()]
    if norm_mode == "igaming":
        params.append(("ai_category", ai_category or "GAMBLING"))
        for c in target_countries:
            params.append(("countries", c))
        if ai_angle:
            params.append(("ai_angle", ai_angle))
        if ai_gambling_game_type:
            params.append(("ai_gambling_game_type", ai_gambling_game_type))
    else:
        # Note: Tyver returns 0 results if vertical=ECOMMERCE is passed; filter UA by countries + query/cta/cms.
        for c in (target_countries or ["UA"]):
            params.append(("countries", c))

    clean_q = (query or "").strip()
    if len(clean_q) >= 2:
        params.append(("search", clean_q))
    if activity_days_amount_gte is not None and activity_days_amount_gte >= 0:
        params.append(("activity_days_amount_gte", int(activity_days_amount_gte)))
    if activity_days_amount_lte is not None and activity_days_amount_lte >= 0:
        params.append(("activity_days_amount_lte", int(activity_days_amount_lte)))
    if creation_date_gte:
        params.append(("creation_date_gte", creation_date_gte.strip()))
    for lang in (languages or []):
        if lang and lang.strip():
            params.append(("languages", lang.strip().lower()))
    if isinstance(cta, list):
        for c_btn in cta:
            if c_btn and c_btn.strip():
                params.append(("cta", c_btn.strip()))
    elif cta:
        params.append(("cta", cta))
    if isinstance(cms, list):
        for cms_val in cms:
            if cms_val and cms_val.strip():
                params.append(("cms", cms_val.strip()))
    elif cms:
        params.append(("cms", cms))
    if in_link and in_link.strip():
        params.append(("in_link", in_link.strip()))
    if cursor:
        params.append(("cursor", cursor))

    status_code, payload, err_text = await _tyver_get(
        "/creatives/", clean_key, params=params, client=client, proxy=proxy
    )
    if status_code != 200 or payload is None:
        detail = payload.get("detail") if isinstance(payload, dict) else err_text
        return {
            "ok": False,
            "mode": norm_mode,
            "total": 0,
            "cursor": None,
            "items": [],
            "error": str(detail or f"Tyver HTTP {status_code}"),
        }

    data_block = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    raw_items: list[dict[str, Any]] = []
    next_cursor: Optional[str] = None
    total = 0

    if isinstance(data_block, list):
        raw_items = [x for x in data_block if isinstance(x, dict)]
        total = len(raw_items)
    elif isinstance(data_block, dict):
        candidates = data_block.get("items") or data_block.get("results") or []
        raw_items = [x for x in candidates if isinstance(x, dict)]
        next_cursor = data_block.get("cursor")
        total = int(data_block.get("total") or len(raw_items))

    # Apply client-side page slice only when caller requests smaller slice without cursor pagination
    normalized = [normalize_tyver_creative(item) for item in raw_items]
    if page_size > 0 and len(normalized) > page_size:
        start = max(0, (max(1, page) - 1) * page_size) if not cursor else 0
        sliced = normalized[start : start + page_size]
        normalized = sliced if sliced else normalized[:page_size]

    return {
        "ok": True,
        "mode": norm_mode,
        "total": total,
        "cursor": next_cursor,
        "items": normalized,
        "error": None,
    }


async def fetch_tyver_creatives_paginated(
    api_key: str,
    *,
    max_pages: int = 1,
    **kwargs: Any,
) -> dict[str, Any]:
    """Fetch 1..max_pages cursor pages from Tyver /creatives/, deduplicating creatives by ID."""
    pages_limit = max(1, int(max_pages))
    cursor = kwargs.pop("cursor", None)
    all_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    total = 0
    last_cursor: Optional[str] = None
    first_res: Optional[dict[str, Any]] = None

    for page_idx in range(pages_limit):
        res = await fetch_tyver_creatives(api_key=api_key, cursor=cursor, **kwargs)
        if first_res is None:
            first_res = res
        if not res.get("ok"):
            if page_idx == 0:
                return res
            break
        total = max(total, int(res.get("total") or 0))
        batch = res.get("items") or []
        for item in batch:
            cid = str(item.get("id") or "")
            if cid and cid in seen_ids:
                continue
            if cid:
                seen_ids.add(cid)
            all_items.append(item)
        next_cursor = res.get("cursor")
        last_cursor = next_cursor
        if not next_cursor or next_cursor == cursor or not batch:
            break
        cursor = next_cursor

    return {
        "ok": True,
        "mode": (first_res or {}).get("mode", kwargs.get("mode", "ecom_ua")),
        "total": total or len(all_items),
        "cursor": last_cursor,
        "items": all_items,
        "error": None,
    }


_UA_SLD_SUFFIXES: frozenset[str] = frozenset({
    "com.ua", "in.ua", "kyiv.ua", "kiev.ua", "net.ua", "org.ua",
    "co.ua", "pp.ua", "od.ua", "lviv.ua", "kh.ua", "dp.ua",
})


def extract_registrable_root_domain(url_or_host: str) -> str:
    """Return registrable root domain (e.g. domely.com.ua, zario.space, ikorkaa.website)."""
    raw = (url_or_host or "").strip()
    if not raw:
        return ""
    host = urlparse(raw).netloc if "://" in raw else raw.split("/")[0]
    host = host.lower().split(":")[0].removeprefix("www.").strip(".")
    if not host or "." not in host:
        return ""
    labels = [p for p in host.split(".") if p]
    if len(labels) < 2:
        return ""
    last_two = ".".join(labels[-2:])
    if last_two in _UA_SLD_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return last_two


async def fetch_crtsh_subdomains(
    root_domain: str,
    *,
    timeout: float = 12.0,
    client: Optional[httpx.AsyncClient] = None,
) -> list[str]:
    """Query crt.sh Certificate Transparency logs for non-wildcard subdomains on a root farm."""
    clean_root = extract_registrable_root_domain(root_domain)
    if not clean_root:
        return []
    url = f"https://crt.sh/?q=%25.{clean_root}&output=json"
    try:
        if client is not None:
            resp = await client.get(url, timeout=timeout)
        else:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as owned:
                resp = await owned.get(url)
        if resp.status_code != 200:
            return []
        payload = resp.json()
        if not isinstance(payload, list):
            return []
    except Exception as exc:
        logger.debug("crt.sh lookup failed for %s: %s", clean_root, type(exc).__name__)
        return []

    subdomains: set[str] = set()
    for row in payload:
        if not isinstance(row, dict):
            continue
        for line in str(row.get("name_value") or "").splitlines():
            cand = line.strip().lower().removeprefix("www.").strip(".")
            if not cand or "*" in cand or " " in cand:
                continue
            if cand != clean_root and cand.endswith(f".{clean_root}"):
                subdomains.add(cand)
    return sorted(subdomains)


def build_cod_expansion_specs(
    seed_urls_or_domains: Optional[list[str]] = None,
    *,
    ctas: Optional[list[str]] = None,
) -> list[tuple[str, Optional[list[str]], Optional[str]]]:
    """Generate prioritized Tyver (query, cta, in_link) specs across COD copy, TLDs, fbpixel & seed farms."""
    cta_list = ctas if ctas is not None else list(DROPSHIP_CTAS)
    specs: list[tuple[str, Optional[list[str]], Optional[str]]] = [
        ("", None, "fbpixel"),
        *[(sig, None, None) for sig in COD_DISCOVERY_SIGNALS],
        ("ціна", None, ".store"),
        ("", cta_list, ".shop"),
        ("", cta_list, ".space"),
        ("", cta_list, ".site"),
        ("", None, ".website"),
        ("", None, ".fun"),
    ]
    roots: list[str] = []
    seen_roots: set[str] = set()
    for entry in (seed_urls_or_domains or list(SEED_COD_FARMS)):
        root = extract_registrable_root_domain(entry)
        if root and root not in seen_roots:
            seen_roots.add(root)
            roots.append(root)
    for root in roots:
        specs.append(("", None, root))
    return specs


def _normalize_store_key(url: str) -> str:
    """Normalize landing URL to domain + clean path for creative deduplication."""
    parsed = urlparse((url or "").strip())
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/")
    return f"{host}{path}" if host else (url or "").strip().lower()


def _parse_iso_date(val: Any) -> Optional[date]:
    text = str(val or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def within_ad_age_window(
    creative: dict[str, Any],
    *,
    min_days: int = MIN_DURATION_DAYS,
    max_age_days: int = MAX_AD_AGE_DAYS,
    today: Optional[date] = None,
) -> bool:
    """Ensure ad has run at least `min_days` and is not older than `max_age_days`."""
    days = int(creative.get("activity_days") or 0)
    if days < min_days or days > max_age_days:
        return False
    ref_today = today or date.today()
    for date_key in ("creation_time", "first_active_date"):
        created = _parse_iso_date(creative.get(date_key))
        if created is not None and (ref_today - created).days > max_age_days:
            return False
    return True


def estimate_ad_spend_usd(
    cumulative_active_days: int,
    total_impressions: int = 0,
    daily_spend_usd: float = EST_DAILY_SPEND_PER_CREATIVE_USD,
) -> tuple[float, str]:
    """Estimate cumulative ad spend across active creatives from active days and EU impressions."""
    days_spend = round(max(0, int(cumulative_active_days)) * float(daily_spend_usd), 2)
    if total_impressions and int(total_impressions) > 0:
        impr_spend = round((int(total_impressions) / 1000.0) * 5.0, 2)
        return max(days_spend, impr_spend), "cumulative_days+impressions"
    return days_spend, "cumulative_days"


def is_dropship_url_pattern(url: str) -> bool:
    """Return True if URL resembles a UA single-product COD funnel (e.g. x.goodstorre.shop, y.domely.com.ua, /p/123)."""
    parsed = urlparse((url or "").strip())
    host = parsed.netloc.lower().split(":")[0].removeprefix("www.")
    if not host:
        return False
    path = (parsed.path or "").lower()
    if "/p/" in path:
        return True
    labels = [p for p in host.split(".") if p]
    if host.endswith(".com.ua") and len(labels) >= 4:
        return True
    if any(host.endswith(tld) for tld in DROPSHIP_DOMAIN_TLDS if tld != ".com.ua"):
        return True
    return False


def is_ecom_store_candidate(creative: dict[str, Any]) -> bool:
    """Return True if a Tyver creative targets a genuine physical-goods web store/landing."""
    landing = str(creative.get("landing_url") or "").strip()
    if not landing.startswith(("http://", "https://")):
        return False
    parsed = urlparse(landing)
    host = parsed.netloc.lower().split(":")[0].removeprefix("www.")
    if not host:
        return False
    for junk in _JUNK_STORE_DOMAINS:
        if junk.endswith("."):
            if junk in host:
                return False
        elif host == junk or host.endswith(f".{junk}"):
            return False

    path_lower = (parsed.path or "").lower()
    if any(path_lower.endswith(ext) for ext in _BINARY_URL_EXTENSIONS):
        return False
    if any(hint in path_lower for hint in _COLLECTION_URL_HINTS):
        return False

    verticals = [str(v).upper() for v in (creative.get("verticals") or [])]
    if "GAMBLING" in verticals or creative.get("ai_category") == "GAMBLING":
        return False

    blob = " ".join(
        str(creative.get(k) or "") for k in ("title", "text", "page_name", "target_domain", "landing_url")
    ).lower()
    if any(kw in blob for kw in _NON_ECOM_KEYWORDS):
        return False
    junk_reason = classify_ua_cod_junk(
        domain=host,
        sample_url=landing,
        title=str(creative.get("title") or ""),
        text=str(creative.get("text") or ""),
        cms_or_platform=str(creative.get("cms") or ""),
        countries=creative.get("countries") or None,
    )
    if junk_reason is not None:
        return False
    return True


async def discover_winning_ads(
    api_key: str,
    *,
    country: str = "UA",
    query: str = "",
    min_days: int = MIN_DURATION_DAYS,
    max_age_days: int = MAX_AD_AGE_DAYS,
    lookback_days: Optional[int] = None,
    languages: Optional[list[str]] = None,
    ctas: Optional[list[str]] = None,
    page_size: int = 60,
    max_pages: int = 1,
    client: Optional[httpx.AsyncClient] = None,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Stage 1: Discover active 3-14d e-commerce/COD ad winners from Tyver.io without uk lang lock."""
    age_cap = max(min_days, int(lookback_days if lookback_days is not None else max_age_days))
    since_date = (date.today() - timedelta(days=age_cap)).isoformat()
    target_country = (country or "UA").strip().upper()
    clean_q = (query or "").strip()
    # CRITICAL: Never default to languages=["uk"]; real COD landers (domely, goodstorre, zario, testishop) have lang=[].
    langs = list(languages) if languages is not None else []
    cta_list = ctas if ctas is not None else list(DROPSHIP_CTAS)

    # Tuple of (search_query, cta_override, in_link_filter)
    query_specs: list[tuple[str, Optional[list[str]], Optional[str]]]
    if clean_q:
        query_specs = [(clean_q, cta_list, None)]
    elif target_country == "UA":
        query_specs = [
            *[(sig, None, None) for sig in COD_DISCOVERY_SIGNALS],
            ("ціна", None, ".store"),
            ("", cta_list, ".shop"),
            ("", cta_list, ".space"),
            ("", cta_list, ".site"),
        ]
    else:
        query_specs = [("", cta_list, None)]

    tasks = [
        fetch_tyver_creatives_paginated(
            api_key=api_key,
            max_pages=max_pages,
            mode="ecom_ua",
            query=sq,
            countries=[target_country],
            activity_days_amount_gte=max(1, min_days),
            activity_days_amount_lte=age_cap,
            creation_date_gte=since_date,
            languages=langs,
            cta=spec_cta,
            in_link=spec_in_link,
            sort="activity_days_amount",
            page_size=page_size,
            client=client,
            proxy=proxy,
        )
        for sq, spec_cta, spec_in_link in query_specs
    ]
    responses = await asyncio.gather(*tasks)
    ok_responses = [r for r in responses if r.get("ok")]
    if not ok_responses:
        return responses[0]

    seen_creative_ids: set[str] = set()
    raw_items: list[dict[str, Any]] = []
    api_total = 0
    for resp in ok_responses:
        api_total = max(api_total, int(resp.get("total") or 0))
        for item in resp.get("items") or []:
            cid = str(item.get("id") or "")
            if cid and cid in seen_creative_ids:
                continue
            if cid:
                seen_creative_ids.add(cid)
            raw_items.append(item)

    grouped: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        if not is_ecom_store_candidate(item):
            continue
        if not within_ad_age_window(item, min_days=max(1, min_days), max_age_days=age_cap):
            continue
        key = _normalize_store_key(item["landing_url"])
        item_days = max(0, int(item.get("activity_days") or 0))
        item_impr = int(item.get("impressions") or 0) if isinstance(item.get("impressions"), (int, float)) else 0
        existing = grouped.get(key)
        if existing is None:
            copy = dict(item)
            copy["duplicate_count"] = 1
            copy["creative_ids"] = [item["id"]] if item.get("id") else []
            copy["cumulative_days"] = item_days
            copy["_total_impressions"] = item_impr
            copy["is_dropship_url"] = is_dropship_url_pattern(item["landing_url"])
            grouped[key] = copy
        else:
            existing["duplicate_count"] += 1
            existing["cumulative_days"] += item_days
            existing["_total_impressions"] += item_impr
            if item.get("id") and item["id"] not in existing["creative_ids"]:
                existing["creative_ids"].append(item["id"])
            if item_days > int(existing.get("activity_days") or 0):
                existing["activity_days"] = item_days
            if not existing.get("thumbnail_url") and item.get("thumbnail_url"):
                existing["thumbnail_url"] = item["thumbnail_url"]
                existing["image_url"] = item.get("image_url") or item["thumbnail_url"]

    deduped: list[dict[str, Any]] = []
    for entry in grouped.values():
        impr = entry.pop("_total_impressions", 0)
        est_spend, spend_basis = estimate_ad_spend_usd(entry.get("cumulative_days") or 0, impr)
        entry["est_spend_usd"] = est_spend
        entry["spend_basis"] = spend_basis
        deduped.append(entry)

    deduped.sort(
        key=lambda x: (
            1 if x.get("is_dropship_url") else 0,
            int(x.get("duplicate_count") or 1),
            float(x.get("est_spend_usd") or 0.0),
            int(x.get("activity_days") or 0),
        ),
        reverse=True,
    )
    return {
        "ok": True,
        "mode": "ecom_ua",
        "total": api_total or len(deduped),
        "raw_count": len(raw_items),
        "raw_items": raw_items,
        "items": deduped,
        "error": None,
    }


async def validate_cross_advertiser_demand(
    api_key: str,
    core_phrase: str,
    *,
    country: str = "UA",
    target_store_url: str = "",
    skip_fallbacks: bool = False,
    min_ad_sets: int = 5,
    min_days: int = MIN_DURATION_DAYS,
    max_age_days: int = MAX_AD_AGE_DAYS,
    min_spend_usd: float = MIN_EST_SPEND_USD,
    client: Optional[httpx.AsyncClient] = None,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Stage 3: Query Tyver Pass #2 for core_phrase + scoped store URL within 3-14d to validate ad spend."""
    clean_phrase = (core_phrase or "").strip()
    if not is_valid_core_phrase(clean_phrase, min_tokens=2) or not (api_key or "").strip():
        return {
            "ok": False,
            "core_phrase": clean_phrase,
            "competitor_advertisers": 0,
            "total_matching_ads": 0,
            "cumulative_active_days": 0,
            "total_impressions": 0,
            "est_spend_usd": 0.0,
            "spend_basis": "none",
            "meets_ad_sets_threshold": False,
            "meets_spend_threshold": False,
            "competitor_ads": [],
            "error": "core_phrase requires at least 2 meaningful tokens" if (api_key or "").strip() else "TYVER_API_KEY missing",
        }

    since_date = (date.today() - timedelta(days=max(min_days, max_age_days))).isoformat()
    target_country = (country or "UA").strip().upper()
    target_store_key = _normalize_store_key(target_store_url) if target_store_url else ""

    search_phrases = build_stage3_search_phrases(clean_phrase) or [clean_phrase]
    first_res = await fetch_tyver_creatives(
        api_key=api_key,
        mode="ecom_ua",
        query=search_phrases[0],
        countries=[target_country],
        activity_days_amount_gte=max(1, min_days),
        activity_days_amount_lte=max(min_days, max_age_days),
        creation_date_gte=since_date,
        sort="activity_days_amount",
        page_size=60,
        client=client,
        proxy=proxy,
    )
    if not first_res.get("ok"):
        return {
            "ok": False,
            "core_phrase": clean_phrase,
            "competitor_advertisers": 0,
            "total_matching_ads": 0,
            "cumulative_active_days": 0,
            "total_impressions": 0,
            "est_spend_usd": 0.0,
            "spend_basis": "none",
            "meets_ad_sets_threshold": False,
            "meets_spend_threshold": False,
            "competitor_ads": [],
            "error": first_res.get("error"),
        }

    raw_pool: list[dict[str, Any]] = list(first_res.get("items") or [])
    seen_ids: set[str] = {str(x.get("id") or "") for x in raw_pool if x.get("id")}
    api_total_raw = int(first_res.get("total") or 0)

    def _collect_matches(items: list[dict[str, Any]], phrase_str: str) -> list[dict[str, Any]]:
        tokens = normalize_product_tokens(phrase_str)
        out: list[dict[str, Any]] = []
        for item in items:
            if not is_ecom_store_candidate(item):
                continue
            if not within_ad_age_window(item, min_days=max(1, min_days), max_age_days=max(min_days, max_age_days)):
                continue
            item_key = _normalize_store_key(str(item.get("landing_url") or ""))
            same_exact_funnel = bool(target_store_key and item_key == target_store_key)
            blob_tokens = normalize_product_tokens(f"{item.get('title') or ''} {item.get('text') or ''}")
            recall, _ = _token_overlap_score(tokens, blob_tokens)
            if not same_exact_funnel and tokens and recall < 0.60:
                continue
            out.append(item)
        return out

    matched = _collect_matches(raw_pool, clean_phrase)

    # Scoped story-hook recovery: query exact host+path (never bare shared root) + optional 2-word noun phrase
    if not skip_fallbacks and len(matched) < min_ad_sets and target_store_key:
        scoped_res = await fetch_tyver_creatives(
            api_key=api_key,
            mode="ecom_ua",
            query="",
            countries=[target_country],
            activity_days_amount_gte=max(1, min_days),
            activity_days_amount_lte=max(min_days, max_age_days),
            creation_date_gte=since_date,
            in_link=target_store_key,
            sort="activity_days_amount",
            page_size=60,
            client=client,
            proxy=proxy,
        )
        if scoped_res.get("ok"):
            for item in scoped_res.get("items") or []:
                cid = str(item.get("id") or "")
                if cid and cid in seen_ids:
                    continue
                if cid:
                    seen_ids.add(cid)
                raw_pool.append(item)
            matched = _collect_matches(raw_pool, clean_phrase)

    if not skip_fallbacks and len(matched) < min_ad_sets and len(search_phrases) > 1:
        short_phrase = search_phrases[1]
        short_res = await fetch_tyver_creatives(
            api_key=api_key,
            mode="ecom_ua",
            query=short_phrase,
            countries=[target_country],
            activity_days_amount_gte=max(1, min_days),
            activity_days_amount_lte=max(min_days, max_age_days),
            creation_date_gte=since_date,
            sort="activity_days_amount",
            page_size=60,
            client=client,
            proxy=proxy,
        )
        if short_res.get("ok"):
            api_total_raw = max(api_total_raw, int(short_res.get("total") or 0))
            for item in short_res.get("items") or []:
                cid = str(item.get("id") or "")
                if cid and cid in seen_ids:
                    continue
                if cid:
                    seen_ids.add(cid)
                raw_pool.append(item)
            matched = _collect_matches(raw_pool, short_phrase)

    advertisers: set[str] = set()
    cum_days = 0
    total_impr = 0
    for item in matched:
        adv_key = str(item.get("page_name") or item.get("target_domain") or item.get("id") or "").strip().lower()
        if adv_key:
            advertisers.add(adv_key)
        cum_days += max(0, int(item.get("activity_days") or 0))
        if isinstance(item.get("impressions"), (int, float)):
            total_impr += int(item["impressions"])

    est_spend, spend_basis = estimate_ad_spend_usd(cum_days, total_impr)
    total_ads = max(len(matched), api_total_raw if matched else 0)
    compact_proofs = [
        {
            "id": m.get("id"),
            "page_name": m.get("page_name"),
            "domain": m.get("target_domain"),
            "landing_url": m.get("landing_url"),
            "activity_days": m.get("activity_days"),
            "image_url": m.get("thumbnail_url") or m.get("image_url"),
            "cta": m.get("cta"),
        }
        for m in matched[:8]
    ]
    return {
        "ok": True,
        "core_phrase": clean_phrase,
        "competitor_advertisers": len(advertisers),
        "total_matching_ads": len(matched),
        "api_total_hits": total_ads,
        "cumulative_active_days": cum_days,
        "total_impressions": total_impr,
        "est_spend_usd": est_spend,
        "spend_basis": spend_basis,
        "meets_ad_sets_threshold": len(matched) >= min_ad_sets,
        "meets_spend_threshold": est_spend >= min_spend_usd,
        "competitor_ads": compact_proofs,
    }
