"""Comment on a pull request with what is missing from it (see workflows/pr-check.yml).

The PR title, body and author are untrusted: they are only inspected, never
copied into the comment or the log.
"""

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

MARKER = "<!-- cognios-pr-check -->"
TEMPLATE = Path(__file__).resolve().parents[1] / "PULL_REQUEST_TEMPLATE.md"
MAX_PAGES = 10
MAX_ISSUES = 10

_QUOTE = r"[ \t]*(?:>[ \t]*)*"
_BULLET = r"(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)?"  # a fence can open on a list line
# One left-to-right pass, so a fence inside a comment and "<!--" inside code are
# both skipped. An unclosed comment or fence runs to the end.
# shortcut: GitHub shows an unclosed mid-line "<!--" as text and ends a quoted
# fence with its quote; handle these if a real PR hits them.
_HIDDEN = re.compile(
    r"<!--.*?(?:-->|\Z)"
    rf"|^{_QUOTE}{_BULLET}(?P<fence>`{{3,}}(?=[^`\n]*$)|~{{3,}})"
    rf".*?(?:^{_QUOTE}(?P=fence)[`~]*[ \t]*$|\Z)"
    r"|(?P<code>(?<!`)(?P<ticks>`+)(?!`)[^\n]*?(?<!`)(?P=ticks)(?!`))",
    re.MULTILINE | re.DOTALL,
)
_CLOSING = re.compile(
    r"(?<![\w-])(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?):?[ \t]+"
    r"(?:https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/|(?P<repo>[\w.-]+/[\w.-]+)?#)"
    r"(?P<number>[0-9]{1,10})(?!\w)",
    re.IGNORECASE,
)
_ITEM = re.compile(r"^[ \t]*[-*+][ \t]+\[[ \t]*(?:[xX][ \t]*)?\](.*)$", re.MULTILINE)


def visible(text, keep_code=True):
    """Text without HTML comments and fenced code, and optionally inline code."""

    def replace(match):
        if match["code"] is None:
            return " "
        # A lone backtick, so that "Closes `x` #1" does not become a match.
        return match["code"] if keep_code else "`"

    return _HIDDEN.sub(replace, text)


def closing_issues(body, repo):
    """Issue numbers of this repository that the body says it closes."""
    numbers = []
    for match in _CLOSING.finditer(visible(body, keep_code=False)):
        other = match["url_repo"] or match["repo"]
        if not other or other.lower() == repo.lower():
            numbers.append(int(match["number"]))
    return list(dict.fromkeys(numbers))


def _words(text):
    return tuple(re.findall(r"\w+", text.casefold()))


def removed_items(template, body):
    """Template checkbox lines that the body no longer has."""
    present = [_words(item[1]) for item in _ITEM.finditer(visible(body))]
    removed = []
    for item in _ITEM.finditer(visible(template)):
        # Text from the first "(" on may be filled in or reworded.
        wanted = _words(item[1].split("(")[0])
        if not any(words[: len(wanted)] == wanted for words in present):
            removed.append(item[0])
    return removed


def log(what, error):
    # Only the type and status: error messages can quote PR-controlled text.
    print(f"pr-check: {what}: {type(error).__name__} {getattr(error, 'code', '')}".rstrip())


def api(path, method="GET", data=None):
    """One GitHub API request. Returns (decoded JSON, Link header)."""
    request = urllib.request.Request(
        os.environ.get("GITHUB_API_URL", "https://api.github.com") + path,
        data=None if data is None else json.dumps(data).encode(),
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN', '')}",
            "Content-Type": "application/json",
            "User-Agent": "pr-check",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response), response.headers.get("Link") or ""


def pages(path):
    separator = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        items, link = api(f"{path}{separator}per_page=100&page={page}")
        yield from items
        if 'rel="next"' not in link:
            return
    # shortcut: 1000 stars or comments at most, raise MAX_PAGES if real PRs hit it.
    raise RuntimeError("too many pages")


def has_starred(author, repo):
    """True or False, or None when it cannot be verified."""
    seen_any = False
    try:
        for starred in pages(f"/users/{author}/starred?sort=created&direction=desc"):
            seen_any = True
            if starred["full_name"].lower() == repo.lower():
                return True
    except Exception as error:
        log("could not list stars", error)
        return None
    # GitHub returns an empty list for private profiles.
    return False if seen_any else None


