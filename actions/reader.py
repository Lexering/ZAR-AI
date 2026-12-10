"""ZAR reads texts WORD FOR WORD with a reading voice (instead of Gemini, which tends to summarise).

Voices, in order:
  1. Microsoft neural voices (edge-tts: free, no key, very natural; needs internet)
  2. Windows' own voices (SAPI, offline) if they speak that language
  3. none → the caller falls back to letting Gemini read

The audio goes into ZAR's normal playback queue, so barge-in, the speed setting and the echo model all work the same.
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import tempfile
import time
import wave

RATE = 24000
VOICES = {"es": ["es-ES-AlvaroNeural", "es-ES-ElviraNeural", "es-MX-JorgeNeural"],
          "en": ["en-GB-RyanNeural", "en-GB-SoniaNeural", "en-US-GuyNeural"]}
_dead = {"edge": 0.0, "sapi": 0.0}


def log(msg: str):
    print(f"[ZAR] Lectura: {msg}")


def units(paragraphs: list[str], max_chars: int = 320) -> list[tuple[int, str]]:
    """Paragraphs → pieces of 1–3 sentences (paragraph index, text). Small pieces = little to repeat after a pause."""
    out = []
    for k, p in enumerate(paragraphs):
        cur = ""
        for s in re.split(r"(?<=[.!?…:;])\s+", p.strip()):
            if not s:
                continue
            if cur and len(cur) + len(s) > max_chars:
                out.append((k, cur))
                cur = s
            else:
                cur = (cur + " " + s).strip()
        if cur:
            out.append((k, cur))
    return out


def _clean(text: str) -> str:
    t = re.sub(r"[*_#`>|]+", " ", text)                 # markdown marks would be read aloud
    return re.sub(r"\s+", " ", t).strip()


async def _edge(text: str, lang: str) -> bytes:
    import edge_tts                                      # pip install edge-tts
    import miniaudio                                     # pip install miniaudio (mp3 → pcm)
    last = None
    for voice in VOICES.get(lang, VOICES["es"]):
        try:
            mp3 = b""
            async for ch in edge_tts.Communicate(text, voice).stream():
                if ch.get("type") == "audio":
                    mp3 += ch["data"]
            if not mp3:
                raise RuntimeError("sin audio")
            snd = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=RATE)
            return snd.samples.tobytes()
        except Exception as e:
            last = e
    raise RuntimeError(f"edge-tts: {last}")


def _sapi(text: str, lang: str) -> bytes:
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    try:
        v = win32com.client.Dispatch("SAPI.SpVoice")
        want = {"es": ("c0a", "40a", "80a"), "en": ("809", "409")}.get(lang, ())
        chosen = None
        for tok in v.GetVoices():
            lng = (tok.GetAttribute("Language") or "").lower()
            if any(w in lng.split(";") for w in want):
                chosen = tok
                break
        if chosen is None:
            raise RuntimeError("Windows no tiene voz en ese idioma")
        v.Voice = chosen
        fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
        fmt.Type = 26                                    # SAFT24kHz16BitMono
        path = os.path.join(tempfile.gettempdir(), f"zar_read_{os.getpid()}.wav")
        st = win32com.client.Dispatch("SAPI.SpFileStream")
        st.Format = fmt
        st.Open(path, 3)                                 # SSFMCreateForWrite
        v.AudioOutputStream = st
        v.Speak(text)
        st.Close()
        with wave.open(path, "rb") as w:
            data = _to_pcm24(w.readframes(w.getnframes()), w.getframerate(), w.getnchannels(), w.getsampwidth())
        try:
            os.remove(path)
        except OSError:
            pass
        return data
    finally:
        pythoncom.CoUninitialize()


def _to_pcm24(raw: bytes, rate: int, channels: int, width: int) -> bytes:
    """Any WAV the system voice gives → 24 kHz mono 16-bit (what ZAR's speaker plays). A wrong format here sounds
    like garbled noise, so it is always converted, never assumed."""
    import numpy as np
    if width == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) * 256.0
    elif width == 2:
        x = np.frombuffer(raw[:len(raw) // 2 * 2], dtype=np.int16).astype(np.float32)
    elif width == 4:
        x = np.frombuffer(raw[:len(raw) // 4 * 4], dtype=np.int32).astype(np.float32) / 65536.0
    else:
        raise RuntimeError(f"formato de audio raro ({width} bytes)")
    if channels > 1:
        x = x[: len(x) // channels * channels].reshape(-1, channels).mean(axis=1)
    if rate != RATE and len(x):
        n = int(len(x) * RATE / rate)
        x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
    return np.clip(x, -32768, 32767).astype(np.int16).tobytes()


def _looks_like_speech(pcm: bytes, text: str) -> bool:
    """Guard: a reading must last roughly as long as the text needs and not be pure noise or silence."""
    import numpy as np
    x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32)
    secs = len(x) / RATE
    words = max(1, len(text.split()))
    if secs < words * 0.12 or secs > words * 1.5 + 3:
        return False
    rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    zcr = float(np.mean(np.abs(np.diff(np.sign(x))) > 0)) if len(x) > 1 else 1.0   # noise flips sign constantly
    return 150.0 < rms < 14000.0 and zcr < 0.3


async def synth(text: str, lang: str) -> bytes:
    """Exact text → 24 kHz mono 16-bit PCM. Raises if no reading voice works."""
    text = _clean(text)
    if not text:
        return b""
    errs = []
    if time.monotonic() > _dead["edge"]:
        try:
            pcm = await asyncio.wait_for(_edge(text, lang), timeout=25)
            if not _looks_like_speech(pcm, text):
                raise RuntimeError("el audio no parece voz")
            return pcm
        except Exception as e:
            errs.append(str(e)[:120])
            _dead["edge"] = time.monotonic() + 120       # don't retry it for every sentence
    if time.monotonic() > _dead["sapi"]:
        try:
            pcm = await asyncio.to_thread(_sapi, text, lang)
            if not _looks_like_speech(pcm, text):
                raise RuntimeError("el audio de Windows no parece voz")
            return pcm
        except Exception as e:
            errs.append(f"sapi: {str(e)[:120]}")
            _dead["sapi"] = time.monotonic() + 600
    raise RuntimeError("; ".join(errs) or "sin voz de lectura")


def available() -> bool:
    try:
        import importlib
        importlib.invalidate_caches()               # they may have just been installed in the background
        import edge_tts, miniaudio  # noqa: F401
        return True
    except Exception:
        pass
    try:
        import win32com.client  # noqa: F401
        return os.name == "nt"
    except Exception:
        return False


class Reader:
    """Plays a list of pieces in order through ZAR's playback queue, one piece ahead, and can pause / resume."""

    def __init__(self, put, queue_empty, log_fn=log, on_text=None):
        self.put, self.queue_empty, self.log, self.on_text = put, queue_empty, log_fn, on_text
        self.task: asyncio.Task | None = None
        self.items: list[tuple[int, str]] = []
        self.lang = "es"
        self.pos = 0                  # next piece to play
        self.playing = -1             # piece now in the playback queue
        self.paused = False
        self.reason = ""              # explicit | user | barge
        self.on_end = None
        self.failed = False

    @property
    def active(self) -> bool:
        return self.task is not None and not self.task.done()

    def start(self, items, lang, on_end=None, start_at: int = 0):
        self.stop()
        self.items, self.lang, self.on_end = items, lang, on_end
        self.pos, self.playing, self.paused, self.reason, self.failed = start_at, -1, False, "", False
        self.task = asyncio.ensure_future(self._run())

    def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = None
        self.paused = False

    def pause(self, reason: str):
        """Stop now. The piece that was playing will be read again on resume."""
        if not self.active:
            return
        if self.playing >= 0:
            self.pos = min(self.pos, self.playing)
        self.playing = -1
        self.paused, self.reason = True, reason

    def resume(self):
        if self.active:
            self.paused, self.reason = False, ""

    def paragraph(self) -> int:
        k = self.playing if self.playing >= 0 else self.pos
        return self.items[min(k, len(self.items) - 1)][0] if self.items else 0

    async def _run(self):
        nxt = None
        try:
            while self.pos < len(self.items):
                while self.paused:
                    nxt = None                           # position may have changed: make it again
                    await asyncio.sleep(0.15)
                k = self.pos
                if nxt is None or nxt[0] != k:
                    nxt = (k, asyncio.ensure_future(synth(self.items[k][1], self.lang)))
                try:
                    pcm = await nxt[1]
                except Exception as e:
                    self.failed = True
                    self.log(f"no hay voz de lectura ({e})")
                    if self.on_end:
                        self.on_end(failed=True, at=k)
                    return
                if k + 1 < len(self.items):              # prepare the next piece while this one plays
                    nxt = (k + 1, asyncio.ensure_future(synth(self.items[k + 1][1], self.lang)))
                else:
                    nxt = None
                while not self.queue_empty() and not self.paused:     # previous piece still sounding
                    await asyncio.sleep(0.05)
                if self.paused or self.pos != k:
                    continue
                self.playing = k
                if self.on_text:
                    try:
                        self.on_text(self.items[k][1])
                    except Exception:
                        pass
                step = RATE * 2 // 10                    # 0.1 s chunks
                for i in range(0, len(pcm), step):
                    if self.paused:
                        break
                    self.put(pcm[i:i + step])
                if self.paused:
                    continue
                self.pos = k + 1
            while not self.queue_empty():                # let the last piece finish
                await asyncio.sleep(0.1)
                if self.paused:
                    return
            if self.on_end:
                self.on_end(failed=False, at=len(self.items))
        except asyncio.CancelledError:
            pass
