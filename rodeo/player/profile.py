"""What the rodeo player shows for one lab: its ``player.yaml``.

Each lab profile that can run in the player ships a ``player.yaml`` next to
its ``rodeo-plan.yaml`` (``rodeo/data/examples/<profile>/player.yaml``)::

    title: SUSE Virtualization Rodeo
    track_repo: https://github.com/SUSE-Technical-Marketing/suse-virt-rodeo.git  # optional
    track_path: tracks/<name>             # optional: the chapters' folder in track_repo (default: its root)
    guide_url: https://.../workshop-guide/  # optional: web guide when there is no track
    kubeconfig: harvester-kubeconfig      # file rodeo up writes in ~/.rodeo (optional)
    student_ssh_key: /opt/.../lab-vm-key  # student's default SSH key (optional)
    uis:                                  # product UIs, each behind its own name
      - key: hv                           # name prefix: hv-<lab>.<zone>
        label: SUSE Virtualization
        upstream: 192.168.122.10:443      # on the lab network
        scheme: https                     # https (default) or http
        tab_port: 8443                    # the port the track's tabs use
        tab_hostname: harvester-www       # optional: a tab that names this UI by its sandbox
                                          # service (``hostname:``, no port) opens it too
        lobby: true                       # false: the lobby does not wait for it (a UI
                                          # the student brings up later in the lab)
    student_libvirt: false                # student may use virsh (qemu:///system); root-equivalent
    student_vm_access: [192.168.122.9]    # lab VMs where the student's own key logs in as root
    student_rodeo_commands: [eject-iso]   # rodeo subcommands the student may run as root (sudo)
    credentials:                          # shown to the student in the player
      - label: SUSE Virtualization
        user: admin
        password: ??harvester_admin_password
    variables:                            # track variable: ??secrets.yaml key
      HARVESTER_PASSWORD: ??harvester_admin_password
    values:                               # track variable: plain text, never a secret
      COMPANY_NAME: Vertex Trust Bank
      HARVESTER_URL: "{ui:hv}"            # a UI's own address (https://<name>/); {ui_host:hv}: the name
    replace:                              # literal text in the chapters -> text (e.g. a sandbox host
      "harvester.${_SANDBOX_ID}.sandbox.example": harvester.lab   # name in a command run on a lab VM)

Instructions come from the track or, without one, from ``guide_url``; with
neither the player shows the UIs, a terminal and the credentials, with the
guide folded. ``load(name)`` for a profile with no ``player.yaml`` is an
error: it never borrows another product's UIs. ``load(None)`` is virt-rodeo,
for hosts set up before profiles existed. A lab whose profile has no
``player.yaml`` gets its profile read from the lab itself
(:mod:`rodeo.player.fromplan`).

``uis`` may be empty: a lab with no web UI plays its chapters with a terminal
and the credentials, and the player is still the only public listener.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

EXAMPLES = Path(__file__).resolve().parents[1] / "data" / "examples"
DEFAULT_PROFILE = "virt-rodeo"
FILE = "player.yaml"
MAX_UIS = 8
MAX_CREDENTIALS = 8

_KEY_RE = re.compile(r"^[a-z][a-z0-9]{0,14}$")
_UPSTREAM_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}:\d{1,5}$")
_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_RESERVED = {"player", "www", "terminal"}
_COMMAND_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
_TEXT_RE = re.compile(r"^[^\x00-\x1f<>]{1,80}$")
# A sandbox service name, as a track tab's ``hostname:`` writes it.
_HOSTNAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# The chapters' folder inside the track repository: relative, plain names.
_TRACK_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9][A-Za-z0-9._-]{0,99}){0,7}$")
# A plain value may be (or hold) the address of one of the lab's UIs.
_UI_REF_RE = re.compile(r"\{(ui|ui_host):([a-z][a-z0-9]{0,14})\}")
# Names that carry secrets never take a plain value: those are ??<secrets key>.
_SECRET_NAME_RE = re.compile(r"PASSWORD|PASSWD|PWD|SECRET|TOKEN|KEY$")
MAX_VALUE = 200
MAX_REPLACE = 20


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class PlayerUI:
    key: str        # host key and name prefix
    label: str      # what people read (portal, setup output)
    upstream: str   # IP:port on the lab network
    tab_port: int   # the track tab's port, e.g. 8443
    scheme: str = "https"  # how the product serves it: https (self-signed is fine) or http
    lobby: bool = True     # False: not probed, so the lobby does not wait for it
    tab_hostname: str = ""  # the sandbox service a track tab names (hostname:, no port), or ""
    # The name the upstream routes by (an ingress: rancher.manager.<domain>), or "" for the browser's.
    # Set, the proxy sends it as Host and TLS server name and puts the player's name back into
    # redirects; Origin and Referer go up with it.
    upstream_host: str = ""


@dataclass(frozen=True)
class PlayerCredential:
    label: str      # e.g. "SUSE Rancher Prime"
    user: str
    secret: str     # secrets.yaml key of the password (never the value)


@dataclass(frozen=True)
class PlayerProfile:
    name: str
    title: str
    track_repo: str
    uis: tuple[PlayerUI, ...]
    kubeconfig: str = ""
    student_ssh_key: str = ""
    variables: dict[str, str] = field(default_factory=dict)  # TRACK_VAR -> secrets.yaml key
    guide_url: str = ""
    credentials: tuple[PlayerCredential, ...] = ()
    # Labs whose guide drives VMs from the host (virsh, ssh root@<vm>). libvirt
    # access is root-equivalent on the host: fleets need per_host_ssh_key.
    student_libvirt: bool = False
    student_vm_access: tuple[str, ...] = ()
    # rodeo subcommands the guide has the student run on the host (they need
    # root): a sudoers rule for exactly these. Needs student_libvirt, which is
    # already root-equivalent, so it adds no exposure.
    student_rodeo_commands: tuple[str, ...] = ()
    # The chapters' folder in track_repo when they are not at its root (the SMLM workshop track: tracks/smlms).
    track_path: str = ""
    # Track variables with a plain value: TRACK_VAR -> text, never a secret. ``{ui:<key>}``
    # becomes that UI's address (https://<name>/), ``{ui_host:<key>}`` its name.
    values: dict[str, str] = field(default_factory=dict)
    # Literal text in the chapters -> text, e.g. a sandbox host name in a command the student runs
    # on a lab VM. The replacement may use {ui:<key>} / {ui_host:<key>} like values.
    replace: dict[str, str] = field(default_factory=dict)
    # A track with scripts for several hosts (<kind>-<host> per host): track host -> "local" or
    # "[user@]address" over SSH with ssh_key; env_file is read on each host before a script runs.
    script_hosts: dict[str, str] = field(default_factory=dict)
    ssh_key: str = ""
    env_file: str = ""
    # Track variables setup takes from the hosts' environment (after env_file), for the chapters' text.
    host_variables: tuple[str, ...] = ()
    # Each terminal tab a root shell on its own script host (as in the track's own platform), instead of
    # one shell as the student on the player's host. Root on every host: for a lab of one student only.
    root_terminals: bool = False

    def ui(self, key: str) -> PlayerUI | None:
        return next((u for u in self.uis if u.key == key), None)

    def with_upstreams(self, overrides: dict[str, str]) -> PlayerProfile:
        """The same profile with some UIs pointed elsewhere (``--upstream``)."""
        unknown = set(overrides) - {u.key for u in self.uis}
        if unknown:
            raise ProfileError(f"no UI {sorted(unknown)[0]!r} in profile {self.name} "
                               f"(it has: {', '.join(u.key for u in self.uis)})")
        uis = tuple(replace(u, upstream=overrides.get(u.key, u.upstream)) for u in self.uis)
        out = replace(self, uis=uis, variables=dict(self.variables), values=dict(self.values),
                      replace=dict(self.replace))
        out.validate()
        return out

    def validate(self) -> None:
        where = f"{self.name}/{FILE}"
        if not self.title.strip():
            raise ProfileError(f"{where}: title is empty")
        if self.track_repo and not self.track_repo.startswith("https://"):
            raise ProfileError(f"{where}: track_repo must be an https:// git URL")
        if self.track_path and not (self.track_repo and _TRACK_PATH_RE.match(self.track_path)
                                    and ".." not in self.track_path.split("/")):
            raise ProfileError(f"{where}: track_path is a relative folder in track_repo "
                               f"(and needs one), got {self.track_path!r}")
        if self.guide_url and not re.match(r"^https://[^\s<>\"']+$", self.guide_url):
            raise ProfileError(f"{where}: guide_url must be an https:// address")
        if len(self.credentials) > MAX_CREDENTIALS:
            raise ProfileError(f"{where}: at most {MAX_CREDENTIALS} credentials")
        for ip in self.student_vm_access:
            if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip):
                raise ProfileError(f"{where}: student_vm_access lists lab VM addresses, got {ip!r}")
        for cmd in self.student_rodeo_commands:
            if not _COMMAND_RE.match(cmd):
                raise ProfileError(f"{where}: student_rodeo_commands lists rodeo subcommands, got {cmd!r}")
        if self.student_rodeo_commands and not self.student_libvirt:
            raise ProfileError(f"{where}: student_rodeo_commands needs student_libvirt: true "
                               "(both give the student root on the host)")
        if self.student_vm_access and self.student_ssh_key:
            raise ProfileError(f"{where}: student_ssh_key and student_vm_access both set the student's "
                               "default key: pick one")
        for c in self.credentials:
            if not _TEXT_RE.match(c.label) or not _TEXT_RE.match(c.user) or not _FILE_RE.match(c.secret):
                raise ProfileError(f"{where}: credentials need a label, a user and password: ??<secrets key>")
        if len(self.uis) > MAX_UIS:
            raise ProfileError(f"{where}: uis takes at most {MAX_UIS} entries")
        keys, ports, hostnames = set(), set(), set()
        for u in self.uis:
            if not key_ok(u.key):
                raise ProfileError(f"{where}: UI key {u.key!r} must be a short lowercase name "
                                   f"(not {', '.join(sorted(_RESERVED))})")
            if not _UPSTREAM_RE.match(u.upstream):
                raise ProfileError(f"{where}: upstream must be IP:port, got {u.upstream!r}")
            if u.scheme not in ("https", "http"):
                raise ProfileError(f"{where}: UI {u.key} scheme must be https or http, got {u.scheme!r}")
            if not 1 <= u.tab_port <= 65535:
                raise ProfileError(f"{where}: tab_port {u.tab_port} is not a port")
            if u.key in keys or u.tab_port in ports:
                raise ProfileError(f"{where}: UI keys and tab ports must be unique ({u.key}, {u.tab_port})")
            if u.tab_hostname and (not _HOSTNAME_RE.match(u.tab_hostname) or u.tab_hostname in hostnames):
                raise ProfileError(f"{where}: UI {u.key} tab_hostname must be a unique host name, "
                                   f"got {u.tab_hostname!r}")
            keys.add(u.key)
            ports.add(u.tab_port)
            if u.tab_hostname:
                hostnames.add(u.tab_hostname)
        if self.kubeconfig and not _FILE_RE.match(self.kubeconfig):
            raise ProfileError(f"{where}: kubeconfig is a file name under ~/.rodeo, got {self.kubeconfig!r}")
        if self.student_ssh_key and not self.student_ssh_key.startswith("/"):
            raise ProfileError(f"{where}: student_ssh_key must be an absolute path")
        for var, secret in self.variables.items():
            if not _VAR_RE.match(var) or not _FILE_RE.match(secret):
                raise ProfileError(f"{where}: variables maps TRACK_VAR: secrets_key, got {var!r}: {secret!r}")
        for var, text in self.values.items():
            if not _VAR_RE.match(var) or var in self.variables:
                raise ProfileError(f"{where}: values maps TRACK_VAR: text (a name not in variables), got {var!r}")
            if _SECRET_NAME_RE.search(var):
                raise ProfileError(f"{where}: values.{var} looks like a secret: put it in variables "
                                   "as ??<secrets key>")
            if not text or len(text) > MAX_VALUE or re.search(r"[\x00-\x1f]", text):
                raise ProfileError(f"{where}: values.{var} must be one line of 1 to {MAX_VALUE} characters")
            for _kind, key in _UI_REF_RE.findall(text):
                if key not in keys:
                    raise ProfileError(f"{where}: values.{var} names UI {key!r}, which this profile does not have")
        if len(self.replace) > MAX_REPLACE:
            raise ProfileError(f"{where}: replace takes at most {MAX_REPLACE} entries")
        for old, new in self.replace.items():
            for text in (old, new):
                if not text or len(text) > MAX_VALUE or re.search(r"[\x00-\x1f<>]", text):
                    raise ProfileError(f"{where}: replace maps one line of text to another "
                                       f"(1 to {MAX_VALUE} characters, no < or >), got {old!r}: {new!r}")
            for _kind, key in _UI_REF_RE.findall(new):
                if key not in keys:
                    raise ProfileError(f"{where}: replace names UI {key!r}, which this profile does not have")
        for ui in self.uis:
            if ui.upstream_host and not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$",
                                                 ui.upstream_host):
                raise ProfileError(f"{where}: uis.{ui.key}.upstream_host is a DNS name, got {ui.upstream_host!r}")
        if self.script_hosts:
            from .runner import check_script_hosts

            try:
                check_script_hosts(self.script_hosts)
            except ValueError as exc:
                raise ProfileError(f"{where}: {exc}") from exc
        for name, path in (("ssh_key", self.ssh_key), ("env_file", self.env_file)):
            if path and not (path.startswith("/") and re.match(r"^[A-Za-z0-9_./-]+$", path) and ".." not in path):
                raise ProfileError(f"{where}: {name} is an absolute path on the lab host, got {path!r}")
        if self.root_terminals and not self.script_hosts:
            raise ProfileError(f"{where}: root_terminals opens a shell per script host: set script_hosts")
        if self.ssh_key and not self.script_hosts:
            raise ProfileError(f"{where}: ssh_key is for script_hosts, which this profile does not have")
        for key in self.host_variables:
            if not _VAR_RE.match(key):
                raise ProfileError(f"{where}: host_variables lists track variable names, got {key!r}")


def key_ok(key: str) -> bool:
    """True when *key* can name a UI: a short lowercase name, and not one of the player's own."""
    return bool(_KEY_RE.match(key)) and key not in _RESERVED


