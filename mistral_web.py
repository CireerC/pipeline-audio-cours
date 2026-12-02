"""Transcription via la page « Reconnaissance vocale » de Mistral Studio (compte gratuit), pilotée par Edge.

La page appelle elle-même l'API de Mistral : on dépose le fichier, on clique « Transcrire »,
et on récupère la réponse JSON (texte + locuteurs) au passage, sans lire l'affichage.
"""
from __future__ import annotations

import datetime as dt
import re
import tempfile
import time
from pathlib import Path

from playwright.sync_api import Error as PWError, TimeoutError as PWTimeout, sync_playwright

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / ".navigateur"          # profil Edge dédié : garde ta connexion Mistral
URL = "https://console.mistral.ai/audio/speech-to-text"
ERREURS = ROOT / "erreurs"


class MistralErreur(RuntimeError):
    """Erreur Mistral avec un message lisible (et la solution)."""


class SessionExpiree(MistralErreur):
    pass


def _launch(pw, headless: bool, profile: Path | None = None):
    try:
        return pw.chromium.launch_persistent_context(
            str(profile or PROFILE), channel="msedge", headless=headless, viewport={"width": 1400, "height": 900})
    except PWError as e:
        if "ProcessSingleton" in str(e) or "already in use" in str(e).lower() or "lock" in str(e).lower():
            raise MistralErreur("Le navigateur de la pipeline est déjà ouvert (une autre transcription ou "
                                "`login` en cours ?). Ferme-le puis réessaie.")
        raise MistralErreur(f"Impossible de lancer Edge : {str(e).splitlines()[0]}")


def _screenshot(page, nom: str) -> Path | None:
    try:
        ERREURS.mkdir(exist_ok=True)
        path = ERREURS / f"{dt.datetime.now():%Y%m%d_%H%M%S}_{nom}.png"
        page.screenshot(path=str(path))
        return path
    except Exception:
        return None


def _open_page(page) -> None:
    """Ouvre la page Reconnaissance vocale et vérifie qu'elle est utilisable, sinon explique pourquoi."""
    try:
        page.goto(URL, timeout=45_000)
    except PWError as e:
        raise MistralErreur("Mistral est injoignable (connexion internet ? site en panne ?).\n"
                            f"   Détail : {str(e).splitlines()[0]}")
    try:
        page.locator("input[type=file]").first.wait_for(state="attached", timeout=25_000)
        page.locator('button:not([id*="trigger"])', has_text="Transcrire").last.wait_for(timeout=10_000)
        close_popups(page, wait_ms=2_000)
        return
    except PWTimeout:
        pass
    url = page.url.lower()
    if any(k in url for k in ("auth", "login", "signin", "sign-in", "sso")):
        raise SessionExpiree("Tu n'es plus connecté à Mistral.\n   → lance :  python cours.py login")
    shot = _screenshot(page, "page_mistral")
    raise MistralErreur("La page Reconnaissance vocale de Mistral ne ressemble plus à ce qui est prévu "
                        "(page modifiée par Mistral, ou bloquée).\n"
                        f"   URL : {page.url}\n"
                        + (f"   Capture d'écran : {shot}\n" if shot else "")
                        + "   → mets navigateur_visible = true dans config.toml pour voir ce qui se passe,\n"
                          "     ou passe transcription = \"api\" (payant) en attendant.")


def close_popups(page, wait_ms: int = 0) -> bool:
    """Ferme les fenêtres surgissantes de Mistral (« Quoi de neuf », annonces…) qui bloquent les clics."""
    dialog = page.locator('[role="dialog"], [role="alertdialog"]')
    if wait_ms:   # elles s'affichent souvent avec un petit délai après le chargement
        try:
            dialog.first.wait_for(state="visible", timeout=wait_ms)
        except PWTimeout:
            return False
    closed = False
    try:   # best effort : une fenêtre qui disparaît pendant qu'on la ferme ne doit pas faire échouer la page
        for _ in range(4):
            visible = [d for d in dialog.all() if d.is_visible()]
            if not visible:
                break
            page.keyboard.press("Escape")
            page.wait_for_timeout(600)
            if any(d.is_visible() for d in dialog.all()):
                for d in dialog.all():   # bouton de fermeture (la croix : bouton sans texte, ou « Fermer/Close »)
                    if not d.is_visible():
                        continue
                    for b in d.locator("button").all():
                        label = ((b.get_attribute("aria-label") or "") + (b.inner_text(timeout=2_000) or "")).strip().lower()
                        if not label or any(k in label for k in ("close", "fermer", "×", "x")):
                            b.click(timeout=3_000)
                            page.wait_for_timeout(600)
                            break
            closed = True
    except PWError:
        pass
    return closed


