"""Synchronize the calling repository with the shared label catalog."""

import os
from urllib.parse import quote

from github_policy import GitHub, load_labels


def sync_labels(github, labels):
    current = {row["name"].casefold(): row for row in github.pages("labels")}
    for name, row in labels.items():
        desired = {key: row[key] for key in ("name", "color", "description")}
        original = current.get(name)
        if original is None:
            github.api(f"{github.root}/labels", method="POST", data=desired)
        elif any(original.get(key) != value for key, value in desired.items()):
            path = quote(original["name"], safe="")
            github.api(f"{github.root}/labels/{path}", method="PATCH", data={
                "new_name": name, "color": row["color"], "description": row["description"],
            })

    for name in sorted(current.keys() - labels.keys()):
        print(f"Outside preset catalog: {current[name]['name']!r}")


if __name__ == "__main__":
    try:
        sync_labels(GitHub(os.environ["GITHUB_REPOSITORY"]), load_labels())
    except (KeyError, OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
