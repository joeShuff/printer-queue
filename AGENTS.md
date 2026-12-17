# Agent rules

## Branching

| Branch    | Role                         | Image built on push                                    |
|-----------|------------------------------|--------------------------------------------------------|
| `develop` | Integration branch           | `ghcr.io/joeshuff/printer-queue:edge` (runs on the home server) |
| `main`    | Releases only                | `:latest`, plus the Home Assistant add-on images       |
| `v*` tags | Versioned releases from main | `:1.2.3`, `:1.2`, `:1`                                 |

- **All work targets `develop`.** Create every branch from the latest `origin/develop`, and open every pull request with `develop` as the base. A change merged into `main` never reaches `:edge`, so it never reaches the server.
- **Never open a PR into `main`, and never push to `main` or `develop` directly.** A required check (`.github/workflows/main-from-develop.yml`) fails any PR into `main` that doesn't come from `develop`. `main` only moves when the maintainer merges `develop` into it for a release. Don't do that yourself unless asked.
- **Name branches by type:** `feature/…`, `fix/…`, `design/…` or `docs/…`, then a short kebab-case description. If your session gives you a branch name, use that.
- **One topic per branch.** Unrelated changes go on separate branches and in separate PRs.
- **Don't push to a branch whose PR has been merged.** Start a new branch from `origin/develop` for follow-up work, and open a new PR.
- **Don't rewrite shared history.** No force-pushes or rebases on `develop`, `main`, or a branch someone else is working on.

## Pull requests

- Before you open a PR, check that its base is `develop`.
- Put screenshots in the PR description. Don't commit them to the repo.
- Say what you tested and what you couldn't test, for example on a real printer.

## Releases

- The version lives in `app/version.py`, `addon/config.yaml` and `docs/openapi.json`. Change it only with `python scripts/bump_version.py patch|minor|major` (or the **Bump version** Actions workflow, which opens the PR into `develop` for you). `tests/test_version.py` fails if the three disagree.
- A develop → main PR fails the `version-bumped` check until the version is higher than `main`'s.
- Merging into `main` tags `vX.Y.Z`, publishes a GitHub release and builds the semver images (`release.yml`). Don't tag by hand.
