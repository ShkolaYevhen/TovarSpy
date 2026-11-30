from datetime import date, timedelta
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

from ad_collector import collect_winning_ads
from config import COD_DISCOVERY_SIGNALS, Settings
from tyver_client import (
    build_cod_expansion_specs,
    classify_ua_cod_junk,
    discover_winning_ads,
    estimate_ad_spend_usd,
    extract_registrable_root_domain,
    fetch_crtsh_subdomains,
    fetch_tyver_creatives,
    fetch_tyver_creatives_paginated,
    fetch_tyver_quota,
    is_ecom_store_candidate,
    validate_cross_advertiser_demand,
)
from web_app import create_app


class TestTyverClient(unittest.IsolatedAsyncioTestCase):
    async def test_missing_api_key_returns_clear_diagnostic(self) -> None:
        quota = await fetch_tyver_quota("")
        self.assertFalse(quota["ok"])
        self.assertFalse(quota["configured"])
        self.assertEqual(quota["status"], "missing_key")

        creatives = await fetch_tyver_creatives("", mode="igaming")
        self.assertFalse(creatives["ok"])
        self.assertEqual(creatives["items"], [])
        self.assertIn("TYVER_API_KEY", creatives["error"])

    async def test_fetch_tyver_quota_parses_info_me_and_errors(self) -> None:
        captured_headers: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_headers.update(dict(request.headers))
            if request.url.path.endswith("/info/me"):
                return httpx.Response(
                    200,
                    json={"detail": "Success", "data": {"tariff": "PRO", "remainder_views": 53950}},
                )
            return httpx.Response(404, json={"detail": "Not found"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await fetch_tyver_quota("tyv_test_secret", client=client)

        self.assertTrue(res["ok"])
        self.assertEqual(res["tariff"], "PRO")
        self.assertEqual(res["remainder_views"], 53950)
        self.assertEqual(captured_headers.get("x-tyver-authorization"), "tyv_test_secret")

        def unauth_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"detail": "Invalid token"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(unauth_handler)) as client:
            err = await fetch_tyver_quota("tyv_bad", client=client)
        self.assertFalse(err["ok"])
        self.assertEqual(err["status"], "http_401")
        self.assertIn("Invalid token", err["error"])

    async def test_igaming_and_ecom_ua_params_and_media_normalization(self) -> None:
        seen_queries: list[dict[str, list[str]]] = []

        sample_items = [
            {
                "provider_id": "1001",
                "activity_days_amount": 25,
                "bodies": ["Bonus 500% UA"],
                "link_titles": ["Play Aviator Crash"],
                "countries": ["UA"],
                "provider_page_name": "LuckyClub",
                "cta": "Play Game",
                "target_url": "https://casino-offer.example/go",
                "domain": "casino-offer.example",
                "media_type": "VIDEO",
                "media": [
                    {
                        "content_type": "video/mp4",
                        "url": "https://cdn.tyver.example/vid.mp4",
                        "compressed_video_image_preview_url": "https://cdn.tyver.example/thumb.jpg",
                    }
                ],
                "verticals": ["GAMBLING"],
                "cms": None,
            },
            {
                "provider_id": "2002",
                "activity_days_amount": 12,
                "bodies": ["Органайзер для кухні зі знижкою 699 грн"],
                "link_titles": ["Kitchen Pro UA"],
                "countries": ["UA"],
                "provider_page_name": "HomeUA Shop",
                "cta": "Order Now",
                "target_url": "https://homeua.shop/organizer",
                "domain": "homeua.shop",
                "media_type": "IMAGE",
                "media": [
                    {
                        "content_type": "image/jpeg",
                        "url": "https://cdn.tyver.example/full.jpg",
                        "compressed_image_url": "https://cdn.tyver.example/compressed.jpg",
                    }
                ],
                "verticals": None,
                "cms": "SHOPIFY",
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            qs = parse_qs(urlparse(str(request.url)).query)
            seen_queries.append(qs)
            return httpx.Response(
                200,
                json={"detail": "Success", "data": {"items": sample_items, "cursor": "cur_2", "total": 2}},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            igaming = await fetch_tyver_creatives(
                "tyv_abc",
                mode="igaming",
                countries=["UA", "PL"],
                ai_angle="Big Win",
                ai_gambling_game_type="Crash",
                activity_days_amount_gte=10,
                client=client,
            )
            ecom = await fetch_tyver_creatives(
                "tyv_abc",
                mode="ecom_ua",
                query="органайзер",
                cta="Order Now",
                cms="SHOPIFY",
                client=client,
            )

        self.assertTrue(igaming["ok"])
        self.assertEqual(igaming["cursor"], "cur_2")
        self.assertEqual(igaming["items"][0]["video_url"], "https://cdn.tyver.example/vid.mp4")
        self.assertEqual(igaming["items"][0]["thumbnail_url"], "https://cdn.tyver.example/thumb.jpg")
        self.assertEqual(seen_queries[0]["ai_category"], ["GAMBLING"])
        self.assertEqual(seen_queries[0]["ai_angle"], ["Big Win"])
        self.assertEqual(seen_queries[0]["ai_gambling_game_type"], ["Crash"])
        self.assertEqual(seen_queries[0]["countries"], ["UA", "PL"])
        self.assertEqual(seen_queries[0]["activity_days_amount_gte"], ["10"])

        self.assertTrue(ecom["ok"])
        self.assertEqual(ecom["items"][1]["image_url"], "https://cdn.tyver.example/compressed.jpg")
        self.assertEqual(ecom["items"][1]["raw_source"], "tyver")
        self.assertNotIn("vertical", seen_queries[1])
        self.assertEqual(seen_queries[1]["countries"], ["UA"])
        self.assertEqual(seen_queries[1]["search"], ["органайзер"])
        self.assertEqual(seen_queries[1]["cta"], ["Order Now"])
        self.assertEqual(seen_queries[1]["cms"], ["SHOPIFY"])

    async def test_ad_collector_collect_winning_ads_with_tyver_source(self) -> None:
        payload = {
            "detail": "Success",
            "data": {
                "items": [
                    {
                        "provider_id": "9911",
                        "activity_days_amount": 15,
                        "bodies": ["Масажер UA"],
                        "link_titles": ["Neck Relax UA"],
                        "countries": ["UA"],
                        "provider_page_name": "RelaxUA",
                        "target_url": "https://relaxua.prom.ua/p123-massager",
                        "media": [{"content_type": "image/jpeg", "compressed_image_url": "https://img.test/m.jpg"}],
                    }
                ],
                "total": 1,
            },
        }

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=json.dumps(payload), headers={"Content-Type": "application/json"})

        settings = Settings(TYVER_API_KEY="tyv_live_key", MIN_DURATION_DAYS=7, MIN_ACTIVE_AD_SETS=5)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ads = await collect_winning_ads(
                settings,
                query="масажер",
                countries=["UA"],
                sources=["tyver"],
                mock=False,
                client=client,
                use_public_fallback=False,
            )

        self.assertEqual(len(ads), 1)
        self.assertEqual(ads[0].ad_id, "tyver-9911")
        self.assertEqual(ads[0].source, "tyver")
        self.assertEqual(ads[0].days_running, 15)
        self.assertEqual(ads[0].landing_url, "https://relaxua.prom.ua/p123-massager")
        self.assertTrue(ads[0].is_live)

    async def test_stage1_discover_winning_ads_filters_junk_and_dedups(self) -> None:
        raw_items = [
            {
                "provider_id": "1",
                "activity_days_amount": 8,
                "bodies": ["Бездротовий блендер"],
                "link_titles": ["Портативний блендер"],
                "countries": ["UA"],
                "provider_page_name": "ShopA",
                "target_url": "https://shop-a.com.ua/blender?fbclid=111",
                "domain": "shop-a.com.ua",
                "cta": "Shop now",
                "media": [{"content_type": "image/jpeg", "compressed_image_url": "https://img/b.jpg"}],
            },
            {
                "provider_id": "2",
                "activity_days_amount": 5,
                "bodies": ["Бездротовий блендер"],
                "link_titles": ["Портативний блендер"],
                "countries": ["UA"],
                "provider_page_name": "ShopA",
                "target_url": "https://shop-a.com.ua/blender?utm_source=fb",
                "domain": "shop-a.com.ua",
                "cta": "Order now",
            },
            {
                "provider_id": "3",
                "activity_days_amount": 90,
                "bodies": ["Amazon product"],
                "countries": ["UA"],
                "provider_page_name": "Amz",
                "target_url": "https://www.amazon.com/dp/B001",
                "domain": "amazon.com",
            },
            {
                "provider_id": "4",
                "activity_days_amount": 20,
                "bodies": ["PinUp Casino"],
                "countries": ["UA"],
                "provider_page_name": "Slots",
                "target_url": "https://spin-club.site/",
                "verticals": ["GAMBLING"],
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            qs = parse_qs(urlparse(str(request.url)).query)
            self.assertIn("creation_date_gte", qs)
            self.assertEqual(qs["activity_days_amount_gte"], ["3"])
            self.assertEqual(qs["countries"], ["UA"])
            return httpx.Response(200, json={"detail": "Success", "data": {"items": raw_items, "total": 4}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await discover_winning_ads("tyv_abc", country="UA", min_days=3, client=client)

        self.assertTrue(res["ok"])
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["duplicate_count"], 2)
        self.assertEqual(res["items"][0]["activity_days"], 8)

    async def test_stage3_validate_cross_advertiser_demand(self) -> None:
        ads = [
            {
                "provider_id": f"ad-{i}",
                "activity_days_amount": 5 + i,
                "bodies": ["Портативний блендер USB 450мл"],
                "link_titles": ["Портативний блендер USB"],
                "countries": ["UA"],
                "provider_page_name": f"Store {i % 3}",
                "target_url": f"https://store{i}.com.ua/blender",
                "domain": f"store{i}.com.ua",
                "impressions": 1000,
            }
            for i in range(6)
        ] + [
            {
                "provider_id": "unrelated-1",
                "activity_days_amount": 10,
                "bodies": ["Зимова куртка пуховик"],
                "link_titles": ["Куртка"],
                "countries": ["UA"],
                "provider_page_name": "Jacket",
                "target_url": "https://jacket.com.ua/",
            }
        ]

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"detail": "Success", "data": {"items": ads, "total": 7}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            val = await validate_cross_advertiser_demand(
                "tyv_abc", "портативний блендер usb", country="UA", min_ad_sets=5, min_days=3, client=client
            )

        self.assertTrue(val["ok"])
        self.assertEqual(val["competitor_advertisers"], 3)
        self.assertEqual(val["total_matching_ads"], 6)
        self.assertTrue(val["meets_ad_sets_threshold"])
        self.assertEqual(val["cumulative_active_days"], sum(5 + i for i in range(6)))
        self.assertEqual(val["total_impressions"], 6000)
        self.assertTrue(val["meets_spend_threshold"])
        self.assertGreaterEqual(val["est_spend_usd"], 100.0)

    async def test_age_window_marketplace_filter_multisignal_and_spend(self) -> None:
        seen_searches: list[str] = []
        recent_6d = (date.today() - timedelta(days=6)).isoformat()
        recent_8d = (date.today() - timedelta(days=8)).isoformat()
        raw_items = [
            {
                "provider_id": "cod-1",
                "activity_days_amount": 6,
                "creation_time": f"{recent_6d}T10:00:00Z",
                "bodies": ["Масажер перкусійний Нова Пошта"],
                "link_titles": ["Massager Pro"],
                "countries": ["UA"],
                "provider_page_name": "COD Shop",
                "target_url": "https://massgun.domely.com.ua/",
                "domain": "massgun.domely.com.ua",
                "cta": "Shop Now",
                "media": [{"content_type": "video/mp4", "url": "https://v.test/1.mp4", "compressed_video_image_preview_url": "https://cdn.b2.test/thumb.jpg"}],
            },
            {
                "provider_id": "cod-2",
                "activity_days_amount": 8,
                "creation_time": f"{recent_8d}T10:00:00Z",
                "bodies": ["Масажер перкусійний Оплата при отриманні"],
                "link_titles": ["Massager Pro"],
                "countries": ["UA"],
                "provider_page_name": "COD Shop",
                "target_url": "https://massgun.domely.com.ua/?utm_source=fb",
                "domain": "massgun.domely.com.ua",
                "cta": "Order Now",
            },
            {
                "provider_id": "too-old",
                "activity_days_amount": 32,
                "bodies": ["Старий товар"],
                "countries": ["UA"],
                "provider_page_name": "Old Shop",
                "target_url": "https://old.shop/item",
            },
            {
                "provider_id": "marketplace-comfy",
                "activity_days_amount": 7,
                "bodies": ["Comfy sale"],
                "countries": ["UA"],
                "provider_page_name": "Comfy",
                "target_url": "https://comfy.ua/massager",
            },
            {
                "provider_id": "catalog-url",
                "activity_days_amount": 7,
                "bodies": ["Catalog"],
                "countries": ["UA"],
                "provider_page_name": "BigStore",
                "target_url": "https://pirnay.ua/collections/all",
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            qs = parse_qs(urlparse(str(request.url)).query)
            self.assertEqual(qs.get("activity_days_amount_gte"), ["3"])
            self.assertEqual(qs.get("activity_days_amount_lte"), ["14"])
            self.assertIn("creation_date_gte", qs)
            seen_searches.append((qs.get("search") or [""])[0])
            return httpx.Response(200, json={"detail": "Success", "data": {"items": raw_items, "total": 5}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await discover_winning_ads(
                "tyv_abc",
                country="UA",
                query="",
                min_days=3,
                max_age_days=14,
                client=client,
            )

        self.assertTrue(res["ok"])
        for signal in COD_DISCOVERY_SIGNALS:
            self.assertIn(signal, seen_searches)
        # Only massgun.domely.com.ua survives (old=32d, comfy.ua, and /collections filtered out)
        self.assertEqual(len(res["items"]), 1)
        item = res["items"][0]
        self.assertEqual(item["duplicate_count"], 2)
        self.assertEqual(item["cumulative_days"], 14)
        self.assertAlmostEqual(item["est_spend_usd"], 112.0)
        self.assertEqual(item["thumbnail_url"], "https://cdn.b2.test/thumb.jpg")
        self.assertFalse(is_ecom_store_candidate({"landing_url": "https://rozetka.com.ua/p123"}))
        spend_days, basis = estimate_ad_spend_usd(15, 0)
        self.assertEqual(spend_days, 120.0)
        self.assertEqual(basis, "cumulative_days")

    async def test_stage3_enforces_two_tokens_sixty_pct_overlap_and_spend_gate(self) -> None:
        # <2 core tokens should fail immediately without hitting API
        short_res = await validate_cross_advertiser_demand("tyv_abc", "Каталог", min_ad_sets=5)
        self.assertFalse(short_res["ok"])
        self.assertFalse(short_res["meets_spend_threshold"])

        one_tok = await validate_cross_advertiser_demand("tyv_abc", "масажер", min_ad_sets=5)
        self.assertFalse(one_tok["ok"])

        ads = [
            # 5 exact ads (>= 60% overlap) with 3 days each -> 15 cum days * $8 = $120 >= $100
            *[
                {
                    "provider_id": f"match-{i}",
                    "activity_days_amount": 3,
                    "bodies": ["Перкусійний масажер пістолет для тіла"],
                    "link_titles": ["Перкусійний масажер пістолет"],
                    "countries": ["UA"],
                    "provider_page_name": f"Shop{i}",
                    "target_url": f"https://shop{i}.space/",
                    "impressions": 0,
                }
                for i in range(5)
            ],
            # Only 1/3 token overlap (< 60%) -> must be excluded from counts & spend!
            {
                "provider_id": "partial-low-overlap",
                "activity_days_amount": 10,
                "bodies": ["Масажер роликовий для обличчя"],
                "link_titles": ["Роликовий масажер для обличчя"],
                "countries": ["UA"],
                "provider_page_name": "FaceShop",
                "target_url": "https://faceshop.shop/",
            },
        ]

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"detail": "Success", "data": {"items": ads, "total": 6}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await validate_cross_advertiser_demand(
                "tyv_abc",
                "перкусійний масажер пістолет",
                country="UA",
                min_ad_sets=5,
                min_days=3,
                max_age_days=14,
                min_spend_usd=100.0,
                client=client,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["total_matching_ads"], 5)
        self.assertEqual(res["cumulative_active_days"], 15)
        self.assertAlmostEqual(res["est_spend_usd"], 120.0)
        self.assertTrue(res["meets_spend_threshold"])

    async def test_429_retry_no_lang_lock_in_link_and_early_url_filters(self) -> None:
        calls = 0
        seen_in_links: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            qs = parse_qs(urlparse(str(request.url)).query)
            self.assertNotIn("languages", qs)
            if calls <= 2:
                return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"detail": "Too Many Requests"})
            if qs.get("in_link"):
                seen_in_links.extend(qs["in_link"])
            return httpx.Response(
                200,
                json={
                    "detail": "Success",
                    "data": {
                        "items": [
                            {
                                "provider_id": "anatomic-1",
                                "activity_days_amount": 5,
                                "bodies": ["Термобілизна Anatomic Нова Пошта"],
                                "link_titles": ["Термобілизна Anatomic"],
                                "countries": ["UA"],
                                "provider_page_name": "GoodStorre",
                                "target_url": "https://anatomic.goodstorre.shop/",
                                "domain": "anatomic.goodstorre.shop",
                            },
                            {
                                "provider_id": "course-1",
                                "activity_days_amount": 10,
                                "bodies": ["3D-друк з нуля за 5 днів"],
                                "countries": ["UA"],
                                "provider_page_name": "Academy",
                                "target_url": "https://druk.vladpro3d.com/courses/start",
                            },
                            {
                                "provider_id": "filter-1",
                                "activity_days_amount": 8,
                                "bodies": ["Постільні комплекти"],
                                "countries": ["UA"],
                                "provider_page_name": "CartumShop",
                                "target_url": "https://drimland.com.ua/postilni-komplekty/filter/",
                            },
                        ],
                        "total": 3,
                    },
                },
            )

        with patch("tyver_client.asyncio.sleep", new=AsyncMock()):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                res = await discover_winning_ads("tyv_abc", country="UA", query="", client=client)

        self.assertTrue(res["ok"])
        self.assertGreaterEqual(calls, 3)
        for tld in (".store", ".shop", ".space", ".site"):
            self.assertIn(tld, seen_in_links)
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["target_domain"], "anatomic.goodstorre.shop")
        self.assertTrue(res["items"][0]["is_dropship_url"])
        self.assertFalse(is_ecom_store_candidate({"landing_url": "https://shop.ua/postilni/filter/"}))
        self.assertFalse(is_ecom_store_candidate({"landing_url": "https://site.ua/item", "title": "3D-друк з нуля за 5 днів"}))

    async def test_cursor_pagination_root_domain_crtsh_and_expansion_specs(self) -> None:
        self.assertEqual(extract_registrable_root_domain("https://massgun.domely.com.ua/"), "domely.com.ua")
        self.assertEqual(extract_registrable_root_domain("https://www.zario.space/legs"), "zario.space")
        self.assertEqual(extract_registrable_root_domain("ikorkaa.website"), "ikorkaa.website")

        seen_cursors: list[str] = []

        def tyver_handler(request: httpx.Request) -> httpx.Response:
            qs = parse_qs(urlparse(str(request.url)).query)
            cur = (qs.get("cursor") or [""])[0]
            seen_cursors.append(cur)
            if not cur:
                return httpx.Response(200, json={"data": {"items": [{"provider_id": "p1", "target_url": "https://a.shop/"}], "cursor": "c2", "total": 2}})
            return httpx.Response(200, json={"data": {"items": [{"provider_id": "p2", "target_url": "https://b.website/"}], "cursor": None, "total": 2}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(tyver_handler)) as client:
            paged = await fetch_tyver_creatives_paginated("tyv_abc", max_pages=3, countries=["UA"], client=client)
        self.assertTrue(paged["ok"])
        self.assertEqual(seen_cursors, ["", "c2"])
        self.assertEqual([it["id"] for it in paged["items"]], ["p1", "p2"])

        def crt_handler(request: httpx.Request) -> httpx.Response:
            if "domely.com.ua" in str(request.url):
                return httpx.Response(200, json=[
                    {"name_value": "*.domely.com.ua\ncook.domely.com.ua\nwww.massgun.domely.com.ua"},
                    {"name_value": "cook.domely.com.ua\nfaucet.domely.com.ua"},
                ])
            return httpx.Response(504, text="timeout")

        async with httpx.AsyncClient(transport=httpx.MockTransport(crt_handler)) as client:
            subs = await fetch_crtsh_subdomains("https://massgun.domely.com.ua/", client=client)
            err_subs = await fetch_crtsh_subdomains("zario.space", client=client)
        self.assertEqual(subs, ["cook.domely.com.ua", "faucet.domely.com.ua", "massgun.domely.com.ua"])
        self.assertEqual(err_subs, [])

        specs = build_cod_expansion_specs(["https://massgun.domely.com.ua/", "https://ikornik.fun/"])
        in_links = [sp[2] for sp in specs if sp[2]]
        for expected in ("fbpixel", ".website", ".fun", ".shop", "domely.com.ua", "ikornik.fun"):
            self.assertIn(expected, in_links)

    def test_classify_ua_cod_junk_carefully_filters_non_ua_and_preserves_ua_cod(self) -> None:
        # Definite junk that MUST be filtered
        self.assertIsNotNone(classify_ua_cod_junk("ejabh.fund", "https://ejabh.fund/en/campaigns/help-provide-food-in-gaza", "Help Provide Food in Gaza", currency="USD"))
        self.assertIsNotNone(classify_ua_cod_junk("ru.nl", "https://ru.nl/en/education/studying-at-radboud-university", "Study at Radboud University", currency="EUR"))
        self.assertIsNotNone(classify_ua_cod_junk("doitong.academy", "https://doitong.academy/", "Doitong"))
        self.assertIsNotNone(classify_ua_cod_junk("alcanside.com", "https://alcanside.com/products/alcantara-pouch-space-grey", "Alcantara Pouch", currency="EUR", cms_or_platform="shopify"))
        self.assertIsNotNone(classify_ua_cod_junk("hoodiesforheroes.shop", "https://hoodiesforheroes.shop/products/smile-today", "Hoodies For Heroes", currency="EUR"))
        self.assertIsNotNone(classify_ua_cod_junk("seranella.com", "https://seranella.com/products/bulbs", "Peacock Flame Bulbs", currency="USD"))
        self.assertIsNotNone(classify_ua_cod_junk("play.mycsgonet.fun", "https://play.mycsgonet.fun/", "MyCSGO"))
        self.assertIsNotNone(classify_ua_cod_junk("creatorka.website", "https://creatorka.website/mk_red3", "AI CREATORKA"))
        self.assertIsNotNone(classify_ua_cod_junk("searchstax.com", "https://searchstax.com/", "UChicago Medicine Levels Up"))
        self.assertIsNotNone(classify_ua_cod_junk("shop.wildberries.ru", "https://shop.wildberries.ru/", "Товар"))
        self.assertIsNotNone(classify_ua_cod_junk("brand.by", "https://brand.by/", "Доставка по РБ"))
        self.assertIsNotNone(classify_ua_cod_junk("moskva-store.shop", "https://moskva-store.shop/", "Куртка доставка СДЭК по РФ Москва 1990 руб"))
        self.assertIsNotNone(classify_ua_cod_junk("global.shop", "https://global.shop/item", "Cool Gadget", countries=["US", "GB", "DE", "UA"]))
        self.assertIsNotNone(classify_ua_cod_junk("de-only.shop", "https://de-only.shop/item", "Schöner Artikel", countries=["DE"]))

        # Real UA COD offers that MUST be preserved (including RU-language UA COD & .ua /products/)
        self.assertIsNone(classify_ua_cod_junk("rozeyka.com.ua", "https://rozeyka.com.ua/products/led-girlyanda", "Новорічна LED гірлянда 399 грн", currency="UAH"))
        self.assertIsNone(classify_ua_cod_junk("dewalt-sekator.pokupon.site", "https://dewalt-sekator.pokupon.site/", "DeWALT Professional Pruner", currency="UAH", is_cod_lander=1))
        self.assertIsNone(classify_ua_cod_junk("kyrtka.fason-plus.store", "https://kyrtka.fason-plus.store/", "Зимняя куртка наложенным платежом Новая Почта +380", currency="UAH", is_cod_lander=1))
        self.assertIsNone(classify_ua_cod_junk("garno.org.ua", "https://garno.org.ua/velurovi_hakaty", "Велюрові халати", currency="UAH", is_cod_lander=1))
        self.assertIsNone(classify_ua_cod_junk("fresh-ua.com.ua", "https://fresh-ua.com.ua/", ""))
        self.assertIsNone(classify_ua_cod_junk("teplo-dom.shop", "https://teplo-dom.shop/", "Обігрівач керамічний"))


class TestTyverWebEndpoints(unittest.TestCase):
    def test_tyver_quota_and_search_routes_and_no_secret_leak(self) -> None:
        secret = "tyv_super_secret_should_never_leak"
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings(
                _env_file=None,
                DB_PATH=str(Path(tmp_dir) / "tyver_web.db"),
                TYVER_API_KEY=secret,
            )
            app = create_app(output_dir=Path(tmp_dir), settings=settings)
            client = TestClient(app)

            with patch(
                "web_app.fetch_tyver_quota",
                new=AsyncMock(return_value={"ok": True, "configured": True, "status": "active", "tariff": "PRO", "remainder_views": 50000, "error": None}),
            ):
                q_res = client.get("/spy/api/tyver/quota")
                self.assertEqual(q_res.status_code, 200)
                self.assertEqual(q_res.json()["tariff"], "PRO")
                self.assertNotIn(secret, q_res.text)

            with (
                patch(
                    "web_app.fetch_tyver_creatives",
                    new=AsyncMock(return_value={"ok": True, "mode": "igaming", "total": 1, "cursor": None, "items": [{"id": "a1", "title": "Crash Game", "raw_source": "tyver"}], "error": None}),
                ),
                patch(
                    "web_app.fetch_tyver_quota",
                    new=AsyncMock(return_value={"ok": True, "configured": True, "status": "active", "tariff": "PRO", "remainder_views": 49999, "error": None}),
                ),
            ):
                s_res = client.post(
                    "/spy/api/tyver/search",
                    json={"mode": "igaming", "countries": ["UA"], "ai_gambling_game_type": "Crash"},
                )
                self.assertEqual(s_res.status_code, 200)
                body = s_res.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["items"][0]["id"], "a1")
                self.assertEqual(body["quota"]["remainder_views"], 49999)
                self.assertNotIn(secret, s_res.text)

            cfg = client.get("/api/config")
            self.assertEqual(cfg.status_code, 200)
            self.assertTrue(cfg.json()["tyver_configured"])
            self.assertTrue(cfg.json()["skip_china_sourcing"])
            self.assertNotIn(secret, cfg.text)

    def test_tyver_routes_missing_key_graceful(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings(
                _env_file=None,
                DB_PATH=str(Path(tmp_dir) / "tyver_nokey.db"),
                TYVER_API_KEY=None,
            )
            client = TestClient(create_app(output_dir=Path(tmp_dir), settings=settings))
            q_res = client.get("/api/tyver/quota")
            self.assertEqual(q_res.status_code, 200)
            self.assertFalse(q_res.json()["ok"])
            self.assertFalse(q_res.json()["configured"])

            g_res = client.get("/spy/api/tyver/search?mode=ecom_ua&query=lamp")
            self.assertEqual(g_res.status_code, 200)
            self.assertFalse(g_res.json()["ok"])
            self.assertEqual(g_res.json()["items"], [])


if __name__ == "__main__":
    unittest.main()
