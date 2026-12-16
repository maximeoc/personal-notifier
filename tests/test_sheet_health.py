"""Tests du contrôle de l'onglet « durée » (shared/sheet_health.py, scripts/check_sheet_health.py) : aucun appel réseau."""

import contextlib
import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("GOOGLE_SHEET_ID", "test-sheet")  # lus à l'import de shared.google_sheet
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from scripts import check_sheet_health  # noqa: E402
from shared import sheet_health  # noqa: E402
from shared.sheet_health import alert_decision, check_duration_grid, format_alert  # noqa: E402

MONTHS = ["décembre 2026", "novembre 2026", "octobre 2026"]


def section(name, horizon="5 ans", rate_header=""):
    return [name, "", "Durée avant buyback", rate_header, horizon, *MONTHS]


def platform(name, delay=""):
    return [name, "", delay, "", "", "", "", ""]


def company(name, delay=""):
    return [name, "", delay, "", "", "", "", ""]


def status(name, *percents):
    return [name, "", "", "", "", *percents]


def line(duration, amount, rate="10,00%", before_buyback="", project=""):
    return [project, duration, before_buyback, rate, amount, "", "", ""]


def healthy():
    """Onglet « durée » au format actuel (valeurs affichées), sur le modèle de la vraie feuille."""
    return [
        section("Crowdlending", rate_header="Rendement"),
        platform("Afranga"),
        platform("Income Marketplace"),
        company("ITF Group JSC"),
        status("défauts", "0,0%", "0,0%", "0,0%"),
        status("retards", "35,6%", "12,1%", "5,0%"),
        line("14 jours de retard", "219,43 €", "12,00%", "4 mois 18 jours"),
        status("normaux", "64,4%", "87,9%", "95,0%"),
        line("10 mois 7 jours", "461,42 €", "12,00%", "-1 jour"),
        platform("Swaper", "60 jours"),
        company("Wandoo Peru"),
        status("défauts", "0,0%", "0,0%", "0,0%"),
        status("buyback", "0,0%", "0,0%", "0,0%"),
        status("retards", "81,4%", "18,4%", ""),
        line("1 mois 19 jours de retard", "20,74 €"),
        status("normaux", "18,6%", "81,6%", ""),
        line("11 jours", "10,00 €"),
        section("Crowdlending savings"),
        platform("Monefit"),
        status("normaux", "100,0%", "100,0%", "100,0%"),
        line("0 jour", "0,83 €", rate=""),
        line("1 mois 30 jours", "2 802,36 €", "9,00%"),
        section("Crowdlending agricole", horizon="1 an"),
        platform("Lande"),
        status("normaux", "100,0%", "", ""),
        line("11 mois 5 jours", "200,00 €", "14,00%", project="42670832"),
        section("Crowdfunding immobilier"),
        platform("Bricks"),
        status("défauts", "24,2%", "20,3%", ""),
        line("1 an 6 mois 2 jours de défaut", "70,00 €", "12,00%", project="Villa Sainte-Maxime"),
    ]


def row_of(grid, first_cell, after=0):
    """Numéro (1-based) de la première ligne dont la colonne A vaut `first_cell`, après la ligne `after`."""
    return next(i for i, row in enumerate(grid, 1) if i > after and row[0] == first_cell)


def as_values(grid):
    """Valeurs brutes, comme les renvoie l'API en UNFORMATTED_VALUE : nombres pour les montants et les pourcentages."""
    def raw(cell):
        text = cell.replace(" ", "")
        if text.endswith("%"):
            return float(text[:-1].replace(",", ".")) / 100
        if text.endswith("€"):
            return float(text[:-1].replace(",", "."))
        return cell
    return [[raw(cell) for cell in row] for row in grid]


def legacy(grid, platform_name):
    """Réécrit le bloc d'une plateforme à l'ancien format (sans colonne C) : taux en C, montant en D, % en E."""
    start = row_of(grid, platform_name)
    end = next((i for i, row in enumerate(grid, 1) if i > start and (row[0] in {"Bricks"} or row[0].startswith("Crowd"))),
               len(grid) + 1)
    for row in grid[start:end - 1]:
        row[2:] = row[3:] + [""]
    return grid


