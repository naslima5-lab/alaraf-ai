# -*- coding: utf-8 -*-
"""
terjemah.py — penerjemahan Arab -> Indonesia yang jauh lebih baik daripada
"lempar seluruh teks ke model 3B sekaligus".

Kenapa perlu modul ini:
Uji langsung di laptop Anda (qwen2.5:3b) untuk hadis niat menghasilkan kata
ngawur seperti "Rasyidul Allah syahsyah", "hanyutannya hujatan", "perjamahannya".
Model 3B memang terlalu kecil untuk bahasa Arab. Modul ini memperbaikinya dengan:
  1. Memakai model yang lebih besar khusus terjemahan (bawaan: qwen2.5:7b).
  2. Memecah teks per kalimat/paragraf agar model tidak kehilangan alur.
  3. Menyuntikkan glosarium istilah syariat supaya padanannya konsisten.
  4. Memeriksa hasil: sisa huruf Arab, rasio panjang, dan istilah yang belum diterjemahkan.
  5. Cache per kalimat, jadi teks yang sama tidak diterjemahkan dua kali.

Pemakaian:
    from terjemah import terjemah_teks, periksa_terjemahan
    hasil, laporan = terjemah_teks(teks_arab, on_progress=print)
"""

import os
import re
import json
import time
import hashlib
import logging
import threading
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

OLLAMA_BASE = "http://localhost:11434"
MODEL_TERJEMAH = "qwen2.5:7b"        # 7b jauh lebih akurat untuk Arab; 3b hanya untuk obrolan
MODEL_CADANGAN = "qwen2.5:3b"
NUM_CTX = 2048
KEEP_ALIVE = "30m"
CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "AIAlAraf")

# ------------------------------------------------------------------------------
# Glosarium: padanan tetap agar istilah tidak berubah-ubah antar kalimat
# ------------------------------------------------------------------------------
GLOSARIUM = {
    "النية": "niat", "نوى": "berniat", "هجرة": "hijrah", "أمير المؤمنين": "Amirul Mukminin",
    "رضي الله عنه": "radhiyallahu 'anhu", "رضي الله عنها": "radhiyallahu 'anha",
    "صلى الله عليه وسلم": "shallallahu 'alaihi wa sallam", "رحمه الله": "rahimahullah",
    "رواه البخاري": "diriwayatkan oleh Bukhari", "رواه مسلم": "diriwayatkan oleh Muslim",
    "الحديث": "hadis", "السنة": "sunah", "القرآن": "Al-Qur'an", "الآية": "ayat",
    "التفسير": "tafsir", "الفقه": "fikih", "أصول الفقه": "ushul fikih", "الفتوى": "fatwa",
    "الإجماع": "ijmak", "القياس": "kias", "الاجتهاد": "ijtihad", "المذهب": "mazhab",
    "الإسناد": "sanad", "المتن": "matan", "الراوي": "perawi", "الصحابة": "para sahabat",
    "التابعين": "tabiin", "الإمام": "imam", "الشيخ": "syekh", "الطالب": "penuntut ilmu",
    "العلم": "ilmu", "العمل": "amal", "الإخلاص": "keikhlasan", "العبادة": "ibadah",
    "الصلاة": "salat", "الزكاة": "zakat", "الصيام": "puasa", "الحج": "haji",
    "الدنيا": "dunia", "الآخرة": "akhirat", "الجنة": "surga", "النار": "neraka",
    "التقوى": "takwa", "الذكر": "zikir", "الدعاء": "doa", "التوبة": "tobat",
    "المرأة": "perempuan", "النساء": "perempuan-perempuan", "الرجل": "laki-laki",
    "النكاح": "pernikahan", "الطلاق": "talak", "الميراث": "warisan",
    "البيع": "jual beli", "الربا": "riba", "الوقف": "wakaf", "الوصية": "wasiat",
}

_PERINTAH = (
    "Kamu penerjemah Arab-Indonesia. Terjemahkan teks pengguna ke Bahasa Indonesia baku, "
    "lengkap, tanpa menambah atau mengurangi isi, tanpa penjelasan tambahan."
)

_PERINTAH_ID_AR = (
    "Kamu penerjemah Indonesia-Arab. Terjemahkan teks pengguna ke Bahasa Arab baku, "
    "lengkap, tanpa penjelasan tambahan."
)

try:
    import kamus_fiqh
except Exception:
    kamus_fiqh = None


