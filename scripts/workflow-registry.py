#!/usr/bin/env python3
"""Local cross-harness task registry. Standard library only; never uses network."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
from datetime import datetime, timezone

FIELDS = ("jira_keys", "task_group", "priority", "repository", "target_branch",
          "worker_id", "worktree", "dependencies", "owned_paths", "phase",
          "pr_url", "head_sha", "merge_sha", "reviews", "ci", "cd", "blockers",
          "next_action", "objective", "acceptance_criteria", "architecture_constraints",
          "changes", "validation", "remaining_work")


def now():
    return datetime.now(timezone.utc).isoformat()


def emit(value):
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


def task_id(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("task ID must be 1-128 letters, digits, dots, underscores or hyphens")
    return value


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("value must contain non-whitespace text")
    return value


def payload(path):
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict) or set(data) - set(FIELDS):
        raise ValueError("handoff must be an object containing only supported registry fields")
    for key in ("jira_keys", "dependencies", "owned_paths", "reviews", "ci", "cd",
                "blockers", "acceptance_criteria", "changes", "validation", "remaining_work"):
        if key in data and not isinstance(data[key], list):
            raise ValueError(f"{key} must be a list")
    for key in ("repository", "worktree"):
        if data.get(key):
            data[key] = str(Path(data[key]).expanduser().resolve())
    return data


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
      CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY, data TEXT NOT NULL, owner TEXT, token TEXT,
        claimed_at TEXT, updated_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS resources (
        resource TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id)
      );
      CREATE TABLE IF NOT EXISTS recoveries (
        task_id TEXT NOT NULL, previous_owner TEXT, previous_claimed_at TEXT,
        reason TEXT NOT NULL, recovered_at TEXT NOT NULL
      );
    """)
    return db


def read_task(db, key):
    row = db.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
    if row is None:
        raise ValueError("task not found")
    return row


def public(row, include_token=False):
    result = dict(json.loads(row["data"]), id=row["id"], owner=row["owner"],
                  claimed_at=row["claimed_at"], updated_at=row["updated_at"])
    if include_token:
        result["claim_token"] = row["token"]
    return result


def authorize(row, owner, token):
    if not row["owner"] or row["owner"] != owner or not secrets.compare_digest(row["token"] or "", token or ""):
        raise ValueError("claim owner/token do not match; no state changed")


def filesystem_is_case_insensitive(path):
    """Probe an existing path component to preserve case-sensitive distinctions."""
    current = Path(path)
    for candidate in (current, *current.parents):
        name = candidate.name
        index = next((i for i, char in enumerate(name)
                      if char.isascii() and char.isalpha()), None)
        if index is None:
            continue
        char = name[index]
        alternate_name = name[:index] + (char.swapcase()) + name[index + 1:]
        alternate = candidate.with_name(alternate_name)
        try:
            if alternate.exists() and os.path.samefile(candidate, alternate):
                return True
        except OSError:
            continue
    return False


def worktree_resource(worktree):
    path = Path(worktree).expanduser().resolve()
    ancestor = path
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    identity = str(path)
    if filesystem_is_case_insensitive(ancestor):
        identity = identity.casefold()
    return "worktree:" + identity


