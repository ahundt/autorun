# Releasing autorun

The runbook for cutting a release: bump the version everywhere, prove the
candidate, publish it. Follow the steps in order; the reference material at the
end answers "which files" and "what went wrong last time".

## The release run, stage by stage

Work top to bottom: one-time setup, seven numbered stages, and a TestPyPI
rehearsal that sits between Stage 3 and Stage 4. Every public write is marked
**RELEASER**: do not push, tag, approve, or publish while preparing a candidate
on someone else's behalf.

Steps that have a website route give both it and the equivalent commands. They
do the same thing; the browser suits a step you want to look at before
committing to it, the commands suit inspection and repetition.

| Step | What it does |
|---|---|
| [Before you start](#before-you-start) | Register the PyPI and TestPyPI pending publishers and the two GitHub environments. Once per project. **RELEASER** |
| [Stage 1](#stage-1-version-bump-and-release-notes) | Bump the version at every [version site](#current-inventory), write the CHANGELOG section, generate the notes, and rehearse the upgrade in a scratch home. |
| [Stage 2](#stage-2-pre-flight-checks) | Run every gate against one candidate SHA. Nothing public happens yet. |
| [Stage 3](#stage-3-push-the-candidate-and-wait-for-ci--releaser-public-write) | Push the candidate and wait for exact-SHA CI. **RELEASER** |
| [Rehearsal](#rehearse-on-testpypi-before-any-tag) | `gh workflow run publish.yml` uploads to TestPyPI only, proving OIDC before the tag. |
| [Stage 4](#stage-4-tag-and-push--releaser-public-write) | Create and push the annotated tag. **RELEASER** |
| [Stage 5](#stage-5-verify-the-tag-then-approve-the-tag-run--releaser-public-write) | Confirm the tag names the proven commit, then approve `pypi`. This approval is what publishes to PyPI, and the version becomes permanent. **RELEASER** |
| [Stage 6](#stage-6-check-the-github-release-the-tag-run-created) | The tag run's `github-release` job publishes the GitHub release from `docs/releases/<version>.md` once PyPI succeeds, marked prerelease exactly when the version is an RC. Check it; create it by hand only to repair a run or backfill an old tag. |
| [Stage 7](#stage-7-verify-the-published-release-from-the-public-install-path) | Install from the public index and confirm the version answers. |

If a step fails after a public write, go to the [recovery table](#recovery-table)
before retrying: a partly-successful step may already have published something.

Everything below the [reference](#reference) divider is lookup material, not steps.

## Before you start

`.github/workflows/publish.yml` uploads one distribution with Trusted
Publishing (OIDC). No API token is stored anywhere.

| Distribution | Source directory | Installs as |
|--------------|------------------|-------------|
| `autorun-ai` | `plugins/autorun` | `uv tool install autorun-ai`, or `'autorun-ai[pdf]'` for PDF extraction |

There is no second package. `plugins/pdf-extractor` is a plugin in every
harness (its own manifest, command, and skill) while its code ships inside
this wheel as `pdf_extraction` behind the `pdf` extra.
`test_documentation_consistency.py::test_the_pdf_plugin_ships_inside_autorun_and_not_beside_it`
holds that in place, and the publish workflow fails the build if the wheel stops
carrying `pdf_extraction`, `extract-pdfs`, or the pdf extras.

### One-time setup — **RELEASER, account access required**

Two registrations are required: one project on each of two indexes. Until the
first upload, register the project as a pending publisher
([PyPI documentation](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)).

At <https://test.pypi.org/manage/account/publishing/> and
<https://pypi.org/manage/account/publishing/>, add a pending publisher for
`autorun-ai` with:

| Field | Value |
|-------|-------|
| Owner | `ahundt` |
| Repository | `autorun` |
| Workflow | `publish.yml` |
| Environment | `testpypi` on TestPyPI, `pypi` on PyPI |

Create `testpypi` and `pypi` at <https://github.com/ahundt/autorun/settings>,
**Environments** in the left sidebar, **New environment**, name it,
**Configure environment**. Give `pypi` a required reviewer so a tag push cannot
reach the real index unattended; `testpypi` needs no protection. Confirm both
environments before rehearsal:

```bash
names=$(gh api repos/ahundt/autorun/environments --jq \
  '[.environments[].name] | sort | join(" ")')
test "$names" = "pypi testpypi"
```

The GitHub API cannot confirm pending-publisher records on PyPI. The releaser
must verify both records in the two account pages before continuing.

**"Pending publishers" is the first-upload path only.** Once an upload creates
the project, the record becomes an ordinary publisher on the project itself and
nothing appears under Pending any more, so a later release that follows this
section looking for it finds an empty page and no explanation. After the first
publication, read the recorded identity from the file's provenance instead. It
needs no login and returns the repository, workflow and environment PyPI
actually accepted:

```bash
release_version=$(sed -n 's/^version = "\(.*\)"$/\1/p' plugins/autorun/pyproject.toml)
curl -sS "https://pypi.org/integrity/autorun-ai/$release_version/autorun_ai-$release_version-py3-none-any.whl/provenance" \
  | python3 -c 'import json,sys; a=json.load(sys.stdin)["attestation_bundles"][0]["publisher"]; print(a)'
```

## Release Workflow

Every public write below is marked **RELEASER**. Do not push, tag, or create a
GitHub release while preparing a candidate on someone else's behalf.

Tools: `git`, `gh` (logged in), `uv`, `jq`, `curl` and `shasum`, plus `claude`
for the marketplace rehearsal. The gated scripts use only POSIX `grep` and
`sed` for text; ripgrep (`rg`) is needed only for the manual version search in
[Quick Method](#quick-method).

Every command in this checklist passes `--locked`. It is the same rule
`.github/workflows/ci.yml` follows and
`test_documentation_consistency.py::test_every_release_gate_environment_is_the_locked_one`
enforces on both files: a candidate is validated against the graph `uv.lock`
commits, never against a fresh resolution that the release will not ship. A
command that must run outside the lock has to say why, on the line.

### Stage 1: Version bump and release notes

1. Bump the version at every [version site](#current-inventory).
2. Write the release's section in `CHANGELOG.md`, headed
   `## [<version>] - YYYY-MM-DD` with today's date in New York, which
   `scripts/release_notes.py --today` prints wherever you are. Stage 4 requires
   the date to be the tag day, and it must be right before Stage 3: the
   TestPyPI rehearsal uploads files built from this commit, and a later commit
   that moves the date changes their bytes (the build timestamp is the commit
   time), which the tag run's digest check rejects, burning the version. If the
   day slips before the rehearsal, move the date and regenerate the notes; once
   it has run, rehearse and tag on the same New York day. The section is the only
   hand-written copy of the notes: `scripts/release_notes.py` renders it into
   `docs/releases/<version>.md`, which becomes the tag annotation and the
   GitHub Release body, and the annotation cannot be corrected once pushed. The
   script rejects a section that breaks these rules:
   1. A summary paragraph comes first: what users get, in two or three
      sentences.
   2. The first heading is `### Upgrading from <previous>`, where `<previous>`
      is the next dated section below, the last release users could install.
      Fold a version that was never published into the release that ships it.
   3. The remaining headings, each optional, in this order: Highlights, Added,
      Changed, Deprecated, Removed, Fixed, Security, For contributors.
   4. Items are numbered, not bulleted, and do not open with a bold heading.
3. Generate the notes. The script puts the version-pinned upgrade commands at
   the top of the Upgrading section and the comparison link at the end:

   ```bash
   uv run --project plugins/autorun --locked python scripts/release_notes.py
   ```

4. Review what the script cannot check:
   1. Each Fixed item states the symptom a user saw, then what happens now, in
      one or two sentences. A fix that changes behavior a user relies on goes
      under Changed.
   2. Test names, function names, and internals go under For contributors.
   3. A fix to something no published release contained is folded into the
      entry for the change itself.
   4. Every claim matches the code. Settle each one against the source or a
      sandboxed run before shortening it.
   5. Give only the generated file to a reader without project context, such
      as a fresh subagent, and fix every place they had to guess. Run the
      `streamline-text` skill this plugin ships for brevity, and the
      `public-facing-writing` audit if you have it installed.
5. **An upgrade is the generated command.** A change that would need anything
   more from users (a config edit, a rename, a migration) blocks the release
   until it ships an automatic migration or a compatibility alias. Only when
   neither is possible does the step go under Upgrading, with the reason.
6. Rehearse that upgrade from the previous release in a scratch home. The block
   runs under `bash` so it pastes the same way into zsh, whose interactive
   shell treats `#` as a command; `sbx` reads `/dev/null` so no command can
   swallow the rest of the script from stdin. `env -u` clears every variable that points a
   harness at a live config directory, and the path stays short because the
   sandbox daemon's socket lives under it:

   ```bash
   bash <<'EOF'
   set -eu
   previous=1.0.0rc5   # the <previous> of step 2
   cache=$(uv cache dir)
   sb=$(mktemp -d /tmp/arup.XXXX)
   mkdir -p "$sb/home/.claude" "$sb/home/.codex" "$sb/home/.pi/agent"
   sbx() {
     env -u CODEX_HOME -u QWEN_HOME -u XDG_CONFIG_HOME -u OPENCODE_CONFIG \
       -u OPENCODE_CONFIG_DIR -u PRIME_AGENT_CODING_AGENT_DIR \
       HOME="$sb/home" USERPROFILE="$sb/home" CLAUDE_CONFIG_DIR="$sb/home/.claude" \
       PI_CODING_AGENT_DIR="$sb/home/.pi/agent" AUTORUN_HOME="$sb/ar" \
       AUTORUN_TEST_STATE_DIR="$sb/st" UV_CACHE_DIR="$cache" \
       UV_TOOL_DIR="$sb/tools" UV_TOOL_BIN_DIR="$sb/bin" PATH="$sb/bin:$PATH" "$@" </dev/null
   }
   # Build the committed tree, not the checkout: a build in place leaves
   # plugins/autorun/build/, which test_build_artifacts_do_not_exist rejects.
   mkdir "$sb/src" && git archive HEAD | tar -x -C "$sb/src"
   (cd "$sb/src" && uv build --package autorun-ai --wheel -o "$sb/dist")
   sbx uv tool install "autorun-ai==$previous"
   sbx autorun --install
   sbx uv tool install --force "$sb"/dist/autorun_ai-*.whl
   sbx autorun --install
   sbx autorun --version     # expect the candidate version
   # Every tree should read "already current" and each hooks file "current".
   sbx autorun --status
   sbx autorun --state-status
   # If state-status reports the compatible task-definition fallback, stop the
   # sandbox daemon with the ownership check below, run
   # `sbx autorun --state-rebuild-tasks`, then repeat install/status. The rebuild
   # is optional offline maintenance; startup must not require it.
   pids=$(lsof -t +D "$sb" 2>/dev/null || true)
   if [ -n "$pids" ]; then
     ps -o pid,command -p $pids
     live_pid=$(awk 'NR == 1 { print $1 }' "$HOME/.autorun/daemon.lock" 2>/dev/null || true)
     for pid in $pids; do test -z "$live_pid" || test "$pid" != "$live_pid"; done
     kill $pids
   fi
   echo "inspect, then remove: $sb"
   EOF
   ```

   A harness whose CLI is not on `PATH` is skipped; put a stub on the
   sandbox's `bin` to exercise its publish step. If the upgrade rehearsal
   exposes a rollback need, use the designated recovery-commit recipe in
   [Roll back a live install](#roll-back-a-live-install-to-the-designated-recovery-commit), not
   `previous=1.0.0rc5`; that variable is only the upgrade source.
7. Commit the bump, the section, and the generated notes together, so every
   commit passes `test_release_notes.py`. Do not push yet.

### Stage 2: Pre-flight checks

These run on the machine you are sitting at, and prove that platform only. A
green local run lets you push. It does not prove the release, because the
Windows and Linux jobs catch failures macOS cannot reproduce. Stage 3's
exact-SHA CI run is what allows tagging.

```bash
# Capture one candidate commit and require every later check to name it.
release_sha=$(git rev-parse HEAD)
git fetch origin main --tags
test -z "$(git status --porcelain=v1)"

# Run from the plugin directories, matching CI discovery/configuration.
(cd plugins/autorun && uv run --project . --locked pytest tests/ -m "not tmux and not e2e and not release" -v)
# The PDF tests stay with their plugin, but the code they import ships in the
# autorun-ai distribution and `plugins/pdf-extractor` deliberately has no
# pyproject.toml — so the environment must come from the autorun project, with
# `--extra pdf` for the backends. Running it as its own project resolves the
# workspace root instead and collects four `ModuleNotFoundError: pdf_extraction`.
uv run --project plugins/autorun --locked --extra pdf pytest plugins/pdf-extractor/tests/ -v
(cd plugins/autorun && uv run --project . --locked pytest tests/test_release_artifacts.py -m release -v)
(cd plugins/autorun && AUTORUN_ENABLE_STATE_BENCHMARK=1 uv run --project . --locked pytest tests/test_state_store_benchmark.py -m benchmark -v -s)

# CONFIG must still load after a version bump. No test above imports it at the
# top level, so a broken table reaches the release as an import error.
uv run --project plugins/autorun --locked python -c "from autorun.config import DEFAULT_INTEGRATIONS; print(len(DEFAULT_INTEGRATIONS))"
# ─────────────────────────────────────────────────────────────────────────────
# LIVE INSTALL BOUNDARY. Everything above this line runs against the checkout
# and a scratch home. The next command is the one exception in this checklist:
# it publishes the candidate to every harness detected on THIS machine, then
# restarts the shared autorun daemon (installer/entrypoint.py runs
# runtime.restart_daemon after a successful install), which every running
# session on the machine uses. Each session still keeps its old hook
# configuration until it restarts. Run it only as the releasing maintainer, on your own machine,
# when you intend that. An agent must not run it without your written
# instruction in the current conversation naming this command — see the
# isolation rule in AGENTS.md §1, which governs every other install here.
#
# It exists because the harness loads the plugin *cache*, not the source, so a
# fix to hooks/hook_entry.py or hooks/hooks.json that never reaches the cache is
# invisible: the live hook keeps running the previous file with nothing to say
# so. The opt-in check below is what reads the cache, and it is meaningless
# without this. For an existing same-version Claude cache, --force refreshes
# payload files through same-directory atomic replacement, keeps the version
# root and .venv in place, backs every edited or unproven file up under
# ~/.autorun/installer/backups/ and prints each backup path. It also reinstalls
# this checkout non-editably into the existing cache venv; do not clear or
# replace that venv, because running sessions retain its interpreter path.
# To rehearse instead of committing, run the same command with HOME,
# USERPROFILE, PI_CODING_AGENT_DIR, AUTORUN_HOME and AUTORUN_TEST_STATE_DIR
# redirected to a scratch tree, as the marketplace rehearsal below in this
# stage does, and skip the cache check.
uv run --project plugins/autorun --locked python -m autorun --install --force
# ─────────────────────────────────────────────────────────────────────────────
# The command above restarts the shared daemon after a successful install.
# Hook configuration is read once at session start, so a hook manifest change
# takes effect in the NEXT session, not this one.

# Opt-in, and only meaningful after that reinstall: the e2e tests read this
# machine's installed copies (the Claude plugin cache carries this tree's hook
# files and no other harness's, the installed Gemini extension's hooks match,
# the extension is registered). No CI runner has those copies, so apart from
# the paid real_money tests this is the only place these run. Skipped by
# default so an ordinary source edit does not fail the suite before the
# reinstall.
# Require passes, not skips: with the variable set the Claude cache checks fail
# when the cache is missing, and only the two Gemini checks may skip (the
# retired Gemini CLI is installed only with --gemini).
(cd plugins/autorun && AUTORUN_ENABLE_LIVE_INSTALL_CHECKS=1 uv run --project . --locked pytest tests/ -m "e2e and not real_money" -v)

# No existing tag for this version (both print nothing)
release_version=$(sed -n 's/^version = "\(.*\)"$/\1/p' plugins/autorun/pyproject.toml)
git tag -l "v$release_version"
git ls-remote --tags origin "v$release_version"
```

Rehearse the marketplace install from the exact candidate checkout, never the
live home. This validates what a fresh Claude install will copy without waiting
for the tag. Keep the scratch directory until its files have been inspected.

```bash
scratch_root=$(mktemp -d "${TMPDIR:-/tmp}/autorun-rehearsal.XXXXXX")
mkdir -p "$scratch_root/home"
git worktree add --detach "$scratch_root/checkout" "$release_sha"
env HOME="$scratch_root/home" USERPROFILE="$scratch_root/home" \
  CLAUDE_CONFIG_DIR="$scratch_root/home/.claude" \
  AUTORUN_HOME="$scratch_root/autorun-home" \
  AUTORUN_TEST_STATE_DIR="$scratch_root/state" \
  claude plugin marketplace add "$scratch_root/checkout" --scope user
env HOME="$scratch_root/home" USERPROFILE="$scratch_root/home" \
  CLAUDE_CONFIG_DIR="$scratch_root/home/.claude" \
  AUTORUN_HOME="$scratch_root/autorun-home" \
  AUTORUN_TEST_STATE_DIR="$scratch_root/state" \
  claude plugin install ar@autorun --scope user
env HOME="$scratch_root/home" USERPROFILE="$scratch_root/home" \
  CLAUDE_CONFIG_DIR="$scratch_root/home/.claude" \
  claude plugin list
find "$scratch_root" -type f -print | sort
```

The inventory must contain the registered `ar@autorun` plugin and must not
contain `.coverage`, `coverage.xml`, `htmlcov`, `.ruff_cache`, or a development
`.venv` copied from the checkout. Claude may create and own a managed `.venv`
later; the installer must preserve that runtime. Do not point this rehearsal at
`~/.claude`, `~/.codex`, or a running daemon's state directory. After inspecting
the result, detach it with `git worktree remove "$scratch_root/checkout"` before
discarding the scratch directory.

### Stage 3: Push the candidate and wait for CI — **RELEASER public write**

Push the candidate to a `ci/` branch first. `ci.yml` runs all twelve jobs on
any `ci/**` push, and `main` stays where it is, so a Linux or Windows failure
never reaches a marketplace install. The gated block below reads that run;
the command that moves `main` comes after it.

```bash
git push origin "$release_sha":refs/heads/ci/candidate
```

A local macOS run cannot stand in for this: on 2026-11-13, 255 commits that
passed locally went straight to `main` and failed 8 of 12 jobs there. Use the
same `ci/<topic>` push for any ordinary change that touches paths, processes,
encodings, sockets, file modes or SQLite features.

All twelve expanded jobs must be green, not just the matrix. The seven-entry
matrix covers Python 3.10-3.14 on Ubuntu plus macOS 3.13 and Windows 3.13; five
more expanded jobs run: `coverage` (75% floor), `release-artifacts` on Ubuntu
and Windows (`-m release`), `tmux-integration` (`-m tmux`), and
`state-benchmark` (`-m benchmark`). Those dedicated jobs are the only place
their markers run, since the matrix deselects them.

Two CI failures look like something else. A job that dies in "Install
dependencies" with "Unable to find lockfile at `uv.lock`" means the lockfile is
missing from the checkout, not that a dependency broke. A job whose JUnit XML
never appears, with a `+++ Timeout +++` stack dump instead of a test summary,
hit the global per-test timeout in `pyproject.toml`: pytest-timeout kills the
whole session, so the remaining tests never run and the first reported failure
is the only one you get.

Browser: <https://github.com/ahundt/autorun/actions/workflows/ci.yml>, newest
run. Check its commit against `$release_sha` before reading the result; a run
for an earlier push looks identical at a glance.

The gated blocks from here to Stage 4 run as one `bash` script with `set -e`,
so the first failed check stops everything after it. Pasted as bare lines into
an interactive shell, a failed `test` only sets a status and the next line runs
anyway, which in Stage 4 is `git push` of a tag that cannot be moved. They take
`release_sha` from your shell, and nothing inside reads stdin (a command that
did would consume the rest of the script).

```bash
release_sha="$release_sha" bash <<'EOF'
set -euo pipefail
# Find the push run for the exact candidate, then verify its identity.
run_id=$(gh run list --workflow ci.yml --commit "$release_sha" --event push \
  --limit 1 --json databaseId --jq '.[0].databaseId')
test -n "$run_id"
test "$(gh run view "$run_id" --json headSha --jq .headSha)" = "$release_sha"

# Wait for completion and require all twelve expanded jobs to succeed.
gh run watch "$run_id" --exit-status
test "$(gh run view "$run_id" --json jobs --jq '.jobs | length')" = 12
test "$(gh run view "$run_id" --json jobs --jq \
  '[.jobs[] | select(.conclusion != "success")] | length')" = 0

# A green run can still carry deprecation and tool warnings that fail the next
# one. Read them before tagging.
gh run view "$run_id" --log | { grep -Ei 'warn|deprecat' || true; } | sort -u
echo "CI green for $release_sha: run $run_id"
EOF
```

Only after that block prints `CI green`, move `main` to the same commit:

```bash
git push origin "$release_sha":main
git fetch origin main
test "$(git rev-parse origin/main)" = "$release_sha"
```

The GitHub-backed Claude marketplace follows the repository's default branch,
not a release asset. Requiring `origin/main`, the CI run, and the later tag to
name the same SHA keeps a fresh marketplace install identical to the RC.

If it stops, read the failure with `gh run view <run id> --log-failed`. A
Windows job that failed on a hook timeout or a lock timeout can be retried once
with `gh run rerun <run id> --failed`; anything else is a defect to fix and
push, which starts Stage 3 again with a new SHA.

The workflow file is part of the release trust boundary. Every external
`uses:` reference must remain pinned to a full 40-character commit SHA; the
trailing version comment is for humans.

### Rehearse on TestPyPI before any tag

Run this only after Stage 3 has pushed `publish.yml` and exact-SHA CI is green.
`workflow_dispatch` builds and publishes to TestPyPI only; its
`testpypi_only` input defaults to true, so the rehearsal cannot reach PyPI:

Run it on the New York day you will tag (Stage 1 step 2): the CHANGELOG date
is inside the uploaded files, and TestPyPI keeps the first upload for good.

The dispatch, the wait and the verification that follows are one script. `gh
run list` can answer before the new run exists, so the script waits for a run
that was not there before the dispatch and names `$release_sha`.

Install the exact files the successful run uploaded, not a version chosen
between two indexes. Current uv stops at the first index that contains a
distribution name, so a production RC1 can hide a TestPyPI RC2 even when the
TestPyPI URL appears first on the command line. `unsafe-best-match` avoids that
failure by trusting both indexes equally, but the release gate needs no such
broad exception: select the candidate by its direct TestPyPI URL and leave PyPI
as the dependency index.

Download the files built by this run, resolve their TestPyPI records by exact
filename, and require TestPyPI's SHA-256 values to match before installing:

```bash
release_sha="$release_sha" bash <<'EOF'
set -euo pipefail
test "$(git rev-parse origin/main)" = "$release_sha"
release_version=$(sed -n 's/^version = "\(.*\)"$/\1/p' plugins/autorun/pyproject.toml)
release_day=$(uv run --project plugins/autorun --locked python scripts/release_notes.py --today)
grep -qxF "## [$release_version] - $release_day" CHANGELOG.md

before=$(gh run list --workflow publish.yml --event workflow_dispatch --limit 20 \
  --json databaseId --jq '.[].databaseId')
gh workflow run publish.yml --ref main
run_id=""
for _ in $(seq 1 30); do
  run_id=$(gh run list --workflow publish.yml --branch main --event workflow_dispatch \
    --limit 5 --json databaseId,headSha \
    --jq ".[] | select(.headSha == \"$release_sha\") | .databaseId" \
    | grep -vxF "${before:-none}" | head -n 1 || true)
  [ -n "$run_id" ] && break
  sleep 5
done
test -n "$run_id"
gh run watch "$run_id" --exit-status

sandbox=$(mktemp -d /tmp/ar-testpypi.XXXX)
gh run download "$run_id" -n dist-autorun -D "$sandbox/dist"
wheel=$(find "$sandbox/dist" -maxdepth 1 -name '*.whl' -print -quit)
sdist=$(find "$sandbox/dist" -maxdepth 1 -name '*.tar.gz' -print -quit)
test "$(find "$sandbox/dist" -maxdepth 1 -name '*.whl' | wc -l | tr -d ' ')" = 1
test "$(find "$sandbox/dist" -maxdepth 1 -name '*.tar.gz' | wc -l | tr -d ' ')" = 1
metadata="$sandbox/testpypi.json"
curl --fail --silent --show-error --location \
  "https://test.pypi.org/pypi/autorun-ai/$release_version/json" -o "$metadata"
wheel_name=$(basename "$wheel")
sdist_name=$(basename "$sdist")
test "$(jq --arg name "$wheel_name" '[.urls[] | select(.filename == $name and (.yanked | not))] | length' "$metadata")" = 1
test "$(jq --arg name "$sdist_name" '[.urls[] | select(.filename == $name and (.yanked | not))] | length' "$metadata")" = 1
wheel_url=$(jq -er --arg name "$wheel_name" '.urls[] | select(.filename == $name and (.yanked | not)) | .url' "$metadata")
sdist_url=$(jq -er --arg name "$sdist_name" '.urls[] | select(.filename == $name and (.yanked | not)) | .url' "$metadata")
wheel_index_sha=$(jq -er --arg name "$wheel_name" '.urls[] | select(.filename == $name) | .digests.sha256' "$metadata")
sdist_index_sha=$(jq -er --arg name "$sdist_name" '.urls[] | select(.filename == $name) | .digests.sha256' "$metadata")
test "$(shasum -a 256 "$wheel" | cut -d' ' -f1)" = "$wheel_index_sha"
test "$(shasum -a 256 "$sdist" | cut -d' ' -f1)" = "$sdist_index_sha"

# Use throwaway tool roots so the rehearsal cannot disturb installed CLIs.
# Test the plain form too: it proves no extraction dependency is required.
mkdir -p "$sandbox/plain-bin" "$sandbox/pdf-bin"
UV_TOOL_DIR="$sandbox/plain-tools" UV_TOOL_BIN_DIR="$sandbox/plain-bin" \
  uv tool install --index-url https://pypi.org/simple/ "autorun-ai @ $wheel_url"
test "$(HOME="$sandbox/plain-home" AUTORUN_HOME="$sandbox/plain-ar" \
  "$sandbox/plain-bin/autorun" --version)" = "autorun $release_version"
UV_TOOL_DIR="$sandbox/pdf-tools" UV_TOOL_BIN_DIR="$sandbox/pdf-bin" \
  uv tool install --index-url https://pypi.org/simple/ "autorun-ai[pdf] @ $wheel_url"
HOME="$sandbox/pdf-home" AUTORUN_HOME="$sandbox/pdf-ar" \
  "$sandbox/pdf-bin/extract-pdfs" --list-backends

# A direct sdist URL forces the unusual build backend path. Disable uv's cache
# so this proves the sdist itself builds and contains both import packages.
UV_NO_CACHE=1 uv run --isolated --no-project --index-url https://pypi.org/simple/ \
  --with "autorun-ai @ $sdist_url" \
  python -c "import autorun, pdf_extraction; assert autorun.__version__ == '$release_version'"
echo "TestPyPI rehearsal passed: run $run_id, files in $sandbox"
EOF
```

TestPyPI refuses a re-upload of an existing file. The workflow passes
`skip-existing: true` there so an identical rerun succeeds; PyPI remains strict.
A changed artifact needs a new version and a complete restart from Stage 1.

### Stage 4: Tag and push — **RELEASER public write**

Derive the tag from the declared version instead of typing it. `v1.0.0-rc1` for
`1.0.0rc1` is a plausible slip, and a wrong tag on a public repository is one of
the writes the recovery table below says to stop on rather than correct in
place. `test_every_release_identity_field_declares_the_same_version` separately
guarantees that every manifest agrees with the field read here, so one substitution
covers them all.

```bash
release_sha="$release_sha" bash <<'EOF'
set -euo pipefail
test "$(git rev-parse HEAD)" = "$release_sha"
release_version=$(sed -n 's/^version = "\(.*\)"$/\1/p' plugins/autorun/pyproject.toml)
test -n "$release_version"
release_tag="v$release_version"

# The tag body below is the notes file byte-for-byte, and a pushed tag cannot be
# moved. A version bump prepared days before the tag day therefore bakes a stale
# date into the annotation and into the release page, permanently. 421732cc had
# to move a release date for this reason; these two checks are what make the
# next one fail loudly instead. `release_notes.py --check` only requires the
# date to be real and not in the future, which a stale date also satisfies.
# The tag day is the New York calendar day, not this machine's: `date +%F`
# would stamp a different day when the releaser is travelling.
release_day=$(uv run --project plugins/autorun --locked python scripts/release_notes.py --today)
test "$(sed -n 's/^Date: //p' "docs/releases/$release_version.md")" = "$release_day"
grep -qxF "## [$release_version] - $release_day" CHANGELOG.md
# The notes must still be the CHANGELOG section rendered; moving the date means
# regenerating them.
uv run --project plugins/autorun --locked python scripts/release_notes.py --check

# -F, not -m: the annotated tag carries the release body, so `git show` gives the
# notes to anyone with a clone and they do not live only on GitHub.
#
# --cleanup=verbatim is what makes that true. git's default for -F is
# --cleanup=strip, which reads a leading '#' as a comment and deletes the line,
# so plain -F silently removes the title, every '##' section heading, and the
# '#' comments inside the install snippet, then collapses blank runs. Measured
# on this file: 155 lines in, 137 out, all 10 '#' lines gone. With verbatim the
# annotation is byte-identical to the source. TZ records the tag time with a
# New York offset, like every earlier tag, wherever this machine is.
TZ=America/New_York git tag -a "$release_tag" "$release_sha" --cleanup=verbatim \
  -F "docs/releases/$release_version.md"

# Prove the round trip before pushing, while the tag is still local and cheap to
# redo (`git tag -d "$release_tag"`). After the push the recovery table forbids
# moving it. The second sed drops a signature block, which tag.gpgSign appends.
diff <(git cat-file tag "$release_tag" | sed -n '6,$p' \
       | sed '/^-----BEGIN [A-Z ]*SIGNATURE-----$/,$d') \
     "docs/releases/$release_version.md"

git push origin "$release_tag"
EOF
```

The first tag pushed under this runbook predates that flag, so its annotation is
the stripped form. It was not retagged. The commit under it is correct, the
published release body comes from `--notes-file` and is unaffected, and moving a
pushed tag is the one thing the recovery table below rules out.

### Stage 5: Verify the tag, then approve the tag run — **RELEASER public write**

```bash
# Stage 4 set these inside its own `bash`, so this shell derives them again.
release_version=$(sed -n 's/^version = "\(.*\)"$/\1/p' plugins/autorun/pyproject.toml)
test -n "$release_version"
release_tag="v$release_version"
# An empty $release_sha would make both comparisons below `test "" = ""` when
# the tag is missing, so require the Stage 2 value before comparing.
test -n "${release_sha:-}"
test "$(git rev-list -n 1 "$release_tag")" = "$release_sha"
test "$(git ls-remote origin "refs/tags/$release_tag^{}" | cut -f1)" = "$release_sha"
```

The tag push starts `publish.yml`, which runs CI, uploads to TestPyPI, installs
the wheel back from TestPyPI, and then waits on the `pypi` environment's
required reviewer. Approving is the irreversible half of the release: PyPI
versions are immutable, so inspect the run first. Approving also releases the
`github-release` job, which publishes the GitHub release page after PyPI
succeeds (Stage 6). The build job already failed the run if
`docs/releases/<version>.md` was missing or stale, so read that file before
approving: it becomes the public release text.

Browser: <https://github.com/ahundt/autorun/actions/workflows/publish.yml>, open
the tag run. The run page carries a banner reading **"<owner> requested your
review to deploy to pypi"** with a **Review deployments** button, and the parked
job shows as `publish-pypi` / **"pypi waiting for review"**. Use the banner on
the run page itself, not the waiting job. In the dialog it opens, tick `pypi`
and choose **Approve and deploy**.

Everything named above was read off the live gate on 2026-08-23, when
`v1.0.0rc1` became the first tag to reach it. The dialog's own two labels are
the exception and still come from GitHub's review-deployments documentation,
because opening that dialog is a step the releaser takes, not one to rehearse.
Treat the `pending_deployments` commands below as authoritative if the wording
differs.

Commands, for inspection and for repeating the same step without the browser.
The approval call needs a token carrying `repo` and `workflow` scope;
`current_user_can_approve` tells you before you post whether it will work.

**Do not reach for `gh run view --log` here.** GitHub serves a run's logs only
once the whole run is finished, and a run parked at this gate is by definition
unfinished, so the request answers `run <id> is still in progress; logs will be
available when it is complete`. Read the step conclusions instead, and prove the
rehearsal against TestPyPI directly.

```bash
run_id=$(gh run list --workflow publish.yml --branch "$release_tag" \
  --limit 1 --json databaseId --jq '.[0].databaseId')
# The run you are about to approve must be the one for the verified commit.
test "$(gh run view "$run_id" --json headSha --jq .headSha)" = "$release_sha"
gh run view "$run_id"                      # which jobs passed, which is waiting

# Which rehearsal steps ran, readable while the run is still parked.
gh run view "$run_id" --json jobs --jq \
  '.jobs[] | select(.name=="publish-testpypi") | .steps[] | "\(.conclusion)\t\(.name)"'

# Stronger than any log line: repeat the exact-filename and SHA-256 procedure in
# "Rehearse on TestPyPI before any tag" against this tag run's `dist-autorun`
# artifact. An accepted upload only proves TestPyPI took bytes; matching the
# run artifact proves which bytes, and the direct URLs prove those bytes install.
sandbox=$(mktemp -d /tmp/arv.XXXX)
gh run download "$run_id" -n dist-autorun -D "$sandbox/dist"
# Resolve $wheel_url, $sdist_url and both digests exactly as above, then:
uv venv --python 3.13 "$sandbox/venv"
uv pip install --python "$sandbox/venv/bin/python" \
  --index-url https://pypi.org/simple/ "autorun-ai @ $wheel_url"
env HOME="$sandbox/home" AUTORUN_HOME="$sandbox/ar-home" \
  "$sandbox/venv/bin/autorun" --version   # expect $release_version

# Repeat against the sdist. The wheel is prebuilt, so installing it proves
# nothing about the build backend, and this project's backend is the unusual
# part: build_support.py reaches into the sibling pdf-extractor plugin to put
# pdf_extraction inside the one distribution. Only an sdist install runs it, and
# only these users hit it -- --no-binary, an unsupported platform, a policy that
# forbids wheels.
uv venv --python 3.13 "$sandbox/sdist-venv"
UV_NO_CACHE=1 uv pip install --python "$sandbox/sdist-venv/bin/python" \
  --index-url https://pypi.org/simple/ "autorun-ai @ $sdist_url"
"$sandbox/sdist-venv/bin/python" -c "import autorun, pdf_extraction"

# What is pending, and whether you may approve it.
gh api "repos/ahundt/autorun/actions/runs/$run_id/pending_deployments" \
  --jq '.[] | {environment: .environment.name, can_approve: .current_user_can_approve}'

# Approve, naming the environment id the call above reported.
env_id=$(gh api "repos/ahundt/autorun/actions/runs/$run_id/pending_deployments" \
  --jq '.[] | select(.environment.name=="pypi") | .environment.id')
# A failed `test` typed at a prompt does not stop the lines after it, so the
# approval is chained to the checks: it is sent only when the local tag, the
# pushed tag and this run are all at the verified commit. The artifact checks
# above (digests, the two install probes) are yours to read before running
# this; nothing here repeats them.
test -n "${release_sha:-}" && test -n "${release_version:-}" \
  && test "$(git rev-list -n 1 "$release_tag")" = "$release_sha" \
  && test "$(git ls-remote origin "refs/tags/$release_tag^{}" | cut -f1)" = "$release_sha" \
  && test "$(gh run view "$run_id" --json headSha --jq .headSha)" = "$release_sha" \
  && gh api --method POST \
       "repos/ahundt/autorun/actions/runs/$run_id/pending_deployments" \
       -f state=approved -F "environment_ids[]=$env_id" -f comment="rc verified" \
  || echo "STOP: not approved. \$release_sha or \$release_version is empty, the tag is missing or the tag or the run is at another commit, or the request failed."
```

### Stage 6: Check the GitHub release the tag run created

The tag run's `github-release` job creates the page once `publish-pypi`
succeeds, so no separate step can be forgotten. 1.0.0rc5 shows why it is in the
workflow: it reached PyPI on 2026-12-06 and had no release page until
2026-12-19, because this stage used to be a manual command. The job publishes
`docs/releases/<version>.md` from the tagged commit, which the build job checked
with `scripts/release_notes.py --check` before anything was published, and it
sets the prerelease flag by the rule below. If a page for the tag already
exists, the job leaves its text alone and only checks its flags.

Check the result:

```bash
release_version=$(sed -n 's/^version = "\(.*\)"$/\1/p' plugins/autorun/pyproject.toml)
gh release view "v$release_version" --json tagName,isDraft,isPrerelease,url
```

The release text can be corrected in place later, for example with
`gh release edit "v$release_version" --notes-file docs/releases/$release_version.md`;
the PyPI upload cannot.

Create a page by hand only to repair a tag run whose `github-release` job
failed (rerun just that job first: `gh run rerun <run-id> --job <job-id>`), or
to backfill a tag pushed before this job existed. The rest of this section is
that manual route. **RELEASER public write.**

Every pushed `v*` tag gets a release page, release candidates included.
`installer/entrypoint.py:_latest_version` enumerates
`https://api.github.com/repos/ahundt/autorun/releases`, not tags, so a tag with
no release page is invisible to `autorun --update` no matter how it is
flagged, and it offers the reader no reviewed notes. This stage is idempotent
and independent of the calendar: if a tag was pushed and the release page was
never made, run it for that tag now rather than folding the tag into the next
candidate.

The prerelease flag is part of updater correctness, and it follows the
updater's own rule. `installer/entrypoint.py:_latest_version` sets
`allow_prerelease` from whether the *installed* version contains a letter, then
drops every release whose `prerelease` field is true unless that is set. So the
flag must be on exactly when the release's version contains a letter, in both
directions: an RC published without it is offered to stable installs as an
ordinary upgrade, and a stable release published with it is invisible to every
stable install, including the one it creates, so `--update` from it never
finds a later stable release. The command below derives the flag from the
version with that same rule rather than asking anyone to choose it. The flag
governs **self-update only**.

Fresh installs ignore the flag. `claude plugin marketplace add` follows the
default branch, so a fresh install takes whatever `main` holds. A stable user is
never pulled onto an RC by the updater, while anyone installing from scratch
during an RC window gets the RC.

Browser: <https://github.com/ahundt/autorun/releases/new> (or the **Draft a new
release** button on the releases page). Labels below were read off the live form
on 2026-08-22, because GitHub's own documentation for this page is stale: it
describes a "This is a pre-release" checkbox that the form does not have.

1. **Tag: Select tag** — pick the tag Stage 4 already pushed. The control will
   also create a tag on publish ("Choose an existing tag, or create a new tag
   when you publish this release"), and that is the one thing to avoid here: a
   tag made this way is lightweight and carries none of the release body, which
   is exactly what Stage 4's `git tag -a -F` exists to put in it.
2. Confirm **Target: main**.
3. Fill **Release title**, and paste `docs/releases/<version>.md` into
   **Release description**. Leave **Generate release notes** alone; the reviewed
   file is the source, not GitHub's commit summary.
4. Under **Release label**, choose by the version, as the command below does.
   For a release candidate (the version contains a letter, such as `1.0.0rc3`)
   select **Pre-release**; it is a two-option radio group whose default is
   **None**, so leaving it publishes an RC as a production release. For a stable
   version (digits and dots only, such as `1.0.0`) leave it at **None**.
5. **Publish release**, or **Save draft** to look at it first.

`gh release create` has no `--web` flag, so use this URL.

Commands. Use the reviewed release draft, not generated notes, and make retries
idempotent by inspecting first.

**autorun blocks its own release command.** Every maintainer of this repository
runs autorun, and its safety guard answers `gh release create` with `Command
blocked: gh release create` / `The user requires explicit permission before
creating releases`. The guard is doing its job: it checks commands an agent
runs, and a command you type in your own terminal never reaches it. Grant it for
the attempt, or take the browser route above:

```bash
/ar:ok 'gh release create'
```

```bash
# The updater's rule (installer/entrypoint.py:_latest_version): a version with a
# letter in it is a prerelease, one of digits and dots is stable.
# Derived again here so a fresh shell cannot run this stage with empty values,
# which would select the stable branch below.
release_version=$(sed -n 's/^version = "\(.*\)"$/\1/p' plugins/autorun/pyproject.toml)
release_tag="v$release_version"
case "$release_version" in
  "") echo "STOP: no version read from plugins/autorun/pyproject.toml"
      release_kind=--STOP-no-version; expect_prerelease=unknown ;;
  *[A-Za-z]*) release_kind=--prerelease; expect_prerelease=true ;;
  *)          release_kind=--latest;     expect_prerelease=false ;;
esac
# Nothing below runs without a version: `v` alone is not a release tag.
if test -n "$release_version"; then
  if gh release view "$release_tag" >/dev/null 2>&1; then
    gh release view "$release_tag" --json tagName,isDraft,isPrerelease,url
  else
    gh release create "$release_tag" --verify-tag "$release_kind" \
      --title "autorun $release_tag" \
      --notes-file "docs/releases/$release_version.md"
  fi
  test "$(gh release view "$release_tag" --json isPrerelease --jq .isPrerelease)" = "$expect_prerelease"
  test "$(gh release view "$release_tag" --json isDraft --jq .isDraft)" = false
fi
```

### Stage 7: Verify the published release from the public install path

Stage 2's rehearsal installs from a local worktree, which is the right pre-tag
check but is not the command the release notes give users. Run that command
against the published state, in a scratch `HOME`, never `~/.claude`:

```bash
verify_root=$(mktemp -d "${TMPDIR:-/tmp}/autorun-verify.XXXXXX")
mkdir -p "$verify_root/home"
env HOME="$verify_root/home" USERPROFILE="$verify_root/home" \
  CLAUDE_CONFIG_DIR="$verify_root/home/.claude" \
  AUTORUN_HOME="$verify_root/autorun-home" \
  AUTORUN_TEST_STATE_DIR="$verify_root/state" \
  claude plugin marketplace add https://github.com/ahundt/autorun.git --scope user
env HOME="$verify_root/home" USERPROFILE="$verify_root/home" \
  CLAUDE_CONFIG_DIR="$verify_root/home/.claude" \
  AUTORUN_HOME="$verify_root/autorun-home" \
  AUTORUN_TEST_STATE_DIR="$verify_root/state" \
  claude plugin install ar@autorun --scope user
```

The installed plugin's version must equal `$release_version`, and the plugin
must register as `ar` in marketplace `autorun`. Remove the scratch directory once
its contents have been inspected.

### Roll back a live install to the designated recovery commit

The designated known-good code is local tag `recovery/live-known-good`, commit
`bdcdb9ac`. Do not substitute an earlier release candidate. Schema revision 3
keeps compatibility `user_version` 2, so this rollback does not normally need
`--state-rebuild-tasks`; use that command only when `autorun --state-status`
from the candidate explicitly reports the compatible task-definition fallback,
and only offline after every daemon using the store has stopped. Every command
and interactive check in this recipe changes or exercises a live installation
and is therefore a **RELEASER live recovery action**, never an automated
release step.

1. **RELEASER live recovery action — install the pinned distribution:**

   ```bash
   uv tool install --force 'git+https://github.com/ahundt/autorun.git@bdcdb9ac#subdirectory=plugins/autorun'
   ```

2. **RELEASER live recovery action — republish every detected harness asset:**

   ```bash
   autorun --install --force
   ```

   A same-version Claude cache is refreshed in place: the version root and
   `.venv` keep their paths and inodes, edited or unproven files are copied to
   the printed installer backup paths before replacement, and the pinned
   distribution is reinstalled non-editably into the existing cache venv.

3. **RELEASER live recovery action — restart the daemon from the recovery code:**

   ```bash
   autorun --restart-daemon
   ```

4. **RELEASER live recovery action — verify the installed build and asset health:**

   ```bash
   test "$(autorun --version)" = "autorun 1.0.0"
   autorun --status
   ```

   Require `--status` to exit zero, name commit `bdcdb9ac`, and report the hook
   command healthy. Then start a new Claude Code conversation and run
   `/ar:status`; require an autorun status reply before resuming release work.

### Recovery table

| State | Recovery |
|---|---|
| Before the tag is pushed | Delete/recreate the local tag after the fix and repeat every exact-SHA gate. |
| Remote tag exists, GitHub release absent, tag content correct | If the tag run's `github-release` job failed, rerun that job; for a tag pushed before the job existed, take Stage 6's manual route, however late. Every pushed `v*` tag gets its release page, release candidates included. |
| Remote tag exists but the code under it is wrong | Do not move or delete the remote tag. Publish its release page anyway so the tag is not a silent artifact, then fix on `main` and issue the next RC version. |
| GitHub release exists and is correct | Treat a retry as success; verify its tag, commit, draft flag, and that its prerelease flag matches the version (Stage 6). |
| GitHub release exists but content or artifacts are wrong | Do not replace immutable code under the tag. Correct prose in place only when code is unchanged; otherwise issue the next version. |
| Any public step partially succeeds | Inventory remote tag and release state before retrying. Never assume a failed command made no public write. |

---

# Reference

Lookup material. Nothing below here is a step in the release run.

## Unified Versioning

All plugins in this marketplace use the **same version number** for consistency. When releasing a new version, update ALL plugins to the same version.

The root `.claude-plugin/marketplace.json` catalog version is intentionally the
stable release line, not a third plugin version. Its plugin entries carry the
full package version, including an RC suffix; the catalog's top-level field
omits that suffix. For example, `1.0.0rc1` plugin entries belong to catalog
`1.0.0`. Change the catalog field only when the base release line changes.

The source of truth is `plugins/autorun/pyproject.toml`. The checklist coverage
test verifies that every maintained file carrying the current version is listed;
release and package tests separately validate artifact and runtime identities.

## Quick Method

```bash
# 1. Find all references to the OLD version
rg --hidden -n "OLD_VERSION" --glob '*.py' --glob '*.json' --glob '*.toml' --glob '*.md' \
  --glob '!**/__pycache__/**' --glob '!**/.venv/**' --glob '!notes/**'

# 2. Review EVERY match before replacing — see Gotchas below
# 3. Replace only the ones that are autorun version refs
# 4. Run tests: uv run --project plugins/autorun --locked pytest plugins/autorun/tests/ -v
# 5. Verify zero old refs remain (excluding notes/)
```

## Additional Search Patterns

```bash
# Find all JSON version fields
rg --hidden -n '"version"' --glob '*.json' --glob '!**/__pycache__/**'

# Find all Python __version__ variables
rg -n '__version__' --glob '*.py' --glob '!**/__pycache__/**' --glob '!**/.venv/**'

# Find version in pyproject.toml files
rg -n '^version\s*=' --glob '*.toml'
```

## Current inventory

The `--hidden` grep in "Quick Method" is authoritative. Hidden Claude/Codex
manifests are release inputs, so a search without `--hidden` is incomplete. The
lists below name maintained source fields; generated `metadata.json` build
provenance is written by the release builder and is not hand-edited.

### Root/Marketplace

| File | Field/Pattern | Notes |
|------|---------------|-------|
| `pyproject.toml` | `version = "X.Y.Z"` | Only the `version` field. Do NOT change `>=X.Y.Z` minimum deps unless breaking change. |
| `src/autorun_workspace/__init__.py` | `__version__ = "X.Y.Z"` | |
| `.claude-plugin/marketplace.json` | plugin entries use `"version": "X.Y.Z"` | The top-level catalog uses the stable base version with any RC suffix removed. |

### autorun Plugin

| File | Field/Pattern | Notes |
|------|---------------|-------|
| `plugins/autorun/pyproject.toml` | `version = "X.Y.Z"` | |
| `plugins/autorun/plugin.json` | `"version": "X.Y.Z"` | Portable Agent Plugins manifest |
| `plugins/autorun/.claude-plugin/plugin.json` | `"version": "X.Y.Z"` | |
| `plugins/autorun/.claude-plugin/marketplace.json` | `"version": "X.Y.Z"` | |
| `plugins/autorun/src/autorun/__init__.py` | `__version__ = "X.Y.Z"` | |
| `plugins/autorun/src/autorun/metadata.json` | `"version": "X.Y.Z"` | Bump `version` only. The release builder fills `commit` and `build_time`, but `build_support.build_metadata` keeps any `version` already here and reads `pyproject.toml` only when it is missing or `"unknown"`, so a stale value ships in the wheel |
| `plugins/autorun/src/autorun/gemini_template/gemini-extension.json` | `"version": "X.Y.Z"` | Lives under `gemini_template/`, outside Claude's marketplace scan path — see the bug #24115 / #14449 workaround in `installer/extension.py` |
| `plugins/autorun/.codex-plugin/plugin.json` | `"version": "X.Y.Z"` | Codex package manifest |
| `plugins/pdf-extractor/plugin.json` | `"version": "X.Y.Z"` | Portable Agent Plugins manifest |

### pdf-extractor Plugin (3+ files)

It has no `pyproject.toml`: the plugin is a harness plugin, and its code ships
inside the `autorun-ai` distribution as `pdf_extraction` behind the `pdf` extra.

| File | Field/Pattern | Notes |
|------|---------------|-------|
| `plugins/pdf-extractor/src/pdf_extraction/__init__.py` | `__version__ = "X.Y.Z"` | Do NOT change `pdfplumber>=0.10.0` in `plugins/autorun/pyproject.toml` — that's a third-party dep! |
| `plugins/pdf-extractor/.claude-plugin/plugin.json` | `"version": "X.Y.Z"` | |
| `plugins/pdf-extractor/gemini-extension.json` | `"version": "X.Y.Z"` | |
| `plugins/pdf-extractor/.codex-plugin/plugin.json` | `"version": "X.Y.Z"` | Codex package manifest |

### autorun-skills Plugin (4 files)

It has no code and no `pyproject.toml`: it is skills only, published by
`autorun --install` beside `ar`.

| File | Field/Pattern | Notes |
|------|---------------|-------|
| `plugins/autorun-skills/.claude-plugin/plugin.json` | `"version": "X.Y.Z"` | |
| `plugins/autorun-skills/.codex-plugin/plugin.json` | `"version": "X.Y.Z"` | Codex package manifest |
| `plugins/autorun-skills/plugin.json` | `"version": "X.Y.Z"` | Portable Agent Plugins manifest |
| `plugins/autorun-skills/gemini-extension.json` | `"version": "X.Y.Z"` | |

### Documentation (5 files)

| File | Notes |
|------|-------|
| `README.md` | The `autorun --status --gemini` example output (`ar@X.Y.Z`) |
| `CHANGELOG.md` | Add the dated release section |
| `docs/releases/1.0.0rc6.md` | GitHub Release body and tag annotation, generated by `scripts/release_notes.py` from the CHANGELOG section; regenerate, never edit |
| `AGENTS.md` | 1 ref — the plugin-cache path in the "Repair the live Claude cache" one-liner. `CLAUDE.md` and `GEMINI.md` are symlinks to it; edit this file, never a link |
| `RELEASING.md` | No current-version field; update only examples that intentionally track the release |

### Skills (4+ files)

| File | Notes |
|------|-------|
| `plugins/pdf-extractor/skills/pdf-extractor/SKILL.md` | 2 refs — do NOT change `pdfplumber>=0.10.0` in install commands! |
| `plugins/pdf-extractor/skills/pdf-extractor/references/backends.md` | Do NOT change `pdfplumber>=0.10.0`! |

### Tests

| File | Notes |
|------|-------|
| `plugins/autorun/tests/test_hook_entry.py` | Cache path version dirs |
| `plugins/autorun/tests/test_hooks_format.py` | Semver sort test data |
| `plugins/autorun/tests/test_bootstrap_config.py` | Version in config |
| `plugins/autorun/tests/test_claude_e2e.py` | Cache path version dirs |
| `plugins/autorun/tests/test_install_codex.py` | Codex marketplace and hook fixtures |
| `plugins/autorun/tests/test_install_extension.py` | Extension manifest fixture. **See Gotcha #5** — comparison data, not a version reference. |
| `plugins/autorun/tests/test_install_memory_runtime.py` | Prerelease ordering pairs. **See Gotcha #5** and #2 — pairs must stay distinct. |
| `plugins/autorun/tests/test_install_entrypoint.py` | Package receipt version fixture. |
| `plugins/autorun/tests/test_package_resources.py` | Build metadata version fixture. |
| `plugins/autorun/tests/test_release_artifacts.py` | Expected release artifact metadata. |
| `plugins/autorun/src/autorun/installer/extension.py` | Self-check manifest fixture. **See Gotcha #5**. |
| `plugins/autorun/src/autorun/installer/runtime.py` | Prerelease ordering assertions and the comment citing them. **See Gotcha #5**. |

### Files where `1.0.0` is not autorun's version

Listed only because the coverage test matches the version as a substring.
**See Gotcha #6.** Do not bump any of them.

| File | Why `1.0.0` appears |
|------|---------------------|
| `docs/releases/1.0.0rc1.md` | Released notes; only inside `1.0.0rc1` |
| `docs/releases/1.0.0rc3.md` | Released notes; only inside `1.0.0rc3` |
| `docs/releases/1.0.0rc4.md` | Released notes; only inside `1.0.0rc4` |
| `docs/releases/1.0.0rc5.md` | Released notes; only inside `1.0.0rc5` |
| `docs/codex-cli-hooks-api.md` | Names `1.0.0rc3`, the last release that always wrote `./plugins/<name>` |
| `docs/hooks_api_reference.md` | Generic plugin path and manifest examples |
| `plugins/autorun-skills/skills/ai-skill-builder/references/ai-skill-builder-guide.md` | Example skill version in a frontmatter sample |
| `plugins/autorun-skills/skills/ai-skill-builder/references/best-practices.md` | Example skill version and changelog line |
| `plugins/autorun-skills/skills/ai-skill-builder/references/changelog.md` | The skill's own version history |
| `plugins/autorun-skills/skills/ai-skill-builder/references/discovery.md` | Example of a stable skill version |
| `plugins/autorun-skills/skills/ai-skill-builder/references/distribution.md` | Example of a stable skill version |
| `plugins/autorun-skills/skills/ai-skill-builder/references/refining-skills.md` | Example changelog line |
| `plugins/autorun-skills/skills/cli-demo-recorder/SKILL.md` | The skill's own version history |
| `plugins/autorun-skills/skills/function-signature-and-parameter-guidance/references/sources.md` | The skill's own version history |
| `plugins/autorun/src/autorun/installer/status.py` | Self-check fixture for build metadata |
| `plugins/autorun/src/autorun/installer/steps.py` | Names `1.0.0rc3` in the comment on the old marketplace entry |
| `plugins/autorun/tests/test_backend_e2e_contract.py` | A third-party tool's version in sample output |
| `plugins/autorun/tests/test_documentation_consistency.py` | Prerelease examples in comments and data |
| `plugins/autorun/tests/test_error_handling.py` | Mocked command output |
| `plugins/autorun/tests/test_install_codex_location.py` | Names `1.0.0rc3` in a docstring on the old marketplace entry |
| `plugins/autorun/tests/test_install_gotchas.py` | Fixture cache path |
| `plugins/autorun/tests/test_install_status.py` | Build metadata fixtures |
| `plugins/autorun/tests/test_integrations.py` | Sample `pyproject.toml` content |
| `plugins/autorun/tests/test_plan_export_review_fixes.py` | Names the 1.0.0 review that found these regressions |
| `plugins/autorun/tests/test_workaround_flag_grammar.py` | A harness version used as test input |

## Gotchas (learned from 0.10.0 → 0.10.1 release)

### Gotcha 1: Third-party dependency version collision

Unchecked `0.10.0` → `0.10.1` replace will change `pdfplumber>=0.10.0` to `pdfplumber>=0.10.1`. This is a **third-party library version**, not autorun's version.

**Affected files:**
- `plugins/autorun/pyproject.toml` — `pdfplumber>=0.10.0` in the `pdf` extra
- `plugins/pdf-extractor/AGENTS.md` — install commands
- `plugins/pdf-extractor/skills/pdf-extractor/SKILL.md` — install commands (2 places)
- `plugins/pdf-extractor/skills/pdf-extractor/references/backends.md` — dependency note

**Fix:** Review every match. Only replace lines where the version refers to autorun/pdf-extractor package version, not third-party dependency versions.

### Gotcha 2: Test parametrization collapse

`test_install_memory_runtime.py` has parametrized test cases like:
```python
("0.10.0", "v0.10.1", True),   # patch bump — update available
("0.10.1", "v0.10.0", False),  # downgrade — no update
("0.10.0", "v0.10.0", False),  # same version — no update
```

Unchecked replacement turns ALL three into `("0.10.1", "v0.10.1", ...)` — collapsing distinct test cases into duplicates. The "patch bump" case becomes identical to "same version."

**Fix:** After bulk replace, manually verify parametrized test cases still have **distinct version pairs** that test the intended comparison (upgrade, downgrade, same).

### Gotcha 3: Minimum version deps in root pyproject.toml

The root `pyproject.toml` has
`autorun-ai[pdf,pdf-gpu,pdf-llm,pdf-progress]>=0.10.0` in
`[project.optional-dependencies]`. That is a **minimum** version requirement.
Only bump it for breaking changes, not patch releases.

### Gotcha 4: Block message scope hint must be on separate line

`config.py` DEFAULT_INTEGRATIONS "To allow" lines end with the command, then `\nScope: [N|5m|permanent]` on a new line. If the scope hint is on the **same line** as the `/ar:ok` command (e.g. `/ar:ok 'git push' [N|5m|permanent]`), it breaks `test_actual_command_blocking::TestArOkQuotingInSuggestions` because the test parses everything after `/ar:ok` as the copy-pasteable pattern.

### Gotcha 5: Installer fixtures that merely happen to match the current version

Four files carry `1.0.0rc1` as *test data*, not as a version reference:
`installer/runtime.py` and `test_install_memory_runtime.py` compare
release-candidate ordering (`1.0.0rc1` against `1.0.0`, `1.0.1`, `1.0.0rc2`),
and `installer/extension.py` and `test_install_extension.py` stamp a manifest
fixture. They are listed above only because the coverage test requires every
file holding the current version to appear here.

**Fix:** Leave them alone. They need no bump, and replacing them would collapse
the ordering pairs the same way Gotcha #2 describes. Substituting an invented
version is also wrong: it becomes a real release number later and the fixture
silently starts asserting something else.

### Gotcha 6: a stable version that every earlier candidate starts with

Bumping `1.0.0rc3` to `1.0.0` turned the coverage test red on 19 files, none of
them a version site. The test treats a file as carrying the version when the
version string appears anywhere in it, and `1.0.0` appears in two ways that
mean something else. It is a prefix of every earlier candidate, so
`1.0.0rc1` counts. It is also the most common example version, so a skill guide
that teaches `version: 1.0.0` counts too.

**Fix:** List each such file under "Files where `1.0.0` is not autorun's
version" above, and do not bump it: the replacement would rewrite released
notes, a skill's own history, or test data that means that exact string. The
same happens for any stable version that earlier candidates start with
(`1.1.0` after `1.1.0rc1`). Matching the version as a whole token would remove
the candidate-prefix half; the example-version half would remain.

The same prefix weakens a version assertion: `"1.0.0" in "autorun 1.0.0rc3"` is
true, so a stale build passes. The version-asserting tests in
`test_bootstrap_config.py` and `test_release_artifacts.py` therefore match a
whole whitespace-separated token (`... in output.split()`); keep that form when
bumping them.

## Historical references (do not change)

Earlier CHANGELOG sections, `docs/releases/<earlier version>.md`, and `notes/`
record what each release said at the time. Never bump the versions in them.

## Dependency Version Requirements

The root `pyproject.toml` has minimum version requirements:

```toml
[project.optional-dependencies]
all = [
    "autorun-ai[pdf,pdf-gpu,pdf-llm,pdf-progress]>=X.Y.Z",
]
```

These are minimum versions. Bump them only for breaking changes, not patch releases. See Gotcha #3.

## PyPI tag publication

A `v*` tag push runs full CI against the tagged commit, then TestPyPI, then
PyPI. The build job requires the tag to match `plugins/autorun/pyproject.toml`'s
version and the build to produce exactly one wheel, `autorun-ai`'s, carrying both
packages. Complete the PyPI
prerelease setup and TestPyPI rehearsal before Stage 4.

## Build Artifacts

Remove stale build directories after version updates:

```bash
trash plugins/autorun/build/
```

These contain cached code with old versions and can cause confusion.

## Deleted Plugins

- **plan-export** — merged into autorun plugin. Skip all plan-export references.

## Simulated session capacity

`tests/test_simulated_300_sessions.py` runs in the default suite. It drives
300 session identities from one test process through one sandboxed daemon on
SQLite, over TCP and over a Unix socket where the platform has one, using the
real client forwarder. All 300 sessions start behind one barrier and then send
their events independently. The test checks two such bursts, every guard
decision, per-session state and tasks, exact durable counters, descriptor,
thread and memory recovery, and a graceful shutdown and restart during a third
burst. It starts no harness and makes no model call.

The deadlines are the production ones and wall-clock, so the burst test skips
beside other xdist workers, and on a host whose one-minute load average
exceeds its core count unless `CI` is set. CI runs the suite serially, so the
burst test runs there on every operating system. Before a release, also run
the module alone on a quiet machine:

```bash
uv run --project plugins/autorun --locked pytest plugins/autorun/tests/test_simulated_300_sessions.py -rs
```

A skip is not a pass. The burst measures the host first: it runs 300 sessions
where 300 starts cost at most 40% of the `SessionStart` deadline in CPU time,
and proportionally fewer, down to 60, on a slower host such as a hosted
Windows runner. The count it used is in the `CAPACITY_METRICS` line; a release
needs one run that reports 300. The same module holds a check that does not depend on
the host: 300 session starts must cost less CPU than the `SessionStart`
dispatch deadline.

`scripts/load_gate.py` is the opt-in paired benchmark. It starts real hook
processes at `RELEASE_SESSIONS` (60, 100 and 200) and compares latency with a
baseline checkout. It stops at 200 because 300 would start thousands of hook
processes per repetition.
