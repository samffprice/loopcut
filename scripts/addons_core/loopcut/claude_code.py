"""Claude Code on this computer: finding it, installing it, and its own sign-in. No bpy here; claude_ui.py draws it
and claude_app.py runs turns with it.

Loopcut drives the unmodified `claude` program, as T3 Code does, and has no Claude sign-in of its own:
  install    Anthropic's own installer (claude.ai/install.sh, install.ps1), and only when no working copy is found;
  sign in    `claude auth login` opens Anthropic's page in the browser and keeps the sign-in where Claude Code keeps
             it. Loopcut shows the link it prints and can hand it the one-time code the page may show; it never reads,
             stores, logs or sends a Claude token, key or password;
  account    `claude auth status --json` says who is signed in and what pays (a plan, Console, an API key, a cloud).
Someone who already uses Claude Code in a terminal is found signed in. No sign-in method is removed: a key or cloud
provider in the environment reaches Claude Code as it would from a terminal (environment()).

Every function that starts a process blocks: call them from a worker thread.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

BINARY_ENV = "LOOPCUT_CLAUDE_BIN"       # A path that wins over every other place (tests, an unusual install).
VERSION_SECONDS = 30
STATUS_SECONDS = 30
INSTALL_SECONDS = 15 * 60
SIGN_IN_SECONDS = 15 * 60
KILL_GRACE = 2.0
POLL = 0.1
INSTALL_URL = "https://claude.ai/install.sh"
INSTALL_URL_WINDOWS = "https://claude.ai/install.ps1"
SIGN_IN_HOSTS = ("claude.ai", "claude.com", "anthropic.com")
SIGN_IN_METHODS = ("claudeai", "console", "sso")    # `claude auth login --<method>`.
CODE_LIMIT = 4096
# What a Claude Code session sets for its own children. Blender started from inside one must not look like its child.
_SESSION_VARIABLES = frozenset(("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_AGENT_SDK_VERSION")) | {
    "CLAUDE_CODE_" + name for name in (
        "ENTRYPOINT", "SSE_PORT", "SESSION_ID", "CHILD_SESSION", "CHILD_NOTES_DIR", "MESSAGING_SOCKET", "MESSAGING_TOKEN",
        "SESSION_ATTENDED", "EXECPATH", "TASK_LIST_ID", "STARTER_READS_FOLDER_SETTINGS", "STARTUP_FAILURE_RESULTS")}
# Claude Code's own sign-in variables, and a cloud's only while its switch is on.
_CLOUDS = {"CLAUDE_CODE_USE_BEDROCK": ("AWS_",), "CLAUDE_CODE_USE_MANTLE": ("AWS_",), "CLAUDE_CODE_USE_ANTHROPIC_AWS": ("AWS_",),
           "CLAUDE_CODE_USE_VERTEX": ("GOOGLE_", "CLOUDSDK_"),
           "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": ("GOOGLE_", "CLOUDSDK_"), "CLAUDE_CODE_USE_FOUNDRY": ("AZURE_",)}
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_URL = re.compile(r"https://[^\s\"'<>]+(?=[\s\"'<>])")  # Whole only once something follows it: output comes in pieces.
_VERSION = re.compile(r"\d+\.\d+\.\d+[\w.+-]*")


class ClaudeCodeError(RuntimeError):
    """code: cancelled | not_installed | install_failed | sign_in_failed | timed_out | not_running"""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Installed:
    command: tuple          # What to run: (claude,) or (node, cli.js).
    version: str


# ------------------------------------------------------------------ finding it

def _home() -> Path:
    return Path.home()


def _extra_folders(environ) -> list[Path]:
    """Where installers put `claude` that a program started from the Dock or the Start menu does not have on its PATH.
    The native installer's folder is one: a running Blender never sees the PATH change it makes."""
    home = _home()
    folders = [home / ".local" / "bin", home / ".claude" / "local", home / ".bun" / "bin", home / ".volta" / "bin",
               home / ".npm-global" / "bin"]
    if os.name == "nt":
        if environ.get("APPDATA"):
            folders.append(Path(environ["APPDATA"]) / "npm")
        if environ.get("LOCALAPPDATA"):
            folders += [Path(environ["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Links", Path(environ["LOCALAPPDATA"]) / "pnpm"]
    else:
        folders += [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    return folders


def search_path(environ=None) -> str:
    """PATH with those folders after it."""
    environ = os.environ if environ is None else environ
    known = [p for p in (environ.get("PATH") or "").split(os.pathsep) if p]
    return os.pathsep.join(known + [str(p) for p in _extra_folders(environ) if str(p) not in known])


def _node(folder: Path, path: str) -> str:
    beside = folder / ("node.exe" if os.name == "nt" else "node")
    return str(beside) if beside.is_file() else shutil.which("node", path=path) or ""


def _launcher_target(launcher: Path, path: str) -> tuple | None:
    """Windows: what a .cmd launcher runs. A batch file is not started itself: cmd.exe reads its arguments again."""
    folder = launcher.parent
    package = folder / "node_modules" / "@anthropic-ai" / "claude-code"
    candidates = [package / "bin" / "claude.exe", package / "cli.js"]
    try:
        text = launcher.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for found in re.findall(r'"([^"\r\n]*@anthropic-ai[^"\r\n]*?\.(?:exe|js))"', text):  # pnpm names its own store.
        candidates.append(Path(re.sub(r"%~dp0\\?|%dp0%\\?", lambda _: str(folder) + os.sep, found)))
    for target in candidates:
        if target.is_file():
            if target.suffix.lower() == ".exe":
                return (str(target),)
            node = _node(folder, path)
            if node:
                return (node, str(target))
    return None


def candidates(environ=None) -> list[tuple]:
    """Every `claude` command found, the best first. The current folder is never searched: Blender's can be a project
    folder that came from someone else."""
    environ = os.environ if environ is None else environ
    override = environ.get(BINARY_ENV)
    if override:
        return [(sys.executable, override) if override.endswith(".py") else (override,)]
    path, found = search_path(environ), []
    for entry in path.split(os.pathsep):
        folder = Path(entry.strip('"'))
        if not folder.is_absolute():
            continue
        for name in ("claude.exe", "claude.cmd") if os.name == "nt" else ("claude",):
            file = folder / name
            try:
                usable = file.is_file() and os.access(file, os.X_OK)
            except OSError:
                continue
            command = None if not usable else _launcher_target(file, path) if name.endswith(".cmd") else (str(file),)
            if command and command not in found:
                found.append(command)
    return found


_versions: dict = {}    # command -> (mtime, version): a copy is asked once until it changes on disk.


def version(command: tuple) -> str:
    """What `claude --version` says, "" when it does not run."""
    try:
        stamp = os.stat(command[-1]).st_mtime_ns
    except OSError:
        return ""
    known = _versions.get(command)
    if known and known[0] == stamp:
        return known[1]
    code, output = _output((*command, "--version"), VERSION_SECONDS)
    found = _VERSION.search(output) if code == 0 else None
    if found:
        _versions[command] = (stamp, found.group())
    return found.group() if found else ""


def installed(environ=None) -> Installed | None:
    """The Claude Code to use: the first copy that runs."""
    for command in candidates(environ):
        found = version(command)
        if found:
            return Installed(command, found)
    return None


# ------------------------------------------------------------------ running it

def environment(environ=None, base: dict | None = None) -> dict:
    """The environment Claude Code starts with. base (the workspace shell's, which has no secrets) plus the user's own
    Claude settings and sign-in; without base, everything but Loopcut's settings and another session's marks. What
    Claude runs from its shell gets none of the sign-in (CLAUDE_CODE_SUBPROCESS_ENV_SCRUB)."""
    environ = os.environ if environ is None else environ
    if base is None:
        env = {k: v for k, v in environ.items() if not k.startswith("LOOPCUT_") and k not in ("PYTHONHOME", "PYTHONPATH")}
    else:
        clouds = tuple(prefix for switch, prefixes in _CLOUDS.items() if environ.get(switch) for prefix in prefixes)
        env = {**base, **{k: v for k, v in environ.items() if k.startswith(("ANTHROPIC_", "CLAUDE_", *clouds))}}
    for name in _SESSION_VARIABLES:
        env.pop(name, None)
    env["PATH"] = search_path(env)
    env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
    env["CLAUDE_AGENT_SDK_CLIENT_APP"] = client_app()
    return env


def client_app() -> str:
    """Who is calling, in the variable Claude Code has for it."""
    try:
        from . import config
        return f"loopcut/{re.sub(r'[^0-9A-Za-z.+-]', '', config.app_version()) or 'dev'}"
    except Exception:  # Outside Blender.
        return "loopcut/dev"


def spawn(command, env: dict, cwd=None, **streams) -> subprocess.Popen:
    """Started without a console window, at the head of its own process group, so end() takes its children too."""
    extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    return subprocess.Popen([str(part) for part in command], cwd=str(cwd or _home()), env=env, **extra, **streams)


def end(process: subprocess.Popen) -> None:
    """Ends a spawned process and everything it started."""
    if os.name == "nt":
        if process.poll() is None:
            taskkill = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "taskkill.exe"
            try:
                subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=15,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                pass
    else:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            deadline = time.monotonic() + KILL_GRACE
            while process.poll() is None and time.monotonic() < deadline:
                time.sleep(POLL)
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass


def _read_all(stream, on_text) -> threading.Thread:
    def read():
        with stream:
            while chunk := stream.read1(4096):
                on_text(chunk.decode("utf-8", "replace"))
    thread = threading.Thread(target=read, name="loopcut-claude-read", daemon=True)
    thread.start()
    return thread


def _run(command, seconds: float, cancelled=lambda: False, on_text=None, stdin=subprocess.DEVNULL, started=None) -> tuple[int, str]:
    """(exit code, all it printed) of one command in the user's home folder."""
    printed = []

    def text(piece):
        printed.append(piece)
        if on_text:
            on_text("".join(printed))
    process = spawn(command, environment(), stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    reader = _read_all(process.stdout, text)
    try:
        if started:
            started(process)
        deadline = time.monotonic() + seconds
        while process.poll() is None:
            if cancelled():
                raise ClaudeCodeError("Cancelled.", "cancelled")
            if time.monotonic() > deadline:
                raise ClaudeCodeError("It took too long and was stopped.", "timed_out")
            time.sleep(POLL)
        reader.join(timeout=KILL_GRACE)
        return process.returncode, _ANSI.sub("", "".join(printed))
    finally:
        end(process)
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass


def _output(command, seconds: float) -> tuple[int, str]:
    """_run for a quick question: (-1, "") when it could not be asked."""
    try:
        return _run(command, seconds)
    except (OSError, ClaudeCodeError):
        return -1, ""


# ------------------------------------------------------------------ installing it

def install_command() -> tuple:
    """Anthropic's documented installer for this system (code.claude.com/docs/en/setup)."""
    if os.name == "nt":
        powershell = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32/WindowsPowerShell/v1.0/powershell.exe"
        return (str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
                f"irm {INSTALL_URL_WINDOWS} | iex")
    return "/bin/bash", "-c", f"set -o pipefail; curl -fsSL {INSTALL_URL} | bash"


def install(cancelled=lambda: False) -> Installed:
    """A working Claude Code: the one that is there, left as it is, else a new install by Anthropic's installer."""
    found = installed()
    if found:
        return found
    try:
        code, output = _run(install_command(), INSTALL_SECONDS, cancelled)
    except OSError as ex:
        raise ClaudeCodeError(f"Could not start Claude Code's installer: {ex}", "install_failed") from ex
    found = installed()
    if found:
        return found
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    detail = lines[-1][:200] if lines else f"exit code {code}"
    raise ClaudeCodeError(f"Claude Code could not be installed: {detail}", "install_failed")


# ------------------------------------------------------------------ its sign-in

def auth_status(claude: Installed) -> dict:
    """`claude auth status --json`; {} when it gave none (exit code 1 only means signed out)."""
    _, output = _output((*claude.command, "auth", "status", "--json"), STATUS_SECONDS)
    start = output.find("{")
    try:
        found = json.loads(output[start:output.rfind("}") + 1]) if start >= 0 else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def sign_in_link(output: str) -> str:
    """The link `claude auth login` printed, once whole and only one of Anthropic's."""
    for url in _URL.findall(_ANSI.sub("", output)):
        host = urlparse(url).hostname or ""
        if any(host == known or host.endswith("." + known) for known in SIGN_IN_HOSTS):
            return url
    return ""


def clean_code(text: str) -> str:
    """The one-time code as pasted, "" when it can't be one."""
    code = (text or "").strip()
    return code if 6 <= len(code) <= CODE_LIMIT and not re.search(r"\s", code) and "://" not in code else ""


class SignIn:
    """One `claude auth login`: it opens the browser itself, and its page usually comes back on its own. The page may
    show a code instead (a browser on another computer, a blocked local port): send_code passes it on, once."""

    def __init__(self, claude: Installed, method: str = "claudeai", on_link=lambda url: None, cancelled=lambda: False):
        if method not in SIGN_IN_METHODS:
            raise ValueError(f"Unknown sign-in method {method!r}")
        self.claude, self.method, self.on_link, self.cancelled = claude, method, on_link, cancelled
        self.link, self.process, self.code_sent = "", None, False

    def _printed(self, output: str) -> None:
        if not self.link:
            self.link = sign_in_link(output)
            if self.link:
                self.on_link(self.link)

    def send_code(self, text: str) -> bool:
        code, process = clean_code(text), self.process
        if not code or process is None or process.poll() is not None or self.code_sent:
            return False
        try:
            process.stdin.write(code.encode("utf-8") + b"\n")
            process.stdin.flush()
        except (OSError, ValueError):
            return False
        self.code_sent = True
        return True

    def run(self) -> dict:
        """Blocks until the sign-in ends; the account signed in (auth_status)."""
        def started(process):
            self.process = process
        try:
            code, _ = _run((*self.claude.command, "auth", "login", f"--{self.method}"), SIGN_IN_SECONDS, self.cancelled,
                           self._printed, stdin=subprocess.PIPE, started=started)
        except OSError as ex:
            raise ClaudeCodeError(f"Could not start Claude Code: {ex}", "not_running") from ex
        account = auth_status(self.claude) if code == 0 else {}
        if not account.get("loggedIn"):  # Its output can hold the link and the code, so it is not quoted.
            raise ClaudeCodeError("Claude Code did not finish signing in. Try again.", "sign_in_failed")
        return account


def sign_out(claude: Installed) -> None:
    """`claude auth logout`: signs Claude Code out on this computer, the user's terminal included."""
    code, _ = _output((*claude.command, "auth", "logout"), STATUS_SECONDS)
    if code != 0:
        raise ClaudeCodeError("Claude Code could not sign out. Run claude auth logout in a terminal.", "sign_out_failed")


_PROVIDERS = {"bedrock": "Amazon Bedrock", "vertex": "Google Cloud", "foundry": "Microsoft Foundry", "mantle": "Amazon Bedrock",
              "anthropicAws": "Claude Platform on AWS", "gateway": "your gateway"}


def account_line(account: dict) -> str:
    """Who is signed in and what pays for it, from auth_status."""
    if not account.get("loggedIn"):
        return "Not signed in"
    provider = str(account.get("apiProvider") or "firstParty")
    if provider != "firstParty":
        return f"Billed through {_PROVIDERS.get(provider, provider)}"
    if account.get("apiKeySource") not in (None, "", "none"):  # A key wins over a plan in Claude Code, and it bills.
        return "Billed to your Anthropic API key"
    plan = str(account.get("subscriptionType") or "").replace("_", " ").strip()
    if plan:
        what = f"Claude {plan[0].upper()}{plan[1:]}"
    else:
        what = "Anthropic Console" if "console" in str(account.get("authMethod") or "").lower() else "Signed in"
    who = str(account.get("email") or "")
    return f"{who}  ·  {what}" if who else what
