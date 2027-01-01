# Repeated failures: find, fix, check (#2907)

`scripts/ccc_failure_mine.py` finds failures that keep coming back in agent
sessions and shows whether an earlier fix held. It is read-only. It never writes
a skill: most repeated failures are fixed in something that already exists.

## Once a month

1. **Collect.** Read every node, then merge:

   ```bash
   cat > /tmp/mine.sh <<'EOF'
   python3 "$CCC_REPO/scripts/ccc_failure_mine.py" node --json --node "$NODE"
   EOF
   python3 scripts/ccc_fleet_run.py --timeout 110 --nodes a,b /tmp/mine.sh > /tmp/raw.txt
   python3 scripts/ccc_failure_mine.py fleet /tmp/raw.txt --expect a,b
   ```

   A candidate has at least 3 failures in at least 2 sessions. "what changed"
   lists what the next working call did differently — often the fix itself.
   The first rows, target `(owner message)`, are what the owner had to say again
   in the chat: "answer in Korean", "send it again". Read what came just before
   them on the node.
2. **Check earlier fixes first** (the second table).

   | State | Meaning | Do |
   |---|---|---|
   | `held` | no failure where at least 3 were to be expected | nothing |
   | `fewer` | at most half of what was to be expected | read the rest |
   | `came back` | the fix does not work | move it one place up in step 3, or revert it |
   | `too early` | fewer than 3 would be expected even without the fix | wait |

3. **Choose the place, strongest first:** the tool's own message, default or
   check → an existing skill → one line in the shared notes → a new skill.
   Take at most three per round.
4. **Test a text change** (skill or line) before the PR: no guidance, one line,
   and the full text on the same scenarios, plus a few cases that already
   worked. Ship the shortest text that passes. A tool message needs a unit test.
5. **Record it in the same PR**: one entry in `docs/failure-fixes.json`.

## docs/failure-fixes.json

| Key | Value |
|---|---|
| `id` | short name |
| `target` | the target column; `fnmatch` pattern, `*` for a failure no single command owns, or `(owner message)` |
| `error` | regular expression on the error column |
| `since` | first full day on which the nodes have the fix (KST) |
| `where` | what was changed |
| `ref` | PR |

## Limits

- Owner messages: short messages in the chat bridge that match a fixed list of
  kinds (`OWNER_KINDS`). Other corrections, longer ones and other channels are
  missed, so the count is a lower bound. Add a kind only after reading its
  matches on one node: "that is wrong" matched ordinary questions and was left out.
- "sessions that noted a correction" is a number only. Keywords could not sort
  those notes into kinds; read them on the node (`kind = 'correction'` in nunchi).
- Claude Code logs only. Danso and Codex sessions are not read.
- Two failures with the same masked text are one row, even when the causes differ.
- A line with several commands is filed under "(several commands)" unless the
  error names the program, and then has no "worked next".
- A node's report is cut to fit the 20,000 characters `ccc_fleet_run.py` keeps;
  the rarest rows go first and are counted.
- "set aside" counts failures nobody can prevent with a text: errors of one-off
  scripts, and looking for a file that is not there.
- A report has no command lines or conversation text, but it describes the
  fleet's weak spots. Do not paste one into a public repository.
