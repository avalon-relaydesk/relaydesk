"""Prepare, run or revoke the ticket-specific LAN HTTPS worker API."""
import argparse
from datetime import datetime, timezone
import ipaddress
import json
from pathlib import Path
import ssl

from .enrollment import AGENT, PROFILE, check_network, prepare, read_profile
from .server import Relay


class LanRelay(Relay):
    def __init__(self, state):
        state = Path(state)
        grant = read_profile(state)
        address, port = grant["address"], grant["port"]
        check_network(address, grant["cidr"], port)
        self.allowed_network = ipaddress.IPv4Network(grant["cidr"])
        self.directory = state / PROFILE
        self.deadline = datetime.fromisoformat(grant["expires"]).timestamp()
        self.credential_hash = grant["token_hash"]
        if not self.active():
            raise ValueError("Windows 授权已撤销或过期")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.directory / "server.pem", self.directory / "server.key")
        super().__init__((address, port), state)
        self.worker_only = True
        for identity in self.identities.values():
            identity.pop("token_hash", None)
        self.identities[AGENT]["token_hash"] = self.credential_hash
        try:
            self.socket = context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
        except BaseException:
            self.server_close()
            raise

    def active(self):
        return (not (self.directory / "revoked").exists()
                and datetime.now(timezone.utc).timestamp() < self.deadline)

    def authenticate(self, token):
        if not self.active():
            return None
        actor = super().authenticate(token)
        return actor if actor == AGENT else None

    def verify_request(self, request, client_address):
        return self.active() and ipaddress.ip_address(client_address[0]) in self.allowed_network


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["prepare", "serve", "status", "revoke"])
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--address")
    parser.add_argument("--cidr")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    if args.operation == "prepare":
        if not args.address or not args.cidr:
            parser.error("prepare requires --address and --cidr")
        prepare(args.state, args.address, args.cidr, args.port)
    elif args.operation == "serve":
        with LanRelay(args.state) as relay:
            print(f"Windows worker API https://{relay.server_address[0]}:{relay.server_port}", flush=True)
            relay.serve_forever()
        return
    elif args.operation == "revoke":
        (args.state / PROFILE / "revoked").touch(mode=0o600)
    info = json.loads((args.state / PROFILE / "pickup/handoff.json").read_text())
    info["revoked"] = (args.state / PROFILE / "revoked").exists()
    print(json.dumps(info, indent=2))


if __name__ == "__main__":
    main()
