"""The Compose files of the VPN (docs/vpn.md) agree with the bot and the chart.

docker-compose.vpn-proxy.yml adds a wireproxy container, checked first by
the same script as the chart (files/vpn-render.sh), and points YTDLP_PROXY at
it; docker-compose.vpn-full.yml puts the bot into the network of a gluetun
container started by the script of the chart (files/vpn-gluetun-start.sh).
Both pin the same images as the Helm chart. The scripts, the files git must
never track, the Renovate rules of the images and the security advice of the
docs are checked here too.
"""

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "charts" / "social-media-reuploader"
PROXY_FILE = ROOT / "docker-compose.vpn-proxy.yml"
FULL_FILE = ROOT / "docker-compose.vpn-full.yml"
RENDER_SCRIPT = CHART / "files" / "vpn-render.sh"
GLUETUN_SCRIPT = CHART / "files" / "vpn-gluetun-start.sh"
DIGEST = re.compile(r"^[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}$")
# Throwaway placeholders, not keys.
WG_FILE = """\
[Interface]
# Key for smr-bot
PrivateKey = cHJpdmF0ZS1rZXktb2YtdGhlLXRlc3RzLW5vdC1yZWFsLQ==
Address = 10.2.0.2/32
DNS = 10.2.0.1

[Peer]
PublicKey = cHVibGljLWtleS1vZi10aGUtdGVzdHMtbm90LXJlYWwtLQ==
AllowedIPs = 0.0.0.0/0
Endpoint = 192.0.2.1:51820
"""


class ComposeLoader(yaml.SafeLoader):
    """SafeLoader that keeps Compose's `!reset` / `!override` merge tags."""


def _tagged(tag):
    def construct(loader, node):
        if isinstance(node, yaml.SequenceNode):
            value = loader.construct_sequence(node)
        elif isinstance(node, yaml.MappingNode):
            value = loader.construct_mapping(node)
        else:
            value = loader.construct_scalar(node)
        return {tag: value}

    return construct


for _tag in ("!reset", "!override"):
    ComposeLoader.add_constructor(_tag, _tagged(_tag))


def load(path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=ComposeLoader)


def chart_vpn():
    values = ROOT / "charts" / "social-media-reuploader" / "values.yaml"
    return yaml.safe_load(values.read_text(encoding="utf-8"))["vpn"]


def chart_image(image):
    return f"{image['repository']}:{image['tag']}@{image['digest']}"


def split_mount(mount):
    """``(target, source)`` of a short volume syntax (source may hold ``:-``)."""
    mount = mount.removesuffix(":ro").removesuffix(":rw")
    source, target = mount.rsplit(":", 1)
    return target, source


def base_bot_port():
    """Container port the base docker-compose.yml publishes for the bot."""
    base = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    (mapping,) = base["services"]["bot"]["ports"]
    return int(str(mapping).rsplit(":", 1)[1])


# --- proxy mode -------------------------------------------------------------


def test_proxy_pins_the_wireproxy_image_of_the_chart():
    image = load(PROXY_FILE)["services"]["vpn"]["image"]

    assert DIGEST.match(image), image
    assert image == chart_image(chart_vpn()["proxy"]["image"])


def test_proxy_container_runs_without_privileges():
    vpn = load(PROXY_FILE)["services"]["vpn"]

    assert vpn["read_only"] is True
    assert vpn["cap_drop"] == ["ALL"]
    assert "cap_add" not in vpn
    assert "privileged" not in vpn
    assert "no-new-privileges:true" in vpn["security_opt"]
    # the owner of the WireGuard file (mode 600), required: no world-readable key
    user = str(vpn["user"])
    assert re.fullmatch(r"\$\{VPN_USER:\?[^}]+\}", user), user
    # the proxy is not published on the host
    assert "ports" not in vpn


