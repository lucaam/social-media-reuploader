"""The Compose files of the VPN (docs/vpn.md) agree with the bot and the chart.

docker-compose.vpn-proxy.yml adds a wireproxy container and points
YTDLP_PROXY at it; docker-compose.vpn-full.yml puts the bot into the network
of a gluetun container. Both pin the same images as the Helm chart.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PROXY_FILE = ROOT / "docker-compose.vpn-proxy.yml"
FULL_FILE = ROOT / "docker-compose.vpn-full.yml"
DIGEST = re.compile(r"^[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}$")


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
    user = str(vpn["user"])
    assert re.fullmatch(r"\$\{VPN_USER:-65532:65532\}", user), user
    # the proxy is not published on the host
    assert "ports" not in vpn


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


def compose_config(*files):
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    env = dict(os.environ)
    env.update(
        BOT_TOKEN="123:test",
        SECRET_KEY="x" * 32,
        VPN_SERVICE_PROVIDER="protonvpn",
    )
    args = ["docker", "compose", "--project-directory", str(ROOT)]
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
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]


def test_compose_merges_the_proxy_override():
    services = compose_config("docker-compose.vpn-proxy.yml")

    assert services["bot"]["environment"]["YTDLP_PROXY"] == "http://vpn:8888"
    assert services["bot"]["ports"]  # the bot keeps its own ports
    assert services["vpn"]["read_only"] is True
    assert "YTDLP_PROXY" not in services["gui"].get("environment", {})


def test_compose_merges_the_full_override():
    services = compose_config("docker-compose.vpn-full.yml")

    assert services["bot"]["network_mode"] == "service:vpn"
    assert not services["bot"].get("ports")
    assert [p["target"] for p in services["vpn"]["ports"]] == [base_bot_port()]
    assert services["vpn"]["environment"]["VPN_SERVICE_PROVIDER"] == "protonvpn"
    assert "network_mode" not in services["gui"]
