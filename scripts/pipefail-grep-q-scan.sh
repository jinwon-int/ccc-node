#!/usr/bin/env bash
# pipefail-grep-q-scan — ratchet against the piped `grep -q` SIGPIPE race (#3020).
#
# Under `set -o pipefail`, `<producer> | grep -q PAT` can fail on a match:
# grep -q exits on the first match, a producer that is still writing gets
# SIGPIPE, and pipefail turns the match into a failure (#3018; it evicted an
# unrelated PR from the merge queue). Test suites use `qgrep` from
# claude/hooks/lib/test-stub.sh instead, which reads all input first.
#
# This scan counts, per git-tracked `*.test.sh` that enables pipefail, the
# non-comment lines that pipe into `grep -q…`, and compares them with
# scripts/pipefail-grep-q-baseline.txt (one "<lines> <path>" per file):
#   - a file not in the baseline that gains such a line   -> fail (NEW)
#   - a baseline file whose count went UP                  -> fail (GREW)
#   - a baseline file whose count went DOWN (or to zero)   -> fail until the
#     baseline is regenerated, so the progress is locked in (SHRANK)
#
# A line that must keep a plain `grep -q` — inside a heredoc stub or a
# `bash -c` string, where the qgrep shell function does not exist — is
# skipped when it carries the marker `qgrep-exempt` (e.g. a trailing
# `# qgrep-exempt: runs in the stub`).
#
# `--update-baseline` regenerates the file from the current tree; it is the
# only way the baseline changes. Never hand-edit it.
set -uo pipefail

usage() {
  cat >&2 <<'EOF'
usage: pipefail-grep-q-scan.sh [--root REPO_ROOT] [--baseline FILE] [--update-baseline]

Counts non-comment `| grep -q…` lines per git-tracked *.test.sh that sets
pipefail, and compares them with the baseline (default
REPO_ROOT/scripts/pipefail-grep-q-baseline.txt). New files or higher counts
fail; lower counts fail until --update-baseline rewrites the baseline.
Use `qgrep` (claude/hooks/lib/test-stub.sh) instead of a piped `grep -q`.
EOF
}

root="$(cd "$(dirname "$0")/.." && pwd)"
baseline=""
update=0
while [ $# -gt 0 ]; do
  case "$1" in
    --root) root="${2:-}"; shift 2 ;;
    --baseline) baseline="${2:-}"; shift 2 ;;
    --update-baseline) update=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

git -C "$root" rev-parse --show-toplevel >/dev/null 2>&1 || {
  echo "pipefail-grep-q-scan: needs a git checkout at $root" >&2
  exit 2
}
[ -n "$baseline" ] || baseline="$root/scripts/pipefail-grep-q-baseline.txt"
case "$baseline" in
  /*) baseline_rel="${baseline#"$root"/}" ;;
  *) baseline_rel="$baseline"; baseline="$root/$baseline" ;;
esac

# "<lines> <path>" for every tracked *.test.sh that enables pipefail and still
# pipes into grep -q, sorted by path. Comment lines and qgrep-exempt lines are
# not counted. The awk program reads each file once and reports nothing for a
# file without pipefail or without a hit.
current="$(
  cd "$root" && git ls-files -z -- '*.test.sh' \
    | xargs -0 -r awk '
        FNR == 1 { if (prev != "" && pf && n) printf "%d %s\n", n, prev; prev = FILENAME; pf = 0; n = 0 }
        /^[[:space:]]*set[[:space:]]+(-[A-Za-z]*o[[:space:]]*pipefail|.*-o[[:space:]]+pipefail)/ { pf = 1 }
        /^[[:space:]]*#/ { next }
        /qgrep-exempt/ { next }
        /\|[[:space:]]*grep[[:space:]]+-q[A-Za-z]*([[:space:]]|$)/ { n++ }
        END { if (prev != "" && pf && n) printf "%d %s\n", n, prev }
      ' 2>/dev/null \
    | LC_ALL=C sort -k2 || true
)"

summary() {
  files=$(printf '%s\n' "$current" | grep -c . || true)
  total=$(printf '%s\n' "$current" | awk '{ s += $1 } END { print s + 0 }')
}

if [ "$update" -eq 1 ]; then
  {
    echo "# pipefail-grep-q-scan baseline (#3020). Generated —"
    echo "# regenerate with: bash scripts/pipefail-grep-q-scan.sh --update-baseline"
    echo "# One '<lines> <path>' per tracked *.test.sh that sets pipefail and still"
    echo "# pipes into grep -q (SIGPIPE race, #3018). Ratchet: new files and higher"
    echo "# counts fail CI; lower counts fail until this file is regenerated, so"
    echo "# progress is locked in. Never hand-edit."
    [ -n "$current" ] && printf '%s\n' "$current"
  } > "$baseline"
  summary
  echo "pipefail-grep-q-scan: baseline written — $files files, $total lines ($baseline_rel)"
  exit 0
fi

[ -f "$baseline" ] || {
  echo "pipefail-grep-q-scan: baseline not found: $baseline (run --update-baseline)" >&2
  exit 2
}
expected="$(grep -vE '^[[:space:]]*(#|$)' "$baseline" | LC_ALL=C sort -k2 || true)"

report="$(
  awk '
    FNR == NR { if (NF == 2) base[$2] = $1; next }
    NF == 2 { cur[$2] = $1 }
    END {
      for (p in cur) {
        if (!(p in base))          printf "NEW    %4d  %s\n", cur[p], p
        else if (cur[p] > base[p]) printf "GREW   %4d -> %4d  %s\n", base[p], cur[p], p
        else if (cur[p] < base[p]) printf "SHRANK %4d -> %4d  %s\n", base[p], cur[p], p
      }
      for (p in base) if (!(p in cur)) printf "SHRANK %4d -> %4d  %s\n", base[p], 0, p
    }' <(printf '%s\n' "$expected") <(printf '%s\n' "$current") | LC_ALL=C sort
)"

if [ -n "$report" ]; then
  {
    echo "pipefail-grep-q-scan: tracked tests differ from $baseline_rel:"
    printf '%s\n' "$report"
    if printf '%s\n' "$report" | grep -E '^(NEW|GREW)' >/dev/null; then
      echo "NEW/GREW: under pipefail a piped 'grep -q' can fail a match on SIGPIPE (#3018)."
      echo "Use '<producer> | qgrep [flags] PAT' (claude/hooks/lib/test-stub.sh). Where qgrep"
      echo "cannot run (heredoc stub, bash -c), mark the line 'qgrep-exempt'. Do not extend the baseline."
    fi
    if printf '%s\n' "$report" | grep '^SHRANK' >/dev/null; then
      echo "SHRANK: lock the progress in — rerun with --update-baseline and commit the file."
    fi
  } >&2
  exit 1
fi
summary
echo "pipefail-grep-q-scan: ok — matches baseline ($files files, $total lines)"
