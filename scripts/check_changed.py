"""Run the checks that the changed files need: `make check-changed`.

The script compares the branch with its base branch. A file it recognizes brings its own checks. Any
file it does not recognize runs the full check, `make check`. A file is recognized when it is a
listed doc, a Python test, a file that a test uses directly or through other files, or part of an
area in the map.

Every fact about this repo is in scripts/check_map.toml, whose comments explain each key. The master
copy of this script is in template-python-service; other repos hold it unchanged.

The overnight gate sets CHECK_CHANGED_SINCE to the newest commit of the branch that already passed.
Each ticket is then judged by its own changes. The full check before merge covers the whole branch.

Usage: python scripts/check_changed.py [--explain]    (from the repo root)
--explain prints the choice and runs nothing. No option picks a lighter level.
Exit: 0 passed, 1 a check failed, 2 refused or a bad map; the full check's own code otherwise.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAP = "scripts/check_map.toml"
SINCE = "CHECK_CHANGED_SINCE"
FULL_NAMES = {
    "conftest.py",
    "Makefile",
    "uv.lock",
    "package-lock.json",
    "package.json",
    "pyproject.toml",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "mypy.ini",
    "ruff.toml",
    ".ruff.toml",
}
FULL_FILES = {"scripts/check_changed.py", MAP}
FULL_FOLDERS = (".githooks/", ".github/")
TOP_KEYS = {
    "base": str,
    "python_dir": str,
    "test_roots": list,
    "source_roots": list,
    "code": bool,
    "docs": list,
    "pytest_args": list,
    "not_doc_readers": list,
    "docs_tests": list,
    "always_tests": list,
    "steps": list,
    "areas": list,
}
STEP_KEYS = {"name": str, "run": list, "cwd": str, "code_only": bool, "changed": str}
AREA_KEYS = {"paths": list, "tests": list, "run": list}


class BadMap(ValueError):
    """The map or the commit to compare with is not usable."""


@dataclass
class Plan:
    """What to run. `full` holds the reason for the full check, or None."""

    full: str | None = None
    changed: set[str] = field(default_factory=set)
    untracked: set[str] = field(default_factory=set)
    tests: set[str] = field(default_factory=set)
    areas: list[dict[str, Any]] = field(default_factory=list)
    docs_only: bool = False


def check_table(
    table: object, keys: Mapping[str, type], required: Iterable[str], where: str
) -> None:
    """Raise BadMap unless table holds only known keys with the right types."""
    if not isinstance(table, dict):
        raise BadMap(f"{where} must be a table")
    for key, value in table.items():
        if key not in keys:
            raise BadMap(f"{where}: unknown key {key!r}")
        if not isinstance(value, keys[key]):
            raise BadMap(f"{where}: {key} must be a {keys[key].__name__}")
        texts = key not in ("steps", "areas") and not (keys is AREA_KEYS and key == "run")
        if texts and isinstance(value, list) and not all(isinstance(item, str) for item in value):
            raise BadMap(f"{where}: {key} must hold only strings")
    for key in required:
        if not table.get(key):
            raise BadMap(f"{where}: {key} is missing or empty")


def load_map(root: Path) -> dict[str, Any]:
    """Read and check the map."""
    try:
        data = tomllib.loads((root / MAP).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise BadMap(f"cannot read {MAP}: {exc}") from exc
    check_table(data, TOP_KEYS, ("base", "steps"), MAP)
    for step in data["steps"]:
        check_table(step, STEP_KEYS, ("name", "run"), "steps")
    for area in data.get("areas", []):
        check_table(area, AREA_KEYS, ("paths",), "areas")
        if not area.get("tests") and not area.get("run"):
            raise BadMap(f"areas: {area['paths']} needs tests or run")
        for command in area.get("run", []):
            if (
                not command
                or not isinstance(command, list)
                or not all(isinstance(word, str) for word in command)
            ):
                raise BadMap("areas: run must be a list of commands, each a list of strings")
    return {"python_dir": ".", "code": True, **data}


def matches(path: str, patterns: Iterable[str]) -> bool:
    """Match a path against globs: `**` crosses folders and `*` does not."""
    parts = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
    return any(
        re.fullmatch(
            "".join(parts.get(t, re.escape(t)) for t in re.split(r"(\*\*/|\*\*|\*)", pattern)), path
        )
        for pattern in patterns
    )


def git(root: Path, *args: str, codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    """Run git and raise on an exit code that is not expected."""
    result = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, errors="surrogateescape"
    )
    if result.returncode not in codes:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def names(root: Path, *args: str) -> set[str]:
    """Return the paths a git command lists."""
    return {name for name in git(root, *args, "-z").stdout.split("\0") if name}


def merge_base(root: Path, base: str) -> str | None:
    """Return the newest commit shared with either copy of the base branch, or None when unsure.

    Either copy can be stale. The older shared commit would hide code that the branch turns back.
    """
    newest: str | None = None
    for ref in (f"refs/remotes/origin/{base}", f"refs/heads/{base}"):
        if git(root, "show-ref", "--verify", "--quiet", ref, codes=(0, 1)).returncode:
            continue
        shared = git(root, "merge-base", "HEAD", ref, codes=(0, 1)).stdout.strip()
        if not shared:
            return None
        ancestor = ("merge-base", "--is-ancestor")
        if newest is None or not git(root, *ancestor, newest, shared, codes=(0, 1)).returncode:
            newest = shared
        elif git(root, *ancestor, shared, newest, codes=(0, 1)).returncode:
            return None
    return newest


def changed_files(root: Path, base: str) -> set[str]:
    """Return tracked paths that differ from base in HEAD, the index or the work tree.

    The three are read apart, because an edit undone in one can still be present in another.
    """
    diff = ("diff", "--name-only", "--no-renames")
    return (
        names(root, *diff, base, "HEAD")
        | names(root, *diff, "--cached", base)
        | names(root, *diff, base)
    )


def is_test(path: str, roots: Iterable[str]) -> bool:
    """Say whether path is a Python test file under a test root."""
    named = re.fullmatch(r"(test_.*|.*_test)\.py", Path(path).name) is not None
    return named and path.startswith(tuple(f"{root.rstrip('/')}/" for root in roots))


def module_of(path: str, roots: Iterable[str]) -> set[str]:
    """Return the import names of a Python file, one per source root that holds it."""
    if not path.endswith(".py"):
        return set()
    found = {path}
    for root in roots:
        prefix = "" if root == "." else f"{root.rstrip('/')}/"
        if path.startswith(prefix):
            found.add(path.removeprefix(prefix))
    return {re.sub(r"(/__init__)?\.py$", "", name).replace("/", ".") for name in found}


def imports(source: str, path: str) -> set[str]:
    """Return every module a test file may import, as absolute names, at any depth in the file."""
    found: set[str] = set()
    package = path.split("/")[:-1]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            start = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*start, *([node.module] if node.module else [])])
            found |= {module, *(f"{module}.{alias.name}" for alias in node.names)}
    return found


def is_doc(path: str, config: dict[str, Any]) -> bool:
    """Say whether path is a doc that the map lists."""
    return path.endswith(".md") and matches(path, config.get("docs", []))


def python_files(root: Path) -> set[str]:
    """Return every Python file that exists and that git does not ignore."""
    listed = names(root, "ls-files", "--cached", "--others", "--exclude-standard")
    return {path for path in listed if path.endswith(".py") and (root / path).is_file()}


def users(
    paths: set[str], files: dict[str, tuple[str, set[str]]], roots: list[str]
) -> dict[str, set[str]]:
    """Map each path to the files that import it, or that hold its file name in their text."""
    found: dict[str, set[str]] = {}
    for path in paths:
        name, modules = Path(path).name, module_of(path, roots)
        word = re.compile(rf"(?<![\w.-]){re.escape(name)}(?![\w-])")
        found[path] = {
            file
            for file, (text, imported) in files.items()
            if file != path
            and (
                modules & imported or (name != "__init__.py" and name in text and word.search(text))
            )
        }
    return found


def tests_for(
    root: Path, paths: set[str], python: set[str], config: dict[str, Any]
) -> dict[str, set[str]]:
    """Map each path to the tests that use it, or else to the tests of the files that use it."""

    def read(files: set[str]) -> dict[str, tuple[str, set[str]]]:
        texts = {file: (root / file).read_text(encoding="utf-8") for file in files}
        return {file: (text, imports(text, file)) for file, text in texts.items()}

    test_roots = config.get("test_roots", [])
    roots = [*config.get("source_roots", []), *test_roots, config["python_dir"]]
    tests = {path for path in python if is_test(path, test_roots)}
    test_files, source_files = read(tests), {}
    direct = users(paths, test_files, roots)
    docs = {path for path in paths if is_doc(path, config)}
    unrelated = {test for test in tests if matches(test, config.get("not_doc_readers", []))}
    for path in docs:
        direct[path] -= unrelated
    if not all(direct[path] for path in paths - docs):
        source_files = read(python - tests)
    found: dict[str, set[str]] = {}
    for path in paths:
        level, seen, picked = {path} - docs, {path}, set(direct[path])
        while level and not picked:
            level = set().union(*users(level, source_files, roots).values()) - seen
            seen |= level
            by_file = users(level, test_files, roots)
            picked = set().union(*by_file.values())
        found[path] = picked
    return found


def start_commit(root: Path, base: str, since: str) -> str | None:
    """Return the commit to compare with: `since` when it is set, else the fork point.

    `since` counts only when it already holds the fork point. After a merge of the base branch it
    does not, and comparing with it would hide base changes that the merge undid.
    """
    fork = merge_base(root, base)
    if not since or fork is None:
        return fork
    if not re.fullmatch(r"[0-9a-f]{40}", since):
        raise BadMap(f"{SINCE} must be a full commit id")
    if git(root, "merge-base", "--is-ancestor", since, "HEAD", codes=(0, 1)).returncode:
        raise BadMap(f"{SINCE} names a commit that this branch does not contain")
    holds = git(root, "merge-base", "--is-ancestor", fork, since, codes=(0, 1)).returncode == 0
    return since if holds else fork


def always_full(path: str) -> bool:
    """Say whether a change to path can alter any check."""
    return Path(path).name in FULL_NAMES or path in FULL_FILES or path.startswith(FULL_FOLDERS)


def make_plan(root: Path, config: dict[str, Any], since: str = "") -> Plan:
    """Choose the checks. Anything unsure becomes the full check."""
    start = start_commit(root, config["base"], since)
    if start is None:
        return Plan(full=f"there is no one {config['base']} commit to compare with")
    untracked = names(root, "ls-files", "--others", "--exclude-standard")
    plan = Plan(changed=changed_files(root, start) | untracked, untracked=untracked)
    risky = sorted(filter(always_full, plan.changed))
    if risky or not plan.changed:
        plan.full = risky[0] if risky else f"no file differs from {start[:12]}"
        return plan
    try:
        pick_tests(root, config, plan)
    except SyntaxError as exc:
        plan.full = f"a test file cannot be parsed: {exc}"
    return plan


def pick_tests(root: Path, config: dict[str, Any], plan: Plan) -> None:
    """Fill in the plan's areas and tests, or its reason for the full check."""
    docs = {path for path in plan.changed if is_doc(path, config)}
    plan.docs_only = docs == plan.changed
    plan.areas = [
        area
        for area in config.get("areas", [])
        if any(matches(path, area["paths"]) for path in plan.changed)
    ]
    covered = {path for path in plan.changed if any(matches(path, a["paths"]) for a in plan.areas)}
    tests = {path for path in plan.changed if is_test(path, config.get("test_roots", []))}
    python = python_files(root)
    existing = {path for path in python if is_test(path, config.get("test_roots", []))}
    used = tests_for(root, plan.changed - tests, python, config)
    for path in sorted(plan.changed - docs - covered):
        if not config["code"] or not (path in tests or used[path]):
            plan.full = f"{path} is not covered by the small check"
            return
    plan.tests = (tests & existing).union(*used.values())
    wanted = [test for area in plan.areas for test in area.get("tests", [])]
    wanted += config.get("always_tests", []) + (config.get("docs_tests", []) if docs else [])
    for pattern in wanted:
        named = {test for test in existing if matches(test, [pattern])}
        if not named:
            plan.full = f"{MAP} names {pattern}, which matches no test"
            return
        plan.tests |= named


