"""
On-Par ERP - Ortak Web Kanıt Katmanı (OEM çözümleyici + fiyat ajanı)

Ek aylık ücretli abonelik gerektirmez:
- `curl_cffi` (gerçek Chrome TLS parmak izi) ile doğrudan site istekleri; yoksa httpx'e düşer.
- Site bazlı devre kesici (circuit breaker): art arda hata/engel alan site bir süre atlanır.
- `ddgs` (DuckDuckGo) ücretsiz web araması.
- Mevcut GEMINI_API_KEY ile resmi Google Search Grounding (`google_search` aracı).
- Opsiyonel: SEARXNG_URL (kendi sunucunuz) veya SERPER_API_KEY varsa otomatik devreye girer.

Tüm dış çağrılar hata yutar ve boş sonuç döner; uygulama asla bu katman yüzünden çökmez.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("onpar_web_evidence")

try:  # Gerçekçi TLS parmak izi (JA3) - Cloudflare/anti-bot engellerini azaltır
    from curl_cffi import requests as _cffi_requests  # type: ignore
except Exception:  # pragma: no cover - opsiyonel bağımlılık
    _cffi_requests = None

try:
    from ddgs import DDGS  # type: ignore
except Exception:  # pragma: no cover
    try:
        from duckduckgo_search import DDGS  # type: ignore
    except Exception:
        DDGS = None

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
]

ANTIBOT_MARKERS = (
    "captcha",
    "cf-challenge",
    "just a moment",
    "attention required",
    "unusual traffic",
    "olağandışı trafik",
    "access denied",
)


# ---------------------------------------------------------------------------
# Devre kesici
# ---------------------------------------------------------------------------
class CircuitBreaker:
    """Site bazlı devre kesici: `threshold` ardışık hatadan sonra `cooldown_sec` boyunca açık kalır."""

    def __init__(self, threshold: int = 3, cooldown_sec: float = 1800.0):
        self.threshold = threshold
        self.cooldown_sec = cooldown_sec
        self._lock = threading.Lock()
        self._fail: Dict[str, int] = {}
        self._open_until: Dict[str, float] = {}

    def allow(self, key: str) -> bool:
        with self._lock:
            until = self._open_until.get(key, 0.0)
            if until and time.monotonic() < until:
                return False
            if until:
                # yarı-açık: bir deneme hakkı ver
                self._open_until.pop(key, None)
                self._fail[key] = self.threshold - 1
            return True

    def success(self, key: str) -> None:
        with self._lock:
            self._fail[key] = 0
            self._open_until.pop(key, None)

    def failure(self, key: str) -> None:
        with self._lock:
            n = self._fail.get(key, 0) + 1
            self._fail[key] = n
            if n >= self.threshold:
                self._open_until[key] = time.monotonic() + self.cooldown_sec
                logger.warning(f"[CIRCUIT] '{key}' için devre açıldı ({n} ardışık hata).")

    def state(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            return {
                k: {"failures": self._fail.get(k, 0), "open": bool(v and now < v)}
                for k, v in {**{k: 0.0 for k in self._fail}, **self._open_until}.items()
            }


site_breaker = CircuitBreaker()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def looks_blocked(status: int, text: str) -> bool:
    if status in (401, 403, 429, 503):
        return True
    low = (text or "")[:20000].lower()
    return any(m in low for m in ANTIBOT_MARKERS)


def http_get(url: str, timeout: float = 12.0) -> Tuple[int, str]:
    """Gerçekçi tarayıcı parmak iziyle GET. Hata olursa (0, '') döner."""
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.6,en;q=0.5",
    }
    try:
        if _cffi_requests is not None:
            r = _cffi_requests.get(url, impersonate="chrome", timeout=timeout, headers=headers, allow_redirects=True)
            return int(r.status_code), r.text or ""
        import httpx

        headers["User-Agent"] = random.choice(_USER_AGENTS)
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as c:
            r = c.get(url)
            return int(r.status_code), r.text or ""
    except Exception as exc:
        logger.info(f"[HTTP] {url} isteği başarısız: {type(exc).__name__}: {exc}")
        return 0, ""


def polite_delay(min_sec: float = 0.4, max_sec: float = 1.4) -> None:
    if os.getenv("WEB_EVIDENCE_NO_DELAY") == "1":
        return
    time.sleep(random.uniform(min_sec, max_sec))


# ---------------------------------------------------------------------------
# JSON-LD ürün/fiyat ayrıştırma
# ---------------------------------------------------------------------------
def _to_float_price(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
    else:
        txt = str(val).strip().replace("TL", "").replace("₺", "").strip()
        if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d{1,2})?", txt):
            txt = txt.replace(".", "").replace(",", ".")
        elif "," in txt and "." not in txt:
            txt = txt.replace(",", ".")
        try:
            f = float(re.sub(r"[^0-9.]", "", txt))
        except ValueError:
            return None
    return round(f, 2) if 5.0 <= f <= 2_000_000.0 else None


def _iter_jsonld_nodes(data: Any):
    if isinstance(data, list):
        for x in data:
            yield from _iter_jsonld_nodes(x)
    elif isinstance(data, dict):
        yield data
        for key in ("@graph", "itemListElement", "item", "mainEntity"):
            if key in data:
                yield from _iter_jsonld_nodes(data[key])


def extract_jsonld_products(html: str, base_url: Optional[str] = None) -> List[Dict[str, Any]]:
    """`application/ld+json` içindeki Product/Offer düğümlerinden ad, marka, MPN/SKU ve TL fiyat çıkarır."""
    out: List[Dict[str, Any]] = []
    if not html:
        return out
    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I
    ):
        raw = m.group(1).strip()
        try:
            data = json.loads(raw)
        except Exception:
            try:
                data = json.loads(re.sub(r",\s*([}\]])", r"\1", raw))
            except Exception:
                continue
        for node in _iter_jsonld_nodes(data):
            typ = node.get("@type")
            types = typ if isinstance(typ, list) else [typ]
            if "Product" not in types:
                continue
            offers = node.get("offers") or {}
            offer_list = offers if isinstance(offers, list) else [offers]
            brand = node.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            for off in offer_list:
                if not isinstance(off, dict):
                    continue
                cur = (off.get("priceCurrency") or "TRY").upper()
                price = _to_float_price(off.get("price") or off.get("lowPrice"))
                if price is None or cur not in ("TRY", "TL"):
                    continue
                out.append({
                    "title": str(node.get("name") or "").strip(),
                    "brand": str(brand or "").strip() or None,
                    "mpn": str(node.get("mpn") or "").strip() or None,
                    "sku": str(node.get("sku") or "").strip() or None,
                    "gtin": str(node.get("gtin13") or node.get("gtin") or "").strip() or None,
                    "price": price,
                    "url": off.get("url") or node.get("url") or base_url,
                })
    return out


# ---------------------------------------------------------------------------
# Arama motorları
# ---------------------------------------------------------------------------
def ddgs_search(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """DuckDuckGo (ddgs) ücretsiz metin araması."""
    if DDGS is None or os.getenv("WEB_EVIDENCE_OFFLINE") == "1":
        return []
    try:
        with DDGS() as d:
            rows = list(d.text(query, region="tr-tr", max_results=max_results) or [])
        return [
            {
                "title": (r.get("title") or "").strip(),
                "url": (r.get("href") or r.get("url") or "").strip(),
                "snippet": (r.get("body") or r.get("snippet") or "").strip(),
                "engine": "ddgs",
            }
            for r in rows
            if (r.get("href") or r.get("url"))
        ]
    except Exception as exc:
        logger.info(f"[DDGS] '{query}' araması başarısız: {exc}")
        return []


def optional_search(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """Katman 3: SEARXNG_URL veya SERPER_API_KEY tanımlıysa kullanılır; değilse sessizce boş döner."""
    if os.getenv("WEB_EVIDENCE_OFFLINE") == "1":
        return []
    results: List[Dict[str, str]] = []
    searx = (os.getenv("SEARXNG_URL") or "").strip().rstrip("/")
    if searx:
        try:
            import httpx

            r = httpx.get(f"{searx}/search", params={"q": query, "format": "json", "language": "tr-TR"}, timeout=12)
            for row in (r.json().get("results") or [])[:max_results]:
                results.append({
                    "title": row.get("title") or "",
                    "url": row.get("url") or "",
                    "snippet": row.get("content") or "",
                    "engine": "searxng",
                })
        except Exception as exc:
            logger.info(f"[SEARXNG] arama başarısız: {exc}")
    serper = (os.getenv("SERPER_API_KEY") or "").strip()
    if serper and not results:
        try:
            import httpx

            r = httpx.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": serper, "Content-Type": "application/json"},
                json={"q": query, "gl": "tr", "hl": "tr", "num": max_results},
                timeout=12,
            )
            data = r.json()
            for row in (data.get("shopping") or []) + (data.get("organic") or []):
                results.append({
                    "title": row.get("title") or "",
                    "url": row.get("link") or "",
                    "snippet": row.get("snippet") or row.get("price") or "",
                    "engine": "serper",
                })
        except Exception as exc:
            logger.info(f"[SERPER] arama başarısız: {exc}")
    return results[:max_results]


def _extract_json_block(text: str) -> Optional[Any]:
    if not text:
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?", "", cleaned).strip()
    cleaned = re.sub(r"```$", "", cleaned).strip()
    for candidate in (cleaned,):
        try:
            return json.loads(candidate)
        except Exception:
            pass
    m = re.search(r"(\{.*\}|\[.*\])", cleaned, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            return None
    return None


def gemini_grounded_json(
    api_key: Optional[str],
    prompt: str,
    context_tag: str = "GROUNDING",
    timeout_ms: int = 30000,
) -> Tuple[Optional[Any], List[Dict[str, str]], Optional[str]]:
    """Gemini + resmi Google Search Grounding ile JSON yanıt üretir.

    Dönüş: (parsed_json | None, kaynaklar [{title,url}], kullanılan_model)
    Kaynaklar `grounding_metadata.grounding_chunks` içinden okunur (gerçek web kanıtı).
    """
    key = (api_key or "").strip()
    if not key or os.getenv("WEB_EVIDENCE_OFFLINE") == "1":
        return None, [], None
    try:
        from google.genai import types as genai_types

        from services.llm_extractor import build_gemini_model_chain, create_configured_gemini_client

        client = create_configured_gemini_client(api_key=key, timeout_ms=timeout_ms)
        tool = genai_types.Tool(google_search=genai_types.GoogleSearch())
        config = genai_types.GenerateContentConfig(tools=[tool], temperature=0.1)
    except Exception as exc:
        logger.warning(f"[{context_tag}] Gemini istemcisi kurulamadı: {exc}")
        return None, [], None

    for model_name in build_gemini_model_chain()[:4]:
        try:
            resp = client.models.generate_content(model=model_name, contents=prompt, config=config)
            text = (getattr(resp, "text", None) or "").strip()
            sources: List[Dict[str, str]] = []
            try:
                cand = (resp.candidates or [None])[0]
                gm = getattr(cand, "grounding_metadata", None)
                for ch in (getattr(gm, "grounding_chunks", None) or []):
                    web = getattr(ch, "web", None)
                    if web is not None and getattr(web, "uri", None):
                        sources.append({"title": getattr(web, "title", "") or "", "url": web.uri})
            except Exception:
                pass
            parsed = _extract_json_block(text)
            if parsed is not None:
                return parsed, sources, model_name
        except Exception as exc:
            logger.info(f"[{context_tag}] Grounding modeli '{model_name}' başarısız: {type(exc).__name__}: {exc}")
            continue
    return None, [], None


def canonical_code(val: Optional[str]) -> str:
    """OEM/MPN kodunu karşılaştırma için sadeleştirir: boşluk, tire, nokta, eğik çizgi yok, büyük harf."""
    return re.sub(r"[^A-Z0-9]", "", (val or "").upper())
