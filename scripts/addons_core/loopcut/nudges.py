"""Conversion cards: what Loopcut's account adds, said at the moment it matters, and no more often than that.

The cards here:
- locked_tool (M1): the user asked for what a live cloud tool does and the tool is locked (signed out, no
  credits, wrong plan). The model calls loopcut_cloud.offer_tool; the add-on draws the card, never the model.
- chatgpt (M2): the ChatGPT plan stopped (usage limit, or an account that can't share its plan); carry on
  with Loopcut's models. Blocking, so never capped.
- trial (M3) and low_credits (M5): noticed on a manifest refresh, shown at the end of the next turn.

Rules that bind every card:
- Purchase cards show only while the server sells (config.billing_open()).
- A tool that No generation or Private mode blocks is never offered (cloud.locked_tools leaves it out).
- Soft cards (trial, low_credits) wait for the end of a turn, so never interrupt a running one or come before
  the first reply. At most one soft card a day; "Not now" puts that kind off for a week; the ⚙ menu's
  "Tips about Loopcut tools" switches all of them off. Blocking cards and receipts are not tips.
- locked_tool: once per tool per conversation and at most 3 a week.
State lives in <data root>/nudges.json: timestamps and keys only, never content.
"""

import json
import math
import re
import threading
import time
from datetime import datetime, timezone

from . import config, state

DAY = 24 * 3600
WEEK = 7 * DAY
LOCKED_PER_WEEK = 3
SOFT = ("trial", "low_credits")       # Waits for the end of a turn; one a day; the tips switch silences it.
LOW_FLOOR = 25                        # Trial and pack balances: warn below this many credits.
LOW_SHARE = 0.2                       # Monthly balances: warn below this share of the monthly grant.
TRIAL_WINDOW = 2 * DAY                # The trial card only for a grant this recent (onboarding.CLAIM_WINDOW,
                                      # the server's cutoff for credits.trial).
DISMISSED = "Not now. This waits a week."  # What a card says once "Not now" was clicked.
CHATGPT_CODES = ("subscription_sharing_usage_limit_exceeded", "subscription_sharing_user_not_eligible")

_lock = threading.Lock()
_pending: list[tuple[dict, str, str]] = []  # (card, kind, key) noticed during a refresh, for the next turn's end.


def dollars(credits) -> str:
    """1 credit = $0.01; credits are always shown beside dollars."""
    return f"${credits / 100:,.2f}"


# --- Storage ------------------------------------------------------------------------------------------------

def _path():
    from . import checkpoints
    return checkpoints.data_root() / "nudges.json"


def _load() -> dict:
    data = {"shown": {}, "once": [], "snoozed": {}, "tips_off": False}
    try:
        loaded = json.loads(_path().read_text(encoding="utf-8"))
    except Exception:  # Missing, unreadable, or no data folder yet (bpy not ready): start from nothing.
        return data
    if isinstance(loaded, dict):
        if isinstance(loaded.get("shown"), dict):
            data["shown"] = {k: [t for t in v if isinstance(t, (int, float))]
                             for k, v in loaded["shown"].items() if isinstance(v, list)}
        if isinstance(loaded.get("once"), list):
            data["once"] = [k for k in loaded["once"] if isinstance(k, str)][-200:]
        if isinstance(loaded.get("snoozed"), dict):
            data["snoozed"] = {k: v for k, v in loaded["snoozed"].items() if isinstance(v, (int, float))}
        data["tips_off"] = loaded.get("tips_off") is True
    return data


def _save(data: dict) -> None:
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        temporary.replace(path)
    except Exception as ex:  # The limits are a courtesy; never a reason for a draw or a turn to fail.
        print(f"Loopcut: could not save card limits: {ex!r}")


def tips_off() -> bool:
    with _lock:
        return _load()["tips_off"]


def set_tips_off(value: bool) -> None:
    with _lock:
        data = _load()
        data["tips_off"] = bool(value)
        _save(data)


def snooze(kind: str, now: float | None = None) -> None:
    """"Not now": this kind of card waits a week."""
    with _lock:
        data = _load()
        data["snoozed"][kind] = (now or time.time()) + WEEK
        _save(data)


