"""Pipeline cours : audio -> transcription Mistral (Voxtral) -> fiche de cours Claude -> Markdown.

Usage :
    python cours.py watch                      surveille les dossiers d'entrée et traite tout seul
    python cours.py traiter FICHIER [-m MAT]   traite un fichier audio précis
    python cours.py rec [-d DOSSIER]           choisit le dossier du cours, enregistre (Entrée pour arrêter) puis traite
    python cours.py login                      connexion (une fois) à Mistral dans le Edge dédié
    python cours.py verifier                   vérifie que Claude, Mistral et le micro sont prêts
    python cours.py apercu                     transcription de l'enregistrement en cours, sans l'arrêter
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import threading
import traceback
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import os

import requests

ROOT = Path(__file__).resolve().parent
AUDIO_EXT = {".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aac", ".flac", ".webm",
             ".mp4", ".3gp", ".amr", ".mkv", ".mov", ".wma"}
SUPPORT_EXT = (".pdf", ".txt", ".md")
MISTRAL_URL = "https://api.mistral.ai/v1/audio/transcriptions"

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


class PipelineErreur(RuntimeError):
    """Erreur attendue, avec un message lisible (et la solution) : affichée sans trace Python."""


class ClaudeErreur(PipelineErreur):
    pass


LOGIN_CLAUDE = "Claude n'est plus connecté.\n   → dans un terminal, lance :  claude   puis tape  /login"


def is_expected(e: BaseException) -> bool:
    """Erreur « normale » (message déjà lisible) : la nôtre ou celle de mistral_web."""
    return isinstance(e, PipelineErreur) or type(e).__name__ in ("MistralErreur", "SessionExpiree")


def claude_error(output: str) -> ClaudeErreur:
    low = output.lower()
    if "safeguards flagged" in low or "cyber-safeguards" in low:
        return ClaudeErreur("Les protections cybersécurité de Claude ont bloqué la demande (fréquent pour un cours "
                            "sur les malwares ou les attaques, même légitime). Ce n'est pas une panne : relancer "
                            "donnera sans doute la même chose.\n   La transcription est gardée (dossier transcriptions/). "
                            "Pour un usage cyber légitime, voir :\n   "
                            "https://support.claude.com/en/articles/14604842-real-time-cyber-safeguards-on-claude")
    if any(k in low for k in ("not logged in", "/login", "authenticat", "oauth", "401", "invalid api key")):
        return ClaudeErreur(LOGIN_CLAUDE)
    if any(k in low for k in ("usage limit", "rate limit", "limit reached", "429", "quota", "overloaded")):
        return ClaudeErreur("Limite d'utilisation de ton abonnement Claude atteinte (ou serveurs surchargés) : "
                            f"réessaie plus tard.\n   Détail : {output.strip()[:200]}")
    return ClaudeErreur(f"Claude a échoué : {output.strip()[:300] or '(aucun message)'}")


# ----------------------------------------------------------------- config
def load_config() -> dict:
    cfg_path = ROOT / "config.toml"
    if not cfg_path.exists():   # premier lancement : on part du modèle versionné
        shutil.copy(ROOT / "config.example.toml", cfg_path)
        print(f"ℹ️  config.toml créé à partir de config.example.toml (adapte-le si besoin : {cfg_path})")
    with open(cfg_path, "rb") as f:
        cfg = tomllib.load(f)
    cfg["mistral_api_key"] = cfg.get("mistral_api_key") or os.environ.get("MISTRAL_API_KEY", "")
    # fichier de sessions des comptes Mistral gratuits : MISTRAL_SESSIONS, sinon config.toml (chemin seulement)
    sess = os.environ.get("MISTRAL_SESSIONS") or cfg.get("mistral_sessions") or ""
    cfg["mistral_sessions"] = str(p(sess)) if sess.strip() else ""
    return cfg


def p(path: str) -> Path:
    q = Path(path).expanduser()
    return q if q.is_absolute() else ROOT / q


def safe_name(s: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\n\r\t]', " ", s).strip(" .")
    return re.sub(r"\s+", " ", s)[:90] or "Cours"


# ----------------------------------------------------------------- métadonnées audio
DATE_RE = re.compile(r"(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?:[ _T-]?(\d{2})[-_h:.]?(\d{2}))?")


def recording_datetime(audio: Path) -> dt.datetime:
    m = DATE_RE.search(audio.stem)
    if m:
        try:
            y, mo, d, h, mi = (int(x) if x else 0 for x in m.groups())
            return dt.datetime(y, mo, d, h, mi)
        except ValueError:
            pass
    try:
        out = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format_tags=creation_time",
                              "-of", "default=nw=1:nk=1", str(audio)],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        if out:
            return dt.datetime.fromisoformat(out.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    except Exception:
        pass
    return dt.datetime.fromtimestamp(audio.stat().st_mtime)


def guess_matiere(audio: Path, cfg: dict, when: dt.datetime) -> str:
    matieres = cfg.get("matieres", [])
    lower = {m.lower(): m for m in matieres}
    # 1) sous-dossier du dossier d'entrée
    for d in cfg.get("dossiers_entree", []):
        try:
            rel = audio.resolve().relative_to(p(d).resolve())
            if len(rel.parts) > 1:
                return lower.get(rel.parts[0].lower(), rel.parts[0])
        except ValueError:
            continue
    # 2) préfixe dans le nom du fichier ("Reseaux - cours 3.m4a")
    for m in matieres:
        if audio.stem.lower().startswith(m.lower()):
            return m
    # 3) emploi du temps
    for slot in cfg.get("emploi_du_temps", []):
        if when.isoweekday() == slot["jour"] and slot["debut"] <= f"{when:%H:%M}" < slot["fin"]:
            return slot["matiere"]
    return "auto"


# ----------------------------------------------------------------- transcription
def split_audio(audio: Path, minutes: int, tmp: Path) -> list[Path]:
    """Convertit en mp3 mono 16 kHz (petit et parfait pour la voix) et découpe en segments."""
    pattern = tmp / "seg_%03d.mp3"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(audio),
                    "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k",
                    "-f", "segment", "-segment_time", str(minutes * 60), "-reset_timestamps", "1",
                    str(pattern)], check=True)
    return sorted(tmp.glob("seg_*.mp3"))


def mistral_transcribe(seg: Path, cfg: dict) -> str:
    key = cfg["mistral_api_key"]
    if not key:
        raise PipelineErreur("Clé Mistral manquante : remplis mistral_api_key dans config.toml.")
    for attempt in range(4):
        data = [("model", cfg.get("mistral_model", "voxtral-mini-latest"))]
        if cfg.get("langue"):
            data.append(("language", cfg["langue"]))
        with open(seg, "rb") as f:
            r = requests.post(MISTRAL_URL, headers={"Authorization": f"Bearer {key}"},
                              data=data, files={"file": (seg.name, f, "audio/mpeg")}, timeout=900)
        if r.ok:
            return r.json().get("text", "").strip()
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
            log(f"  Mistral {r.status_code}, nouvel essai dans {10 * (attempt + 1)} s")
            time.sleep(10 * (attempt + 1))
            continue
        raise PipelineErreur(f"Erreur API Mistral (code {r.status_code}) : {r.text[:300]}")
    raise PipelineErreur("API Mistral : échec après plusieurs essais")


def mots_reels(text: str) -> int:
    """Nombre de vrais mots (sans les marqueurs de locuteur ni les « ... » que Mistral met sur un son inaudible)."""
    return len(re.sub(r"\[Locuteur \d+\]|[.…]+", " ", text or "").split())


def transcription_vide(text: str, duree_s: float) -> bool:
    """Morceau de plus d'une minute dont Mistral n'a rien compris (moins de 5 mots par minute) :
    typiquement un son trop faible, qu'il rend sous forme de milliers de lignes « ... »."""
    return duree_s >= 60 and mots_reels(text) < 5 * duree_s / 60


# Volume moyen en dessous duquel le morceau est remonté avant d'être envoyé à Mistral. Repères : les cours bien
# transcrits sont entre -19 et -33 dB ; le cours du 18/12 (prof loin du micro) était à -45 dB et revenait vide.
SON_FAIBLE_DB = -40.0


def renforcer_son(audio: Path, tmp: Path) -> Path:
    """Copie du morceau avec le volume remonté et égalisé (prof loin du micro, micro trop bas)."""
    dst = tmp / f"{audio.stem}_fort.mp3"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(audio),
                    "-af", "dynaudnorm=f=150:g=15,volume=6dB", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(dst)],
                   check=True)
    return dst


