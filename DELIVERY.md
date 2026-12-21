# ci-workflows Delivery

Repositories now define standard GitHub Actions directly in their own `.github/workflows/`. This repository builds no artifacts and deploys nothing.

## CI

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs a single required job, `ci-gate`, on every pull request and push to `main`:

1. Checks git whitespace on pull requests (`git diff --check`).
2. Validates workflow YAML syntax.
3. Compiles any tracked Python files.

## Merging and History

- Squash-merge pull requests once `ci-gate` is green.
- Never rewrite `main` history; any legacy commit SHAs remain immutable.
- If a commit breaks `main`, revert it via pull request.
