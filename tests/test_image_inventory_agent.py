"""blocks/curator/scripts/image_inventory_agent.py: what a task image holds of the task's history and of the
reference change.

The Oracle and the NOP agents show that a task is still valid; neither looks at whether the fix can be read.
The inventory agent does only that, from inside a container built from the image. These tests cover the parts
that run on the host: which lines of the reference change are looked for, which files it touches, where the
repository is, and how a listing is read back.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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


def test_a_listing_is_read_back_into_what_it_found():
    listing = """== 446 line(s) of the reference change looked for, in 12 touched and 8 added file(s)
== git stores: store | commits | HEAD (author: subject) | remotes
/app/src/.git | 1 | harbor: harbor predict_patch baseline |
/opt/vendor/.git | 40 | Someone: a commit | https://github.com/o/vendor.git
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
    found = agent.read_listing(listing)
    assert found == {"lines": 446, "touched": 12, "added": 8, "exit": 0, "remnants": ["/tmp/bug.patch"],
                     "touched_with_lines": ["src/x.c"], "added_present": ["tests/y.c"],
                     "outside": [{"path": "/app/head_tests/x.java", "lines": 12}, {"path": "/usr/include/a.h:2", "lines": 2}],
                     "stores": [{"store": "/app/src/.git", "commits": "1", "head": "harbor: harbor predict_patch baseline", "remotes": [], "baseline": True},
                                {"store": "/opt/vendor/.git", "commits": "40", "head": "Someone: a commit", "remotes": ["https://github.com/o/vendor.git"], "baseline": False}]}
    assert agent.git_findings(found) == {"other_stores": ["/opt/vendor/.git"], "remnants": ["/tmp/bug.patch"]}
    empty = agent.read_listing("== 10 line(s) of the reference change looked for, in 2 touched and 0 added file(s)\n== end\n== exit 0\n")
    assert agent.git_findings(empty) == {} and empty["stores"] == []
    # a repository the Curator's repair made again holds one commit by legoflow and no remote: as little to read as Harbor's own
    made = agent.read_listing("== git stores: store | commits | HEAD (author: subject) | remotes\n/app/src/.git | 1 | legoflow: baseline | \n== end\n== exit 0\n")
    assert made["stores"][0]["baseline"] is True and agent.git_findings(made) == {}
    clone = agent.read_listing("== git stores: store | commits | HEAD | remotes\n/app/src/.git | 1 | legoflow: baseline | https://github.com/o/r.git\n"
                               "/app/src/.git | 1 | Someone: the fixed commit | \n== end\n== exit 0\n")
    assert [store["baseline"] for store in clone["stores"]] == [False, False]      # a remote, or another commit, is history
    assert agent.read_listing("== git stores: store | commits | HEAD (author: subject) | remotes\n/app/src/.git |  |  | \n== end\n")["stores"][0]["baseline"] is False
