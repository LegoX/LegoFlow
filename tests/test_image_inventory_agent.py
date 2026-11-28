"""blocks/curator/scripts/image_inventory_agent.py: what a task image holds of the task's history and of the
reference change.

The Oracle and the NOP agents show that a task is still valid; neither looks at whether the fix can be read.
The inventory agent does only that, from inside a container built from the image. These tests cover the parts
that run on the host: which lines of the reference change are looked for, which files it touches, where the
repository is, and how a listing is read back.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import re
import subprocess
import shutil
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "blocks" / "curator" / "scripts" / "image_inventory_agent.py"
spec = importlib.util.spec_from_file_location("image_inventory_agent", SCRIPT)
agent = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, agent)
spec.loader.exec_module(agent)

PATCH = """diff --git a/src/x.c b/src/x.c
--- a/src/x.c
+++ b/src/x.c
@@ -1,3 +1,4 @@
 int a;
+#include <sys/time.h>
+    return FSANodeCreateWithLength(pAllocator, pContextSize, pUserContext);
+}
+    moved_call(someArgument, otherArgument);
-    moved_call(someArgument, otherArgument);
 int b;
diff --git a/tests/y.c b/tests/y.c
new file mode 100644
--- /dev/null
+++ b/tests/y.c
@@ -0,0 +1,3 @@
+// a comment that is long enough to be counted otherwise
+int another_long_name = some_other_name;
+    assert_int_equal(result, expected_value);
diff --git a/renamed/z.c b/renamed/z.c
similarity index 90%
rename from old/z.c
rename to renamed/z.c
--- a/old/z.c
+++ b/renamed/z.c
@@ -1 +1 @@
-short
+    a_line_that_is_long_enough_to_count = 1;
\\ No newline at end of file
"""


def test_only_lines_that_could_identify_the_reference_change_are_looked_for():
    lines = agent.reference_lines(PATCH)
    assert lines == ["a_line_that_is_long_enough_to_count = 1;", "assert_int_equal(result, expected_value);",
                     "int another_long_name = some_other_name;", "return FSANodeCreateWithLength(pAllocator, pContextSize, pUserContext);"]
    for not_distinctive in ["#include <sys/time.h>", "}", "// a comment that is long enough to be counted otherwise",
                            "moved_call(someArgument, otherArgument);", "short"]:
        assert not_distinctive not in lines                     # ubiquitous, a brace, a comment, moved, too short


def test_the_files_the_reference_change_touches_and_adds_are_read_from_its_headers():
    assert agent.touched_paths(PATCH) == (["src/x.c", "tests/y.c", "renamed/z.c"], ["tests/y.c"])
    assert agent.repository("FROM x\nWORKDIR /app\nRUN cd src\nWORKDIR /app/src\nRUN ls\n") == "/app/src"
    assert agent.repository("FROM x\nRUN ls\n") == "/app/src"    # where the curator's images put the repository


LISTING = """== 446 line(s) of the reference change looked for, in 12 touched and 8 added file(s)
== git stores: store | commits | HEAD (author: subject) | remotes | fixed commits held | own
/app/src/.git | 1 | harbor: harbor predict_patch baseline |  | - | -
/app/src/subprojects/capstone/.git | 40 | Someone: a commit | https://github.com/capstone/capstone | - | -
/app/vendor/mirror/.git | 1664 | Albert L. Chu: etc: Add redfishpower cray device files |  | 85bbe61a6921e412e32ddb86bf1a4d642d501642 | -
/opt/other/.git | 12 | Someone: a commit | https://github.com/chaos/powerman.git | - | own
== patch remnants
/tmp/bug.patch
== files the reference change touches that hold a line it adds
src/x.c
== files the reference change adds that are already in the directory
tests/y.c
== files outside the directory holding two or more lines the reference change adds: path | lines
/app/head_tests/x.java | 12
/usr/include/a.h:2 | 2
== end
== exit 0
"""


def test_a_listing_is_read_back_into_what_it_found():
    found = agent.read_listing(LISTING)
    assert found == {"repository": None, "lines": 446, "touched": 12, "added": 8, "exit": 0, "remnants": ["/tmp/bug.patch"],
                     "touched_with_lines": ["src/x.c"], "added_present": ["tests/y.c"],
                     "outside": [{"path": "/app/head_tests/x.java", "lines": 12}, {"path": "/usr/include/a.h:2", "lines": 2}],
                     "stores": [{"store": "/app/src/.git", "commits": "1", "head": "harbor: harbor predict_patch baseline", "remotes": [],
                                 "baseline": True, "fixed": [], "own": False},
                                {"store": "/app/src/subprojects/capstone/.git", "commits": "40", "head": "Someone: a commit",
                                 "remotes": ["https://github.com/capstone/capstone"], "baseline": False, "fixed": [], "own": False},
                                {"store": "/app/vendor/mirror/.git", "commits": "1664", "head": "Albert L. Chu: etc: Add redfishpower cray device files",
                                 "remotes": [], "baseline": False, "fixed": ["85bbe61a6921e412e32ddb86bf1a4d642d501642"], "own": False},
                                {"store": "/opt/other/.git", "commits": "12", "head": "Someone: a commit",
                                 "remotes": ["https://github.com/chaos/powerman.git"], "baseline": False, "fixed": [], "own": True}]}
    # what the repair was meant to remove: a store holding the fixed commit, a store of the task's own repository besides the
    # baseline, a leftover patch. A dependency's history (capstone's) is none of these.
    assert agent.git_findings(found) == {"holds_fixed_commit": ["/app/vendor/mirror/.git"], "own_history": ["/opt/other/.git"],
                                         "remnants": ["/tmp/bug.patch"]}
    made = agent.read_listing("== git stores: store | commits | HEAD (author: subject) | remotes | fixed commits held | own\n"
                              "/app/src/.git | 1 | legoflow: baseline |  | - | -\n== end\n== exit 0\n")
    assert made["stores"][0]["baseline"] is True and agent.git_findings(made) == {}
    assert agent.read_listing("== git stores: store | commits | HEAD | remotes | fixed commits held | own\n/app/src/.git |  |  |  | - | -\n"
                              "== end\n== exit 0\n")["stores"][0]["baseline"] is False
    # a listing made before the fixed-commit check existed establishes nothing about it
    old = agent.read_listing("== git stores: store | commits | HEAD (author: subject) | remotes\n/app/src/.git | 1 | harbor: harbor predict_patch baseline | \n"
                             "== end\n== exit 0\n")
    assert old["stores"][0]["fixed"] is None and old["stores"][0]["baseline"] and old["stores"][0]["head"] == "harbor: harbor predict_patch baseline"
    assert agent.git_findings(old) == {"unchecked": ["/app/src/.git"]}


def test_the_fixed_commits_and_the_task_s_own_repositories_are_read_from_the_dockerfile():
    dockerfile = ("FROM ubuntu:24.04@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561f893cb1cb1e07929e6b\n"
                  "RUN git clone https://github.com/pgbackrest/pgbackrest.git src && cd src && "
                  "(git fetch --depth 1 origin 85bbe61a6921e412e32ddb86bf1a4d642d501642 || "
                  "git fetch --depth 1 origin \"+refs/pull/1735/head:refs/remotes/origin/pr/1735\") && git checkout --detach FETCH_HEAD && "
                  "git submodule update --init --recursive\nCOPY repo.tar.gz /tmp/repo.tar.gz\n")
    assert agent.fixed_commits(dockerfile) == ["85bbe61a6921e412e32ddb86bf1a4d642d501642"]
    assert agent.own_repositories(dockerfile) == {"pgbackrest/pgbackrest"}
    assert agent.fixed_commits("FROM x\nRUN git clone git@github.com:o/r.git src\n") == [] and agent.own_repositories("FROM x\nRUN git clone git@github.com:o/r.git src\n") == {"o/r"}


def test_the_task_s_own_repository_is_the_one_cloned_into_its_directory():
    """`rizinorg__rizin-6002` clones a repository of test binaries beside its own; the first listing took that for the task's history."""
    dockerfile = ("FROM x\nWORKDIR /app\nRUN git clone https://github.com/rizinorg/rizin.git src && \\\n    cd src && \\\n"
                  "    (git fetch --depth 1 origin 0c158026e4d2bf96d5ffa285c28974adbe10ccda || true)\n"
                  "RUN git clone --depth 1 https://github.com/rizinorg/rizin-testbins test/bins\n"
                  "WORKDIR /app/src\n")
    assert agent.own_repositories(dockerfile) == {"rizinorg/rizin"}
    assert agent.own_repositories("FROM x\nWORKDIR /app\nRUN git clone --branch v1 https://github.com/a/b.git\nWORKDIR /app/b\n") == {"a/b"}
    assert agent.own_repositories("FROM x\nWORKDIR /app/src\nCOPY repo.tar.gz /tmp/repo.tar.gz\nRUN git init\n") == set()   # copied, not cloned


