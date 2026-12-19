"""
Faz 2 — Fatura içe aktarma testleri.

Kapsam: UBL-TR ayrıştırma, XXE/DTD reddi, PDF tablo ayrıştırma, Gemini çıktısı doğrulama, mükerrer engeli,
iskonto + koli hesabı, onay kapısı, satış fiyatı kuyruğu, cari borç, geri alma, INVOICE_PARSER hafızası,
yetki ve PostgreSQL DDL.

Çalıştırma: python -m unittest tests.test_invoice_import -v
"""

import io
import json
import os
import sys
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, inspect  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.schema import CreateIndex, CreateTable  # noqa: E402

import models  # noqa: E402
from api import purchase_invoices_router as pir  # noqa: E402
from api.deps import get_current_user  # noqa: E402
from database import Base, get_db  # noqa: E402
from services import agent_learning as al  # noqa: E402
from services import invoice_parser as ip  # noqa: E402
from services.rate_limiter import ai_limiter  # noqa: E402

D = Decimal
ETTN = "f47ac10b-58cc-4372-a567-0e02b2c3d479"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64

NS = ('xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
      'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
      'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"')


def ubl_line(no, name, qty, price, total, unit="C62", code="", oem="", barcode="", allowances=(), vat="20"):
    ids = ""
    if code:
        ids += f"<cac:SellersItemIdentification><cbc:ID>{code}</cbc:ID></cac:SellersItemIdentification>"
    if oem:
        ids += f"<cac:ManufacturersItemIdentification><cbc:ID>{oem}</cbc:ID></cac:ManufacturersItemIdentification>"
    if barcode:
        ids += f"<cac:StandardItemIdentification><cbc:ID>{barcode}</cbc:ID></cac:StandardItemIdentification>"
    acs = "".join(
        f"<cac:AllowanceCharge><cbc:ChargeIndicator>false</cbc:ChargeIndicator>"
        f"<cbc:MultiplierFactorNumeric>{f}</cbc:MultiplierFactorNumeric><cbc:Amount>{a}</cbc:Amount></cac:AllowanceCharge>"
        for f, a in allowances)
    return f"""<cac:InvoiceLine><cbc:ID>{no}</cbc:ID><cbc:InvoicedQuantity unitCode="{unit}">{qty}</cbc:InvoicedQuantity>
<cbc:LineExtensionAmount currencyID="TRY">{total}</cbc:LineExtensionAmount>{acs}
<cac:TaxTotal><cac:TaxSubtotal><cbc:TaxAmount>0</cbc:TaxAmount><cbc:Percent>{vat}</cbc:Percent><cac:TaxCategory><cac:TaxScheme>
<cbc:TaxTypeCode>0015</cbc:TaxTypeCode></cac:TaxScheme></cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>
<cac:Item><cbc:Name>{name}</cbc:Name>{ids}</cac:Item><cac:Price><cbc:PriceAmount>{price}</cbc:PriceAmount></cac:Price></cac:InvoiceLine>"""


def ubl(lines, subtotal, payable, ettn=ETTN, no="ABC2026000000001", kind="SATIS", currency="TRY"):
    return f"""<?xml version="1.0" encoding="UTF-8"?><Invoice {NS}>
<cbc:ID>{no}</cbc:ID><cbc:UUID>{ettn}</cbc:UUID><cbc:IssueDate>2026-12-10</cbc:IssueDate>
<cbc:InvoiceTypeCode>{kind}</cbc:InvoiceTypeCode><cbc:DocumentCurrencyCode>{currency}</cbc:DocumentCurrencyCode>
<cac:AccountingSupplierParty><cac:Party><cac:PartyIdentification><cbc:ID schemeID="VKN">1234567890</cbc:ID></cac:PartyIdentification>
<cac:PartyName><cbc:Name>Başbuğ Oto A.Ş.</cbc:Name></cac:PartyName></cac:Party></cac:AccountingSupplierParty>
<cac:PaymentMeans><cbc:PaymentDueDate>2027-01-10</cbc:PaymentDueDate></cac:PaymentMeans>
<cac:LegalMonetaryTotal><cbc:LineExtensionAmount>{subtotal}</cbc:LineExtensionAmount><cbc:PayableAmount>{payable}</cbc:PayableAmount></cac:LegalMonetaryTotal>
{"".join(lines)}</Invoice>""".encode("utf-8")


