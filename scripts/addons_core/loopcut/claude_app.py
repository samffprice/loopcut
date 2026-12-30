"""The workspace agent run by the user's own Claude Code (the "Claude Code" provider): the unmodified `claude` program,
found and signed in by claude_code.py, driven over its stream-json interface, the one Anthropic's Agent SDK uses.

Who does what. Claude Code is already good at a terminal that has Blender in it, so it keeps its own prompt, shell, file
tools, context handling and plan; its working directory is the conversation's workspace (workspace.py), where `blender`
is this Blender and source.blend is a copy of the open scene. Loopcut adds, as one MCP server ("loopcut") answered over
the same pipe, only what a terminal lacks: the live scene (run_python, get_scene_info, capture_viewport...), the way
back into it (apply_build), a fresh copy of it (snapshot_scene), asset libraries and cloud tools. There is no
run_blender here: `blender -b source.blend --python build.py` in its own shell is the same thing.

The project the user has open is never the file Claude works on. Small edits go through run_python: live, one undo step,
behind a checkpoint. Bigger ones are built from the copy in a background Blender while the user keeps working, and
apply_build merges the result: what the build made comes in, what it names in owns is replaced, and anything the user
changed meanwhile is kept and reported.

One process per turn, as codex_app.py has it; the conversation goes on by Claude Code's own session id. Each user message
Claude Code has seen carries SENT = {session, at}: at is the last transcript entry of its turn. The next turn resumes
there, so a restored checkpoint takes Claude back too (a fork at that entry; the old session stays, for Undo restore).
Messages another provider answered are passed on as text (earlier_text).

Permission: Claude Code's own rules decide what needs asking (it reads in its folders unasked) and every question comes
to Loopcut's approval card (permission()). The user's Claude settings, hooks, plugins and MCP servers are not loaded, so
none of their allow rules can answer for them. Loopcut's own tools keep their own approvals, checkpoints and cost cards.

The protocol (Claude Code 2.1.358, probed 2026-12-27; Anthropic's claude-agent-sdk-python is the reference), JSON lines:
  out  control_request initialize {hooks}; user messages with a uuid, also mid-turn; control_request interrupt;
       control_response to what it asks.
  in   control_request can_use_tool, hook_callback, mcp_message; system init; stream_event (the API's own stream);
       assistant (one block each), user (tool results; isReplay: our message was taken in); rate_limit_event; result.
"""

import base64
import json
import queue
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

from . import agent, claude_code, cloud, codex_app, config, context, conversations, llm, router, scene_diff, state, workspace
from .codex_app import _clip, _first_line

LOG_FOLDER = "claude"         # In the workspace's .loopcut/: a transcript per turn, and what the process is started with.
SENT = "loopcut_claude"       # On a user message Claude Code has: {"session", "at"}.
TIP = "claude_tip"            # Session (not saved): "<session>/<at>" the last turn ended at.
RESUME = codex_app.RESUME
SERVER = "loopcut"
MCP_PREFIX = f"mcp__{SERVER}__"
# The workspace agent's own live tools, less read_result (Claude keeps its results), and the two that move work between
# its files and the scene.
LIVE = (*(name for name in workspace.LIVE_TOOLS if name != "read_result"), "apply_build", "snapshot_scene")
SHELLS, WRITES, READS = ("Bash", "PowerShell"), ("Write", "Edit"), ("Read", "Glob", "Grep")
SHELL_MS, SHELL_MAX_MS = workspace.SHELL_TIMEOUT * 1000, workspace.MAX_TIMEOUT * 1000  # Renders outlast its 2 minutes.
READY_SECONDS = 60            # For the first answer of a new process.
INTERRUPT_SECONDS = 15        # After Stop, how long the turn has to end before its process is killed.
LATE_NOTE_SECONDS = 15        # A note sent as the turn ended starts a turn of its own in Claude Code: how long to wait.
CLOSE_SECONDS = 5
POLL = 0.1
EARLIER_CHARS = 16_000        # Of what others answered in this chat before.
IMAGE_BYTES = 4_500_000       # The API takes 5 MB an image; a bigger one is read from the workspace.
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
AFTER_SHELL = "after_shell"   # The hook that reports what a command wrote.

SIGNED_OUT, NOT_INSTALLED, USAGE_LIMIT = "claude_signed_out", "claude_not_installed", "claude_usage_limit"
NEEDS_SETUP = (SIGNED_OUT, NOT_INSTALLED)

