"""Pair a private mailbox gateway on the RelayDesk host."""
import argparse
import json
from pathlib import Path


def overlap(first, second):
    a, b = first.resolve(), second.resolve()
    return a.is_relative_to(b) or b.is_relative_to(a)


def check_paths(mailbox, credentials):
    if overlap(mailbox, credentials):
        raise ValueError("成员收件箱和中继凭据必须使用各自独立的目录")


def device_dir(state, actor):
    from .pair_registry import ACTOR
    if not ACTOR.fullmatch(actor):
        raise ValueError("成员 ID 无效")
    return state / "cloud-devices" / actor


def enroll(state, actor, mailbox):
    from .cloud_worker import prepare_mailbox
    from .enrollment import enrollment_lock
    from .pair import issue, settings
    from .pair_client import connect, device_lock, private_directory, save, self_check
    check_paths(mailbox, state)
    prepare_mailbox(mailbox, actor)
    home = device_dir(state, actor)
    private_directory(home)
    package = home / "connection"
    private_directory(package)
    save(package / "endpoint.json", json.dumps({"url": settings(state)["url"]}))
    save(package / "ca.pem", (state / "pairing/pickup/ca.pem").read_text(encoding="ascii"))
    with device_lock(home):
        # Ask for a fresh code only after existing credentials have been tried.
        def authorize():
            with enrollment_lock(state):
                return issue(state, actor, follow_owner=True)

        client, grant = connect(package, home, authorize, actor)
        self_check(client, grant)
    return grant


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["enroll"])
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--actor", required=True)
    parser.add_argument("--mailbox", required=True, type=Path)
    args = parser.parse_args()
    grant = enroll(args.state.resolve(), args.actor, args.mailbox)
    print(f"邮箱网关已配对为 {grant['actor']}，范围 {grant['scope']}。")


if __name__ == "__main__":
    from .store import Fault
    from .worker import RemoteError
    try:
        main()
    except (ValueError, OSError, Fault, RemoteError) as exc:
        raise SystemExit(str(exc)) from None
