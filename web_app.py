import csv
import html
import io
import ipaddress
import json
import logging
import socket
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from cod_hunter import DeepCodHunter
from config import CURATED_CATEGORIES, AnalyzedProductReport, Settings, TelegramDropOffer, get_httpx_proxy, get_settings
from main import DEFAULT_EXTERNAL_BLOCKS, run_pipeline, run_super_parse
from margin_calculator import calculate_cofounder_economics
from notifier import (
    export_reports,
    format_cod_sites_markdown,
    resolve_salesdrive_endpoint,
    send_order_telegram_alert,
    send_order_to_salesdrive,
    send_telegram_alert,
)
from sourcing_engine import fetch_google_trends_rss, search_telegram_dropshipping
from storage import (
    cleanup_cod_sites_junk,
    delete_tg_channel,
    delete_yml_feed,
    get_cod_catalog_stats,
    get_scan,
    list_cod_sites,
    list_orders,
    list_scans,
    list_tg_channels,
    list_watchlist,
    list_yml_feeds,
    query_cod_catalog,
    remove_watchlist,
    save_order,
    seed_default_channels,
    update_order_crm_status,
    upsert_tg_channel,
    upsert_watchlist,
    upsert_yml_feed,
)
from tyver_client import fetch_tyver_ai_filters, fetch_tyver_creatives, fetch_tyver_quota
from yml_feed_manager import fetch_yml_feed_offers

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_INDEX_PATH = STATIC_DIR / "index.html"
LANDING1_PATH = STATIC_DIR / "landing1.html"
LANDING2_PATH = STATIC_DIR / "landing2.html"
_LANDING_PREFIXES = ("/1", "/2")
_ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif", "image/avif"}
_OCTET_TYPES = {"binary/octet-stream", "application/octet-stream", ""}