def may_show(kind: str, key: str = "", now: float | None = None) -> bool:
    now = now or time.time()
    with _lock:
        data = _load()
    if data["snoozed"].get(kind, 0) > now:
        return False
    if kind in SOFT:
        if data["tips_off"] or f"{kind}:{key}" in data["once"]:
            return False
        recent = [t for k in SOFT for t in data["shown"].get(k, []) if now - t < DAY]
        return not recent
    if kind == "locked_tool":
        if data["tips_off"]:
            return False
        return len([t for t in data["shown"].get(kind, []) if now - t < WEEK]) < LOCKED_PER_WEEK
    return True


def mark_shown(kind: str, key: str = "", now: float | None = None) -> None:
    now = now or time.time()
    with _lock:
        data = _load()
        data["shown"][kind] = [t for t in data["shown"].get(kind, []) if now - t < WEEK] + [now]
        if kind in SOFT and key:
            data["once"] = (data["once"] + [f"{kind}:{key}"])[-200:]
        _save(data)


# --- Cards --------------------------------------------------------------------------------------------------

def _action(label: str, do: str, arg: str = "", when: str = "") -> dict:
    """do: sign_in_loopcut | sign_in_chatgpt | connect_claude | retry_turn | web (arg: URL) | continue_loopcut | manage_chatgpt | retry_chatgpt |
    own_key | vendor_keys | prompt (arg: text for the input) | dismiss. when: "" | loopcut_in | loopcut_out (drawn only
    then, so a card answers a sign-in that happens while it shows)."""
    return {"label": label, "do": do, "arg": arg, "when": when}


def _not_now() -> dict:
    return _action("Not now", "dismiss")


def locked_tool_card(tool: dict, balance=None) -> dict:
    """A cloud.locked_tools() row, including client_version with optional min_app_version."""
    title, why, cost = tool["title"], tool["why"], tool.get("credits")
    if why == "client_version":
        return state.item_offer("locked_tool", _version_need(tool), "Update now to use this tool.",
                                [_action("Update now", "web", "https://loopcut.org/download"), _not_now()])
    price = f"This uses about {cost:g} credits ({dollars(cost)})." if isinstance(cost, (int, float)) and cost else ""
    own_key = [_action("Use my own key", "vendor_keys")] if tool.get("own_key") else []
    if why == "sign_in":
        return state.item_offer("locked_tool", f"{title} needs a free Loopcut account",
                                " ".join(filter(None, ["New accounts get trial credits.", price])),
                                [_action("Create free account", "sign_in_loopcut", when="loopcut_out")]
                                + own_key + [_not_now()])
    if why == "plan":
        return state.item_offer("locked_tool", f"{title} needs a paid plan", "The Pro and Max plans include it.",
                                [_action("See plans ↗", "web", config.pricing_url("locked_tool", "pro")), _not_now()])
    have = f" You have {balance:g}." if isinstance(balance, (int, float)) else ""
    return state.item_offer("locked_tool", f"Not enough credits for {title}", (price + have).strip(),
                            [_action("Get credits ↗", "web", config.credits_url("locked_tool")),
                             _action("See plans ↗", "web", config.pricing_url("locked_tool", "pro"))]
                            + own_key + [_not_now()])


def _version_need(tool: dict) -> str:
    version = tool.get("min_app_version")
    valid = isinstance(version, str) and len(version) <= 20 and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
    need = f"Loopcut {version}" if valid else "a newer Loopcut version"
    return f"{tool['title']} needs {need}"


def model_note(tool: dict, balance=None) -> str:
    """What a locked tool needs, as a plain fact the model can say as it is, as a paid call's refusal says it: "Image
    to 3D needs about 80 credits; you have 15." balance: the account's, in offer_tool's result only; offer_schema
    says the price alone. rel019-lowcredit: "Locked … Image to 3D" became "photo-to-3D isn't available in this
    session", right after the free Try it had made a model from a photo."""
    why, credits = tool.get("why"), tool.get("credits")
    if why == "client_version":
        return _version_need(tool) + "; update now."
    if why == "credits" and type(credits) is int and credits > 0:
        have = (f"; you have {math.floor(balance):,}" if type(balance) in (int, float) and math.isfinite(balance)
                and balance >= 0 else "")
        return f"{tool['title']} needs about {credits:,} credits{have}."
    need = {"sign_in": "a free Loopcut account", "plan": "a paid Loopcut plan"}.get(why, "Loopcut credits")
    return f"{tool['title']} needs {need}."


