#!/usr/bin/env bash
# Hermetic ownership/provenance/read-before-write contract tests (#750).
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# #2283 (found running this suite on a danso node): the danso lane resolves its
# install root from CCC_DANSO_STATE_DIR / DANSO_SKILLS_DIR (#1659), which an
# operator shell exports, so a fixture without an explicit root installed into
# the node's live danso skills dir. Fixtures that need one set it per command.
unset CCC_DANSO_STATE_DIR DANSO_SKILLS_DIR
TOOL="$HERE/ownership.py"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
pass=0
fail=0

ok() {
  if eval "$2"; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL: $1"
  fi
}

STATE="$TMP/state"
SKILLS="$TMP/skills"
mkdir -m 700 "$STATE" "$SKILLS"

tool() {
  python3 "$TOOL" --provider claude --skills-dir "$SKILLS" --state-dir "$STATE" "$@"
}

make_skill() {
  local name="$1"
  mkdir -m 700 "$SKILLS/$name"
  printf -- '---\nname: %s\ndescription: A sufficiently detailed recurring workflow for ownership contract tests.\n---\n\n# %s\n\n## Steps\n1. Read.\n2. Verify.\n3. Record.\n' "$name" "$name" > "$SKILLS/$name/SKILL.md"
  chmod 600 "$SKILLS/$name/SKILL.md"
}

proposal_from_read() {
  local read_json="$1" output="$2"
  jq '{
    schema_version: 1,
    attempt_id: .receipt.attempt_id,
    receipt_id: .receipt.receipt_id,
    operation: .receipt.operation,
    provider: .receipt.provider,
    name: .receipt.name,
    target_id: .receipt.target_id,
    relative_target: .receipt.relative_target,
    expected_sha256: .receipt.expected_sha256,
    expected_provenance_revision: .receipt.expected_provenance_revision,
    expected_provenance_sha256: .receipt.expected_provenance_sha256
  }' <<<"$read_json" > "$output"
  chmod 600 "$output"
}

# User-owned is visible but autonomous read-only.
make_skill user-one
out="$(tool status user-one)"
ok "unmarked skill is user-owned" 'jq -e ".skills[0].classification == \"user-owned\" and (.skills[0].autonomous_write_allowed | not)" >/dev/null <<<"$out"'
out="$(tool list-unmanaged)"
ok "list-unmanaged includes protected user skill" 'jq -e ".skills | map(.name) | index(\"user-one\") != null" >/dev/null <<<"$out"'

# One skill-name rule (#3137): a name over 64 characters is neither listed nor
# adoptable, exactly as lookup, routing and retirement treat it.
long_name="$(printf 'a%.0s' {1..65})"
make_skill "$long_name"
out="$(tool list-unmanaged)"
ok "list-unmanaged skips a name over 64 characters" \
  'jq -e --arg n "$long_name" ".skills | map(.name) | index(\$n) == null" >/dev/null <<<"$out"'
out="$(tool adopt "$long_name" --dry-run)"; rc=$?
ok "adopt rejects a name over 64 characters" '[ "$rc" = 2 ] && jq -e ".code == \"invalid_skill_name\"" >/dev/null <<<"$out"'
rm -rf "${SKILLS:?}/$long_name"

# Dry-run performs all checks but writes no metadata or ledger.
before="$(find "$STATE" "$SKILLS/user-one" -printf '%P:%s:%T@\\n' | sort)"
out="$(tool adopt user-one --dry-run)"
after="$(find "$STATE" "$SKILLS/user-one" -printf '%P:%s:%T@\\n' | sort)"
ok "adopt dry-run reports transition" 'jq -e ".dry_run == true and .changed == false and .reason == \"would-adopt\"" >/dev/null <<<"$out"'
ok "adopt dry-run has no filesystem effect" '[ "$before" = "$after" ]'

# A pin/skill transition while adopt waits for the mutation lock is rejected
# instead of returning stale pre-lock transition metadata.
make_skill adopt-race
TOOL_PATH="$TOOL" SKILLS_PATH="$SKILLS" STATE_PATH="$STATE" python3 - <<'PY'
import importlib.util
import os
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location("ownership_adopt_race_test", os.environ["TOOL_PATH"])
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
real_classification = module._classification
classification_calls = 0


def raced_classification(context: object, name: str) -> dict[str, object]:
    global classification_calls
    record = dict(real_classification(context, name))
    classification_calls += 1
    if classification_calls == 2:
        record["pinned"] = True
        record["classification"] = "pinned"
        record["autonomous_write_allowed"] = False
    return record


module._classification = raced_classification
context = module.Context(
    provider="claude",
    skills_dir=Path(os.environ["SKILLS_PATH"]),
    state_dir=Path(os.environ["STATE_PATH"]),
    uid=os.geteuid(),
)
try:
    module._command_adopt(context, "adopt-race", False)
except module.ContractError as error:
    marker = Path(os.environ["SKILLS_PATH"]) / "adopt-race" / ".autosave-meta.json"
    raise SystemExit(
        0 if error.code == "adopt_state_changed" and not marker.exists() else 1
    )
raise SystemExit(1)
PY
rc=$?
ok "adopt rejects a locked-state pin race" '[ "$rc" = 0 ]'

