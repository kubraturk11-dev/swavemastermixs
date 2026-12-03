"""
Sensywave mastering engine: one finished song in, a mastered song out.

Chain (every style uses the same stages, with different settings):
  1. Decode any format with ffmpeg -> 44.1 kHz stereo float
  2. Bring to a -18 LUFS working level so thresholds behave the same for every song
  3. Tonal balance: measure the song's spectrum per octave and gently correct it
     toward a reference curve (partial, capped). This adapts to each song.
  4. Style tone EQ: low shelf, mid peaks, high shelf
  5. Tape-style saturation (parallel, warm styles)
  6. Transient shaper (punchy style)
  7. Glue compressor
  8. Stereo: mono bass below 120 Hz, side widening and side "air"
  9. Gain + true-peak lookahead limiter to the target LUFS, -1 dBTP ceiling
"""
from __future__ import annotations

import subprocess
from dataclasses import asdict, dataclass

import numpy as np
import pyloudnorm as pyln
from pedalboard import (
    Compressor,
    HighpassFilter,
    HighShelfFilter,
    LowShelfFilter,
    PeakFilter,
    Pedalboard,
)
from scipy.ndimage import minimum_filter1d, uniform_filter1d
from scipy.signal import butter, resample_poly, sosfiltfilt, welch

SR = 44100


# --------------------------------------------------------------------------- #
# Styles
# --------------------------------------------------------------------------- #
# low/high: (frequency Hz, gain dB) shelves. peaks: (frequency Hz, gain dB, Q).
# sat: parallel saturation mix 0..1. transient: punch amount 0..1.
# comp: (threshold dB at -18 LUFS working level, ratio, attack ms, release ms).
# width_db: side boost above 120 Hz. side_air_db: high shelf on the side channel only.
# mono_bass: fold everything below 120 Hz to mono. release: limiter release ms.
# tonal: how strongly the song's measured tonal balance is pulled toward the reference curve.
STYLES: dict[str, dict] = {
    "universal": dict(
        label="Universal / Release Ready",
        desc="Balanced, loud and polished. A safe choice for most genres.",
        tonal=0.5,
        low=(100, 0.5), peaks=[(300, -0.5, 1.0)], high=(12000, 0.8),
        sat=0.1, transient=0.0, comp=(-20, 2.0, 30, 150),
        width_db=0.5, side_air_db=0.5, mono_bass=True, release=120,
    ),
    "clean": dict(
        label="Clean / Transparent",
        desc="Minimal colour. Your mix as it is, just louder and safer.",
        tonal=0.25,
        low=(100, 0.0), peaks=[], high=(12000, 0.5),
        sat=0.0, transient=0.0, comp=(-16, 1.5, 30, 200),
        width_db=0.0, side_air_db=0.0, mono_bass=False, release=150,
    ),
    "punchy": dict(
        label="Punchy / Dynamic",
        desc="Harder-hitting drums, tight low end, more impact.",
        tonal=0.35,
        low=(60, 1.5), peaks=[(250, -1.0, 1.0), (2500, 1.0, 0.8)], high=(12000, 0.5),
        sat=0.1, transient=0.9, comp=(-18, 2.5, 40, 80),
        width_db=0.0, side_air_db=0.0, mono_bass=True, release=60,
    ),
    "wide": dict(
        label="Wide / Immersive",
        desc="Bigger stereo image and open highs, with bass kept solid in mono.",
        tonal=0.35,
        low=(100, 0.5), peaks=[(300, -0.5, 1.0)], high=(12000, 1.0),
        sat=0.0, transient=0.0, comp=(-18, 1.8, 30, 200),
        width_db=3.0, side_air_db=2.0, mono_bass=True, release=150,
    ),
    "dark": dict(
        label="Dark / Cinematic",
        desc="Warm, deep and smooth. Softer highs and heavier lows.",
        tonal=0.25,
        low=(80, 2.0), peaks=[(250, -1.0, 1.0), (3500, -1.5, 0.8)], high=(8000, -3.0),
        sat=0.25, transient=0.0, comp=(-20, 2.0, 40, 300),
        width_db=1.0, side_air_db=0.0, mono_bass=True, release=250,
    ),
}


@dataclass
class MasterSettings:
    style: str = "universal"
    intensity: float = 1.0      # 0..1.5, scales how strongly the style is applied
    bass_db: float = 0.0        # user offset on the low shelf
    bright_db: float = 0.0      # user offset on the high shelf
    width_db: float = 0.0       # user offset on stereo width
    target_lufs: float = -14.0
    ceiling_dbtp: float = -1.0