def copy_profile() -> Path:
    """Copie temporaire du profil (connexion Mistral incluse), pour transcrire en parallèle
    d'un enregistrement en cours sans se disputer le profil principal."""
    import shutil
    import tempfile
    dst = Path(tempfile.mkdtemp(prefix="cours_profil_")) / "profil"
    skip = shutil.ignore_patterns("Cache", "Code Cache", "GPUCache", "GrShaderCache", "ShaderCache",
                                  "Service Worker", "Crashpad", "lockfile", "Singleton*", "*.log")
    try:
        if PROFILE.exists():
            shutil.copytree(PROFILE, dst, ignore=skip)
        else:                   # pas de profil (comptes du fichier de sessions seulement) : profil vide
            dst.mkdir(parents=True)
    except shutil.Error:
        pass                    # quelques fichiers verrouillés par Edge : sans importance
    return dst


def check_session() -> str:
    """Vérification rapide (sans transcrire) : renvoie un message OK, ou lève MistralErreur."""
    with sync_playwright() as pw:
        ctx = _launch(pw, headless=True)
        try:
            _open_page(ctx.pages[0] if ctx.pages else ctx.new_page())
        finally:
            ctx.close()
    return "Mistral : connecté, page de transcription accessible"


def login() -> None:
    """Ouvre Edge pour que tu te connectes à Mistral. Se ferme tout seul une fois la page atteinte."""
    with sync_playwright() as pw:
        ctx = _launch(pw, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(URL)
        print("Connecte-toi à Mistral dans la fenêtre Edge (15 min max)…", flush=True)
        deadline = time.time() + 15 * 60
        last_goto = 0.0
        while time.time() < deadline:
            try:
                url = page.url.lower()
                if URL in page.url and page.locator("input[type=file]").count():
                    print("✅ Connecté. Tu peux lancer la pipeline.")
                    time.sleep(2)
                    break
                # Connecté mais redirigé ailleurs (accueil, choix d'espace…) : on rouvre la page de transcription.
                logged_in = "console.mistral.ai" in url and not any(
                    k in url for k in ("auth", "login", "signin", "sign-in", "sso", "register", "signup"))
                if logged_in and URL not in page.url and time.time() - last_goto > 10:
                    last_goto = time.time()
                    page.goto(URL, timeout=45_000)
            except PWTimeout:
                pass
            except Exception:  # fenêtre fermée par l'utilisateur
                break
            time.sleep(2)
        ctx.close()


# secondes d'attente avant chaque nouvel essai si Mistral est saturé ou limite le débit (~10 min au total)
SURCHARGE_ATTENTES = (30, 90, 180, 300)


LOT_MAX = 10      # la page accepte jusqu'à 10 fichiers d'un coup


def _upload_batch(page, files: list[Path], timeout_min: int, log, durees: list[float] | None = None):
    """Dépose jusqu'à 10 fichiers ensemble, clique « Transcrire » une fois et renvoie
    (données JSON de Mistral pour chaque fichier, dans le même ordre ou None ; réponses en erreur)."""
    btn = page.locator('button:not([id*="trigger"])', has_text="Transcrire").last
    for essai in range(1, 4):
        _open_page(page)
        try:   # laisse la page finir de se charger, sinon elle peut ignorer le fichier déposé
            page.wait_for_load_state("networkidle", timeout=15_000)
        except PWTimeout:
            pass
        page.locator("input[type=file]").first.set_input_files([str(f) for f in files])
        deadline = time.time() + 45
        while not btn.is_enabled() and time.time() < deadline:
            time.sleep(1)
        if btn.is_enabled():
            break
        if essai < 3:
            log(f"  (la page n'a pas pris le fichier, nouvel essai {essai + 1}/3)")
    else:
        shot = _screenshot(page, "bouton_transcrire")
        raise MistralErreur("Le bouton « Transcrire » ne s'active pas après 3 essais "
                            "(fichier refusé ou page modifiée)."
                            + (f"\n   Capture d'écran : {shot}" if shot else ""))
    is_tr_req = lambda q: "/audio/transcriptions" in q.url and q.method == "POST"
    is_tr = lambda r: is_tr_req(r.request)
    requests, responses, last_event = [], [], [time.time()]

    def on_request(r):
        if is_tr_req(r):
            requests.append(r)
            last_event[0] = time.time()

    def on_response(r):
        if is_tr(r):
            responses.append(r)
            last_event[0] = time.time()
    page.on("request", on_request)
    page.on("response", on_response)
    try:
        clicked = False
        for essai in range(3):
            close_popups(page)
            try:
                btn.click(timeout=10_000)
                clicked = True
                break
            except PWTimeout:
                continue      # une fenêtre surgissante bloque le clic : on la ferme et on réessaie
        if not clicked:
            shot = _screenshot(page, "clic_transcrire")
            raise MistralErreur("Impossible de cliquer sur « Transcrire » : une fenêtre de Mistral bloque la page."
                                + (f"\n   Capture d'écran : {shot}" if shot else ""))
        clicked_at = time.time()
        deadline = clicked_at + timeout_min * 60
        while len(responses) < len(files) and time.time() < deadline:
            page.wait_for_timeout(1_000)
            if not requests and not responses and time.time() - clicked_at > 120:
                shot = _screenshot(page, "aucune_requete")
                raise MistralErreur("Après le clic sur « Transcrire », la page de Mistral n'a rien envoyé en 2 min "
                                    "(message d'erreur affiché par Mistral ?)."
                                    + (f"\n   Capture d'écran : {shot}" if shot else ""))
            # la page a fini (toutes ses requêtes ont une réponse) et ne lance plus rien depuis 90 s
            if responses and len(responses) >= len(requests) and time.time() - last_event[0] > 90:
                break
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("response", on_response)
    if not responses:
        shot = _screenshot(page, "attente_transcription")
        raise MistralErreur(f"Mistral n'a pas renvoyé la transcription en {timeout_min} min."
                            + (f"\n   Capture d'écran : {shot}" if shot else ""))
    return _match_responses(responses, durees or [0.0] * len(files))


def _match_responses(responses: list, durees: list[float]) -> tuple[list, list]:
    """Relie chaque réponse réussie à son fichier PAR LA DURÉE de l'audio reçu par Mistral.
    La page envoie les fichiers en parallèle et dans le désordre, et le nom du fichier n'est pas lisible
    dans la requête : la durée (rendue unique par _durees_distinctes) est le seul repère fiable.
    Renvoie (données JSON par fichier, ou None ; [(code, message)] des réponses en erreur)."""
    out: list = [None] * len(durees)
    errors = []
    for r in responses:
        if not r.ok:
            errors.append((r.status, r.text()[:300]))
            continue
        data = r.json()
        if len(durees) == 1:
            out[0] = out[0] or data
            continue
        segs = data.get("segments") or []
        recu = float((data.get("usage") or {}).get("prompt_audio_seconds") or (segs[-1].get("end", 0) if segs else 0))
        libres = [i for i in range(len(durees)) if out[i] is None]
        best = min(libres, key=lambda i: abs(durees[i] - recu), default=None)
        if best is not None and abs(durees[best] - recu) <= ECART_S / 2:
            out[best] = data
        # sinon : réponse impossible à relier avec certitude, on la jette (le fichier sera renvoyé)
    return out, errors


ECART_S = 4.0     # écart minimal de durée entre deux fichiers d'un même lot


def _duree(f: Path) -> float:
    import subprocess
    try:
        return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                     str(f)], capture_output=True, text=True, timeout=60).stdout.strip())
    except (ValueError, OSError):
        return 0.0