def claimed_worktree_owner(db, worktree):
    """Find exact or filesystem-equivalent worktree locks, including legacy rows."""
    resource = worktree_resource(worktree)
    rows = db.execute("""SELECT resources.resource, resources.task_id, tasks.data
                         FROM resources JOIN tasks ON tasks.id=resources.task_id""").fetchall()
    for row in rows:
        if row["resource"] == resource:
            return row["task_id"]
        held_worktree = json.loads(row["data"]).get("worktree")
        if not held_worktree:
            continue
        if worktree_resource(held_worktree) == resource:
            return row["task_id"]
        try:
            if os.path.samefile(worktree, held_worktree):
                return row["task_id"]
        except OSError:
            # Missing paths cannot alias physically; exact resource keys still match.
            continue
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="Explicit workspace-local SQLite path")
    parser.add_argument("--dry-run", action="store_true", help="Validate inputs and describe intent; never opens the DB")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("put", "claim", "release", "recover", "handoff"):
        p = sub.add_parser(command)
        p.add_argument("id", type=task_id)
        if command == "put":
            p.add_argument("--file", required=True)
            p.add_argument("--owner", type=nonempty)
            p.add_argument("--token")
        if command in ("claim", "release"):
            p.add_argument("--owner", required=True, type=nonempty)
        if command == "release":
            p.add_argument("--token", required=True, type=nonempty)
        if command == "recover":
            p.add_argument("--expected-owner", required=True,
                           help="Exact current owner; empty only for a legacy malformed claim")
            p.add_argument("--expected-claimed-at", required=True, type=nonempty)
            p.add_argument("--reason", required=True, type=nonempty)
            p.add_argument("--confirm-abandoned", action="store_true", required=True,
                           help="Operator verified the prior worker stopped writing")
    p = sub.add_parser("status")
    p.add_argument("id", nargs="?", type=task_id)
    args = parser.parse_args(argv)
    data = payload(args.file) if args.command == "put" else None
    if args.dry_run:
        emit({"dry_run": True, "command": args.command, "id": getattr(args, "id", None),
              "db": str(args.db), "fields": sorted(data or {}),
              "note": "No DB read or write; ownership and conflicts are not evaluated"})
        return 0
    # Read-only commands never create a DB or its parent directory.
    if args.command in ("status", "handoff"):
        if not args.db.is_file():
            raise ValueError("registry DB does not exist")
        db = sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        if getattr(args, "id", None):
            emit(public(read_task(db, args.id)))
        else:
            emit([public(row) for row in db.execute("SELECT * FROM tasks ORDER BY id")])
        db.close()
        return 0
    if args.command == "recover" and not args.db.is_file():
        raise ValueError("registry DB does not exist")
    db = connect(args.db)
    try:
        db.execute("BEGIN IMMEDIATE")
        if args.command == "put":
            row = db.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
            if row and row["owner"] is not None:
                authorize(row, args.owner, args.token)
                # Changing a claimed worktree would bypass its exclusive lock.
                if data.get("worktree") != json.loads(row["data"]).get("worktree"):
                    raise ValueError("release claim before changing worktree")
            db.execute("""INSERT INTO tasks(id,data,updated_at) VALUES(?,?,?)
              ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at""",
                       (args.id, json.dumps(data), now()))
            result = public(read_task(db, args.id))
        elif args.command == "claim":
            row = read_task(db, args.id)
            if row["owner"] is not None:
                raise ValueError("task is already claimed; release requires its owner/token")
            worktree = json.loads(row["data"]).get("worktree")
            if not worktree:
                raise ValueError("task must declare a worktree before claim")
            resource = worktree_resource(worktree)
            held_by = claimed_worktree_owner(db, worktree)
            if held_by:
                raise ValueError(f"worktree is claimed by {held_by}")
            token = secrets.token_urlsafe(24)
            db.execute("INSERT INTO resources(resource,task_id) VALUES(?,?)", (resource, args.id))
            db.execute("UPDATE tasks SET owner=?,token=?,claimed_at=?,updated_at=? WHERE id=?",
                       (args.owner, token, now(), now(), args.id))
            result = public(read_task(db, args.id), include_token=True)
        elif args.command == "recover":
            row = read_task(db, args.id)
            if (row["owner"] is None or row["owner"] != args.expected_owner or
                    row["claimed_at"] != args.expected_claimed_at):
                raise ValueError("claim changed or is absent; reread status before recovery")
            db.execute("INSERT INTO recoveries VALUES(?,?,?,?,?)",
                       (args.id, row["owner"], row["claimed_at"], args.reason, now()))
            db.execute("DELETE FROM resources WHERE task_id=?", (args.id,))
            db.execute("UPDATE tasks SET owner=NULL,token=NULL,claimed_at=NULL,updated_at=? WHERE id=?",
                       (now(), args.id))
            result = public(read_task(db, args.id))
        else:
            row = read_task(db, args.id)
            authorize(row, args.owner, args.token)
            db.execute("DELETE FROM resources WHERE task_id=?", (args.id,))
            db.execute("UPDATE tasks SET owner=NULL,token=NULL,claimed_at=NULL,updated_at=? WHERE id=?",
                       (now(), args.id))
            result = public(read_task(db, args.id))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    finally:
        db.close()
    # A broken output stream cannot roll back a committed transaction. An explicit
    # recovery is available if the caller did not receive the claim token.
    emit(result)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error) as error:
        emit({"error": str(error)})
        sys.exit(1)
