"""
On-Par ERP - Halüsinasyonsuz, Web Doğrulamalı Akıllı Parça & OEM Çözümleyici

Akış:
1. Ön sınıflandırma: 8/12/13/14 haneli, kontrol basamağı geçerli sayısal kod = Barkod (GTIN/EAN).
   Alfanümerik / bilinen OEM kalıpları = OEM/MPN. Barkod ASLA OEM alanına yazılmaz.
2. Yerel veritabanı (aktif + arşiv) kontrolü.
3. Gerçek web kanıtı: Gemini Google Search Grounding + paralel ddgs (+ opsiyonel SearXNG/Serper).
4. Katı post-validation: güven < 0.55 veya doğrulanmamışsa ad/OEM uydurulmaz (null + uyarı).
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

from services.web_evidence import (
    canonical_code,
    ddgs_search,
    gemini_grounded_json,
    optional_search,
)

logger = logging.getLogger("onpar_part_resolver")

MIN_CONFIDENCE = 0.55
VERIFIED_CONFIDENCE = 0.8

# Bilinen OEM/üretici kod kalıpları (örnek: Renault 7701208265, VAG 1K0 698 151, Bosch 0 986 494 xxx)
OEM_PATTERNS = [
    re.compile(r"^[0-9]{10}$"),                        # Renault/Dacia 77xxxxxxxx, 82xxxxxxxx
    re.compile(r"^[0-9][A-Z0-9]{2}[0-9]{6}[A-Z]?$"),    # VAG 1K0698151, 5Q0615301F
    re.compile(r"^0\d{9}$"),                           # Bosch 0986494xxx
    re.compile(r"^[A-Z]{1,4}\d{2,}[A-Z0-9]*$"),        # Marka önekli MPN (HU7008Z, W7015, GDB1330)
    re.compile(r"^\d{2,6}[A-Z]{1,3}\d{0,6}$"),         # 16400ED500 vb.
]


def gtin_check_digit_valid(code: str) -> bool:
    """GTIN-8/12/13/14 kontrol basamağı doğrulaması (mod-10, sağdan 3-1 ağırlık)."""
    if not code.isdigit() or len(code) not in (8, 12, 13, 14):
        return False
    digits = [int(c) for c in code]
    body, check = digits[:-1], digits[-1]
    total = 0
    for idx, d in enumerate(reversed(body)):
        total += d * (3 if idx % 2 == 0 else 1)
    return (10 - (total % 10)) % 10 == check


def classify_code(raw: Optional[str]) -> Dict[str, Any]:
    """Kodu Barkod (EAN/GTIN) / OEM-MPN / Bilinmiyor olarak sınıflandırır."""
    original = (raw or "").strip()
    compact = re.sub(r"[\s\-./]", "", original).upper()
    if not compact:
        return {"input": original, "normalized": "", "kind": "UNKNOWN", "gtin_valid": False}
    if compact.isdigit() and len(compact) in (8, 12, 13, 14) and gtin_check_digit_valid(compact):
        return {"input": original, "normalized": compact, "kind": "EAN", "gtin_valid": True}
    if any(p.match(compact) for p in OEM_PATTERNS) or (
        re.search(r"[A-Z]", compact) and re.search(r"\d", compact) and 4 <= len(compact) <= 25
    ):
        return {"input": original, "normalized": compact, "kind": "OEM", "gtin_valid": False}
    if compact.isdigit() and 6 <= len(compact) <= 14:
        # Kontrol basamağı tutmayan sayısal kod: OEM olabilir (ör. 10 haneli Renault)
        return {"input": original, "normalized": compact, "kind": "OEM", "gtin_valid": False}
    return {"input": original, "normalized": compact, "kind": "UNKNOWN", "gtin_valid": False}


def looks_like_ean(code: Optional[str]) -> bool:
    c = re.sub(r"\D", "", code or "")
    return bool(c) and len(c) in (8, 12, 13, 14) and c == re.sub(r"[\s\-]", "", code or "") and gtin_check_digit_valid(c)


def sanitize_oem(candidate: Optional[str], barcode: Optional[str]) -> Optional[str]:
    """OEM adayını temizler: gelen barkodla aynıysa veya EAN/GTIN formatındaysa None döner."""
    if candidate is None:
        return None
    val = str(candidate).strip()
    if not val or val.lower() in ("null", "none", "yok", "-", "n/a", "bilinmiyor"):
        return None
    if barcode and canonical_code(val) == canonical_code(barcode):
        return None
    if looks_like_ean(val):
        return None
    if len(canonical_code(val)) < 4:
        return None
    return val[:100]


def local_lookup(db, cls: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Yerel katalogda (aktif + arşiv) barkod veya OEM eşleşmesi arar."""
    if db is None or not cls.get("normalized"):
        return None
    import models
    from sqlalchemy import func

    norm = cls["normalized"]
    q = db.query(models.SparePart)
    hit = q.filter(models.SparePart.barcode == norm).first() if cls["kind"] == "EAN" else None
    if hit is None:
        hit = (
            q.filter(models.SparePart.barcode.like(f"DEL\\_%\\_{norm}", escape="\\")).first()
            if cls["kind"] == "EAN"
            else None
        )
    if hit is None and cls["kind"] != "EAN":
        expr = func.upper(
            func.replace(func.replace(func.replace(func.replace(models.SparePart.oem_code, " ", ""), "-", ""), ".", ""), "/", "")
        )
        hit = q.filter(expr == norm).first()
    if hit is None:
        return None
    return {
        "name": hit.name,
        "brand": hit.brand,
        "model": hit.model or hit.compatible_vehicles,
        "compatible_vehicles": hit.compatible_vehicles or hit.model,
        "oem_code": sanitize_oem(hit.oem_code, norm if cls["kind"] == "EAN" else None),
        "category": hit.category,
        "estimated_sell_price": float(hit.sell_price or 0),
        "archived": bool(hit.is_deleted),
        "part_id": hit.id,
    }