def corrupted_like_2026_12_16():
    """La corruption du 16/12/2026 : l'ancien code insère 4 colonnes de mois en E et réécrit Lande à l'ancien format,
    puis le code actuel réécrit ses blocs (les copies repoussées en I.. restent)."""
    grid, out, in_lande = healthy(), [], False
    for row in grid:
        new = row[:4] + ["", "", "", ""] + row[4:]
        if row[0].startswith("Crowd"):
            in_lande = False
            new[4:8] = ["décembre 2026", *MONTHS]
            if row[0] == "Crowdlending agricole":
                new[3] = "1 an"
        elif row[0] == "Lande":
            in_lande = True
        elif in_lande:
            new[2], new[3], new[4] = row[3], row[4], row[5]
        else:
            new[4:8] = row[4:8]
        out.append(new)
    return out


class CheckDurationGridTest(unittest.TestCase):

    def wheres(self, problems):
        return [problem.where for problem in problems]

    def test_healthy_sheet_has_no_problem(self):
        self.assertEqual(check_duration_grid(healthy()), [])

    def test_raw_values_are_used_for_numbers(self):
        grid = healthy()
        self.assertEqual(check_duration_grid(grid, as_values(grid)), [])

    def test_corruption_of_2026_12_16_is_detected(self):
        problems = check_duration_grid(corrupted_like_2026_12_16())
        text = "\n".join(map(str, problems))
        agricole = row_of(healthy(), "Crowdlending agricole")
        self.assertIn("E1", self.wheres(problems))
        self.assertIn("à la place de l'horizon", text)
        self.assertIn(f"D{agricole}", self.wheres(problems))
        self.assertIn("colonnes I à L", self.wheres(problems))
        self.assertTrue(any("bloc Lande" in where for where in self.wheres(problems)))

    def test_legacy_block_is_reported_once_with_its_duration_rows(self):
        problems = check_duration_grid(legacy(healthy(), "Lande"))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("bloc Lande", problems[0].where)
        self.assertIn("ancien format", problems[0].message)
        self.assertIn("1 ligne(s) de durée", problems[0].message)

    def test_values_after_the_last_month(self):
        grid = healthy()
        grid[row_of(grid, "", after=row_of(grid, "Swaper")) - 1] += ["169,61 €"]
        problems = check_duration_grid(grid)
        self.assertEqual(self.wheres(problems), ["colonne I"])
        self.assertIn("169,61 €", problems[0].message)

    def test_unreadable_horizon(self):
        grid = healthy()
        grid[0][4] = "bientôt"
        problems = check_duration_grid(grid)
        self.assertEqual(self.wheres(problems), ["E1"])
        self.assertIn("horizon illisible", problems[0].message)

    def test_months_must_be_the_same_on_every_section(self):
        grid = healthy()
        savings = row_of(grid, "Crowdlending savings")
        grid[savings - 1][7] = ""
        problems = check_duration_grid(grid)
        self.assertEqual(self.wheres(problems), [f"F{savings}:H{savings}"])

    def test_duplicate_month(self):
        grid = healthy()
        for row in grid:
            if row[0].startswith("Crowd"):
                row[6] = "décembre 2026"
        problems = check_duration_grid(grid)
        self.assertTrue(any("mois en double" in problem.message for problem in problems), problems)

    def test_old_layout_stops_the_other_checks(self):
        grid = healthy()
        grid[0][2:4] = ["Rendement", ""]
        problems = check_duration_grid(grid)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("colonne C « Durée avant buyback » manque", problems[0].message)

    def test_buyback_delays(self):
        grid = healthy()
        grid[row_of(grid, "Swaper") - 1][2] = "deux mois"
        grid[row_of(grid, "Income Marketplace") - 1][2] = "60 jours"
        grid[row_of(grid, "Wandoo Peru") - 1][2] = "2 mois"  # lisible : pas d'anomalie
        messages = [problem.message for problem in check_duration_grid(grid)]
        self.assertEqual(len(messages), 2, messages)
        self.assertIn("illisible « deux mois »", messages[1] if "API" in messages[0] else messages[0])
        self.assertTrue(any("par son API" in message for message in messages))

    def test_duration_row_without_amount(self):
        grid = healthy()
        grid[row_of(grid, "", after=row_of(grid, "Monefit")) - 1][4] = ""
        problems = check_duration_grid(grid)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("sans montant en E", problems[0].message)

    def test_value_in_a_month_column_of_a_duration_row(self):
        grid = healthy()
        grid[row_of(grid, "Villa Sainte-Maxime") - 1][5] = "12,0%"
        problems = check_duration_grid(grid)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("colonnes de mois", problems[0].message)

    def test_row_outside_any_platform_block(self):
        grid = healthy()
        grid.insert(1, company("Nouvelle plateforme"))
        problems = check_duration_grid(grid)
        self.assertEqual(self.wheres(problems), ["ligne 2"])

    def test_unexpected_value_on_a_status_row(self):
        grid = healthy()
        grid[row_of(grid, "retards") - 1][3] = "x"
        problems = check_duration_grid(grid)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("pourcentages attendus", problems[0].message)

    def test_unrecognised_sheet(self):
        problems = check_duration_grid([["autre chose"]])
        self.assertEqual(self.wheres(problems), ["colonne A"])


