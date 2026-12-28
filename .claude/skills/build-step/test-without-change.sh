#!/bin/sh
# Do the new tests prove anything? This runs them twice, in two throwaway copies of
# the repo: one with the change, one without it. They should pass, then fail.
#
#   sh test-without-change.sh [--from COMMIT] [--stub FILE STAND_IN]... TEST_FILE... -- COMMAND...
#
# Your own files, what's staged and your branch are only read, never changed. The copies hold
# what's staged, so stage the step first. Name every test file and test helper it
# adds or changes: those are in both copies. So are changed package lists and test
# settings, so that both runs use the same packages. The rest of the change is only
# in the first. The copies sit in a folder here that git ignores, so tools still find
# packages like node_modules, and they're deleted at the end.
#
# If the change adds a file or a name that the tests import, they stop at the import, and
# that says nothing about what they check. --stub puts STAND_IN in FILE's place in the second
# copy: the same names, but doing nothing or giving a wrong answer.
#
# "Without the change" is the last commit. If nothing but tests is staged, it's where
# the branch left main. --from names another commit.
#
# All the runs together get 4 minutes, where the `timeout` command exists.
# Ends with 0: they fail without the change. 1: they still pass without it.
# 2: it can't tell, and says why.

say() { printf '%s\n' "$*"; }
stop() { say "Can't tell: $*"; exit 2; }
usage() { stop "use it like this: sh $0 [--stub FILE STAND_IN]... TEST_FILE... -- COMMAND..."; }

root=$(git rev-parse --show-toplevel) || exit 2
inside=$(git rev-parse --show-prefix)
index=$(git rev-parse --git-path index)
case $index in /* | [A-Za-z]:*) ;; *) index=$PWD/$index ;; esac
top=$(git rev-parse --show-cdup)
cd "./$top" || exit 2
g() { git --no-optional-locks -c core.quotePath=false -c core.splitIndex=false --literal-pathspecs "$@"; }

[ ! -f "$(git rev-parse --git-path MERGE_HEAD)" ] || stop "a merge is going on. Finish it first."

work=$(mktemp -d "$PWD/.without-change.XXXXXX") || exit 2
trap 'rm -rf "$work"' EXIT
pid=
trap '[ -z "$pid" ] || { kill "$pid"; wait "$pid"; } 2>/dev/null; exit 2' HUP INT PIPE TERM
echo '*' >"$work/.gitignore"

# ---- which files are tests
from=
: >"$work/stubs"
while :; do
  case $1 in
    --from)
      from=$(g merge-base HEAD "$2" 2>/dev/null) || stop "$2 isn't a commit this branch came from."
      shift 2 ;;
    --stub)
      [ $# -gt 3 ] || usage
      (cd "./$inside" && g ls-files --full-name --error-unmatch -- "$2") >>"$work/stubs" 2>/dev/null ||
        stop "$2 isn't staged, so there's nothing to put a stand-in for."
      (cd "./$inside" && cat -- "$3") >"$work/stub.$(grep -c '' "$work/stubs")" 2>/dev/null ||
        stop "the stand-in $3 can't be read."
      shift 3 ;;
    *) break ;;
  esac
done
: >"$work/tests"
while [ $# -gt 0 ] && [ "$1" != -- ]; do
  (cd "./$inside" && g ls-files --full-name --error-unmatch -- "$1") >>"$work/tests" 2>/dev/null ||
    stop "$1 isn't staged. Name the staged test files, then --, then the command that runs them."
  shift
done
[ "$1" = -- ] && [ $# -gt 1 ] && [ -s "$work/tests" ] || usage
shift
g status --porcelain | sed -n 's/^ A //p' >"$work/empty"
! grep -Fxq -f "$work/tests" "$work/empty" || stop "a test you named was only added with git add -N. Stage it."

lists='(^|/)(pyproject\.toml|uv\.(lock|toml)|poetry\.lock|Pipfile(\.lock)?|requirements([^/]*|/.*)\.txt|setup\.cfg|\.?pytest\.(ini|toml)|tox\.ini|package(-lock)?\.json|pnpm-[a-z]*\.yaml|yarn\.lock|bun\.lockb?|tsconfig[^/]*\.json|(vite|vitest|jest|playwright)\.[a-z.]*|Cargo\.(toml|lock)|go\.(mod|sum)|Gemfile(\.lock)?)$'
tests='(^|/)(tests?|specs?|testdata|__tests__|__mocks__|__snapshots__|e2e|fixtures)/|(^|/)(test_|tests\.py$|conftest|setupTests)[^/]*$|[._-](test|spec)\.[a-z]*$|\.snap$'
docs='\.(md|rst)$|(^|/)docs/'

# Puts what the change adds, alters or removes since $1 in "out", apart from the tests.
split() {
  g diff --cached --name-status --no-renames "$1" >"$work/all" || return 1
  if grep -q '	"' "$work/all"; then stop "a file name has a character this can't handle."; fi
  : >"$work/out"
  : >"$work/keep"
  : >"$work/gone"
  missed=
  kept=
  while IFS='	' read -r state path; do
    if grep -Fxq -- "$path" "$work/tests"; then say "$path" >>"$work/keep"
    elif [ "$state" = D ] && say "$path" | grep -Eiq "$tests" && grep -Eq "(^|/)$(say "${path##*/}" | sed 's/[][\.*^$+?(){}|]/\\&/g')\$" "$work/tests"; then
      say "$path" >>"$work/gone"  # a test that was moved
    elif [ "$state" != D ] && say "$path" | grep -Eq "$lists"; then
      say "$path" >>"$work/keep"
      kept="$kept $path"
    elif [ "$state" != D ] && say "$path" | grep -Eiq "$tests"; then missed="$missed $path"
    else say "$path" >>"$work/out"; fi
  done <"$work/all"
}
if [ -n "$from" ]; then split "$from"
else
  from=$(g rev-parse --verify -q HEAD) || stop "there's no commit to compare with."
  split "$from"
  if ! grep -Evq "$docs" "$work/out" && [ -z "$missed" ]; then
    for main in origin/HEAD origin/main origin/master main master; do
      base=$(g merge-base HEAD "$main" 2>/dev/null) && from=$base && break
    done
    split "$from"
  fi
