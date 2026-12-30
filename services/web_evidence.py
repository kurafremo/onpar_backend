"""
On-Par ERP - Ortak Web Kanıt Katmanı (OEM çözümleyici + fiyat ajanı)

Yasal/etik uyum (Sıfır Bypass):
- Yalnız standart `httpx`; TLS/tarayıcı taklidi YOK. Dürüst User-Agent: `OnParPriceMonitor/1.0 (+https://torosoto.com)`.
- Her doğrudan sayfa isteğinden önce `/robots.txt` (24 saat önbellek) kontrolü; izin yoksa istek atılmaz.
- 403/429/CAPTCHA/giriş duvarı dönen kaynak AŞILMAZ: 24 saatlik devre kesici açılır.
- Aynı siteye istekler arası 3–5 sn (robots `Crawl-delay` daha büyükse o) bekleme.
- Kişisel veri (satıcı ad/telefon/e-posta) toplanmaz: başlıklar `scrub_pii` ile temizlenir, kaynak adı yalnız alan adıdır.
- Arama: resmi Gemini Google Search Grounding (`google_search`); ek olarak `ddgs` (PRICE_AGENT_DDGS=0 ile kapatılır).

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
import urllib.parse
import urllib.robotparser
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("onpar_web_evidence")

try:
    from ddgs import DDGS  # type: ignore
except Exception:  # pragma: no cover
    try:
        from duckduckgo_search import DDGS  # type: ignore
    except Exception:
        DDGS = None

HONEST_USER_AGENT = os.getenv("PRICE_AGENT_USER_AGENT") or "OnParPriceMonitor/1.0 (+https://torosoto.com)"
ROBOTS_TTL_SEC = 24 * 3600
BLOCK_COOLDOWN_SEC = 24 * 3600
MIN_HOST_INTERVAL_SEC = 3.0
MAX_HOST_INTERVAL_SEC = 5.0

LOGIN_WALL_PATH_RE = re.compile(r"/(login|signin|sign-in|giris|giris-yap|uye-girisi|oturum-ac|hesabim/giris)\b", re.I)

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

    def trip(self, key: str, cooldown_sec: Optional[float] = None) -> None:
        """Engel (403/429/CAPTCHA/giriş duvarı) görüldüğünde devreyi ANINDA açar; aşma denemesi yapılmaz."""
        with self._lock:
            self._fail[key] = max(self._fail.get(key, 0), self.threshold)
            self._open_until[key] = time.monotonic() + (cooldown_sec or self.cooldown_sec)
        logger.warning(f"[CIRCUIT] '{key}' engel döndürdü; {int((cooldown_sec or self.cooldown_sec) / 3600)} saat atlanacak.")

    def reset(self) -> None:
        with self._lock:
            self._fail.clear()
            self._open_until.clear()

    def state(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            return {
                k: {"failures": self._fail.get(k, 0), "open": bool(v and now < v)}
                for k, v in {**{k: 0.0 for k in self._fail}, **self._open_until}.items()
            }


site_breaker = CircuitBreaker(threshold=3, cooldown_sec=BLOCK_COOLDOWN_SEC)


# ---------------------------------------------------------------------------
# robots.txt (24 saat önbellek)
# ---------------------------------------------------------------------------
def _fetch_robots_txt(url: str) -> Tuple[int, str]:
    try:
        import httpx

        with httpx.Client(timeout=8.0, follow_redirects=True, headers={"User-Agent": HONEST_USER_AGENT}) as c:
            r = c.get(url)
            return int(r.status_code), r.text or ""
    except Exception as exc:
        logger.info(f"[ROBOTS] {url} okunamadı: {type(exc).__name__}")
        return 0, ""


class RobotsCache:
    """Origin bazlı robots.txt önbelleği.

    200 → kurallar uygulanır; 404/410 → robots yok, izinli (RFC 9309);
    401/403/429/5xx/ağ hatası → temkinli: TÜM site yasak sayılır.
    """

    def __init__(self, fetcher: Optional[Callable[[str], Tuple[int, str]]] = None, ttl_sec: float = ROBOTS_TTL_SEC):
        self._fetcher = fetcher or _fetch_robots_txt
        self.ttl_sec = ttl_sec
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, str, Optional[urllib.robotparser.RobotFileParser]]] = {}

    def _entry(self, origin: str):
        with self._lock:
            hit = self._cache.get(origin)
        if hit and time.monotonic() - hit[0] < self.ttl_sec:
            return hit
        status, text = self._fetcher(origin + "/robots.txt")
        parser = None
        if status == 200:
            mode = "rules"
            parser = urllib.robotparser.RobotFileParser()
            parser.parse((text or "").splitlines())
        elif status in (404, 410):
            mode = "allow_all"
        else:
            mode = "deny_all"
        entry = (time.monotonic(), mode, parser)
        with self._lock:
            self._cache[origin] = entry
        return entry

    def allowed(self, url: str, user_agent: str = HONEST_USER_AGENT) -> bool:
        p = urllib.parse.urlparse(url or "")
        if p.scheme not in ("http", "https") or not p.netloc:
            return False
        _, mode, parser = self._entry(f"{p.scheme}://{p.netloc}")
        if mode == "allow_all":
            return True
        if mode == "deny_all" or parser is None:
            return False
        return parser.can_fetch(user_agent, url)

    def crawl_delay(self, url: str, user_agent: str = HONEST_USER_AGENT) -> Optional[float]:
        p = urllib.parse.urlparse(url or "")
        if not p.netloc:
            return None
        _, mode, parser = self._entry(f"{p.scheme}://{p.netloc}")
        if parser is None:
            return None
        try:
            d = parser.crawl_delay(user_agent)
            return float(d) if d else None
        except Exception:
            return None

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


robots_cache = RobotsCache()


class HostRateLimiter:
    """Aynı siteye ardışık istekler arasında en az 3–5 sn (veya robots Crawl-delay) bekletir."""

    def __init__(self, sleep_fn: Callable[[float], None] = time.sleep):
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self._last: Dict[str, float] = {}

    def wait(self, host: str, crawl_delay: Optional[float] = None) -> float:
        if os.getenv("WEB_EVIDENCE_NO_DELAY") == "1":
            return 0.0
        interval = max(random.uniform(MIN_HOST_INTERVAL_SEC, MAX_HOST_INTERVAL_SEC), float(crawl_delay or 0))
        with self._lock:
            now = time.monotonic()
            last = self._last.get(host)
            wait_s = max(0.0, (last + interval - now)) if last is not None else 0.0
            self._last[host] = now + wait_s
        if wait_s > 0:
            self._sleep(wait_s)
        return wait_s


rate_limiter = HostRateLimiter()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def looks_blocked(status: int, text: str) -> bool:
    if status in (401, 403, 429):
        return True
    low = (text or "")[:20000].lower()
    return any(m in low for m in ANTIBOT_MARKERS)


def looks_login_wall(status: int, final_url: Optional[str]) -> bool:
    if status == 401:
        return True
    path = urllib.parse.urlparse(final_url or "").path
    return bool(LOGIN_WALL_PATH_RE.search(path or ""))


def host_of(url: Optional[str]) -> str:
    return urllib.parse.urlparse(url or "").netloc.lower().replace("www.", "")


def compliant_fetch(
    url: str,
    timeout: float = 12.0,
    robots: Optional[RobotsCache] = None,
    client: Optional[Any] = None,
    limiter: Optional[HostRateLimiter] = None,
    breaker: Optional[CircuitBreaker] = None,
) -> Dict[str, Any]:
    """Yasal uyumlu GET. Dönüş: {status, text, refused: None | 'ROBOTS' | 'CIRCUIT_OPEN' | 'BLOCKED' | 'LOGIN_WALL' | 'ERROR' | 'OFFLINE'}."""
    if os.getenv("WEB_EVIDENCE_OFFLINE") == "1" and client is None:
        return {"status": 0, "text": "", "refused": "OFFLINE"}
    robots = robots or robots_cache
    limiter = limiter or rate_limiter
    breaker = breaker or site_breaker
    host = host_of(url)
    if not host:
        return {"status": 0, "text": "", "refused": "ERROR"}
    if not breaker.allow(host):
        return {"status": 0, "text": "", "refused": "CIRCUIT_OPEN"}
    if not robots.allowed(url):
        logger.info(f"[ROBOTS] {url} robots.txt tarafından izin verilmiyor; istek atılmadı.")
        return {"status": 0, "text": "", "refused": "ROBOTS"}
    limiter.wait(host, robots.crawl_delay(url))
    headers = {
        "User-Agent": HONEST_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/ld+json;q=0.9,*/*;q=0.8",
        "Accept-Language": "tr-TR,tr;q=0.9",
    }
    try:
        import httpx

        own = client is None
        c = client or httpx.Client(timeout=timeout, follow_redirects=True)
        try:
            r = c.get(url, headers=headers)
        finally:
            if own:
                c.close()
        status, text, final_url = int(r.status_code), r.text or "", str(r.url)
    except Exception as exc:
        logger.info(f"[HTTP] {url} isteği başarısız: {type(exc).__name__}: {exc}")
        breaker.failure(host)
        return {"status": 0, "text": "", "refused": "ERROR"}
    if looks_login_wall(status, final_url):
        breaker.trip(host)
        return {"status": status, "text": "", "refused": "LOGIN_WALL"}
    if looks_blocked(status, text):
        breaker.trip(host)
        return {"status": status, "text": "", "refused": "BLOCKED"}
    if status >= 500:
        breaker.failure(host)
    else:
        breaker.success(host)
    return {"status": status, "text": text, "refused": None}


def http_get(url: str, timeout: float = 12.0) -> Tuple[int, str]:
    """Geriye uyumlu imza: robots/devre kesici/bekleme kurallarına uyan GET. Reddedilirse (0, '')."""
    res = compliant_fetch(url, timeout=timeout)
    return (res["status"] if not res["refused"] else 0), res["text"]


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(r"(?:\+?90[\s-]?)?\(?0?5\d{2}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}")


def scrub_pii(text: Optional[str]) -> str:
    """İlan başlığından e-posta ve telefon numarası gibi kişisel verileri siler."""
    t = _EMAIL_RE.sub("", text or "")
    t = _PHONE_RE.sub("", t)
    return re.sub(r"\s{2,}", " ", t).strip()


# Olası gizli değerler: Google/Gemini anahtarı, Telegram bot token'ı, JWT, "Bearer ...", "password=..." ve hata izi
_SECRET_RES = (
    re.compile(r"Traceback \(most recent call last\).*", re.S),
    re.compile(r"\b(?:authorization\s*[:=]\s*)?bearer\s+\S+", re.I),
    re.compile(r"\beyJ[\w-]{5,}(?:\.[\w-]+)*"),
    re.compile(r"\bAIza[\w-]{20,}|\bAQ\.[\w-]{20,}"),
    re.compile(r"\b(?:bot)?\d{6,12}:[\w-]{30,}"),
    re.compile(r"\b[\w-]*(?:password|passwd|pwd|secret|token|api[_-]?key|şifre|sifre|parola)[\"']?\s*[:=]\s*\S+", re.I),
)
_SECRET_ENV_NAMES = re.compile(r"(?:API_KEY|TOKEN|SECRET|SECRET_KEY|PASSWORD)$")


def scrub_secrets(text: Optional[str]) -> str:
    """Dışarı verilen teşhis metninden anahtar, token, şifre, bağlantı adresi ve hata izini siler."""
    t = text or ""
    for name, value in os.environ.items():
        if len(value) >= 8 and _SECRET_ENV_NAMES.search(name.upper()):
            t = t.replace(value, "")
    t = re.sub(r"\b[a-z][a-z0-9+.-]*://\S+", "", t, flags=re.I)
    for rx in _SECRET_RES:
        t = rx.sub("", t)
    return re.sub(r"\s{2,}", " ", t).strip()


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
DDGS_MIN_INTERVAL_SEC = 1.5
DDGS_RETRY_DELAY_SEC = 3.0
_ddgs_lock = threading.Lock()
_ddgs_last = 0.0


def patient_ddgs_search(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """Toplu tarama için: istekler arası bekleme + boş/hatalı sonuçta TEK tekrar.

    ddgs hız sınırını çoğu zaman boş sonuç gibi bildirir; tekrar, geçici NO_LISTINGS'i azaltır.
    """
    global _ddgs_last
    if DDGS is None or os.getenv("WEB_EVIDENCE_OFFLINE") == "1" or os.getenv("PRICE_AGENT_DDGS", "1") == "0":
        return []
    rows: List[Dict[str, str]] = []
    for attempt in range(2):
        with _ddgs_lock:
            gap = DDGS_RETRY_DELAY_SEC if attempt else DDGS_MIN_INTERVAL_SEC
            wait = _ddgs_last + gap - time.monotonic() if _ddgs_last else 0.0
            if wait > 0 and os.getenv("WEB_EVIDENCE_NO_DELAY") != "1":
                time.sleep(wait)
            rows = ddgs_search(query, max_results)
            _ddgs_last = time.monotonic()
        if rows:
            break
    return rows


def ddgs_search(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """DuckDuckGo (ddgs) ücretsiz metin araması."""
    if DDGS is None or os.getenv("WEB_EVIDENCE_OFFLINE") == "1" or os.getenv("PRICE_AGENT_DDGS", "1") == "0":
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
    on_overloaded: Optional[Callable[[], None]] = None,
) -> Tuple[Optional[Any], List[Dict[str, str]], Optional[str]]:
    """Gemini + resmi Google Search Grounding ile JSON yanıt üretir.

    Dönüş: (parsed_json | None, kaynaklar [{title,url}], kullanılan_model)
    Kaynaklar `grounding_metadata.grounding_chunks` içinden okunur (gerçek web kanıtı).
    on_overloaded: denenen tüm modeller 503/504 döndürdüyse bir kez çağrılır.
    """
    key = (api_key or "").strip()
    if not key or os.getenv("WEB_EVIDENCE_OFFLINE") == "1":
        return None, [], None
    try:
        from google.genai import types as genai_types

        from services.llm_extractor import (
            all_models_overloaded, build_gemini_model_chain, classify_gemini_error, create_configured_gemini_client,
        )

        client = create_configured_gemini_client(api_key=key, timeout_ms=timeout_ms)
        tool = genai_types.Tool(google_search=genai_types.GoogleSearch())
        config = genai_types.GenerateContentConfig(tools=[tool], temperature=0.1)
    except Exception as exc:
        logger.warning(f"[{context_tag}] Gemini istemcisi kurulamadı: {type(exc).__name__}")
        return None, [], None

    codes: List[Optional[int]] = []
    for model_name in build_gemini_model_chain()[:4]:
        try:
            resp = client.models.generate_content(model=model_name, contents=prompt, config=config)
            codes.append(200)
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
            codes.append(classify_gemini_error(exc)[0])
            logger.info(f"[{context_tag}] Grounding modeli '{model_name}' başarısız: {type(exc).__name__}: {str(exc).replace(key, '***')[:300]}")
            continue
    if on_overloaded is not None and all_models_overloaded(codes):
        on_overloaded()
    return None, [], None


def canonical_code(val: Optional[str]) -> str:
    """OEM/MPN kodunu karşılaştırma için sadeleştirir: boşluk, tire, nokta, eğik çizgi yok, büyük harf."""
    return re.sub(r"[^A-Z0-9]", "", (val or "").upper())
