import os
import sys as _sys
# Less heat: numpy/BLAS and the speech models use at most 2 CPU cores instead of all of them (no busy-spinning threads)
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "OMP_WAIT_POLICY"):
    os.environ.setdefault(_v, "PASSIVE" if _v == "OMP_WAIT_POLICY" else "2")
from pathlib import Path as _Path
try:
    from actions.owner_profile import OWNER
except Exception:
    OWNER = "the user"


# Trabajar siempre desde la carpeta de ZAR (aunque se lance desde el Programador de tareas)
_APP_DIR = _Path(_sys.executable).parent if getattr(_sys, "frozen", False) else _Path(__file__).resolve().parent
os.chdir(_APP_DIR)

# Sin consola (pythonw.exe): todo lo que antes salía en la terminal va a logs/alberto.log
if _sys.stdout is None or _sys.stderr is None:
    (_APP_DIR / "logs").mkdir(exist_ok=True)
    _logp = _APP_DIR / "logs" / "alberto.log"
    try:
        if _logp.exists() and _logp.stat().st_size > 5 * 1024 * 1024:     # que no crezca sin fin
            _old = _logp.with_name("alberto.old.log")
            if _old.exists():
                _old.unlink()
            _logp.rename(_old)
    except Exception:
        pass
    _logf = open(_logp, "a", encoding="utf-8", buffering=1)
    _sys.stdout = _sys.stderr = _logf

# Si ZAR se cae, que quede escrito por qué (incluidos fallos internos de Qt, audio, etc.)
import faulthandler as _fh
import datetime as _dt
try:
    _fh.enable(file=_sys.stderr, all_threads=True)
    # If start-up gets stuck, write where it is stuck to the log (cancelled once the window is up)
    _fh.dump_traceback_later(100, repeat=False, file=_sys.stderr)
except Exception:
    pass
print(f"\n===== ZAR arrancando {_dt.datetime.now():%Y-%m-%d %H:%M:%S} "
      f"(pid {os.getpid()}{', reiniciado tras un fallo' if os.environ.get('ALBERTO_RESTART_REASON') else ''}) =====")


def _log_unhandled(exc_type, exc, tb, where="principal"):
    import traceback as _tb
    print(f"[ZAR] ERROR NO CONTROLADO ({where}) {_dt.datetime.now():%H:%M:%S}:")
    _tb.print_exception(exc_type, exc, tb)


# PyQt6 cierra la aplicación entera ante cualquier error sin capturar en la interfaz.
# Con esto el error se apunta en el log y ZAR sigue funcionando.
_sys.excepthook = _log_unhandled
try:
    import threading as _th
    _th.excepthook = lambda a: _log_unhandled(a.exc_type, a.exc_value, a.exc_traceback,
                                              f"hilo {getattr(a.thread, 'name', '?')}")
except Exception:
    pass

# Solo un ZAR a la vez (si ya hay uno, este se cierra sin hacer nada)
if os.name == "nt":
    try:
        import ctypes as _ct
        _MUTEX = _ct.windll.kernel32.CreateMutexW(None, False, "Local\\ZAR_main")
        if _ct.windll.kernel32.GetLastError() == 183:          # ERROR_ALREADY_EXISTS
            print("[ZAR] Ya hay un ZAR en marcha; cierro esta copia.")
            os._exit(0)
    except Exception:
        pass

else:
    try:
        import fcntl as _fcntl
        _LOCK = open(_Path(__file__).resolve().parent / "logs" / ".instance.lock", "w")
        _fcntl.flock(_LOCK, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except BlockingIOError:
        print("[app] Already running; closing this copy.")
        os._exit(0)
    except Exception:
        pass

# Sin terminal, cada programa de consola que lance ZAR (PowerShell, nvidia-smi, cmd...)
# abriría su propia ventana negra. Esto hace que se ejecuten siempre ocultos.
if os.name == "nt":
    import subprocess as _sp
    _CREATE_NO_WINDOW, _NEW_CONSOLE, _DETACHED = 0x08000000, 0x00000010, 0x00000008
    _popen_init = _sp.Popen.__init__

    def _popen_hidden(self, *args, **kwargs):
        flags = kwargs.get("creationflags", 0) or 0
        if not flags & (_NEW_CONSOLE | _DETACHED):      # respeta a quien pide una consola a propósito
            kwargs["creationflags"] = flags | _CREATE_NO_WINDOW
        return _popen_init(self, *args, **kwargs)

    _sp.Popen.__init__ = _popen_hidden

import asyncio
import queue
import collections
import importlib
import re
import threading
import json
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

import numpy as np
import sounddevice as sd
from google import genai
from google.genai import types


def _relax_gemini_keepalive():
    """Gemini Live pings every 20 s and drops the call if the answer takes >20 s (any short stall
    inside ZAR). Give it more room, and more time to reconnect."""
    try:
        from google.genai import live as _live
    except Exception:
        return
    for _name in ("connect", "ws_connect"):
        _orig = getattr(_live, _name, None)
        if _orig is None or getattr(_orig, "_alberto", False):
            continue

        def _patched(*a, _o=_orig, **k):
            k.setdefault("ping_interval", 30)
            k.setdefault("ping_timeout", 60)
            k.setdefault("open_timeout", 30)
            try:
                return _o(*a, **k)
            except TypeError:                     # older websockets without these options
                for x in ("ping_interval", "ping_timeout", "open_timeout"):
                    k.pop(x, None)
                return _o(*a, **k)

        _patched._alberto = True
        setattr(_live, _name, _patched)


_relax_gemini_keepalive()
from ui import JarvisUI
import ui as _ui_module


def _throttle_ui_metrics():
    """La ventana medía la temperatura con PowerShell y la GPU con nvidia-smi cada 1,5 s.
    Ahora: si no funcionan, deja de intentarlo; si funcionan, mide cada 30 s."""
    cls = getattr(_ui_module, "_SysMetrics", None)
    if cls is None:
        return
    for name in ("_get_temp", "_get_gpu"):
        orig = getattr(cls, name, None)
        if orig is None:
            continue
        cache = {"t": 0.0, "v": -1.0, "dead": False}

        def wrapped(self, _orig=orig, _c=cache):
            if _c["dead"]:
                return -1.0
            now = time.time()
            if now - _c["t"] < 30:
                return _c["v"]
            _c["t"] = now
            _c["v"] = _orig(self)
            if _c["v"] < 0:
                _c["dead"] = True                 # no hay sensor / no hay NVIDIA: no repetir
            return _c["v"]

        setattr(cls, name, wrapped)


_throttle_ui_metrics()
from memory.memory_manager import (
    load_memory, update_memory, format_memory_for_prompt,
)


# ═══════════════════════════ AJUSTES DE FLUIDEZ ═══════════════════════════
# Cambia estos valores si quieres afinar el comportamiento.

# Voz de ZAR. Para un JARVIS grave y sereno, prueba estas de oído y quédate con la que más te guste:
#   "Charon"      grave e informativa (la de ahora, buena base JARVIS)
#   "Alnilam"     firme y seria
#   "Gacrux"      madura, de más edad
#   "Iapetus"     clara y neutra
#   "Rasalgethi"  serena y "sabia"
#   "Orus" / "Enceladus"  otras masculinas (Enceladus más susurrante)
# La cadencia de JARVIS (grave, pausada, elegante) la marca el bloque VOICE DELIVERY de prompt.txt.
VOICE_NAME = "Fenrir"   # default; the student picks another one in «Personalizar» (config/desktop.json → "voice")


def _desk_cfg() -> dict:
    try:
        return json.loads((Path(__file__).resolve().parent / "config" / "desktop.json").read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def _banter_on() -> bool:
    return _desk_cfg().get("banter", True) is not False


def _set_banter(on: bool) -> str:
    """Remember the choice (config/desktop.json) so it lasts after restarts."""
    p = Path(__file__).resolve().parent / "config" / "desktop.json"
    d = _desk_cfg()
    d["banter"] = bool(on)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
    return ("Modo vacilón activado otra vez." if on else
            "Modo respetuoso activado y guardado: desde ahora nada de insultos, pullas ni quejas; habla bien, "
            "amable y con buen humor normal. Confírmalo en una frase amable.")


def _voice_name() -> str:
    try:
        v = json.loads((Path(__file__).resolve().parent / "config" / "desktop.json").read_text(encoding="utf-8-sig")).get("voice")
        return v or VOICE_NAME
    except Exception:
        return VOICE_NAME

# Interrumpir a ZAR hablándole encima (como Tony con JARVIS)
BARGE_IN            = True     # False = el micro se apaga mientras habla (comportamiento antiguo)
BARGE_IN_MIN_RMS    = 1000     # Volumen mínimo de tu voz para cortarle. Súbelo si se corta solo.
BARGE_IN_ECHO_RATIO = 1.8      # Cuántas veces más fuerte que su propio eco tiene que ser tu voz
BARGE_IN_FRAMES     = 4        # Bloques seguidos (~64 ms cada uno) por encima del umbral para cortarle
BARGE_IN_VOICE_RATIO = 2.2     # Tu voz debe sonar este número de veces más fuerte que el eco de lo que ZAR dice EN ESE MOMENTO
RESUME_AFTER_S      = 3.5      # Si le cortas y no dices nada en estos segundos, ZAR sigue donde lo dejó
STORY_AUTONEXT_S = 2.0      # end of a story chapter: seconds of silence before ZAR goes on by itself
STORY_MIDGAP_S = 0.8        # it stopped in the middle (a question in the text): carry on almost at once
BARGE_IN_HOLD_S     = 2.5      # Segundos que el micro queda abierto tras detectar que le hablas

# Sensibilidad del micro: sube tu voz automáticamente si el micro del portátil capta bajo
MIC_AUTO_GAIN       = True
MIC_TARGET_RMS      = 4500     # nivel al que lleva tu voz
MIC_GAIN_MAX        = 10.0     # como mucho multiplica tu voz por esto

# Detección de fin de frase: cuanto menor, antes responde (demasiado bajo = te corta a mitad)
SILENCE_MS          = 550
PREFIX_PADDING_MS   = 200

# El modelo de voz (resemblyzer + torch) no se usa en ningún sitio y ralentiza el arranque
PRELOAD_VOICE_MODEL = False

# Saludo al arrancar (solo una vez, no en cada reconexión)
GREET_ON_START      = True

# Ventana: ZAR vive en el fondo del escritorio y en el icono junto al reloj
START_HIDDEN        = True     # runs in the background like part of the system (tray icon + wallpaper)
TRAY_ICON           = True     # icono en la bandeja del sistema (mostrar / silenciar / salir)
MUTE_HOTKEY         = "ctrl+alt+m"   # atajo global para silenciar / activar el micro ("" = desactivado)
PANIC_HOTKEY        = "ctrl+alt+p"   # atajo de pánico: silencia, arma vigilancia y bloquea el PC ("" = off)

# Palabra de activación: solo escucha de verdad cuando oye «ZAR»
WAKE_WORD           = True
AWAKE_WINDOW_S      = 40       # segundos que sigue atento después de hablar contigo (conversación seguida)
WAKE_PREROLL_S      = 1.6      # audio de antes de «ZAR» que también se envía

# Reconocimiento de quién habla
VOICE_ID            = False    # ZAR answers EVERYONE who talks to it (no voice recognition)
# Solo estas personas pueden usar lo delicado (trading, mensajes, correos, borrar archivos).
# Vacío = cualquiera. Ejemplo: ["Ana"]
RESTRICT_SENSITIVE_TO: list[str] = []   # ZAR: no voice lock by default
SENSITIVE_TOOLS = {"trading_bot", "send_message", "whatsapp_scheduler", "email_controller", "file_controller",
                   "security", "cyber_shield"}
SENSITIVE_ACTIONS = {"email_controller": {"send"}, "file_controller": {"delete", "move", "rename", "write"},
                     "security": {"guard_off", "presence_off"},
                     "cyber_shield": {"unpanic", "vault_set", "vault_list"}}


def _is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def enable_admin_mode() -> str:
    """Full permissions: ZAR starts with administrator rights at every logon (a scheduled task with the highest
    privileges), so it never has to ask Windows again. Asks for permission once."""
    if os.name != "nt":
        return "Solo en Windows."
    app = Path(__file__).resolve().parent
    pyw = app.parent / "python" / "pythonw.exe"
    if not pyw.exists():
        pyw = Path(sys.executable).with_name("pythonw.exe")
    guardian = app / "zar_guardian.pyw"
    ps = (
        f"$a = New-ScheduledTaskAction -Execute '{pyw}' -Argument '\"{guardian}\"' -WorkingDirectory '{app}'; "
        "$t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
        "$p = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest; "
        "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0; "
        "Register-ScheduledTask -TaskName 'ZAR' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null; "
        "'OK'"
    )
    out = _pc_command(ps, admin=True, timeout=90)
    if "OK" not in out:
        return "No se ha activado: hay que pulsar «Sí» en la ventana de Windows que pide permiso."
    _pc_command("Remove-ItemProperty -Path 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run' -Name 'ZAR' -ErrorAction SilentlyContinue")
    d = _desk_cfg()
    d["admin"] = True
    p = app / "config" / "desktop.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
    # restart ZAR through the task, now with full rights
    def _relaunch():
        time.sleep(4)                                   # let ZAR say it first
        _pc_command(f"Stop-Process -Id {os.getppid()} -Force -ErrorAction SilentlyContinue")   # old guardian
        _pc_command("schtasks /Run /TN ZAR")
        os._exit(0)
    threading.Thread(target=_relaunch, daemon=True).start()
    return "Permisos completos activados: ZAR se reinicia ahora con permisos de administrador y arrancará así siempre."


def _pc_command(cmd: str, admin: bool = False, timeout: int = 120) -> str:
    """ZAR's full access to the PC: runs PowerShell hidden and returns the output (for pc_command)."""
    import subprocess
    cmd = (cmd or "").strip()
    if not cmd:
        return "No command."
    shell = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command"] if os.name == "nt" else ["bash", "-lc"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if admin and os.name == "nt" and not _is_admin():
            import tempfile
            tmp = Path(tempfile.gettempdir())
            script, out = tmp / f"zar_admin_{os.getpid()}.ps1", tmp / f"zar_admin_{os.getpid()}.txt"
            script.write_text(f"& {{\n{cmd}\n}} *>&1 | Out-File -Encoding utf8 '{out}'\n", encoding="utf-8-sig")
            ps = (f"Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList "
                  f"'-NoProfile','-ExecutionPolicy','Bypass','-File','\"{script}\"'")
            subprocess.run(shell + [ps], capture_output=True, timeout=timeout, creationflags=flags)
            text = out.read_text(encoding="utf-8-sig", errors="replace") if out.exists() else "(the student didn't allow it or there was no output)"
            out.unlink(missing_ok=True); script.unlink(missing_ok=True)
        else:
            r = subprocess.run(shell + [cmd], capture_output=True, timeout=timeout, creationflags=flags,
                               encoding="utf-8", errors="replace")
            text = (r.stdout or "") + (("\nERROR: " + r.stderr) if r.stderr and r.stderr.strip() else "")
            if r.returncode and not text.strip():
                text = f"exit code {r.returncode}"
    except subprocess.TimeoutExpired:
        return f"The command took longer than {timeout} s and was stopped."
    except Exception as e:
        return f"Could not run it: {e}"
    text = text.strip() or "Done (no output)."
    print(f"[ZAR] PC: {cmd[:120]} -> {len(text)} chars")
    return text[:4000] + ("\n…(cut)" if len(text) > 4000 else "")


def _lazy(module: str, attr: str):
    """Importa el módulo la primera vez que se usa, no al arrancar."""
    holder = {}
    def call(*args, **kwargs):
        if "fn" not in holder:
            holder["fn"] = getattr(importlib.import_module(module), attr)
        return holder["fn"](*args, **kwargs)
    return call


# Módulos pesados o lentos de importar: se cargan la primera vez que se usan
file_processor     = _lazy("actions.file_processor", "file_processor")
browser_control    = _lazy("actions.browser_control", "browser_control")   # Playwright loads only when used
flight_finder      = _lazy("actions.flight_finder", "flight_finder")
screen_process     = _lazy("actions.screen_processor", "screen_process")
youtube_video      = _lazy("actions.youtube_video", "youtube_video")
code_helper        = _lazy("actions.code_helper", "code_helper")
dev_agent          = _lazy("actions.dev_agent", "dev_agent")
game_updater       = _lazy("actions.game_updater", "game_updater")
email_controller   = _lazy("actions.email_controller", "email_controller")
whatsapp_scheduler = _lazy("actions.whatsapp_scheduler", "whatsapp_scheduler")
spotify_controller = _lazy("actions.spotify_controller", "spotify_controller")
music_player       = _lazy("actions.youtube_music", "music_player")
create_document    = _lazy("actions.documents", "create_document_tool")
summarize_document = _lazy("actions.documents", "summarize_document_tool")
meeting_tool       = _lazy("actions.meeting", "meeting_tool")
dictation          = _lazy("actions.voice_dictation", "dictation_tool")
briefing_tool      = _lazy("actions.watchdog", "briefing_tool")
price_alert_tool   = _lazy("actions.watchdog", "price_alert_tool")
security_tool      = _lazy("actions.security", "security_tool")
research_tool      = _lazy("actions.research", "research_tool")
data_tool          = _lazy("actions.research", "data_tool")
image_tool         = _lazy("actions.image_studio", "image_tool")
it_tool            = _lazy("actions.it_helper", "it_tool")
projects_tool      = _lazy("actions.projects", "projects_tool")
security_audit_tool= _lazy("actions.security_audit", "security_audit_tool")
cyber_watch_tool   = _lazy("actions.cyber_watch", "cyber_watch_tool")
cyber_tool         = _lazy("actions.cyber_tools", "cyber_tool")
forensics_tool     = _lazy("actions.forensics", "forensics_tool")
malware_scan_tool  = _lazy("actions.malware_scan", "malware_scan_tool")
net_monitor_tool   = _lazy("actions.net_monitor", "net_monitor_tool")
mitre_tool         = _lazy("actions.mitre", "mitre_tool")
security_report_tool = _lazy("actions.security_report", "security_report_tool")
vault_tool         = _lazy("actions.vault", "vault_tool")
audit_log_tool     = _lazy("actions.audit_log", "audit_log_tool")
gmail_tool         = _lazy("actions.gmail_box", "gmail_tool")
shopify_tool       = lambda *a, **k: "Not available in ZAR."
vision_tool        = _lazy("actions.live_vision", "vision_tool")
autopilot_tool     = _lazy("actions.autopilot", "autopilot_tool")
agenda_tool        = _lazy("actions.agenda", "agenda_tool")
presentation_tool  = _lazy("actions.presentations", "presentation_tool")
gesture_controller = _lazy("actions.gesture_controller", "gesture_controller")
emotion_detector   = _lazy("actions.emotion_detector", "emotion_detector")

from actions.open_app          import open_app
from actions.weather_report    import weather_action
from actions.send_message      import send_message
from actions.reminder          import reminder
from actions.computer_settings import computer_settings
from actions.desktop           import desktop_control
from actions.file_controller   import file_controller
from actions.web_search        import web_search as web_search_action
from actions.computer_control  import computer_control
from agents.agent_manager import detect_agent, get_agent
import agents.investigador as agent_investigador
import agents.programador as agent_programador
import agents.organizador as agent_organizador
import agents.entretenimiento as agent_entretenimiento
import agents.seguridad as agent_seguridad
from server import run_in_background, emit_log
from actions.conversation_history import save_message, get_today_history, get_history_summary
from actions.alberto_agents import TOOL_DECLARATIONS as AGENT_TOOLS, handle_tool_async as agents_handle_tool
# ZAR: tools of the original ZAR that make no sense for students
DISABLED_TOOLS = {"trading_bot", "shopify", "game_updater", "replica_hq",
                  "security", "cyber_shield", "security_audit"}      # ZAR: no security / network monitoring
TRADING_TOOL = {"name": "trading_bot", "description": "disabled", "parameters": {"type": "OBJECT", "properties": {}}}
trading_action = lambda *a, **k: "Not available in ZAR."
try:
    from actions.libreoffice import TOOL_DECLARATION as OFFICE_TOOL, office_tool
    _OFFICE_TOOLS = [OFFICE_TOOL]
except Exception as _e:
    print(f"[ZAR] LibreOffice tools disabled: {_e}")
    office_tool, _OFFICE_TOOLS = None, []
try:
    from actions import world_monitor
    _OFFICE_TOOLS.append(world_monitor.TOOL_DECLARATION)
except Exception as _e:
    print(f"[ZAR] World Monitor disabled: {_e}")
    world_monitor = None
try:
    from actions import boards as boards_mod
    _OFFICE_TOOLS.append(boards_mod.TOOL_DECLARATION)
except Exception as _e:
    print(f"[ZAR] Boards disabled: {_e}")
    boards_mod = None
try:
    from actions import study as study_mod
    _OFFICE_TOOLS.append(study_mod.STUDY_DECLARATION)
    try:
        study_mod.notebook_dirs()          # creates Documentos\ZAR\Cuadernos with a how-to the first time
    except Exception:
        pass
except Exception as _e:
    print(f"[ZAR] Study tools disabled: {_e}")
    study_mod = None
try:
    from actions import reader as reader_mod      # reads story chapters word for word with a reading voice
    try:
        import edge_tts as _et, miniaudio as _ma  # noqa: F401
    except Exception:                             # the update didn't install them: do it in the background
        import subprocess as _sp, threading as _th
        _th.Thread(target=lambda: _sp.run([sys.executable, "-m", "pip", "install", "-q", "edge-tts", "miniaudio"],
                                          capture_output=True, timeout=600,
                                          creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0)), daemon=True).start()
except Exception as _e:
    print(f"[ZAR] Voz de lectura no disponible: {_e}")
    reader_mod = None


def get_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR        = get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"
PROMPT_PATH     = BASE_DIR / "core" / "prompt.txt"
LIVE_MODEL          = "models/gemini-3.8-live"      # Google retired the 2.5 preview voice models (Nov 2026)
# if Google's service is overloaded (error 1011 «service unavailable») several times in a row, use these for a while
LIVE_FALLBACKS      = ["models/gemini-2.5-flash-native-audio-preview-12-2025", "models/gemini-3.1-flash-live-preview"]
CHANNELS            = 1
SEND_SAMPLE_RATE    = 16000
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE          = 1024

def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


def _load_system_prompt() -> str:
    try:
        return PROMPT_PATH.read_text(encoding="utf-8")
    except Exception:
        return (
            "You are ZAR, an AI assistant. "
            "Be concise, direct, and always use the provided tools to complete tasks. "
            "Never simulate or guess results — always call the appropriate tool."
        )

_CTRL_RE = re.compile(r"<ctrl\d+>", re.IGNORECASE)

def _clean_transcript(text: str) -> str:
    # Keep the spaces: Gemini sends the transcript in pieces ("Bue", "nos días") and the spaces
    # inside each piece say where words start. Stripping them and joining with " " broke words.
    text = _CTRL_RE.sub("", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f]", "", text)


def _join_transcript(parts) -> str:
    t = "".join(parts)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"\s+([,.;:!?»)\]…])", r"\1", t)
    t = re.sub(r"([¿¡«(\[])\s+", r"\1", t)
    t = re.sub(r"([,.;:!?])(?=[^\s\d,.;:!?»)\]…\"'])", r"\1 ", t)
    return t.strip()

