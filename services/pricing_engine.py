"""
On-Par Enterprise ERP - Autonomous AI Pricing & Opportunity Hunter Engine
Fiyat Güvenlik Duvarı (%15 Kuralı), Fırsat Avcısı ve Veritabanı Mutabakat Motoru.
"""

import json
import logging
import time
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from sqlalchemy.orm import Session
from sqlalchemy import or_

import models
from config.settings import settings
from schemas.pricing import ExtractedMarketData, AgentRunSummary
from services.scraper import scraper
from services.llm_extractor import llm_extractor
from services.notification_service import send_b2b_push_notification

logger = logging.getLogger("onpar_pricing_engine")


def get_utc_now():
    return datetime.now(timezone.utc)


def calculate_price_change_percent(current_price: float, new_price: float) -> float:
    """Yüzdesel fiyat değişim oranını hesaplar (Pozitif: Artış, Negatif: Düşüş)."""
    if current_price <= 0.0:
        return 100.0 if new_price > 0 else 0.0
    return ((new_price - current_price) / current_price) * 100.0


class PricingAgentEngine:
    """
    Otonom Fiyatlandırma ve Fırsat Ajanı Ana Motoru.
    """

    def __init__(self):
        self.guardrail_percent = settings.PRICE_GUARDRAIL_PERCENT
        self.opportunity_threshold = settings.OPPORTUNITY_DISCOUNT_THRESHOLD_PERCENT
        self.max_parts_per_run = settings.MAX_PARTS_PER_RUN

    def get_parts_for_inspection(self, db: Session, limit: Optional[int] = None) -> List[models.SparePart]:
        """
        Taranacak OEM kodlu parçaları getirir.
        Silinmemiş ve OEM kodu dolu olan ürünleri önceliklendirir.
        """
        scan_limit = limit or self.max_parts_per_run
        return (
            db.query(models.SparePart)
            .filter(
                models.SparePart.is_deleted == False,
                models.SparePart.oem_code.isnot(None),
                models.SparePart.oem_code != ""
            )
            .order_by(models.SparePart.updated_at.asc())  # En uzun süredir güncellenmeyenleri önce tara
            .limit(scan_limit)
            .all()
        )

    async def evaluate_market_data(
        self,
        db: Session,
        part: models.SparePart,
        market_data: ExtractedMarketData
    ) -> Dict[str, Any]:
        """
        LLM'den gelen piyasa verisini değerlendirir:
        1. Güvenlik Duvarı (%15 kuralı) kontrolü
        2. Fırsat Ürünü (Opportunity) tespiti
        """
        result = {
            "part_id": part.id,
            "oem_code": part.oem_code,
            "action_taken": "NONE",
            "is_opportunity": False,
            "change_percent": 0.0,
            "note": ""
        }

        new_price = market_data.price
        if new_price <= 0.0:
            result["action_taken"] = "SKIPPED_NO_PRICE"
            result["note"] = "Geçerli fiyat tespit edilemedi veya ürün stokta yok."
            return result

        current_price = part.buy_price
        change_pct = calculate_price_change_percent(current_price, new_price)
        abs_change_pct = abs(change_pct)
        result["change_percent"] = change_pct

        # ---------------------------------------------------------
        # ADIM 1: FIRSAT ÜRÜNÜ (OPPORTUNITY HUNTER) KONTROLÜ
        # ---------------------------------------------------------
        # Kural: Ürün stokta olacak VE
        # (metinde olağandışı indirim tespit edilmişse VEYA piyasa fiyatı bizim normal alışımızın %15 altına inmişse)
        is_opportunity_detected = False
        discount_rate = 0.0

        if market_data.in_stock:
            if market_data.is_discounted and market_data.discount_percentage:
                discount_rate = market_data.discount_percentage
                if discount_rate >= self.opportunity_threshold:
                    is_opportunity_detected = True
            elif current_price > 0 and new_price <= (current_price * (1.0 - (self.opportunity_threshold / 100.0))):
                # Normal maliyetimizin belirgin şekilde altında!
                discount_rate = ((current_price - new_price) / current_price) * 100.0
                is_opportunity_detected = True

        if is_opportunity_detected:
            result["is_opportunity"] = True
            self._handle_opportunity(
                db=db,
                part=part,
                market_data=market_data,
                discount_rate=discount_rate,
                reference_price=current_price
            )

        # ---------------------------------------------------------
        # ADIM 2: FİYAT GÜVENLİK DUVARI (%15 KURALI) KONTROLÜ
        # ---------------------------------------------------------
        if current_price > 0.0 and abs_change_pct > self.guardrail_percent:
            # KRİTİK: Değişim %15'ten FAZLA -> Otomatik güncelleme YAPMA!
            self._handle_pending_approval(
                db=db,
                part=part,
                market_data=market_data,
                current_price=current_price,
                new_price=new_price,
                change_pct=change_pct
            )
            result["action_taken"] = "PENDING_APPROVAL_CREATED"
            result["note"] = f"Fiyat değişimi (%{change_pct:+.1f}) %{self.guardrail_percent} eşiğini aştı. Patron onayına sunuldu."
        else:
            # Değişim %15'ten AZ veya eşit -> Güvenli Otomatik Güncelleme
            old_buy_price = part.buy_price
            part.buy_price = new_price
            part.updated_at = get_utc_now()
            
            # Audit log kaydı
            self._log_audit(
                db=db,
                action="AUTO_PRICE_UPDATED",
                entity_id=part.id,
                details={
                    "oem_code": part.oem_code,
                    "old_buy_price": old_buy_price,
                    "new_buy_price": new_price,
                    "change_percentage": round(change_pct, 2),
                    "source": market_data.source_site
                }
            )
            db.commit()
            result["action_taken"] = "AUTO_UPDATED"
            result["note"] = f"Fiyat güvenli aralıkta (%{change_pct:+.1f}) güncellendi: {old_buy_price} TL -> {new_price} TL"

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
        """%15'i aşan fiyatı onay tablosuna yazar veya mevcut bekleyen kaydı günceller."""
        existing_approval = (
            db.query(models.PendingPriceApproval)
            .filter(
                models.PendingPriceApproval.spare_part_id == part.id,
                models.PendingPriceApproval.status == "PENDING"
            )
            .first()
        )

        note_text = f"Piyasa taramasında %{change_pct:+.1f} değişim saptandı. Kaynak: {market_data.source_site or 'Web'}"

        if existing_approval:
            existing_approval.current_price = current_price
            existing_approval.market_price = new_price
            existing_approval.change_percentage = round(change_pct, 2)
            existing_approval.source_site = market_data.source_site
            existing_approval.source_url = market_data.source_url
            existing_approval.note = note_text
            existing_approval.raw_extracted_data = json.dumps(market_data.model_dump(), ensure_ascii=False)
            existing_approval.created_at = get_utc_now()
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
                created_at=get_utc_now()
            )
            db.add(new_approval)

        self._log_audit(
            db=db,
            action="PRICE_GUARDRAIL_TRIGGERED",
            entity_id=part.id,
            details={
                "oem_code": part.oem_code,
                "current_price": current_price,
                "market_price": new_price,
                "change_percentage": round(change_pct, 2)
            }
        )
        db.commit()

        # Patron ve yöneticilere anlık push bildirim gönder
        try:
            send_b2b_push_notification(
                title="⚠️ Fiyat Değişim Onayı Bekleniyor",
                body=f"{part.name} ({part.oem_code or ''}) fiyatı %{change_pct:+.1f} değişti ({current_price:.2f} TL -> {new_price:.2f} TL). Onayınız gerekiyor.",
                data={"type": "PRICE_APPROVAL", "part_id": part.id}
            )
        except Exception as push_err:
            logger.warning(f"Push bildirim iletilemedi: {push_err}")

    def _handle_opportunity(
        self,
        db: Session,
        part: models.SparePart,
        market_data: ExtractedMarketData,
        discount_rate: float,
        reference_price: float
    ):
        """Fırsat ürününü opportunity_products tablosuna işler ve ana tabloda işaretler."""
        # Ana parça üzerinde fırsat bayrağını aktifleştir
        part.is_opportunity = True

        existing_opp = (
            db.query(models.OpportunityProduct)
            .filter(
                models.OpportunityProduct.spare_part_id == part.id,
                models.OpportunityProduct.is_active == True
            )
            .first()
        )

        details_text = f"Piyasa/Tedarikçi fiyatı ({market_data.price:.2f} TL), normal alış/referans fiyatından ({reference_price:.2f} TL) %{discount_rate:.1f} daha uygun!"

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

        # Mobil uygulamaya acil fırsat bildirimi gönder
        try:
            send_b2b_push_notification(
                title="🔥 FIRSAT ÜRÜNÜ YAKALANDI!",
                body=f"{part.name} parçası %{discount_rate:.1f} avantajlı fiyattan ({market_data.price:.2f} TL) stokta! Hemen sipariş verilebilir.",
                data={"type": "OPPORTUNITY_ALERT", "part_id": part.id, "oem_code": part.oem_code}
            )
        except Exception as push_err:
            logger.warning(f"Fırsat push bildirimi hatası: {push_err}")

    def _log_audit(self, db: Session, action: str, entity_id: int, details: Any):
        """Mevcut audit_logs tablosuna kurumsal denetim izi kaydeder."""
        try:
            details_str = json.dumps(details, ensure_ascii=False) if isinstance(details, (dict, list)) else str(details)
            log_entry = models.AuditLog(
                user_id=None,  # Otonom AI Ajanı
                action=action,
                entity_name="spare_parts",
                entity_id=entity_id,
                details=details_str,
                ip_address="autonomous_ai_agent"
            )
            db.add(log_entry)
        except Exception as e:
            logger.warning(f"Audit log kaydedilemedi: {e}")

    async def run_full_scan_cycle(self, db: Session, limit: Optional[int] = None) -> AgentRunSummary:
        """
        Tam bir otonom tarama döngüsünü yürütür.
        1. Parçaları seçer.
        2. Web kazıma botunu çalıştırır.
        3. LLM ile doğrular.
        4. Guardrails ve Fırsat motorunu tetikler.
        """
        start_time = time.time()
        parts = self.get_parts_for_inspection(db, limit=limit)
        
        summary = {
            "total_scanned": 0,
            "auto_updated": 0,
            "approvals_created": 0,
            "opportunities_found": 0,
            "errors": []
        }

        logger.info(f"Otonom Fiyat Ajanı tarama döngüsü başladı. İncelenecek parça sayısı: {len(parts)}")

        for part in parts:
            summary["total_scanned"] += 1
            oem = part.oem_code
            try:
                # 1. Scraper ile hedef kaynakları tara
                scraped_results = await scraper.scrape_oem(oem_code=oem, part_name=part.name)
                if not scraped_results:
                    continue

                # İlk geçerli kaynak verisini değerlendir
                for scrap_item in scraped_results:
                    raw_content = scrap_item.get("raw_content", "")
                    if not raw_content:
                        continue

                    # 2. LLM ile ayıkla ve Pydantic ile doğrula
                    extracted_data = await llm_extractor.extract_part_data(
                        oem_code=oem,
                        raw_content=raw_content,
                        part_name=part.name,
                        source_site=scrap_item.get("source_site"),
                        source_url=scrap_item.get("source_url")
                    )

                    if not extracted_data or extracted_data.price <= 0.0:
                        continue

                    # 3. Guardrails ve Fırsat motorunda değerlendir
                    eval_result = await self.evaluate_market_data(db, part, extracted_data)
                    
                    action = eval_result.get("action_taken")
                    if action == "AUTO_UPDATED":
                        summary["auto_updated"] += 1
                    elif action == "PENDING_APPROVAL_CREATED":
                        summary["approvals_created"] += 1

                    if eval_result.get("is_opportunity"):
                        summary["opportunities_found"] += 1

                    # Parça için geçerli bir fiyat bulundu ve işlendi, diğer kaynak aramalarını sonlandır
                    break

            except Exception as e:
                err_msg = f"OEM {oem} işlenirken hata: {str(e)}"
                logger.error(err_msg)
                summary["errors"].append(err_msg)

        duration = round(time.time() - start_time, 2)
        logger.info(f"Otonom tarama tamamlandı. Süre: {duration}s | Özet: {summary}")

        return AgentRunSummary(
            status="SUCCESS" if not summary["errors"] else "PARTIAL_SUCCESS",
            message=f"{summary['total_scanned']} parça incelendi. {summary['auto_updated']} fiyat güncellendi, {summary['approvals_created']} onay oluşturuldu, {summary['opportunities_found']} fırsat yakalandı.",
            total_scanned=summary["total_scanned"],
            auto_updated=summary["auto_updated"],
            approvals_created=summary["approvals_created"],
            opportunities_found=summary["opportunities_found"],
            errors=summary["errors"],
            duration_seconds=duration
        )


pricing_engine = PricingAgentEngine()
