"""
On-Par ERP - Google Engelini Aşan 3 Katmanlı Fiyat Araştırma Ajanı

Katman 1: Doğrudan Türkiye oto yedek parça siteleri (curl_cffi TLS parmak izi, rastgele gecikme,
          site bazlı devre kesici) -> JSON-LD Product/Offer + HTML fiyat kartları.
Katman 2: (Katman 1'den < 2 geçerli fiyat) Gemini Google Search Grounding ile güncel TL fiyatları
          ve kaynak URL'leri; ikincil yedek ddgs -> ürün sayfalarından JSON-LD fiyat.
Katman 3: SEARXNG_URL / SERPER_API_KEY tanımlıysa otomatik; yoksa sessizce atlanır.

Akıllı filtre: başlıkta OEM veya marka+parça adı eşleşmesi zorunlu; IQR + medyan bandı ile
sahte/koli uç fiyatlar elenir. Sonuç: Min / Medyan / Max + kaynak listesi. 12 saatlik OEM önbelleği.
"""

from __future__ import annotations

import json
import logging
import os
import re
import statistics
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

from services.web_evidence import (
    canonical_code,
    ddgs_search,
    extract_jsonld_products,
    gemini_grounded_json,
    http_get,
    looks_blocked,
    optional_search,
    polite_delay,
    site_breaker,
)

logger = logging.getLogger("onpar_market_price_agent")

CACHE_TTL_SEC = 12 * 3600
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()

DEFAULT_SITE_TEMPLATES: List[Dict[str, str]] = [
    {"name": "onlineyedekparca.com", "search_url": "https://www.onlineyedekparca.com/arama?q={q}"},
    {"name": "aloparca.com", "search_url": "https://www.aloparca.com/arama?q={q}"},
    {"name": "otoyedekmarket.com", "search_url": "https://www.otoyedekmarket.com/ara?q={q}"},
    {"name": "parcafilosu.com", "search_url": "https://www.parcafilosu.com/arama?q={q}"},
    {"name": "yedekparcabudur.com", "search_url": "https://www.yedekparcabudur.com/arama?q={q}"},
]

PRICE_RE = re.compile(
    r"(?:₺\s*)?(\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:,\d{1,2})?)\s*(?:TL|₺|TRY)\b|₺\s*(\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:,\d{1,2})?)",
    re.I,
)

_STOPWORDS = {"ve", "ile", "için", "on", "ön", "arka", "sağ", "sol", "set", "takım", "orijinal", "orjinal", "adet"}


def site_templates() -> List[Dict[str, str]]:
    raw = (os.getenv("PRICE_SITE_TEMPLATES") or "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list) and data:
                return [d for d in data if isinstance(d, dict) and d.get("search_url")]
        except Exception:
            logger.warning("PRICE_SITE_TEMPLATES JSON okunamadı; varsayılan siteler kullanılıyor.")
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
    low = (title or "").lower()
    b = (brand or "").strip().lower()
    if b and b not in ("unknown", "-") and b in low and part_name:
        words = [w for w in re.findall(r"[a-zçğıöşü0-9]{3,}", part_name.lower()) if w not in _STOPWORDS]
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
    # Kaynak başına tekil (aynı site+fiyat tekrarı sayılmaz)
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
            }
            for o in rows
        ],
    }


