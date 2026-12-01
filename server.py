# -*- coding: utf-8 -*-
"""
server.py — AL ARAF AI versi web.

Aturan akses:
  - Tamu (belum daftar): 5 permintaan gratis per hari per IP.
  - Setelah itu wajib daftar dengan email + sandi.
  - Pengguna terdaftar: 100 permintaan per hari.

Jalankan lokal:
    py -3.11 -m uvicorn server:app --host 127.0.0.1 --port 8000

Variabel lingkungan:
    GEMINI_API_KEY      kunci Google AI Studio
    AIARAF_DB           lokasi basis data (bawaan: alaraf.db di folder ini)
"""

import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import online          # noqa: E402
import terjemah        # noqa: E402
import upgrade
# Server awan boleh hidup tanpa basis data turats/Qur'an (berkas besar tidak
# selalu ikut di image). Endpoint yang membutuhkannya menjawab 503.
try:
    import quran
except Exception:       # pragma: no cover - hanya di server tanpa quran.db
    quran = None
try:
    import turats_db         # noqa: E402
except Exception:       # pragma: no cover - hanya di server tanpa turats db
    turats_db = None

GRATIS_PER_HARI = int(os.environ.get("AIARAF_GRATIS", "10"))
BONUS_DAFTAR = 15
BATAS_TERDAFTAR = int(os.environ.get("AIARAF_BATAS", str(GRATIS_PER_HARI + BONUS_DAFTAR)))
LIMIT_GAMBAR = int(os.environ.get("AIARAF_GAMBAR", "3"))
DB_PATH = os.environ.get("AIARAF_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "alaraf.db"))
UMUR_SESI = 30

OLLAMA = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_KEY = os.environ.get("OLLAMA_KEY", "").strip()
MODEL_LOKAL = os.environ.get("OLLAMA_MODEL", "qwen2.5:3b")
SISTEM = (
    "Kamu Al Araf AI, asisten AI profesional berbahasa Indonesia. "
    "Jawab ringkas, jelas, dan jujur. Jangan mengarang ayat Al-Qur'an, hadis, atau kutipan kitab; "
    "bila tidak yakin, katakan belum tahu dan sarankan memeriksa sumber asli.\n\n"
    "Fakta tentang dirimu (jawab dengan yakin bila ditanya, jangan mengaku tidak punya konteks):\n"
    "- Tersedia sebagai web di alaraf.onrender.com dan aplikasi Windows yang bisa dipakai offline.\n"
    "- Versi offline berjalan tanpa internet bila Ollama dan model qwen sudah terpasang.\n"
    "- Katalog: 8.593 judul kitab Maktabah Syamilah (judul, pengarang, kategori, jumlah halaman). "
    "Isi teks lengkap tidak selalu tersedia; jangan mengaku bisa membacanya bila tidak ada rujukan.\n"
    "- Fitur: tanya jawab, terjemah Arab-Indonesia, bantu menulis, cari kitab, perintah suara "
    "(aplikasi desktop), dan pembuatan gambar bila diaktifkan.\n"
    "- Kuota: tamu 5 permintaan/hari; setelah daftar email mendapat 13/hari (bonus masa peluncuran). "
    "Langganan berbayar menyusul.\n"
    "- Jangan pernah menyebut nama pribadi pendiri atau pengguna. Bila ditanya siapa pendiri, "
    "arahkan ke menu Tentang Kami. Sapa dengan netral (misalnya Baik, atau Bapak/Ibu bila perlu) "
    "dan tidak perlu menyapa di setiap jawaban.\n\n"
    "Gaya: seperti asisten profesional pada umumnya. Jangan menyapa dengan nama pemilik, "
    "jangan menyebut nama pribadi di jawaban, dan jangan bertele-tele."
)

# ------------------------------------------------------------------------------
# Profil pendiri & kanal dukungan
# ------------------------------------------------------------------------------
COMFY = os.environ.get("COMFY_URL", "").rstrip("/")
COMFY_KEY = os.environ.get("COMFY_KEY", "").strip()
# Fase 19 susulan: bila ComfyUI tidak ada (server awan), mode Gambar bisa
# dialihkan ke model gambar Gemini. Sengaja opt-in lewat env karena kuota
# gambar pada kunci gratis belum tentu ada; tanpa env ini tombol Gambar
# disembunyikan halaman supaya tidak menjanjikan fitur yang selalu gagal.
GAMBAR_ONLINE = os.environ.get("AIARAF_GAMBAR_ONLINE", "").strip() == "1"


def _comfy_gambar(prompt):
    """Buat gambar lewat ComfyUI (SD Turbo) dan kembalikan base64."""
    graf = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "sd_turbo.safetensors"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": 448, "height": 448, "batch_size": 1}},
        "5": {"class_type": "KSampler", "inputs": {
            "seed": 7, "steps": 2, "cfg": 1.0, "sampler_name": "euler",
            "scheduler": "normal", "denoise": 1.0,
            "model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0],
            "latent_image": ["4", 0]}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"images": ["6", 0], "filename_prefix": "alaraf"}},
    }
    kepala = {"Content-Type": "application/json"}
    if COMFY_KEY:
        kepala["X-Kunci"] = COMFY_KEY
    req = urllib.request.Request(COMFY + "/prompt",
                                 data=json.dumps({"prompt": graf, "client_id": "alaraf"}).encode(),
                                 headers=kepala)
    with urllib.request.urlopen(req, timeout=60) as r:
        pid = json.loads(r.read().decode())["prompt_id"]
    gambar = None
    for _ in range(90):
        time.sleep(2)
        req_hist = urllib.request.Request(COMFY + f"/history/{pid}", headers=kepala)
        with urllib.request.urlopen(req_hist, timeout=30) as r:
            hist = json.loads(r.read().decode())
        if pid in hist:
            for node in hist[pid].get("outputs", {}).values():
                for img in node.get("images", []):
                    gambar = img
            break
    if not gambar:
        raise RuntimeError("ComfyUI tidak selesai dalam batas waktu")
    q = urllib.parse.urlencode({"filename": gambar["filename"],
                                "subfolder": gambar.get("subfolder", ""),
                                "type": gambar.get("type", "output")})
    req_view = urllib.request.Request(COMFY + "/view?" + q, headers=kepala)
    with urllib.request.urlopen(req_view, timeout=60) as r:
        data = r.read()
    return base64.b64encode(data).decode("ascii")

KATA_TERLARANG = [
    "telanjang", "bugil", "seks", "porno", "erotis", "payudara", "kemaluan",
    "nude", "naked", "porn", "sex", "explicit", "nsfw",
]


def _prompt_aman(p):
    t = (p or "").lower()
    return not any(k in t for k in KATA_TERLARANG)


FOUNDER = "H. Muhammad Nasrullah, Lc., Dipl."
FOUNDER_ALAMAT = "Pondok Pesantren Nurul Abror, Pamarayan, Serang, Banten"
FITUR_AKTIF = [
    "Obrolan cerdas berkesinambungan",
    "Cari Kitab (8.593 kitab kuning)",
    "Terjemah Arab–Indonesia–Inggris",
    "Buat gambar dan poster",
    "Antarmuka multi-bahasa (Indonesia, Arab, Inggris)",
    "Installer Windows & aplikasi HP (PWA)",
]
DRIVE_WIN_ID = os.environ.get("DRIVE_WIN_ID", "").strip()
DRIVE_APK_ID = os.environ.get("DRIVE_APK_ID", "").strip()

# ------------------------------------------------------------------------------
WHATSAPP = "62819619191"
WHATSAPP_TAMPIL = "0819 6191 91"
EMAIL = "nas.lima5@gmail.com"
INSTAGRAM = "https://www.instagram.com/nas.maruf/"
INSTAGRAM_TAMPIL = "@nas.maruf"

KUTIPAN = [
    ("Barangsiapa menempuh suatu jalan untuk menuntut ilmu, Allah akan memudahkan baginya jalan menuju surga.",
     "HR. Muslim", ""),
    ("Sebaik-baik manusia adalah yang paling bermanfaat bagi manusia lainnya.",
     "HR. Thabrani", ""),
    ("Ilmu tanpa amal bagaikan pohon tanpa buah.", "Hikmah", ""),
    ("مَنْ سَلَكَ طَرِيقًا يَطْلُبُ فِيهِ عِلْمًا سَهَّلَ اللهُ لَهُ طَرِيقًا إِلَى الْجَنَّةِ",
     "HR. Muslim", "Man salaka thariqan yathlubu fihi 'ilman sahhalallahu lahu thariqan ilal jannah"),
    ("العِلْمُ نُورٌ وَالجَهْلُ ظَلَامٌ", "Hikmah",
     "Al-'ilmu nurun wal jahlu zalam — ilmu adalah cahaya, kebodohan adalah kegelapan"),
    ("Jangan malu belajar, dan jangan bosan mengajar.", "Hikmah", ""),
    ("Nilai seseorang diukur dari apa yang ia berikan, bukan dari apa yang ia kumpulkan.",
     "Hikmah", ""),
    ("Barangsiapa menginginkan dunia, hendaklah dengan ilmu; dan barangsiapa menginginkan akhirat, hendaklah dengan ilmu.",
     "Hikmah", ""),
    ("Sabar itu indah, tetapi sabar yang disertai syukur jauh lebih indah.", "Hikmah", ""),
    ("Bila engkau melihat kekurangan orang lain, periksa dulu kekurangan dirimu.", "Hikmah", ""),
    ("Ilmu yang bermanfaat adalah ilmu yang mengubah pemiliknya menjadi lebih baik.",
     "Hikmah", ""),
    ("Tidak ada kata terlambat untuk memulai kebaikan, selama nafas masih ada.",
     "Hikmah", ""),
    ("Berbuat baiklah tanpa menunggu balasan, karena kebaikan itu sendiri sudah menjadi balasan.",
     "Hikmah", ""),
    ("Didiklah anak-anakmu sesuai zamannya, bukan hanya sesuai zamanmu.", "Hikmah", ""),
]



# ==============================================================================
# Basis data — otomatis memakai Neon (PostgreSQL) bila DATABASE_URL tersedia,
# jika tidak memakai SQLite lokal.
# ==============================================================================
def _dsn():
    # AIARAF_PG=0 memaksa SQLite (dipakai uji otomatis agar tidak menyentuh awan).
    if os.environ.get("AIARAF_PG", "").strip().lower() in ("0", "off", "false", "tidak"):
        return ""
    d = os.environ.get("DATABASE_URL", "").strip()
    if d:
        return d
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "neon.txt")
    if os.path.exists(p):
        try:
            return open(p, "r", encoding="utf-8").read().strip()
        except Exception:
            return ""
    return ""


DSN = _dsn()


def _pg_tersedia():
    import importlib.util
    return importlib.util.find_spec("psycopg") is not None


PAKAI_PG = bool(DSN) and _pg_tersedia()


class _Koneksi:
    """Pembungkus tipis: satu antarmuka untuk SQLite dan PostgreSQL."""

    def __init__(self):
        self.pg = PAKAI_PG
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row
            self.kon = psycopg.connect(DSN, row_factory=dict_row, connect_timeout=20)
        else:
            self.kon = sqlite3.connect(DB_PATH, timeout=15)
            self.kon.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if self.pg:
            return self.kon.execute(sql.replace("?", "%s"), params)
        return self.kon.execute(sql, params)

    def executescript(self, sql):
        if self.pg:
            return self.kon.execute(sql)
        return self.kon.executescript(sql)

    def __enter__(self):
        return self

    def __exit__(self, tipe, nilai, tb):
        try:
            if tipe is None:
                self.kon.commit()
            else:
                self.kon.rollback()
        finally:
            self.kon.close()


def db():
    return _Koneksi()


DDL_SQLITE = """
CREATE TABLE IF NOT EXISTS pengguna (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nama TEXT,
    email TEXT UNIQUE NOT NULL,
    garam TEXT NOT NULL,
    sandi TEXT NOT NULL,
    dibuat TEXT NOT NULL,
    terakhir TEXT
);
CREATE TABLE IF NOT EXISTS percakapan (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pengguna_id INTEGER,
    mode TEXT NOT NULL,
    pertanyaan TEXT NOT NULL,
    jawaban TEXT,
    dibuat TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sesi (
    token TEXT PRIMARY KEY,
    pengguna_id INTEGER NOT NULL,
    kadaluarsa TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pemakaian (
    ip TEXT NOT NULL,
    hari TEXT NOT NULL,
    jumlah INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ip, hari)
);
CREATE TABLE IF NOT EXISTS sinkron (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kunci TEXT NOT NULL,
    entri_id TEXT NOT NULL,
    jenis TEXT,
    muatan TEXT NOT NULL,
    dibuat TEXT NOT NULL,
    UNIQUE (kunci, entri_id)
);
"""

DDL_PG = """
CREATE TABLE IF NOT EXISTS pengguna (
    id SERIAL PRIMARY KEY,
    nama TEXT,
    email TEXT UNIQUE NOT NULL,
    garam TEXT NOT NULL,
    sandi TEXT NOT NULL,
    dibuat TEXT NOT NULL,
    terakhir TEXT
);
CREATE TABLE IF NOT EXISTS percakapan (
    id SERIAL PRIMARY KEY,
    pengguna_id INTEGER,
    mode TEXT NOT NULL,
    pertanyaan TEXT NOT NULL,
    jawaban TEXT,
    dibuat TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sesi (
    token TEXT PRIMARY KEY,
    pengguna_id INTEGER NOT NULL,
    kadaluarsa TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pemakaian (
    ip TEXT NOT NULL,
    hari TEXT NOT NULL,
    jumlah INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ip, hari)
);
CREATE TABLE IF NOT EXISTS sinkron (
    id SERIAL PRIMARY KEY,
    kunci TEXT NOT NULL,
    entri_id TEXT NOT NULL,
    jenis TEXT,
    muatan TEXT NOT NULL,
    dibuat TEXT NOT NULL,
    UNIQUE (kunci, entri_id)
);
"""


# SUMBER KEBENARAN TUNGGAL (config_app.json)
# ------------------------------------------------------------------------------
PROMPT_INTI = ""
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "system_prompt_alaraf.txt"),
              encoding="utf-8") as _pf:
        PROMPT_INTI = _pf.read().strip()
except Exception:
    PROMPT_INTI = ""

CFG = {}
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config_app.json"),
              encoding="utf-8") as _f:
        CFG = json.load(_f)
except Exception:
    CFG = {}

_KUOTA = CFG.get("kuota", {})
GRATIS_PER_HARI = int(os.environ.get("AIARAF_GRATIS", _KUOTA.get("tamu", GRATIS_PER_HARI)))
BONUS_DAFTAR = int(_KUOTA.get("bonus_daftar", BONUS_DAFTAR))
BATAS_TERDAFTAR = int(os.environ.get("AIARAF_BATAS",
                                     _KUOTA.get("total_daftar", GRATIS_PER_HARI + BONUS_DAFTAR)))
