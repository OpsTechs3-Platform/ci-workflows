# ci-workflows

Public repository (`OpsTechs3-Platform/ci-workflows`). Repositories now use standard GitHub Actions directly in their own `.github/workflows/` rather than shared reusable governance workflows here.

## Layout

- `README.md` — repository status note.
- `DELIVERY.md` — CI and merge notes.
- `.github/workflows/ci.yml` — single required CI workflow (`ci-gate`).

## Commands

- Validate YAML files: `python3 -I -B -c 'import glob, yaml; [yaml.safe_load(open(f, encoding="utf-8")) for f in sorted(glob.glob(".github/workflows/*.yml"))]'`
- Syntax check any Python files: `python3 -I -B -c 'import os, subprocess; [compile(open(os.fsdecode(p), "rb").read(), os.fsdecode(p), "exec") for p in subprocess.check_output(["git", "ls-files", "-z", "--", "*.py"]).split(b"\0") if p]'`

## Rules

- Public repository: never commit secrets, personal emails, private hostnames, IP addresses, internal paths, or private repository/project names.
- Pin third-party GitHub Actions to full commit SHAs with version comments and keep `persist-credentials: false` on checkouts.
- Where this file disagrees with workflow configuration, the workflow wins; update this file in the same PR.
