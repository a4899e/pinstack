"""Go checker: enforces go.sum exists alongside go.mod and checks h1: hashes."""

from __future__ import annotations

import os
import re

from pinstack.core import Checker, Finding, FileIndex


_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
}


def _decode_go_string(body: str) -> str:
    """Decode the escapes of a Go interpreted string literal's body.

    Returns the body unchanged if it holds an escape Go would reject.
    """
    out = bytearray()
    i = 0
    try:
        while i < len(body):
            c = body[i]
            if c != "\\":
                out += c.encode("utf-8")
                i += 1
                continue
            e = body[i + 1]
            if e in _ESCAPES:
                out += _ESCAPES[e].encode("utf-8")
                i += 2
            elif e == "x":
                out.append(int(body[i + 2 : i + 4], 16))
                i += 4
            elif e in "01234567":
                out.append(int(body[i + 1 : i + 4], 8))
                i += 4
            elif e == "u":
                out += chr(int(body[i + 2 : i + 6], 16)).encode("utf-8")
                i += 6
            elif e == "U":
                out += chr(int(body[i + 2 : i + 10], 16)).encode("utf-8")
                i += 10
            else:
                return body
    except (IndexError, ValueError, OverflowError):
        return body
    return out.decode("utf-8", errors="replace")


def _tokens(line: str) -> list[tuple[str, bool]]:
    """Split one go.mod line into (token, quoted) pairs, as Go's go.mod lexer reads it.

    Strings are "interpreted" (escapes decoded) or `raw`; "//" starts a comment only outside
    them; parentheses are tokens of their own, and so is "=>" where a token starts. Inside an
    unquoted token "=>" is part of it, as Go reads `./dep=>fork`.
    """
    tokens: list[tuple[str, bool]] = []
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c.isspace():
            i += 1
        elif line.startswith("//", i):
            break
        elif c == '"':
            j = i + 1
            while j < n and line[j] != '"':
                j += 2 if line[j] == "\\" else 1
            tokens.append((_decode_go_string(line[i + 1 : j]), True))
            i = j + 1
        elif c == "`":
            j = line.find("`", i + 1)
            j = n if j < 0 else j
            tokens.append((line[i + 1 : j], True))
            i = j + 1
        elif line.startswith("=>", i) or c in "()":
            width = 2 if c == "=" else 1
            tokens.append((line[i : i + width], False))
            i += width
        else:
            j = i
            while (
                j < n
                and not line[j].isspace()
                and line[j] not in '"`()'
                and not line.startswith("//", j)
            ):
                j += 1
            tokens.append((line[i:j], False))
            i = j
    return tokens


# A directory target is checked for containment only when it is printable ASCII, so what the
# checker resolves is byte for byte what Go opens; anything else is reported, not guessed at.
_PLAIN_PATH = re.compile(r"[ -~]+")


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
    hold depends on the machine that builds, not on the repository. Symlinks are resolved, so
    a link inside the tree that points out of it is outside too, and so is a target on another
    drive.
    """
    if target.startswith(("/", "\\")) or target[1:2] == ":":
        return True
    # Go cleans ".." lexically (filepath.Join) before it opens the directory, so clean first and
    # resolve symlinks after.
    joined = os.path.normpath(os.path.join(gomod_dir, target.replace("\\", "/")))
    resolved = os.path.realpath(joined)
    top = os.path.realpath(root)
    try:
        return os.path.commonpath([top, resolved]) != top
    except ValueError:  # on different drives
        return True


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
        # newline="": Go ends a line, and so a // comment, only at "\n"; a bare "\r" is not one.
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
            lines = fh.read().split("\n")
    except OSError:
        return requires, replaces

    block = ""
    for raw_line in lines:
        tokens = _tokens(raw_line)
        if not tokens:
            continue
        first = tokens[0][0] if not tokens[0][1] else ""
        if block:
            if first == ")":
                block = ""
                continue
            directive, args = block, tokens
        elif first in ("require", "replace"):
            if len(tokens) == 2 and tokens[1] == ("(", False):
                block = first
                continue
            if len(tokens) == 3 and tokens[1:] == [("(", False), (")", False)]:
                continue  # an empty block
            directive, args = first, tokens[1:]
        else:
            continue
        if directive == "require":
            if len(args) >= 2:
                requires.append((args[0][0], args[1][0]))
        else:
            _add_replace(replaces, args)

    return requires, replaces


def _add_replace(
    replaces: dict[tuple[str, str], tuple[str, str]], args: list[tuple[str, bool]]
) -> None:
    """Record one replace directive's tokens: `old [version] => new [version]`."""
    if ("=>", False) not in args:
        return
    arrow = args.index(("=>", False))
    left = [text for text, _ in args[:arrow]]
    right = [text for text, _ in args[arrow + 1 :]]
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
                        if not _PLAIN_PATH.fullmatch(target[0]):
                            findings.append(
                                Finding(
                                    checker=self.name,
                                    path=os.path.relpath(mod_path, root),
                                    line=0,
                                    message="go.mod replaces {} with the directory {!r}, which "
                                    "cannot be checked: only printable ASCII paths are "
                                    "verified to lie inside the scanned tree".format(
                                        dep, target[0]
                                    ),
                                    integrity=True,
                                )
                            )
                            continue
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
