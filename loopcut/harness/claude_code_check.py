"""The "Claude Code" provider end to end, headless: the real `claude` of this computer, on the account it is signed in
with, against a real Blender, real background Blenders and a real apply. Uses the plan: about four short Haiku turns.

    Blender -b --factory-startup --python-exit-code 1 --python loopcut/harness/claude_code_check.py [-- <dir> [model]]

The project: a Chest, a Barrel and a Camera, saved as the user's file. Three turns in one chat:
  build    Claude builds from source.blend in its own shell with `blender -b`, and brings the result in with apply_build.
           While it works, "the user" moves the Barrel in the open scene: that edit must survive the apply.
  live     a small change to what it built, in the open scene; the chat goes on in the same Claude Code session, so it
           still knows the word the first message gave it.
  stop     Stop during a long command: the turn ends, its processes too, and the next message still works.
Asserted besides: the user's .blend on disk is byte for byte what it was; the turn's log holds no account and no token.
"""

import hashlib
import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

import bpy
import gpu

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checkout  # noqa: E402

ARGS = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
ROOT = Path(ARGS[0] if ARGS else tempfile.mkdtemp(prefix="loopcut-claude-check-")).resolve()
MODEL = ARGS[1] if len(ARGS) > 1 else "haiku"
PROJECT = ROOT / "project" / "shop.blend"
TURN_SECONDS = 300
BUILD = ("Remember the word marmalade. Then add a gold torus named Ring, 0.6 m across, resting flat on top of the Chest. Model it in "
         "a background Blender from your copy of the scene, with a new material named Gold, and apply the result. "
         "Change nothing else.")
LIVE = "Rename Ring to Halo and raise it by exactly 0.5 m, directly in my open scene. Then tell me the word I asked you to remember."
LONG = "Run exactly this in your shell and nothing else: python3 -c \"import time; print('started', flush=True); time.sleep(120)\""
AFTER = "Which object did you rename in my scene, from what to what? Answer from memory in one line, use no tools."
RESULTS: list = []


def verdict(name: str, ok, detail: object = "") -> None:
    RESULTS.append((name, bool(ok)))
    print(f"{'ok  ' if ok else 'FAIL'} {name}{': ' + str(detail)[:600] if detail != '' else ''}", flush=True)


def environment() -> None:
    for folder in (ROOT / "data", PROJECT.parent):
        folder.mkdir(parents=True, exist_ok=True)
    env_file = ROOT / "check.env"
    env_file.write_text("", encoding="utf-8")  # So config never walks up to a developer's .env.
    for key in [k for k in os.environ if k.startswith("LOOPCUT_") and k != "LOOPCUT_CLAUDE_BIN"]:
        del os.environ[key]
    os.environ.update({"LOOPCUT_ENV_FILE": str(env_file), "LOOPCUT_DATA_DIR": str(ROOT / "data"), "LOOPCUT_TELEMETRY": "off",
                       "LOOPCUT_BASE_URL": "claude-code://local", "LOOPCUT_API_KEY": "claude-code", "LOOPCUT_MODEL": MODEL,
                       "LOOPCUT_AUTO_RUN": "true", "LOOPCUT_AUTO_LOOK": "false"})


def make_project() -> None:
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob)
    wood = bpy.data.materials.new("Wood")
    for name, x in (("Chest", -1.0), ("Barrel", 1.0)):
        bpy.ops.mesh.primitive_cube_add(size=1.0, location=(x, 0.0, 0.5))
        ob = bpy.context.active_object
        ob.name = ob.data.name = name
        ob.data.materials.append(wood)
    camera = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
    camera.location, camera.rotation_euler = (0.0, -7.0, 2.5), (1.35, 0.0, 0.0)
    bpy.context.scene.collection.objects.link(camera)
    bpy.context.scene.camera = camera
    bpy.ops.wm.save_as_mainfile(filepath=str(PROJECT))


def turn(session: dict, text: str, meanwhile=lambda session: None, seconds: float = TURN_SECONDS) -> list:
    """Sends one message, pumps the main thread until its turn has ended, and returns the items it added."""
    from loopcut import agent, mainthread
    first, start = len(session["items"]), time.monotonic()
    if not agent.send(text):
        raise RuntimeError(f"agent.send refused: {session['items'][first:]}")
    while session["busy"]:
        mainthread._pump()
        meanwhile(session)
        if time.monotonic() - start > seconds:
            agent.stop()
            raise TimeoutError(f"no end of the turn after {seconds:.0f} s; items: {session['items'][first:]}")
        time.sleep(0.02)
    items = session["items"][first:]
    print(f"--- {time.monotonic() - start:.0f} s, {session.get('turn_outcome')}: {text[:70]}")
    for item in items:
        shown = item.get("summary") or item.get("text") or ""
        print(f"    {item['kind']:9} {item.get('name', '')} {item.get('status', '')} {str(shown)[:200]!r}")
        if item.get("status") == "failed":
            print("      ", str(item.get("output"))[:500])
    return items


def said(items: list) -> str:
    return " ".join(item["text"] for item in items if item["kind"] == "assistant")


