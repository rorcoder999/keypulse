# KeyPulse

Music-reactive lighting for the **Acer Predator Helios Neo 16S AI** 4-zone RGB keyboard.
It listens to whatever plays on your speakers (Spotify, YouTube, games — anything) and drives the four keyboard zones
(and optionally the lid logo).

## How it talks to the keyboard
Acer's own `AcerLightingService` runs an OpenRGB server on `localhost:6742` — that's how PredatorSense sets the lights.
KeyPulse connects to it as a client and puts the keyboard in *Direct* mode. One call updates all 4 zones in ~0.1 ms,
so it runs at ~50 updates/s with no audio glitches and **no admin rights**.

(The `AcerGamingFunction` WMI method `SetGamingRgbKb` does *not* work on this model: it stores colours without lighting
the keys, and each call stalls the system long enough to make audio crackle. Don't use it.)

## Run
Double-click `KeyPulse.bat` (or `python keypulse.py`). Requires `numpy`, `soundcard`, `openrgb-python`.

- `python keypulse.py --set 0,174,199` — set a static colour and exit
- `python keypulse.py --diag` — 10 s headless run, logged to `keypulse.log`

**Pause** or **closing** the app hands the keyboard back to whatever effect PredatorSense had set.

## Effects
| Effect | What it does |
|---|---|
| Beat Pulse | Whole keyboard flashes on each beat and fades; next colour every beat |
| Beat Wave | Each beat sweeps a pulse across the 4 zones |
| Beat Switch | Colour snaps to the next one on every beat |
| Multi-Colour Beat | Each beat, all 4 zones jump to *different* colours from your list (no zone repeats its last colour) |
| Colour Chase | Each beat, colours slide one zone to the right and a new colour enters zone 1 |
| Instrument Split | Drums on the keyboard: kick → zones 1–2, snare → zone 3, hi-hats → zone 4 (colours 1/2/3) |
| Strobe | Hard flash on strong beats only |
| Spectrum | Zones = bass / low-mid / high-mid / treble |
| Mood | Colour follows how bright the music sounds, brightness follows loudness |
| VU Meter | Zones fill left→right with loudness |
| Screen Sync | Keyboard copies your screen's colours (left→right screen strips → zones 1–4) |
| Screen + Beat | Screen colours, pulsing brighter on every beat |
| Static | Your colours, no music reaction |

**Screen effects** sample a 64×36 thumbnail of the primary screen 30×/s (GDI, cheap on CPU). Options: per-zone or
whole-screen colour, colour boost, smoothing, and dimming in dark scenes. DRM-protected video (e.g. Netflix in a
browser) and some exclusive-fullscreen games capture as black, so the keyboard will dim there.

## Auto: music ↔ screen
With **Auto** ticked (default), the effect you pick plays while music is playing; the rest of the time the keyboard
shows **Screen Sync at full brightness** (ignores the brightness sliders and dark-scene dimming). Screen + Beat counts as a music effect here: it plays while music is on, and plain Screen Sync at full brightness takes over when it stops, with a 0.6 s crossfade.

- **Music (not speech)** (default): needs ~2 s of sound that is continuous (speech has near-silent gaps between words
  20–60 % of the time, songs ~0 %) or has a steady tempo. Talking videos, notification dings and short sounds stay on
  screen colours. A song is detected in ~3 s.
- **Any sound**: any ~1.5 s of continuous audio counts.
- Back to screen after 3 s of silence, or ~6 s of speech-like audio.

If you pick plain Screen Sync yourself, Auto has nothing to switch.

## Album-art colours
With **Use the playing song's album-art colours** ticked (default), the beat effects use colours taken from the cover
of whatever is playing — Spotify, YouTube/YouTube Music in a browser, any app that shows in the Windows media flyout.
`nowplaying.ps1` (run hidden by KeyPulse, no extra packages) reads the song from the Windows media-session API and
saves the cover to `%TEMP%\keypulse`; KeyPulse picks up to 5 vivid, clearly different hues from it. Grey or
black-and-white covers, paused songs, or apps that report nothing fall back to your own colours. The current song and
its palette show under the colour swatches.

## Drop burst
KeyPulse watches the bass over ~16 s. When the bass has been ≥ 6 dB under the song's usual level for ≥ 2 s while the
music keeps playing (a breakdown / build-up), and then jumps back ≥ 9 dB, that's a drop: the keyboard flashes white
and strobes through your colours for ~1.2 s on top of any music effect. Status shows "build-up…" and "⚡ DROP!".
At most one burst per 10 s; song starts after silence don't count.

## Razer mouse sync
**Sync my Razer mouse** (default on) mirrors the keyboard onto a Razer Chroma mouse (tested: Basilisk V3) at ~30
updates/s: keyboard zone 1 → the mouse's left side, zone 4 → its right side, the scroll wheel and logo in between
(blended). It uses Razer's official **Chroma SDK** (the local REST service Synapse runs on `localhost:54235`), which
only borrows the *lighting* — buttons, macros, DPI, profiles and every other Synapse feature keep working.
Pause, close, or untick it and Synapse gets its own lighting back. Needs Synapse running; if lighting doesn't follow,
check that Chroma apps are allowed in Synapse (Chroma / Connect settings).

## Controller vibration
**Vibrate my controller on the beat** (default on) pulses any Xbox-compatible controller (tested: Kreo Mirage, which
connects as an Xbox 360 controller) through Windows' built-in XInput: a 70 ms thump on every beat the lights flash
(tempo-locked, so it lands on time) and a 0.6 s full rumble on drops. Strength slider 10–100 %.
It only vibrates while a song is playing in a media app (Spotify, YouTube…) *and* KeyPulse hears music, and it only
sends motor commands while its own pulse is on — so it never fights a game's rumble and changes no controller settings.

The Mirage's **lights** can't be synced: in Xbox mode the controller exposes no colour control, and Kreo publishes no
lighting interface (set them with the controller's RGB button combos).

## Customising
- **Colours**: click a swatch for a full colour picker, `+` to add (up to 12), right-click to remove, or load a preset.
- **Colour order on beat**: Sequential, Random or Ping-pong.
- **Beat sensitivity / min time between beats / flash length**: how eagerly and how long it reacts.
- **Detect beats from**: Bass (kick drums) or Full range (for music without a strong kick).
- **Lock to the song's tempo (predict beats)**: a beat tracker (autocorrelation of the onset envelope over ~4 s)
  finds the tempo and where the beats fall, then fires each flash *before* the kick so the light lands on the beat
  despite capture + keyboard delay. It locks ~3 s into a song, resets on silence between songs, and falls back to
  plain detection (~10 ms late) whenever the rhythm isn't steady. Status shows "BPM (locked)".
- **Flash early by**: how far ahead predicted flashes fire (default 50 ms). Raise it if the lights still feel late,
  lower it if they feel early.
- **Min / max brightness**, **slow colour drift**, **also light the lid logo**.

Settings are saved to `config.json` next to the script; errors go to `keypulse.log`.
