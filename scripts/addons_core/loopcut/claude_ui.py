"""The "Claude Code" provider in Blender: one button that finds Claude Code, installs it when it is missing, opens its own
sign-in and makes it Loopcut's model, on the preferences page (settings.py), in the setup (onboarding.py) and in the
panel. claude_code.py does the work, on a worker thread; whatever touches bpy goes through mainthread.

Wording: the buttons name Claude Code, not a sign-in of Loopcut's: the account, its page and its sign-in are Claude
Code's own, and stay after Loopcut is gone. An install is always named before the button that starts it.
"""

import threading

import bpy

from . import claude_code, config, mainthread

# stage: idle | installing | signing_in | checking, what a connect the user started is doing now.
# usable: None until Claude Code was looked for in this session, then whether a turn can run on it.
_state = {"stage": "idle", "error": "", "link": "", "code_sent": False, "looking": False, "usable": None, "found": None,
          "account": {}, "models": []}
_cancel = threading.Event()
_sign_in: claude_code.SignIn | None = None
METHODS = (("claudeai", "Claude subscription", "Pro, Max, Team or Enterprise: chats use the plan's own usage"),
           ("console", "Anthropic Console", "Pay per use, billed to your Anthropic API account"),
           ("sso", "Single sign-on", "Your organization's sign-in"))
UNREADABLE = ("Claude Code is signed in by its settings file, which Loopcut does not read. Sign in with an account here, "
              "or set the same variables in your environment.")


def _set(**values) -> None:
    _state.update(values)
    mainthread.request_redraw()


# ------------------------------------------------------------------ what is known

def usable() -> bool | None:
    return _state["usable"]


def is_ready() -> bool:
    return _state["usable"] is True


def is_installed() -> bool:
    return _state["found"] is not None


def busy() -> bool:
    """A connect is running, or the first look on this computer is."""
    return _state["stage"] != "idle" or _state["looking"]


def status() -> dict:
    """For the panel and the setup: {status: idle | installing | waiting | checking | error, error, url, code_sent}."""
    stage = _state["stage"]
    return {"status": {"signing_in": "waiting"}.get(stage, stage) if stage != "idle" else "error" if _state["error"] else "idle",
            "error": _state["error"], "url": _state["link"], "code_sent": _state["code_sent"]}


def account_line() -> str:
    if _state["usable"]:
        return claude_code.account_line(_state["account"]) if _state["account"] else "Signed in"
    return "Not signed in" if _state["found"] else "Not on this computer yet"


def models() -> list[dict]:
    """claude_app.models_of's rows, once Claude Code was asked."""
    return _state["models"]


def model_row(model: str) -> dict:
    """Its row in that list, by id or by the full name behind one ("claude-opus-5-6" is listed as "opus")."""
    rows = _state["models"]
    return next((row for row in rows if row["id"] == model),
                next((row for row in rows if row["resolved"] == model and row["id"] != config.CLAUDE_CODE_OWN), {}))


def settle_model(prefs) -> None:
    """Main thread: an account that has no Opus 5.6 starts on Claude Code's own default instead."""
    if prefs.model == config.CLAUDE_CODE_MODEL and models() and not model_row(prefs.model):
        prefs.model = config.CLAUDE_CODE_OWN


def model_name(model: str) -> str:
    """The model's own name: "default" is shown as the model it stands for."""
    row = model_row(model)
    if row and model == config.CLAUDE_CODE_OWN:
        return next((other["label"] for other in _state["models"]
                     if other["id"] != config.CLAUDE_CODE_OWN and other["resolved"] == row["resolved"]), "")
    if row or not model.startswith("claude-"):
        return row.get("label") or ("" if model == config.CLAUDE_CODE_OWN else model)
    family, *version = model.removeprefix("claude-").split("-")  # Not asked yet: "claude-opus-5-6" is Opus 5.6.
    return f"{family.title()} {'.'.join(part for part in version if len(part) < 3)}".strip()


# ------------------------------------------------------------------ looking for it