def transcribe_parts(files: list[Path], cfg: dict, logf=None, profile: Path | None = None,
                     on_part=None, numeros: list[int] | None = None, total: int | None = None) -> list[str]:
    """Transcrit une liste de morceaux audio (web ou API) et renvoie un texte par morceau.
    on_part(index, texte) est appelé dès qu'un morceau est fini (sauvegarde au fur et à mesure).
    Un morceau revenu vide (son trop faible) est renvoyé une fois avec le son remonté ; s'il reste vide,
    c'est une erreur (le morceau n'est pas gardé comme transcrit, une relance le refera)."""
    logf = logf or log
    durees = [audio_duration(f) for f in files]
    num = lambda i: numeros[i] if numeros else i + 1

    def garder(i: int, txt: str) -> None:   # sauvegarde au fur et à mesure, sauf un morceau revenu vide
        if on_part and not transcription_vide(txt, durees[i]):
            on_part(i, txt)
    faibles = [i for i, f in enumerate(files) if durees[i] >= 60 and _volume(f)[0] < SON_FAIBLE_DB]
    with tempfile.TemporaryDirectory() as t:   # son très faible (prof loin du micro) : remonté dès le premier envoi
        envoi = list(files)
        for i in faibles:
            envoi[i] = renforcer_son(files[i], Path(t))
        if faibles:
            logf(f"  son très faible sur le(s) morceau(x) {', '.join(str(num(i)) for i in faibles)} : volume remonté")
        texts = _transcribe_parts(envoi, cfg, logf, profile, on_part=garder, numeros=numeros, total=total)
    vides = [i for i, t in enumerate(texts) if transcription_vide(t, durees[i]) and i not in faibles]
    if not vides:
        encore = [i for i in faibles if transcription_vide(texts[i], durees[i])]
        if encore:
            raise PipelineErreur(
                f"Mistral n'a rien compris au(x) morceau(x) {', '.join(str(num(i)) for i in encore)}, "
                "même avec le son remonté : l'enregistrement est sans doute presque muet à ces endroits "
                "(micro trop loin du prof, ou micro coupé).\n   L'audio est gardé ; écoute-le pour vérifier.")
        return texts
    logf(f"  ⚠️ Mistral n'a rien compris au(x) morceau(x) {', '.join(str(num(i)) for i in vides)} "
         "(son trop faible ?) : nouvel essai avec le son remonté")
    with tempfile.TemporaryDirectory() as t:
        forts = [renforcer_son(files[i], Path(t)) for i in vides]
        textes_forts = _transcribe_parts(forts, cfg, logf, profile, numeros=[num(i) for i in vides], total=total)
    for i, txt in zip(vides, textes_forts):
        texts[i] = txt
        garder(i, txt)
    encore = [i for i in vides + faibles if transcription_vide(texts[i], durees[i])]
    if encore:
        raise PipelineErreur(
            f"Mistral n'a rien compris au(x) morceau(x) {', '.join(str(num(i)) for i in encore)}, "
            "même avec le son remonté : l'enregistrement est sans doute presque muet à ces endroits "
            "(micro trop loin du prof, ou micro coupé).\n   L'audio est gardé ; écoute-le pour vérifier.")
    return texts


def _transcribe_parts(files: list[Path], cfg: dict, logf=None, profile: Path | None = None,
                      on_part=None, numeros: list[int] | None = None, total: int | None = None) -> list[str]:
    logf = logf or log
    if cfg.get("transcription", "web") == "web":
        import mistral_web
        texts: list = [None] * len(files)
        todo = list(range(len(files)))
        if cfg.get("mistral_sessions"):     # comptes gratuits du fichier de sessions, avec bascule
            import mistral_sessions
            while todo:
                i = todo[0]
                logf(f"  Mistral (comptes) : segment {numeros[i] if numeros else i + 1}/{total or len(files)}")
                data = mistral_sessions.transcrire_json(files[i], cfg["mistral_sessions"], log=logf)
                if data is None:
                    break                   # aucun compte disponible : inutile d'essayer les morceaux suivants
                texts[i] = mistral_web.format_transcript(data)
                if on_part:
                    on_part(i, texts[i])
                todo.pop(0)
            if todo:
                if not mistral_web.PROFILE.exists():
                    raise PipelineErreur("Aucun compte Mistral du fichier de sessions n'a pu transcrire "
                                         "(quota épuisé ou sessions expirées) et il n'y a pas de profil de secours.\n"
                                         "   → refais le fichier de sessions, ou lance :  python cours.py login")
                logf("  Mistral : repli sur le profil Edge de `python cours.py login`")
        if todo:
            cb = (lambda k, d: on_part(todo[k], mistral_web.format_transcript(d))) if on_part else None
            datas = mistral_web.transcribe_files(
                [files[i] for i in todo], headless=not cfg.get("navigateur_visible", False), log=logf,
                profile=profile, on_result=cb, numeros=[numeros[i] if numeros else i + 1 for i in todo],
                total=total or len(files))
            for i, d in zip(todo, datas):
                texts[i] = mistral_web.format_transcript(d)
        return texts
    parts = []
    for i, seg in enumerate(files, 1):
        logf(f"  Mistral (API) : segment {i}/{len(files)}")
        parts.append(mistral_transcribe(seg, cfg))
        if on_part:
            on_part(i - 1, parts[-1])
    return parts


def cache_path(audio: Path) -> Path:
    return ROOT / "work" / f"{recording_datetime(audio):%Y%m%d_%H%M}_{safe_name(audio.stem)}.txt"


def transcribe(audio: Path, cfg: dict, cache: Path) -> str:
    if cache.exists() and cache.stat().st_size > 0:
        log("  transcription déjà faite, Mistral n'est pas rappelé")
        return cache.read_text(encoding="utf-8")
    # Chaque morceau est gardé dès qu'il est transcrit : si Mistral bloque au 5e, une relance ne refait que la fin.
    parts_dir = cache.with_suffix("")
    with tempfile.TemporaryDirectory() as t:
        segs = split_audio(audio, int(cfg.get("duree_segment_min", 30)), Path(t))
        seg_txt = lambda i: parts_dir / f"seg_{i:03d}.txt"
        done = {i: seg_txt(i).read_text(encoding="utf-8") for i in range(len(segs)) if seg_txt(i).exists()}
        todo = [i for i in range(len(segs)) if i not in done]
        if done:
            log(f"  {len(done)}/{len(segs)} morceau(x) déjà transcrit(s) lors d'un essai précédent")

        def save(k: int, txt: str) -> None:
            parts_dir.mkdir(parents=True, exist_ok=True)
            seg_txt(todo[k]).write_text(txt, encoding="utf-8")
            done[todo[k]] = txt
        if todo:
            transcribe_parts([segs[i] for i in todo], cfg, on_part=save,
                             numeros=[i + 1 for i in todo], total=len(segs))
    text = "\n\n".join(done[i] for i in range(len(segs)))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(text, encoding="utf-8")
    shutil.rmtree(parts_dir, ignore_errors=True)
    return text


# ----------------------------------------------------------------- Claude
def find_supports(audio: Path) -> list[Path]:
    return [audio.with_suffix(ext) for ext in SUPPORT_EXT if audio.with_suffix(ext).exists()]


MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


def date_fr(d: dt.datetime) -> str:
    return f"{d.day} {MOIS[d.month - 1]} {d.year}"


def md2pdf_clean(md: str, titre: str, matiere: str, when: dt.datetime) -> str:
    """Filet de sécurité md2pdf : frontmatter présent, pas de `#` ni de `---` dans le corps (hors blocs de code)."""
    md = md.strip()
    if md.startswith("---"):
        end = md.find("\n---", 3)
        front, body = (md[:end + 4], md[end + 4:]) if end != -1 else ("", md)
    else:
        front, body = "", md
    if "title:" not in front:
        t = titre.replace('"', "'")
        front = f'---\ntitle: "{t}"\nsubtitle: "{matiere}"\ndate: "{date_fr(when)}"\n---'
    return front + "\n\n" + clean_body(body) + "\n"


def clean_body(body: str) -> str:
    out, in_code = [], False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_code = not in_code
        elif not in_code:
            if re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", line):
                continue                      # pas de séparateurs entre les sections
            if re.match(r"# ", line):
                line = "#" + line             # pas de titre de niveau 1 dans le corps
        out.append(line)
    return "\n".join(out).strip()


def find_claude() -> str:
    claude = shutil.which("claude")
    if not claude:
        raise ClaudeErreur("Claude Code introuvable (commande `claude`).\n"
                           "   → installe-le : https://claude.com/claude-code")
    return claude


