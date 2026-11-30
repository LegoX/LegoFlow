#!/usr/bin/env python3
"""What a replay does with a shell command of a finished trial: run it again, or skip it.

The replay of a trial (`replay_agent.py`) applies the agent's file edits again and runs the shell commands that
may have changed the work. A command that can only read, test or build is skipped: it changes nothing an edit
depends on, and the task's tests build what they need themselves. A command the rules below cannot place is run,
so that an error falls on the side of replaying too much: what it then changes shows when the replay's last
state is compared with the agent's recorded patch.

A command left running with `&` is run too and left running, as the agent left it; with `&` a shell leaves
running every command joined to it by `&&`, `||` or `|` since the previous `;`, so all of them are judged.

The scaffold starts every command where the agent started: a `cd` reaches the command it is in and nothing
after it. A replay runs each command from that starting directory and tracks none.
"""
from __future__ import annotations

import posixpath
import re
import shlex

# Where a command may write without changing anything an edit depends on: logs, scratch notes, caches
SCRATCH = re.compile(r"^/(?:tmp|var|run|dev|logs)(?:/|$)|^/root/\.(?:cache|m2|npm|cargo|gradle|local)(?:/|$)|\.log$")
READ_ONLY = frozenset("""basename bc cat cd column comm cmp cut date df diff dirname du echo env expr false file
    fmt fold free grep egrep fgrep head hexdump hostname id join jq less ll ls md5sum more nl od paste printenv
    printf pwd readlink realpath rev seq sha1sum sha256sum shasum shuf sleep sort stat strings tac tail test true
    read tree uname uniq uptime wc which whereis whoami yes [ """.split())
BUILD_OR_TEST = frozenset("""pytest py.test tox nox coverage unittest nose2 make cmake ninja meson mvn mvnd gradle
    gradlew bazel buck sbt ant jest mocha vitest karma jasmine phpunit rspec ctest valgrind checkstyle cppcheck
    shellcheck mypy pyright flake8 pylint tsc webpack esbuild rollup vite swc babel javac gcc g++ cc c++ clang
    clang++ nvcc rustc""".split())
TEST_RUNNERS = frozenset("""pytest py.test jest vitest mocha npm yarn pnpm bun npx cargo go""".split())
KEYWORDS = frozenset("""do done then fi if elif else while until ! { } time in""".split())   # of the shell's grammar, not commands
# An installer, a builder or a download changes state outside the work tree, which no comparison of the work can see
UNSEEN = frozenset("""pip pip3 uv apt apt-get dnf yum apk brew conda mamba poetry pipenv npm pnpm yarn bun cargo go make
    cmake meson ninja gradle gradlew mvn mvnd curl wget git docker""".split())
REWRITING = re.compile(r"UPDATE|WRITE|RECORD|GENERATE|BLESS|ACCEPT|FIX|REBASELINE|SNAPSHOT", re.I)   # in a variable's name
WRAPPERS = frozenset("""time nice ionice timeout env nohup exec builtin command sudo xargs stdbuf chronic unbuffer
    caffeinate taskset""".split())
GIT_READING = frozenset("""status diff log show rev-parse ls-files blame grep describe cat-file ls-tree shortlog
    merge-base name-rev help version""".split())
# A stream sent to a file (`> out`, `2> out`, `&> out`, `>& out`), and a file opened for reading and writing
# (`<> out`); a stream copied onto another (`2>&1`) or closed (`>&-`) names no file
REDIRECT = re.compile(r"(?<!<)>>?\s*([^\s&|;]+)|(?:^|[\s(;|&])<>\s*([^\s&|;]+)|>&\s*([^\s\d&|;<>-]+)")
REDIRECTION = re.compile(r"^(?:[0-9]*(?:>>?|<)|<>|&>>?)$")   # a redirection that names its file in the next word
STREAM = re.compile(r"^(?:[0-9]*>&[0-9-]+|[0-9]*<&-?)$")      # a stream copied or closed: it names no file
WRITING = re.compile(r"\bw\s+[^\s;]+")          # the command of a sed script that writes a file
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
ENVIRONMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
DURATION = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")


def without_heredocs(command: str) -> str:
    """The command with the bodies of its here-documents left out: they are data and may hold any character.

    Several on one line are read one after another. Without its last line one runs to the end of the command,
    as it does for a shell.
    """
    lines = command.split("\n")
    kept: list[str] = []
    number = 0
    while number < len(lines):
        marks = list(HEREDOC.finditer(lines[number]))
        if not marks:
            kept.append(lines[number])
            number += 1
            continue
        rebuilt, last = [], 0
        for mark in marks:
            rebuilt.append(lines[number][last:mark.start()])
            rebuilt.append("<here-document>")
            last = mark.end()
        rebuilt.append(lines[number][last:])
        kept.append("".join(rebuilt))
        number += 1
        for mark in marks:                          # then the bodies, each to the line that ends it
            while number < len(lines) and lines[number].strip() != mark.group(2):
                number += 1
            number += 1
    return "\n".join(kept)


