# Ongojisin Studio

**Ongojisin Studio** adalah proyek aplikasi Python terpadu untuk otomasi produksi video *end-to-end* dalam satu pipeline otomatis — mulai dari mencolokkan flashdisk kamera/rekaman, penggabungan video tanpa re-encode, deteksi momen highlight berbasis AI (Hybrid Online/Offline), penambahan branding (overlay Nano Banana & intro Google Veo), hingga render akhir ke file `.mov` dengan akselerasi GPU NVENC dan pembersihan folder staging otomatis.

---

## Alur Pipeline End-to-End

```text
[Colok Flashdisk USB]
        │
        ▼
(1) DIT Offload Pro & Stitch ─── Auto-Detect Kartu Kamera (Sony/Canon/DJI/GoPro/BMD)
        │                        Verifikasi Checksum SHA-256 anti-korup + Dual-Copy Archive
        │                        FFmpeg concat lossless (-f concat -safe 0 -c copy)
        ▼
(2) AI Highlight Detection   ─── Ekstrak WAV 16kHz -> Transkrip lokal faster-whisper
        │                        AI Director (Gemini 2.5 Flash / OpenAI-compatible /
        │                        Ollama lokal / Offline Audio Peak Detection)
        │                        -> 3–5 segmen JSON {title, start, end, promo_hook}
        ▼
(3) Branding & DIT Color     ─── 3D .cube LUT (S-Log3/C-Log -> Rec.709)
        │                        Overlay Nano Banana (Alpha PNG / #00FF00 Chromakey)
        │                        Intro Google Veo 8s / lokal + Timecode & Watermark Dailies
        ▼
(4) Compositing & Render     ─── Trim + 3D LUT + Overlay + Timecode/Watermark + Intro
        │                        Render GPU NVENC (fallback CPU libx264) -> `.mov`
        │                        Cetak DIT Offload Report HTML (kontak-sheet & hash)
        ▼
(5) Delivery & Auto-Cleanup  ─── Auto-Sync Cloud/NAS + Notifikasi Telegram / Webhook / WA
                                 Hapus otomatis ./staging/<session_id>/ setelah sukses
```

---

## Struktur Proyek

```text
Ongojisin Studio/
├── Launch_Ongojisin_Studio.bat # Double-click 1-klik untuk buka Aplikasi Desktop (Windows)
├── Ongojisin-Studio.pyw        # Launcher Desktop GUI tanpa jendela terminal hitam
├── main.py                     # Single entry-point (Desktop GUI default & mode CLI)
├── requirements.txt            # Dependensi Python lintas platform (Windows & Linux)
├── .env.example                # Template konfigurasi lengkap
├── README.md                   # Panduan instalasi & penggunaan
├── assets/                     # Taruh overlay.png (Nano Banana) & intro.mp4 (Google Veo)
├── staging/                    # Folder kerja sementara per session_id (auto-cleanup)
├── output/                     # Hasil final: ./output/<session_id>/<nomor>_<judul>.mov
├── logs/                       # Log berotasi (ongojisin.log) & laporan sesi JSON
├── src/
│   ├── gui.py                  # Launcher Jendela Aplikasi Desktop Native (pywebview / Edge App mode)
│   ├── web_server.py           # Studio Backend Server (REST API + SSE real-time + Byte-Range video stream)
│   ├── ui/                     # Frontend Studio Pro bergaya CapCut PC (HTML5/CSS3/JS + Multi-Track Timeline)
│   ├── config.py               # Loader, validator & penyimpanan konfigurasi .env
│   ├── logger.py               # Logging konsol Rich + rotating file logs/ongojisin.log
│   ├── database.py             # SQLite manager (history.db) anti-duplikasi USB
│   ├── usb_watcher.py          # USB watcher (Windows WMI / Linux pyudev + polling fallback)
│   ├── dit_offload.py          # DIT Offload Pro: deteksi kamera, SHA-256 checksum, DIT HTML Report, .cube LUT
│   ├── notifier.py             # Auto-Delivery & Notifikasi: Cloud/NAS Sync, Telegram (+Report), Webhook, WhatsApp Fonnte
│   ├── ingest_stitcher.py      # DIT verified offload, urut kronologis, FFmpeg lossless concat
│   ├── transcriber.py          # Ekstrak WAV 16kHz + transkripsi lokal faster-whisper
│   ├── ai_director.py          # Hybrid AI Highlight Director (Gemini / OpenAI / Ollama / Offline DSP)
│   ├── branding.py             # Nano Banana overlay detector + Google Veo intro generator
│   ├── compositor.py           # FFmpeg trim + chromakey overlay + intro concat + NVENC/CPU .mov
│   ├── pipeline.py             # Orchestrator end-to-end + real-time event hooks + auto-cleanup
│   └── utils.py                # FFprobe, NVENC probe, sanitasi nama file, fingerprint SHA-256
└── tests/
    └── test_pipeline.py        # Suite pengujian otomatis unit, GUI & integrasi
```

