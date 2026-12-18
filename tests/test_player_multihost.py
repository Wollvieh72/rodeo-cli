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
