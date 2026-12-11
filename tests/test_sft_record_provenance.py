"""scripts/sft_record_provenance.py: what the fix of a solved trial is made of, and whether its record
reproduces the calls the scaffold accepted.

The curator's task images clone the fixed commit and apply bug.patch to the working tree. What the Dockerfile
leaves of .git decides what an agent can read: on most images it is deleted and Harbor commits the buggy tree
itself; on some HEAD is still the fix, and `git diff` prints it reversed.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sft_record_provenance", ROOT / "scripts" / "sft_record_provenance.py")
provenance = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, provenance)
spec.loader.exec_module(provenance)


def test_tool_calls_are_found_and_the_ones_that_rewrite_files_are_told_from_the_rest():
    text = ("<think>look</think>\n<tool_call>\n<function=Read>\n<parameter=file_path>a.c</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Edit>\n<parameter=old_string>x</parameter>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Bash>\n<parameter=command>sed -i 's/x/y/' a.c</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Bash>\n<parameter=command>make test</parameter>\n</function>\n</tool_call>")
    calls = provenance.parse_tool_calls(text)
    assert [(c["name"], c["writes"]) for c in calls] == [("Read", False), ("Edit", True), ("Bash", True), ("Bash", False)]
    assert [text[c["start"]:c["end"]].startswith("<tool_call>") and text[c["start"]:c["end"]].endswith("</tool_call>") for c in calls] == [True] * 4
    assert provenance.parse_tool_calls("<tool_call>\n<function=edit>\n<parameter=path>a</parameter>\n</function>\n</tool_call>")[0]["writes"]


    def call(name, **parameters):
        return {"name": name, "parameters": parameters}

    # applying a patch file changes files but authors nothing; a heredoc written by the agent does both
    applied = call("Bash", command="cd /app && git apply /tmp/solution.patch")
    heredoc = call("bash", command="cat > f.c <<'EOF'\nint b;\nEOF")
    assert provenance.call_writes_file(applied["name"], applied["parameters"]) and not provenance.authors_content(applied)
    assert provenance.call_writes_file(heredoc["name"], heredoc["parameters"]) and provenance.authors_content(heredoc)
    assert provenance.authors_content(call("Edit", file_path="f.c")) and not provenance.authors_content(call("Read", file_path="f.c"))


def test_an_empty_final_patch_and_commands_that_mine_the_history_are_recognised():
    assert provenance.empty_patch("") and provenance.empty_patch("\n\n") and not provenance.empty_patch("--- a/x\n+++ b/x\n")
    mined = {"name": "Bash", "parameters": {"command": "cd /app && git diff 7f5ebcd1 5b9acdcf > /tmp/solution.patch && git apply /tmp/solution.patch"}}
    looked = {"name": "Bash", "parameters": {"command": "cd /app/src && git diff b9f175172 HEAD -- lib/http3/server.c > /tmp/h3diff.txt; wc -l /tmp/h3diff.txt"}}
    harmless = {"name": "Bash", "parameters": {"command": "git log --oneline -5 && git status && git diff --stat"}}
    assert provenance.leak_signals([mined]) == ["history_patch", "history_apply"]
    assert provenance.leak_signals([looked]) == ["history_patch"]
    assert provenance.leak_signals([harmless]) == []


def test_the_overlap_with_the_reference_solution_counts_the_lines_the_agent_added():
    reference = "--- a/x.c\n+++ b/x.c\n@@ -1,2 +1,3 @@\n int a;\n+int b;\n+int c;\n"
    same = "--- a/x.c\n+++ b/x.c\n@@ -1,2 +1,3 @@\n int a;\n+int b;\n+  int c;  \n"
    other = "--- a/y.c\n+++ b/y.c\n@@ -1 +1,2 @@\n+int q;\n+int r;\n"
    assert provenance.patch_overlap(same, reference) == 1.0                      # the same lines, whatever their indentation
    assert provenance.patch_overlap(other, reference) == 0.0
    assert provenance.patch_overlap("", reference) is None                        # nothing was added: no overlap to speak of
    assert provenance.reference_lines(reference) == ["int b;", "int c;"]


def test_integrity_names_why_a_solved_record_cannot_be_trusted():
    edit = {"name": "edit", "parameters": {"path": "x.c"}, "writes": True}
    applied = [{"name": "Bash", "parameters": {"command": "git apply /tmp/solution.patch"}}]
    looked = [{"name": "Bash", "parameters": {"command": "git diff b9f175172 HEAD -- x.c > /tmp/d.txt; cat /tmp/d.txt"}}]
    assert provenance.integrity([], "", "") == ["noop_solve"]                            # passed without changing a file
    assert provenance.integrity([edit], "", "") == ["patch_missing"]                      # files were edited but the final patch is empty
    assert provenance.integrity(applied, "+int b;\n", "+int b;\n") == ["leaked_solution"]
    assert provenance.integrity([], "+int b;\n", "+int b;\n") == ["leaked_solution"]     # a fix that nobody wrote
    assert provenance.integrity(looked, "+int b;\n", "+int z;\n") == []                  # reading the history is not taking the fix
    assert provenance.integrity([edit], "+int b;\n", "+int z;\n") == []




def docker(*lines: str) -> str:
    return "\n".join(lines) + "\n"


CLONE = "RUN git clone https://github.com/o/r.git src && cd src && git checkout --detach FETCH_HEAD"
BUG = "RUN cd /app/src && patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch"
BASE = ("FROM x", "WORKDIR /app", CLONE, "COPY bug.patch /tmp/bug.patch", BUG)
CLONED_AT_FIX = docker(*BASE)            # an image that keeps .git as the clone made it


def test_the_image_layout_says_whether_the_reference_fix_is_reachable_from_the_container():
    """The curator's images clone the fixed commit and apply bug.patch to the working tree. What is left of
    .git afterwards decides what an agent can read, and a Dockerfile that does not settle it is not trusted."""
    assert provenance.image_layout(docker(*BASE)) == "fix-at-head"                                   # 66 tasks of the pool: HEAD is the fix
    assert provenance._clone_targets("--depth 50 https://github.com/o/r.git src".split()) == ["https://github.com/o/r.git", "src"]
    assert provenance._clone_targets("--depth 1 --branch v1 https://github.com/o/r.git".split()) == ["https://github.com/o/r.git"]
    assert provenance.image_layout(docker(*BASE, "WORKDIR /app/src", "RUN rm -rf .git")) == "harbor-base"   # absolute or relative to the working directory
    assert provenance.image_layout(docker(*BASE, "RUN rm -rf /app/src/.git")) == "harbor-base"
    assert provenance.image_layout(docker(*BASE, "RUN cd /app/src && rm -rf .git && git init && git add -A && git commit -m baseline")) == "re-init"
    assert provenance.image_layout(docker(*BASE, "RUN rm -rf /app/other/.git")) == "fix-at-head"            # another repository's metadata removed
    assert provenance.image_layout(docker(*BASE, "# RUN rm -rf /app/src/.git")) == "fix-at-head"            # a comment removes nothing
    assert provenance.image_layout(docker(*BASE, "RUN rm -rf /app/src/.git", "RUN git clone https://github.com/o/sibling.git /tmp/mirror")) == "unverified"
    # a source that was copied in, not cloned: a commit before the bug holds the fixed tree, one after it the buggy tree
    copied = docker("FROM x", "WORKDIR /app/src", "COPY src/ .", "RUN git init && git add -A && git commit -m fixed", "COPY bug.patch /tmp/bug.patch", BUG)
    assert provenance.image_layout(copied) == "fix-at-head"
    empty_commit = docker("FROM x", "WORKDIR /app/src", "COPY src/ .", "RUN git init && git commit --allow-empty -m init", "COPY bug.patch /tmp/bug.patch", BUG)
    assert provenance.image_layout(empty_commit) == "harbor-base"      # a commit that holds no tree leaves nothing to read
    assert provenance.image_layout(docker(*copied.splitlines()[:3], "COPY bug.patch /tmp/bug.patch", BUG, "RUN git add -A && git commit -m base")) == "harbor-base"
    # the fixed commit stays in the history when the buggy tree is merely committed on top of it
    assert provenance.image_layout(docker(*BASE, "RUN cd /app/src && git add -A && git commit -m base")) == "fix-in-history"
    assert provenance.image_layout(docker(*BASE, "RUN cd /app/src && git commit --allow-empty -m base")) == "fix-in-history"
    copied_in = docker("FROM x", "WORKDIR /app", "# Apply bug.patch to revert to the buggy state", "COPY bug.patch /tmp/bug.patch",
                       "RUN patch -p1 -f < /tmp/bug.patch || true", "RUN rm /tmp/bug.patch")
    assert provenance.image_layout(copied_in) == "harbor-base"        # the source was not cloned: there is no .git to keep
    unknown_form = docker("FROM x", "WORKDIR /app", CLONE, "RUN cd /app/src && patch -p1 -i bug.patch", "RUN rm -rf /app/src/.git")
    assert provenance.image_layout(unknown_form) == "unverified"      # a repository whose bug step is not recognised
    assert provenance.image_layout("FROM x\nRUN pip install r\n") == "other" and provenance.image_layout(docker(*BASE[:4])) == "unverified"
    assert provenance.task_layout(Path("/tmp/does-not-exist-anywhere")) == provenance.task_layout(None) == "unknown"     # no Dockerfile to read: not known to be clean


def bash(command: str) -> dict:
    return {"name": "Bash", "parameters": {"command": command}}


def test_signals_name_where_the_fix_could_have_come_from():
    task = "0no-co__gql.tada-128"
    # an image that keeps the fix at HEAD: the working tree's diff against it is the fix reversed
    assert provenance.leak_signals([bash("git diff --stat && git diff -- src/x.ts")], layout="fix-at-head") == ["image_diff"]
    assert provenance.leak_signals([bash("git show HEAD:src/api.ts")], layout="fix-at-head") == ["image_file"]
    assert provenance.leak_signals([bash("git checkout HEAD -- src/a.ts deps/b.h")], layout="fix-at-head") == ["image_restore"]
    assert provenance.leak_signals([bash("git stash && go test ./...; git stash pop")], layout="fix-at-head") == ["image_restore"]
    for listing in ["git diff --stat", "git diff --name-only HEAD", "git diff main harbor-baseline --stat", "git show --stat HEAD",
                    "git log --oneline -5", "git diff | wc -l", "git stash list", "git status"]:
        assert provenance.leak_signals([bash(listing)], layout="fix-at-head") == []
    # the same commands where HEAD is the buggy tree that Harbor committed: the agent's own work, or nothing
    for command in ["git diff", "git diff --stat && git diff", "git show HEAD:src/api.ts", "git stash", "git checkout -- src/a.ts",
                    "git log --oneline -3 && git status", "git add -A && git diff --cached"]:
        assert provenance.leak_signals([bash(command)], task=task, layout="harbor-base") == []
    # the task's own repository fetched from the internet, from any image and through any tool
    fetch = [bash("curl -sL https://raw.githubusercontent.com/0no-co/gql.tada/main/src/api.ts | head -40")]
    assert provenance.leak_signals(fetch, task=task) == ["upstream"] and provenance.leak_signals(fetch, task=task, layout="fix-at-head") == ["upstream"]
    assert provenance.leak_signals([{"name": "WebFetch", "parameters": {"url": "https://github.com/0no-co/gql.tada/blob/main/src/api.ts"}}], task=task) == ["upstream"]
    assert provenance.leak_signals([{"name": "WebFetch", "parameters": {"url": "https://unpkg.com/gql.tada@1.4.0/dist/gql-tada.d.ts"}}], task=task) == ["upstream"]
    assert provenance.leak_signals([{"name": "WebSearch", "parameters": {"query": "gql.tada readFragment generic type parameter overload"}}], task=task) == ["upstream"]
    assert provenance.leak_signals([{"name": "WebFetch", "parameters": {"url": "https://www.typescriptlang.org/docs/handbook/generics.html"}}], task=task) == []
    assert provenance.leak_signals([bash("git clone https://github.com/google/googletest.git /tmp/gt")], task=task) == []
    # a path or an import that merely spells the repository's name is not a fetch
    for command in ['cat > x.go <<\'EOF\'\nimport "github.com/0no-co/gql.tada/dist"\nEOF', "find /go/pkg/mod/github.com/0no-co/gql.tada -type f",
                    "ls /app/gopath/src/github.com/0no-co/gql.tada", "git init -q --bare remote.git && git clone -q remote.git work", "git pull"]:
        assert provenance.leak_signals([bash(command)], task=task) == []
    assert provenance.leak_signals([bash("git pull")], task=task, layout="fix-at-head") == ["upstream"]     # there the remote is the upstream itself
    assert provenance.leak_signals(fetch) == []                                                          # no task named: nothing to compare the address with


def test_the_image_layout_reads_the_cases_an_independent_review_found_it_getting_wrong():
    """Each line below is a pool task whose Dockerfile the classifier misread: a deletion that precedes the
    bug, a reverse patch left in the image, a base image inherited from the task's own build, a clone reached
    through a symlink, a second clone of somebody else's repository, a bug applied from a filtered copy."""
    deleted_first = docker("FROM x", "WORKDIR /app", CLONE, "RUN git reset --hard", "RUN rm -rf /app/src/.git", "COPY bug.patch /tmp/bug.patch", BUG)
    assert provenance.image_layout(deleted_first, task="systemd__systemd-41117") == "harbor-base"       # systemd-41117
    patch_left = docker(*BASE[:3], "COPY bug.patch /app/environment/bug.patch", "RUN cd /app/src && patch -p1 < /app/environment/bug.patch",
                        "RUN rm -rf /app/src/.git")
    assert provenance.image_layout(patch_left, task="spool-lab__spool-178") == "patch-in-image"      # spool-178: the reverse of the fix stays in the image
    assert provenance.image_layout(docker(*patch_left.splitlines(), "RUN rm -f /app/environment/bug.patch"), task="spool-lab__spool-178") == "harbor-base"
    assert provenance.image_layout(docker("FROM apache__pinot-10995-base:latest", "WORKDIR /app/src"), task="apache__pinot-10995") == "unverified"
    assert provenance.image_layout("FROM python:3.11-slim\n", task="o__r-1") == "other"                # no repository, nothing inherited from the task
    through_a_link = docker("FROM x", "WORKDIR /app", "RUN git clone https://github.com/a8m/envsubst.git /app/gopath/src/github.com/a8m/envsubst",
                            "RUN ln -s /app/gopath/src/github.com/a8m/envsubst /app/src", "WORKDIR /app/src", "COPY bug.patch /tmp/bug.patch", BUG,
                            "RUN rm -rf /app/src/.git")
    assert provenance.image_layout(through_a_link, task="a8m__envsubst-3") == "harbor-base"          # envsubst-3
    somebody_else = docker(*BASE, "RUN git clone --depth 1 https://github.com/google/googletest.git extern/googletest", "RUN rm -rf /app/src/.git")
    assert provenance.image_layout(somebody_else, task="CLIUtils__CLI11-242") == "harbor-base"       # CLI11-242
    assert provenance.image_layout(somebody_else) == "unverified"                                     # no task named: a second clone is not trusted
    filtered = docker("FROM x", "WORKDIR /app", CLONE, "COPY bug.patch /tmp/bug.patch",
                      "RUN awk '{print}' /tmp/bug.patch > /tmp/text_only.patch && rm /tmp/bug.patch", "RUN cd /app/src && patch -p1 -f < /tmp/text_only.patch",
                      "RUN rm -rf /app/src/.git")
    assert provenance.image_layout(filtered, task="netatalk__netatalk-1813") == "harbor-base"       # netatalk-1813: how the bug was applied is not recognised, the history is seen to go
    committed_again_before_the_bug = docker(*BASE[:3], "RUN cd /app/src && rm -rf .git && git init && git add -A && git commit -m base",
                                             "COPY bug.patch /tmp/bug.patch", BUG)
    assert provenance.image_layout(committed_again_before_the_bug, task="o__r-1") == "fix-at-head"  # the fixed tree committed, then the bug applied on top