def _secret_ref(name: str, var: str, value: Any) -> str:
    """``??rancher_admin_password`` -> ``rancher_admin_password``."""
    text = str(value or "")
    if not text.startswith("??"):
        raise ProfileError(f"{name}/{FILE}: {var} must be ??<secrets.yaml key>, "
                           "never the value itself")
    return text[2:]


def resolve_values(values: dict[str, str], names: dict[str, str], port: int = 443) -> dict[str, str]:
    """The plain values with ``{ui:<key>}`` / ``{ui_host:<key>}`` filled from the lab's
    public *names* (UI key -> host name); a UI with no name leaves the value out."""
    out = {}
    for var, text in values.items():
        missing = [key for _kind, key in _UI_REF_RE.findall(text) if not names.get(key)]
        if missing:
            continue
        hp = "" if port == 443 else f":{port}"
        out[var] = _UI_REF_RE.sub(lambda m: (f"https://{names[m.group(2)]}{hp}/" if m.group(1) == "ui"
                                             else names[m.group(2)]), text)
    return out


def parse(name: str, raw: Any) -> PlayerProfile:
    if not isinstance(raw, dict):
        raise ProfileError(f"{name}/{FILE} must be a mapping")
    uis = []
    for u in raw.get("uis") or []:
        if not isinstance(u, dict):
            raise ProfileError(f"{name}/{FILE}: each UI is a mapping")
        try:
            port = int(u.get("tab_port"))
        except (TypeError, ValueError) as exc:
            raise ProfileError(f"{name}/{FILE}: tab_port must be a number") from exc
        uis.append(PlayerUI(str(u.get("key") or ""), str(u.get("label") or u.get("key") or ""),
                            str(u.get("upstream") or ""), port, str(u.get("scheme") or "https"),
                            bool(u.get("lobby", True)), str(u.get("tab_hostname") or ""),
                            str(u.get("upstream_host") or "").lower()))
    creds = []
    for i, c in enumerate(raw.get("credentials") or []):
        if not isinstance(c, dict):
            raise ProfileError(f"{name}/{FILE}: each credential is a mapping")
        creds.append(PlayerCredential(str(c.get("label") or ""), str(c.get("user") or ""),
                                      _secret_ref(name, f"credentials[{i}].password", c.get("password"))))
    variables = raw.get("variables") or {}
    if not isinstance(variables, dict):
        raise ProfileError(f"{name}/{FILE}: variables must be a mapping")
    values = raw.get("values") or {}
    if not isinstance(values, dict) or any(isinstance(v, (dict, list)) or v is None for v in values.values()):
        raise ProfileError(f"{name}/{FILE}: values must map TRACK_VAR: text")
    replacements = raw.get("replace") or {}
    if not isinstance(replacements, dict) or any(isinstance(v, (dict, list)) or v is None
                                                 for v in replacements.values()):
        raise ProfileError(f"{name}/{FILE}: replace must map text: text")
    profile = PlayerProfile(
        name=name,
        title=str(raw.get("title") or ""),
        track_repo=str(raw.get("track_repo") or ""),
        uis=tuple(uis),
        kubeconfig=str(raw.get("kubeconfig") or ""),
        student_ssh_key=str(raw.get("student_ssh_key") or ""),
        variables={str(k): _secret_ref(name, f"variables.{k}", v) for k, v in variables.items()},
        guide_url=str(raw.get("guide_url") or ""),
        credentials=tuple(creds),
        student_libvirt=bool(raw.get("student_libvirt", False)),
        student_vm_access=tuple(str(x) for x in (raw.get("student_vm_access") or [])),
        student_rodeo_commands=tuple(str(x) for x in (raw.get("student_rodeo_commands") or [])),
        track_path=str(raw.get("track_path") or "").strip("/"),
        values={str(k): str(v) for k, v in values.items()},
        replace={str(k): str(v) for k, v in replacements.items()},
        script_hosts={str(k): str(v) for k, v in (raw.get("script_hosts") or {}).items()}
        if isinstance(raw.get("script_hosts") or {}, dict) else {"": ""},
        ssh_key=str(raw.get("ssh_key") or ""),
        env_file=str(raw.get("env_file") or ""),
        host_variables=tuple(str(x) for x in (raw.get("host_variables") or [])),
        root_terminals=bool(raw.get("root_terminals", False)),
    )
    profile.validate()
    return profile


