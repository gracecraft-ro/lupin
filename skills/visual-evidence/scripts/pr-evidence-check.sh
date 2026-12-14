#!/usr/bin/env bash
# Check that a visual pull request carries pictures on the pull request itself.
#
# Usage:
#   pr-evidence-check.sh --repo OWNER/REPO [PR ...]
#   pr-evidence-check.sh --repo OWNER/REPO --visual-glob REGEX [--visual-glob REGEX]...
#   pr-evidence-check.sh --repo OWNER/REPO --fetch DIR PR [PR ...]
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
# --fetch DIR does not check. It downloads each picture and video in the pull
# request comments to DIR and prints each local path. Exit 1 when a download
# fails or a pull request has no picture.
#
# Token: set GH_TOKEN, or set GH_TOKEN_FILE to a file that holds the token.
# The script never prints the token.
set -u

usage() {
  sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'
}

repo=""
fetch_dir=""
min_pictures=2
user_globs=()
while [ $# -gt 0 ]; do
  case "$1" in
    --repo | --visual-glob | --min-pictures | --fetch)
      opt=$1
      if [ $# -lt 2 ] || [ -z "$2" ]; then
        echo "pr-evidence-check.sh: $opt needs a value" >&2
        exit 2
      fi
      val=$2
      shift 2
      case "$opt" in
        --repo) repo=$val ;;
        --fetch) fetch_dir=$val ;;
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

# A local picture path that is not embedded. The raw check runs on the comment
# text with code removed (see strip_code) and then with its URLs removed. A
# line fails when:
#   local_line_re  the line is only a picture file name (bold, quote, or list marks allowed)
#   local_dir_re   a picture file name has a directory part (any "/" before it)
#   local_embed_re a markdown image or <img> names a picture file
# A bare file name in prose, with no directory, passes.
picture='[A-Za-z0-9_./~-]+[.](png|jpe?g|gif|webp|svg|mp4|mov|webm)'
local_line_re="^[[:space:]]*([-*+>][[:space:]]+)?[\`<(*_]*${picture}[\`>)*_]*[.:]?[[:space:]]*\$"
local_dir_re='/[^/]*[.](png|jpe?g|gif|webp|svg|mp4|mov|webm)([^[:alnum:]]|$)'
local_embed_re="(!\\[[^]]*\\]\\(|<img[^>]*src=)[[:space:]\"']*${picture}"
# A line that is only one local picture path in a code span fails. A label
# (Before:), list or quote marks, and emphasis are allowed. Quoted syntax
# (![..](..), <img>) and URLs do not match.
span_re="^[[:space:]]*([-*+>][[:space:]]+)*([A-Za-z]+[[:space:]]*:[[:space:]]*)?[*_]*(\`|\`\`)[*_]*[^][\`<>()!:|]*[.](png|jpe?g|gif|webp|svg|mp4|mov|webm)[*_]*(\`|\`\`)[*_]*[.:]?[[:space:]]*\$"

# A picture is embedded: ![..](https://..), <img src="https://..">, or an upload
# URL alone on its line. A plain link does not count.
embed_re="!\\[[^]]*\\]\\(https://|<img[^>]*src=[\"']?https://"
bare_re='^[[:space:]]*https://(github\.com/user-attachments|user-images\.githubusercontent\.com)/[^[:space:]]*[[:space:]]*$'

# Remove the text of code from one comment. CRLF goes first. A fence opens with
# three or more backticks or tildes, after any spaces or quote marks. It closes
# on a line of the same character, at least as long, with nothing after it. A
# fence that never closes runs to the end of the comment. A code span opens
# with a run of backticks and closes at a run of the same length. An opening
# run with no closing run stays as text.
# $1 is "hide", "show", or "span". "hide" removes the lines of a fence that
# never closes, for the picture count. "show" keeps them, for the raw-path
# check. "span" keeps code spans and drops every fence line, for the span check.
strip_code() {
  tr -d '\r' | awk -v keep="$1" '
    function run(s, c,   n) {
      n = 0
      while (substr(s, n + 1, 1) == c) n++
      return n
    }
    # The fence run that opens here, or "". A backtick fence has no backtick in its info string.
    function opener(s,   c, n, rest) {
      sub(/^[ \t>]*/, "", s)
      c = substr(s, 1, 1)
      if (c != "`" && c != "~") return ""
      n = run(s, c)
      rest = substr(s, n + 1)
      if (n < 3 || (c == "`" && index(rest, "`") > 0)) return ""
      return substr(s, 1, n)
    }
    function closes(s, open,   c, n) {
      sub(/^[ \t>]*/, "", s)
      c = substr(open, 1, 1)
      n = run(s, c)
      return n >= length(open) && substr(s, n + 1) ~ /^[ \t]*$/
    }
    function spans(s,   out, i, n, t, j, m) {
      out = ""
      while ((i = index(s, "`")) > 0) {
        out = out substr(s, 1, i - 1)
        s = substr(s, i)
        n = run(s, "`")
        t = substr(s, n + 1)
        for (;;) {
          j = index(t, "`")
          if (j == 0) break
          t = substr(t, j)
          m = run(t, "`")
          t = substr(t, m + 1)
          if (m == n) { s = t; break }
        }
        if (j == 0) { out = out substr(s, 1, n); s = substr(s, n + 1) }
      }
      return out s
    }
    {
      if (open_fence != "") {
        if (closes($0, open_fence)) { open_fence = ""; held = "" }
        else held = held $0 "\n"
        next
      }
      open_fence = opener($0)
      if (open_fence == "") print (keep == "span" ? $0 : spans($0))
    }
    END { if (keep == "show") printf "%s", held }
  '
}

