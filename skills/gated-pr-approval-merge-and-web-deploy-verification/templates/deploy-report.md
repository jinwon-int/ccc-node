# Static file deploy report

| Field | Value |
|---|---|
| PR | #<PR> |
| Approved head SHA | <APPROVED_SHA> |
| Merged head SHA (`headRefOid`) | <SHA> (equals approved: yes/no) |
| Merge commit | <MERGE> on <BASE> (ancestor check: pass/fail) |
| Pre-PR base used | MERGE^1 / MERGE~<N> (rebase merge of N commits) |
| Repo path | <REPO_PATH> |
| Live path | <LIVE> |
| Live path check | regular file, 1 link / resolved from symlink (target confirmed by <who>) |
| Pre-swap live sha256 | <hash> (equals parent: yes/no) |
| Merged sha256 | <hash> |
| Post-swap live sha256 | <hash> (equals merged: yes/no) |
| Backup | <BACKUP_DIR>/<name>.<timestamp> (mode 600) |
| Syntax check | <command>: pass / fail / skipped (reason); for `.js`: node version, and whether this node accepts a valid module and rejects a broken one |
| Script exit code | <code>: <meaning> |
| Restart, reload, cache purge | none performed / approved by <who>, done at <time> |
| Client-side update | next load / hard refresh needed / cache TTL <n>s / CDN or service-worker update pending |

**Outcome:** deployed and verified / no-op (already deployed) / nothing to deploy / stopped: head mismatch / stopped: add or delete out of scope / stopped: symlink or hard link / stopped: drift / stopped: syntax check / rolled back / rollback not verified

**Notes:** <drift diff summary and suspected cause (for example an earlier queued PR not yet deployed), warnings such as an owner that could not be set, follow-ups>

Do not include tokens, credentials, or host or device identifiers beyond what the audience is authorized to see.
