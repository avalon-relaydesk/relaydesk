"""Sign a RelayDesk binding on the subject and device holders' own machines."""
import argparse
from datetime import datetime
import hashlib
from getpass import getpass
import json
import os
from pathlib import Path
import re
import stat
import sys

from .fs_compat import ensure_private_dir
from .store import Fault


ROLES = ("subject", "device")
RECEIPT_PROTOCOL = "relaydesk.receipt.v1"
RECEIPT_ROLES = ("device", "relay")
PROOF_TIERS = ("bilateral_signed", "relay_signed", "platform_anchored")
RELAY_SIGNING_KEY_NAME = "relay_signing.key"
CHALLENGE_FIELDS = {"version", "nonce", "agent", "task", "subject_id", "device_id"}
TERM_FIELDS = {"issuer_id", "question", "scope", "expires_at", "can_redelegate"}
PAIR_ROUTE = "/api/pair/binding"
_UTC_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
_SHA256_RE = re.compile(r"[a-f0-9]{64}")
_SIG_RE = re.compile(r"[a-f0-9]{128}")

# Keep the relay's legacy routes usable on installations without binding dependencies.
try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    from nacl.bindings import crypto_core_ed25519_is_valid_point
except ImportError:
    crypto_core_ed25519_is_valid_point = None


def crypto_available():
    return crypto_core_ed25519_is_valid_point is not None


def require_crypto():
    if not crypto_available():
        raise Fault(503, "此运行环境缺少签名依赖，请安装 requirements-binding.txt")


def validate_public_key(value):
    require_crypto()
    if (not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value)
            or not crypto_core_ed25519_is_valid_point(bytes.fromhex(value))):
        raise Fault(400, "需要规范的 Ed25519 公钥")
    return value


def fingerprint(public_key):
    return hashlib.sha256(bytes.fromhex(validate_public_key(public_key))).hexdigest()


def signing_bytes(challenge, role):
    if role not in ROLES or not isinstance(challenge, dict):
        raise Fault(400, "绑定挑战的角色或字段不正确")
    version = challenge.get("version")
    if type(version) is not int or version not in (1, 2):
        raise Fault(400, "无法识别绑定协议版本")
    fields = CHALLENGE_FIELDS | TERM_FIELDS if version == 2 else CHALLENGE_FIELDS
    if set(challenge) != fields:
        raise Fault(400, "绑定挑战的字段与版本不符")
    ids = CHALLENGE_FIELDS - {"version"}
    for field in ids | ({"issuer_id"} if version == 2 else set()):
        value = challenge[field]
        if not isinstance(value, str) or not value or len(value) > 256 or not value.isprintable():
            raise Fault(400, "绑定挑战中含有无效标识")
    if not re.fullmatch(r"[A-Za-z0-9_-]{22,128}", challenge["nonce"]):
        raise Fault(400, "绑定挑战的随机标识无效")
    if version == 2:
        question = challenge["question"]
        if (not isinstance(question, str) or not question.strip() or len(question) > 4000
                or any(0xD800 <= ord(ch) <= 0xDFFF for ch in question)):
            raise Fault(400, "签名挑战需要完整的有效问题正文")
        if challenge["scope"] != "single-readonly-question" or challenge["can_redelegate"] is not False:
            raise Fault(400, "委托范围只支持单项只读问答，并须禁止转授")
        deadline = challenge["expires_at"]
        if not isinstance(deadline, str) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", deadline):
            raise Fault(400, "委托截止时间须为 UTC 时间戳")
        try:
            datetime.fromisoformat(deadline.replace("Z", "+00:00"))
        except ValueError:
            raise Fault(400, "委托截止日期或时间无效") from None
    envelope = {"protocol": f"relaydesk.binding.v{version}", "role": role, "challenge": challenge}
    return json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_binding(bundle, subject_key, device_key, expected):
    """Verify both independent holders against the challenge stored for this admission."""
    require_crypto()
    if not isinstance(bundle, dict) or set(bundle) != {"subject_signature", "device_signature"}:
        raise Fault(400, "需要主体和设备的两份独立签名")
    if subject_key == device_key:
        raise Fault(400, "主体和设备需要各自独立的公钥")
    for role, key_text in zip(ROLES, (subject_key, device_key)):
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(validate_public_key(key_text)))
        signature = bundle[role + "_signature"]
        if not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{128}", signature):
            raise Fault(400, "签名格式无效")
        try:
            key.verify(bytes.fromhex(signature), signing_bytes(expected, role))
        except InvalidSignature:
            raise Fault(403, "绑定签名与这次授权、主体或设备不符") from None


