"""Local Windows maintenance for Avalon. This module never writes to the live profile."""
from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import secrets
import sqlite3
import stat
import sys
import time
import zipfile


SCHEMA = "avalon.windows-profile.v1"
ARCHIVE = re.compile(r"av-\d{8}T\d{6}Z-[0-9a-f]{10}")
UPGRADE = re.compile(r"avalon-350-to-351-\d{8}-\d{6}")
SQLITE = b"SQLite format 3\x00"
MAX_RAW = 128 * 1024 * 1024
MAX_PACKED = MAX_RAW + 8 * 1024 * 1024
MAX_ITEMS = 12000
MAX_INDEX = 4 * 1024 * 1024


class BackupError(Exception):
    """Errors intended for display. Do not interpolate paths, filenames or service data."""


def require(condition, message="备份格式或完整性检查未通过"):
    if not condition:
        raise BackupError(message)


def protect(data: bytes, *, unwrap=False) -> bytes:
    """Use the signed-in Windows user's DPAPI scope, without machine scope or prompts."""
    require(os.name == "nt" and 0 < len(data) <= MAX_PACKED, "需要 Windows 且数据须在容量限制内")

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    crypt = ctypes.WinDLL("crypt32.dll", use_last_error=True, winmode=0x800)
    kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
    fn = crypt.CryptUnprotectData if unwrap else crypt.CryptProtectData
    fn.argtypes = [
        ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob), ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob),
    ]
    fn.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    buf = ctypes.create_string_buffer(data, len(data))
    source = Blob(len(data), ctypes.addressof(buf))
    output = Blob()
    try:
        if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            raise BackupError("Windows 无法处理此备份，请核对本机登录账户和文件完整性")
        require(output.data and 0 < output.size <= MAX_PACKED)
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(ctypes.addressof(buf), 0, len(data))
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            kernel.LocalFree(output.data)


def check(path: Path, *, directory=False):
    info = path.lstat()
    redirected = stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    require(not redirected and valid, "已拒绝链接、重定向目录或特殊文件")
    return info


def local_folder():
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    require(local.is_absolute() and re.fullmatch(r"[A-Za-z]:", local.drive)
            and local == Path.home() / "AppData" / "Local" and ".." not in local.parts,
            "请使用 Windows 本机用户目录")
    drive_type = ctypes.WinDLL("kernel32.dll", winmode=0x800).GetDriveTypeW
    drive_type.argtypes = [wintypes.LPCWSTR]
    drive_type.restype = wintypes.UINT
    require(drive_type(local.anchor) == 3, "资料目录须在本机固定磁盘上")
    for item in (*reversed(local.parents), local):
        check(item, directory=True)
    return local


def ordinary(path, directory=False):
    try:
        check(path, directory=directory)
    except (BackupError, OSError):
        return False
    return True


def safe_name(name):
    require(isinstance(name, str) and 0 < len(name) <= 1024)
    rel = PurePosixPath(name)
    require(rel.as_posix() == name and not rel.is_absolute() and bool(rel.parts))
    for part in rel.parts:
        require(0 < len(part) <= 255 and part not in (".", "..") and part == part.rstrip(" .")
                and not re.search(r'[\x00-\x1f<>:"\\|?*]', part))
        reserved = os.path.isreserved(part) if hasattr(os.path, "isreserved") else PureWindowsPath(part).is_reserved()
        require(not reserved)
    return rel.parts


def path_in(root, name, *, build=False):
    check(root, directory=True)
    parts = safe_name(name)
    folder = root
    for part in parts[:-1]:
        folder /= part
        if build and not os.path.lexists(folder):
            folder.mkdir(mode=0o700)
        check(folder, directory=True)
    target = folder / parts[-1]
    require(target.resolve().is_relative_to(root.resolve()))
    if build:
        require(not os.path.lexists(target), "目标已存在，未覆盖任何现有文件")
    else:
        check(target)
    return target


