#!/usr/bin/env bash
# Take an Operations change from branch to verified live production, resumably.
#
#   OPERATIONS_BRANCH=fix/thing KVM1_SSH=user@host bash scripts/fix_and_deploy.sh
#   OPERATIONS_SHA=<40-hex>     KVM1_SSH=user@host bash scripts/fix_and_deploy.sh
#
# Give a branch and it runs the whole pipeline. Give a commit already on
# Operations main and the first three stages find nothing to do and fall
# through to the deploy half.
#
#   ops_pr     open the Operations PR (description built from its commits) and
#              record its head: that commit is what ships
#   pin        branch, move the release anchor + contract test, push, open PR --
#              straight away, so both repositories' CI run at the same time
#   ops_ci     poll the Operations checks to completion
#   pin_ci     poll the pin PR's checks to completion
#   ops_merge  land the Operations PR by fast-forwarding main to exactly the
#              pinned commit; if main has moved, merge normally and re-pin
#   preflight  confirm that commit is on Operations main; tools present
#   pin_merge  merge the pin PR, refusing unless the pin is on Operations main
#   sync       on the host: no concurrent deploy, check out both repos, and
#              verify the anchor equals the Operations HEAD
#   build      registry: nothing to build -- CI built this commit's image;
#              host: build it on the host and tag it release-<sha>
#   deploy     hand the release to the host's teleautomation-deploy, which
#              records it, restarts onto it, verifies it and restores the
#              previous release if it does not verify
#   verify     /version matches, health ok, all containers healthy, public 200,
#              and the host's release record names what is serving
#
# Nothing merges until both CIs are green: a failure in either leaves both
# pull requests open and production untouched. The pin names the Operations
# PR's head and main is fast-forwarded to that same commit, so the commit CI
# tested, the commit Marketing pins and the commit on main are one commit.
#
# Every stage is idempotent and records itself, so re-running after any
# interruption resumes at the first incomplete stage. Nothing here creates a
# second PR, merge, build or deployment for work already done: each mutating
# stage first asks the remote whether its effect is already present.
#
# Environment, because this repository holds no environment specifics (see the
# README: hostnames are supplied per deployment):
#
#   KVM1_SSH        optional  user@host for the production host. Required for
#                             DEPLOY_VIA=host. Without it a registry release
#                             reaches the host only through the Operations
#                             deploy workflow -- gate, backup, rollback checks,
#                             release, confirm -- and is verified through the
#                             public site and that workflow's confirm job, so
#                             no one needs a shell on the host.
#   KVM1_SSH_KEY    optional  identity file; omit to use your ssh config
#   PROD_ENV_FILE   optional  host path to the compose env file
#   COMPOSE_PROJECT optional  compose project name
#   DEPLOY_VIA      optional  registry (default): release CI's image of the
#                             commit by digest, through the Operations deploy
#                             workflow. host: the break-glass path -- build on
#                             the host and release it with deploy-local.
#
# Flags:
#   --dry-run   print the plan and exit without touching anything
#   --restart   discard recorded progress and run every stage again

set -euo pipefail

STAGES=(ops_pr pin ops_ci pin_ci ops_merge preflight pin_merge sync build deploy verify)

HERE="$(cd "$(dirname "$0")/.." && pwd)"
OPS_REPO="${OPS_REPO:-$( { cd "$HERE/../teleautomation-business" 2>/dev/null \
  || cd "$HERE/../teleautomation-operations" 2>/dev/null; } && pwd || true)}"
COMPOSE_FILE="docker-compose.production.yml"
CONTRACT_TEST="tests/test_production_compose_contract.py"
COMPOSE_PROJECT="${COMPOSE_PROJECT:-teleautomation-production}"
PROD_ENV_FILE="${PROD_ENV_FILE:-/etc/teleautomation-production.env}"
SERVICE="operations-api"
HEALTH_URL="http://127.0.0.1:8210"
PUBLIC_URL="https://operations.teleautomation.online/"
# The host's deploy tool, installed by deploy/production/provision_deploy_user.sh,
# and the name the host build gives the image.
HOST_DEPLOY_TOOL="/usr/local/sbin/teleautomation-deploy"
LOCAL_IMAGE="teleautomation-production-operations-api"
DEPLOY_VIA="${DEPLOY_VIA:-registry}"

OPERATIONS_BRANCH="${OPERATIONS_BRANCH:-}"
OPERATIONS_SHA="${OPERATIONS_SHA:-}"

DRY_RUN=0
RESTART=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --restart) RESTART=1 ;;
    *) echo "unknown flag: $arg" >&2; exit 2 ;;
  esac
done

say() { printf '  %s\n' "$*"; }
die() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }

