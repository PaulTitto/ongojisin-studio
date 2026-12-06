# Ongojisin Studio Assets (`./assets/`)

Taruh aset branding Anda di folder ini:

1. **Overlay Bingkai Nano Banana (`overlay.png`)**:
   - **Format PNG Transparan (disarankan):** Ekspor frame/border 1920x1080 dengan latar transparan (alpha channel).
   - **Format Layar Hijau (`#00FF00`):** Jika aset dari Nano Banana memiliki latar belakang hijau solid `#00FF00`, Ongojisin Studio akan mendeteksi secara otomatis (`OVERLAY_CHROMAKEY=auto`) dan menerapkan filter FFmpeg `chromakey=0x00FF00`.

2. **Klip Intro Motion Google Veo (`intro.mp4` atau `intro.mov`)**:
   - Letakkan klip intro pendek (misalnya 5–8 detik hasil dari Google Veo) sebagai `assets/intro.mp4` (atau `assets/intro.mov`).
   - File ini akan otomatis digunakan pada mode **Offline** atau saat `ENABLE_VEO_INTRO=false`, serta sebagai **fallback otomatis** jika generasi Veo API gagal/timeout.
   - Klip intro **tanpa track audio** juga didukung penuh — compositor akan otomatis menambahkan track audio hening 48kHz agar proses `concat` berjalan mulus.
