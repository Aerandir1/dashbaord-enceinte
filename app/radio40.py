"""Mode « Radio années 40 » : emulation d'un poste a lampes en modulation d'amplitude.

Deux parties :

  1. la chaine d'effets, executee par CamillaDSP apres l'egaliseur (extend_config) :
       mono -> coupe-bas / bande AM -> compression (AGC) -> saturation des lampes
       -> evanouissement (fading) -> resonances du coffret et du haut-parleur
       -> bande etroite -> limiteur de securite ;
  2. l'ambiance (souffle, ronflement secteur, parasites, sifflement d'accord),
     generee ici et jouee par aplay. Elle passe par dmix, donc par la meme
     chaine d'effets que la musique.

L'ambiance ne joue que si de la musique joue vraiment (niveau mesure par
CamillaDSP) : sans cela le poste soufflerait toute la nuit, et CamillaDSP ne se
mettrait jamais en pause.
"""

import json
import os
import random
import subprocess
import threading
import time

from app.config import CAMILLADSP_WS_URL, RADIO40_ALSA_DEVICE, RADIO40_STATE_FILE

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

EFFECT_ID = "radio40"
EFFECT_NAME = "Radio années 40"

RATE = 44100
AMBIENCE_SECONDS = 40
FADER = "Aux1"

# Niveau moyen (dBFS) au-dessus duquel on considere que de la musique joue.
# L'ambiance doit rester nettement en dessous, sinon elle s'entretiendrait seule.
MUSIC_THRESHOLD_DB = -50.0
# Un passage calme ou l'ecart entre deux pistes ne doit pas couper le souffle.
HOLD_SECONDS = 12.0

_enabled = False
_wake = threading.Event()


# ── Chaine d'effets ─────────────────────────────────────────────────────────

def _biquad(kind, freq, **params):
    return {"type": "Biquad", "parameters": {"type": kind, "freq": float(freq), **params}}


def _butterworth(kind, freq, order=4):
    return {"type": "BiquadCombo", "parameters": {"type": kind, "freq": float(freq), "order": order}}


def _gain(db):
    return {"type": "Gain", "parameters": {"gain": float(db), "inverted": False}}


def extend_config(config):
    """Ajoute la chaine a une config CamillaDSP, apres l'egaliseur deja en place."""
    before = {
        # Emetteur AM : ni grave profond ni aigu au-dela de 5 kHz.
        "radio40_hp": _butterworth("ButterworthHighpass", 130),
        "radio40_if": _butterworth("ButterworthLowpass", 5000),
    }
    after = {
        # Etage a lampes pousse : ecretage doux, donc des harmoniques.
        "radio40_drive": _gain(7.0),
        "radio40_tube": {"type": "Limiter", "parameters": {"soft_clip": True, "clip_limit": -6.0}},
        # Evanouissement de l'onde, pilote par le fader Aux1 (voir _Worker).
        "radio40_fading": {
            "type": "Volume",
            "parameters": {"fader": FADER, "ramp_time": 800.0, "limit": 0.0},
        },
        # Coffret en bois et haut-parleur de 20 cm.
        "radio40_box": _biquad("Peaking", 220, gain=4.0, q=1.6),
        "radio40_hollow": _biquad("Peaking", 480, gain=-3.0, q=1.2),
        "radio40_cone": _biquad("Peaking", 1500, gain=4.0, q=1.1),
        "radio40_nasal": _biquad("Peaking", 2700, gain=3.5, q=2.2),
        "radio40_lp": _butterworth("ButterworthLowpass", 4200),
        "radio40_trim": _gain(-4.5),
        "radio40_safety": {"type": "Limiter", "parameters": {"soft_clip": False, "clip_limit": -1.0}},
    }
    half = [{"channel": channel, "gain": -6.0, "inverted": False} for channel in (0, 1)]
    config["mixers"] = {
        **(config.get("mixers") or {}),
        "radio40_mono": {
            "channels": {"in": 2, "out": 2},
            "mapping": [{"dest": dest, "sources": half} for dest in (0, 1)],
        },
    }
    config["processors"] = {
        **(config.get("processors") or {}),
        # Antifading (AGC) : releve les passages faibles, et le souffle avec.
        "radio40_agc": {
            "type": "Compressor",
            "parameters": {
                "channels": 2, "attack": 0.015, "release": 0.6,
                "threshold": -30.0, "factor": 3.0, "makeup_gain": 6.0,
            },
        },
    }
    config["filters"] = {**(config.get("filters") or {}), **before, **after}
    config["pipeline"] = list(config.get("pipeline") or []) + [
        {"type": "Mixer", "name": "radio40_mono"},
        {"type": "Filter", "channels": [0, 1], "names": list(before)},
        {"type": "Processor", "name": "radio40_agc"},
        {"type": "Filter", "channels": [0, 1], "names": list(after)},
    ]
    return config


