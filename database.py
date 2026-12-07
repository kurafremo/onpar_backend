import os
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv()

# Güvenlik: Canlı veritabanı adresi kesinlikle .env ortam değişkeninden okunur (kod içinde şifre tutulmaz).
SQLALCHEMY_DATABASE_URL = os.getenv("SQLALCHEMY_DATABASE_URL", "").strip()

if not SQLALCHEMY_DATABASE_URL:
    # Sadece yerel izole testler için güvenli SQLite yedeği
    SQLALCHEMY_DATABASE_URL = "sqlite:///./onpar_local_dev.db"

if SQLALCHEMY_DATABASE_URL.startswith("sqlite"):
    engine = create_engine(
        SQLALCHEMY_DATABASE_URL,
        connect_args={"check_same_thread": False},
    )
else:
    # Kurumsal ERP Seviyesinde Bağlantı Havuzu & Tailscale/Ağ Zaman Aşımı Koruması
    engine = create_engine(
        SQLALCHEMY_DATABASE_URL,
        pool_pre_ping=True,       # Havuzdaki bayat/düşmüş bağlantıları otomatik doğrular ve yeniler
        pool_recycle=300,         # 5 dakikada bir bağlantıyı yenileyerek Tailscale/VPN/NAT kopmalarını önler
        pool_size=15,             # Eşzamanlı bağlantı tabanı
        max_overflow=25,          # Yoğunluk anında açılabilecek azami ek bağlantı
        pool_timeout=20,          # Bağlantı bekleme tavan süresi (kilitlenmeyi engeller)
        connect_args={
            "connect_timeout": 10,
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 5,
        },
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