def test_the_wireguard_file_is_checked_before_wireproxy_starts():
    services = load(PROXY_FILE)["services"]
    check, vpn = services["vpn-check"], services["vpn"]
    base = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))

    # the bot image of docker-compose.yml runs the script of the chart
    assert check["image"] == base["x-app"]["image"]
    assert check["command"] == ["/bin/sh", "/vpn/render.sh", "--check"]
    mounts = dict(map(split_mount, check["volumes"]))
    assert (ROOT / mounts["/vpn/render.sh"]).resolve() == RENDER_SCRIPT
    # the same file wireproxy reads, as the same user
    assert (
        mounts["/etc/wireguard/wg0.conf"]
        == dict(map(split_mount, vpn["volumes"]))["/etc/wireproxy/wg0.conf"]
    )
    assert check["user"] == vpn["user"]
    assert all(mount.endswith(":ro") for mount in check["volumes"])
    # one-shot, without network or privileges
    assert check["network_mode"] == "none"
    assert check["restart"] == "no"
    assert check["read_only"] is True
    assert check["cap_drop"] == ["ALL"]
    assert check["healthcheck"] == {"disable": True}
    # wireproxy starts only after a successful check
    assert vpn["depends_on"]["vpn-check"] == {
        "condition": "service_completed_successfully"
    }


def test_bot_uses_the_wireproxy_http_proxy():
    services = load(PROXY_FILE)["services"]
    proxy = services["bot"]["environment"]["YTDLP_PROXY"]
    assert proxy.startswith("http://vpn:")  # http(s): the share-link resolver uses it
    port = int(proxy.rsplit(":", 1)[1])

    mounts = dict(map(split_mount, services["vpn"]["volumes"]))
    config = mounts["/etc/wireproxy/wireproxy.conf"]
    assert services["vpn"]["command"] == [
        "--config",
        "/etc/wireproxy/wireproxy.conf",
    ]
    text = (ROOT / config).read_text(encoding="utf-8")
    assert re.search(r"(?m)^WGConfig = /etc/wireproxy/wg0\.conf$", text)
    assert "/etc/wireproxy/wg0.conf" in mounts
    assert re.search(rf"(?m)^\[http\]\nBindAddress = 0\.0\.0\.0:{port}$", text)
    assert services["bot"]["depends_on"]["vpn"]["condition"] == "service_started"


def test_the_wireguard_file_is_mounted_read_only():
    vpn = load(PROXY_FILE)["services"]["vpn"]
    mounts = dict(map(split_mount, vpn["volumes"]))

    assert mounts["/etc/wireproxy/wg0.conf"] == "${VPN_WIREGUARD_CONF:-./wg0.conf}"
    assert all(mount.endswith(":ro") for mount in vpn["volumes"])
    # a tmpfs over the VOLUME of the image: no anonymous volume left behind
    assert any(entry.split(":")[0] == "/etc/wireproxy" for entry in vpn["tmpfs"])


# --- full mode -----------------------------------------------------------------


def test_full_pins_the_gluetun_image_of_the_chart():
    image = load(FULL_FILE)["services"]["vpn"]["image"]

    assert DIGEST.match(image), image
    assert image == chart_image(chart_vpn()["full"]["image"])


def test_gluetun_gets_the_capabilities_of_the_chart_only():
    vpn = load(FULL_FILE)["services"]["vpn"]
    chart = chart_vpn()["full"]["securityContext"]["capabilities"]

    assert vpn["cap_drop"] == ["ALL"]
    assert vpn["cap_add"] == chart["add"]
    assert "privileged" not in vpn
    assert vpn["devices"] == ["/dev/net/tun:/dev/net/tun"]


def test_bot_lives_in_the_network_of_gluetun():
    services = load(FULL_FILE)["services"]
    bot, vpn = services["bot"], services["vpn"]
    port = base_bot_port()

    assert bot["network_mode"] == "service:vpn"
    # network_mode excludes published ports: the vpn service publishes them
    assert bot["ports"] == {"!reset": []}
    assert vpn["ports"] == [f"${{BIND_ADDRESS:-127.0.0.1}}:{port}:{port}"]
    assert bot["depends_on"]["vpn"] == {"condition": "service_healthy", "restart": True}
    # the kill switch lets probes, metrics and the webhook in
    assert str(port) in vpn["environment"]["FIREWALL_INPUT_PORTS"].split(",")


