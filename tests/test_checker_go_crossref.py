"""Tests for Go checker cross-referencing go.mod deps against go.sum."""

import os
import tempfile

from pinstack.checkers.go import GoChecker


def _make_index(tmpdir, files):
    # type: (str, dict) -> dict
    """Write files dict {filename: content} into tmpdir and return index."""
    for fname, content in files.items():
        with open(os.path.join(tmpdir, fname), "w") as fh:
            fh.write(content)
    return {tmpdir: set(files.keys())}


class TestGoDepMissingFromGoSum:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        index = _make_index(
            self.tmpdir,
            {
                "go.mod": (
                    "module example.com/myapp\n"
                    "\n"
                    "go 1.21\n"
                    "\n"
                    "require github.com/missing/dep v1.2.3\n"
                ),
                "go.sum": (
                    "github.com/other/thing v0.1.0 h1:abc=\n"
                    "github.com/other/thing v0.1.0/go.mod h1:def=\n"
                ),
            },
        )
        self.findings = GoChecker().check(index, self.tmpdir)

    def test_dep_in_gomod_missing_from_gosum(self):
        msgs = [f.message for f in self.findings]
        assert any("github.com/missing/dep" in m for m in msgs), (
            "Expected finding for missing dep, got: {}".format(msgs)
        )

    def test_message_format(self):
        msgs = [f.message for f in self.findings]
        assert any("stale" in m for m in msgs)

    def test_checker_name(self):
        cross_ref = [f for f in self.findings if "stale" in f.message]
        assert len(cross_ref) >= 1
        assert cross_ref[0].checker == "go"

    def test_path_is_relative(self):
        cross_ref = [f for f in self.findings if "stale" in f.message]
        assert not os.path.isabs(cross_ref[0].path)


class TestGoDepPresentInGoSum:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        index = _make_index(
            self.tmpdir,
            {
                "go.mod": (
                    "module example.com/myapp\n"
                    "\n"
                    "go 1.21\n"
                    "\n"
                    "require github.com/present/dep v1.0.0\n"
                ),
                "go.sum": (
                    "github.com/present/dep v1.0.0 h1:abc=\n"
                    "github.com/present/dep v1.0.0/go.mod h1:def=\n"
                ),
            },
        )
        self.findings = GoChecker().check(index, self.tmpdir)

    def test_dep_in_gomod_present_in_gosum(self):
        cross_ref = [f for f in self.findings if "stale" in f.message]
        assert cross_ref == [], (
            "No cross-ref findings expected when dep is in go.sum, got: {}".format(
                [f.message for f in cross_ref]
            )
        )


class TestGoModRequireBlockParsed:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        index = _make_index(
            self.tmpdir,
            {
                "go.mod": (
                    "module example.com/myapp\n"
                    "\n"
                    "go 1.21\n"
                    "\n"
                    "require (\n"
                    "\tgithub.com/in/sum v1.0.0\n"
                    "\tgithub.com/not/insum v2.0.0\n"
                    "\tgithub.com/also/missing v3.0.0\n"
                    ")\n"
                ),
                "go.sum": (
                    "github.com/in/sum v1.0.0 h1:abc=\n"
                    "github.com/in/sum v1.0.0/go.mod h1:def=\n"
                ),
            },
        )
        self.findings = GoChecker().check(index, self.tmpdir)

    def test_gomod_require_block_parsed(self):
        cross_ref = [f for f in self.findings if "stale" in f.message]
        missing = [f.message for f in cross_ref]
        assert any("github.com/not/insum" in m for m in missing), (
            "Expected github.com/not/insum to be flagged, got: {}".format(missing)
        )
        assert any("github.com/also/missing" in m for m in missing), (
            "Expected github.com/also/missing to be flagged, got: {}".format(missing)
        )

    def test_present_dep_not_flagged(self):
        cross_ref = [f for f in self.findings if "stale" in f.message]
        missing = [f.message for f in cross_ref]
        assert not any("github.com/in/sum" in m for m in missing), (
            "github.com/in/sum should NOT be flagged, got: {}".format(missing)
        )

    def test_two_missing_deps_flagged(self):
        cross_ref = [f for f in self.findings if "stale" in f.message]
        assert len(cross_ref) == 1, (
            "Expected exactly 1 summary cross-ref finding, got {}: {}".format(
                len(cross_ref), [f.message for f in cross_ref]
            )
        )


def _stale(files):
    # type: (dict) -> list
    tmpdir = tempfile.mkdtemp()
    index = _make_index(tmpdir, files)
    return [f.message for f in GoChecker().check(index, tmpdir) if "stale" in f.message]


_SUM = "github.com/other/thing v0.1.0 h1:abc=\ngithub.com/other/thing v0.1.0/go.mod h1:def=\n"