def offer_locked(session: dict, tool: dict, balance=None) -> str:
    """Main thread. Shows the M1 card unless this conversation already had it or the week's cap is used.
    Returns the tool result for the model. On the free plan of the credits arm (0.2.19) a tool locked for credits
    gets the out-of-credits pop-up instead (credits_item): its Get credits led to a page that plan cannot buy on.
    The card or pop-up and a refusal's pop-up (agent._Consent._paywall) never both show for a tool in one turn."""
    offered = session.setdefault("offered_tools", [])
    note = model_note(tool, balance)
    version_locked = tool["why"] == "client_version"
    key = f"{tool['name']}:client_version:{tool.get('min_app_version')}" if version_locked else tool["name"]
    turn = session.get("turn")
    this_turn = not version_locked and tool["name"] in (getattr(turn, "credit_offers", None) or ())
    if key in offered or this_turn or (not version_locked and not may_show("locked_tool")):
        return f"Not shown again. {note} Say so in one sentence and carry on with what you can do."
    item = credits_item(tool, balance) if tool["why"] == "credits" else None
    if item is not None:
        from . import chat_credits
        if not chat_credits.show_tool_item(session, turn, item, tool["name"]):  # This turn's pop-up is up already.
            return f"Not shown again. {note} Say so in one sentence and carry on with what you can do."
    else:
        session["items"].append(locked_tool_card(tool, balance))
        if not version_locked and isinstance(getattr(turn, "credit_offers", None), set):
            turn.credit_offers.add(tool["name"])
    offered.append(key)
    if not version_locked:
        mark_shown("locked_tool")
    return (f"The user now sees a card with the way to unlock it. {note} Mention it in one short sentence; "
            "do not repeat the card or push it.")


def credits_item(tool: dict, balance=None) -> dict | None:
    """The free credits-arm plan's locked card for credits: the out-of-credits pop-up's item (chat_credits.tool_item)
    with Get Pro on the plans page and when free credits come back, its links marked locked_tool. None for any other
    account (Pro and Max keep this card's Get credits; other arms and older servers see 0.2.18's card)."""
    from . import chat_credits
    try:
        account, signed_in = chat_credits._account()
    except Exception:  # A runtime half way through starting: the card as before.
        return None
    if (chat_credits.billing({"account": account}, signed_in) != chat_credits.CREDITS
            or chat_credits.plan_of(account) in ("pro", "max")):
        return None
    return chat_credits.tool_item(tool["title"], tool.get("credits"), balance, account, reason="locked_tool")


def _loopcut_price() -> str:
    """What carrying a chat on with Loopcut's models costs this account, as one line."""
    from . import chat_credits
    return ("Loopcut's AI can carry on from your credits." if chat_credits.active()
            else "Loopcut's Fast model is free with an account.")


def chatgpt_card(code: str) -> dict | None:
    """M2: the ChatGPT plan stopped this turn. Loopcut's models can carry the same conversation on: that is each
    card's first, primary button (or the sign-in that leads to it); anything else comes after it."""
    keep_going = [_action("Continue on Loopcut Fast", "continue_loopcut", when="loopcut_in"),
                  _action("Sign in to Loopcut (free)", "sign_in_loopcut", when="loopcut_out")]
    if code == "subscription_sharing_usage_limit_exceeded":
        # The limit may be the plan's own or one on Loopcut as an app, and names no reset, so the text promises none.
        # Retrying ChatGPT is the second choice, after carrying on here.
        return state.item_offer(
            "chatgpt", "ChatGPT paused requests from Loopcut",
            "A usage limit for your plan or for Loopcut as an app; ChatGPT may still show usage left. "
            + _loopcut_price(),
            keep_going + [_action(RETRY_LABEL, "retry_chatgpt"), _action("Manage ChatGPT usage ↗", "manage_chatgpt")])
    if code == "subscription_sharing_user_not_eligible":
        return state.item_offer(
            "chatgpt", "This ChatGPT account can't share its plan",
            f"OpenAI decides that by plan, workspace and country. {_loopcut_price()}",
            keep_going + [_action("Use my own key", "own_key")])
    if code in ("unsupported_country_region_territory", "country_not_supported"):
        return state.item_offer(
            "chatgpt", "ChatGPT is unavailable in this region",
            "Continue this request with Loopcut Fast. From here this chat goes through Loopcut's server.",
            keep_going)
    return None