# Explicit adopt produces owner-only v2 provenance and body-free ledger.
out="$(tool adopt user-one)"
ok "adopt makes skill autonomous-managed" 'jq -e ".skill.classification == \"autosave-managed\" and .skill.autonomous_write_allowed" >/dev/null <<<"$out"'
ok "adopt marker is v2 and non-rollbackable" 'jq -e ".schema_version == 2 and .created_by == \"operator-adopt\" and .rollback_eligible == false" "$SKILLS/user-one/.autosave-meta.json" >/dev/null'
ok "adopt marker is owner-only" '[ "$(stat -c %a "$SKILLS/user-one/.autosave-meta.json")" = 600 ]'
ok "ownership ledger is owner-only and body-free" '[ "$(stat -c %a "$STATE/skill-autosave-ownership.jsonl")" = 600 ] && jq -e "select(.event == \"adopt\") | has(\"content\") | not" "$STATE/skill-autosave-ownership.jsonl" >/dev/null'
ok "adopt audit has durable prepared and terminal phases" 'jq -s -e "[.[] | select(.event == \"adopt\" and .name == \"user-one\")] | group_by(.transaction_id) | any(map(.outcome) == [\"prepared\", \"changed\"])" "$STATE/skill-autosave-ownership.jsonl" >/dev/null'
tool rollback-check user-one >/dev/null 2>&1; rc=$?
ok "adopted user skill is never rollback eligible" '[ "$rc" != 0 ]'

# Piri provider shares the provenance contract with its own skills dir.
make_skill piri-owned-one
tool_piri() {
  python3 "$TOOL" --provider piri --skills-dir "$SKILLS" --state-dir "$STATE" "$@"
}
out="$(tool_piri mark-created piri-owned-one)"
ok "piri mark-created installs v2 provenance" 'jq -e ".ok == true and .changed == true" >/dev/null <<<"$out"'
ok "piri marker records the piri provider" 'jq -e ".provider == \"piri\" and .ownership == \"autosave-managed\"" "$SKILLS/piri-owned-one/.autosave-meta.json" >/dev/null'
out="$(tool_piri status piri-owned-one)"
ok "piri classification is autosave-managed" 'jq -e ".skills[0].classification == \"autosave-managed\"" >/dev/null <<<"$out"'
# #1656: the read-before-write contract accepts piri end to end — a piri
# receipt authorizes a piri guard-proposal — while unsupported providers stay
# rejected at the CLI boundary. danso joined the supported set in #1659, so the
# unsupported example below uses an authorless value.
read_json="$(tool_piri read-target piri-owned-one SKILL.md --attempt-id piri-review-1 --operation patch)"
ok "piri read-target returns a piri receipt" 'jq -e ".receipt.provider == \"piri\" and .receipt.consumed == false" >/dev/null <<<"$read_json"'
proposal_from_read "$read_json" "$TMP/piri-proposal.json"
out="$(tool_piri guard-proposal --proposal "$TMP/piri-proposal.json")"; rc=$?
ok "piri guard-proposal is authorized" '[ "$rc" = 0 ] && jq -e ".allowed == true and .code == \"authorized\"" >/dev/null <<<"$out"'
out="$(python3 "$TOOL" --provider gorani --skills-dir "$SKILLS" --state-dir "$STATE" status 2>&1)"; rc=$?
ok "unsupported provider is refused by the CLI" '[ "$rc" != 0 ]'
# #1659: danso joins the provider set — same provenance contract, env-based
# root resolution, fail-closed without the env contract.
make_skill danso-owned-one
out="$(DANSO_SKILLS_DIR="$SKILLS" python3 "$TOOL" --provider danso --state-dir "$STATE" mark-created danso-owned-one)"
ok "danso mark-created resolves DANSO_SKILLS_DIR" 'jq -e ".ok == true and .changed == true" >/dev/null <<<"$out"'
ok "danso marker records the danso provider" \
  'jq -e ".provider == \"danso\" and .ownership == \"autosave-managed\"" "$SKILLS/danso-owned-one/.autosave-meta.json" >/dev/null'
env -u DANSO_SKILLS_DIR -u CCC_DANSO_STATE_DIR python3 "$TOOL" --provider danso --state-dir "$STATE" status danso-owned-one >/dev/null 2>&1; rc=$?
ok "danso without env contract fails closed (provider_root_unresolved)" '[ "$rc" != 0 ]'
out="$(env -u DANSO_SKILLS_DIR -u CCC_DANSO_STATE_DIR python3 "$TOOL" --provider danso --state-dir "$STATE" status danso-owned-one 2>&1)"
ok "danso unresolved-root code is provider_root_unresolved" \
  'jq -e ".code == \"provider_root_unresolved\"" >/dev/null <<<"$out"'
read_json="$(DANSO_SKILLS_DIR="$SKILLS" python3 "$TOOL" --provider danso --state-dir "$STATE" read-target danso-owned-one SKILL.md --attempt-id danso-review-1 --operation patch)"
ok "danso read-target returns a danso receipt" 'jq -e ".receipt.provider == \"danso\"" >/dev/null <<<"$read_json"'
proposal_from_read "$read_json" "$TMP/danso-proposal.json"
out="$(DANSO_SKILLS_DIR="$SKILLS" python3 "$TOOL" --provider danso --state-dir "$STATE" guard-proposal --proposal "$TMP/danso-proposal.json")"; rc=$?
ok "danso guard-proposal is authorized" '[ "$rc" = 0 ] && jq -e ".allowed == true and .code == \"authorized\"" >/dev/null <<<"$out"'