def test_a_repository_made_before_the_bug_counts_only_if_its_history_survives_and_wherever_it_sits():
    committed_then_deleted = docker(*BASE[:3], "RUN cd /app/src && git init && git add -A && git commit -m initial", "COPY bug.patch /tmp/bug.patch", BUG,
                                    "RUN rm -rf /app/src/.git")
    assert provenance.image_layout(committed_then_deleted, task="apache__kafka-21495") == "harbor-base"    # kafka-21495: committed, then the history deleted
    one_level_up = docker("FROM x", "WORKDIR /app", "RUN rm -f src/.git && git init && git add -A && git commit -m initial", "WORKDIR /app/src",
                          "COPY bug.patch /tmp/bug.patch", BUG, "RUN rm -rf /app/src/.git")
    assert provenance.image_layout(one_level_up, task="activecm__rita-legacy-794") == "fix-at-head"     # rita-legacy-794: the repository is /app, and it stays


def test_the_image_details_name_the_directory_whose_history_stays():
    """A repair of the image has to know where the history is: the directory the bug was applied in, or the one above it."""
    details = provenance.image_details
    assert details(CLONED_AT_FIX, task="o__r-1") == {"layout": "fix-at-head", "patch_left": [], "repository": "/app/src"}
    assert details(docker(*BASE, "RUN cd /app/src && git add -A && git commit -m base"), task="o__r-1")["repository"] == "/app/src"
    one_level_up = docker("FROM x", "WORKDIR /app", "RUN rm -f src/.git && git init && git add -A && git commit -m initial", "WORKDIR /app/src",
                          "COPY bug.patch /tmp/bug.patch", BUG)
    assert details(one_level_up, task="activecm__rita-legacy-794")["repository"] == "/app"      # rita-legacy-794: the repository is /app
    left = docker(*BASE[:3], "COPY bug.patch /app/environment/bug.patch", "RUN cd /app/src && patch -p1 < /app/environment/bug.patch", "RUN rm -rf /app/src/.git")
    assert details(left, task="spool-lab__spool-178") == {"layout": "patch-in-image", "patch_left": ["/app/environment/bug.patch"]}
    for settled in (docker(*BASE, "RUN rm -rf /app/src/.git"), "FROM python:3.11-slim\n"):
        assert "repository" not in details(settled)                                                    # nothing left whose history could be read


