"""
On-Par Enterprise ERP - APScheduler Autonomous Background Scheduler
Günde 2 kez çalışan otonom fiyat ve fırsat tarama zamanlayıcısı.
Dry-Run, Denetim İzi ve Gelişmiş Telegram Raporlama Destekli.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from database import SessionLocal
from config.settings import settings
from services.pricing_engine import pricing_engine
from services.notification_service import send_telegram_message

logger = logging.getLogger("onpar_scheduler")


class AgentSchedulerManager:
    """
    APScheduler tabanlı asenkron görev yöneticisi.
    Günde 2 kez (varsayılan: 09:00 ve 15:00) otomatik fiyat araştırmasını yürütür.
    """

    def __init__(self):
        self.scheduler = AsyncIOScheduler()
        self.is_running_task: bool = False
        self.last_run_time: Optional[datetime] = None
        self.last_summary: Optional[Dict[str, Any]] = None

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
            logger.error(f"[SCHEDULER] Ajan görevi yürütülürken kritik hata: {e}", exc_info=True)
            send_telegram_message(f"🚨 <b>Kritik Hata:</b> Fiyat ajanı tarama yaparken çöktü!\n\nDetay: <i>{str(e)[:100]}...</i>")
        finally:
            db.close()
            self.is_running_task = False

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
            minute=settings.SCHEDULER_CRON_MINUTE
        )

        self.scheduler.add_job(
            self.execute_agent_job,
            trigger=trigger,
            id="autonomous_pricing_agent_job",
            name="Otonom Fiyat & Fırsat Ajanı (Günde 2 Kez)",
            replace_existing=True
        )

        self.scheduler.start()
        logger.info(f"[SCHEDULER] Otonom zamanlayıcı aktif! Görev saatleri: Her gün {settings.SCHEDULER_CRON_HOURS}:{settings.SCHEDULER_CRON_MINUTE:0>2}")
        
        # SUNUCU AÇILIŞ BİLDİRİMİ
        send_telegram_message("⚡ <b>On-Par Enterprise ERP</b> sunucu Ajanı veri çekmek için uyandırıldı. Ajan zamanlayıcısı aktif!")

    def shutdown(self):
        """Uygulama kapanırken zamanlayıcıyı güvenle durdurur."""
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            logger.info("[SCHEDULER] Zamanlayıcı güvenle kapatıldı.")
            # SUNUCU KAPANIŞ BİLDİRİMİ
            send_telegram_message("🛑 <b>On-Par Sunucu Ajanı</b> durduruldu. Ajan zamanlayıcısı kapatıldı.")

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
