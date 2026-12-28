"""Chapter lifecycle for a rodeo track on a rodeo lab.

Input is a track checkout: ``NN-slug/assignment.md`` with front matter, and
optional ``setup-<host>``, ``check-<host>``, ``solve-<host>`` and
``cleanup-<host>`` scripts beside it (``<host>`` is ``kvm-host`` for
suse-virt-rodeo). The runner uses them like this:

- entering a chapter runs its setup; a non-zero setup is a failed enter and
  Check refuses until a retry passes;
- Check runs the check script (60 s cap, no retry). Exit 0 completes the
  chapter: cleanup runs (a failure is recorded, the move still happens) and
  the next chapter's setup runs. Anything else stays put;
- a chapter with no check offers Next instead, never an invented success;
- Skip to a later chapter runs, for the current chapter and every one before
  the target, solve then cleanup, in order; a failing solve stops there.
  Then the target's setup;
- going back runs nothing.

Several hosts (``script_hosts`` in the player config): a track host name ->
``local`` (the player's own host) or ``[user@]address`` reached over SSH.
The runner then takes ``<kind>-<host>`` for each of them and runs them one
after the other, in alphabetical order of the host names as on the track's own platform, for
one button; a failing one stops there. A remote script gets the same
environment as a local one and, sent along with it, the ``agent`` shim,
``fail-message`` and the current agent variables; what it sets comes back.
So ``agent variable set`` on one host and ``get`` on another work as in
the track's own platform. ``env_file`` (optional): a shell file of ``KEY=value`` /
``export KEY=value`` lines read on the script's host when it starts (e.g.
the values the track's platform sets in the sandbox); the runner's own variables win.
``agent variable get`` falls back to that environment for a key no script
has set. ``fail-message TEXT`` prints TEXT and exits 1, as the tracks expect, so
under ``set -e`` the check stops with that message.

Scripts run as a subprocess in their chapter directory with a wiped
environment: PATH (the ``agent`` shim first), HOME, KUBECONFIG and the vars
file location. Output is captured with a size cap and returned to the
caller (the check output is the student's feedback). The
history file records exit codes and timings only, never output, because
scripts print passwords.

No sockets, no root assumptions: the server (WP2) and ``rodeo player test``
drive this.
"""
from __future__ import annotations

import html
import json
import os
import re
import signal
import subprocess
import sys
import time
import base64
import shlex
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import agent as _agent

SCRIPT_KINDS = ("setup", "check", "solve", "cleanup")
DEFAULT_HOST = "kvm-host"
CHECK_TIMEOUT = 120         # default seconds per check; player config check_timeout overrides
CHECK_TIMEOUT_RANGE = (10, 3600)
SCRIPT_TIMEOUT = 1800       # setup / solve / cleanup
OUTPUT_CAP = 64 * 1024
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
LOCAL = "local"                       # script_hosts value: the player's own host
HOST_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SSH_TARGET = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.:-]*$")
VARS_MARK = "@@RODEO-PLAYER-VARS@@"   # a remote run's last line: its agent variables
REMOTE_GRACE = 30                     # seconds the local side waits beyond the remote timeout

# fail-message as the tracks expect it: the message is the check's feedback, exit 1 fails the check.
FAIL_MESSAGE = '#!/bin/sh\nprintf \'%s\\n\' "$*"\nexit 1\n'

# Read the env_file (if any) on the script's host, then put the runner's own variables back on top.
ENV_WRAPPER = (
    'f=$1; shift; keep_path=$PATH keep_home=$HOME keep_vars=${RODEO_PLAYER_VARS-} keep_kc=${KUBECONFIG-}; '
    'if [ -n "$f" ] && [ -r "$f" ]; then set -a; . "$f" >/dev/null 2>&1; set +a; fi; '
    'export PATH="$keep_path" HOME="$keep_home"; '
    '[ -n "$keep_vars" ] && export RODEO_PLAYER_VARS="$keep_vars"; '
    '[ -n "$keep_kc" ] && export KUBECONFIG="$keep_kc"; '
    'exec "$@"'
)

