"""Yasal uyumlu fiyat ajanı v2 testleri (ağ yok; tüm dış çağrılar enjekte edilir).

Kapsam: robots.txt engeli, curl_cffi kaldırılması, 4 basamaklı Query Ladder, LLM Hakem etiketleri,
alış fiyatı çapası (0.70x–3.50x), teşhis edilebilir NOT_FOUND sebepleri, toptancı CSV/Excel içe aktarımı.
"""

import io
import json
import os
import pathlib
import sys
import unittest
from decimal import Decimal

os.environ.setdefault("WEB_EVIDENCE_OFFLINE", "1")
os.environ.setdefault("WEB_EVIDENCE_NO_DELAY", "1")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import models  # noqa: E402
from database import Base, get_db  # noqa: E402
from api.deps import get_current_user  # noqa: E402
from services import market_price_agent as mpa  # noqa: E402
from services import web_evidence as we  # noqa: E402

OEM = "7701208265"


def grounding_with(offers):
    calls = []

    def _g(api_key, prompt, tag):
        calls.append(prompt)
        return offers, [{"url": "https://kaynak.example/1", "title": "kaynak"}], "gemini-test"

    return _g, calls


def no_fetch(url):
    return 404, ""


def no_search(q):
    return []


class TestLegalCompliance(unittest.TestCase):
    def test_curl_cffi_removed_everywhere(self):
        root = pathlib.Path(BACKEND_DIR)
        req = (root / "requirements.txt").read_text(encoding="utf-8").lower()
        self.assertNotIn("curl_cffi", req)
        for py in list((root / "services").glob("*.py")) + list((root / "api").glob("*.py")):
            text = py.read_text(encoding="utf-8")
            self.assertNotIn("import curl_cffi", text, py.name)
            self.assertNotIn("from curl_cffi", text, py.name)
            self.assertNotIn("impersonate=", text, py.name)
        self.assertFalse(hasattr(we, "_cffi_requests"))

    def test_honest_user_agent(self):
        self.assertTrue(we.HONEST_USER_AGENT.startswith("OnParPriceMonitor/1.0"))
        self.assertIn("torosoto.com", we.HONEST_USER_AGENT)

    def _robots(self, body, status=200):
        calls = []

        def fetcher(url):
            calls.append(url)
            return status, body

        return we.RobotsCache(fetcher=fetcher), calls

    def test_robots_disallow_blocks_request_and_is_cached(self):
        robots, calls = self._robots("User-agent: *\nDisallow: /arama\nAllow: /urun\n")
        hits = []

        def handler(request):
            hits.append(str(request.url))
            return httpx.Response(200, text="<html>ok</html>")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        breaker = we.CircuitBreaker(threshold=3, cooldown_sec=60)
        res = we.compliant_fetch("https://shop.example/arama?q=x", robots=robots, client=client, breaker=breaker)
        self.assertEqual(res["refused"], "ROBOTS")
        self.assertEqual(hits, [])
        ok = we.compliant_fetch("https://shop.example/urun/1", robots=robots, client=client, breaker=breaker)
        self.assertIsNone(ok["refused"])
        self.assertEqual(len(hits), 1)
        self.assertEqual(len(calls), 1)  # robots.txt yalnız 1 kez (24 saat önbellek)

    def test_robots_unreachable_means_deny_all_and_404_means_allow(self):
        deny, _ = self._robots("", status=503)
        self.assertFalse(deny.allowed("https://x.example/urun/1"))
        allow, _ = self._robots("", status=404)
        self.assertTrue(allow.allowed("https://x.example/urun/1"))

    def test_honest_ua_header_sent(self):
        robots, _ = self._robots("", status=404)
        seen = {}

        def handler(request):
            seen["ua"] = request.headers.get("user-agent")
            return httpx.Response(200, text="ok")

        we.compliant_fetch("https://y.example/p", robots=robots, client=httpx.Client(transport=httpx.MockTransport(handler)),
                           breaker=we.CircuitBreaker())
        self.assertEqual(seen["ua"], we.HONEST_USER_AGENT)

    def test_block_trips_24h_breaker_without_retry(self):
        robots, _ = self._robots("", status=404)
        hits = []

        def handler(request):
            hits.append(1)
            return httpx.Response(429, text="Too many")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        breaker = we.CircuitBreaker(threshold=3, cooldown_sec=we.BLOCK_COOLDOWN_SEC)
        first = we.compliant_fetch("https://z.example/p", robots=robots, client=client, breaker=breaker)
        second = we.compliant_fetch("https://z.example/p2", robots=robots, client=client, breaker=breaker)
        self.assertEqual(first["refused"], "BLOCKED")
        self.assertEqual(second["refused"], "CIRCUIT_OPEN")
        self.assertEqual(len(hits), 1)
        self.assertEqual(we.BLOCK_COOLDOWN_SEC, 24 * 3600)

    def test_captcha_and_login_wall_trip_breaker(self):
        robots, _ = self._robots("", status=404)

        def handler(request):
            if request.url.path == "/giris":
                return httpx.Response(200, text="login")
            if request.url.path == "/korumali":
                return httpx.Response(302, headers={"Location": "https://w.example/giris"})
            return httpx.Response(200, text="<title>Just a moment...</title> captcha")

        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        b = we.CircuitBreaker()
        self.assertEqual(we.compliant_fetch("https://w.example/korumali", robots=robots, client=client, breaker=b)["refused"], "LOGIN_WALL")
        b2 = we.CircuitBreaker()
        self.assertEqual(we.compliant_fetch("https://v.example/p", robots=robots, client=client, breaker=b2)["refused"], "BLOCKED")

    def test_rate_limiter_waits_between_same_host(self):
        slept = []
        old = os.environ.pop("WEB_EVIDENCE_NO_DELAY", None)
        try:
            lim = we.HostRateLimiter(sleep_fn=slept.append)
            lim.wait("a.example")
            lim.wait("a.example")
            lim.wait("b.example")
        finally:
            if old is not None:
                os.environ["WEB_EVIDENCE_NO_DELAY"] = old
        self.assertEqual(len(slept), 1)
        self.assertGreaterEqual(slept[0], 2.9)

    def test_pii_scrubbed_and_source_is_domain(self):
        self.assertNotIn("@", we.scrub_pii("Balata ali@test.com 0532 123 45 67 orijinal"))
        self.assertNotIn("0532", we.scrub_pii("Balata 0532 123 45 67"))
        g, _ = grounding_with([{"url": "https://www.parca.example/u/1", "price": 1000,
                                "title": f"Renault {OEM} balata Ahmet 05321234567", "source_name": "Ahmet Usta"}])
        res = mpa.research_prices(OEM, "Renault", "Fren Balatası", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search)
        self.assertEqual(res["sources"][0]["source_name"], "parca.example")
        self.assertNotIn("0532", res["sources"][0]["title"])

    def test_cache_ttl_48h(self):
        self.assertEqual(mpa.CACHE_TTL_SEC, 48 * 3600)