def request_check(once: bool = False) -> None:
    """Any thread: look for Claude Code and its sign-in again, on a worker; once: only if nobody looked yet."""
    if _state["looking"] or _state["stage"] != "idle" or once and _state["usable"] is not None or bpy.app.background:
        return
    _state["looking"] = True
    threading.Thread(target=_look, name="loopcut-claude-check", daemon=True).start()


def _look() -> None:
    from . import llm
    found = {"usable": False, "found": None, "account": {}}
    try:
        found["found"] = claude_code.installed()
        found = _inspect(found["found"])
    except (llm.LLMError, llm.Cancelled) as ex:  # It is there, and did not answer (too old, say).
        found["error"] = str(ex)
    except Exception:  # The worker must always report back.
        import traceback
        traceback.print_exc()
    mainthread.run_on_main(lambda: _looked(found))


def _inspect(claude) -> dict:
    """Worker: what a turn would find. The models come from Claude Code itself; asking uses none of the plan."""
    if claude is None:
        return {"usable": False, "found": None, "account": {}}
    account = claude_code.auth_status(claude)
    if not account.get("loggedIn"):
        return {"usable": False, "found": claude, "account": {}}
    from . import claude_app
    checked = claude_app.check(claude, _cancel.is_set)
    return {"usable": checked["signed_in"], "found": claude, "account": account,
            **({"models": checked["models"]} if checked["models"] else {}),
            **({} if checked["signed_in"] else {"error": UNREADABLE})}


def _looked(found: dict) -> None:
    """Main thread."""
    _state["looking"] = False
    if _state["stage"] == "idle":  # Else a connect started meanwhile, and it knows better.
        _set(**found)
        _config_changed()


def _config_changed() -> None:
    from . import settings
    prefs = settings.preferences()
    if prefs is not None and prefs.provider == "CLAUDE_CODE":
        settle_model(prefs)
        settings.config_changed()


# ------------------------------------------------------------------ connecting

def connect(method: str = "claudeai", another: bool = False) -> bool:
    """Main thread: install when missing, sign in when signed out (or another account is wanted), then use it."""
    if _state["stage"] != "idle":
        return False
    _cancel.clear()
    _state.update(stage="checking", error="", link="", code_sent=False)
    threading.Thread(target=_run_connect, args=(method, another), name="loopcut-claude-connect", daemon=True).start()
    mainthread.request_redraw()
    return True


def _run_connect(method: str, another: bool) -> None:
    global _sign_in
    from . import llm, telemetry
    found, error, code = {}, "", ""
    try:
        claude = claude_code.installed()
        if claude is None:
            _set(stage="installing")
            claude = claude_code.install(_cancel.is_set)
        if another or not claude_code.auth_status(claude).get("loggedIn"):
            _sign_in = claude_code.SignIn(claude, method, lambda url: _set(link=url), _cancel.is_set)
            _set(stage="signing_in", found=claude)
            _sign_in.run()
        _set(stage="checking", link="")
        found = _inspect(claude)
        error, code = found.pop("error", ""), "" if found["usable"] else "claude_signed_out"
        if not found["usable"] and not error:
            error = "Claude Code is not signed in. Try again."
    except claude_code.ClaudeCodeError as ex:
        error, code = "" if ex.code == "cancelled" else str(ex), "claude_" + ex.code
    except llm.Cancelled:
        code = "claude_cancelled"
    except Exception as ex:  # The worker must always report back.
        import traceback
        traceback.print_exc()
        error, code = str(ex) if isinstance(ex, llm.LLMError) else "Claude Code could not be set up.", "claude_internal"
    finally:
        _sign_in = None
    if not _cancel.is_set():
        telemetry.setup_step("own_key", "own_key", not code, code or "claude_ready")
    mainthread.run_on_main(lambda: _connected(found, error))


def _connected(found: dict, error: str) -> None:
    """Main thread, after a connect: ready, Claude Code becomes the provider."""
    from . import settings
    cancelled = _cancel.is_set()
    _set(stage="idle", link="", code_sent=False, error="" if cancelled else error, **found)
    if cancelled or not found.get("usable"):
        _config_changed()
        return
    prefs = settings.preferences()
    if prefs is not None and prefs.provider != "CLAUDE_CODE":
        prefs.provider = "CLAUDE_CODE"  # settings._provider_changed sets its URL and model.
    _config_changed()
    try:
        bpy.ops.wm.save_userpref()
    except RuntimeError as ex:
        print(f"Loopcut: could not save preferences after connecting Claude Code: {ex}")