def commands(root: Path, config: dict[str, Any], plan: Plan) -> list[tuple[str, list[str], Path]]:
    """Return the (name, command, folder) steps of a small check, in order."""
    steps: list[tuple[str, list[str], Path]] = []
    present = sorted(path for path in plan.changed if (root / path).is_file())
    for step in config["steps"]:
        if step.get("code_only") and plan.docs_only:
            continue
        cwd = root / step.get("cwd", ".")
        files = [
            os.path.relpath(root / path, cwd)
            for path in present
            if "changed" in step
            and matches(path, [step["changed"]])
            and (root / path).is_relative_to(cwd)
        ]
        if files or "changed" not in step:
            steps.append((step["name"], [*step["run"], *files], cwd))
    for area in plan.areas:
        steps += [(" ".join(command), command, root) for command in area.get("run", [])]
    if plan.tests:
        folder = root / config["python_dir"]
        picked = [os.path.relpath(root / test, folder) for test in sorted(plan.tests)]
        steps.append(
            (
                "picked tests",
                ["{python}", "-m", "pytest", "-q", *config.get("pytest_args", []), *picked],
                folder,
            )
        )
    return [
        (name, [word.replace("{python}", sys.executable) for word in command], cwd)
        for name, command, cwd in steps
    ]


def run(steps: list[tuple[str, list[str], Path]]) -> int:
    """Run the steps in order; stop at the first failure and print its output."""
    for name, command, cwd in steps:
        started = time.monotonic()
        try:
            result = subprocess.run(
                command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
            )
        except OSError as exc:
            print(f"check-changed: FAILED at {name}: cannot start {command[0]}: {exc}")
            return 1
        if result.returncode:
            print(result.stdout.decode(errors="replace"), end="")
            print(f"check-changed: FAILED at {name} (exit {result.returncode}).")
            return 1
        print(f"check-changed: {name} passed ({time.monotonic() - started:.0f} s)", flush=True)
    return 0


