# Task runner: https://just.systems. `just` lists the recipes, `just <name>` runs one.
#
# Each stack's recipes are in just/, prefixed (`py-`) because
# imports share one namespace, except the few only one kind has, such as `pipeline` or `up`.
import? 'just/python.just'

# List the recipes (what a bare `just` runs).
default:
    @just --list

# Run local stack checks. GitHub Actions also runs jobs that are not part of this recipe.
check:
    @just py-check
    @just docs
    @if just --show local-check >/dev/null 2>&1; then just local-check; fi

# Fix and format every stack here, as each stack's `fmt` recipe does.
fmt:
    @just py-fmt

# The checks workflow skips the hooks in its SKIP list, which the stack workflows run
# instead. Here those run too, so this can fail where the checks workflow passes. The
# hooks marked `stages: [pre-push]` run before a push instead, and in the stack's check recipe.

# Run commit-stage hooks over the whole repo. Some hooks rewrite files.
hooks:
    prek run -a

# Render docs/og-card.html to the 1200x630 social card image, in each place the page serves it from.
# Needs Chromium. Check the card at 300 px wide and cropped to the centre square.
og-card:
    pnpm dlx playwright@1.64.1 install chromium
    pnpm dlx playwright@1.64.1 screenshot --viewport-size=1200,630 "file://$PWD/docs/og-card.html" "$PWD/docs/assets/og.png"
    cp docs/assets/og.png docs/og.png
    sed -E -i.bak "s/og\.png(\?v=[0-9a-f]+)?\"/og.png?v=$(shasum -a 256 docs/assets/og.png | cut -c1-8)\"/" zensical.toml && rm zensical.toml.bak

# Write docs-site/uv.lock. Commit it so local builds and CI use the same dependencies.
docs-sync:
    root=$(uv workspace dir --project docs-site) && docs=$(uv workspace dir --project docs-site --package docs-site) && \
        { [ "$root" = "$docs" ] || { echo 'Exclude docs-site in [tool.uv.workspace] in the root pyproject.toml before running just docs-sync.' >&2; exit 1; }; }
    uv lock --project docs-site --python 3.14

# Build docs/ into _docs/. --strict fails on any warning, such as a broken link.
docs:
    uv run --project docs-site --python 3.14 --locked --only-group docs zensical build --strict
    uv run --no-project python tests/docs_csp.py
    uv run --no-project python tests/check_docs_site.py

# Serve docs/ at http://localhost:8000, rebuilt on each save.
docs-serve:
    uv run --project docs-site --python 3.14 --locked --only-group docs zensical serve

# Zensical links pages to their assets with relative paths, so the check needs no base path.

# Fail when a page in _docs/ is over its static asset budget, set in .github/scripts/page-weight.mjs. Run after `just docs`.
docs-page-weight:
    node .github/scripts/page-weight.test.mjs
    node .github/scripts/page-weight.mjs _docs

# The writer exits 1 whenever it changes a file, so the check that follows decides
# the result.

# Rewrite codemeta.json to agree with CITATION.cff, then check.
citation:
    -prek run citesync-write --hook-stage manual --all-files
    prek run citesync --all-files

# Release X.Y.Z. First run: cut CHANGELOG's [Unreleased] into [X.Y.Z] and commit it; merge that to main. Second run, on up-to-date main: sign and push tag vX.Y.Z.
release version:
    #!/usr/bin/env bash
    set -euo pipefail
    version={{ quote(version) }}
    [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "not a version: $version" >&2; exit 1; }
    tag=v$version
    repo=https://github.com/simonvanlierde/sourceledger
    [ "$(uv version --short --no-sync --directory .)" = "$version" ] || { echo "pyproject.toml is not at $version" >&2; exit 1; }
    # citesync fails while the manifests and citation files disagree. Run it before any file changes.
    prek run citesync --all-files
    git fetch --quiet origin main
    # Not grep -q: it stops reading early, and under pipefail git show then fails on a
    # changelog bigger than the pipe buffer.
    if git show origin/main:CHANGELOG.md | grep "^## \[$version\] - " >/dev/null; then
        .github/scripts/tag-release.sh "$version"
        echo "Archive it in Software Heritage: https://archive.softwareheritage.org/save/ (git, $repo). The README badge then links to the SWHID."
        exit 0
    fi
    if grep "^## \[$version\] - " CHANGELOG.md >/dev/null; then
        echo "Review the release, run just review-stamp, merge both commits to main, then run: just release $version"
        exit 0
    fi
    prev=$(sed -n 's/^## \[\([0-9][0-9.]*\)\].*/\1/p' CHANGELOG.md | head -1)
    if [ -n "$prev" ]; then link=$repo/compare/v$prev...$tag; else link=$repo/releases/tag/$tag; fi
    tmp=$(mktemp)
    trap 'rm -f "$tmp"' EXIT
    awk -v v="$version" -v d="$(date +%F)" -v repo="$repo" -v link="$link" '
        /^## \[Unreleased\]/ && !h { print; print ""; print "## [" v "] - " d; h = 1; next }
        /^\[Unreleased\]: / { print "[Unreleased]: " repo "/compare/v" v "...HEAD"; print "[" v "]: " link; l = 1; next }
        { print }
        END { if (!h) exit 1; if (!l) { print ""; print "[Unreleased]: " repo "/compare/v" v "...HEAD"; print "[" v "]: " link } }
    ' CHANGELOG.md >"$tmp" || { echo "CHANGELOG.md has no [Unreleased] section" >&2; exit 1; }
    .github/scripts/release-notes.sh "$tag" "$tmp" >/dev/null || { echo "[Unreleased] has no entries to release" >&2; exit 1; }
    cp "$tmp" CHANGELOG.md
    git add CHANGELOG.md
    git commit -s -m "chore: release $version" -- CHANGELOG.md
    echo "Review the release, run just review-stamp, merge both commits to main, then run: just release $version"

