#!/usr/bin/env python3
"""What a task image holds of the task's history and of the reference change, read from inside the image.

The Oracle and the NOP agents show that a task is still valid; neither looks at whether the fix can be read.
This Harbor agent does only that. It changes nothing in the environment but five files under /tmp, which it
removes. It writes a listing to the trial's `agent/inventory.txt`, and `read_listing` reads it back:

- every git store the image holds, with its number of commits, its HEAD, its remotes, which of the task's
  fixed commits it holds (`fixed_commits`, the 40-hex ids its Dockerfile fetches), and whether one of its
  remotes is the task's own repository (`own_repositories`: the repository cloned into the task's directory);
- the patch remnants: `*.orig`, `*.rej`, `bug.patch` and `repo.tar.gz` under the task's directory, and
  `bug.patch` and `repo.tar.gz` anywhere;
- the files the reference change touches that hold a line it adds, the files it adds that are already there,
  and the files outside the task's directory that hold two or more of its lines.

`git_findings` names what a repair of the image's git state was meant to remove and the image still holds: a
store with a fixed commit in it, a store of the task's own repository besides the baseline, a patch remnant.
A dependency's repository (a cargo or uv cache, a meson subproject, a vendored library) holds a history of
its own and is not a finding. Harbor makes its own one-commit repository in the task's directory when a trial
starts, and `repair_leaky_images.py --recipe re-init` makes another: either is the baseline.

    PYTHONPATH=<this directory> harbor run --path <tasks> --agent-import-path image_inventory_agent:InventoryAgent \\
        --disable-verification --jobs-dir <jobs> --job-name <run>

Harbor hands an agent brought in by its import path neither the task directory nor the trial's paths; the
task directory is read from the trial's own `config.json`, which lies beside the logs directory Harbor gives.

The lines looked for are lines the reference change adds that are long enough to be its own. A line found
outside the task's directory is a sign, not a proof: a build output, a copy of the fixed tests and an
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
COMMIT = re.compile(r"\b[0-9a-f]{40}\b")
# base64 characters per upload: one argument of a command is at most 128 KiB under linux/amd64, and a large
# reference change is looked for through thousands of lines; a whole number of base64 groups, so a piece decodes alone
PIECE = 96_000
CLONED = re.compile(r"(?:github\.com[:/]|gitlab\.com[:/]|bitbucket\.org[:/])([\w.-]+/[\w.-]+?)(?:\.git)?(?=[\s\"']|$)")
UBIQUITOUS = re.compile(r"^(?:[#*]|//|import\b|from\b|package\b|using\b|require\b|include\b|endif\b|ifdef\b|ifndef\b)")
SECTIONS = {"git stores:": "stores", "patch remnants": "remnants", "files the reference change touches": "touched_with_lines",
            "files the reference change adds that are already": "added_present", "files outside the directory": "outside"}

INVENTORY = r"""REPO="$1"; ROOT="$2"; SCRATCH="$3"
echo "== repository $REPO"
echo "== git stores: store | commits | HEAD (author: subject) | remotes | fixed commits held | own"
{ find "$ROOT" -xdev -name .git -not -path '/proc/*' 2>/dev/null
  find "$ROOT" -xdev -type d -name objects -not -path '/proc/*' 2>/dev/null | while read -r dir; do parent=$(dirname "$dir"); [ -e "$parent/HEAD" ] && echo "$parent"; done
} | sort -u | head -200 | while read -r store; do
  case "$store" in */.git) work=$(dirname "$store") ;; *) work="$store" ;; esac
  remotes=$(git -C "$work" remote -v 2>/dev/null | awk '{print $2}' | sort -u | tr '\n' ' ')
  held=""
  while read -r sha; do
    [ -n "$sha" ] && git -C "$work" cat-file -e "$sha^{commit}" 2>/dev/null && held="$held$sha,"
  done < "$SCRATCH/fixed-commits.txt"
  [ -n "$held" ] || held="-"
  own="-"
  for remote in $remotes; do
    name=$(printf '%s' "$remote" | sed -E 's#^(https?://[^/]+/|ssh://git@[^/]+/|git@[^/]+:)##; s#\.git$##')
    grep -qxF "$name" "$SCRATCH/own-repos.txt" && own="own"
  done
  echo "$store | $(git -C "$work" rev-list --all --count 2>/dev/null) | $(git -C "$work" log -1 --format='%an: %s' 2>/dev/null) | $remotes | $held | $own"
