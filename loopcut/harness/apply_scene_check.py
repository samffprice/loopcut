"""apply_build shows what a build made when the build's compositor names its scene, headless, against a real
Blender and the real background Blenders apply_build starts, the way the workspace agent uses it. No model, no network.

    Blender -b --factory-startup --python-exit-code 1 --python loopcut/harness/apply_scene_check.py

Why: a compositor's Render Layers node points at the scene it renders, so appending the node group brings the build's
whole scene along, with every collection the build made under it. Those collections then had a user, so the merge did
not put them in the user's scene: the apply said it created everything and the open scene stayed empty. It happened to
the first long Claude Code build (35 objects and a "Glint glow" compositor, 2026-12-27).
"""

import os
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checkout  # noqa: E402

ROOT = Path(tempfile.mkdtemp(prefix="loopcut-apply-scene-")).resolve()
FAILED = []
BUILD = '''import sys
import bpy
scene = bpy.context.scene
beetle, legs = bpy.data.collections.new("Beetle"), bpy.data.collections.new("Legs")
scene.collection.children.link(beetle)
beetle.children.link(legs)
for name, home in (("Body", beetle), ("Leg", legs), ("Ground", scene.collection)):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
    home.objects.link(bpy.data.objects.new(name, mesh))
glow = bpy.data.node_groups.new("Glint glow", "CompositorNodeTree")
glow.nodes.new("CompositorNodeRLayers").scene = scene
glow.use_fake_user = True
scene.compositing_node_group = glow
bpy.ops.wm.save_as_mainfile(filepath=sys.argv[sys.argv.index("--") + 1], copy=True)
'''


def check(name: str, ok, detail="") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {name}{f': {detail}' if detail != '' else ''}", flush=True)
    if not ok:
        FAILED.append(name)


def run_tool(result):
    return result.then(lambda: False, lambda fn: fn()) if result.then else result


def run() -> None:
    from loopcut import state, workspace
    bpy.ops.wm.read_factory_settings(use_empty=True)
    session = state.session()
    session["mode"] = "workspace"
    session["items"].append(state.item_user("Build a beetle (apply_scene_check)"))
    run_tool(workspace.snapshot_scene())
    ws = workspace.current()
    (ws / "build.py").write_text(BUILD, encoding="utf-8")
    built = run_tool(workspace.run_blender("build.py", "source.blend", [str(ws / "built.blend")]))
    check("the build ran", built.ok and (ws / "built.blend").is_file(), built.text[-200:])
    applied = run_tool(workspace.apply_build("built.blend"))
    print(applied.text, flush=True)
    scene = bpy.context.scene
    shown = sorted(ob.name for ob in scene.objects if ob.visible_get())
    check("everything the build made shows in the open scene", shown == ["Body", "Ground", "Leg"], shown)
    check("its collections are under the open scene, one in the other as built",
          "Beetle" in scene.collection.children
          and [c.name for c in bpy.data.collections["Beetle"].children] == ["Legs"],
          sorted(c.name for c in scene.collection.children_recursive))
    check("the build's copy of the scene is gone", len(bpy.data.scenes) == 1, [s.name for s in bpy.data.scenes])
    nodes = [n for group in bpy.data.node_groups for n in group.nodes if n.bl_idname == "CompositorNodeRLayers"]
    check("the compositor renders the open scene", [n.scene for n in nodes] == [scene], [n.scene and n.scene.name for n in nodes])
    check("the apply reports no problem", applied.ok, applied.text[:300])


def main() -> None:
    for key in [k for k in os.environ if k.startswith("LOOPCUT_")]:
        del os.environ[key]
    (ROOT / "empty.env").write_text("", encoding="utf-8")
    (ROOT / "tmp").mkdir()
    os.environ.update({"LOOPCUT_ENV_FILE": str(ROOT / "empty.env"), "LOOPCUT_DATA_DIR": str(ROOT / "data"),
                       "LOOPCUT_WORKSPACE": "true", "LOOPCUT_ORCHESTRATE": "false"})
    tempfile.tempdir = str(ROOT / "tmp")
    checkout.use()
    try:
        run()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        FAILED.append("the check ran to the end")
    if not FAILED:
        shutil.rmtree(ROOT, ignore_errors=True)
    print(f"APPLY SCENE CHECK FAILED: {FAILED}; files kept in {ROOT}" if FAILED else "APPLY SCENE CHECK OK", flush=True)
    os._exit(1 if FAILED else 0)


main()