def strip_config(config):
    """Retire mixeur et compresseur (filtres et pipeline sont refaits par eq.py)."""
    for section in ("mixers", "processors"):
        entries = config.get(section) or {}
        config[section] = {k: v for k, v in entries.items() if not k.startswith("radio40_")}
    return config


# ── Ambiance ────────────────────────────────────────────────────────────────

def make_ambience(seconds=AMBIENCE_SECONDS, seed=1940):
    """Boucle d'ambiance : flottants mono, niveau moyen vers -58 dBFS."""
    rng = np.random.default_rng(seed)
    count = int(seconds * RATE)
    t = np.arange(count) / RATE

    # Souffle, ondulant lentement (nombre entier de cycles : la boucle est sans
    # raccord audible).
    swell = 1 + 0.35 * np.sin(2 * np.pi * 3 * t / seconds) + 0.2 * np.sin(2 * np.pi * 7 * t / seconds + 1)
    sound = rng.normal(0, 0.0009, count) * swell

    # Ronflement secteur redresse (50 Hz -> 100 Hz et harmoniques).
    for freq, level in ((100, 0.0007), (200, 0.0005), (300, 0.0003)):
        sound += level * np.sin(2 * np.pi * freq * t)

    def burst(start, length, level):
        n = min(int(length * RATE), count - start)
        if n > 0:
            sound[start:start + n] += level * rng.normal(0, 1, n) * np.exp(-np.arange(n) / (n / 4))

    # Petits craquements, et quelques parasites d'orage plus longs.
    for _ in range(int(seconds * 2.5)):
        burst(int(rng.integers(0, count)), rng.uniform(0.001, 0.004), rng.uniform(0.003, 0.012))
    for _ in range(int(seconds / 8)):
        burst(int(rng.integers(0, count)), rng.uniform(0.08, 0.25), rng.uniform(0.002, 0.004))
    return sound


