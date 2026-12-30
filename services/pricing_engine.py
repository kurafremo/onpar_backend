"""
On-Par Enterprise ERP - Autonomous AI Pricing & Opportunity Hunter Engine
Google Shopping Konsensüs Fiyatlandırma, Sıkı Marka Doğrulaması (Strict Brand Matching),
Fiyat Güvenlik Duvarı (%15 Kuralı), Zero-Touch Manuel Onay Politikası,
Katastrofik Veri Doğrulama (>%500 Kuralı), Dry-Run Modu ve Dayanıklı Hata Yönetimi Motoru.
"""

import json
import logging
import math
import time
from collections import Counter
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Tuple
from sqlalchemy.orm import Session

import models
from config.settings import settings
from schemas.pricing import ExtractedMarketData, AgentRunSummary
from services.agent_learning import LADDER_FIELDS, MAX_DETAIL_DOMAINS, MAX_LADDER_STEPS, load_domain_health, record_scan_outcomes
from services.scraper import scraper
from services.llm_extractor import llm_extractor, check_brand_compatibility
from services.notification_service import send_b2b_push_notification, send_telegram_message
from services.structured_logger import agent_logger, AgentStructuredAudit

logger = logging.getLogger("onpar_pricing_engine")

# ±%50'den büyük sapma "Yüksek Sapma" (is_outlier) sayılır; toplu onayda açık onay ister.
OUTLIER_DEVIATION_PERCENT = 50.0


def is_outlier_change(current_price: Any, new_price: Any) -> bool:
    cur = float(models.to_decimal(current_price))
    if cur <= 0.0:
        return False
    return abs(calculate_price_change_percent(cur, new_price)) > OUTLIER_DEVIATION_PERCENT


def get_utc_now():
    return datetime.now(timezone.utc)


def calculate_price_change_percent(current_price: Any, new_price: Any) -> float:
    """Yüzdesel fiyat değişim oranını hesaplar (Decimal/float uyumlu)."""
    cur = float(models.to_decimal(current_price))
    nxt = float(models.to_decimal(new_price))
    if cur <= 0.0:
        return 100.0 if nxt > 0 else 0.0
    return ((nxt - cur) / cur) * 100.0


