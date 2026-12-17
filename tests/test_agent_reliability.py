"""
On-Par Enterprise ERP - Agent Observability, Reliability & Sanity Checks Unit Test Suite
Google Shopping Konsensüs, Sıkı Marka Doğrulaması (Strict Brand Matching) ve Zero-Touch Onay Testleri.
"""

import asyncio
import os
import sys
import unittest
from unittest.mock import MagicMock, AsyncMock, patch

# Proje dizinini ekle ve birim testlerde canlı PostgreSQL yerine izole bellek içi SQLite kullan
os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.settings import settings
import models
from schemas.pricing import ExtractedMarketData
from services.pricing_engine import (
    validate_scraped_price_data,
    PricingAgentEngine,
    calculate_price_change_percent,
    process_cross_company_payment
)
from api.toros_router import (
    collect_cross_company_payment,
    recalculate_work_order_totals,
    add_work_order_item
)
from services.pdf_generator import (
    generate_toros_work_order_pdf,
    generate_onpar_sale_receipt_pdf
)
from schemas.toros import CrossCompanyPaymentCreate, WorkOrderItemCreate, WorkOrderItemType
from sqlalchemy import Numeric
from decimal import Decimal
from fastapi import HTTPException
from services.scraper import (
    AutomotiveMarketScraper,
    detect_antibot_challenge,
    parse_turkish_price_text,
    extract_prices_and_cards_from_html,
    build_google_shopping_url
)
from services.llm_extractor import check_brand_compatibility
from services.structured_logger import AgentStructuredAudit
from api.pricing_router import (
    get_spare_parts_pending_approvals,
    approve_proposed_price,
    reject_proposed_price
)


