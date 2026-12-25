"""Check the packages in a shell command before a coding agent installs them.

Nothing in here is a model and nothing in here runs a package's code. It works
out which packages the command would bring in, including the ones they depend
on, and looks each one up at PyPI or npm. README.md next to this file says what
is blocked, what is only mentioned, and what this can't see.

Standard library only, so it needs no install of its own.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1"
PYPI = "https://pypi.org"
NPM = "https://registry.npmjs.org"
NEW_PACKAGE_DAYS = 30  # for a package someone adds by name
NEW_DEPENDENCY_DAYS = 7  # for one that comes along with it
CACHE_SECONDS = 24 * 60 * 60
TOOL_TIMEOUT = 75
WEB_TIMEOUT = 15
OWNER = "If it's really needed, ask the owner to run it in their own terminal."


class Blocked(Exception):
    """The command must not run. The message says why."""


class Offline(Blocked):
    """Blocked only because nothing could be looked up."""


# --------------------------------------------------------------- reading shell


@dataclass
class Word:
    text: str
    dynamic: bool = False  # holds a variable, a substitution or a wildcard
    inner: list[str] = field(default_factory=list)  # what stood in its $(...)


@dataclass
class Command:
    words: list[Word]
    piped_from: Command | None = None
    stdin: str = ""  # a heredoc's text
    level: int = 0  # how many ( ) it sits in, because a cd in there ends there


HEREDOC = re.compile(r"<<(-?)\s*\\?(['\"]?)([\w.-]+)\2")


def split_shell(text: str, powershell: bool = False) -> list[Command]:
    """Split a command line into simple commands, looking inside $(...) too."""
    commands: list[Command] = []
    inner: list[str] = []
    mine: list[str] = []
    words: list[Word] = []
    current = ""
    started = dynamic = False
    piped_from: Command | None = None
    level = 0
    heredocs: list[tuple[str, bool, list[str]]] = []
    pending: list[str] | None = None
    escape = "`" if powershell else "\\"
    i = 0
    length = len(text)

    def end_word() -> None:
        nonlocal current, started, dynamic, mine
        if started:
            words.append(Word(current, dynamic, mine))
            inner.extend(mine)
        current, started, dynamic, mine = "", False, False, []

    def end_command(pipe: bool = False) -> None:
        nonlocal words, piped_from, pending
        end_word()
        command = None
        if words:
            command = Command(words, piped_from, level=level)
            if pending is not None:
                holder = pending
                waiting.append((command, holder))
            commands.append(command)
        piped_from = command if pipe else None
        words, pending = [], None

    waiting: list[tuple[Command, list[str]]] = []

    def matching(position: int) -> int:
        """Where the bracket opened just before `position` closes."""
        depth, quote = 1, ""
        marks: list[str] = []
        while position < length:
            char = text[position]
            found = None if quote or powershell else HEREDOC.match(text, position)
            if found and text[position - 1] != "<":
                marks.append(found[3])
                position = found.end()
                continue
            if char == "\n" and marks:
                for mark in marks:
                    end = re.compile(rf"^\t*{re.escape(mark)}\r?$", re.M).search(text, position + 1)
                    position = end.end() if end else length
                marks = []
                continue
            if quote:
                if char == escape and quote == '"':
                    position += 1
                elif char == quote:
                    quote = ""
            elif char == escape:
                position += 1
            elif char in "'\"":
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if not depth:
                    return position
            position += 1
        return length

    while i < length:
        char = text[i]
        if powershell and text.startswith(("@'", '@"'), i) and not started:
            close = text.find("\n" + text[i + 1] + "@", i)
            close = length if close < 0 else close
            current, started, i = text[i + 2 : close].strip("\r\n"), True, close + 3
        elif current == "[[" and not words and char.isspace():
            close = text.find("]]", i)  # a test, where ( | ) aren't commands
            i = length if close < 0 else close + 2
            end_word()
        elif char == escape and i + 1 < length:
            if text[i + 1] == "\n":
                i += 2
                continue
            current, started, i = current + text[i + 1], True, i + 2
        elif char == "'":
            close = text.find("'", i + 1)
            close = length if close < 0 else close
            current, started, i = current + text[i + 1 : close], True, close + 1
        elif char == '"':
            started, i = True, i + 1
            while i < length and text[i] != '"':
                if text[i] == escape and i + 1 < length:
                    if text[i + 1] != "\n":
                        keep = "" if text[i + 1] in '$`"\\' or powershell else escape
                        current += keep + text[i + 1]
                    i += 2
                elif text.startswith("$(", i):
                    close = matching(i + 2)
                    mine.append(text[i + 2 : close])
                    current, dynamic, i = current + "$()", True, close + 1
                elif text[i] == "`" and not powershell:
                    close = text.find("`", i + 1)
                    close = length if close < 0 else close
                    mine.append(text[i + 1 : close])
                    current, dynamic, i = current + "$()", True, close + 1
                else:
                    dynamic = dynamic or text[i] == "$"
                    current, i = current + text[i], i + 1
            i += 1
        elif text.startswith(("$(", "<(", ">("), i):
            close = matching(i + 2)
            mine.append(text[i + 2 : close])
            current, started, dynamic = current + char + "()", True, True
            i = close + 1
        elif char == "`" and not powershell:
            close = text.find("`", i + 1)
            close = length if close < 0 else close
            mine.append(text[i + 1 : close])
            current, started, dynamic, i = current + "$()", True, True, close + 1
        elif text.startswith("<<<", i):
            end_word()
            i += 3
        elif text.startswith("<<", i) and not powershell:
            end_word()
            found = HEREDOC.match(text, i)
            if found:
                pending = []
                heredocs.append((found[3], bool(found[1]), pending))
                i = found.end()
            else:
                i += 2
        elif char == "\n":
            i += 1
            for mark, tabs, body in heredocs:
                while i < length:
                    stop = text.find("\n", i)
                    stop = length if stop < 0 else stop
                    line = text[i:stop]
                    i = stop + 1
                    if (line.lstrip("\t") if tabs else line).rstrip("\r") == mark:
                        break
                    body.append(line)
            heredocs = []
            end_command()
        elif char in ";&|(){}" and not (char in "{}" and started):
            if char == "&" and (current.endswith(">") or text.startswith("&>", i)):
                current, started, i = current + char, True, i + 1
                continue
            if char == "{" and text[i + 1 : i + 2] not in ("", " ", "\n", "\t"):
                current, started, dynamic, i = current + char, True, True, i + 1
                continue
            double = text[i : i + 2] in ("&&", "||", ";;", "|&")
            pipe = char == "|" and text[i : i + 2] != "||"
            i += 2 if double else 1
            end_command(pipe)
            level = max(0, level + (char == "(") - (char == ")"))
        elif char == "#" and not started:
            stop = text.find("\n", i)
            i = length if stop < 0 else stop
        elif char.isspace():
            end_word()
            i += 1
        else:
            if char in "$*?":
                dynamic = True
            current, started, i = current + char, True, i + 1
    end_command()
    for command, lines in waiting:
        command.stdin = "\n".join(lines)
    for piece in inner:
        commands.extend(split_shell(piece, powershell))
    return commands


# --------------------------------------------------------- finding the installs


@dataclass
class Install:
    """One thing to check. `kind` is python, npm, uv-project or npm-project."""

    kind: str
    folder: Path
    specs: list[str] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)  # requirements files
    locals: list[str] = field(default_factory=list)  # folders with a pyproject
    action: str = "install"
    quick: bool = False  # `uv run`, which happens all the time
    options: list[str] = field(default_factory=list)


SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
POWERSHELLS = {"powershell", "pwsh"}
FETCHERS = {
    "curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod",
}  # fmt: skip
OTHER_INSTALLERS = {
    "pipx": {"install", "run", "inject", "upgrade", "upgrade-all", "runpip"},
    "poetry": {"add", "install", "update", "sync", "self"},
    "pdm": {"add", "install", "update", "sync"},
    "conda": {"install", "create", "update"},
    "mamba": {"install", "create", "update"},
    "micromamba": {"install", "create", "update"},
    "pnpm": {"add", "install", "i", "update", "up", "dlx", "create"},
    "yarn": {"add", "install", "up", "upgrade", "dlx", "create", "global"},
    "bun": {"add", "install", "i", "update", "x", "create"},
    "bunx": None,
    "pnpx": None,
    "easy_install": None,
    "pipenv": {"install", "update", "sync", "upgrade"},
    "rye": {"add", "sync", "install"},
    "pixi": {"add", "install", "global", "update"},
    "hatch": {"env"},
    "deno": {"install", "add"},
    "bundle": {"install", "add", "update"},
    "composer": {"install", "require", "update"},
    "dnf": {"install", "upgrade"},
    "yum": {"install", "update"},
    "apk": {"add", "upgrade"},
    "pacman": {"-s", "-sy", "-syu"},
    "snap": {"install"},
    "install-module": None,
    "install-package": None,
    "cargo": {"add", "install", "binstall", "update"},
    "go": {"get", "install"},
    "gem": {"install", "update"},
    "brew": {"install", "reinstall", "upgrade", "tap"},
    "winget": {"install", "add", "upgrade", "update"},
    "choco": {"install", "upgrade"},
    "scoop": {"install", "update"},
    "apt": {"install", "upgrade", "full-upgrade"},
    "apt-get": {"install", "upgrade", "dist-upgrade"},
}
RUNNERS = {"poetry", "pdm", "pipenv", "conda", "mamba", "micromamba", "rye", "hatch", "pixi"}
MANAGERS = set(OTHER_INSTALLERS) | {"pip", "pip3", "uv", "uvx", "npm", "npx"}
# Commands that can stand before an install without changing what it installs.
HARMLESS = set(
    "cd pushd popd set-location push-location sl chdir ls dir cat head tail echo printf pwd"
    " source . activate activate.ps1 export set true test [ [[ mkdir which where command type"
    " grep rg sleep date find wc sort whoami uname clear write-host write-output get-content"
    " get-childitem test-path ruff pytest tsc eslint vite docker df du ps kill jq diff".split()
)
# Options that take the next word as their value.
UV_VALUES = set(
    "--extra --group --only-group --no-group --no-extra --python -p --index --index-url -i"
    " --extra-index-url --default-index --find-links -f --directory --project"
    " --env-file --with --with-editable --with-requirements -w --from --package"
    " --module -m --cache-dir --config-file --config-setting -C --link-mode"
    " --resolution --prerelease --exclude-newer --target -t --prefix -r"
    " --requirement --requirements -c --constraint --constraints --override"
    " --overrides --optional --script --tag --branch --rev --bounds -b"
    " --build-constraint --build-constraints --index-strategy --keyring-provider"
    " --torch-backend --python-platform --python-version --no-binary"
    " --only-binary --refresh-package --reinstall-package --upgrade-package -P"
    " --no-build-package --no-binary-package --no-install-package --color"
    " --allow-insecure-host --marker --excludes --exclude".split()
)
PIP_VALUES = set(
    "-r --requirement -c --constraint -e --editable -i --index-url --pypi-url"
    " --extra-index-url -f --find-links -t --target --prefix --root --platform"
    " --python-version --implementation --abi --upgrade-strategy --no-binary"
    " --only-binary --progress-bar --src --report --config-settings -C"
    " --global-option --cache-dir --proxy --timeout --retries --trusted-host"
    " --cert --client-cert --log --python --root-user-action -d --dest -w"
    " --wheel-dir --exists-action --use-feature --use-deprecated --group"
    " --uploaded-prior-to --build-constraint --keyring-provider".split()
)
NPM_VALUES = set(
    "--prefix -C --registry --tag --workspace -w --package -p --call -c"
    " --omit --include --loglevel --cache --userconfig --globalconfig --before"
    " --install-strategy --os --cpu --libc --script-shell --access --otp"
    " --min-release-age --depth --fetch-timeout --fetch-retries".split()
)
OTHER_SOURCE = set(
    "--index --index-url -i --pypi-url --extra-index-url --default-index --find-links -f"
    " --registry --config-file --userconfig --globalconfig".split()
)
GROUPS = ("dependencies", "devDependencies", "optionalDependencies")
OFFICIAL = {PYPI, PYPI + "/simple", NPM}
MANIFESTS = re.compile(
    r"pyproject\.toml|uv\.lock|uv\.toml|package(-lock)?\.json|shrinkwrap|\.npmrc|\.python-version"
    r"|requirements|constraints|\.in$|\.txt$",
    re.I,
)
PY_NAME = re.compile(r"^[A-Za-z0-9][\w.-]*\s*(\[[\w.,\s-]*\])?")
PY_VERSION = re.compile(r"^(===?|~=|!=|<=?|>=?)\s*[\w.*+!-]+$")
NPM_SPEC = re.compile(r"^(@[\w.~-]+/)?[\w.~-]+(@[\w.*^~<>=| +-]*)?$")


def program(word: str) -> str:
    name = re.split(r"[\\/]", word)[-1].lower()
    return re.sub(r"\.(exe|cmd|bat|ps1)$", "", name)


def looks_like_an_install(text: str) -> bool:
    names = "|".join(sorted(MANAGERS))
    return bool(
        re.search(
            rf"\b({names})\b[^\n;&|]*\b(install|add|i|ci|sync|update|upgrade|run|x|dlx)\b"
            r"|\b(npx|uvx|bunx|pipx|curl|wget|iwr|irm)\b",
            text,
            re.I,
        )
    )


def options_and_rest(
    words: list[Word], takes_value: set[str], stop_at_first: bool = False
) -> tuple[list[tuple[str, str]], list[Word]]:
    """Separate `--name value` and `--name=value` from the other words."""
    options: list[tuple[str, str]] = []
    rest: list[Word] = []
    i = 0
    while i < len(words):
        text = words[i].text
        if text == "--":
            rest.extend(words[i + 1 :])
            break
        if text.startswith("--") and "=" in text:
            name, _, value = text.partition("=")
            options.append((name, value))
        elif text.startswith("-") and len(text) > 1:
            if text in takes_value and i + 1 < len(words):
                options.append((text, words[i + 1].text))
                i += 1
            elif text[:2] in takes_value and len(text) > 2 and not text.startswith("--"):
                options.append((text[:2], text[2:]))
            elif (
                re.fullmatch(r"-[A-Za-z]{2,4}", text)
                and "-" + text[-1] in takes_value
                and i + 1 < len(words)
            ):  # -qr requirements.txt
                options += [("-" + letter, "") for letter in text[1:-1]]
                options.append(("-" + text[-1], words[i + 1].text))
                i += 1
            else:
                options.append((text, ""))
        elif re.match(r"^(\d*|&)[<>]", text):
            if re.fullmatch(r"(\d*|&)(>>?|<|>\|)", text):
                i += 1
        else:
            rest.append(words[i])
            if stop_at_first:
                rest.extend(words[i + 1 :])
                break
        i += 1
    return options, rest


def unreadable(text: str) -> str:
    return (
        f"it can't be read before it runs, because of `{text}`. Write the package"
        " names and versions out in full."
    )


def is_python_spec(text: str) -> bool:
    """`name[extra]>=1,<2; marker`, and nothing else."""
    text = text.partition(";")[0].strip()
    name = PY_NAME.match(text)
    limits = text[name.end() :].strip() if name else "?"
    return not limits or all(PY_VERSION.match(part.strip()) for part in limits.split(","))


def readable(text: str) -> str:
    if re.search(r"[$`]", text):
        raise Blocked(unreadable(text))
    return text


def check_sources(options: list[tuple[str, str]]) -> None:
    for name, value in options:
        if name in OTHER_SOURCE and value.rstrip("/") not in OFFICIAL:
            raise Blocked(
                f"`{name}` takes packages from somewhere other than PyPI or npm,"
                f" which this check can't look up. {OWNER}"
            )


class Finder:
    """Walks the commands in one line and collects what they'd install."""

    def __init__(self, folder: Path, powershell: bool = False) -> None:
        self.folder = folder
        self.powershell = powershell
        self.installs: list[Install] = []
        self.previous = folder
        self.unknown_folder = False
        self.fed = False  # xargs hands it words that aren't in the line
        self.changed = ""  # an earlier command that may change what's installed
        self.changed_manifest = ""  # one that surely does
        self.downloaded: set[str] = set()

    def read(self, text: str, depth: int = 0) -> None:
        if depth > 6:
            raise Blocked("it has commands inside commands too deep to read.")
        folders = {0: self.folder}
        level = 0
        for command in split_shell(text, self.powershell):
            if command.level < level:
                self.folder = folders[command.level]
            elif command.level > level:
                folders.update({inside: self.folder for inside in range(level, command.level)})
            level = command.level
            self.command(command, depth)

    def path(self, text: str) -> Path:
        if re.match(r"^/[a-zA-Z]/", text) and os.name == "nt":
            text = f"{text[1]}:{text[2:]}"
        readable(text)
        return Path(self.folder, os.path.expanduser(text))

    def command(self, command: Command, depth: int) -> None:
        self.fed = False
        words = self.unwrap(list(command.words))
        if words:
            self.one(command, words, depth)
            self.remember(words)

    def one(self, command: Command, words: list[Word], depth: int) -> None:
        name, rest = program(words[0].text), words[1:]
        texts = [word.text for word in rest]
        self.unread_download(command, name, rest)

        if name in {"cd", "pushd", "set-location", "push-location", "sl", "chdir"}:
            plain = [word for word in rest if not re.match(r"^(-[A-Za-z]+|/d)$", word.text)]
            if texts == ["-"]:
                self.folder, self.previous = self.previous, self.folder
            elif plain:
                self.previous = self.folder
                if plain[-1].dynamic:
                    self.unknown_folder = True
                else:
                    self.folder = self.path(plain[-1].text)
        elif name in {"popd", "pop-location"}:
            self.unknown_folder = True
        elif name in SHELLS:
            for i, text in enumerate(texts):
                if re.fullmatch(r"-[a-z]*c", text) and i + 1 < len(texts):
                    self.nested(texts[i + 1], depth)
                    return
            if command.stdin:
                self.nested(command.stdin, depth)
            elif command.piped_from:
                source = self.unwrap(list(command.piped_from.words))
                first = program(source[0].text) if source else ""
                if first in {"echo", "printf"}:
                    self.nested(" ".join(w.text for w in source[1:]), depth)
                elif first == "cat" and command.piped_from.stdin:
                    self.nested(command.piped_from.stdin, depth)
        elif self.fed and name in MANAGERS:
            raise Blocked("another command feeds it the package names.")
        elif name in POWERSHELLS | {"cmd"}:
            for i, text in enumerate(texts):
                if re.fullmatch(r"-c(ommand)?|//?[ck]", text, re.I):
                    self.nested(" ".join(texts[i + 1 :]), depth, powershell=True)
                    return
                if re.match(r"-enc|-ec$|-e$", text, re.I):
                    raise Blocked("the command inside it is encoded.")
                if re.fullmatch(r"-f(ile)?", text, re.I):
                    return
                if not text.startswith("-") and texts[i - 1].lower() not in {
                    "-executionpolicy", "-ep", "-ex", "-version", "-windowstyle", "-w",
                }:  # fmt: skip
                    self.nested(" ".join(texts[i:]), depth, powershell=True)
                    return
        elif name in {"eval", "iex", "invoke-expression"}:
            self.nested(" ".join(texts), depth)
        elif name == "find":
            for i, text in enumerate(texts):
                if text in {"-exec", "-execdir", "-ok"}:
                    ends = [n for n in range(i + 1, len(texts)) if texts[n] in {";", "+"}]
                    self.command(Command(rest[i + 1 : (ends or [len(texts)])[0]]), depth)
        elif re.fullmatch(r"python[\d.]*w?|py", name):
            self.python(command, rest, depth)
        elif re.fullmatch(r"pip[\d.]*", name):
            self.pip(rest)
        elif name == "uv":
            self.uv(command, rest, depth)
        elif name == "uvx":
            self.uvx(rest)
        elif name == "npm":
            self.npm(rest)
        elif name == "npx":
            self.npx(rest)
        elif name in OTHER_INSTALLERS:
            self.other(name, rest, depth)
        elif words[0].dynamic and any(
            t in {"install", "add", "i", "ci", "sync"} for t in texts[:3]
        ):
            raise Blocked(unreadable(words[0].text))

    def other(self, name: str, rest: list[Word], depth: int) -> None:
        """An installer this check can't look anything up for."""
        texts = [word.text for word in rest]
        plain = [i for i, text in enumerate(texts) if not text.startswith(("-", "+", ">", "2>"))]
        if name in RUNNERS and plain and texts[plain[0]] == "run":
            after = [i for i in plain[1:] if texts[i - 1] not in {"-n", "-p", "--name", "--prefix"}]
            if after:
                self.command(Command(rest[after[0] :]), depth)
            return
        if texts and texts[-1] in {"--version", "--help", "-h", "-v", "-V"}:
            return
        actions = OTHER_INSTALLERS[name]
        if name == "go" and plain and all(texts[i].startswith((".", "/")) for i in plain[1:]):
            return
        if name in {"conda", "mamba", "micromamba"} and [texts[i] for i in plain[:2]] in (
            ["env", "create"],
            ["env", "update"],
        ):
            actions = {"env"}
        # The action is the first plain word, or the one after an option's value.
        first = {texts[i].lower() for i in plain[:1]}
        first |= {texts[i].lower() for i in plain[1:3] if texts[i - 1].startswith("-") or i > 1
                  and texts[i - 2].startswith("-") and "=" not in texts[i - 2]}  # fmt: skip
        if name == "pacman":
            first = {text.lower() for text in texts}
        if actions is None or first & actions or (name == "yarn" and not plain):
            raise Blocked(
                f"this check can't look up what `{name}` installs. Use uv, pip or npm. {OWNER}"
            )

    def unread_download(self, command: Command, name: str, rest: list[Word]) -> None:
        """Stop `curl ... | sh` and its relatives."""
        message = f"it downloads a script and runs it unread. {OWNER}"
        runs = name in SHELLS | {"iex", "invoke-expression", "eval", "source", "."}
        fetches = rf"^\s*(sudo\s+)?({'|'.join(FETCHERS)})\b"
        if runs and any(re.search(fetches, part, re.I) for w in rest for part in w.inner):
            raise Blocked(message)
        if name in {"iex", "invoke-expression"} and re.search(
            rf"\b({'|'.join(FETCHERS)}|downloadstring)\b", self.whole, re.I
        ):
            raise Blocked(message)
        texts = [word.text for word in rest]
        if re.fullmatch(r"python[\d.]*|node|perl|ruby", name) or runs:
            if self.downloaded & {re.split(r"[\\/]", text)[-1] for text in texts}:
                raise Blocked(message)
            own_code = {"-m", "-c", "-e", "-p"} & set(texts)
            plain = [t for t in texts if t != "-" and not re.match(r"^(-|\d*[<>])", t)]
            if command.piped_from and not own_code and ("-s" in texts or not plain):
                source = self.unwrap(list(command.piped_from.words))
                if source and program(source[0].text) in FETCHERS:
                    raise Blocked(message)
        elif self.downloaded and name in self.downloaded:
            raise Blocked(message)

    def remember(self, words: list[Word]) -> None:
        """Note what this command may change for the ones after it."""
        name, texts = program(words[0].text), [word.text for word in words[1:]]
        line = " ".join([name, *texts])
        writes = [
            match[2] or (texts[i + 1] if i + 1 < len(texts) else "")
            for i, text in enumerate(texts)
            for match in [re.match(r"^(\d*|&)>>?\|?(.*)$", text)]
            if match
        ]
        writes = [w for w in writes if w and not re.match(r"^(&\d|/dev/null|nul$|\$null)", w, re.I)]
        if name in FETCHERS:
            names = r"-[a-z]*o|--output|--output-document|-outfile"
            outputs = [
                texts[i + 1] for i, t in enumerate(texts[:-1]) if re.fullmatch(names, t, re.I)
            ]
            urls = [t for t in texts if "://" in t] if re.search(r" -\w*O|^wget", line) else []
            writes += outputs + urls
            self.downloaded |= {re.split(r"[\\/]", place)[-1].lower() for place in writes}
            self.downloaded |= {re.split(r"[\\/]", place)[-1] for place in writes}
        action = next((t for t in texts if not t.startswith("-")), "")
        movers = {"pull", "checkout", "switch", "merge", "reset", "rebase", "stash", "clone",
                  "apply", "restore", "cherry-pick", "am", "revert"}  # fmt: skip
        editors = {"tee", "cp", "mv", "rm", "del", "touch", "copy", "move", "set-content", "ln",
                   "add-content", "out-file", "copy-item", "move-item", "remove-item", "new-item",
                   "clear-content", "perl", "sed", "truncate"}  # fmt: skip
        if name in editors:
            writes += [t for t in texts if name != "sed" or any(x.startswith("-i") for x in texts)]
        if (
            any(MANIFESTS.search(place.strip("'\"")) for place in writes)
            or (name == "git" and any(t in movers for t in texts[:3]))
            or (name == "gh" and texts[1:2] in (["checkout"], ["clone"]))
            or (name == "uv" and action in {"lock", "export", "remove", "version", "init"})
            or (name == "uv" and "compile" in texts[:3])
            or (name == "npm" and action in {"pkg", "uninstall", "remove", "rm", "version", "set"})
        ):
            self.changed_manifest = self.changed_manifest or line[:60]
        elif not (
            name in HARMLESS | editors | POWERSHELLS | FETCHERS
            or name in MANAGERS | {"git", "gh", "cmd"}
            or texts[:2] == ["-m", "venv"]
            or texts[:1] in (["--version"], ["-V"])
        ):
            self.changed = self.changed or line[:60]

    whole = ""

    def nested(self, text: str, depth: int, powershell: bool = False) -> None:
        kept = self.powershell, self.folder
        self.powershell = powershell or self.powershell
        self.read(text, depth + 1)
        self.powershell, self.folder = kept

    def unwrap(self, words: list[Word]) -> list[Word]:
        """Drop `sudo`, `env`, `time`, `VAR=value` and friends from the front."""
        while words:
            text = words[0].text
            name = program(text)
            setting = re.match(r"^(?:\$env:)?([A-Za-z_]\w*)\+?=(.*)$", text, re.S)
            if setting:
                self.setting(setting[1], setting[2])
                words = words[1:]
            elif text in {"!", "then", "do", "else", "elif", "if", "while", "until", "&"}:
                words = words[1:]
            elif name == "command" and len(words) > 1 and words[1].text in {"-v", "-V"}:
                return []
            elif name == "start-process":
                pieces = [
                    word.text.strip("'\"")
                    for word in words[1:]
                    if not word.text.startswith("-") or word.text.startswith("--")
                ]
                words = [Word(p) for text in pieces for p in re.split(r"[,\s]+", text) if p]
            elif name in {"export", "set", "$env"} and len(words) > 1:
                for word in words[1:]:
                    key, sep, value = word.text.partition("=")
                    if sep:
                        self.setting(key, value)
                return []
            elif name in {
                "sudo", "doas", "env", "time", "nohup", "exec", "command", "nice",
                "timeout", "gtimeout", "xargs", "stdbuf", "start",
                "builtin", "caffeinate", "winpty", "ionice", "setsid",
            }:  # fmt: skip
                self.fed = self.fed or name == "xargs"
                words = words[1:]
                while words and re.match(r"^(-|\d+(\.\d+)?[smhd]?$)", words[0].text):
                    lone = words[0].text in {
                        "-u",
                        "-g",
                        "-n",
                        "-I",
                        "-P",
                        "-L",
                        "-k",
                        "-s",
                        "-a",
                        "-d",
                    }
                    words = words[2 if lone and name != "command" else 1 :]
            else:
                break
        return words

    def setting(self, name: str, value: str) -> None:
        wanted = r"(PIP|UV|npm_config)_(\w*INDEX(_URL)?|\w*REGISTRY|FIND_LINKS)"
        if re.fullmatch(wanted, name, re.I) and value and value.rstrip("/") not in OFFICIAL:
            raise Blocked(
                f"`{name}` points at somewhere other than PyPI or npm, which this"
                f" check can't look up. {OWNER}"
            )

    # -- one method for each installer

    def python(self, command: Command, rest: list[Word], depth: int) -> None:
        i = 0
        while i < len(rest) and rest[i].text.startswith("-"):
            text = rest[i].text
            module = re.match(r"^-[A-Za-ln-z]*m(.*)$", text)
            if module:
                after = [Word(module[1])] if module[1] else []
                after += rest[i + 1 :]
                if after and after[0].text in {"pip", "uv", *RUNNERS, "pipx"}:
                    self.command(Command(after), depth)
                return
            if re.fullmatch(r"-[A-Za-z]*c", text) and i + 1 < len(rest):
                self.code(rest[i + 1].text)
                return
            i += 2 if text in {"-W", "-X"} else 1
        if i < len(rest) and rest[i].text.endswith("setup.py"):
            if {"install", "develop"} & {w.text for w in rest[i + 1 :]}:
                raise Blocked("`setup.py install` can't be checked. Use uv or pip.")
        if command.stdin:
            self.code(command.stdin)

    def code(self, text: str) -> None:
        starts = (
            r"\b(system|popen|Popen|run|call|check_call|check_output|getoutput|main"
            r"|exec\w*|spawn\w*)\s*\("
        )
        if re.search(
            starts + r"[^;]{0,120}?\b(pip|uv|npm|npx)\b.{0,24}?\b(install|add|sync|ci)\b",
            text,
            re.S,
        ):
            raise Blocked(
                "it installs from inside a piece of code, which can't be read"
                " first. Run the install as its own command."
            )

    def settled(self, quick: bool = False) -> None:
        """The files have to be the ones on disk now, not ones this line writes."""
        if self.unknown_folder and not quick:
            raise Blocked("it changes to a folder that can't be read before it runs.")
        changed = self.changed_manifest or ("" if quick else self.changed)
        if changed:
            raise Blocked(
                f"`{changed}` comes first in the same line and may change what gets"
                " installed. Run the install on its own, after that."
            )

    def pip(self, rest: list[Word]) -> None:
        options, words = options_and_rest(rest, PIP_VALUES)
        if not words or words[0].text not in {"install", "download", "wheel"}:
            return
        self.python_packages(options, words[1:])

    def python_packages(
        self, options: list[tuple[str, str]], words: list[Word], quick: bool = False
    ) -> None:
        names = {name for name, _ in options}
        if names & {"--help", "-h"}:
            return
        check_sources(options)
        install = Install("python", self.folder, quick=quick)
        if "--pre" in names:
            install.options.append("--pre")
        for name, value in options:
            if name in {"-r", "--requirement", "--requirements", "--with-requirements",
                        "-c", "--constraint", "--constraints"}:  # fmt: skip
                self.settled(quick)
                self.add_file(install, value)
            elif name == "--group" and not quick:
                raise Blocked("it installs a group. Use `uv sync --group` or name the packages.")
            elif name in {"-e", "--editable", "--with-editable"}:
                self.add_spec(install, value)
            elif name in {"--with", "-w"}:
                for piece in value.split(","):
                    self.add_spec(install, piece)
        for word in words:
            self.add_spec(install, word.text)
        if install.locals:
            self.settled(quick)
        if install.specs or install.files or install.locals:
            self.installs.append(install)

    def add_file(self, install: Install, value: str) -> None:
        path = self.path(value)
        if path.name == "pyproject.toml":
            install.locals.append(str(path.parent))
        else:
            install.files.append(path)

    def add_spec(self, install: Install, spec: str) -> None:
        spec = readable(spec.strip())
        if not spec:
            return
        if re.search(r"://|^git\+|\s@\s|^[\w.-]+(\[.*\])?@(git|https?|file)", spec):
            raise Blocked(
                f"`{spec}` comes from a link, not from PyPI or npm, so there's"
                f" nothing to look up. {OWNER}"
            )
        bare = re.sub(r"\[[\w,.\s-]*\]$", "", spec)
        if re.search(r"\.(whl|zip|tar|gz|tgz|bz2)$", bare, re.I):
            raise Blocked(f"`{spec}` is a file, so there's nothing to look up. {OWNER}")
        if bare.startswith(".") or "/" in bare or "\\" in bare:
            install.locals.append(bare)
        elif is_python_spec(spec):
            install.specs.append(spec)
        else:
            uv_style = re.match(r"^([A-Za-z0-9][\w.-]*(?:\[[\w,.-]*\])?)@([\w.+!-]+)$", spec)
            if not uv_style:
                raise Blocked(unreadable(spec))
            name, version = uv_style.groups()
            install.specs.append(name if version == "latest" else f"{name}=={version}")

    def uv(self, command: Command, rest: list[Word], depth: int) -> None:
        early, words = options_and_rest(rest, UV_VALUES, stop_at_first=True)
        if not words:
            return
        action, rest = words[0].text, words[1:]
        kept = self.folder
        folder = [v for n, v in early if n in {"--directory", "--project"}]
        if folder and action in {"pip", "run", "add", "sync"}:
            self.folder = self.path(folder[-1])
        check_sources(early)
        try:
            if action == "pip":
                options, words = options_and_rest(rest, UV_VALUES)
                if words and words[0].text == "install":
                    self.python_packages(options + self.editable(rest), words[1:])
                elif words and words[0].text == "sync":
                    self.settled()
                    check_sources(options)
                    found = Install("python", self.folder)
                    for word in words[1:]:
                        self.add_file(found, word.text)
                    self.installs.append(found)
            elif action == "tool":
                if rest and rest[0].text == "run":
                    self.uvx(rest[1:])
                elif rest and rest[0].text in {"install", "upgrade"}:
                    options, words = options_and_rest(rest[1:], UV_VALUES)
                    if not words and rest[0].text == "upgrade":
                        raise Blocked("it doesn't name the packages. Write their names out.")
                    self.python_packages(options, words)
            elif action == "run":
                self.uv_run(command, rest, depth)
            elif action in {"add", "sync"}:
                self.uv_project(action, rest)
        finally:
            self.folder = kept

    @staticmethod
    def editable(rest: list[Word]) -> list[tuple[str, str]]:
        # For `uv pip install`, -e takes a value. For `uv run` it doesn't exist.
        return [
            ("-e", rest[i + 1].text)
            for i, word in enumerate(rest[:-1])
            if word.text in {"-e", "--editable"}
        ]

    def uv_project(self, action: str, rest: list[Word]) -> None:
        options, words = options_and_rest(rest, UV_VALUES)
        if {n for n, _ in options} & {"--help", "-h"}:
            return
        check_sources(options)
        self.settled()
        for name, value in options:
            if name in {"--directory", "--project"}:
                self.folder = self.path(value)
        found = Install("python", self.folder)
        scripts = [v for n, v in options if n == "--script"]
        for word in words:
            self.add_spec(found, word.text)
        for name, value in options:
            if name in {"-r", "--requirement", "--requirements"}:
                self.add_file(found, value)
            elif name in {"--git", "--tag", "--branch", "--rev"}:
                raise Blocked(f"it takes a package from a git link. {OWNER}")
        if scripts:
            found.specs += [s for script in scripts for s in script_needs(self.path(script))]
            if found.specs or found.files:
                self.installs.append(found)
            return
        if found.files or found.locals:
            self.installs.append(found)
        # What else can change the versions uv picks.
        keep = {"--prerelease", "--resolution", "--upgrade-package", "-P", "--optional",
                "--group", "--upgrade", "-U", "--dev", "--bounds"}  # fmt: skip
        extra = [x for n, v in options if n in keep for x in ([n, v] if v else [n])]
        self.installs.append(
            Install("uv-project", self.folder, found.specs, action=action, options=extra)
        )

    def uv_run(self, command: Command, rest: list[Word], depth: int) -> None:
        options, words = options_and_rest(rest, UV_VALUES, stop_at_first=True)
        check_sources(options)
        for name, value in options:
            if name in {"--directory", "--project"}:
                self.folder = self.path(value)
        names = {name for name, _ in options}
        if "--offline" not in names:
            self.python_packages(options, [], quick=True)
        script = next((value for name, value in options if name in {"--script", "-s"}), "")
        if words and re.match(r"https?://", words[0].text):
            raise Blocked(f"it downloads a script and runs it unread. {OWNER}")
        if not script and words and words[0].text.endswith(".py"):
            script = words[0].text
        elif not script and len(words) > 1 and re.match(r"python", program(words[0].text)):
            script = next((w.text for w in words[1:] if w.text.endswith(".py")), "")
        needs = script_needs(self.path(script)) if script else []
        if needs:
            self.installs.append(Install("python", self.folder, needs))
        elif not names & {"--no-project", "--no-sync", "--offline"}:
            self.settled(quick=True)
            self.installs.append(Install("uv-project", self.folder, action="sync", quick=True))
        if {"-m", "--module"} & names:
            module = next(value for name, value in options if name in {"-m", "--module"})
            words = [Word("python"), Word("-m"), Word(module), *words]
        if words:
            self.command(Command(words, None, command.stdin), depth)

    def uvx(self, rest: list[Word]) -> None:
        options, words = options_and_rest(rest, UV_VALUES, stop_at_first=True)
        check_sources(options)
        source = [value for name, value in options if name == "--from"]
        if not source and not words:
            return
        install = Install("python", self.folder)
        self.add_spec(install, source[-1] if source else words[0].text)
        for name, value in options:
            if name in {"--with", "-w"}:
                for piece in value.split(","):
                    self.add_spec(install, piece)
            elif name == "--with-requirements":
                self.settled()
                self.add_file(install, value)
        self.installs.append(install)

    def npm(self, rest: list[Word]) -> None:
        early, words = options_and_rest(rest, NPM_VALUES, stop_at_first=True)
        if not words:
            return
        action = words[0].text
        if action in {"exec", "x"}:
            self.npx(words[1:])
            return
        options, names = options_and_rest(words[1:], NPM_VALUES)
        options = early + options
        if action in {"init", "create", "innit"}:
            if names:
                self.npm_specs([Word(create_name(names[0].text), names[0].dynamic)])
            return
        install = set("install i in ins inst insta instal add isnt isnta isntal isntall".split())
        clean = {"ci", "clean-install", "ic", "install-clean", "install-ci-test", "cit"}
        update = {"update", "up", "upgrade", "udpate"}
        fixes = action == "audit" and names and names[0].text == "fix"
        if not (action in install | clean | update or fixes):
            return
        if {n for n, _ in options} & {"--help", "-h"}:
            return
        check_sources(options)
        kept = self.folder
        for name, value in options:
            if name in {"--prefix", "-C"}:
                self.folder = self.path(value)
        try:
            everywhere = {"-g", "--global"} & {n for n, _ in options}
            if everywhere:
                if not names:
                    raise Blocked("it doesn't name the packages. Write their names out.")
                self.npm_specs(names)
                return
            self.settled()
            specs = [self.npm_spec(word) for word in names if not fixes]
            verb = "audit" if fixes else "update" if action in update else "install"
            verb = "ci" if action in clean else verb
            self.installs.append(
                Install(
                    "npm-project", self.folder,
                    [] if verb == "update" else [s for s in specs if s],
                    action=verb,
                    options=[n for n, _ in options if n in {"--legacy-peer-deps", "--force", "-f"}],
                )
            )  # fmt: skip
        finally:
            self.folder = kept

    def npm_spec(self, word: Word) -> str:
        text = word.text
        readable(text)
        if re.search(r"://|^(git|github|gitlab|bitbucket|gist)[:@]", text) or re.search(
            r"@(git|https?|github|file|npm):", text
        ):
            raise Blocked(
                f"`{text}` comes from a link or another name, so there's nothing"
                f" sure to look up. {OWNER}"
            )
        if text.endswith((".tgz", ".tar.gz", ".tar")):
            raise Blocked(f"`{text}` is a file, so there's nothing to look up. {OWNER}")
        if text.startswith((".", "/", "~")) or "\\" in text:
            raise Blocked(f"`{text}` is a folder, which this check can't look up. {OWNER}")
        if not NPM_SPEC.match(text):
            raise Blocked(f"`{text}` isn't a plain npm package name. {OWNER}")
        return text

    def npm_specs(self, words: list[Word]) -> None:
        specs = [self.npm_spec(word) for word in words]
        if specs:
            self.installs.append(Install("npm", self.folder, specs))

    def npx(self, rest: list[Word]) -> None:
        options, words = options_and_rest(rest, NPM_VALUES, stop_at_first=True)
        check_sources(options)
        packages = [Word(v) for n, v in options if n in {"--package", "-p"}]
        if packages:
            self.npm_specs(packages)
            return
        if not words:
            return
        # A tool the project already has runs from there and downloads nothing.
        name = words[0].text
        for folder in [self.folder, *self.folder.parents]:
            if "@" not in name and (folder / "node_modules" / ".bin" / name).exists():
                return
        self.npm_specs(words[:1])