# Record that the release review covered every file in HEAD. Run it after the last review pass is clean and merge it: the tag step refuses a main that changed since.
review-stamp:
    .github/scripts/review-stamp.sh >.github/release-review
    git add .github/release-review
    if git diff --cached --quiet -- .github/release-review; then echo "The release review stamp already matches HEAD: nothing to commit"; else git commit -s -m "chore: record the release review" -- .github/release-review; fi

# Protect the default branch (no deletion, no force-push, linear history, PRs squash-merged after the always-on checks pass and one approval) and the v* tags. Turn on secret scanning with push protection, private vulnerability reporting, CodeQL default setup and Dependabot alerts. Set up release environments with required review. Safe to rerun.
repo-settings:
    #!/usr/bin/env bash
    set -euo pipefail
    err=$(mktemp)
    trap 'rm -f "$err"' EXIT
    fail() {
        cat "$err" >&2
        grep -qE 'HTTP (403|404)' "$err" && echo "Rulesets on a private repo need a paid GitHub plan (or the repo does not exist, or you lack admin rights)." >&2
        grep -q 'must be part of the ruleset source' "$err" && echo "The main ruleset lets the Renovate app bypass the review, and GitHub accepts that only once the app is installed on this repo: add it at https://github.com/apps/renovate, then rerun." >&2
        exit 1
    }
    # Merge-method switches live on the repo itself; the ruleset also limits the PR button.
    gh api -X PATCH repos/{owner}/{repo} -F allow_squash_merge=true -F allow_merge_commit=false -F allow_rebase_merge=false -F delete_branch_on_merge=true -F web_commit_signoff_required=true >/dev/null 2>"$err" || fail
    # Push protection refuses a push that holds a known secret format, before it reaches the repo.
    # A private repo without Secret Protection refuses this, so it warns instead of failing.
    if gh api -X PATCH repos/{owner}/{repo} -f 'security_and_analysis[secret_scanning][status]=enabled' -f 'security_and_analysis[secret_scanning_push_protection][status]=enabled' >/dev/null 2>"$err"; then
        echo "Turned on secret scanning and push protection."
    else
        echo "Warning: secret scanning could not be turned on (a private repo needs Secret Protection): $(cat "$err")" >&2
    fi
    # Adopt an existing ruleset by name, else one with the same target that protects the same
    # refs as the file, updating it in place. The list has no conditions, so each candidate is read.
    for name in main main-checks tags; do
        file=.github/rulesets/$name.json
        case "$name" in
            main) want='["~DEFAULT_BRANCH"]' filter='.[] | select(.target == "branch" and (.name | test("checks?") | not)) | .id' ;;
            main-checks) want='["~DEFAULT_BRANCH"]' filter='.[] | select(.target == "branch" and (.name | test("checks?"))) | .id' ;;
            tags) want='["refs/tags/v*"]' filter='.[] | select(.target == "tag") | .id' ;;
        esac
        id=$(gh api "repos/{owner}/{repo}/rulesets?includes_parents=false" --jq "first(.[] | select(.name == \"$name\") | .id) // empty" 2>"$err") || fail
        if [ -z "$id" ]; then
            candidates=$(gh api "repos/{owner}/{repo}/rulesets?includes_parents=false" --jq "$filter" 2>"$err") || fail
            for candidate in $candidates; do
                same=$(gh api "repos/{owner}/{repo}/rulesets/$candidate" --jq ".conditions.ref_name.include == $want" 2>"$err") || fail
                if [ "$same" = true ]; then
                    id=$candidate
                    break
                fi
            done
        fi
        if [ -n "$id" ]; then
            gh api -X PUT "repos/{owner}/{repo}/rulesets/$id" --input "$file" >"$err" 2>&1 || fail
            echo "Updated ruleset '$name' ($id)."
        else
            # gh prints GitHub's reason for a refusal on stdout, so fail() needs both.
            gh api -X POST repos/{owner}/{repo}/rulesets --input "$file" >"$err" 2>&1 || fail
            echo "Created ruleset '$name'."
        fi
    done
    # SECURITY.md sends reports to a private security advisory, which this turns on.
    gh api -X PUT repos/{owner}/{repo}/private-vulnerability-reporting >/dev/null 2>"$err" || fail
    echo "Turned on private vulnerability reporting."
    # CodeQL default setup scans every PR and push to main.
    if gh api -X PATCH repos/{owner}/{repo}/code-scanning/default-setup -f state=configured >"$err" 2>&1; then
        echo "Turned on CodeQL default setup."
    else
        echo "Warning: CodeQL default setup could not be turned on, so code scanning stays off: $(cat "$err")" >&2
    fi
    # Dependabot alerts let Renovate open security PRs and turn on the dependency graph.
    gh api -X PUT repos/{owner}/{repo}/vulnerability-alerts >/dev/null 2>"$err" || fail
    echo "Turned on Dependabot alerts."
    # Environments limit publishing to version tags and require review before release.
    user_id=$(gh api user --jq .id 2>"$err") || fail
    for env in pypi; do
        gh api -X PUT "repos/{owner}/{repo}/environments/$env" \
            -F "reviewers[][type]=User" \
            -F "reviewers[][id]=$user_id" \
            -F "deployment_branch_policy[protected_branches]=false" \
            -F "deployment_branch_policy[custom_branch_policies]=true" >/dev/null 2>"$err" || fail
        policies=$(gh api "repos/{owner}/{repo}/environments/$env/deployment-branch-policies" --jq '.branch_policies[].name' 2>/dev/null || true)
        if ! echo "$policies" | grep -qxF 'v*'; then
            gh api -X POST "repos/{owner}/{repo}/environments/$env/deployment-branch-policies" -f name="v*" -f type="tag" >/dev/null 2>"$err" || fail
        fi
        echo "Configured environment '$env'."
    done
    # Configure GitHub Pages to deploy from Actions. GitHub answers
    # 409 when Pages is already on, and then the PUT switches its source instead. A 403 or
    # 422 means this repo cannot have Pages, such as a private repo on the free plan.
    if gh api -X POST repos/{owner}/{repo}/pages -f build_type=workflow >"$err" 2>&1; then
        echo "GitHub Pages deploys from Actions."
    elif grep -q 'HTTP 409' "$err"; then
        gh api -X PUT repos/{owner}/{repo}/pages -f build_type=workflow >"$err" 2>&1 || fail
        echo "GitHub Pages deploys from Actions."
    elif grep -qE 'HTTP (403|422)' "$err"; then
        echo "Warning: GitHub Pages is not available for this repo (a private repo needs a paid plan for it), so docs.yml's deploy job skips." >&2
    else
        fail
    fi
    repo_full_name=$(gh api repos/{owner}/{repo} --jq .full_name 2>"$err") || fail
    owner=${repo_full_name%%/*}
    repo=${repo_full_name##*/}
    echo "PyPI pending publisher: https://pypi.org/manage/account/publishing/?provider=github&project_name=sourceledger&owner=$owner&repository=$repo&workflow_filename=python-release.yml&environment=pypi"
    echo "Zenodo: https://zenodo.org/account/settings/github/"
    if [ -f .github/first-release.md ]; then echo "First-release checklist: gh issue create --title 'First release' --body-file .github/first-release.md"; fi
# Set the GitHub About description and topics from your answers and the homepage from zensical.toml. Keeps existing topics.
repo-about:
    homepage=$(uv run --no-project python -I -c 'import tomllib; from pathlib import Path; print(tomllib.loads(Path("zensical.toml").read_text(encoding="utf-8"))["project"].get("site_url", ""))') && \
        { set --; if [ -n "$homepage" ]; then set -- --homepage "$homepage"; fi; \
          set -- "$@" --description 'Fetch or record the public files a dataset is built from, with a provenance record for every file' --add-topic python; [ "$#" -eq 0 ] || gh repo edit "$@"; }

# A repo's own recipes that copier updates never touch. A `local-check` recipe there runs
# at the end of `just check`.
import? 'just/local.just'
