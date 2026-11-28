#!/usr/bin/env python3
"""What a task image holds of the task's history and of the reference change, read from inside the image.

The Oracle and the NOP agents show that a task is still valid; neither looks at whether the fix can be read.
This Harbor agent does only that. It changes nothing in the environment but three files under /tmp, which it
removes. It lists every git store the image holds with what is in it, the patch remnants, the files the
reference change touches that hold a line it adds, the files it adds that are already there, and the files
outside the repository that hold two or more of its lines. The listing is written to the trial's
`agent/inventory.txt` and is read back with `read_listing`.

    PYTHONPATH=<this directory> harbor run --path <tasks> --agent-import-path image_inventory_agent:InventoryAgent \\
        --disable-verification --jobs-dir <jobs> --job-name <run>

Harbor makes its own repository in the task's directory when a trial starts (the baseline it measures a
trial's patch against), so a `.git` there is expected: what tells it from the clone's is what it holds, one
commit by Harbor and no remote. A repository that `repair_leaky_images.py --recipe re-init` made again holds
as little: one commit, by legoflow, and no remote. Either counts here as the baseline. Harbor hands an agent brought in by its import path neither the task directory
nor the trial's paths; the task directory is read from the trial's own `config.json`, which lies beside the
logs directory Harbor gives.

The lines looked for are lines the reference change adds that are long enough to be its own; a line found in
a file outside the repository is a sign, not a proof: a build output, a copy of the fixed tests and an
unrelated file that shares two lines all look the same here.
"""
from __future__ import annotations

import base64
import json
import re
import shlex
from pathlib import Path

try:
    from harbor.agents.base import BaseAgent
    from harbor.environments.base import BaseEnvironment
    from harbor.models.agent.context import AgentContext
except ImportError:                                  # a host that only reads listings back has no Harbor
    BaseAgent = object

WORD = re.compile(r"[A-Za-z_]{4,}")
UBIQUITOUS = re.compile(r"^(?:[#*]|//|import\b|from\b|package\b|using\b|require\b|include\b|endif\b|ifdef\b|ifndef\b)")
SECTIONS = {"git stores:": "stores", "patch remnants": "remnants", "files the reference change touches": "touched_with_lines",
            "files the reference change adds that are already": "added_present", "files outside the directory": "outside"}

INVENTORY = """REPO="$1"
echo "== git stores: store | commits | HEAD (author: subject) | remotes"
{ find / -xdev -name .git -not -path '/proc/*' 2>/dev/null
  find / -xdev -type d -name objects -not -path '/proc/*' 2>/dev/null | while read -r dir; do parent=$(dirname "$dir"); [ -e "$parent/HEAD" ] && echo "$parent"; done
} | sort -u | head -200 | while read -r store; do
  work=$(dirname "$store")
  echo "$store | $(git -C "$work" rev-list --all --count 2>/dev/null) | $(git -C "$work" log -1 --format='%an: %s' 2>/dev/null) | $(git -C "$work" remote -v 2>/dev/null | awk '{print $2}' | sort -u | tr '\\n' ' ')"
done
echo "== patch remnants"
find / -xdev \\( -name bug.patch -o -name '*.rej' -o -name '*.orig' -o -name 'repo.tar.gz' \\) 2>/dev/null | head -100
echo "== files the reference change touches that hold a line it adds"
while read -r file; do [ -f "$REPO/$file" ] && grep -qIF -f /tmp/reference-lines.txt "$REPO/$file" && echo "$file"; done < /tmp/touched-paths.txt
echo "== files the reference change adds that are already in the directory"
while read -r file; do [ -f "$REPO/$file" ] && echo "$file"; done < /tmp/added-paths.txt
echo "== files outside the directory holding two or more lines the reference change adds: path | lines"
grep -rcIF -f /tmp/reference-lines.txt / --exclude-dir=proc --exclude-dir=sys --exclude-dir=dev --exclude-dir=logs --exclude-dir=run \\
  --exclude=reference-lines.txt --exclude=touched-paths.txt --exclude=added-paths.txt 2>/dev/null \\
  | awk -v prefix="$REPO/" '!index($0, prefix) && $NF + 0 >= 2' | head -300
rm -f /tmp/reference-lines.txt /tmp/touched-paths.txt /tmp/added-paths.txt
echo "== end"
"""


