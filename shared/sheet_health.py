"""Contrôle de santé de l'onglet « durée » du Google Sheet (lecture seule, aucun appel réseau ici).

Le 16/12/2026, une ancienne version de shared/google_sheet.py a abîmé cet onglet sans la moindre erreur : colonnes de
mois insérées en E, horizon repoussé en I, blocs Mintos/Peerberry/Lande réécrits à l'ancien format. Le tableau de
bord affichait alors 0 % de retard. check_duration_grid() vérifie que l'onglet a bien le format qu'écrit le code
actuel, en réutilisant les constantes et les lecteurs de shared/google_sheet.py (une seule définition du format) :

    A = société / statut / projet, B = durée, C = « Durée avant buyback », D = rendement, E = montant (horizon sur les
    lignes de secteur), puis un mois par colonne à partir de F (mois courant à gauche), rien après le dernier mois.

scripts/check_sheet_health.py lit la feuille, affiche le rapport et envoie l'alerte (voir alert_decision()).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from shared import duration_status_history as status_history
from shared import google_sheet as gsh

LABEL_COL = gsh._DURATION_LABEL_COL
BUYBACK_COL = gsh._DURATION_BUYBACK_TERM_COL
RATE_COL = gsh._DURATION_RATE_COL
AMOUNT_COL = gsh._DURATION_AMOUNT_COL
FIRST_MONTH_COL = gsh._DURATION_FIRST_MONTH_COL

SECTION_NAMES = frozenset(gsh._DURATION_SECTION_LABELS)
STATUS_NAMES = frozenset(label.casefold() for label in gsh._DURATION_STATUS_LABELS)
PLATFORM_NAMES = frozenset(label.casefold() for label in gsh.GEO_SECTION_BOUNDARY_LABELS) - SECTION_NAMES - {"bourse"}

ALERT_REPEAT = timedelta(hours=24)
MAX_EXAMPLES = 3


@dataclass(frozen=True)
class Problem:
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.where} : {self.message}"


def _letter(col: int) -> str:
    """Lettre d'une colonne 0-based (4 -> "E")."""
    return gsh._col_letter(col + 1)


def _cell(col: int, row: int) -> str:
    return f"{_letter(col)}{row}"


def _rows_label(rows: list) -> str:
    return f"ligne {rows[0]}" if len(rows) == 1 else f"lignes {rows[0]}-{rows[-1]}"


def _number(value):
    """Nombre d'une cellule : valeur brute (int/float), ou texte au format français ("219,43 €" -> 219.43,
    "12,00%" -> 0.12, comme la valeur brute d'une cellule en pourcentage) ; None si vide ou illisible."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text.endswith("%"):
        number = gsh._parse_french_amount(text[:-1])
        return None if number is None else number / 100
    return gsh._parse_french_amount(text)


def _is_rate(text: str, value) -> bool:
    """La cellule ressemble à un taux : texte affiché en %, ou valeur brute entre 0 et 1."""
    if text.endswith("%"):
        return True
    number = _number(value)
    return number is not None and not isinstance(value, str) and 0 <= number <= 1


def _delay_problems(row: list, row_idx: int, platform: str, company: str | None = None) -> list:
    """Délai de buyback en colonne C d'une ligne de plateforme ou de société : lisible, et pas pour une plateforme dont
    l'API indique elle-même le buyback (il y est ignoré)."""
    delay = row[BUYBACK_COL]
    if not delay:
        return []
    who = f"« {company} » ({platform})" if company else platform
    if platform.strip().casefold() in gsh.API_BUYBACK_PLATFORMS:
        return [Problem(_cell(BUYBACK_COL, row_idx),
                        f"délai de buyback « {delay} » ignoré pour {who} : cette plateforme indique son buyback par son API.")]
    if status_history.parse_buyback_days(delay) is None:
        return [Problem(_cell(BUYBACK_COL, row_idx),
                        f"délai de buyback illisible « {delay} » pour {who} (attendu « 60 jours », « 2 mois »…) : il est ignoré.")]
    return []