class TestQueryLadder(unittest.TestCase):
    def setUp(self):
        mpa.reset_runtime_state()

    def test_normalization_and_part_type(self):
        self.assertEqual(mpa.normalize_oem("77 01-208.265"), OEM)
        self.assertEqual(mpa.base_part_type("Fren Balatası Ön Clio 4 7701208265", "Renault"), "fren balatası")

    def test_build_four_steps(self):
        steps = mpa.build_query_ladder("77-01208265", "GDB1234", "TRW", "fren balatası")
        self.assertEqual([s["step"] for s in steps], [1, 2, 3])
        self.assertEqual(steps[0]["query"], f"TRW {OEM}")
        self.assertEqual(steps[1]["query"], "TRW GDB1234")
        self.assertEqual(steps[2]["query"], f"{OEM} fren balatası")

    def test_ladder_stops_at_first_exact(self):
        g, calls = grounding_with([
            {"url": "https://a.example/1", "price": 1200, "title": f"TRW {OEM} fren balatası"},
        ])
        res = mpa.research_prices(OEM, "TRW", "Fren Balatası", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search, mpn="GDB1234")
        self.assertEqual(res["match_type"], "EXACT")
        self.assertEqual(len(calls), 1)
        self.assertEqual([s["step"] for s in res["ladder"]], [1])

    def test_ladder_climbs_to_mpn_step(self):
        def g(api_key, prompt, tag):
            if "GDB1234" in prompt.split("\n")[0]:
                return [{"url": "https://b.example/1", "price": 900, "title": "TRW GDB1234 balata"}], [{"url": "u"}], "m"
            return [], [{"url": "u"}], "m"

        res = mpa.research_prices(OEM, "TRW", "Fren Balatası", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search, mpn="GDB1234")
        self.assertEqual(res["match_type"], "EXACT")
        self.assertEqual([s["step"] for s in res["ladder"]], [1, 2])
        self.assertEqual(res["median"], 900.0)

    def test_step4_resolves_ean_first(self):
        resolved = []

        def resolver(ean):
            resolved.append(ean)
            return {"oem_code": OEM, "mpn": None, "brand": "Renault"}

        g, calls = grounding_with([{"url": "https://c.example/1", "price": 1100, "title": f"Renault {OEM} balata"}])
        res = mpa.research_prices(None, None, "Fren Balatası", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search,
                                  barcode="8691234567890", resolver_fn=resolver)
        self.assertEqual(resolved, ["8691234567890"])
        self.assertTrue(res["resolved_from_ean"])
        self.assertEqual(res["ladder"][0]["step"], 4)
        self.assertEqual(res["match_type"], "EXACT")

    def test_no_codes_reason(self):
        res = mpa.research_prices(None, "Bosch", "Silecek", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=grounding_with([])[0], search_fn=no_search, optional_search_fn=no_search)
        self.assertEqual(res["status"], "NOT_FOUND")
        self.assertEqual(res["reason_code"], mpa.REASON_NO_CODES)
        self.assertEqual(res["reason"], "OEM ve MPN boş")

    def test_no_listings_reason(self):
        res = mpa.research_prices(OEM, "Renault", "Balata", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=grounding_with([])[0], search_fn=no_search, optional_search_fn=no_search)
        self.assertEqual(res["reason_code"], mpa.REASON_NO_LISTINGS)
        self.assertEqual(res["reason"], "Güncel TL ilan bulunamadı")

    def test_ungrounded_llm_prices_ignored(self):
        def g(api_key, prompt, tag):
            return [{"url": "https://x.example/1", "price": 999, "title": f"Renault {OEM}"}], [], "m"

        res = mpa.research_prices(OEM, "Renault", "Balata", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search)
        self.assertEqual(res["status"], "NOT_FOUND")

    def test_jsonld_verification_only_on_robots_allowed_fetch(self):
        page = ('<script type="application/ld+json">{"@type":"Product","name":"Renault ' + OEM +
                ' balata","brand":"Renault","offers":{"price":"1250.00","priceCurrency":"TRY"}}</script>')
        fetched = []

        def fetch(url):
            fetched.append(url)
            return 200, page

        g, _ = grounding_with([{"url": "https://d.example/urun/1", "price": 1300, "title": f"Renault {OEM} balata"}])
        res = mpa.research_prices(OEM, "Renault", "Balata", api_key="", use_cache=False, fetch=fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search)
        self.assertIn("https://d.example/urun/1", fetched)
        self.assertIn("SITE_JSONLD", res["tiers_used"])
        self.assertTrue(any(s["verified"] for s in res["sources"]))


