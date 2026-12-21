# Yedekleme ve geri yükleme

Komutlar sunucuda, `docker-compose.yml` dosyasının bulunduğu klasörde çalıştırılır. Kullanıcı `docker`
komutunu `sudo`'suz kullanabilmelidir (`docker ps` hata vermemeli).

## 1. Şifreleme parolası

```bash
openssl rand -hex 32     # çıktıyı .env içine BACKUP_PASSPHRASE=... olarak yazın
```

Parolayı sunucu **dışında** da saklayın (parola yöneticisi). Kaybolursa şifreli yedekler açılamaz.
Boş bırakılırsa yedek şifresiz alınır ve betik uyarır.

## 2. Elle yedek

```bash
bash scripts/backup_db.sh
ls -lh ~/onpar_yedekler
```

- Çıktı: `onpar_db_YYYY-AA-GG_SSDDss.dump.enc` (şifresizse `.dump`).
- `private_uploads/` (yüklenen faturalar) varsa aynı damgayla `onpar_private_uploads_....tar.gz.enc` (şifresizse
  `.tar.gz`) olarak arşivlenir; klasör yoksa atlanır. Arşiv API konteynerinin içinden alınır, `toros_fastapi` çalışıyor olmalı.
- 14 günden eski yedekler, yalnız yeni yedek başarıyla alındıktan sonra silinir.
- İsteğe bağlı ortam değişkenleri: `BACKUP_DIR`, `RETENTION_DAYS`, `DB_CONTAINER`, `API_CONTAINER`, `ENV_FILE`.

## 3. Akşam kapanış yedeğiyle ilişkisi

Sunucudaki `root` cron'u (akşam kapanış/yedekleme) aynen çalışmaya devam eder. Bu betikler yalnız elle,
gerektiğinde çalıştırılır; crontab'a eklenmez ve root yedeklerinin klasörüne dokunmaz.

Yedekler aynı sunucuda durur; disk arızasına karşı düzenli olarak başka bir makineye kopyalayın.

## 4. Geri yükleme

```bash
ls -lh ~/onpar_yedekler
bash scripts/restore_db.sh ~/onpar_yedekler/onpar_db_2026-12-12_030000.dump.enc
```

1. Parola ve dosya doğrulanır, `EVET` onayı istenir.
2. API durdurulur; yedek ayrı bir veritabanına açılır. Hata olursa canlı veritabanına dokunulmaz.
3. Veritabanları yer değiştirir, API yeniden başlar. Hata durumunda da API yeniden başlatılır.
4. Önceki veritabanı `onpar_db_eski_<tarih>` adıyla saklanır; silme komutu ekrana yazılır.

Yedekten sonra girilen kayıtlar canlıda görünmez; gerekiyorsa `onpar_db_eski_...` içinden bakılır.

Geri almak (önceki veritabanına dönmek) için adları tersine çevirin:

```bash
docker stop toros_fastapi
docker exec toros_postgres psql -U onpar_user -d postgres -1 \
  -c 'ALTER DATABASE onpar_db RENAME TO onpar_db_vazgecilen' \
  -c 'ALTER DATABASE onpar_db_eski_TARIH RENAME TO onpar_db'
docker start toros_fastapi
```

Dosyayı yalnız açmak için (geri yüklemeden):

```bash
read -rs BACKUP_PASSPHRASE && export BACKUP_PASSPHRASE
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:BACKUP_PASSPHRASE -in YEDEK.dump.enc -out YEDEK.dump
```

### Yüklenen belgeleri geri açmak

`restore_db.sh` yalnız veritabanını geri yükler. Belgeler için arşivi önce ayrı bir klasöre açıp kontrol edin:

```bash
mkdir -p ~/belge_geri
read -rs BACKUP_PASSPHRASE && export BACKUP_PASSPHRASE
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:BACKUP_PASSPHRASE \
  -in ~/onpar_yedekler/onpar_private_uploads_TARIH.tar.gz.enc | tar -xzf - -C ~/belge_geri
```

Şifresiz arşivde: `tar -xzf onpar_private_uploads_TARIH.tar.gz -C ~/belge_geri`.
