import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PrivacyHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "project"
        self.repo.mkdir()
        shell_vars = {
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "TMP",
            "TEMP",
            "TMPDIR",
            "LANG",
        }
        self.env = {k: v for k, v in os.environ.items() if k.upper() in shell_vars}
        self.env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            PYTHONIOENCODING="utf-8",
            PRIVACY_TEST_INTERPRETER=Path(sys.executable).as_posix(),
        )
        self.git("init", "--quiet")
        # Use the test interpreter and its installed project dependencies on all
        # platforms. Git for Windows also executes hooks with its bundled sh.
        launcher = self.repo / ".venv/bin/python"
        launcher.parent.mkdir(parents=True)
        launcher.write_text(
            '#!/bin/sh\nexec "$PRIVACY_TEST_INTERPRETER" "$@"\n', newline="\n"
        )
        launcher.chmod(0o755)
        for name in (".githooks", "scripts"):
            shutil.copytree(
                ROOT / name,
                self.repo / name,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        shutil.copy2(ROOT / ".gitignore", self.repo / ".gitignore")
        subprocess.run(
            [sys.executable, "scripts/setup_privacy.py"],
            cwd=self.repo,
            env=self.env,
            check=True,
            capture_output=True,
        )
        self.readme = self.repo / "README.md"
        self.readme.write_text("# QuickAPI\n", encoding="utf-8")
        self.git("add", "README.md")

    def git(self, *args, check=True):
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=self.env,
            check=check,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )

    def assert_blocked(
        self, *options, message="Update project documentation", private_value=None
    ):
        result = self.git("commit", *options, "-m", message, check=False)
        self.assertNotEqual(result.returncode, 0, "Git accepted the unsafe commit")
        self.assertNotEqual(
            self.git("rev-parse", "--verify", "HEAD", check=False).returncode, 0
        )
        if private_value:
            self.assertNotIn(private_value, result.stdout + result.stderr)

    def test_clean_commit_uses_project_identity(self):
        self.git("commit", "-m", "Document project setup")
        identity = self.git(
            "log", "-1", "--format=%an <%ae>%n%cn <%ce>"
        ).stdout.splitlines()
        self.assertEqual(identity, ["QuickAPI <quickapi@example.invalid>"] * 2)

    def test_secret_only_in_index_is_blocked(self):
        sample = "AK" + "IA" + "X" * 16
        self.readme.write_text(sample, encoding="utf-8")
        self.git("add", "README.md")
        self.readme.write_text("Public documentation\n", encoding="utf-8")
        self.assert_blocked(private_value=sample)

    def test_force_added_private_file_is_blocked(self):
        private_file = self.repo / "config.yaml"
        private_file.write_text("server: {}\n", encoding="utf-8")
        self.git("check-ignore", "config.yaml")
        self.git("add", "--force", "config.yaml")
        self.assert_blocked()

    def test_symlink_at_allowed_path_is_blocked(self):
        # Write an index entry directly so this also covers Windows without
        # requiring the account to have permission to create filesystem links.
        target = self.repo / "link-target.txt"
        target.write_text("config.yaml", encoding="ascii")
        blob = self.git("hash-object", "-w", target.name).stdout.strip()
        self.git("update-index", "--cacheinfo", "120000", blob, "README.md")
        self.assert_blocked()

    def test_explicit_author_override_is_blocked(self):
        address = "private-author" + "@" + "example.org"
        self.assert_blocked(
            "--author", f"Example Person <{address}>", private_value=address
        )

    def test_sensitive_commit_message_is_blocked(self):
        sample = "gh" + "p_" + "m" * 36
        self.assert_blocked(
            message="Example credential " + sample, private_value=sample
        )

    def test_local_private_term_in_prose_is_blocked(self):
        term = "unpublished-" + "example-project"
        dictionary = self.repo / ".git/quickapi-private-terms"
        dictionary.write_text(term + "\n", encoding="utf-8")
        self.readme.write_text("Based on " + term.upper(), encoding="utf-8")
        self.git("add", "README.md")
        self.assert_blocked(private_value=term.upper())

    def test_configured_credential_copied_to_prose_is_blocked(self):
        sample = "example-" + "only-for-this-repository"
        settings = {"api": {"api_key": sample}}
        (self.repo / "config.yaml").write_text(json.dumps(settings), encoding="utf-8")
        self.readme.write_text("Connection example " + sample, encoding="utf-8")
        self.git("add", "README.md")
        self.assert_blocked(private_value=sample)

    def test_binary_at_text_path_is_blocked(self):
        self.readme.write_bytes(b"unexpected\x00binary")
        self.git("add", "README.md")
        self.assert_blocked()

    def test_replaced_screenshot_is_blocked(self):
        images = self.repo / "docs" / "images"
        images.mkdir(parents=True)
        shutil.copyfile(ROOT / "docs/images/responses.png", images / "models.png")
        self.git("add", "docs/images/models.png")
        self.assert_blocked()

    def bare_remote(self):
        remote = str(self.repo.parent / "remote.git")
        self.git("init", "--bare", "--quiet", remote)
        return remote

    def test_clean_branch_can_be_pushed(self):
        remote = self.bare_remote()
        self.git("commit", "-m", "Add public documentation")
        branch = "refs/heads/main"
        self.git("push", remote, "HEAD:" + branch)
        self.assertEqual(
            self.git("rev-parse", "HEAD").stdout,
            self.git("--git-dir", remote, "rev-parse", branch).stdout,
        )

    def test_push_rejects_earlier_commit_with_secret(self):
        remote = self.bare_remote()
        sample = "gh" + "p_" + "q" * 36
        self.readme.write_text(sample, encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "--no-verify", "-m", "Add example")
        self.readme.write_text("Clean public documentation", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "Revise example")
        branch = "refs/heads/main"
        result = self.git("push", remote, "HEAD:" + branch, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(sample, result.stdout + result.stderr)
        self.assertNotEqual(
            self.git(
                "--git-dir", remote, "show-ref", "--verify", branch, check=False
            ).returncode,
            0,
        )

    def test_push_rejects_sensitive_annotated_tag_message(self):
        remote = self.bare_remote()
        self.git("commit", "-m", "Add public documentation")
        sample = "AK" + "IA" + "Y" * 16
        self.git("tag", "-a", "release", "-m", "Draft notes " + sample)
        tag = "refs/tags/release"
        result = self.git("push", remote, tag, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(sample, result.stdout + result.stderr)
        self.assertNotEqual(
            self.git(
                "--git-dir", remote, "show-ref", "--verify", tag, check=False
            ).returncode,
            0,
        )


if __name__ == "__main__":
    unittest.main()
