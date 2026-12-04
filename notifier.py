import html
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import telegram

from config import AnalyzedProductReport, Settings, get_settings, infer_cod_category
from tyver_client import classify_ua_cod_junk

logger = logging.getLogger(__name__)

_CSV_COLUMNS = [
    "ad_id",
    "source",
    "page_name",
    "countries",
    "days_running",
    "active_ad_sets",
    "landing_url",
    "platform",
    "product_title",
    "offer_price",
    "offer_currency",
    "retail_price_usd",
    "product_image_url",
    "best_supplier_name",
    "best_supplier_url",
    "wholesale_price_rmb",
    "wholesale_price_usd",
    "supplier_rating",
    "supplier_moq",
    "shipping_cost_est_usd",
    "est_cpa_usd",
    "net_margin_usd",
    "profitability_index",
    "is_winner",
    "analyzed_at",
]


def format_winner_alert(product: AnalyzedProductReport) -> str:
    """Format a Telegram HTML alert for a winning product report."""
    title = html.escape(product.landing.title or "Unnamed Product")
    platform = html.escape(product.landing.platform)
    countries = ", ".join(product.ad.countries) if product.ad.countries else "N/A"
    image_url = html.escape(product.landing.image_url or product.ad.ad_creative_image_url or "N/A")

    if product.landing.price is not None and product.landing.currency:
        retail_orig = f"{product.landing.price:.2f} {html.escape(product.landing.currency)}"
    else:
        retail_orig = "N/A"
    retail_usd = f"${product.margin.retail_price_usd:.2f}"

    supplier = product.best_supplier or (product.suppliers[0] if product.suppliers else None)
    if supplier is not None:
        wholesale_str = f"¥{supplier.wholesale_price_rmb:.2f} RMB (${supplier.wholesale_price_usd:.2f})"
        rating_str = f"{supplier.rating:.1f}" if supplier.rating is not None else "N/A"
        supplier_meta = f"Rating: {rating_str} | MOQ: {supplier.moq}"
        supplier_link = f'<a href="{html.escape(supplier.product_url)}">1688 Supplier</a>'
    else:
        wholesale_str = f"${product.margin.china_wholesale_price_usd:.2f}"
        supplier_meta = "No supplier link"
        supplier_link = "1688 Supplier: N/A"

    ad_link = (
        f'<a href="{html.escape(product.ad.ad_creative_image_url)}">Ad Creative</a>'
        if product.ad.ad_creative_image_url
        else "Ad Creative: N/A"
    )
    landing_link = f'<a href="{html.escape(product.landing.final_url or product.landing.url)}">Target Landing Page</a>'

    return (
        f"🏆 <b>IS_WINNER: {product.margin.is_winner}</b>\n"
        f"📸 <b>{title}</b>\n"
        f"Image: {image_url}\n"
        f"Platform: {platform} | Countries: {html.escape(countries)}\n"
        f"💰 <b>Retail vs China Wholesale:</b> {retail_orig} ({retail_usd}) vs {wholesale_str}\n"
        f"📦 {supplier_meta}\n"
        f"📈 <b>Est. Net Margin:</b> ${product.margin.net_margin_usd:.2f} "
        f"(PI: {product.margin.profitability_index:.2f})\n"
        f"🔗 {ad_link} | {landing_link} | {supplier_link}"
    )


async def send_telegram_alert(
    product: AnalyzedProductReport,
    settings: Settings,
    mock: bool = False,
) -> bool:
    """Send a Telegram alert when IS_WINNER is True."""
    if not product.margin.is_winner:
        return False

    message = format_winner_alert(product)
    if mock:
        logger.info("Mock Telegram alert prepared for ad %s", product.ad.ad_id)
        return True

    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_CHAT_ID:
        logger.warning("Telegram credentials missing; skipping alert for ad %s", product.ad.ad_id)
        return False

    try:
        bot = telegram.Bot(token=settings.TELEGRAM_BOT_TOKEN)
        await bot.send_message(
            chat_id=settings.TELEGRAM_CHAT_ID,
            text=message,
            parse_mode="HTML",
        )
        return True
    except Exception as exc:
        logger.warning("Failed to send Telegram alert for ad %s: %s", product.ad.ad_id, exc)
        return False


