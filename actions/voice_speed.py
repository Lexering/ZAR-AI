"""ZAR's voice a bit faster (or slower) WITHOUT changing its pitch.

Gemini's voice has no speed setting, so the audio is time-stretched right before it is played, with WSOLA:
short overlapping pieces of the voice are taken a little further apart than they are put back together,
each one at the point where it joins best with the previous one (so there are no clicks or a robotic sound).

The speed is kept in config/voice_speed.json and can be changed by voice («habla más rápido / más despacio»).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

DEFAULT_SPEED = 1.15
MIN_SPEED, MAX_SPEED = 0.8, 1.6
_CFG = Path(__file__).resolve().parent.parent / "config" / "voice_speed.json"
_cache = {"t": 0.0, "speed": DEFAULT_SPEED}


def get_speed() -> float:
    """Current speed (re-read from disk at most every 2 s, so a change applies within the same answer)."""
    now = time.monotonic()
    if now - _cache["t"] > 2.0:
        _cache["t"] = now
        try:
            _cache["speed"] = float(json.loads(_CFG.read_text(encoding="utf-8")).get("speed", DEFAULT_SPEED))
        except Exception:
            _cache["speed"] = DEFAULT_SPEED
    return max(MIN_SPEED, min(MAX_SPEED, _cache["speed"]))


def set_speed(value) -> str:
    """value: a number (1.2) or a word: faster / slower / normal (also in Spanish)."""
    cur = get_speed()
    v = str(value or "").strip().lower().replace(",", ".")
    if any(k in v for k in ("rap", "fast", "más", "mas", "+", "up")):
        new = cur + 0.1
    elif any(k in v for k in ("lent", "desp", "slow", "menos", "-", "down")):
        new = cur - 0.1
    elif any(k in v for k in ("normal", "reset", "default", "origin")):
        new = 1.0
    else:
        try:
            new = float(v.rstrip("x%"))
            if new > 5:                               # «120 %» → 1.2
                new /= 100.0
        except ValueError:
            return f"Velocidad de voz actual: {cur:.2f}x. Dime «más rápido», «más despacio», «normal» o un número (1.2)."
    new = round(max(MIN_SPEED, min(MAX_SPEED, new)), 2)
    _CFG.parent.mkdir(parents=True, exist_ok=True)
    _CFG.write_text(json.dumps({"speed": new}), encoding="utf-8")
    _cache.update(t=time.monotonic(), speed=new)
    edge = " (es el máximo)" if new >= MAX_SPEED else (" (es el mínimo)" if new <= MIN_SPEED else "")
    return f"Hecho: ahora hablo a {new:.2f}x{edge}. Dilo en una frase corta, ya a la nueva velocidad."


class TimeStretch:
    """Streaming WSOLA for 16-bit mono audio. feed() returns the stretched audio available so far; flush() the rest."""

    def __init__(self, rate: int = 24000):
        self.n = int(rate * 0.040)            # 40 ms pieces
        self.hs = self.n // 2                 # put back every 20 ms
        self.delta = int(rate * 0.006)        # look ±6 ms for the best joint
        self.win = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(self.n) / self.n)).astype(np.float32)  # periodic Hann
        self.reset()

    def reset(self):
        self.buf = np.zeros(0, dtype=np.float32)
        self.pos = 0.0                        # ideal next read position (in buf)
        self.prev = None                      # where the previous piece was actually read
        self.ola = np.zeros(self.n, dtype=np.float32)
        self.speed = 1.0
        self.odd = b""

    def feed(self, pcm: bytes, speed: float) -> bytes:
        pcm = self.odd + pcm                     # a chunk with an odd number of bytes would shift every sample after it
        self.odd = pcm[len(pcm) // 2 * 2:]
        pcm = pcm[: len(pcm) // 2 * 2]
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if abs(speed - 1.0) < 0.01 and self.prev is None and not self.buf.size:
            return pcm                        # normal speed and nothing pending: untouched
        self.speed = speed
        self.buf = np.concatenate([self.buf, x])
        out = []
        n, hs, d = self.n, self.hs, self.delta
        ha = hs * speed
        while True:
            a = int(self.pos)
            if self.prev is None:
                best = a
                if a + n > len(self.buf):
                    break
            else:
                lo, hi = max(0, a - d), a + d
                nat = self.prev + hs          # what would naturally follow the previous piece
                if hi + n > len(self.buf) or nat + n > len(self.buf):
                    break
                ref = self.buf[nat:nat + n]
                seg = self.buf[lo:hi + n]
                corr = np.correlate(seg, ref, mode="valid")
                best = lo + int(np.argmax(corr))
            self.ola += self.buf[best:best + n] * self.win
            out.append(self.ola[:hs].copy())
            self.ola = np.concatenate([self.ola[hs:], np.zeros(hs, dtype=np.float32)])
            self.prev = best
            self.pos += ha
        # drop audio that will never be read again
        keep = max(0, min(int(self.pos) - d, self.prev if self.prev is not None else int(self.pos)) - 1)
        if keep > 0:
            self.buf = self.buf[keep:]
            self.pos -= keep
            if self.prev is not None:
                self.prev -= keep
        if not out:
            return b""
        y = np.concatenate(out)
        return np.clip(y, -32768, 32767).astype(np.int16).tobytes()

    def flush(self) -> bytes:
        """End of an answer: play what is still inside (the overlap + the unread tail), then start clean."""
        if self.prev is None:
            rest = self.buf
        else:
            rest = self.buf[self.prev + self.hs:]    # = the fading half of the last piece + what follows, untouched
        self.reset()
        if not rest.size:
            return b""
        return np.clip(rest, -32768, 32767).astype(np.int16).tobytes()