def _old_format_problems(text: list) -> list:
    """L'onglet est-il encore (ou de nouveau) à un ancien format, que le code actuel migre à sa prochaine écriture ?"""
    old_formats = (
        (gsh._duration_layout_is_legacy, "la colonne B des durées manque (très ancien format)"),
        (gsh._duration_layout_lacks_rate_column, "la colonne des rendements manque (ancien format)"),
        (gsh._duration_layout_lacks_buyback_term_column,
         "« Rendement » est encore en colonne C : la colonne C « Durée avant buyback » manque (ancien format)"),
    )
    return [
        Problem("lignes de secteur", f"{message}. Le code actuel migrera l'onglet à sa prochaine écriture ; "
                                     "si ça revient, une machine écrit avec du code périmé.")
        for detect, message in old_formats if detect(text)
    ]


def _header_problems(text: list, sections: list, months: list, end_col: int) -> list:
    """Lignes de secteur : B vide, en-têtes en C et D, horizon lisible en E, puis les mêmes mois à partir de F."""
    month_names = [status_history.month_label(*month) for month in months]
    problems = []
    duplicates = sorted({name for name in month_names if month_names.count(name) > 1})
    if duplicates:
        first = sections[0][0]
        problems.append(Problem(f"{_cell(FIRST_MONTH_COL, first)}:{_cell(end_col - 1, first)}",
                                f"mois en double dans l'en-tête ({', '.join(duplicates)})."))
    expected_headers = ((BUYBACK_COL, gsh._DURATION_BUYBACK_TERM_HEADER, ""),
                        (RATE_COL, gsh._DURATION_RATE_HEADER, f" (l'horizon va en {_letter(AMOUNT_COL)})"))
    for row_idx, horizon_text, horizon_months in sections:
        row = text[row_idx - 1]
        if row[LABEL_COL]:
            problems.append(Problem(_cell(LABEL_COL, row_idx),
                                    f"« {row[LABEL_COL]} » inattendu sur la ligne du secteur (cellule vide attendue)."))
        for col, header, hint in expected_headers:
            if row[col] and row[col].casefold() != header.casefold():
                problems.append(Problem(_cell(col, row_idx),
                                        f"« {row[col]} » inattendu : seul l'en-tête « {header} » est attendu ici{hint}."))
        if horizon_text and not horizon_months:
            if status_history.parse_month_label(horizon_text):
                message = (f"le mois « {horizon_text} » est à la place de l'horizon : des colonnes de mois ont été "
                           "insérées au mauvais endroit, sans doute par une ancienne version du code.")
            else:
                message = f"horizon illisible « {horizon_text} » (attendu « 1 an », « 5 ans »…) : le code prend alors 12 mois."
            problems.append(Problem(_cell(AMOUNT_COL, row_idx), message))
        row_months = [status_history.parse_month_label(row[col]) for col in range(FIRST_MONTH_COL, end_col)]
        if months and row_months != months:
            found = ", ".join(row[col] or "(vide)" for col in range(FIRST_MONTH_COL, end_col))
            problems.append(Problem(f"{_cell(FIRST_MONTH_COL, row_idx)}:{_cell(end_col - 1, row_idx)}",
                                    f"mois différents des autres secteurs ({found} au lieu de {', '.join(month_names)})."))
    return problems


@dataclass
class _Block:
    """Lignes à signaler d'un bloc de plateforme, regroupées pour un seul message par sorte d'anomalie."""
    name: str
    legacy: list = field(default_factory=list)       # lignes à l'ancien format (durées et statuts)
    legacy_durations: int = 0
    missing: list = field(default_factory=list)      # lignes de durée sans montant
    months: list = field(default_factory=list)       # valeurs dans les colonnes de mois hors lignes de statut

    def problems(self) -> list:
        out = []
        if self.legacy:
            out.append(Problem(f"{_rows_label(self.legacy)} (bloc {self.name})",
                               "bloc à l'ancien format (taux en C, montant en D, pourcentages en E), écrit par une "
                               f"ancienne version du code : {self.legacy_durations} ligne(s) de durée non lue(s) par le "
                               "tableau de bord."))
        if self.missing:
            out.append(Problem(f"{_rows_label(self.missing)} (bloc {self.name})",
                               f"{len(self.missing)} ligne(s) de durée sans montant en {_letter(AMOUNT_COL)}."))
        if self.months:
            out.append(Problem(f"{_rows_label(self.months)} (bloc {self.name})",
                               f"valeurs dans les colonnes de mois sur {len(self.months)} ligne(s) qui ne sont pas des "
                               "lignes de statut : données périmées ou décalées."))
        return out


