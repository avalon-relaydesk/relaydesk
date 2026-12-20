"""Issue one-task device admissions or serve their private HTTPS endpoint."""
import argparse
from contextlib import closing
import copy
import ipaddress
import json
import os
from pathlib import Path
import sqlite3
import ssl
import tempfile
import sys
import time
import zipfile

from .admin import init
from .enrollment import (AGENT, PROFILE, check_network, enrollment_lock, identities, read_profile, tls_material)
from .fs_compat import ensure_private_dir, private_tempdir
from .node_federation import NodeFederationStore, handle_pair_node_request
from .pair_registry import ACTOR, Registry, identity, registered
from .server import Relay
from .owner import installation_owner
from .sqlite_compat import configure_connection
from .store import Fault, Store
from . import peer_dialog, peer_links

ROOT = Path(__file__).resolve().parents[1]


def network(address, cidr, port):
    if address == "127.0.0.1" and cidr == "127.0.0.1/32" and type(port) is int and 1024 <= port <= 65535:
        return
    check_network(address, cidr, port)


def configure(state, address, cidr, port):
    network(address, cidr, port)
    state = init(state)
    config = dict(address=address, cidr=cidr, port=port, url=f"https://{address}:{port}")
    dest = state / "pairing"
    with enrollment_lock(state):
        if dest.exists():
            if settings(state) != config:
                raise ValueError("现有配对监听地址不同，请核对已有配置")
            return
        with private_tempdir(state, prefix=".pairing-") as temporary:
            stage = Path(temporary) / "pairing"
            ensure_private_dir(stage, parents=False, exist_ok=False)
            tls_material(stage, address, days=365)
            (stage / "endpoint.json").write_text(json.dumps(config), encoding="utf-8")
            Registry(stage)
            stage.rename(dest)


def settings(state):
    return json.loads((state / "pairing/endpoint.json").read_text(encoding="utf-8"))


def issue(state, actor, task=None, follow_owner=False):
    if not ACTOR.fullmatch(actor) or actor in {installation_owner(state), "relay"}:
        raise ValueError("需要独立的接单成员名")
    settings(state)
    registry = Registry(state / "pairing")
    if task is None:
        with closing(sqlite3.connect(registry.path)) as db:
            previous = db.execute("SELECT task FROM grants WHERE actor=?", (actor,)).fetchone()
        if previous:
            task = previous[0]
    ids = identities(state)
    record = ids.get(actor, identity("demo"))
    if record["role"] != "agent" or record.get("token_hash"):
        raise ValueError("该身份已持有普通中继凭据，请为新设备使用独立身份")
    if actor == AGENT and (state / PROFILE / "grant.json").exists():
        from datetime import datetime
        old = read_profile(state)
        if not (state / PROFILE / "revoked").exists() and datetime.fromisoformat(old["expires"]).timestamp() > time.time():
            raise ValueError("该身份已有有效的旧 LAN 票据，迁移前须由机主明确撤销")
        if task is None:
            task = old["task"]
    ids[actor] = record
    store = Store(state / "central.sqlite", ids)
    if task is None:
        scope = record["scopes"][0]
        thread = store.handle(store.owner_id, "POST", "/api/threads", dict(
            key="pair-thread-v1-" + actor, scope=scope, title=f"{actor} 接单联调"))["id"]
        task = store.handle(store.owner_id, "POST", f"/api/threads/{thread}/tasks", dict(
            key="pair-task-v1-" + actor, target=actor, action="inspect", version="pair-v1",
            goal="读取测试项目版本", hint="relay-sample", context="只读版本核验", acceptance="返回版本及校验摘要"))["id"]
    with closing(sqlite3.connect(store.db_path, timeout=10, isolation_level=None)) as db:
        configure_connection(db, store.db_path, timeout_ms=10000, set_journal=False)
        db.execute("BEGIN IMMEDIATE")
        try:
            task_cols = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
            seq_expr = "COALESCE(seq, rowid)" if "seq" in task_cols else "rowid"
            after = db.execute(f"SELECT COALESCE(MAX({seq_expr}),0) FROM tasks").fetchone()[0] if follow_owner else None
            row = db.execute("SELECT t.thread_id,p.scope FROM tasks t JOIN threads p ON p.id=t.thread_id "
                             "WHERE t.id=? AND t.target=? AND t.action='inspect'", (task, actor)).fetchone()
            if not row or row[1] not in record["scopes"]:
                raise ValueError("授权需要该成员已有、获准范围内的只读任务")
            thread_id, scope = row[0], row[1]
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")
    # Release central.sqlite write lock before acquiring pairing/registry.sqlite lock.
    return registry.issue(actor, scope, thread_id, task, after)


