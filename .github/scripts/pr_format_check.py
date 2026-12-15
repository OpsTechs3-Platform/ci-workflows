"""Check a pull request's title and body against .github/pull_request_template.md.

Use ``--event`` for a GitHub Actions event file or supply both ``--title`` and ``--body-file``
locally. Explicit arguments override the corresponding event fields. The checker uses only the
standard library and makes no API calls.

Title: one line, at most 70 characters, no WIP or DRAFT marker anywhere, no YYYY-MM-DD dates and no
scope prefix (``feat:``, ``ci(gate):``, ``[ci]``) unless it is listed in ALLOWED_TITLE_PREFIXES.
Body (HTML comments and fenced code blocks are ignored):
- the first non-empty line is ``Closes #n``, ``Fixes #n``, ``Refs #n`` or ``No issue: <reason>``;
- ``What:``, ``Why:``, ``Test:`` and ``Changelog:`` each have a value on the same line or the lines
  that follow, before the next field.
Dependency-update bots are exempt.

Exit codes: 0 pass or exempt, 1 format violations, 2 invalid input.
"""

import argparse
import json
import re
import sys
from pathlib import Path

FIELDS = ("What", "Why", "Test", "Changelog")
TITLE_MAX = 70
EXEMPT_AUTHORS = frozenset({"dependabot[bot]", "renovate[bot]", "app/dependabot", "app/renovate"})
LINK = re.compile(r"(?:(?:Closes|Fixes|Refs) #[1-9]\d*\b.*|No issue: *\S.*)", re.IGNORECASE)
FIELD = re.compile(r"(?:[#>*_\s-]*)(%s)(?:[*_]*):(?:[*_]*)\s*(.*)" % "|".join(FIELDS), re.IGNORECASE)
STATUS_TAG = re.compile(r"(?<![A-Za-z0-9])(?:WIP|DRAFT)(?![A-Za-z0-9])", re.IGNORECASE)
SCOPE_PREFIX = re.compile(r"\s*(\[[^\]]*\]|[A-Za-z][\w./-]*(?:\([^)]*\))?!?:)")
# Declared title prefixes (lower case, e.g. "docs:"). None are declared: titles start with a plain verb.
ALLOWED_TITLE_PREFIXES = frozenset()
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def strip_markup(body):
    """Remove HTML comments and fenced code blocks, keeping one blank line in place of each block."""
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", body.replace("\r\n", "\n"), flags=re.DOTALL)
    lines, fence = [], None
    for line in body.split("\n"):
        marker = re.match(r"\s{0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = None
            continue
        if marker:
            fence = marker.group(1)
            lines.append("")
            continue
        lines.append(line)
    return lines


def title_errors(title):
    if not isinstance(title, str) or not title.strip():
        return ["title is empty"]
    errors = []
    if "\n" in title or "\r" in title:
        errors.append("title must be a single line")
    if len(title.strip()) > TITLE_MAX:
        errors.append(f"title exceeds {TITLE_MAX} characters ({len(title.strip())})")
    if STATUS_TAG.search(title):
        errors.append("title contains a WIP or DRAFT marker; mark the PR as a draft instead")
    prefix = SCOPE_PREFIX.match(title)
    if prefix and prefix.group(1).lower() not in ALLOWED_TITLE_PREFIXES:
        errors.append(f"title starts with the undeclared prefix {prefix.group(1)!r}; start with a plain verb")
    if ISO_DATE.search(title):
        errors.append("title contains a YYYY-MM-DD date")
    return errors


def body_errors(body):
    lines = strip_markup(body or "")
    content = [line.strip() for line in lines if line.strip()]
    errors = []
    if not content or not LINK.fullmatch(content[0]):
        errors.append("first non-empty line must be 'Closes #n', 'Fixes #n', 'Refs #n' or 'No issue: <reason>'")
    values, current = {}, None
    for line in lines:
        match = FIELD.fullmatch(line)
        if match:
            current = next(f for f in FIELDS if f.lower() == match.group(1).lower())
            if current in values:
                errors.append(f"field '{current}:' appears more than once")
            values.setdefault(current, "")
            values[current] += match.group(2).strip()
        elif current and LINK.fullmatch(line.strip()):
            current = None
        elif current:
            values[current] += line.strip()
    for field in FIELDS:
        if not values.get(field):
            errors.append(f"field '{field}:' is missing or empty")
    return errors


def check(title, body, author=""):
    """Return (exempt, errors)."""
    if isinstance(author, str) and author.strip().lower() in EXEMPT_AUTHORS:
        return True, []
    return False, [f"PR title: {e}" for e in title_errors(title)] + [f"PR body: {e}" for e in body_errors(body)]


def load_event(path):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    pr = payload.get("pull_request") if isinstance(payload, dict) else None
    if not isinstance(pr, dict):
        raise ValueError("event has no pull_request object")
    title, body, user = pr.get("title"), pr.get("body"), pr.get("user") or {}
    if not isinstance(title, (str, type(None))) or not isinstance(body, (str, type(None))) \
            or not isinstance(user, dict):
        raise ValueError("pull_request title, body or user has the wrong type")
    return title, body, user.get("login") or ""


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check PR title and body format.")
    parser.add_argument("--event", type=Path, help="GitHub Actions pull_request event JSON.")
    parser.add_argument("--title", help="PR title (overrides the event).")
    parser.add_argument("--body-file", type=Path, help="UTF-8 file with the PR body (overrides the event).")
    parser.add_argument("--author", help="PR author login (overrides the event).")
    args = parser.parse_args(argv)
    if args.event is None and (args.title is None or args.body_file is None):
        print("Provide --event, or --title and --body-file.", file=sys.stderr)
        return 2
    title = body = None
    author = ""
    try:
        if args.event is not None:
            title, body, author = load_event(args.event)
        if args.body_file is not None:
            body = args.body_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"PR format check error: {exc}", file=sys.stderr)
        return 2
    title = args.title if args.title is not None else title
    author = args.author if args.author is not None else author
    exempt, errors = check(title, body, author)
    if exempt:
        print(f"PR format check skipped for dependency bot {author.strip()}.")
        return 0
    if errors:
        print("PR format check failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        print("See .github/pull_request_template.md.", file=sys.stderr)
        return 1
    print("PR format check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