fi
[ -z "$missed" ] || stop "these look like tests or test helpers, so name them too:$missed"
grep -Evq "$docs" "$work/out" || stop "nothing but tests, docs and package lists changed since $(g log -1 --format='%h (%s)' "$from")."

# ---- the two copies
g checkout-index -a -q --prefix="${work##*/}/with/" || stop "the first copy couldn't be made."
(
  # A list of files of its own, so what's staged isn't touched.
  export GIT_INDEX_FILE="$work/index"
  g read-tree "$from" || exit 1
  while IFS= read -r path; do g rm -qf --cached --ignore-unmatch -- "$path" || exit 1; done <"$work/gone"
  while IFS= read -r path; do
    GIT_INDEX_FILE=$index g ls-files -s -- "$path"
  done <"$work/keep" | g update-index --add --replace --index-info || exit 1
  g checkout-index -a -q --prefix="${work##*/}/without/"
) || stop "the second copy couldn't be made."
rm -f "$work/index"
number=0
while IFS= read -r path; do
  number=$((number + 1))
  grep -Fxq -- "$path" "$work/out" || stop "$path isn't part of what the change adds or alters, so it needs no stand-in."
  mkdir -p "$(dirname "$work/without/$path")" && cp "$work/stub.$number" "$work/without/$path" || exit 2
done <"$work/stubs"

# Tools look for these in the folders above too, so without one they'd run in the real repo.
for copy in with without; do
  mkdir -p "$work/$copy/$inside"
  for at in "" "$inside"; do
    for file in package.json pyproject.toml pytest.ini .pytest.ini pytest.toml .pytest.toml tox.ini setup.cfg \
      Cargo.toml go.mod; do
      if [ -e "./$at$file" ] && [ ! -e "$work/$copy/$at$file" ]; then
        stop "$at$file isn't in the copy $copy the change, so the tests would run in your own folder. Is it staged?"
      fi
    done
  done