def assign(state, actor, task):
    registry = Registry(state / "pairing")
    with closing(sqlite3.connect(registry.path)) as db:
        row = db.execute("SELECT task,scope FROM grants WHERE actor=?", (actor,)).fetchone()
    if not row:
        raise Fault(404, "该成员没有配对记录")
    previous, scope = row
    with closing(sqlite3.connect(state / "central.sqlite", timeout=10)) as db:
        configure_connection(db, state / "central.sqlite", timeout_ms=10000, set_journal=False)
        old = db.execute("SELECT status FROM tasks WHERE id=? AND target=?", (previous, actor)).fetchone()
        new = db.execute("SELECT t.thread_id FROM tasks t JOIN threads p ON p.id=t.thread_id "
                         "WHERE t.id=? AND t.target=? AND p.scope=? AND t.action='inspect' AND t.status='queued'",
                         (task, actor, scope)).fetchone()
        if not old or old[0] not in {"succeeded", "failed", "revoked", "revoked_in_flight"} or not new:
            raise Fault(409, "仅可从已终结的任务切换到该成员同一范围内已排队的只读任务")
    registry.assign(actor, previous, scope, new[0], task)


def package(state, out):
    out = Path(out)
    with private_tempdir(out.parent, prefix=".pack-") as staging:
        archive = Path(staging) / "worker.zip"
        with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as target:
            for folder in ("desk", "probes"):
                for file in sorted((ROOT / folder).glob("*.py")):
                    target.write(file, file.relative_to(ROOT))
            target.write(ROOT / "fixtures/sample/relay-fixture.json", "fixtures/sample/relay-fixture.json")
            target.writestr("endpoint.json", json.dumps({"url": settings(state)["url"]}))
            target.write(state / "pairing/pickup/ca.pem", "ca.pem")
            target.write(ROOT / "docs/pairing.md", "README-pairing.md")
            for manifest in ("requirements-binding.txt", "requirements-feishu.txt"):
                target.write(ROOT / manifest, manifest)
            target.write(ROOT / "docs/binding-client.md", "docs/binding-client.md")
            target.write(ROOT / "docs/partner-integration.md", "docs/partner-integration.md")
            target.write(ROOT / "docs/pages-bridge.md", "docs/pages-bridge.md")
            for guide in sorted((ROOT / "docs").glob("cloud-*.md")):
                target.write(guide, guide.relative_to(ROOT))
        # Publish a complete package once; readers never see a partially written archive.
        os.link(archive, out)


