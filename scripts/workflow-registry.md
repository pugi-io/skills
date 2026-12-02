# Local task registry

`workflow-registry.py` uses Python 3's built-in SQLite driver and makes no network calls. Both Claude Code and Codex can invoke the same CLI. Store the DB in workspace-private state, outside product repositories; pass its path explicitly with `--db`.

```sh
registry=/absolute/workspace/.pugi-workflow/registry.sqlite3
python3 scripts/workflow-registry.py --db "$registry" --dry-run put PUG-123 --file /absolute/task.json
python3 scripts/workflow-registry.py --db "$registry" put PUG-123 --file /absolute/task.json
python3 scripts/workflow-registry.py --db "$registry" claim PUG-123 --owner worker-1
python3 scripts/workflow-registry.py --db "$registry" status
python3 scripts/workflow-registry.py --db "$registry" handoff PUG-123
python3 scripts/workflow-registry.py --db "$registry" release PUG-123 --owner worker-1 --token CLAIM_TOKEN
```

Create the Git worktree before claiming it. `claim` requires an existing accessible directory so the registry can compare filesystem identity, including case and Unicode aliases. If a previously claimed worktree disappears or becomes inaccessible, competing claims fail closed until its owner releases the claim or an operator verifies abandonment and recovers it.

A task JSON is an object. Supported fields are listed in `FIELDS` in the CLI. Example:

```json
{
  "jira_keys": ["PUG-123"],
  "task_group": "import",
  "priority": "High",
  "repository": "/absolute/workspace/pugi-console",
  "target_branch": "staging",
  "worktree": "/absolute/workspace/.worktrees/pug123",
  "owned_paths": ["packages/ui/src/import"],
  "dependencies": [],
  "phase": "discovery",
  "objective": "Fix the observed import behavior",
  "acceptance_criteria": ["Reported regression is covered locally"],
  "blockers": [],
  "next_action": "Read current Jira and PR evidence"
}
```

`put` replaces the task payload, so send a complete snapshot. While claimed, it requires `--owner` and `--token`; it cannot change the claimed worktree. Owner values must contain non-whitespace text. The claim token is returned only by `claim`, and is omitted from `status` and `handoff`. Keep it in the worker's private checkpoint. `handoff` emits the current task metadata and evidence as JSON, without credentials.

If a worker stops after the claim commits but before its token reaches the caller, first read `status PUG-123`. Confirm that the previous worker has stopped writing, then explicitly recover the abandoned claim using the exact owner and `claimed_at` value from that snapshot:

```sh
python3 scripts/workflow-registry.py --db "$registry" recover PUG-123 \
  --expected-owner worker-1 \
  --expected-claimed-at 'EXACT_CLAIMED_AT_FROM_STATUS' \
  --confirm-abandoned --reason 'Worker stopped after claim output was lost'
```

Recovery releases the claim; it does not transfer ownership. Claim again to obtain a fresh token. A mismatched owner/timestamp rejects recovery atomically, so a stale recovery request cannot clear a newer claim. Each recovery is recorded in the local `recoveries` table with the previous owner, claim timestamp, reason and recovery time. Legacy malformed claims with an empty owner can be repaired with `--expected-owner ''` after the same manual verification. Normal claim/update/release never accept an empty owner. Recovery does not prove that a worker is stopped: the operator must establish this before using the confirmation flag. No background or timeout-based recovery occurs.

Claims use SQLite transactions and reject another owner of the same task or physical worktree. Different worktrees can be claimed concurrently. Claimed tasks do not expire or get stolen automatically: after a crash, resume with the saved token or use the explicit recovery procedure after verifying the abandoned worker stopped. The registry coordinates cooperating agents; it does not lock Git or prevent direct filesystem writes. `owned_paths` are handoff metadata, not a cross-worktree file lock.

The CLI does not verify Jira, review, CI or deployment evidence and never changes those systems. The orchestrator must refresh and verify evidence before an external action. Historical Markdown checkpoints are inputs for reconciliation, not current facts.

`--dry-run` validates request shape and reports intent without opening or creating the DB. It therefore cannot confirm live ownership or resource availability. `status` and `handoff` open an existing DB read-only and do not create storage. A write can create the DB parent directory.

Offline tests:

```sh
python3 -m unittest discover -s scripts -p test_workflow_registry.py -v
```
