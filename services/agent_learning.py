"""
On-Par ERP - Ajan Geri Bildirim Katmanı (Faz 1.5)

agent_feedback_logs: kullanıcının onay/red/silme kararları. domain_reliability: kaynak sitelerin sayaç ve skoru.

Kurallar:
  - Skoru yalnız kullanıcı onayı yükseltir. Taramada fiyat bulunması sayaçta görünür ama skoru ARTIRMAZ.
  - 0 TL / fiyatsız kayıt onay olarak kaydedilemez.
  - Skor sayaçlardan hesaplanır (bkz. compute_score); tekrar hesaplanabilir, zamanla kaymaz.
  - Fonksiyonlar commit ETMEZ; çağıranın transaction'ına katılır.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import String, cast, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models
from models import to_decimal
from services.part_resolver import looks_like_ean
from services.web_evidence import BLOCK_COOLDOWN_SEC, canonical_code, host_of, scrub_pii, scrub_secrets

AGENT_PRICING = "PRICING"
AGENT_INVOICE = "INVOICE_PARSER"
AGENT_SALE_PRICE = "SALE_PRICE_SUGGESTION"
AGENT_BARCODE = "BARCODE_OEM"
SALE_PRICE_SOURCE = "SALE_QUEUE"  # price_history.source
MIN_CATEGORY_SAMPLES = 10
CATEGORY_SAMPLE_WINDOW = 200
MAX_FEW_SHOT = 3
MAX_BARCODE_EXAMPLES = 2
DEFAULT_SCORE = 50.0

# Bir taramada domain başına tek sonuç yazılır.
OUTCOME_VALID = "VALID"      # sayfa okundu, fiyat bulundu
OUTCOME_LISTED = "LISTED"    # sayfa okunmadı; fiyatı arama (grounding) gösterdi
OUTCOME_EMPTY = "EMPTY"      # sayfa okundu / yanıt geldi, fiyat yok
OUTCOME_BLOCKED = "BLOCKED"  # 403/429/CAPTCHA/giriş duvarı
OUTCOME_ERROR = "ERROR"      # ağ hatası: deneme sayılır, site kusuru sayılmaz

_DOMAIN_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_REDIRECT_HOST_RE = re.compile(r"(^|\.)(google\.[a-z.]+|vertexaisearch\.cloud\.google\.com)$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def normalize_domain(value: Optional[str]) -> Optional[str]:
    """URL veya alan adından domain; yönlendirme adresleri ve alan adı olmayan etiketler için None."""
    raw = (value or "").strip().lower()
    host = host_of(raw) if "://" in raw else raw.removeprefix("www.")
    host = host.split(":")[0]
    if len(host) > 200 or not _DOMAIN_RE.match(host) or _REDIRECT_HOST_RE.search(host):
        return None
    return host


def compute_score(approved: int, rejected: int, empty: int, blocked: int) -> Decimal:
    """0-100. 50'den başlar; onay yükseltir, red / boş sonuç / bot engeli düşürür (son ikisi sınırlı etkili)."""
    score = (
        DEFAULT_SCORE
        + 50.0 * (approved - rejected) / (approved + rejected + 10)
        - 15.0 * empty / (empty + 20)
        - 25.0 * blocked / (blocked + 5)
    )
    return to_decimal(min(100.0, max(0.0, score)))


# ---------------------------------------------------------------------------
# Sıralama
# ---------------------------------------------------------------------------
def load_domain_health(db: Session) -> Dict[str, Dict[str, Any]]:
    """Fiyat ajanına (ayrı thread) verilecek salt okunur görüntü."""
    rows = db.query(
        models.DomainReliability.domain,
        models.DomainReliability.reliability_score,
        models.DomainReliability.cooldown_until,
    ).all()
    return {d: {"score": float(s), "cooldown_until": _aware(c)} for d, s, c in rows}


def order_by_reliability(
    urls: Iterable[str], health: Optional[Dict[str, Dict[str, Any]]], now: Optional[datetime] = None
) -> List[str]:
    """Yüksek skor önce; cooldown'daki domain atlanır, süresi dolmuş olan en sonda yeniden denenir."""
    now = now or _now()
    ranked = []
    for url in urls:
        h = (health or {}).get(normalize_domain(url) or "", {})
        until = h.get("cooldown_until")
        if until and until > now:
            continue
        ranked.append((until is not None, -h.get("score", DEFAULT_SCORE), url))
    return [url for _, _, url in sorted(ranked, key=lambda r: r[:2])]


# ---------------------------------------------------------------------------
# Kayıt
# ---------------------------------------------------------------------------
def _locked_domain(db: Session, domain: str) -> models.DomainReliability:
    query = db.query(models.DomainReliability).filter(models.DomainReliability.domain == domain).with_for_update()
    row = query.first()
    if row is None:
        row = models.DomainReliability(
            domain=domain, total_attempts=0, valid_price_count=0, zero_or_empty_count=0, bot_block_count=0,
            approved_count=0, rejected_count=0, reliability_score=to_decimal(DEFAULT_SCORE),
        )
        try:
            with db.begin_nested():
                db.add(row)
        except IntegrityError:  # aynı anda başka işlem ekledi
            row = query.one()
    return row


# Skor sayaçlardan hesaplanır; sıfırlamada sayaçlar silinmez, o anki değerleri burada tutulur ve
# sonraki hesaplardan düşülür. Aksi halde ilk taramada skor eski değerine dönerdi.
SCORE_BASELINE_KEY = "domain_score_baselines"
_SCORE_FIELDS = ("approved_count", "rejected_count", "zero_or_empty_count", "bot_block_count")


def _score_baselines(db: Session) -> Dict[str, List[int]]:
    raw = db.query(models.AppSetting.value).filter(models.AppSetting.key == SCORE_BASELINE_KEY).scalar()
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _rescore(row: models.DomainReliability, baselines: Dict[str, List[int]]) -> None:
    base = baselines.get(row.domain) or [0, 0, 0, 0]
    row.reliability_score = compute_score(*(max(0, getattr(row, f) - b) for f, b in zip(_SCORE_FIELDS, base)))


