import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from fastapi.testclient import TestClient

from cod_hunter import DeepCodHunter
from config import LandingPageData, Settings, infer_cod_category
from storage import get_cod_catalog_stats, init_db, list_cod_sites, upsert_cod_site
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


if __name__ == "__main__":
    unittest.main()
