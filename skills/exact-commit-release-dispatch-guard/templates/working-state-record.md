# Release dispatch record

- Workflow: <workflow-file>
- Dispatch ref: <branch or tag>
- Approved SHA: <full sha>
- Approval reference: <who, where, when>
- Inputs dispatched: <name=value, one per input, exactly as passed>
- Inputs observable on run: <yes via run-name or log / no, unverified>
- Dispatch time (UTC): <timestamp>
- Run ID: <id>
- Run URL: <url>
- Run head SHA: <full sha>
- Post-dispatch SHA check: <match / MISMATCH, run unapproved>
- Duplicate check result: <none found / existing run ID and status / owner confirmation reference for re-run>
- Environment: <name or none>
- Gate status: <not required / pending, reported to owner at timestamp / reviewed>
- Gate review submitted by: <owner via UI / operator via API under instruction reference / n/a>
- Credentials: <where they live and how handled; never the value>