---

## Prasyarat

1. **Python 3.10+**
2. **FFmpeg & FFprobe** tersedia di `PATH` sistem:
   - **Windows:** `winget install Gyan.FFmpeg`
   - **Ubuntu/Debian:** `sudo apt install ffmpeg`
   - **macOS:** `brew install ffmpeg`
3. *(Opsional)* **GPU NVIDIA** dengan driver terbaru untuk akselerasi `h264_nvenc` & `faster-whisper` CUDA (jika tidak tersedia, aplikasi otomatis fallback ke CPU `libx264` dan Whisper `int8`).

---

## Instalasi Cepat

```bash
cd "Ongojisin Studio"
python -m venv .venv

# Windows (PowerShell):
.\.venv\Scripts\Activate.ps1
# Linux / macOS:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

Edit file `.env` sesuai kebutuhan:
- Untuk **Mode Online (Gemini 2.5 Flash & opsional Veo Intro)**: isi `GEMINI_API_KEY=...` (dan set `ENABLE_VEO_INTRO=true` jika ingin intro 8 detik digenerate otomatis oleh Google Veo).
- Untuk **Mode Offline Total**: set `AI_PROVIDER=ollama` (jika menjalankan Ollama lokal) atau `AI_PROVIDER=offline` (deteksi puncak audio tanpa internet sama sekali).
- Taruh aset branding Anda di `./assets/`:
  - `./assets/overlay.png` — bingkai promosi Nano Banana (PNG transparan atau layar hijau `#00FF00`).
  - `./assets/intro.mp4` (atau `.mov`) — klip intro pendek Google Veo untuk mode offline / fallback.

---

## Cara Menjalankan (1 Klik / 1 Perintah)

### Mode Aplikasi Desktop GUI (Disarankan untuk Pemilik)
- **Windows (1-Klik tanpa terminal):** Double-click **[Launch_Ongojisin_Studio.bat](Launch_Ongojisin_Studio.bat)** atau **[Ongojisin-Studio.pyw](Ongojisin-Studio.pyw)**
- **Atau via satu perintah:**

```bash
python main.py
```

Begitu jendela **Ongojisin Studio** terbuka:
1. **USB Watcher otomatis aktif** di background.
2. Pemilik tinggal **mencolokkan flashdisk** ke laptop — drive USB dan seluruh daftar file video mentah (`.mkv`, `.mok`, `.mp4`, `.mov`) **langsung tampil otomatis di Dashboard**.
3. Jika **Auto-Proses Saat Colok USB** aktif (default ON), seluruh pipeline (Tahap 1 → 4 → Auto-Cleanup) langsung berjalan otomatis dan setiap file `.mov` yang selesai langsung muncul di panel hasil (tinggal double-click untuk memutar atau klik **Buka Folder Output**).
4. Semua pengaturan API key, mode Online/Offline, pilihan overlay Nano Banana, dan klip intro Google Veo dapat diatur langsung dari tab **Branding & Pengaturan**.

### Mode CLI / Headless Terminal (Opsional)

```bash
# Jalankan USB watcher tanpa jendela GUI (mode server/terminal)
python main.py --cli

# Cek kesiapan sistem (FFmpeg, NVENC, Whisper, API keys, aset overlay/intro)
python main.py --check

# Jalankan CLI USB watcher sekaligus memproses flashdisk yang sudah tercolok
python main.py --cli --scan-existing

# Proses manual folder lokal atau satu file video secara langsung
python main.py --source "D:\Rekaman_Event"

# Paksa proses ulang folder/flashdisk meskipun sudah ada di history.db
python main.py --source "D:\Rekaman_Event" --force

# Override cepat mode offline penuh (tanpa internet)
python main.py --source "D:\Rekaman_Event" --mode offline --no-veo

# Aktifkan pembuatan klip intro promosi 8 detik otomatis dengan Google Veo
python main.py --cli --veo

# Lihat riwayat sesi & klip yang sudah diproses di history.db
python main.py --history
```

---

## Menjalankan Pengujian Otomatis

```bash
python -m unittest discover -s tests -v
```
