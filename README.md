# PS Update Watchers

Cron-friendly watchers that detect new PS4/PS5 system software, save the update
XML, and download the system and recovery PUPs. The project is both a legacy
pair of standalone scripts and an installable, dependency-free Python package
with native Windows, Linux, and macOS release executables.

- `ps-update-check` / `python -m ps_update_watchers` — unified CLI for one or
  both consoles.
- `ps4-update-check` — PS4 watcher (MD5 checksums, recovery URL from XML).
- `ps5-update-check` — PS5 watcher (SHA-256 checksums, recovery URL from
  the official support page).
- `ps_update_core.py` — shared standard-library core used by both platforms.
- `skills/ps-update-watchers/` — portable Agent Skill for LLM agents.

## Requirements

- Python 3.10 or newer when installing the Python package.
- No third-party runtime dependencies.
- Works on POSIX (`fcntl.flock`) and Windows (`msvcrt.locking`).
- Standalone release executables need no separate Python installation.

## Install

### Python package

From PyPI, preferably as an isolated command:

```text
pipx install ps-update-watchers
# or
uv tool install ps-update-watchers
# or
python -m pip install ps-update-watchers
```

This installs three console commands: `ps-update-check`,
`ps4-update-check`, and `ps5-update-check`.

For a one-off run without installing: `uvx --from ps-update-watchers
ps-update-check --platform ps4 --base-dir /srv/ps-updater`.

### Release executables