def cancel() -> None:
    _cancel.set()


def paste_code(text: str) -> str:
    """Main thread: hand the browser page's code to Claude Code's sign-in; what went wrong, or ""."""
    signing = _sign_in
    if signing is None or _state["stage"] != "signing_in":
        return "No Claude Code sign-in is waiting for a code"
    if not claude_code.clean_code(text):
        return "Copy the code from the sign-in page first"
    if not signing.send_code(text):
        return "The code was already sent" if signing.code_sent else "Claude Code did not take the code. Sign in again"
    _set(code_sent=True)
    return ""


def _run_sign_out() -> None:
    error = ""
    try:
        claude = claude_code.installed()
        if claude is not None:
            claude_code.sign_out(claude)
    except claude_code.ClaudeCodeError as ex:
        error = str(ex)
    found = {} if error else {"usable": False, "account": {}, "models": []}
    mainthread.run_on_main(lambda: (_set(error=error, **found), _config_changed()))


# ------------------------------------------------------------------ operators

class LOOPCUT_OT_claude_connect(bpy.types.Operator):
    """Run Loopcut on your own Claude account, through Claude Code on this computer"""
    bl_idname = "loopcut.claude_connect"
    bl_label = "Set up Claude Code"
    bl_options = {"INTERNAL"}

    method: bpy.props.EnumProperty(items=METHODS, default="claudeai", options={"SKIP_SAVE"})
    another: bpy.props.BoolProperty(default=False, options={"SKIP_SAVE"})

    def execute(self, context):
        return {"FINISHED"} if connect(self.method, self.another) else {"CANCELLED"}


class LOOPCUT_OT_claude_cancel(bpy.types.Operator):
    """Stop setting up Claude Code."""
    bl_idname = "loopcut.claude_cancel"
    bl_label = "Cancel"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        cancel()
        return {"FINISHED"}


class LOOPCUT_OT_claude_copy_link(bpy.types.Operator):
    """Copy Claude Code's sign-in link, for when the browser did not open"""
    bl_idname = "loopcut.claude_copy_link"
    bl_label = "Copy Link"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        if not _state["link"]:
            return {"CANCELLED"}
        context.window_manager.clipboard = _state["link"]
        self.report({"INFO"}, "Sign-in link copied")
        return {"FINISHED"}


class LOOPCUT_OT_claude_paste_code(bpy.types.Operator):
    """Only if the sign-in page shows a code: copy it there, then press this to give it to Claude Code"""
    bl_idname = "loopcut.claude_paste_code"
    bl_label = "Paste Code"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        problem = paste_code(context.window_manager.clipboard)
        if problem:
            self.report({"WARNING"}, problem)
            return {"CANCELLED"}
        return {"FINISHED"}


class LOOPCUT_OT_claude_check(bpy.types.Operator):
    """Look for Claude Code, its sign-in and its models again"""
    bl_idname = "loopcut.claude_check"
    bl_label = "Check Again"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        _state["error"] = ""
        request_check()
        return {"FINISHED"}


class LOOPCUT_OT_claude_sign_out(bpy.types.Operator):
    """Sign Claude Code out on this computer"""
    bl_idname = "loopcut.claude_sign_out"
    bl_label = "Sign Claude Code out?"
    bl_options = {"INTERNAL"}

    def invoke(self, context, event):
        try:
            return context.window_manager.invoke_props_dialog(self, width=400, confirm_text="Sign out")
        except TypeError:  # Blender before 4.1 has no confirm_text.
            return context.window_manager.invoke_props_dialog(self, width=400)

    def draw(self, context):
        column = self.layout.column(align=True)
        column.label(text="Claude Code is signed out everywhere on this computer,")
        column.label(text="in your terminal and other apps too.")

    def execute(self, context):
        threading.Thread(target=_run_sign_out, name="loopcut-claude-sign-out", daemon=True).start()
        return {"FINISHED"}