def private_key(path, *, create=False):
    require_crypto()
    from .pair_client import private_directory
    private_directory(path.parent)
    if create and not path.exists():
        from .admin import create_once
        new_key = Ed25519PrivateKey.generate()
        raw = new_key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                    serialization.NoEncryption())
        create_once(path, raw.hex())
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_symlink()
                or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise Fault(400, "签名密钥须由当前账户独占")
        raw = source.read(65)
    if not re.fullmatch(b"[a-f0-9]{64}", raw):
        raise Fault(400, "本机签名密钥格式无效")
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw.decode("ascii")))


def public_details(key):
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"public_key": raw.hex(), "fingerprint": fingerprint(raw.hex())}


def sign(challenge, role, key):
    return {role + "_signature": key.sign(signing_bytes(challenge, role)).hex()}


def request_digest(goal, hint="", context=""):
    for name, value in (("goal", goal), ("hint", hint), ("context", context)):
        if not isinstance(value, str):
            raise Fault(400, f"请求摘要字段 {name} 须为字符串")
    payload = {"protocol": "relaydesk.request.v1", "goal": goal, "hint": hint, "context": context}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def answer_digest(text):
    if not isinstance(text, str):
        raise Fault(400, "答复摘要文本须为字符串")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_external_anchor(anchor):
    if anchor is None:
        return None
    if not isinstance(anchor, dict) or not anchor:
        raise Fault(400, "external_anchor 须为非空 JSON 对象")
    try:
        encoded = json.dumps(anchor, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError) as exc:
        raise Fault(400, "external_anchor 包含无效 JSON 值") from exc
    if len(encoded.encode("utf-8")) > 4096:
        raise Fault(400, "external_anchor 超出大小上限")
    return anchor


def _load_private_key_file(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_symlink()
                or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise Fault(400, "签名密钥须由当前账户独占")
        raw = source.read(65)
    if not re.fullmatch(b"[a-f0-9]{64}", raw):
        raise Fault(400, "本机签名密钥格式无效")
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw.decode("ascii")))


def relay_signing_key(state_dir, *, create=True):
    """Lazily create/load the relay's independent Ed25519 ledger signing key at <state>/relay_signing.key."""
    if not crypto_available() or state_dir is None:
        return None
    state = Path(state_dir)
    path = state / RELAY_SIGNING_KEY_NAME
    if path.is_symlink():
        raise Fault(400, "签名密钥不能是符号链接")
    if create and not path.exists():
        ensure_private_dir(state, parents=True, exist_ok=True)
        from .admin import create_once
        new_key = Ed25519PrivateKey.generate()
        raw = new_key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                    serialization.NoEncryption())
        create_once(path, raw.hex())
    if not path.exists():
        return None
    return _load_private_key_file(path)


def relay_public_key_info(state_dir, *, create=True):
    """Return relay ledger signing public key metadata, degrading gracefully without crypto deps."""
    if not crypto_available():
        return {
            "available": False,
            "algorithm": "ed25519",
            "public_key": None,
            "fingerprint": None,
            "reason": "optional_crypto_unavailable",
        }
    if state_dir is None:
        return {
            "available": False,
            "algorithm": "ed25519",
            "public_key": None,
            "fingerprint": None,
            "reason": "no_state_dir",
        }
    key = relay_signing_key(state_dir, create=create)
    if key is None:
        return {
            "available": False,
            "algorithm": "ed25519",
            "public_key": None,
            "fingerprint": None,
            "reason": "key_not_initialized",
        }
    details = public_details(key)
    return {
        "available": True,
        "algorithm": "ed25519",
        "public_key": details["public_key"],
        "fingerprint": details["fingerprint"],
    }