def create_name(spec: str) -> str:
    """`npm create vite@latest` runs the package `create-vite`."""
    scope, _, name = spec.rpartition("/")
    if spec.startswith("@") and not scope:
        return spec + "/create"
    return f"{scope}/create-{name}" if scope else f"create-{name}"


def script_needs(path: Path) -> list[str]:
    """The packages a single-file script lists in its own `# /// script` block."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    block = re.search(r"^# /// script\s*$(.*?)^# ///\s*$", text, re.M | re.S)
    if not block:
        return []
    body = re.sub(r"^# ?", "", block[1], flags=re.M)
    if re.search(r"index|\[tool\.uv\.sources", body):
        raise Blocked(f"`{path.name}` takes packages from another place. {OWNER}")
    listed = re.search(r"^dependencies\s*=\s*\[(.*?)\]\s*$", body, re.M | re.S)
    return [a or b for a, b in re.findall(r'"([^"]+)"|\'([^\']+)\'', listed[1])] if listed else []


# ------------------------------------------------- working out what comes along


@dataclass(frozen=True)
class Package:
    system: str  # pypi or npm
    name: str
    version: str


def clean_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def spec_name(spec: str) -> str:
    return clean_name(re.split(r"[\[=<>!~;@\s]", spec.strip())[0])


def run_tool(arguments: list[str], folder: Path, fine: tuple[int, ...] = (0,)) -> str:
    """Run uv, pip or npm in a scratch folder. None of these run package code."""
    keep = {
        key: value
        for key, value in os.environ.items()
        if not re.match(r"(UV|PIP|npm_config|VIRTUAL_ENV|CONDA)", key, re.I)
        or re.search(r"proxy|cert|cafile|cache|tls|userconfig", key, re.I)
    }
    keep.update(UV_NO_PROGRESS="1", NO_COLOR="1", UV_PYTHON_DOWNLOADS="never")
    keep.update(UV_HTTP_TIMEOUT="15", UV_HTTP_RETRIES="1", GIT_TERMINAL_PROMPT="0")
    try:
        done = subprocess.run(  # noqa: S603 - fixed commands, no shell
            arguments, cwd=folder, env=keep, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=TOOL_TIMEOUT,
            stdin=subprocess.DEVNULL, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        raise Blocked("working out what it would install took too long.") from None
    except OSError as error:
        raise Blocked(f"`{arguments[0]}` couldn't be started: {error}.") from None
    if done.returncode not in fine:
        reason = explain(done.stderr or done.stdout)
        raise (Offline if reason == OFFLINE else Blocked)(reason)
    return done.stdout


def explain(message: str) -> str:
    """Turn a resolver's error into one reason."""
    text = re.sub(r"\s+", " ", message).strip()
    if re.search(
        r"dns error|ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ETIMEDOUT|timed out"
        r"|error sending request|Failed to fetch|Failed to establish|Max retries exceeded"
        r"|tunneling socket|ProxyError|network request to", text,
    ):  # fmt: skip
        return OFFLINE
    if re.search(r"E404|not found in the package registry|No matching distribution", text):
        found = re.search(r"([\w@/.-]+) was not found|for ([\w@/.-]+)|'([^']+)' is not in", text)
        name = next((g for g in found.groups() if g), "a package") if found else "a package"
        return f"`{name}` isn't on the package registry. The name may be made up or misspelled."
    if re.search(r"building source distributions is disabled|no usable wheels|--no-build", text):
        return (
            "one of the packages has to be built on this machine, which runs its"
            f" code before anything can be checked. {OWNER}"
            f" The installer said: {text[-300:]}"
        )
    return f"the packages can't all be found or don't fit together: {text[-400:]}"