# Remove http(s) URLs. Remove a scheme-less URL only when it starts a word and
# names github.com or user-images.githubusercontent.com. A folder with a dot in
# its name (./evidence/2026.11.29/) is not a host, so it stays.
strip_urls() {
  sed -E -e "s#https?://[^[:space:]<>()\"']*##g" -e "s#(^|[^A-Za-z0-9./_~-])(github[.]com|user-images[.]githubusercontent[.]com)/[^[:space:]<>()\"']*#\\1#g"
}

# Download one picture. curl gets no token: the signed link is the permission.
# The URL goes to curl on stdin, and curl errors are dropped, so it never shows.
# $1 is the URL, $2 is the path without an extension. Print the saved path.
fetch_one() {
  local out type ext
  out=$(printf 'url = "%s"\n' "$1" | curl -q -sfL --proto '=https' --proto-redir '=https' \
    --max-time 120 -o "$2.part" -w '%{http_code} %{content_type}' -K - 2>/dev/null) || {
    local code=$?
    rm -f "$2.part"
    echo "curl exit $code, HTTP ${out%% *}"
    return 1
  }
  type=${out#* }
  case "${type%%;*}" in
    image/png) ext=png ;;
    image/jpeg) ext=jpg ;;
    image/gif) ext=gif ;;
    image/webp) ext=webp ;;
    image/svg+xml) ext=svg ;;
    video/mp4) ext=mp4 ;;
    video/quicktime) ext=mov ;;
    video/webm) ext=webm ;;
    *)
      rm -f "$2.part"
      echo "not a picture: ${type:-no content type}"
      return 1
      ;;
  esac
  mv "$2.part" "$2.$ext" || return 1
  echo "$2.$ext"
}

# Print the picture links of the rendered comments on stdin, one for each file.
# A private repo gives signed private-user-images links.
picture_links() {
  grep -oE '[[:space:]](src|href)="https://[^"]+"' |
    grep -E '="https://(private-user-images\.githubusercontent\.com/|user-images\.githubusercontent\.com/|github\.com/user-attachments/assets/)|src="https://(github\.com|[a-z-]+\.githubusercontent\.com)/' |
    sed -E 's/^[^"]*"//; s/"$//; s/&amp;/\&/g' |
    awk '{ key = $0; sub(/[?].*/, "", key) } !seen[key]++'
}

fetch_pr() {
  local n=$1 html urls url k=0 result rc=0
  html=$(gh api --paginate -H "Accept: application/vnd.github.full+json" \
    "repos/$repo/issues/$n/comments" --jq '.[].body_html') || {
    echo "error #$n: cannot read the comments" >&2
    return 1
  }
  urls=$(printf '%s\n' "$html" | picture_links)
  if [ -z "$urls" ]; then
    echo "error #$n: no picture in the pull request comments" >&2
    return 1
  fi
  while IFS= read -r url; do
    k=$((k + 1))
    if result=$(fetch_one "$url" "$fetch_dir/pr$n-$k"); then
      echo "$result"
    else
      echo "error #$n: picture $k not downloaded ($result)" >&2
      rc=1
    fi
  done <<<"$urls"
  return "$rc"
}

prs=("$@")
if [ -n "$fetch_dir" ]; then
  if [ ${#prs[@]} -eq 0 ]; then
    echo "pr-evidence-check.sh: --fetch needs a PR number" >&2
    exit 2
  fi
  mkdir -p "$fetch_dir" || exit 2
  bad=0
  for n in "${prs[@]}"; do
    fetch_pr "$n" || bad=1
  done
  exit "$bad"
fi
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
  code_free=""
  shown=""
  spanned=""
  for enc in $encoded; do
    text=$(printf '%s' "$enc" | base64 -d) || {
      echo "error #$n: cannot decode a comment" >&2
      bad=1
      continue 2
    }
    code_free="$code_free$(printf '%s\n' "$text" | strip_code hide)"$'\n'
    shown="$shown$(printf '%s\n' "$text" | strip_code show)"$'\n'
    spanned="$spanned$(printf '%s\n' "$text" | strip_code span)"$'\n'
  done
  embeds=$(printf '%s' "$code_free" | grep -oE "$embed_re" | awk 'END{print NR+0}')
  bare=$(printf '%s' "$code_free" | grep -cE "$bare_re")
  cnt=$((embeds + bare))
  raw=$(printf '%s' "$shown" | strip_urls | grep -ciE "$local_line_re|$local_dir_re|$local_embed_re")
  span=$(printf '%s' "$spanned" | strip_urls | grep -ciE "$span_re")
  raw=$((raw + span))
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