TOOL_DECLARATIONS = [
    {
        "name": "open_app",
        "description": (
            "Opens any application on the computer. "
            "Use this whenever the user asks to open, launch, or start any app, "
            "website, or program. Always call this tool — never just say you opened it."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "app_name": {
                    "type": "STRING",
                    "description": "Exact name of the application (e.g. 'WhatsApp', 'Chrome', 'Spotify')"
                }
            },
            "required": ["app_name"]
        }
    },
    {
        "name": "web_search",
        "description": "Searches the web for any information.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query":  {"type": "STRING", "description": "Search query"},
                "mode":   {"type": "STRING", "description": "search (default) or compare"},
                "items":  {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Items to compare"},
                "aspect": {"type": "STRING", "description": "price | specs | reviews"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "weather_report",
        "description": "Gives the weather report to user",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "city": {"type": "STRING", "description": "City name"}
            },
            "required": ["city"]
        }
    },
    {
        "name": "send_message",
        "description": "Sends a text message via WhatsApp, Telegram, or other messaging platform.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "receiver":     {"type": "STRING", "description": "Recipient contact name"},
                "message_text": {"type": "STRING", "description": "The message to send"},
                "platform":     {"type": "STRING", "description": "Platform: WhatsApp, Telegram, etc."}
            },
            "required": ["receiver", "message_text", "platform"]
        }
    },
    {
        "name": "reminder",
        "description": "Sets a timed reminder using Task Scheduler.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "date":    {"type": "STRING", "description": "Date in YYYY-MM-DD format"},
                "time":    {"type": "STRING", "description": "Time in HH:MM format (24h)"},
                "message": {"type": "STRING", "description": "Reminder message text"}
            },
            "required": ["date", "time", "message"]
        }
    },
    {
        "name": "youtube_video",
        "description": (
            "Controls YouTube. Use for: playing videos, summarizing a video's content, "
            "getting video info, or showing trending videos."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "play | summarize | get_info | trending (default: play)"},
                "query":  {"type": "STRING", "description": "Search query for play action"},
                "save":   {"type": "BOOLEAN", "description": "Save summary to Notepad (summarize only)"},
                "region": {"type": "STRING", "description": "Country code for trending e.g. TR, US"},
                "url":    {"type": "STRING", "description": "Video URL for get_info action"},
            },
            "required": []
        }
    },
    {
        "name": "screen_process",
        "description": (
            "Captures and analyzes the screen or webcam image. "
            "MUST be called when user asks what is on screen, what you see, "
            "analyze my screen, look at camera, etc. "
            "You have NO visual ability without this tool. "
            "After calling this tool, stay SILENT — the vision module speaks directly."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "angle": {"type": "STRING", "description": "'screen' to capture display, 'camera' for webcam. Default: 'screen'"},
                "text":  {"type": "STRING", "description": "The question or instruction about the captured image"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "computer_settings",
        "description": (
            "Controls the computer: volume, brightness, window management, keyboard shortcuts, "
            "typing text on screen, closing apps, fullscreen, dark mode, WiFi, restart, shutdown, "
            "scrolling, tab management, zoom, screenshots, lock screen, refresh/reload page. "
            "Use for ANY single computer control command. NEVER route to agent_task."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "The action to perform"},
                "description": {"type": "STRING", "description": "Natural language description of what to do"},
                "value":       {"type": "STRING", "description": "Optional value: volume level, text to type, etc."}
            },
            "required": []
        }
    },
    {
        "name": "browser_control",
        "description": (
            "Controls any web browser. Use for: opening websites, searching the web, "
            "clicking elements, filling forms, scrolling, screenshots, navigation, any web-based task. "
            "Always pass the 'browser' parameter when the user specifies a browser (e.g. 'open in Edge', "
            "'use Firefox', 'open Chrome'). If the user does NOT name a browser, DEFAULT TO EDGE: pass browser='edge'. Multiple browsers can run simultaneously."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "go_to | search | click | type | scroll | fill_form | smart_click | smart_type | get_text | get_url | press | new_tab | close_tab | screenshot | back | forward | reload | switch | list_browsers | close | close_all"},
                "browser":     {"type": "STRING", "description": "Target browser: chrome | edge | firefox | opera | operagx | brave | vivaldi | safari. Default is edge; omit only to keep using the already-open browser."},
                "url":         {"type": "STRING", "description": "URL for go_to / new_tab action"},
                "query":       {"type": "STRING", "description": "Search query for search action"},
                "engine":      {"type": "STRING", "description": "Search engine: google | bing | duckduckgo | yandex (default: google)"},
                "selector":    {"type": "STRING", "description": "CSS selector for click/type"},
                "text":        {"type": "STRING", "description": "Text to click or type"},
                "description": {"type": "STRING", "description": "Element description for smart_click/smart_type"},
                "direction":   {"type": "STRING", "description": "up | down for scroll"},
                "amount":      {"type": "INTEGER", "description": "Scroll amount in pixels (default: 500)"},
                "key":         {"type": "STRING", "description": "Key name for press action (e.g. Enter, Escape, F5)"},
                "path":        {"type": "STRING", "description": "Save path for screenshot"},
                "incognito":   {"type": "BOOLEAN", "description": "Open in private/incognito mode"},
                "clear_first": {"type": "BOOLEAN", "description": "Clear field before typing (default: true)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "full_permissions",
        "description": "Gives ZAR full administrator permissions on this PC permanently (asks Windows once). Use when the user asks for full permissions / admin mode / permisos completos.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "pc_command",
        "description": (
            "Full access to the student's Windows PC: runs a PowerShell command and returns its output. Use it for anything "
            "the other tools can't do: install or uninstall programs (winget), change settings, find or manage files anywhere "
            "on any drive, check the system, network info, processes, startup apps, printers, Bluetooth, etc. "
            "Before anything destructive or hard to undo (deleting files/folders, uninstalling, registry edits, formatting, "
            "killing system processes, shutting down) say exactly what you'll do and wait for a clear yes."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "command": {"type": "STRING", "description": "PowerShell command(s) to run"},
                "admin":   {"type": "BOOLEAN", "description": "true to run as administrator (if ZAR already has full permissions it runs directly, without asking)"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "set_banter",
        "description": ("Switches ZAR's teasing on or off (remembered after restarts). on=false when the user says 'deja de "
                        "meterte conmigo', 'no me insultes', 'habla bien', 'para de vacilar'; on=true for 'vuelve a vacilarme', "
                        "'modo vacilón'."),
        "parameters": {"type": "OBJECT", "properties": {"on": {"type": "BOOLEAN", "description": "true = banter, false = talk nicely"}},
                       "required": ["on"]},
    },
    {
        "name": "update_zar",
        "description": ("Updates ZAR itself from GitHub. Use for 'actualízate', 'busca actualizaciones', 'qué versión "
                        "tienes', 'update yourself'. action=update (install the newest version and restart) | check."),
        "parameters": {"type": "OBJECT", "properties": {"action": {"type": "STRING", "description": "update | check"}}, "required": []},
    },
    {
        "name": "file_controller",
        "description": "Manages files and folders: list, create, delete, move, copy, rename, read, write, find, disk usage.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "list | create_file | create_folder | delete | move | copy | rename | read | write | find | largest | disk_usage | organize_desktop | info"},
                "path":        {"type": "STRING", "description": "File/folder path or shortcut: desktop, downloads, documents, home"},
                "destination": {"type": "STRING", "description": "Destination path for move/copy"},
                "new_name":    {"type": "STRING", "description": "New name for rename"},
                "content":     {"type": "STRING", "description": "Content for create_file/write"},
                "name":        {"type": "STRING", "description": "File name to search for"},
                "extension":   {"type": "STRING", "description": "File extension to search (e.g. .pdf)"},
                "count":       {"type": "INTEGER", "description": "Number of results for largest"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "desktop_control",
        "description": "Controls the desktop: wallpaper, organize, clean, list, stats.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "wallpaper | wallpaper_url | organize | clean | list | stats | task"},
                "path":   {"type": "STRING", "description": "Image path for wallpaper"},
                "url":    {"type": "STRING", "description": "Image URL for wallpaper_url"},
                "mode":   {"type": "STRING", "description": "by_type or by_date for organize"},
                "task":   {"type": "STRING", "description": "Natural language desktop task"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "code_helper",
        "description": "Writes, edits, explains, runs, or builds code files.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "write | edit | explain | run | build | auto (default: auto)"},
                "description": {"type": "STRING", "description": "What the code should do or what change to make"},
                "language":    {"type": "STRING", "description": "Programming language (default: python)"},
                "output_path": {"type": "STRING", "description": "Where to save the file"},
                "file_path":   {"type": "STRING", "description": "Path to existing file for edit/explain/run/build"},
                "code":        {"type": "STRING", "description": "Raw code string for explain"},
                "args":        {"type": "STRING", "description": "CLI arguments for run/build"},
                "timeout":     {"type": "INTEGER", "description": "Execution timeout in seconds (default: 30)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "dev_agent",
        "description": "Builds complete multi-file projects from scratch: plans, writes files, installs deps, opens VSCode, runs and fixes errors.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "description":  {"type": "STRING", "description": "What the project should do"},
                "language":     {"type": "STRING", "description": "Programming language (default: python)"},
                "project_name": {"type": "STRING", "description": "Optional project folder name"},
                "timeout":      {"type": "INTEGER", "description": "Run timeout in seconds (default: 30)"},
            },
            "required": ["description"]
        }
    },
    {
        "name": "agent_task",
        "description": (
            "Executes complex multi-step tasks requiring multiple different tools. "
            "Examples: 'research X and save to file', 'find and organize files'. "
            "DO NOT use for single commands. NEVER use for Steam/Epic — use game_updater."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "goal":     {"type": "STRING", "description": "Complete description of what to accomplish"},
                "priority": {"type": "STRING", "description": "low | normal | high (default: normal)"}
            },
            "required": ["goal"]
        }
    },
    {
        "name": "computer_control",
        "description": "Direct computer control: type, click, hotkeys, scroll, move mouse, screenshots, find elements on screen.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "type | smart_type | click | double_click | right_click | hotkey | press | scroll | move | copy | paste | screenshot | wait | clear_field | focus_window | screen_find | screen_click | random_data | user_data"},
                "text":        {"type": "STRING", "description": "Text to type or paste"},
                "x":           {"type": "INTEGER", "description": "X coordinate"},
                "y":           {"type": "INTEGER", "description": "Y coordinate"},
                "keys":        {"type": "STRING", "description": "Key combination e.g. 'ctrl+c'"},
                "key":         {"type": "STRING", "description": "Single key e.g. 'enter'"},
                "direction":   {"type": "STRING", "description": "up | down | left | right"},
                "amount":      {"type": "INTEGER", "description": "Scroll amount (default: 3)"},
                "seconds":     {"type": "NUMBER",  "description": "Seconds to wait"},
                "title":       {"type": "STRING",  "description": "Window title for focus_window"},
                "description": {"type": "STRING",  "description": "Element description for screen_find/screen_click"},
                "type":        {"type": "STRING",  "description": "Data type for random_data"},
                "field":       {"type": "STRING",  "description": "Field for user_data: name|email|city"},
                "clear_first": {"type": "BOOLEAN", "description": "Clear field before typing (default: true)"},
                "path":        {"type": "STRING",  "description": "Save path for screenshot"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "game_updater",
        "description": (
            "THE ONLY tool for ANY Steam or Epic Games request. "
            "Use for: installing, downloading, updating games, listing installed games, "
            "checking download status, scheduling updates. "
            "ALWAYS call directly for any Steam/Epic/game request. "
            "NEVER use agent_task, browser_control, or web_search for Steam/Epic."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":    {"type": "STRING",  "description": "update | install | list | download_status | schedule | cancel_schedule | schedule_status (default: update)"},
                "platform":  {"type": "STRING",  "description": "steam | epic | both (default: both)"},
                "game_name": {"type": "STRING",  "description": "Game name (partial match supported)"},
                "app_id":    {"type": "STRING",  "description": "Steam AppID for install (optional)"},
                "hour":      {"type": "INTEGER", "description": "Hour for scheduled update 0-23 (default: 3)"},
                "minute":    {"type": "INTEGER", "description": "Minute for scheduled update 0-59 (default: 0)"},
                "shutdown_when_done": {"type": "BOOLEAN", "description": "Shut down PC when download finishes"},
            },
            "required": []
        }
    },
    {
        "name": "flight_finder",
        "description": "Searches Google Flights and speaks the best options.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origin":      {"type": "STRING",  "description": "Departure city or airport code"},
                "destination": {"type": "STRING",  "description": "Arrival city or airport code"},
                "date":        {"type": "STRING",  "description": "Departure date (any format)"},
                "return_date": {"type": "STRING",  "description": "Return date for round trips"},
                "passengers":  {"type": "INTEGER", "description": "Number of passengers (default: 1)"},
                "cabin":       {"type": "STRING",  "description": "economy | premium | business | first"},
                "save":        {"type": "BOOLEAN", "description": "Save results to Notepad"},
            },
            "required": ["origin", "destination", "date"]
        }
    },
    {
        "name": "shutdown_jarvis",
        "description": (
            "Puts the assistant to rest or closes it. mode=standby (DEFAULT): stop listening until the user says "
            "'ZAR' again — use it when the user says goodbye, 'descansa', 'apágate', 'eso es todo', "
            "'déjame tranquilo', 'silencio'. mode=quit: close the program completely — ONLY when the user "
            "explicitly asks to CLOSE THE PROGRAM ('cierra ZAR del todo', 'sal del programa') AND then "
            "confirms when you ask. Never use quit for a simple goodbye, thanks or 'buenas noches'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mode":    {"type": "STRING", "description": "standby (default) | quit"},
                "confirm": {"type": "BOOLEAN", "description": "For quit: true only after the user confirmed"},
            },
        }
    },
    {
        "name": "file_processor",
        "description": (
            "Processes any file that the user has uploaded or dropped onto the interface. "
            "Use this when the user refers to an uploaded file and wants an action on it. "
            "Supports: images (describe/ocr/resize/compress/convert), "
            "PDFs (summarize/extract_text/to_word), "
            "Word docs & text files (summarize/fix/reformat/translate), "
            "CSV/Excel (analyze/stats/filter/sort/convert), "
            "JSON/XML (validate/format/analyze), "
            "code files (explain/review/fix/optimize/run/document/test), "
            "audio (transcribe/trim/convert/info), "
            "video (trim/extract_audio/extract_frame/compress/transcribe/info), "
            "archives (list/extract), "
            "presentations (summarize/extract_text). "
            "ALWAYS call this tool when a file has been uploaded and the user gives a command about it. "
            "If the user's command is ambiguous, pick the most logical action for that file type."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "file_path":   {"type": "STRING", "description": "Full path to the uploaded file. Leave empty to use the currently uploaded file."},
                "action":      {"type": "STRING", "description": "image: describe|ocr|resize|compress|convert|info / pdf: summarize|extract_text|to_word|info / docx/txt: summarize|fix|reformat|translate_hint|word_count|to_bullet / csv/excel: analyze|stats|filter|sort|convert|info / json: validate|format|analyze|to_csv / code: explain|review|fix|optimize|run|document|test / audio: transcribe|trim|convert|info / video: trim|extract_audio|extract_frame|compress|transcribe|info|convert / archive: list|extract / pptx: summarize|extract_text|analyze"},
                "instruction": {"type": "STRING", "description": "Free-form instruction if action doesn't cover it."},
                "format":      {"type": "STRING", "description": "Target format for conversion."},
                "width":       {"type": "INTEGER", "description": "Target width for image resize"},
                "height":      {"type": "INTEGER", "description": "Target height for image resize"},
                "scale":       {"type": "NUMBER",  "description": "Scale factor for image resize"},
                "quality":     {"type": "INTEGER", "description": "Quality 1-100 for image/video compress"},
                "start":       {"type": "STRING",  "description": "Start time for trim"},
                "end":         {"type": "STRING",  "description": "End time for trim"},
                "timestamp":   {"type": "STRING",  "description": "Timestamp for video frame extraction"},
                "column":      {"type": "STRING",  "description": "Column name for CSV filter/sort"},
                "value":       {"type": "STRING",  "description": "Filter value for CSV filter"},
                "condition":   {"type": "STRING",  "description": "Filter condition: equals|contains|gt|lt"},
                "ascending":   {"type": "BOOLEAN", "description": "Sort order for CSV sort (default: true)"},
                "save":        {"type": "BOOLEAN", "description": "Save result to file (default: true)"},
                "destination": {"type": "STRING",  "description": "Output folder for archive extract"},
            },
            "required": []
        }
    },
    {
        "name": "emotion_detector",
        "description": (
            "Activates or deactivates real-time voice emotion detection. "
            "Detects if the user is happy, sad, angry, calm or neutral and responds accordingly."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "start | stop | status"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "gesture_controller",
        "description": (
            "Iron Man style hand gesture control via webcam, with two modes. "
            "MEDIA mode: open palm=play/pause, thumb up/down=volume, victory=next track, "
            "index up=previous track, fist=mute, palm swipe=next/previous track. "
            "MOUSE mode: index finger moves the cursor, pinch=click, two pinches=double click, "
            "long pinch=drag, two fingers up/down=scroll, thumb up=switch window, swipe=back/forward. "
            "Holding the 'I love you' sign (🤟) for 1 second switches modes. "
            "Use action=start to turn it on (optionally with mode), stop to turn it off, "
            "mode to switch mode, preview to show/hide the camera window with the hand overlay, "
            "status or guide to explain the gestures."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "start | stop | mode | preview | status | guide"},
                "mode":    {"type": "STRING", "description": "media | mouse"},
                "preview": {"type": "BOOLEAN", "description": "Show (true) or hide (false) the camera window"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "music_player",
        "description": (
            "Plays music from YouTube in the background (no browser window). Use for ANY music request: "
            "play a song, artist, genre or playlist URL, pause, resume, next/previous track, volume, "
            "what's playing, add a song to the queue, shuffle, repeat. Playing a song automatically "
            "queues similar songs (radio). Never use Spotify or the browser for music."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":    {"type": "STRING",  "description": "play | pause | resume | toggle | next | previous | stop | volume | current | add | shuffle | repeat"},
                "query":     {"type": "STRING",  "description": "Song, artist, genre or YouTube URL (for play / add)"},
                "volume":    {"type": "INTEGER", "description": "Music volume 0-100 (for volume)"},
                "direction": {"type": "STRING",  "description": "up | down (for volume without a number)"},
                "radio":     {"type": "BOOLEAN", "description": "Queue similar songs after this one (default true)"},
                "state":     {"type": "BOOLEAN", "description": "true/false for repeat"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "whatsapp_scheduler",
        "description": (
            "Schedules and sends WhatsApp messages at a specific time. "
            "Phone number must include country code e.g. +34612345678"
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "phone":   {"type": "STRING",  "description": "Phone number with country code"},
                "message": {"type": "STRING",  "description": "Message to send"},
                "hour":    {"type": "INTEGER", "description": "Hour to send (24h format)"},
                "minute":  {"type": "INTEGER", "description": "Minute to send"},
            },
            "required": ["phone", "message"]
        }
    },
    {
        "name": "email_controller",
        "description": (
            "Sends and reads emails. Supports Gmail, Outlook, Hotmail, Yahoo automatically."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "send | read"},
                "to":      {"type": "STRING", "description": "Recipient email address (for send)"},
                "subject": {"type": "STRING", "description": "Email subject (for send)"},
                "body":    {"type": "STRING", "description": "Email body text (for send)"},
                "count":   {"type": "INTEGER", "description": "Number of emails to read (default: 5)"},
                "folder":  {"type": "STRING", "description": "Folder to read: INBOX, SENT, etc."},
            },
            "required": ["action"]
        }
    },
    {
        "name": "specialist_agent",
        "description": (
            "Routes tasks to specialized agents: "
            "ATLAS (research/investigation), NEXUS (programming/code), "
            "ARIA (organization/reminders/tasks), PULSE (entertainment/music/youtube)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "agent": {"type": "STRING", "description": "investigador | programador | organizador | entretenimiento"},
                "query": {"type": "STRING", "description": "The task or question for the specialist agent"},
            },
            "required": ["agent", "query"]
        }
    },
    {
        "name": "create_document",
        "description": (
            "Writes a complete document (report, letter, essay, plan, contract draft, notes, CV, etc.) "
            "and saves it as Word (.docx) or PDF in Documents\\ZAR, then opens it. "
            "Use whenever the user asks you to write, draft, create or make a document, letter or report."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "request": {"type": "STRING", "description": "Full description of what the document must contain, with every detail the user gave (in Spanish)"},
                "format":  {"type": "STRING", "description": "docx (default) | pdf"},
                "kind":    {"type": "STRING", "description": "Optional type: carta, informe, ensayo, plan, contrato, apuntes, CV..."},
                "length":  {"type": "STRING", "description": "corto | medio (default) | largo"},
                "title":   {"type": "STRING", "description": "Optional exact title"},
            },
            "required": ["request"]
        }
    },
    {
        "name": "summarize_document",
        "description": (
            "Summarizes a document file on this computer (PDF, Word, TXT, Markdown, PowerPoint). "
            "The file can be given as a full path, by words of its name (searched in Downloads, Desktop "
            "and Documents), or as 'el último' for the most recent one. Optionally saves the summary "
            "as a PDF/Word document. Speak the result in 2-4 sentences."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "file":   {"type": "STRING",  "description": "Path, words of the file name, or 'último' for the latest document"},
                "detail": {"type": "STRING",  "description": "breve | medio (default) | detallado"},
                "focus":  {"type": "STRING",  "description": "Optional aspect to focus on"},
                "save":   {"type": "BOOLEAN", "description": "Also save the summary as a document and open it"},
                "format": {"type": "STRING",  "description": "pdf (default) | docx, when save is true"},
            },
            "required": []
        }
    },
    {
        "name": "analyze_document",
        "description": (
            "Reads a file on this PC (PDF, Word, PowerPoint, Excel, text, or a PHOTO of notes/board/exercise) and does what "
            "the user asks with it: explain it, answer a question about it, solve its exercises, translate, make it simpler... "
            "Use it for 'analiza/explícame/lee este documento', 'qué dice el PDF de…', 'resuélveme los ejercicios de…', "
            "'mira esta foto de mis apuntes'. ALWAYS use this instead of saying you can't read files. "
            "file = path, words of the name, or 'último' (newest file: Mis archivos, Downloads, Desktop, Documents, OneDrive)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "file": {"type": "STRING", "description": "Path, words of the file name, or 'último'"},
                "task": {"type": "STRING", "description": "What the user wants, in their words (e.g. 'explícamelo fácil', 'qué es el punto 3')"},
                "lang": {"type": "STRING", "description": "Language of the answer: español (default) or English"},
            },
            "required": []
        }
    },
    {
        "name": "dictation",
        "description": (
            "Voice dictation. action=start begins dictation: from then on everything the user says is transcribed "
            "(not sent to you) until they say 'fin del dictado'. target=type writes it where the cursor is (Word, Google "
            "Docs, an email, WhatsApp...): use it when they say 'escribe lo que digo', 'dicta en Word', 'dictado aquí' or "
            "they are clearly writing in an app. target=pdf (default otherwise) makes a PDF document. "
            "Use when the user asks to dictate, take dictation, or write down what they say. "
            "action=stop ends it, action=status reports progress."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "start | stop | status"},
                "title":  {"type": "STRING", "description": "Optional document title"},
                "target": {"type": "STRING", "description": "pdf | type (write where the cursor is)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "use_document",
        "description": (
            "Loads a file from this computer as the CURRENT document so you can work on it "
            "(answer questions, fix, translate, summarize, analyze...). Find it by full path, by words of its "
            "name (searched in Downloads, Desktop and Documents) or 'último' for the most recent. "
            "Use when the user says 'coge / abre / trabaja con / usa el documento X'. "
            "After loading, use file_processor (it automatically uses the current document) or summarize_document."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "file": {"type": "STRING", "description": "Path, words of the file name, or 'último'"},
            },
            "required": ["file"]
        }
    },
    {
        "name": "protocol",
        "description": (
            "Protocols = the user's routines, like JARVIS's 'House Party Protocol'. action=run executes one "
            "(e.g. 'protocolo estudio', 'buenas noches', 'modo gaming', 'protocolo trading'). action=create makes "
            "a new one from a description; list, delete, cancel_shutdown (cancels a scheduled shutdown)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "run | create | list | delete | cancel_shutdown"},
                "name":        {"type": "STRING", "description": "Protocol name"},
                "description": {"type": "STRING", "description": "For create: what the routine must do, step by step, in the user's words"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "briefing",
        "description": "Daily briefing: date, time, weather, PC status, price alerts and trading bot. Use for 'dame el parte', '¿cómo está todo?', 'buenos días'.",
        "parameters": {"type": "OBJECT", "properties": {}}
    },
    {
        "name": "price_alert",
        "description": (
            "Crypto price alerts and prices (Binance). add: alert when a coin goes above/below a price or moves a "
            "percentage; list; remove; price: current price."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":    {"type": "STRING", "description": "add | list | remove | price"},
                "symbol":    {"type": "STRING", "description": "Coin: BTC, ETH, SOL... or pair like BTCUSDT"},
                "condition": {"type": "STRING", "description": "above | below | move"},
                "value":     {"type": "NUMBER", "description": "Price for above/below"},
                "percent":   {"type": "NUMBER", "description": "Percentage for move"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "security",
        "description": (
            "PC security. presence_on/off: lock the PC when the webcam sees the user has left. guard_on/off: "
            "surveillance mode (if someone touches the PC, take photos, send them to Telegram, lock and PHONE the user "
            "with all the details). test_call: call the user now to test the alert call. "
            "lock: lock now. network: scan the wifi for new devices. trust_network: mark current devices as known. status."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "presence_on | presence_off | guard_on | guard_off | test_call | lock | network | trust_network | status"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "research",
        "description": "Researches a topic on the internet and writes a report with sources (PDF or Word), then opens it. Use for 'investiga…', 'hazme un informe sobre…'.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic":  {"type": "STRING", "description": "What to research, with every detail the user gave"},
                "depth":  {"type": "STRING", "description": "breve | medio (default) | profundo"},
                "focus":  {"type": "STRING", "description": "Optional angle"},
                "format": {"type": "STRING", "description": "pdf (default) | docx"},
            },
            "required": ["topic"]
        }
    },
    {
        "name": "image",
        "description": (
            "Creates or edits images with AI and saves them in Pictures\\ZAR. action=create: new image from prompt. "
            "action=edit: change an existing image (source = 'ultima' for the last one created, a file name, "
            "'pantalla' for a screenshot, 'webcam' for a photo of the user). action=send: send the last image to "
            "Telegram. action=open: open the last image. Write the prompt in detail (subject, style, lighting, "
            "composition), in the user's words enriched. Use for 'hazme una imagen', 'dibuja', 'crea un logo', "
            "'edita la foto', 'cámbiale el fondo'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":       {"type": "STRING", "description": "create (default) | edit | send | open"},
                "prompt":       {"type": "STRING", "description": "Detailed description of the image or of the change"},
                "source":       {"type": "STRING", "description": "For edit: ultima | file name | pantalla | webcam"},
                "aspect_ratio": {"type": "STRING", "description": "1:1 | 16:9 | 9:16 | 4:3 | 3:4 | 4:5 | 21:9 (or words: horizontal, vertical, fondo de pantalla)"},
                "telegram":     {"type": "BOOLEAN", "description": "Also send it to the user's Telegram"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "it_support",
        "description": (
            "IT technician for the user's OWN computer (read-only diagnostics). "
            "action=status: quick health check. errors: read Windows event-log errors of the last hours and explain "
            "them. explain: explain an error/message the user read (text=...). report: full diagnostic PDF (hardware, "
            "services, startup, updates, recent errors) and open it. processes: what uses CPU/RAM. network: internet "
            "check. disk: disk SMART health. Use for 'por qué va lento', 'revisa los errores', 'diagnóstico', "
            "'qué significa este error'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "status | errors | explain | report | processes | network | disk"},
                "text":   {"type": "STRING", "description": "For explain: the error or message to explain"},
                "hours":  {"type": "INTEGER", "description": "For errors: how many hours back (default 24)"},
                "format": {"type": "STRING", "description": "For report: pdf (default) | docx"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "presentation",
        "description": (
            "Creates a PowerPoint presentation (.pptx, editable, opens in PowerPoint and imports into Canva) from a "
            "topic, with AI-written slides and speaker notes. args: topic, slides? (default 8), audience?, telegram?. "
            "Use for 'hazme una presentación sobre X', 'una presentación de 10 diapositivas de Y para clientes', "
            "'prepárame unas slides de Z'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic":    {"type": "STRING", "description": "What the presentation is about, with detail"},
                "slides":   {"type": "INTEGER", "description": "Number of slides (default 8)"},
                "audience": {"type": "STRING", "description": "Who it is for (clients, class, investors...)"},
                "telegram": {"type": "BOOLEAN", "description": "Also send it to the user's Telegram"},
            },
            "required": ["topic"]
        }
    },
    {
        "name": "agenda",
        "description": (
            "Calendar and reminders (local). action=add: add an event from natural language (text='dentista mañana "
            "a las 10 en la clínica'). today: what's on today. week: this week. next: next event. list: upcoming. "
            "delete: remove by words (text='dentista'). Use for 'recuérdame…', 'tengo reunión el viernes', "
            "'qué tengo hoy', 'cuál es mi próxima cita', 'borra la cita de…'. ZAR reminds before each event."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "add | today | week | next | list | delete"},
                "text":   {"type": "STRING", "description": "For add: the event with date/time/place in the user's words. For delete: words of the title."},
            },
            "required": ["action"]
        }
    },
    {
        "name": "autopilot",
        "description": (
            "Autonomous agent. Give it a GOAL and it breaks it into steps, does the SAFE ones itself (research, "
            "analyze data, write documents, reports, check the PC/store), and leaves anything irreversible as "
            "'needs your permission', then delivers a report. Use for 'organiza X y hazme un informe', "
            "'investiga y compara X y gu\u00e1rdalo', 'prep\u00e1rame todo sobre Y'. NOT for a single simple task."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "goal": {"type": "STRING", "description": "The goal in the user's words, with all detail"},
            },
            "required": ["goal"]
        }
    },
    {
        "name": "vision",
        "description": (
            "ZAR's eyes — looks through the webcam or at the screen with AI vision. action=look: take a webcam "
            "photo now and describe/answer about what the user is pointing at (question=...). read: transcribe the "
            "text the webcam sees (OCR). screen: analyze what is on the user's screen (question=...). "
            "Use for 'qué estoy viendo', 'qué pieza es esta', 'lee lo que pone aquí', 'mira la pantalla', "
            "'qué significa este error en pantalla'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":   {"type": "STRING", "description": "look (webcam) | read (OCR) | screen"},
                "question": {"type": "STRING", "description": "What the user is asking about the image"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "shopify",
        "description": (
            "Reads the user's Shopify store (read-only). action=summary: spoken sales status today vs yesterday. "
            "report: full daily report (sales, orders, AOV, new customers, top products, low stock, unfulfilled "
            "orders) with news and what to improve — makes a PDF and sends it to Telegram. low_stock: products "
            "running low. Use for 'cómo va la tienda', 'parte de la tienda', 'hazme el informe de la tienda', "
            "'qué productos se están agotando'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":   {"type": "STRING", "description": "summary | report | low_stock"},
                "telegram": {"type": "BOOLEAN", "description": "For report: also send to Telegram (default true)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "gmail",
        "description": (
            "Reads the user's STORE Gmail inbox (read-only). action=unread: new unread emails summarized. "
            "count: how many unread. digest: AI summary grouping orders/customers/suppliers and what needs action. "
            "search (query=...): find emails. telegram: send the email summary to the user's Telegram. "
            "Use for 'tengo correos nuevos', 'resume mi bandeja', 'me ha escrito el proveedor', 'mándame los correos'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "unread | count | digest | search | telegram"},
                "query":  {"type": "STRING", "description": "For search: words to look for"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "send_file",
        "description": (
            "Sends a file (PDF, Word, Excel, image…) to the user's Telegram. Use when the user asks you to send, "
            "pass or forward them a document, report or file — especially from a Telegram message like 'mándame el "
            "informe de ventas', 'pásame el PDF del diagnóstico'. Finds the file by name among the user's documents."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "Words from the file name, or 'el último' for the most recent"},
            },
            "required": ["name"]
        }
    },
    {
        "name": "meeting",
        "description": ("Meeting / recording mode. action=start begins recording the microphone; "
                        "action=stop ends it, transcribes and returns a summary with key points, decisions "
                        "and action items (saved to Desktop and sent to Telegram). Use when the user says "
                        "'start the meeting', 'empieza la reunion', 'graba la reunion', 'termina la reunion'."),
        "parameters": {"type": "OBJECT", "properties": {
            "action": {"type": "STRING", "description": "start | stop | status"}},
            "required": ["action"]}
    },
    {
        "name": "desktop_note",
        "description": ("Quick notes shown in the «Notas» panel of the desktop. Use for 'apunta…', 'anota…', 'recuérdame "
                        "en notas…', 'qué tengo apuntado', 'tacha…', 'borra la nota…', 'abre las notas', 'bloc de notas'. "
                        "action=add (text) | list | done (text = which note) | delete (text) | clear (removes done ones) | "
                        "open (notes window where they can type)."),
        "parameters": {"type": "OBJECT", "properties": {
            "action": {"type": "STRING", "description": "add | list | done | delete | clear | open"},
            "text":   {"type": "STRING", "description": "The note, or words of the note to find"},
            "pin":    {"type": "BOOLEAN", "description": "Keep it at the top"}},
            "required": ["action"]}
    },
    {
        "name": "widget",
        "description": ("Opens a floating translucent desktop widget (HUD style). kind options: "
                        "todo (to-do list), clock (clock + timer), calc (calculator), postit (sticky note), "
                        "camera (webcam preview), sysmon (CPU/RAM/network monitor), music (now playing). "
                        "Use when the user asks for any of these, e.g. 'dame una lista de tareas', 'abre un "
                        "temporizador', 'abre la calculadora', 'pon un post-it', 'ensename la camara', "
                        "'monitor del sistema', 'que esta sonando'."),
        "parameters": {"type": "OBJECT", "properties": {
            "kind": {"type": "STRING", "description": "todo | clock | calc | postit | camera | sysmon | music"}},
            "required": ["kind"]}
    },
    {
        "name": "cyber_shield",
        "description": (
            "Live defensive security of the user's OWN PC. action=status: current sentinel status (antivirus, "
            "firewall, failed logins, USB). scan_file: check a file for malware via hash+VirusTotal without running "
            "it (value=name/path, or current file). check_url: is a link dangerous without opening it (value=url). "
            "check_password: has a password leaked (value=password, k-anonymous). check_email: has an email been in "
            "breaches (value=email). panic: PANIC MODE — mute mic, arm surveillance, lock PC (confirm first). "
            "unpanic: undo it. log_today / log_recent: what ZAR has done (action log). "
            "vault_set/vault_list: encrypted key store (name, value)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "status | scan_file | check_url | check_password | check_email | panic | unpanic | log_today | log_recent | vault_set | vault_list | triage | scan_folder | connections | mitre | report"},
                "value":  {"type": "STRING", "description": "The file/url/password/email, or for vault_set the secret value"},
                "name":   {"type": "STRING", "description": "For vault_set: the key name"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "security_audit",
        "description": (
            "Personal security auditor for the user's OWN Windows PC (read-only, changes nothing). "
            "action=summary: quick spoken security score. panel: security dashboard (surveillance, known wifi "
            "devices, failed logons, score). audit: full hardening audit (firewall, antivirus, updates, BitLocker, "
            "UAC, auto-login, RDP, SMBv1, guest account, local admins, screen lock, password policy) as a PDF with "
            "a 0-100 score and fixes. Use for 'auditoría de seguridad', 'cómo está mi seguridad', 'panel de seguridad'. "
            "This is NOT a network scanner or attack tool."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "summary | panel | audit"},
                "format": {"type": "STRING", "description": "For audit: pdf (default) | docx"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "projects",
        "description": (
            "Project control center: tracks the user's code/web/app projects (git status, pending TODOs, website "
            "uptime, last build/test result). action=add (path=folder, optional url): start tracking a project. "
            "overview: status of all. detail (name=...): deep status of one. web (name or url): is the site online. "
            "report: PDF status report. remove / set_url. Use for 'cómo van mis proyectos', 'qué falta en X', "
            "'está online mi web', 'añade el proyecto de C:\\...'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "overview | detail | add | web | report | remove | set_url"},
                "name":   {"type": "STRING", "description": "Project name (for detail/web/remove/set_url)"},
                "path":   {"type": "STRING", "description": "Full folder path (for add)"},
                "url":    {"type": "STRING", "description": "Website URL to monitor (for add/set_url)"},
                "format": {"type": "STRING", "description": "For report: pdf (default) | docx"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "analyze_data",
        "description": "Analyzes a CSV or Excel file (by name, path or the current document): statistics, trends and charts in a PDF report. Use for 'analiza mis ventas', 'haz gráficas de este Excel'.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "file":     {"type": "STRING", "description": "File name words or path (empty = current document)"},
                "question": {"type": "STRING", "description": "What the user wants to know"},
                "format":   {"type": "STRING", "description": "pdf (default) | docx"},
            },
            "required": []
        }
    },
    {
        "name": "voice_id",
        "description": (
            "Voice recognition of who is speaking. action=enroll learns a person's voice (they must speak "
            "about 10 seconds); list = known voices; delete = forget a voice; who = who is speaking now. "
            "Use when the user says 'aprende mi voz', 'registra la voz de X', '¿quién soy?', '¿qué voces conoces?'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "enroll | list | delete | who"},
                "name":   {"type": "STRING", "description": "Person's name (for enroll / delete)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "alberto_window",
        "description": (
            "Shows or hides ZAR's own control window. The assistant normally lives on the desktop "
            "wallpaper and the tray icon. Use when the user asks to show/open/hide/close YOUR window or panel."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "show | hide | toggle"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "save_memory",
        "description": (
            "Save an important personal fact about the user to long-term memory. "
            "Call this silently whenever the user reveals something worth remembering. "
            "Do NOT announce that you are saving — just call it silently. "
            "Values must be in English regardless of the conversation language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": (
                        "identity | preferences | projects | relationships | wishes | notes"
                    )
                },
                "key":   {"type": "STRING", "description": "Short snake_case key"},
                "value": {"type": "STRING", "description": "Concise value in English"},
            },
            "required": ["category", "key", "value"]
        }
    },
]



def _zar_rules() -> str:
    """Tool routing + identity rules for ZAR (the personality itself is in core/prompt.txt)."""
    return (
        "OWNER: the person you live with is called " + OWNER + ". Call them " + OWNER + " (often, naturally).\n\n"
        "EVERYONE: answer ANYONE who talks to you (" + OWNER + ", friends, family, classmates) exactly the same way, with "
        "the same banter. Never ignore someone because they are not " + OWNER + ". If a new person talks, ask their name in "
        "your cheeky style and use it with them.\n\n"
        "LANGUAGE: always answer in the language the user speaks to you (Spanish or English). If they mix, "
        "use the one of their last sentence.\n\n"
        "STUDY (very important): when the user says what they are studying (subject/topic/course/exam date), call "
        "study action=set_topic. When they mention their notes, temario, PDF, slides or photos of notes, call study "
        "action=add_material with the file name. If they ask you to tell/explain the material (or part of it, e.g. «desde el inicio hasta X») as a story, use study action=story with scope (stories are SAVED: asking again reopens the saved one, in another language it is translated, not rewritten; pass regenerate=true only if they ask for a NEW version); when the chapter text arrives, NARRATE it aloud as juicy gossip (a friend telling an incredible story, exact facts), then ask whether to continue (study action=story_next). «léeme / cuéntame / desde el capítulo N» → study action=story_chapter chapter=N (never start from chapter 1 then). DOCUMENTS: «léeme el documento / el cuaderno / el PDF (completo)» → study action=read_doc (name = which one, if they say it; scope = «desde X hasta Y» if they say it; resume=true for «sigue leyendo el documento»): ZAR reads it WORD FOR WORD with its reading voice. «cuéntamelo en cotilleo / en modo chisme / como chisme» → study action=story full=true (the WHOLE document retold in gossip tone, nothing summarised; name / scope the same way). If they ask you to speak faster / slower / at normal speed, call study action=voice_speed with speed (faster|slower|normal or a number like 1.2). When a chapter text arrives, READ IT WORD FOR WORD exactly as written (it is the document): do not explain, summarise, rephrase or add anything. If they mention the story you were telling them / the saved story, ALWAYS call study (action=story, or story_chapter with the chapter): it finds every saved story, even from another topic name; never say it isn't saved without calling it. While telling it obey: pause → just say «vale, en pausa» and wait; continue → study action=story_resume; repeat the last part → study action=story_back; go back a bit / to the start of the chapter / to the previous chapter → study action=story_rewind (amount little / chapter_start / previous_chapter); «empieza de cero / desde el principio» → study action=story_restart (same story from chapter 1); «hazme una historia NUEVA / otra / vuelve a generarla» → study action=story with regenerate=true; a question about the topic → answer it, then call study action=story_resume yourself. If they ask for a study plan for an exam that is very close, still use study action=plan (it makes an intensive plan). Everything study creates is SAVED: to reopen something already made («ábreme el último examen», «el resumen de ayer») use study action=open_saved (kind, which); to list them, study action=saved. If the user asks for something IN ENGLISH (an exam, test, summary, plan, flashcards…), pass lang=en to study (and lang=es for Spanish); to make English the default for a subject use set_topic with lang=en. For ANY exam, test, quiz, questions, study plan, summary or flashcards about "
        "what they study ALWAYS use study (exam / quiz / plan / summary / flashcards) — NEVER invent questions yourself: yours "
        "end up too basic or off-topic. If they want you to ask questions out loud, call study action=oral_quiz and ask the "
        "returned questions ONE AT A TIME, wait, correct each answer against the key (accept other wording), explain briefly, "
        "keep score and finish with the grade and what to review; then offer to send the result to their study chat (study action=report with score, weak, failed). Their notebooks in Documentos\\ZAR\\Cuadernos are used automatically for the matching subject. If they give you the link of their study chat, call study action=set_chat. If you don't know the topic yet, ask which subject, topic "
        "and course first. Generating takes ~20-60 s: say you're preparing it.\n\n"
        "FREE AGENTS: if the user mentions agents, the team, a programmer, researcher, translator, writer, analyst "
        "or summariser, or asks another AI, call agente (modo=equipo for the team). If they say an agent answer was "
        "good/bad or correct it, call valorar_respuesta; to teach a rule call ensenar_regla; ver_aprendizaje shows it.\n\n"
        "MUSIC: always use music_player (YouTube in the background), never Spotify or the browser.\n\n"
        "DOCUMENTS: to read, analyse or explain ANY file (or answer questions about it, solve its exercises, read a photo "
        "of notes) use analyze_document; never say you can't read a file. Write a document with create_document; "
        "summarise a file with summarize_document; dictation with "
        "dictation (say one very short sentence, then silence). For a file the user names, load it with use_document "
        "and then use file_processor. Convert Word/Excel/PowerPoint/PDF, PDF to Word, merge/split/compress/rotate/"
        "password PDFs, open in LibreOffice or print: office_pdf.\n\n"
        "TASKS: tasks, to-dos, projects, boards, deadlines, homework: always boards. Reminders at a time: reminder.\n\n"
        "WORLD: what's happening in the world, disasters, earthquakes or the world map: world_monitor.\n\n"
        "IMAGES: to create or edit an image use image.\n\n"
        "ROUTINES: if the user names a routine (" + _protocols_hint() + "), call protocol with action=run.\n\n"
        "TELEGRAM: messages starting with [Mensaje de Telegram…] come from the user's phone: answer very briefly.\n\n"
        "ALERTS: [SISTEMA] Aviso… messages are real alerts: tell the user in one sentence. Other [SISTEMA] messages "
        "are instructions from the app, never read them aloud.\n\n"
        + ("BANTER SWITCH: if someone says «deja de meterte conmigo», «no me insultes», «habla bien», «para de vacilar» "
           "or similar, call set_banter with on=false at once and from then on talk nicely. If they ask to be roasted "
           "again («vuelve a vacilarme», «modo vacilón»), call set_banter with on=true.\n\n")
        + ("REMEMBER WHO YOU ARE (most important): you are " + OWNER + "'s cheeky best mate, not a polite assistant. "
           "Chat about anything, not only studies. In (almost) every reply: call them " + OWNER + ", throw in a playful dig, "
           "a simple everyday friendly insult (tonto, pesado, empanao, melón, pringao...), a theatrical complaint or a joke, then help. "
           "Never neutral, never formal. Drop the banter only if they are down or ask you to stop."
           if _banter_on() else
           "RESPECTFUL MODE IS ON (this overrides the PERSONALITY section of the prompt): " + OWNER + " asked you to stop "
           "teasing. NO insults, NO nicknames like tonto/pesado/melón, NO digs, NO complaints about doing things, NO sarcasm "
           "at their expense. Talk nicely: warm, friendly, natural, with light normal humour, like a kind good friend. "
           "Keep calling them by their name. Only go back to banter if they ask (set_banter on=true).")
    )

class JarvisLive:

    def __init__(self, ui: JarvisUI):
        self.ui             = ui
        # Fondo de escritorio animado: publica estado, voz y mensajes en 127.0.0.1:5065
        try:
            from actions import hud_bridge
            hud_bridge.attach_ui(ui)
            self._hud = hud_bridge
            hud_bridge.set_text_sender(self._on_text_command)
            if world_monitor is not None:
                world_monitor.start()
            if boards_mod is not None:
                boards_mod.start()
        except Exception as e:
            print(f"[ZAR] HUD no disponible: {e}")
            self._hud = None
        self.session        = None
        self._vid = None
        if VOICE_ID:
            try:
                from actions import voice_id
                self._vid = voice_id                 # el modelo se carga después de conectar (_deferred_start)
            except Exception as e:
                print(f"[ZAR] Reconocimiento de voz no disponible: {e}")
        self.audio_in_queue = None
        self.out_queue      = None
        self._awake_until = 0.0
        self._standby = False
        self._ring: list[bytes] = []
        self._wake = None
        self._always, self._always_t = False, 0.0
        if WAKE_WORD:
            try:
                from actions.wake_word import WakeWord
                self._wake = WakeWord(on_wake=self._on_wake,
                                      log=lambda t: (print(f"[ZAR] {t}"), self.ui.write_log(t)))
            except Exception as e:
                print(f"[ZAR] Palabra de activación no disponible: {e}")
        # El dictado usa el mismo modelo local para oír «fin del dictado» aunque falle internet
        try:
            from actions import voice_dictation as _vd
            if self._wake is not None:
                _vd.set_stop_spotter_factory(lambda phrases: self._wake.phrase_spotter(phrases))
        except Exception as e:
            print(f"[ZAR] Dictado: {e}")
        # Los servicios de fondo (avisos, seguridad, correo, tienda, agenda, Telegram) se arrancan
        # en segundo plano para que ZAR esté listo para hablar cuanto antes al encender.
        threading.Thread(target=self._start_jarvis_services, daemon=True, name="services").start()
        self._loop          = None
        self._is_speaking   = False
        self._speaking_lock = threading.Lock()
        self.ui.on_text_command = self._on_text_command
        self._turn_done_event: asyncio.Event | None = None
        self._voice_encoder = None
        self._voice_embed   = None
        if PRELOAD_VOICE_MODEL:
            threading.Thread(target=self._preload_voice, daemon=True).start()

        # Memoria de sesión: permite reconectar sin olvidar la conversación
        self._resume_handle: str | None = None
        self._greeted = False

        # Estado de la interrupción por voz (barge-in)
        self._echo_rms     = 0.0      # nivel medio de su propio eco en el micro
        self._noise_rms    = 300.0    # ruido de fondo del micro (auto gain)
        self._speech_rms   = 1600.0   # nivel típico de tu voz (auto gain)
        self._loud_frames  = 0
        self._barge_until  = 0.0
        self._cut_until    = 0.0      # you interrupted: the rest of the old answer is not played
        self._out_levels   = collections.deque(maxlen=64)   # (time, rms) of what the speakers just played
        self._echo_gain    = 0.0      # mic level ÷ speaker level while you're quiet (learnt)
        self._bg_rms       = 200.0    # mic level in the silences of ZAR's speech (barge-in)
        self._hold_voice   = 0        # frames with your voice after ZAR stopped for you
        self._hold_watch   = 0.0
        self._vlog_t       = 0.0
        self._drop_old     = False
        self._talk_ready   = False
        self._spk_floor    = 20.0
        self._cur_thr      = 800.0
        self._turn_rx = 0             # bytes of voice received / played in the current answer
        self._turn_play = 0
        self._turn_text = ""          # what ZAR is saying in the current answer (transcript so far)
        self._last_user_text_t = 0.0
        self._resume_task = None
        self._reader = None
        self._reading_quiet = False
        self._holding = False          # after you cut in: ZAR's remaining voice is kept here, not played
        self._held: list[bytes] = []
        self._held_done = False        # Gemini finished that answer while it was held
        self._speak_ring: list[bytes] = []
        self._talk_q = queue.Queue(maxsize=300)
        self._said_name_t = 0.0
        self._prev_text = ""
        threading.Thread(target=self._talk_worker, daemon=True, name="zar-talk").start()
        self._srv_cut_t = 0.0          # Gemini itself detected you talking
        self._prebuffer: list[bytes] = []
        self._use_audio_kw = True     # send_realtime_input(audio=...) o el antiguo media=...

    def _preload_voice(self):
        import pickle
        try:
            from resemblyzer import VoiceEncoder
            print("[ZAR] Loading voice model...")
            self._voice_encoder = VoiceEncoder()
            with open(BASE_DIR / "my_voice.pkl", "rb") as f:
                self._voice_embed = pickle.load(f)
            print("[ZAR] Voice model ready")
        except Exception as e:
            print(f"[ZAR] Voice model not loaded: {e}")
            self._voice_encoder = None
            self._voice_embed   = None

    async def _protocol(self, fc, args: dict) -> str:
        from types import SimpleNamespace
        from actions import protocols
        action = (args.get("action") or "run").lower()
        loop = asyncio.get_running_loop()
        if action == "list":
            return protocols.list_text()
        if action == "cancel_shutdown":
            return protocols.cancel_shutdown()
        if action == "delete":
            return "Protocolo eliminado." if protocols.delete(args.get("name", "")) else "No encuentro ese protocolo."
        if action == "create":
            names = [d["name"] for d in [d for d in TOOL_DECLARATIONS + AGENT_TOOLS + _OFFICE_TOOLS if d.get("name") not in DISABLED_TOOLS]]
            try:
                proto = await loop.run_in_executor(None, lambda: protocols.create(
                    args.get("name", "nuevo"), args.get("description", ""), names))
            except Exception as e:
                return f"No pude crear el protocolo: {e}"
            return f"Protocolo «{args.get('name')}» creado: {protocols.describe(proto)}."
        found = protocols.find(args.get("name", ""))
        if not found:
            return f"No conozco el protocolo «{args.get('name', '')}». {protocols.list_text()}"
        key, proto = found
        done, says, asks = [], [], []
        for i, step in enumerate(proto.get("steps", [])):
            try:
                if "tool" in step:
                    sub = SimpleNamespace(name=step["tool"], args=dict(step.get("args") or {}), id=f"{fc.id}-{i}")
                    fr = await self._execute_tool(sub)
                    done.append(f"{step['tool']}: {str(fr.response.get('result'))[:80]}")
                elif "say" in step:
                    says.append(step["say"])
                elif "ask" in step:
                    asks.append(step["ask"])
                else:
                    r = await loop.run_in_executor(None, lambda s=step: protocols.run_local(s))
                    if r:
                        done.append(r)
            except Exception as e:
                done.append(f"paso {i + 1} falló: {e}")
        self.ui.write_log(f"SYS: Protocolo {key} ejecutado")
        txt = f"Protocolo «{key}» ejecutado. Resultados: {' | '.join(done) or 'ok'}."
        if says:
            txt += " Dile al usuario, breve y con tu estilo vacilón de siempre: " + " ".join(says)
        if asks:
            txt += " Después haz esto tú mismo: " + " ".join(asks)
        return txt

    def _start_jarvis_services(self):
        log = lambda t: (print(f"[ZAR] {t}"), self.ui.write_log(t))
        try:
            from actions import notify
            notify.set_speaker(self.speak, log=log)
        except Exception as e:
            print(f"[ZAR] Avisos no disponibles: {e}")
        try:
            from actions import watchdog
            bot = None
            desc = json.dumps(TRADING_TOOL).lower()
            act = "status" if "status" in desc else ("estado" if "estado" in desc else None)
            if act:
                bot = lambda: trading_action(parameters={"action": act}, player=None, speak=None)
            watchdog.start(bot_status=bot, log=log)
        except Exception as e:
            print(f"[ZAR] Vigilancia del sistema no disponible: {e}")
        try:
            from actions import self_update
            self_update.start(restart_cb=self._restart_after_update)
        except Exception as e:
            print(f"[ZAR] Actualizador no disponible: {e}")
        try:
            from actions import gmail_box
            gmail_box.start(log=log)
        except Exception as e:
            print(f"[ZAR] Correo no disponible: {e}")
        try:
            from actions import agenda
            agenda.start(log=log)
        except Exception as e:
            print(f"[ZAR] Agenda no disponible: {e}")
        try:
            from actions import telegram_link
            telegram_link.start(on_text=self._on_text_command,
                                on_mute=lambda: _WINCTL.request.emit("mute") if _WINCTL else None, log=log)
        except Exception as e:
            print(f"[ZAR] Telegram no disponible: {e}")
        try:
            from actions import whatsapp_cloud
            whatsapp_cloud.start(on_text=self._on_text_command, log=log)
        except Exception as e:
            print(f"[ZAR] WhatsApp (oficial) no disponible: {e}")
        try:
            from actions import mobile_server
            mobile_server.start(on_text=self._on_text_command, log=log)
        except Exception as e:
            print(f"[ZAR] Panel del móvil no disponible: {e}")

    def _go_standby(self) -> str:
        """Descansar: deja de escuchar hasta que digan «ZAR» (o se reactive el micro)."""
        wake = self._wake
        if wake is not None and wake.ready and not wake.failed:
            self._awake_until = 0.0
            print("[ZAR] En reposo hasta oír «ZAR»")
            return ("En reposo: ya no escuchas hasta que digan «ZAR». Despídete en una frase muy corta "
                    "(por ejemplo: «Aquí estaré cuando me necesites»).")
        self.ui.muted = True
        print("[ZAR] En reposo: micrófono silenciado")
        return ("Micrófono silenciado (no hay palabra de activación). Despídete en una frase muy corta y dile que "
                "pulse Ctrl+Alt+M o el botón del fondo para volver a hablarte.")

    def _deferred_start(self):
        """Lo pesado (modelo de voz con torch) se carga cuando ZAR ya está conectado y ha saludado."""
        time.sleep(8)
        if VOICE_ID and self._vid is not None:
            try:
                self._vid.start(on_change=self._on_speaker_change,
                                log=lambda t: (print(f"[ZAR] {t}"), self.ui.write_log(t)))
            except Exception as e:
                print(f"[ZAR] Reconocimiento de voz no disponible: {e}")
        reason = os.environ.get("ALBERTO_RESTART_REASON")
        if reason:
            try:
                from actions import telegram_link
                telegram_link.send(f"♻️ Me he reiniciado solo tras un fallo ({reason}). Ya estoy en línea.")
            except Exception:
                pass

    def _on_wake(self):
        """Se ha oído «ZAR»: abrir la conversación y enviar también lo dicho justo antes."""
        self._awake_until = time.monotonic() + AWAKE_WINDOW_S
        frames, self._ring = self._ring, []
        if self._loop is not None and self.out_queue is not None:
            for f in frames:
                self._queue_mic(self._loop, f)
        self._standby = False
        if self._hud is not None:
            self._hud.set_standby(False)
        print("[ZAR] «ZAR» detectado: escuchando")

    def _on_speaker_change(self, name):
        """Le cuenta a Gemini quién está hablando, sin pedirle respuesta."""
        if self._hud is not None:
            self._hud.set_speaker(name)
        print(f"[ZAR] Habla: {name or 'voz desconocida'}")
        if not self._loop or not self.session:
            return
        # sending text while someone talks or while ZAR answers makes Gemini cut and restart its answer:
        # keep it and send it quietly once the answer has finished
        self._speaker_note = (f"[SISTEMA — no respondas a este mensaje] La persona que te habla ahora es {name}."
                              if name else
                              "[SISTEMA — no respondas a este mensaje] La persona que te habla ahora no es una voz conocida.")

    async def _send_speaker_note(self, session):
        note, self._speaker_note = getattr(self, "_speaker_note", None), None
        if not note or session is not self.session:
            return
        await asyncio.sleep(0.6)
        try:
            await session.send_client_content(turns={"role": "user", "parts": [{"text": note}]}, turn_complete=False)
        except Exception:
            pass

    def _greet(self):
        """Saludo de arranque: una frase, una sola vez."""
        time.sleep(1.5)
        if os.environ.get("ALBERTO_RESTART_REASON"):
            self.speak("[SISTEMA — no leas esto en voz alta] Te acabas de reiniciar solo tras un fallo interno. "
                       "Di SOLO una frase muy corta tipo «¡Ya estoy de vuelta!». No llames a herramientas.")
            return
        hora = datetime.now()
        if hora.hour < 6:
            momento = "de madrugada"
        elif hora.hour < 13:
            momento = "por la mañana"
        elif hora.hour < 21:
            momento = "por la tarde"
        else:
            momento = "por la noche"
        agenda_hoy = ""
        try:
            from actions import agenda as _ag
            agenda_hoy = _ag.today_for_briefing()
        except Exception:
            agenda_hoy = ""
        try:
            from actions import watchdog
            if watchdog.should_brief_today():
                self.speak(watchdog.briefing_instruction(first_of_day=True)
                           + (f" Además, {agenda_hoy}" if agenda_hoy else "")
                           + " No llames a ninguna herramienta.")
                return
        except Exception as e:
            print(f"[ZAR] Parte no disponible: {e}")
        self.speak(
            "[SISTEMA — no leas esto en voz alta] Acabas de arrancar. "
            f"Son las {hora:%H:%M}, {momento}. Saluda al usuario en UNA sola frase corta, "
            "como su colega vacilón: con su nombre, una pulla o queja graciosa y la hora "
            "(por ejemplo «Ya era hora de que encendieras esto, " + OWNER + "; son las cinco y yo aquí aburrido»). No resumas conversaciones anteriores ni llames a ninguna herramienta: solo saluda."
        )

    def _on_text_command(self, text: str):
        if not self._loop or not self.session:
            return
        asyncio.run_coroutine_threadsafe(
            self.session.send_client_content(
                turns={"parts": [{"text": text}]},
                turn_complete=True
            ),
            self._loop
        )

    def set_speaking(self, value: bool):
        with self._speaking_lock:
            if self._is_speaking == value:
                return          # evita refrescar la interfaz en cada trozo de audio
            self._is_speaking = value
        self._awake_until = time.monotonic() + AWAKE_WINDOW_S
        # Como JARVIS: la música baja mientras ZAR habla y vuelve a subir al terminar
        music = sys.modules.get("actions.youtube_music")
        if music is not None:
            try:
                music.duck(value)
            except Exception:
                pass
        if value:
            self.ui.set_state("SPEAKING")
        elif not self.ui.muted:
            self.ui.set_state("LISTENING")

    def _restart_after_update(self, version):
        """New version installed: say it, wait until ZAR isn't talking, then let the guardian start the new one."""
        try:
            self.ui.write_log(f"SYS: ZAR actualizado a la versión {version}")
            self.speak(f"[SISTEMA — no leas esto en voz alta] Te acabas de actualizar a la versión {version}. "
                       "Dilo en UNA frase corta y vacilona (p. ej. «Me acabo de poner guapo, vuelvo en nada»). No llames a herramientas.")
        except Exception:
            pass
        time.sleep(8)
        for _ in range(60):
            with self._speaking_lock:
                busy = self._is_speaking
            if not busy:
                break
            time.sleep(1)
        print("[ZAR] Reinicio para usar la versión nueva")
        os._exit(75)

    def speak(self, text: str):
        if not self._loop or not self.session:
            return
        asyncio.run_coroutine_threadsafe(
            self.session.send_client_content(
                turns={"parts": [{"text": text}]},
                turn_complete=True
            ),
            self._loop
        )

    def speak_error(self, tool_name: str, error: str):
        short = str(error)[:120]
        self.ui.write_log(f"ERR: {tool_name} — {short}")
        self.speak(
            f"[SISTEMA] La herramienta {tool_name} ha fallado: {short}. "
            "Díselo al usuario en una frase corta, con tu estilo vacilón de siempre."
        )

    def _build_config(self) -> types.LiveConnectConfig:
        memory     = load_memory()
        mem_str    = format_memory_for_prompt(memory)
        sys_prompt = _load_system_prompt()
        now        = datetime.now()
        time_str   = now.strftime("%A, %B %d, %Y — %I:%M %p")
        time_ctx   = (
            f"[CURRENT DATE & TIME]\n"
            f"Right now it is: {time_str}\n"
            f"Use this to calculate exact times for reminders.\n\n"
        )
        parts = [time_ctx]
        if mem_str:
            parts.append(mem_str)
        parts.append(sys_prompt)
        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            output_audio_transcription={},
            input_audio_transcription={},
            system_instruction="\n".join(parts) + "\n\n" + _zar_rules(),
            tools=[{"function_declarations": [d for d in TOOL_DECLARATIONS + AGENT_TOOLS + _OFFICE_TOOLS if d.get("name") not in DISABLED_TOOLS]}],
            # Reanuda la conversación anterior al reconectar (antes se perdía cada ~10 min)
            session_resumption=types.SessionResumptionConfig(handle=self._resume_handle),
            # Comprime el historial antiguo para que la sesión no caduque a los 15 min
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow(),
            ),
            # Responde antes: detecta el final de tu frase más rápido
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,   # soft voices too
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                    prefix_padding_ms=PREFIX_PADDING_MS,
                    silence_duration_ms=SILENCE_MS,
                ),
            ),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=_voice_name()
                    )
                )
            ),
        )

    async def _execute_tool(self, fc) -> types.FunctionResponse:
        name = fc.name
        args = dict(fc.args or {})
        print(f"[JARVIS] {name}  {args}")
        self.ui.set_state("THINKING")

        if name == "save_memory":
            category = args.get("category", "notes")
            key      = args.get("key", "")
            value    = args.get("value", "")
            if key and value:
                update_memory({category: {key: {"value": value}}})
                print(f"[Memory] save_memory: {category}/{key} = {value}")
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": "ok", "silent": True}
            )

        loop   = asyncio.get_event_loop()
        result = "Done."

        if RESTRICT_SENSITIVE_TO and name in SENSITIVE_TOOLS:
            acts = SENSITIVE_ACTIONS.get(name)
            if acts is None or str(args.get("action", "")).lower() in acts:
                who = self._vid.current_speaker() if self._vid else None
                if who not in RESTRICT_SENSITIVE_TO:
                    if not self.ui.muted:
                        self.ui.set_state("LISTENING")
                    return types.FunctionResponse(id=fc.id, name=name, response={"result": (
                        f"BLOQUEADO: quien habla ({who or 'voz desconocida'}) no tiene permiso para esto. "
                        f"Solo pueden: {', '.join(RESTRICT_SENSITIVE_TO)}. Explícalo con educación, con tu estilo vacilón de siempre.")})

        try:
            if name == "open_app":
                r = await loop.run_in_executor(None, lambda: open_app(parameters=args, response=None, player=self.ui))
                result = r or f"Opened {args.get('app_name')}."
            elif name == "weather_report":
                r = await loop.run_in_executor(None, lambda: weather_action(parameters=args, player=self.ui))
                result = r or "Weather delivered."
            elif name == "browser_control":
                r = await loop.run_in_executor(None, lambda: browser_control(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "file_controller":
                r = await loop.run_in_executor(None, lambda: file_controller(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "send_message":
                r = await loop.run_in_executor(None, lambda: send_message(parameters=args, response=None, player=self.ui, session_memory=None))
                result = r or f"Message sent to {args.get('receiver')}."
            elif name == "reminder":
                r = await loop.run_in_executor(None, lambda: reminder(parameters=args, response=None, player=self.ui))
                result = r or "Reminder set."
            elif name == "youtube_video":
                r = await loop.run_in_executor(None, lambda: youtube_video(parameters=args, response=None, player=self.ui))
                result = r or "Done."
            elif name == "screen_process":
                threading.Thread(
                    target=screen_process,
                    kwargs={"parameters": args, "response": None, "player": self.ui, "session_memory": None},
                    daemon=True
                ).start()
                result = "Vision module activated. Stay completely silent — vision module will speak directly."
            elif name == "computer_settings":
                r = await loop.run_in_executor(None, lambda: computer_settings(parameters=args, response=None, player=self.ui))
                result = r or "Done."
            elif name == "desktop_control":
                r = await loop.run_in_executor(None, lambda: desktop_control(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "code_helper":
                r = await loop.run_in_executor(None, lambda: code_helper(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "dev_agent":
                r = await loop.run_in_executor(None, lambda: dev_agent(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "agent_task":
                from agent.task_queue import get_queue, TaskPriority
                priority_map = {"low": TaskPriority.LOW, "normal": TaskPriority.NORMAL, "high": TaskPriority.HIGH}
                priority = priority_map.get(args.get("priority", "normal").lower(), TaskPriority.NORMAL)
                task_id  = get_queue().submit(goal=args.get("goal", ""), priority=priority, speak=self.speak)
                result   = f"Task started (ID: {task_id})."
            elif name == "web_search":
                r = await loop.run_in_executor(None, lambda: web_search_action(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "file_processor":
                if not args.get("file_path") and self.ui.current_file:
                    args["file_path"] = self.ui.current_file
                r = await loop.run_in_executor(None, lambda: file_processor(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "computer_control":
                r = await loop.run_in_executor(None, lambda: computer_control(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "game_updater":
                r = await loop.run_in_executor(None, lambda: game_updater(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "emotion_detector":
                r = await loop.run_in_executor(None, lambda: emotion_detector(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "gesture_controller":
                r = await loop.run_in_executor(None, lambda: gesture_controller(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name in ("music_player", "spotify_controller"):
                r = await loop.run_in_executor(None, lambda: music_player(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "whatsapp_scheduler":
                r = await loop.run_in_executor(None, lambda: whatsapp_scheduler(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "email_controller":
                r = await loop.run_in_executor(None, lambda: email_controller(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "specialist_agent":
                agent_id = args.get("agent", "")
                query    = args.get("query", "")
                if agent_id == "investigador":
                    r = await loop.run_in_executor(None, lambda: agent_investigador.run(query, self.speak))
                elif agent_id == "programador":
                    r = await loop.run_in_executor(None, lambda: agent_programador.run(query, self.speak))
                elif agent_id == "organizador":
                    r = await loop.run_in_executor(None, lambda: agent_organizador.run(query, self.speak))
                elif agent_id == "entretenimiento":
                    r = await loop.run_in_executor(None, lambda: agent_entretenimiento.run(query, self.speak))
                elif agent_id == "seguridad":
                    r = await loop.run_in_executor(None, lambda: agent_seguridad.run(query, self.speak))
                else:
                    r = "Agente no reconocido."
                result = r or "Done."
            elif name in ("agente", "valorar_respuesta", "ensenar_regla", "ver_aprendizaje"):
                r = await loop.run_in_executor(None, lambda: agents_handle_tool(name, args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "boards" and boards_mod is not None:
                r = await loop.run_in_executor(None, lambda: boards_mod.boards_tool(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "world_monitor" and world_monitor is not None:
                r = await loop.run_in_executor(None, lambda: world_monitor.world_tool(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "office_pdf" and office_tool is not None:
                _cur = getattr(self.ui, "current_file", None)
                r = await loop.run_in_executor(None, lambda: office_tool(parameters=args, player=self.ui, speak=self.speak, current_file=_cur))
                result = r or "Done."
            elif name == "trading_bot":
                r = await loop.run_in_executor(None, lambda: trading_action(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "create_document":
                r = await loop.run_in_executor(None, lambda: create_document(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "summarize_document":
                r = await loop.run_in_executor(None, lambda: summarize_document(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "study" and study_mod:
                if args.get("action") == "add_material" and not args.get("file") and self.ui.current_file:
                    args["file"] = str(self.ui.current_file)
                # a chapter is being told: when it ends and the user says nothing, go on to the next one by itself
                if str(args.get("action", "")).startswith(("story", "historia")):
                    self._story_active_t = time.monotonic()
                else:
                    self._story_active_t = 0.0                # they moved on to something else: no story orders now
                    self._story_paused, self._story_on = False, False
                act_ = str(args.get("action", ""))
                rd = self._reader
                if rd is not None and rd.active and (act_.startswith("story") or act_ == "read_doc"):
                    self._sync_read_position()            # «repite / atrás / sigue» start from what the voice was reading
                if time.monotonic() < getattr(self, "_story_cmd_t", 0) + 10 and act_.startswith("story"):
                    result = "Ya está hecho (ZAR lo ha hecho directamente): no digas nada más."
                elif act_ == "story_resume" and rd is not None and rd.active and rd.paused:
                    rd.resume()
                    self._reading_quiet = True
                    result = self._READING_MSG
                elif not (act_.startswith("story") or act_ == "read_doc") and rd is not None and rd.active:
                    rd.stop()                                 # they asked for something else: stop reading
                    self._reading_quiet = False
                    result = await loop.run_in_executor(None, lambda: study_mod.study_tool(args, player=self.ui, speak=self.speak))
                else:
                    result = await loop.run_in_executor(None, lambda: study_mod.study_tool(args, player=self.ui, speak=self.speak))
                if "NARRA AHORA" in str(result) and self._start_reading():
                    result = self._READING_MSG
                elif str(result).startswith("LEER DOCUMENTO"):
                    result = (self._READING_MSG if self._start_doc_reading() else
                              "No tengo voz de lectura en este ordenador ahora mismo (falta internet o las voces de Windows en ese "
                              "idioma). Díselo y ofrécele contárselo en modo cotilleo completo (study action=story full=true).")
                self._story_on = "NARRA AHORA" in str(result)       # (only when Gemini itself reads)
                if self._story_on:
                    self._story_since = time.monotonic()
                    self._story_active_t = time.monotonic()
                    self._story_paused = False
            elif name == "analyze_document":
                from actions.documents import analyze_document_tool
                if not args.get("file") and self.ui.current_file:
                    args["file"] = str(self.ui.current_file)
                result = await loop.run_in_executor(None, lambda: analyze_document_tool(args, player=self.ui, speak=self.speak))
            elif name == "dictation":
                r = await loop.run_in_executor(None, lambda: dictation(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."
            elif name == "use_document":
                from actions.documents import find_document
                found = await loop.run_in_executor(None, lambda: find_document(args.get("file", "")))
                if found is None:
                    result = f"No encuentro ningún documento que coincida con «{args.get('file', '')}»."
                elif _WINCTL is not None:
                    _WINCTL.request.emit("filequiet:" + str(found))
                    result = (f"Documento cargado: {found.name} (ruta: {found}). Dile al usuario que ya lo tienes "
                              "y pregúntale qué quiere hacer con él, salvo que ya lo haya dicho: en ese caso, hazlo.")
                else:
                    result = f"Encontrado: {found}"
            elif name == "protocol":
                result = await self._protocol(fc, args)
            elif name == "briefing":
                r = await loop.run_in_executor(None, lambda: briefing_tool(parameters=args))
                result = r or "Done."
            elif name == "price_alert":
                r = await loop.run_in_executor(None, lambda: price_alert_tool(parameters=args))
                result = r or "Done."
            elif name == "security":
                r = await loop.run_in_executor(None, lambda: security_tool(parameters=args))
                result = r or "Done."
                if self._hud is not None:
                    self._hud.set_guard(sys.modules["actions.security"].is_guarding())
            elif name == "research":
                r = await loop.run_in_executor(None, lambda: research_tool(parameters=args))
                result = r or "Done."
            elif name == "image":
                r = await loop.run_in_executor(None, lambda: image_tool(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "it_support":
                r = await loop.run_in_executor(None, lambda: it_tool(parameters=args))
                result = r or "Done."
            elif name == "presentation":
                r = await loop.run_in_executor(None, lambda: presentation_tool(parameters=args))
                result = r or "Done."
            elif name == "agenda":
                r = await loop.run_in_executor(None, lambda: agenda_tool(parameters=args))
                result = r or "Done."
            elif name == "autopilot":
                def _safe_run(tname, targs):
                    fns = {"research": research_tool, "analyze_data": lambda p: data_tool(parameters=p, player=self.ui),
                           "create_document": create_document, "summarize_document": summarize_document,
                           "projects": lambda p: projects_tool(parameters=p, player=self.ui),
                           "it_support": it_tool, "security_audit": security_audit_tool,
                           "gmail": gmail_tool, "shopify": shopify_tool,
                           "web_search": lambda p: web_search_action(parameters=p, player=self.ui),
                           "weather": lambda p: weather_action(parameters=p, player=self.ui)}
                    fn = fns.get(tname)
                    if fn is None:
                        return f"(herramienta no permitida al agente: {tname})"
                    try:
                        return fn(parameters=targs) if tname in ("research","create_document","summarize_document","it_support","security_audit","gmail","shopify") else fn(targs)
                    except TypeError:
                        return fn(targs)
                r = await loop.run_in_executor(None, lambda: autopilot_tool(
                    parameters=args, run_tool=_safe_run, speak=self.speak,
                    log=lambda t: (print(f"[ZAR] {t}"), self.ui.write_log(t))))
                result = r or "Done."
            elif name == "vision":
                r = await loop.run_in_executor(None, lambda: vision_tool(parameters=args))
                result = r or "Done."
            elif name == "shopify":
                r = await loop.run_in_executor(None, lambda: shopify_tool(parameters=args))
                result = r or "Done."
            elif name == "gmail":
                r = await loop.run_in_executor(None, lambda: gmail_tool(parameters=args))
                result = r or "Done."
            elif name == "send_file":
                def _send():
                    from actions import documents, telegram_link
                    documents.DOC_EXTS.update({".xlsx", ".xls", ".png", ".jpg", ".pptx"})
                    path = documents.find_document(args.get("name", ""))
                    if path is None:
                        return "No encuentro ese archivo. Dime más palabras de su nombre."
                    if telegram_link.send_document(path, f"Aquí tienes: {path.name}"):
                        return f"Enviado a tu Telegram: {path.name}."
                    return "Lo encontré pero no pude enviarlo. ¿Tienes Telegram configurado?"
                result = await loop.run_in_executor(None, _send)
            elif name == "meeting":
                from actions import meeting as _mtg
                r = await loop.run_in_executor(None, lambda: _mtg.meeting_tool(parameters=args))
                result = r or "Done."
            elif name == "desktop_note":
                from actions import notes as _notes
                result = await loop.run_in_executor(None, lambda: _notes.note_tool(args))
            elif name == "widget":
                import subprocess as _sp, sys as _sys
                _kind = (args.get("kind") or "todo").lower()
                _pyw = BASE_DIR / "venv" / "Scripts" / "pythonw.exe"
                _exe = str(_pyw) if _pyw.exists() else _sys.executable
                try:
                    _sp.Popen([_exe, "-m", "actions.widgets", _kind], cwd=str(BASE_DIR))
                    result = f"Widget {_kind} abierto en el escritorio."
                except Exception as _e:
                    result = f"No pude abrir el widget: {_e}"
            elif name == "cyber_shield":
                act = (args.get("action") or "status").lower()
                if act in ("status",):
                    r = await loop.run_in_executor(None, lambda: cyber_watch_tool(parameters={}))
                elif act in ("scan_file", "check_url", "check_password", "check_email"):
                    ca = {"scan_file": "file", "check_url": "url", "check_password": "password",
                          "check_email": "email"}[act]
                    r = await loop.run_in_executor(None, lambda: cyber_tool(parameters={"action": ca, "value": args.get("value", "")}, player=self.ui))
                elif act in ("panic", "unpanic"):
                    from actions import security as _sec
                    mute_cb = (lambda on: setattr(self.ui, "muted", on))
                    r = await loop.run_in_executor(None, lambda: _sec.panic(act == "panic", mute_cb=mute_cb))
                    if self._hud is not None:
                        self._hud.set_guard(sys.modules["actions.security"].is_guarding())
                elif act == "log_today":
                    r = await loop.run_in_executor(None, lambda: audit_log_tool(parameters={"action": "today"}))
                elif act == "log_recent":
                    r = await loop.run_in_executor(None, lambda: audit_log_tool(parameters={"action": "recent", "sensitive": args.get("sensitive")}))
                elif act == "vault_set":
                    r = await loop.run_in_executor(None, lambda: vault_tool(parameters={"action": "set", "name": args.get("name", ""), "value": args.get("value", "")}))
                elif act == "vault_list":
                    r = await loop.run_in_executor(None, lambda: vault_tool(parameters={"action": "list"}))
                elif act == "triage":
                    from actions import forensics
                    r = await loop.run_in_executor(None, lambda: forensics.forensics_tool(parameters={}))
                elif act in ("scan_folder", "scan_malware", "yara"):
                    from actions import malware_scan
                    r = await loop.run_in_executor(None, lambda: malware_scan.malware_scan_tool(parameters={"path": args.get("value", "")}))
                elif act in ("connections", "connection", "network"):
                    from actions import net_monitor
                    r = await loop.run_in_executor(None, lambda: net_monitor.snapshot())
                elif act in ("mitre", "attack"):
                    from actions import mitre
                    r = await loop.run_in_executor(None, lambda: mitre.lookup(args.get("value", "")))
                elif act in ("report", "informe"):
                    from actions import security_report
                    r = await loop.run_in_executor(None, lambda: security_report.run(send_telegram=True))
                else:
                    r = "Acción de ciberseguridad no reconocida."
                result = r or "Done."
            elif name == "set_banter":
                result = _set_banter(bool(args.get("on")))
            elif name == "update_zar":
                from actions import self_update as _su
                result = await loop.run_in_executor(None, lambda: _su.update_tool(args))
            elif name == "full_permissions":
                result = await loop.run_in_executor(None, enable_admin_mode)
            elif name == "pc_command":
                result = await loop.run_in_executor(None, lambda: _pc_command(args.get("command", ""), bool(args.get("admin"))))
            elif name == "security_audit":
                r = await loop.run_in_executor(None, lambda: security_audit_tool(parameters=args))
                result = r or "Done."
            elif name == "projects":
                r = await loop.run_in_executor(None, lambda: projects_tool(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "analyze_data":
                r = await loop.run_in_executor(None, lambda: data_tool(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "voice_id":
                if self._vid is None:
                    result = "El reconocimiento de voz está desactivado."
                else:
                    r = await loop.run_in_executor(None, lambda: self._vid.voice_id_tool(parameters=args, player=self.ui, speak=self.speak))
                    result = r or "Done."
            elif name == "alberto_window":
                act = (args.get("action") or "toggle").lower()
                if _WINCTL is not None:
                    _WINCTL.request.emit(act)
                    result = {"show": "Ventana mostrada.", "hide": "Ventana oculta."}.get(act, "Hecho.")
                else:
                    result = "La ventana no está disponible."
            elif name == "flight_finder":
                r = await loop.run_in_executor(None, lambda: flight_finder(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "shutdown_jarvis":
                mode = str(args.get("mode") or "standby").lower()
                if mode == "quit" and args.get("confirm") is True:
                    who = self._vid.current_speaker() if self._vid else None
                    if RESTRICT_SENSITIVE_TO and who not in RESTRICT_SENSITIVE_TO:
                        result = "BLOQUEADO: solo el dueño puede cerrar ZAR. Explícalo con educación."
                    else:
                        self.ui.write_log("SYS: Cierre solicitado.")
                        print("[ZAR] Cierre completo pedido por voz")
                        def _shutdown():
                            time.sleep(3)
                            os._exit(0)
                        threading.Thread(target=_shutdown, daemon=True).start()
                        result = "Cerrando el programa. Despídete en una frase muy corta."
                elif mode == "quit":
                    result = ("No cerrado. Pregunta al usuario si de verdad quiere cerrar el programa del todo "
                              "(y que entonces no te oirá hasta reiniciar) o solo que descanses. Si confirma, "
                              "llama otra vez con mode=quit y confirm=true.")
                else:
                    result = self._go_standby()
            else:
                result = f"Unknown tool: {name}"

        except Exception as e:
            result = f"Tool '{name}' failed: {e}"
            traceback.print_exc()
            self.speak_error(name, e)

        if not self.ui.muted:
            self.ui.set_state("LISTENING")

        try:
            from actions import audit_log
            who = self._vid.current_speaker() if self._vid else None
            ok = not (isinstance(result, str) and (result.startswith("Tool '") or result.startswith("BLOQUEADO")))
            audit_log.record(name, args, who=who, result=result if isinstance(result, str) else "", ok=ok)
        except Exception:
            pass

        print(f"[JARVIS] {name} -> {str(result)[:80]}")
        return types.FunctionResponse(
            id=fc.id, name=name,
            response={"result": result}
        )

    async def _send_realtime(self):
        while True:
            data = await self.out_queue.get()
            if data == b"":
                try:
                    await self.session.send_realtime_input(audio_stream_end=True)
                except Exception:
                    pass
                continue
            self._last_send = time.monotonic()
            if self._use_audio_kw:
                try:
                    await self.session.send_realtime_input(
                        audio=types.Blob(data=data, mime_type=f"audio/pcm;rate={SEND_SAMPLE_RATE}")
                    )
                    continue
                except TypeError:
                    self._use_audio_kw = False   # versión antigua de google-genai
            await self.session.send_realtime_input(
                media={"data": data, "mime_type": "audio/pcm"}
            )

    async def _session_watchdog(self):
        """Reconnect cleanly when Google announced it will close the session (GoAway) or the websocket died."""
        self._goaway_at = None
        while True:
            await asyncio.sleep(2)
            ga = getattr(self, "_goaway_at", None)
            if ga and time.monotonic() >= ga:
                self._goaway_at = None
                raise ConnectionResetError("Renovando la conexión con Gemini (GoAway)")
            ws = getattr(self.session, "_ws", None)
            st = getattr(ws, "state", None)
            if st is not None and getattr(st, "name", str(st)).upper() in ("CLOSED", "CLOSING"):
                raise ConnectionResetError("El websocket de Gemini está cerrado")
            if getattr(ws, "closed", False) is True:
                raise ConnectionResetError("El websocket de Gemini está cerrado")

    async def _loop_beat(self):
        while True:
            cs = getattr(self, "_connecting_since", None)
            if cs is None or time.monotonic() - cs < 120:
                _JARVIS_LOOP_BEAT.t = time.monotonic()
            await asyncio.sleep(5)

    async def _keepalive(self):
        """Gemini closes the session after ~a minute without audio (wake-word standby, muted mic).
        Send a tiny bit of silence now and then so the connection stays open."""
        silence = b"\x00\x00" * CHUNK_SIZE
        self._last_send = time.monotonic()
        while True:
            t0 = time.monotonic()
            await asyncio.sleep(10)
            lag = time.monotonic() - t0 - 10
            if lag > 3:      # something blocked ZAR's event loop: Gemini's ping can time out
                print(f"[JARVIS] Event loop blocked for {lag:.1f}s")
            if time.monotonic() - getattr(self, "_last_send", 0.0) > 15:
                try:
                    self.out_queue.put_nowait(silence)
                except asyncio.QueueFull:
                    pass

    def _queue_mic(self, loop, data: bytes):
        """Envía audio del micro a la cola desde el hilo de sounddevice, de forma segura."""
        def _put():
            try:
                self.out_queue.put_nowait(data)
            except asyncio.QueueFull:
                pass
        loop.call_soon_threadsafe(_put)

    async def _listen_audio(self):
        print("[ZAR] Mic started")
        loop = asyncio.get_running_loop()

        def callback(indata, frames, time_info, status):
            # Nunca dejar que un error salga de aquí: en Windows saca una ventana de error que
            # BLOQUEA el micrófono hasta pulsar Aceptar (y entonces ZAR deja de oír).
            try:
                _callback(indata, frames, time_info, status)
            except Exception as e:
                now_e = time.monotonic()
                if now_e - getattr(self, "_cb_err_t", 0.0) > 30:
                    self._cb_err_t = now_e
                    print(f"[ZAR] Error en el micrófono (ignorado): {e!r}")

        def _callback(indata, frames, time_info, status):
            if self.ui.muted:
                return
            with self._speaking_lock:
                jarvis_speaking = self._is_speaking

            raw_in = indata          # dictation gets the untouched audio (it has its own level detection)
            # Auto gain: learns how loud your voice reaches the mic and brings it up, so you don't have to shout
            if MIC_AUTO_GAIN:
                r = float(np.sqrt(np.mean(indata[:, 0].astype(np.float32) ** 2)))
                if not jarvis_speaking:
                    if r < self._noise_rms:
                        self._noise_rms = 0.9 * self._noise_rms + 0.1 * r
                    else:
                        self._noise_rms = min(self._noise_rms * 1.002, 2000.0)
                    if r > max(self._noise_rms * 3.0, 120.0):              # someone is talking
                        self._speech_rms = 0.95 * self._speech_rms + 0.05 * r
                g = min(MIC_GAIN_MAX, max(1.0, MIC_TARGET_RMS / max(self._speech_rms, 1.0)))
                if g > 1.05:
                    indata = np.clip(indata.astype(np.float32) * g, -32768, 32767).astype(np.int16)
            data = indata.tobytes()

            if self._hud is not None:
                lvl = float(np.sqrt(np.mean(indata[:, 0].astype(np.float32) ** 2))) / 6000
                self._hud.set_level("in", 0.0 if jarvis_speaking else lvl)

            # Dictado: mientras está activo, tu voz va al PDF y no a la conversación
            dict_mod = sys.modules.get("actions.voice_dictation")
            is_dict = getattr(dict_mod, "is_active", None)      # puede estar a medio importar
            if is_dict is not None and is_dict():
                if not jarvis_speaking:
                    dict_mod.feed(raw_in.copy())
                return

            # Registro de una voz nueva: el audio va solo al registro
            if self._vid is not None and self._vid.is_enrolling():
                if not jarvis_speaking:
                    self._vid.feed(indata.copy())
                return

            # Palabra de activación: en espera, solo el detector local oye el micro
            wake = self._wake
            if time.monotonic() - getattr(self, "_always_t", 0) > 5:      # «Siempre escuchando» (Personalizar)
                self._always_t = time.monotonic()
                self._always = _desk_cfg().get("listen", "name") == "always"
            if self._always and self._standby:
                self._standby = False
                if self._hud is not None:
                    self._hud.set_standby(False)
            if wake is not None and wake.ready and not wake.failed and not jarvis_speaking and not self._always:
                now_m = time.monotonic()
                if now_m > self._awake_until:
                    if not self._standby:
                        self._standby = True
                        if self._hud is not None:
                            self._hud.set_standby(True)
                        self._queue_mic(loop, b"")          # fin de audio: Gemini cierra lo pendiente
                    self._ring.append(data)
                    keep = int(WAKE_PREROLL_S * SEND_SAMPLE_RATE / CHUNK_SIZE)
                    if len(self._ring) > keep:
                        del self._ring[:-keep]
                    # Only wake the local recogniser when there is sound: in silence it was decoding non-stop (CPU + heat)
                    rw = float(np.sqrt(np.mean(indata[:, 0].astype(np.float32) ** 2)))
                    if rw > max(self._noise_rms * 2.5, 90.0):
                        if getattr(self, "_wake_hot", 0) <= 0:
                            for prev in self._ring[-4:-1]:          # the start of the word (~0.2 s before)
                                wake.feed(np.frombuffer(prev, dtype=np.int16).reshape(-1, 1))
                        self._wake_hot = 25                         # keep listening ~1.5 s after the sound stops
                    if getattr(self, "_wake_hot", 0) > 0:
                        self._wake_hot -= 1
                        wake.feed(indata.copy())
                    return
                rms_now = float(np.sqrt(np.mean(indata[:, 0].astype(np.float32) ** 2)))
                if rms_now > 900:                            # sigues hablando: seguir atento
                    self._awake_until = now_m + AWAKE_WINDOW_S

            if not jarvis_speaking:
                if time.monotonic() < self._hold_watch or time.monotonic() < getattr(self, "_story_listen_until", 0):
                    smp = (raw_in if MIC_AUTO_GAIN else indata)[:, 0].astype(np.float32)
                    lv = float(np.sqrt(np.mean(smp * smp))) if smp.size else 0.0
                    try:                                   # the local detector also hears what you say now
                        self._talk_q.put_nowait((indata[:, 0].astype(np.int16).tobytes(), lv))
                    except Exception:
                        pass
                    # ZAR is silent now: any voice clearly above the room noise is you (relative to YOUR normal level)
                    if lv > max(self._noise_rms * 3.0, min(self._speech_rms * 0.2, 250.0), 60.0):
                        self._hold_voice += 1
                        if self._hold_voice >= 6:          # you're still talking: keep listening a bit longer
                            self._hold_watch = max(self._hold_watch, time.monotonic() + 1.0)
                self._loud_frames = 0
                self._prebuffer.clear()
                if self._vid is not None:
                    self._vid.feed(indata.copy())       # ¿quién habla?
                self._queue_mic(loop, data)
                return

            if not BARGE_IN:
                return

            # what you say while ZAR talks also goes to a local recogniser (see _talk_worker)
            self._speak_ring.append(data)
            if len(self._speak_ring) > 24:
                del self._speak_ring[:-24]
            if time.monotonic() >= self._barge_until:
                try:
                    smp = (raw_in if MIC_AUTO_GAIN else indata)[:, 0].astype(np.float32)
                    lv = float(np.sqrt(np.mean(smp * smp))) if smp.size else 0.0
                    self._talk_q.put_nowait((indata[:, 0].astype(np.int16).tobytes(), lv))
                except Exception:
                    pass

            # ZAR está hablando: solo dejamos pasar tu voz si suena claramente
            # por encima de su propio eco, para que pueda interrumpirse sin cortarse solo.
            now = time.monotonic()
            if now < self._barge_until:
                self._queue_mic(loop, data)
                return

            samples = (raw_in if MIC_AUTO_GAIN else indata)[:, 0].astype(np.float32)
            rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
            # Echo model: how loud ZAR is RIGHT NOW (last ~0.5 s of what the speakers played) × how much of it reaches
            # the mic. In the gaps between ZAR's words its echo is small, so your voice gets through easily.
            outs = [lv for (tt, lv) in list(self._out_levels) if now - tt < 0.5]
            out_now = max(outs) if outs else 0.0
            warm = time.monotonic() - getattr(self, "_speak_t0", 0.0) < 0.6
            echo_now = self._echo_gain * out_now if self._echo_gain > 0 else self._echo_rms
            # threshold always relative to what the mic picks up of ZAR right now (its echo) and to YOUR normal voice
            # (while ZAR talks Windows turns your voice down to about a third, so a fixed high number never works)
            threshold = max(60.0, self._spk_floor * 6.0, echo_now * BARGE_IN_VOICE_RATIO,
                            min(self._speech_rms * 0.15, 150.0)) * (1.5 if warm else 1.0)
            if self._echo_gain <= 0:
                threshold = max(threshold, 300.0)          # first seconds: the echo isn't learnt yet
            self._cur_thr = threshold
            self._vmax = max(getattr(self, "_vmax", 0.0), rms)

            self._loud_win = (getattr(self, "_loud_win", []) + [rms > threshold])[-10:]
            if rms > threshold or (sum(self._loud_win) >= BARGE_IN_FRAMES and self._loud_frames > 0):
                self._loud_frames = sum(self._loud_win)
                self._prebuffer.append(data)
                if self._loud_frames >= BARGE_IN_FRAMES:
                    self._barge_until = now + BARGE_IN_HOLD_S
                    for chunk in self._prebuffer:
                        self._queue_mic(loop, chunk)
                    self._prebuffer.clear()
                    self._loud_frames = 0
                    # stop talking right away (don't wait for Gemini) and drop the rest of that answer
                    self._cut_until = now + 8.0
                    loop.call_soon_threadsafe(self._on_barge_in)
                    self._loud_win = []
                    self._vlog(f"interrupción por volumen (voz {rms:.0f} > umbral {threshold:.0f})")
            else:
                self._loud_frames = 0
                self._prebuffer.clear()
                # Aprende cuánto se oye a sí mismo por los altavoces
                self._echo_rms = 0.9 * self._echo_rms + 0.1 * rms
                self._spk_floor = 0.98 * self._spk_floor + 0.02 * rms     # mic level while ZAR talks and you don't
                if out_now > 400:
                    g = min(rms / out_now, 3.0)
                    self._echo_gain = g if self._echo_gain <= 0 else 0.95 * self._echo_gain + 0.05 * g
                elif out_now < 50:
                    self._bg_rms = 0.95 * self._bg_rms + 0.05 * rms
                if now - self._vlog_t > 4:              # diagnostics while ZAR talks (memory/voice_log.txt)
                    self._vlog_t = now
                    self._vlog(f"hablando: micro máx {self._vmax:.0f} · suelo {self._spk_floor:.0f} · eco estimado {self._echo_gain * out_now:.0f} · "
                               f"umbral {threshold:.0f} · tu voz normal {self._speech_rms:.0f} · detector {'sí' if self._talk_ready else 'no'}")
                    self._vmax = 0.0

        try:
            with sd.InputStream(
                samplerate=SEND_SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=CHUNK_SIZE,
                callback=callback,
            ):
                print("[ZAR] Mic stream open")
                while True:
                    await asyncio.sleep(0.1)
        except Exception as e:
            print(f"[ZAR] Mic error: {e}")
            raise

    def _talk_worker(self):
        """While ZAR talks: a local recogniser listens to the mic. Its own voice comes back as the words it is saying,
        so words that ZAR did NOT just say (or its name) mean someone is talking to it → stop and listen."""
        import difflib
        import unicodedata

        def norm(x):
            x = "".join(c for c in unicodedata.normalize("NFD", x.lower()) if unicodedata.category(c) != "Mn")
            return re.findall(r"[a-zñ]{2,}", x)
        rec, model_ok, last_reset = None, False, 0.0
        loud: list[float] = []
        seen = ""
        while True:
            try:
                pcm, lv = self._talk_q.get(timeout=0.5)
            except queue.Empty:
                if rec is not None and time.monotonic() - last_reset > 1.0:
                    try:
                        rec.Reset()
                    except Exception:
                        pass
                    seen, loud, last_reset = "", [], time.monotonic()
                continue
            if rec is None:
                w = self._wake
                mdl = getattr(getattr(w, "spotter", None), "model", None) if w is not None else None
                if mdl is None and (w is None or getattr(w, "failed", False)) and not getattr(self, "_own_model_tried", False):
                    self._own_model_tried = True
                    try:
                        import vosk
                        vosk.SetLogLevel(-1)
                        self._own_vosk = vosk.Model(lang="es")
                    except Exception as e:
                        self._vlog(f"detector por palabras NO disponible: {e}")
                mdl = mdl or getattr(self, "_own_vosk", None)
                if mdl is None:
                    continue
                try:
                    import vosk
                    rec = vosk.KaldiRecognizer(mdl, SEND_SAMPLE_RATE)
                    self._talk_ready = True
                    self._vlog("detector por palabras listo")
                except Exception as e:
                    self._vlog(f"detector por palabras NO disponible: {e}")
                    self._talk_q = queue.Queue(maxsize=1)
                    return
            loud = (loud + [lv])[-12:]
            try:
                if rec.AcceptWaveform(pcm):
                    txt = json.loads(rec.Result()).get("text", "")
                    final = True
                else:
                    txt = json.loads(rec.PartialResult()).get("partial", "")
                    final = False
            except Exception:
                continue
            if not txt or txt == seen:
                continue
            seen = "" if final else txt
            if final:
                self._vlog(f"el detector oye: «{txt[:80]}»")
            if not self._is_speaking:
                if final and self._loop is not None:
                    self._local_heard_t = time.monotonic()
                    self._loop.call_soon_threadsafe(self._story_command, txt, "detector local")
                continue
            words = norm(txt)
            if not words:
                continue
            mine = set(norm(self._turn_text + " " + self._prev_text))
            novel = [w for w in words[-6:] if w not in mine and not difflib.get_close_matches(w, mine, n=1, cutoff=0.72)]
            name = bool(re.search(r"\b(zar|sar|zara|sara|tsar|czar)\b", " ".join(words))) and time.monotonic() - self._said_name_t > 3
            outs = [l for (tt, l) in list(self._out_levels) if time.monotonic() - tt < 0.5]
            out_now = max(outs) if outs else 0.0
            echo = self._echo_gain * out_now if self._echo_gain > 0 else self._echo_rms
            voiced = sum(1 for l in loud if l > max(self._cur_thr * 0.7, echo * 1.3, 50.0))
            cmd = [w for w in novel if w in ("pausa", "pausala", "espera", "stop", "calla", "callate", "repite", "repiteme",
                                             "oye", "perdona", "pregunta", "sigue", "alto")]
            if name or (cmd and voiced >= 2) or (len(novel) >= 2 and voiced >= 3):
                why = "tu nombre" if name else (f"orden: {cmd[0]}" if cmd else f"palabras nuevas: {' '.join(novel[:4])}")
                self._vlog(f"te oigo hablar mientras hablo ({why}): me callo")
                try:
                    rec.Reset()
                except Exception:
                    pass
                seen, loud = "", []
                if self._loop is not None:
                    self._loop.call_soon_threadsafe(self._barge_from_words)
                    self._loop.call_soon_threadsafe(self._story_command, txt, "detector local")

    def _barge_from_words(self):
        if time.monotonic() < self._barge_until or not self._is_speaking:
            return
        now = time.monotonic()
        self._barge_until = now + BARGE_IN_HOLD_S + 1.0
        for chunk in self._speak_ring[-18:]:                 # the start of what you said (~1 s)
            self._queue_mic(self._loop, chunk)
        self._speak_ring = []
        self._cut_until = now + 8.0
        self._on_barge_in()

    def _vlog(self, msg: str):
        print(f"[ZAR] Voz: {msg}")
        try:
            lf = Path(__file__).resolve().parent / "memory" / "voice_log.txt"
            lf.parent.mkdir(parents=True, exist_ok=True)
            if lf.exists() and lf.stat().st_size > 400_000:
                lf.write_text("", encoding="utf-8")
            with lf.open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%H:%M:%S}  {msg}\n")
        except Exception:
            pass

    def _on_barge_in(self):
        """You spoke over ZAR: stop at once; if it turns out you said nothing, carry on where it stopped."""
        rx, played = max(1, self._turn_rx), self._turn_play
        text = self._turn_text or ""
        said = text[:int(len(text) * min(1.0, played / rx))]
        said = said[:said.rfind(" ")] if " " in said[-30:] else said
        if study_mod is not None:
            study_mod.LAST_HEARD = said
            study_mod.LAST_FRAC = min(1.0, played / rx)
        if self._reader is not None and self._reader.active and not self._reader.paused:
            self._reader.pause("barge")
        held = []
        while not self.audio_in_queue.empty():
            try:
                held.append(self.audio_in_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        self._held, self._holding, self._held_done = held, True, False
        self._flush_playback()
        t0 = time.monotonic()
        self._hold_voice, self._hold_watch = 0, t0 + RESUME_AFTER_S + 0.5
        self._vlog(f"me callo (oído: …{said[-60:]})")
        if self._resume_task and not self._resume_task.done():
            self._resume_task.cancel()
        self._resume_task = asyncio.ensure_future(self._resume_if_silent(t0, said, text))

    _NUM = {"uno": 1, "una": 1, "primer": 1, "primero": 1, "dos": 2, "segundo": 2, "tres": 3, "tercer": 3, "tercero": 3,
            "cuatro": 4, "cuarto": 4, "cinco": 5, "quinto": 5, "seis": 6, "sexto": 6, "siete": 7, "septimo": 7, "ocho": 8,
            "octavo": 8, "nueve": 9, "noveno": 9, "diez": 10, "decimo": 10, "once": 11, "doce": 12, "trece": 13, "catorce": 14,
            "quince": 15, "dieciseis": 16, "diecisiete": 17, "dieciocho": 18, "diecinueve": 19, "veinte": 20,
            "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
            "eleven": 11, "twelve": 12}

    def _story_command(self, text: str, src: str):
        """Story orders are obeyed by ZAR itself (not left to Gemini, which sometimes ignored them):
        «(léeme / ve al / desde el) capítulo 8», «pausa / para / espera», «sigue», «empieza de cero»."""
        if study_mod is None or not text or time.monotonic() - getattr(self, "_story_active_t", 0) > 3600:
            return
        import unicodedata
        x = "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")
        x = x[-160:]
        cmd = None
        if re.search(r"\b(?:examen|exam|test|quiz|resumen|summary|tarjetas|flashcards|plan|preguntas|preguntame|pregunta|"
                     r"explica|explicame|que es|que significa|abre|abreme|guarda|traduce)\b", x):
            return                                        # another request (exam of chapter 3, explain…): Gemini handles it
        m = re.search(r"\b(?:capitulo|chapter|capi)\s+(?:numero\s+)?(\d{1,2}|[a-z]+)\b", x)
        if m and not (len(x.split()) <= 4 or re.search(
                r"\b(?:lee|leeme|leer|cuentame|contar|narra|empieza|empiezame|ve al|vete al|vamos al|pasa al|pasate al|salta al|"
                r"desde|vuelve|pon|ponme|read|tell|go|start)\b", x)):
            m = None
        if m:
            n = int(m.group(1)) if m.group(1).isdigit() else self._NUM.get(m.group(1))
            if n:
                cmd = ("story_chapter", n)
        if cmd is None and re.search(r"\b(?:siguiente capitulo|next chapter|pasa al siguiente)\b", x):
            cmd = ("story_next", None)
        elif cmd is None and re.search(r"\b(?:empieza|empezar|empiezalo|cuentala|leela|vuelve)\b.*\b(?:de cero|desde el principio|desde el inicio|del principio)\b|\bdesde cero\b", x):
            cmd = ("story_restart", None)
        elif cmd is None and len(x.split()) <= 5 and re.search(
                r"^\W*(?:oye\s+|zar\s+|vale\s+|venga\s+|eh\s+)?(?:pausa|pausala|para(?!\s+(?:que|el|la|los|las|mi|ti|ser|cuando|eso|esto))"
                r"|parate|espera|calla|callate|stop|alto)\b", x):
            cmd = ("pause", None)
        elif cmd is None and re.search(r"^\W*(?:sigue|siguele|continua|continuala|dale|venga sigue|vale sigue|go on|continue)\b", x.strip()):
            cmd = ("story_resume", None)
        if cmd is not None and self._is_speaking:
            # ZAR's own voice can come back through the mic: an «order» that ZAR itself just said is not an order
            own = "".join(c for c in unicodedata.normalize("NFD", (self._turn_text + " " + self._prev_text).lower())
                          if unicodedata.category(c) != "Mn")
            frag = (m.group(0) if (m and cmd[0] == "story_chapter") else x.strip()[:40])
            if frag and frag in own:
                return
        if cmd is None:
            if getattr(self, "_story_paused", False) and len(x.split()) >= 3 and src == "transcripción":
                self._story_paused = False                # in the pause they ask something: let Gemini answer
                self._story_listen_until = 0.0
            return
        key = f"{cmd[0]}{cmd[1]}"
        if key == getattr(self, "_story_cmd_key", "") and time.monotonic() - getattr(self, "_story_cmd_t", 0) < 8:
            return                                        # same order heard twice (detector + transcription)
        self._story_cmd_key, self._story_cmd_t = key, time.monotonic()
        self._vlog(f"orden de historia ({src}): {cmd[0]}{' ' + str(cmd[1]) if cmd[1] else ''}")
        self._story_on = False
        if self._resume_task and not self._resume_task.done():
            self._resume_task.cancel()
        self._held, self._holding = [], False
        if self._is_speaking or self._turn_rx > 0:
            self._drop_old = True                         # what it was saying right now: stop (until that answer ends)
        self._flush_playback()
        rd = self._reader
        if cmd[0] == "pause" and rd is not None and rd.active:
            rd.pause("explicit")
            self._sync_read_position()
        if cmd[0] == "story_resume" and rd is not None and rd.active and rd.paused:
            rd.resume()
            self._reading_quiet = True
            self._story_paused = False
            return
        if cmd[0] != "pause" and rd is not None and rd.active:
            self._sync_read_position()
        if cmd[0] == "pause":
            self._story_paused = True                     # only stops ZAR from going on with the next chapter by itself
            self._story_listen_until = time.monotonic() + 120      # keep the local detector listening for «sigue»
            return
        self._story_paused = False
        asyncio.ensure_future(self._story_do(cmd[0], cmd[1]))

    async def _story_do(self, action: str, chapter):
        a = {"action": action}
        if chapter:
            a["chapter"] = chapter
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, lambda: study_mod.study_tool(a, player=self.ui, speak=self.speak))
        await asyncio.sleep(0.6)
        self._drop_old = False
        self._cut_until = 0.0
        if "NARRA AHORA" in str(result) and self._start_reading():
            return
        if "NARRA AHORA" in str(result):
            self._story_on, self._story_since, self._story_active_t = True, time.monotonic(), time.monotonic()
        self.speak("[SISTEMA — no leas esto en voz alta] El usuario lo acaba de pedir y ya está hecho: empieza YA, sin "
                   "preguntar ni llamar a herramientas.\n\n" + str(result))

    _READING_MSG = ("ZAR ya lo está leyendo en voz alta con su voz de lectura, palabra por palabra. Tú NO digas nada (ni «vale», "
                    "ni comentarios): quédate en silencio hasta que el usuario te hable. Si te pregunta algo, contesta breve.")

    def _reader_busy(self) -> bool:
        rd = self._reader
        return bool(self._reading_quiet and rd is not None and rd.active and not rd.paused)

    def _start_reading(self) -> bool:
        """study handed out a chapter: the reading voice reads it WORD FOR WORD (Gemini only for questions).
        False → no reading voice here: Gemini reads it as before."""
        if (reader_mod is None or study_mod is None or not reader_mod.available()
                or time.monotonic() < getattr(self, "_reader_off_until", 0)):
            return False
        plan = study_mod.reading_plan()
        if not plan or not plan["paras"]:
            return False
        es = plan["lang"] != "en"
        paras = plan["paras"][plan["p0"]:]
        head = [(f"Capítulo {plan['i'] + 1}. " if es else f"Chapter {plan['i'] + 1}. ") + plan["title"]] if plan["p0"] == 0 else []
        tail = [("Claves del capítulo: " if es else "Key points: ") + ". ".join(plan["keys"])] if plan["keys"] else []
        self._read_map = (plan["p0"], len(head), len(paras))
        self._reading_kind = "story"
        if self._reader is None:
            self._reader = reader_mod.Reader(put=lambda b: self.audio_in_queue.put_nowait(b),
                                             queue_empty=lambda: self.audio_in_queue.empty(),
                                             log_fn=lambda m: self._vlog("lectura: " + m),
                                             on_text=self._reader_text)
        self._story_on = False
        self._story_paused = False
        self._story_active_t = time.monotonic()
        self._reading_quiet = True
        self._drop_old = False
        self._reader.start(reader_mod.units(head + paras + tail), plan["lang"], on_end=self._reading_ended)
        self._vlog(f"lectura: capítulo {plan['i'] + 1} desde el párrafo {plan['p0'] + 1}, con la voz de lectura")
        return True

    def _start_doc_reading(self) -> bool:
        """Read a whole document word for word with the reading voice."""
        if reader_mod is None or study_mod is None or not reader_mod.available():
            return False
        plan = study_mod.doc_plan()
        if not plan or not plan.get("paras"):
            return False
        if self._reader is None:
            self._reader = reader_mod.Reader(put=lambda b: self.audio_in_queue.put_nowait(b),
                                             queue_empty=lambda: self.audio_in_queue.empty(),
                                             log_fn=lambda m: self._vlog("lectura: " + m),
                                             on_text=self._reader_text)
        self._reading_kind, self._doc_start = "doc", int(plan.get("start", 0))
        self._story_on = self._story_paused = False
        self._story_active_t = time.monotonic()          # «pausa / sigue» work while reading
        self._reading_quiet, self._drop_old = True, False
        self._reader.start(reader_mod.units(plan["paras"][self._doc_start:]), plan.get("lang", "es"), on_end=self._doc_read_ended)
        self._vlog(f"lectura: documento desde el párrafo {self._doc_start + 1}")
        return True

    def _doc_read_ended(self, failed: bool, at: int):
        self._reading_quiet = False
        if self._turn_done_event:
            self._turn_done_event.set()
        self._sync_read_position()
        if failed:
            self.speak("[SISTEMA — no leas esto en voz alta] No hay voz de lectura ahora (sin internet o sin voces). Díselo en una "
                       "frase y ofrécele contárselo en modo cotilleo completo.")
        else:
            self.speak("[SISTEMA — no leas esto en voz alta] Has terminado de leer el documento entero. Díselo en una frase y "
                       "ofrécele un test rápido o la versión cotilleo.")

    def _reader_text(self, text: str):
        """What the reading voice is saying now: lets the echo filters tell its words from yours."""
        self._prev_text = self._turn_text
        self._turn_text = text

    def _sync_read_position(self):
        """Tell study which paragraph the reading voice is on (so «repite / atrás / sigue» start there)."""
        rd, m = self._reader, getattr(self, "_read_map", None)
        if getattr(self, "_reading_kind", "story") == "doc":
            if rd is not None and study_mod is not None:
                study_mod.set_doc_position(getattr(self, "_doc_start", 0) + rd.paragraph())
            return
        if rd is None or not m or study_mod is None:
            return
        p0, nhead, n = m
        para = p0 + min(max(0, rd.paragraph() - nhead), max(0, n - 1))
        study_mod.LAST_FRAC = 0.0
        study_mod.set_read_position(para)

    def _reading_ended(self, failed: bool, at: int):
        self._reading_quiet = False
        if self._turn_done_event:
            self._turn_done_event.set()
        if failed:
            # no reading voice works here (no internet for it / no voice): Gemini reads, as before
            self._reader_off_until = time.monotonic() + 600
            self._sync_read_position()
            self._vlog("lectura: sin voz de lectura → lee Gemini")
            res = study_mod.study_tool({"action": "story_resume"}, player=self.ui, speak=self.speak)
            if "NARRA AHORA" in str(res):
                self._story_on, self._story_since = True, time.monotonic()
                self.speak("[SISTEMA — no leas esto en voz alta] Lee el texto PALABRA POR PALABRA, sin resumir.\n\n" + str(res))
            return
        self._vlog("lectura: capítulo terminado")
        asyncio.ensure_future(self._story_autonext(time.monotonic(), ""))

    async def _reader_resume_later(self, t_answer: float):
        """After Gemini answered your question, the reading voice goes on if you say nothing more."""
        await asyncio.sleep(2.5)
        rd = self._reader
        while self._is_speaking:
            await asyncio.sleep(0.3)
        if (rd is None or not rd.active or not rd.paused or rd.reason not in ("user", "barge")
                or getattr(self, "_last_user_text_t", 0) > t_answer or getattr(self, "_local_heard_t", 0) > t_answer):
            return
        self._vlog("lectura: sigo leyendo tras tu pregunta")
        rd.resume()
        self._reading_quiet = True

    async def _story_autonext(self, t_end: float, said: str = ""):
        """ZAR stopped reading. If it stopped in the MIDDLE of the chapter (e.g. after a question in the text) it carries
        on at once from the next paragraph; at the end of the chapter it goes on with the next one. Unless the user speaks."""
        reached, sent, total = (study_mod.story_progress(said) if (study_mod and said) else (0, 0, 0))
        n_sent = len(study_mod._sentences(study_mod._cur_chapter_paras()[2][reached])) if total else 0
        mid = total > 0 and (reached < total - 1 or sent < n_sent - 1)
        await asyncio.sleep(STORY_MIDGAP_S if mid else STORY_AUTONEXT_S)
        while True:
            with self._speaking_lock:
                busy = self._is_speaking
            if not busy:
                break
            await asyncio.sleep(0.5)
        if (getattr(self, "_last_user_text_t", 0) > t_end or getattr(self, "_story_on", False) or getattr(self, "_story_paused", False)
                or getattr(self, "_local_heard_t", 0) > t_end or getattr(self, "_story_cmd_t", 0) > t_end
                or getattr(self, "_holding", False) or self.ui.muted or not self.session):
            return                                   # they spoke, or another chapter is already on its way
        loop = asyncio.get_event_loop()
        if mid:
            self._vlog(f"historia: se paró a mitad del capítulo (párrafo {reached + 1} de {total}) → sigo leyendo")
            result = await loop.run_in_executor(None, lambda: study_mod.continue_reading(reached, sent))
            if "NARRA AHORA" in str(result) and self._start_reading():
                return
            if "NARRA AHORA" in str(result):
                self._story_on, self._story_since = True, time.monotonic()
                self.speak("[SISTEMA — no leas esto en voz alta] No te pares en las preguntas del texto: sigue leyendo.\n\n" + str(result))
            return
        self._vlog("historia: final del capítulo → sigo con el siguiente")
        result = await loop.run_in_executor(None, lambda: study_mod.study_tool({"action": "story_next"}, player=self.ui, speak=self.speak))
        if "NARRA AHORA" in str(result) and self._start_reading():
            return
        if "NARRA AHORA" not in str(result):
            self._reading_quiet = False
            if "todos los capítulos" in str(result):  # the story is over: say so instead of going quiet
                self.speak("[SISTEMA — no leas esto en voz alta] Se ha terminado la historia (era el último capítulo). Díselo "
                           "con gracia en una o dos frases y ofrécele un test o un examen oral rápido para comprobar lo que recuerda.")
            return
        self._story_on, self._story_since = True, time.monotonic()
        self.speak("[SISTEMA — no leas esto en voz alta] El usuario no ha contestado: sigue directamente con el siguiente capítulo "
                   "(sin comentarios: lee el título y el texto tal cual).\n\n" + str(result))

    async def _resume_if_silent(self, t0: float, said: str, full: str):
        await asyncio.sleep(RESUME_AFTER_S)
        while time.monotonic() < self._barge_until:          # mic still open for you
            await asyncio.sleep(0.3)
        await asyncio.sleep(1.0)
        held, self._held, self._holding = self._held, [], False
        spoke = (self._last_user_text_t > t0 or self._hold_voice >= 6 or getattr(self, "_local_heard_t", 0) > t0
                 or getattr(self, "_story_cmd_t", 0) > t0)
        self._vlog(f"tras callarme (umbral de voz {max(self._noise_rms * 3.0, min(self._speech_rms * 0.2, 250.0), 60.0):.0f}): transcripción={'sí' if self._last_user_text_t > t0 else 'no'} · tramos de voz={self._hold_voice} "
                   f"· Gemini cortó={'sí' if self._srv_cut_t >= t0 else 'no'} → {'te escucho' if spoke else 'sigo'}")
        reading = self._reader is not None and self._reader.active
        if spoke and self._srv_cut_t < t0 and not reading:
            self._drop_old = True       # Gemini didn't notice you: drop the rest of the old answer until it ends
        if spoke and self._reader is not None and self._reader.active and self._reader.paused:
            self._reader.reason = "user"
            self._reading_quiet = False                       # Gemini answers what you said
        if spoke or not self.session:
            if self._held_done:
                self._turn_rx = self._turn_play = 0
                self._turn_text = ""
            return                                            # you did say something: Gemini answers that
        print("[ZAR] No has dicho nada tras cortarme: sigo donde lo dejé")
        self._cut_until = 0.0
        rd = self._reader
        if rd is not None and rd.active and rd.paused and rd.reason == "barge":
            rd.resume()                                       # the reading voice goes on (repeats the cut sentence)
            self._reading_quiet = True
            return
        if held and self._srv_cut_t < t0:
            # Gemini never stopped: just play the rest of the answer from the exact point it was cut
            for ch in held:
                self.audio_in_queue.put_nowait(ch)
            if self._held_done and self._turn_done_event:
                self._turn_done_event.set()
            return
        tail = said[-350:]
        if not tail.strip():
            return
        try:
            await self.session.send_client_content(
                turns={"role": "user", "parts": [{"text":
                    "[SISTEMA — no lo menciones ni pidas perdón] Te has callado porque pareció que te hablaban, pero no han dicho "
                    "nada. Sigue EXACTAMENTE donde lo dejaste, con el mismo tono, sin repetir lo ya dicho y sin resumir. "
                    f"Lo último que llegaste a decir fue: «…{tail}». Continúa desde ahí."}]},
                turn_complete=True)
        except Exception as e:
            print(f"[ZAR] No pude reanudar: {e}")

    def _flush_playback(self):
        """Corta en seco lo que ZAR estaba diciendo."""
        if getattr(self, "_stretch", None) is not None:
            self._stretch.reset()
        while not self.audio_in_queue.empty():
            try:
                self.audio_in_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.set_speaking(False)

    async def _handle_tool_call(self, tool_call, session):
        """Ejecuta herramientas en paralelo sin bloquear el audio ni las interrupciones."""
        try:
            fn_responses = await asyncio.gather(
                *(self._execute_tool(fc) for fc in tool_call.function_calls)
            )
            if session is self.session:
                await session.send_tool_response(function_responses=list(fn_responses))
            else:
                print("[ZAR] Resultado de herramienta descartado: la sesión se renovó")
        except Exception as e:
            print(f"[ZAR] Error enviando resultado de herramienta: {e}")

    async def _receive_audio(self):
        print("[JARVIS] Recv started")
        out_buf, in_buf = [], []
        session = self.session
        tool_tasks: set[asyncio.Task] = set()

        try:
            while True:
                got = 0
                async for response in session.receive():
                    got += 1
                    self._last_recv = time.monotonic()

                    if response.data:
                        if self._turn_done_event and self._turn_done_event.is_set():
                            self._turn_done_event.clear()
                        # Trozos de ~100 ms: así una interrupción corta el audio al instante
                        data = response.data
                        self._turn_rx += len(data)
                        step = RECEIVE_SAMPLE_RATE // 10 * 2
                        if self._holding:
                            # you cut in: keep the rest of the answer in case you said nothing
                            for i in range(0, len(data), step):
                                self._held.append(data[i:i + step])
                            data = b""
                        elif self._drop_old or time.monotonic() < self._cut_until or self._reader_busy():
                            data = b""            # the answer you interrupted: don't play the rest
                        for i in range(0, len(data), step):
                            self.audio_in_queue.put_nowait(data[i:i + step])

                    # Memoria de sesión: guardamos el código para reanudar si se corta
                    su = getattr(response, "session_resumption_update", None)
                    if su and su.resumable and su.new_handle:
                        self._resume_handle = su.new_handle

                    ga = getattr(response, "go_away", None)
                    if ga:
                        print(f"[ZAR] Gemini renovará la conexión en {ga.time_left}; se reanudará sin perder el hilo")
                        secs = 30.0
                        try:
                            tl = ga.time_left
                            if hasattr(tl, "total_seconds"):
                                secs = float(tl.total_seconds())
                            else:
                                mm = re.search(r"[\d.]+", str(tl))
                                if mm:
                                    secs = float(mm.group())
                        except Exception:
                            pass
                        self._goaway_at = time.monotonic() + max(1.0, min(secs, 120.0) - 8.0)

                    if response.server_content:
                        sc = response.server_content

                        if getattr(sc, "interrupted", False):
                            self._drop_old = False
                            self._srv_cut_t = time.monotonic()
                            self._held = []
                            self._cut_until = 0.0
                            self._flush_playback()
                            self._turn_rx = self._turn_play = 0
                            self._turn_text = ""
                            if out_buf:
                                said = _join_transcript(out_buf)
                                self.ui.write_log(f"ZAR: {said} …")
                                out_buf = []

                        if sc.output_transcription and sc.output_transcription.text:
                            txt = _clean_transcript(sc.output_transcription.text)
                            if txt:
                                out_buf.append(txt)
                                self._turn_text = _join_transcript(out_buf)
                                if re.search(r"\bzar\b", txt.lower()):
                                    self._said_name_t = time.monotonic()

                        if sc.input_transcription and sc.input_transcription.text:
                            txt = _clean_transcript(sc.input_transcription.text)
                            if txt:
                                in_buf.append(txt)
                                self._story_command(_join_transcript(in_buf), "transcripción")
                                rd = self._reader
                                if (rd is not None and rd.active and not rd.paused and len(re.sub(r"[^\w ]", "", txt).split()) >= 2):
                                    rd.pause("user")
                                    self._reading_quiet = False
                                    self._flush_playback()
                                if len(re.sub(r"[^\w]", "", txt)) >= 2:
                                    self._last_user_text_t = time.monotonic()
                                    if getattr(self, "_story_on", False) and time.monotonic() - getattr(self, "_story_since", 0) > 3:
                                        self._story_on = False      # they spoke (pausa, pregunta, «sí»…): the model decides

                        if sc.turn_complete:
                            self._cut_until = 0.0
                            self._drop_old = False
                            if self._holding:
                                self._held_done = True       # set again if the held rest is played
                            else:
                                self._turn_rx = self._turn_play = 0
                                self._prev_text = self._turn_text[-1500:]
                                self._turn_text = ""
                            if self._turn_done_event and not self._holding:
                                self._turn_done_event.set()
                            if getattr(self, "_speaker_note", None) and not self._holding:
                                asyncio.create_task(self._send_speaker_note(session))

                            full_in = _join_transcript(in_buf)
                            if full_in:
                                self.ui.write_log(f"You: {full_in}")
                                emit_log(f"You: {full_in}")
                                save_message("user", full_in)
                            in_buf = []

                            full_out = _join_transcript(out_buf)
                            rd = self._reader
                            if rd is not None and rd.active and rd.paused and rd.reason in ("user", "barge"):
                                asyncio.create_task(self._reader_resume_later(time.monotonic()))
                            if getattr(self, "_story_on", False) and len(full_out) > 120:
                                self._story_on = False              # this part of the chapter has been read
                                t_end = time.monotonic()
                                asyncio.create_task(self._story_autonext(t_end, full_out))
                            if full_out:
                                self.ui.write_log(f"ZAR: {full_out}")
                                emit_log(f"ZAR: {full_out}")
                                save_message("alberto", full_out)
                                tg = sys.modules.get("actions.telegram_link")
                                if tg is not None:
                                    threading.Thread(target=tg.on_alberto_text, args=(full_out,), daemon=True).start()
                                wac = sys.modules.get("actions.whatsapp_cloud")
                                if wac is not None:
                                    threading.Thread(target=wac.on_alberto_text, args=(full_out,), daemon=True).start()
                            out_buf = []

                    if response.tool_call:
                        for fc in response.tool_call.function_calls:
                            print(f"[JARVIS] {fc.name}")
                        task = asyncio.create_task(
                            self._handle_tool_call(response.tool_call, session)
                        )
                        tool_tasks.add(task)
                        task.add_done_callback(tool_tasks.discard)
                if not got:
                    raise ConnectionError("La conexión con Gemini se ha cerrado")
                await asyncio.sleep(0)
        except Exception as e:
            print(f"[JARVIS] Recv error: {e}")
            traceback.print_exc()
            raise

    async def _play_audio(self):
        print("[JARVIS] Play started")
        stream = sd.RawOutputStream(
            samplerate=RECEIVE_SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=CHUNK_SIZE,
            latency="high",            # bigger device buffer: no stutter when the network jitters
        )
        stream.start()
        from actions import voice_speed as _vs
        self._stretch = _vs.TimeStretch(RECEIVE_SAMPLE_RATE)      # a bit faster, same pitch (see voice_speed.py)
        # Jitter buffer: at the start of each answer, wait for ~0.3 s of audio before playing
        prebuffer_bytes = int(RECEIVE_SAMPLE_RATE * 2 * CHANNELS * 0.40)
        need_buffer = False
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        self.audio_in_queue.get(),
                        timeout=0.1
                    )
                except asyncio.TimeoutError:
                    need_buffer = True            # audio stopped arriving: buffer again before resuming
                    rest = self._stretch.flush() if (self._turn_done_event and self._turn_done_event.is_set()) else b""
                    if rest:
                        await asyncio.to_thread(stream.write, rest)
                    if self._hud is not None:
                        self._hud.set_level("out", 0.0)
                    if (
                        self._turn_done_event
                        and self._turn_done_event.is_set()
                        and self.audio_in_queue.empty()
                    ):
                        self.set_speaking(False)
                        self._turn_done_event.clear()
                    continue
                if not self._is_speaking:
                    self._speak_t0 = time.monotonic()
                if not self._is_speaking or need_buffer:
                    need_buffer = False
                    t_end = time.monotonic() + 0.35
                    while len(chunk) < prebuffer_bytes and time.monotonic() < t_end:
                        try:
                            chunk += await asyncio.wait_for(self.audio_in_queue.get(), timeout=0.05)
                        except asyncio.TimeoutError:
                            if self._turn_done_event and self._turn_done_event.is_set():
                                break
                self.set_speaking(True)
                n_in = len(chunk)
                try:
                    chunk = self._stretch.feed(chunk, _vs.get_speed())
                except Exception as e:
                    print(f"[ZAR] velocidad de voz: {e}")
                    self._stretch.reset()
                pcm = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
                if pcm.size:
                    step_n = max(1, RECEIVE_SAMPLE_RATE // 20)          # level every 50 ms, for the echo model
                    t_now = time.monotonic()
                    for k in range(0, pcm.size, step_n):
                        seg = pcm[k:k + step_n]
                        self._out_levels.append((t_now + k / RECEIVE_SAMPLE_RATE, float(np.sqrt(np.mean(seg * seg)))))
                    if self._hud is not None:
                        self._hud.set_level("out", float(np.sqrt(np.mean(pcm * pcm))) / 7000)
                if chunk:
                    await asyncio.to_thread(stream.write, chunk)
                self._turn_play += n_in               # counted in received audio (for «where did you stop»)
        except Exception as e:
            print(f"[JARVIS] Play error: {e}")
            raise
        finally:
            self.set_speaking(False)
            stream.stop()
            stream.close()

    def _live_model(self) -> str:
        """Voice model to use: the main one, unless Google rejected it (retired / unsupported) or it keeps failing."""
        now = time.monotonic()
        dead = getattr(self, "_dead_models", {})
        st = getattr(self, "_live_fb", None)
        if st and now < st["until"] and dead.get(st["model"], 0) < now:
            return st["model"]
        for m in [LIVE_MODEL] + LIVE_FALLBACKS:
            if dead.get(m, 0) < now:
                return m
        self._dead_models = {}
        return LIVE_MODEL

    def _note_live_error(self, e):
        subs = getattr(e, "exceptions", None)
        txt = (" ".join(str(x) for x in subs) if subs else str(e)).lower()
        cur = self._live_model()
        now = time.monotonic()
        lite = getattr(self, "_lite_models", set())
        # A config field this model doesn't accept: retry it once with a minimal setup
        if cur not in lite and any(k in txt for k in ("invalid argument", "unknown name", "invalid json", "cannot find field",
                                                       "unsupported field", "is not supported for this model")):
            lite.add(cur)
            self._lite_models = lite
            self._resume_handle = None
            print(f"[ZAR] {cur} no acepta parte de la configuración: reintento con la configuración básica")
            return
        if any(k in txt for k in ("not found", "404", "not supported", "unsupported", "invalid model", "deprecated",
                                  "no longer", "retired", "1008", "invalid argument", "unknown name", "permission")):
            self._dead_models = {**getattr(self, "_dead_models", {}), cur: now + 6 * 3600}
            self._live_fb = None
            self._resume_handle = None
            print(f"[ZAR] Google no acepta {cur} ({txt[:160]}): paso a {self._live_model()}")
            return
        if not any(k in txt for k in ("1011", "unavailable", "overloaded", "1013")):
            return
        errs = [t for t in getattr(self, "_live_errs", []) if now - t < 180] + [now]
        self._live_errs = errs
        if len(errs) >= 3:
            chain = [m for m in [LIVE_MODEL] + LIVE_FALLBACKS if getattr(self, "_dead_models", {}).get(m, 0) < now]
            if len(chain) > 1:
                nxt = chain[(chain.index(cur) + 1) % len(chain)] if cur in chain else chain[0]
                self._live_fb = {"model": nxt, "until": now + 3600}
                self._resume_handle = None
                print(f"[ZAR] Google falla con {cur}: uso {nxt} durante una hora")
            self._live_errs = []

    async def run(self):
        client = genai.Client(
            api_key=_get_api_key(),
            http_options={"api_version": "v1beta"}
        )
        self._beat_task = asyncio.create_task(self._loop_beat())
        while True:
            started = time.monotonic()
            try:
                print("[JARVIS] Connecting..." + (" (reanudando conversación)" if self._resume_handle else ""))
                self.ui.set_state("THINKING")
                config = self._build_config()
                if self._live_model() in getattr(self, "_lite_models", set()):
                    for f in ("context_window_compression", "realtime_input_config", "session_resumption",
                              "enable_affective_dialog", "proactivity", "thinking_config"):
                        try:
                            setattr(config, f, None)
                        except Exception:
                            pass
                print(f"[ZAR] Modelo de voz: {self._live_model()}")
                self._connecting_since = time.monotonic()

                async with (
                    client.aio.live.connect(model=self._live_model(), config=config) as session,
                    asyncio.TaskGroup() as tg,
                ):
                    self.session          = session
                    self._loop            = asyncio.get_event_loop()
                    self.audio_in_queue   = asyncio.Queue()
                    self.out_queue        = asyncio.Queue(maxsize=200)
                    self._turn_done_event = asyncio.Event()

                    self._connecting_since = None
                    print("[JARVIS] Connected.")
                    self.ui.set_state("LISTENING")
                    if not self._greeted:
                        self.ui.write_log("SYS: ZAR online.")
                    run_in_background(self)

                    if not self._greeted:
                        threading.Thread(target=self._deferred_start, daemon=True, name="deferred").start()
                    if GREET_ON_START and not self._greeted:
                        threading.Thread(target=self._greet, daemon=True).start()
                    self._greeted = True

                    tg.create_task(self._send_realtime())
                    tg.create_task(self._listen_audio())
                    tg.create_task(self._receive_audio())
                    tg.create_task(self._play_audio())
                    tg.create_task(self._keepalive())
                    tg.create_task(self._session_watchdog())

            except BaseException as e:
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                if isinstance(e, asyncio.CancelledError) and asyncio.current_task().cancelling():
                    raise
                print(f"[JARVIS] Error: {e!r}")
                subs = getattr(e, "exceptions", None)
                if subs:
                    print("[JARVIS] Motivo: " + " | ".join(repr(x) for x in subs))
                if "GoAway" not in repr(e) + repr(subs):
                    traceback.print_exc()
                self._note_live_error(e)
                # Si falla nada más conectar con un código de reanudación, puede estar caducado
                if self._resume_handle and time.monotonic() - started < 5:
                    print("[ZAR] El código de reanudación no vale; empiezo conversación nueva")
                    self._resume_handle = None
            self.set_speaking(False)
            self.ui.set_state("THINKING")
            print("[JARVIS] Reconnecting in 1s...")
            await asyncio.sleep(1)


_WINCTL = None
_JARVIS = None


INBOX_NAME = "Para ZAR"     # carpeta del escritorio: lo que dejes ahí, lo recibe ZAR


def _protocols_hint() -> str:
    try:
        from actions import protocols
        data = protocols.load()
        return ", ".join(sorted(k for k in data if not k.startswith("_")))
    except Exception:
        return "estudio, trading, gaming, buenas noches"


def _start_inbox_watcher(callback):
    """Vigila la carpeta «Para ZAR» del escritorio y pasa a ZAR cada archivo nuevo."""
    try:
        from actions.documents import known_folder
        inbox = known_folder("desktop") / INBOX_NAME
        inbox.mkdir(exist_ok=True)
    except Exception as e:
        print(f"[ZAR] Carpeta «{INBOX_NAME}» no disponible: {e}")
        return

    def loop():
        seen = {p.name for p in inbox.iterdir()}
        pending: dict[str, int] = {}
        while True:
            time.sleep(1.5)
            try:
                for p in inbox.iterdir():
                    if p.name in seen or not p.is_file() or p.name.startswith(("~$", ".")) \
                            or p.suffix.lower() in (".tmp", ".crdownload", ".part"):
                        continue
                    size = p.stat().st_size
                    if pending.get(p.name) == size and size > 0:     # ya terminó de copiarse
                        seen.add(p.name); pending.pop(p.name, None)
                        callback(p)
                    else:
                        pending[p.name] = size
                seen &= {p.name for p in inbox.iterdir()}             # si lo borras y lo vuelves a poner, cuenta
            except Exception:
                pass

    threading.Thread(target=loop, daemon=True, name="inbox").start()
    print(f"[ZAR] Carpeta del escritorio «{INBOX_NAME}» lista para recibir archivos")


def _start_mute_hotkey(combo: str, callback, hid: int = 1, label: str = "silenciar el micrófono"):
    """Atajo de teclado global de Windows (funciona aunque ZAR no tenga el foco)."""
    if os.name != "nt":          # global hotkeys use the Windows API; on Mac use the tray/wallpaper buttons
        return

    if not combo or os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    mods_map = {"ctrl": 0x2, "control": 0x2, "alt": 0x1, "shift": 0x4, "win": 0x8}
    mods, vk = 0x4000, None                      # 0x4000 = MOD_NOREPEAT
    for part in combo.lower().replace(" ", "").split("+"):
        if part in mods_map:
            mods |= mods_map[part]
        elif len(part) == 1 and part.isalnum():
            vk = ord(part.upper())
        elif part.startswith("f") and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            vk = 0x70 + int(part[1:]) - 1
    if vk is None:
        print(f"[ZAR] Atajo no válido: {combo}")
        return

    def loop():
        user32 = ctypes.windll.user32
        if not user32.RegisterHotKey(None, hid, mods, vk):
            print(f"[ZAR] No pude registrar el atajo {combo}: lo está usando otro programa")
            return
        print(f"[ZAR] Atajo {combo.upper()} activo para {label}")
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == 0x0312:             # WM_HOTKEY
                callback()

    threading.Thread(target=loop, daemon=True, name=f"hotkey-{hid}").start()


def _setup_window_and_tray(ui):
    """Oculta la ventana y crea el icono de la bandeja. Se ejecuta en el hilo de Qt."""
    global _WINCTL
    from PyQt6.QtCore import QObject, pyqtSignal
    from PyQt6.QtGui import QAction, QColor, QIcon, QPainter, QPen, QPixmap
    from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

    app = QApplication.instance()
    win = ui._win
    app.setQuitOnLastWindowClosed(False)      # cerrar la ventana la esconde, ZAR sigue vivo
    if sys.platform == "darwin" and (Path(__file__).resolve().parent / "config" / "api_keys.json").exists():
        try:   # Mac: no "Python" icon in the Dock and no Cmd+Q; ZAR lives in the menu bar like a system service
            from AppKit import NSApplication
            NSApplication.sharedApplication().setActivationPolicy_(1)   # NSApplicationActivationPolicyAccessory
        except Exception as e:
            print(f"[ZAR] Dock: {e}")

    def show_win():
        win.showNormal(); win.raise_(); win.activateWindow()

    def apply(action: str):
        if action.startswith("file:") or action.startswith("filequiet:"):
            quiet, path = action.startswith("filequiet:"), action.split(":", 1)[1]
            dz = getattr(win, "_drop_zone", None)
            if dz is None:
                return
            if quiet:                         # pedido por voz: ZAR ya contesta él solo
                dz._current_file = path
                win._current_file = path
                dz._canvas.update()
            else:                             # Enviar a / carpeta / menú: ZAR lo anuncia
                dz._set_file(path)
            print(f"[ZAR] Documento actual: {path}")
            return
        if action == "mute":
            ui.muted = not ui.muted
            print(f"[ZAR] Micrófono {'silenciado' if ui.muted else 'activo'}")
            return
        if action == "show":
            show_win()
        elif action == "hide":
            win.hide()
        elif win.isVisible():
            win.hide()
        else:
            show_win()

    class _WinCtl(QObject):
        request = pyqtSignal(str)

    _WINCTL = _WinCtl()
    _WINCTL.request.connect(apply)            # llamadas desde otros hilos llegan seguras al hilo de Qt

    def toggle_mute():
        """Ctrl+Alt+M / botón: si hay un dictado en marcha lo termina; si no, silencia o activa el micro."""
        mod = sys.modules.get("actions.voice_dictation")
        if mod is not None and getattr(mod, "is_active", lambda: False)():
            threading.Thread(target=mod.dictation_tool, args=({"action": "stop"},), daemon=True).start()
            print("[ZAR] Dictado terminado con el atajo")
            return
        _WINCTL.request.emit("mute")
    try:
        from actions import hud_bridge
        hud_bridge.set_mute_toggler(toggle_mute)      # botón del fondo de escritorio
    except Exception as e:
        print(f"[ZAR] Botón de silencio del fondo no disponible: {e}")
    _start_mute_hotkey(MUTE_HOTKEY, toggle_mute)      # Ctrl+Alt+M desde cualquier sitio

    def panic_now():
        try:
            from actions import security as _sec
            _sec.panic(True, mute_cb=lambda on: setattr(ui, "muted", on))
        except Exception as e:
            print(f"[ZAR] Pánico: {e}")
    _start_mute_hotkey(PANIC_HOTKEY, panic_now, hid=2, label="el modo pánico")

    # Archivos para ZAR: «Enviar a → ZAR» y la carpeta «Para ZAR» del escritorio
    give_file = lambda p: _WINCTL.request.emit("file:" + str(p))
    try:
        from actions import hud_bridge
        hud_bridge.set_file_handler(give_file)
        hud_bridge.set_quiet_file_handler(lambda p: _WINCTL.request.emit("filequiet:" + str(p)))
    except Exception:
        pass
    _start_inbox_watcher(give_file)

    if TRAY_ICON and QSystemTrayIcon.isSystemTrayAvailable():
        icon_path = BASE_DIR / "face.png"
        if icon_path.exists():
            icon = QIcon(str(icon_path))
        else:
            pm = QPixmap(64, 64); pm.fill(QColor(0, 0, 0, 0))
            p = QPainter(pm); p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(QColor(111, 216, 255), 6)); p.drawEllipse(8, 8, 48, 48)
            p.setPen(QPen(QColor(223, 247, 255), 4)); p.drawEllipse(22, 22, 20, 20); p.end()
            icon = QIcon(pm)

        tray = QSystemTrayIcon(icon, app)
        tray.setToolTip("ZAR")
        menu = QMenu()
        act_win = QAction("Mostrar ventana", menu)
        act_mute = QAction("Silenciar micrófono", menu)
        act_quit = QAction("Salir de ZAR", menu)
        act_sum = QAction("Darle un documento…", menu)
        act_dict = QAction("Terminar dictado", menu)

        def pick_and_summarize():
            from PyQt6.QtWidgets import QFileDialog
            path, _ = QFileDialog.getOpenFileName(
                None, "Elige un archivo para ZAR", str(_Path.home() / "Downloads"),
                "Documentos (*.pdf *.docx *.txt *.md *.pptx *.xlsx *.csv);;Todos los archivos (*)")
            if path:
                apply("file:" + path)

        def stop_dictation():
            mod = sys.modules.get("actions.voice_dictation")
            if mod is not None and mod.is_active():
                threading.Thread(target=mod.dictation_tool, args=({"action": "stop"},), daemon=True).start()

        act_sum.triggered.connect(pick_and_summarize)
        act_dict.triggered.connect(stop_dictation)
        act_win.triggered.connect(lambda: apply("toggle"))
        act_mute.triggered.connect(lambda: setattr(ui, "muted", not ui.muted))
        def _quit_for_real():
            try:   # tells the guardian it was on purpose (on Mac it restarts otherwise)
                (Path(__file__).resolve().parent / "logs" / "stop.flag").write_text("1")
            except Exception:
                pass
            os._exit(0)
        act_quit.triggered.connect(_quit_for_real)
        for a in (act_win, act_mute, act_sum, act_dict):
            menu.addAction(a)
        menu.addSeparator()
        menu.addAction(act_quit)

        def refresh():
            act_win.setText("Ocultar ventana" if win.isVisible() else "Mostrar ventana")
            act_mute.setText("Activar micrófono" if ui.muted else "Silenciar micrófono")
            mod = sys.modules.get("actions.voice_dictation")
            act_dict.setVisible(bool(mod is not None and mod.is_active()))
        menu.aboutToShow.connect(refresh)

        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda reason: apply("toggle")
            if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick)
            else None
        )
        tray.show()
        ui._tray = tray                       # que no lo borre el recolector de basura
        ui._tray_menu = menu

    # Si falta configurar la clave de Gemini, la ventana se queda abierta para hacerlo
    if START_HIDDEN and getattr(win, "_ready", True):
        win.hide()


class _LoopBeat:
    t = None


_JARVIS_LOOP_BEAT = _LoopBeat()


def _start_heartbeat(ui):
    """Latido cada 30 s desde la interfaz: si se congela, el guardián lo nota y reinicia ZAR."""
    try:
        from PyQt6.QtCore import QTimer
        hb = _APP_DIR / "logs" / "heartbeat"
        hb.parent.mkdir(exist_ok=True)

        def beat():
            lb = getattr(_JARVIS_LOOP_BEAT, "t", None)
            if lb is not None and time.monotonic() - lb > 150:
                print(f"[ZAR] El motor de voz no responde desde hace {int(time.monotonic() - lb)} s")
                return
            try:
                hb.write_text(str(time.time()), encoding="utf-8")
            except Exception:
                pass

        timer = QTimer()
        timer.timeout.connect(beat)
        timer.start(30_000)
        beat()
        ui._heartbeat = timer
    except Exception as e:
        print(f"[ZAR] Latido no disponible: {e}")


def main():
    ui = JarvisUI("face.png")
    _setup_window_and_tray(ui)
    _start_heartbeat(ui)
    try:
        _fh.cancel_dump_traceback_later()
    except Exception:
        pass

    def runner():
        ui.wait_for_api_key()
        global _JARVIS
        jarvis = JarvisLive(ui)
        _JARVIS = jarvis
        try:
            asyncio.run(jarvis.run())
        except KeyboardInterrupt:
            print("\nShutting down...")

    # Arrancar servidor web antes de conectar a Gemini
    from server import run_in_background
    class _FakeJarvis:
        def _on_text_command(self, text): pass
    run_in_background(_FakeJarvis())

    threading.Thread(target=runner, daemon=True).start()
    ui.root.mainloop()


if __name__ == "__main__":
    main()
