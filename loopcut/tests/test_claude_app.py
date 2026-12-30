"""claude_app.py against a scripted `claude` (fake_claude_code.py), through agent.run_loop. No Blender, no network, and
never the Claude Code of the computer the tests run on.

    python3 -m unittest discover -s tests -v
"""

import base64
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "addons_core"))

fake_bpy = types.ModuleType("bpy")
fake_bpy.app = types.SimpleNamespace(driver_namespace={})
sys.modules.setdefault("bpy", fake_bpy)

from loopcut import agent, claude_app, claude_code, config, context, conversations, llm, nudges, state, tools, workspace  # noqa: E402

FAKE = Path(__file__).with_name("fake_claude_code.py")
PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
ENV = {"LOOPCUT_API_KEY": config.CLAUDE_CODE_KEY, "LOOPCUT_BASE_URL": config.CLAUDE_CODE_BASE_URL, "LOOPCUT_MODEL": "haiku",
       "LOOPCUT_REASONING_EFFORT": "", "LOOPCUT_ORCHESTRATE": "false", "LOOPCUT_ROUTER": "off", "LOOPCUT_CODEX_APP": "false",
       "LOOPCUT_AUTO_LOOK": "false", "GITHUB_TOKEN": "gh-should-not-pass", "ANTHROPIC_API_KEY": ""}


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.ws, self.state, self.project = root / "ws", root / "state", root / "project"
        for made in (self.ws, self.state, self.project):
            made.mkdir()
        (self.ws / workspace.SOURCE).write_bytes(b"BLENDER")
        (root / "test.env").write_text("", encoding="utf-8")  # So config never walks up to a developer's .env.
        (self.state / "account.json").write_text(json.dumps({"loggedIn": True, "subscriptionType": "max"}), encoding="utf-8")
        self.use(mock.patch.dict(os.environ, {**ENV, "LOOPCUT_DATA_DIR": str(root / "data"), "LOOPCUT_CLAUDE_BIN": str(FAKE),
                                              "LOOPCUT_ENV_FILE": str(root / "test.env"),
                                              "CLAUDE_FAKE_STATE": str(self.state)}))
        schemas = tools.SCHEMAS + [{"type": "function", "function": {
            "name": n, "description": f"{n} tool", "parameters": {"type": "object", "properties": {}}}}
            for n in ("search_assets", "import_asset", "character_rig")]
        self.checks = mock.Mock()  # claude_ui.py draws in Blender; the agent only asks it to look again.
        self.use(mock.patch.dict(sys.modules, {"loopcut.claude_ui": types.SimpleNamespace(request_check=self.checks)}))
        for target, name, value in (
                (agent, "_redraw", lambda: None), (agent, "_on_main", lambda fn, is_cancelled=None, name="": fn()),
                (agent, "_workspace_turn", lambda session, turn: None), (agent, "_keeps_context", lambda cfg: False),
                (agent, "_keeps_reasoning", lambda cfg: None), (agent, "_tool_schemas", lambda: schemas),
                (workspace, "ensure", lambda session: self.ws), (workspace, "_binary", lambda: sys.executable),
                (claude_code, "_home", lambda: root)):
            self.use(mock.patch.object(target, name, value))
        self.session = state.reset()
        self.session["deliverable_folder"] = str(self.project)
        self.ran: list = []
        self.image = None

    def use(self, patch):
        patch.start()
        self.addCleanup(patch.stop)

    def run_tool(self, name, arguments):
        self.ran.append((name, json.loads(arguments)))
        return types.SimpleNamespace(text="x is 1", ok=True, image_path=self.image)

    def start(self, scenario: str = "tool", text: str = "paint the cube red", auto_run: bool = True) -> agent.Turn:
        os.environ["CLAUDE_FAKE_SCENARIO"] = scenario
        os.environ["LOOPCUT_AUTO_RUN"] = "true" if auto_run else "false"
        session = self.session
        session["items"].append(state.item_user(text))
        session["messages"].append({"role": "user", "content": f"<scene_context>\nfile: unsaved\n</scene_context>\n\n{text}"})
        turn = agent.Turn()
        agent._configure(turn, session)
        session["busy"], session["turn"] = True, turn
        turn.thread = threading.Thread(target=agent._run, daemon=True,
                                       args=(session, turn, lambda *a: self.run_tool(*a), lambda s: None))
        turn.thread.start()
        return turn

    def finish(self, *args, **options) -> agent.Turn:
        turn = self.start(*args, **options)
        turn.thread.join(30)
        self.assertFalse(turn.thread.is_alive(), f"the turn did not end: {self.session['items']}")
        return turn

    def wait_for(self, predicate, what: str):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail(f"timed out waiting for {what}; items={self.session['items']}")

    def records(self) -> list:
        return [json.loads(line) for line in (self.state / "record.jsonl").read_text(encoding="utf-8").splitlines()]

    def starts(self) -> list:
        return [entry for entry in self.records() if "argv" in entry]

    def sent(self) -> list:
        """The text blocks of each message the user's side sent."""
        return [[b["text"] for b in e["got"]["message"]["content"] if b["type"] == "text"]
                for e in self.records() if e.get("got", {}).get("type") == "user"]

    def cards(self) -> list:
        return [(i["name"], i["status"]) for i in self.session["items"] if i["kind"] == "tool"]

    def said(self) -> list:
        return [i["text"] for i in self.session["items"] if i["kind"] == "assistant"]

    def errors(self) -> list:
        return [i for i in self.session["items"] if i["kind"] == "error"]


