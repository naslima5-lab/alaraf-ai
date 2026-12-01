# -*- coding: utf-8 -*-
"""Basis data turats (kitab) dengan SQLite FTS5.

Modul mandiri: tidak mengubah aplikasi utama.
Dipakai lewat import: `import turats_db`.
"""
import os
import re
import logging
import sqlite3

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "al_araf_turats.db")
log = logging.getLogger(__name__)

KATEGORI = [
    "hadis", "tafsir", "fikih_syafii", "fikih_hanafi", "fikih_maliki",
    "fikih_hanbali", "fikih_syiah", "tauhid_asyari", "tauhid_maturidi",
    "tauhid_ahlulhadis", "tasawuf", "tarikh", "bahtsul_masail_nu",
    "fatwa_mui", "fatwa_muhammadiyah", "fatwa_darul_ifta",
]

HARAKAT = re.compile(r"[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")
PETA = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ئ": "ي", "ؤ": "و",
    "ة": "ه", "ۀ": "ه", "ک": "ك", "ی": "ي",
})


def normalisasi(teks):
    """Buang harakat dan seragamkan huruf untuk pencarian Arab."""
    if not teks:
        return ""
    t = str(teks)
    t = HARAKAT.sub("", t)
    t = t.translate(PETA)
    t = re.sub(r"[^\w\s\u0600-\u06FF]", " ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def buka(db=DB):
    k = sqlite3.connect(db)
    k.row_factory = sqlite3.Row
    return k


_KOLOM_FTS = ("teks_bersih", "terjemahan_id", "nama_kitab", "bab")


def _buat_tabel(k):
    k.executescript("""
        CREATE TABLE IF NOT EXISTS kitab_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kategori TEXT NOT NULL,
            nama_kitab TEXT NOT NULL,
            penulis TEXT,
            mazhab_aliran TEXT,
            jilid_halaman TEXT,
            bab TEXT,
            teks_arab TEXT,
            teks_bersih TEXT,
            terjemahan_id TEXT,
            sumber TEXT,
            url TEXT,
            dibuat TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_chunk_kategori ON kitab_chunks(kategori);
    """)


def _skema_fts(k):
    """Nama kolom tabel FTS yang ada sekarang (() bila belum ada)."""
    try:
        return tuple(b[1] for b in k.execute("PRAGMA table_info(kitab_fts)"))
    except sqlite3.DatabaseError:
        return ()


def _buat_fts(k):
    """Buat FTS5 + trigger sinkron (INSERT, UPDATE, DELETE).

    Yang diindeks HANYA `teks_bersih` (bentuk ternormalisasi). Alasannya diukur,
    bukan diduga: tokenizer unicode61 bawaan SQLite 3.45 memperlakukan harakat
    Arab sebagai PEMISAH kata, bukan diakritik, sehingga mengindeks teks
    berharakat menghasilkan token satu huruf ('ا','ل','ع'…) dan kueri wajar
    tidak pernah cocok. Karena itu semua kueri WAJIB lewat `cari_fts()` yang
    menormalkan lebih dulu (perbaikan B1).

    Trigger `kitab_au` menutup kebocoran indeks saat UPDATE — perbaikan B11.
    """
    k.executescript("""
        DROP TRIGGER IF EXISTS kitab_ai;
        DROP TRIGGER IF EXISTS kitab_ad;
        DROP TRIGGER IF EXISTS kitab_au;
        DROP TABLE IF EXISTS kitab_fts;
        CREATE VIRTUAL TABLE kitab_fts USING fts5(
            teks_bersih, terjemahan_id, nama_kitab, bab,
            content='kitab_chunks', content_rowid='id', tokenize='unicode61'
        );
        CREATE TRIGGER kitab_ai AFTER INSERT ON kitab_chunks BEGIN
            INSERT INTO kitab_fts(rowid, teks_bersih, terjemahan_id, nama_kitab, bab)
            VALUES (new.id, new.teks_bersih, new.terjemahan_id, new.nama_kitab, new.bab);
        END;
        CREATE TRIGGER kitab_ad AFTER DELETE ON kitab_chunks BEGIN
            INSERT INTO kitab_fts(kitab_fts, rowid, teks_bersih, terjemahan_id, nama_kitab, bab)
            VALUES ('delete', old.id, old.teks_bersih, old.terjemahan_id,
                    old.nama_kitab, old.bab);
        END;
        CREATE TRIGGER kitab_au AFTER UPDATE ON kitab_chunks BEGIN
            INSERT INTO kitab_fts(kitab_fts, rowid, teks_bersih, terjemahan_id, nama_kitab, bab)
            VALUES ('delete', old.id, old.teks_bersih, old.terjemahan_id,
                    old.nama_kitab, old.bab);
            INSERT INTO kitab_fts(rowid, teks_bersih, terjemahan_id, nama_kitab, bab)
            VALUES (new.id, new.teks_bersih, new.terjemahan_id, new.nama_kitab, new.bab);
        END;
    """)


def siapkan(db=DB):
    """Siapkan tabel + indeks FTS. Idempoten, dan memigrasi skema FTS lama.

    Skema FTS lama (hanya `teks_bersih`) dibuat ulang: data asli di
    `kitab_chunks` tidak disentuh, hanya indeksnya yang dibangun ulang.
    """
    k = buka(db)
    try:
        _buat_tabel(k)
        skema = _skema_fts(k)
        if skema != _KOLOM_FTS:
            _buat_fts(k)
            k.execute("INSERT INTO kitab_fts(kitab_fts) VALUES('rebuild')")
            k.commit()
        else:
            k.executescript("""
                CREATE TRIGGER IF NOT EXISTS kitab_ai AFTER INSERT ON kitab_chunks BEGIN
                    INSERT INTO kitab_fts(rowid, teks_bersih, terjemahan_id, nama_kitab, bab)
                    VALUES (new.id, new.teks_bersih, new.terjemahan_id, new.nama_kitab, new.bab);
                END;
                CREATE TRIGGER IF NOT EXISTS kitab_ad AFTER DELETE ON kitab_chunks BEGIN
                    INSERT INTO kitab_fts(kitab_fts, rowid, teks_bersih, terjemahan_id, nama_kitab, bab)
                    VALUES ('delete', old.id, old.teks_bersih, old.terjemahan_id,
                            old.nama_kitab, old.bab);
                END;
                CREATE TRIGGER IF NOT EXISTS kitab_au AFTER UPDATE ON kitab_chunks BEGIN
                    INSERT INTO kitab_fts(kitab_fts, rowid, teks_bersih, terjemahan_id, nama_kitab, bab)
                    VALUES ('delete', old.id, old.teks_bersih, old.terjemahan_id,
                            old.nama_kitab, old.bab);
                    INSERT INTO kitab_fts(rowid, teks_bersih, terjemahan_id, nama_kitab, bab)
                    VALUES (new.id, new.teks_bersih, new.terjemahan_id, new.nama_kitab, new.bab);
                END;
            """)
            k.commit()
    finally:
        k.close()
    return db


def tambah(kategori, nama_kitab, penulis="", mazhab="", jilid_halaman="", bab="",
           teks_arab="", terjemahan_id=None, sumber="", url="", db=DB):
    """Tambah satu potongan kitab. `terjemahan_id` = None berarti belum diterjemahkan.

    NULL dipakai khusus untuk "tidak ada terjemahan" — jangan diisi penanda
    seperti "impor HF" (itu yang membuat DB tampak punya terjemahan; lihat T1).
    """
    if kategori not in KATEGORI:
        raise ValueError("kategori tidak dikenal: " + kategori)
    bersih = normalisasi(teks_arab)
    k = buka(db)
    k.execute("""INSERT INTO kitab_chunks
                 (kategori, nama_kitab, penulis, mazhab_aliran, jilid_halaman, bab,
                  teks_arab, teks_bersih, terjemahan_id, sumber, url)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
              (kategori, nama_kitab, penulis, mazhab, jilid_halaman, bab,
               teks_arab, bersih, terjemahan_id, sumber, url))
    k.commit()
    k.close()


EJAAN = {"shalat": "salat", "sholat": "salat", "sholat": "salat", "jum'at": "jumat",
         "jumaat": "jumat", "wudhu": "wudu", "wudlhu": "wudu", "zakat": "zakat",
         "hadits": "hadis", "hadist": "hadis", "qur'an": "quran", "al-qur'an": "quran"}


def _kata_kunci(teks):
    t = normalisasi(teks).lower()
    for a, b in EJAAN.items():
        t = t.replace(a, b)
    return [w for w in re.findall(r"\w+", t) if len(w) > 2]


KAMUS_ID_AR = {
    "sabar": ["صبر"], "cinta": ["محبة", "مودة"], "rezeki": ["رزق"], "rizki": ["رزق"],
    "salat": ["صلاة"], "shalat": ["صلاة"], "zakat": ["زكاة"], "puasa": ["صوم"],
    "haji": ["حج"], "wudu": ["وضوء"], "nikah": ["نكاح"], "talak": ["طلاق"],
    "waris": ["ميراث"], "riba": ["ربا"], "jual beli": ["بيع"], "hudud": ["حدود"],
    "iman": ["إيمان"], "tauhid": ["توحيد"], "doa": ["دعاء"], "istighfar": ["استغفار"],
    "orang tua": ["والدين"], "sedekah": ["صدقة"], "hutang": ["دين"], "makanan": ["طعام"],
    "haram": ["حرام"], "halal": ["حلال"], "bidah": ["بدعة"], "sunnah": ["سنة"],
    "tobat": ["توبة"], "syukur": ["شكر"], "tawakal": ["توكل"], "jihad": ["جهاد"],
    "ilmu": ["علم"], "adab": ["أدب"], "akhlak": ["أخلاق"], "kiamat": ["قيامة"],
    "surga": ["جنة"], "neraka": ["نار"], "malaikat": ["ملائكة"], "quran": ["قرآن"],
    "hadis": ["حديث"], "tafsir": ["تفسير"], "puasa": ["صوم"], "haji": ["حج"],
}


def kata_kunci(teks):
    """Ambil kata kunci pencarian dari pertanyaan Indonesia/Arab.

    Teks Arab SELALU dinormalkan di sini: tokenizer FTS tidak mengenal harakat
    sebagai diakritik, jadi kata berharakat yang dimasukkan mentah tidak akan
    pernah cocok dengan indeks (B1).
    """
    t = normalisasi(teks).lower()
    for a, b in EJAAN.items():
        t = t.replace(a, b)
    hasil = []
    for idn, arab in KAMUS_ID_AR.items():
        if idn in t:
            hasil.extend(normalisasi(a) for a in arab)
    hasil.extend(re.findall(r"[\u0600-\u06FF]{3,}", t))
    for w in re.findall(r"\w+", t):
        if len(w) > 2 and w not in hasil:
            hasil.append(w)
    return hasil[:8]


def _kueri_fts(teks, ketat=False):
    """Susun ekspresi MATCH dari teks bebas (dinormalkan lebih dulu)."""
    kunci = kata_kunci(teks)
    if not kunci:
        return "", []
    kunci = [k.replace('"', "") for k in kunci if k.strip()]
    return (" AND " if ketat else " OR ").join(kunci), kunci


def cari_fts(kueri, db=DB, batas=10, kategori=None, ketat=False):
    """Cari potongan kitab lewat indeks FTS5. Satu-satunya pintu resmi.

    `kueri` boleh berupa teks Arab apa adanya (berharakat, ber-ة, ber-hamzah)
    atau pertanyaan Indonesia. Fungsi ini menormalkannya sendiri.

    Peringatan penting: JANGAN memanggil `kitab_fts MATCH ?` langsung dengan teks
    mentah. Indeks hanya memuat bentuk ternormalisasi, sehingga
    `MATCH 'النية'` mengembalikan 0 tanpa galat padahal datanya ada (B1).
    """
    ekspresi, kunci = _kueri_fts(kueri, ketat=ketat)
    if not ekspresi:
        return []
    k = buka(db)
    sql = """SELECT c.* FROM kitab_fts f JOIN kitab_chunks c ON c.id = f.rowid
             WHERE kitab_fts MATCH ?"""
    nilai = [ekspresi]
    if kategori:
        sql += " AND c.kategori = ?"
        nilai.append(kategori)
    sql += " ORDER BY bm25(kitab_fts) LIMIT ?"
    nilai.append(int(batas))
    try:
        hasil = [dict(r) for r in k.execute(sql, nilai).fetchall()]
    except sqlite3.Error as e:
        log.warning("kueri FTS gagal: %s (kueri=%r)", e, ekspresi)
        hasil = []
    finally:
        k.close()
    return hasil


def cari(kata, kategori=None, batas=3, db=DB, ketat=False):
    """Cari kitab: FTS dulu, lalu LIKE sebagai jaring pengaman."""
    if not kata:
        return []
    hasil = cari_fts(kata, db=db, batas=batas, kategori=kategori, ketat=ketat)
    if hasil:
        return hasil
    _, kunci = _kueri_fts(kata, ketat=ketat)
    if not kunci:
        return []
    k = buka(db)
    try:
        klausa = " AND ".join(["teks_bersih LIKE ?"] * len(kunci))
        nilai2 = ["%" + w + "%" for w in kunci]
        sql2 = "SELECT * FROM kitab_chunks WHERE " + klausa
        if kategori:
            sql2 += " AND kategori = ?"
            nilai2.append(kategori)
        sql2 += " LIMIT ?"
        nilai2.append(int(batas))
        hasil = [dict(r) for r in k.execute(sql2, nilai2).fetchall()]
    except sqlite3.Error as e:
        log.warning("pencarian LIKE gagal: %s", e)
        hasil = []
    finally:
        k.close()
    return hasil


def build_context(pertanyaan, batas=3, db=DB, maks_char=700):
    """Susun konteks ringkas untuk LLM: maksimal 3 potongan, 700 karakter."""
    hasil = cari(pertanyaan, batas=batas, db=db)
    if not hasil:
        return ""
    blok = []
    for h in hasil:
        arab = (h.get("teks_arab") or "").strip()[:maks_char]
        terjemah = (h.get("terjemahan_id") or "").strip()[:400]
        kepala = (f"[SUMBER: {h.get('nama_kitab') or '-'} | {h.get('jilid_halaman') or '-'}"
                  f" | Kategori: {h.get('kategori') or '-'}]")
        isi = kepala + "\nTEKS ARAB ASLI: " + (arab or "-")
        if terjemah:
            isi += "\nTERJEMAHAN MENTAH (jika ada): " + terjemah
        blok.append(isi)
    return "\n\n".join(blok)


def statistik(db=DB):
    if not os.path.exists(db):
        return {"chunk": 0}
    k = buka(db)
    total = k.execute("SELECT COUNT(*) FROM kitab_chunks").fetchone()[0]
    per = dict(k.execute("SELECT kategori, COUNT(*) FROM kitab_chunks GROUP BY kategori").fetchall())
    k.close()
    return {"chunk": total, "per_kategori": per}


if __name__ == "__main__":
    siapkan()
    print("db siap:", DB)
    print(statistik())