def _flatten_report(product: AnalyzedProductReport) -> dict[str, Any]:
    """Flatten an AnalyzedProductReport into a tabular CSV row."""
    supplier = product.best_supplier or (product.suppliers[0] if product.suppliers else None)
    return {
        "ad_id": product.ad.ad_id,
        "source": product.ad.source,
        "page_name": product.ad.page_name,
        "countries": ",".join(product.ad.countries),
        "days_running": product.ad.days_running,
        "active_ad_sets": product.ad.active_ad_sets,
        "landing_url": product.landing.final_url or product.landing.url,
        "platform": product.landing.platform,
        "product_title": product.landing.title or "",
        "offer_price": product.landing.price,
        "offer_currency": product.landing.currency or "",
        "retail_price_usd": product.margin.retail_price_usd,
        "product_image_url": product.landing.image_url or "",
        "best_supplier_name": supplier.supplier_name if supplier else "",
        "best_supplier_url": supplier.product_url if supplier else "",
        "wholesale_price_rmb": supplier.wholesale_price_rmb if supplier else None,
        "wholesale_price_usd": product.margin.china_wholesale_price_usd,
        "supplier_rating": supplier.rating if supplier else None,
        "supplier_moq": supplier.moq if supplier else None,
        "shipping_cost_est_usd": product.margin.shipping_cost_est_usd,
        "est_cpa_usd": product.margin.est_cpa_usd,
        "net_margin_usd": product.margin.net_margin_usd,
        "profitability_index": product.margin.profitability_index,
        "is_winner": product.margin.is_winner,
        "analyzed_at": product.analyzed_at.isoformat(),
    }


def escape_md_cell(val: Any) -> str:
    """Sanitize a table cell for Markdown tables (strip newlines, collapse spaces, escape pipes)."""
    cleaned = re.sub(r"\s+", " ", str(val if val is not None else "")).strip()
    return cleaned.replace("|", "\\|")


def _format_price_cell(price: Any, currency: str = "") -> str:
    if price in (None, ""):
        return "-"
    try:
        num = float(price)
    except (TypeError, ValueError):
        return escape_md_cell(f"{price} {currency}".strip()) or "-"
    if num <= 0:
        return "-"
    num_str = f"{int(round(num)):,}" if abs(num - round(num)) < 1e-6 else f"{num:,.2f}"
    cur = str(currency or "").strip()
    return f"{num_str} {cur}".strip() if cur else num_str


def _format_spend_cell(spend: Any) -> str:
    try:
        num = float(spend or 0.0)
    except (TypeError, ValueError):
        return "$0"
    if num <= 0:
        return "$0"
    return f"${num:,.0f}" if num >= 10 else f"${num:,.2f}"


def _format_md_link(label: str, url: str) -> str:
    clean_url = str(url or "").strip()
    if not clean_url:
        return "-"
    if not clean_url.startswith(("http://", "https://")):
        clean_url = f"https://{clean_url.lstrip('/')}"
    clean_url = clean_url.replace(")", "%29").replace(" ", "%20")
    safe_label = escape_md_cell(label or clean_url)
    return f"[{safe_label}]({clean_url})"


def _render_markdown_table(heading: str, spend_header: str, rows: list[tuple[str, str, str, str, str]]) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# {heading}",
        "",
        f"Generated: {ts} | Total Items: {len(rows)}",
        "",
        f"| Item Name | Category | Price | {spend_header} | Link |",
        "| --- | --- | --- | --- | --- |",
    ]
    for name, category, price_str, spend_str, link_md in rows:
        lines.append(
            f"| {escape_md_cell(name) or '-'} | {escape_md_cell(category) or 'General COD'} | "
            f"{escape_md_cell(price_str) or '-'} | {escape_md_cell(spend_str) or '$0'} | {link_md} |"
        )
    if not rows:
        lines.append("| - | - | - | - | - |")
    return "\n".join(lines) + "\n"