def segments(body: str) -> list[tuple[str, bool]]:
    """The commands of a shell line, each with whether the shell waits for it.

    A command left running with `&` takes with it every command joined to it by `&&`, `||` or `|` since the
    previous `;` or new line, and every command of a group `{ … }`, `( … )` or `$( … )` it closes: the whole
    list or group runs in the background.
    """
    found: list[list] = []                 # the text of each command, and whether the shell waits for it
    lists: list[list[int]] = [[]]          # for each group being read, the commands of the list being read in it
    current: list[str] = []
    quote: str | None = None
    position = 0

    def close(left_running: bool = False) -> None:
        if "".join(current).strip():
            found.append(["".join(current), not left_running])
            lists[-1].append(len(found) - 1)
        if left_running:                        # the list is left running; nothing after it belongs to it
            for index in lists[-1]:
                found[index][1] = False
            lists[-1] = []

    while position < len(body):
        character = body[position]
        pair = body[position:position + 2]
        if quote:
            current.append(character)
            if character == quote:
                quote = None
        elif character in "'\"`":
            quote = character
            current.append(character)               # the quotes stay: the command is split by a shell's rules later
        elif character == "\\":
            current.append(pair)
            position += 1
        elif character == "&" and (current[-1:] in ([">"], ["<"]) or pair == "&>"):
            current.append(character)               # `>&`, `<&` and `&>` act on a stream; they do not end a command
        elif pair in ("&&", "||", "|&") or character in ";|\n&":
            close(character == "&" and pair != "&&")  # a single `&` leaves the list running; `&&` only joins
            current = []
            if character in ";\n" and len(lists) == 1:    # the end of a list; inside a group it is not
                lists[-1] = []
            position += 1 if pair in ("&&", "||", "|&") else 0
        elif pair == "$(" or character in "({":
            close()
            current = []
            lists.append([])
        elif character in ")}":
            close()
            current = []
            if len(lists) > 1:                     # the group is one command of the list around it
                inner = lists.pop()
                lists[-1].extend(inner)
        elif character not in "(){}":
            current.append(character)
        position += 1
    close()
    return [(text, waits) for text, waits in found]


def action(command: str) -> str:
    """What a replay does with a shell command: `run` it, or `skip` it.

    Skipped is a command whose every part only reads, tests or builds, and writes nothing but scratch files.
    Everything else is run, because it may change the work.
    """
    body = without_heredocs(command)
    if "$(" in body or "`" in body or "<(" in body:
        return "run"                               # what a substitution does cannot be read from the command
    for text, _ in segments(body):
        if any(not SCRATCH.search(target.strip("'\"")) for match in REDIRECT.finditer(text)
               for target in [match.group(1) or match.group(2) or match.group(3)]):
            return "run"
        try:
            words = shlex.split(text)
        except ValueError:                          # quotes left open: the command cannot be read
            return "run"
        if not skippable(words):
            return "run"
    return "skip"


def in_background(command: str) -> bool:
    """Whether a command leaves something running that its shell does not wait for."""
    return any(not waits for _, waits in segments(without_heredocs(command)))


def unwrapped(words: list[str]) -> list[str]:
    """The command inside a line: past the variables set for it and past `timeout`, `nice`, `env`, `xargs`."""
    while words:
        if ENVIRONMENT.match(words[0]):
            words = words[1:]
            continue
        name = posixpath.basename(words[0])
        if name not in WRAPPERS:
            break
        words = words[1:]
        while words and (words[0].startswith("-") or (name in {"timeout", "nice", "ionice"} and DURATION.match(words[0]))):
            words = words[1:]
    return words


def output_files(words: list[str]) -> list[str]:
    """The files a command is told to write by an `--output` option."""
    return [word.split("=", 1)[1] for word in words if word.startswith("--output=")] + [
        words[number + 1] for number, word in enumerate(words[:-1]) if word == "--output"]


def unseen(command: str) -> bool:
    """Whether a command may change what git cannot see: an install, a build, a download. True as well when the
    command cannot be read, since what it changes is then unknown."""
    try:
        for text, _ in segments(without_heredocs(command)):
            words = unwrapped(shlex.split(text))
            if not words:
                continue
            name = posixpath.basename(words[0])
            if name in UNSEEN or re.fullmatch(r"pip[\d.]*", name):
                return True
            if re.fullmatch(r"python[\d.]*", name) and words[1:3] == ["-m", "pip"]:
                return True
    except ValueError:
        return True
    return False


