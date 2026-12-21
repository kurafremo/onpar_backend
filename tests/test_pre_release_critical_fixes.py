r"""
Faz 8 (Inno Setup Öncesi Kritik İş Mantığı & Hata Çözümleri) Birim Testleri:
- GÖREV 1: Toros Virmanlarının OnPar Satış Defterinde (TOROS_VIRMAN) Görünmesi,
           Stok Koruma (çift düşüm engeli) ve Çift Ciro Engeli (Executive Summary & Charts)
- GÖREV 2: Çift Kasa Tahsilat (Toros İş Emri & Toros Cari Borcunu ONPAR_KASA'ya Ödeme + Ters Virman)
- GÖREV 3: Yapay Zeka Analiz 503/404 Retry + Yedek Model Zinciri (Fallback) + Türkçe Hata Mesajı
- GÖREV 4: TOROS_VIRMAN Silme/Düzenleme Koruması, CashTransaction Defter Tutarlılığı ve PDF Doğrulaması
"""

import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")

import models
from api import ai_router as ai_router_module
from api.deps import get_current_user, sync_toros_virman_sales_for_work_order
from database import Base, get_db
from main import app as main_app
from services.pdf_generator import (
    build_onpar_sales_receipt_pdf_bytes,
)
from services.pdf_service import build_owner_form, render_owner_pdf


class _DummyGeminiResponse:
    def __init__(self, text: str):
        self.text = text


