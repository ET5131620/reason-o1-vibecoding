"""Linked accounts: one AI engine + GitHub + Supabase at the same time, each logged in by its own tool.

The password never passes through REASON O1: "Ligar" opens a terminal with the service's own login command
(the service opens the browser), and the status is read from the service's CLI. Only a fixed list of
commands can be started, and nothing runs without a click in the panel.

GitHub publishing (a skill or a kit made in the REASON O1 folder) goes through the GitHub CLI, on the
person's own account, after a confirmation, and the README carries a "made with REASON O1 / VibeCoding" note.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from . import core
from .about import ABOUT

NOWIN = 0x08000000 if core.IS_WIN else 0
LOGIN = {
    "github": ("gh", ["gh", "auth", "login", "--web", "--git-protocol", "https"]),
    "supabase": ("npx", ["npx", "--yes", "supabase", "login"]),
    "claude": ("claude", ["claude"]),
    "codex": ("codex", ["codex", "login"]),
}
INSTALL = {
    "github": {"winget": "winget install --id GitHub.cli -e", "url": "https://cli.github.com/", "repo": "cli/cli"},
    "supabase": {"npm": "npx supabase --version", "url": "https://supabase.com/docs/guides/local-development/cli/getting-started", "repo": "supabase/cli"},
}
SOON = {
    "google": "Entrar com a conta Google no REASON (chega com a conta RSN única).",
    "redes": "Ligar Facebook, Instagram, TikTok e LinkedIn para publicar direto e ganhar pontos (na agenda do REASON).",
}


def _run(cmd: list[str], timeout=15) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, creationflags=NOWIN)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return -1, str(e)


def _gh_user() -> str:
    if not shutil.which("gh"):
        return ""
    code, out = _run(["gh", "auth", "status", "--hostname", "github.com"])
    m = re.search(r"account\s+([A-Za-z0-9-]+)", out) or re.search(r"as\s+([A-Za-z0-9-]+)", out)
    return m.group(1) if code == 0 and m else ""


def status() -> dict:
    sb_token = (core.HOME / ".supabase" / "access-token").exists()  # only whether it exists, never its content
    eng = {"claude": bool(shutil.which("claude")), "codex": bool(shutil.which("codex"))}
    return {
        "ia": {"claude": eng["claude"], "codex": eng["codex"], "web": ["ChatGPT", "Claude", "Gemini", "Perplexity"]},
        "github": {"cli": bool(shutil.which("gh")), "utilizador": _gh_user(), **INSTALL["github"]},
        "supabase": {"cli": bool(shutil.which("supabase") or shutil.which("npx")), "ligado": sb_token, **INSTALL["supabase"]},
        "em_breve": SOON,
    }


def connect(conta: str) -> dict:
    """Opens a terminal with the service's own login. The person logs in there (and in the browser it opens)."""
    if conta not in LOGIN:
        raise ValueError("Conta desconhecida.")
    exe, cmd = LOGIN[conta]
    if not shutil.which(exe):
        return {"ok": False, "texto": f"Falta o programa «{exe}» neste PC.", "instalar": INSTALL.get(conta)}
    if core.IS_WIN:
        subprocess.Popen(["cmd", "/c", "start", "REASON O1 - login", "cmd", "/k", *cmd])
    elif core.IS_MAC:
        subprocess.Popen(["osascript", "-e", f'tell app "Terminal" to do script "{" ".join(cmd)}"'])
    else:
        subprocess.Popen(["x-terminal-emulator", "-e", *cmd])
    return {"ok": True, "texto": "Abri o login num terminal. Acaba lá (e no browser, se abrir) e carrega em «Verificar»."}


# ---------- GitHub: search and publish ----------

def publishable() -> list[dict]:
    """Skills and kits the person made in the REASON O1 folder: the only things this panel can publish."""
    out = []
    for cat in ("skills", "kits"):
        d = core.folder_for(cat)
        if d.exists():
            for p in sorted(d.iterdir()):
                if p.is_dir() and not p.name.startswith("."):
                    out.append({"nome": p.name, "tipo": "skill" if cat == "skills" else "kit", "caminho": str(p)})
                elif p.suffix == ".json" and cat == "kits":
                    out.append({"nome": p.stem, "tipo": "kit", "caminho": str(p)})
    return out


NOTE = "\n\n---\nFeito com [REASON O1 / VibeCoding]({url}) · grátis e de código aberto.\n"


def publish(caminho: str, nome: str, publico: bool = True) -> dict:
    if not shutil.which("gh"):
        return {"ok": False, "texto": "Falta o GitHub CLI (gh). Liga a conta GitHub primeiro."}
    if not _gh_user():
        return {"ok": False, "texto": "O GitHub CLI não tem sessão iniciada. Carrega em «Ligar» no GitHub."}
    src = Path(caminho).resolve()
    allowed = [core.folder_for("skills").resolve(), core.folder_for("kits").resolve()]
    if not any(a in src.parents for a in allowed):
        raise ValueError("Só se publicam skills e kits da pasta do REASON O1.")
    nome = re.sub(r"[^A-Za-z0-9._-]+", "-", nome or src.stem).strip("-")[:90]
    if not nome:
        raise ValueError("Escolhe um nome para o repositório.")
    work = src if src.is_dir() else src.parent / f"_publicar_{src.stem}"
    if not src.is_dir():  # a kit saved as one JSON file goes into its own folder
        work.mkdir(exist_ok=True)
        shutil.copy2(src, work / src.name)
    readme = work / "README.md"
    url = f"https://github.com/{ABOUT.get('repo', '')}"
    text = readme.read_text(encoding="utf-8") if readme.exists() else f"# {nome}\n"
    if "REASON O1 / VibeCoding" not in text:
        readme.write_text(text.rstrip() + NOTE.format(url=url), encoding="utf-8")
    steps = []
    if not (work / ".git").exists():
        steps += [["git", "-C", str(work), "init", "-b", "main"]]
    steps += [["git", "-C", str(work), "add", "-A"],
              ["git", "-C", str(work), "commit", "-m", "Publicado com REASON O1 / VibeCoding"]]
    for cmd in steps:
        code, out = _run(cmd, 60)
        if code != 0 and "nothing to commit" not in out:
            return {"ok": False, "texto": out[-600:]}
    code, out = _run(["gh", "repo", "create", nome, "--public" if publico else "--private", "--source", str(work), "--push",
                      "--description", "Feito com REASON O1 / VibeCoding"], 180)
    m = re.search(r"https://github\.com/\S+", out)
    return {"ok": code == 0, "texto": out[-600:], "url": m.group(0) if m else ""}