# V2 ccc-node rollback validation and archive rename share one ownership lock.
make_skill rollback-one
tool mark-created rollback-one >/dev/null
out="$(tool rollback-archive rollback-one)"
# shellcheck disable=SC2034  # archive_path is read via eval inside ok()
archive_path="$(jq -r '.archive_path' <<<"$out")"
ok "rollback archive moves only eligible v2 install" '[ ! -e "$SKILLS/rollback-one" ] && [ -f "$archive_path/SKILL.md" ] && jq -e ".changed == true and .durable == true" >/dev/null <<<"$out"'
ok "rollback archive has prepared and terminal audit phases" 'jq -s -e "[.[] | select(.event == \"rollback\" and .name == \"rollback-one\")] | group_by(.transaction_id) | any(map(.outcome) == [\"prepared\", \"archived\"])" "$STATE/skill-autosave-ownership.jsonl" >/dev/null'

# Pin is an overlay: it blocks autonomous mutation without erasing ownership.
# shellcheck disable=SC2034  # before is read via eval inside ok()
before="$(find "$STATE" -printf '%P:%s:%T@\\n' | sort)"
out="$(tool pin user-one --dry-run)"
# shellcheck disable=SC2034  # after is read via eval inside ok()
after="$(find "$STATE" -printf '%P:%s:%T@\\n' | sort)"
ok "pin dry-run writes nothing" '[ "$before" = "$after" ] && jq -e ".reason == \"would-pin\"" >/dev/null <<<"$out"'
out="$(tool pin user-one)"
ok "pin preserves autosave base and denies autonomous write" 'jq -e ".skill.classification == \"pinned\" and .skill.base_classification == \"autosave-managed\" and (.skill.autonomous_write_allowed | not)" >/dev/null <<<"$out"'
ok "pin control metadata is owner-only" '[ "$(stat -c %a "$STATE/skill-autosave-control.json")" = 600 ]'
out="$(tool unpin user-one)"
ok "unpin restores original ownership" 'jq -e ".skill.classification == \"autosave-managed\" and .skill.autonomous_write_allowed" >/dev/null <<<"$out"'

# Exact-read receipt authorizes one exact proposal, once.
read_json="$(tool read-target user-one SKILL.md --attempt-id review-1 --operation patch)"
ok "read-target returns content and bounded receipt" 'jq -e ".content_encoding == \"utf-8\" and (.content | contains(\"# user-one\")) and .receipt.consumed == false" >/dev/null <<<"$read_json"'
proposal_from_read "$read_json" "$TMP/proposal.json"
out="$(tool guard-proposal --proposal "$TMP/proposal.json")"; rc=$?
ok "exact same-attempt proposal is authorized" '[ "$rc" = 0 ] && jq -e ".allowed == true and .code == \"authorized\"" >/dev/null <<<"$out"'
out="$(tool guard-proposal --proposal "$TMP/proposal.json")"; rc=$?
ok "receipt is single-use" '[ "$rc" != 0 ] && jq -e ".code == \"receipt_consumed\"" >/dev/null <<<"$out"'

# Drift after the exact read consumes and rejects the stale proposal.
read_json="$(tool read-target user-one SKILL.md --attempt-id review-2 --operation edit)"
proposal_from_read "$read_json" "$TMP/drift-proposal.json"
printf '\n# changed after read\n' >> "$SKILLS/user-one/SKILL.md"
out="$(tool guard-proposal --proposal "$TMP/drift-proposal.json")"; rc=$?
ok "content or identity drift is rejected" '[ "$rc" = 3 ] && jq -e ".allowed == false and .code == \"target_drift\"" >/dev/null <<<"$out"'

# Re-adopted fixture for cross-attempt / operation mismatch checks.
make_skill user-two
tool adopt user-two >/dev/null
read_json="$(tool read-target user-two SKILL.md --attempt-id review-3 --operation write_file)"
proposal_from_read "$read_json" "$TMP/mismatch-proposal.json"
jq '.attempt_id = "another-attempt"' "$TMP/mismatch-proposal.json" > "$TMP/mismatch-proposal.tmp"
mv "$TMP/mismatch-proposal.tmp" "$TMP/mismatch-proposal.json"
chmod 600 "$TMP/mismatch-proposal.json"
out="$(tool guard-proposal --proposal "$TMP/mismatch-proposal.json")"; rc=$?
ok "cross-attempt receipt replay is rejected" '[ "$rc" = 3 ] && jq -e ".code == \"proposal_receipt_mismatch\"" >/dev/null <<<"$out"'

# Pinning after an exact read invalidates the pending autonomous proposal.
read_json="$(tool read-target user-two SKILL.md --attempt-id review-pin --operation patch)"
proposal_from_read "$read_json" "$TMP/pinned-proposal.json"
tool pin user-two >/dev/null
out="$(tool guard-proposal --proposal "$TMP/pinned-proposal.json")"; rc=$?
ok "pin blocks a previously read autonomous proposal" '[ "$rc" = 3 ] && jq -e ".code == \"autonomous_write_denied_pinned\"" >/dev/null <<<"$out"'
tool unpin user-two >/dev/null