class TestAgentObservabilityAndReliability(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.engine = PricingAgentEngine()
        self.mock_part = models.SparePart(
            id=101,
            name="Ön Fren Balatası",
            brand="Bosch",
            oem_code="12345678",
            buy_price=1000.0,
            sell_price=1400.0,
            is_deleted=False,
            needs_manual_review=False,
            proposed_buy_price=None
        )
        self.mock_db = MagicMock()

    # =========================================================================
    # 1. GOOGLE SHOPPING SCRAPING & MEDIAN CONSENSUS
    # =========================================================================

    def test_parse_turkish_price_text(self):
        """Türkçe e-ticaret fiyat metinleri doğru float değerlere çevrilmelidir."""
        self.assertEqual(parse_turkish_price_text("1.450,50 TL"), 1450.50)
        self.assertEqual(parse_turkish_price_text("₺ 750"), 750.00)
        self.assertEqual(parse_turkish_price_text("2.199 TL"), 2199.00)
        self.assertEqual(parse_turkish_price_text("450,00 TL"), 450.00)
        self.assertEqual(parse_turkish_price_text("₺1.250,00"), 1250.00)
        self.assertEqual(parse_turkish_price_text("50 TL"), 50.00)

    def test_google_shopping_median_filters_extreme_outliers(self):
        """Google Shopping sonuçlarından hesaplanan ortanca (median) fiyat, uç değerleri (outlier) elemeli."""
        # Senaryo: 480, 500, 520 TL'lik balata arasına 5.000 TL'lik yanlış ürün/takım karışması
        raw_html = """
        <html>
            <body>
                <div class="sh-dgr__content">
                    <h3>Bosch Ön Fren Balatası Egea</h3>
                    <span class="a8Pemb">480,00 TL</span>
                </div>
                <div class="sh-dgr__content">
                    <h3>Bosch Balata Takımı</h3>
                    <span class="a8Pemb">500,00 TL</span>
                </div>
                <div class="sh-dgr__content">
                    <h3>Bosch Egea Ön Balata</h3>
                    <span class="a8Pemb">520,00 TL</span>
                </div>
                <div class="sh-dgr__content">
                    <h3>Hatalı Listeleme / Komple Aksesuarlı Motor Parçası</h3>
                    <span class="a8Pemb">5.000,00 TL</span>
                </div>
            </body>
        </html>
        """
        prices, median_price, items = extract_prices_and_cards_from_html(raw_html)
        self.assertEqual(len(prices), 4)
        # 480, 500, 520, 5000 -> Median: (500 + 520) / 2 = 510.0
        self.assertEqual(median_price, 510.0)
        self.assertLess(median_price, 1000.0)  # 5000 TL uç değeri ortancayı saptıramaz

    def test_build_google_shopping_url(self):
        """Google Shopping arama URL'si brand ve oem_code ile &tbm=shop parametresiyle üretilmelidir."""
        url = build_google_shopping_url(oem_code="0242235667", brand="Bosch")
        self.assertIn("tbm=shop", url)
        self.assertIn("Bosch", url)
        self.assertIn("0242235667", url)

    # =========================================================================
    # 2. STRICT BRAND MATCHING (CRITICAL)
    # =========================================================================

    def test_strict_brand_matching_detects_mismatch(self):
        """Katalog markası 'Bosch' iken çekilen ürün 'Opar' veya 'MGA' ise BRAND_MISMATCH bayrağı açılmalıdır."""
        # 1. Programatik kontrol
        is_compat, msg = check_brand_compatibility(catalog_brand="Bosch", detected_brand="Opar")
        self.assertFalse(is_compat)
        self.assertIn("BRAND_MISMATCH", msg)

        # 2. validate_scraped_price_data entegrasyonu
        market_data_opar = ExtractedMarketData(
            oem_code="12345678",
            brand="Opar",
            brand_detected="Opar",
            brand_match=False,
            validation_error="BRAND_MISMATCH",
            price=800.0,
            in_stock=True
        )
        is_valid, reason, details = validate_scraped_price_data(
            catalog_price=1000.0,
            market_data=market_data_opar,
            catalog_brand="Bosch"
        )
        self.assertFalse(is_valid)
        self.assertEqual(reason, "BRAND_MISMATCH")

    def test_strict_brand_matching_accepts_correct_brand(self):
        """Katalog markası 'Bosch' ve çekilen ürün 'Bosch' ise marka doğrulaması başarılı olmalıdır."""
        is_compat, _ = check_brand_compatibility(catalog_brand="Bosch", detected_brand="Bosch")
        self.assertTrue(is_compat)

        market_data_bosch = ExtractedMarketData(
            oem_code="12345678",
            brand="Bosch",
            brand_detected="Bosch",
            brand_match=True,
            price=1050.0,
            in_stock=True
        )
        is_valid, reason, _ = validate_scraped_price_data(
            catalog_price=1000.0,
            market_data=market_data_bosch,
            catalog_brand="Bosch"
        )
        self.assertTrue(is_valid)
        self.assertIn(reason, ["VALID", "MANUAL_REVIEW_NEEDED"])

    # =========================================================================
    # 3. DATA VALIDATION & CATASTROPHIC SANITY CHECKS
    # =========================================================================

    def test_validation_rejects_zero_or_null_price(self):
        """Fiyat 0 veya None ise veri kesinlikle reddedilmelidir."""
        market_data_zero = ExtractedMarketData(
            oem_code="12345678",
            price=0.0,
            in_stock=False
        )
        is_valid, reason, _ = validate_scraped_price_data(
            catalog_price=1000.0,
            market_data=market_data_zero
        )
        self.assertFalse(is_valid)
        self.assertEqual(reason, "PRICE_ZERO_OR_NULL")

    def test_validation_rejects_catastrophic_price_spike_over_500_percent(self):
        """Katalog fiyatından %500 daha fazla olan uç değerler reddedilmelidir."""
        market_data_spike = ExtractedMarketData(
            oem_code="12345678",
            price=7000.0,
            in_stock=True
        )
        is_valid, reason, details = validate_scraped_price_data(
            catalog_price=1000.0,
            market_data=market_data_spike,
            max_deviation_pct=500.0
        )
        self.assertFalse(is_valid)
        self.assertEqual(reason, "CATASTROPHIC_PRICE_SPIKE")

    def test_validation_rejects_catastrophic_price_drop_over_85_percent(self):
        """Katalog fiyatından %85'ten fazla düşen değerler reddedilmelidir."""
        market_data_drop = ExtractedMarketData(
            oem_code="12345678",
            price=50.0,
            in_stock=True
        )
        is_valid, reason, _ = validate_scraped_price_data(
            catalog_price=1000.0,
            market_data=market_data_drop,
            min_drop_pct=85.0
        )
        self.assertFalse(is_valid)
        self.assertEqual(reason, "CATASTROPHIC_PRICE_DROP")

    # =========================================================================
    # 4. MASTER MANUAL APPROVAL WORKFLOW (ZERO-TOUCH POLICY)
    # =========================================================================

    def test_validate_scraped_price_data_returns_manual_review_needed_when_enabled(self):
        """REQUIRE_MANUAL_APPROVAL_FOR_ALL=True iken tüm geçerli veriler MANUAL_REVIEW_NEEDED dönmelidir."""
        market_data = ExtractedMarketData(
            oem_code="12345678",
            brand="Bosch",
            price=1050.0,
            in_stock=True
        )
        with patch.object(settings, "REQUIRE_MANUAL_APPROVAL_FOR_ALL", True):
            is_valid, status, details = validate_scraped_price_data(
                catalog_price=1000.0,
                market_data=market_data,
                catalog_brand="Bosch"
            )
            self.assertTrue(is_valid)
            self.assertEqual(status, "MANUAL_REVIEW_NEEDED")

    async def test_zero_touch_policy_forbids_mutating_buy_price(self):
        """Ajan ASLA part.buy_price = new_price yapmamalı; sadece proposed_buy_price ve needs_manual_review set edilmeli."""
        market_data = ExtractedMarketData(
            oem_code="12345678",
            brand="Bosch",
            price=1050.0,
            in_stock=True,
            source_site="GoogleShopping"
        )

        with patch.object(settings, "REQUIRE_MANUAL_APPROVAL_FOR_ALL", True):
            eval_result = await self.engine.evaluate_market_data(
                db=self.mock_db,
                part=self.mock_part,
                market_data=market_data,
                dry_run=False
            )

            # KONTROLLER:
            # 1. Ana alış fiyatı (buy_price) DEĞİŞMEMİŞ olmalı (1000.0 kalmalı)
            self.assertEqual(self.mock_part.buy_price, 1000.0)
            # 2. Önerilen alış fiyatı (proposed_buy_price) atanmış olmalı
            self.assertEqual(self.mock_part.proposed_buy_price, 1050.0)
            # 3. needs_manual_review True olmalı
            self.assertTrue(self.mock_part.needs_manual_review)
            # 4. Action MANUAL_REVIEW_NEEDED olmalı
            self.assertEqual(eval_result["action_taken"], "MANUAL_REVIEW_NEEDED")
            # 5. DB Commit çağrılmış olmalı
            self.mock_db.commit.assert_called()

    # =========================================================================
    # 5. FRONTEND APPROVALS API ENDPOINTS
    # =========================================================================

    def test_approve_proposed_price_endpoint(self):
        """approve-price/{part_id} çağrıldığında buy_price = proposed_buy_price olmalı ve bayrak sıfırlanmalıdır."""
        part = models.SparePart(
            id=202,
            name="Hava Filtresi",
            buy_price=200.0,
            sell_price=300.0,
            proposed_buy_price=250.0,
            needs_manual_review=True,
            is_deleted=False
        )

        db = MagicMock()
        db.query().filter().first.return_value = part
        mock_user = models.User(id=1, username="patron", role="patron")

        res = approve_proposed_price(part_id=202, db=db, current_user=mock_user)

        self.assertEqual(res["status"], "success")
        self.assertEqual(part.buy_price, 250.0)
        self.assertFalse(part.needs_manual_review)
        self.assertIsNone(part.proposed_buy_price)
        db.commit.assert_called()

    def test_reject_proposed_price_endpoint(self):
        """reject-price/{part_id} çağrıldığında proposed_buy_price temizlenmeli, buy_price korunmalıdır."""
        part = models.SparePart(
            id=303,
            name="Yağ Filtresi",
            buy_price=150.0,
            sell_price=220.0,
            proposed_buy_price=280.0,
            needs_manual_review=True,
            is_deleted=False
        )

        db = MagicMock()
        db.query().filter().first.return_value = part
        mock_user = models.User(id=1, username="patron", role="patron")

        res = reject_proposed_price(part_id=303, db=db, current_user=mock_user)

        self.assertEqual(res["status"], "success")
        self.assertEqual(part.buy_price, 150.0)  # Korundu
        self.assertFalse(part.needs_manual_review)
        self.assertIsNone(part.proposed_buy_price)
        db.commit.assert_called()

    # =========================================================================
    # 6. TOROS_KASA & INTERCOMPANY_TRANSACTION ATOMIC VIRMAN TESTS
    # =========================================================================

    def test_toros_kasa_and_intercompany_transaction_endpoint(self):
        """Toros kasasından yapılan On-Par cari tahsilatı müşteri onpar_balance borcunu düşmeli, Toros_Kasa'yı artırmalı ve Intercompany_Transaction oluşturmalıdır."""
        customer = models.Customer(id=10, name="Ahmet Usta", onpar_balance=5000.0, toros_balance=800.0)
        toros_kasa = models.Toros_Kasa(id=1, name="TOROS_KASA", balance=1200.0)

        db = MagicMock()

        def query_side_effect(model_cls):
            q = MagicMock()
            if model_cls is models.Customer:
                q.filter.return_value.with_for_update.return_value.first.return_value = customer
            elif model_cls is models.Toros_Kasa:
                q.filter.return_value.with_for_update.return_value.first.return_value = toros_kasa
            return q

        db.query.side_effect = query_side_effect
        mock_user = models.User(id=1, username="patron", role="patron")

        payload = CrossCompanyPaymentCreate(
            customer_id=10,
            amount=1500.0,
            payment_method="Nakit",
            work_order_id=77,
            description="Balata cari borç tahsilatı"
        )

        resp = collect_cross_company_payment(payment_in=payload, db=db, current_user=mock_user)

        self.assertEqual(resp.status, "SUCCESS")
        self.assertEqual(resp.previous_onpar_balance, 5000.0)
        self.assertEqual(resp.new_onpar_balance, 3500.0)
        self.assertEqual(customer.onpar_balance, Decimal("3500.00"))
        self.assertEqual(customer.toros_balance, Decimal("800.00"))  # Toros borcu değişmemeli!
        self.assertEqual(resp.toros_kasa_new_balance, 2700.0)
        self.assertEqual(toros_kasa.balance, Decimal("2700.00"))
        self.assertEqual(resp.virman_direction, "TOROS_KASA -> ONPAR_KASA")
        db.commit.assert_called_once()

    # =========================================================================
    # 7. FAZ 3: NUMERIC(10, 2), AYRIŞTIRILMIŞ CARİ VE ATOMİK STOK DÜŞÜMÜ TESTLERİ
    # =========================================================================

    def test_financial_columns_are_numeric_10_2(self):
        """Tüm finansal kolonlar Float yerine SQLAlchemy Numeric(10, 2) tipinde olmalı ve Customer tablosunda toros_balance / onpar_balance ayrışmalıdır."""
        self.assertNotIn("balance", models.Customer.__table__.c)
        self.assertIn("toros_balance", models.Customer.__table__.c)
        self.assertIn("onpar_balance", models.Customer.__table__.c)

        checked_columns = [
            models.SparePart.__table__.c.buy_price,
            models.SparePart.__table__.c.sell_price,
            models.Supplier.__table__.c.balance,
            models.Customer.__table__.c.toros_balance,
            models.Customer.__table__.c.onpar_balance,
            models.SaleRecord.__table__.c.unit_price,
            models.SaleRecord.__table__.c.total_price,
            models.CustomerTransaction.__table__.c.amount,
            models.SupplierTransaction.__table__.c.amount,
            models.WorkOrder.__table__.c.total_cost,
            models.WorkOrder.__table__.c.grand_total,
            models.WorkOrderItem.__table__.c.unit_price,
            models.WorkOrderItem.__table__.c.total_price,
            models.Toros_Kasa.__table__.c.balance,
            models.Intercompany_Transaction.__table__.c.amount,
        ]
        for col in checked_columns:
            self.assertIsInstance(col.type, Numeric, f"{col.name} sütunu Numeric(10, 2) olmalı!")
            self.assertEqual(col.type.precision, 10)
            self.assertEqual(col.type.scale, 2)

    def test_work_order_and_items_lifecycle_decimal_precision(self):
        """WorkOrders (vehicle_plate, complaints, total_cost) ve WorkOrderItems (spare_part_id) yaşam döngüsü Decimal hassasiyetle çalışmalıdır."""
        wo = models.WorkOrders(
            id=1,
            order_number="TOROS-2026-0099",
            customer_id=10,
            vehicle_plate="34ABC123",
            status="IN_PROGRESS",
            complaints="Frenlerden ses geliyor",
            total_cost=Decimal("0.00")
        )
        item_part = models.WorkOrderItems(
            id=1,
            work_order_id=1,
            item_type="PART",
            spare_part_id=101,
            description="Bosch Ön Fren Balatası",
            quantity=Decimal("2.00"),
            unit_price=Decimal("750.25"),
            total_price=Decimal("1500.50")
        )
        item_labor = models.WorkOrderItems(
            id=2,
            work_order_id=1,
            item_type="LABOR",
            spare_part_id=None,
            description="Ön Fren Değişim İşçiliği",
            quantity=Decimal("1.50"),
            unit_price=Decimal("600.00"),
            total_price=Decimal("900.00")
        )
        wo.items = [item_part, item_labor]

        recalculate_work_order_totals(wo)

        self.assertEqual(wo.vehicle_plate, "34ABC123")
        self.assertEqual(wo.complaints, "Frenlerden ses geliyor")
        self.assertEqual(item_part.spare_part_id, 101)
        self.assertEqual(wo.total_parts_amount, Decimal("1500.50"))
        self.assertEqual(wo.total_labor_amount, Decimal("900.00"))
        self.assertEqual(wo.total_cost, Decimal("2400.50"))
        self.assertEqual(wo.grand_total, Decimal("2400.50"))

    def test_add_work_order_part_deducts_spare_part_stock_atomically(self):
        """İş emrine PART eklendiğinde SpareParts tablosundan stok atomik olarak düşülmeli ve yetersiz stokta rollback yapılmalıdır."""
        wo = models.WorkOrder(
            id=50,
            order_number="TOROS-2026-0050",
            customer_id=10,
            vehicle_plate="06XYZ99",
            status="IN_PROGRESS",
            total_cost=Decimal("0.00")
        )
        wo.items = []
        part = models.SparePart(
            id=101,
            name="Bosch Triger Seti",
            oem_code="TRG-101",
            barcode="869000101",
            stock_quantity=5,
            min_stock_alert=2,
            buy_price=Decimal("2000.00"),
            sell_price=Decimal("2800.00"),
            is_deleted=False
        )

        db = MagicMock()

        def query_side_effect(model_cls):
            q = MagicMock()
            if model_cls is models.WorkOrder:
                q.filter.return_value.with_for_update.return_value.first.return_value = wo
            elif model_cls is models.SparePart:
                q.filter.return_value.with_for_update.return_value.first.return_value = part
            return q

        db.query.side_effect = query_side_effect

        def set_id_on_flush():
            for call in db.add.call_args_list:
                obj = call[0][0]
                if isinstance(obj, models.WorkOrderItem) and obj.id is None:
                    obj.id = 999

        db.flush.side_effect = set_id_on_flush
        mock_user = models.User(id=1, username="usta1", role="çalışan")

        # 1. Başarılı PART ekleme -> Stok 5'ten 3'e düşmeli, total_cost 5600.00 olmalı
        item_in = WorkOrderItemCreate(
            item_type=WorkOrderItemType.PART,
            spare_part_id=101,
            description="Bosch Triger Seti",
            quantity=2.0,
            unit_price=2800.0
        )
        resp = add_work_order_item(work_order_id=50, item_in=item_in, db=db, current_user=mock_user)
        self.assertEqual(part.stock_quantity, 3)
        self.assertTrue(resp.stock_deducted)
        self.assertEqual(resp.spare_part_id, 101)
        self.assertEqual(wo.total_cost, Decimal("5600.00"))
        db.commit.assert_called_once()

        # 2. Yetersiz stok (kalan 3 iken 10 adet isteme) -> 400 HTTPException ve rollback
        item_excess = WorkOrderItemCreate(
            item_type=WorkOrderItemType.PART,
            spare_part_id=101,
            description="Bosch Triger Seti",
            quantity=10.0,
            unit_price=2800.0
        )
        with self.assertRaises(HTTPException) as ctx:
            add_work_order_item(work_order_id=50, item_in=item_excess, db=db, current_user=mock_user)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(part.stock_quantity, 3)  # Stok bozulmamalı
        db.rollback.assert_called()

    # =========================================================================
    # 8. FAZ 4: TOROS SERVİS FORMU & ONPAR SATIŞ FİŞİ PDF GENERATOR TESTLERİ
    # =========================================================================

    def test_generate_toros_work_order_pdf_creates_valid_pdf_file(self):
        """TOROS TAMİRHANE SERVİS FORMU PDF'i üretilmeli ve statik dosya yoluna kaydedilmelidir."""
        customer = models.Customer(id=10, name="Mehmet Yılmaz", phone="05551234567", onpar_balance=Decimal("1200.00"))
        vehicle = models.TorosVehicle(id=5, plate="34ABC123", brand="Renault", model="Megane IV", year=2022, last_km=85000)
        wo = models.WorkOrder(
            id=88,
            order_number="TOROS-2026-0088",
            vehicle_id=5,
            vehicle_plate="34ABC123",
            customer_id=10,
            status="CLOSED",
            complaints="Periyodik bakım ve ön balata değişimi",
            diagnosis="Ön balata ve yağ filtresi yenilendi",
            total_parts_amount=Decimal("1500.50"),
            total_labor_amount=Decimal("900.00"),
            discount_amount=Decimal("0.00"),
            total_cost=Decimal("2400.50"),
            grand_total=Decimal("2400.50")
        )
        wo.customer = customer
        wo.vehicle = vehicle
        wo.items = [
            models.WorkOrderItem(
                id=1,
                work_order_id=88,
                item_type="PART",
                spare_part_id=101,
                description="Bosch Ön Fren Balatası",
                quantity=Decimal("1.00"),
                unit_price=Decimal("1500.50"),
                total_price=Decimal("1500.50")
            ),
            models.WorkOrderItem(
                id=2,
                work_order_id=88,
                item_type="LABOR",
                description="Periyodik Bakım İşçiliği",
                quantity=Decimal("1.50"),
                unit_price=Decimal("600.00"),
                total_price=Decimal("900.00")
            )
        ]

        db = MagicMock()
        db.query().filter().first.return_value = wo

        file_path, static_url, pdf_buf = generate_toros_work_order_pdf(db=db, work_order_id=88)

        self.assertTrue(os.path.exists(file_path))
        self.assertTrue(static_url.startswith("/static/pdfs/TOROS_SERVIS_FORMU_"))
        self.assertTrue(pdf_buf.getvalue().startswith(b"%PDF"))
        self.assertEqual(wo.invoice_pdf_path, static_url)

    def test_generate_onpar_sale_receipt_pdf_creates_valid_pdf_file(self):
        """ONPAR YEDEK PARÇA SATIŞ FİŞİ PDF'i Decimal(10,2) hassasiyetle üretilmelidir."""
        customer = models.Customer(
            id=20,
            name="Kardeşler Oto",
            company_name="Kardeşler Otomotiv Ltd.",
            onpar_balance=Decimal("4250.75"),
            toros_balance=Decimal("600.00")
        )
        sale = models.SaleRecord(
            id=501,
            spare_part_id=101,
            part_name="Valeo Debriyaj Seti",
            quantity=2,
            unit_price=Decimal("2125.38"),
            total_price=Decimal("4250.76"),
            payment_method="Açık Hesap",
            customer_id=20
        )
        sale.customer = customer

        db = MagicMock()

        def query_side_effect(model_cls):
            q = MagicMock()
            if model_cls is models.SaleRecord:
                q.filter.return_value.first.return_value = sale
            elif model_cls is models.Customer:
                q.filter.return_value.first.return_value = customer
            return q

        db.query.side_effect = query_side_effect

        file_path, static_url, pdf_buf = generate_onpar_sale_receipt_pdf(db=db, sale_id=501)

        self.assertTrue(os.path.exists(file_path))
        self.assertTrue(static_url.startswith("/static/pdfs/ONPAR_SATIS_FISI_"))
        self.assertTrue(pdf_buf.getvalue().startswith(b"%PDF"))

    # =========================================================================
    # 9. GEMINI MODEL CONFIG & PRICING ENGINE NOT_FOUND REGRESSION TESTS
    # =========================================================================

    def test_gemini_default_model_is_gemini_4_hydrogen_and_env_configurable(self):
        """Varsayılan Gemini modeli gemini-4-hydrogen olmalı ve GEMINI_MODEL ortam değişkeni ile değiştirilebilmelidir."""
        from services.llm_extractor import LLMExtractor

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_MODEL", None)
            self.assertEqual(settings.GEMINI_MODEL, "gemini-4-hydrogen")
            self.assertIn("gemini-4-hydrogen", settings.GEMINI_MODELS)
            extractor = LLMExtractor()
            self.assertEqual(extractor.get_candidate_models()[0], "gemini-4-hydrogen")

        with patch.dict(os.environ, {"GEMINI_MODEL": "gemini-4-hydrogen-custom"}):
            extractor_custom = LLMExtractor()
            self.assertEqual(
                extractor_custom.get_candidate_models()[0],
                "gemini-4-hydrogen-custom",
            )

    def test_handle_not_found_approval_returns_dict_without_name_error(self):
        """_handle_not_found_approval metodu NameError fırlatmadan sözlük döndürmeli ve NOT_FOUND kaydı oluşturmalıdır."""
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None

        res = self.engine._handle_not_found_approval(
            db=db,
            part=self.mock_part,
            source_site="GoogleShopping",
            source_url="https://www.google.com/search?q=12345678&tbm=shop",
            reason_detail="Fiyat etiketi saptanamadı",
        )

        self.assertIsInstance(res, dict)
        self.assertEqual(res["action_taken"], "NOT_FOUND")
        self.assertEqual(res["status"], "NOT_FOUND")
        self.assertEqual(res["old_price"], 1000.0)
        self.assertEqual(res["new_price"], 0.0)
        self.assertIsNone(res["proposed_buy_price"])
        self.assertIn("Fiyat Bulunamadı - Manuel İnceleme", res["note"])
        self.assertTrue(self.mock_part.needs_manual_review)
        self.assertEqual(self.mock_part.buy_price, 1000.0)

        added_objects = [call[0][0] for call in db.add.call_args_list]
        not_found_approvals = [
            obj
            for obj in added_objects
            if isinstance(obj, models.PendingPriceApproval)
        ]
        self.assertEqual(len(not_found_approvals), 1)
        self.assertEqual(not_found_approvals[0].status, "NOT_FOUND")
        self.assertEqual(not_found_approvals[0].market_price, 0.0)
        self.assertEqual(not_found_approvals[0].current_price, 1000.0)
        db.commit.assert_called_once()

        # buy_price None ise old_price güvenli şekilde 0.0 dönmeli
        part_null_price = models.SparePart(
            id=102,
            name="Test Parça",
            oem_code="999999",
            buy_price=None,
            sell_price=100.0,
            is_deleted=False,
        )
        res_zero = self.engine._handle_not_found_approval(
            db=db,
            part=part_null_price,
            reason_detail="Boş yanıt",
        )
        self.assertEqual(res_zero["old_price"], 0.0)

    async def test_run_full_scan_cycle_not_found_creates_approval_without_errors(self):
        """Tarama döngüsünde fiyat bulunamayan (NOT_FOUND) ürün hata fırlatmadan onay masasına düşmelidir."""
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None

        with patch.object(
            self.engine, "get_parts_for_inspection", return_value=[self.mock_part]
        ), patch(
            "services.pricing_engine.scraper.scrape_oem",
            new=AsyncMock(return_value=[]),
        ):
            summary = await self.engine.run_full_scan_cycle(
                db=db,
                limit=1,
                dry_run=False,
            )

        self.assertEqual(summary.status, "SUCCESS")
        self.assertEqual(summary.errors, [])
        self.assertEqual(summary.total_scanned, 1)
        self.assertEqual(summary.approvals_created, 1)
        self.assertTrue(self.mock_part.needs_manual_review)


if __name__ == "__main__":
    unittest.main()