# The agent shim on a remote host: POSIX sh, no Python there. Variables are "KEY=<base64 value>" lines.
REMOTE_AGENT = r"""#!/bin/sh
f="$RODEO_PLAYER_VARS"
bad() { echo "agent: $1" >&2; exit 2; }
okkey() { printf '%s' "$1" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*$' || bad "invalid variable name '$1'"; }
if [ "$1" = variable ] && [ "$2" = set ] && [ $# -eq 4 ]; then
  okkey "$3"
  v=$(printf '%s' "$4" | base64 | tr -d '
')
  { grep -v "^$3=" "$f" 2>/dev/null; printf '%s=%s
' "$3" "$v"; } > "$f.new" && mv "$f.new" "$f"
  exit 0
fi
if [ "$1" = variable ] && [ "$2" = get ] && [ $# -eq 3 ]; then
  okkey "$3"
  line=$(grep "^$3=" "$f" 2>/dev/null | tail -n 1)
  if [ -n "$line" ]; then printf '%s' "${line#*=}" | base64 -d; printf '
'; exit 0; fi
  printenv "$3" || exit 1
  exit 0
fi
bad "unsupported command '$*' (usage: agent variable set KEY VALUE | agent variable get KEY)"
"""


def _b64(data: bytes | str) -> str:
    return base64.b64encode(data.encode() if isinstance(data, str) else data).decode()


def check_script_hosts(hosts: dict) -> dict[str, str]:
    """``{track host name: "local" | "[user@]address"}``, sorted by host name, which is the run
    order (as on the track's own platform), whatever the order in the config. Raises ValueError."""
    if not isinstance(hosts, dict) or not hosts:
        raise ValueError("script_hosts must map track host names to 'local' or '[user@]address'")
    out = {}
    for name, where in hosts.items():
        if not isinstance(name, str) or not HOST_NAME.match(name):
            raise ValueError(f"script_hosts: invalid host name {name!r}")
        if not isinstance(where, str) or not (where == LOCAL or SSH_TARGET.match(where)):
            raise ValueError(f"script_hosts.{name}: {where!r} is neither 'local' nor '[user@]address'")
        out[name] = where
    return dict(sorted(out.items()))


def check_timeout_ok(value: object) -> int:
    """The check timeout as an int in CHECK_TIMEOUT_RANGE, or ValueError."""
    low, high = CHECK_TIMEOUT_RANGE
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"check_timeout must be whole seconds from {low} to {high}, got {value!r}")
    return value

# A chapter directory of a track; fromstory.build_track() writes directories of this shape.
CHAPTER_DIR = re.compile(r"^\d+-[a-z0-9][a-z0-9-]*$")
_QUOTED_LINE = re.compile(r'^([A-Za-z_][\w-]*): "(.*)"\s*$')
_UNICODE_ESC = re.compile(r"\\U([0-9a-fA-F]{8})|\\u([0-9a-fA-F]{4})")
# The track's variable tag syntax, as the track files write it.
_VAR = re.compile(r'\[\[\s*Instruqt-Var\s+key="([A-Za-z_][A-Za-z0-9_]*)"[^\]]*\]\]')
# Non-greedy label: the real track wraps one label in a <span id="..."> with
# its own quotes, so the label ends at the '" variant=' or '"]' that follows.
_BUTTON = re.compile(r'\[button\s+label="(.*?)"(?:\s+variant="[^"]*")?\]\(tab-(\d+)\)')


class RunnerError(RuntimeError):
    """A move the runner refuses (wrong direction, setup not done, ...)."""


@dataclass(frozen=True)
class Tab:
    title: str
    type: str
    hostname: str = ""
    port: int | None = None
    path: str = "/"
    protocol: str = "https"
    url: str = ""          # a website tab's own address


@dataclass(frozen=True)
class Chapter:
    index: int
    dirname: str
    slug: str
    title: str
    tabs: tuple[Tab, ...]
    body: str
    path: Path
    # kind -> ((track host, script), ...) in the run order of the hosts
    scripts: dict[str, tuple[tuple[str, Path], ...]] = field(default_factory=dict)
    teaser: str = ""       # front matter: one-line mission (track markup)
    difficulty: str = ""   # front matter: basic / intermediate / advanced

    def has(self, kind: str) -> bool:
        return kind in self.scripts


@dataclass
class ScriptResult:
    chapter: int
    kind: str
    exit_code: int
    output: str
    duration: float
    timed_out: bool = False
    host: str = ""          # track host(s) it ran on, "a+b" for several

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass
class MoveResult:
    """What a Check, Next, Skip or enter did, script by script."""

    ok: bool
    current: int
    results: list[ScriptResult] = field(default_factory=list)
    message: str = ""