# Malformed structured values fail with stable contract codes before set
# membership or receipt lookup; a receipt is also bound to its provider context.
read_json="$(tool read-target user-two SKILL.md --attempt-id review-bad-op --operation patch)"
proposal_from_read "$read_json" "$TMP/bad-op-proposal.json"
jq '.operation = []' "$TMP/bad-op-proposal.json" > "$TMP/bad-op-proposal.tmp"
mv "$TMP/bad-op-proposal.tmp" "$TMP/bad-op-proposal.json"
chmod 600 "$TMP/bad-op-proposal.json"
out="$(tool guard-proposal --proposal "$TMP/bad-op-proposal.json")"; rc=$?
ok "array operation is a stable contract rejection" '[ "$rc" = 2 ] && jq -e ".code == \"proposal_fields_invalid\"" >/dev/null <<<"$out"'

read_json="$(tool read-target user-two SKILL.md --attempt-id review-bool-proposal --operation patch)"
proposal_from_read "$read_json" "$TMP/bool-proposal.json"
jq '.schema_version = true' "$TMP/bool-proposal.json" > "$TMP/bool-proposal.tmp"
mv "$TMP/bool-proposal.tmp" "$TMP/bool-proposal.json"
chmod 600 "$TMP/bool-proposal.json"
out="$(tool guard-proposal --proposal "$TMP/bool-proposal.json")"; rc=$?
ok "boolean proposal schema is rejected" '[ "$rc" = 2 ] && jq -e ".code == \"proposal_schema_invalid\"" >/dev/null <<<"$out"'

read_json="$(tool read-target user-two SKILL.md --attempt-id review-bad-provider --operation patch)"
proposal_from_read "$read_json" "$TMP/bad-provider-proposal.json"
jq '.provider = {}' "$TMP/bad-provider-proposal.json" > "$TMP/bad-provider-proposal.tmp"
mv "$TMP/bad-provider-proposal.tmp" "$TMP/bad-provider-proposal.json"
chmod 600 "$TMP/bad-provider-proposal.json"
out="$(tool guard-proposal --proposal "$TMP/bad-provider-proposal.json")"; rc=$?
ok "object provider is a stable contract rejection" '[ "$rc" = 2 ] && jq -e ".code == \"proposal_fields_invalid\"" >/dev/null <<<"$out"'

read_json="$(tool read-target user-two SKILL.md --attempt-id review-provider-context --operation patch)"
proposal_from_read "$read_json" "$TMP/provider-context-proposal.json"
out="$(python3 "$TOOL" --provider codex --skills-dir "$SKILLS" --state-dir "$STATE" guard-proposal --proposal "$TMP/provider-context-proposal.json")"; rc=$?
ok "receipt is bound directly to provider context" '[ "$rc" = 2 ] && jq -e ".code == \"receipt_context_mismatch\"" >/dev/null <<<"$out"'

read_json="$(tool read-target user-two SKILL.md --attempt-id review-missing-nullable --operation patch)"
proposal_from_read "$read_json" "$TMP/missing-nullable-proposal.json"
receipt_id="$(jq -r '.receipt.receipt_id' <<<"$read_json")"
receipt_path="$STATE/skill-autosave-read-receipts/$receipt_id.json"
jq 'del(.expected_provenance_sha256)' "$receipt_path" > "$TMP/missing-nullable-receipt"
mv "$TMP/missing-nullable-receipt" "$receipt_path"
chmod 600 "$receipt_path"
out="$(tool guard-proposal --proposal "$TMP/missing-nullable-proposal.json")"; rc=$?
ok "missing nullable receipt key is denied without KeyError" '[ "$rc" = 3 ] && jq -e ".code == \"receipt_invalid\"" >/dev/null <<<"$out"'
ok "malformed receipt denial is single-use" 'jq -e ".consumed == true and .outcome == \"denied\"" "$receipt_path" >/dev/null'

read_json="$(tool read-target user-two SKILL.md --attempt-id review-bool-schema --operation patch)"
proposal_from_read "$read_json" "$TMP/bool-schema-proposal.json"
receipt_id="$(jq -r '.receipt.receipt_id' <<<"$read_json")"
receipt_path="$STATE/skill-autosave-read-receipts/$receipt_id.json"
jq '.schema_version = true' "$receipt_path" > "$TMP/bool-schema-receipt"
mv "$TMP/bool-schema-receipt" "$receipt_path"
chmod 600 "$receipt_path"
out="$(tool guard-proposal --proposal "$TMP/bool-schema-proposal.json")"; rc=$?
ok "boolean receipt schema is a stable rejection" '[ "$rc" = 2 ] && jq -e ".code == \"receipt_invalid\"" >/dev/null <<<"$out"'

# Deterministically simulate a ctime-only change between the two target fstats.
TOOL_PATH="$TOOL" SKILLS_PATH="$SKILLS" STATE_PATH="$STATE" python3 - <<'PY'
import importlib.util
import os
from pathlib import Path
import stat
import sys

spec = importlib.util.spec_from_file_location("ownership_ctime_test", os.environ["TOOL_PATH"])
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
real_fstat = module.os.fstat
regular_calls = 0


class StatProxy:
    def __init__(self, original: os.stat_result, ctime_ns: int):
        self._original = original
        self.st_ctime_ns = ctime_ns

    def __getattr__(self, name: str) -> object:
        return getattr(self._original, name)


def drifted_fstat(descriptor: int) -> os.stat_result | StatProxy:
    global regular_calls
    result = real_fstat(descriptor)
    if stat.S_ISREG(result.st_mode):
        regular_calls += 1
        if regular_calls == 2:
            return StatProxy(result, result.st_ctime_ns + 1)
    return result