def claude_card(ex) -> dict | None:
    """The user's Claude Code stopped this turn: what it needs first, then Loopcut's models for the same chat."""
    code = getattr(ex, "code", "")
    keep_going = [_action("Continue on Loopcut Fast", "continue_loopcut", when="loopcut_in"),
                  _action("Sign in to Loopcut (free)", "sign_in_loopcut", when="loopcut_out")]
    if code == "claude_usage_limit":
        reset = chatgpt_reset(ex.details)
        when = f" It resets {state.reset_label(reset)}." if reset else ""
        return state.item_offer("claude", "Your Claude usage limit is reached",
                                f"{str(ex).rstrip('.')}.{when} {_loopcut_price()}",
                                keep_going + [_action("Try again", "retry_turn")])
    if code == "claude_signed_out":
        return state.item_offer("claude", "Claude Code is signed out", "Sign in again to go on with this request.",
                                [_action("Sign in to Claude Code", "connect_claude"), _action("Try again", "retry_turn"), *keep_going])
    if code == "claude_not_installed":
        return state.item_offer("claude", "Claude Code is not on this computer",
                                "Loopcut can install it from Anthropic and open its sign-in.",
                                [_action("Set up Claude Code", "connect_claude"), *keep_going])
    return None


def chatgpt_reset(details: dict) -> str:
    """A supplied reset timestamp, validated before displaying or scheduling it."""
    value = details.get("resets_at") or details.get("reset_at")
    try:
        if type(value) in (int, float):
            return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
        if isinstance(value, str) and value:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            return value
    except (ValueError, OverflowError, OSError):
        pass
    return ""


def combine_limits(session: dict, request: dict, item: dict) -> None:
    """Main thread: one saved limit card for the two ways to resume the same request."""
    from . import agent
    current = agent._turn_items(session, request)
    gone = {id(row) for row in current if (row.get("nudge") == "chatgpt"
            or (row.get("kind") == "limit" and row.get("chatgpt_limit")))}
    session["items"][:] = [row for row in session["items"] if id(row) not in gone]
    if (state.ui.get("allowance_notice") or {}).get("conversation") == session.get("id"):
        state.clear_allowance_notice()
    limit = request.get("loopcut_chatgpt_limit")
    # Rebuilt from the validated reset only: a saved chat may carry a damaged marker, and the card is drawn every frame.
    item["chatgpt_limit"] = {"resets_at": chatgpt_reset(limit) if isinstance(limit, dict) else ""}
    item["text"] = "Your Loopcut credits and ChatGPT plan allowance are used. Your request is saved."
    session["items"].append(item)


_reset_waits = {}  # Session-local, explicit choices only; never restored as automatic retries.


def chatgpt_reset_pending(item: dict) -> bool:
    return id(item) in _reset_waits


def chatgpt_reset_wait(item: dict) -> float:
    try:
        reset = datetime.fromisoformat(item["chatgpt_limit"]["resets_at"].replace("Z", "+00:00"))
        return max(0.0, reset.replace(tzinfo=reset.tzinfo or timezone.utc).timestamp() - time.time())
    except (KeyError, ValueError, TypeError, OverflowError):
        return 0.0