# --------------------------------------------------------------------------
# Track loading
# --------------------------------------------------------------------------

def _repair_front_matter(text: str) -> str:
    """Make suse-virt-rodeo's front matter loadable as YAML.

    rmstory writes ``title: "<span id="assignment.7" ...>...</span>"``: a
    double-quoted scalar with bare double quotes inside, which strict YAML
    rejects. Re-quote those single lines with single quotes,
    decoding the ``\\UXXXXXXXX`` escapes double quotes would have decoded.
    """
    out = []
    for line in text.splitlines():
        m = _QUOTED_LINE.match(line)
        if m and '"' in m.group(2):
            inner = _UNICODE_ESC.sub(lambda e: chr(int(e.group(1) or e.group(2), 16)), m.group(2))
            line = f"{m.group(1)}: '" + inner.replace("'", "''") + "'"
        out.append(line)
    return "\n".join(out)


def parse_assignment(text: str) -> tuple[dict, str]:
    """Split ``assignment.md`` into (front matter, body)."""
    if not text.startswith("---"):
        return {}, text
    parts = re.split(r"^---\s*$", text, maxsplit=2, flags=re.M)
    if len(parts) < 3:
        raise ValueError("unterminated front matter")
    raw = parts[1]
    try:
        meta = yaml.safe_load(raw)
    except yaml.YAMLError:
        meta = yaml.safe_load(_repair_front_matter(raw))
    return (meta or {}), parts[2].lstrip("\n")


def _tabs(meta: dict) -> tuple[Tab, ...]:
    tabs = []
    for t in meta.get("tabs") or []:
        port = t.get("port")
        tabs.append(Tab(
            title=str(t.get("title", "")),
            type=str(t.get("type", "")),
            hostname=str(t.get("hostname", "")),
            port=int(port) if port is not None else None,
            path=str(t.get("path") or "/"),
            protocol=str(t.get("protocol") or "https"),
            url=str(t.get("url") or ""),
        ))
    return tuple(tabs)


def load_track(track_dir: Path | str, host: str = DEFAULT_HOST, *,
               allow_empty: bool = False, hosts: list[str] | None = None) -> list[Chapter]:
    """Chapters in directory-name order, with the scripts present for ``host`` (or for each of
    ``hosts``, in that order). ``allow_empty``: a lab without a track (no chapters) is fine."""
    root = Path(track_dir)
    names = list(hosts) if hosts else [host]
    chapters: list[Chapter] = []
    dirs = sorted(d for d in root.iterdir() if d.is_dir() and CHAPTER_DIR.match(d.name)
                  and (d / "assignment.md").is_file())
    for i, d in enumerate(dirs):
        meta, body = parse_assignment((d / "assignment.md").read_text())
        scripts = {}
        for k in SCRIPT_KINDS:
            found = tuple((h, d / f"{k}-{h}") for h in names if (d / f"{k}-{h}").is_file())
            if found:
                scripts[k] = found
        chapters.append(Chapter(
            index=i,
            dirname=d.name,
            slug=str(meta.get("slug") or d.name.split("-", 1)[1]),
            title=str(meta.get("title") or d.name),
            tabs=_tabs(meta),
            body=body,
            path=d,
            scripts=scripts,
            teaser=str(meta.get("teaser") or ""),
            difficulty=str(meta.get("difficulty") or ""),
        ))
    if not chapters and not allow_empty:
        raise ValueError(f"no NN-slug/assignment.md chapters under {root}")
    return chapters


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

_SPAN_OPEN = re.compile(r"<span\b([^>]*)>")
_SPAN_CLOSE = re.compile(r"</span>")
_RMSTORY_ATTR = re.compile(r'\blang\s*=|\bhist\s*=|\bno\b')


def strip_rmstory_spans(text: str) -> str:
    """Remove rmstory tagging spans (lang=, hist=, no) and keep their content.

    The track's CI does exactly this before every publish
    (suse-virt-rodeo/.github/scripts/strip-rmstory-spans.py, ported here):
    Markdown wrapped in one of these spans is otherwise an HTML block that no
    Markdown renderer touches, so headings and **bold** showed raw. Stack
    based, so nested spans work and plain spans (no rmstory attribute) stay.
    """
    out: list[str] = []
    stack: list[bool] = []
    pos = 0
    while pos < len(text):
        m = _SPAN_OPEN.match(text, pos)
        if m:
            strip = bool(_RMSTORY_ATTR.search(m.group(1)))
            stack.append(strip)
            if not strip:
                out.append(m.group(0))
            pos = m.end()
            continue
        m = _SPAN_CLOSE.match(text, pos)
        if m:
            if not (stack.pop() if stack else False):
                out.append(m.group(0))
            pos = m.end()
            continue
        nxt = text.find("<", pos + 1)
        nxt = len(text) if nxt < 0 else nxt
        out.append(text[pos:nxt])
        pos = nxt
    return "".join(out)