# What this environment is, in workspace.PROMPT's terms, and no workflow: one prescribed there cost the look (see it). The
# project rules are what differs from a terminal: someone has the scene open and is working in it.
PROMPT = f"""# Loopcut

You are working as Loopcut, on the Blender scene the user has open. They read you in a narrow panel beside it, not in a \
terminal: keep replies short, and say what changed in the scene rather than which scripts you wrote.

Environment:
- The working directory is a folder for this conversation, not the user's project. It holds {workspace.SOURCE} (a copy \
of the open scene; the <workspace> note says from when), the images the user attached, at full size, and every file \
you make.
- In your shell `blender` is this Blender, run headless (blender -b {workspace.SOURCE} --python build.py), and \
`python3` its Python, with numpy. No window: save with bpy. There // is the working directory; in the live scene it is \
the .blend's folder. A command may run for an hour, and the user keeps working in Blender meanwhile.
- The live scene is reached through the {SERVER} tools. run_python runs bpy code in it as one undo step, get_scene_info \
reads it, capture_viewport shows it. inspect_api describes its API and turns on a bundled add-on it names. Blender is \
frozen while run_python runs, so long work (renders, bakes, simulations, heavy geometry) belongs in your shell.
- apply_build brings a result .blend into the live scene in one undo step: what the build created comes in, what you \
name in owns replaces its live version, and anything else the build changed is reported, not applied. Applying after a \
rebuild replaces what the last apply brought. What you apply is what the user gets: files in the working directory \
alone change nothing for them. Save it beside {workspace.SOURCE}: what lands in exports/ is copied into the user's own \
folder, so that is only for files they asked for (a render, a video, a model to hand over). Your reply needs no paths of \
working files.
- snapshot_scene saves the live scene as {workspace.SOURCE} again.
- search_assets and import_asset bring models, materials and HDRIs into the live scene. For props, set dressing, \
materials and skies that are not their own work, the user prefers a fitting library asset to one built from \
primitives, and a build when nothing fits or when they ask. They want assets at real-world size that match the scene's \
look, and to be told which library each came from, with any credit passed on.
- Each user message starts with <scene_context>: the open file, mode, selection and objects, and what changed since the \
last turn. @Name means that object, material or collection.

The project they have open:
- It is theirs, and may have unsaved work. Never open their .blend in your shell to change it, save over it, or save or \
open a file in their Blender unless they ask. Read their textures and other files where they are; write yours in the \
working directory.
- They may edit while you work. When the live scene has changed since {workspace.SOURCE} was saved, by them or by you, \
snapshot_scene before building on it. A conflict apply_build reports means their version was kept.
- Leave what they did not ask you to change as it was; never delete their objects, materials or files.

When you finish, say briefly what you did and anything they must decide."""


def system_prompt(addons_line: str = "") -> str:
    """What is added to Claude Code's own prompt."""
    return f"{PROMPT}\n\n{addons_line}" if addons_line else PROMPT


def live_tools() -> tuple:
    """LIVE, and an attached clip's tools, as its <video_reference> note names them (agent._workspace_schemas)."""
    from . import video_attach
    return LIVE + (video_attach.CLIP_TOOLS if video_attach.has_clip(state.session()) else ())


def mcp_tools() -> list[dict]:
    """Loopcut's tools as MCP ones, with the schemas and descriptions every other loop sends."""
    return [{key: tool[key] for key in ("name", "description", "inputSchema")} for tool in codex_app.dynamic_tools(live_tools())]


# ------------------------------------------------------------------ what a turn sends

def resume_point(messages: list, start: int) -> tuple[dict | None, int]:
    """(the marker to go on from, how many of the messages before `start` Claude Code has)."""
    if messages[start].get(SENT):
        return messages[start][SENT], start
    for i in range(start - 1, -1, -1):
        if messages[i].get(SENT):
            following = (j for j in range(i + 1, start) if context.is_turn_start(messages[j]))
            return messages[i][SENT], next(following, start)
    return None, 0


def earlier_text(messages: list) -> str:
    """What was said in this chat before Claude Code joined it, or while another model answered, newest kept."""
    said = []
    for message in messages:
        if context.is_turn_start(message) or message.get(context.STEER):
            text, who = router.user_request(message).split("<workspace ", 1)[0], "User"
        elif message.get("role") == "assistant" and isinstance(message.get("content"), str):
            text, who = message["content"], "Loopcut"
        else:
            continue
        if text.strip():
            said.append(f"{who}: {text.strip()}")
    text = "\n\n".join(said)
    if not text:
        return ""
    if len(text) > EARLIER_CHARS:
        text = "[...]" + text[-EARLIER_CHARS:]
    return ("<earlier_conversation>\nThis chat so far, answered by another model. The scene already has its work.\n\n"
            f"{text}\n</earlier_conversation>")


def _text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def _image_block(path: Path) -> dict | None:
    data = path.read_bytes()
    if len(data) > IMAGE_BYTES:
        return None
    return {"type": "image", "source": {"type": "base64", "media_type": conversations.media_type(data, "image/png"),
                                        "data": base64.b64encode(data).decode()}}


