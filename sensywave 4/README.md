# Sensywave — AI Mastering

Kullanıcı bitmiş şarkısını (tek dosya) yükler, bir stil ve ses yüksekliği seçer. Sensywave şarkıyı master'lar.

## Stiller

| Stil | Ne yapar |
|---|---|
| **Universal / Release Ready** | Dengeli, yüksek ve parlak. Çoğu tür için güvenli seçim. |
| **Clean / Transparent** | Minimum renk. Mix'i olduğu gibi bırakır, sadece daha yüksek ve güvenli yapar. |
| **Punchy / Dynamic** | Davul vuruşlarını öne çıkarır (transient shaper), sıkı alt frekans, daha fazla vurgu. |
| **Wide / Immersive** | Daha geniş stereo ve açık tizler. Bas mono tutulur, mono uyumluluğu korunur. |
| **Dark / Cinematic** | Sıcak, derin ve yumuşak. Tizler kısılır, altlar güçlenir, analog tarzı saturasyon eklenir. |

## İşlem zinciri

1. Dosya ffmpeg ile çözülür (WAV, MP3, FLAC, M4A, AIFF, OGG).
2. Şarkı −18 LUFS çalışma seviyesine getirilir. Böylece kompresör eşikleri her şarkıda aynı davranır.
3. **Tonal denge:** Şarkının frekans dengesi oktav bantlarında ölçülür ve bir referans eğriye doğru kısmen düzeltilir (en fazla +2 / −2.5 dB). Bu adım her şarkıya göre değişir.
4. Stilin kendi EQ'su uygulanır: bas, orta ve tiz.
5. Saturasyon (Dark ve Universal stillerinde) ve transient shaper (Punchy stilinde) uygulanır.
6. Glue kompresör uygulanır.
7. Stereo işleme: 120 Hz altı mono yapılır, stereo genişletilir. Mono uyumluluğu için bir güvenlik sınırı var.
8. Ses yüksekliği hedef LUFS'a getirilir. Ani tepeleri önceden gören (lookahead) ve örnekler arası tepeleri de yakalayan bir limiter kullanılır, tavan −1 dBTP.

Sonuç ekranında "Original" ile "Sensywave" arasında geçiş yapılır. Original da aynı ses yüksekliğine getirildiği için yalnızca ton farkı duyulur, ses seviyesi farkı değil. Ekranda ayrıca "What Sensywave changed" bölümünde yapılan EQ hareketleri ve stereo değişikliği gösterilir.

İnce ayarlar: stil yoğunluğu (0–150%), bas, parlaklık ve stereo genişlik (±4 dB).

```
sensywave/
├── backend/
│   ├── app.py         ← API (FastAPI) + siteyi servis eder
│   └── mastering.py   ← mastering motoru ve stiller
├── frontend/
│   └── index.html     ← site (tek dosya, İngilizce arayüz)
├── requirements.txt
└── Dockerfile
```

---

## 1. Kendi bilgisayarında çalıştır

Gerekenler: **Python 3.10+** ve **ffmpeg**.
- macOS: `brew install ffmpeg`
- Ubuntu: `sudo apt install ffmpeg`
- Windows: https://ffmpeg.org/download.html (sonra PATH'e ekle)

```bash
cd sensywave
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cd backend
uvicorn app:app --reload --port 8000
```

Tarayıcıda **http://localhost:8000** adresini aç.

## 2. Docker ile çalıştır

```bash
docker build -t sensywave .
docker run -p 8000:8000 sensywave
```

## 3. İnternette yayına al

**Kolay yol: Railway veya Render**
1. Projeyi GitHub'a yükle.
2. Railway (railway.app) veya Render (render.com) üzerinde "New Project → GitHub repo" seç.
3. Dockerfile otomatik algılanır. `PORT` değişkenini platform verir.
4. En az **2 GB RAM** seç. 3 dakikalık bir şarkı işlenirken yaklaşık 0.9 GB bellek kullanılır ve aynı anda iki iş çalışabilir.

**Ucuz ve güçlü yol: VPS (Hetzner, DigitalOcean vb.)**
```bash
git clone <repo> && cd sensywave
docker build -t sensywave .
docker run -d --restart always -p 8000:8000 sensywave
```
Önüne Caddy koyarak HTTPS ve alan adı bağla:
```
sensywave.com {
    reverse_proxy localhost:8000
}
```

## Ayarlar (ortam değişkenleri)

| Değişken | Varsayılan | Açıklama |
|---|---|---|
| `SENSYWAVE_MAX_MB` | 80 | Yükleme sınırı |
| `SENSYWAVE_KEEP_MINUTES` | 60 | Sonuç dosyaları kaç dakika sonra silinsin |
| `SENSYWAVE_JOBS` | sistem temp | Geçici dosya klasörü |

## API

`GET /api/styles`: stil listesi ve açıklamaları.

`POST /api/master` (multipart form)

| Alan | Açıklama |
|---|---|
| `song` | Ses dosyası |
| `style` | `universal`, `clean`, `punchy`, `wide`, `dark` |
| `target_lufs` | −20 … −7 (−14 streaming, −11 yüksek, −9 kulüp) |
| `intensity` | 0 … 1.5 (stil ne kadar güçlü uygulansın) |
| `bass_db`, `bright_db`, `width_db` | −4 … +4 dB |

Dönüş: `{ id, stats: {lufs, true_peak_db, input_lufs, tonal_moves, correlation, ...}, files: {before, mp3, wav} }`

## Ayar yapmak ve sonraki adımlar

- Stillerin değerleri `backend/mastering.py` içindeki `STYLES` sözlüğünde. Tonal denge için referans eğri aynı dosyada, `TARGET` adıyla duruyor. Bunlar genel başlangıç değerleri. **Gerçek şarkılarla dinleyip ayarla.**
- 3 dakikalık bir şarkının işlenmesi yaklaşık 15 saniye sürer. Çok kullanıcı olursa işleri bir kuyruğa (Redis + RQ/Celery) al.
- Bu sistem kural tabanlı ve analize dayalı bir zincir. Her şarkıyı ölçüp ona göre ayarlıyor, ama eğitilmiş bir makine öğrenmesi modeli içermiyor.
- Eklenebilecekler: referans şarkıya göre master (Matchering, GPL lisanslı), üyelik ve ödeme (Supabase Auth, Stripe veya Iyzico), ücretsiz önizleme ile ücretli indirme.
