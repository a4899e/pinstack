"""Go checker: enforces go.sum exists alongside go.mod and checks h1: hashes."""

from __future__ import annotations

import os
import re

from pinstack.core import Checker, Finding, FileIndex


def _strip_comment(line: str) -> str:
    return line.split("//", 1)[0].strip()


def _unquote(token: str) -> str:
    """go.mod allows module paths and versions as Go strings: "interpreted" or `raw`."""
    if len(token) >= 2 and token[0] == token[-1] == "`":
        return token[1:-1]
    if len(token) >= 2 and token[0] == token[-1] == '"':
        return token[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return token


def _is_local_path(target: str) -> bool:
    """True if a replace target is a directory, in Unix or Windows syntax, as Go decides it.

    go.mod files move between systems, so Go accepts both (modfile.IsDirectoryPath).
    """
    return (
        target in (".", "..")
        or target.startswith(("./", ".\\", "../", "..\\", "/", "\\"))
        or (
            len(target) >= 2
            and target[0].isascii()
            and target[0].isalpha()
            and target[1] == ":"
        )
    )


def _is_outside(target: str, gomod_dir: str, root: str) -> bool:
    """True if a directory replace target lies outside the scanned tree.

    Absolute targets (a leading slash or backslash, or a drive letter) are outside: what they
    hold depends on the machine that builds, not on the repository.
    """
    if target.startswith(("/", "\\")) or target[1:2] == ":":
        return True
    resolved = os.path.normpath(os.path.join(gomod_dir, target.replace("\\", "/")))
    top = os.path.normpath(os.path.abspath(root))
    return os.path.commonpath([top, os.path.abspath(resolved)]) != top


def _parse_gomod(
    path: str,
) -> tuple[list[tuple[str, str]], dict[tuple[str, str], tuple[str, str]]]:
    """Return go.mod's requirements and replacements.

    Requirements are (module, version) pairs from `require` directives. Replacements map
    (module, version) to (target, target version); the version key is "" when the directive
    replaces every version, and the target version is "" when the target is a directory.
    """
    requires: list[tuple[str, str]] = []
    replaces: dict[tuple[str, str], tuple[str, str]] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return requires, replaces

    block = ""
    for raw_line in lines:
        line = _strip_comment(raw_line)
        if not line:
            continue
        if block:
            if line == ")":
                block = ""
                continue
            body = line
        else:
            m = re.match(r"^(require|replace)\s*\($", line)
            if m:
                block = m.group(1)
                continue
            m = re.match(r"^(require|replace)\s+(.*)$", line)
            if not m:
                continue
            directive, body = m.group(1), m.group(2)
            if directive == "require":
                parts = [_unquote(p) for p in body.split()]
                if len(parts) >= 2:
                    requires.append((parts[0], parts[1]))
                continue
            _add_replace(replaces, body)
            continue
        if block == "require":
            parts = [_unquote(p) for p in body.split()]
            if len(parts) >= 2:
                requires.append((parts[0], parts[1]))
        elif block == "replace":
            _add_replace(replaces, body)

    return requires, replaces


def _add_replace(replaces: dict[tuple[str, str], tuple[str, str]], body: str) -> None:
    """Record one replace directive's body: `old [version] => new [version]`."""
    if "=>" not in body:
        return
    left, right = ([_unquote(p) for p in side.split()] for side in body.split("=>", 1))
    if not left or not right:
        return
    key = (left[0], left[1] if len(left) > 1 else "")
    replaces[key] = (right[0], right[1] if len(right) > 1 else "")


def _parse_gosum_modules(path: str) -> set[str]:
    """Return set of module names present in go.sum (ignoring /go.mod suffix)."""
    modules: set[str] = set()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return modules

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if parts:
            # Strip /go.mod suffix from the module name field (first field)
            module = parts[0]
            modules.add(module)

    return modules


class GoChecker(Checker):
    name = "go"
    description = "Checks go.mod/go.sum pairs: go.sum must exist and contain h1: hashes"
    patterns: list[str] = ["go.mod", "go.sum"]

    def check(self, index: FileIndex, root: str) -> list[Finding]:
        findings: list[Finding] = []

        for dir_path in sorted(index.keys()):
            files = index[dir_path]
            has_mod = "go.mod" in files
            has_sum = "go.sum" in files

            if not has_mod:
                # Only go.sum present — no action needed
                continue

            if not has_sum:
                rel_path = os.path.relpath(os.path.join(dir_path, "go.mod"), root)
                findings.append(
                    Finding(
                        checker=self.name,
                        path=rel_path,
                        line=0,
                        message="go.mod has no corresponding go.sum; run 'go mod tidy'",
                        integrity=True,
                    )
                )
                continue

            # Both exist — check go.sum for h1: hashes
            sum_path = os.path.join(dir_path, "go.sum")
            mod_path = os.path.join(dir_path, "go.mod")
            rel_sum = os.path.relpath(sum_path, root)

            try:
                with open(sum_path, "r", encoding="utf-8", errors="replace") as fh:
                    lines = fh.readlines()
            except OSError:
                continue

            for lineno, raw_line in enumerate(lines, start=1):
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue

                parts = line.split()
                # go.sum format: <module> <version> <hash>
                if len(parts) < 3:
                    continue

                hash_field = parts[2]
                if not hash_field.startswith("h1:"):
                    findings.append(
                        Finding(
                            checker=self.name,
                            path=rel_sum,
                            line=lineno,
                            message="go.sum entry '{}' is missing h1: hash".format(
                                parts[0]
                            ),
                            integrity=True,
                        )
                    )

            # Cross-reference: every go.mod requirement must appear in go.sum, as the module
            # that replaces it if a replace directive applies. A module replaced by a directory
            # is read from the file system and has no go.sum line.
            requires, replaces = _parse_gomod(mod_path)
            gosum_modules = _parse_gosum_modules(sum_path)

            missing: list[str] = []
            for dep, version in requires:
                target = replaces.get((dep, version)) or replaces.get((dep, ""))
                if target is not None:
                    if _is_local_path(target[0]):
                        if _is_outside(target[0], dir_path, root):
                            findings.append(
                                Finding(
                                    checker=self.name,
                                    path=os.path.relpath(mod_path, root),
                                    line=0,
                                    message="go.mod replaces {} with {}, a directory outside the "
                                    "scanned tree: no commit of this repository pins that "
                                    "code".format(dep, target[0]),
                                    integrity=True,
                                )
                            )
                        continue
                    dep = target[0]
                if dep not in gosum_modules and (dep + "/go.mod") not in gosum_modules:
                    missing.append(dep)
            if missing:
                findings.append(
                    Finding(
                        checker=self.name,
                        path=rel_sum,
                        line=0,
                        message="go.sum is stale: missing {} ({})".format(
                            "{} dependency".format(len(missing))
                            if len(missing) == 1
                            else "{} dependencies".format(len(missing)),
                            ", ".join(sorted(missing)),
                        ),
                        integrity=True,
                    )
                )

        return findings