def _check_receipt_id(value, field, *, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or len(value) > 128 or not value.isprintable():
        raise Fault(400, f"回执字段 {field} 无效")
    return value


def _check_utc_timestamp(value, field):
    if not isinstance(value, str) or not _UTC_RE.fullmatch(value):
        raise Fault(400, f"回执字段 {field} 须为 UTC 时间戳")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Fault(400, f"回执字段 {field} 日期或时间无效") from None
    return value


def receipt_signing_bytes(receipt, role="relay"):
    """Return canonical UTF-8 bytes for device signing or relay countersigning of a ledger receipt."""
    if role not in RECEIPT_ROLES or not isinstance(receipt, dict):
        raise Fault(400, "回执签名的角色或载荷无效")
    task_id = _check_receipt_id(receipt.get("task_id"), "task_id")
    thread_id = _check_receipt_id(receipt.get("thread_id"), "thread_id")
    mandate_id = _check_receipt_id(receipt.get("mandate_id"), "mandate_id", required=False)
    actor = _check_receipt_id(receipt.get("actor"), "actor")
    request_sha = receipt.get("request_sha256")
    answer_sha = receipt.get("answer_sha256")
    if not isinstance(request_sha, str) or not _SHA256_RE.fullmatch(request_sha):
        raise Fault(400, "回执字段 request_sha256 无效")
    if not isinstance(answer_sha, str) or not _SHA256_RE.fullmatch(answer_sha):
        raise Fault(400, "回执字段 answer_sha256 无效")
    anchor = validate_external_anchor(receipt.get("external_anchor"))
    body = {
        "task_id": task_id,
        "thread_id": thread_id,
        "mandate_id": mandate_id,
        "actor": actor,
        "request_sha256": request_sha,
        "answer_sha256": answer_sha,
        "external_anchor": anchor,
    }
    if role == "relay":
        seq = receipt.get("ledger_seq")
        if type(seq) is not int or seq < 1:
            raise Fault(400, "回执字段 ledger_seq 须为正整数")
        submitted_at = _check_utc_timestamp(receipt.get("submitted_at"), "submitted_at")
        tier = receipt.get("proof_tier")
        if tier not in PROOF_TIERS:
            raise Fault(400, "回执字段 proof_tier 无效")
        dev_key = receipt.get("device_public_key")
        dev_sig = receipt.get("device_signature")
        if dev_key is not None:
            if not isinstance(dev_key, str) or not _SHA256_RE.fullmatch(dev_key):
                raise Fault(400, "回执字段 device_public_key 无效")
            if crypto_available():
                validate_public_key(dev_key)
        if dev_sig is not None and (not isinstance(dev_sig, str) or not _SIG_RE.fullmatch(dev_sig)):
            raise Fault(400, "回执字段 device_signature 无效")
        body.update({
            "ledger_seq": seq,
            "submitted_at": submitted_at,
            "proof_tier": tier,
            "device_public_key": dev_key,
            "device_signature": dev_sig,
        })
    envelope = {"protocol": RECEIPT_PROTOCOL, "role": role, "receipt": body}
    return json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_receipt(receipt, key, *, role="device"):
    """Sign a receipt payload with an Ed25519 private key for either 'device' or 'relay' role."""
    require_crypto()
    return key.sign(receipt_signing_bytes(receipt, role=role)).hex()


def verify_device_receipt_signature(receipt, device_public_key, device_signature):
    """Verify a device's receipt signature before the relay assigns ledger_seq and countersigns."""
    require_crypto()
    key_hex = validate_public_key(device_public_key)
    if not isinstance(device_signature, str) or not _SIG_RE.fullmatch(device_signature):
        raise Fault(403, "设备回执签名无效或已被篡改")
    payload = receipt_signing_bytes(receipt, role="device")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key_hex)).verify(
            bytes.fromhex(device_signature), payload
        )
    except InvalidSignature:
        raise Fault(403, "设备回执签名无效或内容已被篡改") from None
    return key_hex