def inventory(root, *, live=False):
    check(root, directory=True)
    result = {}
    def fail(_):
        raise BackupError("无法读取完整目录")
    for folder, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        for name in dirs:
            check(Path(folder) / name, directory=True)
        for name in files:
            path = Path(folder) / name
            info = check(path)
            if live and name.lower().endswith(("-wal", "-shm", "-journal")):
                # Suppress only genuine SQLite sidecars. Their committed content is
                # included by the online backup API, even with a live WAL writer.
                primary = path.with_name(name.rsplit("-", 1)[0]) if name.rsplit("-", 1)[0] else None
                if primary and primary.is_file():
                    check(primary)
                    with primary.open("rb") as f:
                        if f.read(16) == SQLITE:
                            continue
            rel = path.relative_to(root).as_posix()
            safe_name(rel)
            result[rel] = (info.st_ino, info.st_size, info.st_mtime_ns)
            require(len(result) <= MAX_ITEMS, "文件数超过本机备份上限")
    return result


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checked_bytes(path, limit):
    info = check(path)
    require(info.st_size <= limit, "文件超过本机备份容量限制")
    with path.open("rb") as stream:
        require(os.fstat(stream.fileno()).st_ino == info.st_ino, "文件已变化，请重试")
        data = stream.read(limit + 1)
    require(len(data) == info.st_size and len(data) <= limit, "文件已变化，请重试")
    return data


def database_copy(path, limit):
    check(path)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if os.path.lexists(sidecar):
            check(sidecar)
    deadline = time.monotonic() + 15
    def progress(status, remaining, pages):
        require(time.monotonic() < deadline, "数据库繁忙，请稍后重试")
        require(pages * page_size <= limit, "资料超过 128 MiB，请改用专门的离线备份流程")

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as src, \
            closing(sqlite3.connect(":memory:")) as target:
        src.execute("PRAGMA trusted_schema=OFF")
        page_size = src.execute("PRAGMA page_size").fetchone()[0]
        progress(None, None, src.execute("PRAGMA page_count").fetchone()[0])
        src.backup(target, pages=256, progress=progress)
        target.execute("PRAGMA trusted_schema=OFF")
        target.execute("PRAGMA temp_store=MEMORY")
        require(target.execute("PRAGMA quick_check").fetchall() == [("ok",)], "SQLite 快照未通过完整性检查")
        raw = target.serialize()
        require(raw.startswith(SQLITE) and len(raw) <= limit)
        return raw


def package(state):
    start = inventory(state, live=True)
    require("central.sqlite" in start and "tokens/owner" in start, "找不到本机 Avalon 机主资料")
    require(sum(row[1] for row in start.values()) <= MAX_RAW, "资料超过 128 MiB，请改用专门的离线备份流程")
    buf = BytesIO()
    entries = []
    remaining = MAX_RAW
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as z:
        for name in sorted(start):
            path = path_in(state, name)
            with path.open("rb") as stream:
                db = stream.read(16) == SQLITE
            if name == "central.sqlite":
                require(db, "工作台数据库不是可识别的 SQLite 文件")
            raw = database_copy(path, remaining) if db else checked_bytes(path, remaining)
            remaining -= len(raw)
            z.writestr(str(len(entries)), raw)
            entries.append({"name": name, "size": len(raw), "sha256": digest(raw), "sqlite": db})
        meta = json.dumps({"format": SCHEMA, "files": entries}, ensure_ascii=False).encode()
        require(len(meta) <= MAX_INDEX, "备份索引过大")
        z.writestr("manifest.json", meta)
    end = inventory(state, live=True)
    require(start.keys() == end.keys(), "复制期间目录有变化，请重试")
    for row in entries:
        name = row["name"]
        if row["sqlite"]:
            require(start[name][0] == end[name][0], "数据库文件已更换，请重试")
        else:
            require(start[name] == end[name] and digest(checked_bytes(path_in(state, name), MAX_RAW)) == row["sha256"],
                    "复制期间资料有变化，请重试")
    return buf.getvalue()


