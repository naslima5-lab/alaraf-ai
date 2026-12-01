-- =============================================================================
-- Skema database Alaraf AI (PostgreSQL / Neon)
-- Jalankan di Neon: SQL Editor → tempel seluruh isi file → Run
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS citext;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------------------
-- Tipe status
-- ---------------------------------------------------------------------------
DO $$ BEGIN
    CREATE TYPE status_akun AS ENUM ('aktif', 'ditangguhkan', 'dihapus');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE status_langganan AS ENUM ('menunggu', 'aktif', 'berakhir', 'batal');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE status_pembayaran AS ENUM ('menunggu', 'dibayar', 'gagal', 'kedaluwarsa', 'dikembalikan');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- ---------------------------------------------------------------------------
-- Pengguna
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pengguna (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email               citext UNIQUE NOT NULL,
    sandi_hash          text NOT NULL,              -- PBKDF2-SHA256 (hex)
    status              status_akun NOT NULL DEFAULT 'aktif',
    email_terverifikasi boolean NOT NULL DEFAULT false,
    dibuat_pada         timestamptz NOT NULL DEFAULT now(),
    diubah_pada         timestamptz NOT NULL DEFAULT now(),
    terakhir_masuk      timestamptz
);

-- ---------------------------------------------------------------------------
-- Sesi login (cookie hanya menyimpan token acak; yang disimpan hash-nya)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sesi (
    token_hash      text PRIMARY KEY,
    pengguna_id     uuid NOT NULL REFERENCES pengguna(id) ON DELETE CASCADE,
    dibuat_pada     timestamptz NOT NULL DEFAULT now(),
    kedaluwarsa_pada timestamptz NOT NULL,
    ip              inet,
    agen_pengguna   text
);
CREATE INDEX IF NOT EXISTS idx_sesi_pengguna ON sesi(pengguna_id);
CREATE INDEX IF NOT EXISTS idx_sesi_kedaluwarsa ON sesi(kedaluwarsa_pada);

-- ---------------------------------------------------------------------------
-- Pemakaian harian (kuota)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pemakaian_harian (
    pengguna_id uuid NOT NULL REFERENCES pengguna(id) ON DELETE CASCADE,
    hari        date NOT NULL,
    jumlah      integer NOT NULL DEFAULT 0 CHECK (jumlah >= 0),
    PRIMARY KEY (pengguna_id, hari)
);

CREATE TABLE IF NOT EXISTS pemakaian_tamu (
    ip_hash text NOT NULL,                          -- hash SHA-256, bukan IP mentah
    hari    date NOT NULL,
    jumlah  integer NOT NULL DEFAULT 0 CHECK (jumlah >= 0),
    PRIMARY KEY (ip_hash, hari)
);

-- ---------------------------------------------------------------------------
-- Paket, langganan, pembayaran
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS paket (
    kode         text PRIMARY KEY,
    nama         text NOT NULL,
    harga_idr    integer NOT NULL CHECK (harga_idr >= 0),
    batas_harian integer NOT NULL CHECK (batas_harian > 0),
    aktif        boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS langganan (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pengguna_id        uuid NOT NULL REFERENCES pengguna(id) ON DELETE CASCADE,
    paket_kode         text NOT NULL REFERENCES paket(kode),
    status             status_langganan NOT NULL DEFAULT 'menunggu',
    mulai              timestamptz,
    selesai            timestamptz,
    penyedia           text,
    referensi_penyedia text,
    dibuat_pada        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_langganan_pengguna ON langganan(pengguna_id, status);

CREATE TABLE IF NOT EXISTS pembayaran (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pengguna_id   uuid REFERENCES pengguna(id) ON DELETE SET NULL,
    langganan_id  uuid REFERENCES langganan(id) ON DELETE SET NULL,
    penyedia      text NOT NULL,                    -- mis. 'tripay'
    referensi     text NOT NULL,                    -- merchant_ref / invoice id
    jumlah_idr    integer NOT NULL CHECK (jumlah_idr >= 0),
    status        status_pembayaran NOT NULL DEFAULT 'menunggu',
    dibayar_pada  timestamptz,
    mentah        jsonb,                            -- payload webhook asli
    dibuat_pada   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (penyedia, referensi)
);
CREATE INDEX IF NOT EXISTS idx_pembayaran_pengguna ON pembayaran(pengguna_id, dibuat_pada DESC);

-- ---------------------------------------------------------------------------
-- Jejak aktivitas (audit ringan)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS peristiwa (
    id          bigserial PRIMARY KEY,
    pengguna_id uuid REFERENCES pengguna(id) ON DELETE SET NULL,
    jenis       text NOT NULL,                      -- 'daftar', 'masuk', 'bayar', 'kuota_habis'
    data        jsonb,
    dibuat_pada timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_peristiwa_jenis ON peristiwa(jenis, dibuat_pada DESC);

-- ---------------------------------------------------------------------------
-- Isi paket awal (harga masa peluncuran)
-- ---------------------------------------------------------------------------
INSERT INTO paket (kode, nama, harga_idr, batas_harian, aktif) VALUES
    ('bulanan', 'Langganan Bulanan', 19000, 100, true),
    ('isi_ulang', 'Isi Ulang 50 Permintaan', 5000, 50, true)
ON CONFLICT (kode) DO NOTHING;

-- ---------------------------------------------------------------------------
-- Catatan operasional
-- ---------------------------------------------------------------------------
-- 1. Kolom sandi_hash diisi PBKDF2-SHA256 200.000 iterasi.
-- 2. IP tamu disimpan sebagai hash agar tidak menyimpan data pribadi mentah.
-- 3. Webhook pembayaran harus diverifikasi tanda tangannya sebelum UPDATE status.
-- 4. Aktifkan backup harian Neon (Point-in-time restore) sebelum ada pelanggan berbayar.

-- ---------------------------------------------------------------------------
-- Sinkronisasi perangkat (Fase 16)
-- Dipakai server.py: POST /api/sinkron/kirim, GET /api/sinkron/tarik.
-- Server membuat tabel ini sendiri saat mulai; blok ini untuk pemasangan manual.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sinkron (
    id          BIGSERIAL PRIMARY KEY,
    kunci       text NOT NULL,                 -- pemilik data (kunci server)
    entri_id    text NOT NULL,                 -- id catatan dari perangkat
    jenis       text,
    muatan      text NOT NULL,                 -- JSON isi catatan
    dibuat      text NOT NULL,                 -- waktu ISO-8601 versi perangkat
    UNIQUE (kunci, entri_id)
);