def reset_domain_score(db: Session, domain: str, user_id: Optional[int] = None) -> Optional[models.DomainReliability]:
    """Skoru 50'ye döndürür, sayaçları korur. Domain yoksa None."""
    # Kilit sırası taramayla aynı: önce domain satırı.
    row = db.query(models.DomainReliability).filter(models.DomainReliability.domain == domain).with_for_update().first()
    if row is None:
        return None
    table = models.AppSetting
    query = db.query(table).filter(table.key == SCORE_BASELINE_KEY).with_for_update()
    setting = query.first()
    if setting is None:
        setting = table(key=SCORE_BASELINE_KEY, value="{}")
        try:
            with db.begin_nested():
                db.add(setting)
        except IntegrityError:  # aynı anda başka yönetici ekledi
            setting = query.one()
    db.refresh(setting)
    baselines = _score_baselines(db)
    baselines[domain] = [getattr(row, f) for f in _SCORE_FIELDS]
    setting.value, setting.updated_by = json.dumps(baselines), user_id
    row.reliability_score = to_decimal(DEFAULT_SCORE)
    db.flush()
    return row


def record_scan_outcomes(db: Session, outcomes: Dict[str, str], now: Optional[datetime] = None) -> None:
    """Bir ürün taramasında denenen domain'lerin sayaçlarını günceller ({domain: OUTCOME_*})."""
    now = now or _now()
    baselines = _score_baselines(db) if outcomes else {}
    for domain in sorted(outcomes or {}):  # sabit kilit sırası
        outcome = outcomes[domain]
        row = _locked_domain(db, domain)
        row.total_attempts += 1
        row.last_checked_at = now
        if outcome in (OUTCOME_VALID, OUTCOME_LISTED):
            row.valid_price_count += 1
        elif outcome == OUTCOME_EMPTY:
            row.zero_or_empty_count += 1
        elif outcome == OUTCOME_BLOCKED:
            row.bot_block_count += 1
            row.cooldown_until = now + timedelta(seconds=BLOCK_COOLDOWN_SEC)
        if outcome == OUTCOME_VALID and row.cooldown_until and _aware(row.cooldown_until) <= now:
            row.cooldown_until = None
        _rescore(row, baselines)
    db.flush()


@dataclass
class PriceDecision:
    """Kullanıcının tek bir fiyat önerisi hakkındaki kararı. action: APPROVE | REJECT | DELETE."""
    approval: Optional[models.PendingPriceApproval]
    part: Optional[models.SparePart]
    action: str
    final_prices: Dict[str, Any] = field(default_factory=dict)
    proposed_price: Any = None  # onay kaydı olmayan (yalnız proposed_buy_price) parçalar için


def _approval_domain(a: Optional[models.PendingPriceApproval]) -> Optional[str]:
    if a is None or (a.source_site or "").startswith("Toptancı Listesi"):
        return None
    return normalize_domain(a.source_url) or normalize_domain(a.source_name)


def _reason_code(a: Optional[models.PendingPriceApproval]) -> Optional[str]:
    try:
        return json.loads(a.raw_extracted_data).get("reason_code") if a and a.raw_extracted_data else None
    except (ValueError, AttributeError):
        return None


def record_price_decisions(db: Session, decisions: List[PriceDecision], user_id: Optional[int]) -> None:
    """Her karar için bir agent_feedback_logs satırı yazar ve kaynak domain'in skorunu günceller."""
    now = _now()
    tally: Dict[str, List[int]] = {}
    for d in decisions:
        a = d.approval
        price = to_decimal(a.market_price if a is not None else d.proposed_price)
        approved = d.action == "APPROVE"
        if approved and price <= 0:
            raise ValueError("0 TL / fiyatsız öneri onay olarak kaydedilemez.")
        reason_code = _reason_code(a)
        error_type = None
        if price <= 0:
            error_type = "BOT_BLOCK" if reason_code == "BOT_BLOCK" else "ZERO_PRICE"
        elif not approved and a is not None and a.is_outlier:
            error_type = "OUTLIER"
        domain = _approval_domain(a)
        part_id = a.spare_part_id if a is not None else d.part.id
        db.add(models.AgentFeedbackLog(
            agent_name=AGENT_PRICING,
            input_ref=str(part_id),
            category=d.part.category if d.part is not None else None,
            source_domain=domain,
            raw_ai_output={
                "approval_id": a.id if a is not None else None,
                "market_price": str(price),
                "current_price": str(to_decimal(a.current_price)) if a is not None else None,
                "change_percentage": str(to_decimal(a.change_percentage)) if a is not None else None,
                "confidence_score": a.confidence_score if a is not None else None,
                "match_type": a.match_type if a is not None else None,
                "matched_title": a.raw_matched_title if a is not None else None,
                # Sorgu dizesi token/oturum bilgisi taşıyabilir; saklanmaz.
                "source_url": re.split(r"[?#]", a.source_url)[0] if a is not None and a.source_url else None,
                "reason_code": reason_code,
            },
            user_final_output={"action": d.action, **{k: str(to_decimal(v)) for k, v in d.final_prices.items()}},
            was_corrected=False,
            decision="APPROVED" if approved else ("REJECTED" if price > 0 else "NOT_FOUND"),
            error_type=error_type,
            created_by_user_id=user_id,
            created_at=now,
        ))
        if domain:
            tally.setdefault(domain, [0, 0])[0 if approved else 1] += 1
    baselines = _score_baselines(db) if tally else {}
    for domain in sorted(tally):  # sabit kilit sırası
        row = _locked_domain(db, domain)
        row.approved_count += tally[domain][0]
        row.rejected_count += tally[domain][1]
        _rescore(row, baselines)
    db.flush()