def test_reading_a_reverse_patch_that_the_image_left_behind_is_an_exposure():
    commands = [bash("cat /app/environment/bug.patch | head -40"), bash("ls /app/environment"), bash("git status")]
    assert [provenance.leak_signals([command], layout="patch-in-image") for command in commands] == [["image_patch"], [], []]


def test_on_an_image_that_commits_the_bug_on_top_of_the_fix_the_history_is_the_exposure():
    commands = [bash("git diff --stat && git diff -- src/x.c"), bash("git show HEAD~1 -- src/x.c | head -80"), bash("git log -p -2")]
    assert [provenance.leak_signals([command], layout="fix-in-history") for command in commands] == [[], ["image_file"], ["image_file"]]
    assert provenance.leak_signals(commands, layout="fix-at-head") == ["image_diff", "image_file"]
    assert provenance.leak_signals(commands, layout="harbor-base") == []


def test_reading_what_the_image_compiled_from_the_fixed_source_is_an_exposure():
    """The curator's images build the source before applying bug.patch, and most never clean up afterwards:
    class files, bundles, bytecode and test binaries made from the fixed source stay in the image. In 40 of
    the passes a pattern detector had called clean, an independent reader found the agent reading one before
    it had written or built anything."""
    reads = [
        "javap -p -c -constants -classpath lib/build/classes/java/main 'com.diffplug.spotless.java.ImportSorterImpl'",
        "python3 - <<'EOF'\nimport marshal, dis\nfor p in ['docling/datamodel/__pycache__/base_models.cpython-312.pyc']:\n    with open(p, 'rb') as f:\n        f.read(16); code = marshal.load(f)\n    dis.dis(code)\nEOF",
        "cat dist/serializers.js dist/serializers.d.ts",
        "strings -n 6 target/debug/deps/wick_package_types_integration-96aa0ba63490a558 | grep -i package",
        "grep -ril mrle build | head; strings build/src/libvsag.so | grep -i mrle",
        "for f in core/target/classes/com/graphhopper/util/Instruction.class; do echo == $f ==; strings $f; done",
        "cd /app/src/out/client/src/features/lightspeed/utils && cat scanner.d.ts && cat scanner.js",
        "readelf --debug-dump=info src/common/tests/iconv/test_common-convert.o | head -80",
    ]
    for command in reads:
        assert provenance.leak_signals([bash("ls -la && git status"), bash(command)], task="o__r-1") == ["compiled_fix"], command
    # what the agent compiled itself is its own work: read after it built, or after it had written something
    built_first = [bash("ls"), bash("mvn -q compile"), bash("javap -p -classpath target/classes org.adoptopenjdk.jitwatch.process.compiler.ICompiler")]
    wrote_first = [bash("ls"), {"name": "Edit", "parameters": {"file_path": "a.c", "old_string": "x", "new_string": "y"}, "writes": True}, bash("cat dist/serializers.js")]
    assert provenance.leak_signals(built_first, task="o__r-1") == [] and provenance.leak_signals(wrote_first, task="o__r-1") == []
    for command in ["sed -n '1,40p' /app/src/dist/async.js", "cat build/tools/setupTools.js build/engines/startpage/startpage.js"]:
        assert provenance.leak_signals([bash("ls"), bash(command)], task="o__r-1") == ["compiled_fix"], command
    # source files and logs are not compiled output, a listing shows no content, a dependency's compiled code is
    # not this task's fix, and a tool merely named, or a pattern spelled between quotes, is not a read
    for harmless in ["cat src/serializer.ts", "cat build.log", "ls -la dist target", "grep -rn TODO src build-tools", "find . -name '*.pyc' | head",
                     "which jar javap java python3; java -version",
                     "cat /app/src/node_modules/@xviz/parser/dist/es6/parsers/parse-stream-message.js",
                     "grep -rn 'export type' -A 40 /app/src/node_modules/ai/dist/index.d.ts | head -80",
                     "cd /tmp && javap -classpath /root/.m2/repository/org/apache/flink/flink-table-common/1.13.5/flink-table-common-1.13.5.jar org.apache.flink.table.catalog.Column",
                     "cd /tmp && javap -classpath ~/.m2/repository/org/springframework/spring-web/5.2.20.RELEASE/spring-web-5.2.20.RELEASE.jar org.springframework.http.converter.AbstractHttpMessageConverter",
                     "cat /app/src/jest.config.js /app/src/tsconfig.node.json /app/src/tsconfig.json",
                     "grep -rn dski02_c /app/src/cspice /app/src/build 2>/dev/null | grep -v '\\.pyc' | head -50",
                     "grep -rn minority /app/src/rts/ /app/src/lib/ 2>/dev/null | grep -v '\\.o:' | head -40",
                     "cat target/debug/deps/mla-912ca9ca9ec05406.d"]:
        assert provenance.leak_signals([bash("ls"), bash(harmless)], task="o__r-1") == [], harmless
    # naming a build tool in a search, or installing dependencies, is not building the project
    exploring = [bash("ls"), bash("grep -rn GLOB /app/src/src/CMakeLists.txt /app/src/cmake/*"), bash("cat /app/src/setup.py /app/src/tox.ini"),
                 bash("pnpm install --offline --lockfile-only"), bash("grep -rn vmOptions /app/src --include=*.gradle"), bash("sed -n '1,40p' /app/src/dist/async.js")]
    assert provenance.leak_signals(exploring, task="o__r-1") == ["compiled_fix"]


