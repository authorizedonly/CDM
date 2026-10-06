# Crypto Market Data Bot (BTC Perpetual → Discord)

Bot yang setiap jam otomatis ambil price, open interest, dan funding rate
BTC perpetual, lalu kirim ke channel Discord lewat webhook. Jalan otomatis
pakai GitHub Actions, tanpa perlu server/VPS.

## 1. Arsitektur

```
[GitHub Actions cron, tiap jam]
        │
        ▼
  main.py dijalankan
        │
        ├─► exchanges.py  → coba Bybit → OKX → Binance (fallback chain)
        │                    sampai salah satu berhasil
        │
        ├─► storage.py    → baca data/history.json, hitung perubahan
        │                    1H/4H/24H dibanding data lama
        │
        ├─► discord_notifier.py → bentuk embed, kirim ke Discord webhook
        │
        ├─► data/history.json ditulis ulang (data terbaru ditambahkan)
        │
        └─► discord_notifier.py → kirim message BARU, lalu hapus message lama
            (id disimpan di data/message_state.json)
                │
                ▼
   workflow commit + push data/ (history.json + message_state.json) balik ke repo
   (supaya run berikutnya masih punya data lama untuk dibandingkan)
```

Poin penting: runner GitHub Actions itu "kosong" lagi setiap kali jalan —
tidak ada yang tersimpan dari run sebelumnya. Makanya di akhir workflow ada
step yang commit `data/history.json` balik ke repo. Ini yang bikin
perhitungan "OI naik 2.4% dalam 4 jam" bisa jalan.

## 2. API yang dipilih + alasan

Dicek dulu sebelum coding: **Binance Futures API (`fapi.binance.com`) itu
memblokir banyak IP cloud/datacenter dengan HTTP 451**, termasuk yang
dipakai GitHub Actions — ini masalah yang sudah lama didokumentasikan
banyak developer lain, bukan sesuatu yang spesifik ke bot ini. Kalau bot
cuma pakai Binance, kemungkinan besar akan gagal terus begitu jalan di
GitHub Actions walau kodenya 100% benar.

Karena itu bot ini pakai **fallback chain 3 exchange**, dicoba berurutan
sampai salah satu berhasil:

1. **Bybit** (`api.bybit.com/v5/market/tickers`) — 1x call sudah dapat
   price, OI, dan funding rate sekaligus. Dicoba pertama.
2. **OKX** (`www.okx.com/api/v5/...`) — butuh 3x call terpisah (ticker,
   open-interest, funding-rate). Fallback kedua.
3. **Binance** (`fapi.binance.com`) — fallback terakhir, untuk jaga-jaga
   kalau kebetulan IP runner saat itu tidak diblokir.

Semua tiga endpoint ini **publik, tidak butuh API key**. Kalau ternyata di
kemudian hari ketiganya sekaligus gagal dari runner GitHub tertentu, log
run-nya akan menunjukkan exchange mana yang gagal dengan alasan apa —
tinggal tambah 1 fungsi baru di `exchanges.py` (misalnya untuk Gate.io atau
MEXC) dan masukkan ke `FALLBACK_CHAIN`, tidak perlu ubah bagian lain.

**Catatan jujur**: dari lingkungan tempat saya membuat bot ini, saya tidak
bisa mengetes koneksi langsung ke Bybit/OKX/Binance (jaringannya dibatasi
ke domain tertentu saja). Yang sudah saya verifikasi adalah **logika
kodenya** — parsing response, fallback chain, perhitungan perubahan
1H/4H/24H, dan format pesan Discord — semua sudah dites dengan data
simulasi dan hasilnya benar. Koneksi *live* ke exchange perlu dicek saat
run pertama kali (lihat bagian Testing Checklist).

## 3. Struktur folder

```
crypto-market-bot/
├── .github/workflows/market-update.yml   # jadwal cron + langkah CI
├── config.py             # daftar aset, timezone, setting retry/timeout
├── exchanges.py          # ambil data dari Bybit/OKX/Binance + fallback
├── storage.py            # baca/tulis history.json + message_state.json, hitung perubahan
├── discord_notifier.py   # bentuk embed, kirim message baru + hapus yang lama
├── main.py               # entry point / orkestrasi
├── data/history.json     # data histori (mulai kosong: {})
├── data/message_state.json  # dibuat otomatis: id message OI + Funding yang aktif
├── tests/                # pytest (butuh requirements-dev.txt)
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```

## 4. Source code

Semua kode lengkap ada di masing-masing file di atas (bisa dibuka
langsung). Ringkasan tiap file:

- **`config.py`** — daftar aset (`ASSETS`), tinggal tambah 1 dict untuk
  ETH/SOL nanti. Juga setting timezone, timeout, jumlah retry.