class TestJudge(unittest.TestCase):
    def setUp(self):
        mpa.reset_runtime_state()
        self.offers = [
            {"url": "https://a.example/1", "price": 1200, "title": f"Renault {OEM} Clio 4 ön balata"},
            {"url": "https://b.example/1", "price": 950, "title": f"Bosch {OEM} muadil balata"},
            {"url": "https://c.example/1", "price": 5200, "title": f"Renault {OEM} 4'lü koli balata"},
            {"url": "https://d.example/1", "price": 1300, "title": "Peugeot 308 ön balata"},
        ]

    def test_llm_judge_four_labels_and_exact_priority(self):
        seen = {}

        def judge(ctx, rows):
            seen["rows"] = rows
            return [
                {"i": 0, "label": "EXACT_MATCH", "reason": "aynı"},
                {"i": 1, "label": "EQUIVALENT_OEM", "reason": "muadil"},
                {"i": 2, "label": "BUNDLE_OR_SET", "reason": "koli"},
                {"i": 3, "label": "MISMATCH", "reason": "yanlış araç"},
            ]

        g, _ = grounding_with(self.offers)
        res = mpa.research_prices(OEM, "Renault", "Fren Balatası", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search, judge_fn=judge)
        self.assertEqual(len(seen["rows"]), 4)  # tek toplu çağrı
        self.assertEqual(res["judge_mode"], "LLM")
        self.assertEqual(res["match_type"], "EXACT")
        self.assertEqual(res["match_label"], "Birebir Eşleşme")
        self.assertEqual(res["median"], 1200.0)
        self.assertEqual(res["judge_summary"], {"EXACT_MATCH": 1, "EQUIVALENT_OEM": 1, "BUNDLE_OR_SET": 1, "MISMATCH": 1})
        self.assertEqual(res["equivalent_reference"]["median"], 950.0)

    def test_equivalent_used_only_as_fallback(self):
        def judge(ctx, rows):
            return [{"i": r["i"], "label": "EQUIVALENT_OEM" if r["i"] == 1 else "MISMATCH"} for r in rows]

        g, _ = grounding_with(self.offers)
        res = mpa.research_prices(OEM, "Renault", "Fren Balatası", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search, judge_fn=judge)
        self.assertEqual(res["match_type"], "EQUIVALENT")
        self.assertEqual(res["match_label"], "Muadil Referans")
        self.assertEqual(res["median"], 950.0)

    def test_all_rejected_reason(self):
        def judge(ctx, rows):
            return [{"i": r["i"], "label": "MISMATCH"} for r in rows]

        g, _ = grounding_with(self.offers)
        res = mpa.research_prices(OEM, "Renault", "Fren Balatası", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search, judge_fn=judge)
        self.assertEqual(res["reason_code"], mpa.REASON_JUDGE_REJECTED_ALL)
        self.assertIn("Hakem eledi", res["reason"])
        self.assertTrue(res["reason"].startswith(str(res["raw_offer_count"])))

    def test_heuristic_judge_without_llm(self):
        ctx = {"oem_code": OEM, "brand": "Renault", "part_name": "Fren Balatası"}
        lab = lambda t: mpa.heuristic_label(ctx, {"title": t})[0]  # noqa: E731
        self.assertEqual(lab(f"Renault {OEM} balata"), mpa.EXACT_MATCH)
        self.assertEqual(lab(f"Bosch {OEM} balata"), mpa.EQUIVALENT_OEM)
        self.assertEqual(lab(f"Renault {OEM} 10'lu koli"), mpa.BUNDLE_OR_SET)
        self.assertEqual(lab("Peugeot 308 balata"), mpa.MISMATCH)

    def test_invalid_llm_output_falls_back_to_heuristic(self):
        cands = [{"title": f"Renault {OEM} balata", "price": 10}]
        mode = mpa.judge_candidates({"oem_code": OEM, "brand": "Renault"}, cands, judge_fn=lambda c, r: [{"i": 0, "label": "BELKI"}])
        self.assertEqual(mode, "HEURISTIC")
        self.assertEqual(cands[0]["label"], mpa.EXACT_MATCH)