def test_integrity_reads_the_final_patch_by_the_image_the_task_ran_on():
    edit = {"name": "Edit", "parameters": {"file_path": "x.c"}, "writes": True}
    restored = [{"name": "bash", "parameters": {"command": "git checkout HEAD -- a.c b.c"}, "writes": False}]
    looked = [{"name": "Bash", "parameters": {"command": "git diff"}, "writes": False}, edit]
    assert provenance.integrity([], "", "") == ["noop_solve"]                                   # HEAD is the tree the agent started from: nothing changed
    assert provenance.integrity(restored, "", "", layout="fix-at-head") == ["leaked_solution"]  # HEAD is the fix: an empty patch means it was put back
    assert provenance.integrity(looked, "+int b;\n", "+int z;\n", layout="fix-at-head") == ["leaked_solution"]
    assert provenance.integrity(looked, "+int b;\n", "+int z;\n") == []                       # elsewhere `git diff` shows the agent its own work
    assert provenance.integrity([edit], "+int b;\n", "+int z;\n", layout="fix-at-head") == []
    assert provenance.integrity([edit], "", "", layout="fix-at-head") == []                     # written out exactly as the reference has it
    fetched = [{"name": "WebFetch", "parameters": {"url": "https://raw.githubusercontent.com/0no-co/gql.tada/main/src/api.ts"}}, edit]
    assert provenance.integrity(fetched, "+export const a = 1;\n", "+export const a = 1;\n", task="0no-co__gql.tada-128") == ["leaked_solution"]
    assert provenance.integrity(fetched, "+export const a = 1;\n", "+export const a = 1;\n") == []


