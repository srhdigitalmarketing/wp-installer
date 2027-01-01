# Ganti IP pada VPS yang sama

Mulai WPI v1.8.0, **menu 21 — Ganti IP VPS / sinkronisasi jaringan** menangani
konfigurasi WPI setelah penyedia VPS menerapkan IP baru pada server yang sama.
Pilih `auto` untuk mendeteksi alamat publik yang terpasang, atau masukkan IPv4
atau IPv6 publik yang telah diberikan penyedia VPS.

```bash
sudo wpi ip-change
sudo wpi ip-status
```

Untuk menentukan alamat secara eksplisit, jalankan `sudo wpi ip-change IP_BARU`
dan ganti `IP_BARU` dengan IP publik VPS. Alamat yang belum terpasang akan ditolak,
kecuali pemeriksaan HTTP membuktikan bahwa alamat NAT publik tersebut menuju
instance ini. Alamat lokal, alamat dokumentasi, URL, dan hostname tidak diterima
sebagai IP publik baru.

WPI memeriksa alamat yang tersedia, menyimpan konfigurasi web sebelumnya secara
privat, dan membentuk ulang virtual host milik WPI agar menerima alamat server
yang aktif. Validasi Nginx/Apache dan pemeriksaan token HTTP lokal harus berhasil
sebelum konfigurasi dianggap aktif. Jika penerapan gagal, konfigurasi web
dikembalikan. Situs lain di luar pengelolaan WPI tidak ditulis ulang.

Peran Primary/Alias/Redirect, URL WordPress, database, file situs, pengaturan PHP,
Redis, kredensial, serta SSL yang sudah tersedia tetap dipertahankan. Mengganti
IP pada VPS yang sama tidak memerlukan penggantian domain atau search-replace
URL WordPress. Sertifikat domain yang masih tersedia dipakai kembali;
pembaruan normalnya tetap melalui Certbot.

## Alur penggunaan

1. Minta penyedia VPS menerapkan IP baru pada server yang sama. Sambungkan SSH
   melalui IP baru setelah perubahan jaringan penyedia selesai.
2. Arahkan record DNS **A** ke IPv4 baru dan **AAAA** ke IPv6 yang masih aktif.
   Perbarui alamat origin di layanan proxy bila domain memakai proxy/CDN.
3. Jalankan menu 21 atau `sudo wpi ip-change`. WPI memeriksa konfigurasi dan
   menampilkan domain yang sudah dapat dijangkau atau masih menunggu DNS.
4. Periksa `sudo wpi ip-status`. Domain yang belum menuju instance ini tetap
   menunggu; tidak perlu menjalankan ulang instalasi WordPress.

WPI menyiapkan `wpi-network.timer` secara otomatis saat setup/upgrade. Timer
memeriksa perubahan alamat dan domain yang masih tertunda sekitar setiap lima
menit. Timer memproses hingga tiga domain tertunda per siklus; `ip-change`
memeriksa semua domain ketika dijalankan langsung. Pemeriksaan jangkauan
menggunakan token HTTP acak pada path ACME,
sehingga proxy yang meneruskan token ke VPS ini dapat dikenali. Respons dari
server lain atau pengalihan ke URL lain tidak dianggap bukti jangkauan.

Sertifikat yang belum tersedia hanya diminta setelah token domain berhasil
dibaca dari instance ini. Percobaan ACME yang gagal memakai jeda, agar
perubahan DNS yang belum selesai tidak memicu pengajuan berulang tanpa batas.
Domain yang telah dihapus dari WPI tidak diaktifkan kembali oleh timer.

Jika deteksi otomatis tidak menemukan IP publik, misalnya pada VPS dengan NAT,
status akan meminta IP publik yang telah disediakan penyedia. Masukkan alamat
tersebut sekali melalui menu 21. NAT/router atau firewall yang melarang VPS
mengakses alamat publiknya sendiri dapat membuat pemeriksaan alamat gagal;
periksa akses jaringan penyedia sebelum mengulang.

Fitur ini menyesuaikan aplikasi WPI pada jaringan yang sudah diterapkan penyedia.
WPI tidak mengubah netplan, gateway, firewall, pengaturan SSH, atau akun DNS
provider. Pergantian IP di penyedia dan record DNS tetap memerlukan akses ke
layanan pemiliknya. Kegagalan DNS, jaringan penyedia, atau layanan di luar WPI
dilaporkan sebagai kondisi tertunda/error. Untuk berpindah ke VPS lain gunakan
**menu 15 — Migrasi**.

## Status dan pemulihan

```bash
sudo wpi ip-status
sudo systemctl status wpi-network.timer --no-pager
sudo systemctl list-timers wpi-network.timer --all
```

`ip-status` hanya membaca status dan tetap tersedia ketika operasi lain berjalan.
Perubahan konfigurasi dan pekerjaan timer memakai kunci operasi WPI yang sama.
Timer melewati siklus ketika operasi lain masih berjalan, lalu mencoba pada
siklus berikutnya. Timer ini tidak menjalankan Repair WordPress atau memperbaiki
HTTP 500 secara berkala; **menu 16 — Repair** tetap dijalankan sesuai kebutuhan.

Status privat disimpan di `/var/lib/wpi/network.json`. Konfigurasi sebelum
penerapan disimpan di `/var/lib/wpi/network-backups/`. Konfigurasi yang gagal
tidak perlu disalin manual ke folder web server; periksa status layanan dan
penyebab error terlebih dahulu, lalu ulangi `ip-change` setelah kondisinya siap.
