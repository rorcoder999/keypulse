"""KeyPulse - music-reactive lighting for the Acer Predator 4-zone RGB keyboard.

Listens to whatever is playing on the default speakers (WASAPI loopback), detects
beats and frequency bands, and drives the keyboard's four lighting zones through
the OpenRGB server that Acer's own lighting service (AcerLightingService) runs on
localhost:6742. No admin rights needed.

CLI:
  python keypulse.py                 open the app
  python keypulse.py --set R,G,B     set all zones to one colour (static) and exit
  python keypulse.py --diag          10 s headless run, logs to keypulse.log
"""
from __future__ import annotations

import json
import math
import os
import random
import sys
import threading
import time
import traceback
import warnings

import numpy as np

APP = "KeyPulse"
CONFIG_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
LOG_PATH = os.path.join(CONFIG_DIR, "keypulse.log")
NZ = 4  # keyboard zones, left to right
ORGB_HOST, ORGB_PORT = "127.0.0.1", 6742


def log(msg: str) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- keyboard
class AcerKeyboard:
    """Keyboard (and optionally lid logo) via Acer's OpenRGB server. Use from one thread only."""

    def __init__(self, fallback_mode: str = "BREATHING") -> None:
        from openrgb import OpenRGBClient
        from openrgb.utils import DeviceType

        try:
            self.client = OpenRGBClient(ORGB_HOST, ORGB_PORT, APP)
        except Exception as e:
            raise RuntimeError("Acer lighting server not reachable on localhost:6742 "
                               "(is AcerLightingService running?)") from e
        devs = self.client.devices
        self.kb = (next((d for d in devs if d.type == DeviceType.KEYBOARD), None)
                   or next((d for d in devs if "keyboard" in d.name.lower()), None))
        if self.kb is None:
            raise RuntimeError("no keyboard found on the Acer lighting server")
        self.logo = next((d for d in devs if "logo" in d.name.lower()), None)
        self.n = len(self.kb.leds)
        self.orig_kb_mode = self.kb.active_mode
        if self.kb.modes[self.orig_kb_mode].name.lower() == "direct":
            # a previous session didn't hand back; use the last known PredatorSense effect instead
            names = [m.name.lower() for m in self.kb.modes]
            if fallback_mode.lower() in names:
                self.orig_kb_mode = names.index(fallback_mode.lower())
        self.orig_kb_name = self.kb.modes[self.orig_kb_mode].name
        self.orig_logo_mode = self.logo.active_mode if self.logo else None
        self.direct = False
        self.logo_direct = False

    def _rgb(self, c):
        from openrgb.utils import RGBColor
        return RGBColor(*(max(0, min(255, int(v))) for v in c))

    def direct_full(self, dev) -> None:
        """Direct mode at the device's full hardware brightness (the logo defaults to 50 %)."""
        idx = next((i for i, m in enumerate(dev.modes) if m.name.lower() == "direct"), None)
        if idx is None:
            dev.set_mode("Direct")
            return
        m = dev.modes[idx]
        if getattr(m, "brightness_max", None) is not None:
            m.brightness = m.brightness_max
        self.set_mode_safe(dev, idx)

    def set_zones(self, colors) -> None:
        if not self.direct:
            self.direct_full(self.kb)
            self.direct = True
        cols = [self._rgb(colors[i % len(colors)]) for i in range(self.n)]
        self.kb.set_colors(cols, fast=True)

    def set_logo(self, color) -> None:
        if not self.logo:
            return
        if not self.logo_direct:
            self.direct_full(self.logo)
            self.logo_direct = True
        self.logo.set_color(self._rgb(color), fast=True)

    @staticmethod
    def set_mode_safe(dev, mode_idx) -> None:
        """Switch to one of the device's own modes. Acer's server reports some modes with colour data the
        openrgb-python validator rejects; the server accepts them as-is, so skip validation if needed."""
        mode = dev.modes[mode_idx]
        try:
            dev.set_mode(mode)
        except ValueError:
            mode.validate = lambda *a, **k: None
            dev.set_mode(mode)

    def restore(self) -> None:
        """Hand the lights back to Acer's original hardware effect."""
        if self.direct:
            self.set_mode_safe(self.kb, self.orig_kb_mode)
            self.direct = False
        if self.logo and self.logo_direct:
            self.set_mode_safe(self.logo, self.orig_logo_mode)
            self.logo_direct = False

    def set_static(self, rgb) -> None:
        self.kb.set_mode("STATIC")
        self.kb.set_color(self._rgb(rgb))

    def close(self) -> None:
        try:
            self.client.disconnect()
        except Exception:
            pass


# --------------------------------------------------------------------------- settings
PRESETS = {
    "Predator": ["#00AEC7", "#0050FF", "#9600FF"],
    "Rainbow": ["#FF0000", "#FF8000", "#FFFF00", "#00FF00", "#00FFFF", "#0040FF", "#A000FF"],
    "Neon": ["#FF00B4", "#8C00FF", "#00DCFF"],
    "Fire": ["#FF0000", "#FF5000", "#FFB400"],
    "Ocean": ["#0030FF", "#00AAFF", "#00FFC8"],
    "Toxic": ["#40FF00", "#00FF80", "#C0FF00"],
    "Sunset": ["#FF2060", "#FF7030", "#8020FF"],
    "Ice": ["#FFFFFF", "#80D0FF", "#0080FF"],
}

MODES = {
    "Beat Pulse": "Whole keyboard flashes on every beat, then fades. Next colour each beat.",
    "Beat Wave": "Each beat sends a pulse sweeping across the four zones.",
    "Beat Switch": "Colour snaps to the next one on every beat (no fade).",
    "Multi-Colour Beat": "Every beat, each of the 4 zones jumps to a different colour from your list.",
    "Colour Chase": "Every beat, colours slide one zone to the right and a new colour enters zone 1.",
    "Instrument Split": "Drums on the keyboard: kick lights zones 1-2, snare zone 3, hi-hats zone 4 (colours 1/2/3).",
    "Strobe": "Hard flash on strong beats only, dark in between.",
    "Spectrum": "Zones = bass / low-mid / high-mid / treble. Your colours across the zones.",
    "Mood": "Colour follows how bright the music sounds; brightness follows loudness.",
    "VU Meter": "Zones fill left to right with loudness.",
    "Screen Sync": "Keyboard copies the colours on your screen (left → right strips → zones 1–4).",
    "Screen + Beat": "Screen colours, and the keyboard pulses brighter on every beat.",
    "Static": "Plain colours, no music reaction (zone i uses colour i).",
}

