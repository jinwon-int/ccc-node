# Does this skill text work? (#2907)

`scripts/ccc_skill_eval.py` runs the same small task with different guidance and
counts how often it goes right. Use it before a PR that changes the text of a
skill, and keep the shortest text that passes.

```bash
python3 scripts/ccc_skill_eval.py check                      # the cases themselves, no model
python3 scripts/ccc_skill_eval.py run wiki-record-entry --arms none line skill --runs 5
python3 scripts/ccc_skill_eval.py run --arms skill old --old <commit> --runs 8
```

| Arm | The model gets |
|---|---|
| `none` | the task only |
| `line` | the task and one line (`line` in `case.json`) |
| `skill` | the skill in this checkout, chosen by the model as usual |
| `old` | the same skill at `--old <commit>` |

`claude plugin eval` runs and scores each arm, with its own home directory: no
personal instructions, hooks, memory or other skills. The model's only shell is
a fresh container without network, secrets or mounts. The files of the skill,
`references/` included, are copied into it at the path the model is told.

## Read the result

- **Passed** means every check passed. "failed checks" says which ones did not.
- `skill` has to beat `line`. If it does not, one line in the shared notes does the job.
- "better" needs 5 won and 0 lost, or 8 won and 1 lost. "not shown" is not
  "equal": with few runs a small difference stays hidden.
- All arms at 100% means the task is too easy to show anything. It does not mean
  the text is good.
- To shorten a skill, compare `skill` with `old`: every run of both has to pass,
  and the cost column shows what the shorter text saves. Include a case whose
  rule moved to a reference file; it fails when the pointer does not work.
- "broken" runs (error, rate limit) are not scored.

## Cases

A case is a directory in `tests/skill-evals/`:

| File | Content |
|---|---|
| `case.json` | `skill`, `prompt`, `line`; `state` (names `check.sh` may print); `never_output` and `never_command` (name → regular expression that must not match) |
| `setup.sh` | builds the work machine: repositories and stand-ins for `gh`, `wiki-agent`, … |
| `check.sh` | prints the name of each `state` check that holds now |
| `good.sh`, `bad.sh` | the right way, and the mistake the skill prevents; commands separated by a line `# ---` |

Write a case from a failure that really happened (`docs/failure-mine.md`). Check
the outcome, and check nothing the prompt did not ask for. Before you trust a
number, read the commands of a few failed runs (`--keep`): in the first draft of
these cases two checks failed runs that had done nothing wrong.

## Needs

- Docker, and a `claude` that has `plugin eval`. The image is built on first use.
- Runs use the account this machine is signed in to. At list price a run costs
  about 0.10–0.30 USD; `--max-cost` is a ceiling per arm.
- CI runs the unit tests only (`scripts/ccc_skill_eval_test.py`).
- The built-in shell sandbox of `plugin eval` is not used. It needs bubblewrap
  and, on Ubuntu 24.04, a change to the AppArmor settings of the host.
