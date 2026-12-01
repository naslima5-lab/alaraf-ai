# -*- coding: utf-8 -*-
"""
al_araf_upgrade.py — peningkatan performa + perbaikan bug untuk AI Al Araf (agen.py)

CARA PAKAI (2 langkah, tanpa mengubah alur program):
1. Simpan file ini di folder yang sama dengan agen.py.
2. Di bagian atas agen.py, setelah blok import, tambahkan:

       from upgrade import (cari_kitab, potongan_referensi, jumlah_halaman_kitab,
                            llm_stream, simpan_ke_pdf, buat_gambar_ai, IndeksReferensi)

   Nama fungsinya sama, jadi semua pemanggilan di agen.py otomatis memakai versi ini.
   Kalau ingin kembali ke versi lama, cukup hapus baris import itu.

Semua fungsi di sini punya tanda tangan (signature) yang sama dengan versi di agen.py,
kecuali buat_gambar_ai() yang merupakan fungsi BARU (generate gambar betulan via ComfyUI).
"""

import os
import re
import json
import time
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request

# ==============================================================================
# KONFIGURASI (samakan dengan agen.py bila Anda memindahkan foldernya)
# ==============================================================================
USER_HOME = os.path.expanduser("~")
SYAMILAH_ROOT = r"C:\shamela"
MASTER_DB = os.path.join(SYAMILAH_ROOT, r"data\database\master.db")
BOOK_DIR = os.path.join(SYAMILAH_ROOT, r"data\database\book")
FOLDER_REFERENSI = os.path.join(USER_HOME, "Referensi")
CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or USER_HOME, "AIAlAraf")

OLLAMA_BASE = "http://localhost:11434"
MODEL = "qwen2.5:3b"
NUM_CTX = 2048
KEEP_ALIVE = "30m"

try:
    import psutil
    JUMLAH_CORE = psutil.cpu_count(logical=False) or 2
