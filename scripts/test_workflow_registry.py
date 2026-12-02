"""Offline contract tests for transactional claims and checkpoint handoffs."""
import concurrent.futures
import json
import importlib.util
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).with_name("workflow-registry.py")


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "state" / "registry.sqlite3"

    def run_cli(self, *args, dry=False):
        command = [sys.executable, str(CLI), "--db", str(self.db)]
        if dry:
            command.append("--dry-run")
        return subprocess.run(command + list(args), capture_output=True, text=True)

    def put(self, key, worktree="work", **extra):
        source = self.root / (key + ".json")
        source.write_text(json.dumps(dict(worktree=str(self.root / worktree), objective="local task", **extra)))
        result = self.run_cli("put", key, "--file", str(source))
        self.assertEqual(result.returncode, 0, result.stdout)
        return source

    def test_concurrent_claim_has_exactly_one_winner(self):
        self.put("PUG-1")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda n: self.run_cli("claim", "PUG-1", "--owner", str(n)), range(8)))
        self.assertEqual(sum(r.returncode == 0 for r in results), 1)
        winner = json.loads(next(r.stdout for r in results if r.returncode == 0))
        self.assertTrue(winner["claim_token"])
        status = json.loads(self.run_cli("status", "PUG-1").stdout)
        self.assertNotIn("claim_token", status)

    def test_worktree_exclusion_and_owner_release(self):
        self.put("PUG-1")
        self.put("PUG-2")
        claim = json.loads(self.run_cli("claim", "PUG-1", "--owner", "worker-a").stdout)
        self.assertEqual(self.run_cli("claim", "PUG-2", "--owner", "worker-b").returncode, 1)
        self.assertEqual(self.run_cli("release", "PUG-1", "--owner", "worker-b", "--token", claim["claim_token"]).returncode, 1)
        self.assertEqual(self.run_cli("release", "PUG-1", "--owner", "worker-a", "--token", claim["claim_token"]).returncode, 0)
        self.assertEqual(self.run_cli("claim", "PUG-2", "--owner", "worker-b").returncode, 0)

    def test_worktree_exclusion_uses_filesystem_identity_and_reads_legacy_rows(self):
        canonical = self.root / "work"
        alias = self.root / "WORK"
        canonical.mkdir()
        alias.mkdir(exist_ok=True)
        same_directory = canonical.samefile(alias)
        self.put("PUG-1", worktree="work")
        self.put("PUG-2", worktree="WORK")

        self.run_cli("claim", "PUG-1", "--owner", "worker-a")
        if same_directory:
            # Rows written by the previous registry version retain path-string keys.
            # Their task payload must still protect the physical directory.
            with sqlite3.connect(self.db) as db:
                db.execute("UPDATE resources SET resource=? WHERE task_id=?",
                           ("worktree:" + str(canonical.resolve()), "PUG-1"))
            self.assertEqual(self.run_cli("claim", "PUG-2", "--owner", "worker-b").returncode, 1)
        else:
            self.assertEqual(self.run_cli("claim", "PUG-2", "--owner", "worker-b").returncode, 0)

    def test_uncreated_worktree_aliases_are_excluded_on_case_insensitive_filesystems(self):
        root_alias = self.root.with_name(self.root.name.swapcase())
        case_insensitive = (root_alias != self.root and root_alias.exists() and
                            root_alias.samefile(self.root))
        self.put("PUG-1", worktree="not-created")
        self.put("PUG-2", worktree="NOT-CREATED")

        self.assertEqual(self.run_cli("claim", "PUG-1", "--owner", "worker-a").returncode, 0)
        result = self.run_cli("claim", "PUG-2", "--owner", "worker-b")
        self.assertEqual(result.returncode, 1 if case_insensitive else 0, result.stdout)

    def test_claimed_update_needs_token_and_preserves_worktree_lock(self):
        source = self.put("PUG-1", head_sha="abc", validation=[{"command": "offline", "result": "pass"}])
        claim = json.loads(self.run_cli("claim", "PUG-1", "--owner", "a").stdout)
        self.assertEqual(self.run_cli("put", "PUG-1", "--file", str(source)).returncode, 1)
        source.write_text(json.dumps({"worktree": str(self.root / "elsewhere")}))
        self.assertEqual(self.run_cli("put", "PUG-1", "--file", str(source), "--owner", "a", "--token", claim["claim_token"]).returncode, 1)
        handoff = json.loads(self.run_cli("handoff", "PUG-1").stdout)
        self.assertEqual(handoff["head_sha"], "abc")
        self.assertEqual(handoff["validation"][0]["result"], "pass")

    def test_dry_run_and_read_do_not_create_storage(self):
        source = self.root / "task.json"
        source.write_text('{"objective":"test"}')
        result = self.run_cli("put", "PUG-1", "--file", str(source), dry=True)
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.db.parent.exists())
        self.assertEqual(self.run_cli("status").returncode, 1)
        self.assertFalse(self.db.parent.exists())

    def test_invalid_inputs_do_not_create_storage(self):
        source = self.root / "task.json"
        source.write_text('{"unexpected":true}')
        self.assertEqual(self.run_cli("put", "PUG-1", "--file", str(source)).returncode, 1)
        self.assertFalse(self.db.exists())

    def test_empty_owner_is_rejected_before_mutation(self):
        self.put("PUG-1")
        for owner in ("", " ", "\t\n"):
            self.assertNotEqual(self.run_cli("claim", "PUG-1", "--owner", owner).returncode, 0)
        self.assertIsNone(json.loads(self.run_cli("status", "PUG-1").stdout)["owner"])
        self.assertEqual(self.run_cli("claim", "PUG-1", "--owner", "valid").returncode, 0)

    def test_explicit_recovery_is_compare_and_swap_and_audited(self):
        self.put("PUG-1")
        claim = json.loads(self.run_cli("claim", "PUG-1", "--owner", "a").stdout)
        recovery = ["recover", "PUG-1", "--expected-owner", "a",
                    "--expected-claimed-at", claim["claimed_at"],
                    "--reason", "Worker stopped; claim output was lost"]
        self.assertNotEqual(self.run_cli(*recovery).returncode, 0)
        self.assertEqual(self.run_cli(*recovery, "--confirm-abandoned").returncode, 0)
        new_claim = json.loads(self.run_cli("claim", "PUG-1", "--owner", "a").stdout)
        self.assertNotEqual(new_claim["claim_token"], claim["claim_token"])
        self.assertNotEqual(self.run_cli(*recovery, "--confirm-abandoned").returncode, 0)
        self.assertNotEqual(self.run_cli("release", "PUG-1", "--owner", "a", "--token", claim["claim_token"]).returncode, 0)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT reason FROM recoveries").fetchall(),
                             [("Worker stopped; claim output was lost",)])

    def test_lost_stdout_after_commit_can_be_recovered(self):
        self.put("PUG-1")
        spec = importlib.util.spec_from_file_location("registry", CLI)
        registry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(registry)
        def broken_output(_value):
            raise BrokenPipeError("caller disconnected")
        registry.emit = broken_output
        with self.assertRaises(BrokenPipeError):
            registry.main(["--db", str(self.db), "claim", "PUG-1", "--owner", "lost"])
        status = json.loads(self.run_cli("status", "PUG-1").stdout)
        self.assertEqual(status["owner"], "lost")
        self.assertEqual(self.run_cli("recover", "PUG-1", "--expected-owner", "lost",
                                     "--expected-claimed-at", status["claimed_at"],
                                     "--confirm-abandoned", "--reason", "Worker stopped after output loss").returncode, 0)
        self.assertEqual(self.run_cli("claim", "PUG-1", "--owner", "replacement").returncode, 0)

    def test_legacy_empty_owner_claim_can_be_explicitly_recovered(self):
        self.put("PUG-1")
        claim = json.loads(self.run_cli("claim", "PUG-1", "--owner", "a").stdout)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE tasks SET owner='' WHERE id='PUG-1'")
        replacement = self.root / "replacement.json"
        replacement.write_text(json.dumps({
            "worktree": str(self.root / "elsewhere"),
            "objective": "must not replace a legacy claim",
        }))
        self.assertEqual(self.run_cli("put", "PUG-1", "--file", str(replacement)).returncode, 1)
        status = json.loads(self.run_cli("status", "PUG-1").stdout)
        self.assertEqual(status["owner"], "")
        self.assertEqual(status["worktree"], str((self.root / "work").resolve()))
        self.assertEqual(self.run_cli("claim", "PUG-1", "--owner", "replacement").returncode, 1)
        self.assertEqual(self.run_cli("recover", "PUG-1", "--expected-owner", "",
                                     "--expected-claimed-at", claim["claimed_at"],
                                     "--confirm-abandoned", "--reason", "Repair malformed legacy claim").returncode, 0)
        self.assertEqual(self.run_cli("claim", "PUG-1", "--owner", "replacement").returncode, 0)


if __name__ == "__main__":
    unittest.main()