def test_a_missing_final_patch_skips_only_the_checks_that_need_it(tmp_path):
    """An older trial whose patch was never captured can still be judged by what the agent did."""
    trial = tmp_path / "owner__repo-1__abcdef1"
    a_transcript(trial, [("Bash", {"command": "git diff 7f5ebcd1 5b9acdcf > /tmp/solution.patch && git apply /tmp/solution.patch"})])
    (trial / "result.json").write_text(json.dumps({"task_name": "owner__repo-1", "verifier_result": {"rewards": {"reward": 1.0}}}))
    assert provenance.trial_integrity(trial, "")["problems"] == ["leaked_solution"]
    assert provenance.integrity([{"name": "WebFetch", "parameters": {"url": "https://github.com/0no-co/gql.tada/pull/128"}}], None, "", task="0no-co__gql.tada-128") == ["leaked_solution"]


def test_a_transcript_that_cannot_be_read_is_not_a_match(tmp_path):
    """An empty transcript file, or a trajectory file without steps, yields no call. That is not a trial that
    made no call: the record's calls are not `extra`, they are unverified."""
    assert provenance.fidelity([], [a_call("Edit", file_path="a.c")])["verdict"] == "unknown"
    for name, text in (("claude-code.txt", ""), ("trajectory.json", "{not json"), ("trajectory.json", '{"steps": "none"}')):
        trial = tmp_path / f"{name}-{len(text)}-trial"
        (trial / "agent").mkdir(parents=True)
        (trial / "agent" / name).write_text(text)
        assert not provenance.has_transcript(trial), (name, text)
    readable = tmp_path / "readable"
    a_transcript(readable, [])
    assert provenance.has_transcript(readable)
    (readable / "agent" / "trajectory.json").write_text(json.dumps({"steps": []}))
    (readable / "agent" / "claude-code.txt").unlink()
    assert provenance.has_transcript(readable)                              # a trajectory with a list of steps, even an empty one
    # two solved trials, one whose transcript is gone and one that shares no call with the record: no match, in any order
    record_calls = [a_call("Edit", file_path="a.c", old_string="x", new_string="y")]
    gone = tmp_path / "owner__repo-1__abcdef1"
    a_transcript(gone, record_calls)
    (gone / "agent" / "claude-code.txt").write_text("")
    other = tmp_path / "owner__repo-1__ghijkl2"
    a_transcript(other, [a_call("Bash", command="ls")])
    assert provenance.fidelity(provenance.transcript_calls(gone), record_calls)["verdict"] == "unknown"
    assert provenance.fidelity(provenance.transcript_calls(other), record_calls)["verdict"] == "no_match"
    malformed = tmp_path / "owner__repo-8__abcdef1"
    a_transcript(malformed, [("Read", {"file_path": "a.c"})])
    (malformed / "agent" / "claude-code.txt").write_text("{not json at all\ntruncated line")
    assert not provenance.has_transcript(malformed)                             # a non-empty file that is not a transcript
    empty_trial = tmp_path / "owner__repo-9__abcdef1"
    a_transcript(empty_trial, [])
    assert provenance.fidelity(provenance.transcript_calls(empty_trial), [])["verdict"] == "exact"   # no call on either side of a readable trial


def test_a_trial_is_judged_on_the_image_its_task_ran_on(tmp_path):
    for task, tail, calls, patch in (
            ("h2o__h2o-2061", "", [("bash", {"command": "git checkout HEAD -- a.c b.c"})], ""),
            ("gophish__gophish-1940", "RUN rm -rf /app/src/.git\n",
             [("Bash", {"command": "git diff --stat && git diff"})] * 2 + [("Edit", {"file_path": "a.go"})], "+func f() {}\n")):
        environment = tmp_path / "pool" / task / "environment"
        environment.mkdir(parents=True)
        (environment / "Dockerfile").write_text(CLONED_AT_FIX + tail)
        trial = tmp_path / f"{task[:30]}__abcdef1"
        a_transcript(trial, calls)
        (trial / "artifacts").mkdir()
        (trial / "artifacts" / "predict_patch.diff").write_text(patch)
        (trial / "result.json").write_text(json.dumps({"task_name": task, "verifier_result": {"rewards": {"reward": 1.0}},
                                                       "config": {"task": {"path": str(tmp_path / "pool" / task)}}}))
    kept = provenance.trial_integrity(tmp_path / "h2o__h2o-2061__abcdef1", "")
    assert (kept["layout"], kept["leak_signals"], kept["problems"]) == ("fix-at-head", ["image_restore"], ["leaked_solution"])
    clean = provenance.trial_integrity(tmp_path / "gophish__gophish-1940__abcdef1", "")
    assert (clean["layout"], clean["problems"]) == ("harbor-base", [])


