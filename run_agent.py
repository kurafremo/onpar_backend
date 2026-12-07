"""
On-Par Enterprise ERP - Autonomous AI Scraper & Pricing Agent Standalone CLI Runner
Test ve QA otomasyonu için bağımsız çalıştırma aracı.

Kullanım Örnekleri:
    python run_agent.py --dry-run
    python run_agent.py --dry-run --limit 2
    python run_agent.py --dry-run --oem 6953156208476
    python run_agent.py --test-scrape 6953156208476
    python run_agent.py --show-traces
"""

import argparse
import asyncio
import os
import sys

# Proje ana dizinini sys.path'e ekle
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Windows Proactor loop desteği
if sys.platform == "win32":
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from config.settings import settings
from database import SessionLocal
from services.pricing_engine import pricing_engine
from services.scraper import scraper
from services.structured_logger import agent_logger


async def main():
    parser = argparse.ArgumentParser(description="On-Par Autonomous AI Pricing Agent Runner")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Dry-Run (Test) modu; veritabanı yazımlarını engeller (Varsayılan: True)")
    parser.add_argument("--live", action="store_true", help="Canlı (Production) modu; veritabanını günceller")
    parser.add_argument("--limit", type=int, default=None, help="Taranacak maksimum parça sayısı")
    parser.add_argument("--oem", type=str, default=None, help="Sadece belirtilen OEM kodunu tara")
    parser.add_argument("--brand", type=str, default=None, help="Parça markası (Strict Brand Matching için)")
    parser.add_argument("--test-scrape", type=str, default=None, help="Sadece scraper motorunu çalıştırır ve trace üretir")
    parser.add_argument("--show-traces", action="store_true", help="Kayıtlı trace (HTML ve Ekran Görüntüsü) dosyalarını listeler")
    parser.add_argument("--no-traces", action="store_true", help="Trace dosyası ve ekran görüntüsü kaydetmeyi devre dışı bırakır")

    args = parser.parse_args()

    # Trace dosyalarını listeleme isteği
    if args.show_traces:
        trace_dir = settings.AGENT_TRACES_DIR
        print(f"\n📂 Trace Klasörü: {os.path.abspath(trace_dir)}")
        if not os.path.exists(trace_dir):
            print("Trace klasörü henüz oluşturulmamış.")
            return

        files = sorted(os.listdir(trace_dir), reverse=True)
        if not files:
            print("Henüz kaydedilmiş trace bulunmuyor.")
            return

        print(f"Toplam {len(files)} adet trace kanıt dosyası bulundu:\n")
        for f in files[:20]:
            size = os.path.getsize(os.path.join(trace_dir, f))
            print(f"  • {f} ({size:,} bytes)")
        if len(files) > 20:
            print(f"  ... ve {len(files) - 20} adet daha.")
        return

    # Sadece doğrudan scraper testi
    if args.test_scrape:
        oem = args.test_scrape.strip()
        brand = args.brand.strip() if args.brand else None
        print(f"\n🚀 Doğrudan Google Shopping Scraper Testi Başlatılıyor: OEM={oem}, Marka={brand or 'Belirtilmedi'}")
        results = await scraper.scrape_oem(oem_code=oem, brand=brand, save_traces=not args.no_traces)
        print(f"\n✅ Tarama tamamlandı. {len(results)} kaynak taranmıştır:")
        for r in results:
            print(f"\n----------------------------------------")
            print(f"Kaynak: {r.get('source_site')}")
            print(f"URL: {r.get('source_url')}")
            print(f"HTTP Kodu: {r.get('status_code')}")
            print(f"Anti-Bot Tespiti: {r.get('anti_bot_detected')}")
            print(f"Motor: {r.get('engine_used')}")
            print(f"HTML Trace: {r.get('html_trace_path')}")
            print(f"Screenshot Trace: {r.get('screenshot_path')}")
            content_preview = r.get('raw_content', '')[:200].replace('\n', ' ')
            print(f"İçerik Özeti ({len(r.get('raw_content', ''))} karakter): {content_preview}...")
            if r.get('error'):
                print(f"Hata: {r.get('error')}")
        return

    # Tam Tarama Döngüsü (Pricing Engine)
    is_dry_run = not args.live  # --live verilmediği sürece varsayılan Dry-Run
    db = SessionLocal()
    try:
        print(f"\n{'='*60}")
        print(f"🤖 ON-PAR AI FIYAT AJANI BAŞLATILIYOR")
        print(f"Mod: {'🧪 DRY-RUN (TEST - Veritabanı Koruma Aktif)' if is_dry_run else '⚡ PRODUCTION (CANLI VERİ GÜNCELLEME)'}")
        print(f"Limit: {args.limit or 'Ayarlardaki Varsayılan'}")
        print(f"OEM Filtresi: {args.oem or 'Tüm Uygun Parçalar'}")
        print(f"{'='*60}\n")

        summary = await pricing_engine.run_full_scan_cycle(
            db=db,
            limit=args.limit,
            dry_run=is_dry_run,
            oem_filter=args.oem
        )

        print(f"\n{'='*60}")
        print(f"📊 TARAMA DÖNGÜSÜ RAPORU")
        print(f"{'='*60}")
        print(f"Durum: {summary.status}")
        print(f"Mesaj: {summary.message}")
        print(f"İncelenen Toplam Parça: {summary.total_scanned}")
        print(f"Güncellenen (veya Simüle Edilen): {summary.auto_updated}")
        print(f"Onay Bekleyenler: {summary.approvals_created}")
        print(f"Fırsat Ürünleri: {summary.opportunities_found}")
        print(f"Katastrofik Veri Engeli (Sanity): {summary.validation_rejected}")
        print(f"Süre: {summary.duration_seconds} saniye")

        if summary.updated_items:
            print(f"\n📈 Fiyat Güncellemeleri:")
            for item in summary.updated_items:
                print(f"  • {item['name']} ({item['oem_code']}): {item['old_buy_price']} TL -> {item['new_buy_price']} TL")

        if summary.validation_rejected_items:
            print(f"\n🛡️ Güvenlik Duvarı Engelleri (Sanity Checks):")
            for item in summary.validation_rejected_items:
                print(f"  • {item['name']} ({item['oem_code']}): Katalog={item['catalog_price']} TL, Çekilen={item['scraped_price']} TL -> {item['reason']}")

        if summary.errors:
            print(f"\n⚠️ Karşılaşılan Hatalar ({len(summary.errors)} adet):")
            for err in summary.errors:
                print(f"  • {err}")

        print(f"\n{'='*60}\n")

    finally:
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