done
echo "== patch remnants"
find "$REPO" -xdev \( -name '*.rej' -o -name '*.orig' -o -name 'bug.patch' -o -name 'repo.tar.gz' \) 2>/dev/null | head -100
find "$ROOT" -xdev \( -name bug.patch -o -name 'repo.tar.gz' \) -not -path "$REPO/*" -not -path '/proc/*' 2>/dev/null | head -100
echo "== files the reference change touches that hold a line it adds"
while read -r file; do [ -f "$REPO/$file" ] && grep -qIF -f "$SCRATCH/reference-lines.txt" "$REPO/$file" && echo "$file"; done < "$SCRATCH/touched-paths.txt"
echo "== files the reference change adds that are already in the directory"
while read -r file; do [ -f "$REPO/$file" ] && echo "$file"; done < "$SCRATCH/added-paths.txt"
echo "== files outside the directory holding two or more lines the reference change adds: path | lines"
grep -rcIF -f "$SCRATCH/reference-lines.txt" "$ROOT/" --exclude-dir=proc --exclude-dir=sys --exclude-dir=dev --exclude-dir=logs --exclude-dir=run \
  --exclude=reference-lines.txt --exclude=touched-paths.txt --exclude=added-paths.txt --exclude=own-repos.txt --exclude=fixed-commits.txt 2>/dev/null \
  | awk -v prefix="$REPO/" '{ n = match($0, /:[0-9]+$/); if (n && !index($0, prefix) && substr($0, n + 1) + 0 >= 2) print substr($0, 1, n - 1) " | " substr($0, n + 1) }' | head -300
rm -f "$SCRATCH/reference-lines.txt" "$SCRATCH/touched-paths.txt" "$SCRATCH/added-paths.txt" "$SCRATCH/own-repos.txt" "$SCRATCH/fixed-commits.txt"
echo "== end"
"""


def fixed_commits(dockerfile: str) -> list[str]:
    """The commits a task's Dockerfile names, at which the fixed tree can be found: the ids it fetches or checks out."""
    return sorted(set(COMMIT.findall(dockerfile)))


CLONE = re.compile(r"\bgit\s+clone\s+(.+)")
OPTIONS_WITH_A_VALUE = {"--depth", "--branch", "-b", "--revision", "--jobs", "-j", "--shallow-since", "--shallow-exclude", "--template",
                        "--reference", "--filter", "--server-option", "-o", "--upload-pack", "-u", "--config", "-c", "--separate-git-dir"}


def own_repositories(dockerfile: str) -> set[str]:
    """The task's own repository, as `owner/repository`: the one cloned into the directory the image ends in.
    A second clone in the same Dockerfile (test binaries, a tool) is another repository, with another history."""
    directory = Path(repository(dockerfile)).name
    own = set()
    for line in dockerfile.splitlines():
        found = CLONE.search(line)
        if not found:
            continue
        operands, skip = [], False
        for word in found.group(1).split():
            if skip:
                skip = False
            elif word in OPTIONS_WITH_A_VALUE:
                skip = True
            elif not word.startswith("-"):
                operands.append(word)
        if not operands:
            continue
        url = operands[0]
        destination = operands[1] if len(operands) > 1 else url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        if Path(destination).name == directory:
            own |= {match.lower() for match in CLONED.findall(url)}
    return own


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
    """What an inventory listing found: its git stores (the baseline marked as such, the fixed commits each holds,
    whether it is the task's own repository), the rest, and its exit code."""
    found: dict = {"repository": None, "lines": None, "touched": None, "added": None, "exit": None, "stores": [], "remnants": [],
                   "touched_with_lines": [], "added_present": [], "outside": []}
    section = None
    for line in text.splitlines():
        if line.startswith("== repository "):
            found["repository"] = line[len("== repository "):].strip()
        elif line.startswith("== exit "):
            found["exit"] = int(line.split()[-1])
        elif "line(s) of the reference change" in line:
            found.update(zip(("lines", "touched", "added"), [int(word) for word in line.replace(",", "").split() if word.isdigit()][:3] + [None] * 3))
        elif line.startswith("== "):
            section = next((key for start, key in SECTIONS.items() if line[3:].startswith(start)), None)
        elif section and line.strip():
            if section == "stores":
                parts = [part.strip() for part in line.split("|")]
                if len(parts) < 4:
                    continue
                store, commits = parts[0], parts[1]
                if len(parts) >= 6:
                    head, remotes = " | ".join(parts[2:-3]), parts[-3]
                    fixed = [] if parts[-2] == "-" else [sha for sha in parts[-2].split(",") if sha]
                    own = {"own": True, "-": False}.get(parts[-1])
                else:                                   # a listing made before it said what a store holds
                    head, remotes, fixed, own = " | ".join(parts[2:-1]), parts[-1], None, None
                made_anew = head.startswith("harbor:") or head == "legoflow: baseline"    # Harbor's own, or the repair's
                found["stores"].append({"store": store, "commits": commits, "head": head, "remotes": remotes.split(),
                                        "baseline": commits == "1" and made_anew and not remotes, "fixed": fixed, "own": own})
            elif section == "outside":
                path, _, count = line.rpartition(" | ")
                found["outside"].append({"path": path, "lines": int(count) if count.isdigit() else 0})
            else:
                found[section].append(line.strip())
    found["remnants"].sort()
    return found