# ------------------------------------------------------------------ the preferences page

INTRO = ("Loopcut runs on your own Claude account through Claude Code, Anthropic's coding agent. Your sign-in stays with "
         "Claude Code; Loopcut never sees it.")
INSTALLS = "Claude Code is not on this computer. Loopcut runs Anthropic's installer (claude.ai), then opens its sign-in."


def draw(column, prefs=None) -> None:
    """The Claude Code block: install, sign-in, the account and the model."""
    from . import settings
    request_check(once=True)
    now = status()
    if now["status"] == "installing":
        column.label(text="Installing Claude Code from claude.ai…", icon="IMPORT")
        column.operator("loopcut.claude_cancel", text="Cancel")
        return
    if now["status"] == "waiting":
        column.label(text="Checking the code…" if now["code_sent"] else "Finish signing in to Claude Code in your browser", icon="URL")
        row = column.row(align=True)
        if now["url"]:
            row.operator("loopcut.claude_copy_link", text="Copy Link")
            if not now["code_sent"]:
                row.operator("loopcut.claude_paste_code", text="Paste Code")
        row.operator("loopcut.claude_cancel", text="Cancel")
        column.label(text="Browser did not open? Copy Link. The page shows a code? Copy it, then Paste Code.")
        return
    if now["status"] == "checking" or _state["looking"] and not is_ready():
        column.label(text="Looking for Claude Code…", icon="TIME")
        return
    if is_ready():
        column.label(text=account_line(), icon="CHECKMARK")
        row = column.row(align=True)
        row.label(text=f"Claude Code {_state['found'].version} on this computer")
        row.operator("loopcut.claude_check", text="", icon="FILE_REFRESH")
        row = column.row(align=True)
        if prefs is not None and prefs.provider != "CLAUDE_CODE":
            row.operator("loopcut.claude_connect", text="Use Claude Code")
        row.operator("loopcut.claude_connect", text="Use another account").another = True
        row.operator("loopcut.claude_sign_out", text="Sign out")
    else:
        for n, line in enumerate(settings.wrap(INTRO if is_installed() else INSTALLS, 80)):
            column.label(text=line, icon="INFO" if n == 0 else "BLANK1")
        column.operator("loopcut.claude_connect", text="Sign in to Claude Code" if is_installed() else "Install and sign in",
                        icon="USER")
        if is_installed():
            row = column.row(align=True)
            row.label(text="Or sign in with")
            for method, label, _ in METHODS[1:]:
                row.operator("loopcut.claude_connect", text=label).method = method
    if now["error"]:
        for n, line in enumerate(settings.wrap(now["error"], 80)):
            column.label(text=line, icon="ERROR" if n == 0 else "BLANK1")
        column.operator("loopcut.claude_check")
    if prefs is not None and prefs.provider == "CLAUDE_CODE" and is_ready():
        row = column.row(align=True)
        row.label(text="Model")
        row.menu("LOOPCUT_MT_models", text=settings.claude_model_text(prefs.model), icon="DOWNARROW_HLT")


_CLASSES = (LOOPCUT_OT_claude_connect, LOOPCUT_OT_claude_cancel, LOOPCUT_OT_claude_copy_link, LOOPCUT_OT_claude_paste_code,
            LOOPCUT_OT_claude_check, LOOPCUT_OT_claude_sign_out)


def _first_look():
    """Timer: once preferences are readable, an install that runs on Claude Code learns its models and account."""
    from . import settings
    prefs = settings.preferences()
    if prefs is not None and prefs.provider == "CLAUDE_CODE":
        request_check(once=True)
    return None


def register() -> None:
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    if not bpy.app.background and not bpy.app.timers.is_registered(_first_look):
        bpy.app.timers.register(_first_look, first_interval=1.0, persistent=True)


def unregister() -> None:
    _cancel.set()
    if bpy.app.timers.is_registered(_first_look):
        bpy.app.timers.unregister(_first_look)
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
