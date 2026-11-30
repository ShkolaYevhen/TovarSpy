import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from fastapi.testclient import TestClient

from cod_hunter import DeepCodHunter
from config import LandingPageData, Settings, infer_cod_category
from storage import cleanup_cod_sites_junk, get_cod_catalog_stats, init_db, list_cod_sites, upsert_cod_site
from web_app import create_app


class TestCodHunterAndStorage(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "hunter.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_storage_cod_sites_upsert_merge_filtering_and_stats(self) -> None:
        first = upsert_cod_site(
            {
                "domain": "massgun.domely.com.ua",
                "root_domain": "domely.com.ua",
                "tld": ".com.ua",
                "landing_url": "https://massgun.domely.com.ua/",
                "ad_count": 5,
                "max_active_days": 8,
                "fb_pixel": "1586287526339410",
                "source_query": "in_link:domely.com.ua",
                "est_spend_14d_usd": 160.0,
            },
            db_path=self.db_path,
        )
        self.assertEqual(first["ad_count"], 5)
        self.assertEqual(first["probe_status"], "unprobed")

        # Subsequent upsert preserves first_seen_at & higher ad_count while merging probe details
        merged = upsert_cod_site(
            {
                "domain": "massgun.domely.com.ua",
                "ad_count": 3,
                "max_active_days": 11,
                "is_cod_lander": True,
                "cod_score": 100,
                "cod_signals": ["cod_order_form", "ua_cod_markers"],
                "title": "Перкусійний масажер",
                "price": 268.0,
                "currency": "UAH",
                "image_url": "https://massgun.domely.com.ua/images/og.jpg",
                "probe_status": "ok",
            },
            db_path=self.db_path,
        )
        self.assertEqual(merged["first_seen_at"], first["first_seen_at"])
        self.assertEqual(merged["ad_count"], 5)
        self.assertEqual(merged["max_active_days"], 11)
        self.assertTrue(merged["is_cod_lander"])
        self.assertEqual(merged["cod_score"], 100)
        self.assertEqual(merged["cod_signals"], ["cod_order_form", "ua_cod_markers"])
        self.assertEqual(merged["fb_pixel"], "1586287526339410")

        upsert_cod_site(
            {
                "domain": "ikorkaa.website",
                "root_domain": "ikorkaa.website",
                "tld": ".website",
                "ad_count": 4,
                "is_cod_lander": False,
                "probe_status": "non_cod",
            },
            db_path=self.db_path,
        )

        self.assertEqual(len(list_cod_sites(self.db_path, cod_only=True)), 1)
        self.assertEqual(len(list_cod_sites(self.db_path, tld="website")), 1)
        self.assertEqual(len(list_cod_sites(self.db_path, search="158628")), 1)

        stats = get_cod_catalog_stats(self.db_path)
        self.assertEqual(stats["total_sites"], 2)
        self.assertEqual(stats["confirmed_cod_sites"], 1)
        self.assertEqual(stats["root_farms"], 2)
        self.assertEqual(stats["total_ads_seen"], 9)
        self.assertEqual(stats["by_tld"][".com.ua"], 1)

    async def test_deep_cod_hunter_end_to_end_and_stop(self) -> None:
        settings = Settings(_env_file=None, DB_PATH=str(self.db_path), TYVER_API_KEY="tyv_test_hunter")
        hunter = DeepCodHunter(settings=settings, db_path=self.db_path)

        def mock_handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            if "api.tyver.io" in host:
                cur = request.url.params.get("cursor")
                if not cur:
                    return httpx.Response(
                        200,
                        json={
                            "data": {
                                "items": [
                                    {
                                        "provider_id": "a1",
                                        "activity_days_amount": 7,
                                        "link_titles": ["Секатор DeWALT"],
                                        "target_url": "https://dewalt-sekator.pokupon.site/?fbpixel=1125865133133451",
                                        "domain": "dewalt-sekator.pokupon.site",
                                        "media": [{"content_type": "image/jpeg", "compressed_image_url": "https://cdn.test/1.jpg"}],
                                    },
                                    {
                                        "provider_id": "a_mkt",
                                        "activity_days_amount": 10,
                                        "link_titles": ["Rozetka Item"],
                                        "target_url": "https://rozetka.com.ua/p999/",
                                        "domain": "rozetka.com.ua",
                                    },
                                ],
                                "cursor": "next-p",
                                "total": 2,
                            }
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "items": [
                                {
                                    "provider_id": "a2",
                                    "activity_days_amount": 9,
                                    "link_titles": ["Ікра"],
                                    "target_url": "https://ikornik.fun/?fbpixel=99887766",
                                    "domain": "ikornik.fun",
                                }
                            ],
                            "cursor": None,
                            "total": 2,
                        }
                    },
                )
            return httpx.Response(404)

        async def fake_probe(url: str, **_kwargs) -> LandingPageData:
            if "pokupon.site" in url or "ikornik.fun" in url or "sister." in url:
                return LandingPageData(
                    url=url,
                    final_url=url,
                    title="Реальний COD товар",
                    price=899.0,
                    currency="UAH",
                    image_url="https://img.test/cod.jpg",
                    is_cod_lander=True,
                    cod_score=90,
                    cod_signals=["cod_order_form", "ua_cod_markers"],
                    is_generic_catalog=False,
                )
            return LandingPageData(url=url, final_url=url, title="Other", is_cod_lander=False)

        with (
            patch(
                "cod_hunter.fetch_crtsh_subdomains",
                new=AsyncMock(side_effect=lambda root, **kw: ["mail.pokupon.site", "sister.pokupon.site"] if "pokupon.site" in root else []),
            ),
            patch("cod_hunter.fetch_landing_page_fast", new=AsyncMock(side_effect=fake_probe)),
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
                status = await hunter.run(
                    seeds=["https://dewalt-sekator.pokupon.site/?fbpixel=1125865133133451"],
                    max_pages_per_spec=2,
                    max_specs=2,
                    max_probes=20,
                    query_delay_sec=0.0,
                    crtsh_delay_sec=0.0,
                    client=client,
                )

        self.assertFalse(status["running"])
        self.assertEqual(status["phase"], "complete")
        self.assertEqual(status["crtsh_subdomains_found"], 1)  # mail.pokupon.site skipped!
        self.assertGreaterEqual(status["confirmed_cod_run"], 3)

        rows = list_cod_sites(self.db_path)
        domains = {r["domain"]: r for r in rows}
        self.assertNotIn("rozetka.com.ua", domains)
        self.assertIn("dewalt-sekator.pokupon.site", domains)
        self.assertEqual(domains["dewalt-sekator.pokupon.site"]["fb_pixel"], "1125865133133451")
        self.assertIn("ikornik.fun", domains)
        self.assertIn("sister.pokupon.site", domains)
        self.assertEqual(domains["sister.pokupon.site"]["source_query"], "crt.sh:pokupon.site")

    async def test_deep_cod_hunter_filters_non_ua_shopify_gaza_and_marks_filtered_junk_on_probe(self) -> None:
        settings = Settings(_env_file=None, DB_PATH=str(self.db_path), TYVER_API_KEY="tyv_test_hunter")
        hunter = DeepCodHunter(settings=settings, db_path=self.db_path)

        def mock_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "items": [
                            {
                                "provider_id": "gaza-1",
                                "activity_days_amount": 10,
                                "link_titles": ["Help Provide Food in Gaza"],
                                "countries": ["UA"],
                                "target_url": "https://ejabh.fund/en/campaigns/help-provide-food-in-gaza",
                            },
                            {
                                "provider_id": "shopify-1",
                                "activity_days_amount": 10,
                                "link_titles": ["Alcantara Pouch"],
                                "countries": ["US", "GB", "DE", "UA"],
                                "target_url": "https://alcanside.com/products/alcantara-pouch",
                            },
                            {
                                "provider_id": "ua-good",
                                "activity_days_amount": 7,
                                "link_titles": ["Обігрівач газовий"],
                                "countries": ["UA"],
                                "target_url": "https://gas-ua.shop/",
                            },
                            {
                                "provider_id": "probe-sneaky-eur",
                                "activity_days_amount": 6,
                                "link_titles": ["Новий гаджет"],
                                "countries": ["UA"],
                                "target_url": "https://sneaky.shop/",
                            },
                        ],
                        "cursor": None,
                        "total": 4,
                    }
                },
            )

        async def fake_probe(url: str, **_kwargs) -> LandingPageData:
            if "sneaky.shop" in url:
                return LandingPageData(
                    url=url,
                    final_url="https://sneaky.shop/products/case",
                    title="Sneaky Phone Case",
                    price=49.0,
                    currency="EUR",
                    platform="Shopify",
                    is_cod_lander=False,
                )
            return LandingPageData(
                url=url,
                final_url=url,
                title="Обігрівач газовий UA",
                price=1199.0,
                currency="UAH",
                is_cod_lander=True,
                cod_score=90,
                cod_signals=["cod_order_form"],
            )

        with (
            patch("cod_hunter.fetch_crtsh_subdomains", new=AsyncMock(return_value=[])),
            patch("cod_hunter.fetch_landing_page_fast", new=AsyncMock(side_effect=fake_probe)),
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
                await hunter.run(
                    seeds=["https://gas-ua.shop/"],
                    max_pages_per_spec=1,
                    max_specs=1,
                    max_probes=10,
                    include_crtsh=False,
                    query_delay_sec=0.0,
                    client=client,
                )

        domains = {r["domain"]: r for r in list_cod_sites(self.db_path)}
        self.assertNotIn("ejabh.fund/en/campaigns/help-provide-food-in-gaza", domains)
        self.assertNotIn("alcanside.com/products/alcantara-pouch", domains)
        self.assertIn("gas-ua.shop", domains)
        self.assertEqual(domains["gas-ua.shop"]["probe_status"], "ok")
        self.assertNotIn("sneaky.shop", domains)

        all_domains = {r["domain"]: r for r in list_cod_sites(self.db_path, include_junk=True)}
        self.assertIn("sneaky.shop", all_domains)
        self.assertEqual(all_domains["sneaky.shop"]["probe_status"], "filtered_junk")
        self.assertFalse(all_domains["sneaky.shop"]["is_cod_lander"])

        # Verify graceful stop() cancels immediately
        hunter.stop()
        with patch("cod_hunter.fetch_crtsh_subdomains", new=AsyncMock(return_value=[])):
            async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
                # Re-verify stop works when invoked during run
                async def _stop_soon():
                    await asyncio.sleep(0)
                    hunter.stop()

                stopper = asyncio.create_task(_stop_soon())
                await hunter.run(max_specs=5, query_delay_sec=0.01, crtsh_delay_sec=0.01, max_probes=0, client=client)
                await stopper
        self.assertFalse(hunter.running)


class TestCodHunterWebEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.tmp_dir.name) / "output"
        self.db_path = self.out_dir / "tovarspy.db"
        init_db(self.db_path)
        self.settings = Settings(_env_file=None, DB_PATH=str(self.db_path), TYVER_API_KEY="tyv_test_key")
        self.app = create_app(output_dir=self.out_dir, settings=self.settings)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_cod_hunter_routes_filters_export_and_ui_tab(self) -> None:
        upsert_cod_site(
            {
                "domain": "legs.zario.space",
                "root_domain": "zario.space",
                "tld": ".space",
                "landing_url": "https://legs.zario.space/",
                "ad_count": 12,
                "max_active_days": 8,
                "est_spend_14d_usd": 380.0,
                "is_cod_lander": True,
                "cod_score": 88,
                "cod_signals": ["cod_order_form", "ua_phone_mask"],
                "title": "Масажер для ніг",
                "price": 1499.0,
                "currency": "UAH",
                "fb_pixel": "778899",
                "probe_status": "ok",
                "source_query": "in_link:zario.space",
            },
            db_path=self.db_path,
        )
        upsert_cod_site(
            {
                "domain": "shop.example.shop",
                "root_domain": "example.shop",
                "tld": ".shop",
                "landing_url": "https://shop.example.shop/",
                "ad_count": 2,
                "is_cod_lander": False,
                "cod_score": 15,
                "probe_status": "non_cod",
            },
            db_path=self.db_path,
        )

        # UI contains the new COD Hunter tab
        html_res = self.client.get("/spy/")
        self.assertEqual(html_res.status_code, 200)
        self.assertIn("tab-hunter", html_res.text)
        self.assertIn("/api/cod-hunter/start", html_res.text)
        self.assertIn("/api/cod-hunter/export.md", html_res.text)
        self.assertIn("exportMdBtn", html_res.text)

        # Category inference
        self.assertEqual(infer_cod_category("Масажер для ніг"), "Health & Posture")
        self.assertEqual(infer_cod_category("Куртка Евро Зима"), "Apparel & Footwear")
        self.assertEqual(infer_cod_category("Акумуляторна пила Chain Saw"), "Auto & Tools")
        self.assertEqual(infer_cod_category("Зарядна станція myACT 2500Вт"), "Power & Energy")
        self.assertEqual(infer_cod_category("Random Unknown Widget"), "General COD")

        # Status & filtered sites via both /spy prefix and root
        st_res = self.client.get("/spy/api/cod-hunter/status")
        self.assertEqual(st_res.status_code, 200)
        self.assertEqual(st_res.json()["catalog_stats"]["total_sites"], 2)
        self.assertEqual(st_res.json()["catalog_stats"]["confirmed_cod_sites"], 1)
        self.assertAlmostEqual(st_res.json()["catalog_stats"]["total_est_spend_14d_usd"], 380.0, places=2)

        sites_res = self.client.get("/api/cod-hunter/sites", params={"cod_only": "true", "tld": ".space"})
        self.assertEqual(sites_res.status_code, 200)
        items = sites_res.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["domain"], "legs.zario.space")

        # CSV export (UTF-8 BOM + filtered contents)
        csv_res = self.client.get("/spy/api/cod-hunter/export.csv", params={"cod_only": "true"})
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("attachment; filename=\"cod_catalog.csv\"", csv_res.headers.get("content-disposition", ""))
        self.assertTrue(csv_res.content.startswith(b"\xef\xbb\xbf"))
        text = csv_res.content.decode("utf-8-sig")
        self.assertIn("legs.zario.space", text)
        self.assertNotIn("shop.example.shop", text)

        # Markdown export (escaped pipes/newlines, item name, category, price, spend, link + filters)
        upsert_cod_site(
            {
                "domain": "jacket.fason-plus.store",
                "root_domain": "fason-plus.store",
                "tld": ".store",
                "landing_url": "https://jacket.fason-plus.store/",
                "ad_count": 20,
                "max_active_days": 10,
                "est_spend_14d_usd": 1200.0,
                "is_cod_lander": True,
                "cod_score": 95,
                "title": "Куртка | Евро\nЗима",
                "price": 1899.0,
                "currency": "UAH",
                "probe_status": "ok",
            },
            db_path=self.db_path,
        )
        md_res = self.client.get("/spy/api/cod-hunter/export.md", params={"cod_only": "true"})
        self.assertEqual(md_res.status_code, 200)
        self.assertIn("text/markdown", md_res.headers.get("content-type", ""))
        self.assertIn('attachment; filename="cod_hunter_sites.md"', md_res.headers.get("content-disposition", ""))
        md_text = md_res.text
        self.assertIn("| Item Name | Category | Price | Est. 14d Spend | Link |", md_text)
        self.assertIn("Масажер для ніг", md_text)
        self.assertIn("Health & Posture", md_text)
        self.assertIn("1,499 UAH", md_text)
        self.assertIn("$380", md_text)
        self.assertIn("[legs.zario.space](https://legs.zario.space/)", md_text)
        self.assertIn("Куртка \\| Евро Зима", md_text)
        self.assertIn("Apparel & Footwear", md_text)
        self.assertNotIn("shop.example.shop", md_text)

        md_filtered = self.client.get("/api/cod-hunter/export.md", params={"tld": ".space"})
        self.assertEqual(md_filtered.status_code, 200)
        self.assertIn("legs.zario.space", md_filtered.text)
        self.assertNotIn("jacket.fason-plus.store", md_filtered.text)

    def test_cod_hunter_start_and_stop_lifecycle(self) -> None:
        async def fake_run(**_kwargs):
            await asyncio.sleep(0.05)
            return {"phase": "complete"}

        with patch("cod_hunter.DeepCodHunter.run", new=AsyncMock(side_effect=fake_run)) as mock_run:
            start_res = self.client.post(
                "/api/cod-hunter/start",
                json={"seeds": ["https://massgun.domely.com.ua/"], "max_pages_per_spec": 2, "include_crtsh": False},
            )
            self.assertEqual(start_res.status_code, 200)
            self.assertTrue(start_res.json()["started"])
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args.kwargs["seeds"], ["https://massgun.domely.com.ua/"])
            self.assertEqual(mock_run.call_args.kwargs["max_pages_per_spec"], 2)
            self.assertFalse(mock_run.call_args.kwargs["include_crtsh"])

        stop_res = self.client.post("/spy/api/cod-hunter/stop")
        self.assertEqual(stop_res.status_code, 200)
        self.assertTrue(stop_res.json()["stopping"])

    def test_cleanup_cod_sites_junk_dry_run_mark_and_delete(self) -> None:
        upsert_cod_site(
            {
                "domain": "rozeyka.com.ua",
                "root_domain": "rozeyka.com.ua",
                "tld": ".com.ua",
                "landing_url": "https://rozeyka.com.ua/products/led-girlyanda",
                "title": "Новорічна LED гірлянда",
                "price": 399.0,
                "currency": "UAH",
                "is_cod_lander": True,
                "probe_status": "ok",
            },
            db_path=self.db_path,
        )
        upsert_cod_site(
            {
                "domain": "dewalt-sekator.pokupon.site",
                "root_domain": "pokupon.site",
                "tld": ".site",
                "landing_url": "https://dewalt-sekator.pokupon.site/",
                "title": "DeWALT Professional Pruner",
                "price": 2796.0,
                "currency": "UAH",
                "is_cod_lander": True,
                "probe_status": "ok",
            },
            db_path=self.db_path,
        )
        upsert_cod_site(
            {
                "domain": "ejabh.fund",
                "root_domain": "ejabh.fund",
                "tld": ".fund",
                "landing_url": "https://ejabh.fund/en/campaigns/help-provide-food-in-gaza",
                "title": "Help Provide Food in Gaza",
                "price": 25.0,
                "currency": "USD",
                "is_cod_lander": False,
                "probe_status": "non_cod",
            },
            db_path=self.db_path,
        )
        upsert_cod_site(
            {
                "domain": "alcanside.com",
                "root_domain": "alcanside.com",
                "tld": ".com",
                "landing_url": "https://alcanside.com/products/alcantara-pouch-space-grey",
                "title": "Alcantara Pouch",
                "price": 99.95,
                "currency": "EUR",
                "is_cod_lander": False,
                "probe_status": "non_cod",
            },
            db_path=self.db_path,
        )
        upsert_cod_site(
            {
                "domain": "russhop.ru",
                "root_domain": "russhop.ru",
                "tld": ".ru",
                "landing_url": "https://russhop.ru/",
                "title": "Товар Москва",
                "probe_status": "unprobed",
            },
            db_path=self.db_path,
        )

        # Dry run reports junk without mutating DB
        dry = self.client.post("/spy/api/cod/cleanup-junk", json={"dry_run": True, "delete": False})
        self.assertEqual(dry.status_code, 200)
        dry_body = dry.json()
        self.assertFalse(dry_body["applied"])
        self.assertEqual(dry_body["scanned_total"], 5)
        self.assertEqual(dry_body["junk_count"], 3)
        self.assertEqual(dry_body["kept_count"], 2)
        self.assertEqual(len(list_cod_sites(self.db_path)), 5)

        # Apply mark mode -> filtered_junk excluded from list_cod_sites, stats, and export.md
        marked = self.client.post("/api/cod-hunter/cleanup-junk", json={"dry_run": False, "delete": False})
        self.assertEqual(marked.status_code, 200)
        self.assertTrue(marked.json()["applied"])
        self.assertEqual(marked.json()["stats"]["total_sites"], 2)
        kept_domains = {r["domain"] for r in list_cod_sites(self.db_path)}
        self.assertEqual(kept_domains, {"rozeyka.com.ua", "dewalt-sekator.pokupon.site"})
        self.assertEqual(len(list_cod_sites(self.db_path, include_junk=True)), 5)

        md_text = self.client.get("/spy/api/cod-hunter/export.md").text
        self.assertIn("rozeyka.com.ua", md_text)
        self.assertNotIn("ejabh.fund", md_text)
        self.assertNotIn("alcanside.com", md_text)

        # Delete mode permanently removes filtered_junk rows while preserving kept UA COD sites
        deleted = cleanup_cod_sites_junk(self.db_path, dry_run=False, delete=True)
        self.assertEqual(deleted["junk_count"], 3)
        self.assertEqual(len(list_cod_sites(self.db_path, include_junk=True)), 2)

    def test_cod_sites_rich_filters_cyrillic_search_facets_and_sort(self) -> None:
        upsert_cod_site(
            {
                "domain": "jacket-hot.store",
                "root_domain": "jacket-hot.store",
                "tld": ".store",
                "landing_url": "https://jacket-hot.store/",
                "ad_count": 20,
                "max_active_days": 12,
                "est_spend_14d_usd": 1200.0,
                "is_cod_lander": True,
                "cod_score": 95,
                "title": "КУРТКА ЕВРО ЗИМА",
                "price": 1999.0,
                "currency": "UAH",
                "probe_status": "ok",
            },
            db_path=self.db_path,
        )
        upsert_cod_site(
            {
                "domain": "pet-toy.space",
                "root_domain": "pet-toy.space",
                "tld": ".space",
                "landing_url": "https://pet-toy.space/",
                "ad_count": 6,
                "max_active_days": 5,
                "est_spend_14d_usd": 450.0,
                "is_cod_lander": True,
                "cod_score": 82,
                "title": "Іграшка для собак та котів",
                "price": 399.0,
                "currency": "UAH",
                "probe_status": "ok",
            },
            db_path=self.db_path,
        )
        upsert_cod_site(
            {
                "domain": "saw-pro.shop",
                "root_domain": "saw-pro.shop",
                "tld": ".shop",
                "landing_url": "https://saw-pro.shop/",
                "ad_count": 11,
                "max_active_days": 8,
                "est_spend_14d_usd": 780.0,
                "is_cod_lander": True,
                "cod_score": 88,
                "title": "Акумуляторна пила 12V",
                "price": 2500.0,
                "currency": "UAH",
                "probe_status": "ok",
            },
            db_path=self.db_path,
        )

        # Case-insensitive Cyrillic search + category enrichment & facets
        cyr_res = self.client.get("/spy/api/cod-hunter/sites", params={"search": "куртка"})
        self.assertEqual(cyr_res.status_code, 200)
        cyr_body = cyr_res.json()
        self.assertEqual(cyr_body["total"], 1)
        self.assertEqual(cyr_body["items"][0]["domain"], "jacket-hot.store")
        self.assertEqual(cyr_body["items"][0]["category"], "Apparel & Footwear")
        self.assertEqual(cyr_body["categories"]["Apparel & Footwear"], 1)

        # Facets + multi-filter (min_spend, min_days, price range, min_cod_score, category)
        all_res = self.client.get("/api/cod-hunter/sites", params={"sort_by": "price_asc"}).json()
        self.assertEqual([i["domain"] for i in all_res["items"]], ["pet-toy.space", "jacket-hot.store", "saw-pro.shop"])
        self.assertEqual(
            all_res["categories"],
            {"Apparel & Footwear": 1, "Auto & Tools": 1, "Pet Care": 1},
        )

        flt = self.client.get(
            "/spy/api/cod-hunter/sites",
            params={"min_spend": 600, "min_days": 7, "min_price": 1500, "max_price": 2200, "min_cod_score": 85},
        ).json()
        self.assertEqual([i["domain"] for i in flt["items"]], ["jacket-hot.store"])

        by_cat = self.client.get("/api/cod-hunter/sites", params={"category": "Pet Care"}).json()
        self.assertEqual([i["domain"] for i in by_cat["items"]], ["pet-toy.space"])

        by_ads = self.client.get("/api/cod-hunter/sites", params={"sort_by": "ads"}).json()
        self.assertEqual([i["domain"] for i in by_ads["items"]], ["jacket-hot.store", "saw-pro.shop", "pet-toy.space"])

        # Filtered CSV export includes category header and sorted/filtered rows
        csv_res = self.client.get("/api/cod-hunter/export.csv", params={"category": "Auto & Tools", "min_ads": 10})
        self.assertEqual(csv_res.status_code, 200)
        csv_txt = csv_res.content.decode("utf-8-sig")
        self.assertIn(",category,", csv_txt)
        self.assertIn("saw-pro.shop", csv_txt)
        self.assertNotIn("jacket-hot.store", csv_txt)


if __name__ == "__main__":
    unittest.main()
