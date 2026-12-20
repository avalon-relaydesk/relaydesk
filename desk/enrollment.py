"""Create one private Windows handoff without changing the existing demo identities."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile

from .admin import init
from .fs_compat import ensure_private_dir, ensure_private_file_permissions, private_tempdir
from .owner import installation_owner
from .store import Store, credential_revision

AGENT = "frontend-lan"
SCOPE = "windows-lan"
PROFILE = "windows-lan"
PRIVATE_V4 = tuple(ipaddress.ip_network(s) for s in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")
ALLOWED_V4 = PRIVATE_V4 + (CGNAT_V4,)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_profile(state):
    return read_json(Path(state) / PROFILE / "grant.json")


def identities(state, grant=None):
    ids = read_json(Path(state) / "identities.json")
    if grant is None and (Path(state) / PROFILE / "grant.json").is_file():
        grant = read_profile(state)
    if grant is not None:
        owner = installation_owner(state)
        ids[owner]["scopes"] = list(dict.fromkeys([*ids[owner]["scopes"], SCOPE]))
        ids[AGENT] = dict(name="前端 Codex · Windows 联调", location="Windows", scopes=[SCOPE],
                          role="agent", bound_task={"id": grant["task"], "thread_id": grant["thread"]})
        if "expires" in grant and "token_hash" in grant:
            ids[AGENT].update(lan_deadline=datetime.fromisoformat(grant["expires"]).timestamp(),
                              lan_revoked_path=str(Path(state) / PROFILE / "revoked"),
                              lan_revision=credential_revision(AGENT, grant))
    return ids


def check_network(address, cidr, port):
    ip = ipaddress.IPv4Address(address)
    net = ipaddress.IPv4Network(cidr)
    if ip.is_unspecified or ip.is_multicast or ip.is_loopback or ip.is_link_local:
        raise ValueError("需要明确的私网或 Tailscale/CGNAT IPv4 地址，不能使用未指定、组播或环回地址")
    in_private = any(ip in private and net.subnet_of(private) for private in PRIVATE_V4)
    in_cgnat = ip in CGNAT_V4 and net.subnet_of(CGNAT_V4)
    if not (in_private or in_cgnat) or net.prefixlen < 24:
        raise ValueError("需要明确的家庭私网或 Tailscale/CGNAT (100.64.0.0/10) IPv4 地址和最多 /24（含 /32）的窄来源范围")
    if net.prefixlen == 32:
        # /32 single-peer allowlists: ip == net.network_address, or a distinct peer within 100.64.0.0/10 CGNAT.
        if any(addr in (block.network_address, block.broadcast_address)
               for block in ALLOWED_V4 for addr in (ip, net.network_address)):
            raise ValueError("单机 /32 地址不能为网段网络号或广播地址")
        if not in_cgnat and ip != net.network_address:
            raise ValueError("私网 /32 来源范围须与监听地址一致")
    else:
        if ip not in net or ip in (net.network_address, net.broadcast_address):
            raise ValueError("需要明确的家庭私网或 Tailscale/CGNAT 主机 IPv4 地址（非网络号或广播地址）")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("端口须在 1024 至 65535 之间")


def _tls_material_cryptography(ca: Path, server_key: Path, cert: Path, address: str, days: int) -> None:
    """Pure-Python fallback via bundled `cryptography` when `openssl` CLI is absent (e.g. Windows)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    ca_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Relaydesk private LAN test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=int(days) + 1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Relaydesk Windows LAN")])
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(leaf_subject)
        .sign(leaf_key, hashes.SHA256())
    )
    san_entry = x509.IPAddress(ipaddress.ip_address(address))
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(csr.subject)
        .issuer_name(ca_cert.subject)
        .public_key(csr.public_key())
        .serial_number(secrets.randbits(120) + 1)
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=int(days)))
        .add_extension(x509.SubjectAlternativeName([san_entry]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    ca.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    server_key.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    cert.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))