def make_tuning(seconds=1.6, seed=45):
    """Sifflement de l'aiguille qui cherche la station, joue a l'allumage."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * RATE)) / RATE
    freq = 150 + 2600 * np.abs(1 - t / (seconds * 0.7)) ** 1.5
    envelope = np.sin(np.pi * t / seconds) ** 2
    whistle = 0.006 * np.sin(2 * np.pi * np.cumsum(freq) / RATE)
    return (whistle + rng.normal(0, 0.005, t.size)) * envelope


def to_pcm(sound):
    """Mono flottant -> S16_LE stereo."""
    samples = np.clip(sound * 32767, -32768, 32767).astype("<i2")
    return np.repeat(samples, 2).tobytes()


class _Worker(threading.Thread):
    def __init__(self):
        super().__init__(name="radio40", daemon=True)
        self._connection = None
        self._player = None
        self._loop_pcm = None
        self._fade = 0.0
        self._last_music = None
        self._retry_at = 0.0

    def _command(self, payload):
        from app import eq  # import tardif : eq importe deja ce module
        if self._connection is None:
            self._connection = eq.websocket.create_connection(CAMILLADSP_WS_URL, timeout=3)
        return eq._command(self._connection, payload)

    def _disconnect(self):
        try:
            if self._connection is not None:
                self._connection.close()
        except Exception:
            pass
        self._connection = None

    def _music_playing(self):
        now = time.monotonic()
        if self._command("GetState") == "Running":
            levels = self._command({"GetCaptureSignalRmsSince": 2.0}) or []
            if levels and max(levels) > MUSIC_THRESHOLD_DB:
                self._last_music = now
        return self._last_music is not None and now - self._last_music < HOLD_SECONDS

    def _start_player(self):
        if self._player is not None and self._player.poll() is None:
            return
        if np is None or time.monotonic() < self._retry_at:
            return
        # aplay absent ou refuse : on reessaie plus tard, les effets restent.
        self._retry_at = time.monotonic() + 30
        if self._loop_pcm is None:
            self._loop_pcm = to_pcm(make_ambience())
        player = subprocess.Popen(
            ["aplay", "-q", "-D", RADIO40_ALSA_DEVICE, "-t", "raw",
             "-f", "S16_LE", "-c", "2", "-r", str(RATE), "-"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._player = player
        threading.Thread(target=self._feed, args=(player, self._loop_pcm), daemon=True).start()

    @staticmethod
    def _feed(player, loop_pcm):
        try:
            player.stdin.write(to_pcm(make_tuning()))
            while player.poll() is None:
                player.stdin.write(loop_pcm)
        except (OSError, ValueError):
            pass  # aplay arrete

    def _stop_player(self):
        player, self._player = self._player, None
        self._retry_at = 0.0
        if player is None:
            return
        player.terminate()
        try:
            player.wait(timeout=2)
        except subprocess.TimeoutExpired:
            player.kill()
            player.wait()

    def _drift(self):
        # Marche aleatoire entre -4 et 0 dB, ramenee doucement vers -1 dB.
        self._fade = max(-4.0, min(0.0, self._fade + random.uniform(-0.8, 0.8) + 0.15 * (-1.0 - self._fade)))
        self._command({"SetFaderVolume": [int(FADER[-1]), round(self._fade, 2)]})

    def run(self):
        while True:
            if not _enabled:
                self._stop_player()
                self._disconnect()
                self._last_music = None
                _wake.wait()
            _wake.clear()
            if not _enabled:
                continue
            try:
                if self._music_playing():
                    self._start_player()
                    self._drift()
                else:
                    self._stop_player()
            except Exception as exc:
                # CamillaDSP ou aplay indisponible : on coupe le souffle et on reessaie.
                print(f"[radio40] ambiance indisponible : {exc}")
                self._stop_player()
                self._disconnect()
                self._last_music = None
                _wake.wait(10)
            _wake.wait(1.0)


# ── Etat ────────────────────────────────────────────────────────────────────

def _load():
    try:
        with open(RADIO40_STATE_FILE, "r", encoding="utf-8") as handle:
            return json.load(handle).get("enabled") is True
    except (OSError, ValueError, AttributeError):
        return False


def _save(value):
    directory = os.path.dirname(RADIO40_STATE_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{RADIO40_STATE_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"enabled": value}, handle)
    os.replace(tmp, RADIO40_STATE_FILE)


def enabled():
    return _enabled


def set_enabled(value):
    """Allume ou eteint le poste. Retourne (True, avertissement) ou (False, erreur)."""
    global _enabled
    from app import eq

    previous = _enabled
    _enabled = bool(value)
    ok, error = eq.apply_state(eq.load_state())
    if not ok:
        _enabled = previous
        return False, error
    try:
        _save(_enabled)
    except OSError as exc:
        error = error or f"Mode radio appliqué, mais non enregistré ({exc})."
    _wake.set()
    return True, error


def start():
    global _enabled
    _enabled = _load()
    if _enabled:
        _wake.set()
    _Worker().start()