if [ "$DRY_RUN" = "1" ]; then
  echo "fix_and_deploy — plan only, nothing will be changed"
  echo
  echo "  operations branch: ${OPERATIONS_BRANCH:-<unset>}"
  echo "  operations sha   : ${OPERATIONS_SHA:-<the PR head, recorded by ops_pr>}"
  echo "  marketing repo   : $HERE"
  echo "  operations repo  : ${OPS_REPO:-<not found>}"
  echo "  ssh target       : ${KVM1_SSH:-<unset: the host is reached only through the deploy workflow>}"
  echo "  compose project  : $COMPOSE_PROJECT"
  echo "  deploy via       : $DEPLOY_VIA"
  echo
  echo "  stages:"
  for s in "${STAGES[@]}"; do echo "    - $s"; done
  echo
  echo "  resumable: completed stages are recorded per run and skipped on re-run,"
  echo "  so restarting never opens a second PR or repeats a merge or deployment"
  exit 0
fi

# Arguments are validated before anything about the environment is inspected,
# so a malformed request says so plainly instead of failing later on a missing
# checkout and reporting the wrong problem.
[ -n "$OPERATIONS_BRANCH" ] || [ -n "$OPERATIONS_SHA" ] \
  || die "set OPERATIONS_BRANCH to the branch to ship, or OPERATIONS_SHA for a commit already on main"
if [ -n "$OPERATIONS_SHA" ]; then
  [ "${#OPERATIONS_SHA}" -eq 40 ] || die "OPERATIONS_SHA must be a full 40-character hex commit"
  case "$OPERATIONS_SHA" in
    *[!0-9a-f]*) die "OPERATIONS_SHA must be a full 40-character hex commit" ;;
  esac
fi
case "$DEPLOY_VIA" in
  registry|host) ;;
  *) die "DEPLOY_VIA must be registry or host" ;;
esac

# The host build runs on the host, so it needs a shell there. A registry
# release does not: the deploy workflow holds the only key the host accepts
# for releases, and the host's own tool backs up, checks rollback readiness,
# releases and rolls back. Without KVM1_SSH every host step goes through it.
if [ "$DEPLOY_VIA" = host ]; then
  : "${KVM1_SSH:?set KVM1_SSH to user@host for the production host (DEPLOY_VIA=host builds there)}"
fi
HOST_VIA_WORKFLOW=0
[ -n "${KVM1_SSH:-}" ] || HOST_VIA_WORKFLOW=1
[ -n "$OPS_REPO" ] || die "Operations repo not found; check it out beside this one or set OPS_REPO"
command -v gh >/dev/null || die "gh CLI is required"

KEY="$(printf '%s' "${OPERATIONS_BRANCH:-$OPERATIONS_SHA}" | tr -c 'A-Za-z0-9._-' '-')"
STATE_DIR="$HERE/.deploy-state"
STATE="$STATE_DIR/$KEY.stages"
SHA_FILE="$STATE_DIR/$KEY.sha"
mkdir -p "$STATE_DIR"
PIN_FILE="$STATE_DIR/$KEY.pin"
DEPLOY_RUN_FILE="$STATE_DIR/$KEY.deploy-run"
if [ "$RESTART" = "1" ]; then
  # A restart pins afresh, so the pin PR the discarded run opened must not
  # stay open beside the new one. It was never merged: closing it changes
  # nothing in production.
  if [ -s "$PIN_FILE" ] \
     && [ "$(gh pr view "$(cat "$PIN_FILE")" --json state -q .state 2>/dev/null)" = OPEN ]; then
    gh pr close "$(cat "$PIN_FILE")" --delete-branch \
      --comment "Superseded: fix_and_deploy.sh was restarted." >/dev/null || true
  fi
  rm -f "$STATE" "$SHA_FILE" "$PIN_FILE" "$DEPLOY_RUN_FILE"
fi
touch "$STATE"
# A resumed run picks the commit back up rather than re-deriving it, so the
# deploy half cannot drift onto a different commit than the one that was merged.
[ -z "$OPERATIONS_SHA" ] && [ -s "$SHA_FILE" ] && OPERATIONS_SHA="$(cat "$SHA_FILE")"

done_already() { grep -qx "$1" "$STATE"; }
mark_done() { echo "$1" >> "$STATE"; }

SSH=(ssh -o BatchMode=yes -o ConnectTimeout=15)
[ -n "${KVM1_SSH_KEY:-}" ] && SSH+=(-i "$KVM1_SSH_KEY")
SSH+=("${KVM1_SSH:-}")

ops_gh() { gh --repo "$(git -C "$OPS_REPO" remote get-url origin | sed 's#.*[:/]\([^/]*/[^/]*\)\.git#\1#')" "$@"; }

branch_is_merged() {
  [ -n "$OPERATIONS_BRANCH" ] || return 0
  git -C "$OPS_REPO" fetch --quiet origin main
  git -C "$OPS_REPO" merge-base --is-ancestor "origin/$OPERATIONS_BRANCH" origin/main 2>/dev/null
}

# How long to wait for a pull request's checks to exist before giving up.
CHECKS_APPEAR_TIMEOUT="${CHECKS_APPEAR_TIMEOUT:-240}"

