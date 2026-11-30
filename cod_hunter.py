import asyncio
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import httpx

from config import MAX_AD_AGE_DAYS, MIN_DURATION_DAYS, Settings, get_httpx_proxy, get_settings
from landing_parser import fetch_landing_page_fast
from storage import get_cod_catalog_stats, list_cod_sites, upsert_cod_site
from tyver_client import (
    _CYRILLIC_RE,
    _UA_COD_TEXT_HINT_RE,
    _is_known_ua_host,
    _is_ua_domain,
    _normalize_store_key,
    build_cod_expansion_specs,
    classify_ua_cod_junk,
    estimate_ad_spend_usd,
    extract_registrable_root_domain,
    fetch_crtsh_subdomains,
    fetch_tyver_creatives_paginated,
    is_dropship_url_pattern,
    is_ecom_store_candidate,
)

logger = logging.getLogger(__name__)

_INFRA_SUBDOMAIN_PREFIXES: frozenset[str] = frozenset({
    "www", "mail", "cpanel", "webmail", "autodiscover", "ns1", "ns2",
    "smtp", "imap", "pop", "ftp", "cdn", "api", "admin", "whm",
})


def _extract_fbpixel(url: str) -> str:
    """Extract numeric Meta pixel ID from query parameters such as ?fbpixel=12345."""
    parsed = urlparse((url or "").strip())
    qs = parse_qs(parsed.query)
    for key in ("fbpixel", "pixel", "fb_pixel", "px"):
        vals = qs.get(key)
        if vals and vals[0].strip().isdigit():
            return vals[0].strip()
    return ""


def _extract_tld(root_domain: str) -> str:
    """Return canonical TLD suffix (.com.ua or .shop/.site/etc.) for a root domain."""
    clean = (root_domain or "").strip().lower()
    if not clean or "." not in clean:
        return ""
    for suffix in (".com.ua", ".in.ua", ".kyiv.ua", ".kiev.ua", ".net.ua", ".org.ua", ".pp.ua"):
        if clean.endswith(suffix):
            return suffix
    return "." + clean.rsplit(".", 1)[-1]


def _spec_label(sq: str, cta: Optional[list[str]], in_link: Optional[str]) -> str:
    parts: list[str] = []
    if in_link:
        parts.append(f"in_link:{in_link}")
    if sq:
        parts.append(f"q:{sq}")
    if cta:
        parts.append("cta:shop")
    return " ".join(parts) or "broad_ua"