def watch_chatgpt_reset(session: dict, item: dict) -> bool:
    """Handle a click before reset by arming or cancelling one retry. False means try now."""
    if _reset_waits.pop(id(item), None) is not None:
        return True
    if not state.can_resume(session):
        return False
    remaining = chatgpt_reset_wait(item)
    if not remaining:
        return False
    reset_at = time.time() + remaining
    import bpy
    stopped = session["messages"][-1]

    def check():
        if _reset_waits.get(id(item)) is not check:
            return None
        if (state.session() is not session or not state.can_resume(session)
                or session["messages"][-1] is not stopped or item.get("status") == "done"
                or not any(row is item for row in session["items"])):
            _reset_waits.pop(id(item), None)
            return None
        remaining = reset_at - time.time()
        if remaining > 0:
            return min(remaining, 30.0)
        from . import settings
        prefs = settings.preferences()
        _reset_waits.pop(id(item), None)
        if prefs is None or prefs.provider != "LOOPCUT":
            return None
        from .ui import host
        index = next(n for n, row in enumerate(session["items"]) if row is item)
        host._do_action(session, ("limit_chatgpt", index))
        return None

    _reset_waits[id(item)] = check
    bpy.app.timers.register(check, first_interval=max(1.0, min(remaining, 30.0)), persistent=True)
    return True


# --- Retrying the ChatGPT plan after its usage limit -------------------------------------------------------------
# The usage limit (subscription_sharing_usage_limit_exceeded) names no reset time, and OpenAI asks apps not to guess
# one: it may be the plan's own window or a limit on the app. So nothing retries by itself. The card's Retry button
# asks ChatGPT again on this schedule with a one-word readiness check (chatgpt_ready.check, never the saved request
# and its images), and carries the saved request on once the check is answered.
PLAN_RETRY_WAITS = (5 * 60, 10 * 60, 15 * 60, 30 * 60)   # Seconds before each check; the last repeats.
PLAN_RETRY_SPAN = 6 * 3600                                # Then it stops: past a 5-hour usage window.
RETRY_LABEL, RETRY_STOP_LABEL = "Retry ChatGPT automatically", "Stop retrying"
RETRY_NOTE = "Loopcut asks ChatGPT again every few minutes and carries this request on once it answers."
RETRY_GAVE_UP = "ChatGPT still refused after 6 hours of retries. Press Retry again, or check ChatGPT settings, Usage."
RETRY_RESUMED = "ChatGPT answered again. Continuing this request on your ChatGPT plan."
# Readiness codes no wait gets past: the retries end with what the check says.
_RETRY_ENDS = frozenset(("subscription_sharing_user_not_eligible", "invalid_grant", "no_plan_scope",
                         "chatgpt_not_signed_in", "subscription_sharing_invalid_user", "invalid_refresh_token",
                         "unsupported_model", "unsupported_country_region_territory", "country_not_supported"))
_plan_retries: dict = {}  # id(card) -> PlanRetry. Session-local, armed only by a click; never restored.


class PlanRetry:
    """One limit card's retries. step(now), from a main-thread timer, returns the seconds to the next step or None
    when done. probe(model, cancelled) runs on its own thread (chatgpt_ready.check); resume() carries the saved
    request on and says whether it could; on_chatgpt() says whether the ChatGPT plan is still the chosen provider."""

    def __init__(self, session: dict, item: dict, *, probe, resume, on_chatgpt, start, now: float):
        self.session, self.item, self.probe, self.resume, self.on_chatgpt, self.start = (
            session, item, probe, resume, on_chatgpt, start)
        self.stopped = session["messages"][-1]
        self.started, self.attempt, self.next_at = now, 0, now + PLAN_RETRY_WAITS[0]
        self.running, self.result, self.cancelled = False, None, False

    def _gone(self) -> bool:
        session, item = self.session, self.item
        return (self.cancelled or bool(item.get("resolved")) or state.session() is not session
                or not state.can_resume(session) or session["messages"][-1] is not self.stopped
                or not any(row is item for row in session["items"]) or not self.on_chatgpt())

    def _check(self) -> None:  # Its own thread: a network call.
        try:
            self.result = self.probe(self.item.get("model") or config.CHATGPT_PLAN_MODEL, lambda: self.cancelled)
        except Exception as ex:  # A check that broke is one more failed try, never the end of the retries.
            self.result = {"code": f"check_error:{type(ex).__name__}"}
        finally:
            self.running = False

    def end(self, note: str = "") -> None:
        _plan_retries.pop(id(self.item), None)
        self.cancelled = True
        _retry_label(self.item, RETRY_LABEL)
        self.item["note"] = note

    def step(self, now: float) -> float | None:
        if _plan_retries.get(id(self.item)) is not self:
            return None
        if self._gone():
            self.end()
            return None
        if self.running:
            return 2.0
        if self.result is not None:
            code = str(self.result.get("code") or "")
            if code == "ready" and self.session.get("busy"):
                return 2.0  # The chat is busy without a new message: carried on once it is free.
            self.result = None
            if code == "ready":
                self.end()
                if self.resume():
                    self.item["resolved"] = RETRY_RESUMED
                return None
            if code in _RETRY_ENDS:
                from . import chatgpt_ready
                self.end(chatgpt_ready.message(code))
                return None
            self.attempt += 1
            self.next_at = now + PLAN_RETRY_WAITS[min(self.attempt, len(PLAN_RETRY_WAITS) - 1)]
        if now - self.started >= PLAN_RETRY_SPAN:
            self.end(RETRY_GAVE_UP)
            return None
        if now < self.next_at:
            return max(1.0, min(self.next_at - now, 30.0))
        self.running = True
        self.start(self._check)
        return 2.0