def _status_row_problems(block: _Block, row: list, values_row: list, row_idx: int) -> list:
    """Ligne « défauts » / « buyback » / « retards » / « normaux » : des pourcentages, seulement dans les colonnes de mois."""
    if row[AMOUNT_COL] and not any(row[LABEL_COL:AMOUNT_COL]) and _is_rate(row[AMOUNT_COL], values_row[AMOUNT_COL]):
        block.legacy.append(row_idx)  # pourcentage du mois courant en E : ancien format
        return []
    return [Problem(_cell(col, row_idx), f"« {row[col]} » inattendu sur la ligne « {row[0]} » (bloc {block.name}) : "
                                         "pourcentages attendus seulement dans les colonnes de mois.")
            for col in (LABEL_COL, BUYBACK_COL, RATE_COL, AMOUNT_COL) if row[col]]


def _duration_row_problems(block: _Block, row: list, values_row: list, row_idx: int, end_col: int) -> list:
    """Ligne de durée : durée avant buyback en C, rendement en D, montant en E, rien dans les colonnes de mois."""
    if not row[AMOUNT_COL] and _number(values_row[RATE_COL]) is not None and _is_rate(row[BUYBACK_COL], values_row[BUYBACK_COL]):
        block.legacy.append(row_idx)  # taux en C, montant en D : ancien format
        block.legacy_durations += 1
        return []
    amount = _number(values_row[AMOUNT_COL])
    if amount is None or amount <= 0:
        block.missing.append(row_idx)
    if any(row[FIRST_MONTH_COL:end_col]):
        block.months.append(row_idx)
    problems = []
    if row[RATE_COL] and not _is_rate(row[RATE_COL], values_row[RATE_COL]):
        problems.append(Problem(_cell(RATE_COL, row_idx),
                                f"rendement illisible « {row[RATE_COL]} » (bloc {block.name}) : pourcentage attendu."))
    if row[BUYBACK_COL] and gsh._parse_duration_label(row[BUYBACK_COL].lstrip("-")) is None:
        problems.append(Problem(_cell(BUYBACK_COL, row_idx),
                                f"durée avant buyback illisible « {row[BUYBACK_COL]} » (bloc {block.name})."))
    return problems


def _block_problems(text: list, raw: list, section_rows: set, end_col: int) -> list:
    """Lignes des blocs de plateforme, chacune selon sa sorte : plateforme, statut, durée ou société de prêt."""
    problems, blocks, block = [], [], None
    for row_idx, row in enumerate(text, 1):
        if row_idx in section_rows:
            block = None
            continue
        key = row[0].casefold()
        if key in PLATFORM_NAMES:
            block = _Block(row[0])
            blocks.append(block)
            problems.extend(_delay_problems(row, row_idx, row[0]))
        elif not any(row[:end_col]):
            continue
        elif block is None:
            problems.append(Problem(f"ligne {row_idx}", f"« {row[0] or row[LABEL_COL]} » est hors de tout bloc de plateforme "
                                                        "connu (plateforme absente de GEO_SECTION_BOUNDARY_LABELS ?)."))
        elif row[LABEL_COL] and gsh._parse_duration_label(row[LABEL_COL]) is not None:
            problems.extend(_duration_row_problems(block, row, raw[row_idx - 1], row_idx, end_col))
        elif key in STATUS_NAMES:
            problems.extend(_status_row_problems(block, row, raw[row_idx - 1], row_idx))
        else:  # société de prêt : délai de buyback en C, rien dans les colonnes de mois
            problems.extend(_delay_problems(row, row_idx, block.name, company=row[0]))
            if any(row[FIRST_MONTH_COL:end_col]):
                block.months.append(row_idx)
    for block in blocks:
        problems.extend(block.problems())
    return problems


