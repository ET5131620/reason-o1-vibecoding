"""Storyboard: one living page per project, linked to the agent sessions that work on it.

What it reads (only numbers, names and dates, never what was said in a conversation):
  Claude Code  ~/.claude/projects/<folder>/<session>.jsonl   title, folder, branch, times, tokens, tool names
               ~/.claude/projects/<folder>/<session>/subagents/*.jsonl   one file per agent the session started
  Codex        ~/.codex/sessions/**/*.jsonl                  folder, model, times, tokens, tool names
  git          `git log` of the project folder (read-only)
  REASON ONE   <project>/FINAL/storyboard/dados.js, when the project already has one (only noted, never changed)

What it writes: only its own memory, one JSON file per project in <base>/10_STORYBOARD (the REASON O1 folder).
Notes and ideas never go to the project folder; nothing is deleted (a note changes state, it is not removed).

The goal is focus: every board starts from the mission and the stages, so new prompts, code and tools are
checked against the objective instead of piling up.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import core

HOME = Path.home()
CACHE = core.APP_DIR / "sessions_cache.json"
_lock = threading.Lock()
ACTIVE_MIN = 20           # a session written in the last 20 min counts as open
IDLE_GAP = 10 * 60        # gaps longer than 10 min do not count as working time
MAX_DAYS = 45             # only sessions touched in the last 45 days
MAX_FILES = 600
CACHE_V = 2               # bump when the way a session is read changes

STAGES = [
    ("missao", "Missão", "O que é, para quem e o resultado final. Tudo o resto responde a isto."),
    ("estrutura", "Estrutura", "Pastas, dados, ligações e o plano, antes do código."),
    ("interface", "Interface", "Páginas, ecrãs e o que a pessoa vê."),
    ("logica", "Lógica", "Funções, regras e o motor por trás."),
    ("base", "Base e contas", "Base de dados, chaves no cofre, serviços externos."),
    ("qualidade", "Qualidade", "Testes, revisão e segurança."),
    ("publicar", "Publicar", "Lançar, medir e acompanhar."),
]
STAGE_IDS = [s[0] for s in STAGES]
WHEN = ["agora", "paralelo", "depois", "mais tarde"]
STATES = ["nova", "agendada", "em curso", "feita"]


# ---------- small helpers ----------

def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _parse_t(s: str) -> float | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _norm(p: str | None) -> str:
    return str(Path(p)).rstrip("\\/").lower() if p else ""


def _under(child: str, parent: str) -> bool:
    c, p = _norm(child), _norm(parent)
    return bool(c and p) and (c == p or c.startswith(p + "\\") or c.startswith(p + "/"))


def _same_project(cwd: str | None, project: str) -> bool:
    """Inside the folder, or the same folder name somewhere else (a working copy on C: and its mirror on a pen drive)."""
    return _under(cwd, project) or (bool(cwd) and Path(str(cwd)).name.lower() == Path(project).name.lower())


def _active_seconds(stamps: list[float]) -> float:
    stamps = sorted(stamps)
    return sum(b - a for a, b in zip(stamps, stamps[1:]) if b - a <= IDLE_GAP)


# ---------- sessions ----------

def _claude_session(f: Path) -> dict:
    s = {"app": "Claude Code", "id": f.stem, "titulo": "", "cwd": "", "ramo": "", "modelos": [], "tokens_in": 0,
         "tokens_cache": 0, "tokens_out": 0, "mensagens": 0, "ferramentas": {}, "mcp": [], "skills": [], "stamps": []}
    seen, models, mcp, skills, tools, cwds = set(), set(), set(), set(), {}, {}

    def read(path: Path, sub: bool):
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"timestamp"' not in line and '"customTitle"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                t = d.get("type")
                if t == "custom-title" and not sub:
                    s["titulo"] = (d.get("customTitle") or "")[:120]
                if not sub:
                    if d.get("cwd"):
                        cwds[d["cwd"]] = cwds.get(d["cwd"], 0) + 1
                    s["ramo"] = d.get("gitBranch") or s["ramo"]
                ts = _parse_t(d.get("timestamp") or "")
                if ts and t in ("user", "assistant"):
                    s["stamps"].append(ts)
                if t != "assistant" or not isinstance(d.get("message"), dict):
                    continue
                m = d["message"]
                mid = m.get("id") or d.get("requestId") or d.get("uuid")
                if isinstance(m.get("usage"), dict) and mid not in seen:
                    seen.add(mid)
                    u = m["usage"]
                    s["tokens_in"] += (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
                    s["tokens_cache"] += u.get("cache_read_input_tokens") or 0
                    s["tokens_out"] += u.get("output_tokens") or 0
                    s["mensagens"] += 1
                    if m.get("model") and not str(m["model"]).startswith("<"):
                        models.add(m["model"])
                for c in m.get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        n = str(c.get("name") or "?")
                        tools[n] = tools.get(n, 0) + 1
                        if n.startswith("mcp__"):
                            mcp.add(n.split("__")[1][:40])
                        if n == "Skill" and isinstance(c.get("input"), dict):
                            skills.add(str(c["input"].get("skill") or "")[:60])

    read(f, False)
    s["cwd"] = max(cwds, key=cwds.get) if cwds else ""  # the folder the session worked in most
    subs = sorted((f.parent / f.stem / "subagents").glob("*.jsonl")) if (f.parent / f.stem).is_dir() else []
    for sf in subs[:200]:
        try:
            read(sf, True)
        except OSError:
            pass
    s.update(agentes=len(subs), modelos=sorted(models), mcp=sorted(mcp), skills=sorted(x for x in skills if x),
             ferramentas=dict(sorted(tools.items(), key=lambda kv: -kv[1])[:15]))
    return s


def _codex_session(f: Path) -> dict:
    s = {"app": "Codex", "id": f.stem[-36:], "titulo": "", "cwd": "", "ramo": "", "modelos": [], "tokens_in": 0,
         "tokens_cache": 0, "tokens_out": 0, "mensagens": 0, "ferramentas": {}, "mcp": [], "skills": [], "stamps": [], "agentes": 0}
    models, tools, total = set(), {}, None
    with f.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except Exception:
                continue
            p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
            ts = _parse_t(d.get("timestamp") or "")
            if ts:
                s["stamps"].append(ts)
            if d.get("type") in ("turn_context", "session_meta"):
                s["cwd"] = p.get("cwd") or s["cwd"]
                if p.get("model"):
                    models.add(p["model"])
            if p.get("type") == "token_count" and isinstance(p.get("info"), dict):
                total = p["info"].get("total_token_usage") or total
            if p.get("type") in ("function_call", "custom_tool_call"):
                n = str(p.get("name") or "?")
                tools[n] = tools.get(n, 0) + 1
            if p.get("type") == "message" and p.get("role") == "assistant":
                s["mensagens"] += 1
    if isinstance(total, dict):
        s["tokens_in"] = total.get("input_tokens") or 0
        s["tokens_cache"] = total.get("cached_input_tokens") or 0
        s["tokens_out"] = (total.get("output_tokens") or 0) + (total.get("reasoning_output_tokens") or 0)
    s.update(modelos=sorted(models), ferramentas=dict(sorted(tools.items(), key=lambda kv: -kv[1])[:15]))
    return s


def _files() -> list[tuple[str, Path]]:
    cut = time.time() - MAX_DAYS * 86400
    out = []
    cp = HOME / ".claude/projects"
    if cp.exists():
        for d in cp.iterdir():
            if d.is_dir():
                out += [("claude", f) for f in d.glob("*.jsonl")]
    cs = HOME / ".codex/sessions"
    if cs.exists():
        out += [("codex", f) for f in cs.rglob("*.jsonl")]
    out = [(k, f) for k, f in out if _mtime(f) >= cut]
    out.sort(key=lambda kf: -_mtime(kf[1]))
    return out[:MAX_FILES]


def _mtime(f: Path) -> float:
    try:
        st = f.stat()
        sub = f.parent / f.stem / "subagents"
        return max(st.st_mtime, sub.stat().st_mtime) if sub.is_dir() else st.st_mtime
    except OSError:
        return 0


def _enc(path: str) -> str:
    """How Claude Code names a project folder in ~/.claude/projects (every non-alphanumeric char becomes '-')."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path)).lower()