def _retry_label(item: dict, label: str) -> None:
    for action in item.get("actions", []):
        if action.get("do") == "retry_chatgpt":
            action["label"] = label


def chatgpt_retry_pending(item: dict) -> bool:
    return id(item) in _plan_retries


def watch_chatgpt_limit(session: dict, item: dict, resume, *, on_chatgpt=None, probe=None, register=None,
                        start=None, now=time.time) -> bool:
    """The limit card's Retry button: arm the retries, or stop them when armed. False: nothing to carry on."""
    current = _plan_retries.get(id(item))
    if current is not None:
        current.end()
        return True
    if not state.can_resume(session) or not session["messages"]:
        return False
    if probe is None:
        from . import chatgpt_ready
        probe = lambda model, cancelled: chatgpt_ready.check(model, cancelled)  # noqa: E731
    if on_chatgpt is None:
        def on_chatgpt():
            from . import settings
            prefs = settings.preferences()
            return prefs is not None and prefs.provider == "CHATGPT"
    if start is None:
        start = lambda work: threading.Thread(target=work, name="loopcut-chatgpt-retry", daemon=True).start()  # noqa: E731
    retry = PlanRetry(session, item, probe=probe, resume=resume, on_chatgpt=on_chatgpt, start=start, now=now())
    _plan_retries[id(item)] = retry
    _retry_label(item, RETRY_STOP_LABEL)
    item["note"] = RETRY_NOTE
    if register is None:
        import bpy
        register = lambda fn, first: bpy.app.timers.register(fn, first_interval=first, persistent=True)  # noqa: E731
    register(lambda: retry.step(now()), max(1.0, min(PLAN_RETRY_WAITS[0], 30.0)))
    return True


TRIAL_CHIPS = {  # Live tool → (chip, the request it writes into the input; nothing runs until the user sends it).
    "sfx": ("Sound effect", "Make a short sound effect that fits this shot."),
    "voice_line": ("Voice line", "Voice a short scratch line of dialogue for my animatic."),
    "image_to_3d": ("Picture to 3D", "Turn a reference picture into a 3D model in this scene."),
    "image_generate": ("Reference image", "Generate a reference image for this scene."),
    "retopology": ("Retopology", "Retopologize the selected mesh."),
    "render": ("Cloud render", "Render this scene on Loopcut's GPUs."),
    "motion_from_text": ("Text to motion", "Animate my character walking forward and waving."),
    "motion_from_video": ("Motion from video", "Capture the movement in my video and put it on my character."),
}
# Chips about the user's own picture or clip: the chip opens the file browser for it, and its request is not sent
# without one. A Picture to 3D chip sent alone had the model pass one of Loopcut's chat previews (0.2.12).
CHIP_NEEDS = {"image_to_3d": "a picture", "motion_from_video": "a video clip"}
# Picture to 3D's second way in, beside it while image_generate is live (owner, 2026-10-25): the user describes the
# thing and Loopcut makes the picture first. Nothing to attach, so no file browser and no CHIP_NEEDS wait; sent, it
# is an ordinary request, each paid step with its own card. BLANK is selected in the input, so typing replaces it.
BLANK = "…"
MAKE_ONE_CHIP = ("No picture? Describe it and Loopcut makes one", f"Make a picture of {BLANK} and turn it into a 3D model.")