def _sniff_image_content_type(data: bytes) -> Optional[str]:
    """Detect raster image MIME type from magic bytes when upstream sends octet-stream."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:12] == b"ftypavif":
        return "image/avif"
    return None
_MAX_IMAGE_BYTES = 4 * 1024 * 1024
_IMG_CACHE_TTL = 3600
_IMG_CACHE_MAX = 128


class SpyPrefixMiddleware:
    """ASGI middleware normalizing /spy StripPrefix and Traefik X-Forwarded-Prefix (/1, /2)."""

    def __init__(self, asgi_app: Any, prefix: str = "/spy") -> None:
        self.asgi_app = asgi_app
        self.prefix = prefix

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") in ("http", "websocket"):
            path = scope.get("path", "")
            fwd_prefix = ""
            for key, val in scope.get("headers") or ():
                if key.lower() == b"x-forwarded-prefix":
                    raw_fwd = val.decode("latin1").split(",")[0].strip().rstrip("/")
                    if raw_fwd:
                        fwd_prefix = raw_fwd
                    break

            if fwd_prefix in _LANDING_PREFIXES and not (path == fwd_prefix or path.startswith(fwd_prefix + "/")):
                suffix = "" if path in ("", "/") else (path if path.startswith("/") else f"/{path}")
                new_path = f"{fwd_prefix}{suffix}"
                scope = dict(scope)
                scope["path"] = new_path
                scope["raw_path"] = new_path.encode("ascii", errors="ignore")
            elif path == self.prefix or path.startswith(self.prefix + "/"):
                new_path = path[len(self.prefix) :] or "/"
                scope = dict(scope)
                scope["path"] = new_path
                raw_path = scope.get("raw_path")
                if isinstance(raw_path, (bytes, bytearray)):
                    prefix_bytes = self.prefix.encode("ascii")
                    if raw_path == prefix_bytes or raw_path.startswith(prefix_bytes + b"/"):
                        scope["raw_path"] = raw_path[len(prefix_bytes) :] or b"/"
        await self.asgi_app(scope, receive, send)


class ScanRequest(BaseModel):
    """Request payload for triggering live or demo product discovery."""

    query: str = ""
    countries: Optional[list[str]] = None
    sources: Optional[list[str]] = None
    categories: Optional[list[str]] = None
    super_parse: bool = False
    geo: str = "UA"
    mock: bool = False
    use_mock: Optional[bool] = None
    skip_china: Optional[bool] = None
    send_alerts: bool = False
    proxy_url: Optional[str] = None
    min_duration_days: Optional[int] = Field(default=None, ge=0)
    max_ad_age_days: Optional[int] = Field(default=None, ge=1)
    min_active_ad_sets: Optional[int] = Field(default=None, ge=1)
    min_est_spend_usd: Optional[float] = Field(default=None, ge=0)
    shipping_cost_est_usd: Optional[float] = Field(default=None, ge=0)
    est_cpa_usd: Optional[float] = Field(default=None, ge=0)
    winner_net_margin_usd: Optional[float] = None


class TyverSearchRequest(BaseModel):
    """Query payload for Tyver.io iGaming & UA e-com ad creative spy."""

    mode: Literal["igaming", "ecom_ua"] = "igaming"
    query: str = ""
    countries: Optional[list[str]] = None
    ai_category: Optional[str] = None
    ai_angle: Optional[str] = None
    ai_gambling_game_type: Optional[str] = None
    activity_days_amount_gte: Optional[int] = Field(default=None, ge=0)
    cta: Optional[str] = None
    cta_button: Optional[str] = None
    cms: Optional[str] = None
    landing_cms: Optional[str] = None
    sort: str = "activity_days_amount"
    cursor: Optional[str] = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=24, ge=1, le=60)


class AlertRequest(BaseModel):
    """Request payload for dispatching a Telegram alert for one analyzed offer."""

    ad_id: Optional[str] = None
    index: Optional[int] = Field(default=None, ge=0)
    mock: bool = False


class SimulateRequest(BaseModel):
    """Live unit economics simulator inputs."""

    retail_price_usd: float = Field(default=34.99, ge=0)
    china_wholesale_usd: float = Field(default=3.50, ge=0)
    drop_price_uah: Optional[float] = Field(default=None, ge=0)
    rrc_price_uah: Optional[float] = Field(default=None, ge=0)
    ua_return_rate: Optional[float] = Field(default=None, ge=0, le=0.95)
    ua_cpa_usd: Optional[float] = Field(default=None, ge=0)
    cross_border_cpa_usd: Optional[float] = Field(default=None, ge=0)
    shipping_usd: Optional[float] = Field(default=None, ge=0)
    marketplace_fee_pct: Optional[float] = Field(default=None, ge=0, le=0.8)
    payment_fee_pct: Optional[float] = Field(default=None, ge=0, le=0.3)
    ad_days_running: int = Field(default=10, ge=0)
    ad_active_sets: int = Field(default=6, ge=1)


class WatchlistItemRequest(BaseModel):
    """Request payload for saving a product offer to watchlist."""

    product_key: str
    title: str
    target_market: str = "UA"
    opportunity_score: float = 0.0
    report: dict[str, Any] = Field(default_factory=dict)


class TgChannelRequest(BaseModel):
    """Request payload for adding/toggling a UA Telegram drop channel."""

    handle: str
    label: str = ""
    enabled: bool = True
    test_scrape: bool = False


class YmlFeedRequest(BaseModel):
    """Request payload for adding a Ukrainian YML/XML dropship catalog feed."""

    url: str
    label: str = ""
    enabled: bool = True
    test_fetch: bool = True


class CodHunterStartRequest(BaseModel):
    """Request payload for starting a background Deep COD Hunter crawl."""

    seeds: list[str] = Field(default_factory=list)
    max_pages_per_spec: int = 3
    max_probes: int = 120
    include_crtsh: bool = True


class CodCleanupRequest(BaseModel):
    """Request payload for zero-API-cost cleanup of non-UA/Shopify/charity junk in cod_sites."""

    dry_run: bool = True
    delete: bool = False


class CodCatalogQuery:
    """Shared filter & sort parameters for COD catalog listing and exports."""

    def __init__(
        self,
        search: str = Query(default=""),
        category: str = Query(default=""),
        tld: str = Query(default=""),
        cod_only: bool = Query(default=False),
        min_price: Optional[float] = Query(default=None, ge=0),
        max_price: Optional[float] = Query(default=None, ge=0),
        min_spend: Optional[float] = Query(default=None, ge=0),
        min_days: Optional[int] = Query(default=None, ge=0),
        min_ads: Optional[int] = Query(default=None, ge=0),
        min_cod_score: Optional[int] = Query(default=None, ge=0, le=100),
        sort_by: Literal["cod_score", "spend", "days", "ads", "price_asc", "price_desc", "recent"] = Query(default="cod_score"),
    ) -> None:
        self.search = search
        self.category = category
        self.tld = tld
        self.cod_only = cod_only
        self.min_price = min_price
        self.max_price = max_price
        self.min_spend = min_spend
        self.min_days = min_days
        self.min_ads = min_ads
        self.min_cod_score = min_cod_score
        self.sort_by = sort_by

    def as_kwargs(self, limit: int) -> dict[str, Any]:
        return {
            "search": self.search,
            "category": self.category,
            "tld": self.tld,
            "cod_only": self.cod_only,
            "min_price": self.min_price,
            "max_price": self.max_price,
            "min_spend": self.min_spend,
            "min_days": self.min_days,
            "min_ads": self.min_ads,
            "min_cod_score": self.min_cod_score,
            "sort_by": self.sort_by,
            "limit": limit,
        }


class AppState:
    """In-memory report state backed by output_dir CSV/JSON and SQLite storage."""

    def __init__(self, output_dir: Path, settings: Settings) -> None:
        self.output_dir = output_dir
        self.settings = settings
        self.cod_hunter = DeepCodHunter(settings=settings, db_path=settings.DB_PATH)
        self.products: list[AnalyzedProductReport] = []
        self.exported: dict[str, str] = {}
        self.source_diagnostics: dict[str, str] = {}
        self.trending_keywords: list[dict[str, str]] = []
        self.external_blocks: list[dict[str, str]] = list(DEFAULT_EXTERNAL_BLOCKS)
        self.img_cache: OrderedDict[str, tuple[float, bytes, str]] = OrderedDict()
        self.last_scan_meta: dict[str, Any] = {
            "query": "",
            "countries": ["UA"] if settings.SKIP_CHINA_SOURCING else list(settings.TARGET_COUNTRIES),
            "sources": ["prom_ua", "prom_wholesale", "olx_ua", "olx_opt", "bigl_ua"],
            "skip_china": settings.SKIP_CHINA_SOURCING,
            "mock": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }


def _load_or_init_state(output_dir: Path, settings: Settings) -> AppState:
    """Load persisted live JSON report from output_dir if valid; never auto-seed fake mocks."""
    seed_default_channels(settings.DB_PATH, settings.DEFAULT_TG_CHANNELS)
    state = AppState(output_dir=output_dir, settings=settings)
    json_path = output_dir / "spy_report.json"
    if json_path.exists():
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(raw, list) and raw:
                loaded = [AnalyzedProductReport.model_validate(item) for item in raw]
                live_only = [r for r in loaded if r.ad.is_live]
                if live_only:
                    state.products = live_only
                    csv_path = output_dir / "spy_report.csv"
                    md_path = output_dir / "spy_report.md"
                    if csv_path.exists() and md_path.exists():
                        state.exported = {"csv": str(csv_path), "json": str(json_path), "md": str(md_path)}
                    else:
                        state.exported = export_reports(state.products, output_dir=output_dir)
                    return state
        except Exception as exc:
            logger.warning("Failed to load existing report %s: %s", json_path, exc)

    state.exported = export_reports([], output_dir=output_dir)
    return state


def _compute_summary(products: list[AnalyzedProductReport]) -> dict[str, Any]:
    """Compute aggregate KPI metrics across analyzed offers."""
    total = len(products)
    winners = sum(1 for p in products if p.margin.is_winner)
    live_count = sum(1 for p in products if p.ad.is_live)
    margins = [p.margin.net_margin_usd for p in products]
    pis = [p.margin.profitability_index for p in products]
    scores = [p.economics.opportunity_score for p in products if p.economics is not None]
    return {
        "total": total,
        "live_count": live_count,
        "winners": winners,
        "non_winners": total - winners,
        "avg_net_margin_usd": round(sum(margins) / total, 2) if total else 0.0,
        "max_net_margin_usd": round(max(margins), 2) if margins else 0.0,
        "avg_profitability_index": round(sum(pis) / total, 4) if total else 0.0,
        "avg_opportunity_score": round(sum(scores) / len(scores), 1) if scores else 0.0,
        "top_opportunity_score": round(max(scores), 1) if scores else 0.0,
    }


def _serialize_product(p: AnalyzedProductReport, settings: Optional[Settings] = None) -> dict[str, Any]:
    """Serialize AnalyzedProductReport with convenience top-level gallery & UA wholesale fields."""
    data = p.model_dump(mode="json")
    best = p.best_supplier or (p.suppliers[0] if p.suppliers else None)
    ali_sup = next((s for s in p.suppliers if s.source == "aliexpress"), None)
    ua_ws_sup = next((s for s in p.suppliers if s.source in ("prom_wholesale", "olx_opt", "bigl_ua")), best)
    prom_sig = next((s for s in p.marketplace_signals if s.platform == "prom_ua" and s.top_sample_url), None)
    olx_sig = next((s for s in p.marketplace_signals if s.platform in ("olx_ua", "olx_pl") and s.top_sample_url), None)

    fallback_image_url = p.landing.fallback_image_url or p.ad.ad_creative_image_url or (best.image_url if best else None)
    image_url = p.landing.image_url or fallback_image_url or ""
    product_url = p.landing.final_url or p.landing.url or p.ad.landing_url
    usd_to_uah = getattr(settings, "USD_TO_UAH", 41.67) if settings else 41.67

    has_verified_ws = p.wholesale_match_status != "none" and best is not None
    ws_uah = (
        (ua_ws_sup.wholesale_price_uah if ua_ws_sup else None)
        or (p.economics.ua_wholesale_price_uah if p.economics else None)
        or (round(p.margin.china_wholesale_price_usd * usd_to_uah, 2) if has_verified_ws else None)
    )
    retail_uah = (
        (p.landing.price if p.landing.currency == "UAH" and p.landing.price else None)
        or (p.economics.ua_retail_price_uah if p.economics else None)
        or (round(p.margin.retail_price_usd * usd_to_uah, 2) if p.margin.retail_price_usd > 0 else None)
    )
    retail_prices = [s.min_price or s.median_price for s in p.marketplace_signals if s.currency == "UAH" and (s.min_price or s.median_price)]
    retail_maxes = [s.max_price or s.median_price for s in p.marketplace_signals if s.currency == "UAH" and (s.max_price or s.median_price)]

    data.update({
        "image_url": image_url,
        "fallback_image_url": fallback_image_url,
        "product_url": product_url,
        "core_phrase": p.landing.core_phrase,
        "model_code": p.landing.model_code,
        "is_cod_lander": bool(p.landing.is_cod_lander),
        "cod_score": int(p.landing.cod_score or 0),
        "cod_signals": list(p.landing.cod_signals or []),
        "est_spend_usd": round(float(p.est_spend_usd or p.ad.est_spend_usd or 0.0), 2),
        "spend_basis": p.spend_basis or "cumulative_days",
        "supplier_url": ua_ws_sup.product_url if ua_ws_sup else (best.product_url if best else None),
        "ali_url": None if (settings and settings.SKIP_CHINA_SOURCING) else (ali_sup.product_url if ali_sup else None),
        "prom_url": product_url if p.ad.source == "prom_ua" else (prom_sig.top_sample_url if prom_sig else None),
        "prom_wholesale_url": next((s.product_url for s in p.suppliers if s.source == "prom_wholesale"), None),
        "yml_url": next((s.product_url for s in p.suppliers if s.source == "yml_feed"), None),
        "bigl_url": next((s.product_url for s in p.suppliers if s.source == "bigl_ua"), None),
        "olx_url": product_url if p.ad.source in ("olx_ua", "olx_opt", "olx_pl") else (olx_sig.top_sample_url if olx_sig else None),
        "wholesale_uah": round(float(ws_uah), 2) if ws_uah is not None else None,
        "retail_uah": round(float(retail_uah), 2) if retail_uah is not None else None,
        "retail_min_uah": min(retail_prices) if retail_prices else None,
        "retail_max_uah": max(retail_maxes) if retail_maxes else None,
        "ua_net_profit_uah": (p.economics.ua_net_profit_uah if (p.economics and has_verified_ws) else (round(p.margin.net_margin_usd * usd_to_uah, 2) if has_verified_ws else None)),
        "competitor_advertisers": p.competitor_advertisers,
        "total_matching_ads": p.total_matching_ads,
        "cumulative_active_days": p.cumulative_active_days,
        "competitor_ads": p.competitor_ads,
        "wholesale_match_status": p.wholesale_match_status or ("verified" if has_verified_ws else "none"),
        "wholesale_match_note": p.wholesale_match_note or ("Verified UA wholesale" if has_verified_ws else "No verified wholesale match yet"),
        "sold_text": ua_ws_sup.sales_count_text if ua_ws_sup else (best.sales_count_text if best else ""),
        "rating": best.rating if best else None,
        "source": p.ad.source,
        "is_live": p.ad.is_live,
    })
    return data


def _serialize_report_payload(state: AppState) -> dict[str, Any]:
    """Build API report payload containing metadata, summary KPIs, diagnostics, and products."""
    return {
        "meta": state.last_scan_meta,
        "summary": _compute_summary(state.products),
        "exported": state.exported,
        "source_diagnostics": state.source_diagnostics,
        "trending_keywords": state.trending_keywords,
        "external_blocks": state.external_blocks,
        "curated_categories": CURATED_CATEGORIES,
        "products": [_serialize_product(p, settings=state.settings) for p in state.products],
    }


def _validate_public_image_url(raw_url: str) -> str:
    """Validate http/https image URL and reject private/loopback/link-local/reserved IPs."""
    parsed = urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Only http/https image URLs are allowed")

    host = parsed.hostname
    try:
        addr_info = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise HTTPException(status_code=400, detail=f"DNS resolution failed: {exc}") from exc

    if not addr_info:
        raise HTTPException(status_code=400, detail="No IP addresses resolved for host")

    for entry in addr_info:
        ip_str = entry[4][0].split("%")[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            raise HTTPException(status_code=403, detail="Blocked non-public image host")
    return raw_url.strip()


def _serve_landing_html(path: Path, title: str) -> HTMLResponse:
    """Serve a mobile COD landing HTML file with a minimal fallback."""
    if path.exists():
        return HTMLResponse(path.read_text(encoding="utf-8"))
    safe_title = html.escape(title)
    return HTMLResponse(
        f"<!DOCTYPE html><html lang='uk'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{safe_title}</title></head><body><h1>{safe_title}</h1></body></html>"
    )


async def _parse_order_payload(request: Request, default_landing: str) -> tuple[dict[str, Any], bool]:
    """Parse JSON or form-encoded COD order payload; return (fields, wants_json)."""
    content_type = (request.headers.get("content-type") or "").lower()
    accept = (request.headers.get("accept") or "").lower()
    is_json_req = "application/json" in content_type
    wants_json = is_json_req or "application/json" in accept or request.headers.get("x-requested-with") == "fetch"

    raw_bytes = await request.body()
    raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
    data: dict[str, Any] = {}
    if raw_text:
        if is_json_req or raw_text.startswith("{"):
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    data = parsed
            except json.JSONDecodeError as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON order payload") from exc
        else:
            qs = parse_qs(raw_text, keep_blank_values=True)
            data = {k: (vals[0] if vals else "") for k, vals in qs.items()}

    landing = str(data.get("landing") or default_landing or "").strip() or "1"
    name = str(data.get("name") or "").strip()
    phone = str(data.get("phone") or "").strip()
    bundle = str(data.get("bundle") or "").strip()
    utm_keys = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "fbclid", "fbpixel")
    utm: dict[str, str] = {}
    raw_utm = data.get("utm")
    if isinstance(raw_utm, dict):
        for k in utm_keys:
            val = str(raw_utm.get(k) or "").strip()[:200]
            if val:
                utm[k] = val
    for k in utm_keys:
        if k not in utm:
            val = str(data.get(k) or "").strip()[:200]
            if val:
                utm[k] = val
    return {
        "landing": landing,
        "name": name,
        "phone": phone,
        "bundle": bundle,
        "utm": utm,
    }, wants_json


def _render_order_thank_you_html(order: dict[str, Any]) -> HTMLResponse:
    """Render an accessible mobile Ukrainian confirmation page for raw form POSTs."""
    landing = str(order.get("landing") or "1").strip()
    back_href = f"/{html.escape(landing)}" if landing in ("1", "2") else "/"
    name = html.escape(str(order.get("name") or ""))
    phone = html.escape(str(order.get("phone") or ""))
    bundle_val = str(order.get("bundle") or "").strip()
    bundle_html = (
        f"<p><strong>Вибраний варіант:</strong> {html.escape(bundle_val)}</p>"
        if bundle_val
        else "<p><strong>Комплектація:</strong> Уточнить менеджер під час дзвінка</p>"
    )
    order_id = html.escape(str(order.get("id") or ""))
    return HTMLResponse(
        f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Дякуємо за замовлення #{order_id}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #f3f5f8; color: #111827; margin: 0; padding: 16px; display: flex; justify-content: center; }}
  main {{ width: 100%; max-width: 480px; background: #ffffff; border-radius: 16px; padding: 24px 20px; box-shadow: 0 10px 30px rgba(0,0,0,.08); margin-top: 24px; text-align: center; }}
  .badge {{ display: inline-flex; align-items: center; justify-content: center; width: 56px; height: 56px; border-radius: 999px; background: #16a34a; color: #fff; font-size: 28px; margin-bottom: 12px; }}
  h1 {{ font-size: 1.4rem; margin: 0 0 8px; }}
  .card {{ text-align: left; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px; padding: 14px; margin: 16px 0; line-height: 1.5; }}
  a.btn {{ display: inline-flex; align-items: center; justify-content: center; min-height: 48px; padding: 0 24px; background: #111827; color: #fff; text-decoration: none; border-radius: 12px; font-weight: 700; }}
</style>
</head>
<body>
<main>
  <div class="badge" aria-hidden="true">✓</div>
  <h1>Дякуємо, {name}!</h1>
  <p>Ваше замовлення <strong>#{order_id}</strong> прийнято в обробку. Менеджер зв'яжеться з вами найближчим часом.</p>
  <div class="card">
    <p><strong>Телефон:</strong> {phone}</p>
    {bundle_html}
  </div>
  <a class="btn" href="{back_href}">Повернутися на сторінку товару</a>
</main>
</body>
</html>"""
    )


