"""Publish the package allowlist and print public Windows bootstrap instructions."""
import argparse
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import ssl
import tempfile
from urllib.parse import urlsplit

from .cloud_actor import read_bytes
from .fs_compat import ensure_private_dir, private_tempdir
from .invitation import actor_name, authority
from .store import Fault


LIMIT = 4 * 1024 * 1024
PATH = "/api/pair/setup/"
ARCHIVE = re.compile(r"[0-9a-f]{64}\.zip\Z")
CURRENT = PATH + "current.json"
SELECTION_FILE = "current-worker.sha256"
WINDOWS_PATH = PATH + "windows/"
WINDOWS_LIMIT = 24 * 1024 * 1024


def read_public(state, path):
    windows = path.startswith(WINDOWS_PATH)
    prefix = WINDOWS_PATH if windows else PATH
    name = path.removeprefix(prefix)
    if not path.startswith(prefix) or not ARCHIVE.fullmatch(name):
        raise Fault(404, "没有此接入包")
    folder, limit = ("windows-receivers", WINDOWS_LIMIT) if windows else ("public-workers", LIMIT)
    try:
        data = read_bytes(state / "pairing" / folder / name, limit)
    except (OSError, ValueError):
        raise Fault(404, "接入包尚未发布") from None
    if sha256(data).hexdigest() != name[:-4]:
        raise Fault(409, "已发布文件的摘要不一致，请机主重新核对")
    return data


def publish(state):
    # Package from the established allowlist; never publish a caller-supplied ZIP.
    from .pair import package
    folder = state / "pairing" / "public-workers"
    ensure_private_dir(folder, parents=False, exist_ok=True)
    with private_tempdir(folder, prefix=".worker-dl-") as tmp:
        staged = Path(tmp) / "worker.zip"
        package(state, staged)
        checksum = sha256(read_bytes(staged, LIMIT)).hexdigest()
        filename = checksum + ".zip"
        try:
            os.link(staged, folder / filename)
        except FileExistsError:
            read_public(state, PATH + filename)
    return checksum


def verified_manifest(state, checksum):
    path = PATH + checksum + ".zip"
    read_public(state, path)
    return {"sha256": checksum, "path": path}


def set_current(state, checksum):
    from .pair_client import save
    manifest = verified_manifest(state, checksum)
    save(state / "pairing" / SELECTION_FILE, checksum + "\n")
    return manifest


def current_manifest(state):
    try:
        selected = read_bytes(state / "pairing" / SELECTION_FILE, 65)
    except FileNotFoundError:
        raise Fault(404, "机主尚未指定当前接入包") from None
    except (OSError, ValueError):
        raise Fault(409, "当前接入包记录无法核实") from None
    if not re.fullmatch(rb"[0-9a-f]{64}\n", selected):
        raise Fault(409, "当前接入包记录格式不符")
    return verified_manifest(state, selected[:-1].decode("ascii"))


def bootstrap(state, checksum, actor):
    from .pair import settings
    actor_name(actor)
    read_public(state, PATH + checksum + ".zip")
    url = authority(settings(state)["url"])
    parsed = urlsplit(url)
    root = ssl.PEM_cert_to_DER_cert((state / "pairing/pickup/ca.pem").read_text(encoding="ascii"))
    encoded_ca = base64.b64encode(root).decode("ascii")
    # The pasted block is ASCII and uses only Python 3's stdlib. HTTPSConnection
    # connects to the exact private IP, without proxies or redirects. The CA is public.
    return f"""$relayDir = @'
import base64, hashlib, http.client, io, pathlib, ssl, tempfile, zipfile
ca = base64.b64decode("{encoded_ca}")
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
tls.load_verify_locations(cadata=ca)
c = http.client.HTTPSConnection("{parsed.hostname}", {parsed.port}, context=tls, timeout=15)
c.request("GET", "{PATH}{checksum}.zip")
r = c.getresponse()
if r.status != 200: raise SystemExit("RelayDesk HTTP " + str(r.status))
data = r.read({LIMIT + 1})
c.close()
if hashlib.sha256(data).hexdigest() != "{checksum}": raise SystemExit("RelayDesk ZIP SHA-256 mismatch")
with zipfile.ZipFile(io.BytesIO(data)) as z:
    folder = pathlib.Path(tempfile.mkdtemp(prefix="RelayDesk-worker-", dir="."))
    z.extractall(folder)
print(folder.name)
'@ | py -3 -I -
if ($LASTEXITCODE -ne 0) {{ throw 'RelayDesk package download failed' }}
Set-Location -LiteralPath (Join-Path (Get-Location) $relayDir)
py -3 -m desk.device_link join --actor {actor} --adapter mailbox"""


