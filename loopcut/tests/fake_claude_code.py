#!/usr/bin/env python3
"""A scripted stand-in for Claude Code's `claude` (test_claude_code.py, test_claude_app.py): the commands Loopcut runs,
and the JSON lines Claude Code 2.1.358 sent in the 2026-12-27 probes. LOOPCUT_CLAUDE_BIN names it. State lives in the
folder CLAUDE_FAKE_STATE: account.json while signed in, record.jsonl with every start and everything received.

CLAUDE_FAKE_SCENARIO: what a sign-in or a turn does.
  sign-in   browser (comes back by itself), code (waits for the pasted one), refused, hang
  turn      tool      a text, a command, run_python in the live scene, a closing text
            look      capture_viewport, whose picture comes back
            files     Write to a script, Loopcut's folder, source.blend and outside; Read outside
            install   a command that installs a package
            wait      a command that runs until the interrupt; note: until a mid-turn message; late: a result, then one
            exports   a command that leaves a file in exports/
            limit, auth, overloaded   the API refuses; crash: exits; old: does not know an option
"""

import json
import os
import sys
import time
import uuid
from pathlib import Path

STATE = Path(os.environ["CLAUDE_FAKE_STATE"])
SCENARIO = os.environ.get("CLAUDE_FAKE_SCENARIO", "tool")
ACCOUNT = STATE / "account.json"
PLAN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "email": "you@example.com", "subscriptionType": "max"}
LINK = "https://claude.ai/oauth/authorize?code=true&state=fixture"
MODELS = [{"value": "default", "displayName": "Default (recommended)", "description": "Opus", "resolvedModel": "claude-opus-5-6",
           "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
          {"value": "opus", "displayName": "Opus", "description": "Most capable", "resolvedModel": "claude-opus-5-6",
           "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
          {"value": "haiku", "displayName": "Haiku", "description": "Fastest", "resolvedModel": "claude-haiku-5-5"},
          {"value": "claude-opus-4-5", "displayName": "Opus 4.5", "description": "Older", "resolvedModel": "claude-opus-4-5",
           "overflow": True}]


def record(**entry) -> None:
    with (STATE / "record.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


# ------------------------------------------------------------------ auth

def auth(args: list) -> int:
    if args[0] == "status":
        print(ACCOUNT.read_text(encoding="utf-8") if ACCOUNT.exists() else json.dumps({"loggedIn": False, "authMethod": "none"}))
        return 0 if ACCOUNT.exists() else 1
    if args[0] == "logout":
        ACCOUNT.unlink(missing_ok=True)
        return 0
    print(f"\x1b[2mOpening browser to sign in\x1b[0m\nIf the browser didn't open, visit: {LINK}\nPaste code here if prompted > ",
          end="", flush=True)
    if SCENARIO == "code":
        record(code=sys.stdin.readline().strip())
    elif SCENARIO == "hang":
        time.sleep(60)
    elif SCENARIO == "refused":
        print("Login failed: fixture-secret-code was refused")
        return 1
    ACCOUNT.write_text(json.dumps(PLAN), encoding="utf-8")
    print("Login successful.")
    return 0


# ------------------------------------------------------------------ a turn

SESSION = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--resume=")), "")
if not SESSION or "--fork-session" in sys.argv:
    SESSION = str(uuid.uuid4())
usage = {"input_tokens": 100, "cache_read_input_tokens": 700, "cache_creation_input_tokens": 200, "output_tokens": 1}
queued: list = []   # User messages that came while something else was waited for.


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def event(kind: str, **fields) -> None:
    send({"type": kind, "session_id": SESSION, "parent_tool_use_id": None, "uuid": str(uuid.uuid4()), **fields})


def receive() -> dict:
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    message = json.loads(line)
    record(got=message)
    return message


def ask(subtype: str, **fields) -> dict:
    """A control request, and its answer."""
    request_id = str(uuid.uuid4())
    send({"type": "control_request", "request_id": request_id, "request": {"subtype": subtype, **fields}})
    while True:
        message = receive()
        if message.get("type") == "control_response" and message["response"]["request_id"] == request_id:
            return message["response"].get("response") or {}
        if message.get("type") == "user":
            queued.append(message)


def user_message() -> dict:
    while not queued:
        message = receive()
        if message.get("type") == "user":
            queued.append(message)
    return queued.pop(0)


def replay(message: dict) -> None:
    event("user", message=message["message"], uuid=message["uuid"], isReplay=True)


def stream(**fields) -> None:
    event("stream_event", event=fields)


def begin() -> None:
    stream(type="message_start", message={"usage": usage})


def finish() -> None:
    stream(type="message_delta", delta={}, usage={"output_tokens": 50})
    stream(type="message_stop")


def say(text: str) -> None:
    begin()
    stream(type="content_block_start", index=0, content_block={"type": "text", "text": ""})
    for part in (text[:5], text[5:]):
        stream(type="content_block_delta", index=0, delta={"type": "text_delta", "text": part})
    event("assistant", message={"role": "assistant", "content": [{"type": "text", "text": text}]})
    finish()


def tool(key: str, name: str, **arguments) -> None:
    begin()
    event("assistant", message={"role": "assistant", "content": [{"type": "tool_use", "id": key, "name": name, "input": arguments}]})
    finish()


def tool_result(key: str, content, error: bool = False) -> None:
    event("user", message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": key, "content": content, "is_error": error}]})


def run(key: str, name: str, output: str = "", work=lambda: None, **arguments) -> bool:
    """One of Claude Code's own tools: asked about, run, and for a command the hook after it."""
    tool(key, name, **arguments)
    answer = ask("can_use_tool", tool_name=name, input=arguments, tool_use_id=key)
    if answer.get("behavior") != "allow":
        tool_result(key, answer.get("message"), error=True)
        return False
    work()
    if name == "Bash":
        record(hook=ask("hook_callback", callback_id="after_shell", input={"hook_event_name": "PostToolUse", "tool_name": name}))
    tool_result(key, output)
    return True


def loopcut(key: str, name: str, **arguments) -> dict:
    """One of Loopcut's tools, over MCP."""
    tool(key, f"mcp__loopcut__{name}", **arguments)
    answer = ask("mcp_message", server_name="loopcut", message={
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": name, "arguments": arguments, "_meta": {"claudecode/toolUseId": key}}})["mcp_response"]
    content = answer["result"]["content"]
    tool_result(key, content, answer["result"]["isError"])
    return answer["result"]


def result(**fields) -> None:
    event("result", **{"subtype": "success", "is_error": False, "result": "", **fields})


def refused(error: str, text: str) -> None:
    event("assistant", message={"role": "assistant", "content": [{"type": "text", "text": text}]}, error=error)
    result(is_error=True, result=text)


def turn(message: dict) -> None:
    event("system", subtype="init", model="claude-haiku-5-5")
    replay(message)
    if SCENARIO == "tool":
        say("Looking at the scene.")
        run("t1", "Bash", "BUILD OK", command="blender -b source.blend --python build.py", description="Build the chest")
        loopcut("t2", "run_python", code="x = 1", summary="set x")
        say("Painted it red.")
    elif SCENARIO == "look":
        loopcut("t1", "capture_viewport")
        say("It is red.")
    elif SCENARIO == "files":
        for n, path in enumerate(("build.py", ".loopcut/bin/blender", "source.blend", str(STATE / "outside.txt"))):
            run(f"w{n}", "Write", "ok", file_path=path, content="x = 1")
        run("r1", "Read", "ok", file_path=str(STATE / "record.jsonl"))
        say("Done.")
    elif SCENARIO == "install":
        run("t1", "Bash", command="python3 -m pip install --target ./deps imageio-ffmpeg")
        say("Done.")
    elif SCENARIO == "exports":
        def export():
            Path("exports").mkdir(exist_ok=True)
            Path("exports/chest.fbx").write_text("fbx", encoding="utf-8")
        run("t1", "Bash", "", export, command="blender -b source.blend --python export.py")
        say("Exported.")
    elif SCENARIO == "wait":
        tool("t1", "Bash", command="sleep 60")
        ask("can_use_tool", tool_name="Bash", input={"command": "sleep 60"}, tool_use_id="t1")
        while True:
            stop = receive()
            if stop.get("type") == "control_request" and stop["request"]["subtype"] == "interrupt":
                break
        send({"type": "control_response", "response": {"subtype": "success", "request_id": stop["request_id"], "response": {}}})
        tool_result("t1", "The user doesn't want to proceed with this tool use.", error=True)
        return result(subtype="error_during_execution", is_error=True, errors=["interrupted"])
    elif SCENARIO == "note":
        say("Working.")
        note = user_message()
        replay(note)
        say(f"Also: {note['message']['content'][0]['text']}")
    elif SCENARIO == "late":
        say("Painted it red.")
        note = user_message()
        result(queued_turn_count=1)
        replay(note)
        say(f"Then: {note['message']['content'][0]['text']}")
    elif SCENARIO == "limit":
        event("rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": 1798858800, "rateLimitType": "five_hour"})
        return refused("rate_limit", "You've hit your session limit · resets 4pm")
    elif SCENARIO == "auth":
        return refused("authentication_failed", "Not logged in · Please run /login")
    elif SCENARIO == "overloaded":
        return refused("overloaded", "API Error: 529 Overloaded")
    elif SCENARIO == "crash":
        sys.stderr.write("panic: out of memory\n")
        sys.exit(3)
    result()


def main() -> int:
    args = sys.argv[1:]
    if args == ["--version"]:
        print("2.1.358 (Claude Code)")
        return 0
    if args[0] == "auth":
        return auth(args[1:])
    record(argv=args, cwd=os.getcwd(), session=SESSION, env={k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_FAKE")})
    if SCENARIO == "old":
        sys.stderr.write("error: unknown option '--permission-prompt-tool'\n")
        return 1
    if SESSION == "gone":
        event("result", subtype="error_during_execution", is_error=True, errors=["No conversation found with session ID: gone"])
        return 1
    while True:
        message = receive()
        if message.get("type") == "control_request" and message["request"]["subtype"] == "initialize":
            account = {"email": PLAN["email"], "subscriptionType": "Claude Max", "tokenSource": "claude.ai", "apiProvider": "firstParty"} \
                if ACCOUNT.exists() else {"tokenSource": "none", "apiKeySource": "none", "apiProvider": "firstParty"}
            tools = "--mcp-config" in args and ask("mcp_message", server_name="loopcut", message={
                "jsonrpc": "2.0", "id": 1, "method": "tools/list"})["mcp_response"]["result"]["tools"]
            record(tools=tools and [t["name"] for t in tools])
            send({"type": "control_response", "response": {"subtype": "success", "request_id": message["request_id"],
                                                           "response": {"models": MODELS, "account": account}}})
        elif message.get("type") == "user":
            turn(message)
        while queued:
            turn(queued.pop(0))


if __name__ == "__main__":
    sys.exit(main())
