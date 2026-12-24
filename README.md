# Pipeline cours : de l'enregistrement à la fiche de révision

Tu enregistres ton cours sur le PC. Une minute après la fin, tu as dans le dossier du cours
une **fiche complète en Markdown**, rédigée par Claude à partir de la transcription de Mistral, et
reliée à ce que tu as déjà dans ce dossier.

```text
Choix du dossier du cours ─► Enregistrement (micro du PC) ─► Mistral transcrit (pendant le cours)
                                                                     │
        Fiche « Jour 3.md » (+ PDF en option)  ◄─ Claude rédige ◄────┘ (lit les cours précédents)
```

Ce que contient la fiche : résumé, lien avec les cours précédents, notions clés, cours structuré
(exemples, code, schémas), ce que le prof a souligné, questions de révision. La transcription brute
est gardée en `.txt` dans `transcriptions/`.

## Prérequis

| Quoi | Pourquoi | Coût |
|---|---|---|
| **Windows 10/11** avec un micro | enregistrement et automatisation d'Edge | — |
| **Python 3.11+** ([python.org](https://www.python.org/downloads/), cocher « Add to PATH ») | le script | gratuit |
| **ffmpeg** (`winget install Gyan.FFmpeg`) | enregistrement et découpage audio | gratuit |
| **Microsoft Edge** (déjà présent sur Windows) | piloter la page de transcription Mistral | gratuit |
| **Claude Code** avec un abonnement **Claude Pro ou Max** | rédaction des fiches | inclus dans l'abonnement |
| Un **compte Mistral** (console.mistral.ai) | transcription, via la page « Reconnaissance vocale » de Studio | gratuit (quota mensuel) |

Pour installer Claude Code, dans PowerShell : `irm https://claude.ai/install.ps1 | iex`,
puis tape `claude` et connecte-toi.

## Installation

1. Télécharge ou clone ce dépôt où tu veux.
2. Dans un terminal ouvert dans le dossier :

```powershell
pip install -r requirements.txt
python cours.py login
python cours.py verifier
```

   `login` ouvre Edge pour que tu te connectes **une fois** à Mistral (inutile si tu utilises
   un fichier de sessions, voir plus bas). Le premier lancement crée `config.toml`.
3. Ouvre `config.toml` et adapte au moins la liste `matieres`.

Pas besoin de `playwright install` : le script utilise l'Edge déjà installé.

## Utilisation

Deux lanceurs :

| Fichier | Pour |
|---|---|
| **`enregistrer_cours.bat`** | enregistrer un cours **en direct** avec le micro du PC |
| **`traiter_enregistrements.bat`** | traiter un cours **déjà enregistré** (téléphone, mp3, m4a, mp4…), en un ou plusieurs fichiers |

### Enregistrer en direct

**Double-clic sur `enregistrer_cours.bat`**, puis :

1. Une fenêtre demande le **dossier du cours** (là où sont tes notes de cette matière).
   Pendant ce temps, Claude, Mistral et le micro sont vérifiés en arrière-plan.
2. L'enregistrement démarre. **Entrée** pour arrêter.
   **Test du son** automatique au bout de 3 min : Mistral transcrit les 2 dernières minutes et le script dit
   si le son est ✅ OK, ⚠️ moyen ou ❌ mauvais (dans ce cas : passe sur le téléphone, avec la commande pour
   traiter son audio à la fin). Un extrait de ce qui a été compris est affiché. **t** puis **Entrée** pour le refaire
   (par ex. si le prof n'avait pas encore commencé).
   Pour voir la transcription **jusqu'à maintenant sans arrêter** : tape **a** puis **Entrée**. Le texte est **copié dans le presse-papier** (Ctrl+V pour le coller)
   et s'ouvre dans le Bloc-notes (`apercu_ouvrir = false` pour ne pas l'ouvrir) ; l'enregistrement continue.
   Pour **noter un commentaire pour la fiche** sans arrêter : tape-le puis **Entrée**
   (ex. `important pour l'exam`, `détaille bien l'exemple du routage`). Il est horodaté, et Claude
   s'en sert à l'endroit correspondant du cours. Pour arrêter : **Entrée** sur une ligne vide (ou `q`).
3. « Fiche Claude ? » : **Entrée** = oui (par défaut), **n** = non (transcription seule, sans appeler Claude),
   **p** = la fiche `.md` **et** son PDF à côté (proposé seulement si `md2pdf_script` est renseigné).
   Ou tape directement une **consigne pour toute la fiche** (ex. `insiste sur les exercices`) :
   ça vaut oui + cette consigne ; `p <consigne>` = consigne + PDF.
   Les commentaires et la consigne sont aussi recopiés en tête de la transcription `.txt`.
4. Le script finit la transcription, Claude rédige la fiche (si demandé), et le terminal affiche :

```text
────────────────────────────────────────────────────────────
✅ Jour 3.md
   📁 C:\...\Réseaux
   📝 TCP ouvre une connexion par le three-way handshake (SYN, SYN-ACK, ACK).
   ➕ complété : Jour 2.md
────────────────────────────────────────────────────────────
```

5. **Entrée** pour fermer.

### Traiter des enregistrements déjà faits

**Double-clic sur `traiter_enregistrements.bat`** : même déroulé, sans enregistrer.

1. Une fenêtre demande le ou les **fichiers du cours** (Ctrl+clic pour en prendre plusieurs ; audio ou vidéo).
   **Plusieurs fichiers = un seul et même cours** (ex. avant et après la pause) : ils sont mis bout à bout
   dans l'ordre chronologique, pour **une seule** transcription et **une seule** fiche.
2. Une fenêtre demande le **dossier du cours** ; Claude et Mistral sont vérifiés pendant ce temps.
3. « Fiche Claude ? » : comme ci-dessus (Entrée / n / p / consigne).
4. Chaque fichier est transcrit (et gardé en cache), puis Claude rédige la fiche du cours entier.
   Pour des cours différents, lance le `.bat` une fois par cours.

**Les fichiers choisis ne sont jamais supprimés ni déplacés.** Si une transcription a déjà été faite pour
ce fichier (dossier `work/`), elle est réutilisée sans rappeler Mistral.

### Autres commandes

| Commande | Rôle |
|---|---|
| `python cours.py traiter audio.m4a -d "C:\chemin\du\cours"` | traiter un audio existant (téléphone, etc.) |
| … `--sans-fiche` / `--pdf` | transcription seule, ou fiche + PDF |
| … `-c "insiste sur les exercices"` | consigne pour la fiche |
| `python cours.py apercu` | transcription de l'enregistrement en cours, sans l'arrêter (copiée dans le presse-papier + `apercus/`) |
| `python cours.py testson` | test du son de l'enregistrement en cours (2 dernières minutes) |
| `python cours.py verifier` | vérifier que Claude, Mistral et le micro sont prêts |
| `python cours.py login` | se reconnecter à Mistral |
| `python cours.py watch` | traiter automatiquement tout audio déposé dans `inbox/` (l'audio est supprimé après succès) |

## Ce qui se passe en détail

**Pendant l'enregistrement**
- L'audio est découpé en morceaux de 30 min ; chaque morceau terminé est **transcrit tout de suite**
  par Mistral en arrière-plan. À la fin, il ne reste que le dernier morceau : la fiche arrive vite.
  Claude n'est appelé qu'une fois, à la fin.
- Pour un audio existant (téléphone), les morceaux sont **envoyés ensemble** à Mistral (jusqu'à 10 d'un coup) :
  2 h 40 de cours sont transcrites en 1 à 2 min. Chaque morceau est gardé dès qu'il est transcrit.
- **Micro coupé** : vérifié avant de commencer, puis alerte (avec bip) après 15 s de silence total.

**La fiche**
- Claude lit le dossier du cours (fiches précédentes, notes, PDF) pour faire le lien avec ce qui a déjà
  été vu, garder le même vocabulaire, et peut **compléter** un cours existant.
- Le **nom du fichier** suit la convention du dossier : `Jour 1`, `Jour 2` → `Jour 3` ; `CM3 - …` → `CM4 - …`.
  Sinon : `AAAA-MM-JJ - Titre`.
- Format compatible **md2pdf** (Pandoc + XeLaTeX) : voir [`prompts/standard_md2pdf.md`](prompts/standard_md2pdf.md).
  Les champs `author`, `school`, `professor`… sont repris des fiches déjà présentes dans le dossier.

**Rien n'est jamais supprimé ni modifié dans ton dossier de cours**, et c'est garanti par le code :
- Claude n'a que des outils de lecture (pas d'écriture, pas de commandes) ;
- la fiche et la transcription sont de **nouveaux** fichiers (jamais d'écrasement : `(2)` si le nom existe) ;
- un complément est **ajouté à la fin** d'un `.md`/`.txt` (copie de sauvegarde dans `sauvegardes/` avant) ;
  pour un Word/PDF, il va dans un nouveau fichier `… - complément <date>.md`.

**Sans fiche** (réponse « n ») : seule la transcription est enregistrée, dans `transcriptions/AAAA-MM-JJ HHhMM - transcription.txt`.

**Après le traitement** : l'audio est supprimé pour ne pas prendre de place (`garder_audio = true` pour le garder).
En cas d'erreur, l'audio est conservé et la commande pour relancer est affichée.

## Configuration (`config.toml`)

| Réglage | Rôle |
|---|---|
| `matieres` | tes matières (utilisées quand aucun dossier n'est choisi) |
| `transcription` | `"web"` (page Mistral, gratuit) ou `"api"` (clé payante, ~0,21 $/h de cours) |
| `mistral_sessions` | fichier de sessions de plusieurs comptes Mistral gratuits (ou variable `MISTRAL_SESSIONS`) : bascule automatique d'un compte à l'autre, voir plus bas |
| `navigateur_visible` | `true` pour voir Edge travailler (débogage) |
| `garder_audio` | garder les enregistrements après traitement |
| `test_son_min` | quand faire le test du son automatique (3 min par défaut, 0 = jamais) |
| `duree_segment_min` | taille des morceaux transcrits pendant le cours (30 par défaut) |
| `md2pdf_script`, `md2pdf_mode`, `md2pdf_theme` | conversion PDF optionnelle avec un convertisseur md2pdf |
| `claude_model` | modèle Claude (vide = celui de ton abonnement) |
| `dossiers_entree`, `emploi_du_temps` | mode surveillance (`inbox/`, dossier Google Drive…) |

Le format des fiches se change dans [`prompts/notes.md`](prompts/notes.md),
et ce que Claude fait du dossier de cours dans [`prompts/contexte_dossier.md`](prompts/contexte_dossier.md).

## Enregistrer avec le téléphone

Avec **Google Drive pour ordinateur**, ajoute le dossier Drive synchronisé à `dossiers_entree`
(ex. `["inbox", "G:/Mon Drive/Cours-Inbox"]`), envoie l'audio du téléphone dans ce dossier,
et laisse tourner `python cours.py watch`. Ou plus simple : `traiter_enregistrements.bat` et choisis le fichier.

## Plusieurs comptes Mistral (fichier de sessions)

Avec `mistral_sessions` renseigné, chaque morceau est transcrit par le premier compte disponible
(module [`mistral_sessions.py`](mistral_sessions.py), Edge sans fenêtre ni son). Un compte qui refuse
(quota du mois, trop de demandes) est mis de côté 6 h dans `.mistral_pauses.json` ; si tous refusent,
la pipeline se rabat sur le profil Edge de `python cours.py login`.

```text
python mistral_sessions.py verifier              état de chaque compte (ok / en pause / déconnecté)
python mistral_sessions.py transcrire fichier.wav
```

Session expirée (« la session de … a expiré ») : refais le fichier depuis le projet d'origine
(`mistral.py login N` puis `mistral.py exporter`). Il est relu à chaque lancement.

## En cas d'erreur

Les problèmes sont détectés **avant** d'enregistrer (pendant le choix du dossier) :

```text
Vérifications :
  ✅ Claude : connecté et opérationnel
  ❌ Mistral : Tu n'es plus connecté à Mistral.
   → lance :  python cours.py login
  ✅ Micro : OK, il capte du son (-23 dB)
```

| Message | Que faire |
|---|---|
| Claude n'est plus connecté | `claude` puis `/login` dans un terminal |
| Limite d'utilisation Claude atteinte | attendre, puis relancer la commande affichée |
| Tu n'es plus connecté à Mistral | `python cours.py login` |
| Les serveurs de Mistral sont saturés / Mistral limite le nombre de transcriptions | le script a déjà réessayé (30 s → 5 min, ~10 min au total) : relancer plus tard la commande affichée, seuls les morceaux manquants sont refaits |
| Les protections cybersécurité de Claude ont bloqué la demande | fréquent pour un cours sur les malwares : la transcription est gardée ; voir le lien affiché pour un usage cyber légitime |
| Mistral refuse… quota gratuit épuisé | attendre le mois suivant, ou `transcription = "api"` |
| La page de Mistral ne ressemble plus à ce qui est prévu | Mistral a modifié son site : capture d'écran dans `erreurs/` ; le sélecteur est à adapter dans `mistral_web.py` |
| Le micro ne capte aucun son | touche muet du PC, ou micro désactivé dans les paramètres son de Windows |
| Erreur inattendue | détail complet dans `erreurs/derniere_erreur.txt` |

## Confidentialité et limites

- **`mistral_sessions.json`** donne un accès complet aux comptes Mistral : garde-le hors du dépôt
  (il est aussi dans `.gitignore`), ne l'envoie à personne.
- **`.navigateur/`** contient ta session Mistral connectée : ne le partage jamais (il est dans `.gitignore`).
  `config.toml` (ta config, éventuelle clé API) et tes enregistrements/transcriptions ne sont pas versionnés non plus.
- La transcription « web » automatise l'interface de Mistral Studio : ce n'est sans doute pas prévu
  par leurs conditions d'utilisation. Usage personnel et modéré ; le mode `"api"` est l'alternative officielle.
- Si Mistral modifie sa page, la transcription web peut casser (le message d'erreur le signale).
- Le micro d'un PC portable capte le prof faiblement : pour une meilleure transcription, rapproche le PC
  (ou enregistre au téléphone posé près du prof). Un filtre audio a été testé et n'aide pas.
- Windows uniquement (enregistrement DirectShow, Edge, fichiers `.bat`).

## Structure du projet

```text
cours.py              pipeline : enregistrement, vérifications, transcription, Claude, écriture des fiches
mistral_web.py        pilotage de la page « Reconnaissance vocale » de Mistral Studio (profil Edge)
mistral_sessions.py   transcription avec plusieurs comptes Mistral (fichier de sessions, bascule)
config.example.toml   modèle de configuration (copié en config.toml au premier lancement)
prompts/              consignes données à Claude (fiche, dossier de contexte, standard md2pdf)
enregistrer_cours.bat         enregistrer un cours en direct
traiter_enregistrements.bat   traiter des enregistrements déjà faits

Créés à l'usage (non versionnés) : enregistrements/ (audios du PC), work/ (transcriptions en cache),
erreurs/ (captures et détails d'erreur), sauvegardes/ (copie d'un fichier avant qu'un cours le complète),
apercus/ (aperçus pendant un cours).
```