def _blok_kamus(teks):
    """Blok glosarium + tips nahwu dari kamus fiqh (kosong bila data tak ada)."""
    if kamus_fiqh is None:
        return ""
    if not _ARAB.search(str(teks or "")):
        return ""
    try:
        if not kamus_fiqh.siap():
            return ""
        bagian = []
        istilah = kamus_fiqh.blok_istilah(teks, maks=12)
        if istilah:
            bagian.append("WAJIB pakai padanan istilah berikut (jangan diterjemahkan lain):\n" + istilah)
        nahwu = kamus_fiqh.blok_nahwu(teks, maks_inti=1, maks_aturan=2, ringkas=True)
        if nahwu:
            bagian.append("Perhatikan struktur kalimat berikut:\n" + nahwu)
        return "\n\n".join(bagian)
    except Exception:
        return ""

_KALIMAT = re.compile(r"[^\n.!?؟۔]+[.!?؟۔]?")
_ARAB = re.compile(r"[\u0600-\u06FF]")
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_VERSI_PROMPT = "5"   # naikkan bila aturan prompt berubah agar cache lama tidak terpakai


# ------------------------------------------------------------------------------
# Deteksi & pemecahan
# ------------------------------------------------------------------------------
def skor_arab(teks):
    """0.0 (bukan Arab) .. 1.0 (seluruhnya Arab)."""
    huruf = [c for c in str(teks) if c.isalpha()]
    if not huruf:
        return 0.0
    return sum(1 for c in huruf if _ARAB.match(c)) / len(huruf)


def pecah_kalimat(teks):
    return [k.strip() for k in _KALIMAT.findall(str(teks)) if k.strip()]


def _kelompokkan(kalimat, maks=900):
    """Gabungkan kalimat menjadi potongan <= maks karakter, tanpa memotong kalimat."""
    buf, hasil = "", []
    for k in kalimat:
        if buf and len(buf) + len(k) + 1 > maks:
            hasil.append(buf)
            buf = k
        else:
            buf = (buf + " " + k).strip()
    if buf:
        hasil.append(buf)
    return hasil


def _cache_file():
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, "terjemah_cache.json")


def _muat_cache():
    global _CACHE
    if _CACHE:
        return
    try:
        with open(_cache_file(), "r", encoding="utf-8") as f:
            isi = json.load(f)
        if isinstance(isi, dict):
            _CACHE = isi
    except Exception:
        _CACHE = {}


def _simpan_cache():
    try:
        tmp = _cache_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_CACHE, f, ensure_ascii=False)
        os.replace(tmp, _cache_file())
    except Exception:
        pass