def format_cod_sites_markdown(rows: list[dict[str, Any]]) -> str:
    """Format persistent COD hunter sites catalog rows as a clean Markdown report table."""
    formatted_rows: list[tuple[str, str, str, str, str]] = []
    for r in rows:
        if r.get("probe_status") == "filtered_junk":
            continue
        domain = str(r.get("domain") or "").strip()
        raw_url = str(r.get("landing_url") or "").strip()
        if not raw_url.startswith(("http://", "https://")):
            raw_url = f"https://{domain}/" if domain else ""
        if classify_ua_cod_junk(
            domain=domain,
            sample_url=raw_url,
            title=str(r.get("title") or ""),
            text=str(r.get("sample_ad_title") or ""),
            currency=str(r.get("currency") or ""),
            is_cod_lander=bool(r.get("is_cod_lander")),
            cod_signals=r.get("cod_signals") or [],
        ) is not None:
            continue
        item_name = str(r.get("title") or "").strip() or str(r.get("sample_ad_title") or "").strip() or domain or "-"
        category = str(r.get("category") or "").strip() or infer_cod_category(
            r.get("title", ""),
            r.get("sample_ad_title", ""),
            r.get("source_query", ""),
            domain,
            raw_url,
        )
        price_str = _format_price_cell(r.get("price"), str(r.get("currency") or ""))
        spend_str = _format_spend_cell(r.get("est_spend_14d_usd"))
        link_md = _format_md_link(domain or raw_url, raw_url)
        formatted_rows.append((item_name, category, price_str, spend_str, link_md))
    return _render_markdown_table("TovarSpy Deep COD Hunter Catalog", "Est. 14d Spend", formatted_rows)


def format_products_markdown(products: list[AnalyzedProductReport]) -> str:
    """Format analyzed product reports into a clean Markdown summary table."""
    formatted_rows: list[tuple[str, str, str, str, str]] = []
    for p in products:
        url = str(p.landing.final_url or p.landing.url or p.ad.landing_url or "").strip()
        item_name = str(p.landing.title or "").strip() or str(p.ad.page_name or "").strip() or url or p.ad.ad_id
        category = str(getattr(p, "category", "") or "").strip() or infer_cod_category(item_name, url)
        price_str = _format_price_cell(p.landing.price, str(p.landing.currency or ""))
        if price_str == "-" and p.margin.retail_price_usd > 0:
            price_str = f"${p.margin.retail_price_usd:,.2f}"
        spend_str = _format_spend_cell(p.ad.est_spend_usd)
        link_md = _format_md_link(url or item_name, url)
        formatted_rows.append((item_name, category, price_str, spend_str, link_md))
    return _render_markdown_table("TovarSpy Analyzed Offers", "Est. Spend", formatted_rows)


