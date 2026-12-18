# Pengaturan Grup, Moderasi & Admin

Perintah pengaturan grup dan moderasi. Hanya dapat digunakan oleh Admin grup atau Owner bot.

## Pengaturan Fitur Grup
- `/asupann enable|disable|status`: Aktifkan/matikan fitur kirim asupan otomatis di grup.
- `/autodel enable|disable|status`: Hapus otomatis pesan asupan setelah 30 menit tanpa aktivitas, agar grup tidak kotor menumpuk asupan lama. Timer mulai saat asupan dikirim dan di-reset setiap tombol Next diklik, jadi pesan terhapus 30 menit sejak aktivitas terakhir. Saat sesi berakhir bot mengirim pemberitahuan "Asupan Closed" yang ikut terhapus 15 detik kemudian. Hanya berlaku di grup dan hanya admin/owner yang bisa mengubah.
- `/autodl enable|disable|status`: Deteksi dan auto-download setiap link yang dikirim anggota.
- `/cacaa enable|disable|status`: Aktifkan/matikan chatbot Caca untuk merespon semua obrolan di grup.
- `/wlc enable|disable|status`: Aktifkan/matikan pesan sambutan (welcome message) untuk member baru.

## Pengaturan NSFW (/nsfw)
- `/nsfw enable`: Aktifkan izin konten dewasa dan downloader 18+ di grup ini.
- `/nsfw disable`: Matikan izin konten dewasa di grup.
- `/nsfw status`: Cek status aktif/tidaknya NSFW di grup.
- `/nsfw list`: Tampilkan daftar grup yang mengaktifkan NSFW (khusus admin/owner).
- Cara aktifin: di dalam grup ketik `/nsfw enable` (matiin pakai `/nsfw disable`, cek status `/nsfw status`). Perintahnya `enable` / `disable` — BUKAN `on` / `off`.
- Toggle ini hanya bisa diubah admin grup atau owner bot, dan hanya berlaku di grup. Yang wajib Premium adalah pengguna yang mengunduh konten dewasanya; toggle grupnya sendiri bebas. Di chat privat tidak perlu setting ini sama sekali.

## Pengaturan Spoiler (/spoiler)
- `/spoiler enable`: Kirim media premium/NSFW dengan efek blur (spoiler) Telegram.
- `/spoiler disable`: Kirim media premium/NSFW secara normal (tanpa blur).
- `/spoiler status`: Cek status spoiler di grup.
- Toggle hanya bisa diubah admin grup/owner bot dan hanya berlaku di grup. Efek blur hanya memengaruhi media dari domain premium yang dikirim sebagai foto/video.

## Moderasi Anggota
- Durasi yang didukung: `10m`/`30 menit`, `2h`/`5 jam`, `3d`/`2 hari`, `2w`/`3 minggu`, `2mo`/`2 bulan`, `1y`/`1 tahun`, termasuk bentuk `sebulan`/`setahun`/`seminggu`/`sehari`/`sejam`. Tanpa durasi = permanen. Batas Telegram 1 tahun (366 hari) — minta lebih dari itu otomatis dipotong ke 1 tahun.
- Urutan argumen bebas: `/mute 2mo @user spam` dan `/mute @user 2mo spam` sama-sama benar.
- `/ban [durasi] <user_id|@username|reply> [alasan]`: Ban anggota. Tanpa durasi = permanen. Contoh: `/ban 7d @user toxic`, atau reply pesan lalu ketik `/ban 7d toxic`.
- `/unban <user_id|@username|reply>`: Lepas ban anggota.
- `/mute [durasi] <user_id|@username|reply> [alasan]`: Bisukan anggota, bisa sementara atau permanen. Contoh: `/mute 2mo @user spam`, `/mute @user 1 tahun spam`.
- `/unmute <user_id|@username|reply>`: Buka bisu anggota.
- `/kick <user_id|@username|reply> [alasan]`: Tendang anggota dari grup. Bot otomatis meng-unban setelah 45 detik, jadi sifatnya sementara.
- `/promote <user_id|@username|reply> [gelar]`: Jadikan anggota sebagai admin, boleh sekaligus memberi gelar custom (mis. `/promote @user Mod Tampan`).
- `/demote <user_id|@username|reply>`: Cabut status admin anggota.
- `/tag`: Tag semua anggota grup sekaligus (mention massal).
- `/untag`: Hapus pesan tag massal terakhir.
- Catatan: semua aksi moderasi bisa menargetkan user lewat reply pesan (tidak perlu ketik ID/username), dan alasan bersifat opsional.

## Moderasi Lewat AI (/caca dan /ask)
Di grup, Caca dan /ask bisa menjalankan aksi moderasi langsung tanpa command slash. Kalau admin menulis permintaan seperti "mute @user 2 jam", "buka mute dia", "tendang si spammer", atau "jadikan admin @user", Caca memanggil tool moderasinya sendiri dan langsung mengeksekusi.
- Tool yang tersedia untuk AI: `mute_user`, `unmute_user`, `ban_user`, `unban_user`, `kick_user`, `promote_user`, `demote_user`, `tag_user`.
- Syarat: moderasi grup aktif (`/moderation enable`), pemanggil adalah admin grup atau owner/sudo bot, dan bot punya hak admin yang sesuai.
- Target bisa berupa `@username`, user_id numerik, atau reply ke pesan anggota. Kalau tidak disebut, sistem memakai anggota yang di-reply atau target terakhir di grup itu.
- Caca tidak akan menyuruh user mengetik `/mute` atau `/unmute` manual saat tool-nya aktif — permintaan langsung dieksekusi lalu dikonfirmasi dengan gaya Caca sendiri.
- Semua aksi dicatat ke log chat owner (`LOG_CHAT_ID`) berisi pelaku, target, durasi, alasan, dan status berhasil/gagal.
- User yang dilindungi: admin grup, sudo, owner bot, dan bot itu sendiri tidak bisa di-mute/ban/kick.
## Moderasi Otomatis (/moderation)
- `/moderation enable|disable|status`: Aktifkan/matikan moderasi otomatis di grup — bot menindak spam, link, dan pelanggaran lain secara otomatis.
- Hanya admin grup atau owner bot yang dapat mengubahnya.

## Pengaturan Pengguna (User Settings)
- `/settings`: Menu pengaturan pribadi per akun (berlaku di semua chat/grup). Berisi 6 opsi:
  - **AutoDL All Groups**: auto-download link di semua grup.
  - **Downloader Format**: format default `Ask` / `Video` / `MP3`.
  - **YouTube Resolution**: `Ask (Default)` / `360p` / `480p` / `720p` / `1080p`.
  - **Music Format**: `FLAC` atau `MP3`.
  - **TikTok Slideshow**: `Ask` / `Images` / `Video` / `Audio Only`.
  - **Silent Download**: unduh tanpa pesan progres berkala.
