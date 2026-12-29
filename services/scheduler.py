"""
On-Par Enterprise ERP - APScheduler Autonomous Background Scheduler
Günde 1 kez (12:00 Europe/Istanbul) çalışan otonom fiyat ve fırsat tarama zamanlayıcısı.
Dry-Run, Denetim İzi ve Gelişmiş Telegram Raporlama Destekli.
"""

import asyncio
import html
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.exc import IntegrityError

import models
from database import SessionLocal
from config.settings import settings
from services.agent_learning import agent_metrics
from services.pdf_generator import ISTANBUL_TZ
from services.pricing_engine import pricing_engine
from services.notification_service import send_telegram_message

logger = logging.getLogger("onpar_scheduler")

PRICE_SCAN_JOB_ID = "autonomous_pricing_agent_job"
# app_settings anahtarı: otomatik taramanın son çalıştığı gün (TSİ). Konteyner yeniden başlasa da korunur.
LAST_AUTO_SCAN_KEY = "price_scan_last_auto_date"

WEEKLY_REPORT_DAYS = 7
# Bunun altındaki kayıtla yüzde vermek yanıltıcıdır.
MIN_WEEKLY_RECORDS = 5


def format_weekly_agent_report(metrics: Dict[str, Any]) -> str:
    """agent_metrics çıktısından kısa Türkçe Telegram (HTML) mesajı. Kaydı olmayan ajan yazılmaz."""
    agents = metrics["agents"]
    price, barcode = agents["PRICING"], agents["BARCODE_OEM"]
    invoice, sale = agents["INVOICE_PARSER"], agents["SALE_PRICE_SUGGESTION"]
    title = "📊 <b>Haftalık Ajan Raporu</b>"
    total = price["total_feedback"] + barcode["total"] + invoice["total_lines"] + sale["total_applied"]
    if total < MIN_WEEKLY_RECORDS:
        return f"{title}\n\nBu hafta henüz yeterli onaylı veri birikmedi ({total} kayıt)."

    def pct(value: Optional[float]) -> str:
        return "-" if value is None else f"%{value:g}".replace(".", ",")

    def sites(rows: list) -> str:
        return ", ".join(
            f"{html.escape(d['domain'])} ({d['reliability_score']:.0f}{', beklemede' if d['in_cooldown'] else ''})"
            for d in rows
        )

    blocks = [title]
    if price["total_feedback"]:
        blocks.append(
            f"💰 <b>Fiyat ajanı:</b> {price['total_feedback']} karar\n"
            f"Geçerli öneri {pct(price['valid_suggestion_rate'])} | Onay {pct(price['approval_rate'])} | "
            f"Red {pct(price['rejection_rate'])}"
        )
    lines = []
    if price["most_reliable_domains"]:
        lines.append(f"👍 Güvenilir siteler: {sites(price['most_reliable_domains'])}")
    if price["most_problematic_domains"]:
        lines.append(f"👎 Sorunlu siteler: {sites(price['most_problematic_domains'])}")
    if lines:
        blocks.append("\n".join(lines))
    if barcode["total"]:
        blocks.append(
            f"🔎 <b>Barkod / OEM:</b> {barcode['total']} kayıt\n"
            f"İlk aday tuttu {pct(barcode['top1_hit_rate'])} | Düzeltme {pct(barcode['correction_rate'])} | "
            f"Red {barcode['rejected']}"
        )
    if invoice["total_lines"]:
        text = (
            f"🧾 <b>Fatura okuma:</b> {invoice['total_lines']} satır\n"
            f"Otomatik eşleşme {pct(invoice['auto_match_rate'])} | Düzeltilen satır {invoice['corrected']}"
        )
        if invoice["most_corrected_fields"]:
            text += "\nEn sık düzeltilen: " + ", ".join(
                f"{html.escape(f['label'])} ({f['count']})" for f in invoice["most_corrected_fields"][:3]
            )
        blocks.append(text)
    if sale["total_applied"]:
        text = (
            f"🏷️ <b>Satış fiyatı:</b> {sale['total_applied']} uygulama\n"
            f"Öneri elle değiştirildi {pct(sale['correction_rate'])}"
        )
        active = [c for c in sale["categories"] if c["median_active"]]
        if active:
            text += "\nMedyan marj devrede: " + ", ".join(
                f"{html.escape(c['category'][:40])} {pct(c['median_margin_percent'])}" for c in active[:5]
            )
        blocks.append(text)
    return "\n\n".join(blocks)