def test_gluetun_control_server_stays_inside_the_container_network():
    env = load(FULL_FILE)["services"]["vpn"]["environment"]

    assert env["HTTP_CONTROL_SERVER_ADDRESS"].startswith("127.0.0.1:")
    assert env["HEALTH_SERVER_ADDRESS"] == "127.0.0.1:9999"
    # the start script sets the role of the control server, never .env
    assert "HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE" not in env
    assert "HTTP_CONTROL_SERVER_AUTH_CONFIG_FILEPATH" not in env


def test_gluetun_keeps_its_kill_switch_and_runs_the_start_script_of_the_chart():
    vpn = load(FULL_FILE)["services"]["vpn"]

    assert (
        vpn["environment"]["FIREWALL_ENABLED_DISABLING_IT_SHOOTS_YOU_IN_YOUR_FOOT"]
        == "on"
    )
    for key in ("FIREWALL_VPN_INPUT_PORTS", "EXTRA_SUBNETS"):
        assert key not in vpn["environment"]
    assert vpn["entrypoint"] == ["/bin/sh", "/vpn/gluetun-start.sh"]
    mounts = dict(map(split_mount, vpn["volumes"]))
    assert (ROOT / mounts["/vpn/gluetun-start.sh"]).resolve() == GLUETUN_SCRIPT
    assert vpn["volumes"] == [
        f"{mounts['/vpn/gluetun-start.sh']}:/vpn/gluetun-start.sh:ro"
    ]


# --- scripts shared by the chart and Compose ------------------------------------------


def _sh():
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no POSIX shell")
    return sh


