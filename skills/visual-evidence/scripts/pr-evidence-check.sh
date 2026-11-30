#!/usr/bin/env bash
# Check that a visual pull request carries pictures on the pull request itself.
#
# Usage:
#   pr-evidence-check.sh --repo OWNER/REPO [PR ...]
#   pr-evidence-check.sh --repo OWNER/REPO --visual-glob REGEX [--visual-glob REGEX]...
#
# With no PR, the script checks every open pull request. A pull request is
# visual when a changed file matches a visual glob and is not under tests/.
# A visual pull request must have at least --min-pictures image attachments in
# a comment on the pull request, and a "User impact:" line in its body. A body
# that points the reader at the linked issue fails the check. A comment with a
# local picture path, not embedded, fails the check.
#
# Print one line per pull request: ok, FAIL, or n/a. Exit 0 when no pull
# request fails. Exit 1 when one fails. Exit 2 on a usage error.
#
# Token: set GH_TOKEN, or set GH_TOKEN_FILE to a file that holds the token.
# The script never prints the token.
set -u

usage() {
  sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'
}

repo=""
min_pictures=2
user_globs=()
while [ $# -gt 0 ]; do
  case "$1" in
    --repo | --visual-glob | --min-pictures)
      opt=$1
      if [ $# -lt 2 ] || [ -z "$2" ]; then
        echo "pr-evidence-check.sh: $opt needs a value" >&2
        exit 2
      fi
      val=$2
      shift 2
      case "$opt" in
        --repo) repo=$val ;;
        --visual-glob) user_globs+=("$val") ;;
        --min-pictures) min_pictures=$val ;;
      esac
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    --)
      shift
      break
      ;;
    -*)
      echo "pr-evidence-check.sh: unknown flag: $1" >&2
      exit 2
      ;;
    *)
      break
      ;;
  esac
done

if [ -z "$repo" ]; then
  echo "pr-evidence-check.sh: --repo OWNER/REPO is required" >&2
  exit 2
fi
case "$min_pictures" in
  '' | *[!0-9]*)
    echo "pr-evidence-check.sh: --min-pictures needs a number" >&2
    exit 2
    ;;
esac

if [ -z "${GH_TOKEN:-}" ] && [ -n "${GH_TOKEN_FILE:-}" ]; then
  if [ ! -r "$GH_TOKEN_FILE" ]; then
    echo "pr-evidence-check.sh: cannot read GH_TOKEN_FILE" >&2
    exit 2
  fi
  GH_TOKEN=$(cat "$GH_TOKEN_FILE")
  export GH_TOKEN
fi