class TurnTest(Base):
    def test_a_turn_runs_in_claude_code_with_its_own_shell_and_loopcuts_live_tools(self):
        turn = self.finish()
        self.assertIs(turn.spec, agent.CLAUDE_SPEC)
        self.assertEqual(turn.outcome, "completed")
        self.assertEqual(self.said(), ["Looking at the scene.", "Painted it red."])
        self.assertEqual(self.cards(), [("shell", "done"), ("run_python", "done")])
        shell = next(i for i in self.session["items"] if i["kind"] == "tool")
        self.assertEqual((shell["summary"], shell["code"], shell["output"]),
                         ("Build the chest", "blender -b source.blend --python build.py", "BUILD OK"))
        self.assertEqual(self.ran, [("run_python", {"code": "x = 1", "summary": "set x"})])
        start = self.starts()[0]
        self.assertEqual(Path(start["cwd"]).resolve(), self.ws)
        argv = start["argv"]
        for flag, value in (("--model", "haiku"), ("--tools", "Bash,PowerShell,Write,Edit,Read,Glob,Grep"),
                            ("--allowedTools", "mcp__loopcut"), ("--permission-mode", "default")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertIn("--setting-sources=", argv, "none of the user's allow rules, hooks or servers answer for them")
        self.assertIn("--strict-mcp-config", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--effort", argv)
        env = start["env"]
        self.assertTrue(env["PATH"].startswith(str(self.ws / workspace.OWN / "bin")), "the workspace's blender first")
        self.assertFalse({"GITHUB_TOKEN", "LOOPCUT_API_KEY"} & set(env))
        self.assertIn(claude_app.PROMPT.splitlines()[0], (self.ws / workspace.OWN / "claude" / "prompt.md").read_text(encoding="utf-8"))
        self.assertEqual(next(e["tools"] for e in self.records() if "tools" in e), list(claude_app.LIVE))

    def test_the_conversation_and_the_usage_are_loopcuts_own(self):
        self.finish()
        self.assertEqual([m["role"] for m in self.session["messages"]], ["user", "assistant", "assistant", "tool", "assistant"])
        self.assertEqual(self.session["usage"], {"input": 4000, "cached": 2800, "output": 200, "context": 1000})
        self.assertIn(claude_app.SENT, conversations.load(self.session["id"])["messages"][0])

    def test_the_log_has_no_account_and_no_picture(self):
        self.image = self.state / "look.png"
        self.image.write_bytes(PIXEL + b"\0" * 900)
        self.finish("look")
        log = next((self.ws / workspace.OWN / "claude").glob("turn-*.jsonl")).read_text(encoding="utf-8")
        self.assertIn("mcp_message", log)
        self.assertNotIn("you@example.com", log)
        self.assertNotIn(base64.b64encode(PIXEL).decode()[:80], log)

    def test_a_picture_of_the_scene_reaches_claude_and_the_chat(self):
        self.image = self.state / "look.png"
        self.image.write_bytes(PIXEL)
        self.finish("look")
        answer = next(e["got"]["response"]["response"]["mcp_response"]["result"] for e in self.records()
                      if "content" in str(e.get("got", {}).get("response", {}).get("response", {}).get("mcp_response", "")))
        self.assertEqual([part["type"] for part in answer["content"]], ["text", "image"])
        self.assertEqual((answer["content"][1]["mimeType"], base64.b64decode(answer["content"][1]["data"])), ("image/png", PIXEL))
        self.assertTrue(any(m.get(context.CAPTURE) for m in self.session["messages"]))

    def test_what_a_command_exported_goes_to_the_users_folder_and_claude_is_told(self):
        self.finish("exports")
        self.assertTrue((self.project / "chest.fbx").is_file())
        told = next(e["hook"] for e in self.records() if "hook" in e)["hookSpecificOutput"]
        self.assertEqual(told["hookEventName"], "PostToolUse")
        self.assertIn("chest.fbx", told["additionalContext"])
        self.assertIn(str(self.project), told["additionalContext"])

    def test_after_a_change_to_the_scene_the_look_every_loop_takes(self):
        self.use(mock.patch.dict(os.environ, {"LOOPCUT_AUTO_LOOK": "true"}))
        def changed(name, arguments):
            return types.SimpleNamespace(text="x is 1", ok=True, image_path=None, scene_before={"a": 1}, scene_after={"a": 2})
        with mock.patch.object(self, "run_tool", side_effect=changed), \
                mock.patch.object(claude_app.scene_diff, "touched", return_value=["a"]), \
                mock.patch.object(agent, "_changes_item", return_value=None), \
                mock.patch.object(agent, "_auto_look", return_value=("\nSeen after the step.", None)) as look:
            self.finish()
        self.assertEqual(look.call_count, 1)
        result = next(m for m in self.session["messages"] if m["role"] == "tool")
        self.assertIn("Seen after the step.", result["content"])

    def test_model_and_effort_are_claude_codes_own_words(self):
        claude, cfg = claude_code.Installed(("claude",), "1"), mock.Mock(model="default", reasoning_effort="high")
        command = claude_app.command(claude, self.ws, cfg, [])
        self.assertNotIn("--model", command, "default is whatever Claude Code would use")
        self.assertEqual(command[command.index("--effort") + 1], "high")
        cfg.model = config.CLAUDE_CODE_MODEL
        command = claude_app.command(claude, self.ws, cfg, [])
        self.assertEqual(command[command.index("--model") + 1], "claude-opus-5-6")
        with mock.patch.dict(os.environ, {"LOOPCUT_BASE_URL": "claude-code://local", "LOOPCUT_MODEL": "", "LOOPCUT_REASONING_EFFORT": ""}):
            self.assertEqual((config.load().model, config.load().reasoning_effort), ("claude-opus-5-6", "high"))
            os.environ["LOOPCUT_MODEL"] = "haiku"
            self.assertEqual(config.load().reasoning_effort, "", "another model's effort is Claude Code's business")
        cfg.reasoning_effort = "none"
        self.assertNotIn("--effort", claude_app.command(claude, self.ws, cfg, []))


class PermissionTest(Base):
    def test_a_command_waits_for_the_users_answer(self):
        for answer, status in (("allow", "done"), ("reject", "rejected")):
            with self.subTest(answer=answer):
                self.session = state.reset()
                turn = self.start(auto_run=False)
                self.wait_for(lambda: ("shell", "awaiting") in self.cards(), "the card's question")
                agent.decide(answer == "allow")
                self.wait_for(lambda: ("run_python", "awaiting") in self.cards(), "the next question")
                agent.decide(True)
                turn.thread.join(30)
                self.assertEqual(self.cards(), [("shell", status), ("run_python", "done")])

    def test_its_own_scripts_need_no_answer_what_is_loopcuts_or_the_users_does(self):
        turn = self.start("files", auto_run=False)
        for _ in range(4):
            self.wait_for(lambda: any(s == "awaiting" for _, s in self.cards()) or not turn.thread.is_alive(), "a question")
            asked = [i["summary"] for i in self.session["items"] if i.get("status") == "awaiting"]
            self.seen = getattr(self, "seen", []) + asked
            agent.decide(False)
            self.wait_for(lambda: not any(i.get("status") == "awaiting" and i["summary"] in asked for i in self.session["items"]), "it")
        turn.thread.join(30)
        outside = self.state / "outside.txt"
        self.assertEqual(self.seen, ["Write .loopcut/bin/blender", "Write source.blend", f"Write {outside}",
                                     f"Read {self.state / 'record.jsonl'}"])
        self.assertEqual(self.cards()[0], ("write_file", "done"))

    def test_an_install_asks_even_with_auto_run_on(self):
        turn = self.start("install")
        self.wait_for(lambda: ("shell", "awaiting") in self.cards(), "the question")
        self.assertTrue(self.session["items"][-1]["install"])
        agent.decide(False)
        turn.thread.join(30)
        self.assertIn(("shell", "rejected"), self.cards())

    def test_an_unknown_tool_is_refused(self):
        turn = claude_app.ClaudeTurn(self.session, agent.Turn(), config.load(), self.ws, None, None, None)
        self.assertEqual(turn.permission({"tool_name": "WebFetch", "input": {}})["behavior"], "deny")
        self.assertEqual(turn.permission({"tool_name": "mcp__loopcut__run_python", "input": {}})["behavior"], "allow",
                         "it asks on its own card, when the call arrives")


class ChatTest(Base):
    def test_the_next_message_goes_on_in_the_same_session(self):
        self.finish()
        first = self.starts()[0]["session"]
        self.finish(text="now brighter")
        self.assertIn(f"--resume={first}", self.starts()[1]["argv"])
        self.assertNotIn("--fork-session", self.starts()[1]["argv"])
        self.assertEqual(len(self.sent()[1]), 1, "only the new message")
        self.assertIn("now brighter", self.sent()[1][0])

    def test_a_restored_chat_goes_on_from_where_it_was_taken_back_to(self):
        self.finish()
        at, kept = self.session["messages"][0][claude_app.SENT]["at"], len(self.session["messages"])
        self.finish(text="now brighter")
        del self.session["messages"][kept:]  # As checkpoints.restore leaves it.
        self.finish(text="now darker")
        argv = self.starts()[2]["argv"]
        self.assertEqual(argv[argv.index("--resume-session-at") + 1], at)
        self.assertIn("--fork-session", argv, "the other branch stays, for Undo restore")

    def test_a_lost_session_starts_anew_with_what_was_said(self):
        self.finish()
        self.session["messages"][0][claude_app.SENT] = {"session": "gone", "at": "x"}
        self.session[claude_app.TIP] = "gone/x"
        turn = self.finish(text="now brighter")
        self.assertEqual(turn.outcome, "completed")
        self.assertEqual(len(self.starts()), 3)
        earlier, request = self.sent()[-1]
        self.assertIn("paint the cube red", earlier)
        self.assertIn("Painted it red.", earlier)
        self.assertIn("now brighter", request)
        self.assertEqual(self.errors(), [])

    def test_what_another_model_answered_is_passed_on(self):
        self.finish()
        self.session["messages"] += [{"role": "user", "content": "<scene_context>\n</scene_context>\n\nadd a lamp"},
                                     {"role": "assistant", "content": "Added a lamp."}]
        self.finish(text="now brighter")
        earlier, request = self.sent()[-1]
        self.assertIn("Added a lamp.", earlier)
        self.assertNotIn("Painted it red.", earlier, "Claude Code has that part itself")
        self.assertIn(f"--resume={self.starts()[0]['session']}", self.starts()[1]["argv"])

    def test_a_note_sent_meanwhile_is_read_in_the_turn(self):
        turn = self.start("note")
        self.wait_for(lambda: "Working." in self.said(), "the first words")
        item = {**state.item_user("and a hat"), "queued": True}
        self.session["items"].append(item)
        turn.notes.append(("and a hat", item))
        turn.thread.join(30)
        self.assertEqual(self.said(), ["Working.", "Also: and a hat"])
        self.assertNotIn("queued", item)
        self.assertTrue(any(m.get(context.STEER) for m in self.session["messages"]))

    def test_a_note_that_crossed_the_end_is_still_answered(self):
        turn = self.start("late")
        self.wait_for(lambda: "Painted it red." in self.said(), "the first words")
        item = state.item_user("and a hat")
        self.session["items"].append(item)
        turn.notes.append(("and a hat", item))
        turn.thread.join(30)
        self.assertEqual(self.said(), ["Painted it red.", "Then: and a hat"])
        self.assertEqual(turn.outcome, "completed")

    def test_stop(self):
        turn = self.start("wait")
        self.wait_for(lambda: ("shell", "running") in self.cards(), "the command")
        turn.cancel.set()
        turn.thread.join(30)
        self.assertEqual(turn.outcome, "cancelled")
        self.assertEqual([(i["status"], i["output"]) for i in self.session["items"] if i["kind"] == "tool"], [("failed", "Stopped.")])
        self.finish(text="go on")
        self.assertIn(f"--resume={self.starts()[0]['session']}", self.starts()[1]["argv"], "a stopped turn is part of the chat")


class FailureTest(Base):
    def test_signed_out(self):
        (self.state / "account.json").unlink()
        self.finish()
        self.assertEqual(self.sent(), [], "nothing was sent to a model")
        self.assertIn("connect_claude", json.dumps(self.session["items"], default=str))
        self.checks.assert_called()

    def test_not_installed(self):
        with mock.patch.object(claude_code, "installed", return_value=None):
            self.finish()
        self.assertIn("connect_claude", json.dumps(self.session["items"], default=str))

    def test_each_refusal_has_its_code(self):
        for scenario, code in (("limit", claude_app.USAGE_LIMIT), ("auth", claude_app.SIGNED_OUT), ("overloaded", llm.STREAM_FAILED),
                               ("crash", llm.STREAM_FAILED), ("old", "")):
            with self.subTest(scenario=scenario):
                self.session = state.reset()
                os.environ["CLAUDE_FAKE_SCENARIO"] = scenario
                self.session["messages"].append({"role": "user", "content": "<scene_context>\n</scene_context>\n\nhi"})
                turn = agent.Turn()
                with self.assertRaises(llm.LLMError) as caught:
                    claude_app.run_turn(self.session, turn, config.load(), self.run_tool, lambda s: None)
                self.assertEqual(getattr(caught.exception, "code", "") or "", code)
                self.assertNotIn("assistant", [m["role"] for m in self.session["messages"]], "its error text is not a reply")
                if scenario == "limit":
                    self.assertEqual(caught.exception.details["resets_at"], 1798858800)
                    self.assertIn("session limit", str(caught.exception))
                if scenario == "crash":
                    self.assertIn("panic: out of memory", str(caught.exception))
                if scenario == "old":
                    self.assertIn("claude update", str(caught.exception))

    def test_every_code_has_its_card(self):
        for code in (claude_app.USAGE_LIMIT, *claude_app.NEEDS_SETUP):
            self.assertTrue(nudges.claude_card(llm.LLMError("x", code=code)), code)
        self.assertFalse(nudges.claude_card(llm.LLMError("x", code="other")))


class CheckTest(Base):
    def test_the_models_come_from_claude_code_and_no_model_runs(self):
        found = claude_app.check(claude_code.installed())
        self.assertTrue(found["signed_in"])
        rows = {row["id"]: row for row in found["models"]}
        self.assertEqual(list(rows), ["default", "opus", "haiku", "claude-opus-4-5"])
        self.assertEqual((rows["opus"]["efforts"][-1], rows["haiku"]["efforts"], rows["claude-opus-4-5"]["listed"]), ("max", [], False))
        self.assertEqual(self.sent(), [])
        self.assertIn("--no-session-persistence", self.starts()[0]["argv"])

    def test_signed_out(self):
        (self.state / "account.json").unlink()
        self.assertFalse(claude_app.check(claude_code.installed())["signed_in"])


if __name__ == "__main__":
    unittest.main()
