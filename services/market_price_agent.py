"""
On-Par ERP - Yasal Uyumlu, Yüksek İsabetli Fiyat Ajanı (v2)

Veri kaynakları (Sıfır Bypass — bkz. services/web_evidence.py):
  Katman 1 (birincil): Gemini Google Search Grounding (`google_search`) → güncel TL ilanları + kaynak URL'leri.
  Katman 2 (doğrulayıcı): robots.txt izin veren halka açık sayfalarda `application/ld+json` Product/Offer fiyatı;
           aday az ise `ddgs` ile ek ürün sayfası URL'si. (PRICE_SITE_TEMPLATES tanımlıysa o arama sayfaları da
           yalnız robots izniyle taranır.)
  Katman 3 (kurumsal): Toptancı Excel/CSV fiyat listesi (api/pricing_router.py → supplier_price_list_items).

Query Ladder (sonuç bulunana kadar):
  1) Marka + normalize OEM   2) Marka + Üretici Kodu (MPN)   3) Normalize OEM + temel parça tipi
  4) OEM/MPN yok, yalnız EAN varsa: part_resolver ile OEM/MPN çöz → 1–3.

LLM Hakem: adaylar tek toplu JSON çağrısıyla EXACT_MATCH / EQUIVALENT_OEM / BUNDLE_OR_SET / MISMATCH etiketlenir
(anahtar yoksa deterministik sezgisel hakem). Alış Fiyatı Çapası: buy_price > 0 ise 0.70x altı / 3.50x üstü elenir.
Sonuç teşhis edilebilir: match_type + reason_code + reason + ladder izi. Önbellek 48 saat.

Gürültü süzgeci (hakemden önce): kodu geçmeyen ilanlardan farklı parça tipi veya sektör dışı siteye ait olanlar atılır.
LLM devre kesicisi: tüm Gemini modelleri 503/504 verirse 10 dakika boyunca yalnız sezgisel hakem + ddgs kullanılır.
"""

from __future__ import annotations

import json
import logging
import os
import re
import statistics
import threading
import time
import unicodedata
import urllib.parse
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

from services.agent_learning import (
    OUTCOME_BLOCKED,
    OUTCOME_EMPTY,
    OUTCOME_ERROR,
    OUTCOME_LISTED,
    OUTCOME_VALID,
    normalize_domain,
    order_by_reliability,
)
from services.web_evidence import (
    CircuitBreaker,
    canonical_code,
    compliant_fetch,
    extract_jsonld_products,
    gemini_grounded_json,
    host_of,
    looks_blocked,
    optional_search,
    patient_ddgs_search,
    scrub_pii,
    site_breaker,
)

logger = logging.getLogger("onpar_market_price_agent")

CACHE_TTL_SEC = 48 * 3600
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()

ANCHOR_LOW = 0.70
ANCHOR_HIGH = 3.50

EXACT_MATCH = "EXACT_MATCH"
EQUIVALENT_OEM = "EQUIVALENT_OEM"
BUNDLE_OR_SET = "BUNDLE_OR_SET"
MISMATCH = "MISMATCH"
JUDGE_LABELS = (EXACT_MATCH, EQUIVALENT_OEM, BUNDLE_OR_SET, MISMATCH)

MATCH_TYPE_LABELS = {
    "EXACT": "Birebir Eşleşme",
    "EQUIVALENT": "Muadil Referans",
    "SUPPLIER_LIST": "Toptancı Listesi",
    "NOT_FOUND": "Bulunamadı",
}
REASON_NO_CODES = "NO_CODES"
REASON_JUDGE_REJECTED_ALL = "JUDGE_REJECTED_ALL"
REASON_ANCHOR_REJECTED = "ANCHOR_REJECTED"
REASON_NO_LISTINGS = "NO_LISTINGS"
REASON_BOT_BLOCK = "BOT_BLOCK"
REASON_LLM_UNAVAILABLE = "LLM_UNAVAILABLE"

# Tüm modellerin 503/504 verdiği TEK zincir devreyi açar; sonraki ürünler 4 modeli yeniden beklemez.
LLM_COOLDOWN_SEC = 600.0
_LLM_KEY = "gemini"
llm_breaker = CircuitBreaker(threshold=1, cooldown_sec=LLM_COOLDOWN_SEC)


def llm_circuit_open() -> bool:
    return bool(llm_breaker.state().get(_LLM_KEY, {}).get("open"))

# Varsayılan: doğrudan arama sayfası taraması YOK (arama sayfaları çoğunlukla robots ile yasak).
DEFAULT_SITE_TEMPLATES: List[Dict[str, str]] = []

PRICE_RE = re.compile(
    r"(?:₺\s*)?(\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:,\d{1,2})?)\s*(?:TL|₺|TRY)\b|₺\s*(\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:,\d{1,2})?)",
    re.I,
)

_STOPWORDS = {
    "ve", "ile", "için", "on", "ön", "arka", "sağ", "sol", "set", "seti", "takım", "takımı", "orijinal",
    "orjinal", "adet", "oem", "muadil", "yedek", "parça", "uyumlu", "üst", "alt", "iç", "dış",
}
_QTY_RE = re.compile(r"\b(\d{1,3})\s*['’`]?\s*(?:l[ıiuü]|adet|pcs|parça)\b", re.I)
_BUNDLE_WORDS_RE = re.compile(r"\b(koli|paket|bakım\s+seti|bakım\s+kiti|servis\s+seti|kampanya\s+seti)\b", re.I)


# Kod geçmeyen ilanlardan hakeme bir basamakta en fazla bu kadarı gider (kategori sayfaları onlarca ilan döndürür).
MAX_UNCODED_PER_STEP = 20