class TestBuyPriceAnchor(unittest.TestCase):
    def setUp(self):
        mpa.reset_runtime_state()

    def test_anchor_band_edges(self):
        offers = [{"price": p, "source_name": "s"} for p in (69.99, 70.0, 200.0, 350.0, 350.01)]
        kept, rejected = mpa.apply_buy_price_anchor(offers, 100.0)
        self.assertEqual([o["price"] for o in kept], [70.0, 200.0, 350.0])
        self.assertEqual([o["price"] for o in rejected], [69.99, 350.01])
        self.assertIn("çapası dışı", rejected[0]["anchor_reason"])

    def test_no_anchor_when_buy_price_zero(self):
        kept, rejected = mpa.apply_buy_price_anchor([{"price": 1.0}, {"price": 99999.0}], 0)
        self.assertEqual(len(kept), 2)
        self.assertEqual(rejected, [])

    def test_anchor_rejects_all_gives_reason(self):
        g, _ = grounding_with([{"url": "https://a.example/1", "price": 5000, "title": f"Renault {OEM} balata"}])
        res = mpa.research_prices(OEM, "Renault", "Balata", api_key="", use_cache=False, fetch=no_fetch,
                                  grounding_fn=g, search_fn=no_search, optional_search_fn=no_search, buy_price=1000)
        self.assertEqual(res["status"], "NOT_FOUND")
        self.assertEqual(res["reason_code"], mpa.REASON_ANCHOR_REJECTED)
        self.assertIn("Alış fiyatı çapası dışına düştü", res["reason"])
        self.assertEqual(len(res["anchor_rejected"]), 1)