# A hosted sandbox address the track may carry, written literally or with the
# _SANDBOX_ID variable: https://<hostname>.<sandbox>.<host domain>[:port][/path]
_SANDBOX_TAG = r'\[\[\s*Instruqt-Var\s+key="_SANDBOX_ID"[^\]]*\]\]'
_SANDBOX_DOMAIN = r'\.instruqt\.io'
_SANDBOX_URL = re.compile(
    r'https?://[A-Za-z0-9-]+\.(?:' + _SANDBOX_TAG + r'|[A-Za-z0-9-]+)'
    + _SANDBOX_DOMAIN + r'(?::(\d+))?(/[^\s"\'<>)\]]*)?')


def rewrite_sandbox_urls(body: str, urls: dict[str, str], home: str = "/") -> str:
    """Point hosted sandbox addresses at this lab: the tab URL for that port
    (8443 -> that UI's name), else the player itself. A lab run by rodeo
    has no such name, so a link left as it was would lead nowhere."""
    def sub(m: re.Match) -> str:
        base = urls.get(m.group(1) or "443") or home
        return base.rstrip("/") + m.group(2) if m.group(2) else base
    return _SANDBOX_URL.sub(sub, body)


def render_body(body: str, values: dict[str, str], urls: dict[str, str] | None = None) -> str:
    """Substitute the track's variables and tab buttons; leave the rest as is.

    Values are HTML-escaped (they come from scripts). A variable nobody set
    shows as a visible marker, not as an empty string the student would
    paste into a login box. Inside an HTML tag (an ``href``) a variable is
    plain text: a chip there would break the tag. With *urls* (tab port ->
    URL), hosted sandbox addresses point at this lab instead.
    """
    if urls is not None:
        body = rewrite_sandbox_urls(body, urls)

    def var(m: re.Match) -> str:
        key = m.group(1)
        before = m.string[:m.start()]
        if before.rfind("<") > before.rfind(">"):  # inside a tag
            return html.escape(values.get(key, ""), quote=True)
        if key in values:
            # A click-to-copy chip: students retype these into Harvester and Rancher.
            return f'<code class="rodeo-var" title="Click to copy">{html.escape(values[key])}</code>'
        return f'<span class="rodeo-var-missing">{html.escape(key)} not set</span>'

    def button(m: re.Match) -> str:
        # The label is track markup (it may hold a <span>), not script output.
        return f'<button type="button" class="rodeo-tab-button" data-tab="{int(m.group(2))}">{m.group(1)}</button>'

    return _BUTTON.sub(button, _VAR.sub(var, body))


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------

def _cap(data: bytes, cap: int) -> str:
    text = data.decode("utf-8", errors="replace")
    if len(data) <= cap:
        return text
    tail = data[-cap:].decode("utf-8", errors="replace")
    return f"[... {len(data) - cap} bytes truncated ...]\n{tail}"