OFFLINE = (
    "PyPI or npm couldn't be reached, so nothing could be looked up. Installs wait"
    " until it's back. Commands that install nothing still run. For `uv run`, add"
    " --no-sync, or --offline with --no-project, to use what's already on this machine."
)


def find_tool(name: str) -> str | None:
    """Find a program on PATH, never one that a project's own folder supplies."""
    here = Path.cwd().resolve()
    endings = (".exe", ".cmd") if os.name == "nt" else ("",)
    for place in os.environ.get("PATH", "").split(os.pathsep):
        folder = Path(place)
        real = folder.resolve()
        if not place or not folder.is_absolute() or here in [real, *real.parents]:
            continue
        for ending in endings:
            if os.access(folder / (name + ending), os.X_OK):
                return str(folder / (name + ending))
    return None


def config_text(path: str | Path | None) -> str:
    try:
        return Path(path).expanduser().read_text(encoding="utf-8-sig") if path else ""
    except (OSError, UnicodeDecodeError):
        return ""


def check_settings(install: Install) -> None:
    """Refuse if a settings file sends the installer somewhere else."""
    env = os.environ
    roaming = env.get("APPDATA", "~/.config")
    above = [install.folder, *install.folder.parents]
    if install.kind.startswith("npm"):
        files = [env.get("NPM_CONFIG_USERCONFIG") or env.get("npm_config_userconfig") or "~/.npmrc"]
        files += [folder / ".npmrc" for folder in above]
    else:
        files = [env.get("PIP_CONFIG_FILE"), "~/.pip/pip.conf", "~/.config/pip/pip.conf"]
        files += ["/etc/pip.conf", f"{roaming}/pip/pip.ini", "~/pip/pip.ini"]
        files += [f"{roaming}/uv/uv.toml", "~/.config/uv/uv.toml"]
        files += [folder / ".venv" / name for folder in above for name in ("pip.conf", "pip.ini")]
        files += [folder / name for folder in above for name in ("uv.toml", "pyproject.toml")]
    setting = r"^\s*(?:(?:extra-)?index-url|find-links|(?:@[\w.~-]+:)?registry|url)\s*=\s*(.+)$"
    for path in files:
        for value in re.findall(setting, config_text(path), re.M):
            places = re.findall(r"[^\s\"'\[\],]+", value.split(" #")[0])
            if any(place.rstrip("/") not in OFFICIAL for place in places):
                raise Blocked(f"`{Path(path).name}` takes packages from another place. {OWNER}")


