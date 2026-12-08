#!/usr/bin/env bash
# shellcheck disable=SC2034  # out/rc are read via eval inside ok()
# Tests for bridge-venv-generation.sh (#3069) — hermetic: a fake checkout under
# $TMP, a stub dependency bootstrap (no network, no pip install) selected through
# the script's test seams, and real `python3 -m venv --without-pip`-sized venvs.
# Nothing outside $TMP is touched.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/bridge-venv-generation.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

REPO="$TMP/checkout"; B="$REPO/bridge"
mkdir -p "$B"
printf 'pkg-a==1.0 \\\n    --hash=sha256:aa\n' > "$B/requirements.lock.txt"
printf 'pkg-a==1.0\n' > "$B/requirements.txt"
printf '[project]\nname = "telegram_bot"\n' > "$B/pyproject.toml"

# Stub bootstrap: records its argv, drops a marker into the venv it was given,
# and fails on demand.
cat > "$TMP/bootstrap.py" <<'EOF'
import os, sys
args = sys.argv[1:]
venv = args[args.index("--venv-dir") + 1]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(" ".join(args) + "\n")
if os.environ.get("STUB_FAIL") == "1":
    sys.exit(1)
if os.environ.get("STUB_DROP") == "1":  # an install that removes a package the serving venv has
    import glob, shutil
    for d in glob.glob(os.path.join(venv, "lib", "python*", "site-packages", "extra_pkg-*.dist-info")):
        shutil.rmtree(d)
open(os.path.join(venv, "installed-marker"), "w").write(open(os.path.join(args[args.index("--bridge-dir") + 1], "requirements.lock.txt")).read())
EOF
export STUB_LOG="$TMP/bootstrap.log"; : > "$STUB_LOG"
run() { # run the script with the seams; sets out / rc
  out="$(CCC_BRIDGE_VENV_BOOTSTRAP="$TMP/bootstrap.py" CCC_BRIDGE_VENV_SMOKE="${SMOKE:-import json}" \
    CCC_BRIDGE_VENV_PIP_CHECK=0 CCC_BRIDGE_VENV_ALLOW_TERMUX=1 CCC_BRIDGE_VENV_PYTHON="$(command -v python3)" \
    bash "$SCRIPT" --repo "$REPO" "$@" 2>&1)"; rc=$?
}

# --- first run: an in-place venv directory becomes a legacy generation -------
python3 -m venv --without-pip "$B/venv"
echo old > "$B/venv/old-marker"
SP_OLD="$(ls -d "$B"/venv/lib/python*/site-packages | head -n 1)"
mkdir -p "$SP_OLD/extra_pkg-1.0.dist-info" "$SP_OLD/Locked.Pkg-1.0.dist-info"   # outside / inside the lock
printf '#!%s/venv/bin/python\nprint("tool")\n' "$B" > "$B/venv/bin/tool"; chmod +x "$B/venv/bin/tool"
run --status
ok "status before: in-place venv is reported" '[ $rc -eq 0 ] && grep -q "in-place venv" <<<"$out"'
run
KEY1="$(sed -n 's/^bridge-venv-generation: switched bridge\/venv -> venvs\/\([0-9a-f]\{12\}\).*/\1/p' <<<"$out")"
ok "first run builds and switches" '[ $rc -eq 0 ] && [ -n "$KEY1" ] && [ -L "$B/venv" ] && [ "$(readlink "$B/venv")" = "venvs/$KEY1" ]'
ok "new generation is ready and holds the install" '[ -f "$B/venvs/$KEY1/.ready" ] && [ -f "$B/venv/installed-marker" ] && [ -x "$B/venv/bin/python" ]'
LEGACY="$(head -n 1 "$B/venv.prev" 2>/dev/null)"
ok "old directory kept as the previous generation" '[ -f "$LEGACY/old-marker" ] && case "$LEGACY" in */venvs/legacy-*) true;; *) false;; esac'
# #3069 follow-up: the generation is a COPY of the serving venv, so what the lock does not name survives.
ok "packages outside the lock are carried over" 'ls -d "$B"/venv/lib/python*/site-packages/extra_pkg-1.0.dist-info >/dev/null 2>&1 && [ -f "$B/venv/old-marker" ]'
ok "entry-point shebangs point at the new generation, not the serving venv" '[ "$(head -n 1 "$B/venv/bin/tool")" = "#!$B/venvs/$KEY1/bin/python" ] && [ "$(head -n 1 "$LEGACY/bin/tool")" = "#!$B/venv/bin/python" ]'
ok "the serving venv was not written by the install" '[ ! -e "$LEGACY/installed-marker" ]'
ok "bootstrap got the generation, locked mode, no project env" 'grep -q -- "--venv-dir $B/venvs/$KEY1 --project-env $B/venvs/$KEY1/.no-project-env --process-unlocked=" "$STUB_LOG"'

# --- unchanged lock: nothing is rebuilt ---------------------------------------
calls="$(wc -l < "$STUB_LOG")"
run
ok "unchanged lock is a no-op" '[ $rc -eq 0 ] && grep -q "current $KEY1" <<<"$out" && [ "$(wc -l < "$STUB_LOG")" = "$calls" ]'

# --- a failing install never touches the serving venv -------------------------
printf 'pkg-a==2.0 \\\n    --hash=sha256:bb\n' > "$B/requirements.lock.txt"
STUB_FAIL=1 run
ok "failed install exits 10 and keeps serving" '[ $rc -eq 10 ] && [ "$(readlink "$B/venv")" = "venvs/$KEY1" ] && grep -q "1.0" "$B/venv/installed-marker"'
ok "failed build leaves no half-built generation" '[ "$(ls -1 "$B/venvs" | grep -vc "^legacy-")" = 1 ]'

