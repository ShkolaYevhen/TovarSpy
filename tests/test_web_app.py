import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from config import Settings
from main import _parse_args, main as cli_main
from web_app import create_app


class TestWebApp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp_dir.name) / "test.db"
        self.app = create_app(
            output_dir=Path(self.tmp_dir.name),
            settings=Settings(_env_file=None, DB_PATH=str(db_path)),
        )
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_health_and_subpath_middleware(self) -> None:
        resp_root = self.client.get("/api/health")
        self.assertEqual(resp_root.status_code, 200)
        data = resp_root.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["products_loaded"], 0)

        resp_spy = self.client.get("/spy/api/health")
        self.assertEqual(resp_spy.status_code, 200)
        self.assertEqual(resp_spy.json()["service"], "tovarspy")

        resp_page = self.client.get("/spy/")
        self.assertEqual(resp_page.status_code, 200)
        self.assertIn("TovarSpy", resp_page.text)
        self.assertNotIn("Tyver Ad Spy", resp_page.text)
        self.assertNotIn("tab-tyver", resp_page.text)
        self.assertNotIn("tyverModeIgamingBtn", resp_page.text)
        for marker in (
            "UA COD Search Engine",
            "/api/cod-hunter/sites",
            "/api/cod-hunter/export.csv",
            "/api/cod-hunter/export.md",
            "/api/cod-hunter/cleanup-junk",
            "/api/scan",
            "/api/img",
            "/api/tyver/quota",
            "/api/tyver/search",
            "/api/yml-feeds",
            "/api/alert",
            "/api/simulate",
            "/api/tg-channels",
            "codWholesaleDrawer",
            "handleImgFallback",
            "COD Lander",
            "srchCategoryPills",
            "srchSortBy",
        ):
            self.assertIn(marker, resp_page.text)

        resp_root_page = self.client.get("/")
        self.assertEqual(resp_root_page.status_code, 200)
        self.assertIn("/api/cod-hunter/sites", resp_root_page.text)

    def test_config_and_report_endpoints(self) -> None:
        cfg_resp = self.client.get("/api/config")
        self.assertEqual(cfg_resp.status_code, 200)
        cfg = cfg_resp.json()
        self.assertEqual(cfg["target_countries"], ["UA", "PL", "RO", "CZ", "DE", "US"])
        self.assertEqual(cfg["min_duration_days"], 3)
        self.assertEqual(cfg["max_ad_age_days"], 14)
        self.assertAlmostEqual(cfg["min_est_spend_usd"], 100.0)
        self.assertIn("prom_wholesale", cfg["available_sources"])
        self.assertIn("tyver", cfg["available_sources"])
        self.assertTrue(cfg["skip_china_sourcing"])
        self.assertIn("curated_categories", cfg)
        self.assertIn("ua_cod_return_rate", cfg)

        rep_resp = self.client.get("/spy/api/report")
        self.assertEqual(rep_resp.status_code, 200)
        report = rep_resp.json()
        self.assertIn("summary", report)
        self.assertIn("products", report)
        self.assertEqual(report["summary"]["total"], 0)

    def test_serialized_product_exposes_spend_cod_and_fallback_fields(self) -> None:
        scan_resp = self.client.post("/spy/api/scan", json={"query": "massager", "mock": True})
        self.assertEqual(scan_resp.status_code, 200)
        prod = scan_resp.json()["products"][0]
        for key in ("est_spend_usd", "spend_basis", "is_cod_lander", "cod_score", "cod_signals", "fallback_image_url"):
            self.assertIn(key, prod)

    def test_scan_history_simulator_watchlist_and_tg_channels(self) -> None:
        scan_resp = self.client.post(
            "/spy/api/scan",
            json={
                "query": "neck massager",
                "countries": ["PL", "UA"],
                "mock": True,
                "winner_net_margin_usd": 20.0,
            },
        )
        self.assertEqual(scan_resp.status_code, 200)
        payload = scan_resp.json()
        self.assertEqual(payload["meta"]["query"], "neck massager")
        self.assertEqual(payload["summary"]["winners"], 1)

        # Scan history persisted
        scans = self.client.get("/spy/api/scans").json()["scans"]
        self.assertGreaterEqual(len(scans), 1)
        detail = self.client.get(f"/spy/api/scans/{scans[0]['id']}").json()
        self.assertEqual(detail["query"], "neck massager")

        # Simulator
        sim = self.client.post(
            "/spy/api/simulate",
            json={"retail_price_usd": 35.0, "china_wholesale_usd": 4.0, "drop_price_uah": 300, "rrc_price_uah": 1000},
        )
        self.assertEqual(sim.status_code, 200)
        self.assertIn("opportunity_score", sim.json())
        self.assertIn(sim.json()["recommended_model"], ("UA_COD", "CROSS_BORDER", "PASS"))

        # Watchlist CRUD
        self.assertEqual(self.client.post("/spy/api/watchlist", json={"product_key": "w1", "title": "Massager", "opportunity_score": 82.0}).status_code, 200)
        wl = self.client.get("/spy/api/watchlist").json()["items"]
        self.assertEqual(len(wl), 1)
        self.assertEqual(self.client.delete("/spy/api/watchlist/w1").status_code, 200)

        # TG channels CRUD
        chans = self.client.get("/spy/api/tg-channels").json()["channels"]
        self.assertIsInstance(chans, list)
        add_ch = self.client.post("/spy/api/tg-channels", json={"handle": "https://t.me/s/my_drop_ua", "label": "My Drop"})
        self.assertEqual(add_ch.status_code, 200)
        self.assertEqual(add_ch.json()["channel"]["handle"], "my_drop_ua")
        self.assertEqual(self.client.delete("/spy/api/tg-channels/my_drop_ua").status_code, 200)

        # YML feeds CRUD
        yml_add = self.client.post(
            "/spy/api/yml-feeds",
            json={"url": "https://drop-test.ua/prom.xml", "label": "Odesa XML", "test_fetch": False},
        )
        self.assertEqual(yml_add.status_code, 200)
        self.assertEqual(yml_add.json()["feed"]["label"], "Odesa XML")
        self.assertEqual(len(self.client.get("/spy/api/yml-feeds").json()["feeds"]), 1)
        self.assertEqual(self.client.delete("/spy/api/yml-feeds?url=https://drop-test.ua/prom.xml").status_code, 200)

        # Exports
        csv_resp = self.client.get("/api/export/csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("ad_id", csv_resp.text)
        json_resp = self.client.get("/spy/api/export/json")
        self.assertEqual(json_resp.status_code, 200)
        self.assertEqual(len(json.loads(json_resp.text)), payload["summary"]["total"])
        md_resp = self.client.get("/spy/api/export/md")
        self.assertEqual(md_resp.status_code, 200)
        self.assertIn("text/markdown", md_resp.headers.get("content-type", ""))
        self.assertIn("| Item Name | Category | Price | Est. Spend | Link |", md_resp.text)

    def test_alert_endpoint_mock_and_404(self) -> None:
        scan_resp = self.client.post("/spy/api/scan", json={"query": "massager", "mock": True})
        self.assertEqual(scan_resp.status_code, 200)
        report = scan_resp.json()
        winner = next(p for p in report["products"] if p["margin"]["is_winner"])

        ok_resp = self.client.post("/spy/api/alert", json={"ad_id": winner["ad"]["ad_id"], "mock": True})
        self.assertEqual(ok_resp.status_code, 200)
        self.assertTrue(ok_resp.json()["sent"])

        missing_resp = self.client.post("/api/alert", json={"ad_id": "nonexistent-id", "mock": True})
        self.assertEqual(missing_resp.status_code, 404)

    def test_cli_serve_arguments_and_uvicorn_launch(self) -> None:
        args = _parse_args(["--serve", "--host", "127.0.0.1", "--port", "8085"])
        self.assertTrue(args.serve)
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 8085)

        with patch("uvicorn.run") as mock_uvicorn:
            rc = cli_main(["--serve", "--port", "8085"])
        self.assertEqual(rc, 0)
        mock_uvicorn.assert_called_once_with("web_app:app", host="0.0.0.0", port=8085)


if __name__ == "__main__":
    unittest.main()
