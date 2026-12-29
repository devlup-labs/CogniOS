"""Unit tests for .github/scripts/pr_check.py. No network."""

import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "pr_check.py"
_spec = importlib.util.spec_from_file_location("pr_check", SCRIPT)
pc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pc)

REPO = "devlup-labs/CogniOS"
AUTHOR = "Ada-Dev"
REAL_TEMPLATE = pc.TEMPLATE.read_text(encoding="utf-8")
TEMPLATE = """<!-- note -->
```text
- [x] New feature
```
* [ ] New feature
* [ ] Documentation update
* [ ] Other (please specify)
* [ ] `unittest` passes locally
* [ ] Documentation updated
"""


def http_error(code):
    return urllib.error.HTTPError("url", code, "@secret-message", {}, None)


def issue(*logins):
    return {"assignees": [{"login": login} for login in logins]}


class FakeGitHub:
    """Stands in for pr_check.api. Exceptions given as data are raised."""

    def __init__(self, starred=None, issues=None, comments=None, endless=False):
        # starred and comments are lists of pages.
        self.starred = [[{"full_name": REPO}]] if starred is None else starred
        self.issues = {5: issue(AUTHOR)} if issues is None else issues
        self.comments = [[]] if comments is None else comments
        self.endless = endless
        self.calls = []

    def __call__(self, path, method="GET", data=None):
        self.calls.append((method, path, data))
        if method != "GET":
            return {}, ""
        if "/issues/" in path and "/comments" not in path:
            result = self.issues.get(int(path.rsplit("/", 1)[1]), http_error(404))
            link = ""
        else:
            result = self.starred if path.startswith("/users/") else self.comments
            link = ""
            if not isinstance(result, Exception):
                page = int(path.rsplit("page=", 1)[1])
                if page < len(result) or self.endless:
                    link = '<x>; rel="next"'
                result = result[min(page, len(result)) - 1]
        if isinstance(result, Exception):
            raise result
        return result, link

    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]


def pull_request(body="Closes #5\n\n" + REAL_TEMPLATE, title="Add a thing"):
    return {"number": 7, "title": title, "body": body, "user": {"login": AUTHOR}}


def run_check(github, **fields):
    with patch.object(pc, "api", github), redirect_stdout(io.StringIO()):
        return pc.check(pull_request(**fields), REPO)


class TestClosingIssues(unittest.TestCase):
    def test_bodies(self):
        cases = {
            "Closes #": [],
            "Closes #5": [5],
            "CLOSES: #5": [5],
            "Closes devlup-labs/cognios#5": [5],
            "Closes other/repo#5": [],
            "Fixes https://github.com/devlup-labs/CogniOS/issues/5": [5],
            "Fixes https://github.com/other/repo/issues/5": [],
            "Closes #5, fixes #6 and closes #5": [5, 6],
            "prefixes #5, auto-fix #5, disclosed #5": [],
            "Closes\n#5": [],
            "Closes #12345678901": [],
            "Closes #\u0665": [],
            "> Closes #5": [5],
            "<!-- Closes #5 -->": [],
            "<!-- Closes #5": [],
            "```\nCloses #5\n```": [],
            "~~~\nCloses #5\n~~~": [],
            "  ```\n  Closes #5\n  ```": [],
            "> ```\n> Closes #5\n> ```": [],
            "```\nCloses #5": [],
            "1. ```sh\n   Closes #6\n   ```\nCloses #5": [5],
            "> - ~~~\n>   Closes #6\n>   ~~~\nCloses #5": [5],
            "````\n```\nCloses #5\n````": [],
            "`Closes #5`": [],
            "``a ` Closes #5``": [],
            "Closes `x` #5": [],
            "```\ncode\n```\nCloses #5": [5],
            "<!--\n```\n-->\nCloses #5": [5],
            "`<!--` Closes #5": [5],
            "```foo``` text\nCloses #5": [5],
            "a stray ` here\nCloses #5\nand ` there": [5],
        }
        for word in "close closes closed fix fixes fixed resolve resolves resolved".split():
            cases[f"{word} #5"] = [5]
        for body, expected in cases.items():
            with self.subTest(body=body):
                self.assertEqual(pc.closing_issues(body, REPO), expected)


