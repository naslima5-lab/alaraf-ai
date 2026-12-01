# -*- coding: utf-8 -*-
"""
online.py — mode hibrida: memakai Gemini (Google AI Studio) saat internet ada,
otomatis kembali ke Ollama lokal saat offline.

Perbaikan v5:
  * riwayat percakapan ikut dikirim (tanya(..., riwayat=[...]))
  * rantai model diurutkan dari hasil uji nyata (3.5-flash-lite paling cepat)
  * model yang kuota/hilang dilewati sementara, model yang berhasil diingat
  * galat tidak lagi ditelan diam-diam: galat_terakhir() bisa dibaca UI
  * terjemahan Arab->Indonesia memakai instruksi penerjemah profesional

Kunci API TIDAK ditulis di dalam kode dan TIDAK ikut dalam file EXE.
Kunci disimpan di: %LOCALAPPDATA%\\AIAlAraf\\config.json
atau dibaca dari variabel lingkungan GEMINI_API_KEY.

Pemakaian:
    import online
    online.simpan_kunci("...")          # sekali saja
    online.siap()                       # True bila internet + kunci valid
    print(online.tanya("Kamu asisten...", "Apa itu fikih?", riwayat=riwayat))
    print(online.terjemah("العلم نور"))
"""

import json
import os
import socket
import time
import urllib.error
import urllib.request

BASE = "https://generativelanguage.googleapis.com/v1beta"

# Urutan percobaan dari hasil uji pada kunci ini (30 Nov 2026):
#   3.5-flash-lite 1,0-1,4 s | flash-lite-latest 5,3 s | 3.1-flash-lite 4,4 s
#   gemini-2.5-flash = sudah pensiun, gemini-flash-latest = sering "high demand"
MODEL_UTAMA = os.environ.get("AIARAF_MODEL_ONLINE", "").strip()
MODEL_CADANGAN = [
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.1-flash-lite-preview",
]

CONFIG_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "AIAlAraf")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

_siap_cache = {"waktu": 0.0, "nilai": False}
_KUNCI = {"nilai": None}
_MODEL_BAGUS = {"nama": ""}          # model terakhir yang berhasil
_JEDA = {}                           # model -> (sampai_kapan, alasan)
_GALAT = {"pesan": "", "waktu": 0.0}

# Data keagamaan jangan sampai kosong karena filter; minta model menjawab.
_SAFETY = [
    {"category": k, "threshold": "BLOCK_NONE"} for k in (
        "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
        "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT",
        "HARM_CATEGORY_CIVIC_INTEGRITY",
    )
]


# ------------------------------------------------------------------------------
# Konfigurasi
# ------------------------------------------------------------------------------
def _muat_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def api_key():
    if _KUNCI["nilai"]:
        return _KUNCI["nilai"]
    kunci = os.environ.get("GEMINI_API_KEY", "").strip() or _muat_config().get("gemini_api_key", "").strip()
    _KUNCI["nilai"] = kunci
    return kunci


def simpan_kunci(kunci):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    data = _muat_config()
    data["gemini_api_key"] = str(kunci).strip()
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    _KUNCI["nilai"] = str(kunci).strip()
    _siap_cache["waktu"] = 0.0
    return CONFIG_PATH


def kata_sandi():
    """Kata sandi akses server web. Kosong berarti terbuka (hanya untuk pemakaian lokal)."""
    return (os.environ.get("AIARAF_PASSWORD", "").strip()
            or _muat_config().get("password", "").strip())


def simpan_sandi(sandi):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    data = _muat_config()
    data["password"] = str(sandi).strip()
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return CONFIG_PATH


def pilihan_tersimpan(nama, bawaan=None):
    """Baca setelan lain (mis. mode_online) dari config.json."""
    nilai = _muat_config().get(nama, bawaan)
    return bawaan if nilai is None else nilai


def simpan_pilihan(nama, nilai):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    data = _muat_config()
    data[nama] = nilai
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return CONFIG_PATH


# ------------------------------------------------------------------------------
# HTTP
# ------------------------------------------------------------------------------
def _post(model, payload, timeout=60, kunci=None):
    kunci = kunci or api_key()
    if not kunci:
        raise RuntimeError("Kunci API belum diatur.")
    url = f"{BASE}/models/{model}:generateContent"
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": kunci})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _ambil_teks(data):
    try:
        bagian = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        return ""
    teks = "".join(p.get("text", "") for p in bagian if not p.get("thought")).strip()
    return teks