module.os.fstat = drifted_fstat
context = module.Context(
    provider="claude",
    skills_dir=Path(os.environ["SKILLS_PATH"]),
    state_dir=Path(os.environ["STATE_PATH"]),
    uid=os.geteuid(),
)
try:
    module._read_target(context, "user-two", "SKILL.md")
except module.ContractError as error:
    raise SystemExit(0 if error.code == "target_changed_during_read" else 1)
raise SystemExit(1)
PY
rc=$?
ok "ctime-only target drift is rejected" '[ "$rc" = 0 ]'

# Simulate SKILL.md changing after the first snapshot but before the
# classification decision is returned.
TOOL_PATH="$TOOL" SKILLS_PATH="$SKILLS" STATE_PATH="$STATE" python3 - <<'PY'
import dataclasses
import importlib.util
import os
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location("ownership_classification_test", os.environ["TOOL_PATH"])
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
real_read_target = module._read_target
read_calls = 0


def drifted_read(context: object, name: str, relative: str) -> object:
    global read_calls
    snapshot = real_read_target(context, name, relative)
    if relative == "SKILL.md":
        read_calls += 1
        if read_calls == 2:
            return dataclasses.replace(snapshot, ctime_ns=snapshot.ctime_ns + 1)
    return snapshot


module._read_target = drifted_read
context = module.Context(
    provider="claude",
    skills_dir=Path(os.environ["SKILLS_PATH"]),
    state_dir=Path(os.environ["STATE_PATH"]),
    uid=os.geteuid(),
)
record = module._classification(context, "user-two")
raise SystemExit(
    0
    if record["classification"] == "unknown/unreadable"
    and record["reason"] == "skill_changed_during_classification"
    else 1
)
PY
rc=$?
ok "classification rejects post-snapshot skill drift" '[ "$rc" = 0 ]'

# Simulate the marker changing from integer v2 to float v2 between its normal
# and exact-mode reads.
TOOL_PATH="$TOOL" SKILLS_PATH="$SKILLS" STATE_PATH="$STATE" python3 - <<'PY'
import hashlib
import importlib.util
import os
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location("ownership_schema_race_test", os.environ["TOOL_PATH"])
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
real_safe_json = module._safe_json_file
marker_reads = 0


def changed_schema(path: Path, **kwargs: object) -> dict[str, object]:
    global marker_reads
    value = real_safe_json(path, **kwargs)
    if path.name == ".autosave-meta.json":
        marker_reads += 1
        if marker_reads == 2:
            value = dict(value)
            value["schema_version"] = 2.0
    return value


module._safe_json_file = changed_schema
skills = Path(os.environ["SKILLS_PATH"])
context = module.Context(
    provider="claude",
    skills_dir=skills,
    state_dir=Path(os.environ["STATE_PATH"]),
    uid=os.geteuid(),
)
skill_sha = hashlib.sha256((skills / "user-two" / "SKILL.md").read_bytes()).hexdigest()
try:
    module._validate_autosave_marker(
        context,
        "user-two",
        skills / "user-two" / ".autosave-meta.json",
        skill_sha,
    )
except module.ContractError as error:
    raise SystemExit(0 if error.code == "autosave_metadata_invalid" else 1)
raise SystemExit(1)
PY
rc=$?
ok "v2 schema type is rechecked on the exact marker read" '[ "$rc" = 0 ]'

# Managed provenance wins over autosave and stays self-update-only.
make_skill bundled-one
sha="$(sha256sum "$SKILLS/bundled-one/SKILL.md" | awk '{print $1}')"
jq -nc --arg sha "$sha" '{
  schema_version: 1,
  manager: "ccc-node",
  name: "bundled-one",
  source: "codex/skills/bundled-one",
  source_hash: $sha,
  files: {"SKILL.md": $sha}
}' > "$SKILLS/bundled-one/.ccc-node-managed.json"
chmod 600 "$SKILLS/bundled-one/.ccc-node-managed.json"
out="$(tool status bundled-one)"
ok "managed skill is autonomous read-only" 'jq -e ".skills[0].classification == \"managed/bundled\" and (.skills[0].autonomous_write_allowed | not)" >/dev/null <<<"$out"'
out="$(tool adopt bundled-one)"; rc=$?
ok "managed skill cannot be adopted" '[ "$rc" != 0 ] && jq -e ".code | startswith(\"adopt_denied_managed\")" >/dev/null <<<"$out"'
cp "$SKILLS/user-two/.autosave-meta.json" "$SKILLS/bundled-one/.autosave-meta.json"
chmod 600 "$SKILLS/bundled-one/.autosave-meta.json"
out="$(tool status bundled-one)"
ok "managed marker keeps precedence during dual-marker conflict" 'jq -e ".skills[0].base_classification == \"managed/bundled\" and .skills[0].reason == \"managed-marker-conflicts-with-autosave\"" >/dev/null <<<"$out"'
sed 's/"schema_version":1/"schema_version":1.0/' \
  "$SKILLS/bundled-one/.ccc-node-managed.json" > "$TMP/managed-float"
mv "$TMP/managed-float" "$SKILLS/bundled-one/.ccc-node-managed.json"
chmod 600 "$SKILLS/bundled-one/.ccc-node-managed.json"
out="$(tool status bundled-one)"
ok "float managed schema fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

# Missing marker is user-owned; corrupt/mismatched metadata is unknown fail-closed.
make_skill corrupt-one
printf '{not-json\n' > "$SKILLS/corrupt-one/.autosave-meta.json"
chmod 600 "$SKILLS/corrupt-one/.autosave-meta.json"
out="$(tool status corrupt-one)"
ok "corrupt autosave provenance is unknown" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