def git_findings(found: dict) -> dict:
    """What a repair of the image's git state was meant to remove and the image still holds."""
    stores = found["stores"]
    kept = {}
    if holds := [store["store"] for store in stores if store.get("fixed")]:
        kept["holds_fixed_commit"] = holds
    here = found["repository"]
    if own := [store["store"] for store in stores if not store["baseline"] and (store.get("own") or here and store["store"] == f"{here}/.git")]:
        kept["own_history"] = own                # a clone of the task's repository elsewhere, or its own .git not made anew
    if found["remnants"]:
        kept["remnants"] = found["remnants"]
    if unchecked := [store["store"] for store in stores if store.get("fixed") is None or store.get("own") is None]:
        kept["unchecked"] = unchecked                 # a listing made before it said what a store holds
    return kept


class InventoryAgent(BaseAgent):                     # type: ignore[misc,valid-type]
    @staticmethod
    def name() -> str:
        return "inventory"

    def __init__(self, logs_dir: Path, model_name: str | None = None, **kwargs):
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)

    def version(self) -> str:
        return "1.1.2"

    async def setup(self, environment: BaseEnvironment) -> None:
        return

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        task_dir = Path(json.loads((self.logs_dir.parent / "config.json").read_text())["task"]["path"])
        patch = (task_dir / "solution" / "fix.patch").read_text(errors="replace")
        dockerfile = (task_dir / "environment" / "Dockerfile").read_text(errors="replace")
        own = sorted(own_repositories(dockerfile))
        fixed = fixed_commits(dockerfile)
        touched, added = touched_paths(patch)
        looked_for = reference_lines(patch)

        def record(text: str) -> None:
            if environment.is_mounted:
                (self.logs_dir / "inventory.txt").touch()
            (self.logs_dir / "inventory.txt").write_text(text, encoding="utf-8")

        for name, lines in (("reference-lines.txt", looked_for), ("touched-paths.txt", touched), ("added-paths.txt", added),
                            ("own-repos.txt", own), ("fixed-commits.txt", fixed)):
            encoded = base64.b64encode(chr(10).join(lines).encode()).decode()
            for start in range(0, max(len(encoded), 1), PIECE):             # an empty file is made too
                sent = await environment.exec(command=f"echo {encoded[start:start + PIECE]} | base64 -d {'>' if start == 0 else '>>'} /tmp/{name}", user="root")
                if sent.return_code != 0:                                    # a file that is not whole would make the listing say too little
                    record(f"== exit {sent.return_code}\n")
                    return
        result = await environment.exec(command=f"sh -c {shlex.quote(INVENTORY)} sh {repository(dockerfile)} / /tmp", user="root")   # `sh -c` gives its first operand to $0
        record(f"== {len(looked_for)} line(s) of the reference change looked for, in {len(touched)} touched and {len(added)} added file(s); "
               f"{len(fixed)} fixed commit(s) and {len(own)} own repositories read from the Dockerfile\n" + (result.stdout or "") + f"\n== exit {result.return_code}\n")