def _pesan_error(e):
    try:
        isi = e.read().decode("utf-8", "replace")
        return json.loads(isi).get("error", {}).get("message", isi[:200])
    except Exception:
        return str(e)


def _kode_error(e):
    if isinstance(e, urllib.error.HTTPError):
        return int(getattr(e, "code", 0) or 0)
    return 0


def _jeda_untuk(e):
    """Berapa detik model ini sebaiknya dilewati, dan alasannya."""
    kode = _kode_error(e)
    pesan = _pesan_error(e).lower()
    if kode == 429 or "quota" in pesan or "exceeded" in pesan:
        return 600, "kuota habis"
    if kode == 404 or "no longer available" in pesan or "not found" in pesan:
        return 3600, "model tidak tersedia"
    if kode == 400:
        return 1800, "permintaan ditolak"
    if kode in (500, 502, 503, 504) or "high demand" in pesan or "overloaded" in pesan:
        return 120, "server sibuk"
    if isinstance(e, socket.timeout) or "timed out" in pesan:
        return 90, "waktu habis"
    return 60, "galat"


def galat_terakhir():
    """Pesan galat terakhir dari jalur online ('' bila tidak ada)."""
    return _GALAT["pesan"]


def model_aktif():
    return _MODEL_BAGUS["nama"] or (MODEL_UTAMA or MODEL_CADANGAN[0])


def _kandidat(model=None):
    urut = []
    for m in ([model] if model else []) + [MODEL_UTAMA, _MODEL_BAGUS["nama"]] + MODEL_CADANGAN:
        if m and m not in urut:
            urut.append(m)
    sekarang = time.time()
    hidup = [m for m in urut if _JEDA.get(m, (0, ""))[0] <= sekarang]
    return hidup or urut


# ------------------------------------------------------------------------------
# Inti panggilan
# ------------------------------------------------------------------------------
def _kirim(sistem, contents, max_token, temperature, timeout, model=None):
    """Kirim ke Gemini, coba beberapa model. Mengembalikan (teks, nama_model)."""
    payload = {
        "system_instruction": {"parts": [{"text": sistem}]},
        "contents": contents,
        "generationConfig": {
            "temperature": float(temperature),
            "maxOutputTokens": int(max_token),
            "topP": 0.95,
        },
        "safetySettings": _SAFETY,
    }
    kandidat = _kandidat(model)
    galat = []
    batas = time.time() + max(20.0, timeout * 1.8)
    for m in kandidat:
        sisa = batas - time.time()
        if sisa < 8:
            galat.append("waktu keseluruhan habis")
            break
        percobaan = max(10.0, min(float(timeout), sisa))
        mulai = time.time()
        try:
            data = _post(m, payload, timeout=percobaan)
            teks = _ambil_teks(data)
            if teks:
                _MODEL_BAGUS["nama"] = m
                _JEDA.pop(m, None)
                _GALAT["pesan"] = ""
                return teks, m
            galat.append(f"{m}: jawaban kosong")
            _JEDA[m] = (time.time() + 120, "jawaban kosong")
        except Exception as e:  # noqa: BLE001 - semua galat jaringan/kuota
            lama, alasan = _jeda_untuk(e)
            _JEDA[m] = (time.time() + lama, alasan)
            galat.append(f"{m}: {alasan} ({_pesan_error(e)[:90]})")
            if isinstance(e, urllib.error.URLError) and not isinstance(e, urllib.error.HTTPError):
                _siap_cache.update({"waktu": 0.0, "nilai": False})
                _GALAT["pesan"] = "Tidak ada koneksi internet."
                raise RuntimeError("Tidak ada koneksi internet. Jawaban dipakai dari Ollama lokal.")
            if time.time() - mulai < 0.2:
                continue
    pesan = "Tidak ada model online yang menjawab. " + " | ".join(galat[-2:])
    _GALAT["pesan"] = pesan
    raise RuntimeError(pesan)