def _claude_cwd(f: Path) -> str:
    """Only the folder of a Claude Code session, from its first lines (metadata), never the conversation."""
    try:
        with f.open(encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 60:
                    break
                if '"cwd"' in line:
                    c = json.loads(line).get("cwd")
                    if c:
                        return c
    except Exception:
        pass
    return ""


def _codex_cwd(f: Path) -> str:
    """Only the folder of a Codex session, from its first lines (session metadata), never the conversation."""
    try:
        with f.open(encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 40:
                    break
                if '"cwd"' in line:
                    d = json.loads(line)
                    p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                    if p.get("cwd"):
                        return p["cwd"]
    except Exception:
        pass
    return ""


def _cursor_workspaces() -> list[dict]:
    """Cursor keeps one folder per workspace with the project path in workspace.json: only that and the date are read."""
    ws = (core.APPDATA / "Cursor/User/workspaceStorage") if core.IS_WIN else HOME / "Library/Application Support/Cursor/User/workspaceStorage"
    out = []
    if not ws.exists():
        return out
    from urllib.parse import unquote, urlparse
    cut = time.time() - MAX_DAYS * 86400
    for d in ws.iterdir():
        j = core.load_json(d / "workspace.json", {}) or {}
        uri = j.get("folder") or ""
        if not uri.startswith("file://"):
            continue
        path = unquote(urlparse(uri).path)
        if re.match(r"^/[A-Za-z]:", path):
            path = path[1:]
        try:
            mt = max((x.stat().st_mtime for x in d.iterdir()), default=d.stat().st_mtime)
        except OSError:
            continue
        if mt >= cut:
            out.append({"app": "Cursor", "id": "cursor-" + d.name[:12], "titulo": "", "cwd": str(Path(path)), "ramo": "", "modelos": [],
                        "tokens_in": 0, "tokens_cache": 0, "tokens_out": 0, "mensagens": 0, "ferramentas": {}, "mcp": [], "skills": [],
                        "agentes": 0, "inicio": _iso(mt), "fim": _iso(mt), "horas": 0, "_m": mt})
    return out


def permission() -> dict:
    """What the person allowed: 'todas' (every session), or only the sessions/projects they linked or that linked themselves."""
    cfg = core.load_config()
    mode = (cfg.get("consent") or {}).get("sessoes") or ""
    ids, folders = set(), []
    for f in _folder().glob("*.json"):
        d = core.load_json(f, {}) or {}
        ids |= set(d.get("sessoes", []))
        if d.get("autorizada") and d.get("caminho"):
            folders.append(d["caminho"])
    return {"modo": mode, "ids": ids, "pastas": folders, "conversas": (cfg.get("consent") or {}).get("conversas", True)}


def _allowed(perm: dict, sid: str, cwd_or_enc: str, encoded: bool) -> bool:
    if perm["modo"] == "todas":
        return True
    if sid in perm["ids"]:
        return True
    for fo in perm["pastas"]:
        if encoded:
            e, n = _enc(fo), _enc(Path(fo).name)
            if cwd_or_enc == e or cwd_or_enc.startswith(e + "-") or cwd_or_enc.endswith("-" + n):
                return True
        elif _same_project(cwd_or_enc, fo):
            return True
    return False


def light_sessions() -> list[dict]:
    """The list to choose from before anything is read: app, folder, date and whether it is open. No titles, no numbers."""
    now, out = time.time(), []
    for kind, f in _files():
        mt = _mtime(f)
        if kind == "claude":
            folder = _claude_cwd(f) or f.parent.name
        else:
            folder = _codex_cwd(f) or "?"
        out.append({"app": "Claude Code" if kind == "claude" else "Codex", "id": f.stem if kind == "claude" else f.stem[-36:],
                    "pasta": folder, "fim": _iso(mt), "ativa": now - mt < ACTIVE_MIN * 60})
    for c in _cursor_workspaces():
        out.append({"app": "Cursor", "id": c["id"], "pasta": c["cwd"], "fim": c["fim"], "ativa": now - c["_m"] < ACTIVE_MIN * 60})
    return sorted(out, key=lambda x: x["fim"], reverse=True)[:120]


def sessions(refresh: bool = False, todas: bool = False) -> list[dict]:
    """Recent agent sessions the person allowed, newest first, with their numbers. Cached per file by size and time."""
    perm = permission()
    if not perm["conversas"]:
        return []
    with _lock:
        cache = {} if refresh else (core.load_json(CACHE, {}) or {})
        out, fresh = [], dict(cache)
        now = time.time()
        for kind, f in _files():
            sid = f.stem if kind == "claude" else f.stem[-36:]
            if not todas:
                ok = _allowed(perm, sid, f.parent.name.lower(), True) if kind == "claude" else _allowed(perm, sid, _codex_cwd(f), False)
                if not ok:
                    continue
            key = str(f)
            try:
                size = f.stat().st_size
            except OSError:
                continue
            mt = _mtime(f)
            hit = cache.get(key)
            if hit and hit.get("_s") == size and hit.get("_m") == mt and hit.get("_v") == CACHE_V:
                s = hit
            else:
                try:
                    s = _claude_session(f) if kind == "claude" else _codex_session(f)
                except OSError:
                    continue
                st = s.pop("stamps")
                s.update(inicio=_iso(min(st)) if st else _iso(mt), fim=_iso(max(st)) if st else _iso(mt),
                         horas=round(_active_seconds(st) / 3600, 2), _s=size, _m=mt, _v=CACHE_V)
            fresh[key] = s
            out.append({**{k: v for k, v in s.items() if not k.startswith("_")}, "ativa": now - mt < ACTIVE_MIN * 60,
                        "pasta": Path(s.get("cwd") or "").name if s.get("cwd") else "—"})
        for c in _cursor_workspaces():
            if todas or _allowed(perm, c["id"], c["cwd"], False):
                out.append({**{k: v for k, v in c.items() if not k.startswith("_")}, "ativa": now - c["_m"] < ACTIVE_MIN * 60, "pasta": Path(c["cwd"]).name})
        core.APP_DIR.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
    out.sort(key=lambda x: x["fim"], reverse=True)
    return out


def open_sessions() -> list[dict]:
    return [s for s in sessions() if s["ativa"]]


# ---------- memory (one file per project) ----------

def _folder() -> Path:
    d = core.folder_for("storyboard")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _slug(path: str) -> str:
    p = Path(path)
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", p.name).strip("-")[:40] or "projeto"
    return f"{name}-{hashlib.sha1(_norm(path).encode()).hexdigest()[:8]}"


def _file(path: str) -> Path:
    return _folder() / f"{_slug(path)}.json"


def load(path: str) -> dict:
    d = core.load_json(_file(path), None)
    if not isinstance(d, dict):
        d = {"caminho": str(Path(path)), "nome": Path(path).name, "missao": "", "objetivo": "", "estagio": "missao",
             "sessoes": [], "notas": [], "historico": [], "criado": _iso(time.time())}
    return d


def _save(path: str, d: dict, linha: str | None = None) -> dict:
    if linha:
        d.setdefault("historico", []).append({"at": _iso(time.time()), "texto": linha[:300]})
        d["historico"] = d["historico"][-500:]
    d["atualizado"] = _iso(time.time())
    _file(path).write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    return d


def _project(path: str) -> Path:
    p = Path(str(path or "")).expanduser()
    if not str(path or "").strip() or not p.is_dir():
        raise ValueError("Indica uma pasta de projeto que exista.")
    return p


def projects() -> list[dict]:
    """The boards already kept, plus the folders where agent sessions ran recently (the cascade on the left)."""
    kept = {}
    for f in _folder().glob("*.json"):
        d = core.load_json(f, {}) or {}
        if d.get("caminho"):
            kept[_norm(d["caminho"])] = {"caminho": d["caminho"], "nome": d.get("nome") or Path(d["caminho"]).name,
                                         "missao": d.get("missao", ""), "estagio": d.get("estagio", "missao"),
                                         "notas_novas": sum(1 for n in d.get("notas", []) if n.get("estado") == "nova"),
                                         "atualizado": d.get("atualizado", ""), "guardado": True}
    for s in sessions():
        cwd = s.get("cwd")
        if not cwd or not Path(cwd).is_dir():
            continue
        k = _norm(cwd)
        if not any(_same_project(cwd, v["caminho"]) for v in kept.values()):
            kept.setdefault(k, {"caminho": cwd, "nome": Path(cwd).name, "missao": "", "estagio": "missao", "notas_novas": 0,
                                "atualizado": s["fim"], "guardado": False})
        for v in kept.values():
            if _same_project(cwd, v["caminho"]):
                v["ativa"] = v.get("ativa") or s["ativa"]
                v["ultima"] = max(v.get("ultima", ""), s["fim"])
    return sorted(kept.values(), key=lambda v: (1 if v.get("ativa") else 0, v.get("ultima") or v.get("atualizado") or ""), reverse=True)[:80]


def _git_log(p: Path, n: int = 40) -> list[dict]:
    if not (p / ".git").exists():
        return []
    try:
        r = subprocess.run(["git", "-C", str(p), "log", f"-{n}", "--date=format:%Y-%m-%d %H:%M", "--pretty=%h\x1f%ad\x1f%s"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                           creationflags=0x08000000 if core.IS_WIN else 0)
    except Exception:
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.split("\x1f")
        if len(parts) == 3:
            out.append({"id": parts[0], "at": parts[1], "texto": parts[2][:160]})
    return out


_adv_running: set[str] = set()
ADV_TTL = 6 * 3600


def _advise_bg(p: Path) -> None:
    """The project analysis can take a minute on a slow drive: it runs apart and is kept in the board's memory."""
    key = _norm(str(p))
    try:
        adv = core.advise(str(p))
        d = load(str(p))
        d["analise"] = {"t": time.time(), "kits": adv.get("kits", [])[:5], "lacunas": adv.get("lacunas", [])[:6],
                        "missao": (adv.get("passaporte") or {}).get("missao", "")}
        _save(str(p), d)
    except Exception:
        pass
    finally:
        _adv_running.discard(key)


def _analysis(p: Path, d: dict, refresh: bool) -> tuple[dict, bool]:
    a = d.get("analise") or {}
    stale = refresh or not a or time.time() - a.get("t", 0) > ADV_TTL
    key = _norm(str(p))
    if stale and key not in _adv_running:
        _adv_running.add(key)
        threading.Thread(target=_advise_bg, args=(p,), daemon=True).start()
    return a, key in _adv_running


def board(path: str, refresh: bool = False) -> dict:
    """Everything the Storyboard view shows for one project."""
    p = _project(path)
    d = load(str(p))
    ss = [s for s in sessions(refresh) if _same_project(s.get("cwd"), str(p))]
    linked = set(d.get("sessoes", []))
    for s in ss:
        s["ligada"] = s["id"] in linked
    tot = {"sessoes": len(ss), "abertas": sum(1 for s in ss if s["ativa"]), "agentes": sum(s.get("agentes", 0) for s in ss),
           "tokens": sum(s["tokens_in"] + s["tokens_out"] for s in ss), "tokens_cache": sum(s["tokens_cache"] for s in ss),
           "horas": round(sum(s["horas"] for s in ss), 1), "mensagens": sum(s["mensagens"] for s in ss)}
    usados = {"mcp": sorted({m for s in ss for m in s.get("mcp", [])}), "skills": sorted({k for s in ss for k in s.get("skills", [])}),
              "modelos": sorted({m for s in ss for m in s.get("modelos", [])}), "apps": sorted({s["app"] for s in ss})}
    tools: dict[str, int] = {}
    for s in ss:
        for k, v in s.get("ferramentas", {}).items():
            tools[k] = tools.get(k, 0) + v
    usados["ferramentas"] = dict(sorted(tools.items(), key=lambda kv: -kv[1])[:12])
    adv, analisando = _analysis(p, d, refresh)
    podia = []
    for k in adv.get("kits", [])[:3]:
        for it in k.get("itens", []):
            if not it.get("tens") and len(podia) < 8:
                podia.append({"nome": it.get("n") or it.get("nome") or "?", "kit": k.get("nome"), "porque": it.get("t") or ""})
    missao = d.get("missao") or adv.get("missao") or ""
    sb_r1 = p / "FINAL" / "storyboard" / "dados.js"
    return {"caminho": str(p), "nome": p.name, "missao": missao, "missao_guardada": bool(d.get("missao")),
            "objetivo": d.get("objetivo", ""), "estagio": d.get("estagio", "missao"),
            "estagios": [{"id": a, "t": b, "d": c} for a, b, c in STAGES], "quando": WHEN,
            "sessoes": ss[:40], "totais": tot, "usados": usados, "podia_usar": podia, "lacunas": adv.get("lacunas", [])[:6],
            "kits": [{"nome": k.get("nome"), "pontos": k.get("pontos")} for k in adv.get("kits", [])[:5]],
            "commits": _git_log(p), "notas": d.get("notas", [])[-200:], "historico": d.get("historico", [])[-80:],
            "storyboard_reason_one": str(sb_r1) if sb_r1.exists() else "", "memoria": str(_file(str(p))),
            "analisando": analisando, "verificado": _iso(time.time())}


# ---------- changes (each one leaves a line in the history) ----------

def set_mission(path: str, missao: str, objetivo: str = "") -> dict:
    p = _project(path)
    d = load(str(p))
    d["missao"], d["objetivo"] = missao.strip()[:2000], objetivo.strip()[:2000]
    return _save(str(p), d, "Missão atualizada.")


def set_stage(path: str, estagio: str) -> dict:
    if estagio not in STAGE_IDS:
        raise ValueError("Estágio desconhecido.")
    p = _project(path)
    d = load(str(p))
    d["estagio"] = estagio
    prontos = [n for n in d.get("notas", []) if n.get("estado") == "agendada" and n.get("estagio") == estagio and n.get("quando") == "depois"]
    return _save(str(p), d, f"Estágio → {dict((a, b) for a, b, _ in STAGES)[estagio]}" + (f" · {len(prontos)} ideia(s) da fila prontas" if prontos else ""))


def add_note(path: str, texto: str, origem: str = "texto", estagio: str = "", quando: str = "depois") -> dict:
    texto = (texto or "").strip()
    if len(texto) < 3:
        raise ValueError("Escreve ou dita a ideia (mínimo 3 caracteres).")
    if re.search(r"(sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY)", texto):
        raise ValueError("Isto parece conter uma chave ou senha. Não entra no storyboard.")
    p = _project(path)
    d = load(str(p))
    n = {"id": "N" + hashlib.sha1(f"{time.time()}{texto}".encode()).hexdigest()[:8], "at": _iso(time.time()), "texto": texto[:4000],
         "origem": origem if origem in ("texto", "voz", "agente") else "texto", "estagio": estagio if estagio in STAGE_IDS else d.get("estagio", "missao"),
         "quando": quando if quando in WHEN else "depois", "estado": "nova"}
    d.setdefault("notas", []).append(n)
    _save(str(p), d, f"Ideia nova ({n['origem']}): {texto[:80]}")
    return n


def update_note(path: str, nid: str, estado: str = "", estagio: str = "", quando: str = "") -> dict:
    p = _project(path)
    d = load(str(p))
    for n in d.get("notas", []):
        if n["id"] == nid:
            if estado:
                if estado not in STATES or STATES.index(estado) < STATES.index(n["estado"]):
                    raise ValueError("Uma ideia só anda para a frente.")
                n["estado"] = estado
            if estagio in STAGE_IDS:
                n["estagio"] = estagio
            if quando in WHEN:
                n["quando"] = quando
            _save(str(p), d, f"Ideia {nid} → {n['estado']} · {n['estagio']} · {n['quando']}")
            return n
    raise ValueError("Ideia não encontrada.")


def link_session(path: str, sid: str, ligar: bool = True) -> dict:
    p = _project(path)
    d = load(str(p))
    s = set(d.get("sessoes", []))
    (s.add if ligar else s.discard)(str(sid)[:80])
    d["sessoes"] = sorted(s)
    _save(str(p), d, ("Sessão ligada: " if ligar else "Sessão desligada: ") + str(sid)[:12])
    return {"sessoes": d["sessoes"]}


def authorize(path: str, via: str) -> dict:
    """The session (through MCP) or the person (in the panel) allows this project's sessions to be read and kept in sync."""
    p = _project(path)
    d = load(str(p))
    first = not d.get("autorizada")
    d["autorizada"] = True
    d["ligacao"] = {"via": via, "desde": d.get("ligacao", {}).get("desde") or _iso(time.time()), "ultima": _iso(time.time())}
    _save(str(p), d, f"Ligação contínua autorizada ({via})." if first else None)
    return {"ok": True, "caminho": str(p)}


def _totals(path: str, ss: list[dict]) -> dict:
    mine = [s for s in ss if _same_project(s.get("cwd"), path)]
    return {"sessoes": len(mine), "abertas": sum(1 for s in mine if s["ativa"]), "agentes": sum(s.get("agentes", 0) for s in mine),
            "tokens": sum(s["tokens_in"] + s["tokens_out"] for s in mine), "horas": round(sum(s["horas"] for s in mine), 1),
            "ultima": max((s["fim"] for s in mine), default="")}


def tick() -> int:
    """Continuous link: for every board that is linked or authorized, note what changed since the last look."""
    ss = sessions()
    changed = 0
    for f in _folder().glob("*.json"):
        d = core.load_json(f, {}) or {}
        c = d.get("caminho")
        if not c or not (d.get("autorizada") or d.get("sessoes")) or not Path(c).is_dir():
            continue
        t = _totals(c, ss)
        old = d.get("ultimo") or {}
        if t == old:
            continue
        parts = []
        if t["tokens"] > old.get("tokens", 0):
            parts.append(f"+{t['tokens'] - old.get('tokens', 0):,} tokens")
        if t["agentes"] > old.get("agentes", 0):
            parts.append(f"+{t['agentes'] - old.get('agentes', 0)} agente(s)")
        if t["sessoes"] > old.get("sessoes", 0):
            parts.append(f"+{t['sessoes'] - old.get('sessoes', 0)} sessão(ões)")
        if t["horas"] > old.get("horas", 0):
            parts.append(f"+{round(t['horas'] - old.get('horas', 0), 1)} h")
        d["ultimo"] = t
        _save(c, d, ("Atualização contínua: " + ", ".join(parts)) if parts and old else None)
        changed += 1
    return changed


def loop() -> None:
    """Runs in the background while the panel is open: the session map first, then a look every 5 minutes."""
    while True:
        try:
            tick()
        except Exception:
            pass
        time.sleep(300)


MOTE = "Começar e acabar: lança como está, considera-o feito e corrige depois. Um projeto acabado vale mais do que três quase prontos."


def overview() -> dict:
    """All projects in one panel: phase, progress, effort, and which one to finish first."""
    ss = sessions()
    now = time.time()
    rows = []
    for pr in projects():
        c = pr["caminho"]
        d = load(c) if pr.get("guardado") else {}
        notas = d.get("notas", [])
        feitas = sum(1 for n in notas if n.get("estado") == "feita")
        est = d.get("estagio", "missao")
        fase = STAGE_IDS.index(est) if est in STAGE_IDS else 0
        prog = round(100 * (fase / (len(STAGE_IDS) - 1) * 0.7 + (feitas / len(notas) if notas else 0) * 0.3))
        t = _totals(c, ss)
        try:
            idle = (now - datetime.strptime(t["ultima"], "%Y-%m-%d %H:%M").timestamp()) / 86400 if t["ultima"] else 99
        except ValueError:
            idle = 99
        estado = "finalizado" if est == "publicar" and prog >= 90 else "parado" if idle > 7 else "a avançar"
        # finish-first score: close to the end, effort already invested, still warm
        score = round(prog * 0.5 + min(t["horas"] / 20, 1) * 30 + max(0, 1 - idle / 14) * 20)
        rows.append({"caminho": c, "nome": pr["nome"], "missao": d.get("missao", "") or pr.get("missao", ""), "estagio": est,
                     "estagio_t": dict((a, b) for a, b, _ in STAGES).get(est, est), "progresso": prog, "estado": estado,
                     "dias_parado": round(idle, 1) if idle < 99 else None, "notas_novas": sum(1 for n in notas if n.get("estado") == "nova"),
                     "prioridade": score, **t})
    rows.sort(key=lambda r: -r["prioridade"])
    ativos = [r for r in rows if r["estado"] != "finalizado"]
    conselho = []
    if ativos:
        top = ativos[0]
        conselho.append(f"Acaba primeiro «{top['nome']}»: está em {top['estagio_t']} ({top['progresso']}%), já leva {top['horas']} h e {top['tokens']:,} tokens. Lança-o e corrige depois.")
    parados = [r for r in ativos if r["estado"] == "parado"]
    if parados:
        conselho.append(f"{len(parados)} projeto(s) parado(s) há mais de 7 dias ({', '.join(r['nome'] for r in parados[:4])}): retoma um ou arquiva-o de propósito, para não dividir o foco.")
    abertos = sum(1 for r in rows if r["abertas"])
    if abertos > 2:
        conselho.append(f"Tens {abertos} projetos com sessões abertas ao mesmo tempo. Fecha as que não são do projeto em foco: poupas tokens e atenção.")
    sem_missao = [r["nome"] for r in ativos if not r["missao"]]
    if sem_missao:
        conselho.append(f"Sem missão escrita: {', '.join(sem_missao[:4])}. Uma frase chega e evita que o agente se perca.")
    return {"projetos": rows, "conselho": conselho, "mote": MOTE,
            "totais": {"projetos": len(rows), "a_avancar": sum(1 for r in rows if r["estado"] == "a avançar"),
                       "parados": len(parados), "finalizados": sum(1 for r in rows if r["estado"] == "finalizado"),
                       "tokens": sum(r["tokens"] for r in rows), "horas": round(sum(r["horas"] for r in rows), 1)},
            "permissao": permission()["modo"] or "por definir", "verificado": _iso(now)}


# ---------- the prompt that keeps an agent on track ----------

def focus_prompt(path: str) -> str:
    b = board(path)
    est = dict((s["id"], s["t"]) for s in b["estagios"])
    novas = [n for n in b["notas"] if n["estado"] in ("nova", "agendada")]
    feito = "\n".join(f"- {c['at']} · {c['texto']}" for c in b["commits"][:12]) or "- (sem commits)"
    ideias = "\n".join(f"- [{n['id']}] {n['texto'][:300]} (estágio: {est.get(n['estagio'], n['estagio'])}, quando: {n['quando']}, estado: {n['estado']})" for n in novas) or "- (nenhuma)"
    return f"""És o agente desta sessão no projeto «{b['nome']}» ({b['caminho']}). Antes de fazer seja o que for, lê este storyboard e mantém-te focado.

MISSÃO (o objetivo principal; tudo o que fizeres responde a isto):
{b['missao'] or '(por definir — pergunta-a ao dono numa frase antes de avançar)'}
{('OBJETIVO DESTA FASE: ' + b['objetivo']) if b['objetivo'] else ''}

ESTÁGIO ATUAL: {est.get(b['estagio'], b['estagio'])}. Ordem: {' → '.join(s['t'] for s in b['estagios'])}.

O QUE JÁ FOI FEITO (últimos commits):
{feito}

IDEIAS E PEDIDOS NA FILA (do storyboard):
{ideias}

NÚMEROS ATÉ AGORA: {b['totais']['sessoes']} sessões, {b['totais']['agentes']} agentes, {b['totais']['tokens']:,} tokens, {b['totais']['horas']} h de trabalho.
FERRAMENTAS EM USO: MCP {', '.join(b['usados']['mcp']) or '—'} · skills {', '.join(b['usados']['skills']) or '—'} · modelos {', '.join(b['usados']['modelos']) or '—'}.
PODIA USAR: {', '.join(x['nome'] for x in b['podia_usar']) or '—'}.

REGRAS DE FOCO:
1. Faz uma varredura: o que está instalado, o que o projeto tem e o que a missão pede. Diz em 5 linhas onde estamos.
2. Cada ideia nova entra na fila do seu estágio; só corre fora dele se o dono escolher «agora» ou «em paralelo».
3. Não juntes ferramentas, specs ou código que a missão não pede. O mais simples que cumpre, primeiro.
4. No fim de cada passo, regista no storyboard (ferramenta MCP o1_storyboard_nota, origem «agente») o que mudou e o próximo passo.
5. Nada se apaga e nada se publica, compra ou instala sem o «sim» do dono.
"""
