#!/bin/sh
# Looks at a shell command before a coding agent runs it. Anything that can't
# install a package goes straight through. The rest goes to install_check.py,
# which looks the packages up. README.md next to this file says what it covers.
here=$(dirname "$0")
input=$(cat)

names='m?pip[0-9.]*|pip-sync|-m *build|uvx?|pipx|poetry|pdm|conda|mamba|micromamba|npm|npx|pnpm|pnpx|yarn|yarnpkg|corepack|bunx?|cargo|worker-build|wasm-pack|wrangler|cross|trunk|go|gem|brew|winget|choco|scoop|apt|apt-get|easy_install|pipenv|rye|pixi|hatch|deno|bundle|composer|dnf|yum|apk|pacman|snap|install-module|install-package|setup\.py|curl|wget|iwr|irm|iex|invoke-webrequest|invoke-restmethod|invoke-expression'
# The command arrives as JSON, where a line break is \n and a backslash is \\.
flat=$(printf '%s' "$input" | sed 's/\\\\/\//g; s/\\[nrt]/ /g')
printf '%s' "$flat" | grep -Eiq "(^|[^[:alnum:]_])($names)([^[:alnum:]_]|\$)" || exit 0

usable='import sys; sys.exit(sys.version_info < (3, 9))'
for python in python3 python py; do
  if "$python" -I -c "$usable" >/dev/null 2>&1; then
    printf '%s' "$input" | "$python" -I "$here/install_check.py" "$@"
    exit $?
  fi
done
python=$(uv python find --no-project 2>/dev/null)
if [ -n "$python" ] && "$python" -I -c "$usable" >/dev/null 2>&1; then
  printf '%s' "$input" | "$python" -I "$here/install_check.py" "$@"
  exit $?
fi

# No Python to look anything up with, so an install can't be checked.
if printf '%s' "$flat" | grep -Eiq '(^|[^[:alnum:]_])(install|i|add|ci|sync|update|upgrade|exec|dlx|npx|uvx|bunx|pipx|iex|with|(uv|bun) +(run|x)|[|<] *(sudo +)?[a-z]*sh)([^[:alnum:]_]|$)'; then
  printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Install check: this looks like it installs something, and no Python 3.9 or newer was found to check it with. Nothing was run. Tell the owner."}}'
fi
exit 0