def _build_grounding_prompt(cls: Dict[str, Any], hint: Optional[str]) -> str:
    kind_txt = "EAN/GTIN ürün barkodu" if cls["kind"] == "EAN" else "OEM / üretici parça kodu (MPN)"
    return f"""
Sen bir otomotiv yedek parça katalog uzmanısın. Google aramasıyla GERÇEK web sayfalarını bul ve yalnız
kanıtladığın bilgiyi yaz. Kod: "{cls['input']}" (Tür: {kind_txt}). Ek ipucu: "{hint or 'Yok'}".

KURALLAR:
- Bilmediğin alanı null bırak. Tahmin, uydurma veya genel bilgi YAZMA.
- EAN/GTIN barkod numarasını ASLA oem_code veya manufacturer_code alanına yazma.
- manufacturer_code: parçayı üreten markanın kendi ürün kodu (örn. Bosch 0986494xxx, Mann HU7008z).
- oem_codes: araç üreticisinin orijinal parça numaraları (örn. Renault 7701208265).
- confidence: 0-1 arası; kodun birebir geçtiği en az bir güvenilir sayfa bulduysan 0.8+.

SADECE şu JSON'u döndür:
{{"name": null, "brand": null, "manufacturer_code": null, "oem_codes": [], "compatible_vehicles": null,
  "category": null, "description": null, "confidence": 0.0,
  "evidence": [{{"title": "", "url": "", "quote": "kodun geçtiği kısa ifade"}}]}}
""".strip()


def _ddgs_queries(cls: Dict[str, Any], hint: Optional[str]) -> List[str]:
    code = cls["input"]
    qs = [f'"{code}" yedek parça', f'"{code}" oem']
    if hint:
        qs.insert(0, f'"{code}" {hint}')
    return qs[:2]


def _evidence_mentions_code(rows: List[Dict[str, str]], cls: Dict[str, Any]) -> List[Dict[str, str]]:
    target = canonical_code(cls["normalized"])
    hits = []
    for r in rows:
        blob = canonical_code(f"{r.get('title', '')} {r.get('snippet', '')} {r.get('url', '')}")
        if target and target in blob:
            hits.append(r)
    return hits