def run_render(tmp_path, text, *args, check_alive="1.1.1.1"):
    src = tmp_path / "wg0.conf"
    src.write_text(text, encoding="utf-8")
    dst = tmp_path / "wireproxy-wg0.conf"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "VPN_WIREGUARD_FILE": str(src),
        "VPN_WIREPROXY_FILE": str(dst),
        "CHECK_ALIVE": check_alive,
        "CHECK_ALIVE_INTERVAL": "10",
    }
    result = subprocess.run(
        [_sh(), str(RENDER_SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result, dst


def test_render_adds_checkalive_to_a_complete_file(tmp_path):
    result, dst = run_render(tmp_path, WG_FILE)

    assert result.returncode == 0, result.stderr
    assert "CheckAlive = 1.1.1.1" in result.stdout
    lines = dst.read_text(encoding="utf-8").splitlines()
    at = lines.index("[Interface]")
    assert lines[at + 1 : at + 3] == ["CheckAlive = 1.1.1.1", "CheckAliveInterval = 10"]
    # the copy holds the private key: owner only
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("drop", "message"),
    [
        ("DNS = ", "no DNS line"),
        ("PrivateKey = ", "no PrivateKey"),
        ("Endpoint = ", "no Endpoint"),
        ("[Peer]", "no [Peer] section"),
    ],
)
@pytest.mark.parametrize("args", [(), ("--check",)])
def test_render_refuses_an_incomplete_file(tmp_path, drop, message, args):
    text = "".join(
        line for line in WG_FILE.splitlines(True) if not line.startswith(drop)
    )
    result, dst = run_render(tmp_path, text, *args)

    assert result.returncode == 1
    assert message in result.stderr
    assert not dst.exists()


def test_render_check_only_writes_nothing(tmp_path):
    """The vpn-check service of Compose: a complete file passes, nothing is written."""
    result, dst = run_render(tmp_path, WG_FILE, "--check")

    assert result.returncode == 0, result.stderr
    assert "the WireGuard file is complete" in result.stdout
    assert not dst.exists()


def test_the_dns_line_is_what_keeps_wireproxy_lookups_in_the_tunnel():
    text = RENDER_SCRIPT.read_text(encoding="utf-8")

    assert re.search(r"(?m)^has '\^dns=\.' \|\| fail .*outside the tunnel", text)


def run_gluetun_start(tmp_path):
    """files/vpn-gluetun-start.sh with stubs for `ip` and gluetun."""
    script = GLUETUN_SCRIPT.read_text(encoding="utf-8")
    assert script.count("exec /gluetun-entrypoint") == 1
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    ip_log = tmp_path / "ip.log"
    # two stale IPv4 rules of a previous gluetun, no IPv6 one
    (bin_dir / "ip").write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$IP_LOG"\n'
        'if [ "$*" = "rule del table 51820" ]; then\n'
        '  [ "$(grep -c "^rule del table 51820$" "$IP_LOG")" -le 2 ]\n'
        "  exit\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    (bin_dir / "ip").chmod(0o755)
    gluetun = tmp_path / "gluetun-entrypoint"
    gluetun.write_text(
        "#!/bin/sh\n"
        '{ printf "role=%s\\n" "$HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE";'
        ' printf "key=%s\\n" "${key-unset}"; printf "args=%s\\n" "$*";'
        ' printf "rules=%s\\n" "$(wc -l < "$IP_LOG")"; } > "$OUT"\n',
        encoding="utf-8",
    )
    gluetun.chmod(0o755)
    start = tmp_path / "start.sh"
    start.write_text(
        script.replace("exec /gluetun-entrypoint", f"exec {gluetun}"), encoding="utf-8"
    )
    out = tmp_path / "out.txt"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "IP_LOG": str(ip_log),
        "OUT": str(out),
    }
    result = subprocess.run(
        [_sh(), str(start), "extra-arg"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    seen = dict(
        line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines()
    )
    return result, seen, ip_log.read_text(encoding="utf-8").splitlines()


def test_gluetun_start_removes_stale_rules_before_gluetun_starts(tmp_path):
    _, seen, calls = run_gluetun_start(tmp_path)

    # every stale rule is gone before gluetun runs (no race with its own)
    assert calls == ["rule del table 51820"] * 3 + ["-6 rule del table 51820"]
    assert seen["rules"].strip() == "4"
    assert seen["args"] == "extra-arg"


def test_gluetun_start_locks_the_control_server_with_a_random_key(tmp_path):
    result, seen, _ = run_gluetun_start(tmp_path / "a")
    role = json.loads(seen["role"])

    assert role["auth"] == "apikey"
    assert re.fullmatch(r"[A-Za-z0-9]{32}", role["apikey"])
    # the key is never printed, and only gluetun gets it
    assert role["apikey"] not in result.stdout + result.stderr
    assert seen["key"] == "unset"
    _, again, _ = run_gluetun_start(tmp_path / "b")
    assert json.loads(again["role"])["apikey"] != role["apikey"]


def test_gluetun_needs_a_provider_and_takes_protonvpn_settings_from_env():
    env = load(FULL_FILE)["services"]["vpn"]["environment"]

    assert env["VPN_SERVICE_PROVIDER"].startswith("${VPN_SERVICE_PROVIDER:?")
    assert env["VPN_TYPE"] == "${VPN_TYPE:-wireguard}"
    example = (ROOT / "examples" / "vpn" / "compose-vpn.env.example").read_text(
        encoding="utf-8"
    )
    names = re.findall(r"(?m)^#? ?([A-Z][A-Z0-9_]+)=", example)
    assert {"WIREGUARD_PRIVATE_KEY", "FREE_ONLY", "SERVER_COUNTRIES"} <= set(names)
    for name in names:
        if name in {"VPN_WIREGUARD_CONF", "VPN_USER", "VPN_OUTBOUND_SUBNETS"}:
            continue  # interpolated by the Compose files, not passed through
        assert name in env, f"{name} of the example never reaches gluetun"


# --- merged configuration (needs the docker compose CLI) ---------------------------


def run_compose_config(files, **overrides):
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    env = dict(os.environ)
    env.update(
        BOT_TOKEN="123:test",
        SECRET_KEY="x" * 32,
        VPN_SERVICE_PROVIDER="protonvpn",
        VPN_USER="1000:1000",
    )
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    # --env-file: a .env of the checkout must not change the result
    args = [
        "docker",
        "compose",
        "--project-directory",
        str(ROOT),
        "--env-file",
        os.devnull,
    ]
    for name in ("docker-compose.yml", *files):
        args += ["-f", str(ROOT / name)]
    try:
        result = subprocess.run(
            [*args, "config", "--format", "json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"docker compose unavailable: {exc}")
    if result.returncode != 0 and "is not a docker command" in result.stderr:
        pytest.skip("the docker compose plugin is not installed")
    return result


def compose_config(*files):
    result = run_compose_config(files)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]


def test_compose_merges_the_proxy_override():
    services = compose_config("docker-compose.vpn-proxy.yml")

    assert services["bot"]["environment"]["YTDLP_PROXY"] == "http://vpn:8888"
    assert services["bot"]["ports"]  # the bot keeps its own ports
    assert services["vpn"]["read_only"] is True
    assert services["vpn"]["user"] == "1000:1000"
    assert services["vpn"]["depends_on"]["vpn-check"]["condition"] == (
        "service_completed_successfully"
    )
    assert services["vpn-check"]["network_mode"] == "none"
    assert "YTDLP_PROXY" not in services["gui"].get("environment", {})


def test_compose_proxy_override_needs_the_owner_of_the_wireguard_file():
    result = run_compose_config(("docker-compose.vpn-proxy.yml",), VPN_USER=None)

    assert result.returncode != 0
    assert "Set VPN_USER in .env to the owner of the WireGuard file" in result.stderr


def test_compose_merges_the_full_override():
    services = compose_config("docker-compose.vpn-full.yml")

    assert services["bot"]["network_mode"] == "service:vpn"
    assert not services["bot"].get("ports")
    assert [p["target"] for p in services["vpn"]["ports"]] == [base_bot_port()]
    assert services["vpn"]["environment"]["VPN_SERVICE_PROVIDER"] == "protonvpn"
    assert services["vpn"]["entrypoint"] == ["/bin/sh", "/vpn/gluetun-start.sh"]
    (mount,) = services["vpn"]["volumes"]
    assert Path(mount["source"]).resolve() == GLUETUN_SCRIPT
    assert mount["read_only"] is True
    assert "network_mode" not in services["gui"]


# --- files that hold VPN keys never reach git ----------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "wg0.conf",  # the default VPN_WIREGUARD_CONF of Compose
        "proton.conf",  # the name used by docs/vpn.md
        "protonvpn-NL-FREE-1.conf",
        "NL-FREE-1.conf",
        "vpn-full.env",  # the env file of the gluetun Secret
        "examples/vpn/vpn-full.env",
        "examples/vpn/wg0.conf",
        "examples/vpn/proton-nl.conf",
        ".env",
    ],
)
def test_vpn_key_files_are_ignored_by_git(path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    result = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "--no-index", "-q", path],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode == 128:
        pytest.skip(f"not a git checkout: {result.stderr.strip()}")
    assert result.returncode == 0, f"{path} would be committed"


@pytest.mark.parametrize(
    "path",
    [
        "examples/vpn/wireproxy.conf",
        "examples/vpn/wg0.conf.example",
        "examples/vpn/vpn-full.env.example",
        "examples/vpn/compose-vpn.env.example",
    ],
)
def test_vpn_examples_stay_tracked(path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    result = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "--no-index", "-q", path],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode == 128:
        pytest.skip(f"not a git checkout: {result.stderr.strip()}")
    assert (ROOT / path).is_file()
    assert result.returncode == 1, f"{path} is ignored by git"


# --- Renovate: the VPN images ship in the chart, pinned twice ----------------------------

VPN_IMAGES = {"ghcr.io/qdm12/gluetun", "ghcr.io/windtf/wireproxy"}


def renovate():
    return json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))