def example_name(name: str) -> str:
    """The example directory of lab profile *name*: some public names point at
    another directory (``rancher`` -> ``rancher-lab-config``, see
    ``rodeo.labseed.PROFILE_EXAMPLE``), and deprecated names map to current ones."""
    from ..labseed import PROFILE_EXAMPLE, canonical_profile

    current = canonical_profile(name, warn=False) or name
    return PROFILE_EXAMPLE.get(current, current)


def has_profile(name: str | None, examples: Path = EXAMPLES) -> bool:
    return bool(name) and (examples / example_name(str(name)) / FILE).is_file()


def has_lab_profile(lab: Path) -> bool:
    """True when the lab at *lab* carries its own ``player.yaml``.

    A lab seeded from a lab profile keeps that profile's authored file, so the lab says what
    the student UI shows wherever it is deployed, with no profile name to pass.
    """
    return (Path(lab) / FILE).is_file()


def load_lab(lab: Path) -> PlayerProfile:
    """The player profile the lab at *lab* carries itself (``<lab>/player.yaml``)."""
    import yaml

    path = Path(lab) / FILE
    try:
        raw = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise ProfileError(f"{path}: {exc}") from exc
    return parse(Path(lab).name, raw)


def load(name: str | None = None, examples: Path = EXAMPLES) -> PlayerProfile:
    """The player profile of lab profile *name* (virt-rodeo for None, the
    hosts set up before profiles existed). A named profile without a
    player.yaml is an error: it never gets another product's UIs."""
    import yaml

    if name and not re.match(r"^[a-z0-9][a-z0-9-]{0,63}$", name):
        raise ProfileError(f"not a profile name: {name!r}")
    if name and not has_profile(name, examples):
        raise ProfileError(f"lab profile {name!r} has no {FILE}: the student UI does not know "
                           "what to show for it")
    chosen = name or DEFAULT_PROFILE
    path = examples / example_name(chosen) / FILE
    return parse(chosen, yaml.safe_load(path.read_text()))
