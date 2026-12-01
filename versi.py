# -*- coding: utf-8 -*-
"""Versi aplikasi — satu sumber kebenaran untuk manifest dan jawaban self-awareness.

Naikkan VERSI setiap rilis; `buat_manifest.py` akan menuliskannya ke manifest.json
dan menambah entri CHANGELOG.md bila versinya baru.
"""
VERSI = "5.3.0"
NAMA = "AI Al Araf"
DESKRIPSI = ("Asisten AI offline-first untuk penerjemahan Arab-Indonesia dan "
             "pekerjaan terkait kitab (fiqh, tafsir, nahwu/sharaf).")

FITUR = [
    "terjemah database-first Arab-Indonesia (tanpa menebak)",
    "verifikasi hasil terjemahan (angka, nomor ayat, istilah wajib, sisa Arab)",
    "pencarian kitab turats (FTS, 6.896 potongan)",
    "Al-Qur'an lokal 6.236 ayat + terjemah Kemenag",
    "korpus paralel Arab-Indonesia 56.760 pasangan dengan rujukan "
    "(QS surah:ayat / Kitab #nomor)",
    "hadis Indonesia 38.102 (Arab + terjemahan, 9 kitab)",
    "tafsir Indonesia 6.227 ayat",
    "teks Arab berharakat (20.712 entri)",
    "rujukan kitab Syamilah (8.593 judul)",
    "obrolan online Gemini (opsional)",
    "suara: STT Whisper offline + TTS",
    "ekspor Word/PDF",
    "istilah kandidat 9.265 (belum ditinjau manusia)",
    "self-awareness: router niat + status runtime",
]

MODEL = {
    "terjemah": "qwen2.5:7b",
    "obrolan_lokal": "qwen2.5:3b",
    "chat_online": "gemini-3.5-flash-lite",
}