- **`exchanges.py`** — 3 fungsi `fetch_bybit`/`fetch_okx`/`fetch_binance`,
  semuanya balikin bentuk data yang sama. `get_market_data()` mencoba
  ketiganya berurutan. `_get_json()` menangani timeout, retry dengan
  backoff, dan rate limit (429).
- **`storage.py`** — `load_history()`/`save_history()` baca-tulis JSON,
  `compute_changes()` mencari titik data ~1h/~4h/~24h lalu dan menghitung
  persentase perubahan. Kalau belum ada data yang cukup dekat, hasilnya
  `None` (bukan angka ngarang).
- **`discord_notifier.py`** — `build_embed()` membentuk embed Discord per
  aset (termasuk kasus semua exchange gagal), `send_webhook()` mengirim
  dengan retry.
- **`main.py`** — jalanin semua di atas berurutan, exit code 0 kalau
  sukses, 1 kalau webhook gagal terkirim (supaya keliatan merah di tab
  Actions).

## 5. GitHub Actions workflow

`.github/workflows/market-update.yml` (file lengkapnya ada di repo; ini bagian yang penting):

```yaml
on:
  schedule:
    - cron: '0 * * * *'   # tiap jam, menit ke-0 (UTC)
  workflow_dispatch: {}    # tombol "Run workflow" buat trigger manual

permissions:
  contents: write   # supaya workflow boleh commit data/ balik

concurrency:                 # jangan pernah ada 2 run bersamaan
  group: market-update
  cancel-in-progress: false

jobs:
  update:
    steps:
      ...
      - name: Run market data bot
        env:
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
        run: python main.py
      - name: Commit and push updated state
        if: always()
        run: |
          git add data/                       # history.json + message_state.json
          ...
          for attempt in 1 2 3; do            # pull --rebase + push, diulang 3x
            if git pull --rebase && git push; then exit 0; fi
            sleep 5
          done
          exit 1                              # gagal push = run jadi merah
```

Kenapa ini penting untuk fitur "1 message saja":
- Runner GitHub kosong lagi tiap run, jadi **id message yang baru dikirim hanya selamat kalau
  `data/message_state.json` ke-commit**. `if: always()` memastikan itu terjadi walau step bot gagal.
- `concurrency` mencegah dua run (misal jadwal + tombol manual) saling balapan menulis file itu.
- Kalau push gagal, step ini sekarang **merah** (dulu bisa diam-diam hilang), karena id yang tidak
  tersimpan = message yang tidak bisa dihapus run berikutnya.

## 6. `.env.example`

```
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/000000000000000000/your-webhook-token-here
```

Cuma butuh 1 credential ini. Tidak ada `EXCHANGE_API_KEY` karena ketiga
endpoint market data yang dipakai memang publik, tidak butuh key.

## 7. Cara membuat Discord Webhook (langkah demi langkah)

1. Buka Discord, masuk ke server tempat kamu mau terima update-nya.
2. Klik kanan (atau tap ikon gear kalau di HP) pada **nama channel** yang
   dituju → pilih **Edit Channel**.
3. Di menu sebelah kiri, klik **Integrations**.
4. Klik **Webhooks** → **New Webhook** (atau **Create Webhook**).
5. Kasih nama webhook-nya (bebas, misal "Market Data Bot"), pastikan
   channel tujuannya benar.
6. Klik **Copy Webhook URL**. Ini yang akan kamu pakai sebagai
   `DISCORD_WEBHOOK_URL` — jangan dishare ke siapapun, siapa saja yang
   punya URL ini bisa kirim pesan ke channel tersebut.
7. Klik **Save Changes**.

## 8. Cara memasukkan GitHub Secrets (langkah demi langkah)

1. Buat repository baru di GitHub (atau pakai yang sudah ada), lalu upload
   semua file dari folder `crypto-market-bot/` ini ke repo tersebut
   (root repo, bukan di dalam subfolder lagi).
2. Buka repo itu di browser.
3. Klik tab **Settings** (di baris menu atas repo, biasanya paling kanan).
4. Di sidebar kiri, klik **Secrets and variables** → klik **Actions**.
5. Klik tombol hijau **New repository secret**.
6. Di field **Name**, ketik persis: `DISCORD_WEBHOOK_URL`
7. Di field **Secret**, paste URL webhook yang kamu copy di langkah 7 di
   atas.
8. Klik **Add secret**.

Selesai — workflow otomatis akan baca secret ini lewat
`${{ secrets.DISCORD_WEBHOOK_URL }}`, kamu tidak perlu sentuh lagi kecuali
mau ganti webhook-nya.

## 9. Cara menjalankan manual

