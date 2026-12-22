# Releasing PS Update Watchers

The release workflow is [`.github/workflows/release.yml`](../.github/workflows/release.yml).
It is triggered only by tags matching `v*`, so ordinary pushes to `main` never
publish packages.

## One-time repository setup

1. Enable GitHub Actions for the repository and protect `main` with the CI
   checks you want to require.
2. The GitHub Release job works with the automatically provided
   `GITHUB_TOKEN`; no personal access token is needed.
3. PyPI publishing is opt-in through Trusted Publishing:
   - Create the `ps-update-watchers` project on PyPI or reserve the pending
     publisher in PyPI's publishing settings.
   - Configure a GitHub Trusted Publisher with owner `Al-Azif`, repository
     `ps-update-watchers`, workflow filename `release.yml`, and environment
     name `pypi`.
   - Create a GitHub Actions environment named `pypi` and add any approval or
     branch/tag protection you want.
   - Add the repository variable `PUBLISH_TO_PYPI` with value `true` when you
     are ready to publish. Without that variable the job is skipped and a
     GitHub Release is still created.

No PyPI token or password is stored as a repository secret.

## Version bump

The release version is `ps_update_watchers/_version.py`. Keep
`ps_update_core.py`'s `__version__` identical; the release verification and unit
tests reject drift. Update `CHANGELOG.md` and commit the version change.

```text
1.0.0 -> 1.1.0  # new functionality
1.0.0 -> 1.0.1  # fixes only
```

Run the same checks as CI:

```text
python -m unittest discover -s tests -v
ruff check .
ruff format --check .
mypy ps_update_core.py ps_update_watchers scripts packaging tests
python scripts/validate_skill.py
```

## Publish a release

Tag the exact verified commit and push the tag:

```text
git tag -a v1.0.0 -m "v1.0.0"
git push origin v1.0.0
```

The workflow then:

1. Verifies that the tag matches the package version and that the core version
   matches too.
2. Runs Ruff, Mypy, Skill validation, and the full unit test suite.
3. Builds the sdist and wheel, checks their metadata with Twine, installs the
   wheel into a clean virtual environment on Linux, and smoke-tests every
   command.
4. Packages the portable Agent Skill ZIP.
5. Builds three native one-file executables on each of `ubuntu-latest`,
   `windows-latest`, and `macos-latest`, smoke-tests `--version`, and archives
   the three executables with `README.md` and `LICENSE`.
6. Downloads all artifacts, creates an aggregate `SHA256SUMS`, and creates or
   updates the GitHub Release. Re-running the workflow uploads assets with
   `--clobber` instead of failing on an existing release.
7. If `PUBLISH_TO_PYPI` is `true`, publishes the sdist and wheel through PyPI
   Trusted Publishing.

Expected release assets include:

```text
ps_update_watchers-1.0.0-py3-none-any.whl
ps_update_watchers-1.0.0.tar.gz
ps-update-watchers-skill-1.0.0.zip
ps-update-watchers-skill-1.0.0.zip.sha256
ps-update-watchers-1.0.0-linux-x86_64.tar.gz
ps-update-watchers-1.0.0-windows-x86_64.zip
ps-update-watchers-1.0.0-macos-<runner-arch>.tar.gz
*.sha256
SHA256SUMS
```

The operating-system and architecture portion of standalone archive names is
computed on the build runner, so it reflects that runner rather than a
cross-compiled target.

## Platform notes

- GitHub-hosted runners build natively for the runner's host architecture.
  Matrix entries can be added later for ARM Linux or Intel/Apple Silicon macOS
  runners without changing the packaging script.
- PyInstaller outputs are not code-signed or notarized in this workflow.
  Windows SmartScreen and macOS Gatekeeper may warn on first launch. Add signing
  and notarization as separate protected jobs before distributing broadly.
- `ps-update-watchers` has no runtime dependencies, so no dependency lockfile is
  needed for the application itself. Dependabot monitors the development
  dependencies and GitHub Actions versions.

## Local release rehearsal

```text
python -m build
python -m twine check dist/*
python scripts/package_skill.py --output-dir release-assets
python scripts/build_binaries.py
python scripts/package_binaries.py --dist-dir build/binaries --output-dir release-assets --version v1.0.0
python scripts/generate_checksums.py release-assets
```

PyInstaller cannot cross-compile, so run `build_binaries.py` on each target OS to
reproduce all standalone archives locally.