def turn_input(session: dict, resumed: bool) -> list[dict]:
    """The turn's message for Claude Code: its text (<scene_context>, the request, the <workspace> note), the attached
    images as the panel sends them (the full ones are in the workspace), and what was said without it."""
    messages = session["messages"]
    start = context.turn_start(messages)
    message = messages[start]
    if resumed and message.get(SENT):
        return [_text_block(RESUME)]
    known = resume_point(messages, start)[1] if resumed else 0
    earlier = earlier_text(messages[known:start])
    blocks = ([_text_block(earlier)] if earlier else []) + [_text_block(router._text(message))]
    content = message.get("content")
    for part in content if isinstance(content, list) else ():
        if part.get("type") == "image_url":
            try:
                block = _image_block(conversations.image_path(session["id"], part["image_url"]["url"]))
            except Exception as ex:  # noqa: BLE001 - its full copy is in the workspace all the same.
                print(f"Loopcut: could not pass an attached image to Claude Code: {ex!r}")
                continue
            if block:
                blocks.append(block)
    recorded = [m for m in messages[start + 1:] if m.get("tool_calls") or m.get("role") == "tool"]
    if recorded:
        blocks.append(_text_block("Loopcut already ran these calls for this request. Go on from their results without "
                                  "repeating them:\n" + json.dumps(recorded)))
    return blocks


# ------------------------------------------------------------------ the process

def command(claude: claude_code.Installed, folder: Path, cfg: config.Config, resume: list, roots=()) -> list[str]:
    """claude in its print mode over stream-json, with Loopcut's tools and none of the user's own Claude settings."""
    model = ["--model", cfg.model] if cfg.model and cfg.model != config.CLAUDE_CODE_OWN else []
    effort = ["--effort", cfg.reasoning_effort] if cfg.reasoning_effort in config.CLAUDE_CODE_EFFORTS else []
    return [*claude.command, "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
            "--include-partial-messages", "--replay-user-messages", "--permission-prompt-tool", "stdio",
            "--permission-mode", "default", "--setting-sources=", "--strict-mcp-config",
            "--mcp-config", str(folder / "mcp.json"), "--append-system-prompt-file", str(folder / "prompt.md"),
            "--tools", ",".join(SHELLS + WRITES + READS), "--allowedTools", f"mcp__{SERVER}", *model, *effort, *resume,
            *(part for root in roots for part in ("--add-dir", str(root)))]


def environment(ws: Path, environ=None) -> dict:
    """The workspace shell's environment with the user's Claude sign-in, and room for long Blender runs."""
    return {**claude_code.environment(environ, base=workspace.shell_env(ws, environ)),
            "ENABLE_TOOL_SEARCH": "false",                   # Few tools: all of them in view, none to look up first.
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",     # The turn's process ends with the turn.
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR": "1",
            "BASH_DEFAULT_TIMEOUT_MS": str(SHELL_MS), "BASH_MAX_TIMEOUT_MS": str(SHELL_MAX_MS)}


