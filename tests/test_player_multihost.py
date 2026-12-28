"""The runner with scripts on several hosts, an env_file and fail-message.

Remote hosts are reached through a stand-in for ssh that runs the program it
gets on stdin with bash, here: the same path as on a lab (shim, variables
there and back, fail-message, timeout, env_file), without a network.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from rodeo.player import agent
from rodeo.player.runner import Runner, check_script_hosts, load_track
from rodeo.player.server import load_config

HOSTS = {"manager": "local", "ops": "root@10.0.1.11", "production": "root@10.0.1.12"}


def _sh(body: str) -> str:
    return "#!/bin/bash\nset -euo pipefail\n" + body + "\n"


def _chapter(root: Path, name: str, scripts: dict[str, str]) -> None:
    d = root / name
    d.mkdir(parents=True)
    (d / "assignment.md").write_text(f"---\nslug: {name[3:]}\ntitle: {name}\n---\nText of {name}\n")
    for fname, body in scripts.items():
        (d / fname).write_text(_sh(body))


@pytest.fixture
def fake_ssh(tmp_path: Path) -> Path:
    """Logs its target, then runs the program from stdin like 'ssh host bash -s' would."""
    log = tmp_path / "ssh.log"
    p = tmp_path / "fake-ssh"
    p.write_text(f'#!/bin/bash\nfor a in "$@"; do last2=$last; last=$a; done\necho "$last2" >> {log}\nexec /bin/bash -s\n')
    p.chmod(0o755)
    return p


def _runner(track: Path, tmp_path: Path, fake_ssh: Path, **kw) -> Runner:
    return Runner(track, tmp_path / "state", home=str(tmp_path), kubeconfig="", script_hosts=HOSTS,
                  ssh_key="/root/.ssh/id_ed25519", ssh_command=(str(fake_ssh),), **kw)


def test_load_track_takes_each_hosts_scripts_in_host_order(tmp_path):
    _chapter(tmp_path, "01-one", {"setup-production": "true", "setup-manager": "true", "check-ops": "true",
                                  "setup-kvm-host": "true"})
    ch = load_track(tmp_path, hosts=list(HOSTS))[0]
    assert [h for h, _ in ch.scripts["setup"]] == ["manager", "production"]
    assert [h for h, _ in ch.scripts["check"]] == ["ops"]
    assert sorted(ch.scripts) == ["check", "setup"]
    # Without hosts: the one host, as before.
    assert [h for h, _ in load_track(tmp_path)[0].scripts["setup"]] == ["kvm-host"]


def test_hosts_run_in_alphabetical_order_whatever_the_config_says(tmp_path, fake_ssh):
    """As on Instruqt, so that a track behaves the same on both."""
    hosts = {"production": "root@production", "ops": "root@ops", "manager": "local"}
    track = tmp_path / "track"
    _chapter(track, "01-one", {f"setup-{h}": f"echo {h}" for h in hosts})
    r = Runner(track, tmp_path / "state", home=str(tmp_path), kubeconfig="", script_hosts=hosts,
               ssh_command=(str(fake_ssh),))
    assert r.enter().results[0].host == "manager+ops+production"
    assert list(check_script_hosts(hosts)) == ["manager", "ops", "production"]


def test_variables_set_on_one_host_are_read_on_another(tmp_path, fake_ssh):
    track = tmp_path / "track"
    _chapter(track, "01-one", {
        "setup-manager": 'agent variable set DSN_INGRESS "dsn.example"',
        "setup-production": 'agent variable set HARBOR_PASSWORD "p@ss w0rd=\'\\"$"\n'
                            'echo "production sees $(agent variable get DSN_INGRESS)"',
        "check-manager": 'test "$(agent variable get HARBOR_PASSWORD)" = "p@ss w0rd=\'\\"$"; echo checked',
    })
    r = _runner(track, tmp_path, fake_ssh)
    entered = r.enter()
    assert entered.ok, entered.results[0].output
    out = entered.results[0].output
    assert out.index("[manager]") < out.index("[production]")
    assert "production sees dsn.example" in out
    assert entered.results[0].host == "manager+production"
    assert r.variables()["HARBOR_PASSWORD"] == "p@ss w0rd='\"$"
    assert r.check().ok
    # Remote hosts are reached by their address from script_hosts, with the key.
    assert (tmp_path / "ssh.log").read_text().split() == ["root@10.0.1.12"]
    assert agent.read_vars(r.vars_file)["DSN_INGRESS"] == "dsn.example"


def test_fail_message_stops_a_check_with_its_text_locally_and_remotely(tmp_path, fake_ssh):
    track = tmp_path / "track"
    _chapter(track, "01-one", {"check-manager": 'fail-message "namespace space-comms is not yet created"\necho after'})
    _chapter(track, "02-two", {"check-production": 'if false; then :; else fail-message "Virtual Cluster missing"; fi\n'
                                                   'echo after'})
    r = _runner(track, tmp_path, fake_ssh)
    r.enter()
    res = r.check()
    assert not res.ok and res.current == 0
    assert "namespace space-comms is not yet created" in res.results[0].output
    assert "after" not in res.results[0].output
    r.skip(1)
    res = r.check()
    assert not res.ok
    assert res.results[0].output.strip() == "Virtual Cluster missing"
    assert res.results[0].exit_code == 1


def test_a_failing_host_stops_the_others(tmp_path, fake_ssh):
    track = tmp_path / "track"
    _chapter(track, "01-one", {"setup-manager": "echo manager ran", "setup-ops": "echo ops failed; exit 3",
                               "setup-production": f"touch {tmp_path}/production-ran"})
    r = _runner(track, tmp_path, fake_ssh)
    res = r.enter()
    assert not res.ok
    assert res.results[0].exit_code == 3 and res.results[0].host == "manager+ops"
    assert not (tmp_path / "production-ran").exists()
    hist = [json.loads(x) for x in (tmp_path / "state" / "history.jsonl").read_text().splitlines()]
    assert hist[-1]["host"] == "manager+ops" and "ops failed" not in json.dumps(hist)


def test_env_file_is_read_on_each_host_and_the_runners_own_values_win(tmp_path, fake_ssh):
    env = tmp_path / "instruqt-rodeo.sh"
    env.write_text('export RANCHER_HOSTNAME="manager"\nexport LATEST_APPCO_NGINX="1.29.1"\nPATH=/nowhere\n'
                   'export HOME=/elsewhere\n')
    track = tmp_path / "track"
    _chapter(track, "01-one", {
        "setup-manager": 'echo "m:$RANCHER_HOSTNAME:$HOME"; command -v agent; agent variable get LATEST_APPCO_NGINX',
        "setup-production": 'echo "p:$RANCHER_HOSTNAME:$HOME"; command -v fail-message; '
                            'agent variable get LATEST_APPCO_NGINX',
    })
    r = _runner(track, tmp_path, fake_ssh, env_file=str(env))
    res = r.enter()
    assert res.ok, res.results[0].output
    out = res.results[0].output
    assert f"m:manager:{tmp_path}" in out and f"p:manager:{tmp_path}" in out
    assert out.count("1.29.1") == 2           # agent get falls back to the env_file's value
    assert "/nowhere" not in out              # PATH still finds the shim and fail-message
    assert "/bin/agent" in out and "/bin/fail-message" in out


def test_agent_get_of_an_unknown_key_fails_on_both_sides(tmp_path, fake_ssh):
    track = tmp_path / "track"
    _chapter(track, "01-one", {"check-manager": "agent variable get NOPE_NOT_SET",
                               "check-production": "true"})
    _chapter(track, "02-two", {"check-production": "agent variable get NOPE_NOT_SET"})
    r = _runner(track, tmp_path, fake_ssh)
    r.enter()
    assert not r.check().ok
    r.skip(1)
    assert not r.check().ok


def test_a_remote_script_past_its_timeout_is_killed_there(tmp_path, fake_ssh):
    track = tmp_path / "track"
    _chapter(track, "01-one", {"check-production": f"sleep 30; touch {tmp_path}/too-late"})
    r = _runner(track, tmp_path, fake_ssh, check_timeout=2)
    r.enter()
    res = r.check()
    assert not res.ok and res.results[0].timed_out
    assert "timed out after 2s" in res.results[0].output
    assert res.results[0].duration < 15
    assert not (tmp_path / "too-late").exists()


def test_without_ssh_the_check_says_so(tmp_path):
    track = tmp_path / "track"
    _chapter(track, "01-one", {"check-production": "true"})
    nossh = tmp_path / "no-ssh"
    nossh.write_text("#!/bin/sh\ncat >/dev/null\necho 'ssh: connect to host 10.0.1.12 port 22: No route' >&2\nexit 255\n")
    nossh.chmod(0o755)
    r = Runner(track, tmp_path / "state", home=str(tmp_path), kubeconfig="", script_hosts=HOSTS,
               ssh_command=(str(nossh),))
    r.enter()
    res = r.check()
    assert not res.ok and res.results[0].exit_code == 255
    assert "no SSH connection to root@10.0.1.12" in res.results[0].output


@pytest.mark.parametrize("hosts", [
    {"manager": "-oProxyCommand=touch /tmp/x"},
    {"manager": "root@host;rm -rf /"},
    {"Manager": "local"},
    {"../x": "local"},
    {},
])
def test_script_hosts_refuses_what_is_not_a_host(hosts):
    with pytest.raises(ValueError):
        check_script_hosts(hosts)


def test_player_config_takes_the_new_keys(tmp_path):
    conf = tmp_path / "player.json"
    conf.write_text(json.dumps({"track_dir": str(tmp_path), "state_dir": str(tmp_path / "s"),
                                "script_hosts": HOSTS, "ssh_key": "/root/.ssh/k", "env_file": "/etc/x.sh"}))
    cfg = load_config(conf)
    assert cfg.script_hosts == HOSTS and cfg.env_file == "/etc/x.sh"
    conf.write_text(json.dumps({"track_dir": str(tmp_path), "state_dir": str(tmp_path / "s"),
                                "script_hosts": {"ops": "-oProxyCommand=x"}}))
    with pytest.raises(ValueError):
        load_config(conf)


# ---- the profile, setup and the host variables ------------------------------------------------

def _profile_raw(**extra) -> dict:
    return {"title": "Three hosts", "uis": [{"key": "rancher", "upstream": "127.0.0.1:443", "tab_port": 443}],
            **extra}


def test_profile_takes_script_hosts_ssh_key_env_file_and_host_variables():
    from rodeo.player import profile as p

    prof = p.parse("rancher", _profile_raw(script_hosts={"manager": "local", "ops": "root@ops"},
                                            ssh_key="/root/.ssh/id_ed25519",
                                            env_file="/etc/profile.d/instruqt-rodeo.sh",
                                            host_variables=["APPCO_USER", "RANCHER_ADMIN"]))
    assert list(prof.script_hosts) == ["manager", "ops"]
    assert prof.host_variables == ("APPCO_USER", "RANCHER_ADMIN")
    for bad in ({"script_hosts": {"ops": "-oProxyCommand=x"}}, {"script_hosts": ["ops"]},
                {"env_file": "relative/x.sh"}, {"env_file": "/etc/../shadow"},
                {"ssh_key": "/root/.ssh/k"},                      # a key without script_hosts
                {"host_variables": ["not-a-name"]}):
        with pytest.raises(p.ProfileError):
            p.parse("rancher", _profile_raw(**bad))


def test_setup_writes_them_into_a_config_the_server_takes(tmp_path):
    from rodeo.player import profile as p
    from rodeo.player import setup as s
    from rodeo.player.server import PlayerConfig

    prof = p.parse("rancher", _profile_raw(script_hosts=HOSTS, ssh_key="/root/.ssh/id_ed25519",
                                            env_file="/etc/profile.d/instruqt-rodeo.sh"))
    cfg = s.player_config(s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=prof))
    assert cfg["script_hosts"] == HOSTS and cfg["env_file"] == "/etc/profile.d/instruqt-rodeo.sh"
    PlayerConfig(**cfg)
    # A profile without them writes none (one host, as before).
    plain = s.player_config(s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=p.parse("x", _profile_raw())))
    assert "script_hosts" not in plain and "env_file" not in plain


def test_chapters_takes_a_track_folder_as_it_is(tmp_path, monkeypatch):
    from rodeo.player import setup as s

    src = tmp_path / "dist"
    _chapter(src, "01-one", {"setup-manager": "true"})
    _chapter(src, "02-two", {"check-production": "true"})
    (src / "assets").mkdir()
    (src / "assets" / "a.png").write_bytes(b"png")
    (src / ".git").mkdir()
    track = tmp_path / "var" / "track"
    track.mkdir(parents=True)
    (track / "stale-from-before").write_text("x")
    monkeypatch.setattr(s, "TRACK_DIR", track)
    assert s.is_track_dir(src) and not s.is_track_dir(tmp_path)
    assert s.install_local_track(src) == ["01-one", "02-two"]
    assert (track / "assets" / "a.png").read_bytes() == b"png"
    assert not (track / ".git").exists() and not (track / "stale-from-before").exists()
    assert oct(track.stat().st_mode & 0o777) == "0o700"
    s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", chapters=str(src)).validate()


def test_host_variables_come_from_each_hosts_environment(tmp_path, fake_ssh):
    env = tmp_path / "env.sh"
    env.write_text('export RANCHER_ADMIN="admin"\nexport APPCO_USER="user@example.com"\nexport EMPTY=""\n')
    track = tmp_path / "track"
    _chapter(track, "01-one", {"setup-manager": "true"})
    r = _runner(track, tmp_path, fake_ssh, env_file=str(env))
    r.set_variable("RANCHER_ADMIN", "set-by-profile")
    found, problem = r.import_host_variables(["RANCHER_ADMIN", "APPCO_USER", "EMPTY", "MISSING"])
    assert problem == ""
    assert found == ["APPCO_USER"]
    assert r.variables()["RANCHER_ADMIN"] == "set-by-profile"   # what is set already stays
    assert r.variables()["APPCO_USER"] == "user@example.com"
    assert not list((tmp_path / "state").glob("import-host-variables*"))
    with pytest.raises(ValueError):
        r.import_host_variables(["X; rm -rf /"])


# ---- a player on another port, upstreams that route by their own name, website tabs ---------

def _ui_profile():
    from rodeo.player import profile as p

    return p.parse("rancher", {"title": "T", "uis": [
        {"key": "rancher", "upstream": "10.43.0.10:443", "tab_port": 443, "tab_hostname": "rancher"},
        {"key": "uplink", "upstream": "10.0.1.12:443", "tab_port": 1, "tab_hostname": "uplink",
         "upstream_host": "uplink.production.abc.rodeo.local"}],
        "values": {"RANCHER_URL": "{ui:rancher}"}})


def test_another_port_is_in_every_address_and_the_caddyfile():
    from rodeo.player import setup as s

    opts = s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=_ui_profile(), port=8443)
    opts.validate()
    cfg = s.player_config(opts)
    assert cfg["public_port"] == 8443
    assert cfg["tab_hosts"]["rancher"] == "https://rancher.1-2-3-4.sslip.io:8443/"
    caddy = s.caddyfile(opts)
    assert "\n1-2-3-4.sslip.io:8443 {" in caddy and "\nrancher.1-2-3-4.sslip.io:8443 {" in caddy
    # No HTTP/3 there: it would bind UDP 8443, which SELinux refuses Caddy (httpd_t) on SLES 16.
    assert "protocols h1 h2" in caddy
    # Products build absolute links from the name the browser used: with its port.
    rancher = caddy.split("rancher.1-2-3-4.sslip.io:8443 {")[1].split("\n}\n")[0]
    assert "header_up Host {hostport}" in rancher and "header_up X-Forwarded-Host {hostport}" in rancher
    script = s.install_script(opts, "/usr/local/bin/rodeo")
    assert "firewall-cmd -q --add-port=8443/tcp" in script
    # SELinux enforcing: Caddy (httpd_t) may connect to the player, ttyd and the UIs.
    assert "setsebool -P httpd_can_network_connect 1" in script
    assert script.index("setsebool") < script.index("systemctl restart rodeo-player")
    from rodeo.player.profile import resolve_values
    assert resolve_values({"U": "{ui:rancher}"}, opts.names, 8443) == {"U": "https://rancher.1-2-3-4.sslip.io:8443/"}
    for bad in (80, 8680, 70000):
        with pytest.raises(ValueError):
            s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=_ui_profile(), port=bad).validate()
    # 443: as before.
    plain = s.caddyfile(s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=_ui_profile()))
    assert "protocols" not in plain
    assert "sslip.io:" not in plain and "{hostport}" not in plain.split("uplink.1-2-3-4")[0]


def test_an_upstream_host_is_sent_upstream_and_mapped_back():
    from rodeo.player import profile as p
    from rodeo.player import setup as s

    caddy = s.caddyfile(s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=_ui_profile(), port=8443))
    uplink = caddy.split("uplink.1-2-3-4.sslip.io:8443 {")[1].split("\n}\n")[0]
    assert "header_up Host uplink.production.abc.rodeo.local" in uplink
    assert "tls_server_name uplink.production.abc.rodeo.local" in uplink
    assert r"header_down Location ^https?://uplink\.production\.abc\.rodeo\.local(:443)?/ https://{hostport}/" in uplink
    assert "header_up Origin" in uplink and "header_down -X-Frame-Options" in uplink
    # The player checks such a UI by that name (the lab host resolves it), not the ingress's default answer.
    cfg = s.player_config(s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=_ui_profile(), port=8443))
    assert cfg["probes"]["uplink"] == "https://uplink.production.abc.rodeo.local:443/"
    assert cfg["probes"]["rancher"] == "https://10.43.0.10:443/"
    with pytest.raises(p.ProfileError):
        p.parse("x", {"title": "T", "uis": [{"key": "a", "upstream": "10.0.0.1:443", "tab_port": 1,
                                              "upstream_host": "bad host;x"}]})


def test_website_tabs_open_the_ui_of_their_first_name_or_a_public_site(tmp_path):
    from rodeo.player.runner import Tab
    from rodeo.player.server import Player, PlayerConfig

    cfg = PlayerConfig(track_dir=str(tmp_path), state_dir=str(tmp_path / "s"), track=False,
                       tab_hosts={"uplink": "https://uplink.1-2-3-4.sslip.io:8443/",
                                  "rancher": "https://rancher.1-2-3-4.sslip.io:8443/"})
    pl = Player(cfg)
    url = pl._tab_url
    assert url(Tab("U", "website", url="https://uplink.production.${_SANDBOX_DNS:-${_SANDBOX_ID}.rodeo.local}")) \
        == "https://uplink.1-2-3-4.sslip.io:8443/"
    assert url(Tab("U", "website", url="https://uplink.production.x.rodeo.local/dash/1")) \
        == "https://uplink.1-2-3-4.sslip.io:8443/dash/1"
    assert url(Tab("A", "website", url="https://apps.rancher.io/")) == "https://apps.rancher.io/"
    assert url(Tab("O", "website", url="https://observability.ops.${_SANDBOX_ID}.rodeo.local")) == ""
    assert url(Tab("R", "browser", hostname="rancher")) == "https://rancher.1-2-3-4.sslip.io:8443/"
    # The health check takes the same UI for such a tab (its probe key), a public site has none.
    key = pl._probe_key
    assert key(Tab("U", "website", url="https://uplink.production.${_SANDBOX_ID}.rodeo.local")) == "uplink"
    assert key(Tab("A", "website", url="https://apps.rancher.io/")) == ""
    assert key(Tab("R", "browser", hostname="rancher")) == "rancher"
    assert key(Tab("T", "terminal", hostname="ops")) == "terminal"


# ---- a terminal tab per host ------------------------------------------------------------------

def _term_profile(**extra):
    from rodeo.player import profile as p

    return p.parse("rancher", _profile_raw(script_hosts=HOSTS, ssh_key="/root/.ssh/id_ed25519",
                                            root_terminals=True, **extra))


def test_root_terminals_open_a_shell_on_the_tabs_host_and_nowhere_else(tmp_path):
    import subprocess

    from rodeo.player import setup as s

    opts = s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=_term_profile())
    script = s.terminal_script(opts)
    path = tmp_path / "term"
    # Stand-ins for bash and ssh: print what would run.
    path.write_text(script.replace("exec /bin/bash -l", "echo LOCAL-SHELL").replace("exec ssh", "echo SSH"))
    run = lambda *a: subprocess.run(["bash", str(path), *a], capture_output=True, text=True, timeout=20)  # noqa: E731
    assert run().stdout.strip() == "LOCAL-SHELL"                   # no arg: the player's own host
    assert run("manager").stdout.strip() == "LOCAL-SHELL"
    out = run("production").stdout
    assert "SSH -tt -i /root/.ssh/id_ed25519" in out and out.strip().endswith("root@10.0.1.12")
    for bad in ("kvm-host", "production;id", "-oProxyCommand=x"):
        r = run(bad)
        assert r.returncode == 2 and "no terminal" in r.stdout
    assert run("ops", "production").returncode == 2
    unit = s.ttyd_unit(opts)
    assert "--url-arg" in unit and s.TERMINAL_CMD in unit and "User=" not in unit
    files = s.install_script(opts, "/usr/local/bin/rodeo")
    assert f"chmod 755 {s.TERMINAL_CMD}" in files
    assert s.player_config(opts)["terminal_hosts"] == list(HOSTS)


def test_without_root_terminals_the_student_shell_stays(tmp_path):
    from rodeo.player import profile as p
    from rodeo.player import setup as s

    plain = s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=p.parse("x", _profile_raw()))
    assert "User=student" in s.ttyd_unit(plain) or f"User={s.STUDENT_USER}" in s.ttyd_unit(plain)
    assert "--url-arg" not in s.ttyd_unit(plain) and s.TERMINAL_CMD not in s.install_script(plain, "rodeo")
    with pytest.raises(p.ProfileError):
        p.parse("x", _profile_raw(root_terminals=True))


def test_terminal_tabs_name_their_host(tmp_path):
    from rodeo.player.server import Player, PlayerConfig

    track = tmp_path / "track"
    d = track / "01-one"
    d.mkdir(parents=True)
    (d / "assignment.md").write_text("---\nslug: one\ntitle: One\ntabs:\n"
                                     "- {title: Rancher Terminal, type: terminal, hostname: manager}\n"
                                     "- {title: Production Terminal, type: terminal, hostname: production}\n"
                                     "- {title: Other, type: terminal, hostname: kvm-host}\n---\nx\n")
    cfg = PlayerConfig(track_dir=str(track), state_dir=str(tmp_path / "s"), script_hosts=HOSTS,
                       terminal_hosts=list(HOSTS))
    urls = [t["url"] for t in Player(cfg).tabs(0)]
    assert urls == ["/terminal/?arg=manager", "/terminal/?arg=production", "/terminal/"]


def test_selinux_tls_goes_to_caddy_state_dir():
    """Under SELinux, httpd_t cannot read systemd credentials: owned-zone TLS goes to Caddy's state dir."""
    from rodeo.player import profile as p, setup as s
    prof = p.parse("r", {"title": "T", "uis": [{"key": "rancher", "upstream": "127.0.0.1:19443", "tab_port": 443}]})
    with_tls = s.install_script(s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=prof,
                                               tls_pem="x"), "rodeo", "root")
    assert "LoadCredential=\\nEnvironment=CREDENTIALS_DIRECTORY=/var/lib/rodeo-player-caddy/tls" in with_tls
    assert 'install -m 600 -o rodeo-player-caddy' in with_tls
    without = s.install_script(s.SetupOptions(base="1-2-3-4.sslip.io", track_ref="", profile=prof), "rodeo", "root")
    assert "Environment=CREDENTIALS_DIRECTORY" not in without
    assert "rm -f /etc/systemd/system/rodeo-player-caddy.service.d/selinux-tls.conf" in without