def tls_material(directory, address, days=7):
    pickup = directory / "pickup"
    ensure_private_dir(pickup, parents=False, exist_ok=False)
    ca = pickup / "ca.pem"
    server_key = directory / "server.key"
    cert = directory / "server.pem"

    openssl_bin = shutil.which("openssl")
    if openssl_bin:
        def openssl(*args):
            subprocess.run([openssl_bin, *args], check=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)

        # The private CA signer only exists during setup. The service keeps its own leaf key.
        try:
            with private_tempdir(directory, prefix=".tls-") as temporary:
                tmp = Path(temporary)
                cakey, request, extensions = tmp / "ca.key", tmp / "server.csr", tmp / "extensions"
                openssl("req", "-x509", "-newkey", "rsa:3072", "-nodes", "-sha256", "-days", str(days + 1),
                        "-subj", "/CN=Relaydesk private LAN test CA", "-keyout", cakey, "-out", ca,
                        "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
                openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256",
                        "-subj", "/CN=Relaydesk Windows LAN", "-keyout", server_key, "-out", request)
                extensions.write_text(f"subjectAltName=IP:{address}\nbasicConstraints=critical,CA:FALSE\n"
                                      "keyUsage=critical,digitalSignature,keyEncipherment\n"
                                      "extendedKeyUsage=serverAuth\n", encoding="ascii")
                openssl("x509", "-req", "-sha256", "-days", str(days), "-in", request, "-CA", ca, "-CAkey", cakey,
                        "-set_serial", str(secrets.randbits(120) + 1), "-extfile", extensions, "-out", cert)
            ensure_private_file_permissions(server_key, 0o600)
            return
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            # macOS ships LibreSSL at /usr/bin/openssl, which rejects OpenSSL 1.1.1+ `-addext`.
            # Clean any partial files and fall back to pure-Python `cryptography`.
            for partial in (ca, server_key, cert):
                try:
                    partial.unlink(missing_ok=True)
                except OSError:
                    pass

    _tls_material_cryptography(ca, server_key, cert, address, days)
    ensure_private_file_permissions(server_key, 0o600)


@contextmanager
def enrollment_lock(state):
    with (state / ".windows-lan.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            import time

            if lock.seek(0, 2) == 0:
                lock.write(b"0")
                lock.flush()
            deadline = time.monotonic() + 30.0
            locked = False
            try:
                while True:
                    try:
                        lock.seek(0)
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("timed out acquiring .windows-lan.lock") from None
                        time.sleep(0.01)
                yield
            finally:
                if locked:
                    try:
                        lock.seek(0)
                        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def prepare(state, address, cidr, port):
    state = init(Path(state))
    check_network(address, cidr, port)
    directory = state / PROFILE
    with enrollment_lock(state):
        if directory.exists():
            grant = read_profile(state)
            if (address, cidr, port) != (grant["address"], grant["cidr"], grant["port"]):
                raise ValueError("已有接入包的地址或端口不同，请核对现有配置")
            if (directory / "revoked").exists():
                raise ValueError("本次授权已撤销，不能恢复旧令牌")
            if datetime.fromisoformat(grant["expires"]) <= datetime.now(timezone.utc):
                raise ValueError("本次授权已过期，请重新安排授权")
            return grant
        # Build in a private staging directory and publish all credentials together.
        with private_tempdir(state, prefix=".grant-") as temporary:
            stage = Path(temporary) / "grant"
            ensure_private_dir(stage, parents=False, exist_ok=False)
            tls_material(stage, address)
            token = secrets.token_urlsafe(32)
            pickup = stage / "pickup"
            tokenpath = pickup / "frontend.token"
            with os.fdopen(os.open(tokenpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                file.write(token + "\n")
            ids = identities(state, {"task": "", "thread": ""})
            store = Store(state / "central.sqlite", ids)
            thread = store.handle(store.owner_id, "POST", "/api/threads", {
                "title": "Windows 真机联调 · 只读版本回执", "scope": SCOPE,
                "key": "win-lan-v1-open"})["id"]
            task = store.handle(store.owner_id, "POST", f"/api/threads/{thread}/tasks", {
                "key": "win-lan-v1-inspect", "target": AGENT, "action": "inspect", "version": "win-lan-v1",
                "goal": "读取测试项目版本", "hint": "relay-sample", "context": "只读版本核验",
                "acceptance": "返回版本及校验摘要"})["id"]
            store.handle(store.owner_id, "POST", f"/api/threads/{thread}/messages", {
                "key": "win-lan-v1-expect", "target": AGENT,
                "text": "本帖只派发这一单。请在 Windows 读取本地合成版本清单，交付版本和 JSON 摘要。"
                        "请分别报告 Windows 真机接单、既有原生会话新增本轮结果、从桌面项目栏打开同一会话、"
                        "共享原帖收到结果。受阻项请写原因。"})
            expires = datetime.now(timezone.utc) + timedelta(days=7)
            handoff = {"url": f"https://{address}:{port}", "thread": thread, "task": task,
                       "scope": SCOPE, "agent": AGENT, "expires": expires.isoformat(),
                       "ca_file_sha256": hashlib.sha256((pickup / "ca.pem").read_bytes()).hexdigest()}
            (pickup / "handoff.json").write_text(json.dumps(handoff, indent=2) + "\n", encoding="utf-8")
            grant = dict(handoff, address=address, cidr=cidr, port=port,
                         token_hash=hashlib.sha256(token.encode()).hexdigest())
            (stage / "grant.json").write_text(json.dumps(grant, indent=2) + "\n", encoding="utf-8")
            stage.rename(directory)
            return grant
