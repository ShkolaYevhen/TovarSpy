import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from config import Settings
from notifier import send_order_telegram_alert
from storage import list_orders, save_order
from web_app import create_app


class TestLandingBackendAndRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_landings.db"
        self.settings = Settings(_env_file=None, DB_PATH=str(self.db_path))
        self.app = create_app(output_dir=Path(self.tmp_dir.name), settings=self.settings)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_storage_save_and_list_orders(self) -> None:
        created = save_order(
            self.db_path,
            landing="1",
            name="Олександр",
            phone="+380991112233",
            bundle="20W FAE-3920 x2 (-5%) = 646 грн",
            ip="127.0.0.1",
            user_agent="TestUA",
        )
        self.assertGreater(created["id"], 0)
        self.assertEqual(created["landing"], "1")
        blank_order = save_order(
            self.db_path,
            landing="2",
            name="Марія",
            phone="+380671234567",
            bundle="",
        )
        rows = list_orders(self.db_path, limit=10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], blank_order["id"])
        self.assertEqual(rows[0]["bundle"], "")

    def test_get_landing_routes_direct_and_forwarded_prefix(self) -> None:
        for path in ("/1", "/1/", "/2", "/2/"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/html", resp.headers.get("content-type", ""))

        fwd1 = self.client.get("/", headers={"X-Forwarded-Prefix": "/1"})
        self.assertEqual(fwd1.status_code, 200)
        self.assertIn("LED", fwd1.text)
        for marker in ("290", "340", "LA-03", "FAE-3920", "5000", "-5%", "-10%", "-15%", "max-width: 480px"):
            self.assertIn(marker, fwd1.text)
        # Radio group must not carry a required attribute so blank submission works
        self.assertNotIn('type="radio" name="bundle" required', fwd1.text)

        asset_direct = self.client.get("/1/assets/la03-hero.webp")
        self.assertEqual(asset_direct.status_code, 200)
        self.assertIn("image/webp", asset_direct.headers.get("content-type", ""))

        asset_fwd = self.client.get("/assets/fae-hero.webp", headers={"X-Forwarded-Prefix": "/1"})
        self.assertEqual(asset_fwd.status_code, 200)
        self.assertEqual(self.client.get("/1/assets/../index.html").status_code, 404)

        fwd2 = self.client.get("/", headers={"X-Forwarded-Prefix": "/2"})
        self.assertEqual(fwd2.status_code, 200)
        self.assertIn("Жилет", fwd2.text)
        for marker in ("OneSize", "1 490", "2 690", "40 000", "A17", "9 зон", "43", "57", "69", "max-width: 480px"):
            self.assertIn(marker, fwd2.text)
        self.assertNotIn("2xl", fwd2.text.lower())
        self.assertNotIn("xxl", fwd2.text.lower())
        self.assertNotIn('type="radio" name="bundle" required', fwd2.text)

        for img_name in ("vest-hero.webp", "vest-2.webp", "vest-3.webp", "vest-4.webp", "pb-hero.webp", "pb-2.webp", "pb-3.webp"):
            r_direct = self.client.get(f"/2/assets/{img_name}")
            self.assertEqual(r_direct.status_code, 200, img_name)
            self.assertIn("image/webp", r_direct.headers.get("content-type", ""))
            r_fwd = self.client.get(f"/assets/{img_name}", headers={"X-Forwarded-Prefix": "/2"})
            self.assertEqual(r_fwd.status_code, 200, img_name)

        spy_resp = self.client.get("/spy/")
        self.assertEqual(spy_resp.status_code, 200)
        self.assertIn("TovarSpy", spy_resp.text)

    @patch("web_app.send_order_telegram_alert", new_callable=AsyncMock, return_value=False)
    def test_order_submission_json_and_form_with_optional_blank_bundle(self, mock_tg: AsyncMock) -> None:
        r1 = self.client.post(
            "/1/order",
            json={"name": "Іван", "phone": "+380501112233", "bundle": "15W LA-03 x3 (-10%) — 783 грн"},
        )
        self.assertEqual(r1.status_code, 200)
        j1 = r1.json()
        self.assertTrue(j1["ok"])
        self.assertEqual(j1["order"]["landing"], "1")
        self.assertEqual(j1["order"]["bundle"], "15W LA-03 x3 (-10%) — 783 грн")

        # Critical: blank or omitted radio bundle must still submit cleanly
        r_blank_json = self.client.post(
            "/order",
            headers={"X-Forwarded-Prefix": "/2"},
            json={"name": "Тарас", "phone": "+380631234567"},
        )
        self.assertEqual(r_blank_json.status_code, 200)
        j2 = r_blank_json.json()
        self.assertTrue(j2["ok"])
        self.assertEqual(j2["order"]["landing"], "2")
        self.assertEqual(j2["order"]["bundle"], "")

        # Standard HTML form-urlencoded submission with blank bundle
        r_form = self.client.post(
            "/2/order",
            data={"name": "Ольга", "phone": "0975554433", "bundle": ""},
        )
        self.assertEqual(r_form.status_code, 200)
        self.assertIn("Ольга", r_form.text)
        self.assertIn("Уточнить менеджер", r_form.text)

        # Orders API via /spy/api/orders works cleanly
        orders_resp = self.client.get("/spy/api/orders")
        self.assertEqual(orders_resp.status_code, 200)
        self.assertEqual(orders_resp.json()["total"], 3)
        self.assertEqual(mock_tg.await_count, 3)

        # Validation error still triggers if phone is missing
        bad = self.client.post("/1/order", json={"name": "Тест", "phone": ""})
        self.assertEqual(bad.status_code, 400)


class TestOrderTelegramNotifier(unittest.IsolatedAsyncioTestCase):
    async def test_send_order_telegram_alert_skips_when_unconfigured(self) -> None:
        settings = Settings(_env_file=None, TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
        sent = await send_order_telegram_alert(
            {"id": 1, "landing": "1", "name": "Тест", "phone": "+380991112233", "bundle": ""},
            settings=settings,
        )
        self.assertFalse(sent)


if __name__ == "__main__":
    unittest.main()