# --- an install that drops a package the serving venv has never switches -------
STUB_DROP=1 run
ok "lost distribution exits 11 and keeps serving" '[ $rc -eq 11 ] && grep -q "extra-pkg" <<<"$out" && [ "$(readlink "$B/venv")" = "venvs/$KEY1" ] && ls -d "$B"/venv/lib/python*/site-packages/extra_pkg-1.0.dist-info >/dev/null 2>&1'

# --- a failing import smoke never switches either ------------------------------
SMOKE="import a_module_that_does_not_exist_3069" run
ok "failed smoke exits 11 and keeps serving" '[ $rc -eq 11 ] && [ "$(readlink "$B/venv")" = "venvs/$KEY1" ]'

# --- lock change: second generation, previous recorded, legacy pruned ---------
run
KEY2="$(sed -n 's/^bridge-venv-generation: switched bridge\/venv -> venvs\/\([0-9a-f]\{12\}\).*/\1/p' <<<"$out")"
ok "lock change builds a different generation" '[ $rc -eq 0 ] && [ -n "$KEY2" ] && [ "$KEY2" != "$KEY1" ] && [ "$(readlink "$B/venv")" = "venvs/$KEY2" ] && grep -q "2.0" "$B/venv/installed-marker"'
ok "second generation copied the first: extras kept, first one untouched" 'ls -d "$B"/venvs/"$KEY2"/lib/python*/site-packages/extra_pkg-1.0.dist-info >/dev/null 2>&1 && grep -q "1.0" "$B/venvs/$KEY1/installed-marker" && [ "$(head -n 1 "$B/venvs/$KEY2/bin/tool")" = "#!$B/venvs/$KEY2/bin/python" ]'
ok "previous points at the first generation" '[ "$(head -n 1 "$B/venv.prev")" = "$B/venvs/$KEY1" ]'
ok "only current + previous remain (legacy pruned)" '[ ! -e "$LEGACY" ] && [ "$(ls -1 "$B/venvs" | sort | tr "\n" " ")" = "$(printf "%s\n%s\n" "$KEY1" "$KEY2" | sort | tr "\n" " ")" ]'

# --- rollback ------------------------------------------------------------------
run --rollback
ok "rollback repoints to the previous generation" '[ $rc -eq 0 ] && [ "$(readlink "$B/venv")" = "venvs/$KEY1" ] && [ "$(head -n 1 "$B/venv.prev")" = "$B/venvs/$KEY2" ]'
run --status
ok "status shows wanted, serving and previous" 'grep -q "wanted $KEY2" <<<"$out" && grep -q "serving $KEY1 (ready)" <<<"$out" && grep -q "previous $KEY2" <<<"$out"'
calls="$(wc -l < "$STUB_LOG")"
run
ok "next run switches forward again without rebuilding" '[ $rc -eq 0 ] && [ "$(readlink "$B/venv")" = "venvs/$KEY2" ] && [ "$(wc -l < "$STUB_LOG")" = "$calls" ]'

# --- the managed checkout stays clean (#3069: `venv/` ignores only a directory) --
cp "$HERE/../bridge/.gitignore" "$B/.gitignore"
git -C "$REPO" init -q 2>/dev/null
git -C "$REPO" add -A >/dev/null 2>&1
dirty="$(git -C "$REPO" status --porcelain --untracked-files=all 2>/dev/null | grep -E 'bridge/(venv|venvs|\.venv)' || true)"
ok "symlink, generations and venv.prev are git-ignored" '[ -L "$B/venv" ] && [ -d "$B/venvs" ] && [ -f "$B/venv.prev" ] && [ -z "$dirty" ]'

# --- no serving venv at all: the generation starts from `python -m venv` -------
REPO2="$TMP/fresh"; mkdir -p "$REPO2/bridge"
cp "$B/requirements.lock.txt" "$B/requirements.txt" "$B/pyproject.toml" "$REPO2/bridge/"
out="$(CCC_BRIDGE_VENV_BOOTSTRAP="$TMP/bootstrap.py" CCC_BRIDGE_VENV_SMOKE="import json" CCC_BRIDGE_VENV_PIP_CHECK=0 \
  CCC_BRIDGE_VENV_PYTHON="$(command -v python3)" bash "$SCRIPT" --repo "$REPO2" 2>&1)"; rc=$?
ok "fresh node builds from python -m venv" '[ $rc -eq 0 ] && grep -q "no serving venv to copy" <<<"$out" && [ -L "$REPO2/bridge/venv" ] && [ -x "$REPO2/bridge/venv/bin/python" ] && [ ! -e "$REPO2/bridge/venv.prev" ]'

# --- guards --------------------------------------------------------------------
out="$(PREFIX=/data/data/com.termux/files/usr bash "$SCRIPT" --repo "$REPO" 2>&1)"; rc=$?
ok "Termux is refused (prepared generations own that path)" '[ $rc -eq 2 ] && grep -q "termux-prepare-generation.sh" <<<"$out"'
out="$(bash "$SCRIPT" --repo "$TMP/nowhere" 2>&1)"; rc=$?
ok "a directory without a bridge lock is refused" '[ $rc -eq 2 ]'
out="$(bash "$SCRIPT" --bogus 2>&1)"; rc=$?
ok "unknown argument is a usage error" '[ $rc -eq 2 ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
