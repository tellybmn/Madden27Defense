# Install check

Coding agents install packages without asking. This looks each one up first and stops the bad ones. It isn't an AI, and it never runs a package's code.

It runs before every shell command Claude Code makes in this repo, also with full access on. Commands that install nothing pass straight through.

## What it does

When a command would install something with pip, uv or npm, it works out every package that would come along, including the ones they depend on and the tools a project is built with. Then it looks each one up at PyPI or npm.

**It stops the command when:**

- a package is listed as malware, or PyPI or npm has pulled it
- the package or version doesn't exist, which is how made-up names show up
- the package being added is brand new (first published under 30 days ago), or brings along one that's under 7 days old
- the package being added has a known security problem, or a new npm one that comes along has a critical one
- it would come from somewhere other than PyPI or npm: a link, a git repo, a file, another index
- it can't tell what would be installed: a variable in the name, a package with nothing ready-made, which has to be built on your machine
- a Rust or Go build would fetch packages that aren't on `main` yet, because this can't look those up (you run `cargo fetch` or `go mod download`, then the agent builds). That includes worker-build, wasm-pack and wrangler, which run cargo themselves
- an earlier part of the same line may have changed what gets installed, like a script, `git pull` or an edit to the list. The agent can run the install on its own line
- it installs in an npm workspace, which this can't work out yet
- it uses an installer this can't look up, like pipx, poetry, pnpm, yarn, brew, winget or apt, or it pipes a download into a shell

**It only mentions** other known problems in packages that come along. Problems in packages already on `main` aren't repeated, but malware is always stopped.

**When PyPI or npm can't be reached,** or the check itself breaks, installs are stopped and everything else still runs. Tests run with `uv run` keep working while the package list is the one on `main` and the command adds nothing with `--with`.

A pass is remembered for 24 hours.

## What it doesn't cover

- malware nobody has reported yet, in a package that isn't brand new
- installs inside a script, a Makefile, a Dockerfile, an `npm run` command or a GitHub workflow
- browsers and models that a package downloads later, the helpers that worker-build and wasm-pack fetch, and a build command written in `wrangler.toml`
- tools that make their own environments, like pre-commit, tox and nox, and builds in other languages, like Gradle or .NET
- an agent that sets out to get around it, or edits these files
- commands the owner runs

**Antigravity** has its own hooks, so `.agents/hooks.json` points it here too. That part is new and hasn't been seen working yet. Antigravity also lets a command through when a hook breaks, or when it runs with permission checks skipped. So the rule in `AGENTS.md` stands either way: Antigravity doesn't add packages.

## If it stops something you want

Run the install yourself in your own terminal. There's no switch an agent can use.

## Tests

`python -m unittest discover -s .claude/hooks/install-check`

They need no network. The files are the same in every repo that has them.