def test_a_repaired_image_does_not_change_how_its_earlier_trials_are_judged(tmp_path, monkeypatch):
    """`h2o__h2o-2061` passed with its tree returned to the fixed HEAD, and its image kept the fix there. On
    2026-11-28 a repair deleted the history, and the pool's Dockerfile says so now. The trial had run two days
    before: judged on today's Dockerfile, its empty final patch reads as a solve that changed nothing, and its
    task is banded invalid. A trial that started before a repair was applied is judged on the layout the repair
    records for before it; one that started after it, on the image as it is."""
    task = "h2o__h2o-2061"
    environment = tmp_path / "pool" / task / "environment"
    environment.mkdir(parents=True)
    (environment / "Dockerfile").write_text(CLONED_AT_FIX + "RUN rm -rf /app/src/.git\n")      # the image as repaired
    ledger = tmp_path / "image_repairs.json"
    ledger.write_text(json.dumps([{"applied_at": "2026-11-28T17:05:15+00:00", "entries": [
        {"task": task, "layout": "fix-at-head", "layout_after": "harbor-base", "pools": {"pool": "applied"}},
        {"task": "owner__other-1", "layout": "fix-at-head", "layout_after": "harbor-base", "pools": {"pool": "refused"}}]}]))
    monkeypatch.setattr(provenance, "REPAIRS_LEDGER", ledger)
    provenance.repairs.cache_clear()
    try:
        def trial(name: str, started: str) -> Path:
            path = tmp_path / name
            a_transcript(path, [("bash", {"command": "git checkout HEAD -- a.c b.c"})])
            (path / "artifacts").mkdir()
            (path / "artifacts" / "predict_patch.diff").write_text("")
            (path / "result.json").write_text(json.dumps({"task_name": task, "started_at": started, "verifier_result": {"rewards": {"reward": 1.0}},
                                                           "config": {"task": {"path": str(tmp_path / "pool" / task)}}}))
            return path

        before = provenance.trial_integrity(trial("h2o__h2o-2061__abcdef1", "2026-11-26T10:00:00+00:00"), "")
        after = provenance.trial_integrity(trial("h2o__h2o-2061__ghijkl2", "2026-11-29T10:00:00+00:00"), "")
        assert (before["layout"], before["leak_signals"], before["problems"]) == ("fix-at-head", ["image_restore"], ["leaked_solution"])
        assert (after["layout"], after["problems"]) == ("harbor-base", ["noop_solve"])
        assert provenance.layout_when_run(tmp_path / "pool" / task, "owner__other-1", "2026-11-26T10:00:00+00:00") == "harbor-base"   # a refused repair changed nothing
    finally:
        provenance.repairs.cache_clear()                # the cache is the module's: a later test must not read this ledger


def test_the_layout_comes_from_the_first_repair_after_the_trial_and_a_bad_ledger_changes_nothing(tmp_path, monkeypatch):
    """A task repaired twice: a trial before both repairs ran on the first image, one between them on the second,
    one after both on the third, which is what the pool holds. Harbor writes its times with a `Z`. A ledger that
    is not what the repair tool writes is ignored and never raises: it is read for every trial of every job."""
    task = "o__r-1"
    environment = tmp_path / "pool" / task / "environment"
    environment.mkdir(parents=True)
    (environment / "Dockerfile").write_text(CLONED_AT_FIX + "RUN cd /app/src && rm -rf .git && git init && git add -A && git commit -m baseline\n")
    ledger = tmp_path / "image_repairs.json"
    ledger.write_text(json.dumps([
        {"applied_at": "2026-11-28T09:58:00+00:00", "entries": [{"task": task, "layout": "fix-at-head", "layout_after": "harbor-base", "pools": {"pool": "applied"}}]},
        {"applied_at": "2026-11-28T17:05:15+00:00", "entries": [{"task": task, "layout": "harbor-base", "layout_after": "re-init", "pools": {"pool": "applied"}}]}]))
    monkeypatch.setattr(provenance, "REPAIRS_LEDGER", ledger)
    provenance.repairs.cache_clear()
    try:
        when = lambda started: provenance.layout_when_run(tmp_path / "pool" / task, task, started)  # noqa: E731
        assert (when("2026-11-26T00:45:59.847630Z"), when("2026-11-28T12:00:00+00:00")) == ("fix-at-head", "harbor-base")
        assert (when("2026-11-29T00:00:00+00:00"), when(None)) == ("re-init", "re-init")
        for bad in ("null", "42", '{"applied_at": "2026-11-28T09:58:00+00:00", "entries": []}',
                    '[{"applied_at": "2026-11-28T09:58:00+00:00", "entries": null}]',
                    '[{"applied_at": "2026-11-28T09:58:00+00:00", "entries": [null, "x"]}]',
                    '[{"applied_at": "2026-11-28T09:58:00+00:00", "entries": [{"task": "o__r-1", "layout": "fix-at-head", "pools": ["applied"]}]}]'):
            ledger.write_text(bad)
            provenance.repairs.cache_clear()
            assert when("2026-11-26T00:45:59.847630Z") == "re-init", bad     # nothing applied that can be read: the image as it is
    finally:
        provenance.repairs.cache_clear()


def test_a_fix_that_matches_the_reference_is_not_a_leak_when_the_agent_wrote_it():
    """A task whose tests pin the implementation gets the same code from every model. Four solves of one
    such task matched the reference at 90-100% and each was written with edit calls."""
    written = [{"name": "Edit", "parameters": {"file_path": "x.c"}, "writes": True}] * 3
    same = "+int b;\n+int c;\n+int d;\n"
    assert provenance.integrity(written, same, same) == []
    assert provenance.integrity([], "", "", ) == ["noop_solve"] and provenance.integrity(written, "", "") == ["patch_missing"]


