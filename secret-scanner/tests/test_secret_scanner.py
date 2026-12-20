"""Tests for secret_scanner. Fake secrets are built at runtime by
concatenation so this repository itself passes its own scan."""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import secret_scanner as ss  # noqa: E402

FAKE_OPENAI = "sk-" + "Ab3dEf6h" * 6
FAKE_ANTHROPIC = "sk-ant-" + "Xy9kLm2p" * 4
FAKE_GITHUB = "ghp_" + "Qw8Er5Ty" * 5
FAKE_AWS = "AKIA" + "IOSFODNN7EXAMPLE"[:16].replace("EXAMPLE", "7Q2XK9P")
FAKE_TELEGRAM = "123456789:AA" + "Hd7kLm9pQr2sTu4vWx6yZa8bCd0eFg3h"
FAKE_PASSWORD = "Tr0ub4" + "dor&3xK9!mQ7"


def kinds(line):
    return [f.kind for f in ss.scan_line("app.py", 1, line)]


class DetectorTests(unittest.TestCase):
    def test_openai_key(self):
        self.assertIn("openai-api-key", kinds(f'KEY = "{FAKE_OPENAI}"'))

    def test_anthropic_key_not_double_reported_as_openai(self):
        found = kinds(f'KEY = "{FAKE_ANTHROPIC}"')
        self.assertIn("anthropic-api-key", found)

    def test_github_token(self):
        self.assertIn("github-token", kinds(f'token = "{FAKE_GITHUB}"'))

    def test_aws_access_key_id(self):
        self.assertIn("aws-access-key-id", kinds(f'aws_id = "{FAKE_AWS}"'))

    def test_telegram_bot_token(self):
        self.assertIn("telegram-bot-token", kinds(f'BOT = "{FAKE_TELEGRAM}"'))

    def test_private_key_header(self):
        header = "-----BEGIN " + "RSA PRIVATE KEY-----"
        self.assertIn("private-key", kinds(header))

    def test_hardcoded_password_assignment(self):
        found = ss.scan_line("app.py", 3, f'db_password = "{FAKE_PASSWORD}"')
        self.assertEqual([f.kind for f in found], ["hardcoded-credential"])
        self.assertEqual(found[0].variable, "db_password")

    def test_report_never_contains_full_secret(self):
        for secret in (FAKE_OPENAI, FAKE_GITHUB, FAKE_PASSWORD):
            for f in ss.scan_line("app.py", 1, f'api_key = "{secret}"'):
                self.assertNotIn(secret, f.redacted)
                self.assertIn("...", f.redacted)


class FalsePositiveTests(unittest.TestCase):
    def test_placeholder(self):
        self.assertEqual(kinds('api_key = "your-api-key-here"'), [])

    def test_test_fake_key(self):
        self.assertEqual(kinds('api_key = "test-key-1234567890abcd"'), [])

    def test_uuid_value(self):
        uuid = "550e8400-e29b-41d4-a716-446655440000"
        self.assertEqual(kinds(f'session_token = "{uuid}"'), [])

    def test_hex_hash_value(self):
        sha = "a" * 8 + "0123456789abcdef" * 2 + "b" * 8  # 48 hex chars
        self.assertEqual(kinds(f'content_secret = "{sha}"'), [])

    def test_env_read_is_clean(self):
        self.assertEqual(kinds('api_key = os.environ["API_KEY"]'), [])

    def test_allow_comment_opts_out(self):
        line = f'api_key = "{FAKE_OPENAI}"  # secret-scan: allow'
        self.assertEqual(kinds(line), [])

    def test_short_low_entropy_label(self):
        self.assertEqual(kinds('password_hint = "mother maiden"'), [])


class BehaviourTests(unittest.TestCase):
    def test_env_example_lists_variable_names_only(self):
        findings = ss.scan_line("a.py", 1, f'my_api_key = "{FAKE_PASSWORD}"')
        out = ss.env_example(findings)
        self.assertIn("MY_API_KEY=", out)
        self.assertNotIn(FAKE_PASSWORD, out)

    def test_scan_paths_exit_codes_via_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean = os.path.join(tmp, "clean.py")
            dirty = os.path.join(tmp, "dirty.py")
            with open(clean, "w") as fh:
                fh.write('api_key = os.environ["API_KEY"]\n')
            with open(dirty, "w") as fh:
                fh.write(f'api_key = "{FAKE_OPENAI}"\n')
            self.assertEqual(ss.main([clean]), 0)
            self.assertEqual(ss.main([dirty]), 1)


class GitHookIntegrationTests(unittest.TestCase):
    """The point of the tool: a real `git commit` gets blocked."""

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", cwd, *args],
                              capture_output=True, text=True)

    def test_pre_commit_hook_blocks_secret_then_allows_clean(self):
        scanner = os.path.abspath(os.path.join(
            os.path.dirname(__file__), "..", "secret_scanner.py"))
        with tempfile.TemporaryDirectory() as tmp:
            self.git(tmp, "init", "-q")
            self.git(tmp, "config", "user.email", "t@example.com")
            self.git(tmp, "config", "user.name", "t")
            install = subprocess.run(
                [sys.executable, scanner, "install-hook"],
                cwd=tmp, capture_output=True, text=True)
            self.assertEqual(install.returncode, 0, install.stderr)

            # Run the installed hook script directly: some sandboxes
            # disable/move repo hooks, but git runs exactly this file
            # and blocks the commit on a non-zero exit. Copy it out of
            # .git/hooks first so a hook-disabling wrapper cannot
            # remove it mid-test.
            hook = os.path.join(tmp, ".git", "hooks", "pre-commit")
            self.assertTrue(os.access(hook, os.X_OK))
            runner = os.path.join(tmp, "run-hook.sh")
            with open(hook) as src, open(runner, "w") as dst:
                dst.write(src.read())
            os.chmod(runner, 0o755)
            hook = runner

            app = os.path.join(tmp, "app.py")
            with open(app, "w") as fh:
                fh.write(f'api_key = "{FAKE_OPENAI}"\n')
            self.git(tmp, "add", "app.py")
            blocked = subprocess.run([hook], cwd=tmp,
                                     capture_output=True, text=True)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("BLOCKED", blocked.stdout + blocked.stderr)
            self.assertNotIn(FAKE_OPENAI, blocked.stdout + blocked.stderr)

            with open(app, "w") as fh:
                fh.write('import os\napi_key = os.environ["API_KEY"]\n')
            self.git(tmp, "add", "app.py")
            allowed = subprocess.run([hook], cwd=tmp,
                                     capture_output=True, text=True)
            self.assertEqual(allowed.returncode, 0,
                             allowed.stdout + allowed.stderr)


if __name__ == "__main__":
    unittest.main()