class Runner:
    """One lab's progress through one track. State lives in ``state_dir``."""

    def __init__(
        self,
        track_dir: Path | str,
        state_dir: Path | str,
        *,
        host: str = DEFAULT_HOST,
        sandbox_id: str = "",
        home: str = "/root",
        kubeconfig: str = "/root/.rodeo/harvester-kubeconfig",
        check_timeout: float = CHECK_TIMEOUT,
        script_timeout: float = SCRIPT_TIMEOUT,
        output_cap: int = OUTPUT_CAP,
        system_path: str = SYSTEM_PATH,
        allow_empty: bool = False,
        script_hosts: dict[str, str] | None = None,
        ssh_key: str = "",
        env_file: str = "",
        ssh_command: tuple[str, ...] = ("ssh",),
    ) -> None:
        self.script_hosts = check_script_hosts(script_hosts) if script_hosts else {host: LOCAL}
        self.ssh_key = ssh_key
        self.env_file = env_file
        self.ssh_command = tuple(ssh_command)   # tests swap in a stand-in
        self.chapters = load_track(track_dir, host, allow_empty=allow_empty, hosts=list(self.script_hosts))
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.vars_file = self.state_dir / "vars.json"
        self.sandbox_id = sandbox_id
        self.home = home
        self.kubeconfig = kubeconfig
        self.check_timeout = check_timeout
        self.script_timeout = script_timeout
        self.output_cap = output_cap
        self.system_path = system_path
        self._bin = self._install_agent()
        self._state = self._load_state()
        # (chapter index, script kind) while a script runs, else None. The
        # server reads it from another thread to say which step a move is on.
        self.running: tuple[int, str] | None = None

    # -- state --------------------------------------------------------------

    def _load_state(self) -> dict:
        p = self.state_dir / "state.json"
        if p.is_file():
            data = json.loads(p.read_text())
            if data.get("chapters") == [c.dirname for c in self.chapters]:
                return data
        # New lab, or the track changed under us: start at chapter 1, not entered.
        return {"chapters": [c.dirname for c in self.chapters], "current": 0,
                "entered": None, "completed": [], "skipped": []}

    def _save_state(self) -> None:
        p = self.state_dir / "state.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=1))
        os.replace(tmp, p)

    @property
    def current(self) -> int:
        return int(self._state["current"])

    @property
    def entered(self) -> bool:
        """True once the current chapter's setup passed (or it has none)."""
        return self._state["entered"] == self.current

    @property
    def completed(self) -> list[int]:
        return list(self._state["completed"])

    @property
    def skipped(self) -> list[int]:
        """Chapters completed by a skip (solved for the student), not by a check."""
        return list(self._state.get("skipped", []))

    def chapter(self, index: int | None = None) -> Chapter:
        return self.chapters[self.current if index is None else index]

    # -- variables ----------------------------------------------------------

    def variables(self) -> dict[str, str]:
        values = _agent.read_vars(self.vars_file)
        if self.sandbox_id:
            values.setdefault("_SANDBOX_ID", self.sandbox_id)
        return values

    def set_variable(self, key: str, value: str) -> None:
        """Seed a value the track-level setup would otherwise have set."""
        _agent.set_var(self.vars_file, key, value)

    def render(self, index: int | None = None, urls: dict[str, str] | None = None,
               replace: dict[str, str] | None = None) -> str:
        """The chapter's body for the student. *replace*: literal text -> text first (the
        profile's ``replace``, validated there: one line, no HTML)."""
        body = self.chapter(index).body
        for old, new in (replace or {}).items():
            body = body.replace(old, new)
        return render_body(strip_rmstory_spans(body), self.variables(), urls)

    # -- subprocesses -------------------------------------------------------

    def _install_agent(self) -> Path:
        bin_dir = self.state_dir / "bin"
        bin_dir.mkdir(exist_ok=True)
        shim = bin_dir / "agent"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{Path(_agent.__file__).resolve()}" "$@"\n')
        shim.chmod(0o755)
        fail = bin_dir / "fail-message"
        fail.write_text(FAIL_MESSAGE)
        fail.chmod(0o755)
        return bin_dir

    def script_env(self, *, with_agent: bool = True) -> dict[str, str]:
        path = f"{self._bin}:{self.system_path}" if with_agent else self.system_path
        env = {"PATH": path, "HOME": self.home, "LANG": "C.UTF-8"}
        if self.kubeconfig:
            env["KUBECONFIG"] = self.kubeconfig
        if with_agent:
            env[_agent.ENV_VARS_FILE] = str(self.vars_file)
        return env

    def run_command(self, argv: list[str], *, cwd: Path, timeout: float,
                    with_agent: bool = True) -> tuple[int, str, bool, float]:
        """Run ``argv`` in its own process group; kill the group on timeout."""
        code, out, timed_out, took = self._popen(argv, cwd=cwd, env=self.script_env(with_agent=with_agent),
                                                 timeout=timeout)
        return code, _cap(out, self.output_cap), timed_out, took

    def _popen(self, argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float,
               stdin: bytes | None = None) -> tuple[int, bytes, bool, float]:
        start = time.monotonic()
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        timed_out = False
        try:
            out, _ = proc.communicate(input=stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, _ = proc.communicate()
        code = proc.returncode if not timed_out else -signal.SIGKILL
        return code, out or b"", timed_out, time.monotonic() - start

    def _run_local(self, script: Path, cwd: Path, timeout: float) -> tuple[int, bytes, bool, float]:
        argv = [str(script)] if os.access(script, os.X_OK) else ["/bin/bash", str(script)]
        if self.env_file:
            argv = ["/bin/bash", "-c", ENV_WRAPPER, "rodeo-script", self.env_file, *argv]
        return self._popen(argv, cwd=cwd, env=self.script_env(), timeout=timeout)

    def remote_program(self, script: bytes, timeout: float) -> str:
        """The bash program a remote host runs from stdin: shim, fail-message, variables, the script under
        the same environment as a local one, then its variables as the last line."""
        vars_lines = "".join(f"{k}={_b64(v)}\n" for k, v in sorted(self.variables().items()))
        env = [f"PATH=\"$T/bin\":{shlex.quote(self.system_path)}", f"HOME={shlex.quote(self.home)}",
               "LANG=C.UTF-8", f"{_agent.ENV_VARS_FILE}=\"$T/vars\""]
        if self.kubeconfig:
            env.append(f"KUBECONFIG={shlex.quote(self.kubeconfig)}")
        put = lambda data, dest: f"printf %s {_b64(data)} | base64 -d > {dest}"  # noqa: E731
        return "\n".join([
            "set -u",
            "T=$(mktemp -d /tmp/rodeo-player.XXXXXX) || exit 97",
            "trap 'rm -rf \"$T\"' EXIT",
            "mkdir \"$T/bin\" && chmod 700 \"$T\"",
            put(REMOTE_AGENT, '"$T/bin/agent"'),
            put(FAIL_MESSAGE, '"$T/bin/fail-message"'),
            put(script, '"$T/script"'),
            put(vars_lines, '"$T/vars"'),
            "chmod 700 \"$T/bin/agent\" \"$T/bin/fail-message\" \"$T/script\"",
            f"cd {shlex.quote(self.home)} 2>/dev/null || cd /",
            f"env -i {' '.join(env)} timeout -s KILL {int(timeout)} /bin/bash -c {shlex.quote(ENV_WRAPPER)} "
            f"rodeo-script {shlex.quote(self.env_file)} /bin/bash \"$T/script\" </dev/null 2>&1",
            "rc=$?",
            f"printf '\\n%s' {VARS_MARK}; base64 < \"$T/vars\" | tr -d '\\n'; printf '\\n'",
            "exit $rc",
            "",
        ])

    def _ssh_argv(self, target: str) -> list[str]:
        argv = [*self.ssh_command, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30",
                "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={self.state_dir / 'known_hosts'}",
                "-o", "LogLevel=ERROR"]
        if self.ssh_key:
            argv += ["-i", self.ssh_key]
        return [*argv, target, "bash -s"]

    def _run_remote(self, target: str, script: Path, timeout: float) -> tuple[int, bytes, bool, float]:
        program = self.remote_program(script.read_bytes(), timeout).encode()
        code, out, timed_out, took = self._popen(self._ssh_argv(target), cwd=self.state_dir, env=self.script_env(),
                                                 timeout=timeout + REMOTE_GRACE, stdin=program)
        mark = out.rfind(b"\n" + VARS_MARK.encode())
        if mark >= 0:
            tail = out[mark + len(VARS_MARK) + 1:].strip()
            out = out[:mark]
            try:
                values = {}
                for line in base64.b64decode(tail).decode().splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        values[k] = base64.b64decode(v).decode()
                _agent.write_vars(self.vars_file, values)
            except (ValueError, UnicodeDecodeError):
                out += b"\n[rodeo player] the agent variables did not come back from the host\n"
        elif not timed_out and code == 255:
            out += f"\n[rodeo player] no SSH connection to {target}\n".encode()
        if code == 128 + signal.SIGKILL and took >= timeout - 1:   # the remote timeout killed it
            timed_out = True
        return code, out, timed_out, took

    def import_host_variables(self, keys: list[str] | tuple[str, ...]) -> tuple[list[str], str]:
        """Take each of *keys* that no chapter script has set yet from the hosts' environment
        (with the env_file read), host by host in run order: a later host's value wins.
        Returns the keys now set and the output of a host that failed ("" when none did)."""
        want = [k for k in keys if k not in self.variables()]
        bad = [k for k in want if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k)]
        if bad:
            raise ValueError(f"invalid variable names: {bad}")
        if not want:
            return [], ""
        script = self.state_dir / "import-host-variables.sh"
        script.write_text("#!/bin/bash\nfor k in " + " ".join(want) + "; do\n"
                          '  v=$(printenv "$k") && [ -n "$v" ] && agent variable set "$k" "$v"\n'
                          "done\ntrue\n")
        script.chmod(0o700)
        problem = ""
        try:
            for host, where in self.script_hosts.items():
                if where == LOCAL:
                    code, out, _, _ = self._run_local(script, self.state_dir, self.check_timeout)
                else:
                    code, out, _, _ = self._run_remote(where, script, self.check_timeout)
                if code != 0 and not problem:
                    problem = f"[{host}] exit {code}: {out.decode(errors='replace').strip()[-400:]}"
        finally:
            script.unlink(missing_ok=True)
        have = self.variables()
        return [k for k in want if k in have], problem

    def run_script(self, index: int, kind: str) -> ScriptResult | None:
        """Run one chapter script on each of its hosts in order (a failure stops there), or return
        None when the chapter has none."""
        ch = self.chapters[index]
        scripts = ch.scripts.get(kind)
        if not scripts:
            return None
        timeout = self.check_timeout if kind == "check" else self.script_timeout
        several = len(scripts) > 1
        parts, code, timed_out, took, ran = [], 0, False, 0.0, []
        self.running = (index, kind)
        try:
            for host, script in scripts:
                where = self.script_hosts.get(host, LOCAL)
                if where == LOCAL:
                    c, out, t, d = self._run_local(script, ch.path, timeout)
                else:
                    c, out, t, d = self._run_remote(where, script, timeout)
                text = out.decode(errors="replace")
                if t:
                    text += f"\n[rodeo player] {kind}-{host} timed out after {timeout:g}s and was killed\n"
                parts.append(f"[{host}]\n{text}" if several else text)
                code, timed_out, took = c, t, took + d
                ran.append(host)
                if c != 0 or t:
                    break
        finally:
            self.running = None
        out = _cap("\n".join(parts).encode(), self.output_cap)
        result = ScriptResult(index, kind, code, out, took, timed_out, "+".join(ran))
        self._record(result)
        return result

    def _record(self, r: ScriptResult) -> None:
        line = {"ts": time.time(), "chapter": self.chapters[r.chapter].dirname, "kind": r.kind,
                "exit": r.exit_code, "timed_out": r.timed_out, "seconds": round(r.duration, 2)}
        if r.host:
            line["host"] = r.host
        with open(self.state_dir / "history.jsonl", "a") as fh:
            fh.write(json.dumps(line) + "\n")

    # -- moves --------------------------------------------------------------

    def enter(self) -> MoveResult:
        """Run the current chapter's setup (first visit, or a retry)."""
        r = self.run_script(self.current, "setup")
        ok = r is None or r.ok
        if ok:
            self._state["entered"] = self.current
        self._save_state()
        return MoveResult(ok, self.current, [r] if r else [],
                          "" if ok else "setup failed; retry before checking")

    def _require_entered(self) -> None:
        if not self.entered:
            raise RunnerError("the chapter setup has not passed yet; run enter() first")

    def _advance(self, results: list[ScriptResult]) -> MoveResult:
        """Complete the current chapter: cleanup, then the next one's setup."""
        here = self.current
        cleanup = self.run_script(here, "cleanup")
        if cleanup:
            results.append(cleanup)   # a failure is recorded, the move happens
        if here not in self._state["completed"]:
            self._state["completed"].append(here)
        if here + 1 >= len(self.chapters):
            self._state["entered"] = here
            self._save_state()
            return MoveResult(True, here, results, "track complete")
        self._state["current"] = here + 1
        self._state["entered"] = None
        entered = self.enter()
        results.extend(entered.results)
        return MoveResult(entered.ok, self.current, results, entered.message)

    def check(self) -> MoveResult:
        """Check button. Advances only on exit 0."""
        self._require_entered()
        if not self.chapter().has("check"):
            raise RunnerError("this chapter has no check; use next()")
        r = self.run_script(self.current, "check")
        if not r.ok:
            self._save_state()
            return MoveResult(False, self.current, [r], "check failed")
        return self._advance([r])

    def next(self) -> MoveResult:
        """Next button, offered only on a chapter with no check."""
        self._require_entered()
        if self.chapter().has("check"):
            raise RunnerError("this chapter has a check; use check()")
        return self._advance([])

    def skip(self, target: int) -> MoveResult:
        """Skip forward to ``target``, as if the student pressed Skip on each chapter.

        Every skipped chapter that was not entered yet runs its setup first,
        then solve, then cleanup. Setup is not optional: chapter 4's setup is
        what sets PAYMENT_GATEWAY_IP and creates daily-batch-processor, and a
        later chapter must find the lab in the state the story built.
        A failing setup or solve stops the skip on that chapter.
        """
        if not self.current < target < len(self.chapters):
            raise RunnerError(f"skip goes forward only: {self.current} -> {target}")
        results: list[ScriptResult] = []
        for i in range(self.current, target):
            already_entered = i == self.current and self.entered
            self._state["current"] = i
            if not already_entered:
                setup = self.run_script(i, "setup")
                if setup:
                    results.append(setup)
                    if not setup.ok:
                        self._state["entered"] = None
                        self._save_state()
                        return MoveResult(False, i, results, f"setup failed in {self.chapters[i].dirname}")
                self._state["entered"] = i
            solve = self.run_script(i, "solve")
            if solve:
                results.append(solve)
                if not solve.ok:
                    self._state["entered"] = None
                    self._save_state()
                    return MoveResult(False, i, results, f"solve failed in {self.chapters[i].dirname}")
            cleanup = self.run_script(i, "cleanup")
            if cleanup:
                results.append(cleanup)
            if i not in self._state["completed"]:
                self._state["completed"].append(i)
                self._state.setdefault("skipped", []).append(i)
        self._state["current"] = target
        self._state["entered"] = None
        entered = self.enter()
        results.extend(entered.results)
        return MoveResult(entered.ok, self.current, results, entered.message)

    def back(self, target: int) -> MoveResult:
        """Go back to re-read a chapter. Runs nothing, re-solves nothing."""
        if not 0 <= target < self.current:
            raise RunnerError(f"back goes backward only: {self.current} -> {target}")
        self._state["current"] = target
        self._state["entered"] = target
        self._save_state()
        return MoveResult(True, target)