def prepare(folder: Path, addons_line: str) -> None:
    """The files the process is started with: arguments this long would not survive every shell and launcher."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "mcp.json").write_text(json.dumps({"mcpServers": {SERVER: {"type": "sdk", "name": SERVER}}}), encoding="utf-8")
    (folder / "prompt.md").write_text(system_prompt(addons_line), encoding="utf-8")


_IMAGE_DATA = re.compile(r'("data": ?")[A-Za-z0-9+/=]{400,}')


class Process:
    """One `claude`: JSON lines both ways, logged without pictures and without who is signed in."""

    def __init__(self, cmd: list, cwd: Path, env: dict, log: Path | None = None):
        self.log = None
        if log is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
            self.log = log.open("a", encoding="utf-8")
        self.lock = threading.Lock()
        self.inbox: queue.Queue = queue.Queue()
        self.errors: list = []
        self._record("start", json.dumps({"command": [str(part) for part in cmd], "cwd": str(cwd)}))
        self.process = claude_code.spawn(cmd, env, cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)
        threading.Thread(target=self._read, name="loopcut-claude-read", daemon=True).start()
        threading.Thread(target=self._read_errors, name="loopcut-claude-errors", daemon=True).start()

    def _record(self, direction: str, line: str) -> None:
        with self.lock:
            if self.log is not None and not self.log.closed:
                line = _IMAGE_DATA.sub(r"\1...", line)
                self.log.write(json.dumps({"t": round(time.time(), 3), "dir": direction, "raw": line}) + "\n")
                self.log.flush()

    def _read(self) -> None:
        try:
            for raw in self.process.stdout:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if not isinstance(message, dict):
                    self._record("in", line)
                    continue
                if message.get("type") == "control_response":  # Holds the account's email: the log keeps that it came.
                    self._record("in", json.dumps({"type": "control_response", "request_id": _response(message)[0]}))
                elif message.get("type") != "stream_event":  # Every word again as deltas; the whole blocks follow.
                    self._record("in", line)
                self.inbox.put(message)
        finally:
            self.process.stdout.close()
            self.inbox.put(None)  # It has exited.

    def _read_errors(self) -> None:
        with self.process.stderr as stream:
            for raw in stream:
                line = raw.decode("utf-8", "replace").rstrip()
                self._record("err", line)
                self.errors = [*self.errors[-20:], line]

    def last_error(self) -> str:
        return next((line.strip()[:300] for line in reversed(self.errors) if line.strip()), "")

    def send(self, message: dict) -> None:
        line = json.dumps(message)
        self._record("out", line)
        try:
            self.process.stdin.write(line.encode("utf-8") + b"\n")
            self.process.stdin.flush()
        except (OSError, ValueError) as ex:
            raise _stopped(self) from ex

    def request(self, subtype: str, **fields) -> str:
        request_id = uuid.uuid4().hex
        self.send({"type": "control_request", "request_id": request_id, "request": {"subtype": subtype, **fields}})
        return request_id

    def respond(self, request_id: str, response: dict) -> None:
        self.send({"type": "control_response",
                   "response": {"subtype": "success", "request_id": request_id, "response": response}})

    def refuse(self, request_id: str, error: str) -> None:
        self.send({"type": "control_response", "response": {"subtype": "error", "request_id": request_id, "error": error}})

    def close(self) -> None:
        """Its input closed, it ends by itself; then whatever is left of it and its commands is ended."""
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        claude_code.end(self.process)
        with self.lock:
            if self.log is not None:
                self.log.close()


def _response(message: dict) -> tuple[str, dict, str]:
    """(request id, answer, error) of a control_response."""
    found = message.get("response") or {}
    return str(found.get("request_id") or ""), found.get("response") or {}, str(found.get("error") or "")


def _stopped(process: Process) -> llm.LLMError:
    detail = process.last_error()
    if "unknown option" in detail:
        return llm.LLMError("This Claude Code is too old for Loopcut. Run claude update in a terminal, then try again.")
    return llm.LLMError(f"Claude Code stopped unexpectedly{': ' + detail if detail else '.'}", code=llm.STREAM_FAILED)


def signed_in(answer: dict) -> bool:
    """Whether the answer to initialize names an account. Signed out, it says so in tokenSource; anything else (a plan,
    a key, a cloud provider) is an account Claude Code can use."""
    account = answer.get("account") or {}
    if account.get("apiProvider") not in (None, "", "firstParty"):
        return True
    return not (account.get("tokenSource") == "none" and account.get("apiKeySource") in (None, "", "none"))


def models_of(answer: dict) -> list[dict]:
    """The models Claude Code offers this account: {id, label, about, efforts, resolved, listed}."""
    rows = []
    for row in answer.get("models") or ():
        if isinstance(row, dict) and isinstance(row.get("value"), str) and row["value"]:
            levels = row.get("supportedEffortLevels") or () if row.get("supportsEffort") else ()
            rows.append({"id": row["value"], "label": str(row.get("displayName") or row["value"]),
                         "about": str(row.get("description") or ""), "resolved": str(row.get("resolvedModel") or ""),
                         "efforts": [level for level in config.CLAUDE_CODE_EFFORTS if level in levels],
                         "listed": not row.get("overflow")})
    return rows


def _initialize(process: Process, hooks, cancelled, handle=lambda message: None) -> dict:
    request_id = process.request("initialize", hooks=hooks)
    deadline = time.monotonic() + READY_SECONDS
    while time.monotonic() < deadline:
        if cancelled():
            raise llm.Cancelled()
        try:
            message = process.inbox.get(timeout=POLL)
        except queue.Empty:
            continue
        if message is None:
            raise _stopped(process)
        if message.get("type") == "control_response" and _response(message)[0] == request_id:
            _, answer, error = _response(message)
            if error:
                raise llm.LLMError(f"Claude Code could not start: {error[:300]}")
            return answer
        handle(message)
    raise llm.LLMError(f"Claude Code did not answer in {READY_SECONDS} s.", code=llm.STREAM_FAILED)


def check(claude: claude_code.Installed, cancelled=lambda: False) -> dict:
    """{"signed_in", "models"} as a turn would find them. Starts Claude Code and asks it; no model runs, so no usage."""
    process = Process([*claude.command, "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
                       "--setting-sources=", "--strict-mcp-config", "--no-session-persistence"],
                      Path.home(), claude_code.environment())
    try:
        answer = _initialize(process, None, cancelled)
        return {"signed_in": signed_in(answer), "models": models_of(answer)}
    finally:
        process.close()


# ------------------------------------------------------------------ the turn

class ResumeFailed(Exception):
    """The conversation's Claude Code session is gone (cleaned up, or made on another computer)."""