# --------------------------------------------------------------------------- #
# Audio I/O and measurement
# --------------------------------------------------------------------------- #
def db2lin(db):
    return (10.0 ** (np.asarray(db, dtype=np.float32) / 20.0)).astype(np.float32)


def load_audio(path: str) -> np.ndarray:
    """Decode any format (wav, mp3, m4a, flac...) to (n, 2) float32 with ffmpeg."""
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-f", "f32le", "-ac", "2", "-ar", str(SR), "pipe:1"]
    try:
        raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    except subprocess.CalledProcessError:
        raise ValueError("Could not read the audio file. It may be corrupted or not an audio file.")
    audio = np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).copy()
    if audio.shape[0] < SR:
        raise ValueError("The audio file is too short or could not be read.")
    if np.max(np.abs(audio)) < 1e-5:
        raise ValueError("The audio file is silent.")
    return audio


def save_wav(path: str, audio: np.ndarray):
    import soundfile as sf
    sf.write(path, audio, SR, subtype="PCM_24")


def save_mp3(path: str, audio: np.ndarray, bitrate: str = "320k"):
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ac", "2", "-ar", str(SR),
           "-i", "pipe:0", "-codec:a", "libmp3lame", "-b:a", bitrate, path]
    subprocess.run(cmd, input=audio.astype(np.float32).tobytes(), check=True)


_meter = pyln.Meter(SR)


def lufs(audio: np.ndarray) -> float:
    val = _meter.integrated_loudness(audio)
    return float(val) if np.isfinite(val) else -70.0


def normalize_lufs(audio: np.ndarray, target: float) -> np.ndarray:
    return (audio * db2lin(target - lufs(audio))).astype(np.float32)


def oversampled_peaks(audio: np.ndarray, chunk_s: float = 10.0) -> np.ndarray:
    """Per-sample peak of the 4x oversampled signal (n,). Chunked to keep memory low."""
    n = len(audio)
    out = np.zeros(n, dtype=np.float32)
    step, pad = int(chunk_s * SR), 256
    for start in range(0, n, step):
        a, b = max(0, start - pad), min(n, start + step + pad)
        for ch in range(audio.shape[1]):
            up = np.abs(resample_poly(audio[a:b, ch].astype(np.float32), 4, 1)).astype(np.float32)
            pk = up[: (b - a) * 4].reshape(-1, 4).max(axis=1)
            seg = pk[start - a : start - a + min(step, n - start)]
            np.maximum(out[start : start + len(seg)], seg, out=out[start : start + len(seg)])
    return out


def true_peak_db(audio: np.ndarray) -> float:
    return float(20 * np.log10(max(float(oversampled_peaks(audio).max()), 1e-9)))


def side_to_mid_db(audio: np.ndarray) -> float:
    """Stereo width indicator: side energy relative to mid energy (dB). Higher = wider."""
    m = (audio[:, 0] + audio[:, 1]) / 2
    s = (audio[:, 0] - audio[:, 1]) / 2
    return float(10 * np.log10((np.mean(s**2) + 1e-12) / (np.mean(m**2) + 1e-12)))


def envelope(mono: np.ndarray, attack_ms: float, release_ms: float) -> np.ndarray:
    """Attack/release follower computed on 64-sample blocks (fast enough in pure Python)."""
    block = 64
    n = len(mono) // block * block
    rect = np.abs(mono[:n]).reshape(-1, block).max(axis=1)
    a = np.exp(-block / (SR * attack_ms / 1000))
    r = np.exp(-block / (SR * release_ms / 1000))
    env = np.empty_like(rect)
    prev = 0.0
    for i, x in enumerate(rect):
        coef = a if x > prev else r
        prev = coef * prev + (1 - coef) * x
        env[i] = prev
    full = np.repeat(env, block)
    if len(full) < len(mono):
        full = np.pad(full, (0, len(mono) - len(full)), mode="edge")
    return full


def split_band(x: np.ndarray, sos) -> tuple[np.ndarray, np.ndarray]:
    """Zero-phase split: band + rest == x exactly."""
    band = sosfiltfilt(sos, x, axis=0).astype(np.float32)
    return band, x - band


def correlation(audio: np.ndarray) -> float:
    """Stereo correlation: 1 = mono, 0 = very wide, below 0 = phase problems in mono."""
    l, r = audio[:, 0], audio[:, 1]
    d = np.sqrt(np.sum(l * l) * np.sum(r * r))
    return float(np.sum(l * r) / d) if d > 0 else 1.0