# A repository with other paths passes its own --visual-glob values.
# src/lupin/serve.py renders the lupin dashboard HTML.
# visual_evidence.py draws the pictures, so a change to it needs pictures.
globs=('^(src/ui|src/gl|src/styles|src/components|app/|site/|site-src/|docs/mockups|src/core/export)' '\.(svelte|vue|css|scss|html)$' '^src/lupin/serve\.py$' '^skills/visual-evidence/scripts/visual_evidence\.py$')
if [ ${#user_globs[@]} -gt 0 ]; then
  globs=("${user_globs[@]}")
fi
visual_re=$(printf '%s\n' "${globs[@]}" | paste -sd '|' -)

# A local picture path that is not embedded. Before these rules run, a comment
# loses its fenced blocks, its code spans, and its http(s) URLs. Then a line
# fails when:
#   local_line_re  the line is only a picture file name
#   local_dir_re   a picture file name has a directory part (any "/" before it)
#   local_embed_re a markdown image or <img> names a picture file
# A bare file name in prose, with no directory, passes.
picture='[A-Za-z0-9_./~-]+[.](png|jpe?g|gif|webp|svg|mp4|mov|webm)'
local_line_re="^[[:space:]]*([-*+>][[:space:]]+)?[\`<(]*${picture}[\`>)]*[.:]?[[:space:]]*\$"
local_dir_re='/[^/]*[.](png|jpe?g|gif|webp|svg|mp4|mov|webm)([^[:alnum:]]|$)'
local_embed_re="(!\\[[^]]*\\]\\(|<img[^>]*src=)[[:space:]\"']*${picture}"

# Print the text of one comment with the parts that are not a reference removed.
strip_text() {
  awk '/^[[:space:]]*(```|~~~)/ { fence = !fence; next } !fence' |
    sed -E -e 's/(`+)[^`]*\1//g' -e "s#https?://[^[:space:]<>()\"']*##g"
}

prs=("$@")
if [ ${#prs[@]} -eq 0 ]; then
  list=$(gh pr list --repo "$repo" --state open --limit 200 --json number --jq '.[].number') || exit 2
  mapfile -t prs <<<"$list"
fi

bad=0
for n in "${prs[@]}"; do
  [ -n "$n" ] || continue
  # Count the files that this pull request's own commits change. A stacked
  # pull request gets its base's files in its diff, and a body phrase is not
  # proof, so the body cannot exempt it.
  oids=$(gh api --paginate "repos/$repo/pulls/$n/commits" --jq '.[] | select((.parents|length) < 2) | .sha') || {
    echo "error #$n: cannot read the commits" >&2
    bad=1
    continue
  }
  own=""
  own_ok=1
  for oid in $oids; do
    changed=$(gh api "repos/$repo/commits/$oid" --jq '.files[].filename') || {
      echo "error #$n: cannot read the files of commit $oid" >&2
      bad=1
      own_ok=0
      break
    }
    own="$own$changed"$'\n'
  done
  [ "$own_ok" -eq 1 ] || continue
  if [ -z "$own" ]; then
    # A pull request always has a commit. When the read gives none, fall back to
    # the diff so that the gate cannot pass by accident.
    own=$(gh pr view "$n" --repo "$repo" --json files --jq '.files[].path') || own=""
  fi
  vis=$(printf '%s\n' "$own" | grep -E "$visual_re" | grep -vE '^tests/' | head -1)
  if [ -z "$vis" ]; then
    echo "n/a   #$n (no visual files in the PR commits)"
    continue
  fi
  # Each body is read as base64 and stripped alone, so an open fence in one
  # comment cannot hide a picture path in the next.
  encoded=$(gh api --paginate "repos/$repo/issues/$n/comments" --jq '.[].body | @base64') || {
    echo "error #$n: cannot read the comments" >&2
    bad=1
    continue
  }
  comments=""
  stripped=""
  for enc in $encoded; do
    text=$(printf '%s' "$enc" | base64 -d) || {
      echo "error #$n: cannot decode a comment" >&2
      bad=1
      continue 2
    }
    comments="$comments$text"$'\n'
    stripped="$stripped$(printf '%s\n' "$text" | strip_text)"$'\n'
  done
  cnt=$(printf '%s\n' "$comments" | grep -o 'user-attachments/assets/' | awk 'END{print NR+0}')
  raw=$(printf '%s' "$stripped" | grep -ciE "$local_line_re|$local_dir_re|$local_embed_re")
  body=$(gh pr view "$n" --repo "$repo" --json body --jq .body) || body=""
  issue_only=$(printf '%s' "$body" | grep -ciE 'attached (in|on) the issue|issue comment')
  impact=$(printf '%s' "$body" | grep -ciE '^User impact:')
  msg=""
  [ "$cnt" -lt "$min_pictures" ] && msg="$msg pictures-on-the-PR=$cnt(need $min_pictures)"
  [ "$raw" -gt 0 ] && msg="$msg local-picture-path-not-embedded=$raw-line(s)"
  [ "$issue_only" -gt 0 ] && msg="$msg body-says-pictures-are-on-the-issue"
  [ "$impact" -lt 1 ] && msg="$msg no-'User impact:'-line"
  if [ -z "$msg" ]; then
    echo "ok    #$n pictures=$cnt (visual: $vis)"
  else
    echo "FAIL  #$n:$msg (visual: $vis)"
    bad=1
  fi
done
exit "$bad"