def _kunci(model, teks):
    return hashlib.sha1((model + "\x00" + teks).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------
# Inti: panggil model
# ------------------------------------------------------------------------------
class OllamaTidakTersedia(ConnectionError):
    """Ollama tidak bisa dihubungi (mati, port salah, atau model belum ada).

    Dibedakan dari galat lain supaya lapisan atas bisa menampilkan pesan ramah
    tanpa membocorkan teks teknis `urlopen`/WinError ke pengguna (B4).
    """

    def __init__(self, pesan, alamat="", sebab=None):
        super().__init__(pesan)
        self.alamat = alamat
        self.sebab = sebab


def _chat(model, pesan, num_predict=None, temperature=0.15, timeout=900):
    # Nilai dapat diperkecil lewat lingkungan untuk uji cepat di CPU lambat.
    if num_predict is None:
        num_predict = int(os.environ.get("ALARAF_NUM_PREDICT", "700"))
    payload = {
        "model": model, "messages": pesan, "stream": False, "keep_alive": KEEP_ALIVE,
        "options": {"num_ctx": NUM_CTX, "num_predict": num_predict,
                    "num_thread": max(2, (os.cpu_count() or 4) // 2),
                    "temperature": temperature, "top_p": 0.9, "repeat_penalty": 1.05},
    }
    req = urllib.request.Request(
        OLLAMA_BASE + "/api/chat", data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data.get("message", {}).get("content", "").strip()
    except urllib.error.URLError as e:
        sebab = getattr(e, "reason", e)
        raise OllamaTidakTersedia(
            "Ollama tidak aktif di " + str(OLLAMA_BASE) +
            ". Jalankan Ollama lalu coba lagi (menu Terjemah > Cek Ollama).",
            alamat=OLLAMA_BASE, sebab=sebab) from e
    except TimeoutError as e:
        raise OllamaTidakTersedia(
            "Ollama tidak menjawab dalam batas waktu. Model mungkin terlalu besar "
            "untuk RAM/CPU laptop ini.", alamat=OLLAMA_BASE, sebab=e) from e
    except (json.JSONDecodeError, KeyError) as e:
        raise OllamaTidakTersedia(
            "Jawaban Ollama tidak bisa dibaca (format tidak dikenal).",
            alamat=OLLAMA_BASE, sebab=e) from e


def terjemah_potongan(teks, model=MODEL_TERJEMAH, terjemah_ulang=False, arah="ar-id"):
    """Terjemahkan satu potongan (<= ~900 karakter). Hasil di-cache per potongan."""
    _muat_cache()
    kunci = _kunci(model + "|" + arah + "|" + _VERSI_PROMPT, teks)
    if not terjemah_ulang:
        with _CACHE_LOCK:
            hasil = _CACHE.get(kunci)
        if hasil:
            return hasil
    sistem = _PERINTAH_ID_AR if arah == "id-ar" else _PERINTAH
    if arah != "id-ar":
        tambahan_kamus = _blok_kamus(teks)
        if tambahan_kamus:
            sistem = sistem + "\n\n" + tambahan_kamus
    pesan = [{"role": "system", "content": sistem}, {"role": "user", "content": teks}]
    hasil = rapikan_istilah(_chat(model, pesan))
    # Jaga-jaga: model kecil kadang menyalin teks Arab. Ulangi sekali tanpa sampling.
    if arah == "ar-id" and hasil and skor_arab(hasil) > 0.3:
        hasil = rapikan_istilah(_chat(model, pesan, temperature=0.0))
    if hasil:
        with _CACHE_LOCK:
            _CACHE[kunci] = hasil
        _simpan_cache()
    return hasil


def terjemah_teks(teks, model=MODEL_TERJEMAH, on_progress=None, terjemah_ulang=False,
                  arah=None):
    """Terjemahkan teks Arab panjang, paragraf demi paragraf.

    Mengembalikan (hasil_terjemahan, laporan) dengan laporan berupa dict berisi
    jumlah potongan, detik, dan hasil pemeriksaan kualitas.
    """
    teks = str(teks).strip()
    if not teks:
        return "", {"potongan": 0, "detik": 0.0, "peringatan": ["Teks kosong."]}
    mulai = time.time()
    arah = arah or ("ar-id" if skor_arab(teks) >= 0.05 else "id-ar")
    paragraf = [p.strip() for p in re.split(r"\n\s*\n", teks) if p.strip()]
    if not paragraf:
        paragraf = [teks]
    tugas = []                       # (indeks_paragraf, potongan)
    for i, p in enumerate(paragraf):
        for potong in _kelompokkan(pecah_kalimat(p) or [p]):
            tugas.append((i, potong))
    hasil_paragraf = [[] for _ in paragraf]
    for nomor, (i, potong) in enumerate(tugas, 1):
        if on_progress:
            on_progress(nomor, len(tugas))
        hasil = terjemah_potongan(potong, model=model, terjemah_ulang=terjemah_ulang, arah=arah)
        hasil_paragraf[i].append(hasil or potong)
    akhir = "\n\n".join(" ".join(bagian) for bagian in hasil_paragraf if bagian)
    laporan = periksa_terjemahan(teks, akhir)
    laporan["potongan"] = len(tugas)
    laporan["detik"] = round(time.time() - mulai, 1)
    laporan["model"] = model
    laporan["arah"] = arah
    return akhir, laporan


def terjemah_teks_aman(teks, model=None, on_progress=None, terjemah_ulang=False, arah=None):
    """Versi `terjemah_teks` yang TIDAK pernah melempar exception ke GUI.

    Mengembalikan dict:
        {"ok": bool, "hasil": str, "pesan": str, "laporan": dict, "jenis": str}

    `jenis` = "ok" | "kosong" | "ollama_mati" | "galat". Jalur ini dipakai
    agen_v4 supaya Ollama yang mati menghasilkan pesan ramah, bukan crash (B4).
    """
    model = model or MODEL_TERJEMAH
    try:
        hasil, laporan = terjemah_teks(teks, model=model, on_progress=on_progress,
                                      terjemah_ulang=terjemah_ulang, arah=arah)
    except OllamaTidakTersedia as e:
        return {"ok": False, "hasil": "", "pesan": str(e), "laporan": {},
                "jenis": "ollama_mati", "alamat": e.alamat}
    except Exception as e:                      # noqa: BLE001 - batas terluar GUI
        log.exception("terjemah gagal tak terduga")
        return {"ok": False, "hasil": "",
                "pesan": "Terjemahan gagal: " + type(e).__name__ + " - " + str(e),
                "laporan": {}, "jenis": "galat"}
    if not (hasil or "").strip():
        return {"ok": False, "hasil": "", "pesan": "Model tidak menghasilkan terjemahan.",
                "laporan": laporan, "jenis": "kosong"}
    return {"ok": True, "hasil": hasil, "pesan": "", "laporan": laporan, "jenis": "ok"}


# ------------------------------------------------------------------------------
# Pemeriksaan kualitas
# ------------------------------------------------------------------------------
_ARTEFAK = {
    "shallallahu 'alaihi wa sallam": ["SAW", "saw.", "S.A.W"],
    "radhiyallahu 'anhu": ["RA", "ra.", "R.A"],
}


_KOREKSI = {
    r"\bkejahilhan\b": "kebodohan",
    r"\bkejahilan\b": "kebodohan",
    r"\bmemilihkan baginya\b": "menunjukkan kepadanya",
    r"\bdiambl\b": "diambil",
    r"\bterjemahn\b": "terjemahan",
}


def rapikan_istilah(teks):
    t = str(teks)
    t = re.sub(r"^(berikut (adalah )?terjemahannya?:?|hasil terjemahan:?)\s*", "", t, flags=re.I)
    t = re.sub(r"\bSAW\b", "shallallahu 'alaihi wa sallam", t)
    t = re.sub(r"\bSWT\b", "subhanahu wa ta'ala", t)
    for pola, ganti in _KOREKSI.items():
        t = re.sub(pola, ganti, t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


def periksa_terjemahan(asli, hasil):
    """Deteksi masalah yang paling sering muncul dari model kecil."""
    peringatan = []
    sisa = len(_ARAB.findall(hasil))
    if sisa > 10 and skor_arab(hasil) > 0.15:
        peringatan.append(f"Masih ada {sisa} huruf Arab pada hasil — sebagian teks belum diterjemahkan.")
    rasio = (len(hasil) / len(asli)) if asli else 0
    if rasio and rasio < 0.55:
        peringatan.append("Hasil jauh lebih pendek dari aslinya; kemungkinan ada bagian yang terlewat.")
    if rasio > 2.4:
        peringatan.append("Hasil jauh lebih panjang dari aslinya; kemungkinan model menambah penjelasan.")
    for istilah, varian in _ARTEFAK.items():
        for v in varian:
            if re.search(rf"\b{re.escape(v)}\b", hasil):
                peringatan.append(f"Singkatan '{v}' sebaiknya ditulis lengkap: {istilah}.")
                break
    if kamus_fiqh is not None:
        try:
            hilang = []
            for e in kamus_fiqh.cari_istilah(asli, maks=12):
                padanan = (e.get("id_text") or "").strip()
                inti = re.split(r"[ (/,;]", padanan)[0].strip().lower()
                if len(inti) < 3:
                    continue
                if inti not in hasil.lower():
                    hilang.append(padanan)
            if hilang:
                peringatan.append("Istilah glosarium belum muncul: " + ", ".join(hilang[:4]) + ".")
        except Exception:
            pass
    return {"peringatan": peringatan, "sisa_arab": sisa, "rasio_panjang": round(rasio, 2)}


def terjemah_balik(hasil_indonesia, model=MODEL_TERJEMAH):
    """Terjemahkan balik ke Arab untuk mengecek apakah maknanya masih sama.
    Dipakai hanya untuk sampel, karena menggandakan waktu proses."""
    sistem = ("Kamu penerjemah Indonesia-Arab. Terjemahkan teks ke Bahasa Arab baku, "
              "tanpa penjelasan tambahan.")
    return _chat(model, [{"role": "system", "content": sistem},
                         {"role": "user", "content": hasil_indonesia}])


def model_tersedia():
    """Daftar model yang benar-benar ada di Ollama lokal."""
    try:
        with urllib.request.urlopen(OLLAMA_BASE + "/api/tags", timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
        return [m.get("name", "") for m in data.get("models", [])]
    except Exception:
        return []


def pilih_model():
    """Pakai 7b bila ada (akurasi), selain itu 3b (kecepatan)."""
    ada = model_tersedia()
    for calon in (MODEL_TERJEMAH, MODEL_CADANGAN):
        if any(m == calon or m.startswith(calon + ":") for m in ada):
            return calon
    return MODEL_TERJEMAH
