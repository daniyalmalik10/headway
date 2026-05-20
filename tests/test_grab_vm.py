"""deploy/oci/grab_vm.sh against a fake `oci`, so no Oracle account is needed."""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "deploy" / "oci" / "grab_vm.sh"
pytestmark = pytest.mark.skipif(not shutil.which("jq"), reason="needs jq")

# Reads its world from $FAKE/world.json. Each launch takes the next entry of "launches".
FAKE_OCI = """#!{python}
import json, os, sys
from pathlib import Path
d = Path(os.environ["FAKE"]); w = json.loads((d / "world.json").read_text()); a = sys.argv[1:]
def opt(n): return a[a.index(n) + 1]
def out(x): print(json.dumps({{"data": x}})); sys.exit()
def vm(v): return {{"id": v["id"], "lifecycle-state": v.get("state", "RUNNING"),
    "shape": "VM.Standard.A1.Flex",
    "shape-config": {{"ocpus": float(v["ocpus"]), "memory-in-gbs": float(v["mem"])}}}}
cmd = " ".join(a)
if "region-subscription" in cmd: out([{{"is-home-region": True, "region-name": w["home"]}}])
if "image get" in cmd: out({{"operating-system": "Canonical Ubuntu",
    "operating-system-version": "24.04", "display-name": w["image"]}})
if "availability-domain list" in cmd: out([{{"name": f"AD-{{i}}"}} for i in (1, 2, 3)])
if "structured-search" in cmd:
    kind = opt("--query-text").split()[1]
    out({{"items": [{{"identifier": v["id"]}} for v in w[kind]]}})
if "boot-volume get" in cmd:
    out({{"size-in-gbs": w["bootvolume"][0]["gb"], "lifecycle-state": "AVAILABLE"}})
if "list-vnics" in cmd: out([{{"public-ip": "192.0.2.10"}}])
if "instance get" in cmd: out(next(vm(v) for v in w["instance"] if v["id"] == opt("--instance-id")))
if "instance list" in cmd:
    named = [vm(v) for v in w["instance"] if v.get("name") == opt("--display-name")]
    if named: out(named)
    sys.exit()  # like the real CLI, which prints nothing for an empty list
if "instance launch" in cmd:
    assert "--no-retry" in a
    with open(d / "launches.log", "a") as f: f.write(opt("--availability-domain") + chr(10))
    (d / "user-data").write_text(Path(opt("--user-data-file")).read_text())
    (d / "launch.json").write_text(json.dumps(a))
    result = w["launches"].pop(0)
    if result in ("ok", "timeout-but-created"):
        w["instance"].append({{"id": "new", "name": "headway", "ocpus": 1, "mem": 6}})
    (d / "world.json").write_text(json.dumps(w))
    if result == "ok": out({{"id": "new"}})
    sys.exit("RequestException: timed out" if "timeout" in result else "ServiceError: " + result)
sys.exit("unexpected call: " + cmd)
"""
CAPACITY = '{"code": "InternalError", "message": "Out of host capacity.", "status": 500}'
BUSY = '{"code": "TooManyRequests", "status": 429}'
AUTH = '{"code": "NotAuthenticated", "status": 401}'


class Fake:
    def __init__(self, tmp: Path):
        self.dir = tmp
        self.world = {
            "home": "eu-frankfurt-1",
            "image": "Canonical-Ubuntu-24.04-aarch64-2026.11.30-0",
            "instance": [],
            "bootvolume": [],
            "volume": [],
            "launches": ["ok"],
        }
        (tmp / "bin").mkdir()
        oci = tmp / "bin" / "oci"
        oci.write_text(FAKE_OCI.format(python=sys.executable))
        oci.chmod(0o755)
        key = tmp / "key.pub"
        key.write_text("ssh-ed25519 AAAA test\n")
        self.env = {
            "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
            "HOME": str(tmp),
            "FAKE": str(tmp),
            "HEADWAY_OCI_STATE": str(tmp / "state"),
            "HEADWAY_OCI_ENV": str(tmp / "oci.env"),
            "OCI_COMPARTMENT_ID": "compartment",
            "OCI_SUBNET_ID": "subnet",
            "OCI_IMAGE_ID": "image",
            "SSH_PUBLIC_KEY_PATH": str(key),
            "HEADWAY_USER_AGENT": "headway/0.1 (+https://example.org; contact: ops@example.org)",
            "RETRY_INTERVAL_S": "0",
            "AD_PAUSE_S": "0",
            "POLL_S": "0",
        }

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        (self.dir / "world.json").write_text(json.dumps(self.world))
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    @property
    def launches(self) -> list[str]:
        log = self.dir / "launches.log"
        return log.read_text().split() if log.exists() else []


@pytest.fixture
def fake(tmp_path: Path) -> Fake:
    return Fake(tmp_path)