class TestSupplierImport(unittest.TestCase):
    def setUp(self):
        from api.pricing_router import pricing_router

        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.SessionLocal()
        self.admin = models.User(username="patron", hashed_password="x", role="admin", is_active=True)
        self.p1 = models.SparePart(name="Fren Balatası", brand="Bosch", oem_code="0 986 494 123",
                                   stock_quantity=4, buy_price=Decimal("1000.00"), sell_price=Decimal("1400.00"))
        self.p2 = models.SparePart(name="Yağ Filtresi", brand="Mann", oem_code="W712/75",
                                   stock_quantity=4, buy_price=Decimal("200.00"), sell_price=Decimal("300.00"))
        self.p3 = models.SparePart(name="Hava Filtresi", brand="Filtron", oem_code="AP139/2",
                                   stock_quantity=4, buy_price=Decimal("150.00"), sell_price=Decimal("250.00"))
        self.db.add_all([self.admin, self.p1, self.p2, self.p3])
        self.db.commit()
        for o in (self.admin, self.p1, self.p2, self.p3):
            self.db.refresh(o)
        app = FastAPI()
        app.include_router(pricing_router)
        sf, admin = self.SessionLocal, self.admin

        def override_db():
            s = sf()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: admin
        self.client = TestClient(app)

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    CSV = (
        "Başbuğ Fiyat Listesi;;;\n"
        "Üretici Kodu;Marka;Ürün Adı;Liste Fiyatı\n"
        "0986494123;BOSCH;Balata;1.250,00 TL\n"
        "W 712/75;Mann;Filtre;200,00\n"
        "AP 139/2;Bosch;Hava filtresi;180,00\n"
        "XYZ999;Febi;Bilinmeyen;99,90\n"
        ";;;\n"
        "BOZUK;;;fiyat yok\n"
    ).encode("cp1254")

    def _post(self, content, filename="liste.csv", **form):
        data = {k: str(v) for k, v in form.items()}
        return self.client.post("/api/pricing/import-supplier-list", files={"file": (filename, content)}, data=data)

    def test_csv_preview_detects_columns_and_matches(self):
        r = self._post(self.CSV, supplier_name="Başbuğ", discount_percent=20)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["preview"])
        self.assertEqual(body["mapping"]["oem"], "Üretici Kodu")
        self.assertEqual(body["mapping"]["price"], "Liste Fiyatı")
        self.assertEqual(body["mapping"]["brand"], "Marka")
        self.assertEqual(body["price_type"], "LIST")
        self.assertEqual(body["total_rows"], 4)
        self.assertEqual(body["skipped_rows"], 1)
        by_id = {m["part_id"]: m for m in body["matches"]}
        self.assertEqual(by_id[self.p1.id]["supplier_price"], 1000.0)   # 1250 * 0.80
        self.assertEqual(by_id[self.p1.id]["action"], "SAME")
        self.assertEqual(by_id[self.p2.id]["supplier_price"], 160.0)
        self.assertEqual(by_id[self.p2.id]["action"], "PROPOSE")
        self.assertEqual(by_id[self.p3.id]["action"], "EQUIVALENT")    # marka farklı → öneri yok
        self.assertEqual(body["unmatched_count"], 1)
        self.assertEqual(self.db.query(models.SupplierPriceListItem).count(), 0)  # önizleme yazmaz

    def test_apply_proposes_to_approval_desk_without_touching_buy_price(self):
        r = self._post(self.CSV, supplier_name="Başbuğ", discount_percent=20, preview="false")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["proposed_count"], 1)
        self.db.expire_all()
        p2 = self.db.get(models.SparePart, self.p2.id)
        self.assertEqual(p2.buy_price, Decimal("200.00"))
        self.assertEqual(p2.proposed_buy_price, Decimal("160.00"))
        self.assertTrue(p2.needs_manual_review)
        appr = self.db.query(models.PendingPriceApproval).filter_by(spare_part_id=self.p2.id).one()
        self.assertEqual(appr.status, "PENDING")
        self.assertIn("Toptancı Listesi", appr.source_site)
        self.assertEqual(json.loads(appr.raw_extracted_data)["tiers_used"], ["SUPPLIER_LIST"])
        self.assertEqual(self.db.query(models.SupplierPriceListItem).count(), 4)
        from services.supplier_price_list import latest_supplier_reference

        self.assertEqual(latest_supplier_reference(self.db, p2)["buy_price"], 160.0)

    def test_xlsx_and_manual_mapping(self):
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(["Kod", "Marka", "Net Alış"])
        ws.append(["W712/75", "MANN", 210.5])
        buf = io.BytesIO()
        wb.save(buf)
        r = self._post(buf.getvalue(), filename="liste.xlsx", oem_column="Kod", price_column="Net Alış")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["price_type"], "BUY")
        self.assertEqual(body["matches"][0]["supplier_price"], 210.5)
        self.assertEqual(body["matches"][0]["action"], "PROPOSE")

    def test_bad_inputs(self):
        self.assertEqual(self._post(b"").status_code, 400)
        self.assertEqual(self._post(b"a;b\n1;2\n").status_code, 400)
        self.assertEqual(self._post(self.CSV, oem_column="Yok").status_code, 400)
        self.assertEqual(self._post(self.CSV, discount_percent=150).status_code, 400)
        self.assertEqual(self._post(b"x", filename="eski.xls").status_code, 400)

    def test_turkish_price_parsing(self):
        from services.supplier_price_list import parse_price_cell

        self.assertEqual(parse_price_cell("1.250,50 TL"), Decimal("1250.50"))
        self.assertEqual(parse_price_cell("1,250.50"), Decimal("1250.50"))
        self.assertEqual(parse_price_cell("12.500"), Decimal("12500.00"))
        self.assertEqual(parse_price_cell(99.9), Decimal("99.90"))
        self.assertIsNone(parse_price_cell("yok"))
        self.assertIsNone(parse_price_cell(0))


if __name__ == "__main__":
    unittest.main()