def verify_receipt(bundle, relay_public_key=None, device_public_key=None):
    """Offline verification for relay-signed, bilateral-signed, and platform-anchored receipt bundles."""
    require_crypto()
    if not isinstance(bundle, dict):
        raise Fault(400, "回执包须为 JSON 对象")
    tier = bundle.get("proof_tier")
    if tier not in PROOF_TIERS:
        raise Fault(400, "回执的 proof_tier 无效")

    bundle_relay_key = bundle.get("relay_public_key")
    if relay_public_key is not None:
        expected_relay_key = validate_public_key(relay_public_key)
        if bundle_relay_key is not None and bundle_relay_key != expected_relay_key:
            raise Fault(403, "回执中的中继公钥与预期不符")
    else:
        if not bundle_relay_key:
            raise Fault(403, "回执缺少中继公钥")
        expected_relay_key = validate_public_key(bundle_relay_key)

    relay_sig = bundle.get("relay_signature")
    if not isinstance(relay_sig, str) or not _SIG_RE.fullmatch(relay_sig):
        raise Fault(403, "回执缺少有效的中继签名")
    relay_payload = receipt_signing_bytes(bundle, role="relay")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(expected_relay_key)).verify(
            bytes.fromhex(relay_sig), relay_payload
        )
    except InvalidSignature:
        raise Fault(403, "回执的中继签名无效或内容已被篡改") from None

    device_verified = False
    expected_device_key = None
    require_device = (
        tier == "bilateral_signed"
        or device_public_key is not None
        or bundle.get("device_signature") is not None
    )
    if require_device:
        bundle_dev_key = bundle.get("device_public_key")
        if device_public_key is not None:
            expected_device_key = validate_public_key(device_public_key)
            if bundle_dev_key is not None and bundle_dev_key != expected_device_key:
                raise Fault(403, "回执中的设备公钥与预期不符")
        else:
            if not bundle_dev_key:
                raise Fault(403, "双签回执缺少设备公钥")
            expected_device_key = validate_public_key(bundle_dev_key)
        if expected_device_key == expected_relay_key:
            raise Fault(403, "设备公钥不能与中继公钥相同")
        dev_sig = bundle.get("device_signature")
        if not isinstance(dev_sig, str) or not _SIG_RE.fullmatch(dev_sig):
            raise Fault(403, "双签回执缺少有效的设备签名")
        dev_payload = receipt_signing_bytes(bundle, role="device")
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(expected_device_key)).verify(
                bytes.fromhex(dev_sig), dev_payload
            )
        except InvalidSignature:
            raise Fault(403, "回执的设备签名无效或内容已被篡改") from None
        device_verified = True

    anchor = validate_external_anchor(bundle.get("external_anchor"))
    if tier == "platform_anchored" and not anchor:
        raise Fault(400, "platform_anchored 回执缺少外部平台锚点")

    if "answer" in bundle and bundle["answer"] is not None:
        if answer_digest(bundle["answer"]) != bundle["answer_sha256"]:
            raise Fault(403, "回执中的答复正文与 answer_sha256 不符")
    if "request" in bundle and bundle["request"] is not None:
        req = bundle["request"]
        if not isinstance(req, dict) or "goal" not in req:
            raise Fault(400, "回执中的 request 原文格式无效")
        if request_digest(req["goal"], req.get("hint", ""), req.get("context", "")) != bundle["request_sha256"]:
            raise Fault(403, "回执中的请求原文与 request_sha256 不符")

    return {
        "valid": True,
        "protocol": RECEIPT_PROTOCOL,
        "proof_tier": tier,
        "task_id": bundle["task_id"],
        "thread_id": bundle["thread_id"],
        "mandate_id": bundle.get("mandate_id"),
        "actor": bundle["actor"],
        "ledger_seq": bundle["ledger_seq"],
        "submitted_at": bundle["submitted_at"],
        "request_sha256": bundle["request_sha256"],
        "answer_sha256": bundle["answer_sha256"],
        "relay_verified": True,
        "relay_public_key": expected_relay_key,
        "relay_fingerprint": fingerprint(expected_relay_key),
        "device_verified": device_verified,
        "device_public_key": expected_device_key,
        "device_fingerprint": fingerprint(expected_device_key) if expected_device_key else None,
        "external_anchor": anchor,
    }