def test_cycles_domains_until_there_is_capacity(fake: Fake) -> None:
    fake.world["launches"] = [CAPACITY] * 4 + ["ok"]
    r = fake.run()
    assert r.returncode == 0, r.stderr
    assert fake.launches == ["AD-1", "AD-2", "AD-3", "AD-1", "AD-2"]
    assert "PUBLIC IP: 192.0.2.10" in r.stdout
    assert (fake.dir / "state" / "ip").read_text() == "192.0.2.10\n"
    args = json.loads((fake.dir / "launch.json").read_text())
    config = json.loads(args[args.index("--shape-config") + 1])
    assert config == {"ocpus": 1, "memoryInGBs": 6}
    assert args[args.index("--shape") + 1] == "VM.Standard.A1.Flex"


def test_cloud_init_gets_the_settings_but_leaves_no_copy(fake: Fake) -> None:
    assert fake.run().returncode == 0
    user_data = (fake.dir / "user-data").read_text()
    assert user_data.startswith("#cloud-config\n")
    blob = re.search(r"encoding: b64\n\s+content: (\S+)", user_data)
    assert blob
    settings = base64.b64decode(blob[1]).decode().splitlines()
    assert f"HEADWAY_USER_AGENT={fake.env['HEADWAY_USER_AGENT']}" in settings
    assert "HEADWAY_BRANCH=main" in settings
    assert [p.name for p in (fake.dir / "state").iterdir()] == ["ip"]


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"OCI_SHAPE": "VM.Standard.E5.Flex"}, "refused"),
        ({"OCI_SHAPE": "VM.Standard.A2.Flex"}, "refused"),
        ({"OCI_OCPUS": "3"}, "3 OCPUs"),
        ({"OCI_MEMORY_GB": "13"}, "13 GB of memory"),
        ({"OCI_BOOT_VOLUME_GB": "201"}, "201 GB of disk"),
        ({"HEADWAY_USER_AGENT": "x (contact: <you@example.com>)"}, "placeholder"),
        ({"OCI_SUBNET_ID": ""}, "OCI_SUBNET_ID is not set"),
    ],
)
def test_refuses_bad_or_paid_settings(fake: Fake, env: dict[str, str], message: str) -> None:
    r = fake.run(**env)
    assert r.returncode == 1 and message in r.stderr
    assert fake.launches == []


def test_counts_what_already_exists(fake: Fake) -> None:
    fake.world["instance"] = [{"id": "other", "name": "other", "ocpus": 2, "mem": 12}]
    r = fake.run()
    assert r.returncode == 1 and "3 OCPUs in total" in r.stderr
    fake.world["instance"] = []
    fake.world["bootvolume"] = [{"id": "disk", "gb": 160}]
    r = fake.run()
    assert r.returncode == 1 and "210 GB of disk in total" in r.stderr
    assert fake.launches == []


def test_refuses_wrong_region_image_or_private_key(fake: Fake) -> None:
    fake.world["home"] = "us-ashburn-1"
    assert "home region" in fake.run().stderr
    fake.world.update(home="eu-frankfurt-1", image="Canonical-Ubuntu-24.04-2026.11.30-0")
    assert "aarch64" in fake.run().stderr
    private = fake.dir / "key"
    private.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    assert "public key" in fake.run(SSH_PUBLIC_KEY_PATH=str(private)).stderr
    assert fake.launches == []


def test_stops_on_errors_that_retrying_cannot_fix(fake: Fake) -> None:
    fake.world["launches"] = [AUTH]
    r = fake.run()
    assert r.returncode == 1 and "NotAuthenticated" in r.stderr
    assert fake.launches == ["AD-1"]


def test_backs_off_when_busy_then_continues(fake: Fake) -> None:
    fake.world["launches"] = [BUSY, "ok"]
    r = fake.run()
    assert r.returncode == 0 and "busy" in r.stdout
    assert fake.launches == ["AD-1", "AD-1"]


def test_never_creates_a_second_vm(fake: Fake) -> None:
    fake.world["launches"] = ["timeout-but-created", "ok"]
    r = fake.run()
    assert r.returncode == 0 and "192.0.2.10" in r.stdout
    assert fake.launches == ["AD-1"]
    (fake.dir / "launches.log").unlink()
    fake.world["instance"] = [{"id": "old", "name": "headway", "ocpus": 1, "mem": 6}]
    r = fake.run()
    assert r.returncode == 0 and "already exists" in r.stdout
    assert fake.launches == []


def test_check_creates_nothing_and_a_second_copy_is_refused(fake: Fake) -> None:
    r = fake.run("--check")
    assert r.returncode == 0 and "all checks passed" in r.stdout
    lock = fake.dir / "state" / "lock"
    lock.mkdir()
    (lock / "pid").write_text(str(os.getpid()))
    r = fake.run()
    assert r.returncode == 1 and "already running" in r.stderr
    assert fake.launches == []


def test_env_file_is_read_as_data_and_the_environment_wins(fake: Fake) -> None:
    (fake.dir / "oci.env").write_text(
        f"OCI_SUBNET_ID=$(touch {fake.dir}/pwned)\nOCI_IMAGE_ID=from-file\nPATH=/nowhere\n"
    )
    r = fake.run(OCI_SUBNET_ID="")
    assert r.returncode == 0, r.stderr
    assert not (fake.dir / "pwned").exists()
    args = json.loads((fake.dir / "launch.json").read_text())
    assert args[args.index("--subnet-id") + 1].startswith("$(touch")
    assert args[args.index("--image-id") + 1] == "image"