class DeepCodHunter:
    """Rate-limit-safe background crawler discovering hundreds of UA COD dropship websites into SQLite."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        db_path: Optional[str | Path] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.db_path: str | Path = db_path or self.settings.DB_PATH
        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task[dict[str, Any]]] = None
        self.running: bool = False
        self.started_at: Optional[str] = None
        self.finished_at: Optional[str] = None
        self.phase: str = "idle"
        self.queries_done: int = 0
        self.queries_total: int = 0
        self.ads_scanned: int = 0
        self.unique_domains_run: int = 0
        self.crtsh_subdomains_found: int = 0
        self.probed_count: int = 0
        self.confirmed_cod_run: int = 0
        self.last_error: Optional[str] = None

    def stop(self) -> None:
        """Request graceful stop between crawler steps."""
        self._stop_event.set()

    def get_status(self) -> dict[str, Any]:
        """Return live hunter progress and persistent SQLite COD catalog statistics."""
        return {
            "running": self.running,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "phase": self.phase,
            "queries_done": self.queries_done,
            "queries_total": self.queries_total,
            "ads_scanned": self.ads_scanned,
            "unique_domains_run": self.unique_domains_run,
            "crtsh_subdomains_found": self.crtsh_subdomains_found,
            "probed_count": self.probed_count,
            "confirmed_cod_run": self.confirmed_cod_run,
            "last_error": self.last_error,
            "catalog_stats": get_cod_catalog_stats(self.db_path),
        }

    def start_background(self, **kwargs: Any) -> bool:
        """Launch DeepCodHunter.run() as an asyncio background task if not already running."""
        if self.running and self._task is not None and not self._task.done():
            return False
        self._task = asyncio.create_task(self.run(**kwargs))
        return True

    async def _phase1_tyver_expansion(
        self,
        http_client: httpx.AsyncClient,
        *,
        api_key: str,
        seeds: Optional[list[str]],
        country: str,
        min_days: int,
        max_age_days: int,
        max_pages_per_spec: int,
        max_specs: int,
        query_delay_sec: float,
    ) -> dict[str, dict[str, Any]]:
        since_date = (date.today() - timedelta(days=max(min_days, max_age_days))).isoformat()
        specs = build_cod_expansion_specs(seed_urls_or_domains=seeds)[: max(1, int(max_specs))]
        self.queries_total = len(specs)
        self.phase = "phase1_tyver_expansion"

        discovered: dict[str, dict[str, Any]] = {}
        for idx, (sq, cta, in_link) in enumerate(specs):
            if self._stop_event.is_set():
                break
            if idx > 0 and query_delay_sec > 0:
                await asyncio.sleep(query_delay_sec)

            res = await fetch_tyver_creatives_paginated(
                api_key=api_key,
                max_pages=max_pages_per_spec,
                mode="ecom_ua",
                query=sq,
                countries=[country],
                activity_days_amount_gte=max(1, min_days),
                activity_days_amount_lte=max(min_days, max_age_days),
                creation_date_gte=since_date,
                cta=cta,
                in_link=in_link,
                sort="activity_days_amount",
                page_size=60,
                client=http_client,
            )
            self.queries_done += 1
            if not res.get("ok"):
                err = str(res.get("error") or "")
                if err:
                    self.last_error = err
                continue

            source_lbl = _spec_label(sq, cta, in_link)
            items = res.get("items") or []
            self.ads_scanned += len(items)
            self._ingest_tyver_items(items, source_lbl, discovered)

        return discovered

    def _ingest_tyver_items(
        self,
        items: list[dict[str, Any]],
        source_lbl: str,
        discovered: dict[str, dict[str, Any]],
    ) -> None:
        batch_seen_ids: set[str] = set()
        for item in items:
            if not is_ecom_store_candidate(item):
                continue
            landing_url = str(item.get("landing_url") or "").strip()
            domain_key = _normalize_store_key(landing_url)
            if not domain_key:
                continue
            host_only = domain_key.split("/", 1)[0]
            if not _is_ua_domain(host_only) and not _is_known_ua_host(host_only):
                ad_copy = f"{item.get('title') or ''} {item.get('text') or ''}".strip()
                if not (_CYRILLIC_RE.search(ad_copy) or _UA_COD_TEXT_HINT_RE.search(f"{ad_copy} {landing_url}")):
                    continue
            cid = str(item.get("id") or "")
            root = extract_registrable_root_domain(landing_url)
            tld = _extract_tld(root)
            days = max(0, int(item.get("activity_days") or 0))
            impr = int(item.get("impressions") or 0) if isinstance(item.get("impressions"), (int, float)) else 0
            fb_pixel = _extract_fbpixel(landing_url)
            clean_url = landing_url.split("?")[0] if not fb_pixel else landing_url

            rec = discovered.get(domain_key)
            if rec is None:
                rec = {
                    "domain": domain_key,
                    "root_domain": root,
                    "tld": tld,
                    "landing_url": clean_url,
                    "ad_count": 0,
                    "max_active_days": days,
                    "cum_days": 0,
                    "total_impr": 0,
                    "sample_ad_url": landing_url,
                    "sample_ad_title": str(item.get("title") or "")[:160],
                    "fb_pixel": fb_pixel,
                    "source_query": source_lbl,
                    "image_url": str(item.get("thumbnail_url") or item.get("image_url") or ""),
                    "_cids": set(),
                }
                discovered[domain_key] = rec
            if not cid or cid not in rec["_cids"]:
                if cid:
                    rec["_cids"].add(cid)
                rec["ad_count"] += 1
                rec["cum_days"] += days
                rec["total_impr"] += impr
            if days > rec["max_active_days"]:
                rec["max_active_days"] = days
            if fb_pixel and not rec["fb_pixel"]:
                rec["fb_pixel"] = fb_pixel
            if not rec["image_url"] and (item.get("thumbnail_url") or item.get("image_url")):
                rec["image_url"] = str(item.get("thumbnail_url") or item.get("image_url") or "")
            if cid:
                batch_seen_ids.add(cid)

        for rec in discovered.values():
            spend, _ = estimate_ad_spend_usd(rec["cum_days"], rec["total_impr"])
            saved = upsert_cod_site(
                {
                    "domain": rec["domain"],
                    "root_domain": rec["root_domain"],
                    "tld": rec["tld"],
                    "landing_url": rec["landing_url"],
                    "ad_count": rec["ad_count"],
                    "max_active_days": rec["max_active_days"],
                    "sample_ad_url": rec["sample_ad_url"],
                    "sample_ad_title": rec["sample_ad_title"],
                    "fb_pixel": rec["fb_pixel"],
                    "source_query": rec["source_query"],
                    "image_url": rec["image_url"],
                    "est_spend_14d_usd": spend,
                    "est_spend_total_usd": spend,
                },
                db_path=self.db_path,
            )
        self.unique_domains_run = len(discovered)

    async def _phase2_farm_expansion(
        self,
        http_client: httpx.AsyncClient,
        discovered: dict[str, dict[str, Any]],
        *,
        seeds: Optional[list[str]],
        api_key: str,
        country: str,
        min_days: int,
        max_age_days: int,
        crtsh_delay_sec: float,
        max_farms: int = 15,
    ) -> None:
        self.phase = "phase2_farm_expansion"
        farm_counts: dict[str, int] = {}
        for rec in discovered.values():
            root = rec.get("root_domain") or ""
            if root and (is_dropship_url_pattern(rec["landing_url"]) or rec.get("fb_pixel")):
                farm_counts[root] = farm_counts.get(root, 0) + max(1, int(rec.get("ad_count") or 1))
        for entry in (seeds or []):
            root = extract_registrable_root_domain(entry)
            if root:
                farm_counts[root] = farm_counts.get(root, 0) + 5

        top_farms = [f for f, _ in sorted(farm_counts.items(), key=lambda kv: kv[1], reverse=True)][:max_farms]
        queried_roots = {
            rec["source_query"].split(":", 1)[1]
            for rec in discovered.values()
            if rec.get("source_query", "").startswith("in_link:")
        }
        since_date = (date.today() - timedelta(days=max(min_days, max_age_days))).isoformat()

        for idx, root in enumerate(top_farms):
            if self._stop_event.is_set():
                break
            if idx > 0 and crtsh_delay_sec > 0:
                await asyncio.sleep(crtsh_delay_sec)
            subs = await fetch_crtsh_subdomains(root, client=http_client)
            for sub in subs:
                first_label = sub.split(".", 1)[0].lower()
                if first_label in _INFRA_SUBDOMAIN_PREFIXES or sub in discovered:
                    continue
                self.crtsh_subdomains_found += 1
                discovered[sub] = {
                    "domain": sub,
                    "root_domain": root,
                    "tld": _extract_tld(root),
                    "landing_url": f"https://{sub}/",
                    "ad_count": 0,
                    "max_active_days": 0,
                    "cum_days": 0,
                    "total_impr": 0,
                    "sample_ad_url": "",
                    "sample_ad_title": "",
                    "fb_pixel": "",
                    "source_query": f"crt.sh:{root}",
                    "image_url": "",
                    "_cids": set(),
                }
                upsert_cod_site(
                    {
                        "domain": sub,
                        "root_domain": root,
                        "tld": _extract_tld(root),
                        "landing_url": f"https://{sub}/",
                        "source_query": f"crt.sh:{root}",
                    },
                    db_path=self.db_path,
                )

            # Sweep newly discovered multi-subdomain root farms on Tyver if not already queried in Phase 1
            if api_key and root not in queried_roots and len(discovered) < 400:
                queried_roots.add(root)
                res = await fetch_tyver_creatives_paginated(
                    api_key=api_key,
                    max_pages=1,
                    mode="ecom_ua",
                    query="",
                    countries=[country],
                    activity_days_amount_gte=max(1, min_days),
                    activity_days_amount_lte=max(min_days, max_age_days),
                    creation_date_gte=since_date,
                    in_link=root,
                    sort="activity_days_amount",
                    page_size=60,
                    client=http_client,
                )
                if res.get("ok") and (res.get("items") or []):
                    self.ads_scanned += len(res["items"])
                    self._ingest_tyver_items(res["items"], f"in_link:{root}", discovered)

        self.unique_domains_run = len(discovered)

    async def _phase3_probe_landings(
        self,
        http_client: httpx.AsyncClient,
        *,
        max_probes: int,
    ) -> None:
        self.phase = "phase3_http_probe"
        all_rows = list_cod_sites(self.db_path, limit=max(500, max_probes * 2))
        unprobed = [r for r in all_rows if r.get("probe_status") == "unprobed"][: max(0, int(max_probes))]
        if not unprobed:
            return

        sem = asyncio.Semaphore(4)

        async def _probe_one(row: dict[str, Any]) -> None:
            if self._stop_event.is_set():
                return
            async with sem:
                if self._stop_event.is_set():
                    return
                target_url = row.get("landing_url") or f"https://{row['domain']}"
                fallback_img = row.get("image_url") or None
                try:
                    parsed = await fetch_landing_page_fast(
                        target_url,
                        client=http_client,
                        timeout_s=7.0,
                        allow_browser=False,
                        fallback_image_url=fallback_img,
                    )
                    self.probed_count += 1
                    final_url = parsed.final_url or target_url
                    is_cod = bool(parsed.is_cod_lander and not parsed.is_generic_catalog)
                    junk_reason = classify_ua_cod_junk(
                        domain=row["domain"],
                        sample_url=final_url,
                        title=parsed.title or "",
                        text=row.get("sample_ad_title") or "",
                        currency=parsed.currency or "",
                        cms_or_platform=parsed.platform,
                        is_cod_lander=is_cod,
                        cod_signals=parsed.cod_signals or [],
                    )
                    if junk_reason is not None:
                        status = "filtered_junk"
                        is_cod = False
                    elif not parsed.title:
                        status = "unreachable"
                    elif is_cod:
                        status = "ok"
                        self.confirmed_cod_run += 1
                    else:
                        status = "non_cod"

                    upsert_cod_site(
                        {
                            "domain": row["domain"],
                            "landing_url": final_url,
                            "is_cod_lander": is_cod,
                            "cod_score": int(parsed.cod_score or 0),
                            "cod_signals": parsed.cod_signals or [],
                            "title": parsed.title or "",
                            "price": parsed.price,
                            "currency": parsed.currency or "",
                            "image_url": parsed.image_url or fallback_img or "",
                            "probe_status": status,
                        },
                        db_path=self.db_path,
                    )
                except Exception:
                    self.probed_count += 1
                    upsert_cod_site(
                        {"domain": row["domain"], "probe_status": "unreachable"},
                        db_path=self.db_path,
                    )

        await asyncio.gather(*(_probe_one(r) for r in unprobed))

    async def run(
        self,
        *,
        seeds: Optional[list[str]] = None,
        country: str = "UA",
        min_days: int = MIN_DURATION_DAYS,
        max_age_days: int = MAX_AD_AGE_DAYS,
        max_pages_per_spec: int = 3,
        max_specs: int = 25,
        max_probes: int = 120,
        include_crtsh: bool = True,
        query_delay_sec: float = 1.2,
        crtsh_delay_sec: float = 1.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> dict[str, Any]:
        """Execute 3-phase background COD discovery (Tyver -> Root Farms/crt.sh -> HTTP DNA Probe)."""
        self._stop_event.clear()
        self.running = True
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.finished_at = None
        self.phase = "starting"
        self.queries_done = 0
        self.queries_total = 0
        self.ads_scanned = 0
        self.unique_domains_run = 0
        self.crtsh_subdomains_found = 0
        self.probed_count = 0
        self.confirmed_cod_run = 0
        self.last_error = None

        api_key = (self.settings.TYVER_API_KEY or "").strip()
        target_country = (country or "UA").strip().upper()
        proxy = get_httpx_proxy(self.settings)

        async def _execute(http_client: httpx.AsyncClient) -> None:
            discovered: dict[str, dict[str, Any]] = {}
            if api_key:
                discovered = await self._phase1_tyver_expansion(
                    http_client,
                    api_key=api_key,
                    seeds=seeds,
                    country=target_country,
                    min_days=min_days,
                    max_age_days=max_age_days,
                    max_pages_per_spec=max_pages_per_spec,
                    max_specs=max_specs,
                    query_delay_sec=query_delay_sec,
                )
            else:
                self.last_error = "TYVER_API_KEY is not configured; running seed/crt.sh farm expansion only."

            if not self._stop_event.is_set() and include_crtsh:
                await self._phase2_farm_expansion(
                    http_client,
                    discovered,
                    seeds=seeds,
                    api_key=api_key,
                    country=target_country,
                    min_days=min_days,
                    max_age_days=max_age_days,
                    crtsh_delay_sec=crtsh_delay_sec,
                )

            if not self._stop_event.is_set() and max_probes > 0:
                await self._phase3_probe_landings(http_client, max_probes=max_probes)

        try:
            if client is not None:
                await _execute(client)
            else:
                async with httpx.AsyncClient(timeout=15.0, proxy=proxy, follow_redirects=True) as owned:
                    await _execute(owned)
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("DeepCodHunter encountered an error: %s", exc)
        finally:
            self.phase = "stopped" if self._stop_event.is_set() else "complete"
            self.finished_at = datetime.now(timezone.utc).isoformat()
            self.running = False

        return self.get_status()