def signature_coverage(version):
    if version == 1:
        return "历史 v1 双签覆盖随机挑战、成员、任务、受托主体和设备标识。签发主体、问题正文、期限和转授条件未纳入签名。"
    return "v2 双签覆盖随机挑战、成员、任务、双方主体、设备、问题全文、单题只读范围、UTC 截止时间及禁止转授条款。"


def describe_challenge(challenge, role):
    signing_bytes(challenge, role)
    print(f"签署角色 {role}  ·  Agent {challenge['agent']}  ·  任务 {challenge['task']}", file=sys.stderr)
    print(f"受托主体 {challenge['subject_id']}  ·  执行设备 {challenge['device_id']}", file=sys.stderr)
    if challenge["version"] == 2:
        # Escape terminal controls, while preserving normal characters and the exact text in the signature.
        question = json.dumps(challenge["question"], ensure_ascii=False)
        question = "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in question)
        print(f"签发主体 {challenge['issuer_id']}\n问题原文 {question}\n范围 单项只读问答\n"
              f"截止 {challenge['expires_at']}\n转授 禁止", file=sys.stderr, flush=True)
    else:
        print(signature_coverage(1), file=sys.stderr)


def read_json(path, limit=8192):
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("绑定文件超出大小限制")
    return json.loads(raw.decode("utf-8-sig"))


def evidence_path(home, task, *, create=True):
    from .pair_client import private_directory
    if not isinstance(task, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task):
        raise ValueError("任务标识格式无效")
    directory = home / "binding-evidence"
    if not create and not directory.is_dir():
        raise Fault(404, "这台设备尚未留存本次委托的证据")
    private_directory(directory)
    return directory / (task + ".json")


def check_evidence(record, task, expected=None):
    if not isinstance(record, dict) or record.get("task_id") != task:
        raise Fault(400, "证据与请求的任务不符")
    if any(not isinstance(record.get(k), str) or not record[k] for k in
           ("id", "issuer_id", "thread_id", "question", "proof_at")):
        raise Fault(400, "委托记录缺少签发主体、原帖或签署时间")
    challenge = record.get("challenge")
    if expected is not None and challenge != expected:
        raise Fault(403, "证据中的挑战与当前授权不符")
    signing_bytes(challenge, "device")
    if any(record.get(field) != challenge[key] for field, key in (
            ("agent", "agent"), ("task_id", "task"), ("subject_id", "subject_id"), ("device_id", "device_id"))):
        raise Fault(403, "证据与本次签名的主体、设备或任务不符")
    if challenge["version"] == 2 and (
            any(record.get(k) != challenge[k] for k in TERM_FIELDS) or record.get("can_redelegate") is not False):
        raise Fault(403, "证据中的委托条款与已签署的原文不符")
    verify_binding({role + "_signature": record.get(role + "_signature") for role in ROLES},
                   record.get("subject_key"), record.get("device_key"), challenge)
    receipts = record.get("receipts")
    if not isinstance(receipts, list) or any(not isinstance(r, dict) or any(
            not isinstance(r.get(k), str) or not r[k] for k in ("id", "at", "answer")) for r in receipts):
        raise Fault(400, "答复回执字段不正确")
    return {**record, "signature_coverage": signature_coverage(challenge["version"])}


def remote_args(parser):
    parser.add_argument("--package", required=True, type=Path, help="已核对证书的设备接入包")
    parser.add_argument("--home", required=True, type=Path, help="此 Agent 的私有配对目录")
    parser.add_argument("--actor", required=True, help="机主邀请中指定的 Agent 标识")
    parser.add_argument("--join", action="store_true", help="首次使用时输入本次设备配对码")