DEFAULTS = {
    "mode": "Beat Pulse",
    "colors": PRESETS["Predator"],
    "order": "Sequential",          # Sequential | Random | Ping-pong
    "beat_sensitivity": 1.0,         # 0.3 .. 2.5
    "beat_source": "Bass (kick)",    # Bass (kick) | Full range
    "min_gap_ms": 220,
    "fade_ms": 450,
    "react_gain": 1.0,               # spectrum / meter sensitivity
    "min_brightness": 20,            # %
    "max_brightness": 100,           # %
    "idle_color_cycle": True,        # slowly drift colours in Spectrum/Mood
    "sync_logo": False,              # also drive the lid logo LED
    "predict_beats": True,           # lock to the tempo and fire flashes early
    "acer_mode": "BREATHING",        # PredatorSense effect to hand back to on pause/close
    "beat_lead_ms": 50,              # how early predicted flashes fire (compensates light delay)
    "screen_layout": "Per zone (left → right)",   # | Whole screen (one colour)
    "screen_boost": 1.4,             # saturation boost for screen colours
    "screen_smooth": 0.35,           # 0 = instant .. 1 = very smooth
    "screen_follow_brightness": True,  # dark scenes dim the keyboard
    "auto_screen": True,             # no music playing -> Screen Sync at full brightness
    "rumble": True,                  # vibrate an Xbox-compatible controller on the beat (songs only)
    "rumble_strength": 60,           # %
    "razer_sync": True,              # mirror the keyboard onto a Razer mouse (Chroma SDK, lighting only)
    "drop_burst": True,              # white flash + strobe when the beat drops after a build-up
    "album_colors": True,            # use the playing song's album-art colours (when it has a cover)
    "auto_trigger": "Music (not speech)",  # | Any sound  (what counts as music for auto_screen)
    "ui_tab": 0,                     # last settings tab shown
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    if cfg["mode"] not in MODES:
        cfg["mode"] = DEFAULTS["mode"]
    if not cfg["colors"]:
        cfg["colors"] = list(DEFAULTS["colors"])
    if cfg["auto_trigger"] not in ("Music (not speech)", "Any sound"):
        cfg["auto_trigger"] = DEFAULTS["auto_trigger"]
    return cfg


def save_config(cfg: dict) -> None:
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError as e:
        log(f"save config failed: {e}")


def hex_to_rgb(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def rgb_to_hex(rgb) -> str:
    return "#%02X%02X%02X" % tuple(max(0, min(255, int(round(c)))) for c in rgb)


def palette_at(colors, t: float):
    """Cyclic interpolation through the user's colour list, t in [0,1)."""
    n = len(colors)
    if n == 1:
        return colors[0]
    t = (t % 1.0) * n
    i = int(t) % n
    f = t - int(t)
    a, b = colors[i], colors[(i + 1) % n]
    return tuple(a[k] + (b[k] - a[k]) * f for k in range(3))


# --------------------------------------------------------------------------- audio
SR = 48000
HOP = 512                      # ~10.7 ms per analysis step
NFFT = 2048
HIST = int(1.3 * SR / HOP)     # ~1.3 s of onset history
MAX_BACKLOG = int(0.08 * SR)   # drop audio older than ~80 ms instead of lagging behind
ENV_LEN = int(4.0 * SR / HOP)  # onset envelope used for tempo tracking (~4 s)
BANDS = [(30, 150), (150, 600), (600, 3000), (3000, 12000)]
SNARE_RATIO = 0.1              # snare onset needs >= this x the hi-hat band's energy rise


class Analyzer(threading.Thread):
    """Captures system audio and publishes features: band levels, loudness, centroid, beats."""

    def __init__(self, cfg: dict) -> None:
        super().__init__(daemon=True)
        self.cfg = cfg
        self.running = True
        self.device = "—"
        self.error = ""
        self.beats = 0          # increments on every detected beat
        self.beat_strength = 0.0
        self.levels = [0.0] * NZ
        self.loud = 0.0
        self.centroid = 0.5
        self.last_audio = 0.0
        self.bpm = 0.0

        freqs = np.fft.rfftfreq(NFFT, 1 / SR)
        self.masks = [(freqs >= lo) & (freqs < hi) for lo, hi in BANDS]
        self.full_mask = (freqs >= 30) & (freqs < 12000)
        # instrument split: kick / snare / hi-hats, each with its own onset detector
        self.inst_masks = [(freqs >= 40) & (freqs < 130), (freqs >= 1800) & (freqs < 6000), (freqs >= 8000) & (freqs < 16000)]
        self.inst_prev = None
        self.inst_hist = [[], [], []]
        self.inst_hits = [0, 0, 0]          # counters (renderer watches for changes)
        self.inst_strength = [0.0, 0.0, 0.0]
        self.inst_last = [0.0, 0.0, 0.0]
        self.freqs = freqs
        self.window = np.hanning(NFFT).astype(np.float32)
        self.buf = np.zeros(NFFT, dtype=np.float32)
        self.peak = np.full(NZ, -60.0)
        self.loud_peak = -60.0
        self.hist = []           # recent onset-strength values
        self.prev_spec = None
        self.last_onset_t = 0.0
        self.beat_times = []     # times of real (detected) onsets
        self.period = 0.0        # locked beat period in s (0 = not locked)
        self.anchor = 0.0        # time of a beat on the tracked beat grid
        self.env = []            # onset-strength envelope (one value per HOP)
        self.silent_since = None
        self.next_track = 0.0
        self.last_flash = 0.0
        self.last_strength = 0.8
        self.dropped = 0.0       # seconds of stale audio skipped
        self.locked = False
        self.music = False       # a song is playing (drives the auto music <-> screen switch)
        self.sound_since = None  # start of the current stretch of continuous sound
        self.last_sound = 0.0
        self.rhythm_t = 0.0      # last time the audio looked like music
        self.rhythm_hist = []    # tracker period at each 0.25 s check
        self.db_hist = []        # per-hop level (dB) over the last ~3 s
        self.gaps = 1.0          # fraction of the last 3 s that is a near-silent gap (speech ~0.2-0.6, music ~0)
        # drop detection: 0.25 s blocks of (bass dB, overall dB) over ~16 s
        self.blk_bass = self.blk_all = 0.0
        self.blk_n = 0
        self.blocks = []
        self.drops = 0           # counter (renderer watches for changes)
        self.drop_t = 0.0
        self.buildup = 0.0       # 0..1 how long the current breakdown has lasted (for display)

    def run(self) -> None:
        import pythoncom
        pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
        import soundcard as sc
        warnings.filterwarnings("ignore", category=sc.SoundcardRuntimeWarning)
        while self.running:
            try:
                spk = sc.default_speaker()
                self.device = spk.name
                mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
                self.error = ""
                with mic.recorder(samplerate=SR, blocksize=HOP) as rec:
                    t_check = time.time()
                    pending = None
                    while self.running:
                        data = rec.record(numframes=None)   # whatever has arrived, never a backlog
                        if len(data) == 0:
                            time.sleep(0.002)
                            continue
                        pending = data if pending is None or len(pending) == 0 else np.concatenate([pending, data])
                        if len(pending) > MAX_BACKLOG:          # we fell behind (busy PC): skip stale audio
                            self.dropped += (len(pending) - HOP) / SR
                            pending = pending[-HOP:]
                        while len(pending) >= HOP:
                            self.process(pending[:HOP])
                            pending = pending[HOP:]
                        if time.time() - t_check > 2.0:  # follow default-device changes
                            t_check = time.time()
                            if sc.default_speaker().name != self.device:
                                break
            except Exception as e:
                self.error = f"audio: {e}"
                log(traceback.format_exc())
                time.sleep(1.0)

    def process(self, data: np.ndarray) -> None:
        now = time.time()
        mono = data.mean(axis=1).astype(np.float32) if data.ndim == 2 else data.astype(np.float32)
        n = len(mono)
        if n >= NFFT:
            self.buf[:] = mono[-NFFT:]
        else:
            self.buf[:-n] = self.buf[n:]
            self.buf[-n:] = mono
        rms = float(np.sqrt(np.mean(mono ** 2)) + 1e-12)
        spec = np.abs(np.fft.rfft(self.buf * self.window)) ** 2
        dt = n / SR
        gain = float(self.cfg["react_gain"])
        rng = 20.0 / max(0.2, gain)           # dB of dynamic range mapped to 0..1

        silent = rms < 2e-4
        # band levels with slowly-decaying per-band auto-gain
        for i, m in enumerate(self.masks):
            db = 10 * math.log10(float(spec[m].mean()) + 1e-12)
            self.peak[i] = max(db, self.peak[i] - 4.0 * dt, -50.0)
            self.levels[i] = 0.0 if silent else min(1.0, max(0.0, (db - (self.peak[i] - rng)) / rng))
        ldb = 20 * math.log10(rms)
        self.loud_peak = max(ldb, self.loud_peak - 3.0 * dt, -45.0)
        self.loud = 0.0 if silent else min(1.0, max(0.0, (ldb - (self.loud_peak - rng)) / rng))
        fs = spec[self.full_mask]
        if fs.sum() > 0:
            c = float((self.freqs[self.full_mask] * fs).sum() / fs.sum())
            self.centroid = min(1.0, max(0.0, (math.log2(max(c, 100)) - math.log2(150)) / (math.log2(5000) - math.log2(150))))

        # onset strength = positive spectral flux in the chosen range
        src = self.masks[0] | self.masks[1] if self.cfg["beat_source"].startswith("Bass") else self.full_mask
        logspec = np.log1p(spec[src] * 1e4)
        if self.prev_spec is None or self.prev_spec.shape != logspec.shape:  # beat source switched
            self.prev_spec = logspec
            self.hist.clear()
        flux = float(np.maximum(logspec - self.prev_spec, 0).mean())
        self.prev_spec = logspec
        self.hist.append(flux)
        if len(self.hist) > HIST:
            self.hist.pop(0)
        # song boundary = silence, or a deep dip below the recent average level (fade-out between songs)
        self.rms_avg = rms if not hasattr(self, "rms_avg") else self.rms_avg + (rms - self.rms_avg) * min(1.0, dt / 4.0)
        quiet = silent or rms < 0.08 * self.rms_avg
        if quiet:
            self.silent_since = self.silent_since or now
            if now - self.silent_since > 0.4 and self.env:   # gap between songs: forget the old rhythm
                self.env.clear()
                self.period = 0.0
        else:
            self.silent_since = None
        self.env.append(0.0 if silent else flux)
        if len(self.env) > ENV_LEN:
            del self.env[0]
        self.db_hist.append(20 * math.log10(rms))   # level history for the music-vs-speech test
        if len(self.db_hist) > 282:                  # ~3 s
            del self.db_hist[0]
        self.blk_bass += float(spec[self.masks[0]].mean())
        self.blk_all += rms * rms
        self.blk_n += 1
        self._instruments(spec, now, silent)
        if not silent:
            if now - self.last_sound > 1.0:      # sound after a real gap starts a new stretch
                self.sound_since = now
            self.last_sound = now
        if now >= self.next_track:
            self.next_track = now + 0.25
            self._track(now)
            self._music_state(now)
            self._drop_check(now)
        if silent or len(self.hist) < 10:
            self.last_audio = now if not silent else self.last_audio
            self._predict(now)
            return
        self.last_audio = now
        h = np.asarray(self.hist)
        mean, std = float(h.mean()), float(h.std())
        sens = float(self.cfg["beat_sensitivity"])
        thresh = mean + std * (2.2 / max(0.3, sens))
        gap = float(self.cfg["min_gap_ms"]) / 1000
        if flux > thresh and flux > 0.01 and now - self.last_onset_t > gap:
            self.last_onset_t = now
            self._real_onset(now, min(1.0, (flux - mean) / (3 * std + 1e-9)))
        self._predict(now)

    # --- beat events: real detections + tempo-locked predictions that fire early -------------
    def _flash(self, now: float, strength: float) -> None:
        self.beat_strength = strength
        self.beats += 1
        self.last_flash = now

    def _track(self, now: float) -> None:
        """Tempo + phase from the onset envelope: autocorrelation picks the beat period,
        folding the envelope at that period picks where the beats fall."""
        hop_s = HOP / SR
        e_raw = np.asarray(self.env, dtype=np.float64)
        n = len(e_raw)
        if n < int(2.5 / hop_s) or now - self.last_onset_t > 2.0:
            self.period = 0.0
            return
        e = (e_raw - e_raw.mean()) * np.linspace(0.4, 1.0, n)        # favour the most recent rhythm
        if e.std() < 1e-9:
            self.period = 0.0
            return
        ac = np.fft.irfft(np.abs(np.fft.rfft(e, 2 * n)) ** 2)[:n]
        lo, hi = int(0.30 / hop_s), min(n - 2, int(1.0 / hop_s))      # 60..200 BPM
        lags = np.arange(lo, hi + 1)
        bpm = 60.0 / (lags * hop_s)
        prior = np.exp(-0.5 * (np.log2(bpm / 120.0) / 0.7) ** 2)       # resolve double/half-tempo
        score = ac[lo:hi + 1] / ac[0] * prior
        j = int(np.argmax(score))
        if self.period:                    # stickiness, only against double/half/1.5x tempo confusion
            jc = int(round(self.period / hop_s)) - lo
            if 1 <= jc < len(score) - 1:
                jc = jc - 1 + int(np.argmax(score[jc - 1:jc + 2]))
                ratio = lags[j] / lags[jc]
                related = any(abs(ratio - r) < 0.06 * r for r in (0.5, 2.0, 2 / 3, 1.5))
                if related and score[j] < 1.3 * score[jc]:
                    j = jc
        conf = float(ac[lags[j]] / ac[0])
        self.conf = conf
        if conf < 0.12:
            self.period = 0.0
            return
        L = float(lags[j])
        if 0 < j < len(score) - 1:                                      # sub-sample peak
            y0, y1, y2 = score[j - 1], score[j], score[j + 1]
            den = y0 - 2 * y1 + y2
            if den < 0:
                L += 0.5 * (y0 - y2) / den
        # phase: fold the (positive) envelope at period L, strongest bin = where beats land
        w = np.maximum(e_raw - np.median(e_raw), 0.0)
        bins = int(math.ceil(L))
        pos = np.floor(np.arange(n) % L).astype(int)
        hist = np.bincount(pos, weights=w, minlength=bins)[:bins]
        hist = hist + 0.5 * (np.roll(hist, 1) + np.roll(hist, -1))
        b = int(np.argmax(hist))
        i_last = (n - 1) - ((n - 1 - b) % L)                            # newest grid index
        self.period = L * hop_s
        self.anchor = now - (n - 1 - i_last) * hop_s
        self.bpm = 60.0 / self.period

    def _instruments(self, spec, now: float, silent: bool) -> None:
        """Separate onset detectors: kick (40-130 Hz), snare (1.8-6 kHz crack), hi-hats (8-16 kHz)."""
        logs = [np.log1p(spec[m] * 1e4) for m in self.inst_masks]
        pw = (float(spec[self.inst_masks[1]].sum()), float(spec[self.inst_masks[2]].sum()))
        prev, self.inst_prev = self.inst_prev, logs
        prev_pw, self.inst_prev_pw = getattr(self, "inst_prev_pw", pw), pw
        if prev is None or silent:
            return
        d_snare, d_hat = max(0.0, pw[0] - prev_pw[0]), max(0.0, pw[1] - prev_pw[1])
        sens = float(self.cfg["beat_sensitivity"])
        fluxes = [float(np.maximum(logs[i] - prev[i], 0).mean()) for i in range(3)]
        for i in range(3):
            h = self.inst_hist[i]
            h.append(fluxes[i])
            if len(h) > 94:                       # ~1 s
                del h[0]
        for i, gap in enumerate((0.15, 0.12, 0.07)):
            flux, h = fluxes[i], self.inst_hist[i]
            if len(h) < 20:
                continue
            if i == 1 and d_snare < SNARE_RATIO * d_hat:  # hi-hat (energy mostly > 8 kHz), not a snare
                continue
            mean, std = float(np.mean(h)), float(np.std(h))
            if flux > mean + std * (2.0 / max(0.3, sens)) and flux > 0.01 and now - self.inst_last[i] > gap:
                self.inst_last[i] = now
                self.inst_strength[i] = min(1.0, (flux - mean) / (3 * std + 1e-9))
                self.inst_hits[i] += 1

    def _drop_check(self, now: float) -> None:
        """A drop = the bass comes back hard after a breakdown: bass was >= 6 dB under the song's
        usual level for >= 2 s while the music kept playing, then jumps >= 9 dB within ~0.5 s."""
        if self.blk_n:
            self.blocks.append((10 * math.log10(self.blk_bass / self.blk_n + 1e-12),
                                10 * math.log10(self.blk_all / self.blk_n + 1e-12)))
            self.blk_bass = self.blk_all = 0.0
            self.blk_n = 0
            if len(self.blocks) > 64:             # 16 s
                del self.blocks[0]
        b = self.blocks
        if len(b) < 32 or not self.music:          # need ~8 s of the song first
            self.buildup = 0.0
            return
        bass = np.array([x[0] for x in b])
        lvl = np.array([x[1] for x in b])
        usual = float(np.percentile(bass, 75))
        cur = float(bass[-1])                      # the last 0.25 s
        before = bass[-9:-1]                       # the 2 s before the jump
        playing = lvl[-9:-1].min() > float(np.percentile(lvl, 75)) - 20    # no silence in the breakdown
        low_for = 0
        for v in bass[-2::-1]:                     # how long the bass has been low (blocks)
            if v > usual - 6:
                break
            low_for += 1
        self.buildup = min(1.0, low_for / 32) if bass[-1] < usual - 6 else 0.0
        if (before.max() < usual - 6 and cur - float(before.mean()) >= 9 and cur >= usual - 3
                and playing and now - self.drop_t > 10):
            self.drop_t = now
            self.drops += 1

    def _music_state(self, now: float) -> None:
        """Is a song playing?  'Music (not speech)': ~2 s of sound that is either continuous
        (speech has near-silent gaps between words and phrases 20-60 % of the time, songs ~0 %)
        or has a steady tempo.  'Any sound': ~1.5 s of continuous audio.
        Music ends after 3 s of silence, or 6 s of speech-like audio."""
        self.rhythm_hist = (self.rhythm_hist + [self.period])[-12:]
        ps = [p for p in self.rhythm_hist if p]
        steady = len(ps) >= 10 and max(ps) / min(ps) < 1.06     # one tempo held for ~3 s
        d = np.asarray(self.db_hist)
        self.gaps = float((d < np.percentile(d, 90) - 20).mean()) if len(d) >= 200 else 1.0
        sustained = self.sound_since is not None and now - self.last_sound < 0.5
        any_sound = self.cfg.get("auto_trigger", "") == "Any sound"
        musical = sustained and (any_sound or steady or self.gaps < 0.08)
        if musical:
            self.rhythm_t = now
        if not self.music:
            if musical and now - self.sound_since >= (1.5 if any_sound else 2.0):
                self.music = True
        elif now - self.last_sound > 3.0 or now - self.rhythm_t > 6.0:
            self.music = False

    def _real_onset(self, now: float, strength: float) -> None:
        self.last_strength = strength
        self.beat_times = [t for t in self.beat_times if now - t < 8] + [now]
        if not (self.period and self.cfg.get("predict_beats", True)):
            if len(self.beat_times) >= 4:
                self.bpm = 60.0 / float(np.median(np.diff(self.beat_times)))
            self._flash(now, strength)       # not locked: flash on every detected onset

    def _predict(self, now: float) -> None:
        P = self.period
        self.locked = bool(P and self.cfg.get("predict_beats", True))
        if not self.locked or now - self.last_audio > 0.3:   # no phantom beats in silence
            return
        lead = float(self.cfg.get("beat_lead_ms", 50)) / 1000
        k = math.floor((self.last_flash + 0.5 * P + lead - self.anchor) / P) + 1
        if now >= self.anchor + k * P - lead:
            self._flash(now, self.last_strength)


# --------------------------------------------------------------------------- screen
def vivid_color(px: np.ndarray):
    """Representative colour of a pixel block (N,3 floats 0..255), favouring saturated bright pixels.
    Returns (rgb at full brightness, brightness 0..1)."""
    mx = px.max(axis=1)
    mn = px.min(axis=1)
    sat = (mx - mn) / (mx + 1e-6)
    val = mx / 255.0
    w = sat ** 2 * val + 0.03 * val
    c = (px * w[:, None]).sum(0) / w.sum() if w.sum() > 1e-6 else px.mean(0)
    peak = float(c.max())
    level = float(np.percentile(val, 75))
    full = tuple(float(v) * 255.0 / peak for v in c) if peak > 1 else (255.0, 255.0, 255.0)
    return full, level


def boost_saturation(rgb, k: float):
    import colorsys
    h, s, v = colorsys.rgb_to_hsv(*(x / 255 for x in rgb))
    r, g, b = colorsys.hsv_to_rgb(h, min(1.0, s * k), v)
    return (r * 255, g * 255, b * 255)


class ScreenSampler(threading.Thread):
    """Grabs a tiny downscaled copy of the primary screen (GDI StretchBlt, HALFTONE averaging)
    and publishes a colour + brightness per keyboard zone. Only works while `active`."""

    W, H = 64, 36

    def __init__(self, cfg: dict) -> None:
        super().__init__(daemon=True)
        self.cfg = cfg
        self.running = True
        self.active = False
        self.zones = [((255.0, 255.0, 255.0), 0.0)] * NZ
        self.fps = 0.0
        self.error = ""
        self.last = 0.0

    def run(self) -> None:
        import ctypes
        from ctypes import wintypes as wt

        u32, g32 = ctypes.windll.user32, ctypes.windll.gdi32
        vp = ctypes.c_void_p
        u32.GetDC.restype = vp; u32.GetDC.argtypes = [vp]
        u32.ReleaseDC.argtypes = [vp, vp]
        g32.CreateCompatibleDC.restype = vp; g32.CreateCompatibleDC.argtypes = [vp]
        g32.CreateCompatibleBitmap.restype = vp; g32.CreateCompatibleBitmap.argtypes = [vp, ctypes.c_int, ctypes.c_int]
        g32.SelectObject.restype = vp; g32.SelectObject.argtypes = [vp, vp]
        g32.SetStretchBltMode.argtypes = [vp, ctypes.c_int]
        g32.SetBrushOrgEx.argtypes = [vp, ctypes.c_int, ctypes.c_int, vp]
        g32.StretchBlt.argtypes = [vp] + [ctypes.c_int] * 4 + [vp] + [ctypes.c_int] * 4 + [wt.DWORD]
        g32.GetDIBits.argtypes = [vp, vp, wt.UINT, wt.UINT, vp, vp, wt.UINT]
        g32.DeleteObject.argtypes = [vp]
        g32.DeleteDC.argtypes = [vp]
        g32.GetDeviceCaps.argtypes = [vp, ctypes.c_int]

        class BIH(ctypes.Structure):
            _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                        ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                        ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                        ("biClrImportant", wt.DWORD)]

        W, H = self.W, self.H
        bih = BIH(ctypes.sizeof(BIH), W, -H, 1, 32, 0, 0, 0, 0, 0, 0)   # top-down 32-bit BGRA
        buf = (ctypes.c_ubyte * (W * H * 4))()
        scr = u32.GetDC(None)
        mem = g32.CreateCompatibleDC(scr)
        bmp = g32.CreateCompatibleBitmap(scr, W, H)
        g32.SelectObject(mem, bmp)
        g32.SetStretchBltMode(mem, 4)  # HALFTONE = proper averaging
        g32.SetBrushOrgEx(mem, 0, 0, None)
        frames, t_fps = 0, time.time()
        try:
            while self.running:
                if not self.active:
                    time.sleep(0.1)
                    continue
                t0 = time.perf_counter()
                # physical pixels (screen DC is unscaled even when this process isn't DPI-aware)
                sw, sh = g32.GetDeviceCaps(scr, 118), g32.GetDeviceCaps(scr, 117)  # DESKTOPHORZRES/VERTRES
                if sw <= 0 or sh <= 0:
                    sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
                if not g32.StretchBlt(mem, 0, 0, W, H, scr, 0, 0, sw, sh, 0x00CC0020):
                    self.error = "screen capture failed"
                    time.sleep(0.5)
                    continue
                g32.GetDIBits(mem, bmp, 0, H, buf, ctypes.byref(bih), 0)
                img = np.frombuffer(buf, dtype=np.uint8).reshape(H, W, 4)[:, :, 2::-1].astype(np.float32)
                if self.cfg.get("screen_layout", "").startswith("Whole"):
                    z = vivid_color(img.reshape(-1, 3))
                    zones = [z] * NZ
                else:
                    step = W // NZ
                    zones = [vivid_color(img[:, i * step:(i + 1) * step].reshape(-1, 3)) for i in range(NZ)]
                self.zones = zones
                self.last = time.time()
                self.error = ""
                frames += 1
                if time.time() - t_fps >= 1.0:
                    self.fps = frames / (time.time() - t_fps)
                    frames, t_fps = 0, time.time()
                time.sleep(max(0.0, 1 / 30 - (time.perf_counter() - t0)))
        except Exception as e:
            self.error = f"screen: {e}"
            log(traceback.format_exc())
        finally:
            g32.DeleteObject(bmp)
            g32.DeleteDC(mem)
            u32.ReleaseDC(None, scr)


SCREEN_MODES = ("Screen Sync", "Screen + Beat")


# --------------------------------------------------------------------------- album art
def album_palette(path: str, k: int = 5):
    """Up to k vivid, clearly different colours from a cover image (hex strings, full brightness).
    Hue histogram weighted by saturation x brightness; peaks at least 35 degrees apart.
    Returns [] for grey/black-and-white covers (caller keeps the user's colours)."""
    import colorsys
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        w, h = im.size
        if w > 1.5 * h:                                  # YouTube-style 16:9 thumbnail: use the middle
            im = im.crop(((w - h) // 2, 0, (w + h) // 2, h))
        px = np.asarray(im.resize((48, 48), Image.BILINEAR), dtype=np.float32).reshape(-1, 3) / 255
    mx, mn = px.max(1), px.min(1)
    sat = (mx - mn) / (mx + 1e-6)
    val = mx
    hue = np.array([colorsys.rgb_to_hsv(*p)[0] for p in px])
    wgt = (sat ** 1.5) * val * (sat > 0.18) * (val > 0.18)
    if wgt.sum() < 0.03 * len(px) * 0.25:
        return []
    bins = 36                                            # 10 degrees each
    hist = np.bincount((hue * bins).astype(int) % bins, weights=wgt, minlength=bins)
    hist = hist + 0.5 * (np.roll(hist, 1) + np.roll(hist, -1))
    picks = []
    for b in np.argsort(hist)[::-1]:
        if hist[b] < 0.04 * hist.max() or len(picks) >= k:
            break
        if all(min(abs(b - p), bins - abs(b - p)) >= 4 for p in picks):   # >= 35-40 degrees apart
            picks.append(int(b))
    cols = []
    for b in picks:
        d = np.minimum(np.abs((hue * bins) - (b + 0.5)), bins - np.abs((hue * bins) - (b + 0.5)))
        m = (d <= 1.5) & (wgt > 0)
        c = (px[m] * wgt[m, None]).sum(0) / wgt[m].sum()
        hh, ss, _ = colorsys.rgb_to_hsv(*c)
        r, g, bb = colorsys.hsv_to_rgb(hh, min(1.0, max(0.75, ss * 1.3)), 1.0)   # vivid, full brightness
        cols.append(rgb_to_hex((r * 255, g * 255, bb * 255)))
    if len(cols) == 1:                                   # one-colour cover: add neighbouring shades
        hh, ss, _ = colorsys.rgb_to_hsv(*(x / 255 for x in hex_to_rgb(cols[0])))
        for dh in (0.05, -0.05, 0.10):
            r, g, bb = colorsys.hsv_to_rgb((hh + dh) % 1, ss, 1.0)
            cols.append(rgb_to_hex((r * 255, g * 255, bb * 255)))
    return cols


class NowPlaying(threading.Thread):
    """Runs nowplaying.ps1 hidden (Windows media session API via PowerShell - no extra packages)
    and keeps the current song, play state and an album-art palette."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.running = True
        self.playing = False
        self.title = self.artist = self.app = ""
        self.palette = []          # hex colours from the cover art ([] = none / grey cover)
        self.version = 0           # bumps whenever song or palette changes (GUI refresh)
        self.error = ""
        self.proc = None
        self.art_dir = os.path.join(os.environ.get("TEMP", CONFIG_DIR), "keypulse")

    def run(self) -> None:
        import subprocess
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nowplaying.ps1")
        os.makedirs(self.art_dir, exist_ok=True)
        art_seen = None
        while self.running:
            try:
                self.proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                     "-File", script, "-OutDir", self.art_dir],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                    creationflags=0x08000000, text=True, encoding="utf-8", errors="replace")
                for line in self.proc.stdout:
                    if not self.running:
                        break
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if "error" in d:
                        self.error = d["error"]
                        continue
                    self.error = ""
                    self.playing = bool(d.get("playing"))
                    title, artist, art = d.get("title") or "", d.get("artist") or "", d.get("art") or ""
                    if (title, artist) != (self.title, self.artist):
                        self.title, self.artist = title, artist
                        self.version += 1
                    if art != art_seen:
                        art_seen = art
                        try:
                            self.palette = album_palette(art) if art and os.path.exists(art) else []
                        except Exception:
                            log(traceback.format_exc())
                            self.palette = []
                        self.version += 1
            except Exception as e:
                self.error = f"now playing: {e}"
                log(traceback.format_exc())
            finally:
                self.stop_proc()
            for _ in range(20):          # helper exited: retry in 5 s
                if not self.running:
                    break
                time.sleep(0.25)

    def stop_proc(self) -> None:
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass

    def stop(self) -> None:
        self.running = False
        self.stop_proc()


# --------------------------------------------------------------------------- renderer
class Renderer:
    """Turns audio features + settings into four zone colours (0..255 floats)."""

    def __init__(self, cfg: dict, an: Analyzer, sc: ScreenSampler | None = None, now: NowPlaying | None = None) -> None:
        self.cfg, self.an, self.sc, self.now = cfg, an, sc, now
        self.scr_col = [[255.0, 255.0, 255.0] for _ in range(NZ)]
        self.scr_lvl = [0.0] * NZ
        self.seen_beats = 0
        self.ci = 0           # current colour index
        self.dir = 1
        self.pulse = [0.0] * NZ
        self.pending = []     # (fire_time, zone, strength) for Beat Wave
        self.smooth = [0.0] * NZ
        self.loud_s = 0.0
        self.cent_s = 0.5
        self.drift = 0.0
        self.strobe = 0.0
        self.zone_ci = [0] * NZ
        self.zone_cols = [-z for z in range(NZ)]   # colour index per zone, used % n (Multi-Colour Beat / Colour Chase)
        self.inst_seen = [0, 0, 0]
        self.inst_pulse = [0.0, 0.0, 0.0]
        self.drop_seen = an.drops
        self.drop_t0 = -10.0
        self.eff_mode = cfg["mode"]   # what is actually showing (auto switch may swap in Screen Sync)
        self.auto_screen = False
        self.last_res = [(0.0, 0.0, 0.0)] * NZ
        self.xfade = 0.0              # 1 -> 0 crossfade from the previous effect
        self.xfrom = self.last_res

    def album_active(self) -> bool:
        now = self.now
        return bool(self.cfg.get("album_colors") and now is not None and now.playing and now.palette)

    def colors(self):
        if self.album_active():                      # colours from the playing song's cover art
            return [hex_to_rgb(c) for c in self.now.palette]
        return [hex_to_rgb(c) for c in self.cfg["colors"]] or [(255, 255, 255)]

    def next_color(self, n: int) -> None:
        order = self.cfg["order"]
        if n <= 1:
            self.ci = 0
        elif order == "Random":
            self.ci = random.choice([i for i in range(n) if i != self.ci])
        elif order == "Ping-pong":
            if not 0 <= self.ci + self.dir < n:
                self.dir *= -1
            self.ci += self.dir
        else:
            self.ci = (self.ci + 1) % n

    def shuffle_zones(self, n: int) -> list:
        """New colour index for every zone: zones differ from each other when the list allows,
        and no zone keeps its previous colour."""
        old = [c % n for c in self.zone_cols]
        if n == 1:
            return [0] * NZ
        if n >= NZ:
            for _ in range(20):
                pick = random.sample(range(n), NZ)
                if all(p != o for p, o in zip(pick, old)):
                    return pick
            return pick
        # fewer colours than zones: neighbours differ, each zone changes
        new = []
        for z in range(NZ):
            opts = [i for i in range(n) if i != old[z] and (not new or i != new[-1])]
            new.append(random.choice(opts or [i for i in range(n) if i != old[z]]))
        return new

    def frame(self, dt: float):
        cfg, an = self.cfg, self.an
        cols = self.colors()
        n = len(cols)
        self.ci %= n
        mode = cfg["mode"]
        # auto: no song playing -> Screen Sync at full brightness, music effect while a song plays
        # (Screen + Beat counts as a music effect here; only plain Screen Sync is screen-all-the-time)
        self.auto_screen = bool(cfg.get("auto_screen")) and mode != "Screen Sync" and not an.music
        if self.auto_screen:
            mode = "Screen Sync"
        if mode != self.eff_mode:
            self.eff_mode = mode
            self.xfrom, self.xfade = self.last_res, 1.0
        fade = max(0.03, float(cfg["fade_ms"]) / 1000)
        decay = math.exp(-dt / (fade / 3))
        lo, hi = cfg["min_brightness"] / 100, cfg["max_brightness"] / 100
        if self.auto_screen:
            lo = hi = 1.0
        stale = time.time() - an.last_audio > 0.3
        if cfg["idle_color_cycle"]:
            self.drift = (self.drift + dt / 40) % 1.0

        new_beat = an.beats != self.seen_beats and not stale
        strength = 0.6 + 0.4 * an.beat_strength
        self.seen_beats = an.beats
        now = time.time()

        # smoothed continuous features (fast attack, release = fade)
        for i in range(NZ):
            v = 0.0 if stale else an.levels[i]
            self.smooth[i] = v if v > self.smooth[i] else self.smooth[i] * decay + v * (1 - decay)
        lv = 0.0 if stale else an.loud
        self.loud_s = lv if lv > self.loud_s else self.loud_s * decay + lv * (1 - decay)
        self.cent_s += (an.centroid - self.cent_s) * min(1.0, dt * 3)

        out = []  # list of (rgb, level 0..1)
        if self.sc is not None:
            self.sc.active = mode in SCREEN_MODES
        if mode in SCREEN_MODES:
            sm = min(0.98, max(0.0, float(cfg["screen_smooth"])))
            k = 1.0 if sm == 0 else 1 - math.exp(-dt / (0.02 + 0.8 * sm ** 1.5))
            boost = float(cfg["screen_boost"])
            follow = cfg["screen_follow_brightness"] and not self.auto_screen
            zones = self.sc.zones if self.sc is not None else [((255, 255, 255), 1.0)] * NZ
            for z in range(NZ):
                col, lvl = zones[z]
                col = boost_saturation(col, boost)
                for ch in range(3):
                    self.scr_col[z][ch] += (col[ch] - self.scr_col[z][ch]) * k
                self.scr_lvl[z] += ((lvl if follow else 1.0) - self.scr_lvl[z]) * k
            if mode == "Screen + Beat":
                sb_decay = math.exp(-dt / (max(fade, 0.25) / 3))   # >= 250 ms so it reads over moving colours
                self.pulse = [p * sb_decay for p in self.pulse]
                if new_beat:                       # every beat hits full brightness, fades to the base
                    self.pulse = [min(1.0, 0.85 + 0.15 * an.beat_strength)] * NZ
                out = [(tuple(self.scr_col[z]), max(0.4 * (self.scr_lvl[z] if follow else 1.0), self.pulse[z]))
                       for z in range(NZ)]
            else:
                out = [(tuple(self.scr_col[z]), min(1.0, self.scr_lvl[z] * 1.25)) for z in range(NZ)]
        elif mode == "Static":
            out = [(cols[i % n], 1.0) for i in range(NZ)]
        elif mode in ("Beat Pulse", "Beat Switch"):
            self.pulse = [p * decay for p in self.pulse]      # decay first: the beat frame shows at full
            if new_beat:
                self.next_color(n)
                self.pulse = [strength] * NZ
            if mode == "Beat Switch":
                lvl = 0.35 + 0.65 * max(self.loud_s, self.pulse[0])
                out = [(cols[self.ci], lvl)] * NZ
            else:
                out = [(cols[self.ci], max(p, 0.15 * self.loud_s)) for p in self.pulse]
        elif mode == "Beat Wave":
            if new_beat:
                self.next_color(n)
                step = min(0.09, fade / 5)
                self.pending += [(now + z * step, z, strength, self.ci) for z in range(NZ)]
            self.pulse = [p * decay for p in self.pulse]
            keep = []
            for t, z, s, c in self.pending:
                if now >= t:
                    self.pulse[z] = max(self.pulse[z], s)
                    self.zone_ci[z] = c
                else:
                    keep.append((t, z, s, c))
            self.pending = keep
            out = [(cols[self.zone_ci[z] % n], self.pulse[z]) for z in range(NZ)]
        elif mode in ("Multi-Colour Beat", "Colour Chase"):
            self.pulse = [p * decay for p in self.pulse]
            if new_beat:
                if mode == "Colour Chase":
                    self.next_color(n)
                    self.zone_cols = [self.ci] + self.zone_cols[:-1]
                else:
                    self.zone_cols = self.shuffle_zones(n)
                self.pulse = [strength] * NZ
            out = [(cols[self.zone_cols[z] % n], max(0.4 * max(self.loud_s, 0.5), self.pulse[z]))
                   for z in range(NZ)]
        elif mode == "Instrument Split":
            base_f = max(fade, 0.18)
            for i, f in enumerate((1.0, 0.8, 0.45)):          # kick rings longest, hats shortest
                self.inst_pulse[i] *= math.exp(-dt / (base_f * f / 3))
                if an.inst_hits[i] != self.inst_seen[i]:
                    self.inst_seen[i] = an.inst_hits[i]
                    if not stale:
                        self.inst_pulse[i] = 0.75 + 0.25 * an.inst_strength[i]
            kick, snare, hats = self.inst_pulse
            out = [(cols[0], max(0.08, kick)), (cols[0], max(0.08, kick)),
                   (cols[1 % n], max(0.08, snare)), (cols[2 % n], max(0.08, hats))]
        elif mode == "Strobe":
            if new_beat and an.beat_strength > 0.45:
                self.next_color(n)
                self.strobe = 1.0
            self.strobe *= math.exp(-dt / 0.04)
            out = [(cols[self.ci], 1.0 if self.strobe > 0.3 else 0.0)] * NZ
        elif mode == "Spectrum":
            for i in range(NZ):
                c = palette_at(cols, i / NZ + self.drift) if n > 1 else cols[0]
                out.append((c, self.smooth[i]))
        elif mode == "Mood":
            for i in range(NZ):
                c = palette_at(cols, self.cent_s * (n - 1) / n + (i - 1.5) * 0.04 + self.drift * 0.25)
                out.append((c, self.loud_s))
        elif mode == "VU Meter":
            fill = self.loud_s * NZ
            for i in range(NZ):
                c = cols[min(n - 1, round(i * (n - 1) / (NZ - 1)))] if n > 1 else cols[0]
                out.append((c, min(1.0, max(0.0, fill - i))))

        res = []
        for c, level in out:
            level = min(1.0, max(0.0, level)) ** 1.6       # perceptual punch
            b = lo + (hi - lo) * level
            res.append(tuple(ch * b for ch in c))
        # drop burst: white flash, then a fast strobe through the colours (~1.2 s), over any music effect
        if an.drops != self.drop_seen:
            self.drop_seen = an.drops
            if cfg.get("drop_burst", True) and not self.auto_screen and mode != "Static":
                self.drop_t0 = now
        el = now - self.drop_t0
        if 0 <= el < 1.2:
            if el < 0.15:
                res = [(255.0, 255.0, 255.0)] * NZ
            else:
                ph = int((el - 0.15) * 14)
                on = ph % 2 == 0
                res = [tuple(ch * (1.0 if on else 0.12) for ch in cols[(ph // 2 + z) % n]) for z in range(NZ)]
        if self.xfade > 0:                                  # smooth hand-over between effects
            self.xfade = max(0.0, self.xfade - dt / 0.6)
            k = self.xfade
            res = [tuple(a * k + b * (1 - k) for a, b in zip(f, t)) for f, t in zip(self.xfrom, res)]
        self.last_res = res
        return res


# --------------------------------------------------------------------------- razer mouse
class RazerMouse(threading.Thread):
    """Mirrors the keyboard onto a Razer mouse through the official Razer Chroma SDK REST API
    (localhost:54235, served by Synapse). Chroma only borrows the *lighting*: buttons, macros, DPI and
    everything else in Synapse keep working. Releasing the session hands lighting back to Synapse."""

    BASE = "http://127.0.0.1:54235/razer/chromasdk"   # IPv4: 'localhost' may try ::1 first and stall
    FPS = 30
    ROWS, COLS = 9, 7                       # Chroma mouse grid (CHROMA_CUSTOM2)

    def __init__(self, cfg: dict, eng: "Engine") -> None:
        super().__init__(daemon=True)
        self.cfg, self.eng = cfg, eng
        self.running = True
        self.uri = None
        self.state = "off"                  # off | connecting | on | error text
        self.sent = None

    @staticmethod
    def _call(method: str, url: str, body=None, timeout: float = 2.0):
        import urllib.request
        data = json.dumps(body).encode() if body is not None else None
        port = url.split("//", 1)[1].split("/", 1)[0].split(":")[1]
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json",
            "Host": f"localhost:{port}"})       # Chroma only accepts Host: localhost (we still dial IPv4)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")

    def _connect(self) -> None:
        info = {"title": "KeyPulse", "description": "Music-reactive lighting synced with the laptop keyboard",
                "author": {"name": "KeyPulse", "contact": "localhost"},
                "device_supported": ["mouse"], "category": "application"}
        res = self._call("POST", self.BASE, info, timeout=8.0)   # first registration can be slow
        self.uri = res["uri"].replace("//localhost:", "//127.0.0.1:")
        self.sent = None
        time.sleep(1.0)                     # the session endpoint needs a moment to come up

    def release(self) -> None:
        uri, self.uri = self.uri, None
        if uri:
            try:
                self._call("DELETE", uri)   # Synapse takes its own lighting back
            except Exception:
                pass
        self.sent = None

    def grid(self, zones):
        """Keyboard zones left -> right spread across the mouse columns (left side strip = zone 1,
        right side strip = zone 4, scroll wheel / logo in the middle), blended between zones."""
        row = []
        for c in range(self.COLS):
            p = c / (self.COLS - 1) * (len(zones) - 1)
            i = min(int(p), len(zones) - 2)
            f = p - i
            r, g, b = (zones[i][k] * (1 - f) + zones[i + 1][k] * f for k in range(3))
            row.append(int(r) | (int(g) << 8) | (int(b) << 16))   # Chroma colours are 0x00BBGGRR
        return [list(row) for _ in range(self.ROWS)]

    # ---- BasiliskModes (Documents\claude\basilisk-modes): Synapse-free path. When its tray app is
    # running, frames go to it as WM_COPYDATA (dwData 'KP', 11 LEDs x RGB) and it drives the mouse
    # over HID; 'KR' hands the lighting back to the current mode.
    @staticmethod
    def _bm_window():
        import ctypes
        return ctypes.windll.user32.FindWindowW("BasiliskModesWnd", None) or None

    @staticmethod
    def _bm_send(hwnd, kind: int, payload: bytes = b"") -> None:
        import ctypes
        from ctypes import wintypes

        class COPYDATASTRUCT(ctypes.Structure):
            _fields_ = [("dwData", ctypes.c_size_t), ("cbData", wintypes.DWORD), ("lpData", ctypes.c_void_p)]

        buf = ctypes.create_string_buffer(payload, max(1, len(payload)))
        cds = COPYDATASTRUCT(kind, len(payload), ctypes.cast(buf, ctypes.c_void_p))
        res = wintypes.DWORD()
        ctypes.windll.user32.SendMessageTimeoutW(wintypes.HWND(hwnd), 0x004A, 0, ctypes.byref(cds), 0x0002, 200,
                                                 ctypes.byref(res))   # WM_COPYDATA, SMTO_ABORTIFHUNG

    @staticmethod
    def leds(zones) -> bytes:
        """11 Basilisk V3 LEDs: 0 = scroll wheel, 1 = logo, 2-10 = underglow strip. The strip gets the
        keyboard zones left -> right, wheel and logo the middle of the keyboard."""
        def at(p):
            p = p * (len(zones) - 1)
            i = min(int(p), len(zones) - 2)
            f = p - i
            return [max(0, min(255, int(zones[i][k] * (1 - f) + zones[i + 1][k] * f))) for k in range(3)]
        out = at(0.45) + at(0.55)
        for c in range(9):
            out += at(c / 8)
        return bytes(out)

    def run(self) -> None:
        last_put = 0.0
        bm_hwnd = None
        while self.running:
            t0 = time.time()
            want = bool(self.cfg.get("razer_sync")) and self.eng.enabled and self.eng.running
            try:
                hwnd = self._bm_window()
                if bm_hwnd and (not want or hwnd != bm_hwnd):
                    self._bm_send(bm_hwnd, 0x4B52)        # hand lighting back to the current mode
                    bm_hwnd = None
                if not want:
                    if self.uri:
                        self.release()
                    self.state = "off"
                    time.sleep(0.2)
                    continue
                if hwnd:
                    if self.uri:
                        self.release()                     # leave Chroma: BasiliskModes owns the mouse now
                    cols = [tuple(z) for z in self.eng.current]
                    if cols != self.sent or time.time() - last_put > 0.5:   # it times out after 1.5 s
                        self._bm_send(hwnd, 0x4B50, self.leds(cols))
                        self.sent, last_put = cols, time.time()
                    bm_hwnd = hwnd
                    self.state = "on"
                    time.sleep(max(0.0, 1 / self.FPS - (time.time() - t0)))
                    continue
                if self.uri is None:
                    self.state = "connecting"
                    self._connect()
                cols = [tuple(z) for z in self.eng.current]
                if cols != self.sent:
                    res = self._call("PUT", self.uri + "/mouse", {"effect": "CHROMA_CUSTOM2", "param": self.grid(cols)})
                    if res.get("result", 0) != 0:
                        raise RuntimeError(f"Chroma error {res.get('result')}")
                    self.sent, last_put = cols, time.time()
                elif time.time() - last_put > 5:             # keep the session alive (expires after 15 s)
                    self._call("PUT", self.uri + "/heartbeat")
                    last_put = time.time()
                self.state = "on"
            except Exception as e:
                self.state = "Razer: Synapse / Chroma SDK not reachable" if "refused" in str(e).lower() \
                    else f"Razer: {e}"
                log(f"razer: {e!r}")
                self.uri, self.sent = None, None
                for _ in range(20):                          # retry in 5 s
                    if not self.running:
                        break
                    time.sleep(0.25)
                continue
            time.sleep(max(0.0, 1 / self.FPS - (time.time() - t0)))
        if bm_hwnd:
            self._bm_send(bm_hwnd, 0x4B52)
        self.release()

    def stop(self) -> None:
        self.running = False


# --------------------------------------------------------------------------- controller rumble
class Rumble(threading.Thread):
    """Beat vibration for Xbox-compatible controllers (XInput, built into Windows): a short kick-style
    pulse on every beat KeyPulse flashes, a long full rumble on drops. Only while a song is playing in a
    media app (so it never fights a game's own rumble) and only motor commands - no controller settings."""

    def __init__(self, cfg: dict, an: Analyzer, eng: "Engine", now: NowPlaying | None) -> None:
        super().__init__(daemon=True)
        self.cfg, self.an, self.eng, self.now = cfg, an, eng, now
        self.running = True
        self.pads = []                      # connected XInput slots
        self.state = "no controller"
        self.x = None

    def _setup(self) -> None:
        import ctypes
        from ctypes import wintypes

        class GAMEPAD(ctypes.Structure):
            _fields_ = [("wButtons", wintypes.WORD), ("bLeftTrigger", ctypes.c_ubyte), ("bRightTrigger", ctypes.c_ubyte),
                        ("sThumbLX", ctypes.c_short), ("sThumbLY", ctypes.c_short),
                        ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short)]

        class STATE(ctypes.Structure):
            _fields_ = [("dwPacketNumber", wintypes.DWORD), ("Gamepad", GAMEPAD)]

        class VIB(ctypes.Structure):
            _fields_ = [("wLeftMotorSpeed", wintypes.WORD), ("wRightMotorSpeed", wintypes.WORD)]
        self.ct, self.STATE, self.VIB = ctypes, STATE, VIB
        for dll in ("xinput1_4.dll", "xinput9_1_0.dll"):
            try:
                self.x = ctypes.WinDLL(dll)
                return
            except OSError:
                continue

    def _scan(self) -> None:
        s = self.STATE()
        self.pads = [i for i in range(4) if self.x.XInputGetState(i, self.ct.byref(s)) == 0]

    def _send(self, left: float, right: float) -> None:
        v = self.VIB(int(max(0.0, min(1.0, left)) * 65535), int(max(0.0, min(1.0, right)) * 65535))
        for i in self.pads:
            self.x.XInputSetState(i, self.ct.byref(v))

    def run(self) -> None:
        try:
            self._setup()
        except Exception as e:
            self.state = f"controller: {e}"
            return
        if self.x is None:
            self.state = "XInput not available"
            return
        seen_beats, seen_drops = self.an.beats, self.an.drops
        beat_until = drop_until = 0.0
        beat_amp = 0.0
        sent = (0.0, 0.0)
        next_scan = 0.0
        while self.running:
            t = time.time()
            try:
                if t >= next_scan:
                    self._scan()
                    next_scan = t + 2.0
                    self.state = f"controller ready ({len(self.pads)})" if self.pads else "no controller"
                now_ok = self.now is None or self.now.playing
                want = (bool(self.cfg.get("rumble")) and self.eng.enabled and self.pads
                        and self.an.music and now_ok and t - self.an.last_audio < 0.3)
                k = float(self.cfg.get("rumble_strength", 60)) / 100
                if self.an.beats != seen_beats:
                    seen_beats = self.an.beats
                    if want:
                        beat_until = t + 0.07
                        beat_amp = k * (0.6 + 0.4 * self.an.beat_strength)
                if self.an.drops != seen_drops:
                    seen_drops = self.an.drops
                    if want and self.cfg.get("drop_burst", True):
                        drop_until = t + 0.6
                if not want:
                    beat_until = drop_until = 0.0
                if t < drop_until:
                    target = (1.0, 1.0)
                elif t < beat_until:
                    target = (beat_amp, beat_amp * 0.25)   # heavy left motor = kick thump
                else:
                    target = (0.0, 0.0)
                if target != sent:                         # only ever write when changing our own pulse
                    self._send(*target)
                    sent = target
                if want:
                    self.state = "vibrating on the beat"
                elif self.pads:
                    self.state = f"controller ready ({len(self.pads)})"
            except Exception as e:
                self.state = f"controller: {e}"
                log(traceback.format_exc())
                time.sleep(1.0)
            time.sleep(0.005)
        if sent != (0.0, 0.0):
            try:
                self._send(0.0, 0.0)
            except Exception:
                pass

    def stop(self) -> None:
        self.running = False


# --------------------------------------------------------------------------- engine
class Engine(threading.Thread):
    """Render loop + keyboard writer. One OpenRGB call updates all zones (~0.1 ms)."""

    MAX_FPS = 100

    def __init__(self, cfg: dict, an: Analyzer, sc: ScreenSampler | None = None, now: NowPlaying | None = None) -> None:
        super().__init__(daemon=True)
        self.cfg, self.an, self.sc = cfg, an, sc
        self.renderer = Renderer(cfg, an, sc, now)
        self.running = True
        self.enabled = True
        self.current = [(0, 0, 0)] * NZ
        self.fps = 0.0
        self.error = ""
        self.device = ""
        self.ready = threading.Event()
        self.writes = 0

    def run(self) -> None:
        kb = None
        sent, sent_t, logo_sent = None, 0.0, None
        frames, t_fps = 0, time.time()
        last = time.perf_counter()
        while self.running:
            try:
                if kb is None:
                    kb = AcerKeyboard(self.cfg.get("acer_mode", "BREATHING"))
                    if kb.orig_kb_name.lower() != "direct" and self.cfg.get("acer_mode") != kb.orig_kb_name:
                        self.cfg["acer_mode"] = kb.orig_kb_name     # remember the PredatorSense effect
                        save_config(self.cfg)
                    self.device = kb.kb.name
                    self.error = ""
                    sent, logo_sent = None, None
                    self.ready.set()
                now = time.perf_counter()
                dt, last = min(0.2, now - last), now
                if not self.enabled:
                    if self.sc is not None:
                        self.sc.active = False
                    kb.restore()
                    sent, logo_sent = None, None
                    self.current = [(0, 0, 0)] * NZ
                    time.sleep(0.1)
                    continue
                self.current = [tuple(int(round(c)) for c in z) for z in self.renderer.frame(dt)]
                if self.current != sent or time.time() - sent_t > 1.0:
                    kb.set_zones(self.current)
                    sent, sent_t = list(self.current), time.time()
                    self.writes += 1
                if self.cfg.get("sync_logo") and kb.logo:
                    lc = max(self.current, key=sum)
                    if lc != logo_sent:
                        kb.set_logo(lc)
                        logo_sent = lc
                elif logo_sent is not None and kb.logo:
                    kb.set_mode_safe(kb.logo, kb.orig_logo_mode)
                    kb.logo_direct, logo_sent = False, None
                frames += 1
                if time.time() - t_fps >= 1.0:
                    self.fps = frames / (time.time() - t_fps)
                    frames, t_fps = 0, time.time()
                time.sleep(max(0.0, 1 / self.MAX_FPS - (time.perf_counter() - now)))
            except Exception as e:
                self.error = f"keyboard: {e}"
                log(traceback.format_exc())
                if kb is not None:
                    kb.close()
                kb = None
                self.ready.set()
                time.sleep(2.0)  # retry (e.g. Acer service restarting)
        if kb is not None:
            try:
                kb.restore()
            except Exception:
                log(traceback.format_exc())
            kb.close()


# --------------------------------------------------------------------------- GUI
def run_gui() -> None:
    import ctypes
    import tkinter as tk
    from tkinter import colorchooser, ttk

    try:  # crisp text on high-DPI screens instead of a blurry bitmap-stretched window
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    cfg = load_config()
    an = Analyzer(cfg)
    sc = ScreenSampler(cfg)
    now = NowPlaying()
    eng = Engine(cfg, an, sc, now)
    razer = RazerMouse(cfg, eng)
    rumble = Rumble(cfg, an, eng, now)
    an.start()
    sc.start()
    now.start()
    eng.start()
    razer.start()
    rumble.start()

    BG, PANEL, PANEL2, LINE = "#0F1115", "#181B22", "#21252E", "#2A2F3A"
    FG, MUTED, ACC, ACC_D, OK, WARN = "#E8EAF0", "#8A90A0", "#00AEC7", "#00323A", "#3DDC97", "#FF6B6B"
    root = tk.Tk()
    root.withdraw()
    S = root.winfo_fpixels("1i") / 96.0            # Windows display scale (1.0, 1.25, 1.5 …)

    def P(n):
        return int(round(n * S))

    root.title("KeyPulse")
    root.configure(bg=BG)
    W0, H0 = P(860), P(660)
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{W0}x{min(H0, sh - P(80))}+{(sw - W0) // 2}+{max(0, (sh - H0) // 2 - P(20))}")
    root.minsize(P(760), P(600))

    F = "Segoe UI"
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=BG, foreground=FG, fieldbackground=PANEL2, bordercolor=LINE,
                    lightcolor=BG, darkcolor=BG, troughcolor=PANEL2, font=(F, 10), focuscolor=BG)
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=FG)
    style.configure("Muted.TLabel", foreground=MUTED, font=(F, 9))
    style.configure("Head.TLabel", font=(F + " Semibold", 11))
    style.configure("Val.TLabel", foreground=ACC, font=(F + " Semibold", 9))
    style.configure("Card.TFrame", background=PANEL)
    style.configure("Card.TLabel", background=PANEL, foreground=FG)
    style.configure("CardMuted.TLabel", background=PANEL, foreground=MUTED, font=(F, 9))
    style.configure("Big.TLabel", background=PANEL, foreground=FG, font=(F + " Semibold", 13))
    style.configure("Title.TLabel", background=PANEL, foreground=FG, font=(F + " Semibold", 16))
    # buttons
    style.configure("TButton", background=PANEL2, foreground=FG, borderwidth=0, padding=(P(12), P(5)))
    style.map("TButton", background=[("active", LINE)])
    style.configure("Accent.TButton", background=ACC, foreground="#001014", font=(F + " Semibold", 10),
                    padding=(P(18), P(7)))
    style.map("Accent.TButton", background=[("active", "#22C7DD")])
    style.configure("Paused.TButton", background="#FFB020", foreground="#1A1000", font=(F + " Semibold", 10),
                    padding=(P(18), P(7)))
    style.map("Paused.TButton", background=[("active", "#FFC24D")])
    # check boxes: dark box, accent tick
    for st, bg in (("TCheckbutton", BG), ("Card.TCheckbutton", PANEL)):
        style.configure(st, background=bg, foreground=FG, indicatorbackground=PANEL2, indicatorforeground=ACC,
                        upperbordercolor=LINE, lowerbordercolor=LINE, indicatormargin=(0, 0, P(8), 0),
                        indicatorsize=P(15),
                        padding=(0, P(3)))
        style.map(st, background=[("active", bg)], indicatorbackground=[("pressed", LINE), ("selected", ACC_D)],
                  foreground=[("disabled", MUTED)])
    # dropdowns: readable dark field
    style.configure("TCombobox", foreground=FG, background=PANEL2, fieldbackground=PANEL2, arrowcolor=ACC,
                    bordercolor=LINE, lightcolor=PANEL2, darkcolor=PANEL2, padding=(P(6), P(3)))
    style.map("TCombobox", fieldbackground=[("readonly", PANEL2)], foreground=[("readonly", FG)],
              selectbackground=[("readonly", PANEL2)], selectforeground=[("readonly", FG)],
              background=[("active", LINE), ("readonly", PANEL2)], bordercolor=[("focus", ACC)])
    root.option_add("*TCombobox*Listbox.background", PANEL2)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", ACC)
    root.option_add("*TCombobox*Listbox.selectForeground", "#001014")
    root.option_add("*TCombobox*Listbox.font", (F, 10))
    # sliders: slim accent knob on a dark track
    style.configure("Horizontal.TScale", background=ACC, troughcolor=PANEL2, bordercolor=PANEL2,
                    lightcolor=PANEL2, darkcolor=PANEL2, gripcount=0, sliderlength=P(14), sliderthickness=P(14),
                    troughrelief="flat")
    style.map("Horizontal.TScale", background=[("active", "#22C7DD")])
    # tabs
    style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(P(16), P(10), P(16), 0),
                    bordercolor=BG, lightcolor=BG, darkcolor=BG)
    style.configure("TNotebook.Tab", background=BG, foreground=MUTED, borderwidth=0, padding=(P(16), P(7)),
                    font=(F + " Semibold", 10), lightcolor=BG, darkcolor=BG, bordercolor=BG)
    style.map("TNotebook.Tab", background=[("selected", PANEL2), ("active", PANEL)],
              foreground=[("selected", ACC), ("active", FG)], lightcolor=[("selected", PANEL2)],
              bordercolor=[("selected", PANEL2)], expand=[("selected", (0, 0, 0, 0))],
              padding=[("selected", (P(16), P(7)))])
    style.layout("TNotebook.Tab", [("Notebook.tab", {"sticky": "nswe", "children": [
        ("Notebook.padding", {"side": "top", "sticky": "nswe", "children": [
            ("Notebook.label", {"side": "top", "sticky": ""})]})]})])

    SL = P(330)  # slider length (fixed, so maximising doesn't stretch them)

    def check(parent, text, key, card=False, cb=None, **grid):
        var = tk.BooleanVar(value=cfg[key])

        def changed():
            cfg[key] = var.get()
            save_config(cfg)
            if cb:
                cb()
        c = ttk.Checkbutton(parent, text=text, variable=var, command=changed,
                            style="Card.TCheckbutton" if card else "TCheckbutton")
        if grid:
            c.grid(**grid)
        return c

    def combo(parent, key, values, width, cb=None):
        var = tk.StringVar(value=cfg[key])
        b = ttk.Combobox(parent, textvariable=var, values=values, state="readonly", width=width)

        def changed(_=None):
            cfg[key] = var.get()
            b.selection_clear()
            save_config(cfg)
            if cb:
                cb()
        b.bind("<<ComboboxSelected>>", changed)
        return b

    def slider(g, r, label, key, lo, hi, fmt, integer=False, hint=""):
        ttk.Label(g, text=label).grid(row=r, column=0, sticky="w", pady=P(5))
        var = tk.DoubleVar(value=cfg[key])
        val = ttk.Label(g, text=fmt(cfg[key]), style="Val.TLabel", width=7, anchor="e")

        def changed(_=None):
            v = var.get()
            cfg[key] = int(round(v)) if integer else round(v, 2)
            if key == "min_brightness" and cfg[key] > cfg["max_brightness"]:
                cfg[key] = cfg["max_brightness"]
            if key == "max_brightness" and cfg[key] < cfg["min_brightness"]:
                cfg[key] = cfg["min_brightness"]
            val.config(text=fmt(cfg[key]))
        s = ttk.Scale(g, from_=lo, to=hi, variable=var, command=changed, length=SL)
        s.grid(row=r, column=1, sticky="w", padx=(P(14), P(6)))
        s.bind("<ButtonRelease-1>", lambda e: save_config(cfg))
        val.grid(row=r, column=2, sticky="w")
        if hint:
            ttk.Label(g, text=hint, style="Muted.TLabel").grid(row=r, column=3, sticky="w", padx=(P(10), 0))

    def section(parent, title, sub=""):
        f = ttk.Frame(parent)
        f.pack(fill="x", pady=(P(14), P(4)))
        ttk.Label(f, text=title, style="Head.TLabel").pack(side="left")
        if sub:
            ttk.Label(f, text=sub, style="Muted.TLabel").pack(side="left", padx=(P(10), 0), pady=(P(2), 0))
        return f

    # ------------------------------------------------------------------ header card (always visible)
    head = tk.Frame(root, bg=PANEL)
    head.pack(fill="x")
    top = ttk.Frame(head, style="Card.TFrame")
    top.pack(fill="x", padx=P(20), pady=(P(14), P(6)))
    ttk.Label(top, text="KeyPulse", style="Title.TLabel").pack(side="left")
    song_lbl = ttk.Label(top, text="", style="CardMuted.TLabel")
    song_lbl.pack(side="left", padx=(P(14), 0), pady=(P(5), 0))
    toggle_btn = ttk.Button(top, text="Pause", style="Accent.TButton", width=8)
    toggle_btn.pack(side="right")

    def toggle():
        eng.enabled = not eng.enabled
        toggle_btn.config(text="Pause" if eng.enabled else "Resume",
                          style="Accent.TButton" if eng.enabled else "Paused.TButton")
    toggle_btn.config(command=toggle)

    PH = P(58)
    prev = tk.Canvas(head, height=PH + P(18), bg=PANEL, highlightthickness=0)
    prev.pack(fill="x", padx=P(20))
    now_lbl = ttk.Label(head, text="Starting…", style="Big.TLabel")
    now_lbl.pack(anchor="w", padx=P(20), pady=(P(4), 0))
    det_lbl = ttk.Label(head, text="", style="CardMuted.TLabel")
    det_lbl.pack(anchor="w", padx=P(20), pady=(P(2), P(14)))

    def rrect(c, x0, y0, x1, y1, r, **kw):
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1, x1 - r, y1,
               x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        return c.create_polygon(pts, smooth=True, **kw)

    # ------------------------------------------------------------------ tabs
    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True)

    def tab(name):
        outer = tk.Frame(nb, bg=BG)
        nb.add(outer, text=name)
        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True, padx=P(22), pady=(P(2), P(16)))
        return body

    # --- Effect
    t_eff = tab("Effect")
    section(t_eff, "Effect while music plays")
    tiles = tk.Frame(t_eff, bg=BG)
    tiles.pack(fill="x")
    COLS = 5
    for c in range(COLS):
        tiles.columnconfigure(c, weight=1, uniform="t")
    tile_w = {}
    mode_desc = ttk.Label(t_eff, text="", style="Muted.TLabel", wraplength=P(760))
    mode_desc.pack(anchor="w", pady=(P(8), 0))

    def paint_tiles():
        for m, w in tile_w.items():
            on = m == cfg["mode"]
            w.config(bg=ACC if on else PANEL, fg="#001014" if on else FG,
                     font=(F + (" Semibold" if on else ""), 9))
        mode_desc.config(text=MODES[cfg["mode"]])

    def pick(m):
        cfg["mode"] = m
        paint_tiles()
        save_config(cfg)

    for i, m in enumerate(MODES):
        w = tk.Label(tiles, text=m, bg=PANEL, fg=FG, cursor="hand2", pady=P(9), font=(F, 9))
        w.grid(row=i // COLS, column=i % COLS, sticky="ew", padx=P(3), pady=P(3))
        w.bind("<Button-1>", lambda e, m=m: pick(m))
        w.bind("<Enter>", lambda e, m=m, w=w: m != cfg["mode"] and w.config(bg=PANEL2))
        w.bind("<Leave>", lambda e, m=m, w=w: m != cfg["mode"] and w.config(bg=PANEL))
        tile_w[m] = w
    paint_tiles()

    section(t_eff, "Auto switching")
    ag = ttk.Frame(t_eff)
    ag.pack(fill="x")
    check(ag, "Auto: the effect above while music plays, Screen Sync at full brightness otherwise", "auto_screen",
          row=0, column=0, columnspan=3, sticky="w")
    ttk.Label(ag, text="Counts as music").grid(row=1, column=0, sticky="w", padx=(P(26), 0), pady=P(4))
    combo(ag, "auto_trigger", ["Music (not speech)", "Any sound"], 18).grid(row=1, column=1, sticky="w", padx=P(10))
    ttk.Label(ag, text="talking videos stay on screen colours", style="Muted.TLabel").grid(row=1, column=2, sticky="w")

    section(t_eff, "Extras")
    ex = ttk.Frame(t_eff)
    ex.pack(fill="x")
    check(ex, "Drop burst — white flash + strobe when the beat drops after a build-up", "drop_burst",
          row=0, column=0, sticky="w")

    # --- Colours
    t_col = tab("Colours")
    hdr = section(t_col, "Your colours", "click to change · right-click to remove")
    preset_var = tk.StringVar(value="Load preset…")
    preset_box = ttk.Combobox(hdr, textvariable=preset_var, values=list(PRESETS), state="readonly", width=16)
    preset_box.pack(side="right")
    swatches = tk.Frame(t_col, bg=BG)
    swatches.pack(fill="x", pady=(P(4), 0))
    SW = P(40)

    def draw_swatches():
        for w in swatches.winfo_children():
            w.destroy()
        for i, h in enumerate(cfg["colors"]):
            b = tk.Frame(swatches, bg=h, width=SW, height=SW, cursor="hand2",
                         highlightthickness=P(2), highlightbackground=LINE, highlightcolor=LINE)
            b.grid(row=0, column=i, padx=(0, P(8)))
            b.bind("<Button-1>", lambda e, i=i: edit_color(i))
            b.bind("<Button-3>", lambda e, i=i: remove_color(i))
            b.bind("<Enter>", lambda e, b=b: b.config(highlightbackground=FG))
            b.bind("<Leave>", lambda e, b=b: b.config(highlightbackground=LINE))
        if len(cfg["colors"]) < 12:
            add = tk.Label(swatches, text="+", bg=PANEL2, fg=FG, cursor="hand2", font=(F, 14))
            add.grid(row=0, column=len(cfg["colors"]), ipadx=P(12), ipady=P(1))
            add.bind("<Button-1>", lambda e: add_color())

    def edit_color(i):
        c = colorchooser.askcolor(cfg["colors"][i], title="Pick a colour", parent=root)
        if c and c[1]:
            cfg["colors"][i] = c[1].upper()
            save_config(cfg)
            draw_swatches()

    def remove_color(i):
        if len(cfg["colors"]) > 1:
            cfg["colors"].pop(i)
            save_config(cfg)
            draw_swatches()

    def add_color():
        c = colorchooser.askcolor("#FFFFFF", title="Add a colour", parent=root)
        if c and c[1]:
            cfg["colors"].append(c[1].upper())
            save_config(cfg)
            draw_swatches()

    def on_preset(_=None):
        cfg["colors"] = list(PRESETS[preset_var.get()])
        save_config(cfg)
        draw_swatches()
        preset_var.set("Load preset…")
        preset_box.selection_clear()
    preset_box.bind("<<ComboboxSelected>>", on_preset)
    draw_swatches()

    og = ttk.Frame(t_col)
    og.pack(fill="x", pady=(P(12), 0))
    ttk.Label(og, text="Colour order on beat").grid(row=0, column=0, sticky="w")
    combo(og, "order", ["Sequential", "Random", "Ping-pong"], 12).grid(row=0, column=1, sticky="w", padx=P(10))
    check(og, "Slow colour drift", "idle_color_cycle", row=0, column=2, sticky="w", padx=(P(20), 0))

    section(t_col, "Album art")
    alb_seen = [None]
    check(t_col, "Use the playing song's album-art colours instead of mine", "album_colors",
          cb=lambda: alb_seen.__setitem__(0, None)).pack(anchor="w")
    alb_row = ttk.Frame(t_col)
    alb_row.pack(fill="x", pady=(P(6), 0))
    alb_sw = tk.Frame(alb_row, bg=BG)
    alb_sw.pack(side="left")
    alb_txt = ttk.Label(alb_row, text="", style="Muted.TLabel")
    alb_txt.pack(side="left", padx=(P(10), 0))

    def draw_album():
        key = (now.version, now.playing, cfg["album_colors"], now.title)
        if key == alb_seen[0]:
            return
        alb_seen[0] = key
        for w in alb_sw.winfo_children():
            w.destroy()
        for h in now.palette[:6]:
            tk.Frame(alb_sw, bg=h, width=P(22), height=P(22)).pack(side="left", padx=(0, P(4)))
        if not now.title:
            msg = "No song reported by Windows — your own colours are used."
            song = ""
        else:
            song = f"♪ {now.title}" + (f" — {now.artist}" if now.artist else "")
            if not now.playing:
                msg = f"{song}   (paused — your own colours)"
            elif not now.palette:
                msg = f"{song}   (no colourful cover — your own colours)"
            else:
                msg = song + ("" if cfg["album_colors"] else "   (album colours off)")
        alb_txt.config(text=msg)
        if song and len(song) > 70:
            song = song[:68] + "…"
        song_lbl.config(text=song + ("" if now.playing or not song else "  ⏸"))

    # --- Beat
    t_beat = tab("Beat")
    section(t_beat, "Detection")
    g1 = ttk.Frame(t_beat)
    g1.pack(fill="x")
    g1.columnconfigure(0, minsize=P(190))
    ttk.Label(g1, text="Detect beats from").grid(row=0, column=0, sticky="w", pady=P(5))
    combo(g1, "beat_source", ["Bass (kick)", "Full range"], 14).grid(row=0, column=1, sticky="w", padx=(P(14), 0))
    slider(g1, 1, "Beat sensitivity", "beat_sensitivity", 0.3, 2.5, lambda v: f"{v:.1f}×", hint="higher = more flashes")
    slider(g1, 2, "Min time between beats", "min_gap_ms", 80, 600, lambda v: f"{int(v)} ms", True)
    check(g1, "Lock to the song's tempo and flash on time (predict beats)", "predict_beats",
          row=3, column=0, columnspan=4, sticky="w", pady=(P(6), 0))
    slider(g1, 4, "Flash early by", "beat_lead_ms", 0, 200, lambda v: f"{int(v)} ms", True,
           hint="raise if the lights feel late")
    section(t_beat, "Look")
    g2 = ttk.Frame(t_beat)
    g2.pack(fill="x")
    g2.columnconfigure(0, minsize=P(190))
    slider(g2, 0, "Flash / fade length", "fade_ms", 60, 1500, lambda v: f"{int(v)} ms", True)
    slider(g2, 1, "Spectrum / meter gain", "react_gain", 0.4, 2.5, lambda v: f"{v:.1f}×")
    slider(g2, 2, "Min brightness", "min_brightness", 0, 60, lambda v: f"{int(v)} %", True)
    slider(g2, 3, "Max brightness", "max_brightness", 10, 100, lambda v: f"{int(v)} %", True)

    # --- Screen
    t_scr = tab("Screen")
    section(t_scr, "Screen colours", "used by Screen Sync, Screen + Beat, and Auto when no music plays")
    g3 = ttk.Frame(t_scr)
    g3.pack(fill="x")
    g3.columnconfigure(0, minsize=P(190))
    ttk.Label(g3, text="Layout").grid(row=0, column=0, sticky="w", pady=P(5))
    combo(g3, "screen_layout", ["Per zone (left → right)", "Whole screen (one colour)"], 26
          ).grid(row=0, column=1, columnspan=2, sticky="w", padx=(P(14), 0))
    slider(g3, 1, "Colour boost", "screen_boost", 0.5, 2.5, lambda v: f"{v:.1f}×")
    slider(g3, 2, "Smoothing", "screen_smooth", 0.0, 0.95, lambda v: f"{int(v * 100)} %")
    check(g3, "Dim the keyboard in dark scenes (not used by Auto, which stays at full brightness)",
          "screen_follow_brightness", row=3, column=0, columnspan=4, sticky="w", pady=(P(6), 0))

    # --- Devices
    t_dev = tab("Devices")

    def device(parent, title):
        card = tk.Frame(parent, bg=PANEL)
        card.pack(fill="x", pady=(P(12), 0))
        inner = ttk.Frame(card, style="Card.TFrame")
        inner.pack(fill="x", padx=P(16), pady=P(12))
        top_ = ttk.Frame(inner, style="Card.TFrame")
        top_.pack(fill="x")
        ttk.Label(top_, text=title, style="Card.TLabel", font=(F + " Semibold", 11)).pack(side="left")
        st = ttk.Label(top_, text="", style="CardMuted.TLabel")
        st.pack(side="right")
        return inner, st

    kb_card, kb_st = device(t_dev, "⌨  Acer keyboard + lid logo")
    check(kb_card, "Also light the lid logo", "sync_logo", card=True).pack(anchor="w", pady=(P(4), 0))
    rz_card, rz_st = device(t_dev, "🖱  Razer mouse (Chroma)")
    check(rz_card, "Mirror the keyboard on my Razer mouse — Synapse keeps buttons, macros and DPI", "razer_sync",
          card=True).pack(anchor="w", pady=(P(4), 0))
    pd_card, pd_st = device(t_dev, "🎮  Controller")
    check(pd_card, "Vibrate on the beat and on drops (only while a song plays)", "rumble",
          card=True).pack(anchor="w", pady=(P(4), 0))
    pg = ttk.Frame(pd_card, style="Card.TFrame")
    pg.pack(fill="x", pady=(P(4), 0))
    ttk.Label(pg, text="Vibration strength", style="Card.TLabel").grid(row=0, column=0, sticky="w")
    rv = tk.DoubleVar(value=cfg["rumble_strength"])
    rv_lbl = ttk.Label(pg, text=f"{cfg['rumble_strength']} %", style="Val.TLabel", background=PANEL)

    def rv_changed(_=None):
        cfg["rumble_strength"] = int(round(rv.get()))
        rv_lbl.config(text=f"{cfg['rumble_strength']} %")
    style.configure("Card.Horizontal.TScale", background=ACC, troughcolor=PANEL2, bordercolor=PANEL2,
                    lightcolor=PANEL2, darkcolor=PANEL2, gripcount=0, sliderlength=P(14), sliderthickness=P(14))
    rs = ttk.Scale(pg, from_=10, to=100, variable=rv, command=rv_changed, length=SL, style="Card.Horizontal.TScale")
    rs.grid(row=0, column=1, padx=(P(14), P(6)))
    rs.bind("<ButtonRelease-1>", lambda e: save_config(cfg))
    rv_lbl.grid(row=0, column=2)
    ttk.Label(t_dev, text="Pause or close hands every device back to its own lighting (PredatorSense / Synapse).",
              style="Muted.TLabel").pack(anchor="w", pady=(P(14), 0))

    # ------------------------------------------------------------------ live refresh
    def tick():
        draw_album()
        prev.delete("all")
        w = max(prev.winfo_width(), P(300))
        gap = P(8)
        zw = (w - gap * (NZ - 1)) / NZ
        for z, c in enumerate(eng.current):
            x = z * (zw + gap)
            rrect(prev, x, 0, x + zw, PH, P(10), fill=rgb_to_hex(c), outline="")
            prev.create_text(x + zw / 2, PH + P(10), text=f"Zone {z + 1}", fill=MUTED, font=(F, 8))
        showing = eng.renderer.eff_mode
        err = eng.error or an.error or (sc.error if showing in SCREEN_MODES else "")
        t = time.time()
        playing = t - an.last_audio < 0.3
        if err:
            now_lbl.config(text="⚠ " + err, foreground=WARN)
        else:
            if not eng.enabled:
                big, col = "⏸  Paused — devices show their own lighting", "#FFB020"
            elif eng.renderer.auto_screen:
                big, col = "🖥  No music  →  Screen colours", FG
            elif cfg["auto_screen"] and cfg["mode"] != "Screen Sync":
                big, col = f"♪  Music  →  {cfg['mode']}", ACC
            else:
                big, col = f"{cfg['mode']}", ACC
            if eng.enabled and playing and an.bpm and not eng.renderer.auto_screen:
                big += f"   ·   {an.bpm:.0f} BPM" + ("" if an.locked else " (finding beat…)")
            if eng.enabled and t - an.drop_t < 1.5:
                big += "   ·   ⚡ DROP!"
            elif eng.enabled and an.buildup > 0.15:
                big += "   ·   build-up…"
            now_lbl.config(text=big, foreground=col)
        bits = [("🔊 " + an.device) if playing else "waiting for audio…",
                f"keyboard {eng.fps:.0f}/s"]
        if showing in SCREEN_MODES and sc.fps:
            bits.append(f"screen {sc.fps:.0f} fps")
        if eng.renderer.auto_screen and playing:
            bits.append("sound, but not music")
        det_lbl.config(text="   ·   ".join(bits))
        # device cards
        kb_st.config(text="✓ connected" if not eng.error else "⚠ " + eng.error,
                     foreground=OK if not eng.error else WARN)
        if not cfg["razer_sync"]:
            rz_st.config(text="off", foreground=MUTED)
        elif not eng.enabled:
            rz_st.config(text="paused", foreground=MUTED)
        elif razer.state == "on":
            rz_st.config(text="✓ synced", foreground=OK)
        elif razer.state in ("connecting", "off"):
            rz_st.config(text="connecting…", foreground=MUTED)
        else:
            rz_st.config(text="⚠ " + razer.state, foreground=WARN)
        if not rumble.pads:
            pd_st.config(text="no controller found", foreground=MUTED)
        elif not cfg["rumble"]:
            pd_st.config(text="connected · off", foreground=MUTED)
        elif eng.enabled and an.music and rumble.state == "vibrating on the beat":
            pd_st.config(text="✓ vibrating", foreground=OK)
        else:
            pd_st.config(text="✓ ready", foreground=OK)
        root.after(40, tick)

    def on_close():
        save_config(cfg)
        eng.running = False
        an.running = False
        sc.running = False
        now.stop()
        razer.stop()
        rumble.stop()
        eng.join(timeout=1.5)
        rumble.join(timeout=1.0)
        razer.join(timeout=2.0)
        root.destroy()

    try:
        nb.select(int(cfg["ui_tab"]))
    except Exception:
        pass
    nb.bind("<<NotebookTabChanged>>", lambda e: cfg.__setitem__("ui_tab", nb.index("current")))

    # window icon: the four zones
    ico = tk.PhotoImage(width=32, height=32)
    for z, h in enumerate(("#00AEC7", "#7B2FF7", "#FF2D95", "#FFB020")):
        ico.put(h, to=(z * 8 + 1, 6, z * 8 + 7, 26))
    root.iconphoto(True, ico)

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.deiconify()
    root.after(100, tick)
    root.mainloop()


# --------------------------------------------------------------------------- main
def run_diag(seconds: int = 10) -> None:
    """Headless run that logs what the engine renders and sends."""
    cfg = load_config()
    an = Analyzer(cfg)
    sc = ScreenSampler(cfg)
    eng = Engine(cfg, an, sc)
    an.start(); sc.start(); eng.start(); eng.ready.wait(10)
    log(f"DIAG start mode={cfg['mode']} device={eng.device!r} err={eng.error!r}")
    for s in range(seconds):
        time.sleep(1)
        log(f"DIAG t={s + 1}s audio_age={time.time() - an.last_audio:.2f} beats={an.beats} fps={eng.fps:.0f} "
            f"writes={eng.writes} screen_fps={sc.fps:.0f} current={eng.current} err={eng.error or an.error or sc.error!r}")
    eng.running = an.running = sc.running = False
    eng.join(3)


def main() -> None:
    if "--diag" in sys.argv:
        run_diag()
        return
    if "--set" in sys.argv:
        rgb = tuple(int(x) for x in sys.argv[sys.argv.index("--set") + 1].split(","))
        kb = AcerKeyboard()
        kb.set_static(rgb)
        kb.close()
        return
    try:
        run_gui()
    except Exception:
        log(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
