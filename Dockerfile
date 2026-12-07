# 1. İçinde Python kurulu olan hazır ve hafif bir Linux sistemi indir
FROM python:3.11-slim

# 2. Konteyner içinde kendimize bir çalışma klasörü oluşturalım
WORKDIR /app

# 2.1 PDF Türkçe karakter güvencesi: projeye gömülü assets/fonts/Roboto-*.ttf birincil kaynaktır;
#     yedek olarak Unicode DejaVu fontları da kurulur (İ, ı, Ş, ş, Ğ, ğ, ₺ siyah kare basmaz).
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# 3. Kütüphane listemizi (requirements.txt) konteynerin içine kopyala
COPY requirements.txt .

# 4. Listeyi okuyup gerekli kütüphaneleri (fastapi, uvicorn) kur
RUN pip install --no-cache-dir -r requirements.txt

# 5. Bizim yazdığımız tüm kodları (main.py vs.) konteynerin içine kopyala
COPY . .

# 6. Uygulamayı 8000 portundan dışarıya açarak çalıştır
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]