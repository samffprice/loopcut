"""claude_code.py against a scripted `claude` (fake_claude_code.py): finding it, its environment, its sign-in, an install.
Never the Claude Code of the computer the tests run on, and no network.

    python3 -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "addons_core"))

from loopcut import claude_code  # noqa: E402

FAKE = Path(__file__).with_name("fake_claude_code.py")
WINDOWS = os.name == "nt"


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.env({"LOOPCUT_CLAUDE_BIN": str(FAKE), "CLAUDE_FAKE_STATE": str(self.state)})
        home = mock.patch.object(claude_code, "_home", lambda: self.root)
        home.start()
        self.addCleanup(home.stop)
        claude_code._versions.clear()

    def env(self, values: dict):
        patch = mock.patch.dict(os.environ, values)
        patch.start()
        self.addCleanup(patch.stop)

    def records(self) -> list:
        file = self.state / "record.jsonl"
        return [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()] if file.exists() else []

    def sign_in_account(self, **account):
        (self.state / "account.json").write_text(json.dumps({"loggedIn": True, **account}), encoding="utf-8")


class FindingTest(Base):
    def program(self, folder: Path, name: str = "") -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / (name or ("claude.exe" if WINDOWS else "claude"))
        file.write_text("", encoding="utf-8")
        file.chmod(0o755)
        return file

    def test_the_path_first_then_where_installers_put_it(self):
        on_path, native = self.program(self.root / "bin"), self.program(self.root / ".local" / "bin")
        self.assertEqual(claude_code.candidates({"PATH": str(self.root / "bin")})[:2], [(str(on_path),), (str(native),)])
        self.assertEqual(claude_code.candidates({"PATH": ""})[:1], [(str(native),)],
                         "a Blender started from the Dock or the Start menu has no such folder on its PATH")

    def test_never_the_current_folder(self):
        self.program(self.root / "project")
        here = os.getcwd()
        os.chdir(self.root / "project")
        self.addCleanup(os.chdir, here)
        for path in ("", ".", os.pathsep, "project"):
            self.assertNotIn(str(self.root / "project"), " ".join(c[-1] for c in claude_code.candidates({"PATH": path})))

    @unittest.skipUnless(WINDOWS, "npm's launchers are batch files on Windows only")
    def test_a_batch_launcher_is_resolved_not_run(self):
        npm = self.root / "npm"
        launcher = self.program(npm, "claude.cmd")
        self.assertEqual(claude_code.candidates({"PATH": str(npm)}), [], "a launcher to nothing")
        launcher.write_text('@"%~dp0\\store\\@anthropic-ai\\claude-code\\bin\\claude.exe" %*\r\n', encoding="utf-8")
        stored = self.program(npm / "store" / "@anthropic-ai" / "claude-code" / "bin", "claude.exe")
        self.assertEqual([Path(c[0]).resolve() for c in claude_code.candidates({"PATH": str(npm)})], [stored])
        script = self.program(npm / "node_modules" / "@anthropic-ai" / "claude-code", "cli.js")
        node = self.program(npm, "node.exe")
        self.assertEqual(claude_code.candidates({"PATH": str(npm)}), [(str(node), str(script))])

    def test_installed_skips_a_copy_that_does_not_run(self):
        broken = (sys.executable, str(self.root / "broken.py"))
        Path(broken[1]).write_text("raise SystemExit(1)", encoding="utf-8")
        with mock.patch.object(claude_code, "candidates", lambda environ=None: [broken, (sys.executable, str(FAKE))]):
            found = claude_code.installed()
        self.assertEqual((found.command, found.version), ((sys.executable, str(FAKE)), "2.1.358"))

    def test_the_version_is_asked_once_until_the_file_changes(self):
        with mock.patch.object(claude_code, "_run", wraps=claude_code._run) as run:
            claude_code.installed()
            claude_code.installed()
            self.assertEqual(run.call_count, 1)

    def test_nothing_there(self):
        with mock.patch.object(claude_code, "candidates", lambda environ=None: []):
            self.assertIsNone(claude_code.installed())


class EnvironmentTest(unittest.TestCase):
    USER = {"PATH": "/usr/bin", "HOME": "/home/u", "LOOPCUT_API_KEY": "k", "PYTHONHOME": "/blender", "CLAUDE_CONFIG_DIR": "/cfg",
            "ANTHROPIC_API_KEY": "sk-user", "AWS_PROFILE": "work", "GITHUB_TOKEN": "gh", "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": "outer", "CLAUDE_CODE_ENTRYPOINT": "cli"}

    def test_the_users_own_sign_in_reaches_it_and_another_sessions_marks_do_not(self):
        env = claude_code.environment(self.USER)
        self.assertEqual((env["ANTHROPIC_API_KEY"], env["CLAUDE_CONFIG_DIR"]), ("sk-user", "/cfg"), "no sign-in method is taken away")
        for name in ("LOOPCUT_API_KEY", "PYTHONHOME", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT"):
            self.assertNotIn(name, env)
        self.assertEqual(env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"], "1", "what Claude runs in its shell gets no key")
        self.assertRegex(env["CLAUDE_AGENT_SDK_CLIENT_APP"], r"^loopcut/")

    def test_for_a_turn_only_claudes_variables_join_the_workspaces(self):
        env = claude_code.environment(self.USER, base={"PATH": "/ws/bin"})
        self.assertTrue(env["PATH"].startswith("/ws/bin"))
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-user")
        for name in ("GITHUB_TOKEN", "AWS_PROFILE", "HOME"):
            self.assertNotIn(name, env)
        env = claude_code.environment({**self.USER, "CLAUDE_CODE_USE_BEDROCK": "1"}, base={"PATH": "/ws/bin"})
        self.assertEqual(env["AWS_PROFILE"], "work", "a cloud's own sign-in, while Claude Code is set to use it")


class SignInTest(Base):
    def setUp(self):
        super().setUp()
        self.claude = claude_code.installed()

    def start(self, scenario: str, **options):
        self.env({"CLAUDE_FAKE_SCENARIO": scenario})
        links, outcome = [], {}
        signing = claude_code.SignIn(self.claude, on_link=links.append, **options)

        def run():
            try:
                outcome["account"] = signing.run()
            except claude_code.ClaudeCodeError as ex:
                outcome["error"] = ex
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return signing, links, outcome, thread

    def wait_for(self, predicate):
        deadline = time.monotonic() + 15
        while not predicate():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.02)

    def test_the_browser_comes_back_by_itself(self):
        self.assertFalse(claude_code.auth_status(self.claude).get("loggedIn"))
        _, links, outcome, thread = self.start("browser")
        thread.join(20)
        self.assertEqual(links, ["https://claude.ai/oauth/authorize?code=true&state=fixture"])
        self.assertEqual(claude_code.account_line(outcome["account"]), "you@example.com  ·  Claude Max")

    def test_the_pages_code_is_handed_on_once(self):
        signing, links, outcome, thread = self.start("code")
        self.wait_for(lambda: links)
        self.assertFalse(signing.send_code("two words"))
        self.assertTrue(signing.send_code("  abc123#state \n"))
        self.assertFalse(signing.send_code("abc123#state"), "once")
        thread.join(20)
        self.assertTrue(outcome["account"]["loggedIn"])
        self.assertIn({"code": "abc123#state"}, self.records())

    def test_a_refused_sign_in_does_not_quote_what_it_printed(self):
        _, _, outcome, thread = self.start("refused")
        thread.join(20)
        self.assertEqual(outcome["error"].code, "sign_in_failed")
        self.assertNotIn("fixture-secret-code", str(outcome["error"]))

    def test_cancel_ends_it(self):
        cancel = threading.Event()
        signing, links, outcome, thread = self.start("hang", cancelled=cancel.is_set)
        self.wait_for(lambda: links)
        cancel.set()
        thread.join(20)
        self.assertEqual(outcome["error"].code, "cancelled")
        self.assertIsNotNone(signing.process.poll(), "its process is gone")

    def test_sign_out(self):
        self.sign_in_account()
        self.assertTrue(claude_code.auth_status(self.claude)["loggedIn"])
        claude_code.sign_out(self.claude)
        self.assertFalse(claude_code.auth_status(self.claude)["loggedIn"])

    def test_only_a_whole_link_of_anthropics(self):
        link = claude_code.sign_in_link
        self.assertEqual(link("visit https://claude.ai/oauth/auth"), "", "output comes in pieces")
        self.assertEqual(link("\x1b[4mhttps://platform.claude.com/oauth?x=1\x1b[0m\n"), "https://platform.claude.com/oauth?x=1")
        for url in ("https://claude.ai.evil.test/x", "https://evil.test/claude.ai", "http://claude.ai/x", "https://notclaude.ai/x"):
            self.assertEqual(link(url + "\n"), "", url)

    def test_what_can_be_a_code(self):
        self.assertEqual(claude_code.clean_code(" abc123#xyz\n"), "abc123#xyz")
        for text in ("", None, "abc", "two words", "https://claude.ai/x", "line\nline", "x" * 5000):
            self.assertEqual(claude_code.clean_code(text), "", repr(text)[:30])

    def test_account_lines_say_what_pays(self):
        line = claude_code.account_line
        self.assertEqual(line({"loggedIn": False}), "Not signed in")
        self.assertEqual(line({"loggedIn": True, "subscriptionType": "team", "email": "a@b.c"}), "a@b.c  ·  Claude Team")
        self.assertEqual(line({"loggedIn": True, "subscriptionType": "max", "apiKeySource": "ANTHROPIC_API_KEY"}),
                         "Billed to your Anthropic API key", "a key wins over the plan, and it bills")
        self.assertEqual(line({"loggedIn": True, "apiProvider": "bedrock"}), "Billed through Amazon Bedrock")


class InstallTest(Base):
    def test_a_working_copy_is_left_as_it_is(self):
        with mock.patch.object(claude_code, "install_command", side_effect=AssertionError("installed again")):
            self.assertEqual(claude_code.install().version, "2.1.358")

    def installer(self, code: str):
        """The installer as a Python program; `claude` is found once it has written the file `there`."""
        there = self.root / "there"
        for name, value in (("install_command", lambda: (sys.executable, "-c", code.format(there=str(there)))),
                            ("candidates", lambda environ=None: [(sys.executable, str(FAKE))] if there.exists() else [])):
            patch = mock.patch.object(claude_code, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_installer_runs_once_and_its_copy_is_used(self):
        self.installer("open(r'{there}', 'w').close(); print('installed')")
        self.assertEqual(claude_code.install().version, "2.1.358")

    def test_a_failed_install_says_the_installers_last_line(self):
        self.installer("print('downloading'); print('no space left'); raise SystemExit(1)")
        with self.assertRaises(claude_code.ClaudeCodeError) as caught:
            claude_code.install()
        self.assertEqual(caught.exception.code, "install_failed")
        self.assertIn("no space left", str(caught.exception))

    def test_cancel(self):
        self.installer("import time; time.sleep(60)")
        with self.assertRaises(claude_code.ClaudeCodeError) as caught:
            claude_code.install(lambda: True)
        self.assertEqual(caught.exception.code, "cancelled")

    def test_only_anthropics_own_installer(self):
        command = " ".join(claude_code.install_command())
        self.assertIn("https://claude.ai/install.ps1" if WINDOWS else "https://claude.ai/install.sh", command)
        self.assertEqual(command.count("http"), 1)


if __name__ == "__main__":
    unittest.main()
