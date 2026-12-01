# Cara menaruh Alaraf AI di internet (gratis)

Isi folder ini adalah server web-nya saja (tanpa kunci API, tanpa data pribadi).

| Berkas | Kegunaan |
|---|---|
| `server.py` | aplikasi FastAPI (UI + API) |
| `online.py` | klien Gemini, membaca kunci dari variabel lingkungan |
| `terjemah.py` | penerjemahan + pemeriksaan hasil |
| `upgrade.py` | pencarian kitab + cache |
| `Dockerfile` | resep kontainer untuk Render / Hugging Face |
| `requirements-server.txt` | daftar paket Python |
| `README.md` | metadata Hugging Face Space |

**Jangan pernah** menaruh kunci API di dalam folder ini. Kunci hanya dimasukkan
sebagai *environment variable* / *secret* di layanan hosting.

---

## Jalur A — Hugging Face Spaces (gratis, alamat paling cantik)

Alamat akhir: `https://<username>-alaraf-ai.hf.space`

1. Buka <https://huggingface.co> → daftar/masuk (boleh pakai email nas.lima5@gmail.com).
2. Klik **New** → **Space**.
3. Isi:
   - Name: `alaraf-ai`
   - License: bebas (mis. MIT)
   - SDK: **Docker**
   - Hardware: **CPU basic — Free**
   - Visibility: Public
4. Klik **Create Space**.
5. Pada tab **Files** → **Add file** → **Upload files** → unggah semua isi folder ini
   (`server.py`, `online.py`, `terjemah.py`, `upgrade.py`, `Dockerfile`,
   `requirements-server.txt`, `README.md`, `al_araf_icon.png`).
   Jika bingung, unggah ZIP-nya lalu ekstrak lewat menu Files.
6. Buka **Settings** → **Variables and secrets** → **New secret**, tambahkan:
   - `GEMINI_API_KEY` = kunci Google AI Studio Anda
   - `AIARAF_PASSWORD` = kata sandi pilihan Anda (wajib)
7. Tunggu status **Running** (2–5 menit). Buka alamat Space Anda.
8. Saat dibuka, browser minta sandi: user `alaraf`, sandi = `AIARAF_PASSWORD`.

---

## Jalur B — Render (alamat `alaraf-ai.onrender.com`)

1. Buat repo baru di GitHub (boleh lewat web: **New repository** → nama `alaraf-ai`).
2. Di repo kosong: **uploading an existing file** → seret semua isi folder ini → **Commit**.
3. Buka <https://render.com> → daftar/masuk dengan GitHub.
4. **New** → **Blueprint** → pilih repo `alaraf-ai` → **Apply**.
5. Isi variabel:
   - `GEMINI_API_KEY`
   - `AIARAF_PASSWORD`
6. Tunggu deploy selesai. Alamat: `https://alaraf-ai.onrender.com`.

Catatan: paket gratis Render tidur setelah ±15 menit menganggur; permintaan
pertama setelah tidur butuh ±30 detik.

---

## Jalur C — laptop ini (sudah jalan)

```
cd C:\AIAlAraf
py -3.11 -m uvicorn server:app --host 127.0.0.1 --port 8000
```

---

## Uji setelah online

```
curl -u alaraf:SANDI_ANDA https://ALAMAT-ANDA/api/status
curl -u alaraf:SANDI_ANDA -X POST https://ALAMAT-ANDA/api/terjemah \
     -H "Content-Type: application/json" \
     -d "{\"teks\":\"العلم نور\"}"
```

Yang diharapkan: `{"online":true, ...}` dan terjemahan
*"Ilmu adalah cahaya"*.

## Kalau mau kunci lebih aman

1. Buat kunci baru di <https://aistudio.google.com/apikey>, hapus yang lama.
2. Buat kunci khusus untuk server, dengan batas kuota.
3. Jangan bagikan tautan server ke media sosial terbuka.
4. Ganti `AIARAF_PASSWORD` bila pernah bocor.