# --------------------------------------------------------------------------
# Track test (what `rodeo player test` runs on a live lab)
# --------------------------------------------------------------------------

@dataclass
class ChapterTest:
    chapter: str
    setup: ScriptResult | None = None
    first_check: ScriptResult | None = None
    solve: ScriptResult | None = None
    final_check: ScriptResult | None = None
    cleanup: ScriptResult | None = None
    # What the check must do before the solve: "pass", "fail", or "any".
    expect_first: str = "any"

    @property
    def first_check_as_expected(self) -> bool:
        if self.first_check is None or self.expect_first == "any":
            return True
        return self.first_check.ok == (self.expect_first == "pass")

    @property
    def ok(self) -> bool:
        steps = (self.setup, self.solve, self.final_check)
        return all(s is None or s.ok for s in steps) and self.first_check_as_expected


def load_expectations(path: Path | str) -> dict[str, str]:
    """``{chapter dirname: pass|fail|any}`` for the check before the solve."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    first = data.get("first_check") or {}
    out = {}
    for chapter, want in first.items():
        if want not in ("pass", "fail", "any"):
            raise ValueError(f"{chapter}: first_check must be pass, fail or any, not {want!r}")
        out[str(chapter)] = str(want)
    return out


def track_test(runner: Runner, *, stop_on_failure: bool = True,
               expect: dict[str, str] | None = None) -> list[ChapterTest]:
    """Track test: per chapter, setup, check, solve, check, cleanup.

    ``expect`` locks the check before the solve per chapter: a chapter whose
    check passes before the work is done (when it should fail) does not test
    the student, and one that fails on a healthy lab (when it should pass)
    blocks them. Chapters not listed are not judged.
    """
    expect = expect or {}
    report: list[ChapterTest] = []
    for ch in runner.chapters:
        t = ChapterTest(ch.dirname, expect_first=expect.get(ch.dirname, "any"))
        t.setup = runner.run_script(ch.index, "setup")
        if ch.has("check") and ch.has("solve"):
            t.first_check = runner.run_script(ch.index, "check")
            t.solve = runner.run_script(ch.index, "solve")
            t.final_check = runner.run_script(ch.index, "check")
        t.cleanup = runner.run_script(ch.index, "cleanup")
        report.append(t)
        if stop_on_failure and not t.ok:
            break
    return report
