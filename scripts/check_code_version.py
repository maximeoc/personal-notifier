"""Garde-fou de version : refuse de lancer un script local avec un code en retard sur la branche partagée.

Le 16/12/2026, une machine qui faisait tourner les scripts de session locaux (Lande, Mintos, Peerberry) avec une
ancienne version de shared/google_sheet.py a abîmé l'onglet « durée » du Google Sheet sans la moindre erreur
(colonnes de mois insérées au mauvais endroit, blocs réécrits à l'ancien format). Les scripts locaux qui écrivent
dans le Google Sheet (run_local_sessions.sh, run_manual_platform.*, run_portfolio_import.ps1) appellent donc ce
module avant toute écriture :

    python -m scripts.check_code_version

Il récupère la branche de référence (`git fetch`, origin/main_v2 par défaut) et refuse (code de sortie 1) si ce
dossier n'en contient pas tous les commits, c'est-à-dire s'il manque un `git pull`. Des modifications locales non
commitées ne bloquent pas (travail en cours), mais elles sont signalées.

Variables d'environnement :
  NOTIFIER_REFERENCE_REF       branche de référence, au format remote/branche (défaut : origin/main_v2)
  NOTIFIER_SKIP_VERSION_CHECK  "1" pour passer outre, en dépannage seulement (git ne peut pas joindre GitHub...)

Bibliothèque standard uniquement : doit pouvoir tourner avant toute installation de dépendance.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

DEFAULT_REFERENCE = "origin/main_v2"
REFERENCE_ENV = "NOTIFIER_REFERENCE_REF"
SKIP_ENV = "NOTIFIER_SKIP_VERSION_CHECK"
FETCH_TIMEOUT_SECONDS = 60
MAX_LISTED = 5


class GitError(RuntimeError):
    pass


def _git(repo: Path, *args: str, timeout: int = 30) -> str:
    """Sortie de `git -C repo args...` ; GitError si git échoue. Jamais d'invite interactive (identifiants, etc.) :
    une commande qui en aurait besoin échoue tout de suite au lieu de bloquer le script."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise GitError("git est introuvable sur cette machine") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"pas de réponse au bout de {timeout} s") from exc
    if result.returncode != 0:
        raise GitError((result.stderr or result.stdout).strip() or f"code de sortie {result.returncode}")
    return result.stdout.rstrip()  # pas strip() : l'espace de tête compte dans `git status --porcelain` (" M fichier")


def check(repo: Path, reference: str = DEFAULT_REFERENCE, fetch: bool = True) -> tuple[bool, list[str]]:
    """(le script peut-il tourner ?, lignes à afficher)."""
    remote, _, branch = reference.partition("/")
    if not remote or not branch:
        return False, [f"STOP : branche de référence invalide {reference!r} (attendu remote/branche, ex. {DEFAULT_REFERENCE})."]
    escape_hatch = (
        f"En dernier recours, si git ne peut vraiment pas joindre GitHub, relance avec {SKIP_ENV}=1 "
        "(sans garantie : un code périmé peut abîmer le Google Sheet)."
    )

    if fetch:
        try:
            _git(repo, "fetch", "--quiet", remote, branch, timeout=FETCH_TIMEOUT_SECONDS)
        except GitError as exc:
            return False, [
                f"STOP : impossible de vérifier que le code est à jour (git fetch {remote} {branch} a échoué : {exc}).",
                "Vérifie la connexion et les identifiants git : un « git fetch » lancé à la main dans ce dossier doit marcher.",
                escape_hatch,
            ]

    ref = f"refs/remotes/{reference}"
    try:
        head = _git(repo, "rev-parse", "--short", "HEAD")
        target = _git(repo, "rev-parse", "--short", ref)
        behind = int(_git(repo, "rev-list", "--count", f"HEAD..{ref}"))
        ahead = int(_git(repo, "rev-list", "--count", f"{ref}..HEAD"))
    except (GitError, ValueError) as exc:
        return False, [f"STOP : comparaison impossible avec {reference} ({exc}).", escape_hatch]

    if behind:
        missing = _git(repo, "log", f"-{MAX_LISTED}", "--date=short", "--format=  %h %ad %s", f"HEAD..{ref}").splitlines()
        lines = [
            f"STOP : ce dossier a {behind} commit(s) de retard sur {reference} (il est sur {head}, {reference} sur {target}).",
            "Un code périmé peut abîmer le Google Sheet (c'est arrivé le 16/12/2026 à l'onglet « durée »).",
            "Lance « git pull » dans ce dossier, puis relance le script.",
            "Commits manquants les plus récents :",
            *missing,
        ]
        if behind > MAX_LISTED:
            lines.append(f"  ... et {behind - MAX_LISTED} autre(s).")
        return False, lines

    lines = [f"Code à jour : ce dossier contient tout {reference} ({target})."]
    if ahead:
        lines.append(f"Note : {ahead} commit(s) local(aux) pas encore poussé(s) sur {reference}.")
    dirty = [line[3:] for line in _git(repo, "status", "--porcelain", "--untracked-files=no").splitlines() if line.strip()]
    if dirty:
        listed = ", ".join(dirty[:MAX_LISTED]) + (f" et {len(dirty) - MAX_LISTED} autre(s)" if len(dirty) > MAX_LISTED else "")
        lines.append(f"Attention : modifications locales non commitées ({listed}) : c'est ce code-là qui va tourner.")
    return True, lines


def main() -> int:
    reference = os.environ.get(REFERENCE_ENV, "").strip() or DEFAULT_REFERENCE
    if os.environ.get(SKIP_ENV, "").strip() == "1":
        print(f"ATTENTION : vérification de version désactivée ({SKIP_ENV}=1), le code n'est pas comparé à {reference}.")
        return 0
    ok, lines = check(Path(__file__).resolve().parent.parent, reference)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
