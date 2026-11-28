# -*- coding: utf-8 -*-
"""
server.py — Alaraf AI versi web.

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

import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import urllib.request
from datetime import date, datetime, timedelta

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import online          # noqa: E402
import terjemah        # noqa: E402
import upgrade         # noqa: E402

GRATIS_PER_HARI = int(os.environ.get("AIARAF_GRATIS", "5"))
BATAS_TERDAFTAR = int(os.environ.get("AIARAF_BATAS", "100"))
DB_PATH = os.environ.get("AIARAF_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "alaraf.db"))
UMUR_SESI = 30

OLLAMA = "http://localhost:11434"
MODEL_LOKAL = "qwen2.5:3b"
SISTEM = ("Kamu AI Al Araf, asisten milik H. Muhammad Nasrullah. Jawab dalam Bahasa Indonesia "
          "yang jelas dan ringkas. JANGAN mengarang ayat Al-Qur'an, hadis, atau kutipan kitab. "
          "Jika tidak yakin, katakan tidak yakin.")

# ------------------------------------------------------------------------------
# Profil pendiri & kanal dukungan
# ------------------------------------------------------------------------------
FOUNDER = "H. Muhammad Nasrullah"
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
# Basis data
# ==============================================================================
def db():
    kon = sqlite3.connect(DB_PATH, timeout=15)
    kon.row_factory = sqlite3.Row
    return kon


def siapkan_db():
    with db() as kon:
        kon.executescript("""
        CREATE TABLE IF NOT EXISTS pengguna (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            garam TEXT NOT NULL,
            sandi TEXT NOT NULL,
            dibuat TEXT NOT NULL,
            terakhir TEXT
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
        """)


siapkan_db()


def _hash(sandi, garam):
    return hashlib.pbkdf2_hmac("sha256", sandi.encode("utf-8"), bytes.fromhex(garam),
                               200_000).hex()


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


def tambah_pemakaian(ip):
    with db() as kon:
        kon.execute("""INSERT INTO pemakaian(ip, hari, jumlah) VALUES(?, ?, 1)
                       ON CONFLICT(ip, hari) DO UPDATE SET jumlah = jumlah + 1""",
                    (ip, _hari()))


def pengguna_dari(request: Request):
    token = request.cookies.get("sesi")
    if not token:
        return None
    with db() as kon:
        r = kon.execute("""SELECT p.* FROM sesi s JOIN pengguna p ON p.id = s.pengguna_id
                           WHERE s.token=? AND s.kadaluarsa > ?""",
                        (token, datetime.utcnow().isoformat())).fetchone()
    return dict(r) if r else None


def batas_untuk(user):
    return BATAS_TERDAFTAR if user else GRATIS_PER_HARI


def sisa_untuk(request: Request, user):
    if user:
        return BATAS_TERDAFTAR - pemakaian("u:" + str(user["id"]))
    return GRATIS_PER_HARI - pemakaian(_ip(request))


def pakai(request: Request, user):
    kunci = "u:" + str(user["id"]) if user else _ip(request)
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
app = FastAPI(title="Alaraf AI", version="5.0")


class Permintaan(BaseModel):
    teks: str
    mode: str = "auto"


class Akun(BaseModel):
    email: str
    sandi: str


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
    email = (akun.email or "").strip().lower()
    if not sah_email(email):
        raise HTTPException(400, "Email tidak valid.")
    if len(akun.sandi or "") < 6:
        raise HTTPException(400, "Sandi minimal 6 karakter.")
    garam = secrets.token_hex(16)
    try:
        with db() as kon:
            kon.execute("INSERT INTO pengguna(email, garam, sandi, dibuat) VALUES(?,?,?,?)",
                        (email, garam, _hash(akun.sandi, garam), datetime.utcnow().isoformat()))
            uid = kon.execute("SELECT id FROM pengguna WHERE email=?", (email,)).fetchone()["id"]
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Email sudah terdaftar. Silakan masuk.")
    _set_sesi(response, request, uid)
    return {"ok": True, "email": email, "batas": BATAS_TERDAFTAR}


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
    return {"ok": True, "email": email, "batas": BATAS_TERDAFTAR}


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
        "sisa": max(0, sisa_untuk(request, user)),
        "gratis": GRATIS_PER_HARI,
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
    }


def lokal_chat(teks: str, sistem: str) -> str:
    payload = {
        "model": MODEL_LOKAL,
        "messages": [{"role": "system", "content": sistem},
                     {"role": "user", "content": teks}],
        "stream": False, "keep_alive": "30m",
        "options": {"num_ctx": 2048, "num_predict": 600, "temperature": 0.4,
                    "num_thread": max(2, (os.cpu_count() or 4) // 2)},
    }
    req = urllib.request.Request(OLLAMA + "/api/chat",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode("utf-8"))["message"]["content"].strip()


@app.post("/api/chat")
def chat(p: Permintaan, request: Request):
    user = pengguna_dari(request)
    sisa = pakai(request, user)
    teks = (p.teks or "").strip()
    if not teks:
        return {"hasil": "", "sumber": "-", "sisa": sisa}
    if p.mode in ("auto", "online") and online.siap():
        try:
            return {"hasil": online.tanya(SISTEM, teks), "sumber": "online", "sisa": sisa}
        except Exception:
            if p.mode == "online":
                raise
    return {"hasil": lokal_chat(teks, SISTEM), "sumber": "lokal", "sisa": sisa}


@app.post("/api/terjemah")
def terjemah_api(p: Permintaan, request: Request):
    user = pengguna_dari(request)
    sisa = pakai(request, user)
    teks = (p.teks or "").strip()
    if not teks:
        return {"hasil": "", "sumber": "-", "peringatan": [], "sisa": sisa}
    arab = terjemah.skor_arab(teks) >= 0.05
    if p.mode in ("auto", "online") and online.siap():
        try:
            hasil = online.terjemah(teks, arah="ar-id" if arab else "id-ar")
            return {"hasil": hasil, "sumber": "online", "sisa": sisa,
                    "peringatan": terjemah.periksa_terjemahan(teks, hasil)["peringatan"]}
        except Exception:
            if p.mode == "online":
                raise
    hasil, laporan = terjemah.terjemah_teks(teks, model=terjemah.pilih_model())
    return {"hasil": hasil, "sumber": "lokal", "sisa": sisa,
            "peringatan": laporan.get("peringatan", [])}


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
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Alaraf AI</title>
<style>
:root{--hijau:#0a2218;--hijau2:#104a34;--emas:#d8b24a;--mint:#5eeaa0;--teks:#eef6f1}
*{box-sizing:border-box}
body{margin:0;font-family:"Segoe UI",system-ui,sans-serif;background:radial-gradient(1200px 600px at 50% -10%,#155c41,#07170f 70%);color:var(--teks);min-height:100vh}
header{display:flex;align-items:center;gap:14px;padding:16px 22px;border-bottom:1px solid #1d4b38}
header img{width:42px;height:42px;border-radius:12px}
header h1{font-size:18px;margin:0;letter-spacing:.3px}
header .kanan{margin-left:auto;display:flex;align-items:center;gap:10px;font-size:13px;color:var(--mint)}
header button{padding:8px 14px;border-radius:10px;border:1px solid #2f7a5c;background:#0d2a1e;color:var(--teks);cursor:pointer}
main{max-width:880px;margin:0 auto;padding:22px}
.tabs{display:flex;gap:8px;margin-bottom:16px}
.tabs button{flex:1;padding:11px;border:1px solid #26604a;background:#0d2a1e;color:var(--teks);border-radius:10px;cursor:pointer;font-size:14px}
.tabs button.aktif{background:linear-gradient(180deg,#1b7a55,#0f4a34);border-color:var(--mint)}
textarea,input{width:100%;padding:14px;border-radius:12px;border:1px solid #26604a;background:#081b13;color:var(--teks);font-size:15px;font-family:inherit}
textarea{min-height:130px;resize:vertical}
button.aksi{margin-top:12px;padding:12px 20px;border:0;border-radius:12px;background:linear-gradient(180deg,#e0c060,#b8942f);color:#12200f;font-weight:700;cursor:pointer}
.hasil{margin-top:18px;padding:16px;border-radius:14px;background:#0b2118;border:1px solid #1f5540;white-space:pre-wrap;line-height:1.6;min-height:60px}
.sumber{font-size:12px;color:var(--mint);margin-top:8px}
.panel{display:none}.panel.aktif{display:block}
.kartu{padding:12px;border:1px solid #1f5540;border-radius:12px;margin-bottom:8px;background:#0b2118}
.kartu b{color:#f0d27a}.kartu small{color:#9ec9b4}
.latar{position:fixed;inset:0;background:#04120bdd;display:none;align-items:center;justify-content:center;padding:18px}
.latar.aktif{display:flex}
.kotak{background:#0c2419;border:1px solid #2f7a5c;border-radius:18px;padding:24px;max-width:380px;width:100%}
.kotak h2{margin:0 0 6px;font-size:19px}
.kotak p{margin:0 0 16px;font-size:13px;color:#a9cfb9}
.kotak input{margin-bottom:10px}
.kotak .baris{display:flex;gap:8px;margin-top:6px}
.kotak .baris button{flex:1}
.tautan{background:none;border:0;color:#8fd6ae;text-decoration:underline;cursor:pointer;font-size:12px}
.galat{color:#ff9b8a;font-size:13px;min-height:18px;margin-top:8px}
.kutipan{margin:14px auto 0;max-width:880px;padding:14px 18px;border-radius:14px;
  background:linear-gradient(180deg,#0d2f21,#0a2016);border:1px solid #1f5540;
  display:flex;gap:14px;align-items:flex-start}
.kutipan .tanda{font-size:30px;color:#d8b24a;line-height:1}
.kutipan .isi{font-size:15px;line-height:1.55}
.kutipan .isi .arab{font-size:20px;color:#f4e2ae;direction:rtl;margin-bottom:6px}
.kutipan .sumber{font-size:12px;color:#8fd6ae;margin-top:6px}
.profil{display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start;background:#0b2118;
  border:1px solid #1f5540;border-radius:18px;padding:20px}
.foto{width:132px;height:132px;border-radius:20px;object-fit:cover;border:2px solid #d8b24a;flex:0 0 auto}
.avatar{width:132px;height:132px;border-radius:20px;border:2px solid #d8b24a;background:#123a2a;
  display:flex;align-items:center;justify-content:center;font-size:42px;color:#f4e2ae;flex:0 0 auto}
.profil .bio{flex:1;min-width:240px}
.profil h2{margin:0 0 4px;font-size:21px;color:#f4e2ae}
.profil p{margin:4px 0;font-size:14px;color:#dcefe4;line-height:1.55}
.kontak{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.kontak a{display:inline-flex;align-items:center;gap:8px;padding:9px 14px;border-radius:11px;
  text-decoration:none;font-size:13px;font-weight:600;border:1px solid #2f7a5c;color:#eafff2;background:#0d2a1e}
.kontak a.wa{background:#17694a;border-color:#2fae7a}
.kontak a.ig{background:linear-gradient(135deg,#8a3ab9,#e95950,#fccc63);border:0;color:#fff}
.kontak svg{width:16px;height:16px;fill:currentColor}
.dukung{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:14px;margin-top:16px}
.kartu-dukung{background:#0b2118;border:1px solid #1f5540;border-radius:16px;padding:18px}
.kartu-dukung h3{margin:0 0 6px;font-size:16px;color:#f4e2ae}
.kartu-dukung p{margin:0 0 10px;font-size:13px;color:#cbe4d6;line-height:1.5}
.harga{font-size:22px;font-weight:800;color:#5eeaa0}
.harga small{font-size:12px;color:#9ec9b4;font-weight:400}
.qris-kotak{background:#fff;border-radius:12px;padding:10px;display:inline-block}
.qris-kotak img{width:190px;height:190px;object-fit:contain;display:block}
.unduh{margin-top:16px;display:flex;gap:10px;flex-wrap:wrap}
.unduh a{padding:12px 18px;border-radius:12px;text-decoration:none;font-weight:700;font-size:14px;
  background:linear-gradient(180deg,#e0c060,#b8942f);color:#12200f}
.unduh a.alt{background:#0d2a1e;color:#eafff2;border:1px solid #2f7a5c}
</style></head><body>
<header>
  <img src="/ikon.png" alt="">
  <h1>ALARAF AI</h1>
  <div class="kanan"><span id="status">memeriksa…</span>
    <span id="akun"></span>
    <button id="tombol-akun" onclick="bukaAkun()">Masuk</button>
  </div>
</header>
<main>
<div class="tabs">
  <button id="t-chat" class="aktif" onclick="tab('chat')">Obrolan</button>
  <button id="t-terjemah" onclick="tab('terjemah')">Terjemah</button>
    <button id="t-kitab" onclick="tab('kitab')">Cari Kitab</button>
    <button id="t-tentang" onclick="tab('tentang')">Tentang</button>
</div>
<div class="kutipan" id="kutipan">
  <div class="tanda">❝</div>
  <div>
    <div class="isi" id="kutipan-isi">Memuat kata mutiara…</div>
    <div class="sumber" id="kutipan-sumber"></div>
  </div>
</div>

<div id="p-chat" class="panel aktif">
  <textarea id="q-chat" placeholder="Tanya apa saja…"></textarea>
  <button class="aksi" onclick="kirimChat()">Kirim</button>
  <div class="hasil" id="h-chat"></div>
  <div class="sumber" id="s-chat"></div>
</div>

<div id="p-terjemah" class="panel">
  <textarea id="q-terjemah" placeholder="Tempel teks Arab atau Indonesia…"></textarea>
  <button class="aksi" onclick="kirimTerjemah()">Terjemahkan</button>
  <div class="hasil" id="h-terjemah"></div>
  <div class="sumber" id="s-terjemah"></div>
</div>

<div id="p-kitab" class="panel">
  <input id="q-kitab" placeholder="riyadhus shalihin / فتح الباري" onkeydown="if(event.key==='Enter')cariKitab()">
  <button class="aksi" onclick="cariKitab()">Cari</button>
  <div id="h-kitab" style="margin-top:16px"></div>
</div>

<div id="p-tentang" class="panel">
  <div class="profil">
    <img class="foto" src="/foto.png" alt="Foto pendiri"
         onerror="this.style.display='none';document.getElementById('avatar').style.display='flex'">
    <div class="avatar" id="avatar" style="display:none">ﷺ</div>
    <div class="bio">
      <h2>H. Muhammad Nasrullah</h2>
      <p>Alumni <b>Pesantren Daar El Istiqomah</b> dan <b>International University of Africa (IUA) Sudan</b>.</p>
      <p>Pengajar di <b>Pesantren Nurul Abror</b>.</p>
      <p><i>"Ilmu yang bermanfaat adalah ilmu yang dibagikan. Semoga Alaraf AI menjadi jalan kecil untuk berbagi manfaat kepada sesama."</i></p>
      <div class="kontak">
        <a class="wa" href="https://wa.me/62819619191" target="_blank">
          <svg viewBox="0 0 24 24"><path d="M12 2a10 10 0 00-8.5 15.2L2 22l4.9-1.4A10 10 0 1012 2zm0 18a8 8 0 01-4.1-1.1l-.3-.2-2.9.8.8-2.8-.2-.3A8 8 0 1112 20zm4.4-5.9c-.2-.1-1.4-.7-1.6-.8-.2-.1-.4-.1-.6.1-.2.2-.6.8-.7.9-.1.2-.3.2-.5.1-.2-.1-1-.4-1.9-1.2-.7-.6-1.2-1.4-1.3-1.6-.1-.2 0-.4.1-.5l.4-.5c.1-.2.2-.3.3-.5.1-.2 0-.4 0-.5 0-.1-.6-1.4-.8-1.9-.2-.5-.4-.4-.6-.4h-.5c-.2 0-.5.1-.7.3-.2.2-.9.9-.9 2.2 0 1.3.9 2.6 1 2.7.1.2 1.7 2.7 4.2 3.7 2 .8 2.4.7 2.9.6.5-.1 1.4-.6 1.6-1.1.2-.5.2-1 .1-1.1 0-.1-.1-.2-.3-.2z"/></svg>
          0819 6191 91</a>
        <a class="ig" href="https://www.instagram.com/nas.maruf/" target="_blank">
          <svg viewBox="0 0 24 24"><path d="M12 2.2c3.2 0 3.6 0 4.8.1 1.2.1 1.9.2 2.3.4.6.2 1 .5 1.4.9.4.4.7.8.9 1.4.2.4.3 1.1.4 2.3.1 1.2.1 1.6.1 4.8s0 3.6-.1 4.8c-.1 1.2-.2 1.9-.4 2.3-.2.6-.5 1-.9 1.4-.4.4-.8.7-1.4.9-.4.2-1.1.3-2.3.4-1.2.1-1.6.1-4.8.1s-3.6 0-4.8-.1c-1.2-.1-1.9-.2-2.3-.4-.6-.2-1-.5-1.4-.9-.4-.4-.7-.8-.9-1.4-.2-.4-.3-1.1-.4-2.3C2.2 15.6 2.2 15.2 2.2 12s0-3.6.1-4.8c.1-1.2.2-1.9.4-2.3.2-.6.5-1 .9-1.4.4-.4.8-.7 1.4-.9.4-.2 1.1-.3 2.3-.4C8.4 2.2 8.8 2.2 12 2.2zm0 3.2A6.6 6.6 0 1012 18.6 6.6 6.6 0 0012 5.4zm0 10.9a4.3 4.3 0 110-8.6 4.3 4.3 0 010 8.6zm6.9-11.1a1.5 1.5 0 11-3 0 1.5 1.5 0 013 0z"/></svg>
          @nas.maruf</a>
        <a href="mailto:nas.lima5@gmail.com">nas.lima5@gmail.com</a>
      </div>
    </div>
  </div>

  <div class="dukung">
    <div class="kartu-dukung">
      <h3>Dukung Alaraf AI</h3>
      <p>Setiap dukungan dipakai untuk biaya server, kuota API, dan pengembangan fitur baru.</p>
      <div class="harga">Rp19.000 <small>/ bulan</small></div>
      <p>Langganan: 100 permintaan per hari.</p>
      <div class="harga">Rp5.000 <small>/ 50 permintaan</small></div>
      <p>Isi ulang kapan saja tanpa langganan.</p>
      <p style="margin-top:10px;color:#f4e2ae">Pembayaran otomatis segera hadir (QRIS, GoPay, OVO, DANA, VA lewat Tripay). Sementara ini gunakan donasi QRIS.</p>
    </div>
    <div class="kartu-dukung">
      <h3>Donasi QRIS</h3>
      <p>Scan dengan aplikasi bank atau e-wallet apa pun.</p>
      <div class="qris-kotak" id="qris-kotak">
        <img src="/qris.png" alt="QRIS" onerror="qrGagal()">
      </div>
      <p style="margin-top:10px">Konfirmasi donasi: WhatsApp 0819 6191 91.</p>
    </div>
  </div>

  <div class="unduh">
    <a href="https://github.com/naslima5-lab/alaraf-ai/releases/latest" target="_blank">Unduh versi offline (Windows)</a>
    <a class="alt" href="https://wa.me/62819619191" target="_blank">Hubungi via WhatsApp</a>
    <a class="alt" href="https://www.instagram.com/nas.maruf/" target="_blank">Instagram</a>
  </div>
</div>
</main>

<div class="latar" id="latar">
  <div class="kotak">
    <h2 id="judul-akun">Daftar / Masuk</h2>
    <p id="ket-akun">Daftar dengan email untuk mendapat 100 permintaan per hari.</p>
    <input id="email" type="email" placeholder="email@contoh.com">
    <input id="sandi" type="password" placeholder="sandi (min. 6 karakter)">
    <div class="baris">
      <button class="aksi" style="margin:0" onclick="daftar()">Daftar</button>
      <button class="aksi" style="margin:0;background:#1b7a55;color:#eafff2" onclick="masuk()">Masuk</button>
    </div>
    <div class="galat" id="galat"></div>
    <button class="tautan" onclick="tutupAkun()">nanti saja</button>
  </div>
</div>

<script>
let sisa = 0;
function tab(n){for(const x of ['chat','terjemah','kitab','tentang']){document.getElementById('p-'+x).classList.toggle('aktif',x===n);document.getElementById('t-'+x).classList.toggle('aktif',x===n);}}
function qrGagal(){document.getElementById('qris-kotak').innerHTML='<div style="color:#0a2218;padding:30px;font-size:12px;text-align:center;line-height:1.5">QRIS belum dipasang.<br>Simpan gambar QRIS sebagai <b>qris.png</b></div>';}
function bukaAkun(){document.getElementById('latar').classList.add('aktif');}
function tutupAkun(){document.getElementById('latar').classList.remove('aktif');}
function tampilSisa(n){ sisa=n; const s=document.getElementById('akun'); s.textContent = (n>=0? ('sisa hari ini: '+n):''); }
function tangani(d){
  if(d && d.sisa!==undefined) tampilSisa(d.sisa);
  if(d && d.detail && d.detail.perlu_daftar){ document.getElementById('ket-akun').textContent=d.detail.pesan; bukaAkun(); return true; }
  if(d && d.detail && d.detail.pesan){ alert(d.detail.pesan); return true; }
  return false;
}
async function panggil(url, opsi){
  const r = await fetch(url, opsi);
  let d = {}; try{ d = await r.json(); }catch(e){}
  if(!r.ok){ return {galat:true, data:d}; }
  return {data:d};
}
async function kirimChat(){
  const t=document.getElementById('q-chat').value.trim(); if(!t)return;
  const h=document.getElementById('h-chat'); h.textContent='Menjawab…';
  const r=await panggil('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({teks:t})});
  if(r.galat){ h.textContent=''; tangani(r.data); return; }
  const d=r.data; h.textContent=d.hasil||'(kosong)'; document.getElementById('s-chat').textContent='Sumber: '+d.sumber;
  tampilSisa(d.sisa);
}
async function kirimTerjemah(){
  const t=document.getElementById('q-terjemah').value.trim(); if(!t)return;
  const h=document.getElementById('h-terjemah'); h.textContent='Menerjemahkan…';
  const r=await panggil('/api/terjemah',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({teks:t})});
  if(r.galat){ h.textContent=''; tangani(r.data); return; }
  const d=r.data; h.textContent=d.hasil||'(kosong)';
  document.getElementById('s-terjemah').textContent='Sumber: '+d.sumber+((d.peringatan||[]).length?(' • '+d.peringatan.join(' ')):'');
  tampilSisa(d.sisa);
}
async function cariKitab(){
  const q=document.getElementById('q-kitab').value.trim(); if(!q)return;
  const h=document.getElementById('h-kitab'); h.innerHTML='Mencari…';
  const r=await panggil('/api/kitab?q='+encodeURIComponent(q));
  if(r.galat){ h.innerHTML=''; tangani(r.data); return; }
  const d=r.data;
  h.innerHTML=d.hasil.length?d.hasil.map(k=>`<div class="kartu"><b>${k.judul}</b><br><small>${k.pengarang||''} ${k.wafat?('(w. '+k.wafat+' H)'):''} • ${k.kategori||''} • ID ${k.id}${k.halaman?(' • '+k.halaman+' halaman'):''}</small></div>`).join(''):'Tidak ditemukan.';
  tampilSisa(d.sisa);
}
async function daftar(){
  const email=document.getElementById('email').value, sandi=document.getElementById('sandi').value;
  const r=await panggil('/api/daftar',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email,sandi})});
  if(r.galat){ document.getElementById('galat').textContent = (r.data.detail&&r.data.detail.pesan)||r.data.detail||'Gagal daftar'; return; }
  tutupAkun(); muatSaya();
}
async function masuk(){
  const email=document.getElementById('email').value, sandi=document.getElementById('sandi').value;
  const r=await panggil('/api/masuk',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email,sandi})});
  if(r.galat){ document.getElementById('galat').textContent = (r.data.detail&&r.data.detail.pesan)||r.data.detail||'Gagal masuk'; return; }
  tutupAkun(); muatSaya();
}
async function keluar(){ await fetch('/api/keluar',{method:'POST'}); muatSaya(); }
async function muatSaya(){
  try{
    const d=await (await fetch('/api/saya')).json();
    document.getElementById('akun').textContent = d.masuk ? ('• '+d.email+' • sisa '+d.sisa) : ('• tamu • sisa '+d.sisa);
    const b=document.getElementById('tombol-akun');
    b.textContent = d.masuk ? 'Keluar' : 'Masuk';
    b.onclick = d.masuk ? keluar : bukaAkun;
    sisa=d.sisa;
  }catch(e){}
}
fetch('/api/status').then(r=>r.json()).then(d=>{
  document.getElementById('status').textContent=(d.online?'online':'offline')+' • '+d.kitab.toLocaleString('id-ID')+' kitab';
  tampilSisa(d.sisa);
}).catch(()=>{});
muatSaya();
fetch('/api/kutipan').then(r=>r.json()).then(d=>{
  const isi=document.getElementById('kutipan-isi');
  let html='';
  if(d.teks && /[\u0600-\u06FF]/.test(d.teks)) html+='<div class="arab">'+d.teks+'</div>';
  else html+=d.teks||'';
  if(d.latin) html+='<div style="font-size:12px;color:#9ec9b4;margin-top:6px">'+d.latin+'</div>';
  isi.innerHTML=html;
  document.getElementById('kutipan-sumber').textContent=d.sumber?('— '+d.sumber):'';
}).catch(()=>{});
</script></body></html>"""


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
    return HALAMAN


@app.get("/ikon.png")
def ikon():
    from fastapi.responses import FileResponse
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "al_araf_icon.png")
    if not os.path.exists(path):
        raise HTTPException(404)
    return FileResponse(path, media_type="image/png")
