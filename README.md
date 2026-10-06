# Grow Team

## Mulai di sini: Grow Team dan Sanji

Sanji adalah kelanjutan produk Grow Team. Nama produk, nama repo, dan nama image
tidak selalu sama. **Repo dan folder `grow-team` masih diperlukan; jangan hapus.**

Saat diperiksa pada 6 Oktober 2026, aplikasi di `team.growc.id` memakai kode dari
`Growth-Circle/grow-team`, branch `feature/team-mcp`, commit
`0775d887516360980eefd8fa43053a0f0a75e931`.
Checkout ini masih berada pada branch lokal `main` yang mengikuti `origin/grow-team`,
dan belum memuat perubahan desain Sanji dari sumber produksi tersebut.

Repo `Growth-Circle/sanji` menyimpan cabang pengembangan Sanji. Branch default-nya
masih `sanji/w1`, sehingga clone biasa repo itu juga tidak menjamin desain produksi.

Baca **[peta repo dan sumber produksi](REPOSITORY.md)** sebelum clone, build,
atau menjalankan aplikasi di VPS lain. Petunjuk di bawah menjelaskan checkout dasar
Grow Team, bukan daftar fitur atau versi Sanji yang aktif di produksi.

Grow Team adalah aplikasi kolaborasi berbasis web untuk tim Growth Circle.
Percakapan dibagi menjadi kanal dan topik agar keputusan mudah ditemukan kembali.

- Aplikasi tim: <https://team.growc.id>
- Repositori: <https://github.com/Growth-Circle/grow-team>
- Panduan operasional: [deploy/grow-team/README.md](deploy/grow-team/README.md)
- Catatan identitas produk: [BRANDING.md](BRANDING.md)
- Blueprint produk dan arsitektur: [internals/docs/blueprint.md](internals/docs/blueprint.md)

## Kemampuan

Chat kanal dan pesan pribadi, topik percakapan, pencarian, unggahan file,
undangan anggota, pengaturan peran, bot, webhook, dan API.
Anggota dapat bekerja langsung melalui browser.

## Pengembangan

Branch dasar Grow Team adalah `grow-team`. Untuk sumber Sanji yang aktif di
produksi saat audit, gunakan branch dan commit pada [peta repo](REPOSITORY.md).
Panduan teknis pengembangan tersedia di [docs](docs/index.md).
Konfigurasi instalasi tim tersedia di [deploy/grow-team](deploy/grow-team/README.md).

Perubahan sumber perlu dibangun menjadi image aplikasi sebelum digunakan di server.
Push GitHub tidak otomatis mengganti image produksi.

## Lisensi dan asal proyek

Grow Team merupakan fork Zulip 12.2 dan menggunakan lisensi [Apache 2.0](LICENSE).
Hak cipta kontributor upstream tetap berlaku.
Nama paket, field API, dan identifier protokol upstream dipertahankan untuk kompatibilitas.
Kode sumber upstream tersedia di <https://github.com/zulip/zulip>.
