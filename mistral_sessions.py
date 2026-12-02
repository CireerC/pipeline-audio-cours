"""Transcription Mistral avec plusieurs comptes gratuits, à partir d'un fichier de sessions de navigateur.

Le fichier (mistral_sessions.json) contient, pour chaque compte, son e-mail et un « storage_state » Playwright
(cookies + localStorage des domaines mistral.ai). Il donne un accès complet aux comptes :
  - son chemin vient de la variable d'environnement MISTRAL_SESSIONS (ou de `mistral_sessions` dans config.toml) ;
  - il est relu à chaque appel, jamais copié ailleurs, jamais affiché ni écrit dans un journal ;
  - les journaux montrent au plus l'e-mail du compte utilisé.

Bascule : les comptes sont essayés dans l'ordre du fichier. Un compte qui refuse (429, quota…) est mis de côté
6 h (fichier d'état .mistral_pauses.json). Sur le dernier compte disponible, un 429 est réessayé après 90 s puis
180 s. Si rien ne marche, transcrire() renvoie None : à l'appelant d'utiliser sa solution de secours.

Usage en ligne de commande :
    python mistral_sessions.py verifier
    python mistral_sessions.py transcrire fichier.wav
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import Error as PWError, TimeoutError as PWTimeout, sync_playwright

ROOT = Path(__file__).resolve().parent
ENV_SESSIONS = "MISTRAL_SESSIONS"
URL = "https://console.mistral.ai/audio/speech-to-text"
URL_MOI = "https://console.mistral.ai/api/users/me"
ETAT = ROOT / ".mistral_pauses.json"      # { "<email>": <timestamp de fin de pause> }
ERREURS = ROOT / "erreurs"
PAUSE_S = 6 * 3600
ATTENTES_DERNIER = (90, 180)              # nouveaux essais sur un 429 du dernier compte disponible
BOUTON = re.compile(r"^\s*(Transcrire|Transcribe)\s*$")
REFUS = (402, 403, 429)                   # quota épuisé / trop de demandes : compte mis de côté
FICHIER_REFUSE = (400, 413, 415, 422)     # le fichier lui-même est refusé : inutile d'essayer d'autres comptes

_signales: set[str] = set()               # comptes déconnectés déjà signalés pendant ce lancement


class SessionsErreur(RuntimeError):
    """Fichier de sessions absent ou illisible (message lisible, sans son contenu)."""


# ----------------------------------------------------------------- fichier de sessions
def chemin_sessions(chemin: str | Path | None = None) -> Path | None:
    """Chemin du fichier de sessions : MISTRAL_SESSIONS, sinon celui passé en argument (config.toml)."""
    val = os.environ.get(ENV_SESSIONS) or (str(chemin) if chemin else "")
    return Path(val).expanduser() if val.strip() else None


def charger(chemin: str | Path | None = None) -> list[dict]:
    """Relit le fichier et renvoie la liste des comptes (dans l'ordre du fichier)."""
    path = chemin_sessions(chemin)
    if not path:
        raise SessionsErreur(f"Fichier de sessions Mistral non configuré (variable {ENV_SESSIONS} "
                             "ou `mistral_sessions` dans config.toml).")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SessionsErreur(f"Fichier de sessions Mistral introuvable : {path}") from None
    except (OSError, ValueError) as e:   # le message de json ne cite pas le contenu, seulement la position
        raise SessionsErreur(f"Fichier de sessions Mistral illisible ({type(e).__name__}) : {path}") from None
    comptes = [c for c in (data.get("comptes") or []) if isinstance(c, dict)
               and c.get("email") and isinstance(c.get("storage_state"), dict)]
    if not comptes:
        raise SessionsErreur(f"Aucun compte utilisable dans le fichier de sessions Mistral : {path}")
    return comptes


# ----------------------------------------------------------------- pauses (état local)
def _lire_pauses() -> dict[str, float]:
    try:
        data = json.loads(ETAT.read_text(encoding="utf-8"))
        return {k: float(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _pause_fin(email: str) -> float | None:
    fin = _lire_pauses().get(email.lower())
    return fin if fin and fin > time.time() else None


def mettre_en_pause(email: str, secondes: float = PAUSE_S) -> None:
    now = time.time()
    pauses = {k: v for k, v in _lire_pauses().items() if v > now}   # on oublie les pauses finies
    pauses[email.lower()] = now + secondes
    try:
        ETAT.write_text(json.dumps(pauses, indent=1), encoding="utf-8")
    except OSError:
        pass


def _heure(ts: float) -> str:
    d = dt.datetime.fromtimestamp(ts)
    return f"{d:%Hh%M}" if d.date() == dt.date.today() else f"{d:%d/%m %Hh%M}"


# ----------------------------------------------------------------- navigateur
def _navigateur(pw):
    """Edge headless (sans fenêtre, sans son, ne prend jamais le focus) ; Chromium si Edge n'est pas là."""
    args = ["--mute-audio"]
    err = None
    for essai in range(3):   # le lancement d'Edge échoue parfois une fois, sans raison durable
        try:
            return pw.chromium.launch(channel="msedge", headless=True, args=args)
        except PWError as e:
            err = err or e
            time.sleep(2)
    try:
        return pw.chromium.launch(headless=True, args=args)
    except PWError:
        raise err from None


def _contexte(browser, compte: dict):
    return browser.new_context(storage_state=compte["storage_state"], viewport={"width": 1400, "height": 900})


def _session_valable(request, compte: dict) -> bool:
    """GET /api/users/me : 200 et contient l'e-mail attendu (le corps n'est jamais affiché)."""
    try:
        r = request.get(URL_MOI, timeout=30_000)
        return r.status == 200 and compte["email"].lower() in r.text().lower()
    except PWError:
        return False


def _capture(page, nom: str) -> Path | None:
    try:
        ERREURS.mkdir(exist_ok=True)
        path = ERREURS / f"{dt.datetime.now():%Y%m%d_%H%M%S}_{nom}.png"
        page.screenshot(path=str(path))
        return path
    except Exception:
        return None


def _fermer_popups(page) -> None:
    try:
        from mistral_web import close_popups
        close_popups(page, wait_ms=2_000)
    except ImportError:
        page.keyboard.press("Escape")


def _essayer(browser, compte: dict, audio: Path, timeout_min: float, log) -> tuple[str, object]:
    """Un essai de transcription avec un compte. Renvoie :
    ("ok", données JSON) | ("refus", code) | ("deconnecte", None) | ("fichier", code) | ("erreur", message)."""
    ctx = _contexte(browser, compte)
    try:
        if not _session_valable(ctx.request, compte):
            return "deconnecte", None
        page = ctx.new_page()
        btn = page.locator('button:not([id*="trigger"])', has_text=BOUTON).last
        # La page ignore parfois le fichier déposé trop tôt (pendant son chargement) : on la recharge et on
        # redépose, 3 fois au plus, dans la limite de 120 s d'attente du bouton.
        for essai in range(3):
            try:
                page.goto(URL, timeout=45_000)
                page.locator("input[type=file]").first.wait_for(state="attached", timeout=25_000)
                btn.wait_for(timeout=10_000)
            except PWTimeout:
                # /api/users/me répond, mais la page n'est pas prête : session à moitié valide, ou page modifiée
                shot = _capture(page, "page_mistral")
                return "deconnecte" if any(k in page.url.lower() for k in ("auth", "login", "signin")) else (
                    "erreur", "page de transcription jamais prête" + (f" (capture : {shot})" if shot else ""))
            except PWError as e:
                return "erreur", f"Mistral injoignable ({str(e).splitlines()[0]})"
            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except PWTimeout:
                pass
            _fermer_popups(page)
            page.locator("input[type=file]").first.set_input_files(str(audio))
            fin = time.time() + 40
            while not btn.is_enabled() and time.time() < fin:
                page.wait_for_timeout(1_000)
            if btn.is_enabled():
                break
        if not btn.is_enabled():
            shot = _capture(page, "bouton_transcrire")
            return "erreur", "le bouton « Transcrire » ne s'active pas" + (f" (capture : {shot})" if shot else "")
        try:
            with page.expect_response(lambda r: "/audio/transcriptions" in r.url and r.request.method == "POST",
                                      timeout=timeout_min * 60_000) as info:
                try:
                    btn.click(timeout=10_000)
                except PWTimeout:          # une fenêtre surgissante bloque le clic
                    _fermer_popups(page)
                    btn.click(timeout=10_000)
            r = info.value
        except PWTimeout:
            shot = _capture(page, "attente_transcription")
            return "erreur", f"pas de réponse de Mistral en {timeout_min:g} min" + (f" (capture : {shot})" if shot else "")
        if r.ok:
            return "ok", r.json()
        if r.status == 401:
            return "deconnecte", None
        try:
            detail = re.sub(r"\s+", " ", r.text())[:200]
        except PWError:
            detail = ""
        if r.status in REFUS:
            return "refus", (r.status, detail)
        if r.status in FICHIER_REFUSE:
            return "fichier", (r.status, detail)
        return "erreur", f"code {r.status} {detail}".strip()
    finally:
        ctx.close()


# ----------------------------------------------------------------- API du module
def transcrire_json(chemin_audio: str | Path, sessions: str | Path | None = None, log=print,
                    timeout_min: float = 10) -> dict | None:
    """Transcrit le fichier avec le premier compte disponible ; renvoie la réponse JSON de Mistral
    ({"text", "segments", ...}) ou None si tous les comptes refusent ou sont déconnectés."""
    audio = Path(chemin_audio)
    if not audio.is_file():
        raise FileNotFoundError(audio)
    try:
        comptes = charger(sessions)
    except SessionsErreur as e:
        log(f"  ⚠️ {e}")
        return None
    dispo = []
    for c in comptes:
        fin = _pause_fin(c["email"])
        if fin:
            log(f"  Mistral : {c['email']} en pause jusqu'à {_heure(fin)} (refus récent), compte suivant")
        else:
            dispo.append(c)
    if not dispo:
        log("  Mistral : tous les comptes sont en pause")
        return None
    with sync_playwright() as pw:
        try:
            browser = _navigateur(pw)
        except PWError as e:
            log(f"  ⚠️ Mistral : impossible de lancer Edge ({str(e).splitlines()[0]})")
            return None
        try:
            for i, c in enumerate(dispo):
                email = c["email"]
                essais = 0
                while True:
                    log(f"  Mistral : transcription avec {email}")
                    try:
                        etat, info = _essayer(browser, c, audio, timeout_min, log)
                    except PWError as e:
                        etat, info = "erreur", str(e).splitlines()[0]
                    if etat == "ok":
                        return info
                    if etat == "deconnecte":
                        if email not in _signales:
                            _signales.add(email)
                            log(f"  ⚠️ Mistral : la session de {email} a expiré. Refais le fichier de sessions "
                                "(mistral.py login N, puis mistral.py exporter).")
                        break
                    if etat == "fichier":
                        log(f"  ❌ Mistral refuse ce fichier audio (code {info[0]}) : {info[1]}")
                        return None
                    if etat == "refus":
                        code, detail = info
                        dernier = i == len(dispo) - 1
                        if code == 429 and dernier and essais < len(ATTENTES_DERNIER):
                            attente = ATTENTES_DERNIER[essais]
                            essais += 1
                            log(f"  Mistral : {email} refuse (429) et c'est le dernier compte disponible, "
                                f"nouvel essai dans {attente} s ({essais}/{len(ATTENTES_DERNIER)})")
                            time.sleep(attente)
                            continue
                        mettre_en_pause(email)
                        log(f"  Mistral : {email} refuse (code {code}), mis de côté 6 h"
                            + (f" — {detail}" if detail else ""))
                        break
                    log(f"  ⚠️ Mistral : échec avec {email} ({info}), compte suivant")
                    break
        finally:
            browser.close()
    log("  Mistral : aucun compte n'a pu transcrire")
    return None


def transcrire(chemin_audio: str | Path, sessions: str | Path | None = None, log=print) -> str | None:
    """Texte de la transcription, ou None si aucun compte n'a pu transcrire."""
    data = transcrire_json(chemin_audio, sessions, log)
    return None if data is None else (data.get("text") or "").strip()


def verifier(sessions: str | Path | None = None) -> list[tuple[str, str]]:
    """État de chaque compte, sans ouvrir de page : [(email, "ok" | "en pause jusqu'à …" | "déconnecté")]."""
    out = []
    with sync_playwright() as pw:
        for c in charger(sessions):
            req = pw.request.new_context(storage_state=c["storage_state"])
            try:
                ok = _session_valable(req, c)
            finally:
                req.dispose()
            fin = _pause_fin(c["email"])
            out.append((c["email"], "déconnecté" if not ok else
                        f"en pause jusqu'à {_heure(fin)}" if fin else "ok"))
    return out


if __name__ == "__main__":
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "verifier"
    if cmd == "verifier":
        for email, etat in verifier():
            print(f"{email} : {etat}")
    elif cmd == "transcrire" and len(sys.argv) > 2:
        texte = transcrire(sys.argv[2])
        print(texte if texte is not None else "(aucune transcription : tous les comptes ont refusé)")
        sys.exit(0 if texte is not None else 1)
    else:
        print(__doc__)
        sys.exit(2)
