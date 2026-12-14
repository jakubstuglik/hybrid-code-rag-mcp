# Releasing hybrid-code-rag-mcp to PyPI

A push of a tag matching `v*` (for example `v0.25.0`) runs
[`.github/workflows/publish.yml`](../.github/workflows/publish.yml). That
workflow builds the sdist and wheel with `uv build`, publishes them to
PyPI with trusted publishing (no API tokens), and attaches the `dist/`
files to the GitHub Release for that tag. The workflow does not publish
unless the tests passed, the tag equals `v` plus `__version__` in
`src/shared/version.py`, and `CHANGELOG.md` has a `## [X.Y.Z]` heading
for that version. The tag and changelog check runs before the tests.

Do this one-time setup on PyPI before the first tagged release.

## One-time trusted-publisher setup on pypi.org

1. Sign in to [pypi.org](https://pypi.org/) as the package owner.
2. If the project does not exist yet, create it (or publish once by hand,
   then continue here). Open the project, then **Settings** →
   **Publishing**.
3. Under **Add a new pending publisher** (or **Add a new publisher**),
   choose GitHub and fill in:

   | Field | Value |
   |---|---|
   | Owner | `jakubstuglik` |
   | Repository | `hybrid-code-rag-mcp` |
   | Workflow name | `publish.yml` |
   | Environment name | `pypi` |

4. Save the publisher. PyPI will accept uploads from that workflow only
   when it runs on this repository, with the `pypi` GitHub Environment.

## One-time GitHub Environment

In the GitHub repository: **Settings** → **Environments** → create an
environment named exactly `pypi`. No secrets are required (trusted
publishing uses `id-token: write`). Optional: add a protection rule so
a release needs approval.

## Cutting a release

1. The working tree on `master` (or the release branch) is clean and CI
   is green.
2. Tag the version that is already in `src/shared/version.py`, for
   example `git tag -a v0.25.0 -m "v0.25.0"` (the workflow does not
   bump the version for you).
3. Push the tag: `git push origin v0.25.0`.
4. Check the **Publish** workflow, the PyPI project page, and the GitHub
   Release assets.

There is no token to rotate. To stop publishing, remove the publisher on
PyPI or the `pypi` environment on GitHub.