def chip_needs(text: str, attachments, references=(), preparing=()) -> str:
    """What a trial chip's request, sent as the chip wrote it, still lacks ("a picture", "a video clip"), or "".
    attachments: this message's; references: the conversation's earlier ones. Only this message's picture counts:
    an earlier one may be a Try it card's sample photo, which the model then took for the user's (2026-10-25), or a
    cloud job's output. An earlier clip counts: clips are only ever the user's own (video_attach). So does one still
    preparing (video_attach.preparing): its sheets are attached once it is ready, and it is not asked for again."""
    for name, need in CHIP_NEEDS.items():
        if text.strip() == TRIAL_CHIPS[name][1]:
            if need == "a video clip":
                found = bool(preparing) or any(a.get("video") for a in [*attachments, *references])
            else:
                found = any(not a.get("video") for a in attachments)
            return "" if found else need
    return ""


# Photo→3D without a picture of the user's own (owner, 2026-10-25): Loopcut offers to make one first. Two paid
# steps, never one approval for both (it surprised a persona that day): the picture runs as any paid call does, and
# the 3D waits for the user's own click on the picture's card (agent.turn_into_3d).
def _about(prices, name) -> str:
    cost = (prices or {}).get(name)
    return f"about {cost:g} credits ({dollars(cost)})" if cost else ""


def generate_first(prices) -> str:
    """The model's line where photo→3D has no picture of the user's: offer to make one first. prices:
    cloud.make_one_prices(); "" when it is None (no picture can be made here). A missing price is left out. Short:
    it ends a refusal, which the model gets cut at 400 characters (cloud._error_message)."""
    if prices is None:
        return ""
    picture, model = _about(prices, "image_generate"), _about(prices, "image_to_3d")
    return ("No picture of theirs? Offer in one line" + (", with both prices," if picture and model else "")
            + " to make one with image_generate" + (f" ({picture})" if picture else "") + " from a short description "
            "(a single object on a plain background, three-quarter view); the user then turns it into 3D with the "
            "picture's Turn it into 3D button" + (f" ({model})" if model else "") + ".")


def make_one_first(prices) -> str:
    """The user's plain equivalent of generate_first, beside "Attach a picture first"; "" when prices is None."""
    if prices is None:
        return ""
    parts = [f"{about} for {what}" for about, what in ((_about(prices, "image_generate"), "the picture"),
                                                      (_about(prices, "image_to_3d"), "the 3D model")) if about]
    return "No picture? Describe it and Loopcut makes one first" + (f": {', then '.join(parts)}." if parts else ".")


def trial_card(amount, live: list[str], prices: dict | None = None) -> dict:
    """M3. live: names of the managed tools the account can run now (already without blocked ones); prices: their
    catalog estimates by name, for the price beside the No picture? chip (a chip's label ends " · <price>")."""
    chips = [_action(TRIAL_CHIPS[name][0], "prompt", TRIAL_CHIPS[name][1]) for name in live if name in TRIAL_CHIPS][:3]
    picture = next((i for i, c in enumerate(chips) if c["arg"] == TRIAL_CHIPS["image_to_3d"][1]), None)
    if picture is not None and "image_generate" in live:
        cost = (prices or {}).get("image_generate")
        price = f" · {cost:g} credits ({dollars(cost)})" if type(cost) is int and cost > 0 else ""
        chips.insert(picture + 1, _action(MAKE_ONE_CHIP[0] + price, "prompt", MAKE_ONE_CHIP[1]))
    text = "Try a cloud tool:" if chips else "They pay for Loopcut's cloud tools as they open."
    return state.item_offer("trial", f"{amount:g} trial credits added ({dollars(amount)})", text,
                            chips + [_action("What credits buy ↗", "web", config.pricing_url("trial"))])