def locked_python(text: str) -> tuple[set[Package], list[str]]:
    """Read a uv.lock: the packages from PyPI, and anything from elsewhere."""
    packages, elsewhere = set(), []
    for block in re.split(r"^\[\[package\]\]\s*$", text, flags=re.M)[1:]:
        name = re.search(r'^name = "([^"]+)"', block, re.M)
        version = re.search(r'^version = "([^"]+)"', block, re.M)
        source = re.search(r"^source = \{ (\w+) = \"([^\"]*)\"", block, re.M)
        if not name or not source:
            continue
        kind, place = source.groups()
        if kind in {"editable", "virtual", "directory"}:
            continue
        links = re.findall(r'url = "([^"]+)"', block)
        if (
            kind == "registry"
            and place.rstrip("/") == PYPI + "/simple"
            and version
            and all(
                u.startswith("https://files.pythonhosted.org/")
                and clean_name(u.rpartition("/")[2]).startswith(clean_name(name[1]) + "-")
                for u in links
            )
        ):
            packages.add(Package("pypi", clean_name(name[1]), version[1]))
        else:
            elsewhere.append(name[1])
    return packages, elsewhere


def locked_npm(text: str) -> tuple[set[Package], list[str]]:
    packages, elsewhere = set(), []
    for path, entry in (json.loads(text).get("packages") or {}).items():
        if "node_modules/" not in path or entry.get("link"):
            continue
        name = entry.get("name") or path.rpartition("node_modules/")[2]
        source = entry.get("resolved", f"{NPM}/{name}/-/")
        if source.startswith(f"{NPM}/{name}/-/") and entry.get("version"):
            packages.add(Package("npm", name, entry["version"]))
        else:
            elsewhere.append(name)
    return packages, elsewhere