def ai_json(**over):
    line = {"supplier_code": "F-900", "name": "Yağ Filtresi 12'li", "brand": None, "barcode": None, "oem_code": None,
            "quantity": "2", "unit": "KOLİ", "pack_multiplier": 1, "unit_price": "1200.00", "discounts": [10],
            "vat_rate": 20, "line_total": "2160.00", "confidence": 95}
    line.update(over.pop("line", {}))
    data = {"invoice_type": "SATIS", "supplier_name": "Başbuğ Oto A.Ş.", "supplier_tax_number": "1234567890",
            "ettn": None, "invoice_no": "FTR-1", "invoice_date": "2026-12-11", "due_date": None, "currency": "TL",
            "subtotal": "2160.00", "vat_total": "432.00", "payable_total": "2592.00", "confidence": 92, "lines": [line]}
    data.update(over)
    return json.dumps(data, ensure_ascii=False)


class TestParser(unittest.TestCase):
    def test_valid_ubl_with_cascading_discount(self):
        xml = ubl([ubl_line(1, "Fren Balatası", "10", "100", "855.00", code="BB-1", oem="7701208265",
                            barcode="8690000000005", allowances=[("0.10", "100.00"), ("0.05", "45.00")])], "855.00", "1026.00")
        inv = ip.parse_ubl_xml(xml)
        self.assertEqual((inv.ettn, inv.invoice_no, inv.supplier_tax_number), (ETTN, "ABC2026000000001", "1234567890"))
        self.assertEqual((str(inv.invoice_date), str(inv.due_date)), ("2026-12-10", "2027-01-10"))
        self.assertEqual((inv.supplier_name, inv.subtotal, inv.payable_total), ("Başbuğ Oto A.Ş.", D("855.00"), D("1026.00")))
        line = inv.lines[0]
        self.assertEqual((line.discount_rates, line.vat_rate, line.unit), ("10+5", D("20"), "ADET"))
        self.assertEqual((line.supplier_code, line.oem_code, line.quantity), ("BB-1", "7701208265", D("10")))

    def test_malicious_xml_is_rejected(self):
        bodies = {
            "xxe": b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><Invoice>&x;</Invoice>',
            "laughs": b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "ha"><!ENTITY b "&a;&a;&a;">]><Invoice>&b;</Invoice>',
            "external_dtd": b'<?xml version="1.0"?><!DOCTYPE Invoice SYSTEM "http://evil.test/x.dtd"><Invoice/>',
        }
        for name, body in bodies.items():
            with self.subTest(name), self.assertRaisesRegex(ip.InvoiceParseError, "DTD"):
                ip.parse_ubl_xml(body)
        with self.assertRaisesRegex(ip.InvoiceParseError, "sınırı"):
            ip.parse_ubl_xml(b"<a>" * 100 + b"</a>" * 100)
        with self.assertRaisesRegex(ip.InvoiceParseError, "bozuk"):
            ip.parse_ubl_xml(b"<Invoice><a></Invoice>")

    def test_return_invoice_is_rejected(self):
        with self.assertRaisesRegex(ip.InvoiceParseError, "İADE"):
            ip.parse_ubl_xml(ubl([ubl_line(1, "X", "1", "1", "1")], "1", "1", kind="IADE"))

    def test_discount_pack_and_vat_math(self):
        net, gross = ip.stock_unit_costs(D("1200"), "%10 + %5", D("20"), 12)
        self.assertEqual((net, gross), (D("85.5000"), D("102.6000")))
        self.assertEqual(ip.format_discounts(ip.parse_discounts("10,00 + 5,5")), "10+5.5")
        for bad in ("101", "abc", "1+1+1+1+1+1"):
            with self.subTest(bad), self.assertRaises(ValueError):
                ip.parse_discounts(bad)
        self.assertEqual(ip.guess_pack_multiplier("KOLİ", "Yağ Filtresi 12'li"), 12)
        self.assertEqual(ip.guess_pack_multiplier("ADET", "Conta 12'li"), 1)

    def test_turkish_numbers(self):
        for raw, want in (("1.234,56", "1234.56"), ("1.234", "1234"), ("1,234.56", "1234.56"), ("12,5", "12.5")):
            self.assertEqual(ip.parse_number(raw, turkish=True), D(want), raw)
        for bad in ("NaN", "Infinity", "-5", "", None, "1e99"):
            self.assertIsNone(ip.parse_number(bad) if bad != "1e99" else ip.parse_number(float(bad)), bad)

    def _pdf(self, rows):
        from reportlab.pdfgen import canvas

        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(900, 600))
        c.setFont("Courier", 9)
        for i, row in enumerate(rows):
            c.drawString(20, 560 - i * 16, row)
        c.save()
        return buf.getvalue()

    PDF_ROWS = [
        "MARTAS OTOMOTIV A.S.", "VKN: 1234567890", "Fatura No: MRT2026000000007", "Fatura Tarihi: 05-12-2026",
        "1   MR-55   FREN DISKI ON    4 Adet   1.000,00 TL   %10,00   400,00 TL   %20,00   720,00 TL   3.600,00 TL",
        "2   MR-56   HAVA FILTRESI   10 Adet      50,00 TL   %0,00      0,00 TL   %20,00   100,00 TL     500,00 TL",
        "Mal Hizmet Toplam Tutari: 4.100,00 TL",
    ]

    def test_text_pdf_is_parsed_without_ai(self):
        with patch.object(ip, "_call_gemini", side_effect=AssertionError("yapay zekaya gidilmemeli")):
            inv = ip.parse_invoice(".pdf", self._pdf(self.PDF_ROWS))
        self.assertEqual((inv.parser, inv.invoice_no, inv.subtotal), ("PDF_TEXT", "MRT2026000000007", D("4100.00")))
        self.assertEqual([(ln.supplier_code, ln.unit_price, ln.discount_rates) for ln in inv.lines],
                         [("MR-55", D("1000.00"), "10"), ("MR-56", D("50.00"), None)])

    def test_inconsistent_pdf_falls_back_to_ai_with_few_shot(self):
        rows = [*self.PDF_ROWS[:-1], "Mal Hizmet Toplam Tutari: 9.999,00 TL", "TR12 0001 0002 0003 0004 0005 06"]
        example = [{"name": "Yağ Filtresi", "correct": {"pack_multiplier": 12}}]
        with patch.object(ip, "_call_gemini", return_value=ai_json()) as call:
            inv = ip.parse_invoice(".pdf", self._pdf(rows), example)
        self.assertEqual(inv.parser, "GEMINI")
        prompt = call.call_args.args[0]
        self.assertIn('"pack_multiplier":12', prompt)
        self.assertNotIn("0001 0002", prompt)  # IBAN dışarı gönderilmez

    def test_ai_output_is_validated(self):
        inv = ip.parse_ai_json(ai_json(line={"quantity": "NaN", "vat_rate": 900, "discounts": [500], "unit_price": -4}), "IMAGE")
        line = inv.lines[0]
        self.assertEqual((line.quantity, line.unit_price, line.vat_rate, line.discount_rates), (D("0"), D("0"), D("20"), None))
        self.assertEqual({w["code"] for w in line.warnings}, {"VAT_ASSUMED", "DISCOUNT_UNREAD"})
        for bad in ("{}", "[]", "bozuk", '{"lines": "x"}'):
            with self.subTest(bad), self.assertRaises(ip.InvoiceParseError):
                ip.parse_ai_json(bad, "IMAGE")

    def test_gemini_error_log_hides_api_key(self):
        from services.llm_extractor import GeminiServiceError, generate_gemini_text_with_fallback

        class Boom:
            class models:  # noqa: N801
                @staticmethod
                def generate_content(**_):
                    raise RuntimeError("401 key=GIZLI-ANAHTAR")

        with self.assertLogs("onpar_llm_extractor", "ERROR") as logs, self.assertRaises(GeminiServiceError):
            generate_gemini_text_with_fallback("GIZLI-ANAHTAR", "x", client=Boom(), base_delay_seconds=0)
        self.assertNotIn("GIZLI-ANAHTAR", "\n".join(logs.output))