def validate_scraped_price_data(
    catalog_price: float,
    market_data: ExtractedMarketData,
    catalog_brand: Optional[str] = None,
    max_deviation_pct: Optional[float] = None,
    min_drop_pct: Optional[float] = None
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    KATASTROFİK VERİ GÜVENLİK DUVARI (SANITY CHECK) & ZERO-TOUCH ONAY KONTROLÜ:
    Çekilen veriyi veritabanı hazırlık aşamasından önce sıkı kurallarla denetler.

    Kontroller:
    0. Sıkı Marka Eşleştirmesi (Strict Brand Matching):
       Katalogdaki marka ile webden tespit edilen marka uyuşmuyorsa BRAND_MISMATCH bayrağı açılır ve veri reddedilir.
    1. Fiyat null, <= 0, NaN veya sonsuz mu?
    2. Aşırı fiyat sıçraması (> %500) var mı? (Örn: 200 TL'lik balata yerine 50.000 TL telefon no veya takım parça çekilmesi)
    3. Aşırı fiyat düşüşü (> %85) var mı? (Örn: 5.000 TL'lik marş motoru yerine 15 TL'lik civata/aksesuar çekilmesi)
    4. Master Manual Approval (Zero-Touch Policy):
       settings.REQUIRE_MANUAL_APPROVAL_FOR_ALL == True ise status = "MANUAL_REVIEW_NEEDED" döner.
    
    Dönüş: (is_valid, status/rejection_reason, details)
    """
    max_dev = max_deviation_pct if max_deviation_pct is not None else settings.MAX_PRICE_DEVIATION_PERCENT
    min_drop = min_drop_pct if min_drop_pct is not None else settings.MIN_PRICE_DROP_PERCENT

    # -------------------------------------------------------------------------
    # 0. SIKI MARKA DOĞRULAMASI (STRICT BRAND MATCHING)
    # -------------------------------------------------------------------------
    detected_brand = market_data.brand_detected or market_data.brand

    if market_data.validation_error == "BRAND_MISMATCH" or market_data.brand_match is False:
        return False, "BRAND_MISMATCH", {
            "note": f"Marka uyuşmazlığı tespit edildi: Katalog markası '{catalog_brand}', çekilen ürün markası '{detected_brand}'. Ürün elendi.",
            "catalog_brand": catalog_brand,
            "detected_brand": detected_brand,
            "price": market_data.price
        }

    if catalog_brand and catalog_brand.strip():
        is_compat, compat_msg = check_brand_compatibility(catalog_brand, detected_brand)
        if not is_compat:
            return False, "BRAND_MISMATCH", {
                "note": f"Marka uyuşmazlığı: Katalog markası '{catalog_brand}' ile çekilen marka '{detected_brand}' uyuşmuyor. Ürün elendi.",
                "catalog_brand": catalog_brand,
                "detected_brand": detected_brand,
                "price": market_data.price
            }

    price = market_data.price

    # -------------------------------------------------------------------------
    # 1. Temel Sayısal Doğrulama
    # -------------------------------------------------------------------------
    if price is None or price <= 0.0:
        return False, "PRICE_ZERO_OR_NULL", {
            "note": "Çekilen fiyat 0 veya tanımsız (ürün bulunamadı / stok dışı).",
            "price": price
        }

    if math.isnan(price) or math.isinf(price):
        return False, "PRICE_NAN_OR_INF", {
            "note": "Fiyat sayısal geçerlilik taşımıyor (NaN/Inf).",
            "price": price
        }

    # -------------------------------------------------------------------------
    # 2. Katalog Fiyatı Mevcutsa Sapma (Outlier) Kontrolleri
    # -------------------------------------------------------------------------
    if catalog_price > 0.0:
        change_pct = calculate_price_change_percent(catalog_price, price)

        # A) Aşırı Yükseliş Sıçraması (> %500)
        if change_pct > max_dev:
            return False, "CATASTROPHIC_PRICE_SPIKE", {
                "note": f"Fiyat değişimi (%{change_pct:+.1f}) kabul edilebilir %{max_dev} tavanını aştı! Hatalı veri veya yanlış ürün eşleşmesi.",
                "catalog_price": catalog_price,
                "scraped_price": price,
                "change_percent": round(change_pct, 2),
                "threshold": max_dev
            }

        # B) Aşırı Düşüş Sıçraması (> %85 Düşüş)
        if change_pct < -min_drop:
            return False, "CATASTROPHIC_PRICE_DROP", {
                "note": f"Fiyat düşüşü (%{change_pct:+.1f}) %{min_drop} tabanını aştı. Yanlış ürün, aksesuar veya nakliye ücreti çekilme şüphesi.",
                "catalog_price": catalog_price,
                "scraped_price": price,
                "change_percent": round(change_pct, 2),
                "threshold": min_drop
            }

    # -------------------------------------------------------------------------
    # 3. MASTER MANUAL APPROVAL WORKFLOW (ZERO-TOUCH POLICY)
    # -------------------------------------------------------------------------
    if settings.REQUIRE_MANUAL_APPROVAL_FOR_ALL:
        return True, "MANUAL_REVIEW_NEEDED", {
            "note": "Zero-Touch Politikası: Veri güvenlik doğrulamalarından geçti. Yönetici onayına sunulacak.",
            "catalog_price": catalog_price,
            "scraped_price": price,
            "proposed_buy_price": price
        }

    return True, "VALID", {
        "note": "Veri güvenlik doğrulamalarından başarıyla geçti.",
        "catalog_price": catalog_price,
        "scraped_price": price
    }



def research_diagnostics(research: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Araştırma sonucundan kalıcı teşhis özeti. Adres (URL) ve ham yanıt saklanmaz."""
    if not research:
        return None
    return {
        "judge_mode": research.get("judge_mode"),
        "llm_unavailable": bool(research.get("llm_unavailable")),
        "judge_summary": research.get("judge_summary") or {},
        "ladder": [{k: s.get(k) for k in LADDER_FIELDS} for s in (research.get("ladder") or [])[:MAX_LADDER_STEPS]],
        "domain_outcomes": dict(list((research.get("domain_outcomes") or {}).items())[:MAX_DETAIL_DOMAINS]),
        "anchor_rejected": [
            {k: o.get(k) for k in ("source_name", "price", "reason")} for o in (research.get("anchor_rejected") or [])[:5]
        ],
        "rejected_samples": [
            {k: o.get(k) for k in ("title", "price", "label", "reason", "source_name")}
            for o in (research.get("rejected_samples") or [])[:5]
        ],
    }


def build_market_data_from_consensus(
    consensus: Dict[str, Any], oem_code: Optional[str], part_name: Optional[str], brand: Optional[str]
) -> Optional[ExtractedMarketData]:
    """market_price_agent sonucunu (Min/Medyan/Max + kaynaklar) ExtractedMarketData'ya çevirir."""
    median = consensus.get("median")
    if not median:
        return None
    try:
        if float(median) <= 0:
            return None
    except (TypeError, ValueError):
        return None
    sources = consensus.get("sources") or []
    nearest = min(sources, key=lambda s: abs(float(s.get("price") or 0) - float(median))) if sources else {}
    names = sorted({str(s.get("source_name")) for s in sources if s.get("source_name")})
    return ExtractedMarketData(
        oem_code=oem_code or "UNKNOWN",
        part_name=part_name,
        brand=brand,
        price=float(median),
        source_site=f"{len(names)} kaynak: " + ", ".join(names[:4]) if names else "MultiTierAgent",
        source_url=nearest.get("url"),
        notes=f"{consensus.get('source_count') or len(names)} kaynak • Min {consensus.get('min')} / Medyan {median} / Max {consensus.get('max')} TL",
        brand_match=True,
        extracted_prices=[float(s.get("price")) for s in sources if s.get("price")],
        median_price=float(median),
        min_price=consensus.get("min"),
        max_price=consensus.get("max"),
        source_count=consensus.get("source_count"),
        price_sources=sources,
        tiers_used=consensus.get("tiers_used"),
        confidence_score=consensus.get("confidence_score"),
        source_name=nearest.get("source_name"),
        raw_matched_title=nearest.get("title"),
        # Türkiye'de perakende TL ilan fiyatları KDV dahil yayımlanır (Fiyat Etiketi Yönetmeliği).
        vat_included=True,
        match_type=consensus.get("match_type"),
        diagnostics=research_diagnostics(consensus),
    )

class PricingAgentEngine:
    """
    Otonom Fiyatlandırma, Fırsat Avcısı, Sıkı Marka Eşleştirmeli ve
    Zero-Touch Güvenlik Duvarı Motoru.
    """

    def __init__(self):
        self.guardrail_percent = settings.PRICE_GUARDRAIL_PERCENT
        self.opportunity_threshold = settings.OPPORTUNITY_DISCOUNT_THRESHOLD_PERCENT
        self.max_parts_per_run = settings.MAX_PARTS_PER_RUN

    def get_parts_for_inspection(
        self,
        db: Session,
        limit: Optional[int] = None,
        oem_filter: Optional[str] = None
    ) -> List[models.SparePart]:
        """Taranacak OEM kodlu veya parça adı tanımlı parçaları getirir."""
        scan_limit = limit or self.max_parts_per_run
        query = (
            db.query(models.SparePart)
            .filter(
                models.SparePart.is_deleted == False,
                (
                    (models.SparePart.oem_code.isnot(None) & (models.SparePart.oem_code != "")) |
                    (models.SparePart.name.isnot(None) & (models.SparePart.name != ""))
                )
            )
        )
        if oem_filter:
            query = query.filter(models.SparePart.oem_code == oem_filter.strip())

        return (
            query.order_by(models.SparePart.updated_at.asc())
            .limit(scan_limit)
            .all()
        )

    async def evaluate_market_data(
        self,
        db: Session,
        part: models.SparePart,
        market_data: ExtractedMarketData,
        dry_run: bool = False
    ) -> Dict[str, Any]:
        """
        Piyasa verisini değerlendirir:
        1. Katastrofik Veri Güvenlik Duvarı & Sıkı Marka Eşleştirmesi (Strict Brand Matching)
        2. Fırsat Ürünü (Opportunity) tespiti
        3. Zero-Touch Politikası: REQUIRE_MANUAL_APPROVAL_FOR_ALL == True ise
           KESİNLİKLE part.buy_price = new_price YAPILMAZ!
           Yalnızca part.proposed_buy_price = new_price ve part.needs_manual_review = True atanır.
        4. Dry-Run modunda veritabanı mutasyonlarını engeller.
        """
        result = {
            "part_id": part.id,
            "oem_code": part.oem_code,
            "part_name": part.name,
            "brand": part.brand,
            "action_taken": "NONE",
            "is_opportunity": False,
            "change_percent": 0.0,
            "old_price": part.buy_price,
            "new_price": market_data.price,
            "proposed_buy_price": None,
            "dry_run": dry_run,
            "note": ""
        }

        current_price = float(models.to_decimal(part.buy_price))
        result["old_price"] = current_price

        # ---------------------------------------------------------
        # ADIM 0: SIKI KATASTROFİK VERİ & MARKA DOĞRULAMA (SANITY CHECKS)
        # ---------------------------------------------------------
        is_valid, validation_status, val_details = validate_scraped_price_data(
            catalog_price=current_price,
            market_data=market_data,
            catalog_brand=part.brand
        )

        if not is_valid:
            result["action_taken"] = "VALIDATION_REJECTED"
            result["validation_reason"] = validation_status
            result["note"] = val_details.get("note", "Doğrulama başarısız")

            AgentStructuredAudit.validation_failed(
                oem_code=part.oem_code,
                catalog_price=current_price,
                scraped_price=market_data.price,
                reason=validation_status,
                diff_percent=val_details.get("change_percent")
            )
            return result

        new_price = market_data.price
        change_pct = calculate_price_change_percent(current_price, new_price)
        abs_change_pct = abs(change_pct)
        result["change_percent"] = change_pct

        AgentStructuredAudit.price_parsed(
            oem_code=part.oem_code,
            price=new_price,
            currency=market_data.currency,
            in_stock=market_data.in_stock,
            source_site=market_data.source_site or "GoogleShopping",
            source_url=market_data.source_url or "",
            dry_run=dry_run
        )

        # ---------------------------------------------------------
        # ADIM 1: FIRSAT ÜRÜNÜ (OPPORTUNITY HUNTER) KONTROLÜ
        # ---------------------------------------------------------
        is_opportunity_detected = False
        discount_rate = 0.0

        if market_data.in_stock:
            if market_data.is_discounted and market_data.discount_percentage:
                discount_rate = market_data.discount_percentage
                if discount_rate >= self.opportunity_threshold:
                    is_opportunity_detected = True
            elif current_price > 0 and new_price <= (current_price * (1.0 - (self.opportunity_threshold / 100.0))):
                discount_rate = ((current_price - new_price) / current_price) * 100.0
                is_opportunity_detected = True

        if is_opportunity_detected:
            result["is_opportunity"] = True
            result["discount_rate"] = round(discount_rate, 2)
            if not dry_run:
                self._handle_opportunity(
                    db=db,
                    part=part,
                    market_data=market_data,
                    discount_rate=discount_rate,
                    reference_price=current_price
                )
            else:
                agent_logger.info(f"[DRY-RUN] Fırsat Ürünü tespit edildi: {part.name} (%{discount_rate:.1f} indirim). DB'ye yazılmadı.")

        # ---------------------------------------------------------
        # ADIM 2: MASTER MANUAL APPROVAL WORKFLOW (ZERO-TOUCH POLICY)
        # ---------------------------------------------------------
        if settings.REQUIRE_MANUAL_APPROVAL_FOR_ALL or validation_status == "MANUAL_REVIEW_NEEDED":
            # KRİTİK ŞART: Ajanın part.buy_price = new_price yapması KESİNLİKLE YASAKTIR!
            # Yalnızca proposed_buy_price = new_price ve needs_manual_review = True güncellenir.
            result["action_taken"] = "MANUAL_REVIEW_NEEDED" if not dry_run else "DRY_RUN_MANUAL_REVIEW_SIMULATED"
            result["proposed_buy_price"] = new_price
            result["note"] = (
                f"Zero-Touch Politikası: Fiyat değişimi (%{change_pct:+.1f}). "
                f"Önerilen fiyat ({new_price:.2f} TL) kaydedildi. Yönetici onayı (needs_manual_review) bekleniyor."
            )

            if not dry_run:
                part.proposed_buy_price = new_price
                part.needs_manual_review = True
                part.updated_at = get_utc_now()

                # Onay tablosunu da senkronize et
                self._handle_pending_approval(
                    db=db,
                    part=part,
                    market_data=market_data,
                    current_price=current_price,
                    new_price=new_price,
                    change_pct=change_pct
                )
                self._log_audit(
                    db=db,
                    action="MANUAL_REVIEW_FLAGGED",
                    entity_id=part.id,
                    details={
                        "oem_code": part.oem_code,
                        "brand": part.brand,
                        "current_buy_price": current_price,
                        "proposed_buy_price": new_price,
                        "change_percentage": round(change_pct, 2),
                        "source": market_data.source_site,
                        "policy": "ZERO_TOUCH_REQUIRE_MANUAL_APPROVAL"
                    }
                )
                db.commit()
            else:
                result["note"] += " (DRY-RUN: DB değişmedi, manuel inceleme simüle edildi)"

        elif current_price > 0.0 and abs_change_pct > self.guardrail_percent:
            # Fallback (REQUIRE_MANUAL_APPROVAL_FOR_ALL False ise %15 kuralı)
            result["action_taken"] = "PENDING_APPROVAL_CREATED" if not dry_run else "DRY_RUN_PENDING_APPROVAL_SIMULATED"
            result["proposed_buy_price"] = new_price
            result["note"] = f"Fiyat değişimi (%{change_pct:+.1f}) %{self.guardrail_percent} eşiğini aştı. Patron onayına sunuldu."

            if not dry_run:
                part.proposed_buy_price = new_price
                part.needs_manual_review = True
                part.updated_at = get_utc_now()
                self._handle_pending_approval(
                    db=db,
                    part=part,
                    market_data=market_data,
                    current_price=current_price,
                    new_price=new_price,
                    change_pct=change_pct
                )
            else:
                result["note"] += " (DRY-RUN: Onay kaydı simüle edildi, DB değişmedi)"

        else:
            # Güvenli Otomatik Güncelleme (SADECE REQUIRE_MANUAL_APPROVAL_FOR_ALL == False ise)
            old_buy_price = float(models.to_decimal(part.buy_price))
            current_sell_raw = getattr(part, "sell_price", None)
            current_sell = float(models.to_decimal(current_sell_raw)) if current_sell_raw is not None else None
            if current_sell is not None and old_buy_price > 0:
                markup = current_sell / old_buy_price
            else:
                markup = 1.3
            new_sell_price = round(new_price * markup, 2)
            result["new_sell_price"] = new_sell_price

            if not dry_run:
                part.buy_price = new_price
                part.needs_manual_review = False
                part.proposed_buy_price = None
                part.updated_at = get_utc_now()

                self._log_audit(
                    db=db,
                    action="AUTO_PRICE_UPDATED",
                    entity_id=part.id,
                    details={
                        "oem_code": part.oem_code,
                        "brand": part.brand,
                        "old_buy_price": old_buy_price,
                        "new_buy_price": new_price,
                        "change_percentage": round(change_pct, 2),
                        "source": market_data.source_site
                    }
                )
                db.commit()
                result["action_taken"] = "AUTO_UPDATED"
                result["note"] = f"Fiyat güvenli aralıkta (%{change_pct:+.1f}) güncellendi: {old_buy_price} TL -> {new_price} TL"
            else:
                result["action_taken"] = "DRY_RUN_AUTO_UPDATE_SIMULATED"
                result["note"] = f"[DRY-RUN] Fiyat güvenli aralıkta (%{change_pct:+.1f}). Simüle edildi: {old_buy_price} TL -> {new_price} TL (DB değişmedi)"

        AgentStructuredAudit.action_decided(
            oem_code=part.oem_code,
            action=result["action_taken"],
            note=result["note"],
            dry_run=dry_run,
            old_price=current_price,
            new_price=new_price
        )

        return result

    def _handle_pending_approval(
        self,
        db: Session,
        part: models.SparePart,
        market_data: ExtractedMarketData,
        current_price: float,
        new_price: float,
        change_pct: float
    ):
        """Onay bekleyen fiyat kaydını pending_price_approvals tablosuna yazar veya günceller.

        new_price None / <= 0 / NaN ise kayıt ASLA 'PENDING' olmaz; NOT_FOUND'a düşer.
        """
        try:
            price_ok = new_price is not None and math.isfinite(float(new_price)) and float(new_price) > 0.0
        except (TypeError, ValueError):
            price_ok = False
        if not price_ok:
            self._handle_not_found_approval(
                db=db, part=part, source_site=market_data.source_site, source_url=market_data.source_url,
                reason_detail="Fiyat 0 veya tanımsız",
            )
            return
        evidence = {
            "confidence_score": market_data.confidence_score,
            "source_name": market_data.source_name,
            "raw_matched_title": (market_data.raw_matched_title or None),
            "vat_included": market_data.vat_included,
            "fetched_at": get_utc_now(),
            "is_outlier": is_outlier_change(current_price, new_price),
            "match_type": market_data.match_type,
        }
        existing_approval = (
            db.query(models.PendingPriceApproval)
            .filter(
                models.PendingPriceApproval.spare_part_id == part.id,
                models.PendingPriceApproval.status == "PENDING"
            )
            .first()
        )

        note_text = f"Piyasa taramasında %{change_pct:+.1f} değişim saptandı. Kaynak: {market_data.source_site or 'GoogleShopping'}"

        if existing_approval:
            existing_approval.current_price = current_price
            existing_approval.market_price = new_price
            existing_approval.change_percentage = round(change_pct, 2)
            existing_approval.source_site = market_data.source_site
            existing_approval.source_url = market_data.source_url
            existing_approval.note = note_text
            existing_approval.raw_extracted_data = json.dumps(market_data.model_dump(), ensure_ascii=False)
            existing_approval.created_at = get_utc_now()
            for k, v in evidence.items():
                setattr(existing_approval, k, v)
        else:
            new_approval = models.PendingPriceApproval(
                spare_part_id=part.id,
                oem_code=part.oem_code,
                part_name=part.name,
                current_price=current_price,
                market_price=new_price,
                price_type="buy",
                change_percentage=round(change_pct, 2),
                source_site=market_data.source_site,
                source_url=market_data.source_url,
                status="PENDING",
                note=note_text,
                raw_extracted_data=json.dumps(market_data.model_dump(), ensure_ascii=False),
                created_at=get_utc_now(),
                **evidence,
            )
            db.add(new_approval)

        self._log_audit(
            db=db,
            action="PRICE_GUARDRAIL_TRIGGERED",
            entity_id=part.id,
            details={
                "oem_code": part.oem_code,
                "brand": part.brand,
                "current_price": current_price,
                "market_price": new_price,
                "change_percentage": round(change_pct, 2)
            }
        )
        db.commit()

        # Bildirim gönder
        try:
            send_b2b_push_notification(
                title="⚠️ Fiyat İnceleme Onayı Bekleniyor",
                body=f"{part.name} ({part.brand or ''} - {part.oem_code or ''}) için yeni fiyat önerisi: {new_price:.2f} TL (Mevcut: {current_price:.2f} TL).",
                data={"type": "PRICE_APPROVAL", "part_id": part.id}
            )
        except Exception as push_err:
            logger.warning(f"Push bildirim iletilemedi: {push_err}")

    def _handle_not_found_approval(
        self,
        db: Session,
        part: models.SparePart,
        source_site: Optional[str] = "GoogleShopping",
        source_url: Optional[str] = None,
        reason_detail: Optional[str] = None,
        status: str = "NOT_FOUND",
        reason_code: Optional[str] = None,
        research: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        GÖREV 2: Bulunamayan veya fiyat çekilemeyen ürünleri sessizce atlamak yerine
        PendingPriceApproval tablosuna status='NOT_FOUND' ve 'Fiyat Bulunamadı - Manuel İnceleme'
        notuyla kaydeder ve standart işlem özeti sözlüğünü döndürür.
        """
        current_price = (
            float(models.to_decimal(part.buy_price))
            if part.buy_price is not None
            else 0.0
        )
        status = "ERROR" if status == "ERROR" else "NOT_FOUND"
        base_note = "Tarama Hatası - Manuel İnceleme" if status == "ERROR" else "Fiyat Bulunamadı - Manuel İnceleme"
        note_text = base_note
        if reason_detail:
            note_text = f"{base_note} ({reason_detail[:300]})"

        effective_source = source_site or "GoogleShopping"
        result: Dict[str, Any] = {
            "part_id": part.id,
            "oem_code": part.oem_code,
            "part_name": part.name,
            "brand": part.brand,
            "action_taken": status,
            "status": status,
            "old_price": current_price or 0.0,
            "new_price": 0.0,
            "proposed_buy_price": None,
            "source_site": effective_source,
            "source_url": source_url,
            "note": note_text,
        }

        part.needs_manual_review = True
        part.updated_at = get_utc_now()

        existing_approval = (
            db.query(models.PendingPriceApproval)
            .filter(
                models.PendingPriceApproval.spare_part_id == part.id,
                models.PendingPriceApproval.status.in_(["PENDING", "NOT_FOUND", "ERROR"])
            )
            .first()
        )

        raw_payload = json.dumps({
            "oem_code": part.oem_code,
            "part_name": part.name,
            "brand": part.brand,
            "status": status,
            "reason_code": reason_code,
            # Araştırmanın kendi gerekçesi yalnız aynı nedene aitse yazılır (ör. ERROR kaydında yanıltmasın)
            "reason": (research or {}).get("reason") if (research or {}).get("reason_code") == reason_code else reason_detail,
            "note": note_text,
            "diagnostics": research_diagnostics(research),
        }, ensure_ascii=False)
        no_evidence = {
            "confidence_score": 0, "source_name": None, "raw_matched_title": None, "vat_included": None,
            "fetched_at": get_utc_now(), "is_outlier": False, "match_type": "NOT_FOUND",
        }

        if existing_approval:
            existing_approval.current_price = current_price
            existing_approval.market_price = 0.0
            existing_approval.change_percentage = 0.0
            existing_approval.source_site = effective_source
            existing_approval.source_url = source_url
            existing_approval.status = status
            existing_approval.note = note_text
            existing_approval.raw_extracted_data = raw_payload
            existing_approval.created_at = get_utc_now()
            for k, v in no_evidence.items():
                setattr(existing_approval, k, v)
        else:
            new_approval = models.PendingPriceApproval(
                spare_part_id=part.id,
                oem_code=part.oem_code,
                part_name=part.name,
                current_price=current_price,
                market_price=0.0,
                price_type="buy",
                change_percentage=0.0,
                source_site=effective_source,
                source_url=source_url,
                status=status,
                note=note_text,
                raw_extracted_data=raw_payload,
                created_at=get_utc_now(),
                **no_evidence,
            )
            db.add(new_approval)

        self._log_audit(
            db=db,
            action="PRICE_NOT_FOUND_LOGGED" if status == "NOT_FOUND" else "PRICE_SCAN_ERROR_LOGGED",
            entity_id=part.id,
            details={
                "oem_code": part.oem_code,
                "brand": part.brand,
                "current_price": current_price,
                "status": status,
                "reason_code": reason_code,
                "note": note_text
            }
        )
        db.commit()
        return result

    def _handle_opportunity(
        self,
        db: Session,
        part: models.SparePart,
        market_data: ExtractedMarketData,
        discount_rate: float,
        reference_price: float
    ):
        """Fırsat ürününü opportunity_products tablosuna işler ve ana tabloda işaretler."""
        part.is_opportunity = True

        existing_opp = (
            db.query(models.OpportunityProduct)
            .filter(
                models.OpportunityProduct.spare_part_id == part.id,
                models.OpportunityProduct.is_active == True
            )
            .first()
        )

        details_text = f"Piyasa/Tedarikçi fiyatı ({market_data.price:.2f} TL), normal referans alış fiyatından ({reference_price:.2f} TL) %{discount_rate:.1f} daha uygun!"

        if existing_opp:
            existing_opp.market_price = market_data.price
            existing_opp.reference_price = reference_price
            existing_opp.discount_percentage = round(discount_rate, 2)
            existing_opp.source_site = market_data.source_site
            existing_opp.source_url = market_data.source_url
            existing_opp.stock_status = market_data.stock_status or "Stokta Var"
            existing_opp.details = details_text
            existing_opp.updated_at = get_utc_now()
        else:
            new_opp = models.OpportunityProduct(
                spare_part_id=part.id,
                oem_code=part.oem_code,
                part_name=part.name,
                brand=market_data.brand or part.brand,
                market_price=market_data.price,
                reference_price=reference_price,
                discount_percentage=round(discount_rate, 2),
                source_site=market_data.source_site,
                source_url=market_data.source_url,
                stock_status=market_data.stock_status or "Stokta Var",
                status="Sipariş Verilebilir",
                is_active=True,
                details=details_text,
                created_at=get_utc_now(),
                updated_at=get_utc_now()
            )
            db.add(new_opp)

        self._log_audit(
            db=db,
            action="OPPORTUNITY_DETECTED",
            entity_id=part.id,
            details={
                "oem_code": part.oem_code,
                "part_name": part.name,
                "opportunity_price": market_data.price,
                "reference_price": reference_price,
                "discount_percentage": round(discount_rate, 2)
            }
        )
        db.commit()

        try:
            send_b2b_push_notification(
                title="🔥 FIRSAT ÜRÜNÜ YAKALANDI!",
                body=f"{part.name} parçası %{discount_rate:.1f} avantajlı fiyattan ({market_data.price:.2f} TL) stokta! Hemen sipariş verilebilir.",
                data={"type": "OPPORTUNITY_ALERT", "part_id": part.id, "oem_code": part.oem_code}
            )
        except Exception as push_err:
            logger.warning(f"Fırsat push bildirimi hatası: {push_err}")

    def _scan_report_entry(
        self,
        db: Session,
        part: models.SparePart,
        research: Optional[Dict[str, Any]],
        validation_note: Optional[str] = None,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        """"Neden bulunamadı?" teşhis satırı (toplu tarama raporu)."""
        from services.market_price_agent import MATCH_TYPE_LABELS

        r = research or {}
        match_type = r.get("match_type") or "NOT_FOUND"
        entry: Dict[str, Any] = {
            "part_id": part.id,
            "name": part.name,
            "brand": part.brand,
            "oem_code": part.oem_code,
            "barcode": part.barcode,
            "buy_price": float(models.to_decimal(part.buy_price)),
            "match_type": match_type,
            "match_label": MATCH_TYPE_LABELS.get(match_type, match_type),
            "reason_code": r.get("reason_code"),
            "reason": r.get("reason"),
            "median": r.get("median"),
            "min": r.get("min"),
            "max": r.get("max"),
            "source_count": r.get("source_count") or 0,
            "raw_offer_count": r.get("raw_offer_count") or 0,
            "judge_summary": r.get("judge_summary") or {},
            "judge_mode": r.get("judge_mode"),
            "llm_unavailable": bool(r.get("llm_unavailable")),
            "ladder": r.get("ladder") or [],
            "domain_outcomes": r.get("domain_outcomes") or {},
            "equivalent_median": (r.get("equivalent_reference") or {}).get("median"),
        }
        if match_type == "NOT_FOUND":
            try:
                from services.supplier_price_list import latest_supplier_reference

                ref = latest_supplier_reference(db, part)
            except Exception:
                ref = None
            if ref:
                entry.update({
                    "match_type": "SUPPLIER_LIST",
                    "match_label": MATCH_TYPE_LABELS["SUPPLIER_LIST"],
                    "supplier_price": ref["buy_price"],
                    "supplier_name": ref["supplier_name"],
                })
        if validation_note:
            entry["reason"] = f"Güvenlik duvarı reddetti: {validation_note}"
            entry["reason_code"] = "VALIDATION_REJECTED"
        if error:
            entry["reason"] = f"Beklenmedik hata: {error[:160]}"
            entry["reason_code"] = "ERROR"
        if not entry["reason"] and entry["match_type"] == "NOT_FOUND":
            entry["reason"] = "Güncel TL ilan bulunamadı"
            entry["reason_code"] = "NO_LISTINGS"
        return entry

    def _append_scan_report(self, summary_data: Dict[str, Any], entry: Dict[str, Any]) -> None:
        summary_data["scan_report"].append(entry)
        if entry.get("reason_code"):
            agent_logger.info(
                f"[TARAMA] part_id={entry['part_id']} OEM={entry['oem_code'] or '-'} "
                f"reason_code={entry['reason_code']} neden={entry['reason']}"
            )

    def _record_domains(self, db: Session, research: Optional[Dict[str, Any]]) -> None:
        """Denenen domain sayaçlarını yazar; hata taramayı durdurmaz."""
        outcomes = (research or {}).get("domain_outcomes")
        if not outcomes:
            return
        try:
            record_scan_outcomes(db, outcomes)
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning(f"Domain güvenilirlik sayaçları yazılamadı: {exc}")

    def _log_audit(self, db: Session, action: str, entity_id: int, details: Any):
        """AuditLog tablosuna kayıt oluşturur."""
        try:
            details_str = json.dumps(details, ensure_ascii=False) if isinstance(details, (dict, list)) else str(details)
            log_entry = models.AuditLog(
                user_id=None,
                action=action,
                entity_name="spare_parts",
                entity_id=entity_id,
                details=details_str,
                ip_address="autonomous_ai_agent"
            )
            db.add(log_entry)
        except Exception as e:
            logger.warning(f"Audit log kaydedilemedi: {e}")

    async def run_full_scan_cycle(
        self,
        db: Session,
        limit: Optional[int] = None,
        dry_run: Optional[bool] = None,
        oem_filter: Optional[str] = None
    ) -> AgentRunSummary:
        """
        Tam bir otonom tarama döngüsünü yürütür:
        1. Yasal uyumlu fiyat ajanı (market_price_agent) ile satıcı tekliflerini toplar.
        2. Ortanca (Median) konsensüs fiyatını hesaplar.
        3. Strict Brand Matching (Katalog marka doğrulaması) uygular.
        4. Zero-Touch Onay Politikası ile veritabanı güvenliğini sağlar (part.buy_price asla doğrudan ezilmez).
        """
        start_time = time.time()
        is_dry_run = dry_run if dry_run is not None else settings.AGENT_DRY_RUN

        parts = self.get_parts_for_inspection(db, limit=limit, oem_filter=oem_filter)
        total_parts = len(parts)

        summary_data = {
            "total_scanned": 0,
            "auto_updated": 0,
            "approvals_created": 0,
            "opportunities_found": 0,
            "validation_rejected": 0,
            "not_found": 0,
            "error_count": 0,
            "errors": [],
            "updated_items": [],
            "opportunity_details": [],
            "validation_rejected_items": [],
            "scan_report": []
        }

        mode_badge = "[DRY-RUN (TEST)]" if is_dry_run else "[PRODUCTION]"
        policy_badge = "[ZERO-TOUCH APPROVALS]" if settings.REQUIRE_MANUAL_APPROVAL_FOR_ALL else "[GUARDRAILS]"
        agent_logger.info(f"{mode_badge} {policy_badge} Otonom Fiyat Ajanı tarama döngüsü başladı. Hedef parça adedi: {total_parts}")

        for index, part in enumerate(parts, 1):
            summary_data["total_scanned"] += 1
            oem = part.oem_code or "UNKNOWN"
            brand = part.brand or "UNKNOWN"

            research = None
            validation_note = None
            try:
                agent_logger.info(f"👉 [{index}/{total_parts}] Parça İnceleniyor: {part.name} (Marka: {brand}, OEM: {oem}, Mevcut Alış: {part.buy_price} TL)")

                if settings.TELEGRAM_NOTIFY_PER_PRODUCT:
                    try:
                        prefix = "🧪 [TEST] " if is_dry_run else ""
                        send_telegram_message(
                            f"{prefix}🔍 <b>[{index}/{total_parts}]</b> İnceleniyor:\n<b>{part.name}</b>\nMarka: <code>{brand}</code> | OEM: <code>{oem}</code>\nMevcut Alış: {part.buy_price} TL"
                        )
                    except Exception as tg_err:
                        logger.warning(f"Telegram ürün bildirimi iletilemedi: {tg_err}")

                # 1. Scraper ile Google Shopping tara (Marka ve OEM birlikte iletilir)
                scraped_results = await scraper.scrape_oem(
                    oem_code=oem,
                    brand=part.brand,
                    part_name=part.name,
                    buy_price=float(models.to_decimal(part.buy_price)),
                    barcode=part.barcode,
                    category=part.category,
                    vehicle=part.compatible_vehicles or part.model,
                    domain_health=load_domain_health(db),
                )
                research = next((r.get("research") for r in scraped_results or [] if r.get("research")), None)
                if not is_dry_run:
                    self._record_domains(db, research)
                if not scraped_results:
                    logger.warning(f"OEM: {oem} için hiçbir kaynak yanıt vermedi. NOT_FOUND olarak işaretleniyor.")
                    if not is_dry_run:
                        self._handle_not_found_approval(
                            db=db,
                            part=part,
                            source_site="GoogleShopping",
                            source_url=None,
                            reason_detail="Hiçbir kaynak yanıt vermedi",
                            reason_code="NO_LISTINGS",
                            research=research,
                        )
                    summary_data["not_found"] += 1
                    self._append_scan_report(summary_data, self._scan_report_entry(db, part, research))
                    continue

                processed_for_part = False
                last_source_site = "GoogleShopping"
                last_source_url = None
                last_failure_reason = None

                for scrap_item in scraped_results:
                    last_source_site = scrap_item.get("source_site") or last_source_site
                    last_source_url = scrap_item.get("source_url") or last_source_url

                    if scrap_item.get("anti_bot_detected"):
                        last_failure_reason = "CAPTCHA/ANTIBOT_BLOCK"

                    consensus = scrap_item.get("consensus")
                    raw_content = scrap_item.get("raw_content", "")
                    if consensus:
                        # Çok katmanlı ajan doğrulanmış Min/Medyan/Max üretti: LLM'e gerek yok.
                        extracted_data = build_market_data_from_consensus(
                            consensus=consensus, oem_code=oem, part_name=part.name, brand=part.brand
                        )
                    elif not raw_content:
                        if not last_failure_reason:
                            last_failure_reason = scrap_item.get("error") or "İçerik boş döndü"
                        continue
                    else:
                        extracted_data = None

                    # 2. LLM ile ayıkla ve Pydantic ile doğrula (Ortanca fiyat ve Marka denetimiyle)
                    if extracted_data is None:
                        extracted_data = await llm_extractor.extract_part_data(
                            oem_code=oem,
                            raw_content=raw_content,
                            brand=part.brand,
                            part_name=part.name,
                            source_site=scrap_item.get("source_site"),
                            source_url=scrap_item.get("source_url"),
                            median_price=scrap_item.get("median_price"),
                            extracted_prices=scrap_item.get("extracted_prices")
                        )

                    if not extracted_data:
                        last_failure_reason = "LLM fiyat verisi ayıklayamadı"
                        continue

                    # 3. Güvenlik Duvarı, Marka Eşleştirmesi ve Zero-Touch İnceleme
                    eval_result = await self.evaluate_market_data(
                        db=db,
                        part=part,
                        market_data=extracted_data,
                        dry_run=is_dry_run
                    )

                    action = eval_result.get("action_taken")

                    if action == "VALIDATION_REJECTED":
                        last_failure_reason = eval_result.get("validation_reason") or "Doğrulama reddedildi"
                        validation_note = last_failure_reason
                        summary_data["validation_rejected"] += 1
                        summary_data["validation_rejected_items"].append({
                            "name": part.name,
                            "brand": part.brand,
                            "oem_code": oem,
                            "catalog_price": part.buy_price,
                            "scraped_price": extracted_data.price,
                            "reason": eval_result.get("validation_reason"),
                            "note": eval_result.get("note")
                        })
                        continue

                    if action in ("MANUAL_REVIEW_NEEDED", "DRY_RUN_MANUAL_REVIEW_SIMULATED", "PENDING_APPROVAL_CREATED", "DRY_RUN_PENDING_APPROVAL_SIMULATED"):
                        summary_data["approvals_created"] += 1
                        summary_data["updated_items"].append({
                            "name": part.name,
                            "brand": part.brand,
                            "oem_code": oem,
                            "old_buy_price": eval_result.get("old_price", part.buy_price),
                            "proposed_buy_price": extracted_data.price,
                            "source": extracted_data.source_site,
                            "action": action
                        })
                    elif action in ("AUTO_UPDATED", "DRY_RUN_AUTO_UPDATE_SIMULATED"):
                        summary_data["auto_updated"] += 1
                        summary_data["updated_items"].append({
                            "name": part.name,
                            "brand": part.brand,
                            "oem_code": oem,
                            "old_buy_price": eval_result.get("old_price", part.buy_price),
                            "new_buy_price": extracted_data.price,
                            "new_sell_price": eval_result.get("new_sell_price", 0.0),
                            "source": extracted_data.source_site,
                            "action": action
                        })

                    if eval_result.get("is_opportunity"):
                        summary_data["opportunities_found"] += 1
                        summary_data["opportunity_details"].append({
                            "name": part.name,
                            "brand": part.brand,
                            "oem_code": oem,
                            "price": extracted_data.price,
                            "reference_price": part.buy_price,
                            "discount_percentage": eval_result.get("discount_rate", 0.0),
                            "source": extracted_data.source_site
                        })

                    processed_for_part = True
                    break

                # GÖREV 2: Ürün hiçbir şekilde bulunamazsa sessizce atlamak YASAKTIR; NOT_FOUND kaydı oluştur.
                entry = self._scan_report_entry(db, part, research, validation_note=None if processed_for_part else validation_note)
                if not processed_for_part:
                    logger.info(f"OEM {oem} için geçerli piyasa fiyatı yakalanamadı. NOT_FOUND kaydı oluşturuluyor.")
                    if not is_dry_run:
                        self._handle_not_found_approval(
                            db=db,
                            part=part,
                            source_site=last_source_site,
                            source_url=last_source_url,
                            reason_detail=last_failure_reason,
                            reason_code=entry["reason_code"],
                            research=research,
                        )
                    summary_data["not_found"] += 1
                self._append_scan_report(summary_data, entry)

            except Exception as part_err:
                # Bu metin API özetine, onay notuna ve loga gider; istisna metni (SQL, adres) yerine türü yazılır.
                err_type = type(part_err).__name__
                err_msg = f"OEM {oem} ({part.name}) işlenirken beklenmedik hata: {err_type}"
                logger.error(err_msg)
                AgentStructuredAudit.product_error(oem_code=oem, error_message=err_type)
                summary_data["errors"].append(err_msg)
                summary_data["error_count"] += 1
                if not is_dry_run:
                    try:
                        db.rollback()
                        self._handle_not_found_approval(
                            db=db, part=part, source_site="MultiTierAgent", source_url=None,
                            reason_detail=err_type, status="ERROR", reason_code="ERROR", research=research,
                        )
                    except Exception as rec_err:
                        logger.warning(f"ERROR kaydı yazılamadı: {rec_err}")
                try:
                    self._append_scan_report(summary_data, self._scan_report_entry(db, part, research, error=err_type))
                except Exception:
                    pass

        duration = round(time.time() - start_time, 2)
        summary_msg = (
            f"{mode_badge} {policy_badge} {summary_data['total_scanned']} parça incelendi. "
            f"{summary_data['approvals_created']} fiyat onaya sunuldu, "
            f"{summary_data['not_found']} bulunamadı, "
            f"{summary_data['error_count']} hata, "
            f"{summary_data['auto_updated']} otomatik güncellendi, "
            f"{summary_data['opportunities_found']} fırsat yakalandı, "
            f"{summary_data['validation_rejected']} hatalı/uyumsuz veri engellendi."
        )

        agent_logger.info(f"Otonom tarama döngüsü tamamlandı ({duration}s). Özet: {summary_msg}")

        return AgentRunSummary(
            status="SUCCESS" if not summary_data["errors"] else "PARTIAL_SUCCESS",
            message=summary_msg,
            total_scanned=summary_data["total_scanned"],
            auto_updated=summary_data["auto_updated"],
            approvals_created=summary_data["approvals_created"],
            opportunities_found=summary_data["opportunities_found"],
            validation_rejected=summary_data["validation_rejected"],
            not_found=summary_data["not_found"],
            error_count=summary_data["error_count"],
            dry_run=is_dry_run,
            errors=summary_data["errors"],
            duration_seconds=duration,
            updated_items=summary_data["updated_items"],
            opportunity_details=summary_data["opportunity_details"],
            validation_rejected_items=summary_data["validation_rejected_items"],
            scan_report=summary_data["scan_report"],
            reason_counts=dict(Counter(e["reason_code"] for e in summary_data["scan_report"] if e.get("reason_code"))),
            llm_unavailable_count=sum(1 for e in summary_data["scan_report"] if e.get("llm_unavailable")),
        )


pricing_engine = PricingAgentEngine()


# ==============================================================================
# GÖREV 3: ÇİFT KASA (TOROS VE ONPAR) ŞİRKETLER ARASI (INTERCOMPANY) MUHASEBE MİMARİSİ
# ==============================================================================

def process_cross_company_payment(
    db: Session,
    customer_id: int,
    amount: float,
    payment_method: str = "Nakit",
    work_order_id: Optional[int] = None,
    description: Optional[str] = None,
    performed_by_user_id: Optional[int] = None
) -> Dict[str, Any]:
    """
    SAP FI (Cross-Company Code Clearing) & Akınsoft Çift Kasa Virman Mimarisi:
    Tamirhane (Toros) müşterisi, Yedek Parça (OnPar) kaynaklı cari borcunu
    Toros kasasına ödediğinde çalışan Atomik (ACID) Muhasebe Fonksiyonu.

    İşlem Adımları (Tek Transaction):
    1. CustomerBalance (veya Customer.balance) üzerinden müşterinin OnPar cari borcu düşülür
       ve CustomerTransaction tablosuna 'TAHSILAT' hareketi işlenir.
    2. Tahsil edilen nakit/POS tutarı fiziksel olarak parayı teslim alan 'TOROS_KASA'
       (Toros_Kasa / CashRegister) hesabına giriş (+ bakiye) olarak eklenir.
    3. OnPar'ın alacağı Toros kasasına girdiği için, iki şirket/kasa arasındaki iç cari
       dengeyi sağlamak üzere Intercompany_Transaction tablosuna
       Borçlu: TOROS (Tamirhane) -> Alacaklı: ONPAR (Yedek Parça) virman/mahsup kaydı atılır.
    """
    if amount is None or amount <= 0.0 or math.isnan(amount) or math.isinf(amount):
        raise ValueError("Tahsilat tutarı 0'dan büyük geçerli bir sayı olmalıdır.")

    now = get_utc_now()
    clean_amount_dec = models.to_decimal(amount)
    clean_amount = float(clean_amount_dec)
    tx_note = description or (
        f"Toros Kasası üzerinden OnPar yedek parça cari borç tahsilatı "
        f"(İş Emri ID: {work_order_id or 'Yok'}, Yöntem: {payment_method})"
    )

    try:
        # ------------------------------------------------------------------
        # ADIM 1: MÜŞTERİ ON-PAR CARİ BAKİYESİNDEN (Customer.onpar_balance) BORÇ DÜŞME
        # ------------------------------------------------------------------
        CustomerBalanceModel = getattr(models, "CustomerBalance", models.Customer)
        customer_record = (
            db.query(CustomerBalanceModel)
            .filter(CustomerBalanceModel.id == customer_id)
            .with_for_update()
            .first()
        )
        if not customer_record:
            raise ValueError(f"Müşteri cari kaydı bulunamadı (customer_id={customer_id}).")

        prev_onpar_bal_dec = models.to_decimal(getattr(customer_record, "onpar_balance", getattr(customer_record, "balance", 0)))
        toros_bal_dec = models.to_decimal(getattr(customer_record, "toros_balance", 0))
        previous_onpar_balance = float(prev_onpar_bal_dec)
        new_onpar_bal_dec = models.to_decimal(prev_onpar_bal_dec - clean_amount_dec)

        if hasattr(customer_record, "onpar_balance"):
            customer_record.onpar_balance = new_onpar_bal_dec
        else:
            customer_record.balance = new_onpar_bal_dec

        if hasattr(customer_record, "updated_at"):
            customer_record.updated_at = now

        # Müşteri cari ekstresine (CustomerTransaction) TAHSILAT hareketi ekle
        if hasattr(models, "CustomerTransaction"):
            customer_tx = models.CustomerTransaction(
                customer_id=customer_id,
                transaction_type="TAHSILAT",
                amount=clean_amount_dec,
                description=f"[TOROS KASA VİRMANLI TAHSİLAT] {tx_note}",
                created_at=now
            )
            db.add(customer_tx)

        # ------------------------------------------------------------------
        # ADIM 2: TOROS KASASINA (Toros_Kasa) PARA GİRİŞİ EKLEME
        # ------------------------------------------------------------------
        TorosKasaModel = getattr(models, "Toros_Kasa", getattr(models, "CashRegister", None))
        toros_kasa_new_balance = None

        if TorosKasaModel is not None:
            toros_kasa = (
                db.query(TorosKasaModel)
                .filter(getattr(TorosKasaModel, "code", getattr(TorosKasaModel, "name", None)) == "TOROS_KASA")
                .with_for_update()
                .first()
            )
            if not toros_kasa:
                toros_kasa = TorosKasaModel(
                    name="TOROS_KASA",
                    balance=models.to_decimal("0.00"),
                    created_at=now
                )
                db.add(toros_kasa)
                db.flush()

            prev_kasa_bal_dec = models.to_decimal(toros_kasa.balance)
            toros_kasa.balance = models.to_decimal(prev_kasa_bal_dec + clean_amount_dec)
            if hasattr(toros_kasa, "updated_at"):
                toros_kasa.updated_at = now
            toros_kasa_new_balance = float(toros_kasa.balance)
            if hasattr(models, "CashTransaction"):
                db.add(
                    models.CashTransaction(
                        register_name="TOROS_KASA",
                        direction="IN",
                        amount=clean_amount_dec,
                        balance_after=toros_kasa.balance,
                        transaction_type="CROSS_COMPANY_COLLECTION",
                        payment_method=payment_method,
                        reference_type="customer",
                        reference_id=customer_id,
                        description=f"[ÇAPRAZ TAHSİLAT] {tx_note}",
                        user_id=performed_by_user_id,
                        created_at=now,
                    )
                )

        # ------------------------------------------------------------------
        # ADIM 3: INTERCOMPANY_TRANSACTION TABLOSUNA VİRMAN / MAHSUP KAYDI ATMA
        # (Toros Kasası parayı aldığı için Toros -> OnPar'a borçlanır)
        # ------------------------------------------------------------------
        IntercompanyModel = getattr(
            models,
            "Intercompany_Transaction",
            getattr(models, "IntercompanyTransaction", None)
        )
        intercompany_record_id = None

        if IntercompanyModel is not None:
            intercompany_tx = IntercompanyModel(
                source_company="TOROS",              # Parayı fiilen kasasına alan birim (Borçlu Kasa)
                target_company="ONPAR",              # Alacağı tahsil edilen stok/parça birimi (Alacaklı Kasa)
                transaction_type="CROSS_COMPANY_COLLECTION_VIRMAN",
                customer_id=customer_id,
                work_order_id=work_order_id,
                amount=clean_amount_dec,
                payment_method=payment_method,
                status="PENDING_SETTLEMENT",         # Kasalar arası gün sonu mahsuplaşma bekliyor
                description=tx_note,
                created_by_user_id=performed_by_user_id,
                created_at=now
            )
            db.add(intercompany_tx)
            db.flush()
            intercompany_record_id = getattr(intercompany_tx, "id", None)

        # ------------------------------------------------------------------
        # ADIM 4: KURUMSAL DENETİM İZİ (AUDIT LOG) VE ATOMİK COMMIT
        # ------------------------------------------------------------------
        audit_payload = {
            "event": "CROSS_COMPANY_PAYMENT_VIRMAN",
            "customer_id": customer_id,
            "work_order_id": work_order_id,
            "amount": clean_amount,
            "payment_method": payment_method,
            "previous_onpar_balance": previous_onpar_balance,
            "new_onpar_balance": float(new_onpar_bal_dec),
            "toros_balance": float(toros_bal_dec),
            "toros_kasa_balance": toros_kasa_new_balance,
            "debtor_entity": "TOROS_KASA",
            "creditor_entity": "ONPAR_KASA",
            "intercompany_tx_id": intercompany_record_id,
            "note": tx_note
        }
        db.add(models.AuditLog(
            user_id=performed_by_user_id,
            action="INTERCOMPANY_VIRMAN",
            entity_name="intercompany_transactions",
            entity_id=intercompany_record_id or customer_id,
            details=json.dumps(audit_payload, ensure_ascii=False),
            ip_address="erp_accounting_engine",
            created_at=now
        ))

        db.commit()
        db.refresh(customer_record)

        return {
            "status": "SUCCESS",
            "customer_id": customer_id,
            "collected_amount": clean_amount,
            "previous_onpar_balance": previous_onpar_balance,
            "new_onpar_balance": float(new_onpar_bal_dec),
            "toros_balance": float(toros_bal_dec),
            "previous_customer_balance": previous_onpar_balance,
            "new_customer_balance": float(new_onpar_bal_dec),
            "toros_kasa_new_balance": toros_kasa_new_balance,
            "intercompany_transaction_id": intercompany_record_id,
            "virman_direction": "TOROS_KASA -> ONPAR_KASA",
            "timestamp": now.isoformat()
        }

    except Exception as exc:
        db.rollback()
        logger.error(f"Çift kasa (Toros -> OnPar) virman tahsilat hatası: {exc}", exc_info=True)
        raise