def resolve_python(install: Install) -> set[Package]:
    """Everything the asked-for Python packages bring in, by asking uv or pip."""
    lines = list(install.specs)
    for path in install.files:
        lines += read_requirements(path)
    version = venv_version(install.folder)
    with tempfile.TemporaryDirectory(prefix="install-check-") as scratch:
        folder = Path(scratch)
        for number, local in enumerate(install.locals):
            project = Path(install.folder, local) / "pyproject.toml"
            if not project.is_file():
                raise Blocked(f"`{local}` has no pyproject.toml, so its packages can't be read.")
            copied = folder / f"local{number}"
            copied.mkdir()
            text = project.read_text(encoding="utf-8")
            (copied / "pyproject.toml").write_text(plain_version(text), encoding="utf-8")
        wanted = folder / "wanted.in"
        wanted.write_text("\n".join(lines) + "\n", encoding="utf-8")
        uv = find_tool("uv")
        if uv:
            inputs = [str(wanted)] if lines else []
            inputs += [str(p) for p in sorted(folder.glob("local*/pyproject.toml"))]
            command = [uv, "pip", "compile", "--no-config", "--no-header", "--no-annotate",
                       "--no-build", "--quiet", "--default-index", PYPI + "/simple"]  # fmt: skip
            command += ["--python-version", version] if version else []
            command += ["--prerelease", "allow"] if install.options else []
            command += ["--all-extras"] if install.locals else []
            text = run_tool([*command, *inputs], folder)
            pairs = re.findall(r"^([\w.-]+)(?:\[[^\]]*\])?==([^\s;\\]+)", text, re.M)
        else:
            if install.locals:
                raise Blocked("uv is needed to check a local project, and it isn't here.")
            report = folder / "report.json"
            certificate = [x for c in [os.environ.get("PIP_CERT")] if c for x in ("--cert", c)]
            command = [sys.executable, "-m", "pip", "install", "--dry-run", "--quiet",
                       "--ignore-installed", "--only-binary", ":all:", "--isolated",
                       "--disable-pip-version-check", "--index-url", PYPI + "/simple",
                       "--retries", "1", "--timeout", "15", *certificate,
                       "--report", str(report), "-r", str(wanted)]  # fmt: skip
            run_tool(command, folder)
            found = json.loads(report.read_text(encoding="utf-8"))["install"]
            pairs = [(p["metadata"]["name"], p["metadata"]["version"]) for p in found]
    return {Package("pypi", clean_name(name), number) for name, number in pairs}