def bare(words: list[str]) -> list[str]:
    """A command's words without the grammar around them: the keywords, and the redirections with their files."""
    while words and (words[0] in KEYWORDS or REDIRECTION.match(words[0]) or STREAM.match(words[0])):
        words = words[2:] if REDIRECTION.match(words[0]) else words[1:]
    return words


def skippable(words: list[str]) -> bool:
    """Whether one command can only read, test or build, and writes nothing but scratch files. A redirection
    left after a group (`( … ) > log`) names no command: its file was judged as a redirect. A loop's head is
    skipped and its body judged apart; so are the other words of the shell's grammar."""
    if any(ENVIRONMENT.match(word) and REWRITING.search(word.split("=", 1)[0]) for word in words):
        return False                               # a test run told to rewrite what it compares with
    if words and words[0] == "for":
        return True
    words = bare(unwrapped(words))
    if not words:
        return True
    if any(not SCRATCH.search(target) for target in output_files(words)):
        return False
    name, args = posixpath.basename(words[0]), words[1:]
    first = args[:1]
    if name == "git":
        return git_reads(args)
    if name == "tee":
        return all(SCRATCH.search(target) for target in (arg for arg in args if not arg.startswith("-")))
    if name in TEST_RUNNERS and any(arg == "-u" or arg.startswith("--update") for arg in args):
        return False                               # a test run that rewrites its snapshots
    if name == "perl":
        return first in (["-v"], ["--version"])
    if name == "sed":
        return not any(re.match(r"^-[A-Za-z]*i", arg) or arg.startswith("--in-place") or WRITING.search(arg)
                       for arg in args)
    if name == "find":
        return not any(arg in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} or arg.startswith(("-fprint", "-fls"))
                       for arg in args)
    if name in {"sort", "tree", "shuf"}:
        return not any(arg.startswith(("-o", "--output")) for arg in args)
    if name == "go":
        return bool(args) and args[0] in {"test", "build", "vet", "list", "env", "version", "doc", "tool", "help"} and not (
            args[0] == "env" and "-w" in args)
    if re.fullmatch(r"python[\d.]*", name):
        return first in (["--version"], ["-V"], ["-vv"]) or args[:2] in (["-m", "pytest"], ["-m", "unittest"], ["-m", "coverage"])
    if name in {"node", "nodejs", "java"}:
        return first in (["--version"], ["-v"], ["-V"], ["-version"], ["-showversion"])
    if name in {"npm", "yarn", "pnpm", "bun"}:
        script = args[1:2] if first == ["run"] else first
        return script in (["test"], ["build"], ["lint"], ["start"], ["dev"], ["serve"], ["typecheck"], ["check"],
                          ["tsc"], ["jest"], ["vitest"], ["mocha"], ["e2e"], ["bench"])
    if name == "npx":
        return bool(args) and skippable([posixpath.basename(args[0]), *args[1:]])   # judged by the tool it runs
    if name == "cargo":
        return (bool(args) and "--fix" not in args and "--bless" not in args and "--" not in args
                and args[0] in {"build", "test", "check", "clippy", "doc", "bench", "fetch", "metadata", "tree", "version"})
    if name == "gofmt":
        return "-w" not in args and "--write" not in args
    if name == "ruff":
        return first == ["check"] and not any(arg.startswith("--fix") for arg in args)
    if name == "eslint":
        return "--fix" not in args
    return name in READ_ONLY or name in BUILD_OR_TEST


def git_reads(args: list[str]) -> bool:
    """Whether a git command changes nothing: the forms of `branch`, `tag`, `stash`, `remote`, `config` and
    `reflog` that only list or show count; the commands that change the tree or the history do not."""
    while args and args[0].startswith("-"):
        args = args[2:] if args[0] in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"} else args[1:]
    if not args:
        return True
    verb, rest = args[0], args[1:]
    if verb in GIT_READING:
        return True
    if verb == "branch":
        return not any(arg in {"-d", "-D", "-m", "-M", "-c", "-C", "-u", "--delete", "--move", "--copy"} for arg in rest)
    if verb == "tag":
        return not rest
    if verb == "stash":
        return bool(rest) and rest[0] in {"list", "show"}
    if verb == "remote":
        return not rest or rest[0] in {"-v", "--verbose", "show", "get-url"}
    if verb == "config":
        return bool(rest) and rest[0] in {"--get", "--get-all", "--get-regexp", "--list", "-l"} and "=" not in " ".join(rest)
    if verb == "reflog":
        return not rest or rest[0] == "show"
    return False