class TestRemovedItems(unittest.TestCase):
    def test_accepted_edits(self):
        edited = (
            "- [X] New feature\n+ [] Documentation update\n* [ x ] Other: a new thing\n"
            "  * [ ] unittest passes, locally!\n* [x] Documentation updated"
        )
        for body in (TEMPLATE, edited, TEMPLATE.replace("specify)", "specify): foo")):
            with self.subTest(body=body):
                self.assertEqual(pc.removed_items(TEMPLATE, body), [])

    def test_removed_lines_are_reported_exactly(self):
        for line in (
            "* [ ] New feature",  # the fenced example still has it
            "* [ ] Documentation update",  # "Documentation updated" stays
            "* [ ] `unittest` passes locally",
        ):
            for replacement in ("", f"<!-- {line} -->\n"):
                with self.subTest(line=line, replacement=replacement):
                    body = TEMPLATE.replace(line + "\n", replacement)
                    self.assertEqual(pc.removed_items(TEMPLATE, body), [line])

    def test_real_template(self):
        self.assertEqual(pc.removed_items(REAL_TEMPLATE, REAL_TEMPLATE), [])
        (star,) = [line for line in REAL_TEMPLATE.splitlines() if "starred" in line]
        body = REAL_TEMPLATE.replace(star + "\n", "")
        self.assertEqual(pc.removed_items(REAL_TEMPLATE, body), [star])
        missing, _ = run_check(FakeGitHub(), body="Closes #5\n" + body)
        self.assertEqual(len(missing), 1)
        self.assertIn(f"```text\n  {star}\n  ```", missing[0])


class TestCheck(unittest.TestCase):
    def test_nothing_missing(self):
        self.assertEqual(run_check(FakeGitHub()), ([], []))

    def test_null_body(self):
        missing, unknown = run_check(FakeGitHub(), body=None)
        self.assertEqual(unknown, [])
        self.assertIn("No linked issue", missing[0])
        self.assertIn("template lines were removed", missing[1])

    def test_crlf_body(self):
        body = ("```\ncode\n```\nCloses #5\n" + REAL_TEMPLATE).replace("\n", "\r\n")
        self.assertEqual(run_check(FakeGitHub(), body=body), ([], []))

    def test_linked_issues(self):
        cases = [
            (issue("someone", AUTHOR.lower()), None, None),
            (issue("someone"), "Issue #6 is not assigned to you.", None),
            (issue(), "Issue #6 is not assigned to you.", None),
            (dict(issue(AUTHOR), pull_request={}), "#6 is a pull request", None),
            (http_error(404), "Issue #6 does not exist.", None),
            (http_error(410), "Issue #6 does not exist.", None),
            (http_error(500), None, "Could not check issue #6."),
            (urllib.error.URLError("down"), None, "Could not check issue #6."),
        ]
        for second, expected_missing, expected_unknown in cases:
            with self.subTest(second=second):
                github = FakeGitHub(issues={5: issue(AUTHOR), 6: second})
                missing, unknown = run_check(github, body="Closes #5\nCloses #6\n" + REAL_TEMPLATE)
                for found, expected in ((missing, expected_missing), (unknown, expected_unknown)):
                    self.assertEqual(len(found), 1 if expected else 0, found)
                    if expected:
                        self.assertIn(expected, found[0])

    def test_only_ten_issues_are_looked_up(self):
        github = FakeGitHub(issues={n: issue(AUTHOR) for n in range(1, 13)})
        body = "".join(f"Closes #{n}\n" for n in range(1, 13)) + REAL_TEMPLATE
        missing, unknown = run_check(github, body=body)
        self.assertEqual(missing, [])
        self.assertEqual(unknown, ["Only the first 10 linked issues were checked."])
        self.assertEqual(sum("/issues/" in call[1] for call in github.calls), 10)

    def test_star(self):
        other = [{"full_name": "a/b"}]
        cases = [
            ("page 2", FakeGitHub([other, [{"full_name": REPO.upper()}]]), False, False),
            ("not starred", FakeGitHub([other, other]), True, False),
            ("API error", FakeGitHub(http_error(403)), False, True),
            ("private or none", FakeGitHub([[]]), False, True),
            ("page limit", FakeGitHub([other], endless=True), False, True),
        ]
        for name, github, is_missing, is_unknown in cases:
            with self.subTest(name):
                missing, unknown = run_check(github)
                self.assertEqual(missing, ["You have not starred this repository."] * is_missing)
                self.assertEqual(len(unknown), is_unknown)
                if is_unknown:
                    self.assertIn("Could not verify that you starred", unknown[0])
                self.assertLessEqual(len(github.calls), pc.MAX_PAGES + 1)

    def test_title(self):
        for title, flagged in (("#152 add check", True), ("  # x", True), ("Fix #152", False)):
            with self.subTest(title=title):
                missing, _ = run_check(FakeGitHub(), title=title)
                self.assertEqual(len(missing), flagged)

    def test_unusable_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp, "empty.md")
            empty.write_text("no boxes\n", encoding="utf-8")
            for path in (empty, Path(tmp, "absent.md")):
                with self.subTest(path=path.name), patch.object(pc, "TEMPLATE", path):
                    missing, unknown = run_check(FakeGitHub())
                    self.assertEqual(missing, [])
                    self.assertIn("Could not read the PR template", unknown[0])