def read_requirements(path: Path, seen: frozenset[Path] = frozenset()) -> list[str]:
    path = path.resolve()
    if path in seen:
        return []
    try:
        data = path.read_bytes()
        wide = data[:2] in (b"\xff\xfe", b"\xfe\xff")  # Windows PowerShell's `>`
        text = data.decode("utf-16" if wide else "utf-8-sig")
    except (OSError, UnicodeDecodeError):
        raise Blocked(f"`{path.name}` can't be read.") from None
    lines = []
    for raw in re.sub(r"\\\r?\n", " ", text).splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        line = re.sub(r"\s+--hash[=\s]\S+", "", line)
        if not line:
            continue
        included = re.match(r"(?:-r|--requirement|-c|--constraint)[\s=]*(.+)$", line)
        if included:
            lines += read_requirements(path.parent / included[1], seen | {path})
        elif re.match(r"(-i|--index-url|--extra-index-url|-f|--find-links)(?![\w-])", line):
            if line.split()[-1].split("=")[-1].rstrip("/") not in OFFICIAL:
                raise Blocked(f"`{path.name}` takes packages from another place. {OWNER}")
        elif re.search(r"://|^-e|^\.|^/|\s@\s", line):
            raise Blocked(f"`{path.name}` has a line that isn't from PyPI: `{line}`. {OWNER}")
        elif not line.startswith("-"):
            lines.append(line)
    return lines