def check_claude() -> str:
    """Vérifie que Claude Code est connecté ET répond (une connexion expirée peut encore dire « connecté »)."""
    claude = find_claude()
    st = subprocess.run([claude, "auth", "status"], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=30)
    try:
        if not json.loads(st.stdout).get("loggedIn"):
            raise ClaudeErreur(LOGIN_CLAUDE)
    except json.JSONDecodeError:
        pass                                   # ancienne version sans JSON : le test ci-dessous tranchera
    r = subprocess.run([claude, "-p", "--output-format", "text",
                        "--disallowedTools", "Write", "Edit", "NotebookEdit", "Bash", "WebFetch", "WebSearch"],
                       input="Réponds uniquement : OK", capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120, cwd=ROOT)
    if r.returncode != 0:
        raise claude_error((r.stderr or "") + "\n" + (r.stdout or ""))
    return "Claude : connecté et opérationnel"


def check_mic() -> str:
    lvl = mic_level(default_mic())
    if lvl < SILENCE_DB:
        raise PipelineErreur(f"{MUTE_MSG}\n   (niveau capté : {lvl:.0f} dB)")
    return f"Micro : OK, il capte du son ({lvl:.0f} dB)"


def check_mistral(cfg: dict) -> str:
    if cfg.get("transcription", "web") == "web":
        import mistral_web
        if cfg.get("mistral_sessions"):
            import mistral_sessions
            try:
                etats = mistral_sessions.verifier(cfg["mistral_sessions"])
            except mistral_sessions.SessionsErreur as e:
                etats, probleme = [], str(e)
            else:
                prets = sum(e == "ok" for _, e in etats)
                autres = ", ".join(f"{m} {e}" for m, e in etats if e != "ok")
                probleme = f"aucun compte prêt ({autres})"
                if prets:
                    return f"Mistral : {prets}/{len(etats)} compte(s) prêt(s)" + (f" — {autres}" if autres else "")
            if mistral_web.PROFILE.exists():   # repli : le profil Edge de `cours.py login`
                return mistral_web.check_session() + f" (comptes du fichier de sessions : {probleme})"
            raise PipelineErreur(f"Mistral : {probleme}.\n   → refais le fichier de sessions.")
        return mistral_web.check_session()
    if not cfg.get("mistral_api_key"):
        raise PipelineErreur("Mode API choisi mais clé Mistral absente (mistral_api_key dans config.toml).")
    return "Mistral (API) : clé présente"


def start_checks(cfg: dict, with_mic: bool = True) -> list[tuple[str, threading.Thread, dict]]:
    """Lance les vérifications en arrière-plan (pendant que tu choisis le dossier)."""
    checks = [("Claude", check_claude), ("Mistral", lambda: check_mistral(cfg))]
    if with_mic:
        checks.append(("Micro", check_mic))
    started = []
    for name, fn in checks:
        res: dict = {}

        def run(fn=fn, res=res):
            try:
                res["ok"] = fn()
            except Exception as e:
                if is_expected(e):
                    res["err"] = str(e)
                    return
                res["err"] = f"vérification impossible ({type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''})"
        th = threading.Thread(target=run, daemon=True)
        th.start()
        started.append((name, th, res))
    return started


def report_checks(started) -> bool:
    print("\nVérifications :", flush=True)
    all_ok = True
    for name, th, res in started:
        th.join(timeout=150)
        if "ok" in res:
            print(f"  ✅ {res['ok']}")
        else:
            all_ok = False
            print(f"  ❌ {name} : {res.get('err', 'pas de réponse (délai dépassé)')}")
    print(flush=True)
    return all_ok


def show_failure(e: BaseException, audio: Path | None, folder: Path | None, relance: str | None = None) -> None:
    """Affiche une erreur lisible + comment relancer sans rien perdre."""
    print("\n" + "─" * 60)
    if is_expected(e):
        print(f"❌ {e}")
    else:
        ERR = ROOT / "erreurs"
        ERR.mkdir(exist_ok=True)
        (ERR / "derniere_erreur.txt").write_text(traceback.format_exc(), encoding="utf-8")
        print(f"❌ Erreur inattendue : {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}")
        print(f"   Détail complet : {ERR / 'derniere_erreur.txt'}")
    if audio and (audio.exists() or (audio.parent / audio.stem).is_dir()):   # audio, ou morceaux pas encore recollés
        print(f"\n💾 Rien n'est perdu, l'audio est conservé : {audio}")
        try:
            if cache_path(audio).exists():
                print("   La transcription est déjà faite et gardée : seule l'étape Claude sera refaite.")
        except Exception:
            pass
        cmd = relance or f'python cours.py traiter "{audio}"' + (f' -d "{folder}"' if folder else "")
        print(f"   Pour relancer une fois le problème réglé :\n   {cmd}")
    print("─" * 60, flush=True)


# Claude n'est arrêté que s'il ne donne plus signe de vie : un long cours avec beaucoup de supports
# peut demander plus de 30 min, mais il écrit en continu (chaque mot reçu remet le compteur à zéro).
CLAUDE_SILENCE_MAX = 10 * 60
CLAUDE_DUREE_MAX = 90 * 60