class ApiBase(unittest.TestCase):
    def setUp(self):
        ai_limiter.reset()
        self.tmp = tempfile.TemporaryDirectory()
        patcher = patch.object(pir, "INVOICE_STORAGE_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(patcher.stop)
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.SessionLocal()
        self.patron = models.User(username="patron_i", hashed_password="x", role="patron", is_active=True)
        self.staff = models.User(username="kasiyer_i", hashed_password="x", role="parts_sales", is_active=True)
        self.supplier = models.Supplier(name="Başbuğ Oto A.Ş.", tax_number="1234567890", balance=D("100.00"))
        self.part = models.SparePart(name="Fren Balatası Ön", brand="Bosch", oem_code="77 01-208265", stock_quantity=10,
                                     buy_price=D("80.00"), sell_price=D("200.00"))
        self.db.add_all([self.patron, self.staff, self.supplier, self.part])
        self.db.commit()
        self.user = self.patron
        app = FastAPI()
        app.include_router(pir.purchase_invoices_router)

        def override_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: self.user
        self.client = TestClient(app)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    URL = "/api/purchase-invoices"

    def upload(self, content, name="fatura.xml", **data):
        return self.client.post(f"{self.URL}/upload", files={"file": (name, content)}, data=data)

    def draft(self, lines=None, subtotal="1000.00", payable="1200.00", **kw):
        lines = lines or [ubl_line(1, "Fren Balatası", "10", "100", "1000.00", code="BB-1", oem="7701208265")]
        r = self.upload(ubl(lines, subtotal, payable, **kw))
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def approve(self, inv_id, expect=200, **body):
        r = self.client.post(f"{self.URL}/{inv_id}/approve", json={"cost_includes_vat": False, **body})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def fresh(self, model, **by):
        self.db.expire_all()
        return self.db.query(model).filter_by(**by).order_by(model.id).all()

    def part_state(self):
        p = self.fresh(models.SparePart, id=self.part.id)[0]
        return p.stock_quantity, p.buy_price, p.last_purchase_price, p.avg_purchase_cost, p.sell_price


class TestApproval(ApiBase):
    def test_draft_changes_nothing_and_matches_by_oem(self):
        inv = self.draft()
        self.assertEqual((inv["status"], inv["supplier_id"]), ("DRAFT", self.supplier.id))
        item = inv["items"][0]
        self.assertEqual((item["match_method"], item["spare_part_id"], item["warnings"], item["problems"]),
                         ("OEM", self.part.id, [], []))
        self.assertEqual(self.part_state(), (10, D("80.00"), None, None, D("200.00")))
        self.assertEqual(self.fresh(models.SupplierProductAlias), [])
        self.assertEqual(self.fresh(models.SalePriceUpdateQueue), [])

    def test_approve_updates_stock_and_cost_but_never_sell_price(self):
        inv = self.draft()
        res = self.approve(inv["id"])
        self.assertEqual((res["stock_added"], res["queued_count"], res["debt_amount"]), (10, 1, None))
        # ortalama: (10*80 + 10*100) / 20 = 90
        self.assertEqual(self.part_state(), (20, D("100.00"), D("100.00"), D("90.00"), D("200.00")))
        q = self.fresh(models.SalePriceUpdateQueue)[0]
        self.assertEqual((q.status, q.reason, q.old_buy_price, q.new_buy_price, q.current_sell_price, q.invoice_id),
                         ("PENDING", "COST_CHANGE", D("80.00"), D("100.00"), D("200.00"), inv["id"]))
        hist = self.fresh(models.PriceHistory)
        self.assertEqual({h.source for h in hist}, {"INVOICE"})
        self.assertEqual({h.field for h in hist}, {"buy_price", "last_purchase_price", "avg_purchase_cost"})
        alias = self.fresh(models.SupplierProductAlias)[0]
        self.assertEqual((alias.alias_key, alias.spare_part_id), ("C:BB1", self.part.id))
        self.assertEqual(self.fresh(models.Supplier)[0].balance, D("100.00"))
        self.approve(inv["id"], expect=409)  # çift tıklama stoğu ikinci kez artırmaz
        self.assertEqual(self.part_state()[0], 20)

    def test_unchanged_cost_is_not_queued(self):
        inv = self.draft([ubl_line(1, "Balata", "1", "80", "80.00", oem="7701208265")], "80.00", "96.00")
        self.assertEqual(self.approve(inv["id"])["queued_count"], 0)

    def test_pack_multiplier_discount_vat_basis_and_debt(self):
        line = ubl_line(1, "Fren Balatası 12'li", "2", "1200", "2052.00", unit="CT", code="K-1", oem="7701208265",
                        allowances=[("0.10", "240.00"), ("0.05", "108.00")])
        inv = self.draft([line], "2052.00", "2462.40")
        self.assertEqual((inv["items"][0]["pack_multiplier"], inv["items"][0]["net_unit_cost"]), (12, 85.5))
        res = self.approve(inv["id"], cost_includes_vat=True, register_debt=True, due_date="2027-02-01")
        self.assertEqual((res["stock_added"], res["debt_amount"]), (24, 2462.40))
        self.assertEqual(self.part_state()[:3], (34, D("102.60"), D("102.60")))
        self.assertEqual(self.fresh(models.Supplier)[0].balance, D("2562.40"))
        tx = self.fresh(models.SupplierTransaction)[0]
        self.assertEqual((tx.transaction_type, tx.amount, str(tx.due_date)), ("MAL_ALIMI", D("2462.40"), "2027-02-01"))
        second = self.draft(ettn=ETTN.replace("f47", "a47"), no="ABC2026000000002")
        self.assertTrue(second["cost_includes_vat"])  # son seçim hatırlanır

    def test_unmatched_line_blocks_until_resolved(self):
        lines = [ubl_line(1, "Bilinmeyen Conta Takımı", "4", "25", "100.00", code="CT-9"),
                 ubl_line(2, "Bilinmeyen Conta Takımı", "1", "25", "25.00", code="CT-9"),
                 ubl_line(3, "Nakliye Bedeli", "1", "50", "50.00")]
        inv = self.draft(lines, "175.00", "210.00")
        err = self.approve(inv["id"], expect=422)["detail"]
        self.assertEqual(len(err["problems"]), 3)
        self.assertEqual(self.part_state()[0], 10)
        ids = [i["id"] for i in inv["items"]]
        r = self.client.put(f"{self.URL}/{inv['id']}", json={"items": [
            {"id": ids[0], "action": "NEW", "new_part_name": "Conta Takımı", "new_part_category": "Motor"},
            {"id": ids[1], "action": "NEW"}, {"id": ids[2], "action": "SKIP"}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.approve(inv["id"])["queued_count"], 1)
        new = self.fresh(models.SparePart, name="Conta Takımı")
        self.assertEqual([(p.stock_quantity, p.buy_price, p.sell_price, p.category) for p in new],
                         [(5, D("25.00"), D("0.00"), "Motor")])  # aynı kod iki satırda: tek kart
        self.assertEqual(self.fresh(models.SalePriceUpdateQueue)[0].reason, "NEW_PRODUCT")
        self.assertEqual(len(self.fresh(models.SupplierProductAlias)), 1)  # atlanan satır öğrenilmez

    def test_math_mismatch_warns_and_needs_confirmation(self):
        inv = self.draft([ubl_line(1, "Balata", "10", "100", "700.00", oem="7701208265")], "990.00", "1188.00")
        self.assertIn("LINE_MISMATCH", {w["code"] for w in inv["items"][0]["warnings"]})
        self.assertIn("SUBTOTAL_MISMATCH", {w["code"] for w in inv["warnings"]})
        self.assertEqual(self.approve(inv["id"], expect=422)["detail"]["code"], "CONFIRM_WARNINGS")
        self.approve(inv["id"], confirm_warnings=True)

    def test_same_oem_different_brand_is_left_to_user(self):
        self.db.add(models.SparePart(name="Fren Balatası Ön", brand="Valeo", oem_code="7701208265", stock_quantity=1,
                                     buy_price=D("50"), sell_price=D("90")))
        self.db.commit()
        item = self.draft()["items"][0]
        self.assertIsNone(item["action"])
        self.assertEqual({c["brand"] for c in item["candidates"]}, {"Bosch", "Valeo"})

    def test_foreign_currency_and_fractional_stock_block(self):
        inv = self.draft([ubl_line(1, "Balata", "1.5", "10", "15.00", oem="7701208265")], "15.00", "18.00", currency="EUR")
        self.approve(inv["id"], expect=422, confirm_warnings=True)
        self.assertEqual(self.part_state()[0], 10)

    def test_failure_rolls_back_everything(self):
        inv = self.draft()
        with patch.object(al, "record_invoice_decisions", side_effect=RuntimeError("x")), self.assertRaises(RuntimeError):
            self.client.post(f"{self.URL}/{inv['id']}/approve", json={"register_debt": True})
        self.assertEqual(self.part_state(), (10, D("80.00"), None, None, D("200.00")))
        self.assertEqual(self.fresh(models.Supplier)[0].balance, D("100.00"))
        self.assertEqual(self.fresh(models.PurchaseInvoice)[0].status, "DRAFT")


class TestDuplicates(ApiBase):
    def test_duplicate_by_ettn_number_and_file(self):
        first = self.draft()
        line = [ubl_line(1, "Başka", "1", "5", "5.00")]
        same_ettn = self.upload(ubl(line, "5.00", "6.00", no="XYZ2026000000009"))
        same_no = self.upload(ubl(line, "5.00", "6.00", ettn=ETTN.replace("f47", "b47")))
        for r in (same_ettn, same_no):
            self.assertEqual(r.status_code, 409, r.text)
            self.assertEqual((r.json()["detail"]["code"], r.json()["detail"]["existing_id"]), ("DUPLICATE_INVOICE", first["id"]))
        self.assertEqual(len(os.listdir(self.tmp.name)), 1)  # reddedilen dosya diskte kalmaz

    def test_same_photo_does_not_reach_ai_twice(self):
        with patch.object(ip, "_call_gemini", return_value=ai_json()) as call:
            self.assertEqual(self.upload(PNG, "f.png").status_code, 200)
            self.assertEqual(self.upload(PNG, "f.png").status_code, 409)
        self.assertEqual(call.call_count, 1)

    def test_rejected_invoice_can_be_uploaded_again(self):
        inv = self.draft()
        self.assertEqual(self.client.post(f"{self.URL}/{inv['id']}/reject", json={}).status_code, 200)
        self.draft()


class TestRevert(ApiBase):
    def revert(self, inv_id, expect=200, **body):
        r = self.client.post(f"{self.URL}/{inv_id}/revert", json=body)
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def test_revert_restores_everything(self):
        inv = self.draft()
        self.approve(inv["id"], register_debt=True)
        res = self.revert(inv["id"], note="yanlış")
        self.assertEqual(res["cancelled_queue_count"], 1)
        self.assertEqual(self.part_state(), (10, D("80.00"), None, None, D("200.00")))
        self.assertEqual(self.fresh(models.SalePriceUpdateQueue)[0].status, "CANCELLED")
        self.assertEqual(self.fresh(models.SupplierProductAlias), [])
        self.assertEqual(self.fresh(models.Supplier)[0].balance, D("100.00"))
        self.assertEqual([t.transaction_type for t in self.fresh(models.SupplierTransaction)], ["MAL_ALIMI", "IADE"])
        self.revert(inv["id"], expect=409)
        self.draft()  # geri alınan fatura yeniden yüklenebilir

    def test_sold_stock_needs_force(self):
        inv = self.draft()
        self.approve(inv["id"])
        self.part.stock_quantity = 3
        self.db.commit()
        self.assertEqual(self.revert(inv["id"], expect=409)["detail"]["code"], "NEGATIVE_STOCK")
        self.assertEqual(self.part_state()[0], 3)
        self.revert(inv["id"], force=True)
        self.assertEqual(self.part_state()[0], -7)

    def test_reverting_older_invoice_keeps_newer_price(self):
        first = self.draft()
        self.approve(first["id"])
        second = self.draft([ubl_line(1, "Balata", "20", "120", "2400.00", oem="7701208265")], "2400.00", "2880.00",
                            ettn=ETTN.replace("f47", "c47"), no="ABC2026000000002")
        self.approve(second["id"])
        self.revert(first["id"])
        # kalan: 10 adet @80 + 20 adet @120 = 106.67
        stock, buy, last, avg, _ = self.part_state()
        self.assertEqual((stock, buy, last), (30, D("120.00"), D("120.00")))
        self.assertAlmostEqual(float(avg), 106.67, delta=0.02)
        self.revert(second["id"])
        stock, buy, last, avg, _ = self.part_state()
        self.assertEqual((stock, buy, last), (10, D("80.00"), None))
        self.assertAlmostEqual(float(avg), 80.0, delta=0.05)

    def test_unused_new_part_is_archived(self):
        inv = self.draft([ubl_line(1, "Yepyeni Ürün", "1", "5", "5.00", code="N-1")], "5.00", "6.00")
        self.client.put(f"{self.URL}/{inv['id']}", json={"items": [{"id": inv["items"][0]["id"], "action": "NEW"}]})
        self.approve(inv["id"])
        self.assertEqual(self.revert(inv["id"])["archived_part_count"], 1)
        self.assertTrue(self.fresh(models.SparePart, name="Yepyeni Ürün")[0].is_deleted)


class TestLearning(ApiBase):
    def photo(self, n, supplier_id=None, **over):
        data = {"supplier_id": str(supplier_id or self.supplier.id)}
        with patch.object(ip, "_call_gemini", return_value=ai_json(invoice_no=f"FTR-{n}", **over)) as call:
            r = self.upload(PNG + str(n).encode(), f"f{n}.png", **data)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json(), call.call_args.args[0]

    def correct_and_approve(self, n, pack, **over):
        inv, _ = self.photo(n, **over)
        r = self.client.put(f"{self.URL}/{inv['id']}", json={"items": [
            {"id": inv["items"][0]["id"], "action": "LINK", "spare_part_id": self.part.id, "pack_multiplier": pack}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.approve(inv["id"], confirm_warnings=True)
        return inv

    def logs(self):
        return self.fresh(models.AgentFeedbackLog)

    def test_feedback_and_alias_after_correction(self):
        self.correct_and_approve(1, 24)
        log = self.logs()[0]
        self.assertEqual((log.agent_name, log.decision, log.was_corrected, log.supplier_id, log.error_type),
                         ("INVOICE_PARSER", "CORRECTED", True, self.supplier.id, "NO_MATCH"))
        self.assertEqual(log.user_final_output["corrected_fields"], ["pack_multiplier", "part_id"])
        self.assertEqual((log.raw_ai_output["pack_multiplier"], log.user_final_output["pack_multiplier"]), (12, 24))
        # ikinci fatura: kod hafızadan eşleşir, düzeltme gerekmez
        inv, _ = self.photo(2)
        self.assertEqual((inv["items"][0]["match_method"], inv["items"][0]["spare_part_id"]), ("ALIAS", self.part.id))
        self.approve(inv["id"], confirm_warnings=True)
        self.assertEqual((self.logs()[1].decision, self.logs()[1].was_corrected), ("APPROVED", False))

    def test_rejected_output_is_not_learned(self):
        inv, _ = self.photo(1)
        self.client.put(f"{self.URL}/{inv['id']}", json={"items": [
            {"id": inv["items"][0]["id"], "action": "LINK", "spare_part_id": self.part.id, "pack_multiplier": 99}]})
        self.client.post(f"{self.URL}/{inv['id']}/reject", json={"note": "hatalı"})
        self.assertEqual(self.fresh(models.SupplierProductAlias), [])
        self.assertEqual([(x.decision, x.was_corrected) for x in self.logs()], [("REJECTED", False)])
        self.assertEqual(al.recent_invoice_corrections(self.db, self.supplier.id), [])

    def test_few_shot_is_limited_to_three_of_same_supplier(self):
        other = models.Supplier(name="Martaş", balance=D("0"))
        self.db.add(other)
        self.db.commit()
        for n in range(1, 6):
            self.correct_and_approve(n, 20 + n)
        self.correct_and_approve(9, 77, supplier_id=other.id, supplier_tax_number="9999999999")
        examples = al.recent_invoice_corrections(self.db, self.supplier.id, limit=10)
        self.assertEqual([e["correct"]["pack_multiplier"] for e in examples], [25, 24, 23])
        text = json.dumps(examples, ensure_ascii=False)
        for secret in ("1234567890", "Başbuğ", "1200", "FTR-"):
            self.assertNotIn(secret, text)
        self.assertEqual(al.recent_invoice_corrections(self.db, None), [])
        _, prompt = self.photo(10)
        self.assertIn('"correct":{"pack_multiplier":25}', prompt[1])
        # geri alınan faturanın örneği artık kullanılmaz
        last = self.db.query(models.PurchaseInvoice).filter_by(invoice_no="FTR-5").one()
        self.client.post(f"{self.URL}/{last.id}/revert", json={"force": True})
        self.db.expire_all()
        self.assertEqual([e["correct"]["pack_multiplier"] for e in al.recent_invoice_corrections(self.db, self.supplier.id)],
                         [24, 23, 22])

    def test_low_confidence_photo_warns(self):
        inv, _ = self.photo(1, confidence=55, line={"confidence": 40})
        self.assertIn("LOW_CONFIDENCE", {w["code"] for w in inv["warnings"]})
        self.assertIn("LOW_CONFIDENCE", {w["code"] for w in inv["items"][0]["warnings"]})


class TestSecurityAndSchema(ApiBase):
    def test_non_admin_gets_403_everywhere(self):
        inv = self.draft()
        self.user = self.staff
        base = f"{self.URL}/{inv['id']}"
        calls = [("GET", self.URL), ("GET", base), ("GET", f"{base}/file"), ("PUT", base), ("POST", f"{base}/approve"),
                 ("POST", f"{base}/reject"), ("POST", f"{base}/revert")]
        for method, url in calls:
            with self.subTest(f"{method} {url}"):
                self.assertEqual(self.client.request(method, url, json={}).status_code, 403)
        self.assertEqual(self.upload(b"<Invoice/>").status_code, 403)

    def test_bad_uploads_are_rejected(self):
        xxe = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><Invoice>&x;</Invoice>'
        self.assertEqual(self.upload(xxe).status_code, 422)
        self.assertEqual(self.upload(b"MZ\x90", "f.png").status_code, 400)
        self.assertEqual(self.upload(b"x", "f.exe").status_code, 400)
        self.assertEqual(self.upload(b"<a>" + b"0" * (10 * 1024 * 1024)).status_code, 413)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_file_download_and_url_variants(self):
        inv = self.draft()
        for prefix in ("/api", ""):
            for slash in ("", "/"):
                r = self.client.get(f"{prefix}/purchase-invoices/{inv['id']}/file{slash}")
                self.assertEqual(r.status_code, 200)
                self.assertIn("attachment", r.headers["content-disposition"])
        self.assertIn(b"Invoice", r.content)

    def test_storage_is_private_and_ignored(self):
        self.patch_dir = os.path.join(BACKEND_DIR, "private_uploads", "invoices")
        self.assertNotIn(f"{os.sep}static{os.sep}", self.patch_dir)
        with open(os.path.join(BACKEND_DIR, ".gitignore"), encoding="utf-8") as fh:
            self.assertIn("private_uploads/", fh.read().split())

    def test_schema_is_idempotent_and_upgrades_old_tables(self):
        from sqlalchemy import text

        from main import ensure_database_schema_columns

        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE spare_parts (id INTEGER PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE supplier_transactions (id INTEGER PRIMARY KEY)"))
        ensure_database_schema_columns(engine)
        ensure_database_schema_columns(engine)
        insp = inspect(engine)
        self.assertTrue({"purchase_invoices", "purchase_invoice_items", "supplier_product_aliases",
                         "sale_price_update_queue"} <= set(insp.get_table_names()))
        self.assertTrue({"last_purchase_price", "avg_purchase_cost"} <= {c["name"] for c in insp.get_columns("spare_parts")})
        self.assertIn("due_date", {c["name"] for c in insp.get_columns("supplier_transactions")})
        engine.dispose()

    def test_postgresql_ddl_compiles(self):
        dialect = postgresql.dialect()
        sql = ""
        for model in (models.PurchaseInvoice, models.PurchaseInvoiceItem, models.SupplierProductAlias, models.SalePriceUpdateQueue):
            sql += str(CreateTable(model.__table__).compile(dialect=dialect))
            for index in model.__table__.indexes:
                sql += str(CreateIndex(index).compile(dialect=dialect)) + "\n"
        self.assertIn("JSONB", sql)
        self.assertIn("CREATE UNIQUE INDEX uq_purchase_invoice_ettn ON purchase_invoices (ettn) WHERE status IN ('DRAFT', 'APPROVED')", sql)


if __name__ == "__main__":
    unittest.main()