def _durees_distinctes(files: list[Path], tmp: Path) -> tuple[list[Path], list[float]]:
    """Ajoute quelques secondes de silence à la fin de certains fichiers pour que tous les fichiers du lot
    aient des durées différentes d'au moins ECART_S (sans effet sur la transcription)."""
    import subprocess
    durees = [_duree(f) for f in files]
    out, new = list(files), list(durees)
    prev = None
    for i in sorted(range(len(files)), key=lambda i: durees[i]):
        pad = 0.0 if prev is None else max(0.0, prev + ECART_S - durees[i])
        if pad > 0:
            dst = tmp / f"{i:02d}_{files[i].stem}.mp3"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(files[i]),
                            "-af", f"apad=pad_dur={pad:.2f}", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(dst)],
                           check=True)
            out[i], new[i] = dst, _duree(dst)
        prev = new[i]
    return out, new


def _surcharge(status: int, body: str) -> bool:
    """Mistral momentanément saturé ou limitant le débit (à réessayer), par opposition à un vrai refus (quota, droits)."""
    low = body.lower()
    return status in (500, 502, 503, 504) or (status == 429 and any(
        k in low for k in ("capacity", "retry later", "overloaded", "try again", "rate limit", "rate_limited")))


def _limite_debit(status: int, body: str) -> bool:
    low = body.lower()
    return status == 429 and ("rate limit" in low or "rate_limited" in low)