class TestGoReplaceDirectives:
    """A replace directive changes which module go.sum must hold for a requirement."""

    def test_local_directory_replacement_needs_no_gosum_line(self):
        # Go reads a module replaced by a directory from the file system and records no hash.
        for target in ("./vendor/dep", "./dep"):
            gomod = (
                "module example.com/app\n\ngo 1.21\n\n"
                "require github.com/local/dep v1.2.3\n\n"
                "replace github.com/local/dep => {}\n".format(target)
            )
            assert _stale({"go.mod": gomod, "go.sum": _SUM}) == [], target

    def test_local_replacement_in_a_block_and_for_the_required_version(self):
        gomod = (
            "module example.com/app\n\ngo 1.21\n\n"
            "require (\n\tgithub.com/a/one v1.0.0\n\tgithub.com/b/two v2.0.0 // indirect\n)\n\n"
            "replace (\n\tgithub.com/a/one => ../one\n\tgithub.com/b/two v2.0.0 => ../two\n)\n"
        )
        assert _stale({"go.mod": gomod, "go.sum": _SUM}) == []

    def test_local_replacement_of_another_version_does_not_exempt_the_requirement(self):
        gomod = (
            "module example.com/app\n\ngo 1.21\n\n"
            "require github.com/a/one v1.0.0\n\n"
            "replace github.com/a/one v0.9.0 => ../one\n"
        )
        msgs = _stale({"go.mod": gomod, "go.sum": _SUM})
        assert any("github.com/a/one" in m for m in msgs), msgs

    def test_module_replacement_needs_the_replacement_in_gosum(self):
        gomod = (
            "module example.com/app\n\ngo 1.21\n\n"
            "require github.com/a/one v1.0.0\n\n"
            "replace github.com/a/one => github.com/fork/one v1.0.1\n"
        )
        missing = _stale({"go.mod": gomod, "go.sum": _SUM})
        assert any("github.com/fork/one" in m for m in missing), missing
        present = _stale(
            {
                "go.mod": gomod,
                "go.sum": _SUM + "github.com/fork/one v1.0.1/go.mod h1:x=\n",
            }
        )
        assert present == [], present

    def test_windows_and_quoted_directory_replacements(self):
        # Go accepts both path syntaxes in go.mod, and quoted module paths and targets.
        gomod = (
            "module example.com/app\n\ngo 1.21\n\n"
            'require (\n\tgithub.com/a/one v1.0.0\n\t"github.com/b/two" v2.0.0\n)\n\n'
            'replace (\n\tgithub.com/a/one => ..\\one\n\t"github.com/b/two" => "./two"\n)\n'
        )
        assert _stale({"go.mod": gomod, "go.sum": _SUM}) == []

    def test_quoted_requirement_matches_gosum(self):
        gomod = 'module example.com/app\n\ngo 1.21\n\nrequire "github.com/other/thing" v0.1.0\n'
        assert _stale({"go.mod": gomod, "go.sum": _SUM}) == []


class TestGoReplaceOutsideRepository:
    """A directory outside the scanned tree is code no commit of the repository pins."""

    def _findings(self, target):
        # type: (str) -> list
        root = tempfile.mkdtemp()
        app = os.path.join(root, "app")
        os.mkdir(app)
        gomod = (
            "module example.com/app\n\ngo 1.21\n\n"
            "require github.com/x/dep v1.0.0\n\n"
            "replace github.com/x/dep => {}\n".format(target)
        )
        for name, content in {"go.mod": gomod, "go.sum": _SUM}.items():
            with open(os.path.join(app, name), "w") as fh:
                fh.write(content)
        return GoChecker().check({app: {"go.mod", "go.sum"}}, root)

    def test_directory_inside_the_tree_is_accepted(self):
        assert self._findings("../vendored") == []

    def test_directory_outside_the_tree_is_a_finding(self):
        for target in (
            "../../elsewhere",
            "/opt/src/dep",
            "C:/src/dep",
            "\\\\host\\share\\dep",
        ):
            findings = self._findings(target)
            assert len(findings) == 1, (target, [f.message for f in findings])
            assert (
                "outside" in findings[0].message
                and "github.com/x/dep" in findings[0].message
            )
            assert findings[0].integrity

    def test_symlink_leaving_the_tree_is_a_finding(self):
        root = tempfile.mkdtemp()
        outside = tempfile.mkdtemp()
        app = os.path.join(root, "app")
        os.mkdir(app)
        os.symlink(outside, os.path.join(app, "linked"))
        gomod = (
            "module example.com/app\n\ngo 1.21\n\n"
            "require github.com/x/dep v1.0.0\n\n"
            "replace github.com/x/dep => ./linked\n"
        )
        for name, content in {"go.mod": gomod, "go.sum": _SUM}.items():
            with open(os.path.join(app, name), "w") as fh:
                fh.write(content)
        findings = GoChecker().check({app: {"go.mod", "go.sum"}}, root)
        assert [f for f in findings if "outside" in f.message], [
            f.message for f in findings
        ]

    def test_escaped_quoted_target_leaving_the_tree_is_a_finding(self):
        # Go decodes \x2e as "." before using the path.
        findings = self._findings('"./\\x2e\\x2e/\\x2e\\x2e/outside"')
        assert [f for f in findings if "outside" in f.message], [
            f.message for f in findings
        ]