class PairRelay(Relay):
    def __init__(self, state):
        config = settings(state)
        network(config["address"], config["cidr"], config["port"])
        self.network = ipaddress.ip_network(config["cidr"])
        directory = state / "pairing"
        self.registry = Registry(directory)
        self.node_federation = NodeFederationStore(state / "central.sqlite", state_dir=state)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(directory / "server.pem", directory / "server.key")
        super().__init__((config["address"], config["port"]), state)
        self.worker_only = True
        try:
            peer_dialog.prepare(self.store)
            self.socket = context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
        except BaseException:
            self.server_close()
            raise

    def verify_request(self, request, client_address):
        return ipaddress.ip_address(client_address[0]) in self.network

    def handle_error(self, request, client_address):
        # A client rejecting the peer certificate is a normal handshake refusal.
        if not isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)

    def next_assignment(self, grant):
        watermark = grant["follow_after"]
        if watermark is None:
            return {"changed": False}
        # Follow an owner's dispatch or a question on an explicitly invited peer route.
        with closing(sqlite3.connect(self.store.db_path, timeout=10)) as db:
            configure_connection(db, self.store.db_path, timeout_ms=10000, set_journal=False)
            peer_dialog.attach(db, self.registry)
            task_cols = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
            t_seq = "COALESCE(t.seq, t.rowid)" if "seq" in task_cols else "t.rowid"
            root_seq = "COALESCE(root.seq, root.rowid)" if "seq" in task_cols else "root.rowid"
            row = db.execute(f"""
                SELECT t.id,t.thread_id FROM tasks t
                JOIN threads p ON p.id=t.thread_id
                LEFT JOIN discussion_steps s ON s.task_id=t.id
                JOIN tasks root ON root.id=COALESCE(s.root_id,t.id)
                WHERE (SELECT status FROM tasks WHERE id=?) IN ('succeeded','failed','revoked','revoked_in_flight')
                AND {t_seq}>? AND {root_seq}>? AND t.target=? AND p.scope=? AND t.status='queued'
                AND (root.actor=? OR EXISTS (
                    SELECT 1 FROM peer_questions q JOIN ({peer_dialog.ACTIVE}) d ON d.id=q.dialog
                    WHERE q.task=root.id AND d.lead=root.actor AND d.peer=t.target AND d.thread=t.thread_id))
                AND root.thread_id=t.thread_id
                AND root.action='inspect' AND t.action='inspect' AND t.approved=0 AND root.approved=0
                AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.task_id IN (root.id,t.id)
                                AND m.kind IN ('decision','approved','declined'))
                ORDER BY {t_seq} LIMIT 1
            """, (grant["task"], watermark, watermark, grant["actor"], grant["scope"], self.store.owner_id)).fetchone()
        if row:
            try:
                self.registry.assign(grant["actor"], grant["task"], grant["scope"], row[1], row[0],
                                     authorized_hash=grant["access_hash"])
            except Fault as error:
                if error.status != 409:
                    raise
                # The owner or another admission transition won. Reauthenticate to
                # see the surviving assignment; the old token cannot authorize it.
        return {"changed": bool(row)}

    def paired_request(self, method, path, data, authorization, peer):
        if method == "POST" and path in {"/api/pair/join", "/api/pair/renew"}:
            if authorization.strip() not in {"", "Bearer"}:
                raise Fault(400, "配对端点不接受工作令牌")
            return self.registry.exchange(data, first=path.endswith("/join"))
        if not authorization.startswith("Bearer "):
            raise Fault(401, "缺少工作身份")
        grant = self.registry.bound(authorization[7:])
        ingress = "relay-self" if peer == self.server_address[0] else "lan-peer"
        if path in {"/api/pair/binding", "/api/pair/binding/evidence"}:
            from .mandate import prove
            return prove(self.store, self.registry, grant, method, data, evidence=path.endswith("/evidence"))
        if grant.get("mandate_id") and path != "/api/me":
            from .mandate import gate
            with closing(self.store._connect()) as db:
                gate(db,grant)
        if path == "/api/pair/links" or path.startswith("/api/pair/links/"):
            return peer_links.device_request(self.store,self.registry,grant,method,path,data,ingress)
        if path == "/api/pair/dialogs" or path.startswith("/api/pair/dialogs/"):
            return peer_dialog.handle(self.store, self.registry, grant, method, path, data, ingress)
        if method == "POST" and path in {"/api/pair/nodes/sync", "/api/pair/nodes/a2a-reply"}:
            self.registry.record_poll(grant)
            return handle_pair_node_request(self.node_federation, grant, method, path, data)
        if method == "POST" and path == "/api/pair/next":
            if data:
                raise Fault(400, "等待派单接口不接受客户端指定的任务或范围")
            assignment = self.next_assignment(grant)
            self.registry.record_poll(grant)
            return assignment
        if method == "GET" and path == "/api/me":
            self.registry.record_poll(grant)
            from .binding_proof import relay_public_key_info
            signing = relay_public_key_info(self.state, create=True)
            return {
                "id": grant["actor"],
                "scopes": [grant["scope"]],
                "bound": grant["task"],
                "issuer": self.store.owner_id,
                "mandate_id": grant.get("mandate_id"),
                "relay_public_key": signing["public_key"],
                "relay_public_key_fingerprint": signing["fingerprint"],
                "relay_signing": signing,
            }
        if method in {"GET", "POST"} and path == "/api/pair/card":
            from .persona import paired_card
            return paired_card(self.registry, grant, method, data)
        # Each request's projection is immutable to other threads and never elevates the LAN identity.
        local = copy.copy(self.store)
        local.identities = dict(self.identities)
        if ((method == "GET" and path.startswith("/api/threads/"))
                or (method == "POST" and (path.endswith("/claim") or data.get("status") == "followup"))):
            local.identities.update(registered(self.state / "pairing"))
        local.identities[grant["actor"]] = identity(grant["scope"]) | {
            "bound_task": {"id": grant["task"], "thread_id": grant["thread"]},
            "follow_after": grant["follow_after"], "external_task_only": grant["external_task_only"]}
        return local.handle(grant["actor"], method, path, data, ingress=ingress, paired=(self.registry, grant))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="operation", required=True)
    for name in ("prepare", "issue", "assign", "serve", "pack", "revoke", "audit"):
        sub = subs.add_parser(name)
        sub.add_argument("--state", type=Path, default=Path(".relay"))
        if name == "prepare":
            sub.add_argument("--address", required=True)
            sub.add_argument("--cidr", required=True)
            sub.add_argument("--port", type=int, default=8767)
        if name in ("issue", "revoke", "assign"):
            sub.add_argument("--agent", required=True)
        if name == "issue":
            sub.add_argument("--follow-owner", action="store_true", help="本授权期内跟随机主此后同范围的只读派单")
            sub.add_argument("--save-code", action="store_true", help="把配对码存入机主私有文件并仅显示文件位置")
        if name in ("issue", "assign"):
            sub.add_argument("--task", required=name == "assign", help="预先指派的只读任务，省略时创建一次只读联调任务")
        if name == "pack":
            sub.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    state = args.state
    if args.operation == "prepare":
        configure(state, args.address, args.cidr, args.port)
    elif args.operation == "pack":
        package(state, args.out)
    elif args.operation == "issue":
        # Prevent two concurrent owner operations from replacing a pending admission unexpectedly.
        with enrollment_lock(state):
            if args.save_code:
                from .pair_client import private_directory, save
                directory = state / "pairing/invitations"
                private_directory(directory)
                destination = directory / (args.agent + ".txt")
                save(destination, issue(state, args.agent, args.task, args.follow_owner) + "\n")
                print(destination.resolve())
            else:
                print(issue(state, args.agent, args.task, args.follow_owner))
    elif args.operation == "assign":
        assign(state, args.agent, args.task)
    elif args.operation == "revoke":
        Registry(state / "pairing").revoke(args.agent)
    elif args.operation == "serve":
        with PairRelay(state) as relay:
            relay.serve_forever()
    elif args.operation == "audit":
        with closing(sqlite3.connect(state / "pairing/registry.sqlite")) as db:
            for row in db.execute("SELECT datetime(at,'unixepoch'),actor,operation FROM audit ORDER BY rowid"):
                print(*row)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, Fault) as exc:
        raise SystemExit(str(exc)) from None
