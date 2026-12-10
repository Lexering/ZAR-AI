"""
ZAR · estudio profesional: planes de estudio, resúmenes, tests, exámenes de simulacro, tarjetas y preguntas orales
sobre EL TEMA QUE ESTÁS ESTUDIANDO y basados en TUS APUNTES (PDF, Word, PowerPoint, fotos…).

- set_topic:     asignatura, tema, nivel (ESO, Bachillerato, FP, universidad…), fecha del examen
- add_material:  añade apuntes/temario (busca el archivo por su nombre, en Descargas, Documentos, Mis archivos…)
- plan:          plan de estudio día a día hasta el examen (técnicas: recuerdo activo, repaso espaciado, simulacros)
- summary:       resumen profesional (conceptos, definiciones, ejemplos, fórmulas, errores típicos, repaso rápido)
- quiz:          test interactivo (se abre en Edge, corrige solo y explica cada respuesta)
- exam:          examen de simulacro imprimible como uno real, con solucionario y criterios de corrección
- flashcards:    tarjetas para repasar (también exporta a Anki)
- oral_quiz:     banco de preguntas para que ZAR te las haga en voz alta y te corrija
Todo se guarda en Documentos\\ZAR\\Estudio\\<tema>.
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from actions import documents

LAST_HEARD = ""          # set by ZAR when you cut in: the last words you actually heard
LAST_FRAC = 0.0          # …and which share of that narration had been played
CHISME = ("como un CAPÍTULO DE REALITY SHOW tipo «La isla de las tentaciones», contado como un CHISME jugoso entre amigos: los "
          "personajes (reinos, parlamentos, tribunales, jueces, autores, las partes de cada caso) son los concursantes; hay parejas, "
          "alianzas, celos, traiciones, «hogueras de confrontación» (los juicios y las apelaciones), giros de guion y momentos "
          "«¡fuertísimo!», «tía, no te vas a creer lo que pasó…», «y aquí viene lo fuerte…», «espérate, que esto se pone bueno…», "
          "con reacciones, drama y humor, tuteando y con mucho ritmo, pero con TODOS los datos exactos del temario (fechas, "
          "artículos, secciones, casos y quién ganó), sin inventar nada jurídico")
STUDY_MODELS = ["gemini-3.8-flash", "gemini-2.5-flash", "gemini-3.8-flash", "gemini-2.5-flash"]
STATE_FILE = documents._base_dir() / "memory" / "study.json"


# ───────────────────────── state ─────────────────────────
import threading as _threading
_STATE_LOCK = _threading.RLock()


def _state() -> dict:
    """Read the study memory. If it can't be read (another part of ZAR is saving it right now) try again,
    and NEVER treat an existing file as empty: that used to wipe every topic and story."""
    for k in range(20):
        try:
            with _STATE_LOCK:
                return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            break
        except Exception:
            time.sleep(0.1)
    if STATE_FILE.exists():
        bak = STATE_FILE.with_suffix(".bak")
        try:
            return json.loads(bak.read_text(encoding="utf-8"))           # last good copy
        except Exception:
            pass
    return {"current": "", "topics": {}}


def _save(st: dict):
    for tt in (st.get("topics") or {}).values():     # the current story is also kept in the topic's library of stories
        cur = tt.get("story")
        if cur and cur.get("file"):
            lib = tt.setdefault("stories", [])
            for k, x in enumerate(lib):
                if x.get("file") == cur["file"]:
                    lib[k] = cur
                    break
            else:
                lib.append(cur)
            tt["stories"] = lib[-12:]
    with _STATE_LOCK:
        _keep_written_chapters(st)
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        if not (st.get("topics") or {}) and STATE_FILE.exists():
            try:                                          # never replace saved topics with an empty memory
                if (json.loads(STATE_FILE.read_text(encoding="utf-8")).get("topics") or {}):
                    return
            except Exception:
                pass
        topics = {}
        for name, tt in (st.get("topics") or {}).items():
            if isinstance(tt, dict) and "_lang_orig" in tt:   # «this one in English» must not change the topic's language
                tt = {k: v for k, v in tt.items() if k != "_lang_orig"}
                tt["lang"] = st["topics"][name]["_lang_orig"]
            topics[name] = tt
        data = json.dumps(dict(st, topics=topics), indent=2, ensure_ascii=False)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")           # write aside, then swap in one go (never half a file)
        for k in range(10):
            try:
                os.replace(tmp, STATE_FILE)
                break
            except PermissionError:                       # Windows: the file is being read this instant
                time.sleep(0.1)
        try:
            STATE_FILE.with_suffix(".bak").write_text(data, encoding="utf-8")
        except Exception:
            pass


def _keep_written_chapters(st: dict):
    """The rest of a story is written in the background while ZAR tells it. If this save comes from an older copy of
    the state, keep the chapters already written on disk instead of overwriting them with empty ones."""
    try:
        disk = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    for name, tt in (st.get("topics") or {}).items():
        dt = (disk.get("topics") or {}).get(name) or {}
        written = {}
        for x in ([dt.get("story")] if dt.get("story") else []) + (dt.get("stories") or []):
            if x and x.get("file"):
                written.setdefault(x["file"], x.get("chapters") or [])
        for x in ([tt.get("story")] if tt.get("story") else []) + (tt.get("stories") or []):
            if not x or x.get("file") not in written:
                continue
            old_chs = written[x["file"]]
            for k, c in enumerate(x.get("chapters") or []):
                if k < len(old_chs):
                    for key in ("story_es", "story_en", "keys_es", "keys_en", "title_es", "title_en"):
                        if not c.get(key) and old_chs[k].get(key):
                            c[key] = old_chs[k][key]


def _topic(st: dict, name: str = "") -> dict | None:
    key = (name or st.get("current") or "").strip()
    if not key:
        return None
    for k, v in st["topics"].items():
        if documents._norm(k) == documents._norm(key):
            return v
    return None


def _folder(t: dict) -> Path:
    d = documents.output_dir() / "Estudio" / documents.safe_name(t["name"], "tema")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _describe(t: dict) -> str:
    bits = [f"Tema: {t['name']}"]
    if t.get("subject"):
        bits.append(f"Asignatura: {t['subject']}")
    if t.get("level"):
        bits.append(f"Nivel: {t['level']}")
    if t.get("exam_date"):
        bits.append(f"Examen: {t['exam_date']}")
    if t.get("notes"):
        bits.append(f"Indicaciones del alumno: {t['notes']}")
    return " · ".join(bits)


# ───────────────────────── cuadernos (notebooks from the study chat) ─────────────────────────
NB_EXTS = documents.DOC_EXTS | {".htm", ".mhtml", ".mht"}
_STOP = {"the", "and", "of", "de", "del", "la", "el", "los", "las", "y", "en", "law", "laws", "derecho", "legal", "tema",
         "temas", "unidad", "unit", "lecture", "week", "semana", "cuaderno", "cuadernos", "notes", "apuntes", "notebook",
         "intro", "introduction", "introduccion", "curso", "course", "test", "exam", "examen", "para", "con", "una", "uno"}


def notebook_dirs() -> list[Path]:
    """Documentos\\ZAR\\Cuadernos (created with a how-to) and, if it exists, OneDrive\\ZAR\\Cuadernos."""
    main = documents.output_dir() / "Cuadernos"
    if not main.exists():
        try:
            main.mkdir(parents=True, exist_ok=True)
            (main / "LEEME.txt").write_text(
                "Guarda aquí tus cuadernos y apuntes (PDF, HTML, Word, PowerPoint, fotos...).\n"
                "Haz una carpeta por asignatura, por ejemplo: «Criminal Law», «Private Law», «Scottish Legal System».\n"
                "ZAR los usa solo cuando le dices qué estás estudiando: los tests, resúmenes, planes y exámenes salen de aquí.\n",
                encoding="utf-8")
        except Exception:
            pass
    dirs = [main]
    for od in (os.environ.get("OneDrive"), os.environ.get("OneDriveConsumer"), str(Path.home() / "OneDrive")):
        if od and (Path(od) / "ZAR" / "Cuadernos").is_dir() and (Path(od) / "ZAR" / "Cuadernos") not in dirs:
            dirs.append(Path(od) / "ZAR" / "Cuadernos")
    return [d for d in dirs if d.is_dir()]


def _words(text: str) -> set[str]:
    n = documents._norm(text or "")
    out = set()
    for w in re.split(r"[^a-z0-9]+", n):
        if len(w) >= 4 and w not in _STOP:
            out.add(w[:5])                       # «scott's»/«scottish», «contracts»/«contract» match
    return out


def import_downloads() -> list[str]:
    """Notebooks you download (cuaderno / notebook / apuntes in the name or title) are moved into Cuadernos\\<subject>."""
    done = []
    dls = [Path.home() / "Downloads", Path.home() / "Descargas"]
    od = os.environ.get("OneDrive")
    if od:
        dls.append(Path(od) / "Downloads")
    dest_root = notebook_dirs()[0] if notebook_dirs() else None
    if dest_root is None:
        return done
    cutoff = datetime.now().timestamp() - 21 * 86400
    for d in dls:
        if not d.is_dir():
            continue
        for f in d.iterdir():
            try:
                if not f.is_file() or f.suffix.lower() not in (".html", ".htm", ".pdf") or f.stat().st_mtime < cutoff:
                    continue
                title = ""
                if f.suffix.lower() in (".html", ".htm"):
                    m = re.search(r"(?is)<title>(.*?)</title>", f.read_text(encoding="utf-8", errors="ignore")[:200_000])
                    title = html.unescape(m.group(1)).strip() if m else ""
                label = title or f.stem
                if not re.search(r"cuaderno|notebook|apuntes|study notes", documents._norm(label + " " + f.stem)):
                    continue
                subj = re.sub(r"(?i)\b(study\s+)?notebook\b|\bcuaderno( de estudio)?( de)?\b|\bapuntes( de)?\b|\bnotes\b|[_—–-]+", " ", label)
                subj = re.sub(r"\s+", " ", subj).strip(" ·:|") or "General"
                folder = dest_root / documents.safe_name(subj, "General")
                target = folder / f.name
                if target.exists() and target.stat().st_size == f.stat().st_size:
                    continue
                folder.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
                done.append(f"{f.name} → {folder.name}")
            except Exception as e:
                _log(f"importar {f.name}: {e}")
    if done:
        _log("cuadernos importados de Descargas: " + "; ".join(done))
    return done


def notebooks() -> list[tuple[str, Path]]:
    """(label, file) for every notebook: label = its subject folder + file name."""
    out = []
    for root in notebook_dirs():
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.suffix.lower() in NB_EXTS and not p.name.startswith(("~$", ".")) and p.name != "LEEME.txt":
                rel = p.relative_to(root)
                out.append((" ".join(rel.parts[:-1]) + " " + p.stem, p))
    return out


def matching_notebooks(t: dict) -> list[Path]:
    """Notebooks whose subject folder or name match the topic / subject (e.g. «Criminal Law» ↔ LS1020 Criminal Law of Scotland)."""
    keys = _words(t.get("name", "")) | _words(t.get("subject", ""))
    codes = set(re.findall(r"[a-z]{2}\d{3,4}", documents._norm((t.get("name", "") + " " + t.get("subject", "")))))
    scored = []
    for label, p in notebooks():
        lw = _words(label)
        hit = len(keys & lw) + (3 if codes & set(re.findall(r"[a-z]{2}\d{3,4}", documents._norm(label))) else 0)
        if hit:
            scored.append((hit, p.stat().st_mtime, p))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    if not scored and re.search(r"cuaderno|notebook|apuntes", documents._norm(t.get("name", "") + " " + t.get("subject", ""))):
        nbs = sorted(notebooks(), key=lambda x: -x[1].stat().st_mtime)
        if nbs:                                   # «el cuaderno» with no clear subject → the latest notebook's folder
            folder = nbs[0][1].parent
            return [p for _, p in nbs if p.parent == folder]
    return [p for _, _, p in scored]


def _html_text(p: Path) -> str:
    """Text of a saved web page / interactive notebook. Interactive notebooks keep their content inside the page's
    JavaScript, so besides the visible text it keeps every string written in the scripts (and drops the code)."""
    raw = p.read_text(encoding="utf-8", errors="ignore")
    body = re.sub(r"(?is)<style.*?</style>|<svg.*?</svg>|<!--.*?-->", " ", raw)
    body = re.sub(r"(?is)data:[a-z/+.-]+;base64,[a-z0-9+/=]+", " ", body)
    strings = []
    for js in re.findall(r"(?is)<script[^>]*>(.*?)</script>", body):
        for m in re.finditer(r'"((?:[^"\\]|\\.){12,})"', js):
            sx = m.group(1)
            if re.search(r"[{};=<>]|function|\bvar\b|querySelector|innerHTML", sx) and len(re.findall(r"[A-Za-zÁÉÍÓÚáéíóúñ]{3,}", sx)) < 4:
                continue
            try:
                sx = json.loads('"' + sx + '"')
            except Exception:
                pass
            strings.append(sx)
    vis = re.sub(r"(?is)<script.*?</script>", " ", body)
    vis = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr|section)>", "\n", vis)
    txt = html.unescape(re.sub(r"(?s)<[^>]+>", " ", vis))
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n\n", txt).strip()
    es_mark = re.compile(r"[¿¡ñáéíóú]|\b(el|la|los|las|del|que|una|por|para|con|según|también|está|son|sus)\b", re.I)
    es = [x for x in strings if len(es_mark.findall(x)) >= 2]
    if strings and len(es) >= 100 and 0.08 < len(es) / len(strings) < 0.8:
        # bilingual notebook (English original + Spanish translation): the translation adds nothing for Gemini → dropped
        strings = [x for x in strings if len(es_mark.findall(x)) < 2]
        txt = "\n".join(line for line in txt.split("\n") if len(es_mark.findall(line)) < 2)
    return (txt + ("\n\n" + "\n".join(strings) if strings else "")).strip()


def _sources(t: dict) -> list[Path]:
    seen, out = set(), []
    for m in [Path(x) for x in t.get("materials", [])] + matching_notebooks(t):
        k = str(m).lower()
        if k not in seen and m.exists():
            seen.add(k)
            out.append(m)
    # a folder with the full interactive notebook (.html) doesn't need PDF copies of it: half the reading, twice as fast
    html_dirs = {m.parent for m in out if m.suffix.lower() in (".html", ".htm")}
    out = [m for m in out if not (m.suffix.lower() == ".pdf" and m.parent in html_dirs
                                  and re.search(r"cuaderno|notebook", documents._norm(m.stem)))]
    return out[:12]


# ───────────────────────── Gemini ─────────────────────────
_TXT_CACHE: dict = {}


# Google's free tier allows ~250 000 input tokens per minute per model. A whole notebook is ~60–100k tokens, so ZAR
# sends only the part a request needs and keeps a rolling count: it waits a little instead of being blocked.
TOKENS_PER_MIN = 200_000
_TOK_LOG: list = []
_TOK_LOCK = __import__("threading").Lock()


_LOW = __import__("threading").local()


def _reserve_tokens(n: int):
    import time as _t
    n = min(n, TOKENS_PER_MIN)
    low = getattr(_LOW, "on", False)               # background work (question bank) only uses spare quota
    while True:
        with _TOK_LOCK:
            now = _t.time()
            _TOK_LOG[:] = [(ts, k) for ts, k in _TOK_LOG if now - ts < 60]
            used = sum(k for _, k in _TOK_LOG)
            if used + n <= TOKENS_PER_MIN * (0.45 if low else 1.0):
                _TOK_LOG.append((now, n))
                return
            wait = 60 - (now - _TOK_LOG[0][0]) + 0.5 if _TOK_LOG else 1
        if not low:
            _log(f"cuota: espero {wait:.0f} s para no pasarme del límite gratuito de Google")
        _t.sleep(min(max(wait, 1), 60))


def _chunks(text: str, size: int = 12_000) -> list:
    out, cur = [], ""
    pieces = []
    for para in re.split(r"\n\s*\n", text):
        pieces += para.split("\n") if len(para) > size else [para]      # a huge block (script data) → line by line
    for para in pieces:
        if len(cur) + len(para) > size and cur:
            out.append(cur)
            cur = ""
        cur += para + "\n\n"
    if cur.strip():
        out.append(cur)
    return out


def _select_text(blobs: list, part=None, keywords: str = "", budget: int = 70_000) -> list:
    """part=(k, n): the k-th of n slices of the material (in order); keywords: the passages that talk about them."""
    allc = []
    for name, txt in blobs:
        for c in _chunks(txt):
            allc.append((name, c))
    if not allc:
        return []
    if part:
        k, n = part
        per = max(1, -(-len(allc) // n))
        pick = allc[k * per:(k + 1) * per]
    elif keywords:
        kw = _words(keywords)
        scored = [(len(kw & _words(c)), i) for i, (_, c) in enumerate(allc)]
        keep, total = set(), 0
        for sc, i in sorted(scored, reverse=True):
            if sc <= 0 and keep:
                break
            if total + len(allc[i][1]) > budget:
                continue
            keep.add(i)
            total += len(allc[i][1])
        pick = [allc[i] for i in sorted(keep)]
    else:
        pick = allc
    out, cur_name, buf = [], None, ""
    for name, c in pick:
        if name != cur_name and buf:
            out.append(f"[Cuaderno/apuntes: {cur_name}]\n" + buf)
            buf = ""
        cur_name = name
        buf += c
    if buf:
        out.append(f"[Cuaderno/apuntes: {cur_name}]\n" + buf)
    return out


HF_MODELS = ["meta-llama/Llama-3.3-70B-Instruct", "Qwen/Qwen2.5-72B-Instruct", "deepseek-ai/DeepSeek-V3"]
HF_MAX_CHARS = 90_000            # ~22k tokens: fits these models' context and keeps the (small) free credit going further


def _hf_token() -> str:
    try:
        cfg = json.loads((documents._base_dir() / "config" / "api_keys.json").read_text(encoding="utf-8"))
        return (cfg.get("huggingface_token") or cfg.get("hf_token") or "").strip()
    except Exception:
        return ""


def _pdf_text(p: Path) -> str:
    try:
        from pypdf import PdfReader
        return "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
    except Exception:
        return ""


def _hf_generate(head: str, blobs: list, part, keywords: str, task: str) -> dict:
    """Same request on Hugging Face (text only, shorter material). Used only when Gemini fails."""
    import urllib.request
    if part or keywords:
        texts = _select_text(blobs, part, keywords, budget=HF_MAX_CHARS)
    else:                                           # whole material asked: an even sample across the syllabus
        allc = [(n, c) for n, txt in blobs for c in _chunks(txt, 6000)]
        step = max(1, -(-sum(len(c) for _, c in allc) // HF_MAX_CHARS))
        texts = ["\n".join(c for _, c in allc[::step])[:HF_MAX_CHARS]]
    material = "\n\n".join(texts)[:HF_MAX_CHARS]
    prompt = (head + "MATERIAL DEL ALUMNO:\n" + material + "\n\nTAREA:\n" + task +
              "\n\nResponde SOLO con el JSON pedido, sin texto antes ni después.")
    last = None
    for model in HF_MODELS:
        try:
            body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                               "max_tokens": 8000, "temperature": 0.4}).encode()
            req = urllib.request.Request("https://router.huggingface.co/v1/chat/completions", data=body,
                                         headers={"Authorization": f"Bearer {_hf_token()}", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=240) as r:
                out = json.loads(r.read().decode())
            txt = out["choices"][0]["message"]["content"]
            _log(f"Hugging Face ({model}) respondió en lugar de Gemini")
            try:
                return documents._parse_json(txt)
            except Exception:
                return _repair_json(txt)
        except Exception as e:
            msg = str(e)
            if hasattr(e, "read"):
                try:
                    msg += " " + e.read().decode()[:200]
                except Exception:
                    pass
            last = msg[:300]
            _log(f"Hugging Face {model}: {last}")
            if "402" in msg or "credit" in msg.lower():
                raise RuntimeError("se ha acabado el crédito gratuito de Hugging Face de este mes")
    raise RuntimeError(last or "sin respuesta")


def set_hf_token(token: str) -> str:
    tok = (token or "").strip()
    if not re.match(r"^hf_[A-Za-z0-9]{20,}$", tok):
        return "Eso no parece un token de Hugging Face (empieza por hf_). Que lo pegue escrito en el chat de ZAR."
    f = documents._base_dir() / "config" / "api_keys.json"
    try:
        cfg = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except Exception:
        cfg = {}
    cfg["huggingface_token"] = tok
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    return "Token de Hugging Face guardado: si Gemini no puede, usaré Hugging Face (también para las imágenes)."


def _generate(t: dict, task: str, think: str = "low", part=None, keywords: str = "", own_text: str | None = None) -> dict:
    """Asks Gemini with the student's own materials attached (PDFs and images directly, the rest as text).
    part / keywords: send only a slice / the relevant passages of text notebooks (fewer tokens = faster, no quota block)."""
    from google.genai import types
    client = documents._gemini()
    parts, blobs, est = [], [], 0
    pdf_txt: list = []
    for p in ([] if own_text is not None else _sources(t)):
        try:
            if p.suffix.lower() in (".html", ".htm", ".mhtml", ".mht", ".txt", ".md"):
                key = (str(p), p.stat().st_mtime)
                if key not in _TXT_CACHE:
                    _TXT_CACHE[key] = (_html_text(p) if p.suffix.lower().startswith((".htm", ".mht")) else
                                       p.read_text(encoding="utf-8", errors="ignore"))[:1_200_000]
                blobs.append((p.name, _TXT_CACHE[key]))
                continue
            if p.suffix.lower() == ".pdf" and _hf_token():
                ptxt = _pdf_text(p)                 # only for the Hugging Face backup (it can't read PDFs)
                if ptxt.strip():
                    pdf_txt.append((p.name, ptxt[:400_000]))
            part_ = documents._file_part(p, client)
            if isinstance(part_, str):
                blobs.append((p.name, part_[:400_000]))
            else:
                parts.append(part_)
                est += max(2000, p.stat().st_size // 40)
        except Exception as e:
            print(f"[ZAR] Estudio: no pude leer {p.name}: {e}")
    if own_text is not None:
        texts = [own_text]
    else:
        texts = _select_text(blobs, part, keywords) if (part or keywords) else _select_text(blobs)
    est += sum(len(x) for x in texts) // 4 + len(task) // 4 + 1500
    parts = texts + parts
    has_mat = bool(parts)
    lang = _lang_name(t)
    head = (f"Eres un/a profesor/a experto/a y examinador/a oficial de «{t.get('subject') or t['name']}» "
            f"{'para el nivel ' + t['level'] if t.get('level') else ''}. {_describe(t)}.\n"
            + ("BASA TODO EN EL MATERIAL ADJUNTO (son los apuntes, cuadernos y temario del alumno). Céntrate en el tema "
               f"«{t['name']}»: si el material abarca más (toda la asignatura), usa solo la parte de ese tema; si el tema es la "
               "asignatura entera, cubre todos sus apartados de forma proporcional. Usa su terminología, sus casos y su legislación, "
               "y no metas contenidos que no estén en él. Si el material está en dos idiomas, respeta los términos originales. "
               if has_mat else
               "No hay apuntes adjuntos: usa el temario oficial habitual de ese nivel para ese tema, con rigor académico y "
               "sin salirte del tema. ")
            + f"Escribe en {lang}. Nada de contenido superficial ni de relleno: calidad de profesor de verdad.\n\n")
    contents = parts + [head + task]
    _reserve_tokens(est)
    base = dict(response_mime_type="application/json", temperature=0.4, max_output_tokens=60000,
                http_options=types.HttpOptions(timeout=420_000))
    try:
        budget = {"low": 512, "medium": 2048}.get(think)
        cfg = types.GenerateContentConfig(**base, thinking_config=types.ThinkingConfig(thinking_budget=budget)) if budget else \
            types.GenerateContentConfig(**base)
    except Exception:
        cfg = types.GenerateContentConfig(**base)
    plain_cfg = types.GenerateContentConfig(**base)
    last = None
    import time as _t
    tried_busy_count: dict = {}
    queue_ = list(STUDY_MODELS)
    while queue_:
        model = queue_.pop(0)
        try:
            r = client.models.generate_content(model=model, contents=contents, config=cfg)
            txt = r.text or "{}"
            try:
                return documents._parse_json(txt)
            except Exception:
                return _repair_json(txt)
        except Exception as e:
            if "thinking" in str(e).lower() and cfg is not plain_cfg:
                cfg = plain_cfg                   # this model doesn't take the thinking setting: same model without it
                queue_.insert(0, model)
                continue
            busy_n = tried_busy_count.get(model, 0)
            m_retry = re.search(r"retry in ([\d.]+)s|'retryDelay': '(\d+)s'", str(e))
            max_busy = 1 if _hf_token() else 3        # with the Hugging Face backup there's no point waiting long
            if any(k in str(e) for k in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "overloaded")) and busy_n < max_busy:
                tried_busy_count[model] = busy_n + 1   # Google is busy / quota for this minute: wait and try the same model again
                wait = (float(m_retry.group(1) or m_retry.group(2)) + 2) if m_retry else (8, 20, 30)[busy_n]
                wait = min(wait, 65)
                _log(f"{model} saturado, reintento en {wait} s")
                _t.sleep(wait)
                queue_.insert(0, model)
                continue
            last = e
            _log(f"{model} no pudo ({str(e)[:300]})")
    # Gemini can't right now (quota / overloaded): Hugging Face as a backup, if there is a token
    if _hf_token():
        try:
            return _hf_generate(head, blobs + pdf_txt, part, keywords, task)
        except Exception as e:
            _log(f"Hugging Face tampoco pudo: {e}")
            last = f"{last} · Hugging Face: {e}"
    raise RuntimeError(f"Gemini no respondió: {last}")


# ───────────────────────── HTML ─────────────────────────
CSS = """
:root{--ink:#1d1a24;--soft:#5d5868;--line:#e6e1ea;--acc:#8a3b63;--acc2:#f6eef3;--ok:#2f7d4f;--bad:#b3261e;--bg:#faf8fb}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 "Segoe UI",system-ui,sans-serif}
main{max-width:860px;margin:0 auto;padding:36px 22px 80px}h1{font:600 32px/1.2 Georgia,serif;margin:0 0 6px}
.meta{color:var(--soft);font-size:14px;margin-bottom:22px}h2{font:600 22px Georgia,serif;margin:30px 0 10px;color:var(--acc);border-bottom:2px solid var(--acc2);padding-bottom:4px}
h3{font-size:17px;margin:18px 0 6px}.card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:16px 18px;margin:12px 0}
.tag{display:inline-block;font-size:12px;padding:2px 9px;border-radius:99px;background:var(--acc2);color:var(--acc);margin-right:6px}
table{width:100%;border-collapse:collapse;margin:10px 0}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--soft)}.box{background:var(--acc2);border-radius:12px;padding:12px 16px;margin:12px 0}
.term{font-weight:600}.btn{background:var(--acc);color:#fff;border:0;border-radius:10px;padding:10px 16px;font:inherit;cursor:pointer;margin:4px 6px 4px 0}
.btn.sec{background:#fff;color:var(--acc);border:1px solid var(--acc)}.opt{display:block;border:1px solid var(--line);border-radius:10px;padding:9px 12px;margin:6px 0;cursor:pointer;background:#fff}
.opt:hover{border-color:var(--acc)}.opt.ok{border-color:var(--ok);background:#eef7f1}.opt.bad{border-color:var(--bad);background:#fbefee}
.exp{display:none;margin-top:10px;padding:10px 12px;border-left:3px solid var(--acc);background:#fcf9fb}.show .exp{display:block}
textarea{width:100%;min-height:80px;border:1px solid var(--line);border-radius:10px;padding:10px;font:inherit}
.score{position:sticky;top:0;background:var(--bg);padding:10px 0;z-index:2;font-weight:600}
.fc{perspective:900px;height:200px;margin:12px 0;cursor:pointer}.fc .in{position:relative;width:100%;height:100%;transition:transform .5s;transform-style:preserve-3d}
.fc.flip .in{transform:rotateY(180deg)}.fc .f,.fc .b{position:absolute;inset:0;backface-visibility:hidden;border-radius:16px;display:grid;place-items:center;padding:20px;text-align:center;border:1px solid var(--line);background:#fff;font-size:18px}
.fc .b{transform:rotateY(180deg);background:var(--acc2)}.noprint{}@media print{.noprint{display:none}.key{page-break-before:always}body{background:#fff}.card{break-inside:avoid}}
"""


def _e(x) -> str:
    return html.escape(str(x or ""))


def _page(title: str, meta: str, body: str, script: str = "") -> str:
    return (f"<!doctype html><html lang='es'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{_e(title)}</title><style>{CSS}</style></head><body><main><h1>{_e(title)}</h1><div class='meta'>{_e(meta)}</div>"
            f"<div class='noprint' style='margin-bottom:10px'><button class='btn sec' onclick='print()'>Imprimir / guardar PDF</button></div>"
            f"{body}</main>{('<script>' + script + '</script>') if script else ''}</body></html>")


def _is_en(t: dict) -> bool:
    return str(t.get("lang") or "").lower().strip().startswith(("en", "ing"))


def _lang_name(t: dict) -> str:
    if _is_en(t):
        return ("INGLÉS (British English). TODO el contenido — títulos, preguntas, opciones, respuestas, explicaciones y criterios — "
                "en inglés, aunque estas instrucciones estén en español")
    return t.get("lang") or "español"


_UI_EN = [("Copiar informe para mi chat de estudios", "Copy report for my study chat"), ("Entregar examen y ver la nota", "Submit exam and see my mark"),
          ("Empezar (cronómetro)", "Start (timer)"), ("Ver respuesta y corregirme", "See the answer and mark myself"),
          ("¿Cuántos puntos te pondrías?", "How many marks would you give yourself?"), ("Escribe tu respuesta como en el examen…", "Write your answer as in the exam…"),
          ("Criterios de corrección:", "Marking criteria:"), ("Repetir solo las falladas", "Retry only the wrong ones"), ("Ver respuesta modelo", "See model answer"),
          ("Escribe tu respuesta", "Write your answer"), ("¿Tu respuesta era correcta?", "Was your answer right?"), ("Corregir todo", "Check everything"),
          ("¡Tiempo! Se acabó el examen.", "Time is up! The exam is over."), ("¿Entregar el examen y ver la nota?", "Submit the exam and see your mark?"),
          ("Examen en marcha…", "Exam running…"), ("Informe copiado ✓", "Report copied ✓"), ("Imprimir / guardar PDF", "Print / save PDF"),
          ("preguntas respondidas. Las que no respondiste cuentan 0.", "questions answered. Unanswered questions score 0."),
          ("Nota final:", "Final mark:"), ("Respondidas", "Answered"), ("Aciertos", "Correct"), ("Puntos", "Marks"), (" puntos ·", " marks ·"),
          ("Nota ", "Mark "), ("Respuesta:", "Answer:"), ("'Verdadero','Falso'", "'True','False'"), ("Tema:", "Topic:"), ("Asignatura:", "Subject:"),
          ("Nivel:", "Level:"), ("Examen:", "Exam:"), ("preguntas", "questions"), ("Tienes <b>", "You have <b>"), ("minutos</b>. Pulsa «Empezar» para poner el "
          "cronómetro. Las preguntas de test se corrigen al momento; en las de desarrollo escribe tu respuesta, mira la respuesta modelo con sus "
          "criterios y ponte la nota.", "minutes</b>. Press «Start» to run the timer. Multiple-choice questions are marked instantly; for written "
          "questions write your answer, then check the model answer and its marking criteria and mark yourself."),
          ("Claves para el examen", "Exam keys"), ("Objetivos", "Objectives"), ("Temario", "Syllabus"), ("Sesiones", "Sessions"),
          ("Técnica:", "Technique:"), ("Lo dominas si:", "You've mastered it if:"), ("Hitos", "Milestones"), ("Consejos", "Tips"), ("Día ", "Day "),
          ("Ejemplos", "Examples"), ("Errores típicos", "Common mistakes"), ("Repaso rápido (último día)", "Quick review (last day)"),
          ("Consejos para el examen", "Exam tips"), ("Fórmulas y datos clave", "Key data"), ("Relaciones entre conceptos", "Links between concepts"),
          ("Anterior", "Previous"), ("Siguiente", "Next"), ("Girar", "Flip"), ("Barajar", "Shuffle"), ("Tarjeta ", "Card ")]


def _write(t: dict, kind: str, title: str, page: str) -> Path:
    if _is_en(t):
        for es_, en_ in sorted(_UI_EN, key=lambda x: -len(x[0])):
            page = page.replace(es_, re.sub(r"(?<=\w)'(?=\w)", "’", en_))     # never a bare ' inside the page's JS
        page = page.replace("<html lang='es'>", "<html lang='en'>")
    p = documents.unique_path(_folder(t), f"{kind}_{date.today():%Y-%m-%d}", ".html")
    p.write_text(page, encoding="utf-8")
    _open(p)
    _remember(t, kind, title, p)
    return p


_KIND = {"examen": "exam", "test": "test", "resumen": "summary", "plan": "plan", "tarjetas": "flashcards", "historia": "story"}


def _remember(t: dict, kind: str, title: str, p: Path):
    """Everything ZAR creates is kept in its memory (per topic) so it can be reopened without generating it again."""
    try:
        st = _state()
        tt = _topic(st, t["name"])
        if tt is None:
            return
        lib = tt.setdefault("library", [])
        lib.append({"kind": _KIND.get(kind, kind), "title": title, "file": str(p), "lang": "en" if _is_en(t) else "es",
                    "focus": t.get("_focus", ""), "created": datetime.now().isoformat(timespec="minutes")})
        tt["library"] = lib[-200:]
        _save(st)
    except Exception as e:
        _log(f"memoria: {e}")


def _saved(t: dict, kind: str = "", lang: str = "", focus=None, max_days: float = 0) -> list:
    st = _state()
    tt = _topic(st, t["name"]) or {}
    out = []
    for x in reversed(tt.get("library") or []):
        if kind and x.get("kind") != kind:
            continue
        if lang and x.get("lang") != lang:
            continue
        if focus is not None and documents._norm(x.get("focus", "")) != documents._norm(focus or ""):
            continue
        if max_days:
            try:
                if (datetime.now() - datetime.fromisoformat(x["created"])).total_seconds() > max_days * 86400:
                    continue
            except Exception:
                continue
        if Path(x.get("file", "")).exists():
            out.append(x)
    return out


def _reuse(t: dict, kind: str, what: str, focus=None, max_days: float = 0):
    old = _saved(t, kind, "en" if _is_en(t) else "es", focus, max_days)
    if not old:
        return None
    _open(Path(old[0]["file"]))
    return (f"Ya tenías {what} guardado ({old[0].get('created', '')[:16].replace('T', ' ')}): lo he abierto sin generarlo de nuevo. "
            "Si quiere uno nuevo, que lo diga y lo hago (regenerate=true).")


def _open(p: Path):
    try:
        if os.name == "nt":
            subprocess.Popen(["cmd", "/c", "start", "", "msedge", str(p)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            documents.open_file(p)
    except Exception:
        documents.open_file(p)


def _lis(items) -> str:
    return "<ul>" + "".join(f"<li>{_e(i)}</li>" for i in items or []) + "</ul>" if items else ""


# ───────────────────────── outputs ─────────────────────────
def make_plan(t: dict, days: int = 0, hours: float = 0, start: str = "") -> str:
    d0 = date.today()
    try:
        exam = date.fromisoformat(t.get("exam_date") or "")
    except ValueError:
        exam = None
    n = days or ((exam - d0).days if exam and exam > d0 else 14)
    n = max(1, min(n, 90))
    h = hours or t.get("hours_per_day") or (6 if n <= 3 else 2)
    task = f"""Crea un PLAN DE ESTUDIO PROFESIONAL de {n} días (del {d0.isoformat()} {'al examen del ' + exam.isoformat() if exam else 'en adelante'}), {h} h al día.
{('QUEDAN MUY POCOS DÍAS: haz un PLAN INTENSIVO DE EMERGENCIA. Divide cada día en bloques (mañana / tarde / noche, de 50 min con '
   '10 de descanso), prioriza lo que más peso tiene en el examen y lo más preguntado, usa repaso activo (contarlo en voz alta, tests, '
   'tarjetas), un simulacro corto cada día y un repaso final rápido la víspera; nada de leer pasivamente. Una "session" por bloque. ' if n <= 3 else '')}
Hazlo como lo haría un buen profesor/coach de estudio:
1. Divide el temario en unidades/apartados reales del tema (con su peso aproximado en el examen y dificultad).
2. Reparte las sesiones día a día con objetivos concretos y medibles, usando recuerdo activo, repaso espaciado (repasar lo visto a los 1, 3 y 7 días),
   práctica de ejercicios/preguntas tipo examen, y al menos 2 simulacros completos al final; deja 1 día de colchón si hay más de 7 días.
3. Cada sesión: tareas concretas (qué leer, qué esquema hacer, qué ejercicios, qué preguntarse), técnica y cómo saber que está dominado.
Devuelve SOLO JSON:
{{"title":"Plan de estudio: ...","overview":"2-3 frases","objectives":["..."],
 "syllabus":[{{"unit":"...","subtopics":["..."],"weight":"%","difficulty":"baja|media|alta"}}],
 "sessions":[{{"day":1,"date":"YYYY-MM-DD","minutes":120,"focus":"...","tasks":["..."],"technique":"...","check":"cómo comprobar que lo dominas"}}],
 "milestones":["..."],"tips":["..."]}}"""
    j = _generate(t, task)
    body = f"<div class='box'>{_e(j.get('overview'))}</div>"
    if j.get("objectives"):
        body += "<h2>Objetivos</h2>" + _lis(j["objectives"])
    if j.get("syllabus"):
        body += "<h2>Temario</h2><table><tr><th>Unidad</th><th>Contenidos</th><th>Peso</th><th>Dificultad</th></tr>" + "".join(
            f"<tr><td class='term'>{_e(u.get('unit'))}</td><td>{_e(', '.join(u.get('subtopics') or []))}</td><td>{_e(u.get('weight'))}</td><td>{_e(u.get('difficulty'))}</td></tr>"
            for u in j["syllabus"]) + "</table>"
    body += "<h2>Sesiones</h2>" + "".join(
        f"<div class='card'><span class='tag'>Día {_e(s.get('day'))}</span><span class='tag'>{_e(s.get('date'))}</span><span class='tag'>{_e(s.get('minutes'))} min</span>"
        f"<h3>{_e(s.get('focus'))}</h3>{_lis(s.get('tasks'))}<div><b>Técnica:</b> {_e(s.get('technique'))}</div>"
        f"<div><b>Lo dominas si:</b> {_e(s.get('check'))}</div></div>" for s in j.get("sessions") or [])
    if j.get("milestones"):
        body += "<h2>Hitos</h2>" + _lis(j["milestones"])
    if j.get("tips"):
        body += "<h2>Consejos</h2>" + _lis(j["tips"])
    p = _write(t, "plan", j.get("title") or "Plan de estudio", _page(j.get("title") or "Plan de estudio", _describe(t), body))
    t.setdefault("outputs", []).append(str(p))
    first = (j.get("sessions") or [{}])[0]
    return (f"Plan de {len(j.get('sessions') or [])} sesiones creado y abierto en Edge ({p.name}). "
            f"Hoy toca: {first.get('focus', '')}.")


STORY_CSS = """
.lang{position:sticky;top:0;background:var(--bg);padding:10px 0;z-index:3;display:flex;gap:6px}
.lang button{border:1px solid var(--acc);background:#fff;color:var(--acc);border-radius:99px;padding:6px 16px;font:inherit;cursor:pointer}
.lang button.on{background:var(--acc);color:#fff}
.ch p{font-size:17px;line-height:1.75;margin:0 0 14px}.ch .keys{font-size:14px;color:var(--soft)}
body.en .es,body.es .en{display:none}
"""


def _story_page(t: dict, j: dict, scope: str = "") -> str:
    def paras(txt):
        return "".join(f"<p>{_e(x.strip())}</p>" for x in str(txt or "").split("\n") if x.strip())
    body = ("<div class='lang noprint'><button id='bes' class='on'>Español</button><button id='ben'>English</button></div>"
            f"<div class='box'><span class='es'>{_e(j.get('intro_es'))}</span><span class='en'>{_e(j.get('intro_en'))}</span></div>")
    for i, c in enumerate(j.get("chapters") or [], 1):
        body += (f"<div class='ch'><h2><span class='es'>{i}. {_e(c.get('title_es'))}</span><span class='en'>{i}. {_e(c.get('title_en'))}</span></h2>"
                 f"<div class='es'>{paras(c.get('story_es'))}<div class='box keys'><b>Claves para el examen</b>{_lis(c.get('keys_es'))}</div></div>"
                 f"<div class='en'>{paras(c.get('story_en'))}<div class='box keys'><b>Exam keys</b>{_lis(c.get('keys_en'))}</div></div></div>")
    if j.get("epilogue_es") or j.get("epilogue_en"):
        body += (f"<h2><span class='es'>Epílogo</span><span class='en'>Epilogue</span></h2>"
                 f"<div class='es'>{paras(j.get('epilogue_es'))}</div><div class='en'>{paras(j.get('epilogue_en'))}</div>")
    prim = "en" if (j.get("chapters") or [{}])[0].get("story_en") and not (j.get("chapters") or [{}])[0].get("story_es") else \
        ("en" if j.get("_lang") == "en" else "es")
    script = (f"document.body.classList.add('{prim}');" + (f"ben.classList.add('on');bes.classList.remove('on');" if prim == "en" else "") +
              "bes.onclick=()=>{document.body.className='es';bes.classList.add('on');ben.classList.remove('on')};"
              "ben.onclick=()=>{document.body.className='en';ben.classList.add('on');bes.classList.remove('on')};")
    title = j.get("title_es") or j.get("title_en") or f"La historia de {t['name']}"
    page = _page(title, _describe(t) + (f" · {scope}" if scope else ""), body, script).replace("</style>", STORY_CSS + "</style>", 1)
    return page


STORY_STYLE = """como una HISTORIA que ENGANCHE a escucharla: empieza cada capítulo con un gancho (una escena, una pregunta, un misterio),
sitúa al oyente en el lugar y la época, presenta a los personajes con vida, crea tensión (¿quién ganará?, ¿qué decidirá el tribunal?),
usa comparaciones sencillas para lo difícil, háblale al oyente de tú y termina cada capítulo con un pequeño cliffhanger. Puedes
dramatizar escenas con frases breves, pero SIN inventar datos, decisiones ni citas: las citas reales del material, literales. Pensada para
ESCUCHARSE en voz alta: frases claras y con ritmo, 350–650 palabras por capítulo. Mantén los términos técnicos originales (en inglés si el
material los usa)."""
STORY_BATCH = 3


def _story_how(style: str) -> str:
    return CHISME if (not style or any(k in style.lower() for k in ("chisme", "cotilleo", "reality", "isla"))) else style


def _story_chapters(t: dict, outline: dict, a: int, b: int, style: str, en: bool) -> list:
    """Writes chapters a..b-1 of the outline (a few per call, so answers are never cut off)."""
    sfx = "_en" if en else "_es"
    chs = outline.get("chapters") or []
    plan = "\n".join(f"{k + 1}. {c.get('title' + sfx, '')} — cubre: {c.get('covers', '')}" for k, c in enumerate(chs))
    task = (f"Estás escribiendo, por partes, una historia del material contada {_story_how(style)}, {STORY_STYLE}\n"
            f"Índice completo de la historia:\n{plan}\n\n"
            f"Escribe AHORA SOLO los capítulos {a + 1} a {b}, siguiendo el índice: en cada uno cuenta COMPLETO lo que «cubre» (conceptos, "
            "artículos, secciones, casos con hechos/decisión/por qué, autores y fechas EXACTOS del material), sin repetir lo de otros capítulos. "
            + ("Escríbelos en INGLÉS (British English), con el tono de reality y chisme en inglés («girl, you won't believe what happened…»). "
               if en else "Escríbelos en ESPAÑOL. ")
            + 'Devuelve SOLO JSON: {"chapters":[{"n":1,"story":"párrafos separados por \\n\\n","keys":["3-6 claves para el examen"]}]}')
    kw = " ".join(f"{c.get('title' + sfx, '')} {c.get('covers', '')}" for c in chs[a:b])
    out = _generate(t, task, keywords=kw).get("chapters") or []
    res = []
    for k in range(a, b):
        c = next((x for x in out if int(x.get("n") or 0) == k + 1), None) or (out[k - a] if k - a < len(out) else None)
        res.append(c or {})
    return res


_STORY_GENERIC = {"histo", "cuent", "cuade", "capit", "chapt", "desde", "hasta", "leeme", "lee", "conta", "narra", "story",
                  "inici", "princ", "final", "sigue", "conti", "ultim", "guard", "anter", "otra", "misma", "espan", "ingle",
                  "engli", "spani", "chism", "reali", "toda", "todo", "entera", "compl", "estab", "conta", "conto", "conte"}


def _story_from_html(p: Path) -> dict | None:
    """Rebuild a saved story from its page (when the study memory lost it)."""
    try:
        h = p.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None
    def txt(x):
        return html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
    chs = []
    for blk in re.findall(r"<div class='ch'>(.*?)(?=<div class='ch'>|<h2><span class='es'>Epílogo|</body>|$)", h, re.S):
        c = {}
        for lg in ("es", "en"):
            mt = re.search(rf"<h2>.*?<span class='{lg}'>\d+\.\s*(.*?)</span>", blk, re.S)
            if mt:
                c["title_" + lg] = txt(mt.group(1))
            mb = re.search(rf"<div class='{lg}'>(.*?)<div class='box keys'>(.*?)</div></div>", blk, re.S)
            if mb:
                c["story_" + lg] = "\n\n".join(txt(x) for x in re.findall(r"<p>(.*?)</p>", mb.group(1), re.S) if txt(x))
                c["keys_" + lg] = [txt(x) for x in re.findall(r"<li>(.*?)</li>", mb.group(2), re.S) if txt(x)]
        if c.get("title_es") or c.get("title_en"):
            chs.append(c)
    if not chs or not any(c.get("story_es") or c.get("story_en") for c in chs):
        return None
    mt = re.search(r"<title>(.*?)</title>", h, re.S)
    intro = re.search(r"<div class='box'><span class='es'>(.*?)</span><span class='en'>(.*?)</span>", h, re.S)
    return {"chapters": chs, "i": 0, "title": txt(mt.group(1)) if mt else p.stem, "file": str(p), "style": "",
            "lang": "es" if any(c.get("story_es") for c in chs) else "en", "scope": "",
            "created": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="minutes"),
            "intro_es": txt(intro.group(1)) if intro else "", "intro_en": txt(intro.group(2)) if intro else "",
            "total": len(chs), "recovered": True}


def _all_stories(t: dict) -> list:
    """Every saved story this topic can use: its own, then other topics' (same subject saved under another name),
    then any story page on disk the memory forgot. Newest last."""
    own = [x for x in (t.get("stories") or []) if x.get("chapters")]
    if t.get("story") and t["story"].get("chapters") and all(x.get("file") != t["story"].get("file") for x in own):
        own.append(t["story"])
    if own:
        return own
    st = _state()
    others = []
    for name, tt in (st.get("topics") or {}).items():
        if documents._norm(name) == documents._norm(t.get("name", "")):
            continue
        same = _words(name) & _words(t.get("name", ""))
        for x in (tt.get("stories") or []) + ([tt["story"]] if tt.get("story") else []):
            if x and x.get("chapters") and same and all(o.get("file") != x.get("file") for o in others):
                others.append(x)
    if others:
        return others
    found = []
    try:
        base = documents.output_dir() / "Estudio"
        mine = documents._norm(documents.safe_name(t.get("name", ""), "tema"))
        pages = sorted(base.glob("*/historia_*.html"), key=lambda q: q.stat().st_mtime)
        pages = [q for q in pages if documents._norm(q.parent.name) == mine] or pages
        for q in pages[-6:]:
            x = _story_from_html(q)
            if x:
                found.append(x)
        if found:
            _log(f"historias recuperadas de las páginas guardadas: {len(found)}")
    except Exception as e:
        _log(f"no pude buscar historias en disco: {e}")
    return found


def _find_story(t: dict, scope: str, style: str):
    """A story already made for this topic (same part of the material) — reused instead of generating it again."""
    lib = _all_stories(t)
    if not lib:
        return None
    want = _words(scope) - _STORY_GENERIC
    want = {w for w in want if not w.isdigit()}
    best, score = None, -1.0
    for x in lib:
        have = _words(x.get("scope", ""))
        if not want and not have:
            sc = 1.0
        elif not want:
            sc = 0.5                                   # no part given: the latest story of the topic will do
        else:
            sc = len(want & have) / max(1, len(want | have))
        if style and x.get("style") and _story_how(style) != _story_how(x.get("style", "")):
            sc -= 0.5
        if sc >= score:
            best, score = x, sc
    return best if score >= 0.5 else None


def _reuse_story(t: dict, sto: dict, scope: str, style: str, narrate: bool, lang: str) -> str:
    en = lang == "en"
    chs = sto.get("chapters") or []
    j = {"title_es": sto.get("title", ""), "title_en": sto.get("title", ""), "intro_es": sto.get("intro_es", ""),
         "intro_en": sto.get("intro_en", ""), "chapters": chs, "_lang": sto.get("lang", "es")}
    p = Path(sto.get("file") or "")
    if not p.exists():                                  # the page was deleted: rebuild it from memory
        p = documents.unique_path(_folder(t), f"historia_{date.today():%Y-%m-%d}", ".html")
        sto["file"] = str(p)
    p.write_text(_story_page(t, j, sto.get("scope", scope)), encoding="utf-8")
    _open(p)
    last = int(sto.get("i", 0))
    sto["speak_lang"] = lang
    t["story"] = sto
    st = _state()
    st["topics"][t["name"]] = t
    _save(st)
    unfinished = any(not (c.get("story_es") or c.get("story_en")) for c in chs)
    need_lang = any(not c.get("story" + ("_en" if en else "_es")) for c in chs)
    if unfinished or need_lang:
        import threading
        prim_en = sto.get("lang") == "en"
        threading.Thread(target=_finish_story, args=(dict(t), j, {"chapters": chs}, sto.get("scope", scope), p,
                                                     sto.get("style", style), prim_en), daemon=True, name="zar-story-rest").start()
    head = (f"Ya tenías esta historia guardada ({len(chs)} capítulos): la he abierto en Edge sin generarla de nuevo"
            + (f" y la estoy pasando al {'inglés' if en else 'español'}" if need_lang else "") + ". ")
    if last > 0:
        head += (f"La última vez ibais por el capítulo {last + 1}: pregúntale si sigue desde ahí (study action=story_chapter "
                 f"chapter={last + 1}) o empieza de cero (study action=story_restart). Si lo que quiere es una historia NUEVA, "
                 "distinta, llama a study action=story con regenerate=true. ")
        if narrate:
            return head
    if not narrate:
        return head
    return head + _narrate(t, 0, lang, intro=True)


def make_story(t: dict, scope: str = "", style: str = "", narrate: bool = True, lang: str = "es", regenerate: bool = False) -> str:
    """The material told as an engaging story, in parts: first the outline and the first chapters (so ZAR starts telling it
    quickly), the rest is written in the background while it tells it; then the other language."""
    en = str(lang or "").lower().startswith(("en", "ing")) or _is_en(t)
    lang = "en" if en else "es"
    sfx = "_en" if en else "_es"
    if not regenerate:
        old = _find_story(t, scope, style)
        if old:
            return _reuse_story(t, old, scope, style, narrate, lang)
    otask = (f"Vas a contar {('esta parte del material: ' + scope) if scope else 'todo el material del tema'} como una historia por capítulos. "
             "Primero haz SOLO el ÍNDICE: un capítulo por cada lecture/apartado del material, en orden, sin saltarte ninguno entre el inicio y el "
             "final indicados (normalmente 8–20 capítulos). Para cada capítulo, en «covers», enumera con precisión qué apartados, conceptos, "
             "artículos, secciones, casos y autores del material debe contar. "
             + ("Títulos e intro en INGLÉS. " if en else "Títulos e intro en ESPAÑOL. ")
             + f"La intro, 2–3 frases {_story_how(style)}. "
             + 'Devuelve SOLO JSON: {"title' + sfx + '":"...","intro' + sfx + '":"...","chapters":[{"title' + sfx
             + '":"...","covers":"..."}],"spoken":"1 frase en español para decir al empezar"}')
    outline = _generate(t, otask)
    chs = [c for c in (outline.get("chapters") or []) if c.get("title" + sfx)] or [{"title" + sfx: t["name"], "covers": "todo"}]
    outline["chapters"] = chs
    first = _story_chapters(t, outline, 0, min(STORY_BATCH, len(chs)), style, en)
    for c, w in zip(chs, first):
        c["story" + sfx], c["keys" + sfx] = w.get("story", ""), w.get("keys") or []
    j = {"title" + sfx: outline.get("title" + sfx, ""), "intro" + sfx: outline.get("intro" + sfx, ""), "chapters": chs, "_lang": lang}
    title = j.get("title_es") or j.get("title_en") or f"La historia de {t['name']}"
    p = _write(t, "historia", title, _story_page(t, j, scope))
    t["story"] = {"chapters": chs, "i": 0, "title": title, "file": str(p), "style": style, "lang": lang, "scope": scope,
                  "created": datetime.now().isoformat(timespec="minutes"),
                  "intro_es": j.get("intro_es", ""), "intro_en": j.get("intro_en", ""), "total": len(chs)}
    st = _state()
    st["topics"][t["name"]] = t
    _save(st)
    import threading
    threading.Thread(target=_finish_story, args=(dict(t), j, outline, scope, p, style, en), daemon=True, name="zar-story-rest").start()
    head = (f"Historia de {len(chs)} capítulos empezada y abierta en Edge ({p.name}); los siguientes capítulos y la versión en "
            f"{'español' if en else 'inglés'} se van añadiendo mientras la cuentas. ")
    if not narrate:
        return head + str(outline.get("spoken", ""))
    r = _narrate(t, 0, lang, intro=True)
    st = _state()
    st["topics"][t["name"]] = t
    _save(st)
    return head + r


def _finish_story(t: dict, j: dict, outline: dict, scope: str, path: Path, style: str, en: bool):
    _writer_busy.add(str(path))
    try:
        _finish_story_(t, j, outline, scope, path, style, en)
    finally:
        _writer_busy.discard(str(path))


def _finish_story_(t: dict, j: dict, outline: dict, scope: str, path: Path, style: str, en: bool):
    sfx, other = ("_en", "_es") if en else ("_es", "_en")
    chs = j["chapters"]

    def publish():
        st = _state()
        tt = _topic(st, t["name"])
        if tt is None:
            return
        for x in ([tt.get("story")] if tt.get("story") else []) + (tt.get("stories") or []):
            if x and x.get("file") == str(path):
                x["chapters"] = chs
                x["complete"] = all(c.get("story_es") or c.get("story_en") for c in chs)
        path.write_text(_story_page(tt, j, scope), encoding="utf-8")
        _save(st)
    try:
        missing = [k for k, c in enumerate(chs) if not (c.get("story_es") or c.get("story_en"))]
        while missing:
            a = missing[0]
            b = min(a + STORY_BATCH, len(chs))
            missing = [k for k in missing if k >= b]
            full = bool(chs[a].get("src"))
            if full:
                b = min(a + 2, len(chs))                     # whole fragments are long: 2 per call
                missing = [k for k, c in enumerate(chs) if k >= b and not (c.get("story_es") or c.get("story_en"))]
            write = (lambda: _full_chapters(t, chs, a, b, en)) if full else (lambda: _story_chapters(t, outline, a, b, style, en))
            try:
                part = write()
            except Exception as e:
                _log(f"historia: capítulos {a + 1}-{b} fallaron ({e}); reintento")
                part = write()
            for c, w in zip(chs[a:b], part):
                c["story" + sfx], c["keys" + sfx] = w.get("story", ""), w.get("keys") or []
                if full and w.get("title"):
                    c["title" + sfx] = w["title"]
            publish()
            _log(f"historia: capítulos {a + 1}-{b} escritos")
        for c in chs:                                   # the other language, one chapter at a time (short answers)
            _ensure_lang(c, other)
        tr = {"title" + other: "", "intro" + other: ""}
        j.update({k: v for k, v in tr.items() if not j.get(k)})
        publish()
        _log("historia: completa en los dos idiomas")
    except Exception as e:
        _log(f"historia: no pude terminarla: {e}")


def _translate_story(topic: str, j: dict, scope: str, path: Path, src_lang: str = "es"):
    """The story in the other language (no materials needed: it translates), then the page is updated."""
    a_, b_ = ("_en", "_es") if src_lang == "en" else ("_es", "_en")
    try:
        from google.genai import types
        client = documents._gemini()
        src = json.dumps({"title" + a_: j.get("title" + a_), "intro" + a_: j.get("intro" + a_), "epilogue" + a_: j.get("epilogue" + a_),
                          "chapters": [{"title" + a_: c.get("title" + a_), "story" + a_: c.get("story" + a_), "keys" + a_: c.get("keys" + a_)}
                                       for c in j.get("chapters") or []]}, ensure_ascii=False)
        target = "natural, lively British English" if b_ == "_en" else "español de España natural y con chispa"
        prompt = (f"Translate this study story into {target}, keeping the same gossip/reality-show tone, every fact, date, section and "
                  f"case name exactly (legal terms stay in English), and the paragraph breaks. Return ONLY JSON with the same structure but "
                  f"keys ending in {b_} (title{b_}, intro{b_}, epilogue{b_}, chapters[].title{b_}/story{b_}/keys{b_}).\n\n" + src)
        cfg = types.GenerateContentConfig(response_mime_type="application/json", temperature=0.3, max_output_tokens=60000)
        r = None
        for model in STUDY_MODELS:
            try:
                r = client.models.generate_content(model=model, contents=[prompt], config=cfg)
                break
            except Exception as e:
                _log(f"traducción {model}: {e}")
        if r is None:
            return
        try:
            tr = documents._parse_json(r.text or "{}")
        except Exception:
            tr = _repair_json(r.text or "{}")
        for k in ("title", "intro", "epilogue"):
            j[k + b_] = tr.get(k + b_, "")
        for c, ce in zip(j.get("chapters") or [], tr.get("chapters") or []):
            for k in ("title", "story", "keys"):
                c[k + b_] = ce.get(k + b_, "")
        st = _state()
        t = _topic(st, topic)
        if t is not None:
            path.write_text(_story_page(t, j, scope), encoding="utf-8")
            if t.get("story"):
                t["story"]["chapters"] = j.get("chapters") or []
            _save(st)
        _log(f"historia: versión {'inglesa' if b_ == '_en' else 'española'} añadida")
    except Exception as e:
        _log(f"traducción falló: {e}")


def _repair_json(txt: str) -> dict:
    """Gemini sometimes returns JSON with a stray quote or cut at the end: try to rescue it before giving up."""
    t = txt.strip().strip("`")
    t = t[t.find("{"):] if "{" in t else t
    for cut in range(0, 4000, 1):
        cand = t if cut == 0 else t[:-cut]
        if not cand:
            break
        for tail in ("", "}", "]}", "\"}]}", "\"]}]}", "\"}]}]}", "}]}"):
            try:
                return json.loads(cand + tail)
            except Exception:
                pass
        if cut > 60 and cut % 200:
            continue
    raise ValueError("JSON roto")


def _log(msg: str):
    print(f"[ZAR] Estudio: {msg}")
    try:
        lf = documents._base_dir() / "memory" / "study_log.txt"
        lf.parent.mkdir(parents=True, exist_ok=True)
        with lf.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except Exception:
        pass


def _ensure_lang(c: dict, sfx: str):
    """A chapter not yet translated into the wanted language is translated right now (one quick call)."""
    if c.get("story" + sfx):
        return
    other = "_es" if sfx == "_en" else "_en"
    if not c.get("story" + other):
        return
    try:
        from google.genai import types
        target = "natural, lively British English" if sfx == "_en" else "español de España natural y con chispa"
        prompt = (f"Translate into {target}, same gossip/reality-show tone, all facts and legal names exact. Return ONLY JSON "
                  f'{{"title{sfx}":"...","story{sfx}":"...","keys{sfx}":["..."]}}\n\n'
                  + json.dumps({"title": c.get("title" + other), "story": c.get("story" + other), "keys": c.get("keys" + other)}, ensure_ascii=False))
        cfg = types.GenerateContentConfig(response_mime_type="application/json", temperature=0.3)
        for model in STUDY_MODELS:
            try:
                r = documents._gemini().models.generate_content(model=model, contents=[prompt], config=cfg)
                tr = _repair_json(r.text or "{}")
                for k in ("title", "story", "keys"):
                    if tr.get(k + sfx):
                        c[k + sfx] = tr[k + sfx]
                return
            except Exception as e:
                _log(f"traducción de capítulo {model}: {e}")
    except Exception as e:
        _log(f"traducción de capítulo: {e}")


def _narrate(t: dict, i: int, lang: str = "", intro: bool = False, from_para: int = 0, lead: str = "") -> str:
    """Hands ONE chapter (from a given paragraph) to ZAR to tell aloud (the live voice model narrates it)."""
    sto = t.get("story") or {}
    chs = sto.get("chapters") or []
    if not chs:
        return "Todavía no hay ninguna historia de este tema. Pídeme que te cuente el cuaderno como una historia."
    if i >= len(chs):
        return "Ya te he contado todos los capítulos. Ofrece hacer un test o un examen oral para comprobar lo que recuerda."
    i = max(0, i)
    sto["i"] = i
    c = chs[i]
    en = str(lang or sto.get("speak_lang") or sto.get("lang") or "es").lower().startswith(("en", "ing"))
    _ensure_lang(c, "_en" if en else "_es")
    text = c.get("story_en" if en else "story_es") or c.get("story_es") or c.get("story_en") or ""
    if not text.strip():
        _restart_story_writer(t)
        return (f"El capítulo {i + 1} todavía no está escrito (Gemini va lento ahora mismo). Dile en una frase que lo estás "
                f"terminando y que en un minuto sigues; cuando te lo pida (o si se queda callado un rato), llama a study action=story_chapter "
                f"chapter={i + 1}.")
    paras = [x for x in re.split(r"\n\s*\n|\n", text) if x.strip()] or [text]
    from_para = max(0, min(from_para, len(paras) - 1))
    sto["p0"], sto["np"] = from_para, len(paras)
    text = "\n\n".join(paras[from_para:])
    keys = c.get("keys_en" if en else "keys_es") or []
    pre = (sto.get("intro_en" if en else "intro_es") or "") if intro and i == 0 else ""
    sty = sto.get("style") or ""
    how = CHISME if (not sty or any(k in sty.lower() for k in ("chisme", "cotilleo", "reality", "isla"))) else sty
    where = "" if from_para == 0 else f" desde el párrafo {from_para + 1} de {len(paras)} (sin contar lo anterior)"
    return ((lead + " " if lead else "")
            + f"NARRA AHORA EN VOZ ALTA el capítulo {i + 1} de {len(chs)} ({c.get('title_en' if en else 'title_es', '')}){where} "
            f"{'en inglés' if en else 'en español'}: LÉELO PALABRA POR PALABRA, EXACTAMENTE como está escrito abajo, como quien lee "
            "un documento en voz alta con buena entonación y ritmo ágil. NO lo expliques, NO lo resumas, NO cambies palabras, NO añadas "
            "comentarios, introducciones ni preguntas entre medias, NO te saltes nada. Di primero el título del capítulo. "
            "ÓRDENES MIENTRAS LEES: «pausa/espera/para» → di solo «vale, en pausa» y espera callado; «sigue/continúa» → "
            "study action=story_resume; «repite lo último» → study action=story_back; una PREGUNTA sobre el tema → respóndela breve "
            "y luego study action=story_resume; «vuelve un poco atrás» → story_rewind amount=little; «al principio del capítulo» → "
            "story_rewind amount=chapter_start; «el capítulo anterior» → story_rewind amount=previous_chapter; «siguiente capítulo» → "
            "story_next; «capítulo N» → story_chapter. LAS PREGUNTAS DEL TEXTO (¿y sabes qué pasó?, ¿quién manda aquí?…) SON PARTE DE LA "
            "LECTURA: léelas y SIGUE leyendo sin parar ni esperar respuesta. Al terminar, lee las CLAVES tal cual y PARA, sin preguntar "
            "nada: ZAR pasa solo al siguiente capítulo.\n\n"
            + (f"[INTRO] {pre}\n\n" if pre else "")
            + f"[CAPÍTULO {i + 1}{', desde el párrafo ' + str(from_para + 1) if from_para else ''}] {text}\n\n[CLAVES] " + " · ".join(keys))


_writer_busy = set()


def _restart_story_writer(t: dict):
    """A chapter is missing and nobody is writing it (the background writer failed): start writing the rest again."""
    sto = t.get("story") or {}
    key = sto.get("file", "")
    if not key or key in _writer_busy:
        return
    chs = sto.get("chapters") or []
    if all(c.get("story_es") or c.get("story_en") for c in chs):
        return
    import threading
    en = sto.get("lang") == "en"
    j = {"title" + ("_en" if en else "_es"): sto.get("title", ""), "intro_es": sto.get("intro_es", ""),
         "intro_en": sto.get("intro_en", ""), "chapters": chs, "_lang": sto.get("lang", "es")}

    def run():
        _writer_busy.add(key)
        try:
            _finish_story(dict(t), j, {"chapters": chs}, sto.get("scope", ""), Path(key), sto.get("style", ""), en)
        finally:
            _writer_busy.discard(key)
    threading.Thread(target=run, daemon=True, name="zar-story-rest").start()


def _cur_chapter_paras():
    st = _state()
    t = _topic(st)
    sto = (t or {}).get("story") or {}
    chs = sto.get("chapters") or []
    i = min(int(sto.get("i", 0)), len(chs) - 1)
    if i < 0:
        return st, t, []
    en = str(sto.get("speak_lang") or sto.get("lang") or "es").lower().startswith(("en", "ing"))
    text = chs[i].get("story_en" if en else "story_es") or chs[i].get("story_es") or chs[i].get("story_en") or ""
    return st, t, [x for x in re.split(r"\n\s*\n|\n", text) if x.strip()]


def _sentences(p: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?…])\s+", p.strip()) if x.strip()]


def reading_plan() -> dict | None:
    """What the last «NARRA AHORA» handed out, for the reading voice: chapter title, paragraphs from where it starts, keys."""
    try:
        t = _topic(_state())
        sto = (t or {}).get("story") or {}
        chs = sto.get("chapters") or []
        i = int(sto.get("i", 0))
        if not (0 <= i < len(chs)):
            return None
        c = chs[i]
        en = str(sto.get("speak_lang") or sto.get("lang") or "es").lower().startswith(("en", "ing"))
        sfx = "_en" if en else "_es"
        text = c.get("story" + sfx) or c.get("story_es") or c.get("story_en") or ""
        paras = [x for x in re.split(r"\n\s*\n|\n", text) if x.strip()]
        p0 = max(0, min(int(sto.get("p0", 0)), len(paras) - 1)) if paras else 0
        keys = c.get("keys" + sfx) or c.get("keys_es") or []
        return {"i": i, "total": len(chs), "p0": p0, "paras": paras, "lang": "en" if en else "es",
                "title": c.get("title" + sfx) or c.get("title_es") or "", "keys": [str(k) for k in keys if k]}
    except Exception as e:
        _log(f"plan de lectura: {e}")
        return None


def set_read_position(para: int):
    """The reading voice was paused at this paragraph: «sigue / repite / vuelve atrás» start from here."""
    try:
        st = _state()
        t = _topic(st)
        if t and t.get("story"):
            t["story"]["p0"] = int(para)
            st["topics"][t["name"]] = t
            _save(st)
    except Exception:
        pass


# ───────────────────────── reading documents ─────────────────────────
_DOC_CACHE: dict = {}
_ES_MARK = re.compile(r"[¿¡ñáéíóú]|\b(el|la|los|las|del|que|una|por|para|con|según|también|está|son|sus|lo|al|se|es|y|en|un|de)\b", re.I)
_EN_MARK = re.compile(r"\b(the|of|and|is|are|was|were|to|in|it|has|have|with|by|for|which|that|this|on|be)\b", re.I)


def _doc_candidates(t: dict | None) -> list[Path]:
    out = list(_sources(t)) if t else []
    for d in notebook_dirs():
        try:
            out += [q for q in d.rglob("*") if q.suffix.lower() in (".html", ".htm", ".pdf", ".docx", ".txt", ".md")]
        except Exception:
            pass
    try:
        dl = Path.home() / "Downloads"
        out += [q for q in dl.glob("*") if q.suffix.lower() in (".html", ".htm", ".pdf", ".docx", ".txt", ".md")]
    except Exception:
        pass
    seen, res = set(), []
    for q in out:
        k = str(q).lower()
        if k not in seen and q.exists():
            seen.add(k)
            res.append(q)
    return res


def _pick_doc(t: dict | None, name: str = "") -> Path | None:
    """«el documento que te he pasado» = the material added last (else the newest notebook of the topic);
    with a name → the file whose name matches it best."""
    cands = _doc_candidates(t)
    if not cands:
        return None
    if name.strip():
        want = _words(name) - _STORY_GENERIC - {"docum", "archi", "pasad", "leeme", "entero", "compl"}
        if want:
            best = max(cands, key=lambda q: (len(want & _words(q.stem)), q.stat().st_mtime))
            if want & _words(best.stem):
                return best
    mats = [Path(x) for x in (t or {}).get("materials", []) if Path(x).exists()]
    if mats:
        return mats[-1]
    own = list(_sources(t)) if t else []
    return max(own or cands, key=lambda q: q.stat().st_mtime)


def _readable_paras(p: Path, lang: str = "es") -> list[str]:
    """The document as paragraphs to read aloud, in one language (bilingual notebooks: only that language's text)."""
    key = (str(p), p.stat().st_mtime, lang)
    if key in _DOC_CACHE:
        return _DOC_CACHE[key]
    ext = p.suffix.lower()
    if ext in (".html", ".htm"):
        raw = p.read_text(encoding="utf-8", errors="ignore")
        body = re.sub(r"(?is)<style.*?</style>|<svg.*?</svg>|<!--.*?-->", " ", raw)
        strings = []
        for js in re.findall(r"(?is)<script[^>]*>(.*?)</script>", body):
            for m in re.finditer(r'"((?:[^"\\]|\\.){12,})"', js):
                sx = m.group(1)
                if re.search(r"[{};=<>]|function|\bvar\b|querySelector|innerHTML", sx) and len(re.findall(r"[A-Za-zÁÉÍÓÚáéíóúñ]{3,}", sx)) < 4:
                    continue
                try:
                    sx = json.loads('"' + sx + '"')
                except Exception:
                    pass
                strings.append(sx)
        vis = re.sub(r"(?is)<script.*?</script>", " ", body)
        vis = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr|section)>", "\n", vis)
        vis = html.unescape(re.sub(r"(?s)<[^>]+>", " ", vis))
        lines = [re.sub(r"\s+", " ", x).strip() for x in vis.split("\n")] + [re.sub(r"<[^>]+>", " ", html.unescape(x)).strip() for x in strings]
        def lang_of(x):
            e = len(_ES_MARK.findall(x))
            n = len(_EN_MARK.findall(x))
            return "es" if e > n else ("en" if n > e else "both")
        tags = [lang_of(x) for x in lines]
        n_es, n_en = tags.count("es"), tags.count("en")
        if n_es >= 20 and n_en >= 20:                     # bilingual notebook: keep one language (+ names/numbers)
            lines = [x for x, g in zip(lines, tags) if g in (lang, "both")]
        text = "\n".join(lines)
    elif ext == ".pdf":
        text = _pdf_text(p)
    else:
        text = documents.read_text(p)
    paras, seen = [], set()
    for x in re.split(r"\n\s*\n|\n", text):
        x = re.sub(r"\s+", " ", x).strip()
        if len(x.split()) < 2 and not re.match(r"^[A-ZÁÉÍÓÚ0-9]", x):
            continue                                      # buttons, icons, stray symbols
        k = documents._norm(x)
        if not k or k in seen:
            continue
        seen.add(k)
        paras.append(x)
    _DOC_CACHE[key] = paras
    return paras


def _cut_scope(paras: list[str], scope: str) -> list[str]:
    """«desde X (hasta Y)» → only that part."""
    m = re.search(r"(?:desde|from)\s+(?:el |la |los |las |the )?(.+?)(?:\s+(?:hasta|to|until)\s+(?:el |la |the )?(.+))?$", scope or "", re.I)
    if not m:
        return paras
    def find(words, start=0):
        w = _words(words) - _STORY_GENERIC
        if not w:
            return None
        for k in range(start, len(paras)):
            if len(w & _words(paras[k])) >= max(1, (len(w) + 1) // 2):
                return k
        return None
    a = find(m.group(1)) or 0
    b = find(m.group(2), a + 1) if m.group(2) else None
    if b is not None:                                    # «hasta X» includes X's section: up to the next heading-ish line
        nxt = next((k for k in range(b + 1, len(paras)) if len(paras[k].split()) <= 8 and paras[k][:1].isupper()), len(paras))
        return paras[a:nxt]
    return paras[a:]


def read_doc(t: dict | None, name: str = "", lang: str = "es", scope: str = "", resume: bool = False) -> str:
    st = _state()
    rd = (t or {}).get("reading") or {}
    p = Path(rd["file"]) if (resume and rd.get("file") and Path(rd["file"]).exists()) else _pick_doc(t, name)
    if p is None:
        return "No encuentro ningún documento. Pídele que lo guarde en Documentos\\ZAR\\Cuadernos o en Descargas."
    lang = "en" if str(lang or rd.get("lang") or "es").lower().startswith(("en", "ing")) else "es"
    paras = _readable_paras(p, lang)
    if not paras:
        return f"No he podido sacar texto de {p.name}."
    start = 0
    if resume and rd.get("file") == str(p):
        start = int(rd.get("pos", 0))
    elif scope:
        part = _cut_scope(paras, scope)
        start = paras.index(part[0]) if part else 0
    _DOC_CACHE["__plan__"] = {"file": str(p), "paras": paras, "start": start, "lang": lang}
    if t:
        t["reading"] = {"file": str(p), "pos": start, "lang": lang, "n": len(paras)}
        st["topics"][t["name"]] = t
        _save(st)
    words = sum(len(x.split()) for x in paras[start:])
    _log(f"lectura literal: {p.name}, desde el párrafo {start + 1} de {len(paras)}")
    return (f"LEER DOCUMENTO: {p.name} — {len(paras) - start} párrafos (~{max(1, round(words / 160))} min de lectura), "
            "palabra por palabra con la voz de lectura.")


def doc_plan() -> dict | None:
    return _DOC_CACHE.get("__plan__")


def set_doc_position(pos: int):
    try:
        st = _state()
        t = _topic(st)
        if t and t.get("reading"):
            t["reading"]["pos"] = int(pos)
            st["topics"][t["name"]] = t
            _save(st)
    except Exception:
        pass


# ───────────────────────── «chisme» version of the WHOLE document ─────────────────────────
FULL_CHUNK = 4500


def _full_chapters(t: dict, chs: list, a: int, b: int, en: bool) -> list:
    """Rewrite fragments a..b-1 of the document ENTIRELY in gossip tone (nothing summarised, nothing left out)."""
    frag = "\n\n".join(f"=== FRAGMENTO {k + 1} ===\n{chs[k].get('src', '')}" for k in range(a, b))
    task = (f"Abajo tienes {b - a} fragmento(s) de un documento de estudio. Reescribe CADA fragmento ENTERO {CHISME}\n"
            "REGLAS: es la versión cotilleo del documento, NO un resumen: conserva TODA la información de cada fragmento — cada "
            "concepto, definición, caso (hechos, decisión y por qué), artículo, sección, autor, fecha, cita y ejemplo —, en el mismo "
            "orden, sin saltarte nada; longitud parecida al original (o mayor). Los nombres propios, casos, leyes y términos técnicos "
            "se mantienen exactos. "
            + ("Escríbelo en INGLÉS (British English) con tono de reality. " if en else "Escríbelo en ESPAÑOL (traduce lo que esté en inglés, dejando entre paréntesis el término original). ")
            + 'Devuelve SOLO JSON: {"chapters":[{"n":1,"title":"título corto con gancho","story":"párrafos separados por \\n\\n",'
            '"keys":["3-6 claves para el examen"]}]} con un capítulo por fragmento, n = número del fragmento.')
    out = _generate(t, task, own_text=frag).get("chapters") or []
    res = []
    for k in range(a, b):
        c = next((x for x in out if int(x.get("n") or 0) == k + 1), None) or (out[k - a] if k - a < len(out) else None)
        res.append(c or {})
    return res


def make_full_story(t: dict, name: str = "", scope: str = "", lang: str = "es", narrate: bool = True) -> str:
    en = str(lang or "").lower().startswith(("en", "ing"))
    sfx = "_en" if en else "_es"
    p = _pick_doc(t, name)
    if p is None:
        return "No encuentro el documento para contarlo en cotilleo."
    for x in (t.get("stories") or []):                   # already made for this document: reuse it
        if x.get("full") and x.get("src_file") == str(p) and x.get("scope", "") == scope and x.get("chapters"):
            return _reuse_story(t, x, scope, "chisme", narrate, "en" if en else "es")
    paras = _cut_scope(_readable_paras(p, "en" if en else "es"), scope)
    chunks = _chunks("\n\n".join(paras), FULL_CHUNK)
    chs = [{"src": c, "title" + sfx: f"Parte {k + 1}"} for k, c in enumerate(chunks)]
    if not chs:
        return f"No he podido sacar texto de {p.name}."
    first = _full_chapters(t, chs, 0, min(2, len(chs)), en)
    for c, w in zip(chs, first):
        c["story" + sfx], c["keys" + sfx] = w.get("story", ""), w.get("keys") or []
        if w.get("title"):
            c["title" + sfx] = w["title"]
    title = f"{p.stem} — versión cotilleo completa"
    j = {"title" + sfx: title, "intro" + sfx: "", "chapters": chs, "_lang": "en" if en else "es"}
    page = _write(t, "historia", title, _story_page(t, j, scope))
    t["story"] = {"chapters": chs, "i": 0, "title": title, "file": str(page), "style": "chisme", "lang": "en" if en else "es",
                  "scope": scope, "created": datetime.now().isoformat(timespec="minutes"), "intro_es": "", "intro_en": "",
                  "total": len(chs), "full": True, "src_file": str(p)}
    st = _state()
    st["topics"][t["name"]] = t
    _save(st)
    import threading
    threading.Thread(target=_finish_story, args=(dict(t), j, {"chapters": chs}, scope, page, "chisme", en),
                     daemon=True, name="zar-story-rest").start()
    head = (f"Versión cotilleo COMPLETA de {p.name}: {len(chs)} partes (todo el documento, sin resumir); se van escribiendo "
            "mientras la lees. ")
    if not narrate:
        return head
    r = _narrate(t, 0, "en" if en else "es")
    st = _state()
    st["topics"][t["name"]] = t
    _save(st)
    return head + r


def story_progress(said: str) -> tuple[int, int, int]:
    """(paragraph, sentence in it, paragraphs) where ZAR stopped reading, from the words it actually said.
    Used to notice that ZAR stopped in the middle (for example after a question in the text)."""
    try:
        _, t, paras = _cur_chapter_paras()
        if not paras:
            return (0, 0, 0)
        norm = lambda x: [w for w in re.split(r"[^a-z0-9]+", documents._norm(x)) if len(w) > 2]
        tail = norm(said)[-8:]
        p0 = int(((t or {}).get("story") or {}).get("p0", 0))
        best, score = (p0, 0), 0.0
        for k in range(p0, len(paras)):
            for j, sen in enumerate(_sentences(paras[k])):
                ws = norm(sen)
                if not ws:
                    continue
                # how well the END of what was said matches the END of this sentence
                end = ws[-len(tail):] if len(ws) >= len(tail) else ws
                sc = len(set(tail[-len(end):]) & set(end)) / max(1, len(end))
                if sc >= score and sc >= 0.5:
                    best, score = (k, j), sc
        return (best[0], best[1], len(paras))
    except Exception:
        return (0, 0, 0)


def continue_reading(para: int, sent: int) -> str:
    """ZAR stopped in the middle of a chapter: carry on from the sentence after the last one it read."""
    st, t, paras = _cur_chapter_paras()
    if not t or not paras:
        return ""
    sens = _sentences(paras[para]) if para < len(paras) else []
    if sent + 1 < len(sens):
        start_para, rest = para, " ".join(sens[sent + 1:])
    else:
        start_para, rest = para + 1, None
    if start_para >= len(paras):
        return ""
    r = _narrate(t, int(t["story"].get("i", 0)), from_para=start_para,
                 lead="SIGUE LEYENDO sin decir nada antes (ni «sigo», ni comentarios), justo desde aquí:")
    if rest:
        r = r.replace(paras[start_para], rest, 1)
    st["topics"][t["name"]] = t
    _save(st)
    return r


def _heard_para(sto: dict) -> int:
    """Paragraph the listener had reached when they cut in (from how much of that narration was actually played)."""
    p0, np_ = int(sto.get("p0", 0)), int(sto.get("np", 0))
    if np_ <= 1:                                     # not stored yet: count the paragraphs of the current chapter
        chs = sto.get("chapters") or []
        i = min(int(sto.get("i", 0)), max(0, len(chs) - 1))
        txt = (chs[i].get("story_es") or chs[i].get("story_en") or "") if chs else ""
        np_ = max(1, len([x for x in re.split(r"\n\s*\n|\n", txt) if x.strip()]))
    frac = max(0.0, min(1.0, float(LAST_FRAC or 0.0)))
    return max(p0, min(np_ - 1, p0 + int(frac * (np_ - p0))))


def make_summary(t: dict, focus: str = "", length: str = "completo") -> str:
    task = f"""Haz un RESUMEN PROFESIONAL del tema ({length}{', centrado en: ' + focus if focus else ''}), como los apuntes perfectos de un/a buen/a profesor/a:
estructurado por apartados del temario, con las ideas clave explicadas (no solo nombradas), definiciones exactas, ejemplos, fórmulas/fechas/autores si los hay,
relaciones entre conceptos, errores típicos de examen y un repaso de 10 puntos para el último día.
Devuelve SOLO JSON:
{{"title":"Resumen: ...","intro":"...","sections":[{{"heading":"...","explanation":"párrafo(s) claros","points":["..."],
 "key_terms":[{{"term":"...","definition":"..."}}],"examples":["..."]}}],"formulas":["..."],"connections":["..."],
 "common_mistakes":["..."],"quick_review":["..."],"exam_tips":["..."],"spoken":"resumen de 3 frases para decirlo en voz alta"}}"""
    j = _generate(t, task)
    body = f"<div class='box'>{_e(j.get('intro'))}</div>"
    for s in j.get("sections") or []:
        body += f"<h2>{_e(s.get('heading'))}</h2><p>{_e(s.get('explanation')).replace(chr(10), '<br>')}</p>" + _lis(s.get("points"))
        if s.get("key_terms"):
            body += "<table>" + "".join(f"<tr><td class='term'>{_e(k.get('term'))}</td><td>{_e(k.get('definition'))}</td></tr>" for k in s["key_terms"]) + "</table>"
        if s.get("examples"):
            body += "<div class='box'><b>Ejemplos</b>" + _lis(s["examples"]) + "</div>"
    for key, title in (("formulas", "Fórmulas y datos clave"), ("connections", "Relaciones entre conceptos"),
                       ("common_mistakes", "Errores típicos"), ("quick_review", "Repaso rápido (último día)"), ("exam_tips", "Consejos para el examen")):
        if j.get(key):
            body += f"<h2>{title}</h2>" + _lis(j[key])
    p = _write(t, "resumen", j.get("title") or "Resumen", _page(j.get("title") or "Resumen", _describe(t), body))
    return f"Resumen abierto en Edge ({p.name}). {j.get('spoken', '')}"


QUESTION_RULES = """Reglas de calidad de las preguntas (obligatorias):
- TODAS sobre el tema y su temario; repartidas entre TODOS los apartados y TODOS los materiales adjuntos (cuadernos incluidos), no solo uno (indica el apartado en "topic").
- Nivel real de examen de {level}: nada de preguntas obvias. Mezcla niveles de Bloom: como mucho un 25 % de «recordar»;
  el resto «comprender», «aplicar», «analizar» y «evaluar» (casos prácticos, ejercicios, comparar, justificar, detectar errores).
- Dificultad pedida: {difficulty}.
- En test: 4 opciones, una sola correcta, distractores plausibles basados en errores típicos (nada de «todas las anteriores»), opciones de longitud parecida.
- Cada pregunta con la respuesta correcta y una explicación breve de POR QUÉ (y por qué fallan las otras opciones en test).
- En preguntas abiertas: respuesta modelo y criterios de corrección con puntos."""


def _questions(t: dict, n: int, types_: str, difficulty: str, purpose: str) -> list:
    """Big sets are asked in two halves AT THE SAME TIME (first / second half of the syllabus): about twice as fast."""
    if n >= 12:
        from concurrent.futures import ThreadPoolExecutor
        h1 = n // 2
        low = getattr(_LOW, "on", False)

        def _q1(*args):
            _LOW.on = low                            # keep the caller's priority in the worker thread
            return _questions_one(*args)
        with ThreadPoolExecutor(2) as ex:
            f1 = ex.submit(_q1, t, h1, types_, difficulty, purpose, "de ESTA PARTE del material (la primera mitad del temario)", (0, 2))
            f2 = ex.submit(_q1, t, n - h1, types_, difficulty, purpose, "de ESTA PARTE del material (la segunda mitad del temario)", (1, 2))
            (q1, title), (q2, _) = f1.result(), f2.result()
        return (q1 + q2)[:n], title
    return _questions_one(t, n, types_, difficulty, purpose, "")


def _questions_one(t: dict, n: int, types_: str, difficulty: str, purpose: str, part: str, slice_=None) -> list:
    task = (f"Crea {n} preguntas {part} para {purpose}. Tipos: {types_}.\n"
            + QUESTION_RULES.format(level=t.get("level") or "su curso", difficulty=difficulty) +
            """\nDevuelve SOLO JSON:
{"title":"...","questions":[{"type":"mcq|tf|short|long|problem","topic":"apartado","bloom":"recordar|comprender|aplicar|analizar|evaluar",
 "difficulty":1,"question":"...","options":["A","B","C","D"],"answer":"texto exacto de la opción correcta o respuesta modelo",
 "explanation":"...","points":1,"rubric":["criterio (puntos)"]}]}""")
    j = _generate(t, task, part=slice_)
    qs = [q for q in (j.get("questions") or []) if q.get("question")]
    for _ in range(2):                                   # the model sometimes returns fewer than asked
        if len(qs) >= n:
            break
        more = _generate(t, task.replace(f"Crea {n} preguntas {part}", f"Crea {n - len(qs)} preguntas {part} NUEVAS (distintas de estas: "
                                          + " | ".join(q["question"][:80] for q in qs) + ")"), part=slice_)
        qs += [q for q in (more.get("questions") or []) if q.get("question")]
    return qs[:n], j.get("title")


# ───────────────────────── question bank (exams in seconds) ─────────────────────────
BANK_TARGET = 30
_REFILLING: set = set()
_EXAM_TYPES = ("como un examen real del nivel: mayoría de test (mcq) y verdadero/falso (tf), algunas de respuesta corta (short) y "
               "2-3 de desarrollo o casos prácticos (long/problem) con más puntos")


def _bank_sig(t: dict) -> str:
    try:
        return "|".join(f"{p.name}:{int(p.stat().st_mtime)}" for p in _sources(t))
    except Exception:
        return ""


def _bank_take(t: dict, lang: str, n: int):
    """Takes n ready-made questions from the bank (prepared in the background), varied across the syllabus."""
    st = _state()
    tt = _topic(st, t["name"])
    if tt is None:
        return None
    bank = tt.get("bank") or {}
    if bank.get("sig") != _bank_sig(tt):
        return None
    pool = bank.get(lang) or []
    if len(pool) < n:
        return None
    by_topic: dict = {}
    for q in pool:
        by_topic.setdefault(q.get("topic", ""), []).append(q)
    picked = []
    while len(picked) < n and any(by_topic.values()):     # round-robin over the syllabus parts
        for k in list(by_topic):
            if by_topic[k] and len(picked) < n:
                picked.append(by_topic[k].pop(0))
    bank[lang] = [q for q in pool if q not in picked]
    tt["bank"] = bank
    _save(st)
    return picked


def bank_refill(topic: str, lang: str):
    """Background: keeps BANK_TARGET exam questions ready for this topic and language."""
    key = (topic, lang)
    if key in _REFILLING:
        return
    _REFILLING.add(key)
    _LOW.on = True                                  # low priority: what you ask for always goes first
    try:
        import time as _t
        _t.sleep(float(__import__("os").environ.get("ZAR_BANK_DELAY", "20")))
        st = _state()
        t = _topic(st, topic)
        if t is None:
            return
        sig = _bank_sig(t)
        bank = t.get("bank") or {}
        if bank.get("sig") != sig:
            bank = {"sig": sig}
        have = len(bank.get(lang) or [])
        if have >= BANK_TARGET * 0.6:
            return
        tl = dict(t, lang=lang)
        qs, _ = _questions(tl, BANK_TARGET - have, _EXAM_TYPES, "alta, como un examen real", "un banco de preguntas de examen")
        st = _state()
        t = _topic(st, topic)
        if t is None:
            return
        b2 = t.get("bank") or {}
        if b2.get("sig") != sig:
            b2 = {"sig": sig}
        b2[lang] = (b2.get(lang) or []) + qs
        t["bank"] = b2
        _save(st)
        _log(f"banco de preguntas ({lang}): {len(b2[lang])} listas")
    except Exception as e:
        _log(f"banco de preguntas: {e}")
    finally:
        _LOW.on = False
        _REFILLING.discard(key)


def _bank_refill_bg(t: dict):
    import threading
    lang = "en" if _is_en(t) else "es"
    threading.Thread(target=bank_refill, args=(t["name"], lang), daemon=True, name="zar-bank").start()


def make_quiz(t: dict, n: int = 15, difficulty: str = "media-alta", types_: str = "") -> str:
    lang_ = "en" if _is_en(t) else "es"
    pre = None if types_ else _bank_take(t, lang_, n)
    if pre:
        qs, title = pre, ("Self-test" if lang_ == "en" else "Test de autoevaluación") + f": {t['name']}"
    else:
        qs, title = _questions(t, n, types_ or "mayoría de test (mcq) con alguna de verdadero/falso (tf) y 3-4 de respuesta corta (short)",
                               difficulty, "un test de autoevaluación")
    _bank_refill_bg(t)
    data = json.dumps(qs, ensure_ascii=False).replace("</", "<\\/")
    body = "<div class='score noprint' id='score'></div><div id='qs'></div><div class='noprint'><button class='btn' id='fin'>Corregir todo</button><button class='btn sec' id='retry'>Repetir solo las falladas</button><button class='btn' id='rep'>Copiar informe para mi chat de estudios</button></div>"
    script = r"""const Q=%s;let ans={},only=null;const E=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function norm(s){return String(s||'').toLowerCase().replace(/^[a-d][\).:-]\s+/,'').replace(/[\s.]+$/,'').trim()}
function isOk(q,o){if(o==='__ok')return true;if(o==='__bad'||o===undefined)return false;const a=norm(q.answer),b=norm(o);if(!a||!b)return false;
 if(a===b)return true;const L=String(q.answer||'').trim().toLowerCase().match(/^([a-d])(\)|\.|$)/);if(L&&q.options){const k='abcd'.indexOf(L[1]);if(norm(q.options[k])===b)return true}
 return a.length>12&&(a.includes(b)||b.includes(a))}
function draw(){let h='';Q.forEach((q,i)=>{if(only&&!only.has(i))return;h+=`<div class="card" id="q${i}"><span class="tag">${E(q.topic)}</span>${q.bloom?`<span class="tag">${E(q.bloom)}</span>`:''}<h3>${i+1}. ${E(q.question)}</h3>`;
 if(q.type==='mcq'||q.type==='tf'){const op=q.type==='tf'&&!(q.options||[]).length?['Verdadero','Falso']:q.options;op.forEach(o=>h+=`<label class="opt" data-i="${i}" data-o="${E(o)}">${E(o)}</label>`)}
 else h+=`<textarea data-i="${i}" placeholder="Escribe tu respuesta"></textarea><button class="btn sec" data-show="${i}">Ver respuesta modelo</button>`;
 h+=`<div class="exp"><b>Respuesta:</b> ${E(q.answer)}<br>${E(q.explanation)}${(q.rubric||[]).length?'<br><b>Criterios:</b> '+q.rubric.map(E).join(' · '):''}</div></div>`});
 document.getElementById('qs').innerHTML=h;
 document.querySelectorAll('.opt').forEach(l=>l.onclick=()=>{const i=+l.dataset.i;if(ans[i]!==undefined)return;ans[i]=l.dataset.o;const q=Q[i];
  const ok=isOk(q,l.dataset.o);l.classList.add(ok?'ok':'bad');if(!ok)document.querySelectorAll(`.opt[data-i="${i}"]`).forEach(x=>{if(isOk(q,x.dataset.o))x.classList.add('ok')});
  document.getElementById('q'+i).classList.add('show');score()});
 document.querySelectorAll('[data-show]').forEach(b=>b.onclick=()=>{const i=+b.dataset.show;document.getElementById('q'+i).classList.add('show');
  if(ans[i]===undefined){ans[i]=confirm('¿Tu respuesta era correcta?')?'__ok':'__bad';score()}});score()}
function score(){let ok=0,done=0,auto=0;Q.forEach((q,i)=>{if(ans[i]===undefined)return;done++;if(isOk(q,ans[i]))ok++});
 document.getElementById('score').textContent=`Respondidas ${done}/${Q.length} · Aciertos ${ok}`+(done?` (${Math.round(ok/done*100)} %%)`:'')}
document.getElementById('fin').onclick=()=>document.querySelectorAll('.card').forEach(c=>c.classList.add('show'));
const META=%s, CHAT=%s;
document.getElementById('retry').onclick=()=>{only=new Set(Q.map((q,i)=>i).filter(i=>!isOk(Q[i],ans[i])));ans={};draw()};draw();""" % (data, json.dumps(_describe(t), ensure_ascii=False), json.dumps(_state().get("chat_url") or "")) + QUIZ_REPORT_JS
    p = _write(t, "test", title or "Test", _page(title or f"Test: {t['name']}", _describe(t) + f" · {len(qs)} preguntas", body, script))
    return f"Test de {len(qs)} preguntas sobre «{t['name']}» abierto en Edge ({p.name}). Corrige solo y explica cada respuesta."


EXAM_JS = r"""
const E=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function norm(s){return String(s||'').toLowerCase().replace(/^[a-d][\).:-]\s+/,'').replace(/[\s.]+$/,'').trim()}
function isOk(q,o){const a=norm(q.answer),b=norm(o);if(!a||!b)return false;if(a===b)return true;
 const L=String(q.answer||'').trim().toLowerCase().match(/^([a-d])(\)|\.|$)/);if(L&&q.options){const k='abcd'.indexOf(L[1]);if(norm(q.options[k])===b)return true}
 return a.length>12&&(a.includes(b)||b.includes(a))}
const pts=q=>+q.points||1, TOTAL=Q.reduce((s,q)=>s+pts(q),0);let got={},ans={},left=MIN*60,timer=null,ended=false;
function draw(){let h='';Q.forEach((q,i)=>{h+=`<div class="card" id="q${i}"><span class="tag">${pts(q)} p</span>${q.topic?`<span class="tag">${E(q.topic)}</span>`:''}<h3>${i+1}. ${E(q.question)}</h3>`;
 if(q.type==='mcq'||q.type==='tf'||(q.options||[]).length){const op=(q.options||[]).length?q.options:['Verdadero','Falso'];
   op.forEach((o,k)=>h+=`<label class="opt" data-i="${i}" data-o="${E(o)}">${'abcd'[k]||''}) ${E(o)}</label>`)}
 else h+=`<textarea data-i="${i}" placeholder="Escribe tu respuesta como en el examen…"></textarea><button class="btn sec noprint" data-show="${i}">Ver respuesta y corregirme</button><div class="selfgrade noprint" id="sg${i}"></div>`;
 h+=`<div class="exp"><b>Respuesta:</b> ${E(q.answer)}${q.explanation?'<br>'+E(q.explanation):''}${(q.rubric||[]).length?'<br><b>Criterios de corrección:</b> '+q.rubric.map(E).join(' · '):''}</div></div>`});
 document.getElementById('qs').innerHTML=h;
 document.querySelectorAll('.opt').forEach(l=>l.onclick=()=>{const i=+l.dataset.i;if(ans[i]!==undefined||ended)return;ans[i]=l.dataset.o;const q=Q[i],ok=isOk(q,l.dataset.o);
  got[i]=ok?pts(q):0;l.classList.add(ok?'ok':'bad');if(!ok)document.querySelectorAll(`.opt[data-i="${i}"]`).forEach(x=>{if(isOk(q,x.dataset.o))x.classList.add('ok')});
  document.getElementById('q'+i).classList.add('show');score()});
 document.querySelectorAll('[data-show]').forEach(b=>b.onclick=()=>{const i=+b.dataset.show,q=Q[i];document.getElementById('q'+i).classList.add('show');b.style.display='none';
  const sg=document.getElementById('sg'+i);let opts=[];for(let v=0;v<=pts(q)+1e-9;v+=pts(q)>2?1:0.5)opts.push(v);
  sg.innerHTML='<b>¿Cuántos puntos te pondrías?</b> '+opts.map(v=>`<button class="btn sec" data-g="${i}" data-v="${v}">${v}</button>`).join('');
  sg.querySelectorAll('[data-g]').forEach(x=>x.onclick=()=>{got[i]=+x.dataset.v;ans[i]='__self';sg.querySelectorAll('button').forEach(y=>y.classList.toggle('on',y===x));score()})});
 score()}
function grade(){const g=Object.values(got).reduce((s,v)=>s+v,0);return [g,Math.round(g/TOTAL*100)/10]}
function score(){const [g,n]=grade();const done=Object.keys(got).length;
 document.getElementById('score').innerHTML=`<span>⏱ <b id="clock">${fmt(left)}</b></span> · Respondidas ${done}/${Q.length} · Puntos ${g}/${TOTAL} · <b>Nota ${(g/TOTAL*10).toFixed(1)}/10</b>`}
function fmt(s){s=Math.max(0,s);return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0')}
function tick(){left--;const c=document.getElementById('clock');if(c)c.textContent=fmt(left);if(left<=0){clearInterval(timer);alert('¡Tiempo! Se acabó el examen.');finish()}}
function finish(){ended=true;clearInterval(timer);document.querySelectorAll('.card').forEach(c=>c.classList.add('show'));
 const [g]=grade();const n=(g/TOTAL*10).toFixed(1);document.getElementById('final').innerHTML=`<div class="box"><h2 style="margin:0">Nota final: ${n}/10</h2>${g}/${TOTAL} puntos · ${Object.keys(got).length}/${Q.length} preguntas respondidas. Las que no respondiste cuentan 0.</div>`;
 document.getElementById('final').scrollIntoView({behavior:'smooth'})}
document.getElementById('start').onclick=e=>{if(timer)return;timer=setInterval(tick,1000);e.target.textContent='Examen en marcha…'};
document.getElementById('end').onclick=()=>{if(confirm('¿Entregar el examen y ver la nota?'))finish()};
function report(){const [g]=grade();const fails=[],topics={};Q.forEach((q,i)=>{if(got[i]!==undefined&&got[i]>=pts(q))return;
 fails.push(`- ${q.question}\n  Correcta: ${q.answer}`);topics[q.topic||'general']=(topics[q.topic||'general']||0)+1});
 return `Informe de estudio de ZAR — ${new Date().toLocaleString()}\n${META}\nExamen de simulacro: ${(g/TOTAL*10).toFixed(1)}/10 (${g}/${TOTAL} puntos)`+
  (Object.keys(topics).length?`\nApartados donde fallo: ${Object.keys(topics).join(', ')}`:'')+(fails.length?`\nPreguntas falladas o incompletas:\n${fails.join('\n')}`:'')+
  `\nPor favor, refuerza esos puntos en mi cuaderno de este tema y dime qué repasar antes del examen.`}
document.getElementById('rep').onclick=()=>{const t=report();try{const a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();document.execCommand('copy');a.remove()}catch(e){}
 document.getElementById('rep').textContent='Informe copiado ✓';if(CHAT)window.open(CHAT,'_blank')};
draw();
"""
EXAM_CSS = """.score{display:flex;gap:6px;flex-wrap:wrap;align-items:center}.selfgrade{margin-top:8px}.selfgrade .btn{padding:6px 12px}
.selfgrade .btn.on{background:var(--acc);color:#fff}@media print{.exp{display:block!important}.score{display:none}}"""


def make_exam(t: dict, n: int = 0, minutes: int = 60, fmt: str = "") -> str:
    """Interactive mock exam: answer on the page, instant correction of test questions, self-marking of open ones with
    the model answer and marking criteria, timer and final mark out of 10 (also printable with the answer key)."""
    n = n or 20
    lang_ = "en" if _is_en(t) else "es"
    pre = None if fmt else _bank_take(t, lang_, n)
    if pre:
        qs, title = pre, ("Mock exam" if lang_ == "en" else "Examen de simulacro") + f": {t['name']}"
    else:
        qs, title = _questions(t, n, fmt or _EXAM_TYPES + "; puntúa sobre 10", "alta, como un examen real",
                               f"un EXAMEN DE SIMULACRO de {minutes} minutos")
    _bank_refill_bg(t)
    data = json.dumps(qs, ensure_ascii=False).replace("</", "<\\/")
    body = ("<div class='score noprint' id='score'></div>"
            f"<div class='card noprint'>Tienes <b>{minutes} minutos</b>. Pulsa «Empezar» para poner el cronómetro. Las preguntas de test se "
            "corrigen al momento; en las de desarrollo escribe tu respuesta, mira la respuesta modelo con sus criterios y ponte la nota."
            "<br><button class='btn' id='start'>Empezar (cronómetro)</button></div>"
            "<div id='qs'></div><div id='final'></div><div class='noprint'><button class='btn' id='end'>Entregar examen y ver la nota</button>"
            "<button class='btn sec' id='rep'>Copiar informe para mi chat de estudios</button></div>")
    script = ("const Q=%s, MIN=%d, META=%s, CHAT=%s;" % (data, int(minutes), json.dumps(_describe(t), ensure_ascii=False),
                                                     json.dumps(_state().get("chat_url") or ""))) + EXAM_JS
    page = _page(title or f"Examen de simulacro: {t['name']}", _describe(t) + f" · {len(qs)} preguntas · {minutes} min", body, script)
    page = page.replace("</style>", EXAM_CSS + "</style>", 1)
    p = _write(t, "examen", title or "Examen", page)
    return (f"Examen de simulacro interactivo ({len(qs)} preguntas, {minutes} min) abierto en Edge ({p.name}): responde en la "
            "página, se corrige al momento y al entregar te da la nota sobre 10.")


def make_flashcards(t: dict, n: int = 30) -> str:
    j = _generate(t, f"""Crea {n} tarjetas de repaso (flashcards) que cubran TODO el temario: conceptos, definiciones, fórmulas, fechas, causas/consecuencias,
diferencias entre conceptos parecidos y preguntas de aplicación cortas. Anverso = pregunta concreta; reverso = respuesta precisa y breve.
Devuelve SOLO JSON: {{"cards":[{{"front":"...","back":"...","topic":"..."}}]}}""")
    cards = [c for c in j.get("cards") or [] if c.get("front")]
    csv = _folder(t) / f"anki_{documents.safe_name(t['name'])}.csv"
    csv.write_text("\n".join('"' + c["front"].replace('"', '""') + '","' + str(c.get("back", "")).replace('"', '""') + '"' for c in cards), encoding="utf-8")
    data = json.dumps(cards, ensure_ascii=False).replace("</", "<\\/")
    body = "<div class='noprint score' id='pos'></div><div class='fc' id='fc'><div class='in'><div class='f' id='f'></div><div class='b' id='b'></div></div></div><div class='noprint'><button class='btn sec' id='prev'>‹ Anterior</button><button class='btn' id='flip'>Girar</button><button class='btn sec' id='next'>Siguiente ›</button><button class='btn sec' id='shuf'>Barajar</button></div>"
    script = """let C=%s,i=0;const E=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function d(){const c=C[i];document.getElementById('fc').classList.remove('flip');document.getElementById('f').innerHTML=E(c.front);document.getElementById('b').innerHTML=E(c.back);document.getElementById('pos').textContent=`Tarjeta ${i+1}/${C.length} · ${c.topic||''}`}
document.getElementById('fc').onclick=document.getElementById('flip').onclick=()=>document.getElementById('fc').classList.toggle('flip');
document.getElementById('next').onclick=()=>{i=(i+1)%%C.length;d()};document.getElementById('prev').onclick=()=>{i=(i-1+C.length)%%C.length;d()};
document.getElementById('shuf').onclick=()=>{C.sort(()=>Math.random()-.5);i=0;d()};d();""" % data
    p = _write(t, "tarjetas", "Tarjetas", _page(f"Tarjetas: {t['name']}", _describe(t) + f" · {len(cards)} tarjetas · exportadas para Anki en {csv.name}", body, script))
    return f"{len(cards)} tarjetas abiertas en Edge ({p.name}); también las tienes para Anki en {csv.name}."


def oral_quiz(t: dict, n: int = 10, difficulty: str = "media-alta") -> str:
    qs, _ = _questions(t, n, "preguntas para responder hablando: cortas de comprender/aplicar/analizar (sin opciones de test)",
                       difficulty, "un examen oral")
    lines = [f"{i}. [{q.get('topic', '')}] {q['question']} || RESPUESTA: {q.get('answer', '')} || POR QUÉ: {q.get('explanation', '')}"
             for i, q in enumerate(qs, 1)]
    return ("BANCO DE PREGUNTAS (solo para ti, no lo leas entero): haz las preguntas UNA A UNA en voz alta, espera la respuesta, "
            "corrígela comparando con la RESPUESTA (acepta respuestas con otras palabras si la idea es correcta), explica brevemente "
            "el porqué si falla, lleva la puntuación y al final di la nota y qué apartados repasar.\n" + "\n".join(lines))


# ───────────────────────── progress report for the study chat ─────────────────────────
def _copy(text: str) -> bool:
    try:
        import pyperclip
        pyperclip.copy(text)
        return True
    except Exception:
        pass
    try:
        if os.name == "nt":
            subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                           input=text.encode("utf-8"), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=10)
            return True
    except Exception:
        pass
    return False


def _open_url(url: str):
    try:
        if os.name == "nt":
            subprocess.Popen(["cmd", "/c", "start", "", "msedge", url], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            import webbrowser
            webbrowser.open(url)
    except Exception:
        import webbrowser
        webbrowser.open(url)


def make_report(st: dict, t: dict, a: dict) -> str:
    """After a quiz / oral exam: a short report for the study chat (copied, saved, and the chat opened)."""
    lines = [f"Informe de estudio de ZAR — {datetime.now():%d/%m/%Y %H:%M}", _describe(t)]
    if a.get("score"):
        lines.append(f"Resultado: {a['score']}")
    if a.get("weak"):
        lines.append(f"Lo que más me cuesta: {a['weak']}")
    if a.get("failed"):
        lines.append("Preguntas falladas:\n" + "\n".join("- " + x.strip(" -") for x in re.split(r"\n|;|\|", a["failed"]) if x.strip()))
    if a.get("strong"):
        lines.append(f"Lo que ya domino: {a['strong']}")
    lines.append("Por favor, refuerza esos puntos en mi cuaderno de este tema (con explicación sencilla, ejemplos y casos) "
                 "y dime qué repasar antes del examen.")
    text = "\n".join(lines)
    t.setdefault("progress", []).append({"date": datetime.now().isoformat(timespec="minutes"), "score": a.get("score", ""),
                                         "weak": a.get("weak", ""), "failed": a.get("failed", "")})
    t["progress"] = t["progress"][-30:]
    p = documents.unique_path(_folder(t), f"informe_{date.today():%Y-%m-%d}", ".txt")
    p.write_text(text, encoding="utf-8")
    copied = _copy(text)
    url = st.get("chat_url") or ""
    if url:
        _open_url(url)
    return (("Informe copiado. " if copied else f"No pude copiarlo; está guardado en {p.name}. ")
            + ("He abierto tu chat de estudios: solo pega con Ctrl+V y envía." if url else
               "Si me das el enlace de tu chat de estudios, la próxima vez te lo abro directamente."))


QUIZ_REPORT_JS = r"""
function report(){let ok=0,done=0,fails=[],topics={};Q.forEach((q,i)=>{if(ans[i]===undefined)return;done++;
 if(isOk(q,ans[i])){ok++}else{fails.push(`- ${q.question}\n  Mi respuesta: ${ans[i]==='__bad'?'(fallada)':ans[i]}\n  Correcta: ${q.answer}`);topics[q.topic||'general']=(topics[q.topic||'general']||0)+1}});
 const weak=Object.entries(topics).sort((a,b)=>b[1]-a[1]).map(x=>x[0]).join(', ');
 return `Informe de estudio de ZAR — ${new Date().toLocaleString()}\n${META}\nResultado del test: ${ok}/${done} (${done?Math.round(ok/done*100):0} %)`+
  (weak?`\nApartados donde fallo: ${weak}`:'')+(fails.length?`\nPreguntas falladas:\n${fails.join('\n')}`:'')+
  `\nPor favor, refuerza esos puntos en mi cuaderno de este tema (explicación sencilla, ejemplos y casos) y dime qué repasar antes del examen.`}
document.getElementById('rep').onclick=()=>{const t=report();let ok=false;
 try{const a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();ok=document.execCommand('copy');a.remove()}catch(e){}
 if(!ok&&navigator.clipboard)navigator.clipboard.writeText(t).catch(()=>{});
 document.getElementById('rep').textContent=CHAT?'Informe copiado ✓ — pégalo en tu chat (Ctrl+V)':'Informe copiado ✓ — pégalo en tu chat de estudios (Ctrl+V)';
 if(CHAT) window.open(CHAT,'_blank')};
"""


# ───────────────────────── tool ─────────────────────────
_HEAVY = {"plan", "summary", "quiz", "exam", "flashcards", "story", "historia"}
_JOBS: dict[str, float] = {}
_WHAT = {"plan": "el plan de estudio", "summary": "el resumen", "quiz": "el test", "exam": "el examen de simulacro",
         "flashcards": "las tarjetas", "story": "la historia", "historia": "la historia"}


def study_tool(parameters: dict, player=None, speak=None) -> str:
    a = parameters or {}
    act = (a.get("action") or "").lower()
    if act in ("voice_speed", "speed", "velocidad"):
        from actions import voice_speed
        return voice_speed.set_speed(a.get("speed") or a.get("amount") or a.get("value") or "")
    try:
        newly = import_downloads()
    except Exception:
        newly = []
    cached = False
    if act in ("story", "historia") and not a.get("regenerate"):
        try:                                        # a saved story opens at once: no need to work in the background
            st0 = _state()
            t0 = _topic(st0, a.get("topic") or "")
            cached = bool(t0 and _find_story(t0, a.get("scope") or a.get("focus", ""), a.get("style", "")))
        except Exception:
            cached = False
    if not cached and act in ("summary", "plan", "flashcards", "exam", "quiz") and not a.get("regenerate"):
        try:                                        # saved items / ready questions open at once (no background wait)
            st0 = _state()
            t0 = _topic(st0, a.get("topic") or "")
            if t0:
                t0 = dict(t0, lang=a["lang"]) if a.get("lang") else t0
                lg0 = "en" if _is_en(t0) else "es"
                if act in ("exam", "quiz"):
                    bank = t0.get("bank") or {}
                    cached = bank.get("sig") == _bank_sig(t0) and len(bank.get(lg0) or []) >= int(a.get("count") or (20 if act == "exam" else 15)) \
                        and not a.get("types")
                elif act == "summary":
                    cached = bool(_saved(t0, "summary", lg0, a.get("focus", "") or a.get("scope", "")))
                elif act == "flashcards":
                    cached = bool(_saved(t0, "flashcards", lg0))
                elif act == "plan" and not a.get("days") and not a.get("hours_per_day"):
                    cached = bool(_saved(t0, "plan", lg0, None, max_days=2))
        except Exception:
            cached = False
    if act in _HEAVY and speak is not None and not cached:
        # long jobs run in the background: the voice chat never waits (or loses the result if the connection renews)
        import threading
        import time as _t
        if _t.time() - _JOBS.get(act, 0) < 600:
            return f"Ya estoy preparando {_WHAT[act]}; díselo y que en cuanto esté te aviso."
        _JOBS[act] = _t.time()

        def job():
            t0 = _t.time()
            try:
                r = study_tool(a, player, None)
            except Exception as e:
                r = f"No he podido prepararlo: {e}"
            finally:
                _JOBS.pop(act, None)
            _log(f"{act} terminado en {int(_t.time() - t0)} s: {r[:160]}")
            ok = not r.startswith(("No he podido", "Primero dime", "No hay"))
            if not ok and ("429" in r or "RESOURCE_EXHAUSTED" in r):
                r = ("Google ha llegado al límite gratuito de este minuto (cuota de la clave). Dile que lo vuelva a pedir en 1–2 minutos "
                     "y que, si pasa mucho, se puede activar la facturación de la clave de Gemini para quitar el límite.")
            speak((f"[SISTEMA — {_WHAT[act]} que pidió el usuario ya está listo] " if ok else
                   f"[SISTEMA — falló {_WHAT[act]}: díselo al usuario en una frase y ofrece reintentar] ") + r)
        threading.Thread(target=job, daemon=True, name=f"zar-{act}").start()
        mins = "2–4 minutos" if act in ("story", "historia") else "1–2 minutos"
        return (f"Preparando {_WHAT[act]} en segundo plano (unos {mins}). Díselo al usuario en UNA frase y sigue atento: "
                "puede seguir hablándote mientras tanto; cuando esté listo te llegará un aviso del sistema.")
    st = _state()
    try:
        if act == "set_topic":
            name = (a.get("topic") or "").strip()
            if not name:
                return "¿Qué tema estás estudiando?"
            t = _topic(st, name) or {"name": name, "materials": [], "created": date.today().isoformat()}
            for k in ("subject", "level", "exam_date", "notes", "lang"):
                if a.get(k):
                    t[k] = str(a[k]).strip()
            if a.get("hours_per_day"):
                t["hours_per_day"] = float(a["hours_per_day"])
            st["topics"][t["name"]] = t
            st["current"] = t["name"]
            _save(st)
            nb = matching_notebooks(t)
            if nb or t.get("materials"):
                _bank_refill_bg(t)                      # exams ready in seconds later
            return ((f"(He traído de Descargas: {', '.join(newly)}.) " if newly else "")
                    + f"Tema actual: {_describe(t)}. Materiales: {len(t.get('materials', []))}. "
                    + (f"Cuadernos de este tema que usaré: {', '.join(p.name for p in nb[:5])}. " if nb else
                       "No hay cuadernos de este tema en la carpeta Cuadernos. ")
                    + "Si tienes más apuntes en PDF/Word/fotos, dime cómo se llama el archivo y los uso para todo.")
        if act in ("set_hf_token", "hf_token"):
            return set_hf_token(a.get("url") or a.get("file") or a.get("token") or "")
        if act in ("set_chat", "chat_link"):
            url = (a.get("url") or a.get("file") or "").strip()
            if not re.match(r"https?://", url):
                return "Pásame el enlace completo de tu chat de estudios (empieza por https://claude.ai/...). Mejor escríbelo en el chat de ZAR."
            st["chat_url"] = url
            _save(st)
            return "Guardado el enlace de tu chat de estudios: después de cada test o examen oral te lo abro con el informe copiado."
        if act in ("open_chat",):
            if not st.get("chat_url"):
                return "Todavía no tengo el enlace de tu chat de estudios. Escríbemelo en el chat de ZAR."
            _open_url(st["chat_url"])
            return "Abierto tu chat de estudios."
        if act in ("notebooks", "cuadernos"):
            nbs = notebooks()
            if a.get("open"):
                documents.open_file(notebook_dirs()[0])
            if not nbs:
                return (f"La carpeta de cuadernos está vacía ({notebook_dirs()[0]}). Guarda ahí tus cuadernos, una carpeta por asignatura. "
                        "La he abierto." if a.get("open") else
                        f"No hay cuadernos todavía. Guárdalos en {notebook_dirs()[0]}, una carpeta por asignatura.")
            groups: dict[str, list[str]] = {}
            for label, p in nbs:
                root = next((r for r in notebook_dirs() if str(p).startswith(str(r))), p.parent)
                sub = p.relative_to(root).parts[0] if len(p.relative_to(root).parts) > 1 else "(sin carpeta)"
                groups.setdefault(sub, []).append(p.name)
            return "Cuadernos: " + "; ".join(f"{k}: {', '.join(v[:6])}{' …' if len(v) > 6 else ''}" for k, v in groups.items())
        if act == "list":
            if not st["topics"]:
                return "No hay temas guardados todavía."
            return "Temas: " + "; ".join(f"{k}{' (actual)' if k == st.get('current') else ''} – {len(v.get('materials', []))} material(es)"
                                         for k, v in st["topics"].items())
        t = _topic(st, a.get("topic") or "")
        if t is None and a.get("topic"):
            t = {"name": a["topic"].strip(), "materials": [], "created": date.today().isoformat()}
            for k in ("subject", "level", "exam_date"):
                if a.get(k):
                    t[k] = str(a[k]).strip()
            st["topics"][t["name"]] = t
            st["current"] = t["name"]
        if t is None:
            return "Primero dime qué tema estás estudiando (asignatura, tema y curso) o usa action=set_topic."
        if act == "add_material" and re.match(r"https?://", (a.get("file") or a.get("url") or "").strip()):
            url = (a.get("file") or a.get("url")).strip()
            try:
                import urllib.request
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 ZAR"})
                raw = urllib.request.urlopen(req, timeout=30).read(30_000_000)
            except Exception as e:
                return f"No pude descargar ese enlace ({e}). Descarga el cuaderno como archivo y guárdalo en la carpeta Cuadernos."
            dest = notebook_dirs()[0] / documents.safe_name(t.get("subject") or t["name"], "tema")
            dest.mkdir(parents=True, exist_ok=True)
            f = documents.unique_path(dest, documents.safe_name(a.get("name") or t["name"], "cuaderno"), ".html")
            f.write_bytes(raw)
            if len(_html_text(f)) < 3000:
                f.unlink(missing_ok=True)
                return ("Ese enlace solo devuelve la página vacía de la web (el contenido se carga dentro del navegador), así que no puedo "
                        "leerlo directamente. Pide el cuaderno como archivo HTML o PDF en tu chat de estudios, descárgalo y guárdalo en "
                        "Documentos\\ZAR\\Cuadernos, en la carpeta de la asignatura.")
            t["materials"].append(str(f))
            st["topics"][t["name"]] = t
            _save(st)
            return f"Cuaderno descargado y añadido al tema {t['name']} ({f.name})."
        if act == "add_material":
            p = documents.find_document(a.get("file") or "")
            if not p:
                return f"No encuentro el archivo «{a.get('file', '')}». Dime el nombre exacto o súbelo a «Mis archivos»."
            if str(p) not in t["materials"]:
                t["materials"].append(str(p))
            st["topics"][t["name"]] = t
            st["current"] = t["name"]
            _save(st)
            return f"Añadido «{p.name}» al tema {t['name']} ({len(t['materials'])} material(es)). Desde ahora lo uso para planes, resúmenes y preguntas."
        if act == "remove_material":
            t["materials"] = [m for m in t["materials"] if documents._norm(a.get("file", "")) not in documents._norm(Path(m).name)]
            _save(st)
            return f"Materiales del tema: {', '.join(Path(m).name for m in t['materials']) or 'ninguno'}."
        _save(st)
        if a.get("lang"):                                # this request in a given language (topic setting untouched)
            t = dict(t, lang=a["lang"], _lang_orig=t.get("lang", ""))
        if act.startswith("story") and act != "story" and not (t.get("story") or {}).get("chapters"):
            found = _find_story(t, "", "")               # the memory lost which story was on: take the saved one
            if found:
                t["story"] = found
                st["topics"][t["name"]] = t
        n = int(a.get("count") or 0)
        diff = a.get("difficulty") or "media-alta"
        if not a.get("regenerate"):
            t["_focus"] = a.get("focus", "") or a.get("scope", "")
            if act == "summary":
                r = _reuse(t, "summary", "este resumen", t["_focus"])
                if r:
                    return r
            if act == "plan" and not a.get("days") and not a.get("hours_per_day"):
                r = _reuse(t, "plan", "un plan de estudio de estos días", None, max_days=2)
                if r:
                    return r
            if act == "flashcards":
                r = _reuse(t, "flashcards", "estas tarjetas", None)
                if r:
                    return r
        else:
            t["_focus"] = a.get("focus", "") or a.get("scope", "")
        if act == "plan":
            return make_plan(t, int(a.get("days") or 0), float(a.get("hours_per_day") or 0))
        if act == "summary":
            return make_summary(t, a.get("focus", "") or a.get("scope", ""), a.get("length") or "completo")
        if act in ("read_doc", "read_document", "leer"):
            return read_doc(t, a.get("name") or a.get("file") or "", a.get("lang") or "es", a.get("scope") or "",
                            resume=bool(a.get("resume")))
        full_words = re.search(r"complet|entero|entera|todo el (?:documento|cuaderno)|sin (?:resumir|saltar)|documento|cuaderno|cotilleo|chisme",
                               f"{a.get('scope', '')} {a.get('style', '')}", re.I)
        if act in ("story", "historia") and (a.get("full") or full_words) and not a.get("chapter"):
            return make_full_story(t, a.get("name") or "", re.sub(r"(?i)\b(completo|completa|entero|entera|todo el documento|todo el cuaderno|"
                                                               r"sin resumir|en (?:modo )?(?:cotilleo|chisme))\b", "", a.get("scope") or "").strip(),
                                   a.get("lang") or "es", a.get("read_aloud", True) is not False)
        if act in ("story", "historia"):
            narr = a.get("read_aloud", True) is not False
            mch = re.search(r"cap[ií]tulo\s+(\d{1,2})", f"{a.get('scope', '')} {a.get('focus', '')}", re.I)
            want_ch = int(a.get("chapter") or 0) or (int(mch.group(1)) if mch else 0)
            if want_ch and not a.get("regenerate"):
                old_sto = _find_story(t, "", a.get("style", "")) if not (t.get("story") or {}).get("chapters") else t["story"]
                if old_sto and old_sto.get("chapters"):
                    t["story"] = old_sto
                    if a.get("lang"):
                        old_sto["speak_lang"] = a["lang"]
                    r = _narrate(t, min(want_ch, len(old_sto["chapters"])) - 1, a.get("lang") or "")
                    st["topics"][t["name"]] = t
                    _save(st)
                    return r
            args = (t, a.get("scope") or a.get("focus", ""), a.get("style", ""))
            regen = bool(a.get("regenerate"))
            if speak is None or (not regen and _find_story(t, args[1], args[2])):
                return make_story(*args, narrate=narr, lang=a.get("lang") or "es", regenerate=regen)
            import threading

            def work():
                try:
                    r = make_story(*args, narrate=narr, lang=a.get("lang") or "es", regenerate=regen)
                    speak("[SISTEMA — la historia que pidió el usuario ya está lista] " + r)
                except Exception as e:
                    speak(f"[SISTEMA] No se pudo preparar la historia: {e}. Díselo al usuario en una frase.")
            threading.Thread(target=work, daemon=True, name="zar-story").start()
            return ("Estoy preparando la historia completa en segundo plano (tarda unos 2–5 minutos porque es larga y en dos idiomas). "
                    "Díselo al usuario en una frase y que mientras tanto puede seguir hablándote; en cuanto esté lista empezarás a contarla.")
        if act == "story_restart":
            sto = t.get("story") or {}
            if not sto.get("chapters"):
                return "No hay ninguna historia empezada. Ofrece contarle el cuaderno como una historia."
            r = _narrate(t, 0, a.get("lang") or "", intro=True, lead="EMPEZAMOS DE CERO: cuenta la historia desde el principio del capítulo 1.")
            st["topics"][t["name"]] = t
            _save(st)
            return r
        if act in ("story_resume", "story_back", "story_rewind"):
            sto = t.get("story") or {}
            chs = sto.get("chapters") or []
            if not chs:
                return "No hay ninguna historia empezada. Ofrece contarle el cuaderno como una historia."
            i = min(int(sto.get("i", 0)), len(chs) - 1)
            lg = a.get("lang") or ""
            p = _heard_para(sto)
            tail = (LAST_HEARD or "").strip()[-300:]
            if act == "story_resume":
                r = _narrate(t, i, lg, from_para=p, lead=("SIGUE LEYENDO donde el usuario lo dejó de oír" + (f" (lo último que oyó: «…{tail}»)" if tail else "")
                                                          + ", sin muletillas ni comentarios y sin repetir lo ya leído."))
            elif act == "story_back":
                r = _narrate(t, i, lg, from_para=max(0, p - 1), lead="VUELVE A LEER el último trozo que oyó y sigue desde ahí, sin comentarios.")
            else:
                amt = str(a.get("amount") or "little").lower()
                if "prev" in amt or "anterior" in amt:
                    r = _narrate(t, max(0, i - 1), lg, from_para=0, lead="VUELVE al capítulo anterior desde su principio («vale, rebobinamos al capítulo anterior…»).")
                elif "start" in amt or "princip" in amt or "inicio" in amt:
                    r = _narrate(t, i, lg, from_para=0, lead="VUELVE al principio de este capítulo («venga, desde el principio del capítulo…»).")
                else:
                    try:
                        steps = int(re.sub(r"\D", "", amt) or 0)
                    except ValueError:
                        steps = 0
                    back = steps or 2
                    if p - back < 0 and i > 0 and p == 0:
                        r = _narrate(t, i - 1, lg, from_para=max(0, int(sto.get("np", 3)) - back),
                                     lead="VUELVE un poco atrás, al final del capítulo anterior («vale, rebobino un poquito…»).")
                    else:
                        r = _narrate(t, i, lg, from_para=max(0, p - back), lead="VUELVE un poco atrás y cuéntalo otra vez desde ahí («vale, rebobino un poquito…»).")
            st["topics"][t["name"]] = t
            _save(st)
            return r
        if act in ("story_next", "story_repeat", "story_chapter"):
            sto = t.get("story") or {}
            i = int(sto.get("i", 0))
            i = (int(a["chapter"]) - 1) if a.get("chapter") else (i + 1 if act == "story_next" else i)
            import time as _t
            for _ in range(45):                          # that chapter may still be being written: wait a little
                chs_ = sto.get("chapters") or []
                if i >= len(chs_) or chs_[i].get("story_es") or chs_[i].get("story_en"):
                    break
                _t.sleep(2)
                st = _state()
                t = _topic(st, t["name"]) or t
                sto = t.get("story") or {}
            r = _narrate(t, i, a.get("lang") or "")
            st["topics"][t["name"]] = t
            _save(st)
            return r
        if act == "quiz":
            return make_quiz(t, n or 15, diff, a.get("types", ""))
        if act == "exam":
            return make_exam(t, n, int(a.get("minutes") or 60), a.get("types", ""))
        if act == "flashcards":
            return make_flashcards(t, n or 30)
        if act in ("oral_quiz", "ask", "questions"):
            return oral_quiz(t, n or 10, diff)
        if act == "saved":
            items = _saved(t)[:15]
            if not items:
                return "Todavía no hay nada guardado de este tema."
            names = {"exam": "examen", "test": "test", "summary": "resumen", "plan": "plan", "flashcards": "tarjetas", "story": "historia"}
            return "Guardado de este tema (más reciente primero): " + "; ".join(
                f"{names.get(x['kind'], x['kind'])} {x.get('lang', '')} del {x.get('created', '')[:16].replace('T', ' ')}" for x in items)
        if act == "open_saved":
            kind = {"examen": "exam", "resumen": "summary", "tarjetas": "flashcards", "historia": "story"}.get(
                str(a.get("kind") or "").lower(), str(a.get("kind") or "").lower())
            items = _saved(t, kind)
            k = max(1, int(a.get("which") or 1))
            if len(items) < k:
                return "No encuentro eso guardado. Ofrece crearlo."
            _open(Path(items[k - 1]["file"]))
            return f"Abierto: {items[k - 1].get('title', '')} ({items[k - 1].get('created', '')[:16].replace('T', ' ')})."
        if act == "status":
            last = (t.get("progress") or [{}])[-1]
            return (_describe(t) + f". Materiales y cuadernos: {', '.join(p.name for p in _sources(t)) or 'ninguno'}."
                    + (f" Último resultado: {last.get('score')} (flojo en: {last.get('weak') or '—'})." if last.get("score") else ""))
        if act == "report":
            r = make_report(st, t, a)
            _save(st)
            return r
        return "Acciones: set_topic, add_material, plan, summary, quiz, exam, flashcards, oral_quiz, report, notebooks, set_chat, open_chat, list, status."
    except Exception as e:
        return f"No he podido prepararlo: {e}"


STUDY_DECLARATION = {
    "name": "study",
    "description": (
        "Professional study help ON THE TOPIC THE STUDENT IS STUDYING and based on THEIR OWN notes. "
        "set_topic (subject, topic, level e.g. '2º Bachillerato', 'universidad 1º', exam_date YYYY-MM-DD) when they say what they "
        "study; add_material (file name) when they mention notes/temario/PDF/slides/photos; plan (study plan until the exam); "
        "summary (professional summary); story (tells the material — or a part of it given in scope, e.g. 'from the start up to Institutional Writers II' — "
        "COMPLETE as an engaging story, in Spanish AND English, opened in Edge, and returns chapter 1 for YOU to narrate aloud; "
        "story_rewind (amount: little | chapter_start | previous_chapter | a number of paragraphs) = go back in the story; "
        "story_restart = «empieza de cero / desde el principio»: the SAME story from chapter 1; «hazme una historia nueva / otra / "
        "vuelve a generarla» = story with regenerate=true; "
        "story_next / story_repeat / story_chapter(chapter) give the next / same / a given chapter to narrate; story_resume = continue "
        "exactly where the listener stopped hearing (after a pause or a question); story_back = repeat the last bit they heard); quiz (interactive test in Edge); exam (printable mock exam with answer key); "
        "flashcards (cards + Anki); oral_quiz (question bank for YOU to ask aloud one by one and correct); "
        "report (after an oral quiz, or when they ask to send their progress/results to their study chat: pass score, weak, failed, strong — "
        "it copies a report and opens their Claude study chat to paste it); notebooks (list the notebooks in Documentos\\ZAR\\Cuadernos; "
        "open=true opens the folder); set_chat (url = link of their Claude study chat); open_chat; list; status. "
        "set_hf_token(token) saves a Hugging Face token (hf_…) used as backup when Gemini is busy or out of quota. "
        "Notebooks in the Cuadernos folder are used AUTOMATICALLY for the matching subject — no need to add them. "
        "Everything created is SAVED: saved = list it; open_saved(kind, which) = reopen without generating; summary/plan/flashcards asked "
        "again reopen the saved one unless regenerate=true. "
        "ALWAYS use this tool for exams, tests, questions, plans, summaries or flashcards about a study topic — never improvise questions."),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "read_doc (read a document WORD FOR WORD: name, scope «desde X hasta Y», resume) | voice_speed (speed: faster|slower|normal|1.2) | set_topic | add_material | remove_material | plan | summary | story | story_next | story_repeat | story_chapter | story_resume | story_back | story_rewind | story_restart | set_hf_token | saved | open_saved | quiz | exam | flashcards | oral_quiz | report | notebooks | set_chat | open_chat | list | status"},
            "url": {"type": "STRING", "description": "Link of the study chat (set_chat)"},
            "token": {"type": "STRING", "description": "set_hf_token: the user's Hugging Face token (hf_…), used when Gemini can't"},
            "score": {"type": "STRING", "description": "report: result, e.g. '6/10'"},
            "weak": {"type": "STRING", "description": "report: parts of the topic they got wrong"},
            "failed": {"type": "STRING", "description": "report: failed questions with the right answer, separated by ';'"},
            "strong": {"type": "STRING", "description": "report: what they already master"},
            "open": {"type": "BOOLEAN"},
            "topic": {"type": "STRING", "description": "Topic (e.g. 'La Segunda República', 'Derivadas', 'Contract law: formation'). Empty = current topic"},
            "subject": {"type": "STRING"}, "level": {"type": "STRING"}, "exam_date": {"type": "STRING", "description": "YYYY-MM-DD"},
            "file": {"type": "STRING", "description": "Name of the notes file (add_material)"},
            "count": {"type": "INTEGER", "description": "Number of questions/cards"},
            "difficulty": {"type": "STRING", "description": "baja | media | media-alta | alta"},
            "minutes": {"type": "INTEGER"}, "days": {"type": "INTEGER"}, "hours_per_day": {"type": "NUMBER"},
            "focus": {"type": "STRING", "description": "Part of the topic to focus on"},
            "scope": {"type": "STRING", "description": "Range of the material to cover, in the student's words (e.g. 'desde el inicio hasta Institutional Writers II')"},
            "style": {"type": "STRING", "description": "story: extra style wishes"},
            "read_aloud": {"type": "BOOLEAN", "description": "story: false = only open it in Edge, don't narrate"},
            "regenerate": {"type": "BOOLEAN", "description": "story: true ONLY if the user explicitly asks for a NEW / different version (otherwise the saved one is reused)"},
            "speed": {"type": "STRING", "description": "voice_speed: faster | slower | normal | a number like 1.2"},
            "name": {"type": "STRING", "description": "read_doc / story full: name of the document (empty = the one they gave last)"},
            "full": {"type": "BOOLEAN", "description": "story: the WHOLE document retold in gossip tone, nothing summarised"},
            "resume": {"type": "BOOLEAN", "description": "read_doc: carry on where the last reading stopped"},
            "chapter": {"type": "INTEGER", "description": "story_chapter / story: chapter number to tell (e.g. «léeme desde el capítulo 8» → 8)"},
            "amount": {"type": "STRING", "description": "story_rewind: little | chapter_start | previous_chapter | number of paragraphs"},
            "kind": {"type": "STRING", "description": "open_saved: exam | test | summary | plan | flashcards | story"},
            "which": {"type": "INTEGER", "description": "open_saved: 1 = the latest, 2 = the one before…"},
            "lang": {"type": "STRING", "description": "Language of what you create: en (English) | es (Spanish). ALWAYS pass en when the user asks for it in English (exam, test, summary, plan, flashcards, story). On set_topic it becomes the default for that topic."},
            "types": {"type": "STRING", "description": "Question types wanted (test, desarrollo, problemas…)"},
            "notes": {"type": "STRING", "description": "Extra instructions from the student (teacher's style, what goes in the exam…)"},
        },
        "required": ["action"],
    },
}
