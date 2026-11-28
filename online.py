# -*- coding: utf-8 -*-
"""
online.py — mode hibrida: memakai Gemini (Google AI Studio) saat internet ada,
otomatis kembali ke Ollama lokal saat offline.

Kunci API TIDAK ditulis di dalam kode dan TIDAK ikut dalam file EXE.
Kunci disimpan di: %LOCALAPPDATA%\\AIAlAraf\\config.json
atau dibaca dari variabel lingkungan GEMINI_API_KEY.

Pemakaian:
    import online
    online.simpan_kunci("...")          # sekali saja
    online.siap()                       # True bila internet + kunci valid
    print(online.tanya("Kamu asisten...", "Apa itu fikih?"))
    print(online.terjemah("العلم نور"))
"""

import json
import os
import time
import urllib.error
import urllib.request

BASE = "https://generativelanguage.googleapis.com/v1beta"

# Urutan percobaan: yang paling cepat lebih dulu (uji: ~0,7 detik per kalimat).
MODEL_UTAMA = os.environ.get("AIARAF_MODEL_ONLINE", "")
MODEL_CADANGAN = [
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-flash-latest",
]

CONFIG_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "AIAlAraf")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

_siap_cache = {"waktu": 0.0, "nilai": False}
_KUNCI = {"nilai": None}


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
        return "".join(p.get("text", "") for p in bagian).strip()
    except (KeyError, IndexError, TypeError):
        return ""


def _pesan_error(e):
    try:
        isi = e.read().decode("utf-8", "replace")
        return json.loads(isi).get("error", {}).get("message", isi[:200])
    except Exception:
        return str(e)


# ------------------------------------------------------------------------------
# API
# ------------------------------------------------------------------------------
def siap(segarkan=False, timeout=4):
    """True bila kunci ada dan server menjawab. Hasil di-cache 60 detik."""
    if not api_key():
        return False
    if not segarkan and time.time() - _siap_cache["waktu"] < 60:
        return _siap_cache["nilai"]
    nilai = False
    try:
        req = urllib.request.Request(f"{BASE}/models", headers={"x-goog-api-key": api_key()})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            nilai = bool(json.loads(r.read().decode("utf-8")).get("models"))
    except Exception:
        nilai = False
    _siap_cache.update(waktu=time.time(), nilai=nilai)
    return nilai


def daftar_model():
    try:
        req = urllib.request.Request(f"{BASE}/models", headers={"x-goog-api-key": api_key()})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
        return [m["name"].split("/")[-1] for m in data.get("models", [])]
    except Exception:
        return []


def tanya(sistem, pesan, model=None, max_token=1024, temperature=0.4, timeout=45):
    """Kirim satu pertanyaan; otomatis mencoba model cadangan bila model utama sibuk."""
    urutan = [model] if model else ([MODEL_UTAMA] if MODEL_UTAMA else []) + MODEL_CADANGAN
    payload = {
        "system_instruction": {"parts": [{"text": sistem}]} if sistem else None,
        "contents": [{"role": "user", "parts": [{"text": pesan}]}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": max_token},
    }
    if not payload["system_instruction"]:
        payload.pop("system_instruction")
    galat = ""
    for m in urutan:
        try:
            hasil = _ambil_teks(_post(m, payload, timeout=timeout))
            if hasil:
                return hasil
        except urllib.error.HTTPError as e:
            galat = _pesan_error(e)
            if e.code in (404, 429, 503):
                continue
            break
        except Exception as e:
            galat = str(e)
            continue
    raise RuntimeError(galat or "Tidak ada model online yang menjawab.")


def terjemah(teks, arah="ar-id", timeout=45):
    """Terjemahan daring. Diuji ~0,7 detik untuk satu kalimat, mutu jauh di atas model lokal 3B."""
    if arah == "id-ar":
        sistem = ("Kamu penerjemah Indonesia-Arab. Balas HANYA hasil terjemahan Arab, "
                  "tanpa penjelasan, tanpa tanda kutip.")
    else:
        sistem = ("Kamu penerjemah Arab-Indonesia. Balas HANYA hasil terjemahan Indonesia, "
                  "tanpa penjelasan, tanpa tanda kutip, tanpa menyalin teks Arab.")
    return tanya(sistem, teks, max_token=min(4096, 200 + len(teks)), temperature=0.1, timeout=timeout)


def cek_kunci():
    """Untuk tombol 'Uji kunci' di aplikasi."""
    if not api_key():
        return False, "Kunci API belum diatur."
    try:
        req = urllib.request.Request(f"{BASE}/models", headers={"x-goog-api-key": api_key()})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8"))
        return True, f"{len(data.get('models', []))} model tersedia."
    except urllib.error.HTTPError as e:
        return False, _pesan_error(e)
    except Exception as e:
        return False, str(e)
