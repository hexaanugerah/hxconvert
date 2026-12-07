import type { Metadata } from "next";
import Link from "next/link";

export const metadata: Metadata = {
  title: "Kebijakan Privasi",
  description: "Bagaimana HXconvertX menyimpan, memproses, dan menghapus dokumen Anda.",
};

export default function PrivacyPage() {
  return (
    <div className="container max-w-3xl py-12">
      <h1 className="text-3xl font-semibold tracking-tight">Kebijakan privasi</h1>
      <p className="mt-2 text-sm text-muted-foreground">Terakhir diperbarui: 7 Desember 2026</p>

      <div className="prose-doc mt-8">
        <h2>1. Prinsip utama</h2>
        <p>
          HXconvertX memproses dokumen di server yang menjalankan aplikasi ini. Dokumen tidak dikirim ke layanan
          pihak ketiga, tidak dianalisis untuk iklan, dan tidak dibaca oleh manusia. Isi dokumen tidak ditulis ke
          log aplikasi.
        </p>

        <h2>2. Data yang disimpan</h2>
        <ul>
          <li>Metadata pekerjaan: nama berkas asli, format, ukuran, alat, status, dan waktu.</li>
          <li>Berkas masukan sementara di penyimpanan server, dihapus otomatis saat masa berlaku pekerjaan berakhir.</li>
          <li>Berkas hasil konversi, disimpan sampai masa berlaku berakhir lalu dihapus otomatis.</li>
          <li>
            Cache hasil konversi berbasis isi berkas (bawaan 6 jam), agar unggahan yang sama tidak diproses ulang.
          </li>
          <li>Untuk akun: nama, email, hash kata sandi, dan waktu pembuatan akun.</li>
          <li>Untuk pengguna anonim: pengenal sesi acak dalam cookie, bukan alamat IP atau identitas lain.</li>
        </ul>

        <h2>3. Masa penyimpanan</h2>
        <p>
          Berkas hasil dapat diunduh selama masa berlaku yang ditampilkan di halaman konversi (bawaan 24 jam).
          Pembersih terjadwal menghapus berkas dan menandai pekerjaan sebagai kedaluwarsa. Hasil yang identik dengan
          konversi sebelumnya juga disimpan di cache berbasis isi berkas selama 6 jam agar konversi berikutnya lebih
          cepat; entri cache ikut dihapus saat pekerjaannya dihapus atau kedaluwarsa. Anda juga dapat menghapus
          pekerjaan atau seluruh riwayat kapan saja dari halaman Riwayat dan Pengaturan, dan penghapusan berlaku
          segera, bukan menunggu pembersih terjadwal.
        </p>

        <h2>4. Keamanan</h2>
        <ul>
          <li>Validasi ekstensi dan isi berkas (magic bytes) dilakukan sebelum konversi.</li>
          <li>Berkas disimpan dengan nama acak dan tidak dapat diakses tanpa kepemilikan sesi atau akun.</li>
          <li>Kata sandi disimpan sebagai hash bcrypt; token akses ditandatangani dan memiliki masa berlaku.</li>
          <li>Makro dan konten aktif dalam dokumen tidak dijalankan.</li>
          <li>Batas ukuran, jumlah berkas, waktu proses, dan laju permintaan diterapkan.</li>
        </ul>
        <p>
          Tidak ada sistem yang sepenuhnya aman. Jika server dikelola pihak lain, administrator server secara
          teknis dapat mengakses berkas yang tersimpan selama masa berlaku. Untuk dokumen sangat sensitif,
          gunakan instalasi lokal dan hapus riwayat segera setelah selesai.
        </p>

        <h2>5. Cookie dan autentikasi</h2>
        <p>
          Cookie <code>dc_access</code> menyimpan sesi login, dan <code>dc_guest</code> mengikat riwayat tamu ke
          peramban Anda. Cookie bersifat HttpOnly dan SameSite=Lax. Token akses juga disimpan di localStorage
          pada peramban Anda untuk permintaan API; Anda dapat keluar kapan saja untuk menghapusnya.
        </p>

        <h2>6. Hak Anda</h2>
        <ul>
          <li>Menghapus satu pekerjaan beserta berkasnya melalui Riwayat.</li>
          <li>Menghapus seluruh riwayat melalui Riwayat atau Pengaturan.</li>
          <li>Memperbarui nama dan email akun melalui Pengaturan.</li>
          <li>Mengganti kata sandi kapan saja.</li>
          <li>Menghapus akun beserta seluruh riwayat, berkas, dan hasil cache-nya melalui Pengaturan.</li>
        </ul>

        <h2>7. Menghapus akun</h2>
        <p>
          Tombol <strong>Hapus akun</strong> tersedia di{" "}
          <Link href="/settings" className="text-primary hover:underline">Pengaturan</Link> pada bagian{" "}
          <strong>Data &amp; privasi</strong>, dan wajib dikonfirmasi dengan kata sandi Anda. Setelah dikonfirmasi,
          server menghapus secara permanen:
        </p>
        <ul>
          <li>akun beserta nama, email, dan hash kata sandi;</li>
          <li>seluruh metadata pekerjaan milik akun, termasuk riwayat konversi;</li>
          <li>berkas masukan, berkas hasil, dan berkas sementara di penyimpanan server;</li>
          <li>salinan hasil di cache konversi berbasis isi berkas, bila ada.</li>
        </ul>
        <p>
          Tidak ada masa tenggang dan tindakan ini tidak dapat dibatalkan: begitu berhasil, berkas sudah tidak ada
          di server dan tautan unduhan lama tidak berlaku lagi. Riwayat tamu yang tidak pernah diklaim saat Anda
          masuk tetap milik identitas tamu di peramban tersebut dan dapat dihapus dari halaman Riwayat.
        </p>

        <h2>8. Layanan eksternal</h2>
        <p>
          Backend menggunakan pustaka sumber terbuka (PyMuPDF, pdfplumber, python-docx, openpyxl, python-pptx,
          Pillow) dan dapat memakai LibreOffice/Tesseract bila dipasang oleh administrator server. Layanan ini
          berjalan di infrastruktur yang sama dan tidak mengirim dokumen ke internet.
        </p>

        <h2>9. Kontak</h2>
        <p>
          Karena HXconvertX adalah aplikasi yang dijalankan sendiri, pertanyaan privasi ditujukan kepada
          pengelola server tempat Anda menggunakan aplikasi ini.
        </p>
      </div>

      <div className="mt-10 rounded-xl border bg-card p-5 text-sm text-muted-foreground">
        Ingin menghapus data sekarang? Buka <Link href="/history" className="text-primary hover:underline">Riwayat konversi</Link>{" "}
        atau <Link href="/settings" className="text-primary hover:underline">Pengaturan</Link>.
      </div>
    </div>
  );
}