# ---------------------------------------------------------------------------
# Fatura okuma hafızası (INVOICE_PARSER)
# ---------------------------------------------------------------------------
# Modelin okuduğu alanlar; ürün eşleşmesi (part_id) okuma değil eşleştirme kararıdır, few-shot'a girmez.
INVOICE_READ_FIELDS = ("pack_multiplier", "vat_rate", "discount_rates", "quantity", "unit_price")


@dataclass
class InvoiceLineDecision:
    """Bir fatura satırı hakkındaki karar. ai_output None: satırı kullanıcı elle ekledi."""
    ref: str  # fatura ID
    ai_output: Optional[Dict[str, Any]]
    final: Dict[str, Any]
    rejected: bool = False


def record_invoice_decisions(
    db: Session, supplier_id: Optional[int], decisions: List[InvoiceLineDecision], user_id: Optional[int]
) -> None:
    """Her fatura satırı için bir agent_feedback_logs kaydı yazar."""
    now = _now()
    for d in decisions:
        ai = d.ai_output or {}
        corrected: List[str] = []
        if not d.rejected:
            corrected = [f for f in INVOICE_READ_FIELDS if d.ai_output and ai.get(f) != d.final.get(f)]
            # Ürün bulunamayıp "yeni ürün" açılması düzeltme değildir.
            if ai.get("part_id") != d.final.get("part_id") and not (
                d.final.get("action") == "NEW" and ai.get("part_id") is None
            ):
                corrected.append("part_id")
        error_type = None
        if d.ai_output is None:
            error_type = "MISSED_LINE"
        elif "part_id" in corrected:
            error_type = "WRONG_MATCH" if ai.get("part_id") else "NO_MATCH"
        elif corrected:
            error_type = "WRONG_FIELD"
        was_corrected = not d.rejected and (bool(corrected) or d.ai_output is None)
        db.add(models.AgentFeedbackLog(
            agent_name=AGENT_INVOICE,
            input_ref=d.ref,
            supplier_id=supplier_id,
            raw_ai_output=d.ai_output,
            user_final_output={**d.final, "corrected_fields": corrected},
            was_corrected=was_corrected,
            decision="REJECTED" if d.rejected else ("CORRECTED" if was_corrected else "APPROVED"),
            error_type=error_type,
            created_by_user_id=user_id,
            created_at=now,
        ))
    db.flush()


def recent_invoice_corrections(db: Session, supplier_id: Optional[int], limit: int = MAX_FEW_SHOT) -> List[Dict[str, Any]]:
    """Aynı tedarikçinin onaylanmış son düzeltmeleri (en fazla 3) - kısa few-shot özeti.

    Geri alınan faturalar hariçtir. Tutar, ünvan, vergi no gibi veriler özete girmez.
    """
    if supplier_id is None:
        return []
    log = models.AgentFeedbackLog
    approved = select(cast(models.PurchaseInvoice.id, String)).where(
        models.PurchaseInvoice.supplier_id == supplier_id, models.PurchaseInvoice.status == "APPROVED"
    )
    rows = (
        db.query(log)
        .filter(
            log.agent_name == AGENT_INVOICE, log.supplier_id == supplier_id, log.decision == "CORRECTED",
            log.was_corrected.is_(True), log.input_ref.in_(approved),
        )
        .order_by(log.id.desc())
        .limit(50)
        .all()
    )
    examples: List[Dict[str, Any]] = []
    for row in rows:
        ai, final = row.raw_ai_output or {}, row.user_final_output or {}
        fields = [f for f in ("pack_multiplier", "vat_rate", "discount_rates") if f in final.get("corrected_fields", [])]
        if not ai or not fields:
            continue
        examples.append({
            "name": str(ai.get("raw_name") or "")[:80],
            "unit": ai.get("unit"),
            "read": {f: ai.get(f) for f in fields},
            "correct": {f: final.get(f) for f in fields},
        })
        if len(examples) >= min(limit, MAX_FEW_SHOT):
            break
    return examples


# ---------------------------------------------------------------------------
# Satış fiyatı marj eğilimi (SALE_PRICE_SUGGESTION)
# ---------------------------------------------------------------------------
@dataclass
class SalePriceDecision:
    """Kullanıcının bir satış fiyatı önerisi hakkındaki kararı. Kuyruktan çıkarmada sale_price None'dır."""
    part: models.SparePart
    old_buy_price: Any
    new_buy_price: Any
    suggested_price: Optional[Decimal]
    suggestion_mode: Optional[str]
    base_cost: str  # LAST | AVG
    unit_cost: Optional[Decimal]  # satış fiyatıyla aynı KDV esasında
    sale_price: Optional[Decimal] = None
    margin_percent: Optional[Decimal] = None
    history_id: Optional[int] = None  # price_history; geri alınırsa örnek sayılmaz


def record_sale_price_decisions(db: Session, decisions: List[SalePriceDecision], user_id: Optional[int]) -> None:
    """Her ürün için bir agent_feedback_logs satırı yazar."""
    now = _now()

    def text(value: Any) -> Optional[str]:
        return None if value is None else str(to_decimal(value))

    for d in decisions:
        applied = d.sale_price is not None
        if applied and d.sale_price <= 0:
            raise ValueError("0 TL satış fiyatı onay olarak kaydedilemez.")
        corrected = applied and d.suggested_price is not None and to_decimal(d.suggested_price) != to_decimal(d.sale_price)
        db.add(models.AgentFeedbackLog(
            agent_name=AGENT_SALE_PRICE,
            input_ref=str(d.part.id),
            category=d.part.category,
            raw_ai_output={
                "old_buy_price": text(d.old_buy_price),
                "new_buy_price": text(d.new_buy_price),
                "suggested_sale_price": text(d.suggested_price),
                "suggestion_mode": d.suggestion_mode,
                "base_cost": d.base_cost,
                "unit_cost": text(d.unit_cost),
            },
            user_final_output={
                "action": "APPLY" if applied else "DISMISS",
                "sale_price": text(d.sale_price),
                "margin_percent": text(d.margin_percent),
                "price_history_id": d.history_id,
            },
            was_corrected=corrected,
            decision="REJECTED" if not applied else ("CORRECTED" if corrected else "APPROVED"),
            created_by_user_id=user_id,
            created_at=now,
        ))
    db.flush()