# --------------------------------------------------------------------------- #
# Processing stages
# --------------------------------------------------------------------------- #
# Reference tonal curve: energy per octave band (dB) relative to the 500 Hz-2 kHz average.
# A generic "modern commercial master" shape. Corrections are partial and capped, so a
# song is nudged toward it, never forced onto it.
BANDS = [63, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
TARGET = [4.0, 4.0, 2.0, 0.5, 0.0, -1.5, -4.0, -7.0, -13.0]
CAP_BOOST = [1.5, 2.0, 2.0, 2.0, 2.0, 2.0, 2.0, 2.0, 1.5]  # careful with sub and top octave
CAP_CUT = -2.5


def band_levels(audio: np.ndarray) -> np.ndarray:
    f, psd = welch(audio.mean(axis=1), fs=SR, nperseg=8192)
    lv = []
    for c in BANDS:
        lo, hi = c / np.sqrt(2), min(c * np.sqrt(2), SR / 2 - 1)
        band = (f >= lo) & (f < hi)
        lv.append(10 * np.log10(np.sum(psd[band]) + 1e-20))
    lv = np.array(lv)
    return lv - lv[3:6].mean()


def tonal_balance(x: np.ndarray, amount: float) -> tuple[np.ndarray, list[dict]]:
    """Measure the song, then EQ it part of the way toward the reference curve."""
    if amount <= 0:
        return x, []
    meas = band_levels(x)
    moves, fx = [], []
    for c, t, m, hi in zip(BANDS, TARGET, meas, CAP_BOOST):
        g = round(float(np.clip((t - m) * amount, CAP_CUT, hi)), 1)
        if abs(g) < 0.3:
            continue
        moves.append({"hz": c, "db": g})
        if c == BANDS[0]:
            fx.append(LowShelfFilter(cutoff_frequency_hz=90, gain_db=g, q=0.7))
        elif c == BANDS[-1]:
            fx.append(HighShelfFilter(cutoff_frequency_hz=11000, gain_db=g, q=0.7))
        else:
            fx.append(PeakFilter(cutoff_frequency_hz=c, gain_db=g, q=1.2))
    return (Pedalboard(fx)(x.T, SR).T.astype(np.float32) if fx else x), moves


def tone_eq(x: np.ndarray, st: dict, k: float, bass_db: float, bright_db: float) -> np.ndarray:
    lf, lg = st["low"]
    hf, hg = st["high"]
    fx = [HighpassFilter(cutoff_frequency_hz=22)]
    if lg * k + bass_db:
        fx.append(LowShelfFilter(cutoff_frequency_hz=lf, gain_db=lg * k + bass_db))
    for f, g, q in st["peaks"]:
        fx.append(PeakFilter(cutoff_frequency_hz=f, gain_db=g * k, q=q))
    if hg * k + bright_db:
        fx.append(HighShelfFilter(cutoff_frequency_hz=hf, gain_db=hg * k + bright_db))
    return Pedalboard(fx)(x.T, SR).T


def saturate(x: np.ndarray, mix: float) -> np.ndarray:
    """Parallel tape-style saturation. A small bias adds even harmonics (the 'warm' part)."""
    if mix <= 0:
        return x
    drive, bias = 2.5, 0.08
    wet = (np.tanh(drive * (x + bias)) - np.tanh(drive * bias)) / drive
    out = x * (1 - mix) + wet.astype(np.float32) * mix
    return Pedalboard([HighpassFilter(cutoff_frequency_hz=18)])(out.T, SR).T  # remove DC from the bias


def shape_transients(x: np.ndarray, amount: float) -> np.ndarray:
    """Boost the attack of hits: fast envelope vs slow envelope, up to +4 dB."""
    if amount <= 0:
        return x
    mono = x.mean(axis=1)
    fast = envelope(mono, 0.5, 40)
    slow = envelope(mono, 15, 250)
    ratio_db = 20 * np.log10((fast + 1e-6) / (slow + 1e-6))
    gain_db = np.clip(ratio_db * amount, 0, 4.0)
    gain_db = uniform_filter1d(gain_db, size=128)  # no clicks from block steps
    return (x * db2lin(gain_db)[:, None]).astype(np.float32)


def compress(x: np.ndarray, comp: tuple, k: float) -> np.ndarray:
    thr, ratio, atk, rel = comp
    ratio = 1 + (ratio - 1) * min(k, 1.5)
    if ratio <= 1.01:
        return x
    return Pedalboard([Compressor(threshold_db=thr, ratio=ratio, attack_ms=atk, release_ms=rel)])(x.T, SR).T


def stereo(x: np.ndarray, mono_bass: bool, width_db: float, side_air_db: float) -> np.ndarray:
    if not mono_bass and abs(width_db) < 0.05 and abs(side_air_db) < 0.05:
        return x
    m = (x[:, 0] + x[:, 1]) / 2
    s = (x[:, 0] - x[:, 1]) / 2
    hp = butter(2, 120, btype="highpass", fs=SR, output="sos")
    s_high, s_low = split_band(s, hp)
    if side_air_db:
        s_high = Pedalboard([HighShelfFilter(cutoff_frequency_hz=8000, gain_db=side_air_db)])(
            s_high[None, :].astype(np.float32), SR)[0]
    s_high = s_high * db2lin(width_db)
    # Mono-compatibility guard: keep side energy at most 80% of mid energy
    rms_m, rms_s = np.sqrt(np.mean(m**2)) + 1e-9, np.sqrt(np.mean(s_high**2))
    if width_db > 0 and rms_s / rms_m > 0.8:
        s_high = s_high * (0.8 * rms_m / rms_s)
    s_new = s_high + (0 if mono_bass else s_low)
    return np.stack([m + s_new, m - s_new], axis=1).astype(np.float32)


def limit(audio: np.ndarray, ceiling_db: float, lookahead_ms: float = 5.0, release_ms: float = 120.0) -> np.ndarray:
    """Lookahead brickwall limiter measured on the 4x oversampled signal (catches true peaks)."""
    ceiling = db2lin(ceiling_db)
    n = len(audio)
    g_req = np.minimum(1.0, ceiling / np.maximum(oversampled_peaks(audio), 1e-9))
    L = max(1, int(lookahead_ms / 1000 * SR))
    g_hold = minimum_filter1d(g_req, size=L, origin=-(L // 2), mode="nearest")  # min over next L samples
    blk = 32
    m = int(np.ceil(n / blk))
    gb = np.pad(g_hold, (0, m * blk - n), mode="edge").reshape(m, blk).min(axis=1)
    r = np.exp(-blk / (SR * release_ms / 1000))
    out_b = np.empty_like(gb)
    prev = 1.0
    for i, g in enumerate(gb):
        prev = g if g < prev else r * prev + (1 - r) * g
        out_b[i] = prev
    g_rel = np.repeat(out_b, blk)[:n]
    g_smooth = uniform_filter1d(g_rel, size=L, origin=(L - 1) // 2, mode="nearest")  # mean over previous L
    return (audio * g_smooth[:, None]).astype(np.float32)


def loudness_to_target(x: np.ndarray, target_lufs: float, ceiling_dbtp: float = -1.0, release_ms: float = 120.0) -> np.ndarray:
    gain_db = target_lufs - lufs(x)
    out = x
    for _ in range(8):
        out = limit(x * db2lin(gain_db), ceiling_dbtp - 0.1, release_ms=release_ms)
        err = target_lufs - lufs(out)
        if abs(err) < 0.15:
            break
        gain_db += err * (1.5 if err > 0 else 1.0)  # the limiter eats part of every boost
    tp = true_peak_db(out)
    if tp > ceiling_dbtp:
        out = out * db2lin(ceiling_dbtp - tp)
    return out.astype(np.float32)


# --------------------------------------------------------------------------- #
# Main entry
# --------------------------------------------------------------------------- #
def master_track(path: str, s: MasterSettings) -> dict:
    if s.style not in STYLES:
        raise ValueError(f"Unknown style: {s.style}")
    st = STYLES[s.style]
    k = max(0.0, min(1.5, s.intensity))

    original = load_audio(path)
    input_lufs, input_tp = lufs(original), true_peak_db(original)

    x = normalize_lufs(original, -18.0)
    x, eq_moves = tonal_balance(x, st["tonal"] * min(k, 1.0))
    x = tone_eq(x, st, k, s.bass_db, s.bright_db)
    x = saturate(x, st["sat"] * k)
    x = shape_transients(x, st["transient"] * k)
    x = compress(x, st["comp"], k)
    x = stereo(x, st["mono_bass"], st["width_db"] * k + s.width_db, st["side_air_db"] * k)
    final = loudness_to_target(x, s.target_lufs, s.ceiling_dbtp, st["release"])

    # The original, raised to the same loudness, so the A/B compare is about tone, not volume
    before = loudness_to_target(normalize_lufs(original, -18.0), s.target_lufs, s.ceiling_dbtp)

    return {
        "final": final,
        "before": before,
        "stats": {
            "style": st["label"],
            "input_lufs": round(input_lufs, 1),
            "input_true_peak_db": round(input_tp, 2),
            "lufs": round(lufs(final), 1),
            "true_peak_db": round(true_peak_db(final), 2),
            "duration_s": round(len(final) / SR, 1),
            "correlation": {"before": round(correlation(original), 2), "after": round(correlation(final), 2)},
            "tonal_moves": eq_moves,
            "settings": asdict(s),
        },
    }