def test_renovate_updates_tag_and_digest_of_the_vpn_images_in_values():
    (manager,) = [
        m
        for m in renovate()["customManagers"]
        if any("values" in p for p in m["managerFilePatterns"])
    ]
    assert manager["datasourceTemplate"] == "docker"
    (pattern,) = manager["matchStrings"]
    regex = re.compile(pattern.replace("(?<", "(?P<"))
    values = (CHART / "values.yaml").read_text(encoding="utf-8")
    found = {
        m["depName"]: f"{m['depName']}:{m['currentValue']}@{m['currentDigest']}"
        for m in regex.finditer(values)
    }
    vpn = chart_vpn()
    assert found == {
        "ghcr.io/qdm12/gluetun": chart_image(vpn["full"]["image"]),
        "ghcr.io/windtf/wireproxy": chart_image(vpn["proxy"]["image"]),
    }


def test_renovate_groups_the_vpn_images_as_fix_deps():
    rules = renovate()["packageRules"]
    (group,) = [r for r in rules if r.get("groupName") == "VPN sidecar images"]
    assert set(group["matchPackageNames"]) == VPN_IMAGES
    assert group["semanticCommitType"] == "fix"
    assert group["semanticCommitScope"] == "deps"
    # no file filter: values.yaml and both Compose files go into one pull request
    assert "matchFileNames" not in group
    (helm_values,) = [r for r in rules if r.get("matchManagers") == ["helm-values"]]
    assert set(helm_values["matchPackageNames"]) == VPN_IMAGES
    assert helm_values["enabled"] is False
    # later rules win: nothing after the group turns them back into chore(deps)
    for rule in rules[rules.index(group) + 1 :]:
        if VPN_IMAGES & set(rule.get("matchPackageNames", [])):
            assert "semanticCommitType" not in rule