class AlertDecisionTest(unittest.TestCase):
    NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    PROBLEMS = [sheet_health.Problem("E1", "horizon illisible")]

    def test_new_problems_are_sent_at_once(self):
        send, state = alert_decision({"signature": None, "last_sent": None}, self.PROBLEMS, self.NOW)
        self.assertTrue(send)
        self.assertEqual(state["last_sent"], self.NOW.isoformat())

    def test_same_problems_only_once_a_day(self):
        _, state = alert_decision({}, self.PROBLEMS, self.NOW)
        self.assertFalse(alert_decision(state, self.PROBLEMS, self.NOW + timedelta(hours=23))[0])
        self.assertTrue(alert_decision(state, self.PROBLEMS, self.NOW + timedelta(hours=25))[0])

    def test_different_problems_are_sent_at_once(self):
        _, state = alert_decision({}, self.PROBLEMS, self.NOW)
        other = [sheet_health.Problem("E1", "autre chose")]
        self.assertTrue(alert_decision(state, other, self.NOW + timedelta(minutes=5))[0])

    def test_no_problem_resets_the_state(self):
        self.assertEqual(alert_decision({"signature": "x", "last_sent": "y"}, [], self.NOW),
                         (False, {"signature": None, "last_sent": None}))

    def test_alert_text(self):
        subject, body = format_alert(self.PROBLEMS, "GitHub Actions - https://example.invalid/run/1")
        self.assertIn("1 anomalie(s)", subject)
        self.assertIn("- E1 : horizon illisible", body)
        self.assertIn("https://example.invalid/run/1", body)


class CheckSheetHealthScriptTest(unittest.TestCase):
    """scripts/check_sheet_health.main(), lecture de la feuille et envoi d'e-mail simulés."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patches = [
            mock.patch.object(check_sheet_health, "STATE_FILE", Path(self.tmp.name) / "state.json"),
            mock.patch.dict(os.environ, {"GITHUB_RUN_ID": ""}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, grid=None, error=None, sent=True, argv=()):
        reader = mock.Mock(side_effect=error) if error else mock.Mock(return_value=(grid, grid))
        with mock.patch.object(check_sheet_health, "read_duration_tab", reader), \
                mock.patch.object(check_sheet_health, "_send_plain_email", return_value=sent) as send, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            status = check_sheet_health.main(list(argv))
        return status, send, out.getvalue()

    def test_healthy_sheet(self):
        status, send, out = self.run_main(healthy())
        self.assertEqual(status, 0)
        send.assert_not_called()
        self.assertIn("aucune anomalie", out)

    def test_problems_are_emailed_once_then_held_back(self):
        status, send, out = self.run_main(corrupted_like_2026_12_16())
        self.assertEqual(status, 1)
        send.assert_called_once()
        self.assertIn("ANOMALIES", out)
        status, send, out = self.run_main(corrupted_like_2026_12_16())
        self.assertEqual(status, 1)
        send.assert_not_called()
        self.assertIn("pas de nouvel e-mail", out)

    def test_unsent_email_is_retried_next_time(self):
        self.run_main(corrupted_like_2026_12_16(), sent=False)
        _, send, _ = self.run_main(corrupted_like_2026_12_16())
        send.assert_called_once()

    def test_no_email_option(self):
        status, send, _ = self.run_main(corrupted_like_2026_12_16(), argv=["--no-email"])
        self.assertEqual(status, 1)
        send.assert_not_called()

    def test_unreadable_sheet_is_reported_too(self):
        with self.assertLogs("sheet_health", level="ERROR"):
            status, send, out = self.run_main(error=RuntimeError("quota dépassé"))
        self.assertEqual(status, 2)
        send.assert_called_once()
        self.assertIn("contrôle impossible", out)


if __name__ == "__main__":
    unittest.main()
