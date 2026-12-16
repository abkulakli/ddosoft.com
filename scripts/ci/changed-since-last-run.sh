#!/usr/bin/env bash
# Decides whether a scheduled run has anything new to build. Writes build=true or build=false to $GITHUB_OUTPUT and prints one line saying why.
#
# Inputs, all environment variables (nothing from a pull request, a branch name or a commit message is ever put on a command line):
#   GH_REPO        owner/name of the repository
#   WORKFLOW_FILE  the workflow file name, for example deploy.yml
#   HEAD_SHA       the commit this run is for
#   EVENT_NAME     github.event_name; only "schedule" is compared with the last run, every other event builds
#   GITHUB_OUTPUT  the output file GitHub provides
#   PATH_FILTER    optional, one pattern per line, read like `paths:` (empty means any changed file counts); GH_TOKEN and GITHUB_STEP_SUMMARY are used when set
#
# The reference point is the newest successful run of this workflow on main that was not a pull request run (a push, a schedule or a dispatch), so a failed night is
# tried again the next night and a quiet night moves nothing. Every case the script cannot judge builds: it prefers one build too many to a change that never ships.
#
# Path filter limits: patterns are checked in order and the last one that matches a file decides it (a leading ! excludes). `*` stays inside one folder, `**` crosses
# folders, `**/` also matches none. Other characters are literal, except `?`, `+` and `[..]`, which are passed to a regular expression (`?` and `+` repeat the
# character before them as in `paths:`; a pattern that is not a valid expression builds). With only exclusions, every file but those counts.
set -euo pipefail

: "${GH_REPO:?GH_REPO is required}"
: "${WORKFLOW_FILE:?WORKFLOW_FILE is required}"
: "${HEAD_SHA:?HEAD_SHA is required}"
: "${EVENT_NAME:?EVENT_NAME is required}"
: "${GITHUB_OUTPUT:?GITHUB_OUTPUT is required}"
PATH_FILTER="${PATH_FILTER:-}"

# The compare API lists at most 300 files; a rename is listed under both names, so 300 names is the safe side of that limit.
readonly MAX_NAMES=300
readonly SHA_PATTERN='^[0-9a-f]{40}$'

finish() {
  local build=$1 reason=$2
  echo "changed-since-last-run: build=$build ($reason)"
  printf 'build=%s\n' "$build" >> "$GITHUB_OUTPUT"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    printf 'build=%s (%s)\n' "$build" "$reason" >> "$GITHUB_STEP_SUMMARY"
  fi
  exit 0
}

# Turns one glob into an anchored regular expression.
glob_to_regex() {
  local glob=$1 re='' i c
  for ((i = 0; i < ${#glob}; i++)); do
    c=${glob:i:1}
    case $c in
      '*')
        if [ "${glob:i+1:1}" = '*' ]; then
          if [ "${glob:i+2:1}" = '/' ]; then
            re+='(.*/)?'
            i=$((i + 2))
          else
            re+='.*'
            i=$((i + 1))
          fi
        else
          re+='[^/]*'
        fi
        ;;
      '.' | '(' | ')' | '{' | '}' | '|' | '^' | '$' | '\') re+="\\$c" ;;
      *) re+=$c ;;
    esac
  done
  printf '^%s$' "$re"
}

if [ "$EVENT_NAME" != "schedule" ]; then
  finish true "event is $EVENT_NAME, which always builds"
fi

if ! [[ $HEAD_SHA =~ $SHA_PATTERN ]]; then
  finish true "HEAD_SHA is not a commit id"
fi

if ! last=$(gh api "repos/$GH_REPO/actions/workflows/$WORKFLOW_FILE/runs?branch=main&status=success&per_page=10" \
  --jq '[.workflow_runs[] | select(.event != "pull_request")][0].head_sha // empty'); then
  finish true "could not read the last successful run"
fi

if [ -z "$last" ]; then
  finish true "no earlier successful run on main"
fi
if ! [[ $last =~ $SHA_PATTERN ]]; then
  finish true "the last successful run's head is not a commit id"
fi
if [ "$last" = "$HEAD_SHA" ]; then
  finish false "nothing new on main since $last, the last successful run"
fi

if ! answer=$(gh api "repos/$GH_REPO/compare/$last...$HEAD_SHA" \
  --jq '.status, ((.files // [])[] | .filename, (.previous_filename // empty))'); then
  finish true "could not compare $last with $HEAD_SHA"
fi

# First line the status, then the names. Only a head that is ahead of the last success can be judged by its files.
mapfile -t lines <<< "$answer"
status=${lines[0]:-}
if [ "$status" != "ahead" ]; then
  finish true "the compare status is '${status}', not ahead, so the file list cannot be trusted"
fi
names=()
for name in "${lines[@]:1}"; do
  if [ -n "$name" ]; then
    names+=("$name")
  fi
done

if [ "${#names[@]}" -ge "$MAX_NAMES" ]; then
  finish true "$MAX_NAMES or more file names changed since $last, more than the compare API lists"
fi
if [ "${#names[@]}" -eq 0 ]; then
  finish false "no file differs from $last, the last successful run"
fi

patterns=()
regexes=()
negated=()
has_positive=false
while IFS= read -r line; do
  line=${line#"${line%%[![:space:]]*}"}
  line=${line%"${line##*[![:space:]]}"}
  [ -n "$line" ] || continue
  if [ "${line:0:1}" = '!' ]; then
    negated+=(true)
    line=${line:1}
  else
    negated+=(false)
    has_positive=true
  fi
  patterns+=("$line")
  regexes+=("$(glob_to_regex "$line")")
done <<< "$PATH_FILTER"

if [ "${#patterns[@]}" -eq 0 ]; then
  finish true "${#names[@]} file names changed since $last"
fi

for name in "${names[@]}"; do
  if [ "$has_positive" = true ]; then included=false; else included=true; fi
  for i in "${!regexes[@]}"; do
    rc=0
    [[ $name =~ ${regexes[$i]} ]] || rc=$?
    case $rc in
      0) if [ "${negated[$i]}" = true ]; then included=false; else included=true; fi ;;
      1) ;;
      *) finish true "the path filter pattern '${patterns[$i]}' is not a valid pattern" ;;
    esac
  done
  if [ "$included" = true ]; then
    finish true "$name changed since $last and matches the path filter"
  fi
done

finish false "${#names[@]} file names changed since $last, none matches the path filter"
