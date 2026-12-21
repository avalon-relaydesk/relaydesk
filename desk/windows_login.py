"""Interactive, local-only entry to the existing desk.admin login command."""
from __future__ import annotations

import os
from pathlib import Path
import sys


def main():
    if not sys.stdin or not sys.stdout or not sys.stdin.isatty() or not sys.stdout.isatty():
        return 1
    print("Avalon RelayDesk  /  本机登录  /  Local sign-in\n")
    print("仅供本机机主使用。停止共享屏幕后再显示口令。请勿把口令发给任何人。")
    print("For the local owner. Stop screen sharing. Never send the key to anyone.")
    if input("\n在本窗口显示个人口令？ Show your sign-in key here? [y/N] ").strip().lower() != "y":
        return 0
    custom = os.environ.get("AVALON_STATE_DIR", "").strip()
    state = Path(custom) if custom else Path(os.environ["LOCALAPPDATA"]) / "Avalon" / ".relay"
    if not state.is_absolute() or not (state / "identities.json").is_file():
        print("请先启动 Avalon 并等待工作台就绪。 / Start Avalon and wait for the workspace.")
        input("Enter ↵ ")
        return 2
    from . import admin
    original = sys.argv
    try:
        sys.argv = ["desk.admin", "login", "--state", str(state)]
        print("\n仅粘贴到本机 Avalon 的个人口令框。 / Paste only into your local Avalon window.\n")
        admin.main()
    except (OSError, ValueError, RuntimeError, SystemExit):
        print("无法读取口令，请检查本机工作区。 / Check your local workspace.")
        return 2
    finally:
        sys.argv = original
        input("\n按回车关闭窗口。 / Press Enter to close. ")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