except ImportError:
    JUMLAH_CORE = max(2, (os.cpu_count() or 4) // 2)

# ALIAS_KITAB — salin dari agen.py bila Anda menambah entri di sana.
ALIAS_KITAB = {
    "riyadhus shalihin": "رياض الصالحين", "riyadhus salihin": "رياض الصالحين",
    "riyadush shalihin": "رياض الصالحين",
    "ihya ulumuddin": "إحياء علوم الدين", "ihya ulumiddin": "إحياء علوم الدين",
    "adabul mufrad": "الأدب المفرد", "adab al mufrad": "الأدب المفرد",
    "talimul mutaallim": "تعليم المتعلم", "talim mutaallim": "تعليم المتعلم",
    "bulughul maram": "بلوغ المرام", "arbain nawawi": "الأربعين النووية",
    "fathul bari": "فتح الباري", "shahih bukhari": "صحيح البخاري",
    "shahih muslim": "صحيح مسلم", "tafsir jalalain": "تفسير الجلالين",
    "tafsir ibnu katsir": "تفسير القرآن العظيم", "fathul qarib": "فتح القريب",
    "safinatun naja": "سفينة النجاة", "kifayatul akhyar": "كفاية الأخيار",
    "bidayatul mujtahid": "بداية المجتهد", "alfiyah": "ألفية ابن مالك",
    "nawawi": "النووي", "ghazali": "الغزالي", "ibnu taimiyah": "ابن تيمية",
    "ibnu taimiyyah": "ابن تيمية", "ibnu qayyim": "ابن القيم",
    "ibnu hajar": "ابن حجر", "bukhari": "البخاري",
}

STOP_WORDS = {
    "tolong", "buatkan", "tulisan", "halaman", "word", "pdf", "gambar", "tentang",
    "dalam", "dari", "yang", "untuk", "dengan", "maktabah", "syamilah", "kitab",
    "buku", "rangkum", "terjemahkan", "bahasa", "arab", "indonesia", "sebuah",
    "macam", "berbagai", "khususnya", "referensi", "rujukan", "cari", "carikan",
    "file", "dokumen", "makalah", "buat", "satu", "lembar", "jadikan", "pengarang",
    "penulis", "saya", "istri", "suami", "dan", "atau", "ini", "itu", "agar",
    "supaya", "daftar", "temukan", "kitabnya", "bukunya",
}

_KATA_DIABAIKAN_ARAB = {"من", "في", "على", "عن", "الى", "إلى", "ال", "و", "او", "أو",
                        "هذا", "هذه", "ذلك", "التي", "الذي", "ما", "لا", "باب", "كتاب"}


# ==============================================================================
# 0. NORMALISASI (dengan cache — dipakai jutaan kali saat indeks dibangun)
# ==============================================================================
_NORM_CACHE = {}
_NORM_LOCK = threading.Lock()


def normal(teks):
    t = str(teks)
    hasil = _NORM_CACHE.get(t)
    if hasil is not None:
        return hasil
    hasil = re.sub(r"[\u064B-\u065F\u0670\u0640]", "", t)
    hasil = re.sub(r"[أإآٱ]", "ا", hasil)
    hasil = hasil.replace("ى", "ي").replace("ة", "ه").lower()
    with _NORM_LOCK:
        if len(_NORM_CACHE) > 300_000:
            _NORM_CACHE.clear()
        _NORM_CACHE[t] = hasil
    return hasil


def _tanpa_al(kata):
    """'الصلاة' -> 'صلاة' supaya pencarian tidak terpaku pada kata sandang."""
    return kata[2:] if kata.startswith("ال") and len(kata) > 4 else kata


def _token(teks):
    """Ambil kata bermakna (>=3 huruf) dari teks yang sudah dinormalisasi."""
    return [w for w in re.split(r"[^0-9a-z\u0600-\u06FF]+", normal(teks)) if len(w) >= 3]


def ekstrak_kunci(perintah, maks=5):
    kata = [w for w in re.split(r"[^0-9a-zA-Z\u0600-\u06FF]+", str(perintah).lower())]
    return [normal(w) for w in kata if len(w) > 2 and w not in STOP_WORDS][:maks]


def kunci_arab_syamilah(perintah):
    """Frasa Arab untuk mencari judul/pengarang: alias Latin + kata Arab yang diketik."""
    t = str(perintah).lower()
    t_rapi = re.sub(r"['’`\-]", "", t)
    frasa = []
    for latin, arab in ALIAS_KITAB.items():
        if re.sub(r"['’`\-]", "", latin) in t_rapi:
            frasa.append(normal(arab))
    for w in str(perintah).split():
        w2 = re.sub(r"[^\u0600-\u06FF]", "", w)
        if len(w2) > 2:
            frasa.append(normal(w2))
    unik = []
    for f in frasa:
        if f and f not in unik and f not in _KATA_DIABAIKAN_ARAB:
            unik.append(f)
    return unik


# ==============================================================================
# 1. PENCARIAN KITAB — indeks di memori + cache disk + cache jumlah halaman
# ==============================================================================
_KITAB_DATA = None
_KITAB_LOCK = threading.Lock()
_HALAMAN_CACHE = {}


def _versi_master():
    try:
        st = os.stat(MASTER_DB)
        return f"{st.st_mtime_ns}_{st.st_size}"
    except OSError:
        return ""


def _cache_kitab_path():
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, "kitab_index.json")