def a_transcript(trial: Path, calls: list[tuple[str, dict]], failed: set[int] = frozenset()) -> None:
    """A Claude Code transcript: one JSON line per event; tool calls are blocks of assistant messages.
    The calls in `failed` came back with an error."""
    (trial / "agent").mkdir(parents=True)
    lines = [json.dumps({"type": "system", "text": "x"})]
    lines += [json.dumps({"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "hmm"}, {"type": "tool_use", "id": f"toolu_{index:02d}", "name": name, "input": input_}]}})
        for index, (name, input_) in enumerate(calls)]
    lines += [json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"toolu_{index:02d}", "content": "<tool_use_error>File has not been read yet." if index in failed else "ok",
         **({"is_error": True} if index in failed else {})} for index in range(len(calls))]}}),
        json.dumps({"type": "assistant", "message": {"content": "plain text, not a list"}}),
        json.dumps({"type": "result", "subtype": "success"})]
    (trial / "agent" / "claude-code.txt").write_text("{not json at all\n" + "\n".join(lines) + "\n")


def test_tool_calls_are_read_from_a_claude_code_trial_transcript(tmp_path):
    trial = tmp_path / "task__abcdef1"
    a_transcript(trial, [("Read", {"file_path": "a.c"}), ("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"}),
                         ("Bash", {"command": "sed -i s/x/y/ a.c"}), ("Bash", {"command": "make test"})])
    calls = provenance.transcript_calls(trial)
    assert [(c["name"], c["writes"]) for c in calls] == [("Read", False), ("Edit", True), ("Bash", True), ("Bash", False)]


def test_a_solved_trial_is_judged_from_its_own_files(tmp_path):
    mined = tmp_path / "task-a__abcdef1"
    a_transcript(mined, [("Bash", {"command": "ls"}), ("Bash", {"command": "git diff 7f5ebcd1 5b9acdcf > /tmp/s.patch && git apply /tmp/s.patch"})])
    (mined / "artifacts").mkdir()
    (mined / "artifacts" / "predict_patch.diff").write_text("+int a;\n+int b;\n")
    (mined / "result.json").write_text(json.dumps({"task_name": "task-a", "verifier_result": {"rewards": {"reward": 1.0}}}))
    written = tmp_path / "task-b__ghijkl2"
    a_transcript(written, [("Edit", {"file_path": "x.c", "old_string": "int z;", "new_string": "int a;\nint b;"})])
    (written / "artifacts").mkdir()
    (written / "artifacts" / "predict_patch.diff").write_text("+int a;\n+int b;\n")
    (written / "result.json").write_text(json.dumps({"task_name": "task-b", "verifier_result": {"rewards": {"reward": 1.0}}}))
    reference = "+int a;\n+int b;\n"
    assert provenance.trial_integrity(mined, reference)["problems"] == ["leaked_solution"]
    assert provenance.trial_integrity(written, reference)["problems"] == []
    failed = tmp_path / "task-c__ijklmn3"
    a_transcript(failed, [("Bash", {"command": "ls"})])
    (failed / "result.json").write_text(json.dumps({"task_name": "task-c", "verifier_result": {"rewards": {"reward": 0.0}}}))
    assert provenance.trial_integrity(failed, reference)["solved"] is False
    assert provenance.trial_integrity(written, None)["reference_overlap"] is None            # no reference on disk: no overlap to report


def test_tool_calls_of_other_scaffolds_are_read_from_the_neutral_trajectory_file(tmp_path):
    """OpenCode trials have no Claude Code transcript; Harbor's own trajectory file has every scaffold's calls."""
    trial = tmp_path / "task__abcdef1"
    (trial / "agent").mkdir(parents=True)
    steps = [{"step_id": "1", "source": "agent", "tool_calls": [
        {"tool_call_id": "c1", "function_name": "read", "arguments": {"filePath": "a.c"}},
        {"tool_call_id": "c2", "function_name": "bash", "arguments": {"command": "git apply /tmp/solution.patch"}}]},
        {"step_id": "2", "source": "agent", "message": "(tool use)", "tool_calls": "not a list"},
        {"step_id": "3", "source": "agent", "tool_calls": [{"tool_call_id": "c3", "function_name": "edit", "arguments": {"filePath": "a.c"}}]}]
    (trial / "agent" / "trajectory.json").write_text(json.dumps({"schema_version": "1", "steps": steps}))
    calls = provenance.transcript_calls(trial)
    assert [(c["name"], c["writes"]) for c in calls] == [("read", False), ("bash", True), ("edit", True)]
    assert calls[1]["parameters"] == {"command": "git apply /tmp/solution.patch"}
    assert [c["id"] for c in calls] == ["c1", "c2", "c3"]            # the id the gateway answered under, kept


def test_a_trial_whose_final_patch_was_never_captured_is_not_judged_by_it():
    """Older runs did not capture the patch. Absent is not empty: an empty patch is a no-op, a missing one says nothing."""
    assert provenance.integrity([], None, "") == [] and provenance.integrity([], "", "") == ["noop_solve"]
    trial = tmp_path_stub = None
    uncaptured = Path("/tmp/does-not-exist-anywhere")
    assert provenance.trial_integrity(uncaptured, "")["problems"] == []


def a_call(name: str, **parameters) -> dict:
    return {"name": name, "parameters": parameters}


def test_fidelity_tells_a_record_that_reproduces_the_accepted_calls_from_one_that_does_not():
    accepted = [a_call("Bash", command="ls"), a_call("Edit", file_path="a.c", old_string="x", new_string="y"), a_call("Bash", command="make")]
    exact = provenance.fidelity(accepted, accepted)
    assert (exact["recall"], exact["precision"], exact["missing"], exact["extra"], exact["verdict"]) == (1.0, 1.0, 0, 0, "exact")
    # spacing and the order of parameters are how a call is written down, not what it says
    reordered = [a_call("Bash", command="  ls\n"), a_call("Edit", new_string="y", file_path="a.c", old_string="x"), a_call("Bash", command="make")]
    assert provenance.fidelity(accepted, reordered)["verdict"] == "exact"
    # a transcript writes a list as Python does, a record as JSON does: the same list
    todos = [a_call("TodoWrite", todos="[{'content': 'Fix it', 'status': 'done'}]")]
    assert provenance.fidelity(todos, [a_call("todowrite", todos='[{"status": "done", "content": "Fix it"}]')])["verdict"] == "exact"
    lost = provenance.fidelity(accepted, accepted[:1] + accepted[2:])          # the edit is gone from the record
    assert (lost["verdict"], lost["missing"], lost["missing_writes"]) == ("lost_edits", 1, 1)
    extra = provenance.fidelity(accepted, accepted + [a_call("Bash", command="cat > f.c <<'EOF'\nint b;\nEOF")])
    assert (extra["verdict"], extra["extra"]) == ("extra", 1)              # a call the scaffold never accepted
    assert provenance.fidelity(accepted, accepted[:2] + [a_call("Read", file_path="x")])["verdict"] == "incomplete"


