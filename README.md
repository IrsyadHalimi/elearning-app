# eLearnFlow — Department Learning & Assessment

Pelatihan per divisi: kursus, materi (teks, gambar, video, PDF, tautan), pre-test, post-test,
assessment dengan batas waktu, dan penilaian berbobot yang bisa diatur per kursus.

Backend: `backend/` (FastAPI, port 8011, database `elearning_app`).
UI: modul `mining-platform-web/src/modules/elearning` (dijalankan dari web monolith, port 5170).

## Menjalankan

```powershell
cd D:\newprojects\mining-flow\elearning-app\backend
.\.venv\Scripts\python.exe -m app.db.seed     # sekali saja: data demo
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8011
```

Atau lewat launcher: `mining-platform-gateway\start-all.cmd` (menjalankan semua service termasuk ini).

Akun demo (password `password123`): `admin@mining.co.id`, `elearning.admin@mining.co.id`,
`mekanik.admin@mining.co.id` (admin divisi Mekanik), `hse.admin@mining.co.id` (admin divisi HSE),
`mechanic@mining.co.id` (peserta Mekanik), `employee@mining.co.id` (peserta OPS).

## Hak akses

| Izin | Fungsi |
| :--- | :--- |
| `elearning:learn` | Mengikuti kursus yang dipublikasikan untuk divisinya (atau untuk semua divisi) |
| `elearning:author` | Admin divisi: membuat dan mengubah kursus **divisinya sendiri** |
| `elearning:manage_all` | Admin e-learning: semua divisi, termasuk kursus lintas divisi |
| `elearning:review` | Melihat laporan peserta |

## Penilaian

- Nilai akhir = rata-rata berbobot dari **pre-test**, **post-test**, dan **assessment**. Bobot diatur per kursus; bobot 0 berarti bagian itu tidak mempengaruhi kelulusan.
- Setiap assessment dinilai dari nilai terbaik percobaan. Semua assessment dengan bobot > 0 wajib dikerjakan.
- Post-test terkunci sampai semua materi wajib selesai (jika diatur).
- Pre-test hanya sebagai pembanding; selisih pre dan post tampil di laporan sebagai "peningkatan".

## Video

Video dikirim dengan HTTP Range (potongan per potongan), sehingga tidak diunduh penuh.
Gunakan MP4 (H.264) agar kompatibel. Batas ukuran unggah: `MAX_UPLOAD_SIZE_MB` (default 200).

## Catatan

- Tabel dibuat otomatis saat backend dijalankan di mode development (`APP_ENV` bukan `production`). Belum ada migrasi Alembic.
- File unggahan disimpan di `backend/uploads/courses/<kursus>/`, dan tidak ikut di Git.