make_skill legacy-one
legacy_sha="$(sha256sum "$SKILLS/legacy-one/SKILL.md" | awk '{print $1}')"
jq -nc --arg path "$SKILLS/legacy-one/SKILL.md" --arg sha "$legacy_sha" '{
  event: "install", installed_by: "autosave", name: "legacy-one",
  path: $path, sha256: $sha
}' > "$SKILLS/legacy-one/.autosave-meta.json"
chmod 644 "$SKILLS/legacy-one/.autosave-meta.json"
out="$(tool status legacy-one)"
ok "matching legacy marker migrates read-only in memory" 'jq -e ".skills[0].classification == \"autosave-managed\" and .skills[0].provenance_revision == 0" >/dev/null <<<"$out"'
out="$(tool rollback-check legacy-one)"; rc=$?
ok "legacy marker is never destructive-rollback eligible" '[ "$rc" != 0 ] && jq -e ".code == \"rollback_denied_unknown_marker_schema\"" >/dev/null <<<"$out"'
printf '\n# manual drift\n' >> "$SKILLS/legacy-one/SKILL.md"
out="$(tool status legacy-one)"
ok "legacy SHA mismatch fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

# Unknown schemas, bool revisions, and loose v2 permissions never downgrade to
# the legacy contract or acquire autonomous authority.
make_skill future-one
future_sha="$(sha256sum "$SKILLS/future-one/SKILL.md" | awk '{print $1}')"
jq -nc --arg path "$SKILLS/future-one/SKILL.md" --arg sha "$future_sha" '{
  schema_version: 3, installed_by: "autosave", name: "future-one",
  path: $path, sha256: $sha
}' > "$SKILLS/future-one/.autosave-meta.json"
chmod 600 "$SKILLS/future-one/.autosave-meta.json"
out="$(tool status future-one)"
ok "unknown autosave schema cannot downgrade to legacy" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

make_skill float-version
tool adopt float-version >/dev/null
sed 's/"schema_version":2/"schema_version":2.0/' \
  "$SKILLS/float-version/.autosave-meta.json" > "$TMP/float-marker"
mv "$TMP/float-marker" "$SKILLS/float-version/.autosave-meta.json"
chmod 600 "$SKILLS/float-version/.autosave-meta.json"
out="$(tool status float-version)"
ok "numeric float v2 schema fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

make_skill string-version
tool adopt string-version >/dev/null
sed 's/"schema_version":2/"schema_version":"2"/' \
  "$SKILLS/string-version/.autosave-meta.json" > "$TMP/string-marker"
mv "$TMP/string-marker" "$SKILLS/string-version/.autosave-meta.json"
chmod 600 "$SKILLS/string-version/.autosave-meta.json"
out="$(tool status string-version)"
ok "string v2 schema fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

make_skill bool-revision
tool adopt bool-revision >/dev/null
jq '.provenance_revision = true' "$SKILLS/bool-revision/.autosave-meta.json" > "$TMP/bool-marker"
mv "$TMP/bool-marker" "$SKILLS/bool-revision/.autosave-meta.json"
chmod 600 "$SKILLS/bool-revision/.autosave-meta.json"
out="$(tool status bool-revision)"
ok "boolean provenance revision fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

make_skill loose-v2
tool adopt loose-v2 >/dev/null
chmod 644 "$SKILLS/loose-v2/.autosave-meta.json"
out="$(tool status loose-v2)"
ok "v2 provenance must remain owner-only" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

# External/repo and unsafe path forms never become autonomous.
make_skill repo-one
mkdir "$SKILLS/repo-one/.git"
out="$(tool status repo-one)"
ok "repo marker classifies external installation" 'jq -e ".skills[0].classification == \"external/repo-installed\"" >/dev/null <<<"$out"'

make_skill symlink-target
ln -s "$SKILLS/symlink-target" "$SKILLS/symlink-leaf"
out="$(tool status symlink-leaf)"
ok "symlink skill is external and read-only" 'jq -e ".skills[0].classification == \"external/repo-installed\" and (.skills[0].autonomous_write_allowed | not)" >/dev/null <<<"$out"'

make_skill hardlink-one
ln "$SKILLS/hardlink-one/SKILL.md" "$TMP/hardlink-copy"
out="$(tool read-target hardlink-one SKILL.md --attempt-id review-hard --operation patch)"; rc=$?
ok "hardlinked target is refused" '[ "$rc" != 0 ] && jq -e ".code == \"read_denied_unknown\"" >/dev/null <<<"$out"'

out="$(tool read-target user-two ../SKILL.md --attempt-id review-path --operation patch)"; rc=$?
ok "path traversal is refused" '[ "$rc" != 0 ] && jq -e ".code == \"target_outside_skill\"" >/dev/null <<<"$out"'
out="$(tool read-target user-two /etc/passwd --attempt-id review-path2 --operation patch)"; rc=$?
ok "absolute external target is refused" '[ "$rc" != 0 ] && jq -e ".code == \"target_outside_skill\"" >/dev/null <<<"$out"'

ln -s /etc/passwd "$SKILLS/user-two/external-note"
out="$(tool read-target user-two external-note --attempt-id review-path3 --operation patch)"; rc=$?
ok "symlinked support target is refused" '[ "$rc" != 0 ] && jq -e ".code == \"unsafe_target_path\"" >/dev/null <<<"$out"'

