#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kamus_fiqh.py - glosarium fiqh + aturan nahwu untuk terjemahan Arab -> Indonesia.

Diadaptasi dari paket "bahasa ollama" (search.py, glossary_fiqh.jsonl,
nahwu_rules.jsonl). Dipakai terjemah.py supaya istilah syariat diterjemahkan
baku dan konsisten, dan supaya struktur kalimat Arab tidak diterjemahkan
kata-per-kata.

Tanpa dependensi eksternal. Data dibaca sekali (lazy) lalu disimpan di memori.
Kalau data tidak ada, semua fungsi mengembalikan nilai kosong dan aplikasi
tetap berjalan seperti biasa.
"""
import json
import os
import re
import sys
import threading

HARAKAT = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_SUFIKS = sorted(["هما", "هم", "هن", "ها", "كم", "نا", "ات", "ان", "ين", "ون", "ه", "ك"],
                 key=len, reverse=True)

_KUNCI = threading.Lock()
_DATA = None          # (glosarium, index, aturan)


# ------------------------------------------------------------------------------
# Lokasi data (ikut PyInstaller _MEIPASS)
# ------------------------------------------------------------------------------
def _folder():
    calon = []
    dasar = getattr(sys, "_MEIPASS", None)
    if dasar:
        calon.append(os.path.join(dasar, "kamus"))
    calon.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "kamus"))
    for f in calon:
        if os.path.isfile(os.path.join(f, "glossary_fiqh.jsonl")):
            return f
    return calon[-1]


# ------------------------------------------------------------------------------
# Normalisasi & morfologi ringan
# ------------------------------------------------------------------------------
def norm(s):
    s = HARAKAT.sub("", str(s or ""))
    s = re.sub("[إأآٱ]", "ا", s)
    return s.replace("ى", "ي").replace("ة", "ه")


def tokenize(teks):
    return re.findall(r"[\u0621-\u064A]+", norm(teks))


def variants(tok):
    """Semua kemungkinan bentuk dasar sebuah token (lepas klitik/prefiks/sufiks)."""
    c = {tok}
    for p in ("و", "ف"):
        for x in list(c):
            if x.startswith(p) and len(x) - 1 >= 2:
                c.add(x[1:])
    for p in ("ب", "ل", "ك"):
        for x in list(c):
            if x.startswith(p) and len(x) - 1 >= 3:
                c.add(x[1:])
    for x in list(c):
        if x.startswith("ال") and len(x) >= 4 and x != "الله":
            c.add(x[2:])
        if x.startswith("لل") and len(x) >= 5:
            c.add(x[2:])
    for x in list(c):
        for suf in _SUFIKS:
            if x.endswith(suf) and len(x) - len(suf) >= 3:
                s = x[:-len(suf)]
                c.add(s)
                if s.endswith("ت"):
                    c.add(s[:-1] + "ه")
    return c


def _kata_kunci(frasa):
    hasil = []
    for w in tokenize(frasa):
        if w.startswith("ال") and len(w) >= 4 and w != "الله":
            w = w[2:]
        hasil.append(w)
    return hasil


# ------------------------------------------------------------------------------
# Pemuatan data
# ------------------------------------------------------------------------------
def _baca_jsonl(path):
    hasil = []
    try:
        with open(path, encoding="utf-8") as f:
            for baris in f:
                baris = baris.strip()
                if baris:
                    hasil.append(json.loads(baris))
    except Exception:
        return []
    return hasil


def _index(glosarium):
    index = {}
    for e in glosarium:
        bentuk = [e.get("ar_plain") or ""] + list(e.get("alts") or [])
        if e.get("domain") == "frasa_hukum":
            depan = bentuk[:1]
            for f in depan:
                if f.startswith("ي"):
                    bentuk.append(norm("ت" + f[1:]))
                if f.startswith("لا ي"):
                    bentuk.append(f.replace("لا ي", "لا ت", 1))
        for f in bentuk:
            kata = _kata_kunci(f)
            if kata:
                index.setdefault(kata[0], []).append((e, kata))
    return index


def _muat():
    global _DATA
    if _DATA is not None:
        return _DATA
    with _KUNCI:
        if _DATA is not None:
            return _DATA
        folder = _folder()
        glosarium = _baca_jsonl(os.path.join(folder, "glossary_fiqh.jsonl"))
        aturan = _baca_jsonl(os.path.join(folder, "nahwu_rules.jsonl"))
        _DATA = (glosarium, _index(glosarium) if glosarium else {}, aturan)
        return _DATA


def siap():
    """True bila data glosarium terbaca."""
    glosarium, _index_data, _aturan = _muat()
    return bool(glosarium)


def statistik():
    glosarium, _index_data, aturan = _muat()
    domain = {}
    for e in glosarium:
        d = e.get("domain") or "-"
        domain[d] = domain.get(d, 0) + 1
    return {"entri": len(glosarium), "aturan_nahwu": len(aturan), "domain": domain}


# ------------------------------------------------------------------------------
# Pencarian
# ------------------------------------------------------------------------------
def cari_istilah(teks, maks=12):
    """Entri glosarium yang muncul di teks (frasa terpanjang menang)."""
    glosarium, index, _aturan = _muat()
    if not glosarium:
        return []
    token = tokenize(teks)
    if not token:
        return []
    vsets = [variants(t) for t in token]
    hits = []
    for i, vs in enumerate(vsets):
        for v in vs:
            for entri, kata in index.get(v, []):
                n = len(kata)
                if i + n > len(token):
                    continue
                if all(kata[j] in vsets[i + j] for j in range(n)):
                    hits.append((i, n, entri))
    hits.sort(key=lambda h: (-h[1], h[0]))
    tertutup, simpan = set(), []
    for i, n, e in hits:
        rentang = set(range(i, i + n))
        if rentang <= tertutup:
            continue
        tertutup |= rentang
        simpan.append((i, n, e))
    simpan.sort(key=lambda h: h[0])
    sudah, hasil = set(), []
    for _i, _n, e in simpan:
        kode = e.get("id")
        if kode in sudah:
            continue
        sudah.add(kode)
        hasil.append(e)
        if len(hasil) >= maks:
            break
    return hasil


def cari_aturan(teks, maks_inti=0, maks_aturan=3):
    """Aturan nahwu inti + aturan yang terpicu oleh teks."""
    _glosarium, _index_data, aturan = _muat()
    if not aturan:
        return [], []
    token = tokenize(teks)
    vsets = [variants(t) for t in token]
    semua = set().union(*vsets) if vsets else set()
    inti = [r for r in aturan if r.get("core")]
    inti.sort(key=lambda r: -int(r.get("priority") or 0))
    terpicu = []
    for r in aturan:
        if r.get("core"):
            continue
        pemicu = {norm(t) for t in (r.get("triggers") or [])}
        skor = len(pemicu & semua)
        mentah = False
        for pola in (r.get("raw_patterns") or []):
            try:
                if re.search(pola, teks):
                    mentah = True
                    break
            except Exception:
                continue
        if skor or mentah:
            terpicu.append((int(r.get("priority") or 0), skor, r))
    terpicu.sort(key=lambda x: (-x[0], -x[1]))
    return inti[:max(0, int(maks_inti))], [r for _p, _s, r in terpicu[:max(0, int(maks_aturan))]]


# ------------------------------------------------------------------------------
# Blok prompt
# ------------------------------------------------------------------------------
def blok_istilah(teks, maks=12):
    """Baris '• istilah Arab = padanan Indonesia' untuk disuntik ke prompt."""
    baris = []
    for e in cari_istilah(teks, maks=maks):
        padanan = (e.get("id_text") or "").strip()
        if not padanan:
            continue
        arab = (e.get("ar_plain") or e.get("ar") or "").strip()
        satu = f"- {arab} = {padanan}"
        catatan = (e.get("note") or "").strip()
        if catatan:
            satu += f" (catatan: {catatan})"
        baris.append(satu)
    return "\n".join(baris)


def blok_nahwu(teks, maks_inti=2, maks_aturan=3, ringkas=False):
    """Tips nahwu singkat supaya struktur kalimat tidak diterjemah kaku.

    ``ringkas=True`` hanya memuat nama aturan + inti aturan (tanpa contoh/tips),
    supaya prompt tetap pendek dan model lokal tidak lambat.
    """
    inti, terpicu = cari_aturan(teks, maks_inti=maks_inti, maks_aturan=maks_aturan)
    baris = []
    for r in list(inti) + list(terpicu):
        nama = (r.get("name_id") or r.get("topic") or "").strip()
        isi = (r.get("rule_id") or "").strip()
        if not isi:
            continue
        if ringkas:
            isi = isi.split(" Contoh:")[0].strip()
            if len(isi) > 180:
                isi = isi[:177].rstrip() + "..."
            baris.append(f"- {nama}: {isi}" if nama else f"- {isi}")
            continue
        satu = f"- {nama}: {isi}" if nama else f"- {isi}"
        contoh = (r.get("example_ar") or "").strip()
        terjemah = (r.get("example_id") or "").strip()
        if contoh and terjemah:
            satu += f" Contoh: {contoh} -> {terjemah}"
        tips = (r.get("hint") or "").strip()
        if tips:
            satu += f" Tips: {tips}"
        baris.append(satu)
    return "\n".join(baris)


def prompt(teks, bahasa="id"):
    """Prompt lengkap siap kirim ke model (dipakai untuk uji/CLI)."""
    tujuan = "Indonesia" if bahasa == "id" else "Inggris"
    bagian = [
        f"Kamu penerjemah teks keislaman (fikih/Al-Qur'an) dari bahasa Arab ke bahasa {tujuan}.",
        "Aturan:",
        "1. Pakai GLOSARIUM di bawah PERSIS untuk istilah yang muncul; jangan ganti dengan padanan lain.",
        "2. Perhatikan ATURAN NAHWU untuk menentukan struktur kalimat.",
        "3. Terjemahan harus alami, baku, setia pada makna; jangan menambah atau mengurangi isi.",
        "4. Keluarkan HANYA terjemahan.",
        "",
    ]
    istilah = blok_istilah(teks)
    if istilah:
        bagian += ["[GLOSARIUM WAJIB]"] + istilah.splitlines() + [""]
    nahwu = blok_nahwu(teks)
    if nahwu:
        bagian += ["[ATURAN NAHWU]"] + nahwu.splitlines() + [""]
    bagian += ["[TEKS ARAB]", str(teks or "").strip(), "", f"[TERJEMAHAN {tujuan.upper()}]"]
    return "\n".join(bagian)


if __name__ == "__main__":
    teks = sys.argv[1] if len(sys.argv) > 1 else "يُشْتَرَطُ فِي الوُضُوءِ المَاءُ المُطْلَقُ"
    print(prompt(teks))
