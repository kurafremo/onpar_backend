import psycopg2
import os
from dotenv import load_dotenv
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def update_database():
    # .env dosyasını zorla oku
    load_dotenv()
    
    # URL'yi doğrudan ortam değişkenlerinden çek
    db_url_raw = os.getenv("SQLALCHEMY_DATABASE_URL")
    
    if not db_url_raw:
        logger.error("HATA: .env dosyasında SQLALCHEMY_DATABASE_URL bulunamadı!")
        return

    try:
        # psycopg2'nin anlayacağı formata (saf postgresql://) çeviriyoruz
        db_url = db_url_raw.replace("postgresql+psycopg://", "postgresql://")
        
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        cursor = conn.cursor()

        # Eksik sütunları ekle
        logger.info("Veritabanı güncelleniyor: 'is_opportunity', 'category', 'compatible_vehicles' sütunları ekleniyor...")
        cursor.execute("ALTER TABLE spare_parts ADD COLUMN IF NOT EXISTS is_opportunity BOOLEAN DEFAULT FALSE;")
        cursor.execute("ALTER TABLE spare_parts ADD COLUMN IF NOT EXISTS category VARCHAR(100);")
        cursor.execute("ALTER TABLE spare_parts ADD COLUMN IF NOT EXISTS compatible_vehicles TEXT;")
        cursor.execute("UPDATE spare_parts SET compatible_vehicles = model WHERE compatible_vehicles IS NULL AND model IS NOT NULL;")
        
        logger.info("Güncelleme BAŞARILI! Sütun eklendi.")
        
    except Exception as e:
        logger.error(f"Güncelleme sırasında hata oluştu: {e}")
    finally:
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals():
            conn.close()

if __name__ == "__main__":
    update_database()