def tools_used(items: list) -> list:
    return [item["name"] for item in items if item["kind"] == "tool"]


def run() -> None:
    from loopcut import agent, state, workspace
    session = state.reset()
    on_disk = hashlib.sha256(PROJECT.read_bytes()).hexdigest()
    moved = []

    def user_edits(session):
        """Once Claude's first command runs: the user moves the Barrel."""
        if not moved and any(i["kind"] == "tool" and i["name"] == "shell" for i in session["items"]):
            bpy.data.objects["Barrel"].location.y = 2.0
            moved.append(time.monotonic())
    items = turn(session, BUILD, user_edits)
    ws = workspace.folder(session["id"]).resolve()
    ring = bpy.data.objects.get("Ring")
    verdict("build: completed", session.get("turn_outcome") == "completed", session.get("turn_outcome"))
    verdict("build: in Claude's own shell, applied with apply_build", "shell" in tools_used(items) and "apply_build" in tools_used(items), tools_used(items))
    verdict("build: Ring is in the open scene, gold, on the Chest", ring is not None and [m.name for m in ring.data.materials] == ["Gold"]
            and abs(ring.location.x + 1.0) < 0.05 and 0.95 < ring.location.z < 1.3, ring and (tuple(ring.location), [m.name for m in ring.data.materials]))
    verdict("build: the user's edit made meanwhile was kept", moved and abs(bpy.data.objects["Barrel"].location.y - 2.0) < 1e-6,
            tuple(bpy.data.objects["Barrel"].location))
    verdict("build: nothing else in the scene", sorted(o.name for o in bpy.data.objects) == ["Barrel", "Camera", "Chest", "Ring"],
            sorted(o.name for o in bpy.data.objects))
    first = next(m["loopcut_claude"] for m in session["messages"] if m.get("loopcut_claude"))
    height = ring.location.z if ring else 0.0

    items = turn(session, LIVE)
    halo = bpy.data.objects.get("Halo")
    verdict("live: Halo is Ring, 0.5 m higher", halo is not None and bpy.data.objects.get("Ring") is None
            and abs(halo.location.z - height - 0.5) < 1e-3, halo and halo.location.z)
    verdict("live: through run_python, not a rebuild", "run_python" in tools_used(items) and "apply_build" not in tools_used(items), tools_used(items))
    verdict("live: the chat went on in the same session", "marmalade" in said(items).lower(), said(items))
    verdict("live: no change is put down to the user that they did not make", "by the user, not you" not in
            json.dumps([m for m in session["messages"] if m.get("loopcut_claude")][-1]["content"]))
    second = [m["loopcut_claude"] for m in session["messages"] if m.get("loopcut_claude")][-1]
    verdict("live: same session id, a later entry", second["session"] == first["session"] and second["at"] != first["at"], (first, second))

    pids = []

    def stop(session):
        running = [i for i in session["items"] if i["kind"] == "tool" and i.get("status") == "running"]
        if running and not pids:
            pids.append(time.monotonic())
        elif pids and session.get("turn") and time.monotonic() - pids[0] > 3 and not session["turn"].cancel.is_set():
            pids.append(time.monotonic())
            agent.stop()
    items = turn(session, LONG, stop)
    cards = [(i["status"], i.get("output")) for i in items if i["kind"] == "tool"]
    verdict("stop: the command's card says so", cards == [("failed", "Stopped.")], cards)
    verdict("stop: the turn ended at once", session.get("turn_outcome") in ("stopped", "cancelled") and len(pids) == 2
            and time.monotonic() - pids[1] < 20, (session.get("turn_outcome"), time.monotonic() - pids[-1] if pids else None))
    items = turn(session, AFTER)
    verdict("stop: the next message still knows the chat", "halo" in said(items).lower() and "ring" in said(items).lower(), said(items))

    verdict("the user's file on disk is untouched", hashlib.sha256(PROJECT.read_bytes()).hexdigest() == on_disk)
    logs = "\n".join(p.read_text(encoding="utf-8") for p in (ws / ".loopcut" / "claude").glob("turn-*.jsonl"))
    verdict("the logs hold no account, no token", logs and "@" not in "".join(
        line for line in logs.splitlines() if '"control_response"' in line) and "sk-ant" not in logs and "accessToken" not in logs, f"{len(logs)} chars")
    verdict("usage was counted", session["usage"]["input"] > 0 and session["usage"]["output"] > 0, session["usage"])
    (ROOT / "session.json").write_text(json.dumps({k: session[k] for k in ("items", "messages")}, default=str, indent=1), encoding="utf-8")


def main() -> None:
    code = 1
    try:
        checkout.use()
        gpu.init()  # Claude looks at the scene with capture_viewport, which -b has no GPU for by itself.
        environment()
        make_project()
        print(f"Claude Code check in {ROOT}, model {MODEL}", flush=True)
        run()
        code = 0 if all(ok for _, ok in RESULTS) else 1
    except Exception:
        traceback.print_exc()
    print(f"{sum(ok for _, ok in RESULTS)} of {len(RESULTS)} checks passed", flush=True)
    sys.stdout.flush()
    os._exit(code)


main()
