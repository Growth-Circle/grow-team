# Peta repo Grow Team dan Sanji

Pemeriksaan: 6 Oktober 2026, Asia/Jakarta.
Ini adalah catatan hasil audit, bukan penanda rilis yang diperbarui otomatis.

**Pertahankan repo dan folder `grow-team`.** Sanji adalah kelanjutan produk
Grow Team. Sumber Sanji yang aktif di produksi masih tersedia di repo `grow-team`.
Mengganti nama produk tidak otomatis memindahkan sumber, branch, image, atau data.

## Fungsi setiap repo

| Repo atau lokasi | Fungsi yang sudah diperiksa |
| --- | --- |
| `Growth-Circle/grow-team` | Repo asal fork; menyimpan branch sumber produksi Sanji `feature/team-mcp`. |
| `Growth-Circle/sanji` | Repo cabang pengembangan desain Sanji; branch default masih `sanji/w1`. |
| `RamaAditya49/sanji-landing` | Repo halaman depan `sanji.space`, terpisah dari aplikasi workspace. |
| `/home/ramaaditya/Project/grow-team` | Checkout dasar dan pemilik direktori Git bersama bagi worktree Sanji. |
| `/home/ramaaditya/Project/.worktrees/sanji-*` | Checkout cabang pengembangan yang bergantung pada `.git` di folder `grow-team`. |

Folder `grow-team` mempunyai 43 entri worktree yang terdaftar saat audit,
termasuk entri yang lokasi kerjanya sudah tidak ada. Menghapus folder ini akan
menghilangkan direktori Git bersama bagi worktree yang masih dipakai.
Jangan hapus atau memindahkan folder ini untuk merapikan nama produk.

## Sumber aplikasi yang aktif di produksi

Nilai berikut diperiksa langsung pada container aplikasi di `server-gteam`
dan dibandingkan dengan branch GitHub.

| Item | Nilai saat audit |
| --- | --- |
| Aplikasi | `https://team.growc.id` |
| Git origin sumber | `https://github.com/Growth-Circle/grow-team.git` |
| Branch sumber di GitHub | `feature/team-mcp` |
| Commit sumber | `0775d887516360980eefd8fa43053a0f0a75e931` |
| Image aktif | `grow-team/server:12.2-grow-team.27-mcp.3` |
| Status container aplikasi | `running`, `healthy` |

Kode pada commit produksi memuat aset desain Sanji, termasuk
`web/styles/brand_tokens.css`, `web/styles/app_frame.css`, dan
`web/src/workspace_switcher.ts`. Nama image `grow-team/server` tidak berarti
aplikasinya masih memakai desain Grow Team awal.

Repo `sanji` tidak mempunyai branch `feature/team-mcp` saat audit.
Branch `sanji/s3-build` dan commit produksi mempunyai perubahan yang berbeda;
jangan mengganti salah satunya dengan yang lain hanya berdasarkan nama.

## Mengambil source yang sama dengan produksi

Gunakan direktori baru agar checkout dan pekerjaan yang ada tetap tersimpan:

```bash
git clone --branch feature/team-mcp --single-branch \
  https://github.com/Growth-Circle/grow-team.git sanji
cd sanji
git checkout --detach 0775d887516360980eefd8fa43053a0f0a75e931
git rev-parse HEAD
```

Nama folder `sanji` membantu mengenali produk. Git origin tetap `grow-team`
karena commit itu tersedia di sana. Periksa ulang commit produksi jika memakai
petunjuk ini setelah tanggal audit.

Checkout source belum menjalankan atau memperbarui aplikasi. Build aset frontend
dan paketkan image dari checkout yang sesuai. Ikuti
[panduan image fork](deploy/grow-team/README.md#image-fork).
Image fork pada audit dibangun lokal; clone repo tidak mengunduh image tersebut.
Sesuaikan konfigurasi host, penyimpanan, dan secrets untuk VPS tujuan.

## Menghindari desain yang berbeda

- Lokal `main` di folder `grow-team` mengikuti `origin/grow-team`, bukan `origin/main`.
- Basis checkout saat audit adalah `6d728e18c83efdfb77e237139f17a882557af2ca`.
  Basis itu belum memuat desain Sanji dari commit produksi.
- Branch `main` di GitHub `grow-team` berasal dari upstream Zulip.
- Branch default GitHub `grow-team` adalah `grow-team`; branch default GitHub
  `sanji` adalah `sanji/w1`. Keduanya berbeda dari sumber produksi pada audit ini.
- `deploy/grow-team/compose.yaml` memilih image Zulip standar.
- `deploy/grow-team/compose.override.yaml` di checkout dasar memilih image fork
  lama `grow-team/server:12.2-grow-team.25.3`, bukan image aktif produksi.
- `deploy/grow-team/compose.sh` memuat kedua file Compose dan memakai path serta
  Docker socket khusus server lama. Sesuaikan untuk VPS baru.
- File Compose yang menamai sebuah image tidak membangun desain dari source
  secara otomatis. Cocokkan label `org.opencontainers.image.revision` pada
  container dengan commit source yang dimaksud.

## Batas perapian ini

Perapian ini menambahkan petunjuk di README dan peta repo ini.
Tidak ada penghapusan repo, pemindahan folder, pergantian Git origin,
penggantian branch aplikasi, perubahan data, atau deployment produksi.

Untuk menyatukan repo di kemudian hari, pilih repo tujuan bersama,
sertakan commit produksi dan perubahan cabang yang masih diperlukan,
lalu verifikasi build serta runtime sebelum menandai repo lama sebagai arsip.
Jangan menghapus repo lama untuk menyelesaikan ketidaksamaan branch.