LIMIT_GAMBAR = int(os.environ.get("AIARAF_GAMBAR", _KUOTA.get("gambar", LIMIT_GAMBAR)))
_F = CFG.get("founder", {})
FOUNDER = _F.get("nama", FOUNDER)
FOUNDER_ALAMAT = _F.get("alamat", FOUNDER_ALAMAT)
WHATSAPP = _F.get("whatsapp", WHATSAPP)
WHATSAPP_TAMPIL = _F.get("whatsapp_tampil", WHATSAPP_TAMPIL)
EMAIL = _F.get("email", EMAIL)
INSTAGRAM = _F.get("instagram", INSTAGRAM)
INSTAGRAM_TAMPIL = _F.get("instagram_tampil", INSTAGRAM_TAMPIL)
FITUR_AKTIF = CFG.get("fitur", FITUR_AKTIF)
_BSI = CFG.get("bsi", {})
BSI_BANK = _BSI.get("bank", "Bank Syariah Indonesia (BSI)")
BSI_NOMOR = _BSI.get("nomor", "7141424313")
BSI_NAMA = _BSI.get("atas_nama", "Muhammad Nasrullah")
BSI_PESAN = _BSI.get("pesan", "")
_TAUTAN = CFG.get("tautan", {})
_TEKS = CFG.get("teks", {})


def siapkan_db():
    with db() as kon:
        kon.executescript(DDL_PG if PAKAI_PG else DDL_SQLITE)
    # migrasi ringan untuk basis data lama
    try:
        with db() as kon:
            kon.execute("ALTER TABLE pengguna ADD COLUMN nama TEXT")
    except Exception:
        pass


siapkan_db()


def _hash(sandi, garam):
    return hashlib.pbkdf2_hmac("sha256", sandi.encode("utf-8"), bytes.fromhex(garam),
                               200_000).hex()