class TestGoQuotedTokens:
    def test_quoted_target_with_a_space_or_double_slash_is_one_directory(self):
        for target in ('"./local dep"', '"./local//dep"', "`./local dep`"):
            gomod = (
                "module example.com/app\n\ngo 1.21\n\n"
                "require github.com/a/one v1.0.0 // a comment\n\n"
                "replace github.com/a/one => {} // another\n".format(target)
            )
            assert _stale({"go.mod": gomod, "go.sum": _SUM}) == [], target


def _tree_with(target, links, dirs=()):
    # type: (str, dict, tuple) -> list
    """Scan root/app with a replace of github.com/x/dep => target.

    links maps names in app to symlink targets ("{app}" expands to app's path); dirs are made
    in app first.
    """
    root = tempfile.mkdtemp()
    app = os.path.join(root, "app")
    os.mkdir(app)
    for d in dirs:
        os.makedirs(os.path.join(app, d))
    for name, dest in links.items():
        dest = dest.replace("{app}", app)
        os.symlink(dest, os.path.join(app, name))
    gomod = (
        "module example.com/app\n\ngo 1.21\n\n"
        "require github.com/x/dep v1.0.0\n\n"
        "replace github.com/x/dep => {}\n".format(target)
    )
    for name, content in {"go.mod": gomod, "go.sum": _SUM}.items():
        with open(os.path.join(app, name), "w") as fh:
            fh.write(content)
    return [f.message for f in GoChecker().check({app: {"go.mod", "go.sum"}}, root)]


class TestGoReplaceResolution:
    def test_dot_dot_is_cleaned_before_symlinks_as_go_does(self):
        # Go cleans ./link/../dep to ./dep, which points outside the tree. Resolving the link
        # first would give a/dep, inside it.
        outside = tempfile.mkdtemp()
        findings = _tree_with(
            "./link/../dep", {"link": "{app}/a/b", "dep": outside}, dirs=("a/b",)
        )
        assert any("outside" in m for m in findings), findings

    def test_arrow_inside_an_unquoted_path_is_part_of_it(self):
        outside = tempfile.mkdtemp()
        findings = _tree_with("./dep=>fork", {"dep=>fork": outside})
        assert any("outside" in m and "./dep=>fork" in m for m in findings), findings

    def test_a_target_on_another_drive_is_outside(self, monkeypatch):
        import pinstack.checkers.go as go

        def other_drive(paths):
            raise ValueError("Paths don't have the same drive")

        monkeypatch.setattr(go.os.path, "commonpath", other_drive)
        findings = _tree_with("./dep", {})
        assert any("outside" in m for m in findings), findings

    def test_a_target_with_unusual_characters_is_not_exempted(self):
        # Bytes that do not survive decoding, or characters a path check cannot reason about,
        # are reported rather than guessed at.
        for target in ('"./dep\\xff"', '"./d\\u00e9p"', '"./dep\\x00"'):
            findings = _tree_with(target, {})
            assert any("cannot be checked" in m for m in findings), (target, findings)


class TestGoModLineHandling:
    def _check(self, tail):
        # type: (bytes) -> list
        root = tempfile.mkdtemp()
        with open(os.path.join(root, "go.mod"), "wb") as fh:
            fh.write(b"module example.com/app\ngo 1.21\n" + tail)
        with open(os.path.join(root, "go.sum"), "w") as fh:
            fh.write("example.com/other v1.0.0 h1:abc=\n")
        return [
            f.message for f in GoChecker().check({root: {"go.mod", "go.sum"}}, root)
        ]

    def test_a_carriage_return_does_not_end_a_comment(self):
        # Go ends a // comment only at \n, so the replace below is part of the comment.
        msgs = self._check(
            b"require example.com/dep v1.0.0\n// comment\rreplace example.com/dep => ./local\n"
        )
        assert any("example.com/dep" in m for m in msgs), msgs

    def test_empty_blocks_hold_no_requirements(self):
        assert self._check(b"require ()\nreplace ()\n") == []