class ClaudeTurn(codex_app.CodexTurn):
    """One user turn in Claude Code. The cards, approvals and Loopcut's own tool calls are CodexTurn's; what is Claude's
    is how the turn is started, watched and answered."""

    def __init__(self, session, turn, cfg, ws, process, run_tool, ensure_checkpoint, resume: dict | None = None):
        super().__init__(session, turn, cfg, None, ws, process, run_tool, ensure_checkpoint)
        self.process, self.resume = process, resume
        self.inputs: dict = {}      # tool_use id -> (tool, its input).
        self.streaming: list = []   # Assistant items whose text is arriving, in order.
        self.request_usage: dict = {}
        self.unheard: dict = {}     # uuid -> (text, item): mid-turn notes Claude Code has not taken in yet.
        self.message_id = ""        # The turn's own message.
        self.session_id, self.at = "", ""
        self.result, self.result_at = None, 0.0
        self.limit: dict = {}
        self.trouble = ("", "")     # (its code for an API error, the text it showed for it).
        self.files = workspace.files_state(ws)
        self.destination = Path(session["deliverable_folder"]) if session.get("deliverable_folder") else None

    def run(self) -> str:
        hooks = {event: [{"matcher": "|".join(SHELLS), "hookCallbackIds": [AFTER_SHELL]}]
                 for event in ("PostToolUse", "PostToolUseFailure")}
        answer = _initialize(self.process, hooks, self.turn.cancel.is_set, self.handle)
        if not signed_in(answer):
            raise llm.LLMError("Claude Code is not signed in.", code=SIGNED_OUT)
        self.message_id = self.say(turn_input(self.session, self.resume is not None))
        try:
            self.watch()
        finally:
            self.mark()
            self.publish()
        if self.turn.cancel.is_set():
            raise llm.Cancelled()
        if self.result.get("is_error"):
            raise self.failure(self.result)
        return "completed"

    def say(self, content: list) -> str:
        message_id = str(uuid.uuid4())
        self.process.send({"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None,
                           "session_id": "", "uuid": message_id})
        return message_id

    def watch(self) -> None:
        """Handles what Claude Code sends until the turn has ended."""
        while not self.ended():
            if self.turn.cancel.is_set():
                self.interrupt()
            elif self.turn.notes and self.result is None:
                self.steer()
            try:
                message = self.process.inbox.get(timeout=POLL)
            except queue.Empty:
                continue
            if message is None:
                if self.result is None:
                    raise _stopped(self.process)
                return
            self.handle(message)

    def ended(self) -> bool:
        """A result ends the turn, unless a note is still on its way in: Claude Code answers that one next."""
        if self.result is None:
            return False
        if self.turn.cancel.is_set() or not (self.unheard or self.result.get("queued_turn_count")):
            return True
        if time.monotonic() - self.result_at < LATE_NOTE_SECONDS:
            return False
        self.turn.notes[:0] = list(self.unheard.values())  # run_loop's end sends them as the next message.
        self.unheard.clear()
        return True

    def interrupt(self) -> None:
        """Stop: Claude Code ends the turn and its commands; INTERRUPT_SECONDS later the process is killed (close)."""
        if not self.interrupted_at:
            self.interrupted_at = time.monotonic()
            self.process.request("interrupt")
        elif time.monotonic() - self.interrupted_at > INTERRUPT_SECONDS:
            raise llm.Cancelled()

    def steer(self) -> None:
        """What the user sends while Claude works: it reads it at its next step (heard())."""
        text, item = self.turn.notes.pop(0)
        self.unheard[self.say([_text_block(text)])] = (text, item)

    def heard(self, message_id: str) -> None:
        """Claude Code took one of our messages in."""
        if message_id == self.message_id:
            self.mark()
        elif message_id in self.unheard:
            text, item = self.unheard.pop(message_id)
            item.pop("queued", None)
            self.messages.append({"role": "user", context.STEER: True, "content": f"<steer>{text}</steer>"})
            self.result = None  # When the turn had just ended, the note starts it again.
            agent._redraw()

    def mark(self) -> None:
        """The turn's message says which Claude Code session has it, and up to where."""
        if self.session_id and self.at:
            self.messages[context.turn_start(self.messages)][SENT] = {"session": self.session_id, "at": self.at}
            self.session[TIP] = f"{self.session_id}/{self.at}"

    def failure(self, result: dict) -> llm.LLMError:
        code, shown = self.trouble
        errors = result.get("errors") or ()
        text = " ".join(str(shown or result.get("result") or (errors[0] if errors else "") or "the turn failed").split())[:400]
        if code == "authentication_failed" or "/login" in text:
            return llm.LLMError("Claude Code is not signed in.", code=SIGNED_OUT)
        if self.limit.get("status") == "rejected" or re.search(r"\b(hit|reached) your .{0,40}limit", text, re.I):
            return llm.LLMError(text, code=USAGE_LIMIT, details={"resets_at": self.limit.get("resetsAt")})
        passing = code in ("rate_limit", "server_error", "overloaded", "unknown", "")
        return llm.LLMError(f"Claude Code: {text}", code=llm.STREAM_FAILED if passing else "")

    # -------------------------------------------------------------- what Claude Code sends

    def handle(self, message: dict) -> None:
        self.turn.touch("Claude")  # Whatever it sends is progress for the turn's stall clock (agent.check_stall).
        kind = message.get("type")
        if kind == "control_request":
            self.answer_request(message.get("request_id"), message.get("request") or {})
            self.turn.touch("Claude")
        elif message.get("parent_tool_use_id"):
            return
        elif kind == "stream_event":
            self.stream(message.get("event") or {})
        elif kind == "assistant":
            self.at = message.get("uuid") or self.at
            self.assistant(message)
        elif kind == "user":
            self.at = message.get("uuid") or self.at
            if message.get("isReplay"):
                self.heard(message.get("uuid"))
            content = (message.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self.tool_result(block)
        elif kind == "system" and message.get("subtype") == "init":
            self.session_id = message.get("session_id") or self.session_id
        elif kind == "system" and message.get("subtype") == "compact_boundary":
            self.items.append(state.item_notice("Claude summarized the earlier conversation to make room."))
        elif kind == "rate_limit_event":
            self.limit = message.get("rate_limit_info") or {}
        elif kind == "result":
            if self.resume is not None and not self.session_id and message.get("is_error"):
                raise ResumeFailed()  # Refused before it began: nothing was sent to a model.
            self.result, self.result_at = message, time.monotonic()

    def stream(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "message_start":
            self.request_usage = dict((event.get("message") or {}).get("usage") or {})
            self.streaming.clear()
        elif kind == "content_block_start" and (event.get("content_block") or {}).get("type") == "text":
            reply = state.item_assistant()
            self.streaming.append(reply)
        elif kind == "content_block_delta" and (event.get("delta") or {}).get("type") == "text_delta" and self.streaming:
            reply = self.streaming[-1]
            reply["text"] += event["delta"].get("text") or ""
            if reply["text"].strip() and not any(item is reply for item in self.items):
                self.items.append(reply)
            agent._redraw()
        elif kind == "message_delta":
            self.request_usage.update({k: v for k, v in (event.get("usage") or {}).items() if v is not None})
        elif kind == "message_stop":
            self.count(self.request_usage)
            self.request_usage = {}

    def count(self, used: dict) -> None:
        """One model request's tokens; Anthropic counts cached input beside the rest, Loopcut within it."""
        read = int(used.get("cache_read_input_tokens") or 0)
        whole = int(used.get("input_tokens") or 0) + read + int(used.get("cache_creation_input_tokens") or 0)
        if whole or used.get("output_tokens"):
            self.usage({"inputTokens": whole, "cachedInputTokens": read, "outputTokens": used.get("output_tokens")})

    def assistant(self, message: dict) -> None:
        for block in (message.get("message") or {}).get("content") or ():
            if block.get("type") == "text":
                reply = self.streaming.pop(0) if self.streaming else state.item_assistant()
                if message.get("error"):  # Claude Code's own words for a failed request: the turn's error, not a reply.
                    self.trouble = str(message["error"]), block.get("text") or ""
                    self.items[:] = [item for item in self.items if item is not reply]
                    continue
                self.reply(reply, block.get("text") or reply["text"])
            elif block.get("type") == "tool_use":
                self.tool_use(block)

    def reply(self, item: dict, text: str) -> None:
        item["text"], item["streaming"] = text, False
        agent.finish_reply(item, self.ws)
        if not item["text"].strip():
            self.items[:] = [other for other in self.items if other is not item]
            return
        if not any(other is item for other in self.items):
            self.items.append(item)
        self.messages.append({"role": "assistant", "content": item["text"]})
        conversations.save(self.session)
        agent._redraw()

    def tool_use(self, block: dict) -> None:
        tool, arguments = str(block.get("name") or ""), block.get("input") or {}
        self.inputs[block.get("id")] = tool, arguments
        if not tool.startswith(MCP_PREFIX):  # Loopcut's own get their card when the call arrives (call_tool).
            self.card(block.get("id"), *self.describe(tool, arguments))

    def shown(self, path: str) -> str:
        """A path as the cards show it: a workspace file by its name there."""
        try:
            return self.path(path).relative_to(self.ws.resolve()).as_posix() if path else ""
        except (OSError, ValueError):
            return path

    def describe(self, tool: str, arguments: dict) -> tuple[str, str, str]:
        """(card name, summary, code) of one of Claude Code's own tools, in the words Loopcut's have."""
        path = str(arguments.get("file_path") or arguments.get("path") or "")
        shown = self.shown(path)
        if tool in SHELLS:
            code = str(arguments.get("command") or "")
            return "shell", str(arguments.get("description") or "") or f"$ {_first_line(code)}", code
        if tool == "Read":
            return ("view_image" if path.lower().endswith(IMAGE_SUFFIXES) else "read_file"), f"Read {shown}", ""
        if tool == "Write":
            return "write_file", f"Write {shown}", _clip(str(arguments.get("content") or ""))
        if tool == "Edit":
            return "edit_file", f"Edit {shown}", _clip(f"- {arguments.get('old_string', '')}\n+ {arguments.get('new_string', '')}")
        if tool in ("Glob", "Grep"):
            return "list_files", f"Look for {arguments.get('pattern', '')}" + (f" in {shown}" if shown not in ("", ".") else ""), ""
        return tool, tool, ""

    def tool_result(self, block: dict) -> None:
        key = block.get("tool_use_id")
        card, (tool, arguments) = self.cards.pop(key, None), self.inputs.pop(key, ("", {}))
        if card is None or card["status"] == "rejected":
            return
        content = block.get("content")
        text = content if isinstance(content, str) else "\n".join(
            str(part.get("text") or "") for part in content or () if part.get("type") == "text")
        card["status"] = "failed" if block.get("is_error") else "done"
        if block.get("is_error") and self.turn.cancel.is_set():
            card["output"] = "Stopped."  # Claude Code's own words are for Claude: that nobody refused it.
        elif card["name"] == "shell" or block.get("is_error"):
            card["output"] = _clip(text.rstrip()) or "(no output)"
        if card["name"] == "view_image" and not block.get("is_error"):
            try:
                conversations.store_image(self.session, self.path(arguments.get("file_path")), card)
            except (OSError, ValueError):
                pass  # An unavailable preview must not interrupt the turn.
        if card["name"] in ("shell", "write_file", "edit_file"):
            agent._note_level(self.turn, card["name"], "{}", len(self.turn.delegations))
        agent._redraw()

    # -------------------------------------------------------------- what Claude Code asks

    def answer_request(self, request_id: str, request: dict) -> None:
        kind = request.get("subtype")
        if kind == "can_use_tool":
            self.process.respond(request_id, self.permission(request))
        elif kind == "mcp_message":
            self.process.respond(request_id, {"mcp_response": self.mcp(request.get("message") or {})})
        elif kind == "hook_callback":
            self.process.respond(request_id, self.after_shell(request.get("input") or {}))
        else:
            self.process.refuse(request_id, f"Loopcut does not handle {kind}")

    def path(self, raw) -> Path:
        path = Path(str(raw or ""))
        return (path if path.is_absolute() else self.ws / path).resolve()

    def is_working_file(self, raw) -> bool:
        """A file of the workspace Claude may write unasked: its scripts and notes. What runs them asks. Never the copy
        of the scene or Loopcut's own folder, whose bin/ is on its PATH."""
        try:
            parts = self.path(raw).relative_to(self.ws.resolve()).parts
        except (OSError, ValueError):
            return False
        return bool(raw and parts) and parts[0].casefold() not in (workspace.OWN, workspace.SOURCE)

    def permission(self, request: dict) -> dict:
        """Claude Code wants to use a tool its own rules do not allow outright: Loopcut's approval card, unless auto-run
        or "Always allow" says yes for the user (an install asks every time)."""
        tool, arguments = str(request.get("tool_name") or ""), request.get("input") or {}
        allowed = {"behavior": "allow", "updatedInput": arguments}
        if tool.startswith(MCP_PREFIX) or tool in WRITES and self.is_working_file(arguments.get("file_path")):
            return allowed
        if tool not in SHELLS + WRITES + READS:
            return {"behavior": "deny", "message": f"{tool} is not available in Loopcut."}
        if self.approve(request.get("tool_use_id"), *self.describe(tool, arguments)):
            return allowed
        return {"behavior": "deny", "message": "The user rejected this action. Ask what they want instead."}

    def after_shell(self, hook: dict) -> dict:
        """What a command wrote, and where its exports went, told beside its result as workspace.shell tells it."""
        before = self.files
        saved = self.publish()
        notes = [workspace.written(self.ws, before, self.files), *saved]
        text = "\n".join(note for note in notes if note)
        return {"hookSpecificOutput": {"hookEventName": hook.get("hook_event_name") or "PostToolUse",
                                       "additionalContext": text}} if text else {}

    def publish(self) -> list[str]:
        """New files in exports/ go to the user's folder."""
        before, self.files = self.files, workspace.files_state(self.ws)
        try:
            return workspace._publish_outputs(self.session, self.ws, before, self.files, self.destination,
                                              lambda fn: agent._on_main(fn, lambda: False))
        except Exception as ex:  # noqa: BLE001 - said, never the end of the turn.
            print(f"Loopcut: could not copy exports: {ex!r}")
            return [f"Could not copy exports/ to the user's folder: {ex}"]

    def live_tools(self) -> tuple:
        return live_tools()

    def call_tool(self, call_id: str, name: str, raw) -> tuple[str, bool, Path | None]:
        """CodexTurn's, and after a step that changed the scene the look every other loop takes ("Look after every
        change"), unless the step brought a picture itself."""
        if name == "apply_build" and isinstance(raw, dict) and isinstance(raw.get("blend"), str):
            raw = {**raw, "blend": self.shown(raw["blend"])}
        self.step = None, None
        text, ok, image = super().call_tool(call_id, name, raw)
        before, after = self.step
        if not ok or image is not None or not self.cfg.auto_look or after == before:
            return text, ok, image
        self.turn.touched = scene_diff.touched(before, after)
        look, image = agent._auto_look(self.session, self.turn, self.run_tool, agent._alike_on_main)
        card = next(item for item in reversed(self.items) if item.get("kind") == "tool" and item["name"] == name)
        card["output"] += look
        self.messages[-1]["content"] += look
        if image is not None:
            self.messages.append(agent._image_message(conversations.store_image(self.session, image, card),
                                                      agent._image_what(look)))
        conversations.save(self.session)
        return text + look, ok, image

    def mcp(self, message: dict) -> dict:
        method, params = message.get("method"), message.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": SERVER, "version": "1"}}
        elif method == "tools/list":
            result = {"tools": mcp_tools()}
        elif method == "tools/call":
            call_id = str((params.get("_meta") or {}).get("claudecode/toolUseId") or uuid.uuid4().hex)
            text, ok, image = self.call_tool(call_id, str(params.get("name") or ""), params.get("arguments"))
            content = [_text_block(text)]
            if image is not None:
                data = image.read_bytes()
                content.append({"type": "image", "data": base64.b64encode(data).decode(),
                                "mimeType": conversations.media_type(data, "image/png")})
            result = {"content": content, "isError": not ok}
        elif "id" not in message or method == "ping":  # A notification still wants its answer on this transport.
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32601, "message": f"No {method} here"}}
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}