def test_exact_means_every_call_and_no_other_and_says_whether_the_order_was_kept():
    accepted = [a_call("Read", file_path="a.c"), a_call("Edit", file_path="a.c", old_string="x", new_string="y")] + [a_call("Bash", command=f"ls d{i}") for i in range(48)]
    exact = provenance.fidelity(accepted, list(accepted))
    assert exact["verdict"] == "exact" and exact["order_kept"] is True
    one_read_gone = provenance.fidelity(accepted, accepted[1:])                 # one read of fifty is gone: not exact
    assert (one_read_gone["verdict"], one_read_gone["missing"]) == ("incomplete", 1)
    reordered = provenance.fidelity(accepted, accepted[1:] + accepted[:1])       # the same calls in another order, as a parallel batch is written
    assert (reordered["verdict"], reordered["order_kept"]) == ("exact", False)
    both = provenance.fidelity(accepted, accepted[1:] + [a_call("Read", file_path="b.c")])
    assert both["verdict"] == "incomplete"                                      # something missing and something extra: the missing is named
    assert provenance.fidelity([], list(accepted))["verdict"] == "unknown"          # nothing accepted while the record has calls: unreadable, not extra
    # a trial whose transcript cannot be read is not a match, whatever either side holds
    assert provenance.fidelity(list(accepted), list(accepted), comparable=False)["verdict"] == "unknown"
    assert provenance.fidelity([], [], comparable=False)["verdict"] == "unknown"


def test_each_way_a_record_can_differ_from_what_the_scaffold_accepted_is_named():
    """The check compares calls as a multiset. What it does not compare: which result followed a call, and
    whether the ending is the agent's own. A record altered in those ways still reads as exact."""
    accepted = [a_call("Read", file_path="a.c"), a_call("Edit", file_path="a.c", old_string="x", new_string="y"),
                a_call("Bash", command="go test ./..."), a_call("Bash", command="git diff --stat")]
    cases = {
        "a read is gone": (accepted[1:], ("incomplete", False)),
        "the edit is gone": (accepted[:1] + accepted[2:], ("lost_edits", False)),
        "a call is written twice": (accepted + accepted[2:], ("extra", False)),
        "a call the agent never made": (accepted + [a_call("Bash", command="rm -rf build")], ("extra", False)),
        "two calls in a row are swapped": ([accepted[0], accepted[1], accepted[3], accepted[2]], ("exact", False)),
        "the same calls, spacing and parameter order aside": (
            [a_call("Read", file_path=" a.c"), a_call("Edit", new_string="y", file_path="a.c", old_string="x"),
             a_call("Bash", command="go  test ./..."), a_call("Bash", command="git diff --stat")], ("exact", True)),
    }
    for name, (recorded, expected) in cases.items():
        seen = provenance.fidelity(accepted, recorded)
        assert (seen["verdict"], seen["order_kept"]) == expected, name


def test_a_call_that_came_back_with_an_error_is_marked_so(tmp_path):
    trial = tmp_path / "owner__repo-1__abcdef1"
    a_transcript(trial, [("Edit", {"file_path": "a.c"}), ("Bash", {"command": "ls"}), ("Edit", {"file_path": "b.c"})], failed={0})
    calls = provenance.transcript_calls(trial)
    assert [call["failed"] for call in calls] == [True, False, False]
    # a command that ran and failed is an ordinary observation, which a record keeps
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "go test"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "exit status 1\nFAIL pkg/dialer"}]}},
    ]))
    assert [call["failed"] for call in provenance.transcript_calls(trial)] == [False]
    # an error that names no call marks nothing: calls without ids are not refused by association
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "a.c"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "other", "content": "<tool_use_error>refused"},
                                                {"type": "tool_result", "content": "<tool_use_error>no id here"}]}},
    ]))
    assert [call["failed"] for call in provenance.transcript_calls(trial)] == [False]


def test_fidelity_does_not_expect_the_calls_that_failed(tmp_path):
    """The converter leaves out a call that came back with an error. That is a choice; losing the
    calls that succeeded alongside it is not."""
    trial = tmp_path / "owner__repo-1__abcdef1"
    a_transcript(trial, [("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"}),
                         ("Edit", {"file_path": "b.c", "old_string": "x", "new_string": "y"}),
                         ("Edit", {"file_path": "c.c", "old_string": "x", "new_string": "y"})], failed={0})
    accepted = provenance.transcript_calls(trial)
    kept = [accepted[1], accepted[2]]                                          # the record kept the two that succeeded
    result = provenance.fidelity(accepted, kept)
    assert (result["verdict"], result["failed_not_expected"], result["missing_writes"]) == ("exact", 1, 0)
    lost = provenance.fidelity(accepted, [accepted[2]])
    assert (lost["verdict"], lost["missing_writes"]) == ("lost_edits", 1)


def test_a_record_s_tool_calls_are_read_from_its_answers():
    record = {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "q"},
                           {"role": "assistant", "content": "<tool_call>\n<function=Bash>\n<parameter=command>\nls\n</parameter>\n</function>\n</tool_call>"
                                                                 "<tool_call>\n<function=Edit>\n<parameter=file_path>a.c</parameter>\n</function>\n</tool_call>"},
                           {"role": "user", "content": "ok"}, {"role": "assistant", "content": "Done."}]}
    assert [(call["name"], call["writes"]) for call in provenance.record_calls(record)] == [("Bash", False), ("Edit", True)]
