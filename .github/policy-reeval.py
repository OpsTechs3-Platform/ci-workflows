"""Request a new tested merge for each ready head lacking current policy evidence."""

import json
import os
import re
import subprocess


def pages(endpoint):
    data = subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", endpoint], timeout=30
    )
    return json.loads(data)


def current_run(runs, number, head, policy):
    # Actions' pull_requests[].base/head fields change after the run. Use the
    # original run name and immutable head SHA, never a completion timestamp.
    latest = max(
        (run for page in runs for run in page["workflow_runs"]
         if run["head_sha"] == head["sha"] and run["head_branch"] == head["ref"]
         and run["event"] in {"pull_request", "workflow_dispatch"}),
        key=lambda run: run["id"], default=None,
    )
    if not latest or latest["conclusion"] == "cancelled":
        return False
    title = latest["display_title"]
    if latest["event"] == "pull_request":
        return title.startswith(f"PR {number} base {policy} | ")
    return (latest["actor"]["login"] == "github-actions[bot]"
            and title == f"Refresh PR {number} transition policy-{policy}")


def refresh(repo, workflow, policy):
    if not re.fullmatch("[0-9a-f]{40}", policy):
        raise ValueError("Invalid policy push SHA")
    failed = []
    # Changes can remove paths, replace reviewers or alter arbitrary checker
    # logic. Every stale head needs evaluation, even without a new glob match.
    for page in pages(f"repos/{repo}/pulls?state=open&base=main&per_page=100"):
        for pr in page:
            if pr["state"] != "open" or pr["draft"] or pr["base"]["ref"] != "main":
                continue
            number, head = pr["number"], pr["head"]
            try:
                if (head["repo"] or {}).get("full_name") != repo:
                    raise ValueError("Cannot dispatch a fork head in this repository")
                if not re.fullmatch("[0-9a-f]{40}", head["sha"]):
                    raise ValueError("Invalid head SHA")
                endpoint = f"repos/{repo}/actions/workflows/{workflow}/runs"
                runs = pages(f"{endpoint}?head_sha={head['sha']}&per_page=100")
                if current_run(runs, number, head, policy):
                    continue
                print(f"Refreshing PR #{number} at {head['sha']} for policy {policy}", flush=True)
                subprocess.run(
                    ["gh", "workflow", "run", workflow, "--repo", repo, "--ref", head["ref"],
                     "-f", f"pr={number}", "-f", f"head={head['sha']}", "-f", f"transition=policy-{policy}"],
                    check=True, timeout=30,
                )
            except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                print(f"::error::PR #{number} policy refresh failed: {exc}")
                failed.append(number)
    if failed:
        raise SystemExit(f"Could not refresh PRs: {failed}")


if __name__ == "__main__":
    refresh(os.environ["GITHUB_REPOSITORY"], "ci.yml", os.environ["GITHUB_SHA"])
