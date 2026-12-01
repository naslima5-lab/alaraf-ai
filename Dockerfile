FROM python:3.11-slim
WORKDIR /app
COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt
# Fase 15: server.py mengimpor quran/turats_db/versi, tanpa modul ini container
# langsung mati saat start (deploy nonZeroExit 1).
COPY server.py online.py terjemah.py upgrade.py al_araf_icon.png ./
COPY quran.py turats_db.py versi.py ./
# Fase 19 susulan (B7): quran.db 2,8 MB dan al_araf_turats.db 25,9 MB sudah ada
# di repo GitHub, hanya belum pernah disalin ke image. Tanpa dua berkas ini
# /api/quran dan /api/turats menjawab kosong ("kitab: 0"). terjemah.db (246 MB)
# sengaja tidak ikut: melebihi batas 100 MB GitHub, dan /api/terjemah sudah
# dijawab lapisan AI. Sisa jalur DB turun ke 503/kosong bila berkas tak ada.
# Ikon PWA dan foto founder: tanpa baris ini /ikon-192.png, /ikon-512.png,
# /ikon-180.png, /bsi.png, dan /foto.png menjawab 404 sehingga ikon aplikasi
# HP (Add to Home Screen) kosong.
COPY ikon-192.png ikon-512.png ikon-180.png bsi.png foto-founder.jpg ./
COPY quran.db al_araf_turats.db ./
# Glosarium fiqh + aturan nahwu (paket "bahasa ollama"): dipakai terjemah.py
# lewat kamus_fiqh.py supaya istilah Arab-Indonesia konsisten di web.
COPY kamus_fiqh.py ./
COPY kamus/ ./kamus/
# Katalog kitab bawaan (3,2 MB) supaya /api/kitab dan angka "kitab" di
# /api/status tidak nol saat C:\shamela tidak ada di container.
COPY kitab_index.json ./
ENV GEMINI_API_KEY=""
EXPOSE 8000
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