# The checks each repository's verdict rests on. The gate must report `pass`;
# the others must exist and be `pass` or `skipping`.
#
# Operations: `ci` is the check branch protection requires on main, and it is
# the job that sums up every other lane, so it alone decides the verdict.
# Marketing: main is not protected, and its `ci` job runs FIRST -- verify and
# dual-service need it and only register once it finishes, skipped when the
# lane does not want them. Waiting for `ci` alone would watch the classifier
# and miss the heavy jobs, which is the exact mistake described below.
OPS_GATE_CHECK="${OPS_GATE_CHECK:-ci}"
OPS_OTHER_CHECKS="${OPS_OTHER_CHECKS:-}"
PIN_GATE_CHECK="${PIN_GATE_CHECK:-ci}"
PIN_OTHER_CHECKS="${PIN_OTHER_CHECKS:-verify dual-service}"

# States of every row `gh pr checks` reports under one check name, one per line.
# Without a terminal gh prints tab-separated rows: name, state, elapsed, url.
# A name can appear more than once when more than one run covers the commit.
check_states() {
  printf '%s\n' "$1" | awk -F'\t' -v n="$2" '$1 == n { print $2 }'
}

# Wait until a pull request has every check its verdict rests on, before
# watching them.
#
# `gh pr checks --watch` exits 0 when a pull request has no checks at all: it
# prints "no checks reported" and returns success. Immediately after `pr create`
# the workflow has usually not registered yet, so a watch that starts in that
# window reports green for a run that never happened, and the next stage merges.
#
# Waiting for *a* check is not enough either. The watch only follows the checks
# that exist when it starts, and a job with `needs:` registers only once what it
# needs has finished. On 12 Nov 2026 (Operations #479) only the four-second
# `classify` job existed; the watch saw it pass and the script said "Operations
# CI green" while `python` and the required `ci` gate -- which then failed --
# had not registered. Branch protection refused the merge; the verdict was
# still wrong. So this waits for the named checks, not for any check.
#
# Timing out is a failure, not a pass. A pull request that never registers its
# gate has not been verified, and merging it would put an unverified commit on
# main and then into production.
await_checks() {
  local what="$1" required="$2"; shift 2
  local waited=0 out name missing
  while :; do
    out="$("$@" 2>&1 || true)"
    missing=""
    for name in $required; do
      [ -n "$(check_states "$out" "$name")" ] || missing="$missing $name"
    done
    [ -z "$missing" ] && return 0
    if [ "$waited" -ge "$CHECKS_APPEAR_TIMEOUT" ]; then
      die "$what has not registered${missing} within ${CHECKS_APPEAR_TIMEOUT}s - refusing to treat an absent run as a pass"
    fi
    sleep 10
    waited=$((waited + 10))
  done
}

# Watch a pull request's checks to completion and decide from what is reported
# afterwards, not from the watch's exit code.
#
# The watch's 0 only means the checks it saw at the start finished without a
# failure. Jobs can register while it runs, so the checks are re-read: anything
# still pending is watched again, and the verdict is green only if the gate is
# reported and every row of it is `pass`, the other required checks are `pass`
# or `skipping`, and nothing else reported failed or was cancelled.
watch_checks() {
  local what="$1" gate="$2" others="$3"; shift 3
  local round out states name bad
  for round in 1 2 3 4 5; do
    "$@" --watch --interval 20 >/dev/null || die "$what did not pass — read the run before retrying"
    out="$("$@" 2>&1 || true)"
    printf '%s\n' "$out" | awk -F'\t' '$2 == "pending" { found = 1 } END { exit !found }' || break
    [ "$round" -lt 5 ] || die "$what still has pending checks after $round watches — read the run before retrying"
  done
  states="$(check_states "$out" "$gate")"
  if [ -z "$states" ] || printf '%s\n' "$states" | grep -qvx pass; then
    die "$what: required check $gate is $(printf '%s' "${states:-absent}" | tr '\n' ' ') — not green"
  fi
  for name in $others; do
    states="$(check_states "$out" "$name")"
    if [ -z "$states" ] || printf '%s\n' "$states" | grep -qvxE 'pass|skipping'; then
      die "$what: required check $name is $(printf '%s' "${states:-absent}" | tr '\n' ' ') — not green"
    fi
  done
  bad="$(printf '%s\n' "$out" | awk -F'\t' 'NF >= 2 && $2 != "pass" && $2 != "skipping" { print $1 " " $2 }' | tr '\n' ';')"
  [ -z "$bad" ] || die "$what did not pass ($bad) — read the run before retrying"
}

