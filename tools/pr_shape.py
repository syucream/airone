"""Summarize how much of a branch a reviewer has to read before opening a PR.

The report splits the diff against the PR target into hand-written code, tests,
documentation and generated files, lists the areas the code touches, and flags
commits that only change whitespace. It is advisory: the exit status is 0
unless ``--strict`` is given and the code exceeds the budget.

    uv run python -m tools.pr_shape --base upstream/master
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath

DEFAULT_BUDGET = 400
CATEGORIES = ("code", "test", "docs", "generated")
TEST_PATTERN = re.compile(
    r"(^|/)(tests?|e2e|__snapshots__)/|(^|/)test_[^/]*\.py$|\.(test|spec|live-spec)\.[jt]sx?$"
)
DOC_PATTERN = re.compile(r"(^|/)docs?/|\.(md|rst)$")


@dataclass
class FileChange:
    path: str
    added: int
    deleted: int
    category: str

    @property
    def changed(self) -> int:
        return self.added + self.deleted


@dataclass
class Report:
    base: str
    head: str
    budget: int
    totals: dict[str, int]
    areas: list[str]
    whitespace_only_commits: list[str]
    files: list[FileChange] = field(default_factory=list)

    @property
    def over_budget(self) -> bool:
        return self.totals["code"] > self.budget


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def generated_paths(paths: list[str]) -> set[str]:
    """Return the paths that .gitattributes marks as linguist-generated."""
    if not paths:
        return set()
    out = subprocess.run(
        ["git", "check-attr", "--stdin", "-z", "linguist-generated"],
        input="\0".join(paths) + "\0",
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    fields = out.split("\0")
    return {fields[i] for i in range(0, len(fields) - 2, 3) if fields[i + 2] in ("set", "true")}


def classify(path: str, generated: set[str]) -> str:
    if path in generated:
        return "generated"
    if DOC_PATTERN.search(path):
        return "docs"
    if TEST_PATTERN.search(path):
        return "test"
    return "code"


def area(path: str) -> str:
    """Group a path by the part of the system a reviewer would need to know."""
    parts = PurePosixPath(path).parts
    if len(parts) > 3 and parts[:2] == ("frontend", "src"):
        return "/".join(parts[:3])
    return parts[0] if len(parts) > 1 else "(root)"


def parse_numstat(output: str) -> list[tuple[str, int, int]]:
    """Parse ``git diff --numstat -z`` output; binary files count as one line."""
    entries = []
    fields = output.split("\0")
    i = 0
    while i < len(fields) and fields[i]:
        added, deleted, path = fields[i].split("\t", 2)
        if path == "":  # rename or copy: the old and new paths follow
            path = fields[i + 2]
            i += 3
        else:
            i += 1
        entries.append(
            (path, 1 if added == "-" else int(added), 1 if deleted == "-" else int(deleted))
        )
    return entries


def whitespace_only_commits(base: str, head: str) -> list[str]:
    commits = git("rev-list", "--no-merges", "--reverse", f"{base}..{head}").split()
    found = []
    for commit in commits:
        changed = git("diff", "--name-only", f"{commit}^", commit).strip()
        semantic = git("diff", "-w", "--ignore-blank-lines", "--name-only", f"{commit}^", commit)
        if changed and not semantic.strip():
            found.append(git("log", "-1", "--format=%h %s", commit).strip())
    return found


def build_report(base: str, head: str, budget: int) -> Report:
    merge_base = git("merge-base", base, head).strip()
    entries = parse_numstat(git("diff", "--numstat", "-z", "-M", merge_base, head))
    generated = generated_paths([path for path, _, _ in entries])
    files = [FileChange(p, a, d, classify(p, generated)) for p, a, d in entries]
    totals = Counter({category: 0 for category in CATEGORIES})
    for change in files:
        totals[change.category] += change.changed
    areas = sorted({area(f.path) for f in files if f.category == "code"})
    return Report(
        base=base,
        head=head,
        budget=budget,
        totals=dict(totals),
        areas=areas,
        whitespace_only_commits=whitespace_only_commits(merge_base, head),
        files=files,
    )


def render(report: Report) -> str:
    lines = [f"Diff of {report.head} against {report.base} (changed lines, added + deleted):"]
    for category in CATEGORIES:
        count = sum(1 for f in report.files if f.category == category)
        lines.append(f"  {category:<10}{report.totals[category]:>7}  in {count} files")
    lines.append(f"Code areas: {', '.join(report.areas) or '(none)'}")
    hints = []
    if report.over_budget:
        hints.append(
            f"Code changes exceed {report.budget} lines. Look for a part that can land "
            "first on its own: a refactor, a new helper with its tests, or one area."
        )
    if len(report.areas) > 3:
        hints.append("Code spans more than three areas. Check that they serve one purpose.")
    if report.totals["code"] and not report.totals["test"]:
        hints.append("No test changes. Say in the PR how the change was verified.")
    for commit in report.whitespace_only_commits:
        hints.append(f"Whitespace-only commit, consider a separate PR: {commit}")
    lines.extend(f"- {hint}" for hint in hints)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="upstream/master", help="PR target ref")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    parser.add_argument("--strict", action="store_true", help="exit 1 when code exceeds the budget")
    args = parser.parse_args(argv)
    try:
        report = build_report(args.base, args.head, args.budget)
    except subprocess.CalledProcessError as error:
        sys.stderr.write(f"{error.stderr.strip() or error}\n")
        return 2
    if args.json:
        payload = asdict(report) | {"over_budget": report.over_budget}
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        sys.stdout.write(render(report) + "\n")
    return 1 if args.strict and report.over_budget else 0


if __name__ == "__main__":
    sys.exit(main())