def _stray_problems(text: list, end_col: int, months: list) -> list:
    """Rien ne doit dépasser le dernier mois (des colonnes repoussées y laissent des copies périmées)."""
    stray = [(row_idx, col) for row_idx, row in enumerate(text, 1) for col in range(end_col, len(row)) if row[col]]
    if not stray:
        return []
    cols = sorted({col for _, col in stray})
    span = f"colonne {_letter(cols[0])}" if len(cols) == 1 else f"colonnes {_letter(cols[0])} à {_letter(cols[-1])}"
    after = f" ({status_history.month_label(*months[-1])})" if months else ""
    examples = ", ".join(f"{_cell(col, row_idx)} « {text[row_idx - 1][col]} »" for row_idx, col in stray[:MAX_EXAMPLES])
    return [Problem(span, f"{len(stray)} cellule(s) remplie(s) après le dernier mois{after} : données en double ou "
                          f"périmées (ex. {examples}).")]


def check_duration_grid(grid: list, values: list | None = None) -> list:
    """Anomalies (liste de Problem) de l'onglet « durée ».

    `grid` : valeurs affichées, telles que les lit shared/google_sheet.py ; `values` : les mêmes cellules en valeurs
    brutes (nombres), facultatif - à défaut, les nombres sont lus dans le texte affiché."""
    height = max(len(grid), len(values or []))
    width = max([len(row) for row in grid] + [len(row) for row in values or []] + [FIRST_MONTH_COL])

    def pad(rows: list) -> list:
        out = [list(row) + [""] * (width - len(row)) for row in rows]
        return out + [[""] * width for _ in range(height - len(out))]

    text = [[str(cell).strip() for cell in row] for row in pad(grid)]
    raw = pad(values) if values is not None else text

    sections = gsh._duration_sections(text)
    if not sections:
        return [Problem("colonne A", "aucune ligne de secteur (« Crowdlending », « Crowdlending savings »…) : "
                                     "le format de l'onglet n'est pas reconnu.")]
    old_format = _old_format_problems(text)
    if old_format:
        return old_format  # les contrôles suivants supposent le format actuel
    months = gsh._duration_month_columns(text, sections)
    end_col = FIRST_MONTH_COL + len(months)  # 1re colonne après le dernier mois
    return (_header_problems(text, sections, months, end_col)
            + _block_problems(text, raw, {row_idx for row_idx, _, _ in sections}, end_col)
            + _stray_problems(text, end_col, months))


def problems_signature(problems: list) -> str:
    return hashlib.sha256("\n".join(sorted(map(str, problems))).encode("utf-8")).hexdigest()


def alert_decision(state: dict, problems: list, now: datetime) -> tuple:
    """(faut-il envoyer l'alerte ?, état à enregistrer si elle part).

    Anomalies nouvelles ou différentes : tout de suite. Mêmes anomalies : de nouveau 24 h après le dernier envoi.
    Plus d'anomalie : pas d'alerte, et l'état repart de zéro (une rechute réalerte tout de suite)."""
    if not problems:
        return False, {"signature": None, "last_sent": None}
    signature = problems_signature(problems)
    last_sent = state.get("last_sent")
    if state.get("signature") == signature and last_sent:
        try:
            if now - datetime.fromisoformat(last_sent) < ALERT_REPEAT:
                return False, state
        except (TypeError, ValueError):
            pass  # date illisible : on renvoie
    return True, {"signature": signature, "last_sent": now.isoformat()}


def format_alert(problems: list, context: str) -> tuple:
    """(objet, corps) de l'e-mail d'alerte."""
    subject = f"[Google Sheet] Onglet « durée » : {len(problems)} anomalie(s)"
    body = [
        f"Le contrôle de l'onglet « durée » a trouvé {len(problems)} anomalie(s) :",
        "",
        *(f"- {problem}" for problem in problems),
        "",
        "Que faire :",
        "- En-tête ou blocs décalés : vérifie que chaque machine qui lance des scripts locaux est à jour (git pull), "
        "puis corrige l'onglet ou relance les plateformes concernées.",
        "- Délai ou horizon illisible : corrige la cellule indiquée.",
        "Tant que l'onglet n'est pas corrigé, la page Durées du tableau de bord peut afficher des chiffres faux.",
        "",
        f"Contrôle lancé depuis : {context}",
        "Pour les mêmes anomalies, ce mail n'est renvoyé qu'au plus une fois par 24 h.",
    ]
    return subject, "\n".join(body)