def _resume_arguments(session: dict, marker: dict | None) -> list[str]:
    """Go on in the conversation's session; when the chat was taken back since (Restore), or this Blender did not see
    its last turn, in a copy of it that ends where the chat does."""
    if not marker:
        return []
    known, at = str(marker.get("session") or ""), str(marker.get("at") or "")
    if session.get(TIP) == f"{known}/{at}":
        return [f"--resume={known}"]
    return [f"--resume={known}", "--resume-session-at", at, "--fork-session"]


def run_turn(session: dict, turn, cfg: config.Config, run_tool, ensure_checkpoint) -> str:
    """LoopSpec.drive for CLAUDE_SPEC (agent thread). Returns the outcome; raises llm.Cancelled after a Stop and
    llm.LLMError when Claude Code fails, as run_loop expects."""
    claude = claude_code.installed()
    if claude is None:
        raise llm.LLMError("Claude Code is not installed on this computer.", code=NOT_INSTALLED)
    ws = agent._on_main(lambda: workspace.ensure(session), turn.cancel.is_set)
    folder = ws / workspace.OWN / LOG_FOLDER
    prepare(folder, session.get("addons_line") or "")
    roots = [root for root in dict.fromkeys(Path(r) for r in turn.roots or ()) if root != ws and root.is_dir()]
    messages = session["messages"]
    marker, _ = resume_point(messages, context.turn_start(messages))
    for resume in (marker, None) if marker else (None,):
        log = folder / f"turn-{session.get('turn_number') or 0:03d}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        try:
            process = Process(command(claude, folder, cfg, _resume_arguments(session, resume), roots), ws, environment(ws), log)
        except OSError as ex:
            raise llm.LLMError(f"Could not start Claude Code ({claude.command[0]}): {ex}") from ex
        try:
            return ClaudeTurn(session, turn, cfg, ws, process, run_tool, ensure_checkpoint, resume).run()
        except ResumeFailed:
            print("Loopcut: Claude Code no longer has this chat's session; it starts a new one with what was said.")
        finally:
            process.close()
    raise llm.LLMError("Claude Code could not start this conversation.", code=llm.STREAM_FAILED)