def export_reports(
    products: list[AnalyzedProductReport],
    output_dir: str | Path,
    base_name: str = "spy_report",
) -> dict[str, str]:
    """Export analyzed product reports to CSV, JSON, and Markdown."""
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    csv_path = out_path / f"{base_name}.csv"
    json_path = out_path / f"{base_name}.json"
    md_path = out_path / f"{base_name}.md"

    rows = [_flatten_report(p) for p in products]
    df = pd.DataFrame(rows, columns=_CSV_COLUMNS)
    df.to_csv(csv_path, index=False)

    json_payload = [p.model_dump(mode="json") for p in products]
    json_path.write_text(json.dumps(json_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md_path.write_text(format_products_markdown(products), encoding="utf-8")

    return {"csv": str(csv_path), "json": str(json_path), "md": str(md_path)}


def resolve_salesdrive_endpoint(cfg: Settings) -> str:
    """Resolve the SalesDrive /handler/ URL from SALESDRIVE_ENDPOINT or SALESDRIVE_DOMAIN."""
    raw_ep = (cfg.SALESDRIVE_ENDPOINT or "").strip()
    if raw_ep:
        if "://" not in raw_ep:
            raw_ep = f"https://{raw_ep}"
        trimmed = raw_ep.rstrip("/")
        if trimmed.endswith(".salesdrive.me"):
            return f"{trimmed}/handler/"
        return raw_ep

    raw_dom = (cfg.SALESDRIVE_DOMAIN or "").strip()
    if not raw_dom:
        return ""
    clean_dom = re.sub(r"^https?://", "", raw_dom, flags=re.IGNORECASE).split("/")[0]
    clean_dom = re.sub(r"\.salesdrive\.me$", "", clean_dom, flags=re.IGNORECASE).strip()
    if not clean_dom:
        return ""
    return f"https://{clean_dom}.salesdrive.me/handler/"


_SET_TOTALS_L1: dict[tuple[str, int], float] = {
    ("la03", 1): 290.0,
    ("la03", 2): 551.0,
    ("la03", 3): 783.0,
    ("la03", 4): 986.0,
    ("fae3920", 1): 340.0,
    ("fae3920", 2): 646.0,
    ("fae3920", 3): 918.0,
    ("fae3920", 4): 1156.0,
}


def parse_bundle_products(landing: str, bundle: str, cfg: Settings) -> list[dict[str, Any]]:
    """Map landing id and selected bundle text into SalesDrive line-item dictionaries."""
    clean_landing = str(landing or "").strip()
    clean_bundle = str(bundle or "").strip()
    lower = clean_bundle.lower()

    if clean_landing == "2":
        if "powerbank" in lower or "a17" in lower or "2 690" in lower or "2690" in lower:
            return [
                {
                    "id": cfg.SALESDRIVE_PRODUCT_VEST,
                    "name": "Жилет з електропідігрівом 9 зон (OneSize)",
                    "costPerItem": 1490.0,
                    "amount": 1,
                },
                {
                    "id": cfg.SALESDRIVE_PRODUCT_POWERBANK_A17,
                    "name": "Павербанк A17 40 000 mAh LED дисплей",
                    "costPerItem": 1200.0,
                    "amount": 1,
                },
            ]
        fallback_name = (
            "Жилет з електропідігрівом 9 зон (OneSize)"
            if clean_bundle
            else "Жилет з електропідігрівом 9 зон OneSize (уточнити чи з Powerbank)"
        )
        return [
            {
                "id": cfg.SALESDRIVE_PRODUCT_VEST,
                "name": fallback_name,
                "costPerItem": 1490.0,
                "amount": 1,
            }
        ]

    # Landing 1: Emergency E27 LED Lamps
    if "мікс" in lower or ("2x15w" in lower and "2x20w" in lower) or ("2×15" in lower and "2×20" in lower):
        return [
            {
                "id": cfg.SALESDRIVE_PRODUCT_LA03,
                "name": "Акумуляторна LED лампа LA-03 15Вт E27 (-15%)",
                "costPerItem": 246.5,
                "amount": 2,
            },
            {
                "id": cfg.SALESDRIVE_PRODUCT_FAE3920,
                "name": "Аварійна LED лампа FAE-3920 20Вт 5000mAh (-15%)",
                "costPerItem": 289.0,
                "amount": 2,
            },
        ]

    if not clean_bundle:
        return [
            {
                "id": cfg.SALESDRIVE_PRODUCT_LA03,
                "name": "Акумуляторні LED лампи E27 (уточнити модель/кількість)",
                "costPerItem": 290.0,
                "amount": 1,
            }
        ]

    is_fae = "fae-3920" in lower or "20w" in lower or "20 вт" in lower
    model_key = "fae3920" if is_fae else "la03"
    pid = cfg.SALESDRIVE_PRODUCT_FAE3920 if is_fae else cfg.SALESDRIVE_PRODUCT_LA03
    pname = (
        "Аварійна LED лампа FAE-3920 20Вт 5000mAh E27"
        if is_fae
        else "Акумуляторна LED лампа LA-03 15Вт E27"
    )
    qty_match = re.search(r"(\d+)\s*шт", lower)
    amount = max(1, int(qty_match.group(1))) if qty_match else 1
    if (model_key, amount) in _SET_TOTALS_L1:
        unit_cost = round(_SET_TOTALS_L1[(model_key, amount)] / amount, 2)
    else:
        base = 340.0 if is_fae else 290.0
        discount = 0.85 if amount >= 4 else (0.90 if amount == 3 else (0.95 if amount == 2 else 1.0))
        unit_cost = round(base * discount, 2)
    return [
        {
            "id": pid,
            "name": pname,
            "costPerItem": unit_cost,
            "amount": amount,
        }
    ]


async def send_order_to_salesdrive(
    order: dict[str, Any],
    utm: dict[str, str] | None = None,
    settings: Settings | None = None,
) -> dict[str, str]:
    """Send a landing page COD order to SalesDrive.ua /handler/ API safely."""
    active_settings = settings or get_settings()
    endpoint = resolve_salesdrive_endpoint(active_settings)
    api_key = (active_settings.SALESDRIVE_API_KEY or "").strip()
    if not endpoint or not api_key:
        return {"status": "skipped", "crm_order_id": "", "error": ""}

    clean_utm = {k: str(v).strip() for k, v in (utm or {}).items() if str(v or "").strip()}
    landing = str(order.get("landing") or "1").strip()
    bundle = str(order.get("bundle") or "").strip()
    products = parse_bundle_products(landing, bundle, active_settings)

    comment_parts = [f"Лендінг /{landing}"]
    comment_parts.append(f"Комплект: {bundle}" if bundle else "Комплект не вибрано — уточнити при дзвінку")
    if clean_utm.get("fbclid"):
        comment_parts.append(f"fbclid={clean_utm['fbclid']}")

    sajt_host = (active_settings.SALESDRIVE_SAJT or "salmusart.com").strip().rstrip("/")
    payload: dict[str, Any] = {
        "form": api_key,
        "getResultData": 1,
        "fName": str(order.get("name") or "").strip(),
        "phone": str(order.get("phone") or "").strip(),
        "products": products,
        "comment": " | ".join(comment_parts),
        "sajt": f"{sajt_host}/{landing}",
        "externalId": str(order.get("id") or ""),
    }
    for src_key, sd_key in (
        ("utm_source", "prodex24source"),
        ("utm_medium", "prodex24medium"),
        ("utm_campaign", "prodex24campaign"),
        ("utm_content", "prodex24content"),
        ("utm_term", "prodex24term"),
    ):
        if clean_utm.get(src_key):
            payload[sd_key] = clean_utm[src_key]

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                endpoint,
                json=payload,
                headers={
                    "Form-Api-Key": api_key,
                    "Content-Type": "application/json",
                },
            )
        resp.raise_for_status()
        body = resp.json() if resp.content else {}
        if isinstance(body, dict) and body.get("success") is False:
            err_msg = str(body.get("message") or body.get("error") or "SalesDrive returned success=false")[:300]
            logger.warning("SalesDrive rejected order %s: %s", order.get("id"), err_msg)
            return {"status": "error", "crm_order_id": "", "error": err_msg}

        data_obj = body.get("data") if isinstance(body, dict) else {}
        crm_id = ""
        if isinstance(data_obj, dict) and data_obj.get("orderId") is not None:
            crm_id = str(data_obj["orderId"])
        return {"status": "sent", "crm_order_id": crm_id, "error": ""}
    except Exception as exc:
        logger.warning("Failed to send order %s to SalesDrive: %s", order.get("id"), exc)
        return {"status": "error", "crm_order_id": "", "error": str(exc)[:300]}


async def send_order_telegram_alert(
    order: dict[str, Any],
    settings: Settings | None = None,
) -> bool:
    """Send a Telegram HTML notification for a new landing page COD order."""
    active_settings = settings or get_settings()
    if not active_settings.TELEGRAM_BOT_TOKEN or not active_settings.TELEGRAM_CHAT_ID:
        return False

    landing_label = html.escape(str(order.get("landing") or ""))
    name_label = html.escape(str(order.get("name") or ""))
    phone_label = html.escape(str(order.get("phone") or ""))
    raw_bundle = str(order.get("bundle") or "").strip()
    bundle_label = html.escape(raw_bundle) if raw_bundle else "Не вибрано (уточнити при дзвінку)"
    order_id = html.escape(str(order.get("id") or ""))
    created_at = html.escape(str(order.get("created_at") or ""))

    utm_line = ""
    raw_utm = order.get("utm_json")
    if raw_utm:
        try:
            parsed_utm = json.loads(raw_utm) if isinstance(raw_utm, str) else raw_utm
            if isinstance(parsed_utm, dict):
                pairs = [f"{k}={v}" for k, v in parsed_utm.items() if v]
                if pairs:
                    utm_line = f"\n🏷 <b>UTM:</b> <code>{html.escape(', '.join(pairs)[:220])}</code>"
        except Exception:
            pass

    message = (
        f"🛒 <b>Нове замовлення #{order_id}</b> (<code>/{landing_label}</code>)\n"
        f"👤 <b>Ім'я:</b> {name_label}\n"
        f"📞 <b>Телефон:</b> <code>{phone_label}</code>\n"
        f"📦 <b>Комплект:</b> {bundle_label}{utm_line}\n"
        f"🕒 {created_at}"
    )

    try:
        bot = telegram.Bot(token=active_settings.TELEGRAM_BOT_TOKEN)
        await bot.send_message(
            chat_id=active_settings.TELEGRAM_CHAT_ID,
            text=message,
            parse_mode="HTML",
        )
        return True
    except Exception as exc:
        logger.warning("Failed to send Telegram alert for order %s: %s", order.get("id"), exc)
        return False