**Opsi A — dari GitHub (tanpa install apapun di laptop):**
1. Buka repo di GitHub → tab **Actions**.
2. Klik workflow **Crypto Market Data Update** di sidebar kiri.
3. Klik tombol **Run workflow** (dropdown di kanan atas daftar run) →
   klik **Run workflow** lagi untuk konfirmasi.
4. Tunggu beberapa detik, refresh halaman — run baru akan muncul dengan
   status berjalan (kuning) lalu sukses (hijau) atau gagal (merah).
5. Klik run tersebut untuk lihat log detail tiap step.

**Opsi B — dari terminal lokal (untuk testing sebelum push ke GitHub):**
1. Pastikan Python 3.11+ sudah terinstall (`python3 --version` di
   terminal).
2. Buka terminal, masuk ke folder project:
   ```
   cd path/ke/crypto-market-bot
   ```
3. (Opsional tapi disarankan) buat virtual environment:
   ```
   python3 -m venv venv
   source venv/bin/activate
   ```
   Di Windows, ganti baris terakhir jadi: `venv\Scripts\activate`
4. Install dependency:
   ```
   pip install -r requirements.txt
   ```
5. Set environment variable webhook (ganti URL-nya dengan punyamu):
   ```
   export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/xxx/xxx"
   ```
   Di Windows (Command Prompt): `set DISCORD_WEBHOOK_URL=https://...`
6. Jalankan:
   ```
   python main.py
   ```
7. Cek channel Discord kamu — pesan embed harusnya muncul dalam beberapa
   detik. Cek juga file `data/history.json`, harusnya sudah terisi 1
   entry baru.

## 9b. Cara kerja penggantian message (hanya 1 message OI + Funding di channel)

Alur tiap run:

```
Ambil data -> validasi -> kirim message BARU
   -> kalau berhasil: simpan id baru -> hapus message lama
```

Aturan keamanannya:

| Situasi | Yang terjadi |
|---|---|
| Semua exchange gagal / data tidak valid (NaN, harga atau OI <= 0, funding tidak masuk akal) | **Discord tidak disentuh sama sekali.** Message lama tetap di channel (footer "Updated" menunjukkan umurnya). Run jadi merah |
| Kirim message baru gagal (HTTP error, rate limit habis, timeout) | Message lama **tidak dihapus**. Run jadi merah, run berikutnya mencoba lagi |
| Message baru terkirim tapi hapus yang lama gagal | Id lama dicatat di `pending_delete` dan dicoba lagi di run berikutnya. Untuk sementara channel punya 2 message (lebih aman daripada 0) |
| Timeout saat kirim (tidak jelas terkirim atau tidak) | **Tidak di-retry**, supaya tidak muncul message ganda yang id-nya hilang. Run berikutnya yang mengulang |
| `message_state.json` rusak atau hilang | Bot tidak crash, tapi tidak bisa tahu message lama (lihat catatan di bawah) |
| Webhook diganti | Id lama dilupakan; webhook baru tidak bisa menghapus message milik webhook lama |

Bot **hanya** menghapus id yang ada di `data/message_state.json` (id yang ia kirim sendiri), dan endpoint hapus webhook Discord
hanya bisa menghapus message buatan webhook itu. Message orang lain di channel tidak tersentuh. Id divalidasi (harus angka)
sebelum dipakai membentuk URL.

Urutan internalnya sedikit berbeda dari diagram: id baru disimpan **sebelum** message lama dihapus (dengan id lama dicatat sebagai
`pending_delete`). Hasil akhirnya sama, tapi kalau proses mati di tengah, tidak ada message yang hilang dari catatan.

**Sekali saja saat pertama pakai versi ini:** message OI + Funding lama yang sudah menumpuk di channel **tidak dikenali** bot
(webhook tidak bisa melihat isi channel). Hapus semuanya manual satu kali. Mulai dari message pertama yang dikirim versi baru, bot yang mengelola.

Token webhook juga sekarang disamarkan di log (pesan error `requests` memuat URL lengkap, dan log Actions di repo publik bisa dibaca siapa saja).

## 10. Cara kerja scheduler

GitHub Actions punya trigger `schedule` dengan format cron
(`0 * * * *` = tiap jam di menit ke-0, **selalu dalam UTC** — bukan WIB).
Setiap trigger ini menyalakan runner baru dari nol, jalankan semua step di
workflow, lalu runner-nya dimatikan. Tidak ada proses yang "nyala terus"
menunggu — ini yang bikin `time.sleep()` dalam skrip tidak relevan di
sini; jadwalnya dipegang GitHub, bukan oleh skrip Python-nya.

Catatan: jadwal `schedule` di GitHub Actions kadang telat beberapa menit
dari cron time-nya kalau server GitHub lagi sibuk — ini normal dan di luar
kontrol kita, tidak perlu dikhawatirkan untuk kebutuhan update per jam.

## 11. Contoh output Discord