class TestMain(unittest.TestCase):
    def run_main(self, github, event=None):
        event = {"pull_request": pull_request()} if event is None else event
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "event.json")
            path.write_text(event if isinstance(event, str) else json.dumps(event), encoding="utf-8")
            env = {"GITHUB_REPOSITORY": REPO, "GITHUB_EVENT_PATH": str(path)}
            out = io.StringIO()
            with patch.dict(os.environ, env), patch.object(pc, "api", github), redirect_stdout(out):
                self.assertIsNone(pc.main())
        return out.getvalue()

    def comment(self, body, login="github-actions[bot]"):
        return {"id": 99, "body": body, "user": {"login": login} if login else None}

    def posted_body(self):
        github = FakeGitHub()
        self.run_main(github)
        return github.writes()[0][2]["body"]

    def test_creates_comment(self):
        github = FakeGitHub()
        self.run_main(github)
        ((method, path, data),) = github.writes()
        self.assertEqual((method, path), ("POST", f"/repos/{REPO}/issues/7/comments"))
        self.assertTrue(data["body"].startswith(pc.MARKER + "\n"))
        self.assertIn("Nothing is missing.", data["body"])
        self.assertIn(f"https://github.com/{REPO}/blob/HEAD/CONTRIBUTING.md", data["body"])

    def test_unverified_only_does_not_claim_all_is_fine(self):
        github = FakeGitHub(starred=[[]])
        self.run_main(github)
        body = github.writes()[0][2]["body"]
        self.assertIn("**Could not verify:**", body)
        self.assertNotIn("Nothing is missing", body)
        self.assertNotIn("**Missing:**", body)

    def test_updates_own_comment_found_on_a_later_page(self):
        github = FakeGitHub(comments=[[self.comment("hi")], [self.comment(pc.MARKER + "\nold")]])
        self.run_main(github)
        ((method, path, data),) = github.writes()
        self.assertEqual((method, path), ("PATCH", f"/repos/{REPO}/issues/comments/99"))
        self.assertIn("Nothing is missing.", data["body"])

    def test_unchanged_comment_is_not_written(self):
        old = self.posted_body().replace("\n", "\r\n") + "\r\n"
        github = FakeGitHub(comments=[[self.comment(old)]])
        self.assertIn("unchanged", self.run_main(github))
        self.assertEqual(github.writes(), [])

    def test_other_comments_are_left_alone(self):
        for other in (
            self.comment(pc.MARKER, login="mallory"),
            self.comment(pc.MARKER, login=None),
            self.comment(f"quoting {pc.MARKER}"),
            self.comment(None),
        ):
            with self.subTest(other=other):
                github = FakeGitHub(comments=[[other]])
                self.run_main(github)
                self.assertEqual([call[0] for call in github.writes()], ["POST"])

    def test_nothing_is_written_when_comments_cannot_be_listed(self):
        for github in (
            FakeGitHub(comments=http_error(502)),
            FakeGitHub(comments=[[self.comment("hi")]], endless=True),
        ):
            self.run_main(github)
            self.assertEqual(github.writes(), [])

    def test_no_pull_request_text_in_comment_or_log(self):
        nasty = pull_request(
            title="# @mallory **title-text**",
            body="@mallory [body-text](http://evil) Closes evil-org/repo#3 Closes #4",
        )
        for github in (FakeGitHub(issues={4: issue("evil-org")}), FakeGitHub(issues={}),
                       FakeGitHub(starred=http_error(500), issues={4: http_error(500)})):
            log = self.run_main(github, {"pull_request": nasty})
            text = github.writes()[0][2]["body"] + log
            for leaked in ("mallory", "title-text", "body-text", "evil", AUTHOR, "@"):
                self.assertNotIn(leaked, text)
            self.assertTrue(all("/comments" in path for _, path, _ in github.writes()))
            self.assertFalse(any("labels" in path for _, path, _ in github.calls))

    def test_bad_event_and_api_down_return_normally(self):
        down = urllib.error.URLError("down")
        for event in ("not json", {}, {"pull_request": None}, {"pull_request": {"number": 1}}):
            with self.subTest(event=event):
                github = FakeGitHub()
                self.assertIn("stopped", self.run_main(github, event))
                self.assertEqual(github.calls, [])
        github = FakeGitHub(starred=down, issues={5: down}, comments=down)
        self.assertIn("stopped: URLError", self.run_main(github))
        self.assertEqual(github.writes(), [])
        with patch.dict(os.environ, clear=True), redirect_stdout(io.StringIO()):
            self.assertIsNone(pc.main())


class TestApi(unittest.TestCase):
    def test_request(self):
        response = io.BytesIO(b'{"ok": 1}')
        response.headers = {"Link": "next"}
        env = {"GITHUB_TOKEN": "dummy", "GITHUB_API_URL": "http://api.test"}
        with patch.dict(os.environ, env), patch.object(
            pc.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            self.assertEqual(pc.api("/x", "PATCH", {"body": "b"}), ({"ok": 1}, "next"))
        (request,), kwargs = urlopen.call_args
        self.assertEqual(kwargs, {"timeout": 10})
        self.assertEqual((request.method, request.full_url), ("PATCH", "http://api.test/x"))
        self.assertEqual(json.loads(request.data), {"body": "b"})
        self.assertEqual(request.get_header("Authorization"), "Bearer dummy")
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("X-github-api-version"), "2022-11-28")


if __name__ == "__main__":
    unittest.main()
