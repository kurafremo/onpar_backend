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
- 14 günden eski yedekler, yalnız yeni yedek başarıyla alındıktan sonra silinir.
- İsteğe bağlı ortam değişkenleri: `BACKUP_DIR`, `RETENTION_DAYS`, `DB_CONTAINER`, `ENV_FILE`.

## 3. Her gece 03:00 (crontab)

```bash
mkdir -p ~/onpar_yedekler
timedatectl | grep "Time zone"     # Europe/Istanbul değilse: sudo timedatectl set-timezone Europe/Istanbul
pwd                                # aşağıdaki PROJE_YOLU yerine bu çıktıyı yazın
crontab -e
```

Açılan dosyanın sonuna tek satır:

```cron
0 3 * * * /bin/bash PROJE_YOLU/scripts/backup_db.sh >> $HOME/onpar_yedekler/yedek.log 2>&1
```

Ertesi gün kontrol: `tail ~/onpar_yedekler/yedek.log`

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
