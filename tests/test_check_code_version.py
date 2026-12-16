"""Tests du garde-fou de version (scripts/check_code_version.py) sur de vrais dépôts git temporaires."""

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import check_code_version as guard

# Indépendant de la configuration git de la machine (signature, branche par défaut, fins de ligne...).
GIT_CONFIG = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
              "-c", "init.defaultBranch=main_v2", "-c", "core.autocrlf=false"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *GIT_CONFIG, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, name: str, content: str) -> None:
    (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", f"change {name}")


@unittest.skipUnless(shutil.which("git"), "git est requis")
class CheckCodeVersionTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # fichiers git en lecture seule sous Windows
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.origin = root / "origin.git"
        git(root, "init", "-q", "--bare", "-b", "main_v2", str(self.origin))
        seed = root / "seed"
        git(root, "init", "-q", "-b", "main_v2", str(seed))
        commit(seed, "code.py", "v1\n")
        git(seed, "push", "-q", str(self.origin), "main_v2")
        self.work = root / "work"    # la machine qui lance les scripts
        self.other = root / "other"  # une autre machine, qui pousse du nouveau code
        for clone in (self.work, self.other):
            git(root, "clone", "-q", str(self.origin), str(clone))

    def check(self, reference="origin/main_v2"):
        return guard.check(self.work, reference)

    def test_up_to_date(self):
        ok, lines = self.check()
        self.assertTrue(ok, lines)
        self.assertIn("Code à jour", lines[0])

    def test_behind_blocks_until_pulled(self):
        commit(self.other, "code.py", "v2\n")
        git(self.other, "push", "-q", "origin", "main_v2")
        ok, lines = self.check()  # récupère tout seul le nouveau commit (git fetch)
        self.assertFalse(ok)
        self.assertIn("1 commit(s) de retard", lines[0])
        self.assertTrue(any("git pull" in line for line in lines))
        self.assertTrue(any("change code.py" in line for line in lines))
        git(self.work, "pull", "-q", "origin", "main_v2")
        self.assertTrue(self.check()[0])

    def test_local_changes_are_reported_but_do_not_block(self):
        (self.work / "code.py").write_text("en cours\n", encoding="utf-8")
        ok, lines = self.check()
        self.assertTrue(ok, lines)
        self.assertTrue(any("non commitées (code.py)" in line for line in lines), lines)

    def test_unpushed_local_commits_are_noted(self):
        commit(self.work, "local.py", "x\n")
        ok, lines = self.check()
        self.assertTrue(ok, lines)
        self.assertTrue(any("1 commit(s) local(aux)" in line for line in lines), lines)

    def test_unreachable_remote_blocks(self):
        git(self.work, "remote", "set-url", "origin", str(self.origin.parent / "absent.git"))
        ok, lines = self.check()
        self.assertFalse(ok)
        self.assertIn("impossible de vérifier", lines[0])
        self.assertTrue(any(guard.SKIP_ENV in line for line in lines))

    def test_invalid_reference(self):
        ok, lines = self.check("main_v2")
        self.assertFalse(ok)
        self.assertIn("invalide", lines[0])

    def test_skip_variable(self):
        with mock.patch.dict(os.environ, {guard.SKIP_ENV: "1"}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(guard.main(), 0)
        self.assertIn("désactivée", out.getvalue())


if __name__ == "__main__":
    unittest.main()
