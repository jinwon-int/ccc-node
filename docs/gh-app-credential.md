# Short-lived GitHub credential (#3070 P5)

Agent accounts use a long-lived GitHub login that reaches every repository of the
account. This gives one command a token for **one repository**, one fixed
permission set and at most one hour, minted by the relay node.

**State: code only, off.** Nothing uses it until the owner creates the GitHub App,
installs the relay half and switches it on. Existing helpers and logins are unchanged.

```bash
scripts/ccc-gh-app-run.py --repo jinwon-int/REPO --scope read --task issue-123 -- gh issue list -R jinwon-int/REPO
```

1. The node asks `ccc-relay-gate gh-app-mint REPO SCOPE TASK NODE` over ssh.
2. The relay signs a JWT with the App key and asks GitHub for an installation
   token. If GitHub answers with another repository, other permissions or a
   longer life, the token is revoked and withheld.
3. The command gets it as `GH_TOKEN`; git over HTTPS uses it for `github.com`, and
   `git@github.com:` addresses are rewritten to HTTPS. The node's own `gh` login and
   git credential helpers are hidden from the command, so a missing permission
   fails instead of using the long-lived login.
4. When the command ends or is stopped, the token is revoked.

| Scope | Write | Read |
|---|---|---|
| `read` | — | contents, issues, pull requests, checks, statuses, actions |
| `issue-comment` | issues | — |
| `pr-author` | contents, pull requests | checks, statuses, actions |

No scope has administration, secrets, environments, workflows or an organization
permission. A push that changes `.github/workflows/` is therefore refused by GitHub.

## Relay files (root-owned)

| File | Mode | Content |
|---|---|---|
| `/usr/local/libexec/ccc-relay/gh-app-mint.sh`, `gh_app_mint.py` | 0755 | from `scripts/relay/` |
| `/etc/ccc-node/gh-app.conf` | 0644 | below |
| the `key_file` it names | 0600 | the App's private key (PEM). Only here; never copy, print or commit it |
| `/var/lib/ccc-relay/gh-app.jsonl` | 0600 | one row before and one after each request: time, repository, scope, task, node (as claimed), ssh peer address, expiry, first 12 hex digits of the token's sha256. Never the token |

```
CCC_GH_APP=on
issuer=<App client id>
installation_id=<number>
key_file=/etc/ccc-node/gh-app.pem
repos=jinwon-int/one,jinwon-int/two
scopes=read,issue-comment
```

Turn it off by removing `CCC_GH_APP=on`; tokens already given end within the hour.
To cut access at once, suspend the App's installation in GitHub. Deleting the App
key only stops new tokens.

## Setup (each step is a separate owner approval)

1. Create a GitHub App in the organization with the permissions of the scopes that
   will be used, no webhook, and install it on selected repositories only.
2. Put its key and the config on the relay, install the two files and the current
   `ccc-relay-gate`.
3. Start with `read`, then `issue-comment`, on one repository and one node.

## Limits

- **Work appears as the App's bot account.** A pull request it opens is not by
  `jinon86` or `seoseo-ai`, so the relay review helpers refuse it and the
  external-author rule applies. Decide how such PRs are reviewed before using
  `pr-author` to open them.
- `contents: write` also covers merging into branches without protection, tags and
  releases. GitHub has no narrower permission for pushing.
- The command, and any process of the same account, can read the token while it runs.
- An account that can become root on the relay can use the App key itself.
- A command that runs longer than one hour loses access; start it again.
- The node name in the record is what the caller said. The peer address is what sshd saw.

Exit codes of the wrapper: the command's own · `64` usage · `69` relay half not
reachable or not installed · `75` no token, with a reason code (`off`,
`repo-not-allowed`, `scope-not-allowed`, `github-<status>`, …).