def reference_lines(patch: str) -> list[str]:
    """Lines the reference change adds that could identify it.

    A line counts when it is 20 characters or more and its words of four letters or longer add up to twelve
    letters, and it is not a comment, a preprocessor line or an import: those are found all over a repository
    and all over a system. A line the change also removes, or leaves in place, is not introduced by it and
    does not count.
    """
    added, other = [], set()
    for line in patch.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        body = line[1:].rstrip() if line[:1] in "+- " else line.rstrip()
        if line.startswith("+"):
            added.append(body.strip())
        else:
            other.add(body.strip())
    return sorted({line for line in added
                   if len(line) >= 20 and sum(map(len, WORD.findall(line))) >= 12 and not UBIQUITOUS.match(line) and line not in other})


def touched_paths(patch: str) -> tuple[list[str], list[str]]:
    """The files the reference change touches, and those it adds, both relative to the repository."""
    touched, added = [], []
    for line in patch.splitlines():
        if line.startswith("--- ") and line.rstrip().endswith("/dev/null"):
            added.append(None)
        elif line.startswith("+++ ") and not line[4:].startswith('"'):
            path = line[4:].split("\t")[0]
            touched.append(path[2:] if path.startswith("b/") else path)
            if added and added[-1] is None:
                added[-1] = touched[-1]
    return touched, [path for path in added if path]


def repository(dockerfile: str) -> str:
    """The directory the image ends in: where the task's repository is and the trial starts."""
    workdirs = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("WORKDIR ")]
    return workdirs[-1] if workdirs else "/app/src"


def read_listing(text: str) -> dict:
    """What an inventory listing found: its git stores (Harbor's own baseline marked as such), the rest, and its exit code."""
    found: dict = {"lines": None, "touched": None, "added": None, "exit": None, "stores": [], "remnants": [],
                   "touched_with_lines": [], "added_present": [], "outside": []}
    section = None
    for line in text.splitlines():
        if line.startswith("== exit "):
            found["exit"] = int(line.split()[-1])
        elif "line(s) of the reference change" in line:
            found.update(zip(("lines", "touched", "added"), [int(word) for word in line.replace(",", "").split() if word.isdigit()][:3] + [None] * 3))
        elif line.startswith("== "):
            section = next((key for start, key in SECTIONS.items() if line[3:].startswith(start)), None)
        elif section and line.strip():
            if section == "stores":
                text = line.strip()
                while text.endswith("|"):                   # no remote leaves the line on its separator
                    text = text.rstrip("|").rstrip()
                store, commits, head, remotes = (text.split(" | ") + [""] * 4)[:4]
                made_anew = head.startswith("harbor:") or head == "legoflow: baseline"    # Harbor's own, or the repair's
                found["stores"].append({"store": store, "commits": commits, "head": head, "remotes": remotes.split(),
                                        "baseline": commits == "1" and made_anew and not remotes.split()})
            elif section == "outside":
                path, _, count = line.rpartition(" | ")
                found["outside"].append({"path": path, "lines": int(count) if count.isdigit() else 0})
            else:
                found[section].append(line.strip())
    return found


def git_findings(found: dict) -> dict:
    """What a repair of the image's git state was meant to remove and the image still holds."""
    kept = {}
    if other := [store["store"] for store in found["stores"] if not store["baseline"]]:
        kept["other_stores"] = other
    if found["remnants"]:
        kept["remnants"] = found["remnants"]
    return kept


class InventoryAgent(BaseAgent):                     # type: ignore[misc,valid-type]
    @staticmethod
    def name() -> str:
        return "inventory"

    def __init__(self, logs_dir: Path, model_name: str | None = None, **kwargs):
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)

    def version(self) -> str:
        return "1.0.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        return

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        task_dir = Path(json.loads((self.logs_dir.parent / "config.json").read_text())["task"]["path"])
        patch = (task_dir / "solution" / "fix.patch").read_text(errors="replace")
        touched, added = touched_paths(patch)
        dockerfile = (task_dir / "environment" / "Dockerfile").read_text(errors="replace")
        uploads = [f"echo {base64.b64encode(chr(10).join(lines).encode()).decode()} | base64 -d > /tmp/{name}"
                   for name, lines in (("reference-lines.txt", reference_lines(patch)), ("touched-paths.txt", touched), ("added-paths.txt", added))]
        result = await environment.exec(command=" && ".join(uploads + ["sh -c " + shlex.quote(INVENTORY) + " " + shlex.quote(repository(dockerfile))]), user="root")
        if environment.is_mounted:
            (self.logs_dir / "inventory.txt").touch()
        (self.logs_dir / "inventory.txt").write_text(
            f"== {len(reference_lines(patch))} line(s) of the reference change looked for, in {len(touched)} touched and {len(added)} added file(s)\n"
            + (result.stdout or "") + f"\n== exit {result.return_code}\n", encoding="utf-8")