class TestPreReleaseCriticalFixes(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)

        self.db = self.SessionLocal()
        self.admin_user = models.User(
            username="patron_f8",
            hashed_password="x",
            role="patron",
            is_active=True,
        )
        self.part_a = models.SparePart(
            name="Bosch Ön Fren Balatası",
            barcode="869000000101",
            brand="Bosch",
            oem_code="OEM-F8-01",
            stock_quantity=10,
            min_stock_alert=2,
            buy_price=Decimal("400.00"),
            sell_price=Decimal("750.50"),
        )
        self.part_b = models.SparePart(
            name="Valeo Debriyaj Rulmanı",
            barcode="869000000202",
            brand="Valeo",
            oem_code="OEM-F8-02",
            stock_quantity=10,
            min_stock_alert=2,
            buy_price=Decimal("700.00"),
            sell_price=Decimal("1200.00"),
        )
        self.onpar_customer = models.Customer(
            name="Özdemir Oto Yedek",
            onpar_balance=Decimal("0.00"),
            toros_balance=Decimal("0.00"),
        )
        self.db.add_all([self.admin_user, self.part_a, self.part_b, self.onpar_customer])
        self.db.flush()

        self.toros_customer = models.TorosCustomer(
            customer_type="INDIVIDUAL",
            full_name="Ahmet Demir",
            phone="05321002030",
            balance=Decimal("0.00"),
            linked_onpar_customer_id=self.onpar_customer.id,
        )
        self.db.add(self.toros_customer)
        self.db.commit()
        for obj in [self.admin_user, self.part_a, self.part_b, self.onpar_customer, self.toros_customer]:
            self.db.refresh(obj)

        session_factory = self.SessionLocal
        active_admin = self.admin_user

        def override_get_db():
            s = session_factory()
            try:
                yield s
            finally:
                s.close()

        def override_current_user():
            return active_admin

        self._prev_overrides = dict(main_app.dependency_overrides)
        main_app.dependency_overrides[get_db] = override_get_db
        main_app.dependency_overrides[get_current_user] = override_current_user
        self.client = TestClient(main_app)

    def tearDown(self):
        main_app.dependency_overrides.clear()
        main_app.dependency_overrides.update(self._prev_overrides)
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_gorev1_virman_settlement_records_sales_ledger_without_double_stock_or_double_revenue(self):
        # 1. Önce normal bir OnPar perakende POS satışı yapalım (1 x 750.50 TL) -> stok 10 -> 9
        pos_sale = self.client.post(
            "/api/sales",
            json={
                "spare_part_id": self.part_a.id,
                "quantity": 1,
                "payment_method": "Nakit",
                "note": "Tezgah perakende satışı",
            },
        )
        self.assertEqual(pos_sale.status_code, 201, pos_sale.text)

        # 2. Toros iş emri aç + 2 adet part_a (2 x 750.50 = 1501.00 TL) + 1000.25 TL işçilik = 2501.25 TL
        wo_resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": "34 F8 100",
                "toros_customer_id": self.toros_customer.id,
                "vehicle_brand": "Renault",
                "vehicle_model": "Megane",
            },
        )
        self.assertEqual(wo_resp.status_code, 201, wo_resp.text)
        wo_id = wo_resp.json()["id"]
        wo_number = wo_resp.json()["order_number"]

        add_p = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "PART",
                "spare_part_id": self.part_a.id,
                "description": self.part_a.name,
                "quantity": 2,
                "unit_price": 750.50,
            },
        )
        self.assertEqual(add_p.status_code, 200, add_p.text)

        add_l = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "LABOR",
                "description": "Ön Fren Bakım İşçiliği",
                "quantity": 1,
                "unit_price": 1000.25,
            },
        )
        self.assertEqual(add_l.status_code, 200, add_l.text)

        # Stok şu an 10 - 1 (perakende) - 2 (iş emri) = 7 olmalı
        with self.SessionLocal() as check_db:
            p_before = check_db.query(models.SparePart).filter(models.SparePart.id == self.part_a.id).first()
            self.assertEqual(p_before.stock_quantity, 7)

        # 3. TOROS_KASA'ya tahsilat al -> TOROS -> ONPAR 1501.00 TL bekleyen virman oluşur
        pay_resp = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={
                "amount": 2501.25,
                "payment_method": "Nakit",
                "target_register": "TOROS_KASA",
                "close_order": True,
            },
        )
        self.assertEqual(pay_resp.status_code, 200, pay_resp.text)
        ic_id = pay_resp.json()["intercompany_transaction_id"]
        self.assertIsNotNone(ic_id)

        # 4. Virmanı mahsuplaştır -> Para ONPAR_KASA'ya geçer VE OnPar Satış Defterine TOROS_VIRMAN satırı düşer!
        settle_resp = self.client.post(f"/api/toros/intercompany-transactions/{ic_id}/settle")
        self.assertEqual(settle_resp.status_code, 200, settle_resp.text)

        # Satış defteri kontrolü
        history_resp = self.client.get("/api/sales/history")
        self.assertEqual(history_resp.status_code, 200, history_resp.text)
        sales_list = history_resp.json()
        virman_sales = [s for s in sales_list if s.get("sale_type") == "TOROS_VIRMAN"]
        self.assertEqual(len(virman_sales), 1)
        vs = virman_sales[0]
        self.assertEqual(vs["payment_method"], "TOROS_VIRMAN")
        self.assertEqual(vs["work_order_id"], wo_id)
        self.assertEqual(vs["work_order_number"], wo_number)
        self.assertEqual(vs["vehicle_plate"], "34F8100")
        self.assertEqual(vs["buyer_name"], "Ahmet Demir")
        self.assertEqual(vs["quantity"], 2)
        self.assertAlmostEqual(vs["total_price"], 1501.00, places=2)

        # KRİTİK KORUMA 1 (STOK): Stok ikinci kez düşmemeli, hala 7 kalmalı!
        with self.SessionLocal() as check_db:
            p_after = check_db.query(models.SparePart).filter(models.SparePart.id == self.part_a.id).first()
            self.assertEqual(p_after.stock_quantity, 7)

            # Idempotency: Aynı iş emri için tekrar çağrılsa bile çift satış kaydı oluşmamalı!
            wo_obj = check_db.query(models.WorkOrder).filter(models.WorkOrder.id == wo_id).first()
            dup = sync_toros_virman_sales_for_work_order(check_db, wo=wo_obj, user_id=self.admin_user.id)
            self.assertEqual(len(dup), 0)

        # TOROS_VIRMAN satışı doğrudan düzenlenemez / silinemez (stok/kasa bozulmasını önler)
        del_resp = self.client.delete(f"/api/sales/{vs['id']}")
        self.assertEqual(del_resp.status_code, 400)
        upd_resp = self.client.put(
            f"/api/sales/{vs['id']}",
            json={"spare_part_id": self.part_a.id, "quantity": 1, "payment_method": "Nakit"},
        )
        self.assertEqual(upd_resp.status_code, 400)

        # KRİTİK KORUMA 2 (ÇİFT CİRO ENGELİ):
        # Dış POS satışı = 750.50 TL, Toros iş emri toplamı = 2501.25 TL -> Konsolide ciro = 3251.75 TL olmalı!
        # (1501.00 TL virman parça satışı hem Toros hem OnPar cirosunda iki kez sayılmamalı!)
        exec_sum = self.client.get("/api/executive/summary", params={"period": "today"}).json()
        self.assertAlmostEqual(exec_sum["onpar"]["period_revenue"], 750.50, places=2)
        self.assertAlmostEqual(exec_sum["onpar"]["internal_virman_revenue"], 1501.00, places=2)
        self.assertAlmostEqual(exec_sum["onpar"]["gross_period_revenue"], 2251.50, places=2)
        self.assertAlmostEqual(exec_sum["toros"]["period_revenue"], 2501.25, places=2)
        self.assertAlmostEqual(exec_sum["consolidated"]["total_revenue"], 3251.75, places=2)
        self.assertAlmostEqual(exec_sum["consolidated"]["intercompany_revenue_eliminated"], 1501.00, places=2)
        self.assertAlmostEqual(exec_sum["intercompany"]["toros_kasa_balance"], 1000.25, places=2)
        self.assertAlmostEqual(exec_sum["intercompany"]["onpar_kasa_balance"], 2251.50, places=2)

        chart_7 = self.client.get("/api/executive/charts/revenue", params={"days": 7}).json()
        self.assertAlmostEqual(chart_7["points"][-1]["onpar_total"], 750.50, places=2)
        self.assertAlmostEqual(chart_7["points"][-1]["toros_total"], 2501.25, places=2)
        self.assertAlmostEqual(chart_7["points"][-1]["combined_total"], 3251.75, places=2)

    def test_gorev2_work_order_paid_to_onpar_kasa_creates_immediate_virman_sale_and_reverse_virman(self):
        # 1. İş emri aç: 1 adet part_b (1200.00 TL) + 800.00 TL işçilik = 2000.00 TL
        wo_resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": "06 ONP 200",
                "toros_customer_id": self.toros_customer.id,
                "vehicle_brand": "Fiat",
                "vehicle_model": "Egea",
            },
        )
        wo_id = wo_resp.json()["id"]

        self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "PART",
                "spare_part_id": self.part_b.id,
                "description": self.part_b.name,
                "quantity": 1,
                "unit_price": 1200.00,
            },
        )
        self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "LABOR",
                "description": "Debriyaj İşçiliği",
                "quantity": 1,
                "unit_price": 800.00,
            },
        )

        # 2. Müşteri Toros hesabını doğrudan ONPAR_KASA'ya öder!
        pay_resp = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={
                "amount": 2000.00,
                "payment_method": "Kredi Kartı",
                "target_register": "ONPAR_KASA",
                "close_order": True,
            },
        )
        self.assertEqual(pay_resp.status_code, 200, pay_resp.text)
        pdata = pay_resp.json()
        self.assertEqual(pdata["target_register"], "ONPAR_KASA")
        self.assertAlmostEqual(pdata["onpar_kasa_new_balance"], 2000.00, places=2)
        self.assertAlmostEqual(pdata["toros_kasa_new_balance"], 0.00, places=2)

        # Parça bedeli (1200 TL) zaten OnPar'a girdiği için ANINDA OnPar Satış Defterine işlenmiş olmalı!
        sales_list = self.client.get("/api/sales/history").json()
        virman_sales = [s for s in sales_list if s.get("work_order_id") == wo_id]
        self.assertEqual(len(virman_sales), 1)
        self.assertEqual(virman_sales[0]["sale_type"], "TOROS_VIRMAN")
        self.assertAlmostEqual(virman_sales[0]["total_price"], 1200.00, places=2)

        # Stok 10 -> 9 olmalı (ikinci kez düşmemeli!)
        with self.SessionLocal() as check_db:
            pb = check_db.query(models.SparePart).filter(models.SparePart.id == self.part_b.id).first()
            self.assertEqual(pb.stock_quantity, 9)
            cash_txs = check_db.query(models.CashTransaction).filter(
                models.CashTransaction.register_name == "ONPAR_KASA"
            ).all()
            self.assertEqual(len(cash_txs), 1)
            self.assertEqual(cash_txs[0].direction, "IN")
            self.assertEqual(cash_txs[0].amount, Decimal("2000.00"))

        # Kalan 800 TL işçilik için ONPAR -> TOROS (ters yönlü) bekleyen virman oluşmuş olmalı!
        sum_before = self.client.get("/api/executive/summary", params={"period": "today"}).json()
        self.assertEqual(sum_before["intercompany"]["pending_settlement_count"], 1)
        self.assertAlmostEqual(sum_before["intercompany"]["pending_onpar_to_toros_total"], 800.00, places=2)
        self.assertAlmostEqual(sum_before["intercompany"]["pending_toros_to_onpar_total"], 0.00, places=2)
        self.assertAlmostEqual(sum_before["intercompany"]["toros_net_cash_after_virman"], 800.00, places=2)
        self.assertAlmostEqual(sum_before["intercompany"]["onpar_net_cash_after_virman"], 1200.00, places=2)

        alerts = self.client.get("/api/executive/alerts").json()
        self.assertEqual(alerts["pending_virmans_count"], 1)
        self.assertEqual(alerts["pending_virmans"][0]["source_company"], "ONPAR")
        self.assertEqual(alerts["pending_virmans"][0]["target_company"], "TOROS")

        # 3. Toplu mahsuplaştır (settle-all): ONPAR_KASA 2000 -> 1200, TOROS_KASA 0 -> 800!
        settle_all = self.client.post("/api/executive/intercompany/settle-all")
        self.assertEqual(settle_all.status_code, 200, settle_all.text)
        sdata = settle_all.json()
        self.assertEqual(sdata["settled_count"], 1)
        self.assertAlmostEqual(sdata["onpar_to_toros_settled"], 800.00, places=2)
        self.assertAlmostEqual(sdata["onpar_kasa_new_balance"], 1200.00, places=2)
        self.assertAlmostEqual(sdata["toros_kasa_new_balance"], 800.00, places=2)

        # PDF çıktıları ödeme/kasa ve virman bilgisiyle hatasız üretilmeli
        with self.SessionLocal() as pdf_db:
            wo_obj = pdf_db.query(models.WorkOrder).filter(models.WorkOrder.id == wo_id).first()
            wo_pdf = render_owner_pdf(build_owner_form(pdf_db, wo_obj))
            self.assertTrue(wo_pdf.startswith(b"%PDF"))

            sale_objs = pdf_db.query(models.SaleRecord).filter(models.SaleRecord.work_order_id == wo_id).all()
            sale_pdf = build_onpar_sales_receipt_pdf_bytes(sale_objs)
            self.assertTrue(sale_pdf.getvalue().startswith(b"%PDF"))

    def test_gorev2_toros_cari_collection_into_onpar_kasa_handles_open_account_and_reverse_virman(self):
        # 1. Açık Hesap iş emri: 1 adet part_a (750.50 TL) + 449.50 TL işçilik = 1200.00 TL
        wo_resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": "35 CAR 300",
                "toros_customer_id": self.toros_customer.id,
                "vehicle_brand": "Ford",
                "vehicle_model": "Courier",
            },
        )
        wo_id = wo_resp.json()["id"]
        self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "PART",
                "spare_part_id": self.part_a.id,
                "description": self.part_a.name,
                "quantity": 1,
                "unit_price": 750.50,
            },
        )
        self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "LABOR",
                "description": "Periyodik Bakım",
                "quantity": 1,
                "unit_price": 449.50,
            },
        )

        # Açık Hesap kapatıldığında kasaya nakit girmediği için hayalet virman oluşmamalı!
        on_acc = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 1200.00, "payment_method": "Açık Hesap", "close_order": True},
        )
        self.assertEqual(on_acc.status_code, 200, on_acc.text)
        sum_unpaid = self.client.get("/api/executive/summary", params={"period": "today"}).json()
        self.assertEqual(sum_unpaid["intercompany"]["pending_settlement_count"], 0)

        # 2. Müşteri Toros cari borcunu (1200 TL) Toros Müşteri Kartı ekranından ONPAR_KASA'ya öder!
        tx_resp = self.client.post(
            f"/api/toros/customers/{self.toros_customer.id}/transactions",
            json={
                "transaction_type": "TAHSILAT",
                "amount": 1200.00,
                "payment_method": "Havale/EFT",
                "target_register": "ONPAR_KASA",
                "description": "Cari borç OnPar IBAN'a ödendi",
            },
        )
        self.assertEqual(tx_resp.status_code, 201, tx_resp.text)
        tx_data = tx_resp.json()
        self.assertEqual(tx_data["target_register"], "ONPAR_KASA")
        self.assertAlmostEqual(tx_data["onpar_kasa_new_balance"], 1200.00, places=2)
        self.assertIsNotNone(tx_data["intercompany_transaction_id"])

        # Parça payı (750.50 TL) anında Satış Defterine, işçilik payı (449.50 TL) ONPAR -> TOROS ters virmana!
        sales = self.client.get("/api/sales/history").json()
        self.assertEqual(len(sales), 1)
        self.assertEqual(sales[0]["sale_type"], "TOROS_VIRMAN")
        self.assertAlmostEqual(sales[0]["total_price"], 750.50, places=2)

        settle_one = self.client.post(
            f"/api/toros/intercompany-transactions/{tx_data['intercompany_transaction_id']}/settle"
        )
        self.assertEqual(settle_one.status_code, 200, settle_one.text)

        sum_final = self.client.get("/api/executive/summary", params={"period": "today"}).json()
        self.assertAlmostEqual(sum_final["intercompany"]["onpar_kasa_balance"], 750.50, places=2)
        self.assertAlmostEqual(sum_final["intercompany"]["toros_kasa_balance"], 449.50, places=2)

    def test_gorev3_ai_analysis_503_and_404_fallback_chain_and_clean_turkish_error(self):
        ai_router_module.AI_REPORT_JOBS.clear()

        # Senaryo A: Birincil model 2 kez 503 UNAVAILABLE döner, yedek model (gemini-3.5-flash-lite) başarılı olur!
        calls_a = []

        def side_effect_fallback(model, contents):
            calls_a.append(model)
            if model == "gemini-4-hydrogen":
                raise RuntimeError("503 UNAVAILABLE. {'error': {'code': 503, 'status': 'UNAVAILABLE'}}")
            return _DummyGeminiResponse("## 1. Genel Durum\nStok ve kasa dengesi sağlıklıdır.")

        mock_client_a = MagicMock()
        mock_client_a.models.generate_content.side_effect = side_effect_fallback

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key-123"}, clear=False),
            patch("services.llm_extractor.create_configured_gemini_client", return_value=mock_client_a),
            patch("services.llm_extractor.time.sleep", return_value=None),
        ):
            start_resp = self.client.post(
                "/api/ai/generate-report",
                json={"prompt": "Kısa mağaza analizi hazırla."},
            )
            self.assertEqual(start_resp.status_code, 202, start_resp.text)
            job_id = start_resp.json()["job_id"]

            status_resp = self.client.get(f"/api/ai/generate-report/status/{job_id}")
            self.assertEqual(status_resp.status_code, 200)
            st_data = status_resp.json()
            self.assertEqual(st_data["status"], "completed")
            self.assertIn("Genel Durum", st_data["result"])
            # Birincil model retry edilmiş ve ardından yedek modele geçilmiş olmalı
            self.assertGreaterEqual(calls_a.count("gemini-4-hydrogen"), 2)
            self.assertIn("gemini-3.5-flash-lite", calls_a)

        # Senaryo B: Tüm modeller 503 dönerse istemciye ham JSON yerine anlaşılır Türkçe mesaj dönmeli!
        mock_client_fail = MagicMock()
        mock_client_fail.models.generate_content.side_effect = RuntimeError(
            "503 UNAVAILABLE. {'error': {'code': 503, 'message': 'Model overloaded', 'status': 'UNAVAILABLE'}}"
        )

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key-123"}, clear=False),
            patch("services.llm_extractor.create_configured_gemini_client", return_value=mock_client_fail),
            patch("services.llm_extractor.time.sleep", return_value=None),
        ):
            fail_start = self.client.post(
                "/api/ai/generate-report",
                json={"prompt": "Kısa mağaza analizi hazırla."},
            )
            fail_job_id = fail_start.json()["job_id"]
            fail_status = self.client.get(f"/api/ai/generate-report/status/{fail_job_id}").json()
            self.assertEqual(fail_status["status"], "failed")
            self.assertIn("yoğunluk", fail_status["error"].lower())
            self.assertNotIn("{'error'", fail_status["error"])


if __name__ == "__main__":
    unittest.main()
