# onpar_backend — FastAPI Backend Hafızası

Kök kurallar için `../../CLAUDE.md` dosyasına bak. Bu dosya yalnız backend'e özgü bilgileri içerir.

## Yapı

```
main.py                 Uygulama girişi: router bağlama, CORS, global hata yakalayıcı,
                        ensure_database_schema_columns() (idempotent ALTER TABLE göçleri)
models.py               SQLAlchemy modelleri; to_decimal() yardımcı fonksiyonu
database.py             engine, SessionLocal, get_db
api/deps.py             get_current_user, require_admin, kasa yardımcıları,
                        record_cash_transaction, sync_toros_virman_sales_for_work_order
api/parts_router.py     /api/spare-parts (liste, {barcode} sorgu, CRUD)
api/sales_router.py     /api/sales (tekli, bulk, history, receipt-pdf, update, delete)
api/toros_router.py     /api/toros/* (müşteri, araç, plaka lookup, iş emri, kalem, ödeme, kasa, virman)
api/admin_agents_router.py  /api/admin/agents/* (Ajan Kontrol Merkezi: karar geçmişi, siteler, hafıza, teşhis; yalnız yönetici)
api/customers_router.py / suppliers_router.py / cash_router.py / executive_router.py / ai_router.py ...
schemas/onpar.py        OnPar Pydantic şemaları (SaleCreate, SaleResponse ...)
schemas/toros.py        Toros Pydantic şemaları
services/pdf_generator.py  A4 OnPar satış fişi / cari ekstre PDF (reportlab), format_istanbul() (diske yazılmaz)
services/pdf_service.py    Toros servis formu: fiyatsız müşteri nüshası + patron nüshası (diske yazılmaz)
tests/                  unittest + FastAPI TestClient, izole in-memory SQLite (StaticPool)
```

## Uç nokta deseni

Her uç birden çok yol ile yayınlanır; yenisini eklerken kopyala:

```python
@sales_router.get("/sales/history", response_model=List[SaleResponse])
@sales_router.get("/sales/history/", response_model=List[SaleResponse])
@sales_router.get("/api/sales/history", response_model=List[SaleResponse])
@sales_router.get("/api/sales/history/", response_model=List[SaleResponse])
```

Statik yollar (`/api/toros/vehicles/lookup/{plate}`) dinamik yollardan (`/api/toros/vehicles/{vehicle_id}`) **önce** tanımlanmalı.

## Satış defteri

- `GET /api/sales/history`: düz liste (eski istemciler, ana sayfa); toplam `X-Total-Count` başlığında. `/api/sales/history/paged`: sayfa + özet.
  Özet filtreye uyan bütün kayıtlardan SQL ile hesaplanır. Tarihler TSİ günüdür, UTC'ye `_istanbul_day_start_utc` çevirir.
- Sıralama `sale_date DESC, id DESC`: sepet kalemleri aynı anı taşır, `id` olmadan sayfalar arasında kayıt atlanır.
- `unit_buy_price` bu iki uçta ve satış düzenlemede Patron/Yönetici olmayana `null` döner (`_sale_response`); ORM nesnesini değil yanıt nesnesini değiştir.
- `PUT`/`DELETE /api/sales/{id}`: yönetici her tarihte, personel yalnız TSİ bugününün satışında yetkili (aksi 403), usta yetkisiz.
  `reason` personelde zorunlu (400); şemada opsiyoneldir, çünkü eski yönetici istemcileri göndermez ("Belirtilmedi" yazılır).
- Düzenleme/silmede stok, kasa/cari hareketi ve `AuditLog` satırı aynı `commit` içindedir; burada `log_audit_trail` kullanma (ayrı commit atar, hatayı yutar).
  Silme soft-delete'tir. `TOROS_VIRMAN` ve (düzenlemede) `Karma` satış reddedilir. Testler: `tests/test_sale_edit_delete_rbac.py`.

## Ajan ölçümü

- `GET /api/admin/agents/metrics?days=7` (yönetici, 1-90) ve Pazartesi 08:30 TSİ Telegram raporu aynı özeti kullanır: `services/agent_learning.py::agent_metrics`.
- Türkçe metni küçültürken düz `.lower()` kullanma (`İ` → `i`+U+0307 kelimeyi böler): `market_price_agent._tr_lower` / `_fold_words`.
- "Neden bulunamadı?": tarama kaydındaki ham JSON yalnız `agent_learning.scan_detail()` ile dışarı verilir (alan seçimi + `scrub_secrets`).
  Kullananlar: `PendingApprovalResponse.scan_detail` ve `GET /api/admin/agents/diagnostics/export?days=1-90`. Eski kayıtta `null`.
  Oranlar yüzdedir, payda yoksa `null`. Yalnız sayaç/alan adı/kategori döner; ham ajan çıktısı veya kullanıcı bilgisi ekleme.
- Telegram mesajları HTML'dir: değişken metni `html.escape` ile yaz. Telegram/DB istisna metnini loglama (token/adres taşır), türünü yaz.

## Fiyat taraması ve dayanıklılık