def check_issues(numbers, author, repo):
    missing, unknown = [], []
    for number in numbers[:MAX_ISSUES]:
        try:
            issue = api(f"/repos/{repo}/issues/{number}")[0]
            if "pull_request" in issue:
                missing.append(f"#{number} is a pull request, not an issue.")
            elif author.lower() not in [a["login"].lower() for a in issue["assignees"]]:
                missing.append(f"Issue #{number} is not assigned to you.")
        except Exception as error:
            if isinstance(error, urllib.error.HTTPError) and error.code in (404, 410):
                missing.append(f"Issue #{number} does not exist.")
            else:
                log("could not read an issue", error)
                unknown.append(f"Could not check issue #{number}.")
    if len(numbers) > MAX_ISSUES:
        unknown.append(f"Only the first {MAX_ISSUES} linked issues were checked.")
    return missing, unknown


def check(pull_request, repo):
    """Return (missing, could not verify) as lists of Markdown list entries."""
    body = (pull_request.get("body") or "").replace("\r\n", "\n")
    author = pull_request["user"]["login"]

    numbers = closing_issues(body, repo)
    missing, unknown = check_issues(numbers, author, repo)
    if not numbers:
        missing.append(
            "No linked issue. Add `Closes #<issue number>` to the description, "
            "with an issue of this repository that is assigned to you."
        )

    try:
        template = TEMPLATE.read_text(encoding="utf-8")
        if not _ITEM.search(visible(template)):
            raise ValueError("no checkbox items")
        removed = removed_items(template, body)
    except Exception as error:
        log("could not read the PR template", error)
        unknown.append("Could not read the PR template, so its checklist was not checked.")
    else:
        if removed:
            lines = "\n".join(f"  {line}" for line in removed)
            missing.append(
                "These PR template lines were removed. Put them back, and leave a box "
                f"unticked if it does not apply:\n\n  ```text\n{lines}\n  ```"
            )

    starred = has_starred(author, repo)
    if starred is False:
        missing.append("You have not starred this repository.")
    elif starred is None:
        unknown.append(
            "Could not verify that you starred this repository. Please star it if you "
            "haven't. If you have and your profile is private, ignore this."
        )

    if (pull_request.get("title") or "").lstrip().startswith("#"):
        missing.append("The title starts with `#`. Use a short description of the change.")

    return missing, unknown


def render(repo, missing, unknown):
    parts = [MARKER, "### Pull request check"]
    if missing:
        parts.append("**Missing:**\n\n" + "\n".join(f"- {entry}" for entry in missing))
    if unknown:
        parts.append("**Could not verify:**\n\n" + "\n".join(f"- {entry}" for entry in unknown))
    if not missing and not unknown:
        parts.append("Nothing is missing.")
    parts.append(
        "---\nThis comment is updated when you edit the description or push commits. "
        "After starring the repository or being assigned to the issue, edit the "
        "description to run the check again. See "
        f"[CONTRIBUTING.md](https://github.com/{repo}/blob/HEAD/CONTRIBUTING.md)."
    )
    return "\n\n".join(parts)


def publish(repo, number, body):
    """Create the comment, or update the one posted earlier."""
    # If listing fails this raises, so we never post a duplicate.
    for comment in pages(f"/repos/{repo}/issues/{number}/comments"):
        # Anyone can paste the marker, so the author has to match too.
        if (comment.get("user") or {}).get("login") != "github-actions[bot]":
            continue
        old = comment.get("body") or ""
        if not old.startswith(MARKER):
            continue
        if old.replace("\r\n", "\n").strip() == body.strip():
            print("pr-check: comment unchanged")
        else:
            api(f"/repos/{repo}/issues/comments/{comment['id']}", "PATCH", {"body": body})
            print("pr-check: comment updated")
        return
    api(f"/repos/{repo}/issues/{number}/comments", "POST", {"body": body})
    print("pr-check: comment created")


def main():
    try:
        repo = os.environ["GITHUB_REPOSITORY"]
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as event:
            pull_request = json.load(event)["pull_request"]
        publish(repo, int(pull_request["number"]), render(repo, *check(pull_request, repo)))
    except Exception as error:
        # Always exit 0: this check must never turn a PR red.
        log("stopped", error)


if __name__ == "__main__":
    main()