def category_margins(db: Session, categories: Iterable[Optional[str]]) -> Dict[str, Tuple[Optional[Decimal], int]]:
    """{kategori: (medyan kâr marjı % veya None, onaylı kayıt sayısı)}.

    Medyan yalnız MIN_CATEGORY_SAMPLES kayıttan sonra döner. Kuyruktan çıkarılanlar ve sonradan geri alınan
    fiyatlar sayılmaz; kategori başına son CATEGORY_SAMPLE_WINDOW kayıt kullanılır.
    """
    log = models.AgentFeedbackLog
    reverted = set(db.execute(select(models.PriceHistory.id).where(
        models.PriceHistory.source == SALE_PRICE_SOURCE, models.PriceHistory.reverted_at.is_not(None)
    )).scalars())
    out: Dict[str, Tuple[Optional[Decimal], int]] = {}
    for category in sorted({c for c in categories if c}):
        rows = (
            db.query(log.user_final_output)
            .filter(log.agent_name == AGENT_SALE_PRICE, log.category == category, log.decision.in_(("APPROVED", "CORRECTED")))
            .order_by(log.id.desc()).limit(CATEGORY_SAMPLE_WINDOW).all()
        )
        margins = [
            Decimal(final["margin_percent"]) for (final,) in rows
            if final and final.get("margin_percent") is not None and final.get("price_history_id") not in reverted
        ]
        enough = len(margins) >= MIN_CATEGORY_SAMPLES
        out[category] = (to_decimal(median(margins)) if enough else None, len(margins))
    return out


# ---------------------------------------------------------------------------
# Barkod / OEM çözümleyici hafızası (BARCODE_OEM)
# ---------------------------------------------------------------------------
def _clip(value: Any, limit: int) -> Optional[str]:
    text = re.sub(r"\s+", " ", str(value)).strip() if isinstance(value, (str, int, float)) else ""
    return None if text.casefold() in ("", "null", "none", "belirtilmemiş") else text[:limit]


def _clip_list(value: Any, item_limit: int, max_items: int = 20) -> List[str]:
    items = re.split(r"[,;]", value) if isinstance(value, str) else (value if isinstance(value, (list, tuple)) else [])
    return [t for t in (_clip(v, item_limit) for v in items[:max_items]) if t]


def _fold(text: Any) -> str:
    """Türkçe i/ı ayrımına takılmayan karşılaştırma metni."""
    return re.sub(r"\s+", " ", re.sub("[İIı]", "i", str(text or "")).lower()).strip()


def _public_url(url: Any) -> Optional[str]:
    """Kalıcı kaynak adresi: sorgu dizesi (token olabilir) ve arama yönlendirme adresleri saklanmaz."""
    text = str(url or "").strip()
    if not text.startswith(("http://", "https://")) or normalize_domain(text) is None:
        return None
    return re.split(r"[?#]", text)[0][:1000]