def update_instructions(state, checksum, actor):
    """Run inside the original Windows Codex chat; use only its registered local installation."""
    from .pair import settings
    from .invitation import fingerprint
    actor_name(actor)
    verified_manifest(state, checksum)
    url = authority(settings(state)["url"])
    ca_hash = fingerprint(state / "pairing" / "pickup" / "ca.pem")
    return rf"""$relayUpgrade = @'
import hashlib, http.client, io, json, os, pathlib, ssl, tempfile, zipfile
from urllib.parse import urlsplit
actor = "{actor}"
base = pathlib.Path(os.environ["LOCALAPPDATA"])
config = json.loads((base / "RelayDesk-startup" / actor / "client.json").read_text(encoding="utf-8-sig"))
home = pathlib.Path(config["home"])
mailbox = pathlib.Path(config["mailbox"])
device = json.loads((home / "device.json").read_text(encoding="utf-8-sig"))
root = base / "RelayDesk-startup" / actor
expected_url = "{url}"
expected_ca = "{ca_hash}"
if device.get("actor") != actor or device.get("url") != expected_url or device.get("ca_hash") != expected_ca:
    raise SystemExit("Registered device or pinned endpoint does not match.")
runtime = pathlib.Path(config["runtime"]).resolve()
if runtime.name != "worker.pyz" or runtime.parent.parent != root.resolve():
    raise SystemExit("Invalid recorded installation.")
ca = runtime.parent / "ca.pem"
if hashlib.sha256(ca.read_bytes()).hexdigest() != expected_ca: raise SystemExit("Installed CA does not match.")

tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
tls.minimum_version = ssl.TLSVersion.TLSv1_2
tls.load_verify_locations(cafile=str(ca))
endpoint = urlsplit(expected_url)
c = http.client.HTTPSConnection(endpoint.hostname, endpoint.port, context=tls, timeout=30)
c.request("GET", "{PATH}{checksum}.zip")
res = c.getresponse()
if res.status != 200: raise SystemExit("Private relay HTTP " + str(res.status))
data = res.read({LIMIT + 1})
c.close()
if len(data) > {LIMIT} or hashlib.sha256(data).hexdigest() != "{checksum}": raise SystemExit("ZIP digest mismatch.")
with zipfile.ZipFile(io.BytesIO(data)) as z:
    if z.read("ca.pem") != ca.read_bytes() or json.loads(z.read("endpoint.json")) != {{"url": expected_url}}:
        raise SystemExit("Bundle trust pin mismatch.")
    if z.testzip(): raise SystemExit("Invalid ZIP.")
    folder = pathlib.Path(tempfile.mkdtemp(prefix="RelayDesk-verified-",dir=".")).absolute()
    for member in z.namelist():
        if not (folder / member).resolve().is_relative_to(folder): raise SystemExit("Invalid archive path.")
    z.extractall(folder)
print(json.dumps({{"package": str(folder), "home": str(home), "mailbox": str(mailbox)}}))
'@ | py -3 -I -
if ($LASTEXITCODE -ne 0) {{ throw 'RelayDesk upgrade download failed' }}
$relayUpgrade = $relayUpgrade | ConvertFrom-Json
Set-Location -LiteralPath $relayUpgrade.package
$relayPython = (py -3 -c "import sys; print(sys.executable)")
if ($LASTEXITCODE -ne 0) {{ throw 'Windows Python is unavailable' }}
& $relayPython -c "from desk.binding_proof import require_crypto; require_crypto()" 2>$null
if ($LASTEXITCODE -ne 0) {{
    py -3 -m venv .binding-runtime
    if ($LASTEXITCODE -ne 0) {{ throw 'Private binding environment setup failed' }}
    $relayPython = (Resolve-Path '.\.binding-runtime\Scripts\python.exe').Path
    & $relayPython -m pip install -r requirements-binding.txt
    if ($LASTEXITCODE -ne 0) {{ throw 'Binding dependencies unavailable; current worker was not changed' }}
}}
& $relayPython -c "from desk.binding_proof import require_crypto; require_crypto()"
if ($LASTEXITCODE -ne 0) {{ throw 'Cannot verify binding support; current worker was not changed' }}
& $relayPython -m desk.windows_startup install --actor {actor} --home $relayUpgrade.home --mailbox $relayUpgrade.mailbox
if ($LASTEXITCODE -ne 0) {{ throw 'RelayDesk startup update failed' }}
& $relayPython -m desk.windows_startup status --actor {actor}
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--actor", help="输出该成员的首次接入指令")
    parser.add_argument("--sha256", help="复用已发布的确切版本；省略会从固定清单生成通用包")
    parser.add_argument("--upgrade-existing", action="store_true", help="仅从当前 Windows 设备的既有安装验证并升级")
    parser.add_argument("--set-current", action="store_true", help="将本次发布的包设为当前版本")
    args = parser.parse_args()
    if args.upgrade_existing and not args.actor:
        parser.error("--upgrade-existing 需要 --actor")
    if not args.actor and not args.set_current:
        parser.error("请指定 --actor 或 --set-current")
    try:
        if args.actor:
            actor_name(args.actor)
        checksum = args.sha256 or publish(args.state)
        if args.set_current:
            manifest = set_current(args.state, checksum)
        if args.actor:
            instructions = update_instructions if args.upgrade_existing else bootstrap
            print(instructions(args.state, checksum, args.actor))
        else:
            print(json.dumps(manifest))
    except (ValueError, OSError, Fault) as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