def _tier1_site(site: Dict[str, str], query: str, fetch: Callable[[str], Tuple[int, str]]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    name = site.get("name") or urllib.parse.urlparse(site["search_url"]).netloc
    if not site_breaker.allow(name):
        return [], f"{name}: devre açık (geçici olarak atlandı)"
    polite_delay(0.2, 1.0)
    url = site["search_url"].replace("{q}", urllib.parse.quote_plus(query)).replace("{query}", urllib.parse.quote_plus(query))
    status, html = fetch(url)
    if status != 200 or looks_blocked(status, html):
        site_breaker.failure(name)
        return [], f"{name}: HTTP {status}{' (engel)' if looks_blocked(status, html) else ''}"
    site_breaker.success(name)
    offers = [dict(o, source_name=name, tier="SITE_JSONLD") for o in extract_jsonld_products(html, url)]
    offers += [dict(o, source_name=name, tier="SITE_HTML") for o in extract_html_offers(html, url)]
    return offers, None


def _offers_from_pages(rows: List[Dict[str, str]], fetch, tier: str, limit: int = 4) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in rows[:limit]:
        url = r.get("url") or ""
        host = urllib.parse.urlparse(url).netloc.replace("www.", "")
        if not url or not host:
            continue
        snip_price = parse_price(r.get("snippet") or "")
        if snip_price:
            out.append({"title": r.get("title") or "", "price": snip_price, "url": url, "source_name": host, "tier": tier + "_SNIPPET"})
        if not site_breaker.allow(host):
            continue
        status, html = fetch(url)
        if status != 200 or looks_blocked(status, html):
            site_breaker.failure(host)
            continue
        site_breaker.success(host)
        for p in extract_jsonld_products(html, url):
            out.append(dict(p, source_name=host, tier=tier + "_JSONLD", title=p.get("title") or r.get("title") or ""))
    return out


def _grounding_offers(api_key: Optional[str], oem: str, brand: Optional[str], part_name: Optional[str], grounding_fn) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    prompt = f"""
Türkiye'deki oto yedek parça satıcılarında şu parçanın GÜNCEL TL satış fiyatlarını Google'da ara:
OEM/Kod: "{oem}" | Marka: "{brand or '-'}" | Parça: "{part_name or '-'}".
Yalnız gerçekten gördüğün ilanları yaz, uydurma. Koli/takım fiyatlarını dahil etme.
SADECE JSON dizi döndür: [{{"source_name": "site adı", "url": "ilan linki", "price": 0.0, "title": "ilan başlığı"}}]
""".strip()
    data, sources, _model = grounding_fn(api_key, prompt, "PRICE_GROUNDING")
    offers: List[Dict[str, Any]] = []
    if isinstance(data, dict):
        data = data.get("offers") or data.get("results") or []
    if isinstance(data, list):
        for row in data:
            if not isinstance(row, dict):
                continue
            try:
                price = float(str(row.get("price")).replace(",", "."))
            except Exception:
                price = parse_price(str(row.get("price") or ""))
            if not price or price < 5:
                continue
            offers.append({
                "title": str(row.get("title") or ""),
                "price": round(price, 2),
                "url": row.get("url"),
                "source_name": str(row.get("source_name") or urllib.parse.urlparse(str(row.get("url") or "")).netloc or "Google"),
                "tier": "GEMINI_GROUNDING",
            })
    # Grounding kaynağı yoksa (kanıtsız LLM listesi) güvenilmez sayılır
    if not sources:
        offers = []
    return offers, sources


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
) -> Dict[str, Any]:
    """3 katmanlı fiyat araştırması. Dönüş: Min/Medyan/Max, kaynaklar, katman ve uyarılar."""
    started = time.monotonic()
    oem = (oem_code or "").strip()
    if oem.upper() in ("UNKNOWN", "NONE", "-"):
        oem = ""
    name = (part_name or "").strip()
    brand_c = (brand or "").strip()
    if not oem and not name:
        return {"status": "NO_QUERY", "count": 0, "sources": [], "tiers_used": [], "warnings": ["OEM kodu veya parça adı gerekli."]}
    cache_key = f"{canonical_code(oem)}|{brand_c.lower()}|{'' if oem else name.lower()}"
    if use_cache:
        with _cache_lock:
            hit = _cache.get(cache_key)
        if hit and time.monotonic() - hit[0] < CACHE_TTL_SEC:
            res = dict(hit[1])
            res["cached"] = True
            return res

    fetch = fetch or http_get
    g_fn = grounding_fn or gemini_grounded_json
    s_fn = search_fn or ddgs_search
    o_fn = optional_search_fn or optional_search
    key = api_key if api_key is not None else (os.getenv("GEMINI_API_KEY") or "")
    query = " ".join(x for x in [oem, brand_c] if x) or f"{name} {brand_c}".strip()
    warnings: List[str] = []
    tiers_used: List[str] = []
    all_offers: List[Dict[str, Any]] = []

    def _valid(offers):
        return [o for o in offers if title_matches(o.get("title") or "", oem, brand_c, name)]

    # Katman 1
    tiers_used.append("SITES")
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(_tier1_site, site, query, fetch) for site in site_templates()]
        for f in futures:
            try:
                offers, warn = f.result(timeout=45)
            except Exception as exc:
                offers, warn = [], f"site hatası: {exc}"
            all_offers.extend(offers)
            if warn:
                warnings.append(warn)
    valid = _valid(all_offers)

    # Katman 2
    if len(filter_outliers([o["price"] for o in valid])) < 2:
        tiers_used.append("GEMINI_GROUNDING")
        g_offers, g_sources = _grounding_offers(key, oem or name, brand_c, name, g_fn)
        all_offers.extend(g_offers)
        valid = _valid(all_offers) + [
            o for o in g_offers if o not in _valid(g_offers) and canonical_code(oem) and g_sources
        ]
        if len(filter_outliers([o["price"] for o in valid])) < 2:
            tiers_used.append("DDGS")
            rows = s_fn(f'"{oem}" {brand_c} fiyat' if oem else f"{name} {brand_c} fiyat")
            all_offers.extend(_offers_from_pages(rows, fetch, "DDGS"))
            valid = _valid(all_offers)

    # Katman 3 (opsiyonel)
    if len(filter_outliers([o["price"] for o in valid])) < 2 and (os.getenv("SEARXNG_URL") or os.getenv("SERPER_API_KEY")):
        tiers_used.append("SEARX_SERPER")
        rows = o_fn(f"{query} fiyat")
        all_offers.extend(_offers_from_pages(rows, fetch, "OPTIONAL"))
        valid = _valid(all_offers)

    summary = summarize(valid)
    result = {
        "status": "FOUND" if summary["count"] else "NOT_FOUND",
        "query": query,
        "oem_code": oem or None,
        "brand": brand_c or None,
        "part_name": name or None,
        **summary,
        "raw_offer_count": len(all_offers),
        "rejected_offer_count": len(all_offers) - len(valid),
        "tiers_used": tiers_used,
        "warnings": warnings[:10],
        "duration_seconds": round(time.monotonic() - started, 2),
        "cached": False,
        "researched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if summary["count"]:
        with _cache_lock:
            _cache[cache_key] = (time.monotonic(), result)
    return result


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
