- A GitHub external wait (checks, merge queue, Actions run) now needs a next
  step (#3247). `external_wait_cli register` without `--summary` used to return
  `ok` and a `wait_id`, and the wake then skipped the resume
  (`no_promise_recorded`), so the owner got `NOT continued — no next step was
  recorded` after an agent had promised to continue. An empty summary is now
  refused with exit 2 before any `gh` lookup; `--no-resume 1` registers a wait
  that only announces its result (`Registered without auto-continue`), is not
  listed under the SessionStart dropped promises once delivered, and shows
  `no-resume` in `/waits`. Registering an open wait again fills in a missing
  summary. The status line of a wait whose resume was skipped now says
  `→ reply to continue` instead of `→ continuing` / `→ investigating`. The
  `gh-ci-wait` skill says to write the approval the next step needs into the
  summary rather than leave it empty. Local-task and detached-job waits are
  unchanged.