done

# ---- the two runs
limit=${TEST_WITHOUT_CHANGE_SECONDS:-240}
began=$(date +%s)
clock=
run() {
  if timeout --version >/dev/null 2>&1; then
    left=$((limit + began - $(date +%s)))
    [ "$left" -gt 0 ] || left=1
    clock="timeout -k 10 $left"
  fi
  (
    copy=$work/$1
    cd "$copy/$inside" || exit 126
    shift
    # Nothing in here should reach the real repo or its own set of packages.
    unset UV_PROJECT_ENVIRONMENT VIRTUAL_ENV GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
    case $PYTHONPATH in *"$root"*) unset PYTHONPATH ;; esac
    GIT_CEILING_DIRECTORIES=$work CARGO_TARGET_DIR=$work/target NO_COLOR=1
    export GIT_CEILING_DIRECTORIES CARGO_TARGET_DIR NO_COLOR
    git init -q "$copy" 2>/dev/null  # some tests call git
    exec $clock "$@"
  ) >"$work/said" 2>&1 </dev/null &
  pid=$!
  wait "$pid"
  code=$?
  pid=
}
told() {
  tail -n 80 "$work/said"
  say
  case $code in
    124 | 137) stop "that took longer than $limit seconds in all. Run fewer tests, or set TEST_WITHOUT_CHANGE_SECONDS." ;;
    126 | 127) stop "the command couldn't be started (exit $code). Folders that git ignores aren't in the copies,
so instead of .venv/bin/... or node_modules/.bin/... use uv run, npx or a full path." ;;
  esac
}

loose=$(g status --porcelain --untracked-files=all | grep -v '^. ')
[ -z "$loose" ] || say "Not staged, so not in either copy:
$loose
"
say "==== With the change: $*"
run with "$@"
told
[ $code -eq 0 ] || stop "the tests don't pass in a clean copy with the change in (exit $code).
If they pass in your own folder, they need something that isn't staged, like a file git ignores."

say "==== Without the change, as of $(g log -1 --format='%h (%s)' "$from"). Left out: $(tr '\n' ' ' <"$work/out")"
[ -z "$kept" ] || say "Kept as they are now, so both runs use the same:$kept"
[ ! -s "$work/stubs" ] || say "With a stand-in for: $(tr '\n' ' ' <"$work/stubs")"
run without "$@"
told
case "$code $*" in
  0\ *)
    say "NOT PROVEN: the tests still pass without the change. (Or they load the project from"
    say "somewhere outside the copy, such as an installed package or a linked workspace. If the"
    say "code they prove is already committed, name the commit before it with --from.)"
    exit 1 ;;
  [45]\ *pytest*) stop "pytest stopped before it ran a test (exit $code)." ;;
esac
missing='ModuleNotFoundError|ImportError|cannot import name|ERR_MODULE_NOT_FOUND|Cannot find module|does not provide an export|cannot load such file|could not compile|\[(build|setup) failed\]|error TS[0-9]'
case "$code $*" in 2\ *pytest*) early=y ;; *) early= ;; esac
if [ -n "$early" ] || grep -Eq "$missing" "$work/said"; then
  stop "a test in the second run stopped at a file or a name that only the change adds, before it
checked anything. A test that checks nothing would do the same. Make a stand-in outside the repo:
the file as it was before, or empty if it's new, plus the missing names, each doing nothing or giving
a wrong answer. Then run this again with --stub FILE STAND_IN in front of the test files."
fi
failed=$code
run with "$@"
[ $code -eq 0 ] || stop "they failed without the change, but then with it too, so something else is going on."

say "The tests fail without the change (exit $failed)."
[ -z "$kept" ] || say "If that run stopped before the tests, because of a file named above as kept, it proves nothing."
say "Check the list above: a new test that still passed there proves nothing by itself."