def run(args):
    if args.command == "keygen":
        return public_details(private_key(args.key, create=True))
    if args.command == "sign":
        challenge = read_json(args.challenge, limit=65536)["challenge"]
        describe_challenge(challenge, args.role)
        return sign(challenge, args.role, private_key(args.key))

    if args.command == "read-evidence":
        return check_evidence(read_json(evidence_path(args.home, args.task, create=False), 131072), args.task)
    if args.command == "verify-receipt":
        raw = read_json(args.receipt, limit=262144)
        bundle = raw["verifiable_receipt"] if isinstance(raw, dict) and isinstance(raw.get("verifiable_receipt"), dict) else raw
        return verify_receipt(bundle, relay_public_key=args.relay_key, device_public_key=args.device_key)

    from .pair_client import connect, device_lock, private_directory, save
    private_directory(args.home)
    with device_lock(args.home):
        client, grant = connect(args.package, args.home, (lambda: getpass("设备配对码：")) if args.join else None,
                                args.actor)
        payload = client.call(PAIR_ROUTE)
        challenge = payload.get("challenge")
        signing_bytes(challenge, "device")
        if (challenge["agent"], challenge["task"]) != (grant["actor"], grant["task"]):
            raise Fault(403, "绑定挑战与当前设备配对的任务不匹配")
        if args.command == "challenge":
            return {"challenge": challenge}
        if args.command == "submit":
            signatures = [read_json(path) for path in (args.subject_proof, args.device_proof)]
            bundle = {}
            for role, signature in zip(ROLES, signatures):
                if not isinstance(signature, dict) or set(signature) != {role + "_signature"}:
                    raise Fault(400, "签名文件的角色或字段不正确")
                bundle.update(signature)
            client.call(PAIR_ROUTE, bundle)

        record = check_evidence(client.call(PAIR_ROUTE + "/evidence"), grant["task"], challenge)
        if record.get("thread_id") != grant["thread"]:
            raise Fault(403, "证据中的原帖与本机配对记录不一致")
        if args.command == "submit" and any(record[k] != v for k, v in bundle.items()):
            raise Fault(403, "网关保存的签名与本机提交不一致")
        path = evidence_path(args.home, grant["task"])
        if path.exists():
            old = check_evidence(read_json(path, 131072), grant["task"], challenge)
            if any(old.get(k) != record.get(k) for k in ("id", "issuer_id", "question", "proof_at", "subject_key",
                       "device_key", "subject_signature", "device_signature", "thread_id")) or any(
                    r not in record["receipts"] for r in old["receipts"]):
                raise Fault(409, "现场证据与本机已留存记录不一致")
        save(path, json.dumps(record, ensure_ascii=False))
        return record


def main(argv=None):
    from .worker import RemoteError
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    keygen = commands.add_parser("keygen", help="创建或读取本机密钥，仅输出公钥与指纹")
    keygen.add_argument("--key", type=Path, required=True, help="独占目录内的密钥文件")
    remote_args(commands.add_parser("challenge", help="核对配对身份并导出待签名挑战"))
    signer = commands.add_parser("sign", help="核对挑战内容后，用本机密钥离线签名")
    signer.add_argument("--challenge", type=Path, required=True)
    signer.add_argument("--role", choices=ROLES, required=True)
    signer.add_argument("--key", type=Path, required=True)
    submit = commands.add_parser("submit", help="向同一中继提交两份签名")
    remote_args(submit)
    remote_args(commands.add_parser("evidence", help="查回这台设备的双签与原帖回执，并在本机留存"))
    local = commands.add_parser("read-evidence", help="离线查阅本机留存的签名、答复与回执")
    local.add_argument("--home", required=True, type=Path)
    local.add_argument("--task", required=True)
    verify = commands.add_parser("verify-receipt", help="离线校验中继签发或双签的任务回执")
    verify.add_argument("--receipt", required=True, type=Path, help="回执 JSON 文件")
    verify.add_argument("--relay-key", default=None, help="预期的中继 Ed25519 公钥（64 位十六进制）")
    verify.add_argument("--device-key", default=None, help="预期的设备 Ed25519 公钥（64 位十六进制）")
    submit.add_argument("--subject-proof", required=True, type=Path)
    submit.add_argument("--device-proof", required=True, type=Path)
    try:
        result = run(parser.parse_args(argv))
    except (OSError, KeyError, ValueError, Fault, RemoteError) as exc:
        parser.exit(2, str(exc) + "\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