# --- lint and CI coverage -----------------------------------------------------------------


def test_check_yaml_skips_only_the_compose_file_with_merge_tags():
    config = yaml.safe_load(
        (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    (hook,) = [
        h for repo in config["repos"] for h in repo["hooks"] if h["id"] == "check-yaml"
    ]
    exclude = re.compile(hook["exclude"])
    assert exclude.search("docker-compose.vpn-full.yml")
    assert "--unsafe" not in hook.get("args", [])
    for checked in ("docker-compose.yml", "docker-compose.vpn-proxy.yml", "mkdocs.yml"):
        assert not exclude.search(checked)


def test_ci_lints_and_validates_both_vpn_modes():
    modes = set()
    for path in (CHART / "ci").glob("*-values.yaml"):
        values = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        vpn = values.get("vpn") or {}
        if vpn.get("enabled"):
            modes.add(vpn.get("mode", "proxy"))
    assert modes == {"proxy", "full"}


# --- docs: the security advice of the VPN --------------------------------------------------

VPN_DOCS = [
    ROOT / "docs" / "vpn.md",
    ROOT / "examples" / "vpn" / "values-full.yaml",
    ROOT / "examples" / "vpn" / "compose-vpn.env.example",
    ROOT / "examples" / "vpn" / "vpn-full.env.example",
    CHART / "templates" / "NOTES.txt",
    CHART / "values.yaml",
    PROXY_FILE,
    FULL_FILE,
]


@pytest.mark.parametrize("path", VPN_DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_private_key_on_the_command_line_nor_world_readable(path):
    text = path.read_text(encoding="utf-8")

    assert not re.search(r"--from-literal=\S*(PRIVATE_KEY|PASSWORD)", text)
    assert not re.search(r"\b644\b|chmod [ao]\+r|leggibile da tutti", text)


def test_docs_create_the_gluetun_secret_from_a_600_env_file():
    docs = (ROOT / "docs" / "vpn.md").read_text(encoding="utf-8")

    assert "--from-env-file=vpn-full.env" in docs
    assert "install -m 600 examples/vpn/vpn-full.env.example vpn-full.env" in docs
    assert 'echo "VPN_USER=$(id -u):$(id -g)" >> .env' in docs


def test_docs_explain_the_risks_left():
    docs = (ROOT / "docs" / "vpn.md").read_text(encoding="utf-8")

    # Pod Security "privileged" admits any pod: a namespace of its own
    assert "pod-security.kubernetes.io/warn=restricted" in docs
    assert "namespace dedicato" in docs
    # what the logs show
    assert "6 caratteri della chiave privata" in docs
    assert "Health metric request" in docs
    # what is reachable on the pod address, and the policies against it
    assert "vpn.networkPolicy.ingress.enabled" in docs
    assert "vpn.networkPolicy.egress.enabled" in docs
    # Compose proxy mode: no DNS line, no start
    assert "vpn-check" in docs
    # provenance of the wireproxy image (no signature)
    assert "docker buildx imagetools inspect" in docs
    assert "buildkit_metadata.vcs" in docs
