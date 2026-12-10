#!/bin/bash
############################################
#    Check for unsafe action references    #
############################################

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
readonly SCRIPT_DIR

readonly REPO_ROOT="${REPO_ROOT:-.}"

source "$SCRIPT_DIR/shellUtils.sh"

title "Checking for mutable action references..."

ACTION_USAGES=""

# Find yaml files - these can be either:
# - workflows, which are always stored in .github/workflows, or
WORKFLOWS="$(find "$REPO_ROOT/.github/workflows" -type f \( -name "*.yml" -o -name "*.yaml" \))"
if [[ -z "$WORKFLOWS" ]]; then
    warning "No workflows found. Did you remember to run this script from the root of a repository?" >&2
fi

# - action metadata files, which can be anywhere in the repo, but must be called action.yml or action.yaml
ACTIONS="$(find "$REPO_ROOT" -type f \( -name "action.yml" -o -name "action.yaml" \))"
if [[ -z "$ACTIONS" ]]; then
    warning "No workflows found. Did you remember to run this script from the root of a repository?" >&2
fi

readonly YAML_FILES="$WORKFLOWS $ACTIONS"

# Find yaml files in the `.github` directory
for FILE in $YAML_FILES; do
    USES_LINES="$(grep -E "^[[:space:]]*-?[[:space:]]*uses:[[:space:]]+" "$FILE")"

    # Ignore files without external action usages
    if [[ -z "$USES_LINES" ]]; then
        continue
    fi

    # Normalize: remove leading -
    USES_LINES="${USES_LINES//- uses:/uses:}"

    # Normalize: remove quotes
    USES_LINES="${USES_LINES//\"/ }"
    USES_LINES="${USES_LINES//\'/ }"

    # Normalize: remove carriage returns
    USES_LINES="${USES_LINES//\\r/ }"

    # Grab action names and refs from uses lines.
    # At this point, these lines look like "uses: myAction@ref", so `awk '{print $2}'` just grabs the second word from each line.
    ACTION_USAGES+=$'\n'
    ACTION_USAGES+="$(echo "$USES_LINES" | awk '{print $2}')"
done

# De-dupe and sort action usages
ACTION_USAGES="$(echo "$ACTION_USAGES" | grep -vE "^$" | sort | uniq)"

info "All action usages..."
echo "$ACTION_USAGES"
echo

# Ignore any local action usages, callable workflows, or Expensify-owned actions
# Examples:
#    - uses: ./.github/workflows/myCallableWorkflow.yml
#    - uses: .github/workflows/myCallableWorkflow.yml
#    - uses: .github/actions/composite/myCompositeAction.yml
#    - uses: Expensify/GitHub-Actions/setupGitForOSBotify@main
ACTION_USAGES="$(echo "$ACTION_USAGES" | grep -vE "^((./)?.github|Expensify/)")"

# Next, we'll check all the untrusted actions we found to make sure they're immutable
info "Untrusted action usages..."
echo "$ACTION_USAGES"
echo

function compare_commits() {
    local ENDPOINT="$1"

    # The organization ruleset can run this script before its workflow passes a token.
    if [[ "${GITHUB_ACTIONS:-}" == "true" && -z "${GH_TOKEN:-}${GITHUB_TOKEN:-}" ]] ; then
        curl --fail --silent --show-error --location --header 'Accept: application/vnd.github+json' "https://api.github.com/$ENDPOINT"
    else
        gh api --hostname github.com "$ENDPOINT"
    fi
}

# Verify that the ref is a commit on the source repository's default branch.
function check_remote_ref() {
    local ACTION="$1"
    local REF="$2"

    # The repo is everything in the action until the second slash (if one exists)
    # Typically actions look like actions/checkout, but they can contain nested directories like gradle/actions/setup-gradle
    # In that case, the repo is just gradle/actions
    local REPO
    REPO="$(echo "$ACTION" | awk -F/ '{print $1 "/" $2}')"

    if [[ ! "$REPO" =~ ^[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+$ || "$REPO" == */. || "$REPO" == */.. ]] ; then
        error "Invalid GitHub repository for ${ACTION}@${REF}"
        return 1
    fi

    local REMOTE_REFS
    if ! REMOTE_REFS="$(git ls-remote --quiet "https://github.com/${REPO}" HEAD "refs/*/$REF*")" ; then
        error "Could not read remote refs for ${ACTION}@${REF}"
        return 1
    fi

    if grep -Eq $'\t'"refs/(heads|tags)/(.*/)?${REF}" <<< "$REMOTE_REFS" ; then
        error "Found remote branch or tag that looks like a commit hash! ${ACTION}@${REF}"
        return 1
    fi

    local DEFAULT_BRANCH_SHA
    DEFAULT_BRANCH_SHA="$(awk '$2 == "HEAD" {print $1}' <<< "$REMOTE_REFS")"
    if [[ ! "$DEFAULT_BRANCH_SHA" =~ ^[0-9a-f]{40}$ ]] ; then
        error "Could not resolve the default branch of ${REPO} for ${ACTION}@${REF}"
        return 1
    fi

    # With the default-branch tip as the base, an ancestor pin is behind it or identical to it.
    # Check the exact SHAs because GitHub's compare API can also resolve refs and commits from forks.
    local COMPARISON
    if ! COMPARISON="$(set -o pipefail
        compare_commits "repos/${REPO}/compare/${DEFAULT_BRANCH_SHA}...${REF}?per_page=1" |
            jq -r 'select(.status == "behind" or .status == "identical") | "\(.base_commit.sha) \(.merge_base_commit.sha)"'
    )" ; then
        error "Could not compare ${ACTION}@${REF} with the default branch of ${REPO}"
        return 1
    fi

    if [[ "$COMPARISON" != "$DEFAULT_BRANCH_SHA $REF" ]] ; then
        error "Commit ${ACTION}@${REF} is not in the history of the default branch of ${REPO}"
        return 1
    fi
}

MUTABLE_ACTION_USAGES=""
PIDS=()
for ACTION_USAGE in $ACTION_USAGES ; do
    # Given an action usage like actions/checkout@v4, get:
    # everything before the @
    ACTION="${ACTION_USAGE%@*}"
    # and everything after the @
    REF="${ACTION_USAGE##*@}"

    # Check if the ref looks like a commit hash (40-character hexadecimal string)
    if [[ ! "$REF" =~ ^[0-9a-f]{40}$ ]]; then
        # Ref does not look like a commit hash, and therefore is probably mutable
        MUTABLE_ACTION_USAGES+="$ACTION_USAGE\n"
        continue
    fi

    # Check that the SHA is a commit on the default branch and does not match a branch or tag name
    # Do this in the background because it's slow
    check_remote_ref "$ACTION" "$REF" &
    PIDS+=($!)
done

EXIT_CODE=0
for PID in "${PIDS[@]}" ; do
    if ! wait "$PID" ; then
        EXIT_CODE=1
    fi
done

if [[ -n "$MUTABLE_ACTION_USAGES" ]]; then
    error 'The following actions use unsafe mutable references; use an immutable commit hash reference instead!'
    echo -e "$MUTABLE_ACTION_USAGES"
    EXIT_CODE=1
fi

if [[ -$EXIT_CODE -ne 0 ]]; then
    exit 1
fi

success "All untrusted actions are pinned to commits on their source repositories' default branches"