Download the archive for your operating system and architecture from the
[GitHub Releases page](https://github.com/Al-Azif/ps-update-watchers/releases).
Each Tar.gz/ZIP contains `ps-update-check`, `ps4-update-check`, and
`ps5-update-check` (`.exe` on Windows), plus `README.md` and `LICENSE`. The
release also includes `SHA256SUMS` and a portable Agent Skill ZIP.

Extract the archive to a trusted location and run `ps-update-check --version`.
The executables are currently unsigned, so Windows SmartScreen or macOS
Gatekeeper may show a first-run warning.

### From a checkout

```text
python -m ps_update_watchers --version
# or install the package and commands:
python -m pip install .
```

The historical files `python ps4-update-check.py` and
`python ps5-update-check.py` still work and remain import-compatible for
existing embedding code.

## Usage

```text
ps-update-check [--platform {ps4,ps5,all}] [--region REGION] [--base-dir DIR]
ps4-update-check [--region REGION] [--base-dir DIR]
ps5-update-check [--region REGION] [--base-dir DIR]
```

- `--platform`: `ps4`, `ps5`, or `all` (the unified default). `all` runs PS4 and
  then PS5; both are attempted and the exit code is non-zero if either failed.
- `--region`: default `us`; valid values are
  `jp us eu kr uk mx au sa tw ru cn hk br`.
- `--base-dir`: output root. It takes precedence over `BASE_DIR`.
- With no override, installed commands use the current working directory,
  frozen executables use the executable's directory, and the legacy
  `ps4-update-check.py` / `ps5-update-check.py` launchers keep their historical
  default of the directory containing the script.
- Exit code `0`: success, no change, or another update check holds the shared
  lock. Exit code `1`: validation, network, parsing, state, or download failure.
  Exit code `2`: command-line usage error. Inspect the log to distinguish a
  no-change result from lock contention.

Examples:

```text
ps-update-check --platform ps4 --region us --base-dir /srv/ps-update-watchers
ps4-update-check --base-dir C:\PSUpdateWatchers
SET BASE_DIR=D:\PSUpdateWatchers
ps5-update-check --region eu
```

A real changed release downloads both PUPs, so a check can transfer many
gigabytes. There is no dry-run or metadata-only mode.

Cron example:

```cron
*/15 * * * * /usr/local/bin/ps4-update-check --region us --base-dir /var/lib/ps-update-watchers
*/15 * * * * /usr/local/bin/ps5-update-check --region us --base-dir /var/lib/ps-update-watchers
```

Legacy cron usage still works:

```cron
*/15 * * * * /usr/bin/python3 /opt/ps-updater/ps4-update-check.py --region us
*/15 * * * * /usr/bin/python3 /opt/ps-updater/ps5-update-check.py --region us
```

## Files written under `BASE_DIR`

| Purpose                          | PS4                                | PS5                                |
|----------------------------------|------------------------------------|------------------------------------|
| State timestamp (default region) | `.ps4-updatelist.last-modified`    | `.ps5-updatelist.last-modified`    |
| Rotating log                     | `ps4-update-check.log`             | `ps5-update-check.log`             |
| Update XML                       | `ps4-updatelist_<version>.xml`     | `updatelist_<version>.xml`         |
| System PUP                       | `System/PS4UPDATE_<version>.PUP`   | `System/PS5UPDATE_<version>.PUP`   |
| Recovery PUP                     | `Recovery/PS4UPDATE_<version>.PUP` | `Recovery/PS5UPDATE_<version>.PUP` |

- Existing PS5 XML filenames (`updatelist_*.xml`) and both PUP naming schemes are
  preserved for downstream scripts.
- Existing files with a different checksum are never overwritten. New content
  under the same version label goes to `.1`, `.2`, etc.
- State is stored per region. The default region (`us`) keeps the historical
  state filename above; other regions use, for example,
  `.ps4-updatelist.eu.last-modified` or `.ps5-updatelist.eu.last-modified`.
- Both scripts share `.ps-update-check.lock` because they write into the same
  `System/` and `Recovery/` directories. Only one update check runs at a time.
  New runs also acquire the legacy `.ps4-update-check.lock` and
  `.ps5-update-check.lock` files non-blockingly, so a rolling upgrade cannot
  race an older watcher process.
- In-progress downloads use checksum-tagged
  `PS4UPDATE_*.PUP.<12-hex>.partial` / `PS5UPDATE_*.PUP.<12-hex>.partial`
  files. Interrupted downloads resume with HTTP Range requests. Unrelated
  `.part`/`.partial` files are never touched, and abandoned watcher partials
  older than seven days are removed on startup.

## Behavior

1. Sends one conditional `GET` (`If-Modified-Since`) for the update list.
   `304 Not Modified` is a no-change result; no `HEAD` request is needed.
2. State is anchored to the `Last-Modified` timestamp of the successful `GET`.
   A five-second regional upload skew is only used when interpreting the
   timestamp. Any `200` response inside that window is still parsed and checked
   against existing verified PUPs, so a real release published within five
   seconds is never skipped.
3. On a real change, fetches the XML (and the PS5 recovery page) with bounded
   response sizes and strict host/scheme validation.
4. Extracts checksums from the `/sys_<hash>/` and `/rec_<hash>/` URL path:
   MD5 for PS4, SHA-256 for PS5.
5. Saves the XML first as an audit trail, then downloads the system PUP and the
   recovery PUP through resumable, checksum-verified `.partial` files.
6. Retries transient network errors, HTTP 408/425/429/5xx responses, and short
   reads with capped exponential backoff. A checksum mismatch on a resumed
   partial restarts that download from byte zero.
7. Atomically renames each verified PUP and updates the state only after both
   PUPs succeed. A failed recovery download leaves the verified system PUP in
   place; the next run reuses it without downloading it again.

## Embedding from another Python app/script

Named loggers are used everywhere; importing the package or a legacy launcher
does not modify the root logger, install handlers, or call `sys.exit()`.

```python
import logging
from datetime import timedelta
from pathlib import Path

from ps_update_watchers import ps4_update_check as ps4

logger = logging.getLogger("my-updater")
rc = ps4.check_updates(
    region="us",
    base_dir=Path("/srv/ps-updater"),  # or omit to use this module's default
    logger=logger,
    # Optional overrides:
    client=None,  # ps_update_core.HttpClient for tests/custom transport
    download_attempts=4,
    http_retries=3,
    backoff_seconds=1.0,
    partial_max_age=timedelta(days=7),
)
```

The old `runpy.run_path("/opt/ps-updater/ps4-update-check.py")` pattern still
returns the same callable surface. Both adapters retain their legacy callable
helpers (`parse_args`, `main`, `parse_updatelist`, `extract_pup_checksum`,
`save_updatelist_xml`, `download`, `fetch_xml`, `fetch_last_modified`,
checksum helpers, and `acquire_lock`). `save_updatelist_xml()` and `download()`
return the final `Path`; `acquire_lock()` returns a `FileLock` compatible with
common file-handle use through `fileno()` and `close()`. Platform collectors
can use `ps_update_core.run_check(PlatformSpec(...))` directly.

## LLM Agent Skill

The portable skill lives in
[`skills/ps-update-watchers/SKILL.md`](skills/ps-update-watchers/SKILL.md). It
teaches an LLM agent how to choose the platform/region/output root, invoke the
CLI safely, interpret exit codes and logs, avoid deleting resumable partials,
and only create scheduled checks on explicit request.

Install by copying that folder into your agent's skills directory, for example:

```text
# Codex / compatible agents
cp -r skills/ps-update-watchers ~/.agents/skills/
# Claude Code
cp -r skills/ps-update-watchers ~/.claude/skills/
```

Alternatively, download and extract `ps-update-watchers-skill-<version>.zip`
from a GitHub Release; it contains the `ps-update-watchers/` directory ready to
place in a skills folder. The bundled `scripts/run_watcher.py` uses an installed
`ps-update-watchers` package or a checked-out repository found beside the
skill. With no installation it exits `2` with an actionable message.

The skill is instructions plus a small launcher; it does not contain a second
implementation of the watcher. A typical agent request is: "Check the PS5 `us`
update list and keep its state in `/srv/ps-update-watchers`." A real check may
download large PUPs, so the skill tells agents not to claim a dry run exists or
to schedule recurring runs unless asked.

## CI/CD and releases

- [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs the unit suite on
  Linux, Windows, and macOS across Python 3.10, 3.13, and 3.14; runs Ruff, Mypy,
  Skill validation, and version consistency checks; and builds/tests the wheel,
  sdist, and Skill archive.
- [`.github/workflows/release.yml`](.github/workflows/release.yml) runs on `v*`
  tags. It verifies the tag, builds Python distributions and the Agent Skill,
  builds standalone executables natively on Linux, Windows, and macOS, writes
  checksums, and publishes a GitHub Release. Optional PyPI publishing uses
  Trusted Publishing and is enabled with the `PUBLISH_TO_PYPI` repository
  variable.
- Maintainer setup and release steps are in
  [`docs/RELEASING.md`](docs/RELEASING.md).

## Security scope and limitations

- Update XML and console PUP URLs are fetched over HTTP to match console
  behavior. Checksums embedded in the same metadata detect corruption, partial
  transfers, and accidental file mix-ups, but they are not an authenticity
  boundary against an on-path attacker who can rewrite both metadata and PUP.
- The scripts reject non-HTTP(S) schemes, credentials in URLs, non-allowlisted
  hosts (including redirect targets), control characters, oversized or truncated
  metadata, XML DTD/entity declarations (via Expat callbacks across encodings),
  unsafe labels, and malformed checksum path shapes. The PS5 support-page fetch
  enforces HTTPS on its initial URL and every redirect hop.
- Partials are opened with no-follow semantics on POSIX, and regular-file,
  single-hard-link, ownership, and non-group/world-writable checks are applied.
  Windows rejects existing symlink/hard-link partial paths before opening, but
  Python's standard library does not expose an atomic no-follow open flag there.
  Final files are installed with no-clobber semantics.
- Treat `BASE_DIR`, `System/`, `Recovery/`, and the log/state/lock paths as
  trusted local storage writable only by the updater account. Checksums detect
  transfer corruption; they are not a boundary against another principal that
  can modify files or directories inside `BASE_DIR`.

## Tests

```text
python -m unittest discover -s tests -v
```

The suite uses only a local mock HTTP server; it does not download real PUPs.
Development checks are:

```text
ruff check .
ruff format --check .
mypy ps_update_core.py ps_update_watchers scripts packaging tests
python scripts/validate_skill.py
```