def _run_claude(cmd: list[str], prompt: str, cwd: Path) -> str:
    """Lance Claude en flux : affiche ce qu'il lit et l'avancée de la rédaction, renvoie sa réponse finale."""
    import json
    import queue
    proc = subprocess.Popen(cmd + ["--output-format", "stream-json", "--verbose", "--include-partial-messages"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", cwd=cwd)
    q: queue.Queue = queue.Queue()

    def pump(stream, tag):
        for line in stream:
            q.put((tag, line))
        q.put((tag, None))
    for stream, tag in ((proc.stdout, "out"), (proc.stderr, "err")):
        threading.Thread(target=pump, args=(stream, tag), daemon=True).start()
    try:
        proc.stdin.write(prompt)
        proc.stdin.close()
    except OSError:
        pass
    start = last = tick = time.time()
    result, err, closed, mots, palier = None, [], 0, 0, 300
    while closed < 2:
        try:
            tag, line = q.get(timeout=20)
        except queue.Empty:
            tag = line = None
        now = time.time()
        if now - tick > 90:     # la boucle tourne toutes les 20 s : un trou plus long = PC en veille
            start, last = start + (now - tick), last + (now - tick)   # le temps de veille ne compte pas
            log(f"   (PC sorti de veille après {(now - tick) / 60:.0f} min : on attend Claude)")
        tick = now
        stuck = (f"Claude ne donne plus signe de vie depuis {CLAUDE_SILENCE_MAX // 60} min."
                 if now - last > CLAUDE_SILENCE_MAX else
                 f"Claude n'a pas fini en {CLAUDE_DUREE_MAX // 60} min." if now - start > CLAUDE_DUREE_MAX else "")
        if stuck:
            proc.kill()
            raise ClaudeErreur(stuck)
        if tag is None:
            continue
        if line is None:
            closed += 1
            continue
        last = now
        if tag == "err":
            err.append(line)
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        kind = ev.get("type")
        if kind == "assistant":
            for c in (ev.get("message") or {}).get("content") or []:
                if c.get("type") != "tool_use":
                    continue
                inp = c.get("input") or {}
                if c.get("name") == "Read":
                    log(f"   📖 lit {Path(str(inp.get('file_path', '?'))).name}"
                        + (f" (pages {inp['pages']})" if inp.get("pages") else ""))
                elif c.get("name") in ("Glob", "Grep"):
                    log(f"   🔎 cherche « {inp.get('pattern', '')} »")
        elif kind == "stream_event":
            delta = (ev.get("event") or {}).get("delta") or {}
            if delta.get("type") == "text_delta":
                mots += delta.get("text", "").count(" ")
                if mots >= palier:
                    log(f"   ✍️  rédaction : ~{mots} mots")
                    palier = mots + 1500
        elif kind == "result":
            result = ev
    proc.wait(timeout=60)
    text = (result or {}).get("result") or ""
    if proc.returncode != 0 or not result or result.get("is_error"):
        raise claude_error("".join(err) + "\n" + text)
    return text


def claude_notes(transcript: str, cfg: dict, matiere: str, supports: list[Path],
                 folder: Path | None = None, when: dt.datetime | None = None, consignes: str = "") -> dict:
    when = when or dt.datetime.now()
    cons_txt = ""
    if consignes:
        cons_txt = ("MES NOTES ET CONSIGNES POUR CETTE FICHE (tapées par moi, l'étudiant, pendant le cours ou à la fin) :\n"
                    + consignes + "\n"
                    "- `[14h32 · 18 min]` = noté à 14h32, 18 min après le début de l'enregistrement : repère le passage "
                    "correspondant dans la transcription (environ à cette proportion du texte) et tiens-en compte à cet endroit.\n"
                    "- `[fin]` = consigne donnée à la fin, pour toute la fiche.\n"
                    "- Ces notes PRIMENT sur les consignes générales pour le contenu (ce qu'il faut détailler, souligner, "
                    "ajouter, corriger) ; un point que j'ai marqué important va aussi dans « Ce que le prof a souligné ». "
                    "Elles ne changent pas le format md2pdf ni le format de réponse obligatoire.\n")
    claude = find_claude()
    sup_txt = ""
    if supports:
        sup_txt = ("Supports du cours fournis par le prof (lis-les avec l'outil Read, ils donnent "
                   "l'orthographe exacte des termes et la structure du cours) :\n"
                   + "\n".join(f"- {s}" for s in supports))
    nommage = f"« {when:%Y-%m-%d} - Titre du cours »."
    if folder:
        nommage = ("regarde les noms des fichiers .md déjà présents dans le dossier (hors transcriptions). "
                   "S'ils suivent une convention (ex. « Jour 1 », « Jour 2 » → « Jour 3 » ; « CM3 - Arbres » → "
                   "« CM4 - … » ; « 2026-11-04 - … »), continue-la avec le numéro ou la date qui suit, "
                   "dans le même style. Si aucune convention n'est claire : " + nommage)
    ctx_txt = ""
    if folder:
        ctx_txt = ((ROOT / "prompts" / "contexte_dossier.md").read_text(encoding="utf-8")
                   .replace("{dossier}", str(folder)).replace("{fichiers}", folder_listing(folder)))
    prompt = (ROOT / "prompts" / "notes.md").read_text(encoding="utf-8")
    prompt = (prompt.replace("{matiere}", matiere if matiere != "auto" else "inconnue (déduis-la)")
                    .replace("{matieres}", ", ".join(cfg.get("matieres", [])) or "—")
                    .replace("{supports}", sup_txt)
                    .replace("{contexte}", ctx_txt + ("\n" + cons_txt if cons_txt else ""))
                    .replace("{date_fr}", date_fr(when))
                    .replace("{nommage}", nommage)
                    .replace("{standard}", (ROOT / "prompts" / "standard_md2pdf.md").read_text(encoding="utf-8")))
    # Claude ne peut que LIRE : tous les outils d'écriture / de commande sont interdits.
    cmd = [claude, "-p",
           "--disallowedTools", "Write", "Edit", "NotebookEdit", "Bash", "WebFetch", "WebSearch",
           "--allowedTools", "Read", "Glob", "Grep"]
    if cfg.get("claude_model"):
        cmd += ["--model", cfg["claude_model"]]
    dirs = {str(s.parent) for s in supports} | ({str(folder)} if folder else set())
    if dirs:
        cmd += ["--add-dir", *dirs]
    log("  Claude lit le contexte et rédige la fiche…" if folder else "  Claude rédige la fiche…")
    out = _run_claude(cmd, prompt + "\n" + transcript, folder or ROOT)
    if "---NOTES---" not in out:
        raise ClaudeErreur("La réponse de Claude n'a pas le format attendu : relance simplement le traitement.\n"
                           f"   Début de la réponse : {out.strip()[:200]}")
    meta_txt, rest = out.split("---NOTES---", 1)
    meta = {}
    for line in meta_txt.replace("---META---", "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip()
    notes, sep, comp_txt = rest.partition("---COMPLEMENT:")
    meta["notes"] = notes.strip()
    meta["complements"] = re.findall(r"---COMPLEMENT:\s*(.+?)\s*---[ \t]*\n(.*?)\n---FIN COMPLEMENT---",
                                     sep + comp_txt, flags=re.S)
    return meta


# ----------------------------------------------------------------- dossier de cours (contexte)
ETAT = ROOT / ".etat.json"
TEXT_EXT = {".md", ".txt"}


def _etat() -> dict:
    try:
        data = json.loads(ETAT.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _etat_set(**kw) -> None:
    ETAT.write_text(json.dumps({**_etat(), **kw}), encoding="utf-8")


def choose_folder() -> Path | None:
    """Fenêtre Windows pour choisir le dossier du cours (se souvient du dernier choisi)."""
    import tkinter as tk
    from tkinter import filedialog
    last = _etat().get("dernier_dossier", "")
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askdirectory(title="Choisis le dossier du cours (contexte pour Claude)",
                                     initialdir=last or str(Path.home()), mustexist=True, parent=root)
    root.destroy()
    if not chosen:
        return None
    _etat_set(dernier_dossier=chosen)
    return Path(chosen)


def choose_recordings() -> list[Path]:
    """Fenêtre Windows pour choisir un ou plusieurs enregistrements déjà faits (audio ou vidéo)."""
    import tkinter as tk
    from tkinter import filedialog
    last = _etat().get("dernier_dossier_audio", "")
    if not last or not Path(last).is_dir():
        last = str(ROOT / "enregistrements") if (ROOT / "enregistrements").is_dir() else str(Path.home())
    exts = " ".join(f"*{e}" for e in sorted(AUDIO_EXT))
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askopenfilenames(title="Choisis le ou les enregistrements à traiter (Ctrl+clic pour plusieurs)",
                                         initialdir=last, parent=root,
                                         filetypes=[("Audio et vidéo", exts), ("Tous les fichiers", "*.*")])
    files = [Path(f) for f in root.tk.splitlist(chosen)] if chosen else []
    root.destroy()
    if files:
        _etat_set(dernier_dossier_audio=str(files[0].parent))
    return sorted(files, key=recording_datetime)


def folder_listing(folder: Path, limit: int = 150) -> str:
    files = [f for f in folder.rglob("*") if f.is_file()
             and not any(part.startswith(".") for part in f.relative_to(folder).parts)]
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    lines = [f"- {f.relative_to(folder).as_posix()}  "
             f"({dt.datetime.fromtimestamp(f.stat().st_mtime):%Y-%m-%d}, {f.stat().st_size // 1024} Ko)"
             for f in files[:limit]]
    if len(files) > limit:
        lines.append(f"- … et {len(files) - limit} autres fichiers")
    return "\n".join(lines) or "(dossier vide)"


def unique_path(path: Path) -> Path:
    """Ne jamais écraser un fichier existant : ajoute (2), (3)…"""
    n, cand = 2, path
    while cand.exists():
        cand = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return cand


def apply_complements(folder: Path, complements: list[tuple[str, str]], when: dt.datetime, titre: str) -> list[str]:
    """Ajoute les compléments proposés par Claude À LA FIN des fichiers. Rien n'est jamais supprimé ni réécrit."""
    folder = folder.resolve()
    done = []
    for rel, body in complements:
        target = (folder / rel.strip().strip('"`')).resolve()
        if folder not in target.parents:
            log(f"  complément ignoré (hors du dossier) : {rel}")
            continue
        header = f"## Complément — cours du {when:%d/%m/%Y} ({titre})\n\n"
        appendable = target.is_file() and target.suffix.lower() in TEXT_EXT
        if appendable:
            try:
                target.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                appendable = False      # encodage inconnu : on ne touche pas au fichier
        if appendable:
            backup = ROOT / "sauvegardes" / f"{dt.datetime.now():%Y%m%d_%H%M%S}" / target.relative_to(folder)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
            with open(target, "a", encoding="utf-8") as f:   # mode "a" = ajout à la fin uniquement
                f.write("\n\n" + header + clean_body(body) + "\n")
            done.append(f"complété : {target.relative_to(folder).as_posix()}")
        else:  # Word, PDF, fichier absent… : le complément va dans un nouveau fichier à côté
            new = unique_path(target.with_name(f"{target.stem} - complément {when:%Y-%m-%d}.md"))
            new.parent.mkdir(parents=True, exist_ok=True)
            new.write_text(md2pdf_clean(header + body, f"Complément — {target.stem}", folder.name, when),
                           encoding="utf-8")
            done.append(f"nouveau fichier : {new.relative_to(folder).as_posix()}")
    return done


# ----------------------------------------------------------------- traitement
def drop_audio(audio: Path, cache: Path, cfg: dict, matiere: str, garder_source: bool = False) -> None:
    """Tout est écrit : l'audio et le cache ne servent plus (la transcription est gardée en .txt).
    Appelé seulement après un succès : en cas d'erreur avant, rien n'est supprimé, pour pouvoir relancer.
    garder_source=True : fichier choisi par l'utilisateur, jamais déplacé ni supprimé."""
    if garder_source:
        pass
    elif cfg.get("garder_audio", False):
        dest = p(cfg.get("dossier_archive", "archive")) / safe_name(matiere)
        dest.mkdir(parents=True, exist_ok=True)
        shutil.move(str(audio), unique_path(dest / audio.name))
    else:
        audio.unlink(missing_ok=True)
    cache.unlink(missing_ok=True)
    consignes_path(audio).unlink(missing_ok=True)   # recopiées en tête de la transcription .txt


def process(audio: Path, cfg: dict, matiere: str | None = None, folder: Path | None = None,
            fiche: bool = True, consigne: str | None = None, pdf: bool = False,
            garder_source: bool = False, suite: list[Path] | None = None) -> Path:
    """Transcrit l'audio puis, si fiche=True, fait rédiger la fiche par Claude. Renvoie le fichier créé.
    Les commentaires notés pendant le cours (fichier « … - consignes.txt ») et `consigne` sont donnés à Claude.
    suite : autres fichiers du MÊME cours (dans l'ordre) : une seule transcription mise bout à bout, une seule fiche.
    Chaque fichier garde sa propre transcription en cache (work/) : une relance ne refait que ce qui manque."""
    audio = audio.resolve()
    parts = [audio] + [f.resolve() for f in (suite or [])]
    when = recording_datetime(audio)
    if folder:
        folder = folder.resolve()
        matiere = folder.name
    matiere = matiere or guess_matiere(audio, cfg, when)
    log(f"Traitement de « {audio.name} »"
        + (f" + {len(parts) - 1} autre(s) fichier(s), un seul cours" if len(parts) > 1 else "")
        + f" — matière : {matiere}, date : {when:%Y-%m-%d %H:%M}")
    texts = []
    for n, part in enumerate(parts, 1):
        if len(parts) > 1:
            log(f"  fichier {n}/{len(parts)} : {part.name}")
        cache = cache_path(part)
        seg_dir = part.parent / part.stem
        if not cache.exists() and seg_dir.is_dir() and any(seg_dir.glob("part_*.mp3")):
            # Relance après une erreur : on reprend les morceaux déjà transcrits pendant le cours.
            log("  reprise de l'enregistrement : les morceaux déjà transcrits sont réutilisés")
            finish_recording(seg_dir, None, cfg)
        texts.append(transcribe(part, cfg, cache))
    transcript = texts[0] if len(texts) == 1 else "\n\n".join(
        (f"[— suite du même cours : fichier {n}/{len(texts)} —]\n\n" if n > 1 else "") + t
        for n, t in enumerate(texts, 1))
    log(f"  transcription : {len(transcript.split())} mots")
    blocs = [read_consignes(q) for q in parts]          # commentaires notés pour chaque fichier, dans l'ordre
    if consigne and consigne.strip():
        blocs.append(f"[fin] {consigne.strip()}")
    consignes = "\n".join(b for b in blocs if b)
    if consignes:
        log(f"  {len(consignes.splitlines())} commentaire(s)/consigne(s) pour la fiche")
    notes_txt = f"Mes notes et consignes :\n{consignes}\n\n" if consignes else ""

    if not fiche:   # transcription seule : Claude n'est pas appelé
        if matiere == "auto":
            matiere = "Non classé"
        out_dir = folder or p(cfg.get("dossier_sortie", "Cours")) / safe_name(matiere)
        (out_dir / "transcriptions").mkdir(parents=True, exist_ok=True)
        trans_path = unique_path(out_dir / "transcriptions" / f"{when:%Y-%m-%d %Hh%M} - transcription.txt")
        trans_path.write_text(f"Transcription — {matiere} — {date_fr(when)}, {when:%Hh%M}\n\n"
                              f"{notes_txt}{transcript}\n", encoding="utf-8")
        for q in parts:
            drop_audio(q, cache_path(q), cfg, matiere, garder_source)
        print("\n" + "─" * 60)
        print(f"✅ {trans_path.name}")
        print(f"   📁 {trans_path.parent}")
        print(f"   📝 Transcription seule ({len(transcript.split())} mots), pas de fiche Claude.")
        print("─" * 60, flush=True)
        return trans_path

    supports = [s for q in parts for s in find_supports(q)]
    meta = claude_notes(transcript, cfg, matiere, supports, folder, when, consignes)
    if matiere == "auto":
        found = meta.get("matiere", "").strip()
        known = {m.lower(): m for m in cfg.get("matieres", [])}
        matiere = known.get(found.lower(), found or "Divers")

    titre = meta.get("titre") or audio.stem
    out_dir = folder or p(cfg.get("dossier_sortie", "Cours")) / safe_name(matiere)
    (out_dir / "transcriptions").mkdir(parents=True, exist_ok=True)
    base = safe_name(re.sub(r"\.md$", "", meta.get("fichier", ""), flags=re.I)) if meta.get("fichier") else ""
    base = base or f"{when:%Y-%m-%d} - {safe_name(titre)}"
    note_path = unique_path(out_dir / f"{base}.md")
    trans_path = unique_path(out_dir / "transcriptions" / f"{base} (transcription).txt")

    added = apply_complements(folder, meta.get("complements", []), when, titre) if folder else []
    notes = meta["notes"]
    if added:
        notes += ("\n\n## Compléments ajoutés\n\nCe cours a aussi complété d'autres fichiers du dossier :\n\n"
                  + "\n".join(f"- {a}" for a in added))
    note_path.write_text(md2pdf_clean(notes, titre, matiere, when), encoding="utf-8")
    trans_path.write_text(f"Transcription — {titre}\n{matiere} — {date_fr(when)}\n\n{notes_txt}{transcript}\n",
                          encoding="utf-8")

    pdf_path = convert_pdf(note_path, cfg, quiet=True) if pdf else None
    for q in parts:
        drop_audio(q, cache_path(q), cfg, matiere, garder_source)
    print("\n" + "─" * 60)
    print(f"✅ {note_path.name}")
    if pdf_path:
        print(f"📄 {pdf_path.name}")
    print(f"   📁 {note_path.parent}")
    if meta.get("resume"):
        print(f"   📝 {meta['resume']}")
    for a in added:
        print(f"   ➕ {a}")
    print("─" * 60, flush=True)
    return note_path


# ----------------------------------------------------------------- watch
def is_candidate(f: Path) -> bool:
    return (f.is_file() and f.suffix.lower() in AUDIO_EXT
            and not f.name.startswith((".", "~")) and ".tmp" not in f.name.lower())


def watch(cfg: dict) -> None:
    dirs = [p(d) for d in cfg.get("dossiers_entree", ["inbox"])]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
    log("Surveillance de : " + ", ".join(str(d) for d in dirs) + "  (Ctrl+C pour arrêter)")
    sizes: dict[Path, tuple[int, int]] = {}
    failed: set[Path] = set()
    while True:
        for d in dirs:
            for f in d.rglob("*"):
                if not is_candidate(f) or f in failed:
                    continue
                size = f.stat().st_size
                prev, stable = sizes.get(f, (-1, 0))
                stable = stable + 1 if size == prev and size > 0 else 0
                sizes[f] = (size, stable)
                if stable < 2:          # taille inchangée depuis ~10 s : la synchro est terminée
                    continue
                try:
                    process(f, cfg)
                except Exception as e:  # on log et on passe au suivant, le cache évite de repayer Mistral
                    failed.add(f)
                    log(f"❌ Échec sur {f.name} : {e}\n   (relance le watch ou `python cours.py traiter` pour réessayer)")
                sizes.pop(f, None)
        time.sleep(5)


# ----------------------------------------------------------------- enregistrement PC
def default_mic() -> str:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace").stderr
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if line.rstrip().endswith("(audio)"):
            alt = next((l for l in lines[i + 1:i + 2] if "Alternative name" in l), None)
            return re.search(r'"(.+)"', alt or line).group(1)
    raise PipelineErreur("Aucun micro trouvé (micro désactivé ou non branché ?).")


# Micro coupé = silence total (≈ -90 dB). Un vrai cours ne descend jamais sous -50 dB pendant 10 s
# (mesuré sur un enregistrement réel), donc -60 dB pendant 15 s ne donne pas de fausse alerte.
SILENCE_DB, SILENCE_S = -60, 15
MUTE_MSG = ("Le micro ne capte aucun son : il est sans doute coupé "
            "(touche muet du PC, ou micro désactivé dans les paramètres son de Windows).")


def mic_level(mic: str, seconds: int = 2) -> float:
    """Niveau max (dB) capté par le micro pendant quelques secondes."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-f", "dshow", "-i", f"audio={mic}",
                          "-t", str(seconds), "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30).stderr
    m = re.search(r"max_volume:\s*(-?[\d.]+|-inf)", out)
    if not m:
        raise PipelineErreur("Impossible de lire le micro (utilisé par une autre application ?).")
    return -200.0 if m.group(1) == "-inf" else float(m.group(1))


def _watch_ffmpeg(proc: subprocess.Popen, state: dict) -> None:
    """Lit les messages de ffmpeg pendant l'enregistrement : alerte si le micro est coupé."""
    for raw in proc.stderr:
        line = raw.decode("utf-8", "replace")
        if "silence_start" in line:
            state["muet"] = True
            print(f"\n\a⚠️  [{dt.datetime.now():%H:%M}] MICRO COUPÉ ? Aucun son depuis {SILENCE_S} s.\n"
                  f"   {MUTE_MSG}\n   L'enregistrement continue. (Entrée pour arrêter)", flush=True)
        elif "silence_end" in line and state.get("muet"):
            state["muet"] = False
            print(f"✅ [{dt.datetime.now():%H:%M}] Le son est revenu.", flush=True)
    if not state.get("arret"):
        print(f"\n\a❌ [{dt.datetime.now():%H:%M}] L'enregistrement s'est arrêté tout seul (micro débranché ?).\n"
              "   Appuie sur Entrée pour traiter ce qui a été enregistré.", flush=True)


def audio_duration(f: Path) -> float:
    """Durée (s) d'un fichier audio, 0 s'il est vide ou illisible."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except (ValueError, subprocess.SubprocessError, OSError):
        return 0.0


def usable_parts(parts: list[Path], logf=None) -> list[Path]:
    """Écarte les morceaux vides : une mise en veille du PC pendant l'enregistrement crée un morceau
    de quelques octets sans son, que Mistral ne peut pas décoder."""
    good = []
    for q in parts:
        if audio_duration(q) >= 1.0:
            good.append(q)
        elif logf:
            logf(f"  morceau {int(q.stem.split('_')[1]) + 1} vide ({q.stat().st_size} octets, "
                 "PC mis en veille ?) : ignoré")
    return good


def _live_transcribe(seg_dir: Path, cfg: dict, stop: threading.Event) -> None:
    """Pendant l'enregistrement : transcrit chaque morceau terminé (Mistral seulement, pas Claude)."""
    tried: set[Path] = set()
    while not stop.is_set():
        parts = sorted(seg_dir.glob("part_*.mp3"))
        for part in parts[:-1]:             # le dernier morceau est encore en cours d'écriture
            if part in tried or stop.is_set():
                continue
            tried.add(part)
            n = int(part.stem.split("_")[1]) + 1
            if not usable_parts([part]):
                log(f"   (morceau {n} vide, PC mis en veille ? : ignoré)")
                continue
            try:
                txt = transcribe_parts([part], cfg, logf=lambda m: None)[0]
                part.with_suffix(".txt").write_text(txt, encoding="utf-8")
                log(f"   (morceau {n} transcrit en arrière-plan)")
            except Exception as e:
                log(f"   ⚠️ morceau {n} : transcription en arrière-plan ratée, nouvel essai à la fin "
                    f"({str(e).splitlines()[0] if str(e) else type(e).__name__})")
        stop.wait(15)


def current_recording() -> Path | None:
    """Dossier des morceaux de l'enregistrement en cours (le plus récent)."""
    dirs = [d for d in (ROOT / "enregistrements").glob("*") if d.is_dir() and any(d.glob("part_*.mp3"))]
    return max(dirs, key=lambda d: d.stat().st_mtime) if dirs else None


def apercu(cfg: dict, seg_dir: Path | None = None, ouvrir: bool = True) -> Path:
    """Transcription de l'enregistrement en cours jusqu'à maintenant, SANS l'arrêter ni modifier ses fichiers."""
    seg_dir = seg_dir or current_recording()
    if not seg_dir:
        raise PipelineErreur("Aucun enregistrement en cours.")
    parts = sorted(seg_dir.glob("part_*.mp3"))
    log(f"📸 Aperçu de « {seg_dir.name} » ({len(parts)} morceau(x))…")
    texts: dict[Path, str] = {q: q.with_suffix(".txt").read_text(encoding="utf-8")
                              for q in parts if q.with_suffix(".txt").exists()}
    todo = [q for q in parts if q not in texts]
    if todo:
        import mistral_web
        with tempfile.TemporaryDirectory() as t:
            copies = []
            for q in todo:     # copie propre de ce qui est déjà écrit (le dernier morceau est en cours)
                c = Path(t) / q.name
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "fatal", "-y", "-i", str(q), "-c", "copy",
                                str(c)], check=False)
                if c.exists() and audio_duration(c) >= 1.0:
                    copies.append((q, c))
            if copies:
                log(f"  transcription de {len(copies)} morceau(x) pas encore transcrit(s), dont celui en cours…")
                prof = mistral_web.copy_profile() if cfg.get("transcription", "web") == "web" else None
                try:
                    for (q, _), txt in zip(copies, transcribe_parts([c for _, c in copies], cfg,
                                                                    logf=lambda m: None, profile=prof)):
                        texts[q] = txt
                finally:
                    if prof:
                        shutil.rmtree(prof.parent, ignore_errors=True)
    now = dt.datetime.now()
    text = "\n\n".join(texts[q] for q in parts if texts.get(q))
    out_dir = ROOT / "apercus"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{seg_dir.name} - aperçu {now:%Hh%M}.txt"
    out.write_text(f"Aperçu de la transcription — {seg_dir.name} — jusqu'à {now:%Hh%M}\n"
                   "(l'enregistrement continue ; la fiche finale sera faite à la fin)\n\n" + text + "\n",
                   encoding="utf-8")
    copied = copy_to_clipboard(out.read_text(encoding="utf-8"))
    print(f"📸 Aperçu prêt ({len(text.split())} mots)"
          + (", copié dans le presse-papier (Ctrl+V pour coller)" if copied else "") + f" : {out}", flush=True)
    if ouvrir and cfg.get("apercu_ouvrir", True) and hasattr(os, "startfile"):
        os.startfile(out)
    return out


def copy_to_clipboard(text: str) -> bool:
    """Copie le texte dans le presse-papier Windows (Unicode : accents, émojis…), via l'API Windows."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes
    k32, u32 = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
    k32.GlobalAlloc.argtypes, k32.GlobalAlloc.restype = [wintypes.UINT, ctypes.c_size_t], wintypes.HGLOBAL
    k32.GlobalLock.argtypes, k32.GlobalLock.restype = [wintypes.HGLOBAL], wintypes.LPVOID
    k32.GlobalUnlock.argtypes, k32.GlobalFree.argtypes = [wintypes.HGLOBAL], [wintypes.HGLOBAL]
    u32.OpenClipboard.argtypes, u32.SetClipboardData.argtypes = [wintypes.HWND], [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le") + b"\x00\x00"
    for _ in range(10):                      # le presse-papier peut être occupé un court instant
        if u32.OpenClipboard(None):
            break
        time.sleep(0.1)
    else:
        return False
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(0x0002, len(data))          # GMEM_MOVEABLE
        ptr = k32.GlobalLock(h)
        ctypes.memmove(ptr, data, len(data))
        k32.GlobalUnlock(h)
        if not u32.SetClipboardData(13, h):             # CF_UNICODETEXT
            k32.GlobalFree(h)
            return False
        return True
    finally:
        u32.CloseClipboard()


def _apercu_safe(cfg: dict, seg_dir: Path) -> None:
    try:
        apercu(cfg, seg_dir)
    except Exception as e:
        print(f"⚠️  Aperçu impossible : {str(e).splitlines()[0] if str(e) else type(e).__name__} "
              "(l'enregistrement continue)", flush=True)


# Test du son : ce que Mistral comprend des dernières minutes. Un cours bien capté donne ~100-150 mots/min
# (pauses comprises) ; en dessous de 35, la fiche aura de gros trous.
TEST_FENETRE_S = 120
MOTS_MIN_OK, MOTS_MIN_FAIBLE = 70, 35


def _volume(f: Path) -> tuple[float, float]:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(f), "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120).stderr
    get = lambda k: (lambda m: -200.0 if not m or m.group(1) == "-inf" else float(m.group(1)))(
        re.search(rf"{k}:\s*(-?[\d.]+|-inf)", out))
    return get("mean_volume"), get("max_volume")


def sound_test(cfg: dict, seg_dir: Path | None = None, folder: Path | None = None) -> str:
    """Teste les dernières minutes de l'enregistrement en cours (sans l'arrêter) : niveau du son et
    quantité de paroles que Mistral comprend. Renvoie « ok », « moyen », « mauvais » ou « inconnu »."""
    seg_dir = seg_dir or current_recording()
    parts = sorted(seg_dir.glob("part_*.mp3")) if seg_dir else []
    if not parts:
        raise PipelineErreur("Aucun enregistrement en cours.")
    log("🔊 Test du son sur les dernières minutes (l'enregistrement continue)…")
    with tempfile.TemporaryDirectory() as t:
        full, clip = Path(t) / "complet.mp3", Path(t) / "extrait.mp3"
        for src in (parts[-1], *(parts[-2:-1])):   # morceau en cours ; s'il vient de commencer, le précédent
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "fatal", "-y", "-i", str(src), "-c", "copy",
                            str(full)], check=False)
            dur = audio_duration(full) if full.exists() else 0
            if dur >= 45:
                break
        if dur < 30:
            print("🔊 Test du son : pas encore assez d'audio, réessaie dans une minute (t + Entrée).", flush=True)
            return "inconnu"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "fatal", "-y", "-ss", f"{max(0, dur - TEST_FENETRE_S):.1f}",
                        "-i", str(full), "-c", "copy", str(clip)], check=False)
        clip_dur = audio_duration(clip)
        mean_db, max_db = _volume(clip)
        import mistral_web
        prof = mistral_web.copy_profile() if cfg.get("transcription", "web") == "web" else None
        try:
            text = transcribe_parts([clip], cfg, logf=lambda m: None, profile=prof)[0]
        except Exception as e:
            print(f"🔊 Test du son : Mistral n'a pas pu transcrire l'extrait "
                  f"({str(e).splitlines()[0] if str(e) else type(e).__name__}).\n"
                  f"   Niveau : moyen {mean_db:.0f} dB, max {max_db:.0f} dB.", flush=True)
            return "inconnu"
        finally:
            if prof:
                shutil.rmtree(prof.parent, ignore_errors=True)
    words = re.sub(r"\[Locuteur \d+\]", " ", text).split()
    wpm = len(words) / max(clip_dur / 60, 0.5)
    extrait = " ".join(words[-25:])
    mesure = f"{wpm:.0f} mots/min compris, niveau moyen {mean_db:.0f} dB"
    print("─" * 60)
    if wpm >= MOTS_MIN_OK:
        verdict = "ok"
        print(f"✅ Test du son : OK, Mistral comprend bien ({mesure}).")
    elif wpm >= MOTS_MIN_FAIBLE:
        verdict = "moyen"
        print(f"⚠️  Test du son : MOYEN ({mesure}). La fiche risque d'avoir des trous.\n"
              "   Si tu peux, rapproche le PC du prof, ou enregistre aussi au téléphone en secours.")
    else:
        verdict = "mauvais"
        cmd = 'python cours.py traiter "<audio du téléphone>"' + (f' -d "{folder}"' if folder else "")
        print(f"\a❌ Test du son : MAUVAIS, presque rien n'est compris ({mesure}).\n"
              "   Si le prof parle déjà : 📱 passe sur le téléphone, posé près de lui\n"
              "   (laisse cet enregistrement tourner en secours). À la fin, récupère l'audio du téléphone et lance :\n"
              f"   {cmd}\n"
              "   Si le cours n'a pas encore vraiment commencé : refais le test quand il parle (t + Entrée).")
    print(f"   Extrait : « {extrait} »" if extrait else "   Extrait : (aucune parole reconnue)")
    print("─" * 60, flush=True)
    return verdict


def _sound_test_safe(cfg: dict, seg_dir: Path, folder: Path | None) -> None:
    try:
        sound_test(cfg, seg_dir, folder)
    except Exception as e:
        print(f"⚠️  Test du son impossible : {str(e).splitlines()[0] if str(e) else type(e).__name__} "
              "(l'enregistrement continue)", flush=True)


def record(cfg: dict, folder: Path | None) -> tuple[Path, threading.Thread]:
    """Enregistre en morceaux de 30 min, transcrits au fur et à mesure. Renvoie le dossier des morceaux."""
    rec_dir = ROOT / "enregistrements"
    now = dt.datetime.now()
    seg_dir = rec_dir / f"{now:%Y-%m-%d_%H%M}{'_' + safe_name(folder.name) if folder else ''}"
    seg_dir.mkdir(parents=True, exist_ok=True)
    mic = default_mic()
    seg_s = int(float(cfg.get("duree_segment_min", 30)) * 60)
    proc = subprocess.Popen(["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "info", "-f", "dshow",
                             "-i", f"audio={mic}", "-af", f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_S}",
                             "-ac", "1", "-ar", "16000", "-b:a", "64k",
                             "-f", "segment", "-segment_time", str(seg_s), "-reset_timestamps", "1",
                             str(seg_dir / "part_%03d.mp3")],
                            stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    state: dict = {}
    threading.Thread(target=_watch_ffmpeg, args=(proc, state), daemon=True).start()
    stop = threading.Event()
    live = threading.Thread(target=_live_transcribe, args=(seg_dir, cfg, stop), daemon=True)
    live.start()
    test_min = float(cfg.get("test_son_min", 3))
    if test_min > 0:     # test du son automatique au début du cours
        threading.Thread(target=lambda: stop.wait(test_min * 60) or _sound_test_safe(cfg, seg_dir, folder),
                         daemon=True).start()
    log("🎙️  Enregistrement en cours…  Entrée = arrêter  ·  a + Entrée = aperçu  ·  t + Entrée = test du son"
        + (f" (automatique à {test_min:g} min)" if test_min > 0 else "") + "\n"
        "    ✏️  Tape un commentaire + Entrée pour le noter pour la fiche "
        "(ex. « important pour l'exam », « détaille l'exemple du routage »)")
    notes = consignes_path(seg_dir.parent / f"{seg_dir.name}.mp3")
    while True:
        try:
            line = input().strip()
        except (KeyboardInterrupt, EOFError):
            break
        cmd = line.lower()
        if cmd in ("a", "apercu", "aperçu"):
            threading.Thread(target=_apercu_safe, args=(cfg, seg_dir), daemon=True).start()
            continue
        if cmd in ("t", "test"):
            threading.Thread(target=_sound_test_safe, args=(cfg, seg_dir, folder), daemon=True).start()
            continue
        if cmd in ("", "q", "stop", "fin", "arret", "arrêt", "arreter", "arrêter"):
            break
        t = dt.datetime.now()
        add_consigne(notes, f"[{t:%Hh%M} · {(t - now).seconds // 60} min] {line}")
        print(f"   📌 Noté pour la fiche ({(t - now).seconds // 60} min) — l'enregistrement continue", flush=True)
    state["arret"] = True
    try:
        proc.stdin.write(b"q")
        proc.stdin.flush()
    except OSError:
        pass
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
    stop.set()
    log(f"Enregistrement terminé ({(dt.datetime.now() - now).seconds // 60} min).")
    return seg_dir, live


def finish_recording(seg_dir: Path, live: threading.Thread | None, cfg: dict) -> Path:
    """Recolle les morceaux en un seul audio, transcrit ceux qui restent, et prépare la transcription complète."""
    if live and live.is_alive():
        log("  (fin de la transcription du morceau en cours…)")
        live.join()
    parts = usable_parts(sorted(seg_dir.glob("part_*.mp3")), log)
    if not parts:
        raise PipelineErreur("Aucun audio n'a été enregistré (micro indisponible ?).")
    out = seg_dir.parent / f"{seg_dir.name}.mp3"
    lst = seg_dir / "liste.txt"
    # Noms relatifs (la liste est à côté des morceaux) : le chemin complet peut contenir une apostrophe
    # (« Appel d'offre »), qui casse la syntaxe 'file …' de ffmpeg. Échappement ffmpeg par sécurité.
    lst.write_text("".join("file '" + q.name.replace("'", "'\\''") + "'\n" for q in parts), encoding="utf-8")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "fatal", "-y", "-f", "concat", "-safe", "0",
                    "-i", str(lst), "-c", "copy", str(out)], check=True)
    missing = [q for q in parts if not q.with_suffix(".txt").exists()
               or transcription_vide(q.with_suffix(".txt").read_text(encoding="utf-8"), audio_duration(q))]
    done = len(parts) - len(missing)
    if done:
        log(f"  {done} morceau(x) déjà transcrit(s) pendant le cours")
    if missing:   # envoyés ensemble ; chacun est gardé dès qu'il est transcrit
        transcribe_parts(missing, cfg, on_part=lambda k, txt: missing[k].with_suffix(".txt").write_text(
            txt, encoding="utf-8"), numeros=[parts.index(q) + 1 for q in missing], total=len(parts))
    text = "\n\n".join(q.with_suffix(".txt").read_text(encoding="utf-8") for q in parts)
    cache = cache_path(out)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(text, encoding="utf-8")
    shutil.rmtree(seg_dir, ignore_errors=True)
    return out


def consignes_path(audio: Path) -> Path:
    """Commentaires notés pendant le cours (et consigne finale), à côté de l'audio : survivent à une erreur."""
    return audio.with_name(f"{audio.stem} - consignes.txt")


def add_consigne(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:     # écrit tout de suite : rien n'est perdu si le PC plante
        f.write(line.replace("\n", " ").strip() + "\n")


def read_consignes(audio: Path, extra: str | None = None) -> str:
    path = consignes_path(audio)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    if extra and extra.strip():
        lines.append(f"[fin] {extra.strip()}")
    return "\n".join(l for l in lines if l.strip())


def ask_fiche(cfg: dict) -> tuple[str, str]:
    """Après l'arrêt : (« oui » | « non » | « pdf », consigne finale éventuelle pour Claude).
    Entrée = oui ; n = transcription seule ; p = fiche + PDF ; tout autre texte = oui + cette consigne
    (« p <texte> » = PDF + consigne)."""
    pdf_ok = bool(cfg.get("md2pdf_script"))
    prompt = ("📝 Fiche Claude ?  [Entrée] oui  ·  n = non, transcription seule"
              + ("  ·  p = fiche .md + PDF" if pdf_ok else "")
              + "\n   (ou tape une consigne pour la fiche, ex. « insiste sur les exercices »"
              + (", « p … » pour la consigne + PDF" if pdf_ok else "") + ") : ")
    while True:
        try:
            raw = input(prompt).strip()
        except EOFError:
            return "oui", ""
        ans = raw.lower()
        if ans in ("", "o", "oui", "y", "yes"):
            return "oui", ""
        if ans in ("n", "non", "no"):
            return "non", ""
        if ans in ("p", "pdf") and pdf_ok:
            return "pdf", ""
        if pdf_ok and re.match(r"p\s", ans) and len(raw) > 5:
            return "pdf", raw[2:].strip()
        if len(raw) > 3:                      # un vrai texte : c'est une consigne pour Claude
            return "oui", raw
        print("   Réponds par Entrée (oui), n" + (", p" if pdf_ok else "") + ", ou tape une consigne.")


def convert_pdf(note: Path, cfg: dict, quiet: bool = False) -> Path | None:
    """Crée le PDF à côté de la fiche (la fiche .md est gardée). Renvoie le PDF, ou None si raté."""
    if not cfg.get("md2pdf_script"):
        print("   ⚠️ PDF non créé : md2pdf_script n'est pas renseigné dans config.toml")
        return None
    script = p(cfg["md2pdf_script"])
    if not script.exists():
        print(f"   ⚠️ PDF non créé : convertisseur introuvable ({script})")
        return None
    cmd = [sys.executable, str(script), str(note), "-m", cfg.get("md2pdf_mode", "academic")]
    if cfg.get("md2pdf_theme"):
        cmd += ["-t", str(p(cfg["md2pdf_theme"]))]
    log("  Conversion en PDF…")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           cwd=script.parent, timeout=600)
        ok = r.returncode == 0 and note.with_suffix(".pdf").exists()
        detail = (r.stderr or r.stdout).strip()[-300:]
    except subprocess.TimeoutExpired:
        ok, detail = False, "délai dépassé (10 min)"
    except OSError as e:
        ok, detail = False, str(e)
    if not ok:
        print(f"   ⚠️ Conversion PDF ratée (la fiche .md est bien là) : {detail}", flush=True)
        return None
    if not quiet:
        print(f"   📄 {note.with_suffix('.pdf').name}", flush=True)
    return note.with_suffix(".pdf")


# ----------------------------------------------------------------- main
def traiter_fichiers(cfg: dict) -> bool:
    """Comme `rec`, mais pour des enregistrements déjà faits : fichiers → dossier du cours → fiche/PDF → traitement.
    Plusieurs fichiers = UN SEUL cours (mis bout à bout dans l'ordre chronologique, une seule fiche).
    Les fichiers choisis ne sont jamais supprimés ni déplacés. Renvoie True si tout a réussi."""
    print("Choisis le ou les enregistrements du cours (fenêtre Windows)…", flush=True)
    files = choose_recordings()
    if not files:
        print("Aucun fichier choisi.")
        return False
    if len(files) > 1:
        log(f"{len(files)} fichiers = un seul cours, dans cet ordre :")
    for n, f in enumerate(files, 1):
        d = audio_duration(f)
        log(f"🎧 {f'{n}. ' if len(files) > 1 else ''}{f.name}  "
            f"({f'{d / 60:.0f} min' if d >= 60 else f'{d:.0f} s'}, {recording_datetime(f):%d/%m %Hh%M})")
    print("\nVérification de Claude et Mistral pendant que tu choisis le dossier…", flush=True)
    checks = start_checks(cfg, with_mic=False)
    folder = choose_folder()
    if folder:
        log(f"📁 Dossier du cours : {folder}")
    else:
        log("Aucun dossier choisi : la fiche ira dans Cours/ (sans contexte).")
    if not report_checks(checks):
        if input("   Continuer quand même ? (o/N) ").strip().lower() not in ("o", "oui", "y"):
            return False
    choix, consigne = ask_fiche(cfg)
    try:   # plusieurs fichiers = un seul et même cours, mis bout à bout dans l'ordre chronologique
        process(files[0], cfg, folder=folder, fiche=choix != "non", consigne=consigne or None,
                pdf=choix == "pdf", garder_source=True, suite=files[1:])
        return True
    except Exception as e:
        show_failure(e, files[0].resolve(), folder,
                     relance="relance traiter_enregistrements.bat et rechoisis "
                             + ("ce fichier" if len(files) == 1 else "les mêmes fichiers")
                             + " (ce qui est déjà transcrit est réutilisé)")
        return False


def main() -> None:
    ap = argparse.ArgumentParser(description="Audio de cours -> fiche Markdown")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("watch", help="surveille les dossiers d'entrée")
    sub.add_parser("login", help="se connecter à Mistral (une fois)")
    sub.add_parser("verifier", help="vérifie que Claude, Mistral et le micro sont prêts")
    sub.add_parser("apercu", help="transcription de l'enregistrement en cours, sans l'arrêter")
    sub.add_parser("testson", help="teste le son des dernières minutes de l'enregistrement en cours")
    t = sub.add_parser("traiter", help="traite un fichier audio")
    t.add_argument("fichier", type=Path)
    t.add_argument("-m", "--matiere")
    t.add_argument("-d", "--dossier", type=Path, help="dossier du cours (contexte + destination)")
    t.add_argument("--sans-fiche", action="store_true", help="transcription seule, sans fiche Claude")
    t.add_argument("--pdf", action="store_true", help="convertir aussi la fiche en PDF (md2pdf)")
    t.add_argument("-c", "--consigne", help="consigne pour Claude (ex. \"insiste sur les exercices\")")
    sub.add_parser("fichiers", help="choisit un ou plusieurs enregistrements déjà faits, puis le dossier du cours, "
                                    "et les traite (l'original est gardé)")
    r = sub.add_parser("rec", help="choisit le dossier du cours, enregistre depuis le micro du PC puis traite")
    r.add_argument("-d", "--dossier", type=Path, help="dossier du cours (sinon une fenêtre demande)")
    a = ap.parse_args()
    cfg = load_config()
    if a.cmd == "login":
        import mistral_web
        mistral_web.login()
    elif a.cmd == "apercu":
        try:
            apercu(cfg)
        except Exception as e:
            show_failure(e, None, None)
            sys.exit(1)
    elif a.cmd == "testson":
        try:
            sound_test(cfg)
        except Exception as e:
            show_failure(e, None, None)
            sys.exit(1)
    elif a.cmd == "verifier":
        sys.exit(0 if report_checks(start_checks(cfg)) else 1)
    elif a.cmd == "watch":
        watch(cfg)
    elif a.cmd == "fichiers":
        sys.exit(0 if traiter_fichiers(cfg) else 1)
    elif a.cmd == "traiter":
        try:
            process(a.fichier, cfg, a.matiere, a.dossier, fiche=not a.sans_fiche, consigne=a.consigne,
                    pdf=a.pdf and not a.sans_fiche)
        except Exception as e:
            show_failure(e, a.fichier.resolve(), a.dossier)
            sys.exit(1)
    else:
        print("Vérification de Claude, Mistral et du micro pendant que tu choisis le dossier…", flush=True)
        checks = start_checks(cfg)
        folder = a.dossier or choose_folder()
        if folder:
            log(f"📁 Dossier du cours : {folder}")
        else:
            log("Aucun dossier choisi : la fiche ira dans Cours/ (sans contexte).")
        if not report_checks(checks):
            print("⚠️  Tu peux quand même enregistrer : l'audio sera gardé et tu pourras le traiter plus tard.")
            if input("   Enregistrer quand même ? (o/N) ").strip().lower() not in ("o", "oui", "y"):
                return
        out = None
        try:
            seg_dir, live = record(cfg, folder)
            out = seg_dir.parent / f"{seg_dir.name}.mp3"
            choix, consigne = ask_fiche(cfg)
            if consigne:
                add_consigne(consignes_path(out), f"[fin] {consigne}")
            out = finish_recording(seg_dir, live, cfg)
            process(out, cfg, folder=folder, fiche=choix != "non", pdf=choix == "pdf")
        except Exception as e:
            show_failure(e, out if out and (out.exists() or (out.parent / out.stem).is_dir()) else None, folder)
            sys.exit(1)


if __name__ == "__main__":
    main()