ln -s "$SKILLS" "$TMP/skills-link"
out="$(python3 "$TOOL" --provider claude --skills-dir "$TMP/skills-link" --state-dir "$STATE" status user-two)"
ok "symlinked provider root fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\" and .skills[0].reason == \"symlink_component\"" >/dev/null <<<"$out"'

BAD_STATE="$TMP/bad-state"
mkdir -m 700 "$BAD_STATE"
printf '{broken\n' > "$BAD_STATE/skill-autosave-control.json"
chmod 600 "$BAD_STATE/skill-autosave-control.json"
out="$(python3 "$TOOL" --provider claude --skills-dir "$SKILLS" --state-dir "$BAD_STATE" status user-two)"
ok "corrupt pin provenance fails all autonomous writes closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\" and (.skills[0].autonomous_write_allowed | not)" >/dev/null <<<"$out"'

BOOL_STATE="$TMP/bool-state"
mkdir -m 700 "$BOOL_STATE"
jq -nc '{schema_version:true, revision:0, records:{}}' > "$BOOL_STATE/skill-autosave-control.json"
chmod 600 "$BOOL_STATE/skill-autosave-control.json"
out="$(python3 "$TOOL" --provider claude --skills-dir "$SKILLS" --state-dir "$BOOL_STATE" status user-two)"
ok "boolean control schema fails all autonomous writes closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\" and (.skills[0].autonomous_write_allowed | not)" >/dev/null <<<"$out"'

# --- #1481 torn ledger tail: tolerate+report, mid-file garbage fails closed,
# --- next append repairs. Every row is newline-terminated, so bytes after the
# --- last "\n" can only be a crash-mid-append fragment.
TORN_STATE="$TMP/torn-state"
TORN_SKILLS="$TMP/torn-skills"
mkdir -m 700 "$TORN_STATE" "$TORN_SKILLS"
tool_torn() {
  python3 "$TOOL" --provider claude --skills-dir "$TORN_SKILLS" --state-dir "$TORN_STATE" "$@"
}
TORN_LEDGER="$TORN_STATE/skill-autosave-ownership.jsonl"
mkdir -m 700 "$TORN_SKILLS/torn-one" "$TORN_SKILLS/torn-two"
for n in torn-one torn-two; do
  printf -- '---\nname: %s\ndescription: A sufficiently detailed recurring workflow for ownership contract tests.\n---\n\n# %s\n\n## Steps\n1. Read.\n2. Verify.\n3. Record.\n' "$n" "$n" > "$TORN_SKILLS/$n/SKILL.md"
  chmod 600 "$TORN_SKILLS/$n/SKILL.md"
done
tool_torn adopt torn-one >/dev/null
# shellcheck disable=SC2034  # rows_before is read via eval inside ok()
rows_before="$(wc -l < "$TORN_LEDGER")"
printf '{"event":"adopt","name":"torn-cra' >> "$TORN_LEDGER"
out="$(tool_torn automatic-usage 2>"$TMP/torn-stderr")"; rc=$?
ok "torn ledger tail is tolerated by a read-only command" '[ "$rc" = 0 ] && jq -e ".ok == true and .used == 0" >/dev/null <<<"$out"'
ok "torn ledger tail is reported in the command report" 'jq -e ".ownership_ledger_torn_tail == 1" >/dev/null <<<"$out"'
ok "torn ledger tail is reported on stderr" 'grep -qx "ownership_ledger_torn_tail=1" "$TMP/torn-stderr"'
out="$(tool_torn status torn-one 2>/dev/null)"
ok "torn tail does not fail status closed" 'jq -e ".skills[0].classification == \"autosave-managed\"" >/dev/null <<<"$out"'

# Next append truncates the fragment (it never counted as a row) and reports it;
# reads afterwards are clean and the ledger stays wholly valid JSONL.
out="$(tool_torn adopt torn-two 2>"$TMP/torn-stderr")"; rc=$?
ok "append after torn tail succeeds and reports the repair" '[ "$rc" = 0 ] && jq -e ".skill.classification == \"autosave-managed\" and .ownership_ledger_torn_tail_repaired == 1" >/dev/null <<<"$out" && grep -qx "ownership_ledger_torn_tail_repaired=1" "$TMP/torn-stderr"'
ok "repaired ledger has no fragment and every line is a JSON object" '! grep -q "torn-cra" "$TORN_LEDGER" && [ "$(tail -c1 "$TORN_LEDGER" | od -An -c | tr -d " ")" = "\\n" ] && jq -e "type == \"object\"" "$TORN_LEDGER" >/dev/null && [ "$(jq -c "select(.name == \"torn-two\") | .outcome" "$TORN_LEDGER" | tr "\n" " ")" = "\"prepared\" \"changed\" " ]'
ok "repair kept every row that preceded the fragment" '[ "$(head -n "$rows_before" "$TORN_LEDGER" | jq -r "select(.name == \"torn-one\") | .outcome" | tr "\n" " ")" = "prepared changed " ]'
out="$(tool_torn automatic-usage 2>"$TMP/torn-stderr")"; rc=$?
ok "read after repair reports no torn tail" '[ "$rc" = 0 ] && jq -e "has(\"ownership_ledger_torn_tail\") | not" >/dev/null <<<"$out" && [ ! -s "$TMP/torn-stderr" ]'

