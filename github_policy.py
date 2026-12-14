"""GitHub operations shared by the repository label and PR policies."""

import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import quote, urlencode


LABEL_FILE = Path(__file__).with_name("labels.json")
SETTINGS = Path(".github/ci-settings.json")


def load_labels(path=LABEL_FILE):
    labels = {}
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("labels.json must contain a nonempty array")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each labels.json row must be an object")
        name = row.get("name")
        if (not isinstance(name, str) or not name or name in labels
                or name != name.lower()
                or not re.fullmatch(r"[0-9a-f]{6}", str(row.get("color")))
                or not isinstance(row.get("description"), str)
                or not 1 <= len(row["description"]) <= 100):
            raise ValueError(f"Invalid labels.json row: {name!r}")
        labels[name] = row
    return labels


def label_names(item):
    return {label["name"] for label in item["labels"]}


class GitHub:
    def __init__(self, repo):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, flags=re.ASCII):
            raise ValueError("Expected a repository in OWNER/REPO format")
        self.repo = repo
        self.root = f"repos/{repo}"

    def api(self, path, *, method="GET", data=None, paginate=False):
        if not os.environ.get("GH_TOKEN"):
            raise ValueError("Run with the repository workflow token or through the App helper")
        command = ["gh", "api", "--method", method, path]
        if paginate:
            command += ["--paginate", "--slurp"]
        if data is not None:
            command += ["--input", "-"]
        result = subprocess.run(command, input=json.dumps(data) if data is not None else None,
                                capture_output=True, text=True, timeout=45, check=False)
        if result.returncode:
            raise ValueError(f"GitHub API {method} {path} failed: {result.stderr.strip()}")
        if not result.stdout.strip():
            return None
        response = json.loads(result.stdout)
        if isinstance(response, dict) and response.get("errors"):
            raise ValueError(f"GitHub API {method} {path} returned errors")
        return [item for page in response for item in page] if paginate else response

    def pages(self, resource, **parameters):
        query = urlencode({"per_page": 100, **parameters})
        return self.api(f"{self.root}/{resource}?{query}", paginate=True)

    def pulls(self):
        return self.pages("pulls", state="open")

    def pull(self, number):
        return self.api(f"{self.root}/pulls/{number}")

    def timeline(self, number):
        return self.pages(f"issues/{number}/timeline")

    def changed_files(self, number):
        files = self.pages(f"pulls/{number}/files")
        if len(files) >= 3000:
            raise ValueError(f"PR #{number} reaches GitHub's changed-file limit")
        return files

    def open_mergeability(self):
        query = """
          query($owner: String!, $repo: String!, $cursor: String) {
            repository(owner: $owner, name: $repo) {
              pullRequests(first: 100, after: $cursor, states: OPEN) {
                nodes { number mergeable labels(first: 100) { nodes { name } } }
                pageInfo { hasNextPage endCursor }
              }
            }
          }
        """
        owner, repo = self.repo.split("/")
        cursor = None
        while True:
            page = self.api("graphql", method="POST", data={
                "query": query, "variables": {"owner": owner, "repo": repo, "cursor": cursor},
            })["data"]["repository"]["pullRequests"]
            for pr in page["nodes"]:
                yield {**pr, "labels": pr["labels"]["nodes"]}
            if not page["pageInfo"]["hasNextPage"]:
                return
            cursor = page["pageInfo"]["endCursor"]

    def convert_to_draft(self, pr):
        query = """mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) {
            pullRequest { isDraft }
        } }"""
        response = self.api("graphql", method="POST", data={
            "query": query, "variables": {"id": pr["node_id"]},
        })
        if response["data"]["convertPullRequestToDraft"]["pullRequest"]["isDraft"] is not True:
            raise ValueError(f"GitHub did not update the draft state of PR #{pr['number']}")

    def add_label(self, number, label):
        self.api(f"{self.root}/issues/{number}/labels", method="POST", data={"labels": [label]})

    def remove_label(self, number, label):
        self.api(f"{self.root}/issues/{number}/labels/{quote(label, safe='')}", method="DELETE")
