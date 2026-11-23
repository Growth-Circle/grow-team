# Sanji

Sanji adalah aplikasi kolaborasi berbasis web untuk tim Growth Circle.
Sanji adalah kelanjutan produk Grow Team. **Repo dan folder `grow-team` masih
diperlukan; jangan hapus.** Baca **[peta repo dan sumber produksi](REPOSITORY.md)**
sebelum clone, build, atau menjalankan aplikasi di VPS lain.

Percakapan dibagi menjadi kanal dan topik agar keputusan mudah ditemukan kembali.

- Aplikasi tim: <https://team.growc.id>
- Repositori: <https://github.com/Growth-Circle/grow-team>
- Panduan operasional: [deploy/grow-team/README.md](https://github.com/Growth-Circle/grow-team/blob/grow-team/deploy/grow-team/README.md)
- Catatan identitas produk: [BRANDING.md](https://github.com/Growth-Circle/grow-team/blob/grow-team/BRANDING.md)
- Blueprint produk dan arsitektur: [internals/docs/blueprint.md](https://github.com/Growth-Circle/grow-team/blob/grow-team/internals/docs/blueprint.md)
- Keputusan rebrand dan domain: [internals/docs/sanji-rebrand-decision.md](https://github.com/Growth-Circle/grow-team/blob/grow-team/internals/docs/sanji-rebrand-decision.md)

## Kemampuan

Chat kanal dan pesan pribadi, topik percakapan, pencarian, unggahan file,
undangan anggota, pengaturan peran, bot, webhook, dan API.
Anggota dapat bekerja langsung melalui browser.

## Pengembangan

Branch dasar Grow Team adalah `grow-team`. Sumber Sanji yang aktif di produksi
ada di branch `feature/team-mcp`; lihat [peta repo](REPOSITORY.md).
Panduan teknis pengembangan tersedia di [docs](docs/index.md).
Konfigurasi instalasi tim tersedia di [deploy/grow-team](deploy/grow-team/README.md).

Perubahan sumber perlu dibangun menjadi image aplikasi sebelum digunakan di server.
Push GitHub tidak otomatis mengganti image produksi.

## Lisensi dan asal proyek

Sanji merupakan fork Zulip 12.2 dan menggunakan lisensi [Apache 2.0](https://github.com/Growth-Circle/grow-team/blob/grow-team/LICENSE).
Kode sumber, branch, dan image tetap memakai nama `grow-team` untuk kompatibilitas.
Hak cipta kontributor upstream tetap berlaku.
Nama paket, field API, dan identifier protokol upstream dipertahankan untuk kompatibilitas.
Kode sumber upstream tersedia di <https://github.com/zulip/zulip>.