# Newline-terminated garbage (mid-file or last) is corruption, not a torn
# write: still fails closed with ownership_ledger_invalid.
cp "$TORN_LEDGER" "$TMP/torn-ledger.bak"
printf 'not json\n' >> "$TORN_LEDGER"
out="$(tool_torn automatic-usage 2>/dev/null)"; rc=$?
ok "newline-terminated garbage line still fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"ownership_ledger_invalid\"" >/dev/null <<<"$out"'
{ head -n 1 "$TMP/torn-ledger.bak"; printf '{"event":"adopt","name":"mid-cra\n'; tail -n +2 "$TMP/torn-ledger.bak"; } > "$TORN_LEDGER"
out="$(tool_torn automatic-usage 2>/dev/null)"; rc=$?
ok "mid-file fragment still fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"ownership_ledger_invalid\"" >/dev/null <<<"$out"'
{ head -n 1 "$TMP/torn-ledger.bak"; printf '[]\n'; tail -n +2 "$TMP/torn-ledger.bak"; } > "$TORN_LEDGER"
out="$(tool_torn automatic-usage 2>/dev/null)"; rc=$?
ok "non-object JSON row still fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"ownership_ledger_invalid\"" >/dev/null <<<"$out"'

# A torn tail that cuts a multi-byte UTF-8 sequence is still just a torn tail.
cp "$TMP/torn-ledger.bak" "$TORN_LEDGER"
printf '{"name":"\xed\x95' >> "$TORN_LEDGER"
out="$(tool_torn automatic-usage 2>/dev/null)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "torn tail inside a multi-byte character is tolerated" '[ "$rc" = 0 ] && jq -e ".ownership_ledger_torn_tail == 1" >/dev/null <<<"$out"'

# --- fleet-skills sync marker (#2239) -----------------------------------------
# A .ccc-fleet-skill.json install is its own class: reported, never
# autonomous-writable, never adoptable into the autosave lifecycle.
fleet_marker() { # <name> [manager] [provider] — the sync's marker() shape
  jq -nc --arg n "$1" --arg m "${2:-ccc-node-fleet-skills}" --arg p "${3:-claude}" '{
    schema_version: 1, manager: $m, repo: "jinwon-int/fleet-skills",
    commit: "0123456789abcdef0123456789abcdef01234567", provider: $p,
    audience: "all", name: $n, tree_sha256: "00", source_candidate_id: null,
    source_tree_sha256: "00", reviewed_by: null
  }' > "$SKILLS/$1/.ccc-fleet-skill.json"
  chmod 600 "$SKILLS/$1/.ccc-fleet-skill.json"
}
make_skill fleet-one
fleet_marker fleet-one
out="$(tool status fleet-one)"
ok "fleet marker classifies fleet-managed" 'jq -e ".skills[0].classification == \"fleet-managed\" and .skills[0].base_classification == \"fleet-managed\" and .skills[0].reason == \"fleet-skills-marker\"" >/dev/null <<<"$out"'
ok "fleet-managed skill is autonomous read-only" 'jq -e "(.skills[0].autonomous_write_allowed | not) and .skills[0].provenance_revision == 1" >/dev/null <<<"$out"'
out="$(tool list-unmanaged)"
ok "list-unmanaged reports the fleet-managed skill" 'jq -e "[.skills[] | select(.name == \"fleet-one\" and .base_classification == \"fleet-managed\")] | length == 1" >/dev/null <<<"$out"'
out="$(tool adopt fleet-one)"; rc=$?
ok "fleet-managed skill cannot be adopted into autosave" '[ "$rc" != 0 ] && jq -e ".code == \"adopt_denied_fleet-managed\"" >/dev/null <<<"$out"'
out="$(tool mark-created fleet-one)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "fleet-managed skill cannot be marked autosave-created" '[ "$rc" != 0 ] && jq -e ".code == \"mark_created_denied\"" >/dev/null <<<"$out"'
out="$(tool pin fleet-one)"
ok "fleet-managed skill stays pinnable" 'jq -e ".changed == true" >/dev/null <<<"$out"'
out="$(tool unpin fleet-one)"
ok "fleet-managed pin stays removable" 'jq -e ".changed == true" >/dev/null <<<"$out"'
make_skill fleet-adopted
tool adopt fleet-adopted >/dev/null
fleet_marker fleet-adopted
out="$(tool status fleet-adopted)"
ok "fleet marker outranks an autosave marker" 'jq -e ".skills[0].base_classification == \"fleet-managed\" and .skills[0].reason == \"fleet-marker-conflicts-with-autosave\" and (.skills[0].autonomous_write_allowed | not)" >/dev/null <<<"$out"'
make_skill fleet-loose
fleet_marker fleet-loose
chmod 644 "$SKILLS/fleet-loose/.ccc-fleet-skill.json"
out="$(tool status fleet-loose)"
ok "non-0600 fleet marker fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'
make_skill fleet-foreign
fleet_marker fleet-foreign some-other-manager
out="$(tool status fleet-foreign)"
ok "foreign-manager fleet marker fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\" and .skills[0].reason == \"fleet_metadata_invalid\"" >/dev/null <<<"$out"'
make_skill fleet-codex
fleet_marker fleet-codex ccc-node-fleet-skills codex
out="$(tool status fleet-codex)"
ok "fleet marker for another provider fails closed" 'jq -e ".skills[0].classification == \"unknown/unreadable\"" >/dev/null <<<"$out"'

echo "----"
echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
