"""Migration v3502: Reassemble fragmented `project_memory` rows into Vault files + light indexes.

CLI usage:
    python -m desk.vault_migrate --state <dir>          # dry-run (default, zero mutations)
    python -m desk.vault_migrate --state <dir> --apply  # backup + idempotent migration

Guarantees:
- Before any mutation under `--apply`, creates `<state>/central.sqlite.pre-vault-v3502.bak`
  using SQLite Online Backup (`conn.backup()`), atomically replaced into place.
- Groups fragmented `project_memory` rows by `(scope, project, source_handoff_id)` in `rowid ASC`
  order, seamlessly concatenates the split body, deduplicates by SHA-256, persists full content
  to `<state>/vault/blobs/sha256/<ab>/<sha256>` and `<state>/vault/handoffs/<date>-<slug>.md`,
  writes light-index rows with `summary <= 500` UTF-8 bytes, marks prior versions `superseded`,
  and marks original fragment rows `status='migrated_legacy'` without hard-deleting any data.
- 100% idempotent on re-run (zero changes, zero duplicate rows/files).
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import uuid

from .fs_compat import atomic_replace, ensure_private_dir, ensure_private_file_permissions
from .handoff_ledger import (
    delete_project_memory_fts,
    ensure_schema,
    upsert_project_memory_fts,
)
from .sqlite_compat import configure_connection
from .store import timestamp, uid
from .vault import (
    _upsert_vault_blob_in_conn,
    derive_doc_key,
    extract_title_from_content,
    make_light_summary,
    persist_vault_files,
    safe_slug,
)

MIGRATION_VERSION = 3502
MIGRATION_NAME = "v36_p1a_vault_light_index_migration"
BACKUP_FILENAME = "central.sqlite.pre-vault-v3502.bak"
LIGHT_SUMMARY_MAX_BYTES = 500


def create_online_backup(db_path: Path, backup_path: Path) -> Path:
    """Create a crash-safe SQLite Online Backup (`conn.backup()`) at `backup_path`."""
    ensure_private_dir(backup_path.parent, parents=True, exist_ok=True)
    tmp_path = backup_path.parent / f".{backup_path.name}.{uuid.uuid4().hex}.tmp"
    src_conn = sqlite3.connect(os.fspath(db_path), timeout=30)
    dst_conn = sqlite3.connect(os.fspath(tmp_path), timeout=30)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    except BaseException:
        dst_conn.close()
        src_conn.close()
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    dst_conn.close()
    src_conn.close()
    ensure_private_file_permissions(tmp_path, 0o600)
    atomic_replace(tmp_path, backup_path)
    return backup_path


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _load_handoff_meta(conn: sqlite3.Connection) -> dict[str, dict]:
    if not _table_exists(conn, "structured_handoffs"):
        return {}
    rows = conn.execute("SELECT id, thread_id, goal, created_at FROM structured_handoffs").fetchall()
    return {
        str(r["id"]): {
            "thread_id": str(r["thread_id"] or ""),
            "goal": str(r["goal"] or ""),
            "created_at": str(r["created_at"] or ""),
        }
        for r in rows
    }


def _collect_legacy_groups(conn: sqlite3.Connection) -> tuple[list[dict], int, int]:
    """Identify unmigrated `project_memory` rows and group fragments by `source_handoff_id` in `rowid ASC`."""
    if not _table_exists(conn, "project_memory"):
        return [], 0, 0
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(project_memory)").fetchall()}
    has_status = "status" in cols
    has_file_path = "file_path" in cols
    has_sha = "sha256" in cols

    clauses: list[str] = []
    if has_status:
        clauses.append("status = 'active'")
    if has_file_path:
        clauses.append("file_path = ''")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT rowid AS _rowid, * FROM project_memory{where} ORDER BY rowid ASC"
    ).fetchall()

    # Skip rows that are already single short rows backfilled with sha256 (<= 500 B).
    grouped: dict[tuple, list[dict]] = {}
    group_order: list[tuple] = []
    total_candidate_rows = 0
    total_candidate_bytes = 0

    for r in rows:
        d = dict(r)
        raw_sum = str(d.get("summary") or "")
        sum_bytes = len(raw_sum.encode("utf-8"))
        already_sha = bool(has_sha and str(d.get("sha256") or "").strip())
        hid = d.get("source_handoff_id")
        if hid:
            gkey = (str(d["scope"]), str(d["project"]), "handoff", str(hid))
        else:
            gkey = (str(d["scope"]), str(d["project"]), "row", str(d["id"]))
        if gkey not in grouped:
            grouped[gkey] = []
            group_order.append(gkey)
        grouped[gkey].append(d)
        # Track raw candidate totals before deciding singleton short vs multi-fragment/large.
        if already_sha and not hid and sum_bytes <= LIGHT_SUMMARY_MAX_BYTES:
            continue

    handoff_meta = _load_handoff_meta(conn)
    groups: list[dict] = []
    for gkey in group_order:
        items = grouped[gkey]
        # Skip single already-backfilled short active rows (no-op on re-run).
        if (
            len(items) == 1
            and has_sha
            and str(items[0].get("sha256") or "").strip()
            and len(str(items[0].get("summary") or "").encode("utf-8")) <= LIGHT_SUMMARY_MAX_BYTES
        ):
            continue
        reassembled = "".join(str(it.get("summary") or "") for it in items)
        content_bytes = reassembled.encode("utf-8")
        digest = hashlib.sha256(content_bytes).hexdigest()
        size_bytes = len(content_bytes)
        total_candidate_rows += len(items)
        total_candidate_bytes += size_bytes

        first = items[0]
        hid = first.get("source_handoff_id")
        hmeta = handoff_meta.get(str(hid), {}) if hid else {}
        heading_title = ""
        for ln in reassembled.splitlines():
            s = ln.strip()
            if s.startswith("#"):
                heading_title = s.lstrip("#").strip()[:240]
                break
        title = (
            heading_title
            or (str(first.get("title") or "").strip()[:240] if "title" in first else "")
            or hmeta.get("goal", "")[:240]
            or extract_title_from_content(reassembled)
        )
        doc_key = (
            str(first.get("doc_key") or "").strip()
            if "doc_key" in first and str(first.get("doc_key") or "").strip()
            else derive_doc_key(title)
        )
        light_summary = make_light_summary(
            title,
            reassembled,
            max_chars=LIGHT_SUMMARY_MAX_BYTES,
            max_bytes=LIGHT_SUMMARY_MAX_BYTES,
        )
        groups.append({
            "scope": str(first["scope"]),
            "project": str(first["project"]),
            "source_handoff_id": hid,
            "thread_id": hmeta.get("thread_id", "") or str(first.get("thread_id") or ""),
            "author": str(first["author"]),
            "kind": str(first["kind"]),
            "ref": str(first.get("ref") or ""),
            "created_at": min(str(it["created_at"]) for it in items),
            "min_rowid": min(int(it["_rowid"]) for it in items),
            "rows": items,
            "reassembled": reassembled,
            "content_bytes": content_bytes,
            "sha256": digest,
            "size_bytes": size_bytes,
            "title": title,
            "doc_key": doc_key,
            "light_summary": light_summary,
            "needs_vault": (len(items) > 1 or size_bytes > LIGHT_SUMMARY_MAX_BYTES),
        })

    groups.sort(key=lambda g: (g["created_at"], g["min_rowid"]))
    return groups, total_candidate_rows, total_candidate_bytes


def _simulate_dry_run(conn: sqlite3.Connection, state_dir: Path, db_path: Path) -> dict:
    groups, cand_rows, cand_bytes = _collect_legacy_groups(conn)
    seen_sha: dict[tuple[str, str, str], str] = {}
    active_by_key: dict[tuple[str, str, str], dict] = {}

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(project_memory)").fetchall()} if _table_exists(conn, "project_memory") else set()
    if {"status", "sha256", "doc_key", "version"}.issubset(cols):
        existing_rows = conn.execute(
            "SELECT id, scope, project, doc_key, version, sha256, status FROM project_memory "
            "WHERE status IN ('active', 'superseded') AND sha256 != ''"
        ).fetchall()
        for r in existing_rows:
            seen_sha[(r["scope"], r["project"], r["sha256"])] = r["id"]
            if r["status"] == "active" and r["doc_key"]:
                active_by_key[(r["scope"], r["project"], r["doc_key"])] = {
                    "id": r["id"],
                    "version": int(r["version"] or 1),
                }

    created_docs = 0
    superseded_docs = 0
    deduplicated_groups = 0
    migrated_legacy_rows = 0
    in_place_backfilled = 0
    planned_docs: list[dict] = []

    for g in groups:
        if not g["needs_vault"]:
            in_place_backfilled += len(g["rows"])
            continue
        migrated_legacy_rows += len(g["rows"])
        sha_key = (g["scope"], g["project"], g["sha256"])
        if sha_key in seen_sha:
            deduplicated_groups += 1
            planned_docs.append({
                "action": "deduplicate",
                "source_handoff_id": g["source_handoff_id"],
                "fragment_count": len(g["rows"]),
                "doc_key": g["doc_key"],
                "title": g["title"],
                "sha256": g["sha256"],
                "size_bytes": g["size_bytes"],
                "summary_bytes": len(g["light_summary"].encode("utf-8")),
                "duplicate_of": seen_sha[sha_key],
            })
            continue
        dk = (g["scope"], g["project"], g["doc_key"])
        prev = active_by_key.get(dk)
        next_ver = (prev["version"] + 1) if prev else 1
        if prev:
            superseded_docs += 1
        sim_id = f"dryrun-{created_docs + 1}"
        seen_sha[sha_key] = sim_id
        active_by_key[dk] = {"id": sim_id, "version": next_ver}
        created_docs += 1
        slug = safe_slug(g["doc_key"] or g["title"], fallback=g["sha256"][:12])
        date_p = g["created_at"][:10]
        fname = f"{date_p}-{slug}.md" if next_ver <= 1 else f"{date_p}-{slug}-v{next_ver}.md"
        planned_docs.append({
            "action": "create_vault_doc",
            "source_handoff_id": g["source_handoff_id"],
            "fragment_count": len(g["rows"]),
            "doc_key": g["doc_key"],
            "version": next_ver,
            "title": g["title"],
            "sha256": g["sha256"],
            "size_bytes": g["size_bytes"],
            "summary_bytes": len(g["light_summary"].encode("utf-8")),
            "file_path": f"handoffs/{fname}",
        })

    return {
        "mode": "dry_run",
        "version": MIGRATION_VERSION,
        "state_dir": str(state_dir),
        "db_path": str(db_path),
        "backup_path": str(state_dir / BACKUP_FILENAME),
        "backup_created": False,
        "legacy_rows_found": cand_rows,
        "legacy_bytes_total": cand_bytes,
        "groups_inspected": len(groups),
        "migrated_legacy_rows": migrated_legacy_rows,
        "created_docs": created_docs,
        "superseded_docs": superseded_docs,
        "deduplicated_groups": deduplicated_groups,
        "in_place_backfilled": in_place_backfilled,
        "changed": bool(migrated_legacy_rows or in_place_backfilled),
        "documents": planned_docs,
    }


def migrate_state(state_dir: Path | str, *, apply: bool = False) -> dict:
    """Run v3502 Vault light-index migration in dry-run (default) or `--apply` mode."""
    state = Path(state_dir)
    db_path = state / "central.sqlite"
    if not db_path.is_file():
        raise FileNotFoundError(f"找不到数据库文件：{db_path}")

    if not apply:
        ro_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(ro_uri, uri=True, timeout=10)) as ro_conn:
            ro_conn.row_factory = sqlite3.Row
            return _simulate_dry_run(ro_conn, state, db_path)

    backup_path = state / BACKUP_FILENAME
    backup_created = False
    if not backup_path.exists():
        create_online_backup(db_path, backup_path)
        backup_created = True

    conn = sqlite3.connect(os.fspath(db_path), isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        configure_connection(conn, db_path, timeout_ms=30000, set_journal=False)
        conn.execute("PRAGMA foreign_keys=ON")
        ensure_schema(conn)

        groups, cand_rows, cand_bytes = _collect_legacy_groups(conn)
        created_docs = 0
        superseded_docs = 0
        deduplicated_groups = 0
        migrated_legacy_rows = 0
        in_place_backfilled = 0
        doc_records: list[dict] = []
        now = timestamp()

        conn.execute("BEGIN IMMEDIATE")
        try:
            for g in groups:
                if not g["needs_vault"]:
                    row = g["rows"][0]
                    conn.execute(
                        """
                        UPDATE project_memory
                        SET sha256=?, size_bytes=?,
                            updated_at=CASE WHEN updated_at='' THEN created_at ELSE updated_at END
                        WHERE id=?
                        """,
                        (g["sha256"], g["size_bytes"], row["id"]),
                    )
                    upsert_project_memory_fts(
                        conn,
                        memory_id=row["id"],
                        scope=g["scope"],
                        project=g["project"],
                        title=g["title"],
                        summary=str(row["summary"] or ""),
                        kind=g["kind"],
                    )
                    in_place_backfilled += 1
                    continue

                dup_row = conn.execute(
                    """
                    SELECT id, version, file_path, status FROM project_memory
                    WHERE scope=? AND project=? AND sha256=? AND status IN ('active', 'superseded')
                    ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, version DESC
                    LIMIT 1
                    """,
                    (g["scope"], g["project"], g["sha256"]),
                ).fetchone()

                if dup_row is not None:
                    target_id = str(dup_row["id"])
                    for old_row in g["rows"]:
                        conn.execute(
                            "UPDATE project_memory SET status='migrated_legacy', superseded_by=?, updated_at=? WHERE id=?",
                            (target_id, now, old_row["id"]),
                        )
                        delete_project_memory_fts(conn, old_row["id"])
                        migrated_legacy_rows += 1
                    deduplicated_groups += 1
                    doc_records.append({
                        "action": "deduplicate",
                        "source_handoff_id": g["source_handoff_id"],
                        "fragment_count": len(g["rows"]),
                        "doc_key": g["doc_key"],
                        "title": g["title"],
                        "sha256": g["sha256"],
                        "size_bytes": g["size_bytes"],
                        "duplicate_of": target_id,
                    })
                    continue

                prev_active = conn.execute(
                    """
                    SELECT id, version FROM project_memory
                    WHERE scope=? AND project=? AND doc_key=? AND status='active' AND file_path != ''
                    """,
                    (g["scope"], g["project"], g["doc_key"]),
                ).fetchall()
                max_ver_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(version), 0) AS mv FROM project_memory
                    WHERE scope=? AND project=? AND doc_key=? AND file_path != ''
                    """,
                    (g["scope"], g["project"], g["doc_key"]),
                ).fetchone()
                next_version = (int(max_ver_row["mv"]) + 1) if max_ver_row is not None else 1

                slug = safe_slug(g["doc_key"] or g["title"], fallback=g["sha256"][:12])
                blob_rel, file_rel, _ = persist_vault_files(
                    state,
                    subdir="handoffs",
                    slug=slug,
                    date_prefix=g["created_at"][:10],
                    content_bytes=g["content_bytes"],
                    version=next_version,
                    sha256=g["sha256"],
                    ext=".md",
                )
                _upsert_vault_blob_in_conn(
                    conn,
                    sha256=g["sha256"],
                    size_bytes=g["size_bytes"],
                    mime_type="text/markdown",
                    blob_rel=blob_rel,
                    origin_node_id="",
                    now=now,
                )

                new_doc_id = uid()
                conn.execute(
                    """
                    INSERT INTO project_memory(
                        id, scope, project, source_handoff_id, author, kind, summary, ref, created_at,
                        doc_key, version, title, tags_json, file_path, mime_type, sha256, size_bytes,
                        origin_node_id, thread_id, superseded_by, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, 'text/markdown', ?, ?, '', ?, '', 'active', ?)
                    """,
                    (
                        new_doc_id,
                        g["scope"],
                        g["project"],
                        g["source_handoff_id"],
                        g["author"],
                        g["kind"],
                        g["light_summary"],
                        file_rel,
                        g["created_at"],
                        g["doc_key"],
                        next_version,
                        g["title"],
                        file_rel,
                        g["sha256"],
                        g["size_bytes"],
                        g["thread_id"],
                        g["created_at"],
                    ),
                )
                created_docs += 1

                for pr in prev_active:
                    conn.execute(
                        "UPDATE project_memory SET status='superseded', superseded_by=?, updated_at=? WHERE id=?",
                        (new_doc_id, now, pr["id"]),
                    )
                    delete_project_memory_fts(conn, pr["id"])
                    superseded_docs += 1

                for old_row in g["rows"]:
                    conn.execute(
                        "UPDATE project_memory SET status='migrated_legacy', superseded_by=?, updated_at=? WHERE id=?",
                        (new_doc_id, now, old_row["id"]),
                    )
                    delete_project_memory_fts(conn, old_row["id"])
                    migrated_legacy_rows += 1

                upsert_project_memory_fts(
                    conn,
                    memory_id=new_doc_id,
                    scope=g["scope"],
                    project=g["project"],
                    title=g["title"],
                    summary=g["light_summary"],
                    kind=g["kind"],
                )
                doc_records.append({
                    "action": "create_vault_doc",
                    "id": new_doc_id,
                    "source_handoff_id": g["source_handoff_id"],
                    "fragment_count": len(g["rows"]),
                    "doc_key": g["doc_key"],
                    "version": next_version,
                    "title": g["title"],
                    "sha256": g["sha256"],
                    "size_bytes": g["size_bytes"],
                    "summary_bytes": len(g["light_summary"].encode("utf-8")),
                    "file_path": file_rel,
                })

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (MIGRATION_VERSION, MIGRATION_NAME, now),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        uv_row = conn.execute("PRAGMA user_version").fetchone()
        cur_uv = int(uv_row[0]) if uv_row else 0
        if cur_uv < MIGRATION_VERSION:
            conn.execute(f"PRAGMA user_version = {int(MIGRATION_VERSION)}")

        active_rows = conn.execute(
            "SELECT id, summary, size_bytes, file_path FROM project_memory WHERE status='active'"
        ).fetchall()
        superseded_count = conn.execute(
            "SELECT COUNT(*) FROM project_memory WHERE status='superseded'"
        ).fetchone()[0]
        legacy_count = conn.execute(
            "SELECT COUNT(*) FROM project_memory WHERE status='migrated_legacy'"
        ).fetchone()[0]
        total_rows = conn.execute("SELECT COUNT(*) FROM project_memory").fetchone()[0]
        max_active_summary_bytes = max(
            (len(str(r["summary"] or "").encode("utf-8")) for r in active_rows),
            default=0,
        )

        return {
            "mode": "apply",
            "version": MIGRATION_VERSION,
            "state_dir": str(state),
            "db_path": str(db_path),
            "backup_path": str(backup_path),
            "backup_created": backup_created,
            "legacy_rows_found": cand_rows,
            "legacy_bytes_total": cand_bytes,
            "groups_inspected": len(groups),
            "migrated_legacy_rows": migrated_legacy_rows,
            "created_docs": created_docs,
            "superseded_docs": superseded_docs,
            "deduplicated_groups": deduplicated_groups,
            "in_place_backfilled": in_place_backfilled,
            "active_docs_after": len(active_rows),
            "superseded_docs_after": int(superseded_count),
            "migrated_legacy_after": int(legacy_count),
            "total_rows_after": int(total_rows),
            "active_summary_max_bytes": max_active_summary_bytes,
            "changed": bool(migrated_legacy_rows or created_docs or in_place_backfilled),
            "documents": doc_records,
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Avalon Vault migration v3502 (reassemble legacy project_memory fragments into light indexes)."
    )
    parser.add_argument("--state", type=Path, required=True, help="Relay state directory containing central.sqlite")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute SQLite Online Backup and apply migration (default is read-only dry-run)",
    )
    args = parser.parse_args(argv)
    try:
        report = migrate_state(args.state, apply=bool(args.apply))
    except FileNotFoundError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **report}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