async def _process_order_request(request: Request, default_landing: str, state: AppState) -> Response:
    """Validate, persist, and confirm a mobile COD landing order (allows blank bundle)."""
    fields, wants_json = await _parse_order_payload(request, default_landing)
    if not fields["name"] or not fields["phone"]:
        detail = "Будь ласка, вкажіть ваше ім'я та номер телефону."
        if wants_json:
            return JSONResponse({"ok": False, "detail": detail}, status_code=400)
        return HTMLResponse(
            f"<!DOCTYPE html><html lang='uk'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>Помилка</title></head><body style='font-family:sans-serif;padding:24px;'>"
            f"<p>{html.escape(detail)}</p><p><a href='javascript:history.back()'>Назад</a></p></body></html>",
            status_code=400,
        )

    forwarded_for = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    client_ip = forwarded_for or (request.client.host if request.client else "")
    user_agent = request.headers.get("user-agent") or ""
    utm = fields.get("utm") or {}
    utm_json = json.dumps(utm, ensure_ascii=False)

    order = save_order(
        state.settings.DB_PATH,
        landing=fields["landing"],
        name=fields["name"],
        phone=fields["phone"],
        bundle=fields["bundle"],
        utm_json=utm_json,
        ip=client_ip,
        user_agent=user_agent,
    )
    try:
        crm_res = await send_order_to_salesdrive(order, utm=utm, settings=state.settings)
        update_order_crm_status(
            state.settings.DB_PATH,
            order["id"],
            crm_status=crm_res.get("status", "skipped"),
            crm_order_id=crm_res.get("crm_order_id", ""),
            crm_error=crm_res.get("error", ""),
        )
        order["crm_status"] = crm_res.get("status", "skipped")
        order["crm_order_id"] = crm_res.get("crm_order_id", "")
    except Exception as exc:
        logger.warning("SalesDrive sync error on order %s: %s", order.get("id"), exc)

    await send_order_telegram_alert(order, state.settings)

    if wants_json:
        return JSONResponse(
            {
                "ok": True,
                "order_id": order["id"],
                "order": order,
                "message": "Дякуємо! Ваше замовлення прийнято. Менеджер зателефонує для підтвердження.",
            }
        )
    return _render_order_thank_you_html(order)