```
📊 BTC PERPETUAL MARKET DATA

💰 Price          🏦 Exchange
$63,250.50        Bybit

📈 Open Interest
$8.50B
1H: +1.19% | 4H: +2.41% | 24H: +6.25%

💸 Funding Rate
+0.0180%
Previous (~1h ago): +0.0150%

ℹ️ Funding positif = long membayar short, funding negatif = short
membayar long. OI naik/turun = notional exposure meningkat/menurun.
Ini konteks pasar, bukan sinyal trading.

Updated: 30 September 2026 — 20:00 WIB
```

Warna sisi kiri embed: hijau kalau funding rate positif, merah kalau
negatif. Kalau SEMUA exchange gagal, tidak ada message yang dikirim dan message
lama dibiarkan (lihat bagian 9b). Kalau hanya sebagian aset gagal (setelah
nanti ETH/SOL ditambah), message tetap diganti dan aset yang gagal diberi
embed peringatan merah tanpa angka.

## 12. Testing checklist

- [ ] `pip install -r requirements-dev.txt` lalu `pytest` (39 tes, termasuk satu yang menjalankan seluruh alur terhadap server Discord palsu lokal).

- [ ] Jalankan `python main.py` secara lokal (Opsi B di atas) — pastikan
      tidak ada error, dan pesan benar-benar muncul di Discord.
- [ ] Cek `data/history.json` — harus ada 1 entry untuk `"BTC"` setelah
      run pertama.
- [ ] Jalankan `python main.py` lagi setelah ~1 jam (atau ubah manual
      timestamp di `history.json` untuk simulasi) — field 1H harusnya
      sudah terisi angka, bukan "N/A".
- [ ] Push ke GitHub, tambahkan secret, lalu trigger manual lewat tab
      Actions (Opsi A) — pastikan run-nya hijau dan `data/history.json`
      ter-update otomatis di repo (cek commit history-nya).
- [ ] Biarkan jalan otomatis lewat cron selama beberapa jam, cek apakah
      field 4H mulai terisi.
- [ ] Cek log run di Actions tab — lihat exchange mana yang berhasil
      dipakai (Bybit/OKX/Binance) untuk memastikan fallback chain-nya
      bekerja seperti yang diharapkan di lingkungan GitHub Actions kamu.

## 13. Potensi masalah dan cara debugging

- **Semua run gagal, log menunjukkan Binance 451** → ini yang sudah
  diprediksi di bagian 2, wajar. Selama Bybit atau OKX berhasil, bot tetap
  jalan normal (Binance cuma fallback terakhir).
- **Bybit/OKX juga ikut gagal dari runner GitHub tertentu** → cek pesan
  error di log (`fetch_bybit failed (...)`, dst.) untuk tahu apakah itu
  HTTP 403/451 (kemungkinan diblokir) atau timeout (jaringan lambat).
  Kalau memang diblokir, tambahkan 1 fungsi fallback baru (misalnya untuk
  Gate.io atau MEXC) di `exchanges.py`, masukkan ke `FALLBACK_CHAIN`.
- **`git push` gagal di step terakhir workflow** (run merah, "Could not push the
  updated state") → biasanya karena branch protection rule di repo yang melarang push langsung ke branch utama.
  Kalau ini terjadi, masuk ke **Settings → Branches** di repo dan izinkan
  GitHub Actions untuk push, atau pindahkan `data/history.json` ke lokasi
  penyimpanan lain (di luar cakupan versi sederhana ini).
- **Field 1H/4H/24H terus "N/A"** → wajar untuk beberapa run pertama
  (butuh histori yang cukup dekat dengan window waktu itu). Kalau setelah
  24+ jam berjalan masih "N/A" semua, cek apakah `data/history.json`
  benar-benar ter-commit tiap run (lihat commit history repo).
- **Discord tidak menerima pesan sama sekali** → cek apakah
  `DISCORD_WEBHOOK_URL` di GitHub Secrets sudah benar (bukan URL yang
  sudah dihapus/direset dari sisi Discord), dan cek log run untuk pesan
  `Webhook rejected the message: HTTP ...`.
- **Ada 2 message OI + Funding di channel** → normal sementara kalau hapus message lama
  gagal (log: `still pending deletion`); hilang sendiri di run berikutnya. Kalau bertahan
  lama: cek isi `data/message_state.json` di repo, atau ada message sisa dari sebelum versi ini (hapus manual).
- **Message lama tidak pernah terhapus** → pastikan `data/message_state.json` ikut ter-commit
  tiap run (lihat commit history repo) dan webhook yang dipakai tidak diganti.
- **Rate limit dari exchange (429)** → sudah ditangani otomatis lewat
  retry dengan backoff di `_get_json()`; untuk update tiap jam, jarang
  sekali kena rate limit karena frekuensi call-nya rendah.