def resolve_part(
    db,
    code: str,
    hint: Optional[str] = None,
    api_key: Optional[str] = None,
    grounding_fn: Optional[Callable[..., Any]] = None,
    search_fn: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    optional_search_fn: Optional[Callable[[str], List[Dict[str, str]]]] = None,
) -> Dict[str, Any]:
    """Kodu çözer ve doğrulanmış sonuç döner (alanlar uydurulmaz)."""
    cls = classify_code(code)
    barcode = cls["normalized"] if cls["kind"] == "EAN" else None
    base: Dict[str, Any] = {
        "code_type": cls["kind"],
        "barcode": barcode,
        "input_code": cls["input"],
        "name": None,
        "brand": None,
        "model": None,
        "compatible_vehicles": None,
        "oem_code": None,
        "manufacturer_code": None,
        "oem_alternatives": [],
        "category": None,
        "estimated_sell_price": 0.0,
        "description": None,
        "confidence": 0.0,
        "verified": False,
        "verification_status": "NOT_FOUND",
        "sources": [],
        "warning": None,
        "resolver": "part_resolver_v1",
    }
    if cls["kind"] == "UNKNOWN":
        base["warning"] = "Kod tanınamadı (barkod/OEM formatına uymuyor). Lütfen kodu kontrol edin."
        return base

    # 1) Yerel katalog
    try:
        local = local_lookup(db, cls)
    except Exception as exc:
        logger.warning(f"[RESOLVER] Yerel arama hatası: {exc}")
        local = None
    if local:
        base.update({k: v for k, v in local.items() if k not in ("archived", "part_id")})
        base.update({
            "confidence": 0.97,
            "verified": True,
            "verification_status": "VERIFIED",
            "sources": [{
                "source_name": "Yerel Katalog" + (" (Arşiv)" if local["archived"] else ""),
                "url": None,
                "title": local["name"],
            }],
            "local_part_id": local["part_id"],
            "warning": "Bu kod arşivdeki (silinmiş) bir üründe kayıtlı." if local["archived"] else None,
        })
        if not base["oem_code"] and cls["kind"] == "OEM":
            base["oem_code"] = cls["input"]
        return base

    # 2) Web kanıtı (paralel)
    g_fn = grounding_fn or gemini_grounded_json
    s_fn = search_fn or ddgs_search
    o_fn = optional_search_fn or optional_search
    queries = _ddgs_queries(cls, hint)
    with ThreadPoolExecutor(max_workers=4) as pool:
        fut_g = pool.submit(g_fn, api_key, _build_grounding_prompt(cls, hint), "PART_RESOLVER")
        fut_s = [pool.submit(s_fn, q) for q in queries]
        search_rows: List[Dict[str, str]] = []
        for f in fut_s:
            try:
                search_rows.extend(f.result(timeout=40) or [])
            except Exception:
                pass
        try:
            g_json, g_sources, g_model = fut_g.result(timeout=60)
        except Exception:
            g_json, g_sources, g_model = None, [], None
    code_hits = _evidence_mentions_code(search_rows, cls)
    if not code_hits:
        try:
            extra = o_fn(f'"{cls["input"]}" yedek parça') or []
        except Exception:
            extra = []
        search_rows.extend(extra)
        code_hits = _evidence_mentions_code(extra, cls)
    base["model_used"] = g_model

    return validate_resolution(base, cls, g_json if isinstance(g_json, dict) else None, g_sources or [], code_hits)