def validate(raw, destination=None):
    """Read payloads by fixed numeric key. Never extract archive-supplied zip paths."""
    require(len(raw) <= MAX_PACKED)
    with zipfile.ZipFile(BytesIO(raw)) as z:
        names = z.namelist()
        require(1 < len(names) <= MAX_ITEMS + 1 and names[-1] == "manifest.json")
        require(names[:-1] == [str(i) for i in range(len(names) - 1)])
        require(z.getinfo("manifest.json").file_size <= MAX_INDEX)
        meta = json.loads(z.read("manifest.json"))
        require(isinstance(meta, dict) and meta.get("format") == SCHEMA)
        rows = meta.get("files")
        require(isinstance(rows, list) and len(rows) == len(names) - 1)
        unique = set()
        size = databases = 0
        for idx, row in enumerate(rows):
            require(isinstance(row, dict) and set(row) == {"name", "size", "sha256", "sqlite"})
            safe_name(row["name"])
            key = row["name"].casefold()
            require(key not in unique and type(row["size"]) is int and row["size"] >= 0 and type(row["sqlite"]) is bool)
            unique.add(key)
            size += row["size"]
            require(size <= MAX_RAW and z.getinfo(str(idx)).file_size == row["size"])
            content = z.read(str(idx))
            require(len(content) == row["size"] and digest(content) == row["sha256"])
            require(content.startswith(SQLITE) == row["sqlite"])
            if row["name"] == "tokens/owner":
                require(content.strip(), "备份缺少有效的机主身份文件")
            if row["name"] == "central.sqlite":
                require(row["sqlite"])
            databases += int(row["sqlite"])
            if destination:
                output = path_in(destination, row["name"], build=True)
                with output.open("xb") as file:
                    file.write(content)
                    file.flush()
                    os.fsync(file.fileno())
                require(digest(checked_bytes(output, MAX_RAW)) == row["sha256"])
                if row["sqlite"]:
                    check_database(output)
        required = {r["name"] for r in rows if r["size"] > 0}
        require({"central.sqlite", "tokens/owner"} <= required)
    return len(rows), databases, size


def check_database(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "还原文件中的 SQLite 未通过校验")


def report(info):
    count, dbs, size = info
    print(f"已核对 {count} 个文件，含 {dbs} 个数据库，共 {size:,} 字节。")


def create(state, folder):
    check(folder, directory=True)
    data = package(state)
    validate(data)
    sealed = protect(data)
    require(protect(sealed, unwrap=True) == data)
    name = datetime.now(timezone.utc).strftime("av-%Y%m%dT%H%M%SZ-") + secrets.token_hex(5)
    output = folder / (name + ".avprofile")
    tmp = folder / (name + ".part")
    with tmp.open("xb") as f:
        f.write(sealed)
        f.flush()
        os.fsync(f.fileno())
    require(checked_bytes(tmp, MAX_PACKED) == sealed and not os.path.lexists(output))
    tmp.rename(output)
    print("已创建并复验当前 Windows 账户保护的备份", name)
    return name


def open_backup(folder, name):
    require(ARCHIVE.fullmatch(name), "请输入列表中的完整备份编号")
    raw = protect(checked_bytes(path_in(folder, name + ".avprofile"), MAX_PACKED), unwrap=True)
    print("Windows 账户解封、备份格式与文件摘要")
    report(validate(raw))
    return raw


def extract(folder, name):
    raw = open_backup(folder, name)
    # The destination is always new, access-restricted, and outside the live installation.
    output = folder / ("restore-" + name + "-" + secrets.token_hex(5))
    temporary = folder / (output.name + ".partial")
    temporary.mkdir(mode=0o700)
    try:
        check(temporary, directory=True)
        require(temporary.resolve().parent == folder.resolve())
        info = validate(raw, temporary)
        check(temporary, directory=True)
        require(not os.path.lexists(output))
        temporary.rename(output)
    except BaseException:
        print("还原未完成。以下隔离目录可能含明文身份文件，请勿使用或分享。")
        print(temporary)
        raise
    print("还原后文件复核与数据库结构快检")
    report(info)
    print("已在独立目录完成校验和还原。请保护此目录中的身份文件，不要将它发送给他人。")
    print(output)
    return output