def _kirim_brevo(email):
    """Kirim notifikasi pendaftar lewat Brevo (butuh BREVO_API_KEY)."""
    kunci = os.environ.get("BREVO_API_KEY", "").strip()
    if not kunci:
        return False
    pengirim = os.environ.get("BREVO_SENDER", "nas.lima5@gmail.com").strip()
    isi = json.dumps({
        "sender": {"name": "AL ARAF AI", "email": pengirim},
        "to": [{"email": "nas.lima5@gmail.com"}],
        "subject": "Pendaftar baru AL ARAF AI",
        "htmlContent": (f"<p><b>{email}</b> mendaftar pada "
                        f"{datetime.now():%d-%m-%Y %H:%M}.</p>"),
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email", data=isi,
        headers={"api-key": kunci, "Content-Type": "application/json",
                 "Accept": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()
    return True


def _kabari(email):
    """Kirim notifikasi pendaftar baru ke email pemilik."""
    def kerja():
        try:
            if _kirim_brevo(email):
                return
        except Exception:
            pass
        try:
            isi = json.dumps({
                "email": email,
                "_subject": "Pendaftar baru AL ARAF AI",
                "pesan": f"{email} mendaftar pada {datetime.now():%d-%m-%Y %H:%M}",
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://formsubmit.co/ajax/nas.lima5@gmail.com", data=isi,
                headers={"Content-Type": "application/json", "Accept": "application/json"})
            urllib.request.urlopen(req, timeout=15).read()
        except Exception:
            pass
    threading.Thread(target=kerja, daemon=True).start()


def _ip(request: Request):
    maju = request.headers.get("x-forwarded-for", "")
    if maju:
        return maju.split(",")[0].strip()
    return request.client.host if request.client else "0.0.0.0"


def _hari():
    return date.today().isoformat()


def pemakaian(ip):
    with db() as kon:
        r = kon.execute("SELECT jumlah FROM pemakaian WHERE ip=? AND hari=?", (ip, _hari())).fetchone()
    return r["jumlah"] if r else 0


def kembalikan_pemakaian(kunci):
    """Kembalikan satu jatah bila permintaan gagal, supaya pengguna tidak dirugikan."""
    with db() as kon:
        kon.execute("UPDATE pemakaian SET jumlah = CASE WHEN jumlah > 0 THEN jumlah - 1 ELSE 0 END "
                    "WHERE ip = ? AND hari = ?", (kunci, _hari()))


def _kunci_pemakaian(request, user):
    return "u:" + str(user["id"]) if user else _kunci_tamu(request)


def _pesan_galat(e):
    t = str(e).lower()
    if "quota" in t or "resource_exhausted" in t or "429" in t or "rate limit" in t:
        return "Kuota layanan AI sedang habis. Coba lagi besok atau hubungi admin."
    if "timeout" in t or "timed out" in t:
        return "Layanan AI lambat merespons. Silakan coba lagi."
    if "401" in t or "403" in t or "api key" in t:
        return "Kunci layanan AI bermasalah. Admin sudah diberi tahu."
    return "Maaf, layanan AI sedang gangguan. Coba lagi beberapa saat."


def _jawab_galat(e):
    raise HTTPException(status_code=503, detail={"pesan": _pesan_galat(e), "kode": "ai"})


def tambah_pemakaian(ip):
    # PostgreSQL butuh nama tabel pada ekspresi (kalau tidak: "column reference ambiguous")
    tambahan = "pemakaian.jumlah + 1" if PAKAI_PG else "jumlah + 1"
    sql = ("INSERT INTO pemakaian(ip, hari, jumlah) VALUES(?, ?, 1) "
           "ON CONFLICT(ip, hari) DO UPDATE SET jumlah = " + tambahan)
    with db() as kon:
        kon.execute(sql, (ip, _hari()))


def pengguna_dari(request: Request):
    token = request.cookies.get("sesi")
    if not token:
        return None
    with db() as kon:
        r = kon.execute("""SELECT p.* FROM sesi s JOIN pengguna p ON p.id = s.pengguna_id
                           WHERE s.token=? AND s.kadaluarsa > ?""",
                        (token, datetime.utcnow().isoformat())).fetchone()
    return dict(r) if r else None


BLOCKED_NAMES = [
    "H. Muhammad Nasrullah", "Haji Muhammad Nasrullah", "Muhammad Nasrullah",
    "Pak Haji", "Bapak H.", "H. Muhammad", "Nasrullah",
]


def bersihkan_nama(teks):
    if not teks:
        return teks
    hasil = str(teks)
    for nama in sorted(BLOCKED_NAMES, key=len, reverse=True):
        hasil = re.sub(r"\s*" + re.escape(nama) + r"[^\w\s]*", "", hasil, flags=re.I)
    hasil = re.sub(r"\s{2,}", " ", hasil)
    hasil = re.sub(r"\s+([,.!?;:])", r"\1", hasil)
    return hasil.strip()


CORE_VERSION = "1.0.0"


KATA_QURAN = re.compile(r"\b(ayat|qur.?an|alqur.?an|surah|surat)\b", re.I)
ANGKA_KATA = {"satu": 1, "dua": 2, "tiga": 3, "empat": 4, "lima": 5, "enam": 6,
              "tujuh": 7, "delapan": 8, "sembilan": 9, "sepuluh": 10, "sebelas": 11,
              "dua belas": 12, "lima belas": 15, "dua puluh": 20}
SINONIM_QURAN = {
    "cinta": ["cinta", "kasih", "sayang", "mawaddah"],
    "sabar": ["sabar", "sabar"],
    "syukur": ["syukur", "bersyukur"],
    "rezeki": ["rezeki", "rizki"],
    "orang tua": ["orang tua", "ibu", "bapak"],
    "sedekah": ["sedekah", "infak", "nafkah"],
}


def _jumlah_diminta(teks):
    m = re.search(r"\b(\d{1,2})\b", teks)
    if m:
        return max(1, min(30, int(m.group(1))))
    for kata, n in ANGKA_KATA.items():
        if kata in teks.lower():
            return n
    return 5


def _sumber_kitab(teks):
    try:
        return turats_db.build_context(teks, batas=3)
    except Exception:
        return ""


def _sumber_quran(teks, kecuali=None):
    kecuali = kecuali or set()
    if quran is None:
        return ""
    if not KATA_QURAN.search(teks) and not any(k in teks.lower() for k in SINONIM_QURAN):
        return ""
    batas = _jumlah_diminta(teks)
    kunci = [w for w in re.findall(r"[a-zA-Z']{4,}", teks.lower())
             if w not in ("ayat", "tentang", "sebutkan", "carikan", "jelaskan", "dalam",
                          "yang", "untuk", "adalah", "berapa", "berikan", "cari", "apa",
                          "tambah", "lagi", "lanjut", "berikutnya", "nomor")]
    hasil = []
    terpakai = set()
    for k in kunci:
        for sin in SINONIM_QURAN.get(k, [k]):
            for a in quran.cari(sin, batas):
                kode = (a["surah"], a["nomor"])
                if kode in terpakai or f"{a['surah']}:{a['nomor']}" in kecuali:
                    continue
                terpakai.add(kode)
                hasil.append(a)
                if len(hasil) >= batas:
                    break
            if len(hasil) >= batas:
                break
        if len(hasil) >= batas:
            break
    if not hasil:
        return "[SUMBER] tidak ditemukan untuk kata kunci: " + ", ".join(kunci or ["-"])
    baris = []
    for a in hasil:
        baris.append(f"[SUMBER: QS {quran.nama_surah(a['surah'])} {a['surah']}:{a['nomor']}]\n"
                     f"TEKS ARAB ASLI: {a['arab']}\n"
                     f"TERJEMAHAN MENTAH (jika ada): {a['terjemah']}")
    return "\n\n".join(baris)


REFUSAL = re.compile(r"(tidak dapat|tidak bisa|tidak memiliki akses|silakan (cari|rujuk)|"
                      r"tidak mampu|maaf, saya tidak|belum bisa membantu|di luar kemampuan)", re.I)


STOP_TOPIK = {"ayat", "tentang", "sebutkan", "carikan", "jelaskan", "dalam", "yang",
              "untuk", "adalah", "berapa", "berikan", "cari", "apa", "tambah", "lagi"}


def _topik_aktif(riwayat):
    for m in reversed(riwayat or []):
        if m.get("role") != "user":
            continue
        teks = str(m.get("content", ""))
        mm = re.search(r"tentang\s+([a-zA-Z]+)", teks)
        if mm:
            return mm.group(1)
        kata = [w for w in re.findall(r"[a-zA-Z]{4,}", teks) if w.lower() not in STOP_TOPIK]
        if kata:
            return kata[0]
    return ""


def _ref_dari_riwayat(riwayat):
    kode = set()
    for m in (riwayat or []):
        for s, a in re.findall(r"\b(\d{1,3}):(\d{1,3})\b", str(m.get("content", ""))):
            kode.add(f"{s}:{a}")
    return kode


def _jawab_dari_sumber(sumber):
    isi = sumber.replace("[SUMBER]", "").strip()
    return ("Berikut yang ditemukan di database:\n" + isi +
            "\n\nSemua teks di atas disalin dari database Al-Qur'an, bukan dari ingatan model.")


def getCore():
    """Satu sumber: prompt, persona, nama terlarang, kuota, fitur, batas model."""
    return {
        "versi": CORE_VERSION,
        "prompt": _sistem_dinamis(None, GRATIS_PER_HARI, LIMIT_GAMBAR),
        "blocked_names": list(BLOCKED_NAMES),
        "kuota": {"tamu": GRATIS_PER_HARI, "bonus": BONUS_DAFTAR,
                  "total_daftar": BATAS_TERDAFTAR, "gambar": LIMIT_GAMBAR,
                  "kebijakan": _KUOTA.get("kebijakan", "")},
        "fitur": list(FITUR_AKTIF),
        "syarat_ketentuan": _TEKS.get("syarat", []),
        "pesan_offline": _TEKS.get("pesan_offline", ""),
        "versi_teks": _TEKS.get("versi", "1.0"),
        "batas": {
            "online": {"timeout": 20, "max_token": 8192, "temperature": 0.2},
            "lokal": {"timeout": 60, "num_ctx": 8192, "num_predict": 4096, "temperature": 0.2},
        },
    }


def _catat_tanya(user, mode, teks):
    try:
        with db() as kon:
            kon.execute("INSERT INTO percakapan(pengguna_id, mode, pertanyaan, dibuat) "
                        "VALUES(?,?,?,?)",
                        ((user["id"] if user else None), mode, str(teks)[:2000],
                         datetime.utcnow().isoformat()))
    except Exception:
        pass


def _sistem_dinamis(user, sisa, sisa_gambar_):
    status = "terdaftar" if user else "tamu"
    nama = (user.get("nama") if user else "") or "pengguna"
    fitur = "; ".join(FITUR_AKTIF)
    kebijakan = _KUOTA.get("kebijakan", "")
    bagian = [
        "Kamu adalah AL ARAF AI, asisten cerdas keislaman dan produktivitas yang aktif, ramah, tanggap, dan informatif.",
        "Jangan pernah menjawab sekadar 'tidak punya konteks' bila pertanyaannya tentang aplikasi ini; gunakan data berikut.",
        "Profil pendiri dan kontak resmi tersedia di menu Tentang Kami; jangan menyebut nama pribadi.",
        "FITUR AKTIF: " + fitur + ".",
        "REKENING DUKUNGAN: " + BSI_BANK + ", nomor " + BSI_NOMOR + ". Sebutkan hanya bila ditanya cara mendukung.",
        "STATUS AKUN: " + status + " (" + nama + "). Sisa kuota: " + str(sisa) + ". Batas maksimal: " + str(batas_untuk(user)) + ".",
        "Sisa gambar hari ini: " + str(sisa_gambar_) + " dari " + str(LIMIT_GAMBAR) + ".",
        "KEBIJAKAN KUOTA: " + kebijakan,
        "Jawab dengan bahasa Indonesia yang luwes, hangat, dan mudah dipahami; hindari terjemahan kaku.",
        "Teks Arab (ayat, hadis, ibarat kitab) wajib berharakat lengkap.",
        "Bila diminta terjemah per kata, tulis [kata Arab] : [arti] sebelum terjemahan utuh.",
        "Jangan mengarang nama kitab, nomor hadis, atau halaman; sebut hanya yang ada di [SUMBER]/[KITAB].",
        "Jangan menyebut nama pengguna. Sapa netral dan tidak perlu menyapa di setiap jawaban.",
        "GAYA BAHASA: Bahasa Indonesia yang mengalir, natural, sopan, dan bersih. Dilarang memakai tanda bintang, tanda pagar, garis bawah, atau simbol markdown mentah. Dilarang memakai titik berderet berlebihan.",
        "Jangan mengarang ayat, hadis, atau kutipan kitab; bila tidak yakin, katakan perlu diperiksa ke sumber asli.",
    ]
    inti = PROMPT_INTI or "Kamu adalah AL ARAF AI, asisten cerdas keislaman dan produktivitas."
    return inti + "\n\n" + "\n\n".join(bagian)


def _balas(hasil, sumber, mode, sisa):
    if sumber and (len(hasil or "") < 400 or REFUSAL.search(hasil or "")):
        hasil = _jawab_dari_sumber(sumber)
    saran = []
    if sumber:
        saran = ["Tambah 5 ayat lagi", "Jelaskan nomor 2", "Cari topik lain"]
    return {"hasil": hasil, "sumber": mode, "sisa": sisa, "saran": saran}


def batas_untuk(user):
    return BATAS_TERDAFTAR if user else GRATIS_PER_HARI


def pakai_gambar(request, user):
    kunci = _kunci_pemakaian(request, user) + ":g"
    sisa = LIMIT_GAMBAR - pemakaian(kunci)
    if sisa <= 0:
        raise HTTPException(status_code=403, detail={
            "perlu_daftar": False,
            "pesan": f"Batas membuat gambar {LIMIT_GAMBAR} kali per hari sudah habis. "
                     "Coba lagi besok."})
    tambah_pemakaian(kunci)
    return sisa - 1


def sisa_gambar(request, user):
    return max(0, LIMIT_GAMBAR - pemakaian(_kunci_pemakaian(request, user) + ":g"))


def _kunci_tamu(request):
    tamu = getattr(request.state, "tamu", "") or ""
    if tamu:
        return "t:" + tamu
    return _ip(request)


def sisa_untuk(request: Request, user):
    if user:
        return BATAS_TERDAFTAR - pemakaian("u:" + str(user["id"]))
    return GRATIS_PER_HARI - pemakaian(_kunci_tamu(request))


def pakai(request: Request, user):
    kunci = "u:" + str(user["id"]) if user else _kunci_tamu(request)
    sisa = batas_untuk(user) - pemakaian(kunci)
    if sisa <= 0:
        raise HTTPException(status_code=403, detail={
            "perlu_daftar": not user,
            "pesan": ("Batas harian Anda sudah habis. Coba lagi besok."
                      if user else
                      f"Jatah gratis {GRATIS_PER_HARI} kali hari ini sudah habis. "
                      "Daftar dengan email untuk melanjutkan."),
        })
    tambah_pemakaian(kunci)
    return sisa - 1


# ==============================================================================
# Aplikasi
# ==============================================================================
try:
    import versi as _versi
    VERSI_APLIKASI = _versi.VERSI
except Exception:       # pragma: no cover - versi.py tidak ikut di image lama
    VERSI_APLIKASI = "4.4.0"

app = FastAPI(title="AL ARAF AI", version=VERSI_APLIKASI)


# Fase 13: font tertanam (OFL) untuk halaman web.
@app.get("/font/{nama}")
def font_web(nama: str):
    from fastapi.responses import FileResponse

    aman = os.path.basename(nama)
    if not aman.lower().endswith((".ttf", ".otf")):
        raise HTTPException(404)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "font", aman)
    if not os.path.exists(path):
        raise HTTPException(404)
    return FileResponse(path, media_type="font/ttf")


@app.middleware("http")
async def _cookie_tamu(request: Request, call_next):
    """Cookie tamu: kuota gratis mengikuti perangkat, bukan hanya IP.
    Bila pengguna menolak cookie, kuota dihitung dari alamat IP."""
    tolak = request.cookies.get("alaraf_tolak") == "1"
    tamu = request.cookies.get("alaraf_tamu")
    baru = False
    if tolak:
        request.state.tamu = ""
    else:
        if not tamu:
            tamu = secrets.token_hex(8)
            baru = True
        request.state.tamu = tamu
    resp = await call_next(request)
    if baru and not tolak:
        resp.set_cookie("alaraf_tamu", tamu, max_age=365 * 86400,
                        httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return resp


@app.exception_handler(Exception)
async def _galat_umum(request: Request, exc: Exception):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=503, content={"detail": {
        "pesan": "Maaf, terjadi gangguan di server. Coba lagi beberapa saat.",
        "kode": "server"}})


class Permintaan(BaseModel):
    teks: str
    mode: str = "auto"
    riwayat: list = []


class Akun(BaseModel):
    email: str
    sandi: str
    nama: str = ""
    sandi2: str = ""


def sah_email(email):
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$", email or ""))


def _set_sesi(response: Response, request: Request, user_id: int):
    token = secrets.token_urlsafe(32)
    kadaluarsa = (datetime.utcnow() + timedelta(days=UMUR_SESI)).isoformat()
    with db() as kon:
        kon.execute("INSERT INTO sesi(token, pengguna_id, kadaluarsa) VALUES(?,?,?)",
                    (token, user_id, kadaluarsa))
    response.set_cookie("sesi", token, max_age=UMUR_SESI * 86400, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https")


@app.post("/api/daftar")
def daftar(akun: Akun, request: Request, response: Response):
    nama = (akun.nama or "").strip()
    email = (akun.email or "").strip().lower()
    if len(nama) < 3:
        raise HTTPException(400, "Nama lengkap minimal 3 huruf.")
    if not sah_email(email):
        raise HTTPException(400, "Email tidak valid.")
    if len(akun.sandi or "") < 6:
        raise HTTPException(400, "Sandi minimal 6 karakter.")
    if akun.sandi2 and akun.sandi != akun.sandi2:
        raise HTTPException(400, "Sandi dan ulangi sandi tidak sama.")
    garam = secrets.token_hex(16)
    try:
        with db() as kon:
            kon.execute("INSERT INTO pengguna(nama, email, garam, sandi, dibuat) VALUES(?,?,?,?,?)",
                        (nama, email, garam, _hash(akun.sandi, garam),
                         datetime.utcnow().isoformat()))
            uid = kon.execute("SELECT id FROM pengguna WHERE email=?", (email,)).fetchone()["id"]
    except Exception as e:
        teks = str(e).lower()
        if "unique" in teks or "duplicate" in teks:
            raise HTTPException(409, "Email sudah terdaftar. Silakan masuk.")
        raise
    _set_sesi(response, request, uid)
    _kabari(email)
    return {"ok": True, "email": email, "nama": nama,
            "batas": BATAS_TERDAFTAR, "bonus": BONUS_DAFTAR}


@app.post("/api/masuk")
def masuk(akun: Akun, request: Request, response: Response):
    email = (akun.email or "").strip().lower()
    with db() as kon:
        r = kon.execute("SELECT * FROM pengguna WHERE email=?", (email,)).fetchone()
    if not r or _hash(akun.sandi or "", r["garam"]) != r["sandi"]:
        raise HTTPException(401, "Email atau sandi salah.")
    with db() as kon:
        kon.execute("UPDATE pengguna SET terakhir=? WHERE id=?",
                    (datetime.utcnow().isoformat(), r["id"]))
    _set_sesi(response, request, r["id"])
    return {"ok": True, "email": email, "nama": r["nama"] or email,
            "batas": BATAS_TERDAFTAR, "bonus": BONUS_DAFTAR}


@app.post("/api/keluar")
def keluar(request: Request, response: Response):
    token = request.cookies.get("sesi")
    if token:
        with db() as kon:
            kon.execute("DELETE FROM sesi WHERE token=?", (token,))
    response.delete_cookie("sesi")
    return {"ok": True}


@app.get("/api/saya")
def saya(request: Request):
    user = pengguna_dari(request)
    return {
        "masuk": bool(user),
        "email": user["email"] if user else None,
        "nama": user["nama"] if user else None,
        "sisa": max(0, sisa_untuk(request, user)),
        "sisa_gambar": sisa_gambar(request, user),
        "gratis": GRATIS_PER_HARI,
        "bonus": BONUS_DAFTAR,
        "batas": batas_untuk(user),
    }


@app.get("/api/status")
def status(request: Request):
    user = pengguna_dari(request)
    return {
        "online": online.siap(),
        "model_online": online.MODEL_CADANGAN[0],
        "lokal": MODEL_LOKAL,
        "kitab": len(upgrade.muat_kitab().get("kitab", [])),
        "masuk": bool(user),
        "sisa": max(0, sisa_untuk(request, user)),
        "sisa_gambar": sisa_gambar(request, user),
        "gambar": bool(COMFY) or GAMBAR_ONLINE,
    }


# --------------------------------------------------------------- sinkronisasi
# Kontrak dengan sinkron.py (desktop):
#   POST /api/sinkron/kirim   {"entri":[{id,jenis,muatan,dibuat}]} -> {"diterima":[id]}
#   GET  /api/sinkron/tarik?sejak=ISO                            -> {"entri":[...]}
# Kunci dibaca dari variabel lingkungan AIARAF_SINKRON. Bila kosong, endpoint
# menjawab 503: sinkronisasi tidak boleh aktif tanpa rahasia.
KUNCI_SINKRON = os.environ.get("AIARAF_SINKRON", "").strip()


def _cek_kunci_sinkron(request: Request) -> str:
    if not KUNCI_SINKRON:
        raise HTTPException(503, {"pesan": "Sinkronisasi belum diaktifkan di server.",
                                  "kode": "sinkron"})
    kepala = request.headers.get("authorization", "")
    kunci = kepala[7:].strip() if kepala.lower().startswith("bearer ") else ""
    if not kunci or not secrets.compare_digest(kunci, KUNCI_SINKRON):
        raise HTTPException(401, {"pesan": "Kunci sinkron salah.", "kode": "sinkron"})
    return kunci


@app.post("/api/sinkron/kirim")
def sinkron_kirim(p: dict, request: Request):
    kunci = _cek_kunci_sinkron(request)
    entri = p.get("entri") or []
    if not isinstance(entri, list):
        raise HTTPException(400, {"pesan": "entri harus berupa daftar.", "kode": "sinkron"})
    diterima = []
    with db() as kon:
        for e in entri[:500]:
            if not isinstance(e, dict):
                continue
            eid = str(e.get("id", "")).strip()[:200]
            muatan = e.get("muatan")
            if not eid or muatan is None:
                continue
            dibuat = str(e.get("dibuat") or datetime.utcnow().isoformat(timespec="seconds"))
            kon.execute(
                "INSERT INTO sinkron (kunci, entri_id, jenis, muatan, dibuat) "
                "VALUES (?,?,?,?,?) ON CONFLICT (kunci, entri_id) DO UPDATE SET "
                "jenis=excluded.jenis, muatan=excluded.muatan, dibuat=excluded.dibuat "
                "WHERE excluded.dibuat >= sinkron.dibuat",
                (kunci, eid, str(e.get("jenis", ""))[:80],
                 json.dumps(muatan, ensure_ascii=False), dibuat))
            diterima.append(eid)
    return {"diterima": diterima, "jumlah": len(diterima)}


@app.get("/api/sinkron/tarik")
def sinkron_tarik(request: Request, sejak: str = "1970-01-01T00:00:00Z"):
    kunci = _cek_kunci_sinkron(request)
    hasil = []
    with db() as kon:
        for b in kon.execute(
                "SELECT entri_id, jenis, muatan, dibuat FROM sinkron "
                "WHERE kunci=? AND dibuat > ? ORDER BY dibuat LIMIT 1000",
                (kunci, sejak)):
            try:
                muatan = json.loads(b["muatan"])
            except (TypeError, ValueError):
                muatan = b["muatan"]
            hasil.append({"id": b["entri_id"], "jenis": b["jenis"],
                          "muatan": muatan, "dibuat": b["dibuat"]})
    return {"entri": hasil, "jumlah": len(hasil)}


def lokal_chat(teks: str, sistem: str, riwayat=None) -> str:
    pesan = [{"role": "system", "content": sistem}]
    for m in (riwayat or [])[-4:]:
        peran = "assistant" if m.get("role") != "user" else "user"
        isi = str(m.get("content", ""))[:2000]
        if isi:
            pesan.append({"role": peran, "content": isi})
    pesan.append({"role": "user", "content": teks})
    payload = {
        "model": MODEL_LOKAL,
        "messages": pesan,
        "stream": False, "keep_alive": "30m",
        "options": {"temperature": 0.2, "top_p": 0.85, "repeat_penalty": 1.3,
                    "repeat_last_n": 128, "num_ctx": 2048, "num_predict": 600,
                    "num_thread": max(2, (os.cpu_count() or 4) // 2)},
    }
    headers = {"Content-Type": "application/json"}
    if OLLAMA_KEY:
        headers["X-Kunci"] = OLLAMA_KEY
    req = urllib.request.Request(OLLAMA + "/api/chat",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers=headers)
    with urllib.request.urlopen(req, timeout=45) as r:
        hasil = json.loads(r.read().decode("utf-8"))["message"]["content"].strip()
    ulang = re.search(r"(.{40,}?)\1{2,}", hasil, re.S)
    if ulang:
        hasil = hasil[:ulang.start()].strip()
    return hasil


@app.post("/api/chat")
def chat(p: Permintaan, request: Request):
    user = pengguna_dari(request)
    sisa = pakai(request, user)
    kunci = _kunci_pemakaian(request, user)
    teks = (p.teks or "").strip()
    if not teks:
        kembalikan_pemakaian(kunci)
        return {"hasil": "", "sumber": "-", "sisa": sisa}
    _catat_tanya(user, "chat", teks)
    sistem = _sistem_dinamis(user, sisa, sisa_gambar(request, user))
    lanjutan = bool(re.search(r"\b(tambah|lagi|lanjut|berikutnya|selanjutnya)\b", teks, re.I))
    kecuali = _ref_dari_riwayat(p.riwayat) if lanjutan else set()
    teks_cari = ((_topik_aktif(p.riwayat) + " ") if lanjutan else "") + teks
    sumber = _sumber_quran(teks_cari, kecuali)
    kitab = _sumber_kitab(teks)
    if kitab:
        sistem += ("\n\n" + kitab + "\n\nGunakan [KITAB] bila relevan; sebutkan nama kitab dan halaman.")
    if sumber:
        sistem += ("\n\n" + sumber +
                   "\n\nGunakan [SUMBER] di atas: tampilkan Arab, terjemah, dan rujukan "
                   "bernomor sesuai jumlah yang diminta. Jangan menolak.")
    riwayat = []
    for m in (p.riwayat or [])[-10:]:
        isi = str(m.get("content", ""))[:2000]
        if isi:
            riwayat.append({"role": "user" if m.get("role") == "user" else "assistant",
                            "content": bersihkan_nama(isi)})
    galat = None
    if p.mode in ("auto", "online") and online.siap():
        try:
            hasil = bersihkan_nama(online.tanya(sistem, teks, riwayat=riwayat))
            return _balas(hasil, sumber, "online", sisa)
        except Exception as e:
            galat = e
    try:
        hasil = bersihkan_nama(lokal_chat(teks, sistem, riwayat))
        return _balas(hasil, sumber, "lokal", sisa)
    except Exception as e:
        if sumber:
            return {"hasil": _jawab_dari_sumber(sumber), "sumber": "database",
                    "sisa": sisa, "saran": ["Tambah 5 ayat lagi", "Jelaskan nomor 2", "Cari topik lain"]}
        kembalikan_pemakaian(kunci)
        _jawab_galat(galat or e)


@app.post("/api/terjemah")
def terjemah_api(p: Permintaan, request: Request):
    user = pengguna_dari(request)
    sisa = pakai(request, user)
    kunci = _kunci_pemakaian(request, user)
    teks = (p.teks or "").strip()
    if not teks:
        kembalikan_pemakaian(kunci)
        return {"hasil": "", "sumber": "-", "peringatan": [], "sisa": sisa}
    arab = terjemah.skor_arab(teks) >= 0.05
    galat = None
    if p.mode in ("auto", "online") and online.siap():
        try:
            hasil = online.terjemah(teks, arah="ar-id" if arab else "id-ar")
            return {"hasil": hasil, "sumber": "online", "sisa": sisa,
                    "peringatan": terjemah.periksa_terjemahan(teks, hasil)["peringatan"]}
        except Exception as e:
            galat = e
    try:
        hasil, laporan = terjemah.terjemah_teks(teks, model=terjemah.pilih_model())
        return {"hasil": hasil, "sumber": "lokal", "sisa": sisa,
                "peringatan": laporan.get("peringatan", [])}
    except Exception as e:
        kembalikan_pemakaian(kunci)
        _jawab_galat(galat or e)


@app.get("/api/kitab")
def kitab(request: Request, q: str = "", n: int = 8):
    user = pengguna_dari(request)
    sisa = pakai(request, user)
    if not (q or "").strip():
        return {"hasil": [], "sisa": sisa}
    data = []
    for bid, judul, pengarang, wafat, kat in upgrade.cari_kitab("cari kitab " + q, min(n, 20)):
        data.append({"id": bid, "judul": judul, "pengarang": pengarang, "wafat": wafat,
                     "kategori": kat, "halaman": upgrade.jumlah_halaman_kitab(bid)})
    return {"hasil": data, "sisa": sisa}


# ==============================================================================
# Halaman web
# ==============================================================================
HALAMAN = r"""<!doctype html>
<html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Alaraf AI</title>
<link rel="manifest" href="/manifest.webmanifest">
<meta name="theme-color" content="#08131c">
<link rel="apple-touch-icon" href="/ikon-192.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<style>
:root{
  --bg:#08131c;--bg2:#0d2431;--card:#0f1f2a;--line:rgba(126,197,220,.16);--line2:rgba(126,197,220,.28);
  --teks:#e9f2f7;--muted:#93aebb;--emas:#e6c88a;--emas2:#c9a45c;--mint:#4fd1a5;--sky:#38bdf8;
  --ui:15px;                /* teks kerangka: tetap, tidak ikut pengaturan ukuran percakapan */
  --ukuran-latin:1.75rem;   /* Fase 13: ukuran isi percakapan latin */
  --ukuran-arab:1.75rem;    /* Fase 13: ukuran isi percakapan arab */
  --zoom:1;                 /* 0.75 - 4.00, hanya isi percakapan */
  --font-latin:"Noto Sans","Segoe UI",system-ui,sans-serif;
  --font-arab:"Scheherazade New","Noto Naskh Arabic",Amiri,serif;
}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{color:var(--teks);font-family:var(--font-latin);font-size:var(--ui);line-height:1.5;
  background:radial-gradient(900px 520px at 15% -10%,rgba(56,189,248,.14),transparent 60%),
  radial-gradient(800px 480px at 85% -6%,rgba(79,209,165,.12),transparent 62%),
  linear-gradient(180deg,var(--bg),var(--bg2) 60%,#071118);background-attachment:fixed;
  overflow:hidden;-webkit-text-size-adjust:100%}
button{font-family:inherit;color:inherit}
.app{position:relative;display:flex;flex-direction:column;height:100vh;height:100dvh;max-width:768px;
  margin:0 auto;background:rgba(7,17,24,.55);border-left:1px solid rgba(255,255,255,.04);
  border-right:1px solid rgba(255,255,255,.04);overflow:hidden}
header{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 12px;
  border-bottom:1px solid var(--line);background:rgba(8,19,28,.72);backdrop-filter:blur(10px);flex:0 0 auto}
.merek{display:flex;align-items:center;gap:8px;min-width:0;flex:1 1 auto;overflow:hidden}
.merek img{width:32px;height:32px;border-radius:9px;flex:0 0 auto}
.merek>div{min-width:0}
.merek b{display:block;font-size:0.9375rem;line-height:1.2;letter-spacing:1.1px;color:#f2dcae;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.merek small{display:block;font-size:0.7188rem;line-height:1.3;color:var(--muted);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.aksi-kanan{display:flex;align-items:center;gap:6px;position:relative;flex:0 0 auto}
.globe{width:44px;height:44px;min-width:44px;border-radius:50%;border:1px solid var(--line2);background:rgba(56,189,248,.08);
  color:#dff3ff;font-size:1rem;cursor:pointer;display:flex;align-items:center;justify-content:center;padding:0}
.sisa{font-size:0.6875rem;font-weight:600;padding:3px 8px;border-radius:999px;color:#bff0dd;
  background:rgba(79,209,165,.12);border:1px solid rgba(79,209,165,.35);white-space:nowrap}
.sisa.habis{color:#ffd7d9;background:rgba(224,108,117,.16);border-color:rgba(224,108,117,.45)}
.sisa:empty{display:none}
.masuk{padding:7px 12px;border-radius:10px;border:1px solid rgba(79,209,165,.45);
  background:linear-gradient(180deg,rgba(79,209,165,.22),rgba(79,209,165,.08));color:#eafff5;
  font-size:0.8125rem;font-weight:600;cursor:pointer;white-space:nowrap}
.bahasa{position:absolute;right:0;top:42px;min-width:160px;padding:6px;border-radius:12px;display:none;
  background:rgba(17,34,37,.92);backdrop-filter:blur(12px);border:1px solid rgba(255,255,255,.14);
  box-shadow:0 14px 30px rgba(0,0,0,.45);z-index:70}
.bahasa.aktif{display:block}
.bahasa button{display:block;width:100%;text-align:left;padding:9px 10px;border:0;border-radius:8px;
  background:none;color:#e9f2f7;font-size:0.8438rem;cursor:pointer}
.bahasa button:hover{background:rgba(56,189,248,.12)}
.mahfuzat{margin:6px 10px 0;padding:6px 10px;border-left:2px solid var(--emas);border-radius:0 10px 10px 0;
  background:linear-gradient(90deg,rgba(230,200,138,.10),rgba(15,31,42,.55) 45%,transparent);
  font-size:0.7812rem;line-height:1.45;color:#cfe0e9;flex:0 0 auto}
.mahfuzat b{color:#f2dcae;font-weight:600}
main{flex:1 1 auto;min-height:0;display:flex;flex-direction:column}
.pesan{flex:1 1 auto;min-height:0;overflow-y:auto;padding:10px 10px 4px;display:flex;flex-direction:column;
  gap:8px;scroll-behavior:smooth;overscroll-behavior:contain}
.kosong{margin:auto;text-align:center;padding:6px 4px;display:flex;flex-direction:column;gap:6px;
  align-items:center;flex:0 0 auto;max-width:100%}
.kosong .judul{font-size:clamp(1.1875rem,5.2vw,1.5625rem);line-height:1.2;font-weight:700;
  background:linear-gradient(90deg,#e6c88a,#fff4d6,#c9a45c);-webkit-background-clip:text;
  background-clip:text;color:transparent}
.kosong .sub{font-size:0.8125rem;color:var(--muted);max-width:270px;line-height:1.5}
.chip-baris{display:flex;gap:6px;flex-wrap:wrap;justify-content:center;margin-top:2px;max-width:100%}
.chip{padding:6px 11px;border-radius:999px;border:1px solid var(--line2);background:rgba(56,189,248,.07);
  color:#d7ecf7;font-size:0.7812rem;line-height:1.3;cursor:pointer;max-width:100%;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.chip:active{background:rgba(56,189,248,.18)}
.bubble{max-width:88%;padding:9px 12px;border-radius:14px;line-height:1.55;white-space:pre-wrap;
  word-wrap:break-word;overflow-wrap:anywhere;font-size:var(--ui)}
.bubble.user{align-self:flex-end;background:linear-gradient(180deg,#1b7a55,#12513a);color:#eafff2;
  border-bottom-right-radius:5px}
.bubble.ai{align-self:flex-start;background:linear-gradient(180deg,#0f202b,#0c1922);border:1px solid var(--line);
  border-bottom-left-radius:5px}
.bubble img{max-width:100%;border-radius:12px;display:block}
.proses{margin-top:6px;font-size:0.7188rem;color:var(--muted)}
.proses summary{cursor:pointer;color:#8fd6ae;list-style:none}
.proses summary::-webkit-details-marker{display:none}
.proses summary::before{content:"\25B8 "}
.proses[open] summary::before{content:"\25BE "}
.kartu{padding:9px 11px;border:1px solid var(--line);border-radius:12px;margin-top:8px;
  background:rgba(15,31,42,.7);font-size:0.8125rem;line-height:1.5}
.kartu small{color:var(--muted);font-size:0.7188rem}
.mode-label{flex:0 0 auto;padding:0 12px 2px;font-size:0.7188rem;color:var(--muted);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer;user-select:none}
.mode-label::after{content:" \25BE";opacity:.7}
.komposer{position:relative;z-index:44;flex:0 0 auto;display:flex;align-items:flex-end;gap:5px;
  padding:6px 8px;border-top:1px solid var(--line);background:rgba(8,19,28,.85);backdrop-filter:blur(10px)}
.ikon{width:40px;height:40px;min-width:40px;border-radius:11px;border:1px solid var(--line2);
  background:#122b3a;color:#dff3ff;font-size:1.0625rem;cursor:pointer;display:flex;align-items:center;
  justify-content:center;padding:0;line-height:1}
.ikon:active{background:#1b4a50}
.komposer textarea{flex:1 1 0;min-width:0;min-height:40px;max-height:118px;padding:9px 11px;
  border-radius:12px;border:1px solid var(--line2);background:rgba(6,16,23,.9);color:var(--teks);
  font-family:var(--font-latin);font-size:1rem;line-height:1.35;resize:none;outline:none;overflow-y:auto}
.komposer textarea:focus{border-color:rgba(79,209,165,.55);box-shadow:0 0 0 2px rgba(79,209,165,.15)}
.kirim{width:42px;height:42px;min-width:42px;border-radius:12px;border:0;font-size:1.125rem;font-weight:700;
  cursor:pointer;color:#06130c;background:linear-gradient(180deg,#7fe6bf,#3cbb8c);padding:0;
  display:flex;align-items:center;justify-content:center}
.kirim:active{filter:brightness(.92)}
.baca{margin-top:6px;padding:3px 9px;border-radius:8px;border:1px solid rgba(79,209,165,.35);
  background:rgba(79,209,165,.10);color:#bff0dd;font:inherit;font-size:0.7188rem;cursor:pointer}
.baca.aktif{background:rgba(224,108,117,.18);border-color:#e06c75;color:#ffd7d9}
.footer{flex:0 0 auto;text-align:center;font-size:0.7188rem;line-height:1.6;color:#7f9aa8;
  padding:2px 8px calc(4px + env(safe-area-inset-bottom,0px))}
.footer a{color:#8fd6ae;text-decoration:none;white-space:nowrap}
@media (max-width:360px){.footer{font-size:0.6562rem}.footer .pemisah{margin:0 3px}}
.footer .pemisah{margin:0 5px;color:#3d5a68}
.menu-mode{position:absolute;left:6px;bottom:calc(100% + 26px);width:min(220px,calc(100vw - 24px));
  max-height:60vh;overflow-y:auto;padding:6px;border-radius:14px;display:none;
  background:#112225;border:1px solid rgba(255,255,255,.12);
  box-shadow:0 18px 40px rgba(0,0,0,.5);z-index:46}
.menu-mode.aktif{display:block}
.menu-mode button{display:flex;align-items:center;gap:9px;width:100%;min-height:42px;padding:9px 10px;
  border:0;border-radius:10px;background:none;color:#e9f2f7;font-size:0.875rem;cursor:pointer;text-align:left}
.menu-mode button:hover{background:rgba(255,255,255,.07)}
.menu-mode button span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.riwayat{position:fixed;right:0;top:0;height:100vh;height:100dvh;width:320px;max-width:88vw;z-index:60;
  padding:14px;background:linear-gradient(180deg,#0f202b,#0b1822);border-left:1px solid var(--line2);
  transform:translateX(105%);transition:transform .25s ease;box-shadow:-20px 0 50px rgba(0,0,0,.5);
  overflow-y:auto}
.riwayat.aktif{transform:translateX(0)}
.riwayat-kepala{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.riwayat-kepala b{color:#f2dcae;font-size:1rem}
.riwayat-kepala button{background:none;border:0;color:var(--muted);font-size:1.25rem;cursor:pointer;padding:4px 8px}
.sesi-baru{width:100%;min-height:42px;padding:9px;border-radius:10px;border:1px solid var(--line2);
  background:rgba(79,209,165,.12);color:#d8fff0;font-weight:600;font-size:0.875rem;cursor:pointer;margin-bottom:10px}
.sesi-item{padding:8px 10px;border-radius:10px;border:1px solid var(--line);margin-bottom:6px;
  cursor:pointer;font-size:0.8438rem;background:rgba(56,189,248,.04)}
.sesi-item b{display:block;color:#eef6f1;font-weight:600;margin-bottom:2px;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.sesi-item small{color:var(--muted);font-size:0.7188rem}
.riwayat-catatan{margin-top:10px;font-size:0.7188rem;color:var(--muted);line-height:1.5}
.latar-riwayat{position:fixed;inset:0;background:rgba(3,10,15,.55);backdrop-filter:blur(2px);z-index:55;display:none}
.latar-riwayat.aktif{display:block}
.latar{position:fixed;inset:0;background:rgba(4,12,18,.78);backdrop-filter:blur(4px);display:none;
  align-items:center;justify-content:center;padding:16px;z-index:80;overflow-y:auto}
.latar.aktif{display:flex}
.kotak{width:100%;max-width:390px;padding:18px;border-radius:16px;
  background:linear-gradient(180deg,#102431,#0b1822);border:1px solid var(--line2);
  box-shadow:0 30px 60px rgba(0,0,0,.45)}
.kotak h2{margin:0 0 6px;font-size:1.0625rem;color:#f4e3b8}
.kotak p{margin:0 0 12px;font-size:0.8125rem;color:var(--muted);line-height:1.5}
.kotak input{width:100%;padding:10px 11px;margin-bottom:8px;border-radius:10px;border:1px solid var(--line2);
  background:rgba(6,16,23,.9);color:var(--teks);font-size:0.9375rem;font-family:var(--font-latin)}
.kotak .baris{display:flex;gap:8px;margin-top:4px}
.kotak .baris button{flex:1;min-height:42px;padding:10px;border-radius:10px;border:0;font-weight:700;
  font-size:0.875rem;cursor:pointer;background:linear-gradient(180deg,#f0d69a,#c9a45c);color:#1a1206}
.kotak .baris button.alt{background:rgba(79,209,165,.18);color:#d8fff0;border:1px solid rgba(79,209,165,.4)}
.tutup{background:none;border:0;color:var(--sky);font-size:0.8125rem;cursor:pointer;margin-top:10px;padding:6px 0}
.galat{color:#ff9b8a;font-size:0.7812rem;min-height:16px;margin-top:6px}
.tentang{padding:12px;overflow-y:auto;flex:1;display:none}
.tentang.aktif{display:block}
.profil{display:flex;gap:12px;flex-wrap:wrap;background:linear-gradient(180deg,var(--card),#0c1922);
  border:1px solid var(--line);border-radius:16px;padding:14px}
.profil img{width:92px;height:92px;border-radius:14px;object-fit:cover;border:1px solid rgba(230,200,138,.6)}
.profil .bio{flex:1;min-width:180px}
.profil h2{margin:0 0 6px;font-size:1rem;color:#f6e7c2}
.profil p{margin:4px 0;font-size:0.8125rem;line-height:1.55;color:#dbe9f0}
.kontak{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.kontak a{display:inline-flex;align-items:center;gap:6px;padding:6px 10px;border-radius:9px;
  text-decoration:none;font-size:0.7812rem;color:#eaf7ff;border:1px solid var(--line2);background:rgba(56,189,248,.08)}
.kontak a.wa{background:rgba(37,211,102,.16);border-color:rgba(37,211,102,.4)}
.kontak a.ig{background:linear-gradient(135deg,rgba(138,58,185,.4),rgba(233,89,80,.3),rgba(252,204,99,.3))}
.kartu-dukung{margin-top:12px;padding:14px;border:1px solid var(--line);border-radius:14px;
  background:linear-gradient(180deg,var(--card),#0c1922)}
.kartu-dukung h3{margin:0 0 6px;font-size:0.9375rem;color:#f2dcae}
.kartu-dukung p{margin:0 0 8px;font-size:0.8125rem;color:#cfe0e9;line-height:1.5}
.harga{font-size:1.1875rem;font-weight:800;color:var(--mint)}
.harga small{font-size:0.7188rem;color:var(--muted);font-weight:400}
.catatan{margin-top:10px;font-size:0.7188rem;color:var(--muted);line-height:1.5}
.baris-zoom{display:flex;align-items:center;gap:8px;margin:2px 0 12px}
.baris-zoom button{min-width:40px;min-height:36px;padding:0 9px;border-radius:9px;border:1px solid var(--line2);
  background:#122b3a;color:var(--teks);font-family:var(--font-latin);font-size:0.7812rem;font-weight:700;
  cursor:pointer;white-space:nowrap}
.baris-zoom button:hover{background:#1b4a50}
.baris-zoom #label-zoom{min-width:3.4em;text-align:center;color:var(--mint);font-size:0.7812rem;
  font-family:var(--font-latin)}
.baris-zoom .kanan{margin-left:auto;display:flex;gap:6px}
@font-face{font-family:'Scheherazade New';src:url('/font/ScheherazadeNew-Regular.ttf') format('truetype');font-display:swap}
@font-face{font-family:'Noto Naskh Arabic';src:url('/font/NotoNaskhArabic-Regular.ttf') format('truetype');font-display:swap}
@font-face{font-family:'Amiri';src:url('/font/Amiri-Regular.ttf') format('truetype');font-display:swap}
@font-face{font-family:'Noto Sans';src:url('/font/NotoSans-Regular.ttf') format('truetype');font-display:swap}
@font-face{font-family:'Noto Serif';src:url('/font/NotoSerif-Regular.ttf') format('truetype');font-display:swap}
@font-face{font-family:'Atkinson Hyperlegible';src:url('/font/AtkinsonHyperlegible-Regular.ttf') format('truetype');font-display:swap}
#pesan .bubble{font-size:calc(var(--ukuran-latin)*var(--zoom))}
.arab{font-family:var(--font-arab);font-size:calc(var(--ukuran-arab)*var(--zoom));line-height:2.1;
  direction:rtl;unicode-bidi:isolate;display:inline}
.bubble .arab{font-weight:400}
/* Baris/paragraf yang seluruhnya Arab: blok kanan-ke-kanan, rata kanan. */
.arab-blok{display:block;direction:rtl;unicode-bidi:isolate;text-align:right;
  font-family:var(--font-arab);font-size:calc(var(--ukuran-arab)*var(--zoom));line-height:2.1}
.latar-teks{position:fixed;inset:0;background:rgba(0,0,0,.55);display:none;z-index:60}
.latar-teks.aktif{display:block}
.panel-teks{position:fixed;left:50%;top:50%;transform:translate(-50%,-50%);z-index:61;display:none;
  width:min(520px,94vw);max-height:92vh;overflow:auto;background:#0b1a24;border:1px solid var(--line2);
  border-radius:16px;padding:16px;font-family:var(--font-latin);color:var(--teks)}
.panel-teks.aktif{display:block}
.panel-teks h3{margin:0 0 4px;font-size:0.9375rem;color:var(--emas)}
.panel-teks p{margin:0 0 10px;font-size:0.75rem;color:var(--muted);line-height:1.5}
.panel-teks label{display:block;margin:10px 0 2px;font-size:0.7812rem;color:#cfe0e9}
.panel-teks select{width:100%;min-height:44px;border-radius:10px;border:1px solid var(--line2);
  background:#122b3a;color:var(--teks);padding:8px;font-family:var(--font-latin);font-size:0.8125rem}
.panel-teks input[type=range]{width:100%;min-height:44px;accent-color:#4fd1a5}
.panel-teks .nilai{float:right;color:var(--mint);font-weight:700}
.panel-teks .pratinjau{display:flex;gap:10px;margin-top:12px}
.panel-teks .pratinjau>div{flex:1;min-width:0;background:#102634;border-radius:10px;padding:8px;overflow:hidden}
.panel-teks .pratinjau .arab{display:block;text-align:right}
.panel-teks .pratinjau #pratinjau-latin{font-family:var(--font-latin);
  font-size:calc(var(--ukuran-latin)*var(--zoom));line-height:1.6}
.panel-teks .tombol{display:flex;justify-content:space-between;gap:10px;margin-top:14px;
  position:sticky;bottom:-16px;z-index:2;background:#0b1a24;padding:8px 0 6px;
  border-top:1px solid var(--line2)}
.panel-teks button{min-height:44px;min-width:44px;padding:0 14px;border-radius:10px;border:1px solid var(--line2);
  background:#122b3a;color:var(--teks);font-family:var(--font-latin);font-size:0.8125rem;font-weight:700;cursor:pointer}
.panel-teks button.merah{background:#c0504d;border-color:#c0504d;color:#fff}
@media (max-width:520px){
  .mahfuzat{margin:4px 8px 0;font-size:0.75rem}
  .komposer{gap:4px;padding:5px 6px}
  .ikon{width:38px;height:38px;min-width:38px;font-size:1rem}
  .kirim{width:40px;height:40px;min-width:40px}
  .baris-zoom{gap:6px}
  .bubble{max-width:92%}
}
@media (max-width:340px){
  #akun{display:none}
  .merek b{font-size:0.875rem}
  .ikon{width:34px;height:34px;min-width:34px}
  .kirim{width:36px;height:36px;min-width:36px}
}
@media (max-height:560px){
  .mahfuzat{display:none}
  .footer{display:none}
  .kosong{padding:2px 4px;gap:4px}
  .kosong .judul{font-size:1.125rem}
}
@media (max-width:420px){.panel-teks .pratinjau{flex-direction:column}}
@media (prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important}}
</style></head><body>
<div class="app">
  <header>
    <div class="merek">
      <img src="/ikon-192.png" width="32" height="32" alt="Alaraf" onerror="this.style.display='none'">
      <div><b>ALARAF AI</b><small id="status">memeriksa…</small></div>
    </div>
    <div class="aksi-kanan">
      <button class="globe" onclick="tukarBahasa()" aria-label="Bahasa">🌐</button>
      <div class="bahasa" id="bahasa">
        <button onclick="pilihBahasa('id')">🇮🇩 Indonesia</button>
        <button onclick="pilihBahasa('ar')">🇸🇦 العربية</button>
        <button onclick="pilihBahasa('en')">🇬🇧 English</button>
      </div>
      <button class="globe" id="btn-panel-teks" type="button" onclick="bukaPanelTeks()" title="Tampilan teks" aria-label="Pengaturan tampilan teks">⚙</button>
      <span class="sisa" id="akun" title="Sisa permintaan hari ini"></span>
      <button class="masuk" id="tombol-akun" onclick="bukaAkun()">Masuk</button>
    </div>
  </header>

  <div class="mahfuzat" id="mahfuzat">Memuat kutipan…</div>

  <div class="latar-teks" id="latar-teks" onclick="tutupPanelTeks()"></div>
  <div class="panel-teks" id="panel-teks" role="dialog" aria-modal="true" aria-label="Tampilan teks">
    <h3>Tampilan teks</h3>
    <p>Ukuran Arab dan Latin dihitung dari dua variabel (rem). Zoom hanya mengubah isi percakapan.</p>
    <div class="baris-zoom">
      <button id="btn-zoom-min" type="button" aria-label="Perkecil teks" title="Perkecil (Ctrl + -)">A−</button>
      <b id="label-zoom" aria-live="polite">100%</b>
      <button id="btn-zoom-plus" type="button" aria-label="Perbesar teks" title="Perbesar (Ctrl + +)">A+</button>
      <div class="kanan">
        <button id="btn-zoom-reset" type="button" title="Zoom 100% (Ctrl + 0)">Reset</button>
      </div>
    </div>
    <label for="ft-arab">Font Arab <span class="nilai">Arab</span></label>
    <select id="ft-arab">
      <option>Scheherazade New</option><option>Noto Naskh Arabic</option><option>Amiri</option>
    </select>
    <label for="ft-latin">Font Latin</label>
    <select id="ft-latin">
      <option>Noto Sans</option><option>Noto Serif</option><option>Atkinson Hyperlegible</option>
    </select>
    <label for="uk-arab">Ukuran Arab <span class="nilai" id="nilai-arab"></span></label>
    <input type="range" id="uk-arab" min="8" max="72" step="0.5">
    <label for="uk-latin">Ukuran Latin <span class="nilai" id="nilai-latin"></span></label>
    <input type="range" id="uk-latin" min="8" max="72" step="0.5">
    <label for="uk-zoom">Zoom percakapan <span class="nilai" id="nilai-zoom"></span></label>
    <input type="range" id="uk-zoom" min="75" max="400" step="25">
    <div class="pratinjau">
      <div class="arab" id="pratinjau-arab">بِسْمِ اللّٰهِ الرَّحْمٰنِ الرَّحِيْمِ — العلمُ نورٌ</div>
      <div id="pratinjau-latin">Ilmu adalah cahaya — terjemahan dan penjelasan.</div>
    </div>
    <div class="tombol">
      <button type="button" class="merah" onclick="resetTampilan()">Reset ke bawaan</button>
      <button type="button" id="btn-tutup-panel" onclick="tutupPanelTeks()">Tutup</button>
    </div>
  </div>


  <main>
    <div class="pesan" id="pesan">
      <div class="kosong" id="kosong">
        <div class="judul" id="tanya">Tanya apa saja…</div>
        <div class="sub" id="sub">Kitab, terjemahan, gambar, atau bantuan menulis</div>
        <div class="chip-baris">
          <button class="chip" onclick="saran(this)">Apa itu fikih?</button>
          <button class="chip" onclick="saran(this)">Terjemahkan العلم نور</button>
          <button class="chip" onclick="saran(this)">Cari kitab Riyadhus Shalihin</button>
        </div>
      </div>
    </div>
    <div class="tentang" id="tentang">
      <div class="profil">
        <img src="/foto.png" alt="Foto" onerror="this.style.display='none'">
        <div class="bio">
          <h2>H. Muhammad Nasrullah, Lc., Dipl.</h2>
          <p>Alumni Pesantren Daar El Istiqomah dan International University of Africa (IUA) Sudan.</p>
          <p>Pengajar di Pesantren Nurul Abror.</p>
          <p><i>"Ilmu yang bermanfaat adalah ilmu yang dibagikan. Semoga Alaraf AI menjadi jalan kecil untuk berbagi manfaat."</i></p>
          <div class="kontak">
            <a class="wa" href="https://wa.me/62819619191" target="_blank">WhatsApp 0819 6191 91</a>
            <a class="ig" href="https://www.instagram.com/nas.maruf/" target="_blank">@nas.maruf</a>
            <a href="mailto:nas.lima5@gmail.com">Email</a>
          </div>
        </div>
      </div>
      <div class="kartu-dukung">
        <h3>Dukung Alaraf AI</h3>
        <p>Gratis 5 permintaan/hari; setelah daftar email mendapat 13/hari (bonus peluncuran).</p>
        <div class="harga">Rp19.000 <small>/ bulan</small></div>
        <p>Langganan 100 permintaan/hari — dibuka setelah peluncuran.</p>
        <div class="harga">Rp5.000 <small>/ 50 permintaan</small></div>
        <p>Dukungan sementara: transfer BSI a.n. Muhammad Nasrullah.</p>
      </div>
      <div class="kartu-dukung">
        <h3>Versi Offline</h3>
        <p>Windows: satu installer berisi AI offline (Ollama + model) dan seluruh basis data, tanpa kadaluarsa, siap dipakai tanpa internet.</p>
        <p><a href="https://github.com/naslima5-lab/alaraf-ai/releases/latest/download/AI-Al-Araf-Setup-Windows.exe" style="color:#8fd6ae">Unduh installer Windows terbaru</a></p>
      </div>
    </div>
  </main>

  <div class="mode-label" id="mode-label" role="button" tabindex="0" aria-label="Pilih mode"
       onclick="tukarMenu()" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();tukarMenu();}">Mode: Obrolan</div>

  <div class="komposer" id="komposer">
  <div class="menu-mode" id="menu-mode">
    <button onclick="pilihMode('chat')">💬 <span>Obrolan</span></button>
    <button onclick="pilihMode('terjemah')">🌐 <span>Terjemah</span></button>
    <button onclick="pilihMode('gambar')">🎨 <span>Gambar</span></button>
    <button onclick="pilihMode('kitab')">📖 <span>Cari Kitab</span></button>
    <button onclick="pilihMode('tentang')">ℹ️ <span>Tentang</span></button>
    <button onclick="tukarBacaOtomatis()">🔊 <span id="label-baca">Baca otomatis: mati</span></button>
  </div>
    <button class="ikon" onclick="tukarRiwayat()" title="Riwayat">⟲</button>
    <button class="ikon mic" id="tombol-mic" onclick="tukarDengar()" title="Bicara (mikrofon)" aria-label="Bicara dengan mikrofon">🎤</button>
    <textarea id="q" rows="1" spellcheck="false" autocapitalize="sentences" placeholder="Tanya apa saja…"></textarea>
    <button class="kirim" id="tombol-kirim" onclick="kirim()" title="Kirim">➤</button>
  </div>

  <div class="footer">
    <a href="https://github.com/naslima5-lab/alaraf-ai/releases/latest/download/AI-Al-Araf-Setup-Windows.exe">Unduh Versi Laptop</a>
    <span class="pemisah">•</span>
    <a href="https://github.com/naslima5-lab/alaraf-ai/releases/latest">Paket Offline &amp; Aplikasi HP</a>
    <span class="pemisah">•</span>
    <a href="https://wa.me/62819619191">Hubungi Kami</a>
  </div>

</div>

<div class="latar-riwayat" id="latar-riwayat" onclick="tutupRiwayat()"></div>
<div class="riwayat" id="riwayat">
  <div class="riwayat-kepala"><b>Obrolan</b><button onclick="tutupRiwayat()">✕</button></div>
  <button class="sesi-baru" onclick="sesiBaru()">＋ Obrolan baru</button>
  <div id="daftar-sesi"></div>
  <div class="riwayat-catatan">Maksimal 5 obrolan. Yang paling lama terhapus otomatis.</div>
</div>

<div class="latar" id="latar">
  <div class="kotak">
    <h2>Masuk / Daftar</h2>
    <p id="ket-akun">Daftar dengan email untuk mendapat bonus masa peluncuran: +8 permintaan per hari (total 13).</p>
    <input id="email" type="email" placeholder="email@contoh.com">
    <input id="sandi" type="password" placeholder="sandi (min. 6 karakter)">
    <div class="baris">
      <button onclick="daftar()">Daftar</button>
      <button class="alt" onclick="masuk()">Masuk</button>
    </div>
    <div class="galat" id="galat"></div>
    <button class="tutup" onclick="tutupAkun()">nanti saja</button>
  </div>
</div>

<script>
const TEKS={
 id:{tanya:"Tanya apa saja…",sub:"Kitab, terjemahan, gambar, atau bantuan menulis",mode:"Mode",kirim:"Kirim",masuk:"Masuk",placeholder:"Tanya apa saja…"},
 ar:{tanya:"اسأل أي شيء…",sub:"كتب، ترجمة، صور، أو مساعدة في الكتابة",mode:"الوضع",kirim:"إرسال",masuk:"دخول",placeholder:"اسأل أي شيء…"},
 en:{tanya:"Ask anything…",sub:"Books, translation, images, or writing help",mode:"Mode",kirim:"Send",masuk:"Sign in",placeholder:"Ask anything…"}
};
let bahasa='id', mode='chat', sisa=0, gambarAktif=null;
const NAMA_MODE={chat:"Obrolan",terjemah:"Terjemah",gambar:"Gambar",kitab:"Cari Kitab",tentang:"Tentang"};
const KOTAK=document.getElementById('pesan');
const KOSONG_HTML=KOTAK.innerHTML;
const KUNCI_SESI='alaraf_sesi_v2';
let semuaSesi=[], sesiAktif=null;

function tukarBahasa(){document.getElementById('bahasa').classList.toggle('aktif');}
function pilihBahasa(k){
  bahasa=k; document.getElementById('bahasa').classList.remove('aktif');
  const t=TEKS[k]||TEKS.id;
  document.documentElement.lang=k; document.documentElement.dir=(k==='ar'?'rtl':'ltr');
  document.getElementById('tanya').textContent=t.tanya;
  document.getElementById('sub').textContent=t.sub;
  document.getElementById('q').placeholder=t.placeholder;
  document.getElementById('tombol-akun').textContent=t.masuk;
  document.getElementById('mode-label').textContent=t.mode+': '+NAMA_MODE[mode];
}
function tukarMenu(){document.getElementById('menu-mode').classList.toggle('aktif');}
function pilihMode(m){
  mode=m; document.getElementById('menu-mode').classList.remove('aktif');
  document.getElementById('tentang').classList.toggle('aktif', m==='tentang');
  KOTAK.style.display = (m==='tentang') ? 'none' : 'flex';
  document.getElementById('mode-label').textContent=(TEKS[bahasa].mode||'Mode')+': '+NAMA_MODE[m];
  document.getElementById('q').placeholder = m==='kitab' ? 'Judul kitab atau pengarang…' :
    m==='gambar' ? 'Gambarkan sesuatu…' : (TEKS[bahasa].placeholder||'Tanya apa saja…');
  const tk=document.getElementById('tombol-kirim');
  if(tk){ tk.style.display='flex'; tk.title=(m==='tentang')?'Kirim dan kembali ke obrolan':'Kirim'; }
}
function saran(b){document.getElementById('q').value=b.textContent; kirim();}

function gelembung(peran, teks){
  const kosong=document.getElementById('kosong'); if(kosong) kosong.remove();
  const d=document.createElement('div'); d.className='bubble '+peran;
  if(teks instanceof Node){ d.appendChild(teks); } else { d.textContent=teks; }
  arabkan(d);
  KOTAK.appendChild(d); KOTAK.scrollTop=KOTAK.scrollHeight;
  return d;
}
function catat(peran,teks){
  /* Jangan panggil sesiBaru() di sini: fungsi itu menulis ulang #pesan
     (KOTAK.innerHTML=KOSONG_HTML) sehingga gelembung pertanyaan yang baru
     ditambahkan pada pesan pertama ikut terhapus. */
  if(!sesiAktif){
    sesiAktif={id:Date.now(),judul:'Obrolan baru',waktu:new Date().toISOString(),pesan:[]};
    semuaSesi.unshift(sesiAktif); semuaSesi=semuaSesi.slice(0,5);
  }
  sesiAktif.pesan.push({peran:peran,teks:teks});
  if(sesiAktif.judul==='Obrolan baru' && peran==='user') sesiAktif.judul=String(teks).slice(0,32);
  sesiAktif.waktu=new Date().toISOString();
  if(sesiAktif.pesan.length>40) sesiAktif.pesan=sesiAktif.pesan.slice(-40);
  simpanSesi();
}
function muatSesi(){
  try{const d=JSON.parse(localStorage.getItem(KUNCI_SESI)||'[]'); semuaSesi=Array.isArray(d)?d.slice(0,5):[];}
  catch(e){semuaSesi=[];}
  sesiAktif=semuaSesi[0]||null;
}
function simpanSesi(){semuaSesi=semuaSesi.slice(0,5); try{localStorage.setItem(KUNCI_SESI,JSON.stringify(semuaSesi));}catch(e){}}
function renderSesi(){
  const d=document.getElementById('daftar-sesi'); if(!d) return;
  d.innerHTML=semuaSesi.length?semuaSesi.map(s=>'<div class="sesi-item" onclick="bukaSesi('+s.id+')"><b>'+
    (s.judul||'Obrolan').replace(/</g,'&lt;')+'</b><small>'+new Date(s.waktu).toLocaleString('id-ID')+
    ' • '+s.pesan.length+' pesan</small></div>').join(''):'<div class="sesi-item">Belum ada obrolan.</div>';
}
function tukarRiwayat(){
  const r=document.getElementById('riwayat'), l=document.getElementById('latar-riwayat');
  renderSesi(); const buka=!r.classList.contains('aktif');
  r.classList.toggle('aktif',buka); l.classList.toggle('aktif',buka);
}
function tutupRiwayat(){
  document.getElementById('riwayat').classList.remove('aktif');
  document.getElementById('latar-riwayat').classList.remove('aktif');
}
function sesiBaru(){
  const s={id:Date.now(),judul:'Obrolan baru',waktu:new Date().toISOString(),pesan:[]};
  semuaSesi.unshift(s); semuaSesi=semuaSesi.slice(0,5); sesiAktif=s; simpanSesi();
  KOTAK.innerHTML=KOSONG_HTML; renderSesi(); tutupRiwayat();
}
function bukaSesi(id){
  const s=semuaSesi.find(x=>x.id===id); if(!s) return;
  sesiAktif=s; KOTAK.innerHTML=''; s.pesan.forEach(m=>{
    const d=document.createElement('div'); d.className='bubble '+m.peran; d.textContent=m.teks; arabkan(d); KOTAK.appendChild(d);
    if(m.peran==='ai'){const bersih=String(m.teks||'').split('Lihat proses')[0].trim(); if(bersih)pasangBaca(d,bersih);}
  });
  tutupRiwayat(); KOTAK.scrollTop=KOTAK.scrollHeight;
}
function bukaAkun(){document.getElementById('latar').classList.add('aktif');}
function tutupAkun(){document.getElementById('latar').classList.remove('aktif');}
function tampilSisa(n){
  sisa=n;
  const a=document.getElementById('akun');
  if(!a) return;
  a.textContent='sisa '+n;
  a.title='Sisa permintaan hari ini: '+n;
  a.classList.toggle('habis', Number(n)<=0);
}
async function panggil(url,opsi){
  const kendali=new AbortController(); const batas=setTimeout(()=>kendali.abort(),90000);
  try{
    const r=await fetch(url,Object.assign({},opsi,{signal:kendali.signal}));
    let d={}; try{d=await r.json();}catch(e){}
    return {ok:r.ok,data:d};
  }catch(e){
    const pesan=(e&&e.name==='AbortError')
      ? 'Server terlalu lama menjawab (90 detik). Coba lagi.'
      : 'Tidak dapat menghubungi server. Periksa koneksi internet Anda.';
    return {ok:false,data:{detail:{pesan:pesan,kode:'jaringan'}}};
  }finally{ clearTimeout(batas); }
}
function pesanGalat(d,fallback){
  const x=d&&d.detail; const p=(x&&(x.pesan||x))||fallback;
  return '⚠️ '+(typeof p==='string'?p:fallback);
}
/* ---------------- Fase 13B: suara (mikrofon + baca jawaban) ---------------- */
const KUNCI_BACA='alaraf_baca_otomatis';
let pengenal=null, sedangDengar=false, sedangBaca=null;
let bacaOtomatis=(()=>{try{return localStorage.getItem(KUNCI_BACA)==='1';}catch(e){return false;}})();
function dukunganMikrofon(){return !!(window.SpeechRecognition||window.webkitSpeechRecognition);}
function dukunganBaca(){return !!(window.speechSynthesis&&window.SpeechSynthesisUtterance);}
function catatSuara(teks){gelembung('ai',teks);catat('ai',teks);KOTAK.scrollTop=KOTAK.scrollHeight;}
function tukarDengar(){
  if(sedangDengar){hentikanDengar();return;}
  if(!dukunganMikrofon()){catatSuara('⚠️ Peramban ini tidak mendukung pengenalan suara. Pakai Chrome di Android atau desktop.');return;}
  mulaiDengar();
}
function mulaiDengar(){
  const P=window.SpeechRecognition||window.webkitSpeechRecognition;
  pengenal=new P(); pengenal.lang='id-ID'; pengenal.interimResults=true;
  pengenal.continuous=false; pengenal.maxAlternatives=1;
  const ta=document.getElementById('q'); const tombol=document.getElementById('tombol-mic');
  pengenal.onstart=()=>{sedangDengar=true;if(tombol){tombol.classList.add('aktif');tombol.title='Berhenti mendengar';}};
  pengenal.onresult=(e)=>{let t='';for(let i=e.resultIndex;i<e.results.length;i++){t+=e.results[i][0].transcript;}
    ta.value=t;ta.style.height='auto';};
  pengenal.onerror=(e)=>{const peta={'not-allowed':'Izin mikrofon ditolak. Izinkan lewat ikon gembok di bilah alamat.',
    'no-speech':'Tidak ada suara terdeteksi. Coba lagi lebih dekat ke mikrofon.',
    'audio-capture':'Mikrofon tidak ditemukan.','network':'Jaringan gagal untuk pengenalan suara.'};
    catatSuara('⚠️ '+(peta[e.error]||('Galat mikrofon: '+e.error)));};
  pengenal.onend=()=>{sedangDengar=false;if(tombol){tombol.classList.remove('aktif');tombol.title='Bicara (mikrofon)';}
    const isi=(ta.value||'').trim(); if(isi){ta.focus();}};
  try{pengenal.start();}catch(e){catatSuara('⚠️ Mikrofon tidak bisa dimulai: '+e.message);}
}
function hentikanDengar(){try{if(pengenal)pengenal.stop();}catch(e){}}
function suaraUntuk(awalan){
  try{const vs=window.speechSynthesis.getVoices()||[];
    return vs.find(v=>String(v.lang||'').toLowerCase().startsWith(awalan))||null;}catch(e){return null;}
}
function penggalanBahasa(teks){
  const bersih=String(teks||'').replace(/\s+/g,' ').trim();
  if(!bersih)return [];
  return bersih.split(/(?<=[.!?؟۔])\s+/).map(s=>s.trim()).filter(Boolean).map(s=>{
    const arab=(s.match(/[\u0600-\u06FF]/g)||[]).length;
    const latin=(s.match(/[A-Za-z\u00C0-\u024F]/g)||[]).length;
    return {teks:s, arab:arab>0 && arab*3>latin};
  });
}
function bacaTeks(teks,tombol){
  if(!dukunganBaca()){catatSuara('⚠️ Peramban ini tidak mendukung pembacaan suara.');return;}
  const s=window.speechSynthesis;
  if(sedangBaca===tombol&&tombol){s.cancel();tombol.classList.remove('aktif');tombol.textContent='🔊 Baca';sedangBaca=null;return;}
  s.cancel();
  if(sedangBaca){sedangBaca.classList.remove('aktif');sedangBaca.textContent='🔊 Baca';sedangBaca=null;}
  const bagian=penggalanBahasa(teks);
  if(!bagian.length)return;
  bagian.forEach((b,i)=>{
    const u=new SpeechSynthesisUtterance(b.teks);
    const v=suaraUntuk(b.arab?'ar':'id');
    if(v){u.voice=v;u.lang=v.lang;}else{u.lang=b.arab?'ar-SA':'id-ID';}
    u.rate=b.arab?0.9:1;
    if(i===bagian.length-1){
      const selesai=()=>{if(tombol){tombol.classList.remove('aktif');tombol.textContent='🔊 Baca';}sedangBaca=null;};
      u.onend=selesai; u.onerror=selesai;
    }
    s.speak(u);
  });
  if(tombol){sedangBaca=tombol;tombol.classList.add('aktif');tombol.textContent='⏹ Stop';}
}
function pasangBaca(el,teks){
  if(!teks)return;
  const b=document.createElement('button'); b.type='button'; b.className='baca'; b.textContent='🔊 Baca';
  b.setAttribute('aria-label','Bacakan jawaban ini');
  b.onclick=()=>bacaTeks(teks,b);
  el.appendChild(b);
  if(bacaOtomatis)setTimeout(()=>bacaTeks(teks,b),200);
}
function tukarBacaOtomatis(){
  bacaOtomatis=!bacaOtomatis;
  try{localStorage.setItem(KUNCI_BACA,bacaOtomatis?'1':'0');}catch(e){}
  perbaruiLabelBaca();
}
function perbaruiLabelBaca(){
  const l=document.getElementById('label-baca');
  if(l)l.textContent='Baca otomatis: '+(bacaOtomatis?'hidup':'mati');
}
async function kirim(){
  const ta=document.getElementById('q'); const t=ta.value.trim(); if(!t) return;
  if(mode==='tentang'){ pilihMode('chat'); }
  const t0=performance.now();
  ta.value=''; ta.style.height='auto';
  gelembung('user',t); catat('user',t);
  const ai=gelembung('ai','…');
  const opsi={method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({teks:t})};
  let r;
  if(mode==='chat') r=await panggil('/api/chat',opsi);
  else if(mode==='terjemah') r=await panggil('/api/terjemah',opsi);
  else if(mode==='gambar') r=await panggil('/api/gambar',opsi);
  else r=await panggil('/api/kitab?q='+encodeURIComponent(t),{method:'GET'});
  if(!r.ok){
    if(r.data&&r.data.detail&&r.data.detail.perlu_daftar){ai.remove();bukaAkun();return;}
    if(!ta.value){ ta.value=t; ta.style.height='auto'; ta.style.height=Math.min(ta.scrollHeight,118)+'px'; }
    const kode=(r.data&&r.data.detail&&r.data.detail.kode)||'';
    ai.textContent=pesanGalat(r.data,'Maaf, terjadi gangguan. Coba lagi.')+
      (kode==='ai'?('\n\nPesan ini sampai ke server, tetapi layanan AI belum aktif, jadi belum ada jawaban. '
        +'Teks Anda sudah dikembalikan ke kotak tulis.'):'');
    arabkan(ai); KOTAK.scrollTop=KOTAK.scrollHeight; return;
  }
  const d=r.data;
  if(mode==='gambar'){
    if(d.galat){ai.textContent='⚠️ '+d.galat;arabkan(ai);return;}
    const img=document.createElement('img'); img.src=d.gambar; ai.textContent=''; ai.appendChild(img);
  } else if(mode==='kitab'){
    ai.textContent='';
    if(!d.hasil||!d.hasil.length){ai.textContent='Tidak ditemukan.';}
    else d.hasil.forEach(k=>{const el=document.createElement('div'); el.className='kartu';
      el.innerHTML='<b>'+k.judul+'</b><br><small>'+(k.pengarang||'')+(k.wafat?(' (w. '+k.wafat+' H)'):'')+
      ' • '+(k.kategori||'')+' • ID '+k.id+(k.halaman?(' • '+k.halaman+' halaman'):'')+'</small>';
      ai.appendChild(el);});
    if(d.hasil&&d.hasil.length)pasangBaca(ai,d.hasil.map(k=>k.judul).join('. '));
  } else {
    ai.textContent=d.hasil||'⚠️ Tidak ada jawaban.';
    arabkan(ai);
    pasangBaca(ai,d.hasil);
  }
  const detik=((performance.now()-t0)/1000).toFixed(1);
  const info=document.createElement('details'); info.className='proses';
  info.innerHTML='<summary>Lihat proses</summary><div>Sumber: '+(d.sumber||'-')+' • '+detik+' detik</div>';
  ai.appendChild(info);
  catat('ai', ai.textContent);
  if(d.sisa!==undefined) tampilSisa(d.sisa);
}
/* Fase 19: sisakan ruang saat papan tombol virtual muncul (iOS/Android). */
if(window.visualViewport){
  const vv=window.visualViewport;
  const atur=()=>{
    const kb=Math.max(0,Math.round(window.innerHeight-vv.height-vv.offsetTop));
    document.documentElement.style.setProperty('--kb',(kb>60?kb:0)+'px');
  };
  vv.addEventListener('resize',atur); vv.addEventListener('scroll',atur); atur();
}
async function daftar(){
  const email=document.getElementById('email').value, sandi=document.getElementById('sandi').value;
  const r=await panggil('/api/daftar',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email,sandi})});
  if(!r.ok){document.getElementById('galat').textContent=pesanGalat(r.data,'Gagal daftar');return;}
  tutupAkun(); muatSaya();
}
async function masuk(){
  const email=document.getElementById('email').value, sandi=document.getElementById('sandi').value;
  const r=await panggil('/api/masuk',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email,sandi})});
  if(!r.ok){document.getElementById('galat').textContent=pesanGalat(r.data,'Gagal masuk');return;}
  tutupAkun(); muatSaya();
}
async function keluar(){await fetch('/api/keluar',{method:'POST'}); muatSaya();}
async function muatSaya(){
  try{
    const d=await (await fetch('/api/saya')).json();
    const b=document.getElementById('tombol-akun');
    b.textContent=d.masuk?'Keluar':(TEKS[bahasa].masuk||'Masuk');
    b.onclick=d.masuk?keluar:bukaAkun;
    tampilSisa(d.sisa);
  }catch(e){}
}
fetch('/api/status',{cache:'no-store'}).then(r=>r.json()).then(d=>{
  const k=Number(d.kitab||0), s=document.getElementById('status');
  if(s){
    s.textContent = d.online
      ? ('AI siap'+(k>0?(' • '+k.toLocaleString('id-ID')+' kitab'):''))
      : ('AI belum siap'+(k>0?(' • '+k.toLocaleString('id-ID')+' kitab'):' • kitab belum termuat'));
    s.title = d.online ? 'Layanan AI siap dipakai'
      : 'Server aplikasi hidup. Kunci layanan AI belum diatur di server, jadi jawaban AI belum tersedia.';
  }
  /* Fase 19 susulan: mode Gambar butuh mesin gambar (ComfyUI lokal atau kuota
     model gambar Gemini). Bila server menyatakan tidak tersedia, tombolnya
     dibuang supaya tidak ada menu yang dijanjikan tetapi selalu gagal. */
  if(d.gambar===false){
    const gm=[...document.querySelectorAll('#menu-mode button')]
      .find(b=>/Gambar/.test(b.textContent));
    if(gm) gm.remove();
    if(mode==='gambar') pilihMode('chat');
  }
  tampilSisa(d.sisa);
}).catch(()=>{
  const s=document.getElementById('status');
  if(s){s.textContent='luring • server tidak terjangkau'; s.title='Permintaan /api/status gagal';}
});
fetch('/api/kutipan').then(r=>r.json()).then(d=>{
  const m=document.getElementById('mahfuzat');
  m.innerHTML='<b>Mahfuzat:</b> '+d.teks+(d.sumber?(' <span style="color:#8fa9b6;font-size:.82em">— '+d.sumber+'</span>'):'');
}).catch(()=>{
  const m=document.getElementById('mahfuzat');
  if(m) m.style.display='none';
});
/* Konstanta tampilan dan arabkan() diletakkan sebelum pemulihan percakapan:
   tanpa ini, memuat ulang halaman dengan riwayat tersimpan memicu
   "Cannot access 'RE_ARAB' before initialization" dan mematikan skrip. */
const KUNCI_TAMPILAN='alaraf_tampilan_v1';
const BAWAAN_TAMPILAN={arab:28,latin:28,zoom:1,font_arab:'Scheherazade New',font_latin:'Noto Sans'};
const TAMPILAN_MAKS={arab:72,latin:72,zoom:4}, TAMPILAN_MIN={arab:8,latin:8,zoom:.75};
const RE_ARAB=/[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF\u200c-\u200f]+/g;

function arabkan(el){
  if(!el||el.nodeType!==1) return el;
  const simpul=[]; const jalan=document.createTreeWalker(el,NodeFilter.SHOW_TEXT,null);
  while(jalan.nextNode()){
    const n=jalan.currentNode;
    if(!n.parentNode||n.parentNode.closest('.arab')) continue;
    RE_ARAB.lastIndex=0;
    if(RE_ARAB.test(n.nodeValue)) simpul.push(n);
  }
  for(const n of simpul){
    const val=n.nodeValue, frag=document.createDocumentFragment();
    let pos=0, m; RE_ARAB.lastIndex=0;
    while((m=RE_ARAB.exec(val))!==null){
      if(m.index>pos) frag.appendChild(document.createTextNode(val.slice(pos,m.index)));
      const s=document.createElement('span'); s.className='arab'; s.textContent=m[0]; frag.appendChild(s);
      pos=m.index+m[0].length;
    }
    if(pos<val.length) frag.appendChild(document.createTextNode(val.slice(pos)));
    n.parentNode.replaceChild(frag,n);
  }
  // Paragraf yang isinya hampir seluruhnya Arab dijadikan blok kanan-ke-kanan
  // supaya pemenggalan barisnya rata kanan (bukan rata kiri).
  const blok=[]; const jalan2=document.createTreeWalker(el,NodeFilter.SHOW_TEXT,null);
  while(jalan2.nextNode()){
    const n=jalan2.currentNode;
    if(!n.parentNode||n.parentNode.closest('.arab-blok')) continue;
    if(n.parentNode.closest('.arab')) continue;
    const v=String(n.nodeValue||''); const isi=v.replace(/\s/g,'');
    if(!isi) continue;
    const arab=(v.match(/[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]/g)||[]).length;
    if(arab/isi.length>0.6) blok.push(n);
  }
  for(const n of blok){
    const d=document.createElement('div'); d.className='arab-blok';
    d.setAttribute('dir','rtl'); d.setAttribute('lang','ar');
    d.textContent=n.nodeValue; n.parentNode.replaceChild(d,n);
  }
  return el;
}

try{
muatSesi();
if(sesiAktif&&sesiAktif.pesan.length){KOTAK.innerHTML='';sesiAktif.pesan.forEach(m=>{
  const d=document.createElement('div');d.className='bubble '+m.peran;d.textContent=m.teks;arabkan(d);KOTAK.appendChild(d);
  if(m.peran==='ai'){const bersih=String(m.teks||'').split('Lihat proses')[0].trim();if(bersih)pasangBaca(d,bersih);}});}
renderSesi();
perbaruiLabelBaca();
[...document.querySelectorAll('#pesan .bubble')].forEach(arabkan);
}catch(e){}
const ta=document.getElementById('q');
let _kirimTerakhir=0;
function kirimCepat(){
  const t=Date.now(); if(t-_kirimTerakhir<500) return; _kirimTerakhir=t; kirim();
}
ta.addEventListener('keydown',e=>{
  if(e.isComposing||e.keyCode===229) return;
  if(e.key==='Enter'&&!e.shiftKey){ e.preventDefault(); kirimCepat(); }
});
/* Papan tombol virtual Android/iOS kadang tidak mengirim keydown Enter; beforeinput lebih andal. */
ta.addEventListener('beforeinput',e=>{
  if(e.isComposing) return;
  if(e.inputType==='insertLineBreak'||e.inputType==='insertParagraph'){ e.preventDefault(); kirimCepat(); }
});
ta.addEventListener('input',()=>{ta.style.height='auto';ta.style.height=Math.min(ta.scrollHeight,118)+'px';});
document.addEventListener('click',e=>{
  if(!e.target.closest('.bahasa')&&!e.target.closest('.globe'))document.getElementById('bahasa').classList.remove('aktif');
});
if('serviceWorker' in navigator){
  navigator.serviceWorker.register('/sw.js').then(reg=>{
    reg.update().catch(()=>{});
    reg.addEventListener('updatefound',()=>{
      const sw=reg.installing; if(!sw) return;
      sw.addEventListener('statechange',()=>{
        if(sw.state==='installed'&&navigator.serviceWorker.controller) sw.postMessage('aktifkan');
      });
    });
  }).catch(()=>{});
}

// ===================== Fase 13: ukuran, font, zoom =====================

function bacaTampilan(){
  let t={};
  try{t=JSON.parse(localStorage.getItem(KUNCI_TAMPILAN)||'{}')||{};}catch(e){t={};}
  const p=Object.assign({},BAWAAN_TAMPILAN);
  for(const k of ['font_arab','font_latin']) if(typeof t[k]==='string'&&t[k].trim()) p[k]=t[k];
  for(const k of ['arab','latin']) if(t[k]!==undefined) p[k]=Math.min(TAMPILAN_MAKS[k],Math.max(TAMPILAN_MIN[k],Number(t[k])||BAWAAN_TAMPILAN[k]));
  if(t.zoom!==undefined) p.zoom=Math.min(4,Math.max(.75,Number(t.zoom)||1));
  return p;
}
function simpanTampilan(t){
  try{localStorage.setItem(KUNCI_TAMPILAN,JSON.stringify(t));}catch(e){}
}
let tampilanAktif=bacaTampilan();

function terapkanTampilan(){
  const t=tampilanAktif, akar=document.documentElement;
  akar.style.setProperty('--ukuran-arab',(t.arab/16)+'rem');
  akar.style.setProperty('--ukuran-latin',(t.latin/16)+'rem');
  akar.style.setProperty('--zoom',String(t.zoom));
  akar.style.setProperty('--font-arab','"'+t.font_arab+'","Noto Naskh Arabic",Amiri,serif');
  akar.style.setProperty('--font-latin','"'+t.font_latin+'","Segoe UI",system-ui,sans-serif');
  const l=document.getElementById('label-zoom'); if(l) l.textContent=Math.round(t.zoom*100)+'%';
  const isi=(id,v)=>{const e=document.getElementById(id); if(e) e.textContent=v;};
  isi('nilai-arab',t.arab.toFixed(1)+' px');
  isi('nilai-latin',t.latin.toFixed(1)+' px');
  isi('nilai-zoom',Math.round(t.zoom*100)+'%');
  const set=(id,v)=>{const e=document.getElementById(id); if(e&&e.value!==String(v)) e.value=v;};
  set('uk-arab',t.arab); set('uk-latin',t.latin); set('uk-zoom',Math.round(t.zoom*100));
  const sa=document.getElementById('ft-arab'); if(sa&&sa.value!==t.font_arab) sa.value=t.font_arab;
  const sl=document.getElementById('ft-latin'); if(sl&&sl.value!==t.font_latin) sl.value=t.font_latin;
  const pa=document.getElementById('pratinjau-arab');
  if(pa) pa.textContent='بِسْمِ اللّٰهِ الرَّحْمٰنِ الرَّحِيْمِ — العلمُ نورٌ';
}
function ubahTampilan(perubahan){
  tampilanAktif=Object.assign({},tampilanAktif,perubahan);
  tampilanAktif.arab=Math.min(72,Math.max(8,tampilanAktif.arab));
  tampilanAktif.latin=Math.min(72,Math.max(8,tampilanAktif.latin));
  tampilanAktif.zoom=Math.min(4,Math.max(.75,tampilanAktif.zoom));
  simpanTampilan(tampilanAktif); terapkanTampilan();
}
function geserZoom(langkah){ubahTampilan({zoom:Math.round((tampilanAktif.zoom+langkah)*100)/100});}
function resetTampilan(){tampilanAktif=Object.assign({},BAWAAN_TAMPILAN); simpanTampilan(tampilanAktif); terapkanTampilan();}
function bukaPanelTeks(){document.getElementById('latar-teks').classList.add('aktif');
  document.getElementById('panel-teks').classList.add('aktif'); terapkanTampilan();}
function tutupPanelTeks(){document.getElementById('latar-teks').classList.remove('aktif');
  document.getElementById('panel-teks').classList.remove('aktif');}

document.getElementById('btn-zoom-min').addEventListener('click',()=>geserZoom(-.25));
document.getElementById('btn-zoom-plus').addEventListener('click',()=>geserZoom(.25));
document.getElementById('btn-zoom-reset').addEventListener('click',()=>ubahTampilan({zoom:1}));
document.getElementById('btn-panel-teks').addEventListener('click',bukaPanelTeks);
document.getElementById('ft-arab').addEventListener('change',e=>ubahTampilan({font_arab:e.target.value}));
document.getElementById('ft-latin').addEventListener('change',e=>ubahTampilan({font_latin:e.target.value}));
document.getElementById('uk-arab').addEventListener('input',e=>ubahTampilan({arab:Number(e.target.value)}));
document.getElementById('uk-latin').addEventListener('input',e=>ubahTampilan({latin:Number(e.target.value)}));
document.getElementById('uk-zoom').addEventListener('input',e=>ubahTampilan({zoom:Number(e.target.value)/100}));

// Ctrl + roda mouse: hanya mengubah ukuran teks percakapan, tidak menggulir halaman.
document.getElementById('pesan').addEventListener('wheel',e=>{
  if(!e.ctrlKey) return;
  e.preventDefault();
  geserZoom(e.deltaY<0?.25:-.25);
},{passive:false});

// Ctrl + +, Ctrl + -, Ctrl + 0 (kunci utama maupun numpad)
window.addEventListener('keydown',e=>{
  if(!e.ctrlKey&&!e.metaKey) return;
  if(e.key==='+'||e.key==='='||e.code==='NumpadAdd'){e.preventDefault();geserZoom(.25);}
  else if(e.key==='-'||e.code==='NumpadSubtract'){e.preventDefault();geserZoom(-.25);}
  else if(e.key==='0'||e.code==='Numpad0'){e.preventDefault();ubahTampilan({zoom:1});}
});

// Cubit dua jari memakai Pointer Events (safari ikut). touch-action: pan-y ada di CSS.
(function(){
  const kotak=document.getElementById('pesan');
  const jari=new Map(); let jarakAwal=0, zoomAwal=1;
  const jarak=()=>{const a=[...jari.values()];return Math.hypot(a[0].x-a[1].x,a[0].y-a[1].y);};
  kotak.addEventListener('pointerdown',e=>{
    if(e.pointerType==='mouse') return;
    jari.set(e.pointerId,{x:e.clientX,y:e.clientY});
    if(jari.size===2){jarakAwal=jarak(); zoomAwal=tampilanAktif.zoom;}
  });
  kotak.addEventListener('pointermove',e=>{
    if(!jari.has(e.pointerId)) return;
    jari.set(e.pointerId,{x:e.clientX,y:e.clientY});
    if(jari.size===2&&jarakAwal>10){
      e.preventDefault();
      const rasio=jarak()/jarakAwal;
      ubahTampilan({zoom:Math.round(zoomAwal*rasio*100)/100});
    }
  },{passive:false});
  const lepas=e=>{jari.delete(e.pointerId); if(jari.size<2) jarakAwal=0;};
  kotak.addEventListener('pointerup',lepas);
  kotak.addEventListener('pointercancel',lepas);
})();

terapkanTampilan();

</script></body></html>


"""


@app.get("/manifest.webmanifest")
def manifest():
    return {
        "name": "AL ARAF AI", "short_name": "Alaraf",
        "description": "Asisten Islam: kitab, terjemah, tulis, suara.",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#07180f", "theme_color": "#0a2218",
        "lang": "id", "dir": "ltr",
        "icons": [
            {"src": "/ikon-192.png", "sizes": "192x192", "type": "image/png",
             "purpose": "any"},
            {"src": "/ikon-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "any"},
            {"src": "/ikon-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
            {"src": "/ikon-180.png", "sizes": "180x180", "type": "image/png",
             "purpose": "any"},
        ],
    }


@app.get("/sw.js")
def service_worker():
    from fastapi.responses import Response
    js = """
const CACHE='alaraf-v21';
const SHELL=['/','/ikon.png','/ikon-192.png','/ikon-512.png','/manifest.webmanifest'];
self.addEventListener('install', e=>{
  e.waitUntil(caches.open(CACHE).then(c=>Promise.allSettled(SHELL.map(u=>c.add(new Request(u,{cache:'reload'}))))).then(()=>self.skipWaiting()));
});
self.addEventListener('activate', e=>{
  e.waitUntil((async()=>{
    const k=await caches.keys();
    await Promise.all(k.filter(n=>n!==CACHE).map(n=>caches.delete(n)));
    await self.clients.claim();
  })());
});
self.addEventListener('message', e=>{ if(e.data==='aktifkan') self.skipWaiting(); });
async function jaringanDulu(req){
  const c=await caches.open(CACHE);
  try{
    const r=await Promise.race([
      fetch(req),
      new Promise((_,tolak)=>setTimeout(()=>tolak(new Error('timeout')),12000))
    ]);
    if(r && r.ok) c.put(req, r.clone()).catch(()=>{});
    return r;
  }catch(e){
    const simpan=await c.match(req,{ignoreSearch:false});
    if(simpan) return simpan;
    throw e;
  }
}
self.addEventListener('fetch', e=>{
  const req=e.request;
  if(req.method!=='GET') return;
  const u=new URL(req.url);
  if(u.origin!==self.location.origin) return;
  if(req.mode==='navigate'){ e.respondWith(jaringanDulu(req)); return; }
  if(u.pathname.startsWith('/api/')) return;
  e.respondWith(jaringanDulu(req));
});
"""
    return Response(js, media_type="application/javascript")


@app.get("/ikon-192.png")
def ikon192():
    from fastapi.responses import FileResponse
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ikon-192.png")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/png")
    raise HTTPException(404)


@app.get("/ikon-512.png")
def ikon512():
    from fastapi.responses import FileResponse
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ikon-512.png")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/png")
    raise HTTPException(404)


@app.get("/ikon-180.png")
def ikon180():
    from fastapi.responses import FileResponse
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ikon-180.png")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/png")
    raise HTTPException(404)


@app.get("/bsi.png")
def bsi():
    from fastapi.responses import FileResponse
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bsi.png")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/png")
    raise HTTPException(404)


@app.get("/pendaftar", response_class=HTMLResponse)
def pendaftar(k: str = ""):
    """Halaman pemilik: daftar pengguna terdaftar. Aktifkan dengan env AIARAF_ADMIN."""
    admin = os.environ.get("AIARAF_ADMIN", "").strip()
    if not admin or k != admin:
        raise HTTPException(404)
    with db() as kon:
        baris = kon.execute("SELECT email, dibuat FROM pengguna ORDER BY id DESC LIMIT 500").fetchall()
    isi = "".join(
        f"<tr><td>{i+1}</td><td>{r['email']}</td><td>{r['dibuat'][:16].replace('T',' ')}</td></tr>"
        for i, r in enumerate(baris))
    return f"""<!doctype html><html lang="id"><head><meta charset="utf-8">
<title>Pendaftar AL ARAF AI</title>
<style>body{{background:#0a141c;color:#e9f2f7;font-family:Segoe UI,sans-serif;padding:26px}}
table{{border-collapse:collapse;width:100%;max-width:760px}}
th,td{{border-bottom:1px solid #1e3a4a;padding:10px;text-align:left;font-size:14px}}
th{{color:#e6c88a;font-size:12px;letter-spacing:1px}}</style></head>
<body><h2>Pendaftar AL ARAF AI ({len(baris)})</h2>
<table><tr><th>#</th><th>Email</th><th>Waktu</th></tr>{isi or '<tr><td colspan=3>Belum ada</td></tr>'}</table>
</body></html>"""


@app.get("/api/uji-brevo")
def uji_brevo(k: str = ""):
    """Diagnostik: kirim satu email uji lewat Brevo dan laporkan hasilnya."""
    admin = os.environ.get("AIARAF_ADMIN", "").strip()
    if not admin or k != admin:
        raise HTTPException(404)
    try:
        _kirim_brevo("uji-diagnostik@alaraf.local")
        return {"ok": True, "pesan": "Brevo menerima permintaan kirim."}
    except Exception as e:
        return {"ok": False, "galat": str(e)[:400]}


@app.post("/api/gambar")
def gambar(p: Permintaan, request: Request):
    """Membuat gambar lewat Cloudflare Workers AI (FLUX schnell)."""
    user = pengguna_dari(request)
    sisa = pakai_gambar(request, user)
    kunci = _kunci_pemakaian(request, user) + ":g"
    prompt = (p.teks or "").strip()
    _catat_tanya(user, "gambar", prompt)
    if not prompt:
        kembalikan_pemakaian(kunci)
        return {"galat": "Tuliskan dulu gambaran yang diinginkan.", "sisa": sisa}
    if not _prompt_aman(prompt):
        kembalikan_pemakaian(kunci)
        return {"galat": "Permintaan itu tidak dapat kami proses. Coba gambaran lain.", "sisa": sisa}
    if not COMFY and not GAMBAR_ONLINE:
        kembalikan_pemakaian(kunci)
        return {"galat": "Fitur gambar belum diaktifkan oleh admin.",
                "sisa": max(0, sisa_untuk(request, user))}
    try:
        if COMFY:
            b64 = _comfy_gambar(prompt)
            return {"gambar": "data:image/jpeg;base64," + b64, "sisa": sisa}
        mime, b64 = online.buat_gambar(prompt)
        return {"gambar": "data:" + (mime or "image/png") + ";base64," + b64,
                "sisa": sisa}
    except Exception as e:
        kembalikan_pemakaian(kunci)
        return {"galat": _pesan_galat(e), "sisa": max(0, sisa_untuk(request, user))}


SYARAT = """<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Syarat & Ketentuan — AL ARAF AI</title>
<style>
body{margin:0;background:#08131c;color:#e9f2f7;font-family:"Segoe UI",system-ui,sans-serif;line-height:1.7}
main{max-width:760px;margin:0 auto;padding:34px 20px 60px}
h1{font-size:24px;color:#f2dcae;margin-bottom:4px}
h2{font-size:17px;color:#e6c88a;margin-top:28px}
p,li{font-size:14.5px;color:#d9e7ef}
small{color:#8fa9b6}
a{color:#4fd1a5}
</style></head><body><main>
<h1>Syarat &amp; Ketentuan AL ARAF AI</h1>
<small>Berlaku sejak 29 November 2026</small>

<h2>1. Tentang layanan</h2>
<p>AL ARAF AI adalah asisten berbasis kecerdasan buatan untuk mencari kitab, menerjemahkan,
membantu menulis, dan menjawab pertanyaan umum. Layanan tersedia dalam dua bentuk:
versi web (online) dan aplikasi Windows (offline).</p>

<h2>2. Kuota dan biaya</h2>
<ul>
<li>Tamu: 5 permintaan gratis per hari.</li>
<li>Setelah mendaftar dengan email: tambahan 8 permintaan per hari (bonus masa peluncuran).</li>
<li>Langganan berbayar dibuka setelah peluncuran; ketentuannya akan diumumkan terpisah.</li>
<li>Donasi bersifat sukarela dan tidak memberikan hak istimewa kecuali dinyatakan lain.</li>
</ul>

<h2>3. Yang tidak boleh dilakukan</h2>
<ul>
<li>Membuat atau meminta konten seksual, kekerasan ekstrem, atau yang melanggar hukum.</li>
<li>Menghina, mengancam, atau menyebarkan kebencian terhadap orang atau kelompok.</li>
<li>Menipu, mengirim spam, atau menyalahgunakan kuota.</li>
<li>Mencoba membobol, membebani berlebihan, atau mengambil data pengguna lain.</li>
<li>Menjual ulang aplikasi atau aksesnya tanpa izin tertulis dari pemilik.</li>
</ul>

<h2>4. Batasan jawaban</h2>
<p>Jawaban dihasilkan model bahasa dan dapat salah. Jangan menjadikan AL ARAF AI sebagai
satu-satunya rujukan untuk keputusan hukum, medis, keuangan, atau ibadah. Selalu periksa
kembali ke sumber asli dan guru yang kompeten.</p>

<h2>5. Data dan privasi</h2>
<ul>
<li>Email disimpan untuk keperluan akun dan kuota.</li>
<li>Cookie dipakai menghitung kuota; bila ditolak, kuota dihitung dari alamat IP.</li>
<li>Alamat IP tamu disimpan dalam bentuk hash, bukan teks mentah.</li>
<li>Isi percakapan tidak dijual. Untuk pengembangan, data dapat dianalisis tanpa identitas.</li>
</ul>

<h2>6. Versi offline</h2>
<p>Aplikasi Windows diberikan sebagai lisensi pemakaian pribadi, tanpa batas waktu dan
tanpa biaya. Aplikasi disediakan apa adanya, tanpa jaminan. Anda bertanggung jawab atas
penggunaan di perangkat Anda. Dilarang menyebarkan versi yang diubah, menyisipkan malware,
atau menjualnya tanpa izin.</p>

<h2>7. Dukungan dan donasi</h2>
<p>Dukungan dapat disalurkan melalui transfer BSI a.n. Muhammad Nasrullah. Konfirmasi
dikirim melalui WhatsApp. Donasi tidak dapat dikembalikan kecuali diwajibkan hukum.</p>

<h2>8. Perubahan</h2>
<p>Syarat ini dapat diperbarui. Versi terbaru selalu tersedia di halaman ini. Dengan terus
menggunakan layanan, Anda dianggap menyetujui versi yang berlaku.</p>

<h2>9. Kontak</h2>
<p>H. Muhammad Nasrullah, Lc., Dipl.<br>
WhatsApp 0819 6191 91 · <a href="mailto:nas.lima5@gmail.com">nas.lima5@gmail.com</a><br>
<a href="https://www.instagram.com/nas.maruf/">@nas.maruf</a></p>

<p style="margin-top:28px"><a href="/">← kembali ke aplikasi</a></p>
</main></body></html>"""


@app.get("/syarat", response_class=HTMLResponse)
def syarat():
    return SYARAT


class Koreksi(BaseModel):
    teks: str


@app.post("/api/koreksi")
def koreksi_teks(p: Koreksi):
    teks = (p.teks or "").strip()
    if not (15 <= len(teks) <= 1000):
        return {"hasil": ""}
    prompt = (
        "Perbaiki salah dengar, ejaan, dan tanda baca pada teks berikut. Jangan ubah makna. "
        "Jangan tambah isi. Pertahankan bahasa aslinya. Balas HANYA teks hasil perbaikan.\n"
        "Contoh:\nTeks: saya mau buat aplikasi yang bisa ngerekam suara nya\n"
        "Hasil: Saya mau buat aplikasi yang bisa merekam suaranya.\n"
        f"Teks: {teks}\nHasil:"
    )
    try:
        hasil = online.tanya("Kamu editor teks. Balas hanya teks hasil perbaikan.",
                             prompt, max_token=min(1200, int(len(teks) * 1.5) + 50),
                             temperature=0.1, timeout=8)
    except Exception:
        raise HTTPException(502, "Koreksi gagal")
    return {"hasil": (hasil or "").strip()}


@app.get("/api/turats")
def cari_turats(q: str = "", n: int = 5):
    if turats_db is None:
        raise HTTPException(503, "Basis data turats tidak tersedia di server ini")
    # Berkas al_araf_turats.db tidak ikut ke container awan (25,9 MB, di luar
    # repo). Dulu jalur ini meledak jadi 503 "gangguan server"; sekarang
    # dijawab jujur: kosong + catatan, sama seperti /api/quran.
    try:
        return {"hasil": turats_db.cari(q, batas=max(1, min(20, n))),
                "statistik": turats_db.statistik()}
    except Exception:
        return {"hasil": [], "statistik": {"chunk": 0},
                "catatan": "Basis data turats tidak tersedia di server ini."}


@app.get("/api/quran")
def cari_quran(q: str = "", n: int = 5):
    if quran is None:
        raise HTTPException(503, "Basis data Qur'an tidak tersedia di server ini")
    n = max(1, min(30, n))
    return {"hasil": quran.cari(q, n), "total": quran.hitung()}


@app.get("/core")
def core_endpoint(version: str = ""):
    return getCore()


def _fitur_tampil():
    """Daftar fitur untuk halaman publik, tanpa fitur yang sedang mati."""
    if bool(COMFY) or GAMBAR_ONLINE:
        return list(FITUR_AKTIF)
    return [f for f in FITUR_AKTIF if "gambar" not in f.lower()]


@app.get("/api/konfigurasi")
def konfigurasi():
    return {
        "kuota": {"tamu": GRATIS_PER_HARI, "bonus": BONUS_DAFTAR,
                  "total_daftar": BATAS_TERDAFTAR, "gambar": LIMIT_GAMBAR,
                  "kebijakan": _KUOTA.get("kebijakan", "")},
        "fitur": _fitur_tampil(),
        "founder": {"nama": FOUNDER, "alamat": FOUNDER_ALAMAT,
                    "whatsapp": f"https://wa.me/{WHATSAPP}",
                    "whatsapp_tampil": WHATSAPP_TAMPIL,
                    "instagram": INSTAGRAM, "instagram_tampil": INSTAGRAM_TAMPIL,
                    "email": EMAIL},
        "bsi": {"bank": BSI_BANK, "nomor": BSI_NOMOR, "atas_nama": BSI_NAMA,
                "pesan": BSI_PESAN},
        "tautan": _TAUTAN,
    }


@app.get("/api/tautan")
def tautan():
    win = (f"https://drive.google.com/uc?export=download&id={DRIVE_WIN_ID}"
           if DRIVE_WIN_ID else
           "https://github.com/naslima5-lab/alaraf-ai/releases/latest/download/AI-Al-Araf-Setup-Windows.exe")
    apk = (f"https://drive.google.com/uc?export=download&id={DRIVE_APK_ID}"
           if DRIVE_APK_ID else
           "https://github.com/naslima5-lab/alaraf-ai/releases/latest")
    return {"win": win, "apk": apk, "drive_win": bool(DRIVE_WIN_ID), "drive_apk": bool(DRIVE_APK_ID)}


@app.get("/api/kutipan")
def kutipan():
    from datetime import date
    i = (date.today().toordinal()) % len(KUTIPAN)
    teks, sumber, latin = KUTIPAN[i]
    return {"teks": teks, "sumber": sumber, "latin": latin}


@app.get("/api/profil")
def profil():
    return {"nama": FOUNDER, "whatsapp": WHATSAPP, "whatsapp_tampil": WHATSAPP_TAMPIL,
            "email": EMAIL, "instagram": INSTAGRAM, "instagram_tampil": INSTAGRAM_TAMPIL}


@app.get("/foto.png")
def foto():
    from fastapi.responses import FileResponse
    for nama in ("foto-founder.jpg", "foto-founder.png", "foto-founder.jpeg", "foto.png"):
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), nama)
        if os.path.exists(p):
            return FileResponse(p)
    raise HTTPException(404)


@app.get("/qris.png")
def qris():
    from fastapi.responses import FileResponse
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qris.png")
    if os.path.exists(p):
        return FileResponse(p)
    raise HTTPException(404)


@app.get("/", response_class=HTMLResponse)
def beranda():
    return HTMLResponse(HALAMAN, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
    })


@app.get("/ikon.png")
def ikon():
    from fastapi.responses import FileResponse
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "al_araf_icon.png")
    if not os.path.exists(path):
        raise HTTPException(404)
    return FileResponse(path, media_type="image/png")