def main(argv: list[str]) -> int:
    """Pick the checks, run them and return the exit code."""
    if argv not in ([], ["--explain"]):
        print("usage: check_changed.py [--explain]")
        return 2
    root = Path.cwd()
    try:
        config = load_map(root)
        plan = make_plan(root, config, os.environ.pop(SINCE, ""))
    except BadMap as exc:
        print(f"check-changed: refused: {exc}")
        return 2
    if plan.full is not None:
        print(
            f"check-changed: level full, because of: {plan.full}. Running make check.", flush=True
        )
        if argv:
            return 0
        os.execvp("make", ["make", "check"])
    level = "docs" if plan.docs_only else "code"
    print(
        f"check-changed: level {level}, {len(plan.changed)} changed files, "
        f"{len(plan.tests)} picked test files",
        flush=True,
    )
    if argv:
        print("".join(f"test: {test}\n" for test in sorted(plan.tests)), end="")
        return 0
    # Scans that read only tracked files would pass over a new file that git does not track yet.
    if plan.untracked:
        print("check-changed: refused: git does not track these files. Run git add on them first:")
        print("\n".join(sorted(plan.untracked)))
        return 2
    code = run(commands(root, config, plan))
    if code == 0:
        print(f"check-changed: passed at level {level}. Skipped: every other step of make check.")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
