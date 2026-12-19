"""
Faz 4 — Barkod / OEM aday çözümleyici testleri.

Kapsam: kontrol basamağı, mükerrer barkod (arşiv hariç), onaylı önbellek önceliği, en fazla 5 aday, kaynakta
geçmeyen OEM koruması, onay kapısı, BARCODE_OEM günlüğü, yazım örnekleri, gizlilik ve PostgreSQL DDL.

Çalıştırma: python -m unittest tests.test_barcode_candidates -v
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")
os.environ.setdefault("WEB_EVIDENCE_OFFLINE", "1")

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
from api.ai_router import ai_router  # noqa: E402
from api.deps import get_current_user  # noqa: E402
from api.parts_router import parts_router  # noqa: E402
from database import Base, get_db  # noqa: E402
from services import agent_learning as al  # noqa: E402
from services import part_resolver as pr  # noqa: E402
from services.rate_limiter import ai_limiter  # noqa: E402

EAN = "4047024462540"
UPC = "036000291452"
PAGE = "https://www.ornek-parca.com/bosch-balata"


def llm_item(name="Fren Balatası Ön", brand="Bosch", **extra):
    return {"name": name, "brand": brand, "manufacturer_code": "0 986 494 621", "oem_codes": ["7701208265"],
            "compatible_vehicles": ["Renault Clio 4", "Dacia Duster"], "category": "Fren", "confidence": 0.9,
            "source_url": PAGE, **extra}


class BarcodeBase(unittest.TestCase):
    def setUp(self):
        ai_limiter.reset()
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.SessionLocal()
        self.user = models.User(username="kasiyer_b", hashed_password="x", role="parts_sales", is_active=True)
        self.db.add(self.user)
        self.db.commit()
        app = FastAPI()
        app.include_router(ai_router)
        app.include_router(parts_router)

        def override_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: self.user
        self.client = TestClient(app)

        self.prompts = []
        self.llm = {"candidates": [llm_item()]}
        self.rows = [{"url": PAGE, "title": f"Bosch {EAN} fren balatası", "snippet": "Ürün kodu 0986494621",
                      "engine": "ddgs"}]
        self.pages = {PAGE: f"Barkod {EAN} OEM: 77 01 208 265 Marka Bosch"}

        def grounding(api_key, prompt, tag):
            self.prompts.append(prompt)
            if isinstance(self.llm, Exception):
                raise self.llm
            return self.llm, [], "gemini-test"

        for name, fake in (
            ("gemini_grounded_json", grounding), ("ddgs_search", lambda q: list(self.rows)),
            ("optional_search", lambda q: []), ("_page_text", lambda u: self.pages.get(u, "")),
        ):
            p = patch.object(pr, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def resolve(self, code=EAN, **body):
        r = self.client.post("/api/ai/smart-barcode", json={"barcode": code, **body})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["data"]

    def save(self, candidate=None, rank=1, code=EAN, selection=True, **fields):
        body = {"barcode": EAN, "name": "Fren Balatası Ön", "brand": "Bosch", "category": "Fren",
                "oem_code": "7701208265", "compatible_vehicles": ["Renault Clio 4", "Dacia Duster"],
                "buy_price": 100, "sell_price": 150, **fields}
        if selection:
            body["barcode_selection"] = {"selected_rank": rank, "candidate": candidate, "resolved_code": code}
        r = self.client.post("/api/spare-parts/", json=body)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def part(self, **kw):
        p = models.SparePart(**{"name": "Balata", "brand": "Bosch", "stock_quantity": 3, "location": "A-1", **kw})
        self.db.add(p)
        self.db.commit()
        return p

    def cache_rows(self):
        self.db.expire_all()
        return self.db.query(models.VerifiedBarcodeCache).all()

    def logs(self):
        self.db.expire_all()
        return self.db.query(models.AgentFeedbackLog).filter_by(agent_name="BARCODE_OEM").all()


class TestBarcodeCheck(unittest.TestCase):
    def test_check_digits(self):
        for code, fmt in ((EAN, "EAN13"), ("96385074", "EAN8"), (UPC, "UPCA")):
            c = pr.check_barcode(code)
            self.assertEqual((c["format"], c["is_valid"], c["is_internal"], c["message"]), (fmt, True, False, None))
        for code in ("4047024462543", "96385075", "036000291453"):
            c = pr.check_barcode(code)
            self.assertIs(c["is_valid"], False)
            self.assertIn("engel değildir", c["message"])

    def test_internal_and_plain_codes(self):
        self.assertTrue(pr.check_barcode("ONPAR-123456")["is_internal"])
        self.assertTrue(pr.check_barcode("2000000000015")["is_internal"])
        c = pr.check_barcode("7701208265")
        self.assertEqual((c["format"], c["is_valid"], c["message"]), ("CODE", None, None))


class TestLocalStage(BarcodeBase):
    def test_duplicate_returns_summary_without_web_call(self):
        p = self.part(barcode=EAN, oem_code="7701208265")
        d = self.resolve()
        self.assertEqual(d["existing_part"]["id"], p.id)
        self.assertEqual((d["existing_part"]["stock_quantity"], d["existing_part"]["location"]), (3, "A-1"))
        self.assertEqual(d["candidates"], [])
        self.assertEqual(d["name"], "Balata")  # eski istemci alanı
        self.assertEqual(self.prompts, [])

    def test_upc_matches_zero_prefixed_ean(self):
        p = self.part(barcode="0" + UPC)
        self.assertEqual(self.resolve(UPC)["existing_part"]["id"], p.id)

    def test_internal_label_duplicate(self):
        p = self.part(barcode="ONPAR-123456")
        self.assertEqual(self.resolve("onpar-123456")["existing_part"]["id"], p.id)

    def test_soft_deleted_is_not_duplicate_but_candidate(self):
        self.part(barcode=f"DEL_1700000000_{EAN}", name="Eski Balata", is_deleted=True, sell_price=90)
        d = self.resolve()
        self.assertIsNone(d["existing_part"])
        self.assertEqual(d["candidates"][0]["part_name"], "Eski Balata")
        self.assertIn("Arşiv", d["candidates"][0]["source_label"])
        self.assertEqual(d["estimated_sell_price"], 90)
        self.assertEqual(self.prompts, [])

    def test_soft_deleted_with_raw_barcode_is_not_duplicate(self):
        self.part(barcode=EAN, is_deleted=True)
        self.assertIsNone(self.resolve()["existing_part"])

    def test_same_oem_parts_are_candidates(self):
        self.part(oem_code="77 01-208.265", brand="Bosch")
        self.part(oem_code="7701208265", brand="TRW")
        d = self.resolve("7701208265")
        self.assertIsNone(d["existing_part"])
        self.assertEqual({c["brand"] for c in d["candidates"]}, {"Bosch", "TRW"})

    def test_cache_is_first_and_skips_web(self):
        self.part(barcode=f"DEL_1700000000_{EAN}", name="Eski Balata", is_deleted=True)
        self.db.add(models.VerifiedBarcodeCache(barcode=EAN, part_name="Onaylı Balata", brand="Bosch",
                                                oem_codes=["7701208265"], compatible_vehicles=["Clio 4"]))
        self.db.commit()
        d = self.resolve()
        self.assertEqual([c["rank"] for c in d["candidates"]], [1, 2])
        self.assertEqual(d["candidates"][0]["part_name"], "Onaylı Balata")
        self.assertEqual((d["name"], d["oem_code"]), ("Onaylı Balata", "7701208265"))
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.cache_rows()[0].hit_count, 1)

    def test_web_search_flag_keeps_cache_first(self):
        self.db.add(models.VerifiedBarcodeCache(barcode=EAN, part_name="Onaylı Balata", brand="Bosch"))
        self.db.commit()
        d = self.resolve(web_search=True)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual([c["part_name"] for c in d["candidates"]], ["Onaylı Balata", "Fren Balatası Ön"])
        self.assertEqual(d["name"], "Onaylı Balata")

    def test_internal_and_misread_barcodes_are_not_searched(self):
        for code in ("2000000000015", "ONPAR-123456", "4047024462543"):
            d = self.resolve(code)
            self.assertEqual(d["candidates"], [], code)
            self.assertTrue(d["warning"], code)
            self.assertIsNone(d["oem_code"], code)
        self.assertEqual(self.prompts, [])


class TestWebCandidates(BarcodeBase):
    def test_candidate_shape_and_legacy_fields(self):
        d = self.resolve()
        c = d["candidates"][0]
        self.assertEqual((c["rank"], c["source_url"], c["source_label"]), (1, PAGE, "ornek-parca.com"))
        self.assertEqual((c["manufacturer_code"], c["oem_codes"]), ("0 986 494 621", ["7701208265"]))
        self.assertEqual(c["compatible_vehicles"], ["Renault Clio 4", "Dacia Duster"])
        self.assertIsInstance(c["confidence_score"], int)
        self.assertGreaterEqual(c["confidence_score"], 80)
        self.assertEqual((d["name"], d["oem_code"]), ("Fren Balatası Ön", "7701208265"))

    def test_at_most_five_sorted_candidates(self):
        self.llm = {"candidates": [
            llm_item(name=f"Balata {i}", confidence=0.1 * i, manufacturer_code=None) for i in range(1, 9)
        ]}
        cands = self.resolve()["candidates"]
        self.assertEqual([c["rank"] for c in cands], [1, 2, 3, 4, 5])
        scores = [c["confidence_score"] for c in cands]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_oem_missing_from_source_is_dropped(self):
        self.llm = {"candidates": [llm_item(oem_codes=["7701208265", "410608481R", EAN], manufacturer_code="GDB1330")]}
        d = self.resolve()
        c = d["candidates"][0]
        self.assertEqual((c["oem_codes"], c["manufacturer_code"]), (["7701208265"], None))
        self.assertIn("2 kod çıkarıldı", c["match_reason"])
        self.assertNotIn("410608481R", str(d))
        self.assertNotIn("GDB1330", str(d))

    def test_partial_number_is_not_a_match(self):
        self.assertTrue(pr._code_in_text("7701208265", "OEM:77 01-208.265,"))
        self.assertFalse(pr._code_in_text("7701208265", "917701208265"))
        self.assertFalse(pr._code_in_text("12", "12"))

    def test_no_evidence_means_no_candidate(self):
        self.rows = []
        d = self.resolve()
        self.assertEqual(d["candidates"], [])
        self.assertIsNone(d["name"])

    def test_unknown_source_url_is_not_shown(self):
        for url in ("https://uydurma-site.com/x", "http://127.0.0.1:5432/", "javascript:alert(1)"):
            self.llm = {"candidates": [llm_item(source_url=url)]}
            c = self.resolve()["candidates"][0]
            self.assertIsNone(c["source_url"])
            self.assertLessEqual(c["confidence_score"], 50)

    def test_llm_failure_does_not_leak_key_or_trace(self):
        self.llm = RuntimeError("403 key=AIzaGIZLI")
        with self.assertLogs("onpar_part_resolver", "WARNING") as logs:
            d = self.resolve()
        self.assertNotIn("AIzaGIZLI", str(d) + str(logs.output))
        with patch.object(pr, "resolve_part", side_effect=RuntimeError("key=AIzaGIZLI")), \
                self.assertLogs("on_par_api.ai_router", "ERROR") as logs:
            r = self.client.post("/api/ai/smart-barcode", json={"barcode": EAN})
        self.assertEqual(r.status_code, 502)
        self.assertNotIn("AIzaGIZLI", r.text + str(logs.output) + str(logs.records[0].exc_info))

    def test_prompt_contains_rows_and_at_most_two_examples(self):
        now = datetime.now(timezone.utc)
        for i in range(4):
            self.db.add(models.VerifiedBarcodeCache(
                barcode=f"X{i}", part_name=f"Örnek Balata {i}", brand="Bosch", category="Fren",
                oem_codes=["GIZLIOEM99"], verified_at=now + timedelta(minutes=i),
            ))
        self.db.add(models.VerifiedBarcodeCache(barcode="Y", part_name="Örnek Filtre", brand="Mann", category="Filtre",
                                                verified_at=now + timedelta(days=1)))
        self.db.commit()
        examples = al.recent_barcode_examples(self.db, "BOSCH fren balatası", limit=10)
        self.assertEqual([e["part_name"] for e in examples], ["Örnek Balata 3", "Örnek Balata 2"])
        self.assertEqual(set(examples[0]), {"part_name", "brand", "category"})
        self.assertEqual(al.recent_barcode_examples(self.db, "ilgisiz metin"), [])
        self.resolve()
        self.assertIn("Örnek Balata 3", self.prompts[0])
        self.assertNotIn("Örnek Balata 1", self.prompts[0])
        self.assertNotIn("Örnek Filtre", self.prompts[0])
        self.assertNotIn("GIZLIOEM99", self.prompts[0])
        self.assertIn(PAGE, self.prompts[0])


class TestApprovalGate(BarcodeBase):
    def test_resolving_alone_writes_nothing(self):
        self.resolve()
        self.assertEqual((self.cache_rows(), self.logs()), ([], []))

    def test_approved_candidate_is_cached_and_logged(self):
        c = self.resolve()["candidates"][0]
        part = self.save({**c, "source_url": PAGE + "?token=gizli"}, rank=2)
        row, = self.cache_rows()
        self.assertEqual((row.barcode, row.part_name, row.oem_codes), (EAN, "Fren Balatası Ön", ["7701208265"]))
        self.assertEqual((row.manufacturer_code, row.source_url), ("0 986 494 621", PAGE))
        self.assertEqual((row.verified_by_user_id, row.hit_count), (self.user.id, 0))
        log, = self.logs()
        self.assertEqual((log.selected_rank, log.was_corrected, log.decision), (2, False, "APPROVED"))
        self.assertEqual((log.input_ref, log.category, log.source_domain), (EAN, "Fren", "ornek-parca.com"))
        self.assertEqual(log.user_final_output["spare_part_id"], part["id"])

    def test_corrected_fields_win(self):
        c = self.resolve()["candidates"][0]
        self.save(c, name="Ön Fren Balata Takımı", oem_code="410608481R")
        row, = self.cache_rows()
        self.assertEqual((row.part_name, row.oem_codes), ("Ön Fren Balata Takımı", ["410608481R"]))
        log, = self.logs()
        self.assertTrue(log.was_corrected)
        self.assertEqual((log.decision, log.error_type), ("CORRECTED", "WRONG_FIELD"))
        self.assertEqual(log.user_final_output["corrected_fields"], ["part_name", "oem_code"])
        self.assertEqual(log.raw_ai_output["part_name"], "Fren Balatası Ön")

    def test_listed_code_choice_is_not_a_correction(self):
        c = self.resolve()["candidates"][0]
        self.save(c, oem_code="0986494621")
        self.assertFalse(self.logs()[0].was_corrected)

    def test_unused_candidates_are_rejected_and_not_cached(self):
        c = self.resolve()["candidates"][0]
        self.save(c, rank=None, name="Bambaşka Ürün")
        self.assertEqual(self.cache_rows(), [])
        log, = self.logs()
        self.assertEqual((log.decision, log.selected_rank, log.was_corrected), ("REJECTED", None, False))

    def test_candidate_of_another_barcode_is_not_cached(self):
        self.save(self.resolve()["candidates"][0], barcode=UPC)
        self.assertEqual(self.cache_rows(), [])

    def test_old_client_without_selection(self):
        self.save(selection=False)
        self.assertEqual((self.cache_rows(), self.logs()), ([], []))

    def test_duplicate_save_writes_nothing(self):
        self.part(barcode=EAN)
        r = self.client.post("/api/spare-parts/", json={
            "barcode": EAN, "name": "Balata", "barcode_selection": {"selected_rank": 1, "candidate": llm_item()}})
        self.assertEqual(r.status_code, 400)
        self.assertEqual((self.cache_rows(), self.logs()), ([], []))

    def test_second_approval_updates_same_row(self):
        c = self.resolve()["candidates"][0]
        first = self.save(c)
        self.db.get(models.SparePart, first["id"]).barcode = f"DEL_1_{EAN}"
        self.db.commit()
        self.save(c, name="Yeni Ad")
        row, = self.cache_rows()
        self.assertEqual(row.part_name, "Yeni Ad")

    def test_learning_failure_does_not_block_product(self):
        with patch("api.parts_router.record_barcode_decision", side_effect=RuntimeError("x")), \
                self.assertLogs("on_par_api.parts_router", "ERROR"):
            self.save(self.resolve()["candidates"][0])
        self.assertEqual(self.cache_rows(), [])

    def test_invalid_barcode_can_still_be_saved(self):
        self.save(selection=False, barcode="4047024462543")

    def test_long_vehicle_list_fits_model_column(self):
        vehicles = [f"Renault Clio {i} 1.5 dCi" for i in range(20)]
        part = self.save(selection=False, compatible_vehicles=vehicles, model=", ".join(vehicles))
        for _ in range(2):
            row = self.SessionLocal().get(models.SparePart, part["id"])
            self.assertEqual(len(row.model), 100)
            self.assertEqual(row.compatible_vehicles, ", ".join(vehicles))
            r = self.client.put(f"/api/spare-parts/{part['id']}", json={
                "name": "Balata", "compatible_vehicles": vehicles, "model": ", ".join(vehicles)})
            self.assertEqual(r.status_code, 200, r.text)

    def test_update_ignores_selection(self):
        part = self.save(selection=False)
        r = self.client.put(f"/api/spare-parts/{part['id']}", json={
            "name": "Yeni", "barcode_selection": {"selected_rank": 1, "candidate": llm_item()}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.cache_rows(), [])


class TestSchema(unittest.TestCase):
    def test_postgresql_ddl_compiles(self):
        table = models.VerifiedBarcodeCache.__table__
        dialect = postgresql.dialect()
        ddl = str(CreateTable(table).compile(dialect=dialect))
        self.assertIn("oem_codes JSONB", ddl)
        self.assertIn("compatible_vehicles JSONB", ddl)
        indexes = " ".join(str(CreateIndex(i).compile(dialect=dialect)) for i in table.indexes)
        self.assertIn("CREATE UNIQUE INDEX ix_verified_barcode_cache_barcode", indexes)

    def test_schema_check_is_idempotent(self):
        import main

        engine = create_engine("sqlite://", poolclass=StaticPool)
        Base.metadata.create_all(engine, tables=[models.User.__table__, models.Supplier.__table__])
        main.ensure_database_schema_columns(engine)
        main.ensure_database_schema_columns(engine)
        self.assertIn("verified_barcode_cache", inspect(engine).get_table_names())


if __name__ == "__main__":
    unittest.main()