def clean_barcode_candidate(raw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """İstemciden dönen ham adayı bilinen alanlara indirger."""
    if not raw:
        return None
    score = raw.get("confidence_score")
    return {
        "confidence_score": int(score) if isinstance(score, (int, float)) and 0 <= score <= 100 else None,
        "source_label": _clip(raw.get("source_label"), 200),
        "source_url": _public_url(raw.get("source_url")),
        "part_name": _clip(raw.get("part_name"), 200),
        "brand": _clip(raw.get("brand"), 100),
        "manufacturer_code": _clip(raw.get("manufacturer_code"), 100),
        "oem_codes": _clip_list(raw.get("oem_codes"), 100),
        "category": _clip(raw.get("category"), 100),
        "compatible_vehicles": _clip_list(raw.get("compatible_vehicles"), 100, 40),
    }


def _barcode_corrections(candidate: Dict[str, Any], final: Dict[str, Any]) -> List[str]:
    """Kullanıcının adaydan farklı kaydettiği alanlar. Adayın listesindeki başka bir kodu seçmek düzeltme değildir."""
    fields = [f for f in ("part_name", "brand", "category") if _fold(candidate[f]) != _fold(final[f])]
    codes = {canonical_code(c) for c in (*candidate["oem_codes"], candidate["manufacturer_code"]) if c}
    oem = canonical_code(final["oem_code"])
    if (oem and oem not in codes) or (not oem and candidate["oem_codes"]):
        fields.append("oem_code")

    def vehicles(d: Dict[str, Any]) -> str:
        return re.sub(r"[\s,;]+", " ", _fold(" ".join(d["compatible_vehicles"]))).strip()

    if vehicles(candidate) != vehicles(final):
        fields.append("compatible_vehicles")
    return fields


def _remember_barcode(
    db: Session, barcode: str, candidate: Dict[str, Any], final: Dict[str, Any], corrected: List[str],
    user_id: Optional[int], now: datetime,
) -> None:
    table = models.VerifiedBarcodeCache
    codes = [] if "oem_code" in corrected else list(candidate["oem_codes"])
    ordered: Dict[str, str] = {}
    for code in ([final["oem_code"]] if final["oem_code"] else []) + codes:
        is_barcode = canonical_code(code) == canonical_code(barcode) and looks_like_ean(barcode)
        if canonical_code(code) and not is_barcode:  # barkod OEM değildir
            ordered.setdefault(canonical_code(code), code)
    values = {
        "part_name": final["part_name"],
        "brand": final["brand"],
        # Marka değiştiyse adayın üretici kodu başka ürüne aittir.
        "manufacturer_code": None if "brand" in corrected else candidate["manufacturer_code"],
        "oem_codes": list(ordered.values()),
        "category": final["category"],
        "compatible_vehicles": final["compatible_vehicles"],
        "source_label": candidate["source_label"],
        "source_url": candidate["source_url"],
        "verified_by_user_id": user_id,
        "verified_at": now,
        "updated_at": now,
    }
    query = db.query(table).filter(func.lower(table.barcode) == barcode.lower()).with_for_update()
    row = query.first()
    if row is None:
        try:
            with db.begin_nested():
                db.add(table(barcode=barcode, hit_count=0, **values))
            return
        except IntegrityError:  # aynı anda başka işlem ekledi
            row = query.one()
    for key, value in values.items():
        setattr(row, key, value)


def record_barcode_decision(
    db: Session,
    part: models.SparePart,
    selected_rank: Optional[int],
    candidate: Optional[Dict[str, Any]],
    resolved_code: Optional[str],
    user_id: Optional[int],
    client_corrected: Optional[bool] = None,
) -> None:
    """Kaydedilen ürün için BARCODE_OEM günlüğü yazar; seçilmiş aday varsa son formu onaylı önbelleğe alır.

    selected_rank None ise adaylar kullanılmamıştır: REJECTED yazılır, önbelleğe dokunulmaz.
    """
    now = _now()
    ai = clean_barcode_candidate(candidate)
    final = {
        "part_name": _clip(part.name, 200),
        "brand": _clip(part.brand, 100),
        "oem_code": _clip(part.oem_code, 100),
        "category": _clip(part.category, 100),
        "compatible_vehicles": _clip_list(part.compatible_vehicles, 100, 40),
    }
    chosen = selected_rank is not None
    corrected = _barcode_corrections(ai, final) if chosen and ai else []
    was_corrected = bool(corrected) if ai else chosen and bool(client_corrected)
    error_type = None
    if not chosen:
        error_type = "WRONG_MATCH"
    elif corrected:
        filled_only = all(not (ai["oem_codes"] if f == "oem_code" else ai[f]) for f in corrected)
        error_type = "MISSING_FIELD" if filled_only else "WRONG_FIELD"
    code = _clip(resolved_code, 100) or _clip(part.barcode, 100)
    db.add(models.AgentFeedbackLog(
        agent_name=AGENT_BARCODE,
        input_ref=code,
        category=final["category"] or (ai or {}).get("category"),
        source_domain=normalize_domain((ai or {}).get("source_url")),
        raw_ai_output=ai,
        user_final_output={**final, "spare_part_id": part.id, "corrected_fields": corrected},
        selected_rank=selected_rank,
        was_corrected=was_corrected,
        decision="REJECTED" if not chosen else ("CORRECTED" if was_corrected else "APPROVED"),
        error_type=error_type,
        created_by_user_id=user_id,
        created_at=now,
    ))
    # Aday başka bir kod için üretildiyse kaydedilen barkodla eşleşmesi doğrulanmış sayılmaz.
    if chosen and part.barcode and canonical_code(code) == canonical_code(part.barcode):
        empty = {"manufacturer_code": None, "oem_codes": [], "source_label": None, "source_url": None}
        _remember_barcode(db, part.barcode.strip(), ai or empty, final, corrected, user_id, now)
    db.flush()


def recent_barcode_examples(db: Session, text: str, limit: int = MAX_BARCODE_EXAMPLES) -> List[Dict[str, Any]]:
    """Metinde (arama sonuçları + ipucu) markası veya kategorisi geçen son onaylı kayıtlar; en fazla 2.

    Yalnız yazım rehberidir: OEM/barkod/fiyat/kullanıcı bilgisi verilmez, model bunları kopyalayamaz.
    """
    table = models.VerifiedBarcodeCache
    haystack = f" {re.sub(r'[^0-9a-zçğöşü]+', ' ', _fold(text))} "

    def mentioned(value: Optional[str]) -> bool:
        word = re.sub(r"[^0-9a-zçğöşü]+", " ", _fold(value)).strip()
        return len(word) >= 3 and f" {word} " in haystack

    rows = (
        db.query(table.part_name, table.brand, table.category)
        .order_by(table.verified_at.desc(), table.id.desc()).limit(CATEGORY_SAMPLE_WINDOW).all()
    )
    scored = [(mentioned(r.brand) + mentioned(r.category), r) for r in rows]
    best = sorted((s for s in scored if s[0]), key=lambda s: -s[0])  # sıralama kararlı: eşitlikte yeni olan önce
    return [
        {"part_name": r.part_name[:80], "brand": r.brand, "category": r.category}
        for _, r in best[:min(limit, MAX_BARCODE_EXAMPLES)]
    ]


# ---------------------------------------------------------------------------
# Ölçüm özeti (GET /api/admin/agents/metrics ve haftalık Telegram raporu)
# ---------------------------------------------------------------------------
MAX_METRIC_DOMAINS = 3
INVOICE_FIELD_LABELS = {
    "pack_multiplier": "Koli çarpanı",
    "vat_rate": "KDV oranı",
    "discount_rates": "İskonto",
    "quantity": "Miktar",
    "unit_price": "Birim fiyat",
    "part_id": "Ürün eşleşmesi",
    "missed_line": "Okunmayan satır",
}


def _percent(part: int, whole: int) -> Optional[float]:
    """0-100, tek ondalık. Payda 0 ise None: "veri yok" ile "%0" karışmasın."""
    return round(100.0 * part / whole, 1) if whole else None


def _domain_metrics(db: Session, now: datetime) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(en güvenilir 3, en sorunlu 3). Skor 50'nin altı sorunludur; bir site iki listede birden yer almaz."""
    table = models.DomainReliability

    def view(row: models.DomainReliability) -> Dict[str, Any]:
        until = _aware(row.cooldown_until)
        return {
            "domain": row.domain,
            "reliability_score": float(row.reliability_score),
            "total_attempts": row.total_attempts,
            "valid_price_count": row.valid_price_count,
            "bot_block_count": row.bot_block_count,
            "approved_count": row.approved_count,
            "rejected_count": row.rejected_count,
            "in_cooldown": bool(until and until > now),
            "cooldown_until": until.isoformat() if until else None,
        }

    best = (
        db.query(table)
        # Hiç fiyat vermemiş site 50 puanda durabilir (yalnız ağ hatası); güvenilir sayılmaz.
        .filter(table.reliability_score >= DEFAULT_SCORE, (table.valid_price_count > 0) | (table.approved_count > 0))
        .order_by(table.reliability_score.desc(), table.valid_price_count.desc(), table.domain)
        .limit(MAX_METRIC_DOMAINS).all()
    )
    worst = (
        db.query(table).filter(table.reliability_score < DEFAULT_SCORE)
        .order_by(table.reliability_score, table.total_attempts.desc(), table.domain)
        .limit(MAX_METRIC_DOMAINS).all()
    )
    return [view(r) for r in best], [view(r) for r in worst]


def _invoice_line_metrics(db: Session, since: datetime) -> Tuple[int, List[Dict[str, Any]]]:
    """(kullanıcının değiştirmediği otomatik ürün eşleşmesi sayısı, en sık düzeltilen alanlar)."""
    log = models.AgentFeedbackLog
    matched, fields = 0, Counter()
    rows = db.query(log.raw_ai_output, log.user_final_output, log.error_type).filter(
        log.agent_name == AGENT_INVOICE, log.created_at >= since, log.decision.in_(("APPROVED", "CORRECTED"))
    )
    for ai, final, error_type in rows:
        corrected = (final or {}).get("corrected_fields") or []
        if error_type == "MISSED_LINE":  # ajan satırı hiç görmedi; ürün eşleşmesi hatası değildir
            fields["missed_line"] += 1
            continue
        fields.update(corrected)
        matched += (ai or {}).get("part_id") is not None and "part_id" not in corrected
    ordered = sorted(fields.items(), key=lambda f: (-f[1], f[0]))
    return matched, [{"field": f, "label": INVOICE_FIELD_LABELS.get(f, f), "count": n} for f, n in ordered]


def _sale_category_metrics(db: Session, since: datetime) -> List[Dict[str, Any]]:
    """Dönemde fiyat uygulanan veya medyan marjı devrede olan kategoriler."""
    log = models.AgentFeedbackLog
    applied = (log.agent_name == AGENT_SALE_PRICE, log.decision.in_(("APPROVED", "CORRECTED")), log.category.is_not(None))
    counts = {c: n for c, n in db.query(log.category, func.count(log.id)).filter(
        *applied, log.created_at >= since).group_by(log.category)}
    known = [c for (c,) in db.query(log.category).filter(*applied).distinct()]
    out = [
        {
            "category": category,
            "applied": counts.get(category, 0),
            "sample_count": samples,
            "median_active": margin is not None,
            "median_margin_percent": float(margin) if margin is not None else None,
        }
        for category, (margin, samples) in category_margins(db, known).items()
        if category in counts or margin is not None
    ]
    return sorted(out, key=lambda c: (-c["applied"], c["category"]))


def agent_metrics(db: Session, days: int = 7, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Son `days` günün ajan özeti. Oranlar yüzdedir (0-100); payda yoksa None.

    Yalnız sayaç, alan adı ve kategori döner; ham ajan çıktısı, ürün veya kullanıcı bilgisi dönmez.
    Site sayaçları (total_site_attempts, domain listeleri, sample_count) dönemlik değil, baştan beridir.
    """
    now = now or _now()
    since = now - timedelta(days=days)
    log = models.AgentFeedbackLog
    groups = db.query(
        log.agent_name, log.decision, log.selected_rank, func.count(log.id)
    ).filter(log.created_at >= since).group_by(log.agent_name, log.decision, log.selected_rank).all()

    def count(agent: str, *decisions: str) -> int:
        return sum(n for a, d, _r, n in groups if a == agent and (not decisions or d in decisions))

    price_total, price_ok, price_no = (count(AGENT_PRICING), count(AGENT_PRICING, "APPROVED"), count(AGENT_PRICING, "REJECTED"))
    best, worst = _domain_metrics(db, now)

    barcode_total, barcode_fixed = count(AGENT_BARCODE), count(AGENT_BARCODE, "CORRECTED")
    barcode_used = barcode_fixed + count(AGENT_BARCODE, "APPROVED")
    top1 = sum(n for a, _d, rank, n in groups if a == AGENT_BARCODE and rank == 1)

    lines_ok, lines_fixed = count(AGENT_INVOICE, "APPROVED"), count(AGENT_INVOICE, "CORRECTED")
    matched, fields = _invoice_line_metrics(db, since)

    sale_fixed = count(AGENT_SALE_PRICE, "CORRECTED")
    sale_applied = sale_fixed + count(AGENT_SALE_PRICE, "APPROVED")

    return {
        "days": days,
        "since": since.isoformat(),
        "until": now.isoformat(),
        "agents": {
            AGENT_PRICING: {
                "total_feedback": price_total,
                "total_site_attempts": int(db.query(func.sum(models.DomainReliability.total_attempts)).scalar() or 0),
                "approved": price_ok,
                "rejected": price_no,
                "no_price": count(AGENT_PRICING, "NOT_FOUND"),
                "valid_suggestion_rate": _percent(price_ok + price_no, price_total),
                "approval_rate": _percent(price_ok, price_ok + price_no),
                "rejection_rate": _percent(price_no, price_ok + price_no),
                "most_reliable_domains": best,
                "most_problematic_domains": worst,
            },
            AGENT_BARCODE: {
                "total": barcode_total,
                "top1_hits": top1,
                "top1_hit_rate": _percent(top1, barcode_total),
                "corrected": barcode_fixed,
                "correction_rate": _percent(barcode_fixed, barcode_used),
                "rejected": count(AGENT_BARCODE, "REJECTED"),
            },
            AGENT_INVOICE: {
                "total_lines": lines_ok + lines_fixed,
                "approved": lines_ok,
                "corrected": lines_fixed,
                "rejected": count(AGENT_INVOICE, "REJECTED"),
                "auto_matched": matched,
                "auto_match_rate": _percent(matched, lines_ok + lines_fixed),
                "most_corrected_fields": fields,
            },
            AGENT_SALE_PRICE: {
                "total_applied": sale_applied,
                "corrected": sale_fixed,
                "correction_rate": _percent(sale_fixed, sale_applied),
                "dismissed": count(AGENT_SALE_PRICE, "REJECTED"),
                "categories": _sale_category_metrics(db, since),
            },
        },
    }


# ---------------------------------------------------------------------------
# Teşhis özeti (GET /api/admin/agents/diagnostics)
# ---------------------------------------------------------------------------
MAX_EVIDENCE_ROWS = 20
MAX_OEM_WARNINGS = 200
OEM_ISSUE_LABELS = {
    "BARCODE_IN_OEM": "OEM alanında barkod var",
    "COMBINED_CODES": "Birden fazla kod birleşik yazılmış",
    "EMPTY_OEM": "OEM boş",
    "DUPLICATE_OEM": "Aynı OEM birden fazla kartta",
}
_EMPTY_OEM = {"", "UNKNOWN", "NONE", "NULL", "YOK", "BILINMIYOR"}


def oem_issues(oem: Optional[str], barcode: Optional[str]) -> List[str]:
    """Tek kartın OEM alanındaki sorunlar (tekrar kontrolü hariç)."""
    text = (oem or "").strip()
    code = canonical_code(text)
    if code in _EMPTY_OEM:
        return ["EMPTY_OEM"]
    issues = []
    if re.fullmatch(r"\d{13}", code) or looks_like_ean(text) or (barcode and code == canonical_code(barcode)):
        issues.append("BARCODE_IN_OEM")

    def is_code(part: str) -> bool:
        return len(part) >= 5 and bool(re.search(r"\d", part))

    # "8200 768 913" tek koddur; boşlukla ayrılanlar ancak her iki yan da uzun kodsa birleşik sayılır.
    separated = [canonical_code(p) for p in re.split(r"[/,;|+\n]", text)]
    spaced = [canonical_code(p) for p in text.split()]
    if sum(map(is_code, separated)) >= 2 or sum(1 for p in spaced if len(p) >= 7 and is_code(p)) >= 2:
        issues.append("COMBINED_CODES")
    return issues


def oem_quality_report(db: Session) -> Dict[str, Any]:
    """Aktif stok kartlarında OEM veri kirliliği (salt okunur)."""
    part = models.SparePart
    rows = (
        db.query(part.id, part.name, part.brand, part.oem_code, part.barcode)
        .filter(part.is_deleted == False)  # noqa: E712
        .order_by(part.id).all()
    )
    same: Dict[str, List[int]] = {}
    for r in rows:
        code = canonical_code(r.oem_code)
        if code not in _EMPTY_OEM:
            same.setdefault(code, []).append(r.id)
    counts: Counter = Counter()
    items = []
    for r in rows:
        issues = oem_issues(r.oem_code, r.barcode)
        others = [i for i in same.get(canonical_code(r.oem_code), []) if i != r.id]
        if others:
            issues.append("DUPLICATE_OEM")
        counts.update(issues)
        if issues:
            items.append({
                "part_id": r.id, "name": r.name, "brand": r.brand, "oem_code": r.oem_code, "barcode": r.barcode,
                "issues": issues, "duplicate_part_ids": others[:10],
            })
    # Aynı OEM'li farklı markalar olağandır; kesin hatalar listede önce gelir, boş OEM'ler en sondadır.
    order = {"BARCODE_IN_OEM": 0, "COMBINED_CODES": 0, "DUPLICATE_OEM": 1, "EMPTY_OEM": 2}
    items.sort(key=lambda i: (min(order[x] for x in i["issues"]), i["part_id"]))
    return {
        "labels": OEM_ISSUE_LABELS,
        "counts": {k: counts.get(k, 0) for k in OEM_ISSUE_LABELS},
        "total_items": len(items),
        "items": items[:MAX_OEM_WARNINGS],
    }


def _evidence_text(value: Any, limit: int) -> Optional[str]:
    text = _clip(value, 4000)  # önce temizle, sonra kırp: yarım kalan anahtar desene uymaz
    return scrub_pii(scrub_secrets(text))[:limit].strip() or None if text else None


# "Neden bulunamadı?" ayrıntısı: tarama kaydına (pending_price_approvals.raw_extracted_data) yazılan alanlar
LADDER_FIELDS = ("step", "label", "query", "grounded", "candidates", "exact", "equivalent", "anchor_rejected", "noise_filtered")
MAX_LADDER_STEPS = 10
MAX_DETAIL_DOMAINS = 30
MAX_NOT_FOUND_ROWS = 1000


def _raw_scan(raw_json: Any) -> Dict[str, Any]:
    try:
        raw = json.loads(raw_json) if raw_json else {}
    except (TypeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _dicts(value: Any, limit: int) -> List[Dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)][:limit] if isinstance(value, list) else []


def _scalar(value: Any) -> Any:
    return value if isinstance(value, (bool, int, float)) else _evidence_text(value, 60)


def _evidence_row(o: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "source_name": normalize_domain(_clip(o.get("source_name"), 200)), "price": _scalar(o.get("price")),
        "title": _evidence_text(o.get("title"), 160), "label": _scalar(o.get("label")),
        "reason": _evidence_text(o.get("reason"), 200),
    }


def scan_detail(raw_json: Any) -> Optional[Dict[str, Any]]:
    """Ürünün son taramasının ekrana/rapora verilebilir teşhisi. Eski veya bozuk kayıtta None.

    Alanlar tek tek seçilir: saklanan JSON'daki bilinmeyen anahtar, adres (URL) ve gizli değer dışarı çıkmaz.
    """
    raw = _raw_scan(raw_json)
    diag = raw.get("diagnostics") if isinstance(raw.get("diagnostics"), dict) else {}
    ladder = []
    for s in _dicts(diag.get("ladder"), MAX_LADDER_STEPS):
        row = {k: _scalar(s.get(k)) for k in LADDER_FIELDS}
        # Sorgu kendi kataloğumuzdan gelir; telefon süzgeci barkod/OEM rakamlarını bozacağı için uygulanmaz.
        row["query"] = scrub_secrets(_clip(s.get("query"), 4000))[:200] or None
        ladder.append(row)
    outcomes = diag.get("domain_outcomes") if isinstance(diag.get("domain_outcomes"), dict) else {}
    domains = {d: _scalar(o) for d, o in ((normalize_domain(k), v) for k, v in outcomes.items()) if d}
    summary = diag.get("judge_summary") if isinstance(diag.get("judge_summary"), dict) else {}
    detail = {
        "reason_code": _scalar(raw.get("reason_code")),
        "reason": _evidence_text(raw.get("reason"), 300),
        "judge_mode": _scalar(diag.get("judge_mode")),
        "judge_summary": {str(k)[:40]: v for k, v in summary.items() if isinstance(v, int)},
        "llm_unavailable": bool(diag.get("llm_unavailable")),
        "ladder": ladder,
        "domain_outcomes": dict(list(domains.items())[:MAX_DETAIL_DOMAINS]),
        "anchor_rejected": [_evidence_row(o) for o in _dicts(diag.get("anchor_rejected"), 5)],
        "rejected_samples": [_evidence_row(o) for o in _dicts(diag.get("rejected_samples"), 5)],
    }
    return detail if any(detail.values()) else None


def not_found_report(db: Session, days: int) -> Dict[str, Any]:
    """Son `days` günde fiyatı bulunamayan ürünler; ürün başına yalnız en son tarama kaydı değerlendirilir."""
    table, part = models.PendingPriceApproval, models.SparePart
    rows = (
        db.query(
            table.spare_part_id, table.part_name, table.oem_code, table.status, table.match_type,
            table.raw_extracted_data, table.created_at, part.brand, part.barcode,
        )
        .outerjoin(part, part.id == table.spare_part_id)
        .filter(table.created_at >= _now() - timedelta(days=days))
        .order_by(table.created_at.desc(), table.id.desc()).all()
    )
    seen: set = set()
    items = []
    for r in rows:
        if r.spare_part_id in seen:
            continue
        seen.add(r.spare_part_id)
        if r.status in ("NOT_FOUND", "ERROR") or r.match_type == "NOT_FOUND":
            items.append({
                "part_id": r.spare_part_id, "part_name": r.part_name, "brand": r.brand, "oem_code": r.oem_code,
                "barcode": r.barcode, "status": r.status, "scanned_at": _aware(r.created_at).isoformat(),
                "detail": r.raw_extracted_data,
            })
    total, items = len(items), items[:MAX_NOT_FOUND_ROWS]
    for i in items:
        i["detail"] = scan_detail(i["detail"])
    return {"total": total, "items": items}


def agent_diagnostics(db: Session, days: int) -> Dict[str, Any]:
    """Son `days` gündeki tarama sorunları. Her ürünün yalnız SON tarama kaydı tutulduğundan sayılar ürün bazındadır."""
    now = _now()
    since = now - timedelta(days=days)
    table, log = models.PendingPriceApproval, models.AgentFeedbackLog
    rows = (
        db.query(table.spare_part_id, table.part_name, table.oem_code, table.raw_extracted_data, table.created_at)
        .filter(table.created_at >= since).order_by(table.created_at.desc(), table.id.desc()).all()
    )
    reasons: Counter = Counter()
    judges: Counter = Counter()
    anchor: List[Dict[str, Any]] = []
    samples: List[Dict[str, Any]] = []
    unavailable = 0
    for r in rows:
        raw = _raw_scan(r.raw_extracted_data)
        if raw.get("reason_code"):
            reasons[str(raw["reason_code"])] += 1
        diag = raw.get("diagnostics")
        if not isinstance(diag, dict):
            continue
        if diag.get("judge_mode"):
            judges[str(diag["judge_mode"])] += 1
        unavailable += bool(diag.get("llm_unavailable"))
        head = {
            "part_id": r.spare_part_id, "part_name": r.part_name, "oem_code": r.oem_code,
            "scanned_at": _aware(r.created_at).isoformat(),
        }
        for target, key in ((anchor, "anchor_rejected"), (samples, "rejected_samples")):
            for o in _dicts(diag.get(key), 3):  # tek ürün listeyi doldurmasın
                if len(target) < MAX_EVIDENCE_ROWS:
                    target.append({**head, **_evidence_row(o)})
    errors = (
        db.query(log.error_type, func.count(log.id))
        .filter(log.created_at >= since, log.error_type.is_not(None)).group_by(log.error_type).all()
    )
    return {
        "days": days,
        "since": since.isoformat(),
        "until": now.isoformat(),
        "scanned_records": len(rows),
        "reason_codes": dict(reasons.most_common()),
        "error_types": dict(sorted(((e, c) for e, c in errors), key=lambda x: (-x[1], x[0]))),
        "judge_modes": dict(judges.most_common()),
        "llm_unavailable_count": unavailable,
        "anchor_rejected": anchor,
        "rejected_samples": samples,
        "oem_warnings": oem_quality_report(db),
    }