def low_credits_card(balance, monthly, renews: str, top_ups: bool = True) -> dict:
    """M5. top_ups: False for a free account in the credits arm, where buying credits needs a paid plan."""
    if monthly:
        text = f"Your monthly credits renew {renews}." if renews else "Your monthly credits renew each month."
    else:
        text = "The Pro plan adds 2,200 credits every month: $22 of tools for $20."
    actions = [_action("Add credits ↗", "web", config.credits_url("low_credits"))] if top_ups else []
    return state.item_offer("low_credits", f"{balance:,g} credits left ({dollars(balance)})", text,
                            actions + [_action("See plans ↗", "web", config.pricing_url("low_credits", "pro")),
                                       _not_now()])


def _trial_is_news(trial: dict, balance, now: float) -> bool:
    """A recent grant still whole. A fresh profile (a reinstall, a new machine) has no "once" record, so without this
    a long-spent trial showed as news beside a balance of 0 (0.2.19). Unsure means no card: no granted_at, one
    without Z or an offset, or no balance."""
    if type(balance) not in (int, float) or balance < trial["amount"]:
        return False
    text = str(trial.get("granted_at") or "").strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        granted = datetime.fromisoformat(text)
    except ValueError:
        return False
    return granted.tzinfo is not None and now - granted.timestamp() < TRIAL_WINDOW


def observe(manifest: dict, signed_in: bool, live: list[str], now: float | None = None,
            prices: dict | None = None) -> None:
    """After a manifest refresh (any thread): queue the trial and low-credit cards it calls for. prices: the live
    tools' catalog estimates by name (trial_card)."""
    if not signed_in or not config.billing_open():
        return
    credits = (manifest.get("account") or {}).get("credits") or {}
    balance, monthly = credits.get("balance"), credits.get("monthly")
    trial = credits.get("trial")
    # The credits arm's setup already says what the free credits are; after a first paid turn this card would only
    # read as news beside a lower balance (0.2.15).
    credits_arm = (manifest.get("account") or {}).get("billing") == "credits"
    if (not credits_arm and isinstance(trial, dict) and type(trial.get("amount")) in (int, float)
            and trial["amount"] > 0 and _trial_is_news(trial, balance, now or time.time())):
        key = str(trial.get("granted_at") or trial["amount"])
        _queue(trial_card(trial["amount"], live, prices), "trial", key)
    if type(balance) not in (int, float):
        return
    monthly = monthly if type(monthly) in (int, float) and monthly > 0 else 0
    low = balance < monthly * LOW_SHARE if monthly else 0 < balance < LOW_FLOOR
    if low and not credits_arm:  # The arm's chat says it itself, from the replies' balance (agent._warn_low_credits).
        renews = str(credits.get("resets_at") or "")[:10]
        account = manifest.get("account") or {}
        top_ups = not (account.get("billing") == "credits" and account.get("plan") not in ("pro", "max"))
        _queue(low_credits_card(balance, monthly, renews, top_ups), "low_credits", f"{renews or 'balance'}:{monthly}")


def first_time(kind: str, key: str) -> bool:
    """True once per kind and key on this device, then False (kept in nudges.json's once list). Not a soft card:
    no daily cap and no tips switch, for notices that are about the account rather than tips."""
    mark = f"{kind}:{key}"
    with _lock:
        data = _load()
        if mark in data["once"]:
            return False
        data["once"] = (data["once"] + [mark])[-200:]
        _save(data)
    return True


def _queue(card: dict, kind: str, key: str) -> None:
    with _lock:
        if not any(k == kind and q == key for _, k, q in _pending):
            _pending.append((card, kind, key))


def flush(session: dict) -> None:
    """End of a turn (agent thread): show at most one waiting soft card, if the caps allow it now."""
    if not any(item.get("kind") == "assistant" for item in session["items"]):
        return  # Never before the first reply.
    with _lock:
        waiting = list(_pending)
        _pending.clear()
    # The rest are dropped: the next refresh queues again whatever still applies (the balance is still
    # low, the trial is still in the manifest), and "once" keeps a seen card from coming back.
    for card, kind, key in waiting:
        if may_show(kind, key):
            mark_shown(kind, key)
            session["items"].append(card)
            return