def validate_resolution(
    base: Dict[str, Any],
    cls: Dict[str, Any],
    g_json: Optional[Dict[str, Any]],
    g_sources: List[Dict[str, str]],
    code_hits: List[Dict[str, str]],
) -> Dict[str, Any]:
    """Katı post-validation: barkod≠OEM, kanıtsız alan yok, güven eşiği."""
    barcode = base.get("barcode")
    sources: List[Dict[str, Any]] = []
    seen = set()
    for s in g_sources:
        u = s.get("url")
        if u and u not in seen:
            seen.add(u)
            sources.append({"source_name": s.get("title") or "Google Arama", "url": u, "title": s.get("title"), "engine": "gemini_grounding"})
    for h in code_hits[:6]:
        u = h.get("url")
        if u and u not in seen:
            seen.add(u)
            sources.append({"source_name": h.get("engine", "web"), "url": u, "title": h.get("title"), "engine": h.get("engine", "web")})
    if g_json:
        for ev in (g_json.get("evidence") or [])[:6]:
            if isinstance(ev, dict) and ev.get("url") and ev["url"] not in seen:
                seen.add(ev["url"])
                sources.append({"source_name": ev.get("title") or "Kanıt", "url": ev["url"], "title": ev.get("quote"), "engine": "gemini_evidence"})
    base["sources"] = sources[:10]

    llm_conf = 0.0
    if g_json:
        try:
            llm_conf = max(0.0, min(1.0, float(g_json.get("confidence") or 0)))
        except Exception:
            llm_conf = 0.0
    grounded = bool(g_sources)
    direct_hits = len(code_hits)

    # Güven skoru: LLM beyanı tek başına yetmez; gerçek kaynak sayısı ile sınırlanır
    if g_json and grounded:
        conf = min(llm_conf, 0.75) + (0.15 if direct_hits >= 1 else 0.0) + (0.07 if direct_hits >= 2 else 0.0)
    elif g_json and not grounded:
        conf = min(llm_conf, 0.5)  # kaynaksız LLM yanıtı güvenilmez
    elif direct_hits:
        conf = 0.45 + min(0.2, 0.07 * direct_hits)
    else:
        conf = 0.0
    conf = round(min(conf, 0.99), 2)
    verified = (grounded or direct_hits > 0) and conf >= MIN_CONFIDENCE

    if g_json and verified:
        name = (g_json.get("name") or "").strip() or None
        brand = (g_json.get("brand") or "").strip() or None
        mfr = sanitize_oem(g_json.get("manufacturer_code"), barcode)
        oems_raw = g_json.get("oem_codes") or []
        if isinstance(oems_raw, str):
            oems_raw = re.split(r"[,;/|]", oems_raw)
        oems: List[str] = []
        for o in oems_raw:
            so = sanitize_oem(o, barcode)
            if so and canonical_code(so) not in {canonical_code(x) for x in oems}:
                oems.append(so)
        if cls["kind"] == "OEM":
            own = cls["input"]
            if canonical_code(own) not in {canonical_code(x) for x in oems} and canonical_code(own) != canonical_code(mfr):
                oems.insert(0, own)
        primary_oem = oems[0] if oems else None
        alts = [x for x in ([mfr] if mfr else []) + oems[1:] if x and x != primary_oem]
        vehicles = g_json.get("compatible_vehicles")
        if isinstance(vehicles, list):
            vehicles = ", ".join(str(v) for v in vehicles if v)
        base.update({
            "name": name,
            "brand": brand,
            "manufacturer_code": mfr,
            "oem_code": primary_oem,
            "oem_alternatives": alts[:12],
            "compatible_vehicles": vehicles or None,
            "model": vehicles or None,
            "category": (g_json.get("category") or None),
            "description": (g_json.get("description") or None),
        })
        if not name:
            conf = min(conf, 0.6)
    elif not verified:
        if cls["kind"] == "OEM" and direct_hits:
            # Kod gerçekten web'de geçiyor ama ürün bilgisi doğrulanamadı: yalnız kodu öner
            base["oem_code"] = sanitize_oem(cls["input"], barcode)
        base["warning"] = (
            "Bu kod için güvenilir web kanıtı bulunamadı; parça adı/OEM uydurulmadı. "
            "Lütfen ürün kutusundaki OEM/üretici kodunu elle girin veya ipucu ekleyip tekrar deneyin."
        )

    # Barkod asla OEM değildir (son kontrol)
    base["oem_code"] = sanitize_oem(base.get("oem_code"), barcode)
    base["manufacturer_code"] = sanitize_oem(base.get("manufacturer_code"), barcode)
    base["oem_alternatives"] = [
        a for a in (sanitize_oem(x, barcode) for x in base.get("oem_alternatives") or []) if a
    ]

    base["confidence"] = conf
    base["verified"] = bool(verified)
    if verified and conf >= VERIFIED_CONFIDENCE and base.get("name"):
        base["verification_status"] = "VERIFIED"
    elif verified:
        base["verification_status"] = "PARTIAL"
        if not base.get("warning"):
            base["warning"] = "Kısmi doğrulama: bilgileri kaydetmeden önce kontrol edin."
    else:
        base["verification_status"] = "NOT_FOUND"
        base["name"] = None
        base["manufacturer_code"] = None
        base["compatible_vehicles"] = None
        base["model"] = None
    return base