def _contents(pesan, riwayat=None, maks_pesan=8, maks_char=2000):
    """Susun isi percakapan: riwayat chat + pesan baru."""
    isi = []
    for m in (riwayat or [])[-maks_pesan:]:
        peran = str(m.get("role", "")).lower()
        if peran not in ("user", "assistant", "model"):
            continue
        teks = str(m.get("content", "")).strip()
        if not teks:
            continue
        isi.append({"role": "model" if peran in ("assistant", "model") else "user",
                    "parts": [{"text": teks[:maks_char]}]})
    isi.append({"role": "user", "parts": [{"text": str(pesan or "")[:maks_char * 2]}]})
    return isi


# ------------------------------------------------------------------------------
# API
# ------------------------------------------------------------------------------
def siap(segarkan=False, timeout=3.5):
    """True bila kunci ada dan server menjawab. Hasil di-cache."""
    if not api_key():
        return False
    umur = time.time() - _siap_cache["waktu"]
    if not segarkan and umur < (300 if _siap_cache["nilai"] else 20):
        return _siap_cache["nilai"]
    nilai = False
    try:
        req = urllib.request.Request(f"{BASE}/models?pageSize=1",
                                     headers={"x-goog-api-key": api_key()})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            nilai = bool(json.loads(r.read().decode("utf-8")).get("models"))
    except Exception:
        nilai = False
    _siap_cache.update({"waktu": time.time(), "nilai": nilai})
    return nilai


def daftar_model():
    try:
        req = urllib.request.Request(f"{BASE}/models?pageSize=200",
                                     headers={"x-goog-api-key": api_key()})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8"))
        return [m["name"].split("/")[-1] for m in data.get("models", [])
                if "generateContent" in (m.get("supportedGenerationMethods") or [])]
    except Exception:
        return []


def tanya(sistem, pesan, riwayat=None, model=None, max_token=1024,
          temperature=0.4, timeout=60):
    """Jawab satu pertanyaan lewat Gemini. `riwayat` = list {'role','content'}.

    Mengembalikan teks jawaban. Melempar RuntimeError bila semua model gagal,
    supaya pemanggil bisa memutuskan sendiri kapan memakai Ollama.
    """
    contents = _contents(pesan, riwayat)
    teks, _ = _kirim(sistem, contents, max_token, temperature, timeout, model)
    return teks


def tanya_detail(sistem, pesan, riwayat=None, model=None, max_token=1024,
                 temperature=0.4, timeout=60):
    """Sama seperti tanya() tetapi mengembalikan (teks, nama_model)."""
    return _kirim(sistem, _contents(pesan, riwayat), max_token, temperature, timeout, model)


# ------------------------------------------------------------------------------
# Terjemahan
# ------------------------------------------------------------------------------
_GLOSARIUM = (
    "Istilah yang WAJIB dipertahankan dalam bentuk aslinya, beri penjelasan singkat dalam "
    "kurung hanya pada kemunculan pertama: Allah, Rasulullah, hadis, sunnah, sanad, matan, "
    "ijazah, ijma', qiyas, ijtihad, fatwa, mazhab, rukun, syarat, akad, nikah, talak, mahar, "
    "waris, faraid, ashabah, hudud, kafarat, nifas, istihadah, aurat, mahram, nazar, waqaf, "
    "zakat, sedekah, haji, umrah, tawaf, sai', ihram, takbir, tasbih, tahmid, tahlil, "
    "istighfar, syirik, kufur, nifak, takwa, ikhlas, sabar."
)

_SISTEM_TERJEMAH = (
    "Kamu penerjemah profesional teks keagamaan Arab-Indonesia, bukan penulis dan bukan "
    "penceramah. Aturan:\n"
    "1. Terjemahkan MAKNA dengan setia, tidak menambah, tidak mengurangi, tidak memberi "
    "komentar, tidak menulis pembuka/penutup, tidak menyalin teks Arab.\n"
    "2. Bahasa Indonesia baku yang wajar dan lancar, bukan terjemahan kata-per-kata yang kaku "
    "dan bukan bahasa gaul.\n"
    "3. Nama orang, kitab, dan tempat ditulis apa adanya lalu diberi bentuk Latin yang lazim "
    "(contoh: أبو حنيفة -> Abu Hanifah).\n"
    "4. Angka, nomor ayat, jilid dan halaman dipertahankan persis.\n"
    "5. Bila ada lafaz Al-Qur'an atau hadis, terjemahkan maknanya dan pertahankan kata kunci "
    "Arab dalam kurung.\n"
    "6. " + _GLOSARIUM + "\n"
    "7. Bila potongan teks terputus di tengah kalimat, terjemahkan bagian yang ada saja tanpa "
    "mengarang lanjutannya, dan jangan memberi tanda elipsis buatan.\n"
    "8. Keluarkan hanya hasil terjemahan."
)