def create_app(
    output_dir: Optional[Path] = None,
    settings: Optional[Settings] = None,
) -> SpyPrefixMiddleware:
    """Create the FastAPI web application wrapped with /spy subpath middleware."""
    active_settings = settings or get_settings()
    resolved_dir = Path(output_dir) if output_dir is not None else Path(active_settings.EXPORT_DIR)
    state = _load_or_init_state(resolved_dir, active_settings)

    fastapi_app = FastAPI(title="TovarSpy", version="3.0.0")

    @fastapi_app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        if STATIC_INDEX_PATH.exists():
            return HTMLResponse(STATIC_INDEX_PATH.read_text(encoding="utf-8"))
        return HTMLResponse(
            "<!DOCTYPE html><html><head><meta charset='utf-8'><title>TovarSpy</title></head>"
            "<body><h1>TovarSpy Dashboard</h1><p>UI static/index.html pending.</p></body></html>"
        )

    @fastapi_app.get("/1", response_class=HTMLResponse)
    @fastapi_app.get("/1/", response_class=HTMLResponse)
    async def landing_one() -> HTMLResponse:
        return _serve_landing_html(LANDING1_PATH, "Акумуляторні LED лампи E27")

    @fastapi_app.get("/2", response_class=HTMLResponse)
    @fastapi_app.get("/2/", response_class=HTMLResponse)
    async def landing_two() -> HTMLResponse:
        return _serve_landing_html(LANDING2_PATH, "Жилет з електропідігрівом 9 зон")

    @fastapi_app.get("/{landing_id}/assets/{filename}")
    async def landing_asset(landing_id: Literal["1", "2"], filename: str) -> FileResponse:
        base_dir = (STATIC_DIR / "img" / f"l{landing_id}").resolve()
        target = (base_dir / filename).resolve()
        if not target.is_relative_to(base_dir) or not target.is_file():
            raise HTTPException(status_code=404, detail="Asset not found")
        mime_map = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
        return FileResponse(
            target,
            media_type=mime_map.get(target.suffix.lower()),
            headers={"Cache-Control": "public, max-age=604800"},
        )

    @fastapi_app.post("/1/order")
    async def submit_landing_one_order(request: Request) -> Response:
        return await _process_order_request(request, "1", state)

    @fastapi_app.post("/2/order")
    async def submit_landing_two_order(request: Request) -> Response:
        return await _process_order_request(request, "2", state)

    @fastapi_app.post("/api/orders")
    async def submit_api_order(request: Request) -> Response:
        return await _process_order_request(request, "1", state)

    @fastapi_app.get("/api/orders")
    async def get_orders_list(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        orders = list_orders(state.settings.DB_PATH, limit=limit)
        return {"orders": orders, "total": len(orders)}

    @fastapi_app.get("/api/crm/salesdrive/status")
    async def salesdrive_status() -> dict[str, Any]:
        ep = resolve_salesdrive_endpoint(state.settings)
        return {
            "configured": bool(ep and (state.settings.SALESDRIVE_API_KEY or "").strip()),
            "endpoint": ep,
            "sajt": (state.settings.SALESDRIVE_SAJT or "salmusart.com").strip(),
        }

    @fastapi_app.get("/api/health")
    @fastapi_app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "tovarspy",
            "products_loaded": len(state.products),
        }

    @fastapi_app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        s = state.settings
        return {
            "target_countries": s.TARGET_COUNTRIES,
            "min_duration_days": s.MIN_DURATION_DAYS,
            "max_ad_age_days": s.MAX_AD_AGE_DAYS,
            "min_active_ad_sets": s.MIN_ACTIVE_AD_SETS,
            "min_est_spend_usd": s.MIN_EST_SPEND_USD,
            "shipping_cost_est_usd": s.SHIPPING_COST_EST_USD,
            "est_cpa_usd": s.EST_CPA_USD,
            "winner_net_margin_usd": s.WINNER_NET_MARGIN_USD,
            "ua_cod_return_rate": s.UA_COD_RETURN_RATE,
            "ua_nova_poshta_return_fee_usd": s.UA_NOVA_POSHTA_RETURN_FEE_USD,
            "ua_cpa_usd": s.UA_CPA_USD,
            "usd_to_uah": s.USD_TO_UAH,
            "skip_china_sourcing": s.SKIP_CHINA_SOURCING,
            "marketplace_fee_pct": s.MARKETPLACE_FEE_PCT,
            "payment_fee_pct": s.PAYMENT_FEE_PCT,
            "fx_rates_to_usd": s.FX_RATES_TO_USD,
            "available_sources": ["prom_ua", "prom_wholesale", "olx_ua", "olx_opt", "bigl_ua", "telegram", "tyver"],
            "curated_categories": CURATED_CATEGORIES,
            "external_blocks": state.external_blocks,
            "proxy_configured": bool(s.PROXY_URL.strip()),
            "tyver_configured": bool((s.TYVER_API_KEY or "").strip()),
            "telegram_configured": bool(s.TELEGRAM_BOT_TOKEN and s.TELEGRAM_CHAT_ID),
        }

    @fastapi_app.get("/api/tyver/quota")
    async def tyver_quota() -> dict[str, Any]:
        return await fetch_tyver_quota(
            state.settings.TYVER_API_KEY or "",
            proxy=get_httpx_proxy(state.settings),
        )

    @fastapi_app.get("/api/tyver/filters")
    async def tyver_filters() -> dict[str, Any]:
        return await fetch_tyver_ai_filters(
            state.settings.TYVER_API_KEY or "",
            proxy=get_httpx_proxy(state.settings),
        )

    async def _run_tyver_search(req: TyverSearchRequest) -> dict[str, Any]:
        api_key = (state.settings.TYVER_API_KEY or "").strip()
        proxy = get_httpx_proxy(state.settings)
        res = await fetch_tyver_creatives(
            api_key=api_key,
            mode=req.mode,
            query=req.query,
            countries=req.countries,
            ai_category=req.ai_category,
            ai_angle=req.ai_angle,
            ai_gambling_game_type=req.ai_gambling_game_type,
            activity_days_amount_gte=req.activity_days_amount_gte,
            cta=req.cta or req.cta_button,
            cms=req.cms or req.landing_cms,
            sort=req.sort,
            cursor=req.cursor,
            page=req.page,
            page_size=req.page_size,
            proxy=proxy,
        )
        quota = await fetch_tyver_quota(api_key, proxy=proxy)
        return {**res, "quota": quota}

    @fastapi_app.post("/api/tyver/search")
    async def tyver_search_post(req: TyverSearchRequest) -> dict[str, Any]:
        return await _run_tyver_search(req)

    @fastapi_app.get("/api/tyver/search")
    async def tyver_search_get(
        mode: Literal["igaming", "ecom_ua"] = "igaming",
        query: str = "",
        countries: Optional[str] = None,
        ai_category: Optional[str] = None,
        ai_angle: Optional[str] = None,
        ai_gambling_game_type: Optional[str] = None,
        activity_days_amount_gte: Optional[int] = Query(default=None, ge=0),
        cta: Optional[str] = None,
        cms: Optional[str] = None,
        sort: str = "activity_days_amount",
        cursor: Optional[str] = None,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=24, ge=1, le=60),
    ) -> dict[str, Any]:
        parsed_countries = [c.strip().upper() for c in countries.split(",") if c.strip()] if countries else None
        req = TyverSearchRequest(
            mode=mode,
            query=query,
            countries=parsed_countries,
            ai_category=ai_category,
            ai_angle=ai_angle,
            ai_gambling_game_type=ai_gambling_game_type,
            activity_days_amount_gte=activity_days_amount_gte,
            cta=cta,
            cms=cms,
            sort=sort,
            cursor=cursor,
            page=page,
            page_size=page_size,
        )
        return await _run_tyver_search(req)

    @fastapi_app.get("/api/img")
    async def proxy_image(url: str = Query(..., min_length=8)) -> Response:
        safe_url = _validate_public_image_url(url)
        now = time.time()
        cached = state.img_cache.get(safe_url)
        if cached is not None:
            ts, img_bytes, ctype = cached
            if (now - ts) <= _IMG_CACHE_TTL:
                state.img_cache.move_to_end(safe_url)
                return Response(
                    content=img_bytes,
                    media_type=ctype,
                    headers={"Cache-Control": f"public, max-age={_IMG_CACHE_TTL}"},
                )
            state.img_cache.pop(safe_url, None)

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8",
        }
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                follow_redirects=True,
                proxy=get_httpx_proxy(state.settings),
            ) as client:
                async with client.stream("GET", safe_url, headers=headers) as resp:
                    if resp.status_code != 200:
                        raise HTTPException(status_code=502, detail=f"Upstream image HTTP {resp.status_code}")
                    ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    is_octet = ctype in _OCTET_TYPES
                    if not is_octet and ctype not in _ALLOWED_IMAGE_TYPES:
                        raise HTTPException(status_code=415, detail=f"Unsupported content-type: {ctype or 'unknown'}")

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > _MAX_IMAGE_BYTES:
                            raise HTTPException(status_code=413, detail="Image exceeds 4 MB limit")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    if is_octet:
                        sniffed = _sniff_image_content_type(body)
                        if not sniffed:
                            raise HTTPException(status_code=415, detail="Unsupported binary image payload")
                        ctype = sniffed
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Image fetch failed: {exc}") from exc

        if len(state.img_cache) >= _IMG_CACHE_MAX:
            state.img_cache.popitem(last=False)
        state.img_cache[safe_url] = (now, body, ctype)
        return Response(
            content=body,
            media_type=ctype,
            headers={"Cache-Control": f"public, max-age={_IMG_CACHE_TTL}"},
        )

    @fastapi_app.get("/api/trends")
    async def get_trends(geo: str = "UA") -> dict[str, Any]:
        trends = await fetch_google_trends_rss(geo=geo, settings=state.settings)
        return {"geo": geo.upper(), "trends": trends}

    @fastapi_app.get("/api/report")
    async def get_report() -> dict[str, Any]:
        return _serialize_report_payload(state)

    async def _execute_scan_or_super(req: ScanRequest, force_super: bool = False) -> dict[str, Any]:
        scan_settings = state.settings.model_copy(deep=True)
        if req.min_duration_days is not None:
            scan_settings.MIN_DURATION_DAYS = req.min_duration_days
        if req.max_ad_age_days is not None:
            scan_settings.MAX_AD_AGE_DAYS = req.max_ad_age_days
        if req.min_active_ad_sets is not None:
            scan_settings.MIN_ACTIVE_AD_SETS = req.min_active_ad_sets
        if req.min_est_spend_usd is not None:
            scan_settings.MIN_EST_SPEND_USD = req.min_est_spend_usd
        if req.shipping_cost_est_usd is not None:
            scan_settings.SHIPPING_COST_EST_USD = req.shipping_cost_est_usd
        if req.est_cpa_usd is not None:
            scan_settings.EST_CPA_USD = req.est_cpa_usd
        if req.winner_net_margin_usd is not None:
            scan_settings.WINNER_NET_MARGIN_USD = req.winner_net_margin_usd
        if req.proxy_url is not None:
            scan_settings.PROXY_URL = req.proxy_url.strip()
        if req.skip_china is not None:
            scan_settings.SKIP_CHINA_SOURCING = req.skip_china

        use_mock = req.use_mock if req.use_mock is not None else req.mock
        countries = [c.strip().upper() for c in req.countries if c.strip()] if req.countries else (
            ["UA"] if scan_settings.SKIP_CHINA_SOURCING else None
        )

        if force_super or req.super_parse or req.categories is not None or (not use_mock and not req.sources):
            res = await run_super_parse(
                query=req.query,
                categories=req.categories,
                countries=countries,
                geo_trends=req.geo,
                output_dir=state.output_dir,
                mock=use_mock,
                settings=scan_settings,
            )
            state.settings = scan_settings
            state.products = res["reports"]
            state.exported = res["exported"]
            state.source_diagnostics = res["source_diagnostics"]
            state.trending_keywords = res["trending_keywords"]
            state.external_blocks = res["external_blocks"]
        else:
            sources = [s.strip().lower() for s in req.sources if s.strip()] if req.sources else None
            reports, exported = await run_pipeline(
                query=req.query,
                countries=countries,
                sources=sources,
                output_dir=state.output_dir,
                mock=use_mock,
                send_alerts=req.send_alerts,
                settings=scan_settings,
            )
            state.settings = scan_settings
            state.products = reports
            state.exported = exported
            state.source_diagnostics = {"demo": f"mock: {len(reports)} items"} if use_mock else {}

        state.last_scan_meta = {
            "query": req.query,
            "countries": countries or list(scan_settings.TARGET_COUNTRIES),
            "categories": req.categories or list(CURATED_CATEGORIES.keys()),
            "mock": use_mock,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        return _serialize_report_payload(state)

    @fastapi_app.post("/api/scan")
    async def run_scan(req: ScanRequest) -> dict[str, Any]:
        return await _execute_scan_or_super(req, force_super=False)

    @fastapi_app.post("/api/super-parse")
    async def super_parse(req: ScanRequest) -> dict[str, Any]:
        return await _execute_scan_or_super(req, force_super=True)

    @fastapi_app.get("/api/scans")
    async def get_scan_history() -> dict[str, Any]:
        return {"scans": list_scans(state.settings.DB_PATH)}

    @fastapi_app.get("/api/scans/{scan_id}")
    async def get_scan_detail(scan_id: int) -> dict[str, Any]:
        scan = get_scan(state.settings.DB_PATH, scan_id)
        if scan is None:
            raise HTTPException(status_code=404, detail="Scan not found")
        return scan

    @fastapi_app.post("/api/simulate")
    async def simulate_economics(req: SimulateRequest) -> dict[str, Any]:
        tg_offer = None
        if req.drop_price_uah is not None and req.drop_price_uah > 0:
            tg_offer = TelegramDropOffer(
                channel="simulator",
                post_url="https://t.me/simulator",
                title="Simulated Offer",
                drop_price_uah=req.drop_price_uah,
                rrc_price_uah=req.rrc_price_uah or 0.0,
            )
        econ = calculate_cofounder_economics(
            retail_price_usd=req.retail_price_usd,
            china_wholesale_usd=req.china_wholesale_usd,
            settings=state.settings,
            ad_days_running=req.ad_days_running,
            ad_active_sets=req.ad_active_sets,
            best_tg_offer=tg_offer,
            ua_return_rate=req.ua_return_rate,
            ua_cpa_usd=req.ua_cpa_usd,
            cross_border_cpa_usd=req.cross_border_cpa_usd,
            shipping_usd=req.shipping_usd,
            marketplace_fee_pct=req.marketplace_fee_pct,
            payment_fee_pct=req.payment_fee_pct,
        )
        return econ.model_dump(mode="json")

    @fastapi_app.get("/api/watchlist")
    async def get_watchlist() -> dict[str, Any]:
        return {"items": list_watchlist(state.settings.DB_PATH)}

    @fastapi_app.post("/api/watchlist")
    async def add_watchlist(req: WatchlistItemRequest) -> dict[str, Any]:
        upsert_watchlist(
            state.settings.DB_PATH,
            product_key=req.product_key,
            title=req.title,
            target_market=req.target_market,
            opportunity_score=req.opportunity_score,
            report=req.report,
        )
        return {"saved": True, "product_key": req.product_key}

    @fastapi_app.delete("/api/watchlist/{product_key}")
    async def delete_watchlist(product_key: str) -> dict[str, Any]:
        if not remove_watchlist(state.settings.DB_PATH, product_key):
            raise HTTPException(status_code=404, detail="Watchlist item not found")
        return {"deleted": True, "product_key": product_key}

    @fastapi_app.get("/api/tg-channels")
    async def get_tg_channels() -> dict[str, Any]:
        return {"channels": list_tg_channels(state.settings.DB_PATH)}

    @fastapi_app.post("/api/tg-channels")
    async def add_tg_channel(req: TgChannelRequest) -> dict[str, Any]:
        try:
            saved = upsert_tg_channel(
                state.settings.DB_PATH,
                handle=req.handle,
                label=req.label,
                enabled=req.enabled,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        preview_count = None
        if req.test_scrape:
            offers = await search_telegram_dropshipping("", state.settings, channels=[saved["handle"]])
            preview_count = len(offers)
        return {"channel": saved, "preview_count": preview_count}

    @fastapi_app.delete("/api/tg-channels/{handle}")
    async def remove_tg_channel(handle: str) -> dict[str, Any]:
        if not delete_tg_channel(state.settings.DB_PATH, handle):
            raise HTTPException(status_code=404, detail="Telegram channel not found")
        return {"deleted": True, "handle": handle}

    @fastapi_app.get("/api/yml-feeds")
    async def get_yml_feeds() -> dict[str, Any]:
        return {"feeds": list_yml_feeds(state.settings.DB_PATH)}

    @fastapi_app.post("/api/yml-feeds")
    async def add_yml_feed(req: YmlFeedRequest) -> dict[str, Any]:
        offer_count = None
        if req.test_fetch:
            offers = await fetch_yml_feed_offers(req.url, state.settings, label=req.label)
            offer_count = len(offers)
        try:
            saved = upsert_yml_feed(
                state.settings.DB_PATH,
                url=req.url,
                label=req.label,
                enabled=req.enabled,
                last_count=offer_count,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"feed": saved, "offer_count": offer_count}

    @fastapi_app.delete("/api/yml-feeds")
    async def remove_yml_feed_query(url: str = Query(..., min_length=8)) -> dict[str, Any]:
        if not delete_yml_feed(state.settings.DB_PATH, url):
            raise HTTPException(status_code=404, detail="YML feed not found")
        return {"deleted": True, "url": url}

    @fastapi_app.delete("/api/yml-feeds/{feed_id:path}")
    async def remove_yml_feed_path(feed_id: str) -> dict[str, Any]:
        if not delete_yml_feed(state.settings.DB_PATH, feed_id):
            raise HTTPException(status_code=404, detail="YML feed not found")
        return {"deleted": True, "url": feed_id}

    @fastapi_app.get("/api/export/{fmt}")
    async def download_export(fmt: Literal["csv", "json", "md"]) -> FileResponse:
        file_str = state.exported.get(fmt)
        if not file_str or not Path(file_str).exists():
            state.exported = export_reports(state.products, output_dir=state.output_dir)
            file_str = state.exported[fmt]
        media_types = {
            "csv": "text/csv; charset=utf-8",
            "json": "application/json; charset=utf-8",
            "md": "text/markdown; charset=utf-8",
        }
        return FileResponse(
            path=file_str,
            media_type=media_types[fmt],
            filename=f"spy_report.{fmt}",
        )

    @fastapi_app.post("/api/alert")
    async def trigger_alert(req: AlertRequest) -> dict[str, Any]:
        target: Optional[AnalyzedProductReport] = None
        if req.ad_id is not None:
            target = next((p for p in state.products if p.ad.ad_id == req.ad_id), None)
        elif req.index is not None and 0 <= req.index < len(state.products):
            target = state.products[req.index]

        if target is None:
            raise HTTPException(status_code=404, detail="Product report not found")

        sent = await send_telegram_alert(target, state.settings, mock=req.mock)
        return {
            "sent": sent,
            "ad_id": target.ad.ad_id,
            "is_winner": target.margin.is_winner,
            "mock": req.mock,
        }

    @fastapi_app.post("/api/cod-hunter/start")
    async def start_cod_hunter(req: Optional[CodHunterStartRequest] = None) -> dict[str, Any]:
        payload = req or CodHunterStartRequest()
        cleaned_seeds = [s.strip() for s in payload.seeds if s and s.strip()]
        started = state.cod_hunter.start_background(
            seeds=cleaned_seeds or None,
            max_pages_per_spec=max(1, min(10, int(payload.max_pages_per_spec))),
            max_probes=max(0, min(500, int(payload.max_probes))),
            include_crtsh=bool(payload.include_crtsh),
        )
        return {"started": started, "status": state.cod_hunter.get_status()}

    @fastapi_app.post("/api/cod-hunter/stop")
    async def stop_cod_hunter() -> dict[str, Any]:
        state.cod_hunter.stop()
        return {"stopping": True, "status": state.cod_hunter.get_status()}

    @fastapi_app.get("/api/cod-hunter/status")
    async def cod_hunter_status() -> dict[str, Any]:
        return state.cod_hunter.get_status()

    @fastapi_app.get("/api/cod-hunter/sites")
    async def cod_hunter_sites(
        filters: CodCatalogQuery = Depends(),
        limit: int = Query(default=500, ge=1, le=2000),
    ) -> dict[str, Any]:
        res = query_cod_catalog(state.settings.DB_PATH, **filters.as_kwargs(limit))
        stats = get_cod_catalog_stats(state.settings.DB_PATH)
        items = res["items"]
        return {
            "items": items,
            "sites": items,
            "stats": stats,
            "categories": res["categories"],
            "count": len(items),
            "total": res["total"],
        }

    @fastapi_app.get("/api/cod-hunter/export.csv")
    async def export_cod_hunter_csv(
        filters: CodCatalogQuery = Depends(),
        limit: int = Query(default=2000, ge=1, le=5000),
    ) -> StreamingResponse:
        rows = list_cod_sites(state.settings.DB_PATH, **filters.as_kwargs(limit))
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "domain",
            "root_domain",
            "tld",
            "landing_url",
            "ad_count",
            "max_active_days",
            "est_spend_14d_usd",
            "is_cod_lander",
            "cod_score",
            "cod_signals",
            "title",
            "category",
            "price",
            "currency",
            "fb_pixel",
            "probe_status",
            "source_query",
            "last_seen_at",
        ])
        for r in rows:
            signals = r.get("cod_signals") or []
            writer.writerow([
                r.get("domain", ""),
                r.get("root_domain", ""),
                r.get("tld", ""),
                r.get("landing_url", ""),
                r.get("ad_count", 0),
                r.get("max_active_days", 0),
                r.get("est_spend_14d_usd", 0.0),
                bool(r.get("is_cod_lander")),
                r.get("cod_score", 0),
                ", ".join(signals) if isinstance(signals, list) else str(signals),
                r.get("title", ""),
                r.get("category", ""),
                r.get("price") if r.get("price") is not None else "",
                r.get("currency", ""),
                r.get("fb_pixel", ""),
                r.get("probe_status", ""),
                r.get("source_query", ""),
                r.get("last_seen_at", ""),
            ])

        csv_bytes = buf.getvalue().encode("utf-8-sig")
        return StreamingResponse(
            io.BytesIO(csv_bytes),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="cod_catalog.csv"'},
        )

    @fastapi_app.get("/api/cod-hunter/export.md")
    async def export_cod_hunter_md(
        filters: CodCatalogQuery = Depends(),
        limit: int = Query(default=2000, ge=1, le=5000),
    ) -> StreamingResponse:
        rows = list_cod_sites(state.settings.DB_PATH, **filters.as_kwargs(limit))
        md_bytes = format_cod_sites_markdown(rows).encode("utf-8")
        return StreamingResponse(
            io.BytesIO(md_bytes),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="cod_hunter_sites.md"'},
        )

    @fastapi_app.post("/api/cod-hunter/cleanup-junk")
    @fastapi_app.post("/api/cod/cleanup-junk")
    async def cleanup_cod_junk_endpoint(
        req: Optional[CodCleanupRequest] = None,
        dry_run: Optional[bool] = Query(default=None),
        delete: Optional[bool] = Query(default=None),
    ) -> dict[str, Any]:
        payload = req or CodCleanupRequest()
        eff_dry_run = payload.dry_run if dry_run is None else bool(dry_run)
        eff_delete = payload.delete if delete is None else bool(delete)
        return cleanup_cod_sites_junk(
            state.settings.DB_PATH,
            dry_run=eff_dry_run,
            delete=eff_delete,
        )

    fastapi_app.state.app_state = state
    return SpyPrefixMiddleware(fastapi_app, prefix="/spy")


app = create_app()
