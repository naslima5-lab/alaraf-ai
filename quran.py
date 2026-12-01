# -*- coding: utf-8 -*-
"""Al-Qur'an lokal: unduh sekali, simpan SQLite, cari ayat."""
import json
import os
import sqlite3
import time
import urllib.request

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quran.db")
API = "https://equran.id/api/v2/surat/"


def _ambil(nomor):
    with urllib.request.urlopen(API + str(nomor), timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def bangun(paksa=False):
    if os.path.exists(DB) and not paksa:
        return {"status": "sudah ada", "ayat": hitung()}
    sementara = DB + ".tmp"
    if os.path.exists(sementara):
        os.remove(sementara)
    k = sqlite3.connect(sementara)
    k.executescript("""
        CREATE TABLE surah (nomor INTEGER PRIMARY KEY, nama TEXT, jumlah INTEGER);
        CREATE TABLE ayat (id INTEGER PRIMARY KEY AUTOINCREMENT, surah INTEGER, nomor INTEGER,
                           arab TEXT, terjemah TEXT);
        CREATE INDEX idx_ayat_surah ON ayat(surah, nomor);
    """)
    gagal = []
    for n in range(1, 115):
        coba = 0
        while coba < 3:
            try:
                d = _ambil(n)["data"]
                k.execute("INSERT OR REPLACE INTO surah(nomor, nama, jumlah) VALUES(?,?,?)",
                          (d["nomor"], d["namaLatin"], len(d["ayat"])))
                for a in d["ayat"]:
                    k.execute("INSERT INTO ayat(surah, nomor, arab, terjemah) VALUES(?,?,?,?)",
                              (d["nomor"], a["nomorAyat"], a["teksArab"], a["teksIndonesia"]))
                k.commit()
                break
            except Exception as e:
                coba += 1
                time.sleep(1.5)
        else:
            gagal.append(n)
        if n % 20 == 0:
            print("surah", n, "selesai", flush=True)
    k.close()
    if gagal:
        print("gagal:", gagal)
        return {"status": "gagal sebagian", "surah": gagal}
    os.replace(sementara, DB)
    return {"status": "ok", "ayat": hitung()}


def hitung():
    try:
        k = sqlite3.connect(DB)
        n = k.execute("SELECT COUNT(*) FROM ayat").fetchone()[0]
        k.close()
        return n
    except Exception:
        return 0


# Fase 19 susulan: pencarian Arab sebelumnya gagal karena teks ayat memakai
# harakat ("مُوْسٰى") sedangkan yang diketik tanpa harakat ("موسى").
# _ringkas membuang harakat/tatweel dan menyamakan bentuk huruf, dipakai untuk
# membandingkan di sisi Python (6.236 ayat, cukup cepat untuk satu kueri).
_PETA_HURUF = {"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي",
               "ؤ": "و", "ئ": "ي", "ک": "ك", "ی": "ي", "ھ": "ه"}
_BUANG = set(range(0x064B, 0x0653)) | {0x0670, 0x0640} | set(range(0x06D6, 0x06EE)) | set(range(0x0610, 0x061B))


def _ringkas(teks):
    hasil = []
    for ch in str(teks):
        if ord(ch) in _BUANG:
            continue
        hasil.append(_PETA_HURUF.get(ch, ch))
    return "".join(hasil)


def _ada_arab(teks):
    return any("\u0600" <= ch <= "\u06ff" for ch in str(teks))


def cari(kata, batas=10):
    if not os.path.exists(DB) or not kata:
        return []
    suku = [x for x in str(kata).split() if len(x) > 2][:6]
    if not suku:
        suku = [str(kata)]
    k = sqlite3.connect(DB)
    k.row_factory = sqlite3.Row
    if _ada_arab(kata):
        # Huruf Arab: saring di Python supaya harakat tidak menghalangi.
        potong = [_ringkas(s).lower() for s in suku]
        kandidat = k.execute(
            "SELECT surah, nomor, arab, terjemah FROM ayat ORDER BY surah, nomor").fetchall()
        k.close()
        cocok = []
        for b in kandidat:
            arab = _ringkas(b["arab"]).lower()
            terjemah = str(b["terjemah"] or "").lower()
            if all(p in arab or p in terjemah for p in potong):
                cocok.append(dict(b))
                if len(cocok) >= int(batas):
                    break
        return cocok
    klausa = " AND ".join(["(terjemah LIKE ? OR arab LIKE ?)"] * len(suku))
    nilai = []
    for s in suku:
        nilai += ["%" + s + "%", "%" + s + "%"]
    baris = k.execute(
        "SELECT surah, nomor, arab, terjemah FROM ayat WHERE " + klausa +
        " ORDER BY surah, nomor LIMIT ?", nilai + [int(batas)]).fetchall()
    k.close()
    return [dict(b) for b in baris]


def ayat(surah, nomor):
    k = sqlite3.connect(DB)
    k.row_factory = sqlite3.Row
    b = k.execute("SELECT surah, nomor, arab, terjemah FROM ayat WHERE surah=? AND nomor=?",
                  (int(surah), int(nomor))).fetchone()
    k.close()
    return dict(b) if b else None


def nama_surah(nomor):
    k = sqlite3.connect(DB)
    b = k.execute("SELECT nama FROM surah WHERE nomor=?", (int(nomor),)).fetchone()
    k.close()
    return b[0] if b else ""


if __name__ == "__main__":
    print(bangun(paksa="--paksa" in os.sys.argv))
    print("contoh cari cinta:", cari("cinta", 3))