_SISTEM_TERJEMAH_ID_AR = (
    "Kamu penerjemah profesional Indonesia-Arab. Terjemahkan makna secara setia ke bahasa Arab "
    "fasih (فصحى) yang mudah dipahami, tanpa komentar, tanpa pembuka/penutup, tanpa transliterasi "
    "Latin, dan keluarkan hanya hasil terjemahan."
)


def _blok_kamus_online(teks):
    """Padanan istilah dari glosarium fiqh untuk ditempel ke prompt penerjemah."""
    try:
        import kamus_fiqh
        if not kamus_fiqh.siap():
            return ""
        return kamus_fiqh.blok_istilah(teks, maks=12)
    except Exception:
        return ""

def terjemah(teks, arah="ar-id", timeout=45, maks_token=None):
    """Terjemahkan teks. arah: 'ar-id' (Arab ke Indonesia) atau 'id-ar'."""
    teks = (teks or "").strip()
    if not teks:
        return ""
    if maks_token is None:
        maks_token = max(256, min(2048, int(len(teks) / 1.5) + 220))
    sistem = _SISTEM_TERJEMAH if arah == "ar-id" else _SISTEM_TERJEMAH_ID_AR
    if arah == "ar-id":
        glosarium = _blok_kamus_online(teks)
        if glosarium:
            sistem = (sistem + "\n\nWAJIB pakai padanan istilah fiqh berikut "
                      "(jangan diganti padanan lain):\n" + glosarium)
    isi = [{"role": "user", "parts": [{"text": teks[:6000]}]}]
    hasil, _ = _kirim(sistem, isi, maks_token, 0.15, timeout)
    return hasil.strip()


def cek_kunci():
    """Untuk menu Pengaturan: (ok, pesan)."""
    if not api_key():
        return False, "Kunci API belum diatur."
    try:
        req = urllib.request.Request(f"{BASE}/models?pageSize=200",
                                     headers={"x-goog-api-key": api_key()})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8"))
        return True, f"{len(data.get('models', []))} model tersedia."
    except urllib.error.HTTPError as e:
        return False, _pesan_error(e)
    except Exception as e:
        return False, str(e)


# --------------------------------------------------------------- buat gambar
# Fase 19 susulan: server awan tidak bisa memakai ComfyUI lokal, sehingga mode
# Gambar di web sebelumnya selalu menjawab "belum diaktifkan oleh admin".
# Model gambar Gemini dipakai sebagai jalur kedua supaya fitur tetap hidup.
MODEL_GAMBAR = [
    "gemini-2.5-flash-image",
    "gemini-3.1-flash-image",
    "gemini-3-pro-image-preview",
]


def _ambil_gambar(data):
    """(mime, base64) dari balasan Gemini, atau (None, None)."""
    try:
        bagian = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        return None, None
    for p in bagian:
        sebaris = p.get("inlineData") or p.get("inline_data") or {}
        isi = sebaris.get("data")
        if isi:
            return (sebaris.get("mimeType") or sebaris.get("mime_type")
                    or "image/png"), isi
    return None, None


def buat_gambar(prompt, timeout=120):
    """Minta model gambar Gemini. Hasil: (mime, base64). Galat dilempar."""
    prompt = (prompt or "").strip()
    if not prompt:
        raise RuntimeError("Gambaran yang diminta kosong.")
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt[:1200]}]}],
        "safetySettings": _SAFETY,
    }
    galat = None
    for model in MODEL_GAMBAR:
        try:
            data = _post(model, payload, timeout=timeout)
        except Exception as e:          # model tidak ada/kuota habis -> coba berikutnya
            galat = e
            continue
        mime, isi = _ambil_gambar(data)
        if isi:
            return mime, isi
        galat = RuntimeError("Model gambar tidak mengembalikan gambar.")
    raise galat or RuntimeError("Model gambar tidak tersedia.")


def siap_gambar(segarkan=False):
    """True bila lapisan AI siap dipakai membuat gambar."""
    return bool(siap(segarkan=segarkan))