def _bangun_kitab():
    """Baca master.db sekali, simpan bentuk ringkas + string yang sudah dinormalisasi."""
    daftar = []
    if not os.path.exists(MASTER_DB):
        return {"versi": "", "kitab": []}
    kon = sqlite3.connect("file:" + MASTER_DB.replace("\\", "/") + "?mode=ro", uri=True)
    try:
        rows = kon.execute(
            "SELECT b.book_id, b.book_name, IFNULL(a.author_name,''), a.death_number, "
            "IFNULL(c.category_name,'') FROM book b "
            "LEFT JOIN author a ON a.author_id=b.main_author "
            "LEFT JOIN category c ON c.category_id=b.book_category"
        ).fetchall()
    finally:
        kon.close()
    for bid, judul, pengarang, wafat, kat in rows:
        judul = judul or ""
        pengarang = pengarang or ""
        daftar.append({
            "id": bid, "judul": judul, "pengarang": pengarang,
            "wafat": wafat if isinstance(wafat, int) else None, "kat": kat or "",
            "j": normal(judul), "p": normal(pengarang),
            "g": normal(judul + " " + pengarang),
        })
    return {"versi": _versi_master(), "kitab": daftar}


def _kitab_bawaan():
    """Daftar kitab yang ikut dikemas (dipakai saat C:\\shamela tidak ada,
    misalnya ketika aplikasi berjalan di server cloud)."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kitab_index.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("kitab"):
            data["versi"] = "bawaan"
            return data
    except Exception:
        pass
    return None


def muat_kitab():
    """Kembalikan struktur {"versi":..., "kitab":[...]} — dibaca dari cache bila masih valid."""
    global _KITAB_DATA
    if _KITAB_DATA is not None:
        return _KITAB_DATA
    with _KITAB_LOCK:
        if _KITAB_DATA is not None:
            return _KITAB_DATA
        path = _cache_kitab_path()
        versi = _versi_master()
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("versi") == versi and data.get("kitab"):
                    _KITAB_DATA = data
                    return data
            except Exception:
                pass
        if not os.path.exists(MASTER_DB):
            bawaan = _kitab_bawaan()
            if bawaan:
                _KITAB_DATA = bawaan
                return bawaan
        data = _bangun_kitab()
        _KITAB_DATA = data
        if data["kitab"]:
            try:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp, path)
            except Exception:
                pass
        return data


def jumlah_halaman_kitab(book_id):
    """Jumlah halaman per kitab — di-cache supaya tidak membuka DB berulang kali."""
    if book_id in _HALAMAN_CACHE:
        return _HALAMAN_CACHE[book_id]
    hasil = None
    p = os.path.join(BOOK_DIR, str(book_id % 1000), f"{book_id}.db")
    if os.path.exists(p):
        try:
            kon = sqlite3.connect("file:" + p.replace("\\", "/") + "?mode=ro", uri=True)
            try:
                hasil = kon.execute("SELECT COUNT(*) FROM page").fetchone()[0]
            finally:
                kon.close()
        except Exception:
            hasil = None
    _HALAMAN_CACHE[book_id] = hasil
    return hasil


def cari_kitab(perintah, maks=8):
    """Skor: cocok di judul > pengarang > gabungan; frasa panjang diberi bobot lebih besar."""
    frasa = [f for f in kunci_arab_syamilah(perintah) if len(f) >= 2]
    if not frasa:
        return []
    data = muat_kitab()
    kandidat = []
    for rec in data["kitab"]:
        skor = 0.0
        for f in frasa:
            bobot = 1.0 + min(len(f), 10) / 5.0
            if f in rec["j"]:
                skor += 6.0 * bobot
            elif f in rec["p"]:
                skor += 2.0 * bobot
            elif f in rec["g"]:
                skor += 1.0 * bobot
            else:
                kata = [w for w in f.split() if len(w) >= 3]
                if kata and all(_tanpa_al(w) in rec["g"] for w in kata):
                    skor += 0.8 * bobot
        if skor > 0:
            kandidat.append((skor, rec))
    kandidat.sort(key=lambda x: (-x[0], len(x[1]["judul"])))
    return [(r["id"], r["judul"], r["pengarang"], r["wafat"], r["kat"])
            for _, r in kandidat[:maks]]


def format_kitab(h):
    bid, judul, pengarang, wafat, kat = h
    bagian = [judul]
    if pengarang:
        w = f" (w. {wafat} H)" if isinstance(wafat, int) and wafat < 9999 else ""
        bagian.append(f"— {pengarang}{w}")
    if kat:
        bagian.append(f"• {kat}")
    hal = jumlah_halaman_kitab(bid)
    bagian.append(f"• ID {bid}" + (f" • {hal} halaman" if hal else ""))
    return " ".join(bagian)


# ==============================================================================
# 2. FOLDER REFERENSI — indeks terbalik (token -> potongan) + cache disk
# ==============================================================================
def _baca_teks(path, batas=200_000, halaman_pdf=80):
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".docx":
            from docx import Document
            return "\n".join(p.text for p in Document(path).paragraphs if p.text.strip())[:batas]
        if ext == ".pdf":
            from pypdf import PdfReader
            out, total = [], 0
            for page in PdfReader(path).pages[:halaman_pdf]:
                t = page.extract_text() or ""
                out.append(t)
                total += len(t)
                if total >= batas:
                    break
            return "\n".join(out)[:batas]
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(batas)
    except Exception:
        return ""


class IndeksReferensi:
    """Indeks terbalik untuk folder Referensi.

    Sekali bangun, pencarian hanya menyentuh potongan yang memang mengandung kata kunci,
    bukan seluruh isi folder. Hasil indeks disimpan di cache sehingga proses berikutnya
    tidak perlu membaca ulang file yang tidak berubah.
    """

    EKSTENSI = (".txt", ".md", ".docx", ".pdf")
    UKURAN_POTONG = 700
    LEBAR_POTONG = 800

    def __init__(self, folder=FOLDER_REFERENSI, cache_path=None):
        self.folder = folder
        self.cache_path = cache_path or os.path.join(CACHE_DIR, "referensi_index.json")
        self.lock = threading.Lock()
        self.data = {}       # path -> {"mtime": float, "size": int, "chunks": [teks, ...]}
        self.token = {}      # token -> [(path, idx_potongan), ...]
        self._muat_cache()
        self.segarkan()

    # ---------------------------------------------------------------- cache
    def _muat_cache(self):
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                isi = json.load(f)
            if isinstance(isi, dict):
                self.data = isi
        except Exception:
            self.data = {}

    def _simpan_cache(self):
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
            os.replace(tmp, self.cache_path)
        except Exception:
            pass

    # ---------------------------------------------------------------- bangun
    def segarkan(self):
        """Baca file baru/berubah saja, lalu perbarui indeks token."""
        if not os.path.isdir(self.folder):
            return
        berubah = False
        for root, _, files in os.walk(self.folder):
            for nama in files:
                if not nama.lower().endswith(self.EKSTENSI):
                    continue
                p = os.path.join(root, nama)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                lama = self.data.get(p)
                if lama and lama.get("mtime") == st.st_mtime and lama.get("size") == st.st_size:
                    continue
                teks = _baca_teks(p)
                if not teks.strip():
                    self.data.pop(p, None)
                    continue
                potongan = [teks[i:i + self.LEBAR_POTONG]
                            for i in range(0, len(teks), self.UKURAN_POTONG)]
                self.data[p] = {"mtime": st.st_mtime, "size": st.st_size, "chunks": potongan}
                berubah = True
        if berubah:
            self._simpan_cache()
        self._bangun_token()

    def _bangun_token(self):
        token = {}
        for p, rec in self.data.items():
            for i, potong in enumerate(rec.get("chunks", ())):
                for w in set(_token(potong)):
                    token.setdefault(w, []).append((p, i))
                    if w.startswith("ال") and len(w) > 4:
                        token.setdefault(w[2:], []).append((p, i))
        self.token = token

    # ---------------------------------------------------------------- cari
    def cari(self, kunci, maks=3, per_kunci=400):
        if not kunci or not self.token:
            return []
        skor = {}
        for k in kunci:
            for varian in {normal(k), normal(k)[2:] if normal(k).startswith("ال") else normal(k)}:
                for p, i in self.token.get(varian, ())[:per_kunci]:
                    skor[(p, i)] = skor.get((p, i), 0) + 1
        if not skor:
            return []
        hasil = []
        for (p, i), s in skor.items():
            chunks = self.data.get(p, {}).get("chunks", ())
            if i < len(chunks):
                hasil.append((s, os.path.basename(p), chunks[i]))
        hasil.sort(key=lambda x: (-x[0], x[1]))
        return hasil[:maks]


_INDEKS = None
_INDEKS_LOCK = threading.Lock()


def _indeks():
    global _INDEKS
    if _INDEKS is None:
        with _INDEKS_LOCK:
            if _INDEKS is None:
                _INDEKS = IndeksReferensi()
    return _INDEKS


def potongan_referensi(perintah, maks=3):
    """Cari potongan teks paling cocok di folder Referensi. Mengembalikan (info, teks)."""
    os.makedirs(FOLDER_REFERENSI, exist_ok=True)
    kunci = ekstrak_kunci(perintah)
    kunci += [k for k in kunci_arab_syamilah(perintah) if k not in kunci]
    if not kunci:
        return "", ""
    terpilih = _indeks().cari(kunci, maks)
    if not terpilih:
        return "", ""
    info = "Potongan dari folder Referensi:\n" + "\n".join(
        f"• {f} (kecocokan {s})" for s, f, _ in terpilih)
    teks = "\n\n".join(f"[{f}]\n{p}" for _, f, p in terpilih)[:1500]
    return info, teks


def ambil_referensi(perintah):
    bagian_info = []
    kitab = cari_kitab(perintah, 5)
    if kitab:
        bagian_info.append("Kitab terkait di Syamilah (hanya judul & pengarang):\n" +
                           "\n".join("• " + format_kitab(h) for h in kitab))
    info_ref, teks_ref = potongan_referensi(perintah)
    if info_ref:
        bagian_info.append(info_ref)
    return "\n".join(bagian_info), teks_ref


# ==============================================================================
# 3. OLLAMA — antrean cepat, batch lebih besar, statistik per tahap
# ==============================================================================
def _post(path, payload, timeout=900):
    req = urllib.request.Request(
        OLLAMA_BASE + path, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def llm_stream(messages, num_predict=500, temperature=0.4, on_token=None,
               stop_event=None, num_batch=512):
    """Sama seperti versi lama, tetapi num_batch 512 (lebih cepat di CPU) dan
    kesalahan koneksi dilempar sebagai ConnectionError yang jelas."""
    payload = {
        "model": MODEL, "messages": messages, "stream": True, "keep_alive": KEEP_ALIVE,
        "options": {"num_ctx": 1536, "num_predict": 450, "num_batch": num_batch,
                    "num_thread": JUMLAH_CORE, "temperature": 0.2, "top_p": 0.85,
                    "repeat_penalty": 1.3, "repeat_last_n": 128},
    }
    potongan, stat = [], {}
    ulang = {}
    try:
        with _post("/api/chat", payload, timeout=300) as resp:
            for raw in resp:
                if stop_event is not None and stop_event.is_set():
                    break
                raw = raw.strip()
                if not raw:
                    continue
                data = json.loads(raw.decode("utf-8"))
                t = data.get("message", {}).get("content", "")
                if t:
                    potongan.append(t)
                    if len(t) >= 40:
                        ulang[t] = ulang.get(t, 0) + 1
                        if ulang[t] > 2:
                            stat["looping"] = True
                            break
                    if on_token:
                        on_token(t)
                if data.get("done"):
                    ec, ed = data.get("eval_count", 0), data.get("eval_duration", 0)
                    stat["token"] = ec
                    if ed:
                        stat["tok_s"] = ec / (ed / 1e9)
    except urllib.error.URLError as e:
        raise ConnectionError(f"Ollama tidak merespons: {e}") from e
    return "".join(potongan), stat


# ==============================================================================
# 4. PDF — jangan lagi membuang huruf Arab
# ==============================================================================
def _ada_arab(teks):
    return bool(re.search(r"[\u0600-\u06FF]", teks))


def _siapkan_arab(teks):
    """Bentuk ulang huruf Arab agar tersambung + urutan kanan-ke-kiri."""
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(teks))
    except ImportError:
        return None


_FONT_ARAB = {}


def _font_arab():
    if "path" in _FONT_ARAB:
        return _FONT_ARAB["path"]
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    kandidat = [
        (r"C:\Windows\Fonts\trado.ttf", "TraditionalArabic"),
        (r"C:\Windows\Fonts\arabtype.ttf", "ArabicTypesetting"),
        (r"C:\Windows\Fonts\segoeui.ttf", "SegoeUI"),
    ]
    for path, nama in kandidat:
        if os.path.exists(path):
            try:
                pdfmetrics.registerFont(TTFont(nama, path))
                _FONT_ARAB["path"] = nama
                return nama
            except Exception:
                continue
    _FONT_ARAB["path"] = None
    return None


def simpan_ke_pdf(path_pdf, judul, teks):
    """Versi lama membuang semua karakter non-latin1 sehingga teks Arab hilang.
    Bila ada teks Arab dan reshaper tidak terpasang, simpan sebagai .docx agar
    tidak ada isi yang rusak."""
    if _ada_arab(teks) and _siapkan_arab("تجربة") is None:
        return simpan_ke_word(path_pdf.replace(".pdf", ".docx"), judul, teks)
    try:
        from xml.sax.saxutils import escape
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
        from reportlab.lib.units import cm
        st = getSampleStyleSheet()
        font_arab = _font_arab()
        if font_arab:
            from reportlab.lib.styles import ParagraphStyle
            gaya_arab = ParagraphStyle("arab", parent=st["BodyText"], fontName=font_arab,
                                       fontSize=14, leading=22, alignment=2)
        else:
            gaya_arab = st["BodyText"]
        isi = []
        if judul:
            isi += [Paragraph(escape(judul), st["Title"]), Spacer(1, 0.4 * cm)]
        for baris in str(teks).replace("**", "").split("\n"):
            b = baris.strip()
            if not b:
                continue
            if b.startswith("#"):
                isi.append(Paragraph(escape(b.lstrip("#").strip()), st["Heading2"]))
                continue
            if _ada_arab(b):
                siap = _siapkan_arab(b) or b
                isi.append(Paragraph(escape(siap), gaya_arab))
            else:
                isi.append(Paragraph(escape(b), st["BodyText"]))
        SimpleDocTemplate(path_pdf, pagesize=A4, leftMargin=2.2 * cm, rightMargin=2.2 * cm,
                          topMargin=2 * cm, bottomMargin=2 * cm).build(isi)
        return path_pdf
    except ImportError:
        return simpan_ke_word(path_pdf.replace(".pdf", ".docx"), judul, teks)


def simpan_ke_word(path_docx, judul, teks, pribadi=False):
    """Dipertahankan agar simpan_ke_pdf bisa jatuh ke Word tanpa import melingkar."""
    from docx import Document
    from docx.shared import Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    doc = Document()
    if judul and not pribadi:
        doc.add_heading(judul, level=0).alignment = WD_ALIGN_PARAGRAPH.CENTER
    bersih = str(teks).replace("```", "").replace("**", "").strip()
    for baris in bersih.split("\n"):
        b = baris.strip()
        if not b:
            continue
        if b.startswith("#"):
            doc.add_heading(b.lstrip("#").strip(), level=min(3, len(b) - len(b.lstrip("#"))))
        elif len(re.findall(r"[\u0600-\u06FF]", b)) > len(b) * 0.35:
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            r = p.add_run(b)
            r.font.name = "Traditional Arabic"
            r.font.size = Pt(16)
        else:
            p = doc.add_paragraph(b)
            if not pribadi:
                p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            p.paragraph_format.space_after = Pt(8)
            p.paragraph_format.line_spacing = 1.2
    doc.save(path_docx)
    return path_docx


# ==============================================================================
# 5. GAMBAR — generate betulan lewat ComfyUI lokal (bukan lagi poster teks)
# ==============================================================================
COMFY_BASE = "http://127.0.0.1:8188"


def comfy_siap(server=COMFY_BASE):
    try:
        with urllib.request.urlopen(server + "/system_stats", timeout=3):
            return True
    except Exception:
        return False


def _comfy_checkpoint(server=COMFY_BASE):
    """Ambil nama checkpoint pertama yang terpasang di ComfyUI."""
    try:
        with urllib.request.urlopen(server + "/object_info/CheckpointLoaderSimple", timeout=10) as r:
            info = json.loads(r.read().decode("utf-8"))
        opsi = info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
        return opsi[0] if opsi else None
    except Exception:
        return None


def buat_gambar_ai(prompt, path_png, negatif="", lebar=1024, tinggi=1024, seed=0,
                   langkah=25, server=COMFY_BASE, batas_detik=300):
    """Generate gambar dengan model difusi lokal melalui ComfyUI.

    Mengembalikan (path_png, pesan_error). pesan_error == "" berarti berhasil.
    Syarat: ComfyUI berjalan di 127.0.0.1:8188 dan sudah ada minimal satu checkpoint.
    """
    if not comfy_siap(server):
        return None, "ComfyUI belum berjalan di " + server
    ckpt = _comfy_checkpoint(server)
    if not ckpt:
        return None, "Tidak ada checkpoint di folder models\\checkpoints ComfyUI."
    graf = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "2": {"class_type": "CLIPTextEncode",
              "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode",
              "inputs": {"text": negatif, "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage",
              "inputs": {"width": int(lebar), "height": int(tinggi), "batch_size": 1}},
        "5": {"class_type": "KSampler",
              "inputs": {"seed": int(seed), "steps": int(langkah), "cfg": 7.0,
                         "sampler_name": "euler", "scheduler": "normal", "denoise": 1.0,
                         "model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0],
                         "latent_image": ["4", 0]}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage",
              "inputs": {"images": ["6", 0], "filename_prefix": "al_araf"}},
    }
    payload = json.dumps({"prompt": graf, "client_id": "al-araf"}).encode("utf-8")
    try:
        req = urllib.request.Request(server + "/prompt", data=payload,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            pid = json.loads(r.read().decode("utf-8"))["prompt_id"]
        mulai = time.time()
        while time.time() - mulai < batas_detik:
            time.sleep(1.0)
            with urllib.request.urlopen(server + f"/history/{pid}", timeout=15) as r:
                hist = json.loads(r.read().decode("utf-8"))
            if pid in hist:
                keluaran = hist[pid].get("outputs", {})
                for node in keluaran.values():
                    for img in node.get("images", []):
                        q = urllib.parse.urlencode({"filename": img["filename"],
                                                    "subfolder": img.get("subfolder", ""),
                                                    "type": img.get("type", "output")})
                        with urllib.request.urlopen(server + "/view?" + q, timeout=60) as f:
                            data = f.read()
                        with open(path_png, "wb") as out:
                            out.write(data)
                        return path_png, ""
        return None, "Melebihi batas waktu; gambar tidak selesai."
    except Exception as e:
        return None, f"Gagal: {e}"


# ==============================================================================
# 6. PERBAIKAN KECIL LAIN
# ==============================================================================
def judul_dokumen(perintah):
    """Versi lama hanya mengisi judul bila halaman > 1, dokumen 1 halaman jadi tanpa judul."""
    return re.sub(r"\s+", " ", str(perintah)).strip()[:70].capitalize()


def cari_kitab_siap(perintah):
    """Dipakai _jalur_kitab: True bila daftar kitab berhasil dibaca."""
    return bool(muat_kitab().get("kitab"))