# Birbirine karışan parça tipleri (Türkçe harfleri sadeleştirilmiş metinde aranır).
_PART_FAMILIES = {
    "rot mili": r"\brot (?:mil|kol|cubug)|\baks[iy]+[ae]l",
    "rot başı": r"\brot bas",
    "rotil": r"\brotil",
    "z rot": r"\bz ?rot|\bviraj|\bstabilizator|\bdenge (?:kol|cubug|rot)",
    "salıncak": r"\bsalincak",
    "amortisör": r"\bamortisor",
    "takoz": r"\btakoz",
    "balata": r"\bbalata",
    "disk": r"\bdisk",
    "kaliper": r"\bkaliper",
    "yağ filtresi": r"\byag filtre",
    "hava filtresi": r"\bhava filtre",
    "polen filtresi": r"\b(?:polen|kabin|klima) filtre",
    "yakıt filtresi": r"\b(?:yakit|mazot|benzin) filtre",
    "buji": r"\bbuji",
    "bobin": r"\bbobin",
    "silecek": r"\bsilecek",
    "rulman": r"\brulman|\bbilya",
    "termostat": r"\btermostat",
    "radyatör": r"\bradyator",
    "enjektör": r"\benjektor",
    "su pompası": r"\bsu pompa|\bdevirdaim",
}
_PART_FAMILY_RES = {name: re.compile(rx) for name, rx in _PART_FAMILIES.items()}
# Ad aramasında tırnak içine alınan (birebir istenen) tipler: ön/arka düzen parçaları en çok karışanlardır.
_QUOTED_FAMILIES = {"rot mili", "rot başı", "rotil", "z rot"}

_OFF_SECTOR_RE = re.compile(
    r"elektrik|elektronik|aydinlatma|avize|mobilya|kozmetik|parfum|giyim|tekstil|ayakkabi|kirtasiye|kitap|gida|"
    r"eczane|emlak|oyuncak|zuccaciye|beyazesya|bebek|petshop"
)
_AUTO_HOST_RE = re.compile(r"oto|auto|parca|yedek|motor|rulman|filtre|car\b|araba|arac")
_FOLD_TABLE = str.maketrans("çğıöşüâîû", "cgiosuaiu")