def venv_version(folder: Path) -> str:
    for parent in [folder, *folder.parents]:
        try:
            text = (parent / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8")
        except OSError:
            continue
        found = re.search(r"^version(?:_info)?\s*=\s*(\d+\.\d+)", text, re.M)
        return found[1] if found else ""
    return f"{sys.version_info[0]}.{sys.version_info[1]}"


def plain_version(text: str) -> str:
    """Swap a version that a build tool would work out for a fixed one."""
    found = re.search(r"^dynamic\s*=\s*\[([^\]]*)\]", text, re.M)
    if not found or "version" not in found[1]:
        return text
    rest = [n for n in re.findall(r"[\w-]+", found[1]) if n != "version"]
    line = f'version = "0"\ndynamic = {json.dumps(rest)}'
    return text[: found.start()] + line + text[found.end() :]


def nearest(folder: Path, name: str) -> Path | None:
    for parent in [folder, *folder.parents]:
        if (parent / name).is_file():
            return parent
    return None


def resolve_uv_project(install: Install, project: Path) -> tuple[set[Package], list[str]]:
    with tempfile.TemporaryDirectory(prefix="install-check-") as scratch:
        folder = Path(scratch)
        text = (project / "pyproject.toml").read_text(encoding="utf-8")
        (folder / "pyproject.toml").write_text(plain_version(text), encoding="utf-8")
        for name in ("uv.lock", "uv.toml"):
            if (project / name).is_file():
                shutil.copyfile(project / name, folder / name)
        members = re.search(
            r"^\[tool\.uv\.workspace\].*?^members\s*=\s*\[([^\]]*)\]", text, re.M | re.S
        )
        for pattern in re.findall(r"[\"']([^\"']+)[\"']", members[1]) if members else []:
            for found in project.glob(pattern.rstrip("/") + "/pyproject.toml"):
                copied = folder / found.relative_to(project)
                copied.parent.mkdir(parents=True, exist_ok=True)
                body = plain_version(found.read_text(encoding="utf-8"))
                copied.write_text(body, encoding="utf-8")
        uv = find_tool("uv")
        if not uv:
            raise Blocked("uv isn't here, so the project's packages can't be worked out.")
        if install.action == "add" and install.specs:
            run_tool([uv, "add", "--quiet", "--no-sync", "--no-build", *install.options,
                      "--", *install.specs], folder)  # fmt: skip
        else:
            upgrade = [o for o in install.options if o in {"--upgrade", "-U"}]
            run_tool([uv, "lock", "--quiet", "--no-build", *upgrade], folder)
        return locked_python((folder / "uv.lock").read_text(encoding="utf-8"))


def npm_command() -> list[str]:
    npm, node = find_tool("npm"), find_tool("node")
    if npm and node and os.name == "nt":
        # npm.cmd would go through cmd.exe, so start the script behind it.
        for program_file in (npm, node):
            script = Path(program_file).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
            if script.is_file():
                return [node, str(script)]
    if not npm or os.name == "nt":
        raise Blocked("npm isn't here, so its packages can't be worked out.")
    return [npm]


def resolve_npm(install: Install, project: Path | None) -> tuple[set[Package], list[str]]:
    with tempfile.TemporaryDirectory(prefix="install-check-") as scratch:
        folder = Path(scratch)
        manifest = {"name": "install-check", "version": "0.0.0", "private": True}
        if project and install.action == "ci":  # it installs the lock as it stands
            names = ("npm-shrinkwrap.json", "package-lock.json")
            lock = next((project / name for name in names if (project / name).is_file()), None)
            if lock is None:
                raise Blocked("there's no package-lock.json here, so `npm ci` can't work.")
            return locked_npm(lock.read_text(encoding="utf-8-sig"))
        settings = [f"registry={NPM}/", "fetch-retries=1", "fetch-timeout=15000"]
        settings += ["fetch-retry-mintimeout=1000", "fetch-retry-maxtimeout=2000"]
        if "--legacy-peer-deps" in install.options:
            settings.append("legacy-peer-deps=true")
        if {"--force", "-f"} & set(install.options):
            settings.append("force=true")
        if project:
            manifest = json.loads((project / "package.json").read_text(encoding="utf-8-sig"))
            for name in ("package-lock.json", "npm-shrinkwrap.json"):
                if (project / name).is_file():
                    shutil.copyfile(project / name, folder / name)
            if (project / ".npmrc").is_file():
                for line in (project / ".npmrc").read_text(encoding="utf-8").splitlines():
                    key, _, value = (part.strip() for part in line.partition("="))
                    if key in {"legacy-peer-deps", "strict-peer-deps", "save-exact"}:
                        settings.append(f"{key}={value}")
        if manifest.get("workspaces"):
            raise Blocked(f"npm workspaces can't be checked yet. {OWNER}")
        wanted = manifest.setdefault("dependencies", {})
        for spec in install.specs:
            name, _, version = spec[1:].partition("@")
            name = spec[0] + name
            groups = [manifest.get(g, {}) for g in GROUPS]
            if not version and any(name in group for group in groups):
                continue  # npm keeps the range that package.json already has
            for group in ("devDependencies", "optionalDependencies", "peerDependencies"):
                if version or group != "peerDependencies":
                    manifest.get(group, {}).pop(name, None)
            wanted[name] = version or "latest"
        manifest.pop("scripts", None)
        (folder / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        (folder / ".npmrc").write_text("\n".join(settings) + "\n", encoding="utf-8")
        verb = {"audit": ["audit", "fix"]}.get(install.action, [install.action])
        fixing = verb[0] == "audit"  # it answers 1 when some problems have no fix
        safely = ["--package-lock-only", "--ignore-scripts", "--no-fund"]
        safely += [] if fixing else ["--no-audit"]
        run_tool([*npm_command(), *verb, *safely], folder, (0, 1) if fixing else (0,))
        locks = [folder / name for name in ("npm-shrinkwrap.json", "package-lock.json")]
        lock = next((path for path in locks if path.is_file()), None)
        if lock is None:
            if any(manifest.get(group) for group in GROUPS):
                raise Blocked("npm didn't say what it would install.")
            return set(), []
        return locked_npm(lock.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- looking it up


def fetch(url: str, body: object = None, accept: str = "application/json"):
    """Get JSON. None means the registry answered that it doesn't exist."""
    data = None if body is None else json.dumps(body).encode()
    headers = {"Accept": accept, "Content-Type": "application/json",
               "User-Agent": "install-check/" + VERSION}  # fmt: skip
    problem: Exception | None = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, data, headers)  # noqa: S310
            with urllib.request.urlopen(request, timeout=WEB_TIMEOUT) as answer:  # noqa: S310
                return json.load(answer)
        except urllib.error.HTTPError as error:
            if error.code in {404, 410}:
                return None
            problem = error
        except (OSError, ValueError) as error:
            problem = error
        time.sleep(0.4 * attempt)
    raise Offline(OFFLINE) from problem


@dataclass
class Finding:
    package: Package
    kind: str  # malware, missing, new, known, critical
    text: str


def look_up_pypi(package: Package, days: int) -> list[Finding]:
    name = urllib.parse.quote(package.name)
    listing = fetch(f"{PYPI}/simple/{name}/", accept="application/vnd.pypi.simple.v1+json")
    if listing is None:
        return [Finding(package, "missing", "isn't on PyPI")]
    status = (listing.get("project-status") or {}).get("status", "active")
    if status == "quarantined":
        return [Finding(package, "malware", "PyPI has locked it as suspected malware")]
    number = urllib.parse.quote(package.version)
    details = fetch(f"{PYPI}/pypi/{name}/{number}/json")
    if details is None:
        return [
            Finding(package, "missing", "that version isn't on PyPI. It may have been taken down")
        ]
    findings = []
    if days:
        dates = [f["upload-time"] for f in listing.get("files", []) if f.get("upload-time")]
        findings += age(package, min(dates, default=""), days)
    known, fixes, seen = [], [], set()
    for problem in details.get("vulnerabilities") or []:
        names = {problem["id"], *problem.get("aliases", [])}
        if problem.get("withdrawn") or names & seen:
            continue
        seen |= names
        if problem["id"].startswith("MAL-"):
            return [Finding(package, "malware", f"listed as malware ({problem['id']})")]
        known.append(next((n for n in sorted(names) if n.startswith("CVE")), problem["id"]))
        fixes += problem.get("fixed_in") or ["none yet"]
    if known:
        latest = sorted(set(fixes), key=version_key)[-1]
        findings.append(Finding(package, "known", f"{listed(known)}; fixed in {latest}"))
    return findings


def version_key(text: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", text)] or [10**9]


def listed(items: list[str], most: int = 3) -> str:
    extra = len(items) - most
    return ", ".join(items[:most]) + (f" and {extra} more" if extra > 0 else "")


def age(package: Package, first: str, limit: int) -> list[Finding]:
    if not first:
        return []
    born = datetime.fromisoformat(re.sub(r"(\.\d+)?Z$", "+00:00", first))
    days = (datetime.now(timezone.utc) - born).days  # noqa: UP017 - Python 3.9
    if days >= limit:
        return []
    return [Finding(package, "new", f"is a brand-new package, first published {days} days ago")]


def look_up_npm(packages: set[Package], limits: dict[str, int]) -> list[Finding]:
    findings: list[Finding] = []
    if not packages:
        return findings
    versions: dict[str, list[str]] = {}
    for package in sorted(packages, key=lambda p: (p.name, p.version)):
        versions.setdefault(package.name, []).append(package.version)
        if package.version.endswith("-security"):
            findings.append(Finding(package, "malware", "npm removed it and holds the name"))
    names = list(versions)
    for at in range(0, len(names), 400):
        part = {name: versions[name] for name in names[at : at + 400]}
        answer = fetch(f"{NPM}/-/npm/v1/security/advisories/bulk", part)
        if not isinstance(answer, dict):
            raise Offline(OFFLINE)
        for name, problems in answer.items():
            package = Package("npm", name, "/".join(versions.get(name, [])))
            for problem in problems:
                link = str(problem.get("url", "")).rpartition("/")[2]
                title = f"{problem.get('title', 'known problem')} ({link})"
                bad = "CWE-506" in problem.get("cwe", []) or re.search(
                    r"malicious|malware", title, re.I
                )
                level = problem.get("severity")
                kind = "malware" if bad else "critical" if level == "critical" else "known"
                findings.append(Finding(package, kind, title))

    def first_seen(name: str) -> list[Finding]:
        package = Package("npm", name, versions[name][0])
        details = fetch(f"{NPM}/{urllib.parse.quote(name, safe='@')}")
        if details is None:
            return [Finding(package, "missing", "isn't on npm")]
        return age(package, details.get("time", {}).get("created", ""), limits[name])

    with ThreadPoolExecutor(16) as pool:
        for answer in pool.map(first_seen, sorted(set(limits) & set(versions))):
            findings += answer
    return findings


def look_up(packages: set[Package], asked: set[str], known: set[str]) -> list[Finding]:
    """Look everything up. `known` names are on the main branch, so aren't new here."""
    limits = {
        p.name: NEW_PACKAGE_DAYS if p.name in asked else NEW_DEPENDENCY_DAYS
        for p in packages
        if p.name in asked or p.name not in known
    }
    python = sorted((p for p in packages if p.system == "pypi"), key=lambda p: p.name)
    with ThreadPoolExecutor(16) as pool:
        answers = list(pool.map(lambda p: look_up_pypi(p, limits.get(p.name, 0)), python))
    findings = [finding for answer in answers for finding in answer]
    return findings + look_up_npm({p for p in packages if p.system == "npm"}, limits)


# ----------------------------------------------------------------- the decision


def decide(
    findings: list[Finding],
    asked: set[str],
    elsewhere: list[str],
    already: set[Package] = frozenset(),
) -> str:
    """Raise Blocked, or return a note about smaller problems.

    `asked` holds the packages someone is adding. `already` holds the ones on the
    main branch: their old problems aren't this command's, unless it's malware.
    """
    merged = {(package.name, package.version) for package in already}
    stops, notes = [], []
    if elsewhere:
        stops.append(f"{listed(elsewhere)} doesn't come from PyPI or npm")
    for finding in findings:
        package = finding.package
        line = f"{package.name} {package.version}: {finding.text}"
        always = finding.kind in {"malware", "missing", "new"}
        if always or (package.name in asked and finding.kind in {"known", "critical"}):
            stops.append(line)
        elif all((package.name, version) in merged for version in package.version.split("/")):
            continue
        elif finding.kind == "critical":
            stops.append(line)
        else:
            notes.append(line)
    if stops:
        if any(f.kind in {"malware", "new"} for f in findings):
            advice = "Don't look for a way around it. Tell the owner."
        else:
            advice = f"Pick a fixed version or another package. {OWNER}"
        raise Blocked("; ".join(stops[:6]) + ". " + advice)
    if not notes:
        return ""
    return (
        f"{len(notes)} known problem{'s' if len(notes) > 1 else ''} in packages that"
        f" come along: {listed(notes, 5)}."
    )


def git(folder: Path, *arguments: str) -> str | None:
    try:
        done = subprocess.run(  # noqa: S603
            [find_tool("git") or "", "-C", str(folder), *arguments], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if not done.returncode else None


def approved(project: Path, name: str, merged: bool = False) -> str | None:
    """A file as it stands on the main branch, which the owner merged.

    Without a main branch from GitHub, the last commit stands in for it, unless
    `merged` asks for the real thing.
    """
    branches = ["origin/HEAD", "origin/main", "origin/master"]
    for branch in branches + ([] if merged else ["main", "master", "HEAD"]):
        text = git(project, "show", f"{branch}:./{name}")
        if text is not None:
            return text
    return None


def same_text(path: Path, other: str | None) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return other is None
    return other is not None and text.split() == other.split()


def direct(kind: str, text: str | None) -> dict[tuple[str, str], str]:
    """What a project lists itself: each line with its name."""
    if kind == "npm-project":
        manifest = json.loads(text or "{}")
        return {(n, v): n for group in GROUPS for n, v in manifest.get(group, {}).items()}
    if kind == "uv-project":
        found = re.findall(r'"([^"\n]+)"|\'([^\'\n]+)\'', text or "")
        lines = [a or b for a, b in found]
    else:
        lines = [line.split(" #")[0].strip() for line in (text or "").splitlines()]
    return {(spec_name(line), line): spec_name(line) for line in lines if line}


def cache_file(install: Install, folder: Path) -> Path | None:
    digest = hashlib.sha256()
    parts = [VERSION, install.kind, install.action, *install.specs, *install.options, "|"]
    digest.update("\0".join(parts).encode())
    files = (
        "pyproject.toml uv.lock uv.toml package.json package-lock.json npm-shrinkwrap.json .npmrc"
    )
    watched = [folder / name for name in files.split()]
    watched += [Path(folder, local) / "pyproject.toml" for local in install.locals]
    try:
        if install.kind.endswith("project") or install.locals:
            for path in watched:
                digest.update(path.read_bytes() if path.is_file() else b"-")
        for path in install.files:
            digest.update("\n".join(read_requirements(path)).encode())
        names = ("pyproject.toml", "package.json", "uv.lock", "package-lock.json")
        for place in [(folder, n) for n in names if install.kind.endswith("project")] + [
            (path.resolve().parent, path.name) for path in install.files
        ]:
            digest.update((approved(*place) or "-").encode())
        digest.update(venv_version(install.folder).encode())
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.cache")
        place = Path(base) / "install-check"
        place.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return place / digest.hexdigest()


def check(install: Install) -> str:
    """Check one install. Returns a note, or raises Blocked."""
    folder: Path | None = install.folder
    if install.kind == "uv-project":
        folder = nearest(install.folder, "pyproject.toml")
        if folder is None:
            if install.quick:
                return ""
            raise Blocked("there's no pyproject.toml here to install from.")
        if install.quick:
            text = (folder / "pyproject.toml").read_text(encoding="utf-8")
            if not re.search(r"^\s*\[(project|dependency-groups|tool\.uv)\b", text, re.M):
                return ""
            # Ordinary test runs: the owner already merged exactly these packages.
            if (folder / "uv.lock").is_file() and all(
                same_text(folder / n, approved(folder, n, merged=True))
                for n in ("pyproject.toml", "uv.lock")
            ):
                return ""
    elif install.kind == "npm-project":
        folder = nearest(install.folder, "package.json")
        if folder is None and not install.specs:
            raise Blocked("there's no package.json here to install from.")
    check_settings(install)
    remembered = cache_file(install, folder or install.folder)
    try:
        if remembered and time.time() - remembered.stat().st_mtime < CACHE_SECONDS:
            return remembered.read_text(encoding="utf-8")
    except OSError:
        pass

    elsewhere: list[str] = []
    already: set[Package] = set()
    places: list[str] = []
    asked = {spec_name(spec) if "py" in install.kind or install.kind == "uv-project"
             else re.sub(r"(?<=.)@.*$", "", spec) for spec in install.specs}  # fmt: skip
    if install.kind == "python":
        packages = resolve_python(install)
        for path in install.files:
            old = direct("python", approved(path.resolve().parent, path.name))
            now = direct("python", "\n".join(read_requirements(path)))
            asked |= {name for line, name in now.items() if line not in old}
        known: set[str] = set()
    else:
        manifest, lock = "pyproject.toml", "uv.lock"
        if install.kind == "uv-project" and folder:
            packages, elsewhere = resolve_uv_project(install, folder)
            already, places = locked_python(approved(folder, lock) or "")
        else:
            manifest, lock = "package.json", "package-lock.json"
            inside = folder if install.kind == "npm-project" else None
            packages, elsewhere = resolve_npm(install, inside)
            if inside:
                already, places = locked_npm(approved(inside, lock) or "{}")
        if folder and install.kind.endswith("project"):
            old = direct(install.kind, approved(folder, manifest))
            now = direct(install.kind, (folder / manifest).read_text(encoding="utf-8-sig"))
            asked |= {name for line, name in now.items() if line not in old}
        known = {package.name for package in already}
    if not asked and not already:
        already = packages  # the owner merged this list, so only malware matters
    elsewhere = [name for name in elsewhere if name not in places]
    findings = look_up(packages, asked, known)
    note = decide(findings, asked, elsewhere, already)
    if remembered:
        try:
            remembered.write_text(note, encoding="utf-8")
        except OSError:
            pass
    return note


def merged_files(install: Install) -> bool:
    if install.kind == "uv-project" or install.locals:
        return False
    return all(same_text(p, approved(p.resolve().parent, p.name)) for p in install.files)


def review(command: str, folder: Path, powershell: bool = False) -> str:
    finder = Finder(folder, powershell)
    finder.whole = command
    finder.read(command)
    if finder.installs:
        for name, value in os.environ.items():
            finder.setting(name, value)
    notes = []
    for install in finder.installs:
        try:
            notes.append(check(install))
        except Offline:
            # A test run on files the owner merged downloads nothing new offline.
            if not (install.quick and not install.specs and merged_files(install)):
                raise
    return " ".join(dict.fromkeys(note for note in notes if note))


def main() -> int:
    antigravity = "--antigravity" in sys.argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    note = reason = command = ""
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
        if antigravity:
            values = (event.get("toolCall") or {}).get("args") or {}
            command = values.get("CommandLine", "")
            folder = values.get("Cwd") or event.get("cwd") or os.getcwd()
            powershell = os.name == "nt"
        else:
            command = (event.get("tool_input") or {}).get("command", "")
            folder = event.get("cwd") or os.getcwd()
            powershell = event.get("tool_name") == "PowerShell"
        note = review(str(command), Path(folder), powershell)
    except Blocked as blocked:
        reason = str(blocked)
    except Exception as error:  # noqa: BLE001 - anything unexpected must stop an install
        if not command or looks_like_an_install(str(command)):
            reason = f"the check itself failed ({type(error).__name__}: {error}). Tell the owner."
    if reason:
        reason = f"Install check stopped this command: {reason} Nothing was run."
    if antigravity:
        print(
            json.dumps({"decision": "deny", "reason": reason} if reason else {"decision": "allow"})
        )
        return 0
    answer = {}
    if reason:
        answer = {"permissionDecision": "deny", "permissionDecisionReason": reason}
    elif note:
        note = f"Install check: {note} Mention this in the pull request."
        answer = {"additionalContext": note}
    if answer:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **answer}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
