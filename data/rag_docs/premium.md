# Fitur Premium & Cara Berlangganan (QRIS)

KiyoshiBot memiliki sistem akun Premium untuk mengakses seluruh fitur eksklusif. Bot ini 100% bebas iklan, tidak ada iklan atau sponsor yang ditampilkan.

## Keuntungan Premium Lengkap
Cek daftar lengkap lewat `/premiumbenefit`:
- Bebas batas kuota download tanpa limit rate-limit (pengguna gratis dibatasi 3 download per 60 detik).
- Prioritas antrean download dan pemrosesan media yang lebih cepat.
- Akses penuh ke seluruh explorer konten 18+ (`/nekopoi`, `/simontok`, `/punish`, `/cosxplay`, `/becekku`, `/lendirqu`).
- Akses download media sensitif/dewasa (NSFW) dari X/Twitter dan Reddit (konten normal tetap gratis untuk semua).
- Akses seluruh domain dewasa premium di downloader (`/dl`).
- Download resolusi tinggi tanpa batas (video HD/1080p+).
- Mode download dan pengaturan pribadi tanpa batas via `/settings`.
- Akses fitur Manga 18+ (`/manga nh <judul>`).
- Akses mengubah 8 persona AI Caca via `/mode`.

## Beli Premium Otomatis via QRIS (/buypremium)
- Ketik `/buypremium` di chat bot atau grup; bot akan mengirim tautan menuju Private Message (PM).
- Bot akan menerbitkan QRIS dinamis lokal dalam hitungan detik (integrasi Kiyoshi Payment QRIS Gateway).
- Pindai QRIS dengan aplikasi e-wallet apa saja (GoPay, OVO, Dana, ShopeePay, LinkAja, BCA Mobile, dsb).
- Rincian tagihan ditampilkan di invoice: harga paket, biaya admin QRIS, dan total yang harus dibayar. Biaya admin 2% ditambahkan otomatis oleh gateway saat invoice dibuat.
- Invoice QRIS berlaku selama 5 menit dengan auto-polling tiap 15 detik, plus tombol Refresh Status untuk cek instan. Status premium langsung aktif secara otomatis begitu pembayaran terdeteksi.

## Hapus Blacklist via QRIS (/rmblacklistme)
- Ketik `/rmblacklistme` di chat bot; jika kamu sedang diblacklist, bot akan menerbitkan invoice QRIS untuk menghapus blacklist.
- Di grup, bot mengirim tombol yang mengarah ke Private Message bot lewat deep link, lalu invoice dibuat di sana.
- Harga blacklist removal diatur lewat `RM_BLACKLIST_PRICE`. Begitu pembayaran terdeteksi, blacklist langsung dihapus otomatis.
- Jika kamu tidak sedang diblacklist, bot hanya membalas bahwa akunmu tidak diblacklist dan tidak membuat invoice.

## Donasi & Daftar Benefit
- `/donate`: Tampilkan tautan donasi untuk mendukung operasional bot.
- `/premiumbenefit`: Tampilkan daftar lengkap fitur Premium beserta daftar domain yang memerlukannya.

Pembayaran 100% aman, terenkripsi, dan diproses langsung lewat gateway resmi tanpa iklan maupun perantara.