def _raise_for(status: int, body: str, apres_essais: bool = False):
    """Transforme une réponse d'erreur de Mistral en message clair (avec la solution)."""
    if status == 401:
        raise SessionExpiree("Tu n'es plus connecté à Mistral.\n   → lance :  python cours.py login")
    if _limite_debit(status, body):
        raise MistralErreur("Mistral limite le nombre de transcriptions d'affilée (« rate limit ») "
                            "et la limite ne s'est pas levée après ~10 min d'attente.\n"
                            "   Les morceaux déjà transcrits sont gardés : relance dans une heure "
                            "avec la commande ci-dessous, seuls les morceaux manquants seront refaits."
                            f"\n   Détail : {body}")
    if _surcharge(status, body):
        raise MistralErreur("Les serveurs de Mistral sont saturés en ce moment "
                            f"(code {status}), même après plusieurs essais : réessaie "
                            f"un peu plus tard avec la commande ci-dessous.\n   Détail : {body}")
    if status in (402, 403, 429):
        raise MistralErreur(f"Mistral refuse la transcription (code {status}) : quota gratuit "
                            f"du mois probablement épuisé.\n   Détail : {body}")
    if not status and apres_essais:
        raise MistralErreur(f"Mistral n'a pas renvoyé la transcription de certains morceaux, même après "
                            f"plusieurs essais ({body}). Relance avec la commande ci-dessous : "
                            "les morceaux déjà transcrits sont gardés.")
    raise MistralErreur(f"Erreur Mistral (code {status}) : {body}")


def transcribe_files(files: list[Path], headless: bool = True, timeout_min: int = 25, log=print,
                     profile: Path | None = None, on_result=None, numeros: list[int] | None = None,
                     total: int | None = None) -> list[dict]:
    """Transcrit chaque fichier et renvoie la réponse JSON de Mistral ({text, segments, ...}).
    on_result(index, data) est appelé dès qu'un fichier est transcrit (pour le sauvegarder tout de suite)."""
    results: list = [None] * len(files)
    pending = list(range(len(files)))
    n_attente, last = 0, (0, "")
    with sync_playwright() as pw:
        ctx = _launch(pw, headless, profile)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            while pending:
                lot = pending[:LOT_MAX]
                num = [str(numeros[i] if numeros else i + 1) for i in lot]   # numéros affichés (sur le total)
                log(f"  Mistral (web) : segment {num[0]}/{total or len(files)}" if len(lot) == 1 else
                    f"  Mistral (web) : segments {', '.join(num)}/{total or len(files)} envoyés ensemble")
                with tempfile.TemporaryDirectory() as t:
                    up, durees = _durees_distinctes([files[i] for i in lot], Path(t)) if len(lot) > 1 \
                        else ([files[lot[0]]], None)
                    datas, errors = _upload_batch(page, up, timeout_min, log, durees)
                for status, body in errors:
                    if not _surcharge(status, body):
                        _raise_for(status, body)      # vrai refus (session, quota…) : inutile de réessayer
                retry = []
                for i, data in zip(lot, datas):
                    if data is None:          # pas de réponse réussie pour ce fichier : on le renverra
                        retry.append(i)
                        last = errors[0] if errors else (0, "pas de réponse de Mistral pour ce fichier")
                        continue
                    results[i] = data
                    if on_result:
                        on_result(i, data)
                if len(retry) < len(lot):
                    n_attente = 0             # ça avance : on repart de la plus courte attente
                pending = retry + pending[len(lot):]
                if not retry:
                    continue
                if n_attente >= len(SURCHARGE_ATTENTES):
                    _raise_for(*last, apres_essais=True)
                wait = SURCHARGE_ATTENTES[n_attente]
                n_attente += 1
                log(f"  ({len(retry)} segment(s) pas encore transcrit(s) : "
                    + ("Mistral limite le nombre de transcriptions d'affilée" if _limite_debit(*last) else
                       "serveurs Mistral saturés" if last[0] else "pas de réponse")
                    + f", nouvel essai dans {wait} s)")
                time.sleep(wait)
        finally:
            ctx.close()
    return results


_BOUCLE = re.compile(r"([^.?!\n]{1,120}?[.?!])(?:\s+\1){3,}")


def nettoyer_boucles(text: str) -> str:
    """Supprime les boucles de Mistral : sur un passage peu audible, il peut répéter la même phrase
    des centaines de fois (« Il y a un temps. Il y a un temps. … »). On n'en garde qu'une."""
    prev = None
    while prev != text:
        prev, text = text, _BOUCLE.sub(r"\1", text)
    return text


def format_transcript(data: dict) -> str:
    """Texte brut, ou texte découpé par locuteur s'il y a plusieurs voix (questions d'étudiants…)."""
    return nettoyer_boucles(_format_transcript(data))


def _format_transcript(data: dict) -> str:
    segs = data.get("segments") or []
    speakers = {s.get("speaker_id") for s in segs if s.get("speaker_id")}
    if len(speakers) < 2:
        return (data.get("text") or "").strip()
    blocks, last = [], None
    for s in segs:
        spk = s.get("speaker_id") or last
        if spk != last:
            blocks.append(f"\n[{spk.replace('speaker_', 'Locuteur ')}]")
            last = spk
        blocks.append(s.get("text", "").strip())
    return " ".join(blocks).strip().replace(" \n", "\n")