- Otomatik tarama günde BİR kez, 12:00 Europe/Istanbul. Saat `config/settings.py` içinde sabittir, `.env`'den okunmaz.
  Zamanlanmış görev `run_daily_scan()` üzerinden çalışır; gün `app_settings.price_scan_last_auto_date` ile işaretlenir, aynı gün ikinci
  otomatik tarama olmaz. Elle tetikleme (`/api/pricing/agent/run`) `execute_agent_job`'ı doğrudan çağırır, bu sınıra girmez.
- Gemini'nin tüm modelleri 503/504 dönerse `llm_breaker` 10 dk açılır: hakem HEURISTIC'e düşer, neden `LLM_UNAVAILABLE` yazılır.
  LLM'siz sonuç 48 saatlik önbelleğe alınmaz. Alış çapası (0.70x–3.50x) bu durumda da aynen uygulanır.
- Arama gürültüsü `noise_reason` ile elenir; ürün kodunu içeren ilan hiçbir zaman elenmez.
- Site puanı sıfırlama `app_settings.domain_score_baselines` yazar; sayaçlar silinmez, puan bu taban üzerinden hesaplanır.

## Para ve stok

- Tüm tutarlar `Decimal`: `to_decimal(x)`; `Decimal("0.00")` ile başlat; `float` toplama yok.
- Stok/kasa güncellemesi: `db.query(...).with_for_update().first()` → değişiklik → tek `db.commit()`. Hata olursa `db.rollback()`.
- Kasa hareketi her zaman `record_cash_transaction(...)` ile defterlenir.
- Toros iş emrine PART eklemek stoğu düşer; `TOROS_VIRMAN` satış kaydı tahsilatta otomatik oluşur, elle oluşturma.

## PDF ve sürüm

- Hiçbir PDF `static/` altına yazılmaz: üretici `(dosya adı, bytes)` döner, uç `inline_pdf_response()` ile yanıtlar. Saatler `format_istanbul()`.
- Toros servis formu iletişim satırı: `TOROS_BUSINESS_ADDRESS` / `_PHONE` / `_WHATSAPP` (boş olan basılmaz).
- `GET /api/system/version` (auth'suz): `min_client_version` = `.env` `APP_MIN_SUPPORTED_VERSION`. Eski istemciyi KIRAN değişiklikte
  `settings.API_VERSION` artırılır (Flutter `kSupportedApiVersion`).
- 500 yanıtına `str(exc)` koyma; beklenmeyen hatayı `main.py` global yakalayıcısına bırak.

## Şema göçü

Alembic yok. Yeni sütun → `models.py` + `main.py::ensure_database_schema_columns` içindeki `migrations` sözlüğüne
`("sütun", "DDL")` ekle. Yeni tablo → `Base.metadata.create_all` zaten oluşturur.

## Güvenlik (Faz 0)

- Sunucu `.env`: `ENV=production` (docs/redoc/openapi kapanır), `ALLOWED_ORIGINS=https://...` (virgüllü; üretimde `*` yok sayılır).
- Üretimde başlatma reddi: `SQLALCHEMY_DATABASE_URL` eksik/SQLite (`database.py`) veya `SECRET_KEY` örnek/32 karakterden kısa (`config/settings.py`). Şablon: `.env.example`.
- 5432 ve 5050 yalnız `127.0.0.1`'e bağlı; pgAdmin için `PGADMIN_BIND_IP` (Tailscale IP). API veritabanına `veritabani:5432` ile bağlanır.
- Yedek/geri yükleme: `scripts/backup_db.sh` (veritabanı + `private_uploads/` arşivi), `scripts/restore_db.sh`, belge `scripts/README.md`.
- `/register` yalnız Patron/Yönetici token'ı ile; boş veritabanında ilk patron `ADMIN_MASTER_KEY` ile açılır.
- Yeni Gemini/AI ucu → `services/rate_limiter.py` (`ai_limiter` / `bulk_scan_limiter`). Yeni `UploadFile` ucu → `services/upload_security.py::read_validated_upload`.
- İndirim yazan her uç `enforce_discount_policy` / `enforce_collection_discount` çağırır.

## Doğrulama

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests          # tüm testler (~15 sn)
.venv\Scripts\python.exe -m unittest tests.test_toros_crm -v    # tek dosya
.venv\Scripts\python.exe -m py_compile api\sales_router.py      # hızlı sözdizimi
```

`main` import'u tablo oluşturur ve `.env` içindeki adrese bağlanır: `main` kullanan her test dosyası, model import'undan ÖNCE
`os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")` yazmalı. Yeni test yazarken `tests/test_toros_crm.py` içindeki `setUp` desenini
(in-memory SQLite + `app.dependency_overrides[get_db]` + `get_current_user`) kopyala.

## Dağıtım

Sunucu Docker Compose (`toros_fastapi`, `toros_postgres`). Kod `volumes: .:/app` ile bağlı; değişen `.py`
dosyalarını sunucuya kopyalayıp `docker compose restart api` yeterlidir. Bu adım kullanıcı onayı olmadan yapılmaz.