def verify_upgrade(base, tag):
    require(UPGRADE.fullmatch(tag), "升级备份编号无效")
    folder = base / tag
    check(folder, directory=True)
    for label, summary, key in (("before", "plan.json", "private"), ("checkpoint", "checkpoint.json", "files")):
        branch = folder / label
        manifest = json.loads(checked_bytes(path_in(folder, summary), MAX_INDEX))[key]
        require(isinstance(manifest, dict) and set(manifest) == set(inventory(branch)))
        require({"central.sqlite", "tokens/owner"} <= manifest.keys())
        by_name = {name.casefold(): name for name in manifest}
        require(len(by_name) == len(manifest))
        dbs = size = 0
        for name, sha in manifest.items():
            src = path_in(branch, name)
            content = checked_bytes(src, MAX_RAW)
            if name == "central.sqlite":
                require(content.startswith(SQLITE))
            if name == "tokens/owner":
                require(content.strip())
            require(digest(content) == sha, "升级快照有文件变化，已停止核对")
            if content.startswith(SQLITE):
                for suffix in ("-wal", "-journal"):
                    sidecar = by_name.get(name.casefold() + suffix)
                    if sidecar:
                        require(check(path_in(branch, sidecar)).st_size == 0,
                                "升级快照包含非空的独立数据库日志，请用离线维护流程核对")
                check_database(src)
                dbs += 1
            size += len(content)
        print("升级前在线快照" if label == "before" else "切换前停机快照")
        report((len(manifest), dbs, size))


def main():
    parser = argparse.ArgumentParser(description="Avalon 本机资料备份和核对工具",
        epilog="extract 会在本机创建包含机主身份文件的独立明文目录。不会自动替换工作台。")
    parser.add_argument("action", choices=("list", "create", "verify", "extract", "verify-upgrade", "menu"),
                        nargs="?", default="list")
    parser.add_argument("name", nargs="?", default="")
    args = parser.parse_args()
    require(os.name == "nt" and sys.version_info >= (3, 13), "请使用 Windows 桌面内置的 Python 3.13 或更新版本")
    local = local_folder()
    base = local / "Avalon-Backups"
    folder = base / "profiles"
    for directory in (base, folder):
        if os.path.lexists(directory):
            check(directory, directory=True)
    if args.action in ("list", "menu"):
        print("Avalon 本机资料维护")
        if base.is_dir():
            for item in sorted(base.iterdir()):
                if UPGRADE.fullmatch(item.name) and ordinary(item, directory=True):
                    print("升级记录", item.name)
        if folder.is_dir():
            for item in sorted(folder.glob("*.avprofile")):
                if ARCHIVE.fullmatch(item.stem) and ordinary(item):
                    print("资料备份", item.stem)
            for item in sorted(folder.glob("restore-*.partial")):
                if re.fullmatch(r"restore-av-\d{8}T\d{6}Z-[0-9a-f]{10}-[0-9a-f]{10}\.partial", item.name):
                    print("有未完成的明文还原目录，请在本机核查", item.name)
        if args.action == "list":
            return
        print("\n1  核对升级前两组快照\n2  创建加密资料备份\n3  校验资料备份\n4  还原到新的独立目录\n回车退出")
        choice = input("选择操作  ").strip()
        args.action = {"1":"verify-upgrade", "2":"create", "3":"verify", "4":"extract"}.get(choice)
        if not args.action:
            return
        if args.action != "create":
            args.name = input("粘贴上方相应的完整编号  ").strip()
        if args.action == "extract" and input("将生成含机主身份的明文目录，输入 RESTORE 继续  ") != "RESTORE":
            return
    if args.action == "create":
        install = local / "Avalon"
        check(install, directory=True)
        for directory in (base, folder):
            if not os.path.lexists(directory):
                directory.mkdir(mode=0o700)
            check(directory, directory=True)
        create(install / ".relay", folder)
    elif args.action == "verify":
        open_backup(folder, args.name)
    elif args.action == "verify-upgrade":
        verify_upgrade(base, args.name)
    elif args.action == "extract":
        extract(folder, args.name)


if __name__ == "__main__":
    try:
        main()
    except BackupError as e:
        sys.exit(str(e))
    except (OSError, sqlite3.Error, ValueError, KeyError, EOFError, RuntimeError, zipfile.BadZipFile, MemoryError):
        sys.exit("操作未完成，请检查文件、磁盘空间和 Windows 账户。原工作台未被覆盖。")