# ── ops_pr ──────────────────────────────────────────────────────────────────
run_ops_pr() {
  if [ -z "$OPERATIONS_BRANCH" ]; then
    say "no branch given — starting from a commit already on main"
    return 0
  fi
  git -C "$OPS_REPO" fetch --quiet origin
  if branch_is_merged; then
    say "$OPERATIONS_BRANCH is already merged into main"
    return 0
  fi
  if ops_gh pr view "$OPERATIONS_BRANCH" --json number >/dev/null 2>&1; then
    say "PR for $OPERATIONS_BRANCH already open — reusing it"
    record_release_commit
    return 0
  fi
  # Description from the branch's own commits: they are written to explain the
  # change, so a generated body should quote them rather than invent a summary.
  local title body
  title="$(git -C "$OPS_REPO" log --format=%s "origin/main..origin/$OPERATIONS_BRANCH" | tail -1)"
  [ -n "$title" ] || die "$OPERATIONS_BRANCH has no commits ahead of main"
  body="$(git -C "$OPS_REPO" log --format='### %s%n%n%b' "origin/main..origin/$OPERATIONS_BRANCH")"
  ops_gh pr create --base main --head "$OPERATIONS_BRANCH" \
    --title "$title" \
    --body "$body

---
Opened by \`scripts/fix_and_deploy.sh\`. Body assembled from the commits on this branch." >/dev/null
  say "opened Operations PR for $OPERATIONS_BRANCH"
  record_release_commit
}

# The release commit is the PR head, recorded once. The pin is written from it
# before CI finishes, so it has to be the exact commit CI is testing, and it
# must not follow the branch if the branch moves.
record_release_commit() {
  [ -n "$OPERATIONS_SHA" ] && return 0
  OPERATIONS_SHA="$(git -C "$OPS_REPO" rev-parse "origin/$OPERATIONS_BRANCH")"
  [ "${#OPERATIONS_SHA}" -eq 40 ] || die "could not resolve the head of $OPERATIONS_BRANCH"
  printf '%s' "$OPERATIONS_SHA" > "$SHA_FILE"
  say "release commit is the PR head ${OPERATIONS_SHA:0:7}"
}

# The branch must still be where it was pinned. A push after the pin would have
# CI testing one commit while Marketing pins another.
require_pinned_head() {
  local head
  head="$(ops_gh pr view "$OPERATIONS_BRANCH" --json headRefOid -q .headRefOid 2>/dev/null || true)"
  [ "$head" = "$OPERATIONS_SHA" ] \
    || die "$OPERATIONS_BRANCH moved to ${head:0:7} after ${OPERATIONS_SHA:0:7} was pinned — re-run with --restart"
}

# ── ops_ci ──────────────────────────────────────────────────────────────────
run_ops_ci() {
  if [ -z "$OPERATIONS_BRANCH" ] || branch_is_merged; then
    say "nothing to poll"
    return 0
  fi
  require_pinned_head
  say "polling Operations checks"
  await_checks "Operations PR $OPERATIONS_BRANCH" "$OPS_GATE_CHECK $OPS_OTHER_CHECKS" \
    ops_gh pr checks "$OPERATIONS_BRANCH"
  watch_checks "Operations CI" "$OPS_GATE_CHECK" "$OPS_OTHER_CHECKS" \
    ops_gh pr checks "$OPERATIONS_BRANCH"
  say "Operations CI green"
}

# ── ops_merge ───────────────────────────────────────────────────────────────
# Both CIs are green by the time this runs. Main is fast-forwarded to the pinned
# commit: pushed as-is and never forced, so the push is refused unless main is
# still an ancestor of it, and branch protection still requires its `ci` check.
# GitHub records the pull request as merged once its head lands on main.
#
# When main has moved since the branch was cut a fast-forward is impossible. The
# pull request is then merged with a merge commit, as before, and the pin is
# moved to that commit: pinning the head instead would ship the branch without
# whatever else had reached main, reverting it in production.
run_ops_merge() {
  if [ -n "$OPERATIONS_BRANCH" ] && ! branch_is_merged; then
    local state
    state="$(ops_gh pr view "$OPERATIONS_BRANCH" --json mergeStateStatus -q .mergeStateStatus 2>/dev/null || echo UNKNOWN)"
    # A conflicted branch needs a human: resolving it means choosing which side
    # of the change survives, which is not a decision to automate.
    [ "$state" = "DIRTY" ] && die "$OPERATIONS_BRANCH has a merge conflict — resolve it, then re-run"
    require_pinned_head
    git -C "$OPS_REPO" fetch --quiet origin main
    if git -C "$OPS_REPO" merge-base --is-ancestor origin/main "$OPERATIONS_SHA"; then
      git -C "$OPS_REPO" push --quiet origin "$OPERATIONS_SHA:refs/heads/main" \
        || die "Operations main refused the fast-forward to ${OPERATIONS_SHA:0:7}"
      await_merged
      git -C "$OPS_REPO" push --quiet origin --delete "$OPERATIONS_BRANCH" 2>/dev/null || true
      say "fast-forwarded Operations main to ${OPERATIONS_SHA:0:7}; merged $OPERATIONS_BRANCH"
    else
      local stale_pin merged
      stale_pin="$(pin_branch)"
      ops_gh pr merge "$OPERATIONS_BRANCH" --merge --delete-branch >/dev/null \
        || die "could not merge the Operations PR"
      merged="$(ops_gh pr view "$OPERATIONS_BRANCH" --json mergeCommit -q .mergeCommit.oid 2>/dev/null || true)"
      [ "${#merged}" -eq 40 ] || die "could not determine the merge commit for $OPERATIONS_BRANCH"
      OPERATIONS_SHA="$merged"
      printf '%s' "$OPERATIONS_SHA" > "$SHA_FILE"
      say "main had moved: merged $OPERATIONS_BRANCH as ${OPERATIONS_SHA:0:7}; re-pinning to it"
      gh pr close "$stale_pin" --delete-branch \
        --comment "Superseded by a pin of merge commit ${OPERATIONS_SHA:0:7}: main moved before the fast-forward." >/dev/null || true
      run_pin
      run_pin_ci
    fi
  fi
  if [ -z "$OPERATIONS_SHA" ]; then
    OPERATIONS_SHA="$(ops_gh pr view "$OPERATIONS_BRANCH" --json mergeCommit -q .mergeCommit.oid 2>/dev/null || true)"
    [ -n "$OPERATIONS_SHA" ] || die "could not determine the merge commit for $OPERATIONS_BRANCH"
    printf '%s' "$OPERATIONS_SHA" > "$SHA_FILE"
  fi
  say "Operations commit is ${OPERATIONS_SHA:0:7}"
}

# GitHub marks a pull request merged when its head reaches the base branch, a
# few seconds after the push. The branch is deleted only after that, so the pull
# request reads as merged rather than closed.
await_merged() {
  local waited=0 state
  while :; do
    state="$(ops_gh pr view "$OPERATIONS_BRANCH" --json state -q .state 2>/dev/null || echo UNKNOWN)"
    [ "$state" = MERGED ] && return 0
    [ "$waited" -ge 60 ] && die "main is at ${OPERATIONS_SHA:0:7} but GitHub has not marked the PR merged (state $state)"
    sleep 3
    waited=$((waited + 3))
  done
}

# ── preflight ───────────────────────────────────────────────────────────────
run_preflight() {
  [ -n "$OPERATIONS_SHA" ] || die "no Operations commit resolved"
  git -C "$OPS_REPO" fetch --quiet origin main
  git -C "$OPS_REPO" merge-base --is-ancestor "$OPERATIONS_SHA" origin/main 2>/dev/null \
    || die "${OPERATIONS_SHA:0:7} is not on Operations origin/main"
  say "${OPERATIONS_SHA:0:7} is on Operations origin/main"
  if [ "$HOST_VIA_WORKFLOW" = 1 ]; then
    say "no KVM1_SSH: the host is reached only through the Operations deploy workflow"
    return 0
  fi
  "${SSH[@]}" true || die "cannot reach $KVM1_SSH over SSH"
  say "ssh to $KVM1_SSH ok"
}

# ── pin ─────────────────────────────────────────────────────────────────────
current_anchor() {
  git -C "$HERE" show origin/main:"$COMPOSE_FILE" \
    | sed -n 's/.*operations: &operations-release \([0-9a-f]\{40\}\).*/\1/p' | head -1
}
pin_branch() { echo "chore/pin-${OPERATIONS_SHA:0:7}"; }

run_pin() {
  git -C "$HERE" fetch --quiet origin main
  if [ "$(current_anchor)" = "$OPERATIONS_SHA" ]; then
    say "anchor on main is already ${OPERATIONS_SHA:0:7}"
    return 0
  fi
  if gh pr view "$(pin_branch)" --json number >/dev/null 2>&1; then
    say "pin PR already open — reusing it"
    return 0
  fi
  local old; old="$(current_anchor)"
  [ -n "$old" ] || die "could not read the current release anchor from $COMPOSE_FILE"
  git -C "$HERE" checkout --quiet -B "$(pin_branch)" origin/main
  # Anchor and contract test move together, so a build can never be pinned to a
  # commit the test still expects to be the previous one.
  sed -i "s/$old/$OPERATIONS_SHA/g" "$HERE/$COMPOSE_FILE" "$HERE/$CONTRACT_TEST"
  git -C "$HERE" add "$COMPOSE_FILE" "$CONTRACT_TEST"
  git -C "$HERE" commit --quiet -m "pin Operations to ${OPERATIONS_SHA:0:7}" \
    -m "Moves the production release anchor ${old:0:7} -> ${OPERATIONS_SHA:0:7}."
  git -C "$HERE" push --quiet -u origin "$(pin_branch)"
  gh pr create --base main --head "$(pin_branch)" \
    --title "pin Operations to ${OPERATIONS_SHA:0:7}" \
    --body "Moves the production release anchor to \`${OPERATIONS_SHA:0:7}\`. Anchor and contract test move in the same commit." >/dev/null
  printf '%s' "$(pin_branch)" > "$PIN_FILE"
  say "opened pin PR"
}

run_pin_ci() {
  if [ "$(current_anchor)" = "$OPERATIONS_SHA" ]; then say "already pinned"; return 0; fi
  # Which lane the pin takes is decided in CI (scripts/ci_classify.sh), not
  # here: a pin of a frontend-only Operations range runs the compose and
  # contract checks, any other range adds dual-service, and Marketing's own
  # suite is skipped because a pin leaves every Marketing input unchanged.
  # Skipped lanes still register as checks, so all three jobs are waited for
  # and the verdict still fails on any failing or missing check.
  say "polling pin checks"
  await_checks "pin PR $(pin_branch)" "$PIN_GATE_CHECK $PIN_OTHER_CHECKS" \
    gh pr checks "$(pin_branch)"
  watch_checks "pin CI" "$PIN_GATE_CHECK" "$PIN_OTHER_CHECKS" \
    gh pr checks "$(pin_branch)"
  say "pin CI green"
}

run_pin_merge() {
  git -C "$HERE" fetch --quiet origin main
  if [ "$(current_anchor)" = "$OPERATIONS_SHA" ]; then say "anchor already on main"; return 0; fi
  # The pin was opened before Operations merged. Whatever happened since, it
  # may only land once its commit is on Operations main.
  git -C "$OPS_REPO" fetch --quiet origin main
  git -C "$OPS_REPO" merge-base --is-ancestor "$OPERATIONS_SHA" origin/main 2>/dev/null \
    || die "refusing to merge the pin: ${OPERATIONS_SHA:0:7} is not on Operations main"
  gh pr merge "$(pin_branch)" --merge --delete-branch >/dev/null || die "could not merge the pin PR"
  git -C "$HERE" fetch --quiet origin main
  [ "$(current_anchor)" = "$OPERATIONS_SHA" ] \
    || die "anchor on main is still not ${OPERATIONS_SHA:0:7} after merge"
  say "pin merged"
}

# ── sync ────────────────────────────────────────────────────────────────────
run_sync() {
  local marketing_sha
  if [ "$HOST_VIA_WORKFLOW" = 1 ]; then
    # A registry release runs the image CI built, named by digest in the
    # host's release file; nothing is built from the host's checkouts.
    say "registry release by digest: nothing on the host is built from a checkout, so there is nothing to sync"
    return 0
  fi
  marketing_sha="$(git -C "$HERE" rev-parse origin/main)"
  "${SSH[@]}" bash -s -- "$OPERATIONS_SHA" "$marketing_sha" <<'REMOTE' || die "sync failed"
set -euo pipefail
OPS_SHA="$1"; MKT_SHA="$2"
if ps aux | grep -E "docker (compose|build)" | grep -v grep >/dev/null; then
  echo "  another deploy is already running on this host — refusing" >&2
  exit 1
fi
cd /opt/teleautomation/teleautomation-business
git fetch --quiet origin main && git checkout --quiet "$OPS_SHA"
cd /opt/teleautomation/marketing
git fetch --quiet origin main && git checkout --quiet "$MKT_SHA"
ANCHOR=$(sed -n 's/.*operations: &operations-release \([0-9a-f]\{40\}\).*/\1/p' \
  /opt/teleautomation/marketing/docker-compose.production.yml | head -1)
HEAD=$(git -C /opt/teleautomation/teleautomation-business rev-parse HEAD)
# The compose file requires the source checkout to be verified at this exact
# commit before any build. Building a tree that is not what the anchor claims
# would ship something no PR ever described.
[ "$ANCHOR" = "$HEAD" ] || { echo "  anchor $ANCHOR != head $HEAD" >&2; exit 1; }
echo "  checkouts synced; anchor matches head"
REMOTE
}

# Is production already serving exactly what this run would produce?
#
# The recorded stage list makes a resumed run skip work, but that record is
# local: delete it and the script would rebuild and recreate a container that
# is already correct, costing a needless restart of a healthy service. This
# asks production directly, so the skip survives losing local state.
#
# All three conditions matter. Matching /version alone is not enough: a healthy
# container with no 8210 binding still serves 502 through nginx, and a
# container outside this compose project is not the one a deploy would replace.
production_matches_target() {
  [ -n "$OPERATIONS_SHA" ] || return 1
  # Through the workflow the answer is the workflow's: it skips a commit that
  # is already live, inside the release lock. Asking here as well, without the
  # binding and container checks only the host can make, could skip a deploy
  # that is needed.
  [ "$HOST_VIA_WORKFLOW" = 1 ] && return 1
  "${SSH[@]}" bash -s -- "$OPERATIONS_SHA" "$COMPOSE_PROJECT" "$HEALTH_URL" <<'REMOTE' >/dev/null 2>&1
set -euo pipefail
WANT="$1"; PROJECT="$2"; HEALTH="$3"
GOT=$(curl -s -m 10 "$HEALTH/version" | sed -n 's/.*"sha":"\([0-9a-f]*\)".*/\1/p')
[ "$GOT" = "$WANT" ] || exit 1
PORTS=$(docker port "${PROJECT}-operations-api-1" 8000/tcp 2>/dev/null || true)
grep -q '127.0.0.1:8210' <<<"$PORTS" || exit 1
TOTAL=$(docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Status}}' | wc -l)
OK=$(docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Status}}' | grep -c healthy)
[ "$TOTAL" -gt 0 ] && [ "$OK" = "$TOTAL" ]
REMOTE
}

# ── build / deploy ─────────────────────────────────────────────────
#
# Both paths hand the release to the host's own deploy tool, which records it
# as the release, restarts onto it, verifies it, and restores the previous
# release if it does not verify.
#
# This stage used to run `docker compose up` itself. That replaced the
# container without telling the release record, so after the registry path's
# first real release on 17 Sep every later deploy left the host still
# recording that one: on 21 Sep it served 84c8f29 and recorded 21e0569.
# Everything that trusts the record -- the root compose wrapper,
# `teleautomation-deploy rollback`, and the automatic restore after a failed
# release -- would have put four-day-old code back live. So neither path starts
# the container any other way.

# A release that fails verification restores whatever the record calls the
# current release, so releasing onto a stale record turns a failed deploy into
# an old one. Refuse, and say how to put the record right.
assert_release_record_is_current() {
  if [ "$HOST_VIA_WORKFLOW" = 1 ]; then
    say "the host checks its own release record before releasing, and refuses a stale one"
    return 0
  fi
  "${SSH[@]}" "$HOST_DEPLOY_TOOL status" >/dev/null 2>&1 \
    || die "the host's release record does not name what production is serving ('$HOST_DEPLOY_TOOL status' on the host shows both). Record what is serving first -- tag its image $LOCAL_IMAGE:release-<sha> and run '$HOST_DEPLOY_TOOL deploy-local <sha>' -- then re-run"
}

# Dispatch the Operations deploy workflow for this commit and follow it to the
# end. The workflow takes the image CI built from exactly this commit (building
# it once if no push ever did) and asks the host to release that digest; its
# deploy job fails unless the host verified the release.
release_through_registry() {
  local run="" state before out waited
  # A resumed run follows a release it already started rather than queueing a
  # second one behind it. A finished one is not followed: production did not
  # match the target when this stage began, so whatever it did is not live.
  if [ -s "$DEPLOY_RUN_FILE" ]; then
    run="$(cat "$DEPLOY_RUN_FILE")"
    state="$(ops_gh run view "$run" --json status --jq .status 2>/dev/null || true)"
    case "$state" in
      queued|in_progress|waiting|pending|requested) say "following deploy run $run, started earlier" ;;
      *) run="" ;;
    esac
  fi
  if [ -z "$run" ]; then
    before="$(ops_gh run list --workflow deploy.yml --event workflow_dispatch --limit 30 \
      --json databaseId --jq '.[].databaseId' 2>/dev/null | LC_ALL=C sort || true)"
    out="$(ops_gh workflow run deploy.yml --ref main -f sha="$OPERATIONS_SHA" -f action=deploy 2>&1)" \
      || die "could not start the deploy workflow: $out"
    run="$(printf '%s\n' "$out" | sed -n 's#.*/actions/runs/\([0-9][0-9]*\).*#\1#p' | head -1)"
    waited=0
    while [ -z "$run" ]; do
      [ "$waited" -ge 120 ] && die "the deploy workflow was dispatched but no run appeared within 120s"
      sleep 5
      waited=$((waited + 5))
      run="$(LC_ALL=C comm -13 <(printf '%s\n' "$before") \
        <(ops_gh run list --workflow deploy.yml --event workflow_dispatch --limit 30 \
            --json databaseId --jq '.[].databaseId' 2>/dev/null | LC_ALL=C sort) | tail -1)"
    done
    printf '%s' "$run" > "$DEPLOY_RUN_FILE"
    say "dispatched deploy run $run"
  fi
  ops_gh run watch "$run" --exit-status --interval 10 >/dev/null \
    || die "deploy run $run failed; the host restores and verifies the previous release when a new one does not verify — read the run before retrying"
  [ "$(ops_gh run view "$run" --json jobs --jq '.jobs[] | select(.name == "deploy") | .conclusion')" = success ] \
    || die "deploy run $run finished without its deploy job succeeding"
  say "released ${OPERATIONS_SHA:0:7} by digest (run $run)"
}

run_build() {
  if production_matches_target; then
    say "production already serves ${OPERATIONS_SHA:0:7}, bound and healthy — nothing to build"
    return 0
  fi
  if [ "$DEPLOY_VIA" = host ]; then
    # Tagged with the name deploy-local looks for, so the host tool can check
    # the image was built from this commit before anything restarts.
    "${SSH[@]}" "cd /opt/teleautomation/marketing && docker compose -p '$COMPOSE_PROJECT' \
      --env-file '$PROD_ENV_FILE' -f '$COMPOSE_FILE' build '$SERVICE' \
      && docker tag '$LOCAL_IMAGE' '$LOCAL_IMAGE:release-$OPERATIONS_SHA'" >/dev/null || die "build failed"
    say "image built on the host as release-${OPERATIONS_SHA:0:7}"
    return 0
  fi
  say "nothing to build here: the release is the image CI built from ${OPERATIONS_SHA:0:7}"
}

run_deploy() {
  if production_matches_target; then
    say "production already serves ${OPERATIONS_SHA:0:7}, bound and healthy — nothing to deploy"
    return 0
  fi
  assert_release_record_is_current
  if [ "$DEPLOY_VIA" = host ]; then
    "${SSH[@]}" "$HOST_DEPLOY_TOOL deploy-local '$OPERATIONS_SHA'" \
      || die "deploy-local failed; the host restores and verifies the previous release when a new one does not verify"
    say "released ${OPERATIONS_SHA:0:7} from the host build"
    return 0
  fi
  release_through_registry
}

# Through the workflow, verification is what can be seen without a shell on
# the host: the public /version, /health and page, and the deploy run's
# confirm job, which asked the host whether its record names what is serving.
verify_through_workflow() {
  local base="${PUBLIC_URL%/}" got body code run confirm
  got="$(curl -fsS -m 15 "$base/version" 2>/dev/null | sed -n 's/.*"sha":"\([0-9a-f]*\)".*/\1/p')"
  [ "$got" = "$OPERATIONS_SHA" ] || die "the public /version is ${got:-unreachable}, expected $OPERATIONS_SHA"
  say "/version  ${got:0:7}"
  body="$(curl -fsS -m 15 "$base/health" 2>/dev/null || true)"
  grep -q '"status":"ok"' <<<"$body" || die "the public /health is not ok"
  say "health    ok"
  code="$(curl -s -o /dev/null -w '%{http_code}' -m 15 "$PUBLIC_URL" || true)"
  [ "$code" = 200 ] || die "the public site returned ${code:-nothing}"
  say "public    200"
  run="$(cat "$DEPLOY_RUN_FILE" 2>/dev/null || true)"
  [ -n "$run" ] || die "no deploy run is recorded for this release, so the host's release record was never confirmed"
  confirm="$(ops_gh run view "$run" --json jobs --jq '.jobs[] | select(.name == "confirm") | .conclusion' 2>/dev/null || true)"
  case "$confirm" in
    success) say "release record matches (confirm job of run $run)" ;;
    skipped) say "run $run released nothing: ${OPERATIONS_SHA:0:7} was already live" ;;
    *) die "the confirm job of deploy run $run did not succeed (${confirm:-not found})" ;;
  esac
}

run_verify() {
  if [ "$HOST_VIA_WORKFLOW" = 1 ]; then
    verify_through_workflow
    return 0
  fi
  "${SSH[@]}" bash -s -- "$OPERATIONS_SHA" "$COMPOSE_PROJECT" "$HEALTH_URL" "$PUBLIC_URL" "$HOST_DEPLOY_TOOL" <<'REMOTE' || die "verification failed"
set -euo pipefail
WANT="$1"; PROJECT="$2"; HEALTH="$3"; PUBLIC="$4"; TOOL="$5"
for i in $(seq 1 30); do
  s=$(docker inspect "${PROJECT}-operations-api-1" --format '{{.State.Health.Status}}' 2>/dev/null || true)
  [ "$s" = "healthy" ] && break
  sleep 10
done
GOT=$(curl -s -m 10 "$HEALTH/version" | sed -n 's/.*"sha":"\([0-9a-f]*\)".*/\1/p')
[ "$GOT" = "$WANT" ] || { echo "  /version is $GOT, expected $WANT" >&2; exit 1; }
echo "  /version  $(echo "$GOT" | cut -c1-7)"
HEALTH_BODY=$(curl -s -m 10 "$HEALTH/health" || true)
grep -q '"status":"ok"' <<<"$HEALTH_BODY" || { echo "  health not ok" >&2; exit 1; }
echo "  health    ok"
TOTAL=$(docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Status}}' | wc -l)
OK=$(docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Status}}' | grep -c healthy)
[ "$OK" = "$TOTAL" ] || { echo "  only $OK/$TOTAL containers healthy" >&2; exit 1; }
echo "  containers $OK/$TOTAL healthy"
CODE=$(curl -s -o /dev/null -w '%{http_code}' -m 15 "$PUBLIC")
[ "$CODE" = "200" ] || { echo "  public returned $CODE" >&2; exit 1; }
echo "  public    200"
# Rollback, the root compose wrapper and a failed release's automatic restore
# all act on the release record, so a deploy is not finished while the record
# names anything other than what is serving.
"$TOOL" status >/dev/null || { echo "  the release record does not name what is serving" >&2; exit 1; }
echo "  release record matches"
REMOTE
}

# ── run ─────────────────────────────────────────────────────────────────────
echo "fix_and_deploy ${OPERATIONS_BRANCH:-${OPERATIONS_SHA:0:7}} -> production"
for stage in "${STAGES[@]}"; do
  if done_already "$stage"; then
    printf '\n== %s == (already done, skipping)\n' "$stage"
    continue
  fi
  printf '\n== %s ==\n' "$stage"
  stage_started=$SECONDS
  "run_$stage"
  mark_done "$stage"
  say "($((SECONDS - stage_started))s)"
done

echo
echo "DONE — ${OPERATIONS_SHA:0:7} is live and verified. (${SECONDS}s)"
echo "Live behaviour still needs checking in the browser: a green deploy proves"
echo "the release is running, not that the change does what was asked."