# ---------------------------------------------------------------------------
# Ayrıştırma yardımcıları (geriye uyumlu)
# ---------------------------------------------------------------------------
def site_templates() -> List[Dict[str, str]]:
    raw = (os.getenv("PRICE_SITE_TEMPLATES") or "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list) and data:
                return [d for d in data if isinstance(d, dict) and d.get("search_url")]
        except Exception:
            logger.warning("PRICE_SITE_TEMPLATES JSON okunamadı; doğrudan site taraması kapalı.")
    return DEFAULT_SITE_TEMPLATES


def parse_price(text: str) -> Optional[float]:
    m = PRICE_RE.search(text or "")
    if not m:
        return None
    raw = m.group(1) or m.group(2) or ""
    if "." in raw and "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif "," in raw:
        raw = raw.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", raw):
        raw = raw.replace(".", "")
    try:
        v = float(raw)
    except ValueError:
        return None
    return round(v, 2) if 5.0 <= v <= 2_000_000.0 else None


def extract_html_offers(html: str, base_url: str) -> List[Dict[str, Any]]:
    """Genel ürün kartı ayrıştırıcı: fiyat metni içeren düğümden yukarı çıkıp ürün başlığı/linki bulur."""
    offers: List[Dict[str, Any]] = []
    if not html:
        return offers
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return offers
    seen = set()
    for node in soup.find_all(string=PRICE_RE):
        price = parse_price(str(node))
        if price is None:
            continue
        el = node.parent
        title, href = None, None
        for _ in range(7):
            if el is None:
                break
            a = el.find("a", href=True, title=True) or None
            if a is None:
                for cand in el.find_all("a", href=True):
                    txt = cand.get_text(" ", strip=True)
                    if len(txt) >= 8:
                        a = cand
                        break
            if a is not None:
                title = (a.get("title") or a.get_text(" ", strip=True) or "").strip()
                href = a.get("href")
                if title and len(title) >= 8:
                    break
            el = el.parent
        if not title or not href or href.startswith("javascript"):
            continue
        url = urllib.parse.urljoin(base_url, href)
        key = (url, price)
        if key in seen:
            continue
        seen.add(key)
        offers.append({"title": title[:200], "price": price, "url": url})
    return offers


def title_matches(title: str, oem: Optional[str], brand: Optional[str], part_name: Optional[str]) -> bool:
    """İlan başlığında OEM kodu VEYA (marka + parça adından en az bir anlamlı kelime) olmalı."""
    t_can = canonical_code(title)
    oem_can = canonical_code(oem)
    if oem_can and len(oem_can) >= 5 and oem_can in t_can:
        return True
    low = _tr_lower(title)
    if (brand or "").strip().lower() != "unknown" and _has_brand(brand, title) and part_name:
        words = [w for w in re.findall(r"[a-zçğıöşü0-9]{3,}", _tr_lower(part_name)) if w not in _STOPWORDS]
        if any(w in low for w in words):
            return True
    return False


def filter_outliers(prices: List[float]) -> List[float]:
    """IQR + medyan bandı (×0.35 .. ×3) ile koli/sahte uç fiyatları eler."""
    vals = sorted(p for p in prices if p and p > 0)
    if len(vals) >= 4:
        q = statistics.quantiles(vals, n=4)
        q1, q3 = q[0], q[2]
        iqr = q3 - q1
        lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        vals = [v for v in vals if lo <= v <= hi]
    if len(vals) >= 2:
        med = statistics.median(vals)
        vals = [v for v in vals if med * 0.35 <= v <= med * 3.0]
    return vals


def _d2(v: float) -> float:
    return float(Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def summarize(offers: List[Dict[str, Any]]) -> Dict[str, Any]:
    kept_prices = filter_outliers([o["price"] for o in offers])
    kept = [o for o in offers if o["price"] in kept_prices]
    uniq: Dict[Tuple[str, float], Dict[str, Any]] = {}
    for o in kept:
        uniq.setdefault((o.get("source_name") or "", o["price"]), o)
    rows = sorted(uniq.values(), key=lambda o: o["price"])
    prices = [o["price"] for o in rows]
    if not prices:
        return {"count": 0, "min": None, "median": None, "max": None, "sources": [], "source_count": 0}
    return {
        "count": len(prices),
        "min": _d2(min(prices)),
        "median": _d2(statistics.median(prices)),
        "max": _d2(max(prices)),
        "source_count": len({o.get("source_name") for o in rows}),
        "sources": [
            {
                "source_name": o.get("source_name"),
                "url": o.get("url"),
                "price": _d2(o["price"]),
                "title": o.get("title"),
                "tier": o.get("tier"),
                "label": o.get("label"),
                "verified": bool(o.get("verified")),
            }
            for o in rows
        ],
    }


# ---------------------------------------------------------------------------
# Query Ladder
# ---------------------------------------------------------------------------
def normalize_oem(code: Optional[str]) -> str:
    """Tire/boşluk/nokta temizlenmiş standart OEM varyantı (büyük harf)."""
    c = canonical_code(code)
    return "" if c in ("UNKNOWN", "NONE") else c


def _tr_lower(text: Optional[str]) -> str:
    """Türkçe güvenli küçük harf.

    'MİLİ'.lower() birleşik nokta (i + U+0307) üretir; harf sınıfına uymayan bu nokta kelimeyi böler
    ('FİLTRESİ' → 'fi' + 'ltresi'). Ayrışık (NFD) yazılmış ya da önceden .lower() edilmiş adlar da aynı noktayı taşır.
    """
    return unicodedata.normalize("NFC", text or "").replace("İ", "i").lower().replace("\u0307", "")


def _fold_words(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _tr_lower(text).translate(_FOLD_TABLE)).strip()


_FOLDED_STOPWORDS = {_fold_words(w) for w in _STOPWORDS}


def _has_brand(brand: Optional[str], *texts: Optional[str]) -> bool:
    """Marka metinlerden birinde geçiyor mu ('FİLTRON' = 'Filtron' = 'FILTRON')."""
    b = _fold_words(brand)
    return bool(b) and any(b in _fold_words(t) for t in texts)


def part_families(text: Optional[str], brand: Optional[str] = None) -> set:
    """Metinde geçen bilinen parça tipleri; tanınmıyorsa boş küme."""
    folded = f" {_fold_words(text)} "
    b = _fold_words(brand)
    if b:
        folded = folded.replace(f" {b} ", " ")
    return {name for name, rx in _PART_FAMILY_RES.items() if rx.search(folded)}


def is_off_sector(url: Optional[str]) -> bool:
    """Alan adından bariz sektör dışı site (ör. ucelelektrik.com.tr); oto/yedek parça geçen adlar hariç."""
    host = host_of(url)
    return bool(host and _OFF_SECTOR_RE.search(host) and not _AUTO_HOST_RE.search(host))


def noise_reason(ctx: Dict[str, Any], cand: Dict[str, Any], by_name: bool = False) -> Optional[str]:
    """Hakeme gönderilmeyecek ilanın gerekçesi; ilan uygunsa None. Ürün kodu geçen ilan asla süzülmez.

    by_name: kodsuz (Marka + Ad) arama; burada ilanın parça adından en az bir kelime taşıması da istenir.
    """
    text = " ".join(str(cand.get(k) or "") for k in ("title", "mpn", "sku", "gtin", "snippet", "url"))
    haystack = canonical_code(text)
    codes = [canonical_code(str(ctx.get(k) or "")) for k in ("oem_code", "mpn", "barcode")]
    if any(len(c) >= 4 and c in haystack for c in codes):
        return None
    if is_off_sector(cand.get("url")):
        return "Sektör dışı site"
    title = cand.get("title")
    wanted, found = part_families(ctx.get("part_name"), ctx.get("brand")), part_families(title, ctx.get("brand"))
    if wanted and found and not wanted & found:
        return f"Farklı parça tipi: {', '.join(sorted(found))}"
    if by_name and title and not found:
        brand_words = set(_fold_words(ctx.get("brand")).split())
        words = [w for w in _fold_words(ctx.get("part_name")).split() if len(w) >= 3 and w not in _FOLDED_STOPWORDS | brand_words]
        if words and not any(t.startswith(w[:5]) for w in words for t in _fold_words(title).split()):
            return "Başlıkta parça adı geçmiyor"
    return None


def oem_variants(code: Optional[str]) -> List[str]:
    """Aramada kullanılacak varyantlar: normalize + (farklıysa) orijinal yazım."""
    norm = normalize_oem(code)
    if not norm:
        return []
    orig = re.sub(r"\s+", " ", (code or "").strip().upper())
    return list(dict.fromkeys([norm, orig]))


def base_part_type(part_name: Optional[str], brand: Optional[str] = None, category: Optional[str] = None) -> str:
    """Parça adından temel parça tipini çıkarır: 'Fren Balatası Ön Clio 4 7701208265' → 'fren balatası'."""
    brand_words = set(_fold_words(brand).split())
    words = [
        w
        for w in re.findall(r"[a-zçğıöşü0-9]+", _tr_lower(part_name))
        if len(w) >= 3 and _fold_words(w) not in _FOLDED_STOPWORDS | brand_words and not re.search(r"\d", w)
    ]
    if words:
        return " ".join(words[:2])
    return _tr_lower(category).strip()


def build_query_ladder(
    oem: Optional[str],
    mpn: Optional[str],
    brand: Optional[str],
    part_type: Optional[str],
    *,
    ean: Optional[str] = None,
    part_name: Optional[str] = None,
    vehicle: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Arama önceliği: EAN Barkod (0) -> temiz OEM (1) -> Marka + MPN (2) -> OEM + tip (3) -> Marka + Ad + Araç (5).

    Boş/tekrar basamaklar atlanır. Basamak 5 kodsuzdur; sezgisel hakem kodsuz ilanı asla EXACT saymaz,
    yalnız LLM hakemi kabul ederse fiyat üretir (güven puanı düşük tutulur).
    """
    b = (brand or "").strip()
    if b.lower() in ("unknown", "-"):
        b = ""
    oem_n, mpn_n = normalize_oem(oem), normalize_oem(mpn)
    ean_n = re.sub(r"\D", "", ean or "")
    steps: List[Dict[str, Any]] = []
    if len(ean_n) in (8, 12, 13, 14):
        steps.append({"step": 0, "label": "EAN Barkod", "query": ean_n, "code": ean_n})
    if oem_n:
        steps.append({"step": 1, "label": "Marka + Normalize OEM", "query": f"{b} {oem_n}".strip(), "code": oem_n})
    if mpn_n and mpn_n != oem_n:
        steps.append({"step": 2, "label": "Marka + Üretici Kodu (MPN)", "query": f"{b} {mpn_n}".strip(), "code": mpn_n})
    if oem_n and part_type:
        steps.append({"step": 3, "label": "Normalize OEM + Parça Tipi", "query": f"{oem_n} {part_type}".strip(), "code": oem_n})
    name = " ".join(unicodedata.normalize("NFC", part_name or "").replace("\u0307", "").split())
    if b and name:
        veh = " ".join((vehicle or "").split())[:60]
        lead = () if _has_brand(b, name) else (b,)
        wanted = part_families(name, b) & _QUOTED_FAMILIES
        words = name.split()
        if (oem_n or mpn_n) and len(wanted) == 1 and " " in next(iter(wanted)):
            # Kod düşünce "rot mili" araması rotil ilanlarıyla dolar: iki kelimelik tip birebir istenir.
            for i in range(len(words) - 1):
                if part_families(f"{words[i]} {words[i + 1]}") & wanted:
                    words[i:i + 2] = [f'"{words[i]} {words[i + 1]}"']
                    break
        q = " ".join(x for x in (*lead, *words, veh) if x)
        steps.append({"step": 5, "label": "Marka + Ürün Adı + Araç", "query": q[:160], "code": None})
    return steps


def compute_confidence(match_type: str, count: int, judge_mode: str, found_step: Optional[int]) -> int:
    """0-100 güven puanı: eşleşme tipi + kaynak sayısı + hakem türü + bulunduğu basamak."""
    if match_type == "EXACT":
        score = 60 + 8 * min(int(count or 0), 5)
        if judge_mode == "LLM":
            score += 5
        if found_step == 0:
            score += 5  # barkod birebir
        if found_step == 5:
            score = min(score, 55)  # kodsuz ad araması
    elif match_type == "EQUIVALENT":
        score = min(35 + 5 * min(int(count or 0), 5), 60)
    else:
        return 0
    return max(0, min(100, int(score)))


def default_resolver(ean: str) -> Dict[str, Any]:
    """Basamak 4: EAN → OEM/MPN (part_resolver, yalnız kanıtlı sonuç)."""
    try:
        from services.part_resolver import resolve_part

        res = resolve_part(None, ean, api_key="" if llm_circuit_open() else os.getenv("GEMINI_API_KEY") or "")
        if res.get("verified"):
            return {"oem_code": res.get("oem_code"), "mpn": res.get("manufacturer_code"), "brand": res.get("brand")}
    except Exception as exc:
        logger.info(f"[LADDER] EAN çözümleme başarısız: {type(exc).__name__}")
    return {}


# ---------------------------------------------------------------------------
# LLM Hakem
# ---------------------------------------------------------------------------
def _has_qty_bundle(text: str) -> bool:
    for m in _QTY_RE.finditer(text or ""):
        try:
            if int(m.group(1)) >= 2:
                return True
        except ValueError:
            continue
    return bool(_BUNDLE_WORDS_RE.search(text or ""))


def heuristic_label(ctx: Dict[str, Any], cand: Dict[str, Any]) -> Tuple[str, str]:
    """LLM yokken deterministik hakem (yüksek kesinlik, düşük risk)."""
    title = cand.get("title") or ""
    part_name = ctx.get("part_name") or ""
    if _has_qty_bundle(title) and not _has_qty_bundle(part_name):
        return BUNDLE_OR_SET, "Başlıkta çoklu adet/koli/bakım seti ifadesi var"
    codes_text = canonical_code(" ".join(str(cand.get(k) or "") for k in ("title", "mpn", "sku")))
    oem_n, mpn_n = normalize_oem(ctx.get("oem_code")), normalize_oem(ctx.get("mpn"))
    oem_hit = bool(oem_n and len(oem_n) >= 5 and oem_n in codes_text)
    ean_ctx = re.sub(r"\D", "", str(ctx.get("barcode") or ""))
    ean_text = re.sub(r"\D", "", " ".join(str(cand.get(k) or "") for k in ("gtin", "title", "sku")))
    ean_hit = bool(len(ean_ctx) >= 8 and ean_ctx in ean_text)
    mpn_hit = bool(mpn_n and len(mpn_n) >= 4 and mpn_n in codes_text)
    brand = _fold_words(ctx.get("brand"))
    brand_hit = brand in ("", "unknown") or _has_brand(brand, title) or brand == _fold_words(cand.get("brand"))
    if ean_hit and brand_hit:
        return EXACT_MATCH, "EAN barkod ve marka eşleşti"
    if mpn_hit and brand_hit:
        return EXACT_MATCH, "Üretici kodu ve marka eşleşti"
    if oem_hit and brand_hit:
        return EXACT_MATCH, "OEM kodu ve marka eşleşti"
    if oem_hit:
        return EQUIVALENT_OEM, "Aynı OEM, farklı/bilinmeyen marka"
    return MISMATCH, "İlanda OEM/MPN kodu doğrulanamadı"


def _judge_prompt(ctx: Dict[str, Any], rows: List[Dict[str, Any]]) -> str:
    return (
        "Sen bir oto yedek parça eşleştirme hakemisin. Katalogdaki ürün:\n"
        f"{json.dumps(ctx, ensure_ascii=False)}\n\n"
        "Aşağıdaki her ilanı tam olarak şu etiketlerden biriyle sınıflandır:\n"
        "- EXACT_MATCH: aynı parça + aynı marka + aynı araç grubu\n"
        "- EQUIVALENT_OEM: aynı OEM ve aynı parça ama farklı marka (muadil)\n"
        "- BUNDLE_OR_SET: bakım seti, çoklu adet, koli/paket\n"
        "- MISMATCH: yanlış araç modeli veya yanlış parça tipi\n"
        "Emin değilsen MISMATCH seç. Kişisel veri yazma.\n"
        f"İlanlar: {json.dumps(rows, ensure_ascii=False)}\n"
        'SADECE JSON dizi döndür: [{"i": 0, "label": "EXACT_MATCH", "reason": "kısa gerekçe"}]'
    )


def _gemini_judge(api_key: str, ctx: Dict[str, Any], rows: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    if not api_key or os.getenv("WEB_EVIDENCE_OFFLINE") == "1" or not llm_breaker.allow(_LLM_KEY):
        return None
    try:
        from services.llm_extractor import generate_gemini_text_with_fallback
        from services.web_evidence import _extract_json_block

        text, _model = generate_gemini_text_with_fallback(
            api_key,
            _judge_prompt(ctx, rows),
            primary_model=os.getenv("PRICE_JUDGE_MODEL") or "gemini-3.5-flash-lite",
            max_retries_per_model=1,
            timeout_ms=30000,
            context_tag="PRICE_JUDGE",
        )
        data = _extract_json_block(text)
        if isinstance(data, dict):
            data = data.get("results") or data.get("items") or []
        return data if isinstance(data, list) else None
    except Exception as exc:
        if getattr(exc, "overloaded", False):
            llm_breaker.failure(_LLM_KEY)
        logger.info(f"[JUDGE] LLM hakem çağrısı başarısız, sezgisel hakeme düşülüyor: {type(exc).__name__}")
        return None


def judge_candidates(
    ctx: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    judge_fn: Optional[Callable[[Dict[str, Any], List[Dict[str, Any]]], Optional[List[Dict[str, Any]]]]] = None,
    api_key: Optional[str] = None,
) -> str:
    """Adaylara yerinde `label` ve `judge_reason` yazar (tek toplu çağrı). Dönüş: 'LLM' | 'HEURISTIC'."""
    if not candidates:
        return "NONE"
    rows = [
        {
            "i": i,
            "title": c.get("title"),
            "brand": c.get("brand"),
            "mpn": c.get("mpn") or c.get("sku"),
            "price": c.get("price"),
            "source": c.get("source_name"),
        }
        for i, c in enumerate(candidates)
    ]
    verdicts = None
    try:
        verdicts = judge_fn(ctx, rows) if judge_fn else _gemini_judge(api_key or "", ctx, rows)
    except Exception as exc:
        logger.info(f"[JUDGE] hakem hatası: {type(exc).__name__}")
    by_i: Dict[int, Dict[str, Any]] = {}
    for v in verdicts or []:
        if isinstance(v, dict):
            try:
                idx = int(v.get("i"))
            except (TypeError, ValueError):
                continue
            label = str(v.get("label") or "").strip().upper()
            if label in JUDGE_LABELS:
                by_i[idx] = {"label": label, "reason": str(v.get("reason") or "")[:200]}
    mode = "LLM" if by_i else "HEURISTIC"
    for i, c in enumerate(candidates):
        if i in by_i:
            c["label"], c["judge_reason"] = by_i[i]["label"], by_i[i]["reason"]
        else:
            c["label"], c["judge_reason"] = heuristic_label(ctx, c)
    return mode


# ---------------------------------------------------------------------------
# Alış Fiyatı Çapası
# ---------------------------------------------------------------------------
def apply_buy_price_anchor(
    offers: List[Dict[str, Any]], buy_price: Optional[float]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """buy_price > 0 ise [0.70x, 3.50x] dışındaki adayları şüpheli sayıp eler (gerekçe loglanır)."""
    try:
        buy = float(buy_price or 0)
    except (TypeError, ValueError):
        buy = 0.0
    if buy <= 0:
        return list(offers), []
    lo, hi = buy * ANCHOR_LOW, buy * ANCHOR_HIGH
    kept, rejected = [], []
    for o in offers:
        p = float(o.get("price") or 0)
        if lo <= p <= hi:
            kept.append(o)
        else:
            ratio = p / buy if buy else 0
            reason = f"Alış fiyatı çapası dışı: {_d2(p)} TL = {ratio:.2f}x alış ({_d2(buy)} TL); izinli {ANCHOR_LOW}x–{ANCHOR_HIGH}x"
            logger.info(f"[ANCHOR] {o.get('source_name')} {reason}")
            rejected.append(dict(o, anchor_reason=reason))
    return kept, rejected


# ---------------------------------------------------------------------------
# Aday toplama
# ---------------------------------------------------------------------------
def _clean_offer(o: Dict[str, Any], tier: str) -> Optional[Dict[str, Any]]:
    try:
        price = float(str(o.get("price")).replace(",", ".")) if not isinstance(o.get("price"), (int, float)) else float(o["price"])
    except Exception:
        price = parse_price(str(o.get("price") or "")) or 0.0
    if not price or price < 5 or price > 2_000_000:
        return None
    url = str(o.get("url") or "") or None
    return {
        "title": scrub_pii(str(o.get("title") or ""))[:200],
        "brand": (str(o.get("brand")).strip() or None) if o.get("brand") else None,
        "mpn": o.get("mpn"),
        "sku": o.get("sku"),
        "gtin": o.get("gtin"),
        "price": round(price, 2),
        "url": url,
        # Kaynak adı yalnız alan adıdır (satıcı kişi adı saklanmaz)
        "source_name": host_of(url) or "Google",
        "tier": tier,
        "verified": tier.endswith("JSONLD"),
    }


def _default_grounding(api_key: Optional[str], prompt: str, tag: str):
    """Devre açıkken Gemini'yi beklemez; tüm modeller 503/504 verirse devreyi açar."""
    if api_key and not llm_breaker.allow(_LLM_KEY):
        return None, [], None
    return gemini_grounded_json(api_key, prompt, tag, on_overloaded=lambda: llm_breaker.failure(_LLM_KEY))


def _grounding_offers(api_key: Optional[str], query: str, ctx: Dict[str, Any], grounding_fn) -> Tuple[List[Dict[str, Any]], bool]:
    variants = ", ".join(oem_variants(ctx.get("oem_code")) + oem_variants(ctx.get("mpn"))) or "-"
    prompt = f"""
Türkiye'deki oto yedek parça satıcılarında şu sorguyla GÜNCEL TL satış fiyatlarını Google'da ara: "{query}"
Ürün bağlamı: Marka "{ctx.get('brand') or '-'}" | Parça "{ctx.get('part_name') or '-'}" | Kod varyantları: {variants}
| Araç: "{ctx.get('vehicle') or '-'}".
Yalnız gerçekten gördüğün ilanları yaz, uydurma. Koli/set fiyatlarını ve farklı parça tiplerini dahil etme. Satıcı kişi adı/telefon/e-posta YAZMA.
SADECE JSON dizi döndür: [{{"url": "ilan linki", "price": 0.0, "title": "ilan başlığı", "brand": "marka"}}]
""".strip()
    try:
        data, sources, _model = grounding_fn(api_key, prompt, "PRICE_GROUNDING")
    except Exception as exc:
        logger.info(f"[GROUNDING] hata: {type(exc).__name__}")
        return [], False
    if isinstance(data, dict):
        data = data.get("offers") or data.get("results") or []
    offers = []
    if isinstance(data, list) and sources:  # kanıtsız (grounding kaynağı olmayan) LLM listesi güvenilmez
        for row in data:
            if isinstance(row, dict):
                c = _clean_offer(row, "GEMINI_GROUNDING")
                if c:
                    offers.append(c)
    return offers, bool(sources)


class _DomainTracker:
    """Tek araştırmada denenen domain'lerin sonucunu toplar (domain başına tek sonuç)."""

    def __init__(self, fetch: Optional[Callable[[str], Tuple[int, str]]], health: Optional[Dict[str, Dict[str, Any]]]):
        self._fetch = fetch
        self.health = health or {}
        self._seen: Dict[str, set] = {}

    def mark(self, url: Optional[str], outcome: str) -> None:
        domain = normalize_domain(url)
        if domain:
            self._seen.setdefault(domain, set()).add(outcome)

    def fetch(self, url: str) -> Tuple[int, str]:
        if self._fetch is not None:
            status, text = self._fetch(url)
            refused = "BLOCKED" if looks_blocked(status, text) else None
        else:
            res = compliant_fetch(url)
            status, text, refused = res["status"], res["text"], res["refused"]
        if refused in ("BLOCKED", "LOGIN_WALL"):
            self.mark(url, OUTCOME_BLOCKED)
        elif refused == "ERROR":
            self.mark(url, OUTCOME_ERROR)
        elif refused is None:
            self.mark(url, OUTCOME_EMPTY)  # fiyat çıkarsa VALID bunu geçersiz kılar
        # ROBOTS / CIRCUIT_OPEN / OFFLINE: istek atılmadı, deneme sayılmaz
        return (0, "") if refused else (status, text)

    def order(self, urls: List[str]) -> List[str]:
        return order_by_reliability(urls, self.health)

    def outcomes(self) -> Dict[str, str]:
        priority = (OUTCOME_VALID, OUTCOME_BLOCKED, OUTCOME_LISTED, OUTCOME_EMPTY, OUTCOME_ERROR)
        return {d: next(o for o in priority if o in seen) for d, seen in self._seen.items()}


def _verify_pages(urls: List[str], tracker: _DomainTracker, tier: str, limit: int = 3) -> List[Dict[str, Any]]:
    """Katman 2: robots izinli ürün sayfalarından JSON-LD fiyat doğrulaması."""
    out: List[Dict[str, Any]] = []
    for url in tracker.order(list(dict.fromkeys(u for u in urls if u)))[:limit]:
        host = host_of(url)
        if not host or "vertexaisearch" in host or "google." in host:
            continue
        status, html = tracker.fetch(url)
        if status != 200 or not html:
            continue
        for p in extract_jsonld_products(html, url):
            c = _clean_offer(dict(p, url=p.get("url") or url), tier)
            if c:
                c["url"] = url if not str(c.get("url") or "").startswith("http") else c["url"]
                c["source_name"] = host
                out.append(c)
                tracker.mark(url, OUTCOME_VALID)
    return out


def _site_search_offers(query: str, tracker: _DomainTracker) -> Tuple[List[Dict[str, Any]], List[str]]:
    offers, warnings = [], []
    sites = {s["search_url"]: s for s in site_templates()}
    for site in (sites[u] for u in tracker.order(list(sites))):
        name = site.get("name") or host_of(site["search_url"])
        url = site["search_url"].replace("{q}", urllib.parse.quote_plus(query)).replace("{query}", urllib.parse.quote_plus(query))
        status, html = tracker.fetch(url)
        if status != 200 or not html or looks_blocked(status, html):
            warnings.append(f"{name}: erişilemedi/izin yok (HTTP {status})")
            continue
        for o in extract_jsonld_products(html, url):
            c = _clean_offer(o, "SITE_JSONLD")
            if c:
                c["source_name"] = name
                offers.append(c)
                tracker.mark(url, OUTCOME_VALID)
        for o in extract_html_offers(html, url):
            c = _clean_offer(o, "SITE_HTML")
            if c:
                c["source_name"] = name
                offers.append(c)
                tracker.mark(url, OUTCOME_VALID)
    return offers, warnings


def _dedupe(offers: List[Dict[str, Any]], seen: set) -> List[Dict[str, Any]]:
    out = []
    for o in offers:
        key = (o.get("source_name"), o.get("price"), (o.get("title") or "")[:60])
        if key in seen:
            continue
        seen.add(key)
        out.append(o)
    return out


def _limit_uncoded(ctx: Dict[str, Any], offers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Ürün kodu geçen ilanların hepsi kalır; kodsuz olanlar basamak başına sınırlanır."""
    codes = [c for c in (canonical_code(str(ctx.get(k) or "")) for k in ("oem_code", "mpn", "barcode")) if len(c) >= 4]
    out, uncoded = [], 0
    for o in offers:
        text = canonical_code(" ".join(str(o.get(k) or "") for k in ("title", "mpn", "sku", "gtin", "url")))
        if not any(c in text for c in codes):
            uncoded += 1
            if uncoded > MAX_UNCODED_PER_STEP:
                continue
        out.append(o)
    return out


# ---------------------------------------------------------------------------
# Ana giriş
# ---------------------------------------------------------------------------
def research_prices(
    oem_code: Optional[str],
    brand: Optional[str] = None,
    part_name: Optional[str] = None,
    api_key: Optional[str] = None,
    use_cache: bool = True,
    fetch: Optional[Callable[[str], Tuple[int, str]]] = None,
    grounding_fn: Optional[Callable[..., Any]] = None,
    search_fn: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    optional_search_fn: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    *,
    mpn: Optional[str] = None,
    barcode: Optional[str] = None,
    category: Optional[str] = None,
    vehicle: Optional[str] = None,
    buy_price: Optional[float] = None,
    judge_fn: Optional[Callable[..., Any]] = None,
    resolver_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    domain_health: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Query Ladder + LLM Hakem + Alış Çapası ile fiyat araştırması (teşhis raporlu).

    domain_health: agent_learning.load_domain_health çıktısı; sayfa deneme sırasını belirler.
    Sonuçtaki `domain_outcomes`, çağıranın record_scan_outcomes ile yazması içindir.
    """
    started = time.monotonic()
    oem = normalize_oem(oem_code)
    mpn_n = normalize_oem(mpn)
    name = (part_name or "").strip()
    brand_c = (brand or "").strip()
    if brand_c.upper() in ("UNKNOWN", "-"):
        brand_c = ""
    ean = re.sub(r"\D", "", barcode or "")
    ean = ean if len(ean) in (8, 12, 13, 14) else ""
    try:
        buy = float(buy_price or 0)
    except (TypeError, ValueError):
        buy = 0.0

    cache_key = f"v2|{oem}|{mpn_n}|{ean if not (oem or mpn_n) else ''}|{brand_c.lower()}|{round(buy, 2)}"
    if use_cache:
        with _cache_lock:
            hit = _cache.get(cache_key)
        if hit and time.monotonic() - hit[0] < CACHE_TTL_SEC:
            res = dict(hit[1])
            res["cached"] = True
            res["domain_outcomes"] = {}  # önbellek yeni deneme değildir
            return res

    tracker = _DomainTracker(fetch, domain_health)
    g_fn = grounding_fn or _default_grounding
    s_fn = search_fn or patient_ddgs_search
    o_fn = optional_search_fn or optional_search
    key = api_key if api_key is not None else (os.getenv("GEMINI_API_KEY") or "")
    warnings: List[str] = []
    ladder_trace: List[Dict[str, Any]] = []
    resolved_from_ean = False

    # Basamak 4: OEM/MPN yok, EAN var → önce çöz
    if not oem and not mpn_n and ean:
        r = (resolver_fn or default_resolver)(ean) or {}
        oem = normalize_oem(r.get("oem_code"))
        mpn_n = normalize_oem(r.get("mpn"))
        brand_c = brand_c or (r.get("brand") or "").strip()
        resolved_from_ean = bool(oem or mpn_n)
        ladder_trace.append({
            "step": 4, "label": "EAN → OEM/MPN çözümü", "query": ean,
            "resolved_oem": oem or None, "resolved_mpn": mpn_n or None, "candidates": 0,
        })

    base = {
        "query": None,
        "oem_code": oem or None,
        "mpn": mpn_n or None,
        "barcode": ean or None,
        "brand": brand_c or None,
        "part_name": name or None,
        "buy_price": buy or None,
        "resolved_from_ean": resolved_from_ean,
        "cached": False,
        "researched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

    can_search_by_name = bool(name and brand_c)
    if not oem and not mpn_n and not ean and not can_search_by_name:
        return {
            **base,
            "status": "NOT_FOUND",
            "match_type": "NOT_FOUND",
            "match_label": MATCH_TYPE_LABELS["NOT_FOUND"],
            "reason_code": REASON_NO_CODES,
            "reason": "OEM ve MPN boş" + (" (EAN barkoddan da çözülemedi)" if ean else ""),
            "count": 0, "min": None, "median": None, "max": None, "sources": [], "source_count": 0,
            "raw_offer_count": 0, "rejected_offer_count": 0, "tiers_used": [], "ladder": ladder_trace,
            "judge_mode": "NONE", "judge_summary": {}, "anchor_rejected": [], "equivalent_reference": None,
            "warnings": ["Ürüne OEM veya üretici kodu ekleyin."],
            "domain_outcomes": {}, "llm_unavailable": False, "rejected_samples": [],
            "duration_seconds": round(time.monotonic() - started, 2),
        }

    ctx = {
        "part_name": name or None, "brand": brand_c or None, "oem_code": oem or None, "mpn": mpn_n or None,
        "barcode": ean or None, "category": category or None, "vehicle": vehicle or None,
    }
    ladder = build_query_ladder(
        oem, mpn_n, brand_c, base_part_type(name, brand_c, category),
        ean=ean, part_name=name, vehicle=vehicle,
    )
    found_step: Optional[int] = None
    tiers_used: List[str] = []
    seen: set = set()
    all_cands: List[Dict[str, Any]] = []
    exact_kept: List[Dict[str, Any]] = []
    equiv_kept: List[Dict[str, Any]] = []
    anchor_rejected: List[Dict[str, Any]] = []
    judge_modes: set = set()
    noise: List[Dict[str, Any]] = []
    llm_unavailable = False

    def _filter(rows: List[Dict[str, Any]], by_name: bool) -> List[Dict[str, Any]]:
        """Alakasız ilan/adresleri ayırır; fiyatı olanlar kanıt örneği olarak saklanır."""
        kept = []
        for row in rows:
            why = noise_reason(ctx, row, by_name)
            if why is None:
                kept.append(row)
            elif row.get("price"):
                noise.append({**row, "label": MISMATCH, "judge_reason": why})
        return kept

    def _tier(t: str) -> None:
        if t not in tiers_used:
            tiers_used.append(t)

    for step in ladder:
        cands: List[Dict[str, Any]] = []
        by_name = step["code"] is None
        noise_before = len(noise)
        _tier("GEMINI_GROUNDING")
        g_offers, grounded = _grounding_offers(key, step["query"], ctx, g_fn)
        g_offers = _filter(g_offers, by_name)
        cands += g_offers
        for o in g_offers:
            tracker.mark(o.get("url"), OUTCOME_LISTED)
        # Katman 2: grounding'in gösterdiği ürün sayfalarında JSON-LD doğrulaması (robots izinliyse)
        verified = _verify_pages([o.get("url") for o in g_offers], tracker, "VERIFIED_JSONLD")
        if verified:
            _tier("SITE_JSONLD")
            cands += verified
        if site_templates():
            _tier("SITES")
            s_offers, s_warn = _site_search_offers(step["query"], tracker)
            cands += s_offers
            warnings += s_warn
        if len(cands) < 2:
            _tier("DDGS")
            try:
                rows = s_fn(f"{step['query']} fiyat") or []
            except Exception:
                rows = []
            cands += _verify_pages([r.get("url") for r in _filter(rows, by_name)], tracker, "DDGS_JSONLD", limit=4)
        if len(cands) < 2 and (os.getenv("SEARXNG_URL") or os.getenv("SERPER_API_KEY")):
            _tier("SEARX_SERPER")
            try:
                rows = o_fn(f"{step['query']} fiyat") or []
            except Exception:
                rows = []
            cands += _verify_pages([r.get("url") for r in _filter(rows, by_name)], tracker, "OPTIONAL_JSONLD", limit=4)

        cands = _limit_uncoded(ctx, _filter(_dedupe(cands, seen), by_name))
        if cands:
            judge_modes.add(judge_candidates(ctx, cands, judge_fn=judge_fn, api_key=key))
        if key and llm_circuit_open():
            llm_unavailable = True
        all_cands += cands
        step_exact = [c for c in cands if c.get("label") == EXACT_MATCH]
        step_equiv = [c for c in cands if c.get("label") == EQUIVALENT_OEM]
        k_exact, r_exact = apply_buy_price_anchor(step_exact, buy)
        k_equiv, r_equiv = apply_buy_price_anchor(step_equiv, buy)
        exact_kept += k_exact
        equiv_kept += k_equiv
        anchor_rejected += r_exact + r_equiv
        ladder_trace.append({
            "step": step["step"], "label": step["label"], "query": step["query"],
            "grounded": grounded, "candidates": len(cands), "exact": len(k_exact), "equivalent": len(k_equiv),
            "anchor_rejected": len(r_exact) + len(r_equiv), "noise_filtered": len(noise) - noise_before,
        })
        if base["query"] is None:
            base["query"] = step["query"]
        if exact_kept:
            base["query"] = step["query"]
            found_step = step["step"]
            break
        if k_equiv and found_step is None:
            found_step = step["step"]

    domain_outcomes = tracker.outcomes()
    blocked = sorted(d for d, o in domain_outcomes.items() if o == OUTCOME_BLOCKED)
    judge_summary = {lbl: sum(1 for c in all_cands if c.get("label") == lbl) for lbl in JUDGE_LABELS}
    equiv_summary = summarize(equiv_kept) if equiv_kept else None
    if exact_kept:
        match_type, summary, reason_code, reason = "EXACT", summarize(exact_kept), None, None
    elif equiv_kept:
        match_type, summary, reason_code, reason = "EQUIVALENT", equiv_summary, None, None
        warnings.append("Birebir ilan yok; aynı OEM'li muadil marka fiyatları referans gösterildi.")
    else:
        match_type, summary = "NOT_FOUND", summarize([])
        if not all_cands and blocked and len(blocked) == len(domain_outcomes):
            reason_code, reason = REASON_BOT_BLOCK, f"Denenen siteler erişimi engelledi: {', '.join(blocked[:5])}"
        elif not all_cands and noise:
            reason_code = REASON_JUDGE_REJECTED_ALL
            reason = f"{len(noise)} ilan bulundu ama tamamı farklı parça tipi veya sektör dışı site"
        elif not all_cands and llm_unavailable:
            reason_code = REASON_LLM_UNAVAILABLE
            reason = "Yapay zekâ servisi geçici olarak yanıt vermiyor (503/504); yedek aramada ilan bulunamadı"
        elif not all_cands:
            reason_code, reason = REASON_NO_LISTINGS, "Güncel TL ilan bulunamadı"
        elif anchor_rejected:
            reason_code = REASON_ANCHOR_REJECTED
            reason = f"Alış fiyatı çapası dışına düştü ({len(anchor_rejected)} ilan, izinli {ANCHOR_LOW}x–{ANCHOR_HIGH}x)"
        else:
            reason_code = REASON_JUDGE_REJECTED_ALL
            reason = f"{len(all_cands)} ilan bulundu ama tamamı yanlış araç/set olduğu için Hakem eledi"
        if not oem and not mpn_n and reason_code == REASON_NO_LISTINGS:
            reason_code = REASON_NO_CODES
            reason = "OEM ve MPN boş" + (" (EAN barkoddan da çözülemedi)" if ean else "")

    accepted = summary["count"] if summary else 0
    judge_mode_final = "LLM" if "LLM" in judge_modes else ("HEURISTIC" if judge_modes - {"NONE"} else "NONE")
    result = {
        **base,
        "status": "FOUND" if accepted else "NOT_FOUND",
        "match_type": match_type,
        "match_label": MATCH_TYPE_LABELS[match_type],
        "reason_code": reason_code,
        "reason": reason,
        **summary,
        "raw_offer_count": len(all_cands),
        "rejected_offer_count": len(all_cands) - accepted,
        "tiers_used": tiers_used,
        "ladder": ladder_trace,
        "judge_mode": judge_mode_final,
        "llm_unavailable": llm_unavailable,
        "found_step": found_step if accepted else None,
        "confidence_score": compute_confidence(match_type, accepted, judge_mode_final, found_step) if accepted else 0,
        "judge_summary": judge_summary,
        "anchor_rejected": [
            {"source_name": o.get("source_name"), "price": o.get("price"), "url": o.get("url"), "reason": o.get("anchor_reason")}
            for o in anchor_rejected[:10]
        ],
        "rejected_samples": [
            {"title": c.get("title"), "price": c.get("price"), "label": c.get("label"), "reason": c.get("judge_reason"), "source_name": c.get("source_name")}
            for c in all_cands + noise if c.get("label") in (BUNDLE_OR_SET, MISMATCH)
        ][:8],
        "equivalent_reference": equiv_summary if match_type == "EXACT" else None,
        "warnings": warnings[:10],
        "domain_outcomes": domain_outcomes,
        "duration_seconds": round(time.monotonic() - started, 2),
    }
    if accepted and not llm_unavailable:  # yapay zekâsız sonuç 48 saat kalıcı olmasın
        with _cache_lock:
            _cache[cache_key] = (time.monotonic(), result)
    return result


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def reset_runtime_state() -> None:
    """Testler için: önbellek + devre kesici sıfırlama."""
    clear_cache()
    llm_breaker.reset()
    site_breaker.reset()