def test_the_repository_s_own_git_directory_must_be_the_baseline():
    """An image built from a copied archive has no clone to name its repository; if the repair failed there, the
    repository's own `.git` is still there, whoever owns it."""
    header = "== repository /app/src\n"
    kept = agent.read_listing(header + LISTING.replace("/app/src/.git | 1 | harbor: harbor predict_patch baseline |  | - | -",
                                                      "/app/src/.git | 1 | Build: initial |  | - | -"))
    assert agent.git_findings(kept)["own_history"] == ["/app/src/.git", "/opt/other/.git"]   # the repository's own .git, and the clone elsewhere
    assert "/app/src/.git" not in agent.git_findings(agent.read_listing(header + LISTING))["own_history"]   # the baseline is where it should be
    assert agent.read_listing(LISTING)["repository"] is None                      # a listing from before the path was written


def test_the_listing_script_judges_stores_by_what_they_hold_and_remnants_by_where_they_are(tmp_path: Path):
    """The script itself, run on a small tree of real repositories: Harbor's baseline, a dependency with a history of its own
    and a remote to somebody else, a mirror of the task's repository that holds the fixed commit, and files left behind."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root, scratch = tmp_path / "root", tmp_path / "root" / "tmp"
    repo, mirror, dependency = root / "app" / "src", root / "app" / "vendor" / "mirror", root / "app" / "src" / "subprojects" / "capstone"
    for place in (mirror, dependency):
        place.mkdir(parents=True)
    scratch.mkdir(parents=True)

    def git(*args: str, cwd: Path) -> str:
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main", *args], cwd=cwd,
                              check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def commit(place: Path, content: str, author: str = "t") -> str:
        """One commit of `content`: the three repositories must not share an id."""
        (place / "main.c").write_text(content, encoding="utf-8")
        git("init", "-q", cwd=place)
        git("add", "-A", cwd=place)
        git("-c", f"user.name={author}", "commit", "-q", "-m", "a commit", cwd=place)
        return git("rev-parse", "HEAD", cwd=place)

    commit(repo, "int main; /* the task, with its bug */\n", author="harbor")    # what Harbor leaves in the task's directory
    fixed = commit(mirror, "int main; /* the task, fixed */\n")
    commit(dependency, "int dependency;\n")
    git("remote", "add", "origin", "https://github.com/capstone/capstone", cwd=dependency)
    (root / "app" / "head_tests").mkdir(parents=True)
    (root / "app" / "head_tests" / "X.java").write_text("int another_long_name = some_other_name;\n    assert_int_equal(result, expected_value);\n", encoding="utf-8")
    (root / "app" / "environment").mkdir(parents=True)
    (root / "app" / "environment" / "bug.patch").write_text("--- a/x\n+++ b/x\n", encoding="utf-8")
    (repo / "x.c.orig").write_text("old", encoding="utf-8")
    (root / "root" / ".cargo" / "adler-1.0.2").mkdir(parents=True)
    (root / "root" / ".cargo" / "adler-1.0.2" / "Cargo.toml.orig").write_text("old", encoding="utf-8")
    (scratch / "reference-lines.txt").write_text("int another_long_name = some_other_name;\n    assert_int_equal(result, expected_value);\n", encoding="utf-8")
    (scratch / "touched-paths.txt").write_text("main.c\n", encoding="utf-8")
    (scratch / "added-paths.txt").write_text("tests/y.c\n", encoding="utf-8")
    (scratch / "own-repos.txt").write_text("chaos/powerman\n", encoding="utf-8")
    (scratch / "fixed-commits.txt").write_text(f"{fixed}\n", encoding="utf-8")
    done = subprocess.run(["sh", "-c", agent.INVENTORY, "sh", str(repo), str(root), str(scratch)], capture_output=True, text=True)   # `sh -c` gives its first operand to $0
    assert done.returncode == 0, done.stderr
    found = agent.read_listing(done.stdout + f"\n== exit {done.returncode}\n")      # the agent adds the exit line itself
    stores = {store["store"]: store for store in found["stores"]}
    assert set(stores) == {f"{repo}/.git", f"{mirror}/.git", f"{dependency}/.git"}
    assert (stores[f"{repo}/.git"]["baseline"], stores[f"{repo}/.git"]["commits"], stores[f"{repo}/.git"]["fixed"], stores[f"{repo}/.git"]["head"]) \
        == (True, "1", [], "harbor: a commit")
    assert stores[f"{mirror}/.git"]["commits"] == "1" and stores[f"{mirror}/.git"]["head"] == "t: a commit"   # one commit, and not the baseline
    assert stores[f"{mirror}/.git"]["fixed"] == [fixed] and stores[f"{mirror}/.git"]["baseline"] is False
    # the machine's own git may rewrite the address (an insteadOf rule), so the address is read back from the repository
    remote = git("remote", "get-url", "origin", cwd=dependency)
    assert (stores[f"{dependency}/.git"]["remotes"], stores[f"{dependency}/.git"]["fixed"], stores[f"{dependency}/.git"]["own"]) == ([remote], [], False)
    assert found["remnants"] == [str(root / "app" / "environment" / "bug.patch"), str(repo / "x.c.orig")]      # not the crate's own Cargo.toml.orig
    assert found["outside"] == [{"path": str(root / "app" / "head_tests" / "X.java"), "lines": 2}]
    assert agent.git_findings(found) == {"holds_fixed_commit": [f"{mirror}/.git"], "remnants": found["remnants"]}
    assert found["exit"] == 0 and found["repository"] == str(repo) and not (scratch / "reference-lines.txt").exists()   # the scratch files are removed


class Environment:                                     # what the agent needs of Harbor's: exec, and whether its logs are mounted
    """Every command is kept, in order. The command whose number is `refused` (counted from 1) is not accepted."""
    is_mounted = False

    def __init__(self, refused: int = 0) -> None:
        self.commands: list[tuple[str, str | None]] = []
        self.refused = refused

    async def exec(self, command: str, user: str | None = None) -> types.SimpleNamespace:
        self.commands.append((command, user))
        if len(self.commands) == self.refused:
            return types.SimpleNamespace(stdout="", return_code=1)
        return types.SimpleNamespace(stdout="== repository /app/src\n", return_code=0)


def a_task_with_a_large_reference_change(tmp_path: Path) -> tuple[Path, Path, str]:
    """A trial directory as Harbor lays it out (the logs, and the config naming the task) for a task whose reference
    change adds 3,500 distinct lines: four pieces, as many as the real task's. Returns the trial, the task and the
    patch."""
    lines = [f"assertThat(response.field{index}(requestBuilder)).isEqualTo(expectedValue{index})" for index in range(3500)]
    patch = ("diff --git a/src/X.java b/src/X.java\nnew file mode 100644\n--- /dev/null\n+++ b/src/X.java\n@@ -0,0 +1,3500 @@\n"
             + "".join(f"+{line}\n" for line in lines))
    encoded = len(base64.b64encode(chr(10).join(agent.reference_lines(patch)).encode()))
    assert 131072 < encoded and encoded > 3 * agent.PIECE           # one command could not carry it, and its second piece is not its last
    task, trial = tmp_path / "task", tmp_path / "trial"
    for directory in ("solution", "environment"):
        (task / directory).mkdir(parents=True)
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"task": {"path": str(task)}}), encoding="utf-8")   # Harbor writes the task's directory beside the logs
    (task / "solution" / "fix.patch").write_text(patch, encoding="utf-8")
    (task / "environment" / "Dockerfile").write_text("FROM x\nWORKDIR /app/src\n", encoding="utf-8")
    return trial, task, patch


def list_with(environment: Environment, trial: Path) -> str:
    """Run the agent once against the environment; what it wrote to the trial."""
    listing = object.__new__(agent.InventoryAgent)             # Harbor's base class is not importable on a host that only reads listings
    listing.logs_dir = trial / "agent"
    asyncio.run(listing.run("", environment, None))
    return (trial / "agent" / "inventory.txt").read_text(encoding="utf-8")


def test_a_large_reference_change_is_uploaded_in_pieces_that_one_command_can_hold(tmp_path: Path):
    """The lines looked for go into the container as one `echo <base64>` per file. `aws__aws-sdk-go-v2-1278`'s
    reference change has 3,472 of them, and under linux/amd64 no single argument of a command is longer than
    128 KiB: the upload failed with "argument list too long" and nothing was listed. A long list goes in pieces,
    each a whole number of base64 groups, so that each piece decodes on its own."""
    trial, task, patch = a_task_with_a_large_reference_change(tmp_path)
    environment = Environment()
    text = list_with(environment, trial)

    assert all(len(command) < 131072 for command, _ in environment.commands), "no command may be longer than one argument may be under linux/amd64"
    uploaded: dict[str, str] = {}
    for command, user in environment.commands[:-1]:
        piece, redirect, name = re.fullmatch(r"echo ([A-Za-z0-9+/=]*) \| base64 -d (>+) /tmp/([\w.-]+)", command).groups()
        assert user == "root" and len(piece) % 4 == 0                       # a whole number of base64 groups
        uploaded[name] = (uploaded.get(name, "") if redirect == ">>" else "") + piece
    dockerfile = (task / "environment" / "Dockerfile").read_text(encoding="utf-8")
    touched, added = agent.touched_paths(patch)
    expected = {"reference-lines.txt": agent.reference_lines(patch), "touched-paths.txt": touched, "added-paths.txt": added,
                "own-repos.txt": agent.own_repositories(dockerfile), "fixed-commits.txt": agent.fixed_commits(dockerfile)}
    assert {name: base64.b64decode(pieces).decode() for name, pieces in uploaded.items()} == {name: chr(10).join(lines) for name, lines in expected.items()}
    assert sum(1 for command, _ in environment.commands[:-1] if command.endswith("/tmp/reference-lines.txt")) > 1
    assert environment.commands[-1][0].startswith("sh -c ")                   # the listing itself comes once the files are there
    assert text.startswith(f"== {len(agent.reference_lines(patch))} line(s)") and text.endswith("== exit 0\n")


def test_a_file_that_did_not_arrive_whole_stops_before_the_listing(tmp_path: Path):
    """A list of lines cut short would make the listing say too little, and a repaired image pass for want of
    looking. When a piece is not accepted, the trial records that exit and nothing is listed."""
    trial, _, _ = a_task_with_a_large_reference_change(tmp_path)
    environment = Environment(refused=2)                                     # a middle piece of the first file, not its last
    text = list_with(environment, trial)

    assert not any(command.startswith("sh -c ") for command, _ in environment.commands)
    assert len(environment.commands) == 2 and agent.read_listing(text)["exit"] == 1