class AgentSchedulerManager:
    """
    APScheduler tabanlı asenkron görev yöneticisi.
    Günde 1 kez (12:00 TSİ) otomatik fiyat araştırmasını yürütür.
    """

    def __init__(self):
        self.scheduler = AsyncIOScheduler(timezone=ISTANBUL_TZ)
        self.is_running_task: bool = False
        self.last_run_time: Optional[datetime] = None
        self.last_summary: Optional[Dict[str, Any]] = None

    def _claim_today(self) -> bool:
        """Bugünün (TSİ) otomatik taramasını üstlenir; bugün zaten çalıştıysa False döner."""
        today = datetime.now(ISTANBUL_TZ).date().isoformat()
        table = models.AppSetting
        db = SessionLocal()
        try:
            row = db.query(table).filter(table.key == LAST_AUTO_SCAN_KEY).with_for_update().first()
            if row is None:
                db.add(table(key=LAST_AUTO_SCAN_KEY, value=today))
            elif row.value == today:
                return False
            else:
                row.value = today
            db.commit()
            return True
        except IntegrityError:  # aynı anda başka süreç üstlendi
            db.rollback()
            return False
        finally:
            db.close()

    async def run_daily_scan(self) -> None:
        """Zamanlanmış günlük tarama. Elle başlatılan taramalar bu sınıra takılmaz."""
        if self.is_running_task:
            logger.warning("[SCHEDULER] Elle başlatılan tarama sürüyor; günlük tarama atlandı.")
            return
        try:
            claimed = self._claim_today()
        except Exception as e:
            logger.error(f"[SCHEDULER] Günlük tarama kaydı okunamadı, tarama başlatılmadı: {type(e).__name__}")
            return
        if not claimed:
            logger.info("[SCHEDULER] Bugünün otomatik taraması zaten yapılmış; ikinci tarama atlandı.")
            return
        await self.execute_agent_job()

    async def execute_agent_job(self, dry_run: Optional[bool] = None, limit: Optional[int] = None):
        """
        Zamanlayıcı veya manuel tetikleyici tarafından çağrılan ana iş parçası.
        Eşzamanlı çakışmaları engellemek için kilit kontrolü yapar.
        """
        if self.is_running_task:
            logger.warning("[SCHEDULER] Ajan görevi zaten aktif olarak çalışıyor. Yeni görev atlandı.")
            return

        is_dry_run = dry_run if dry_run is not None else settings.AGENT_DRY_RUN
        self.is_running_task = True
        logger.info(f"[SCHEDULER] Otonom Fiyat ve Fırsat Ajanı görevi başladı... (DryRun={is_dry_run})")
        
        mode_str = "🧪 <b>[DRY-RUN / TEST MODU]</b>\n" if is_dry_run else ""
        send_telegram_message(
            f"{mode_str}🤖 <b>On-Par Fiyat Ajanı</b> uyandı!\n\n"
            f"🔍 Piyasa taraması, ekran izleri ve fiyat analizleri başlatılıyor..."
        )
        
        db = SessionLocal()
        try:
            summary = await pricing_engine.run_full_scan_cycle(db, limit=limit, dry_run=is_dry_run)
            self.last_run_time = datetime.now(timezone.utc)
            self.last_summary = summary.model_dump() if hasattr(summary, "model_dump") else summary
            logger.info(f"[SCHEDULER] Ajan görevi başarıyla tamamlandı: {self.last_summary}")
            
            # --- DETAYLI TELEGRAM RAPORU OLUŞTURMA ---
            toplam_urun = self.last_summary.get("total_scanned", 0)
            guncellenen = self.last_summary.get("auto_updated", 0)
            onaylar = self.last_summary.get("approvals_created", 0)
            firsatlar = self.last_summary.get("opportunities_found", 0)
            reddedilen = self.last_summary.get("validation_rejected", 0)
            bulunamayan = self.last_summary.get("not_found", 0)
            hatali = self.last_summary.get("error_count", 0)
            sure = self.last_summary.get("duration_seconds", 0)
            
            rapor = (
                f"{mode_str}✅ <b>Tarama Başarıyla Tamamlandı!</b>\n"
                f"⏱️ <i>Süre: {sure} saniye</i>\n\n"
                f"📦 <b>İncelenen Toplam Ürün:</b> {toplam_urun}\n"
                f"🔄 <b>{'Simüle Edilen Güncelleme' if is_dry_run else 'Fiyatı Güncellenen'}:</b> {guncellenen}\n"
                f"📋 <b>Onaya Sunulan (geçerli fiyatlı):</b> {onaylar}\n"
                f"🔎 <b>Bulunamadı:</b> {bulunamayan}\n"
                f"❌ <b>Hata:</b> {hatali}\n"
                f"🎯 <b>Yakalanan Fırsat:</b> {firsatlar}\n"
            )

            yz_kapali = self.last_summary.get("llm_unavailable_count") or 0
            if yz_kapali:
                rapor += f"🤖 <b>Yapay zekâ yoğundu (LLM_UNAVAILABLE):</b> {yz_kapali} ürün yalnız kod eşleşmesiyle tarandı\n"
            if reddedilen > 0:
                rapor += f"🛡️ <b>Hatalı / Aşırı Sapma (Engellenen):</b> {reddedilen}\n"
            rapor += "\n"
            
            # 1. FİYATI GÜNCELLENEN ÜRÜNLER LİSTESİ
            updated_list = self.last_summary.get("updated_items", [])
            if updated_list:
                rapor += f"📈 <b>{'SİMÜLE EDİLEN DEĞİŞİKLİKLER' if is_dry_run else 'FİYATI DEĞİŞEN ÜRÜNLER'}:</b>\n"
                for item in updated_list:
                    isim = item.get("name", "Bilinmeyen Ürün")
                    eski = item.get("old_buy_price", 0)
                    yeni = item.get("new_buy_price", 0)
                    satis = item.get("new_sell_price", 0)
                    rapor += f"▪ <b>{isim}</b>\n   Alış: <s>{eski} TL</s> ➔ <b>{yeni} TL</b>\n   Yeni Satış: <b>{satis} TL</b>\n"
                rapor += "\n"
                
            # 2. FIRSAT ÜRÜNLERİ LİSTESİ
            opportunity_list = self.last_summary.get("opportunity_details", [])
            if opportunity_list:
                rapor += "🔥 <b>YAKALANAN FIRSATLAR:</b>\n"
                for item in opportunity_list:
                    isim = item.get("name", "Bilinmeyen Ürün")
                    fiyat = item.get("price", 0)
                    oran = item.get("discount_percentage", 0)
                    rapor += f"▪ {isim} ➔ <b>{fiyat} TL</b> (%{oran:.1f} İndirim)\n"
                rapor += "\n"

            # 3. KATASTROFİK VERİ ENGELLERİ (SANITY CHECK)
            rejected_list = self.last_summary.get("validation_rejected_items", [])
            if rejected_list:
                rapor += "⚠️ <b>GÜVENLİK DUVARINCA ENGELLENEN ANOMALİLER:</b>\n"
                for item in rejected_list[:5]:
                    isim = item.get("name", "Ürün")
                    kat = item.get("catalog_price", 0)
                    cekilen = item.get("scraped_price", 0)
                    sebep = item.get("reason", "")
                    rapor += f"▪ {isim} | Katalog: {kat} TL ➔ Çekilen: {cekilen} TL ({sebep})\n"
                rapor += "\n"
                
            # 4. EŞLEŞME TİPİ DAĞILIMI ("Neden bulunamadı?" teşhisi)
            scan_report = self.last_summary.get("scan_report") or []
            if scan_report:
                from collections import Counter

                dist = Counter(r.get("match_label") or r.get("match_type") for r in scan_report)
                rapor += "🧭 <b>EŞLEŞME DAĞILIMI:</b> " + " | ".join(f"{k}: {v}" for k, v in dist.items()) + "\n"
                for r in [r for r in scan_report if r.get("match_type") == "NOT_FOUND"][:8]:
                    rapor += f"▪ {r.get('name')} → {r.get('reason') or 'Bulunamadı'}\n"
                rapor += "\n"

            # Eğer hiçbir değişiklik yoksa bilgilendirme metni
            if toplam_urun > 0 and guncellenen == 0 and firsatlar == 0 and onaylar == 0 and bulunamayan == 0 and hatali == 0:
                rapor += "ℹ️ <i>Mevcut ürünlerin fiyatlarında piyasaya göre bir değişiklik tespit edilmedi. Sistem güncel.</i>\n\n"
                
            rapor += "Ajan uyku moduna geçiyor. 💤"
            
            send_telegram_message(rapor)
            
        except Exception as e:
            # İstisna metni veritabanı adresi veya anahtar taşıyabilir; yalnız türü yazılır.
            logger.error(f"[SCHEDULER] Ajan görevi yürütülürken kritik hata: {type(e).__name__}")
            send_telegram_message(f"🚨 <b>Kritik Hata:</b> Fiyat ajanı tarama yaparken durdu!\n\nHata türü: <i>{type(e).__name__}</i>")
        finally:
            db.close()
            self.is_running_task = False

    def send_weekly_agent_report(self) -> None:
        """Haftalık ajan özetini Telegram'a yollar. Eşzamanlı fonksiyon: APScheduler ayrı thread'de çalıştırır."""
        try:
            db = SessionLocal()
            try:
                message = format_weekly_agent_report(agent_metrics(db, WEEKLY_REPORT_DAYS))
            finally:
                db.close()
            send_telegram_message(message)
            logger.info("[SCHEDULER] Haftalık ajan raporu görevi çalıştı.")
        except Exception as e:
            # Veritabanı hatası bağlantı adresini taşıyabilir; yalnız türü yazılır.
            logger.error(f"[SCHEDULER] Haftalık ajan raporu gönderilemedi: {type(e).__name__}")

    def start(self):
        """Scheduler'ı başlatır ve cron görevini kaydeder."""
        if not settings.SCHEDULER_ENABLED:
            logger.info("[SCHEDULER] Zamanlayıcı ayarlardan devre dışı bırakılmış.")
            return

        if self.scheduler.running:
            logger.info("[SCHEDULER] Zamanlayıcı zaten çalışıyor.")
            return

        trigger = CronTrigger(
            hour=settings.SCHEDULER_CRON_HOURS,
            minute=settings.SCHEDULER_CRON_MINUTE,
            timezone=ISTANBUL_TZ,  # konteyner saati UTC olsa da 12:00 TSİ
        )

        self.scheduler.add_job(
            self.run_daily_scan,
            trigger=trigger,
            id=PRICE_SCAN_JOB_ID,
            name="Otonom Fiyat & Fırsat Ajanı (Günde 1 Kez, 12:00 TSİ)",
            replace_existing=True,
            # Günde tek hak var: olay döngüsü birkaç saniye geciktiyse tarama kaybolmasın.
            misfire_grace_time=1800,
            coalesce=True,
            max_instances=1,
        )

        # Sunucu 07:30-20:30 (TSİ) arası açık; günlük fiyat taramasından önce biter.
        self.scheduler.add_job(
            self.send_weekly_agent_report,
            trigger=CronTrigger(day_of_week="mon", hour=8, minute=30, timezone=ISTANBUL_TZ),
            id="weekly_agent_report_job",
            name="Haftalık Ajan Raporu (Pazartesi 08:30 TSİ)",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )

        self.scheduler.start()
        logger.info(f"[SCHEDULER] Otonom zamanlayıcı aktif! Fiyat taraması: günde 1 kez, {self.scan_time} ({settings.SCHEDULER_TIMEZONE})")
        
        # SUNUCU AÇILIŞ BİLDİRİMİ
        send_telegram_message(f"⚡ <b>On-Par Enterprise ERP</b> sunucusu açıldı. Günlük fiyat taraması saati: {self.scan_time} (TSİ).")

    def shutdown(self):
        """Uygulama kapanırken zamanlayıcıyı güvenle durdurur."""
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            logger.info("[SCHEDULER] Zamanlayıcı güvenle kapatıldı.")
            # SUNUCU KAPANIŞ BİLDİRİMİ
            send_telegram_message("🛑 <b>On-Par Sunucu Ajanı</b> durduruldu. Ajan zamanlayıcısı kapatıldı.")

    @property
    def scan_time(self) -> str:
        return f"{int(settings.SCHEDULER_CRON_HOURS):02d}:{int(settings.SCHEDULER_CRON_MINUTE):02d}"

    def schedule_info(self) -> Dict[str, Any]:
        """Günlük fiyat taramasının zamanlaması (yönetici teşhis ekranı)."""
        job = self.scheduler.get_job(PRICE_SCAN_JOB_ID) if self.scheduler.running else None
        next_run = getattr(job, "next_run_time", None)
        return {
            "enabled": bool(settings.SCHEDULER_ENABLED),
            "scheduler_running": self.scheduler.running,
            "runs_per_day": 1,
            "time": self.scan_time,
            "timezone": settings.SCHEDULER_TIMEZONE,
            "next_run_time": next_run.isoformat() if next_run else None,
            "last_run_time": self.last_run_time.isoformat() if self.last_run_time else None,
            "is_running": self.is_running_task,
        }

    def get_status(self) -> Dict[str, Any]:
        """Ajanın ve zamanlayıcının anlık durumu."""
        return {
            "scheduler_running": self.scheduler.running,
            "is_running_task": self.is_running_task,
            "last_run_time": self.last_run_time,
            "last_summary": self.last_summary,
            "cron_hours": settings.SCHEDULER_CRON_HOURS,
            "cron_minute": settings.SCHEDULER_CRON_MINUTE,
            "dry_run": settings.AGENT_DRY_RUN
        }


# Global scheduler instance
agent_scheduler = AgentSchedulerManager()
