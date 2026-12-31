#!/usr/bin/env bash
# iploc 完整镜像与离线归档（幂等、只增不删、可断点重跑）。
# 用法：bash scripts/iploc-full-mirror.sh
set -euo pipefail

UP_OWNER="bufanyun"
UP_REPO="iploc"
TGT_OWNER="Xihuan520"
TGT_REPO="iploc"
UP="${UP_OWNER}/${UP_REPO}"
TGT="${TGT_OWNER}/${TGT_REPO}"
UP_URL="https://github.com/${UP}.git"
TGT_URL="https://github.com/${TGT}.git"
BRANCH="master"
RUN_ID="${RUN_ID:-$(date +%Y%m%d-%H%M%S)}"

DIR="/home/user/iploc-mirror-20270101"
SCRIPT_DIR="${DIR}/scripts"
BARE="${DIR}/bare"
WORK="${DIR}/work"
ASSETS="${DIR}/assets"
ARCHIVE_ROOT="${DIR}/archive"
LOG_DIR="${DIR}/logs"
ARCHIVE="${ARCHIVE_ROOT}/${RUN_ID}"
REPORT_DIR="/home/user/Doubao/chats/38463070746505474/iploc-mirror-report"
LOG="${LOG_DIR}/iploc-${RUN_ID}.log"

mkdir -p "$DIR" "$LOG_DIR" "$ARCHIVE" "$REPORT_DIR" \
  "$ASSETS/external/raw" "$WORK/mirror/scripts"
exec > >(tee -a "$LOG") 2>&1

FAILURES=()
START_TS="$(date +%s)"

log() { echo "[iploc $(date -u +%H:%M:%SZ)] $*"; }
stage() { echo; echo "==================== $* ===================="; }

cleanup() {
  local rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "[iploc] FAILED rc=$rc at $(date -Is); log=$LOG"
    cp -f "$LOG" "$REPORT_DIR/iploc-last-run.log" 2>/dev/null || true
  fi
}
trap cleanup EXIT

run_optional() {
  local name="$1"
  shift
  set +e
  "$@"
  local rc=$?
  set -e
  if [ "$rc" -ne 0 ]; then
    FAILURES+=("${name}=${rc}")
    log "WARN optional/final stage failed: ${name} rc=${rc}"
  else
    log "OK ${name}"
  fi
  return "$rc"
}

log "RUN_ID=${RUN_ID}"
log "source=${UP_URL} target=${TGT_URL} branch=${BRANCH}"

# 0. 目标仓库 ---------------------------------------------------------------
stage "ensure target repository"
gh auth setup-git >/dev/null 2>&1 || true
if gh repo view "$TGT" >/dev/null 2>&1; then
  log "target already exists: $TGT"
else
  log "creating public target repository"
  gh repo create "$TGT" --public \
    --description "Full offline mirror/archive of ${UP}: complete Git refs, metadata, comments, attachments and checksums."
fi
gh api -X PATCH "repos/${TGT}" \
  -f description="Full offline mirror/archive of ${UP}: Git refs, metadata, comments, attachments and checksums." \
  -f homepage="https://github.com/${UP}" >/dev/null

# 1. 裸仓库与全部 Git 引用 ---------------------------------------------------
stage "clone/fetch Git references"
if [ ! -d "$BARE" ] || [ ! -d "$BARE/objects" ] || [ ! -f "$BARE/HEAD" ]; then
  git clone --mirror "$UP_URL" "$BARE"
else
  git --git-dir="$BARE" remote remove origin 2>/dev/null || true
  git --git-dir="$BARE" remote add origin "$UP_URL"
  git --git-dir="$BARE" fetch origin \
    '+refs/heads/*:refs/heads/*' \
    '+refs/tags/*:refs/tags/*'
  if git --git-dir="$BARE" ls-remote origin 'refs/pull/*/head' | awk 'NF{exit 1} END{exit 0}'; then
    : # no PR heads
  else
    git --git-dir="$BARE" fetch origin '+refs/pull/*/head:refs/pull/*/head'
  fi
  if git --git-dir="$BARE" ls-remote origin 'refs/pull/*/merge' | awk 'NF{exit 1} END{exit 0}'; then
    : # no PR merges
  else
    git --git-dir="$BARE" fetch origin '+refs/pull/*/merge:refs/pull/*/merge'
  fi
fi

git --git-dir="$BARE" remote remove target 2>/dev/null || true
git --git-dir="$BARE" remote add target "$TGT_URL"
# Target may already contain generated mirror metadata/merge commits.  Keep
# those objects and refs instead of forcing the upstream-only bare ref.
git --git-dir="$BARE" fetch target \
  '+refs/heads/*:refs/remotes/target/*' \
  '+refs/tags/*:refs/tags/*' 2>/dev/null || true

stage "push branches and tags (non-force)"
while read -r local_sha ref; do
  case "$ref" in
    refs/heads/*)
      remote_sha="$(git --git-dir="$BARE" rev-parse -q --verify "refs/remotes/target/${ref#refs/heads/}" 2>/dev/null || true)"
      if [ -z "$remote_sha" ]; then
        log "push new branch $ref"
        git --git-dir="$BARE" push target "${ref}:${ref}"
      elif [ "$remote_sha" = "$local_sha" ]; then
        log "branch $ref already up to date"
      elif git --git-dir="$BARE" merge-base --is-ancestor "$remote_sha" "$local_sha"; then
        log "fast-forward branch $ref"
        git --git-dir="$BARE" push target "${ref}:${ref}"
      elif git --git-dir="$BARE" merge-base --is-ancestor "$local_sha" "$remote_sha"; then
        log "skip branch $ref because target already contains generated commits; work tree will merge later"
      else
        preserve="refs/heads/mirror-preserve/${ref#refs/heads/}-${remote_sha:0:12}"
        log "divergent branch $ref; preserving target SHA in $preserve"
        git --git-dir="$BARE" update-ref "$preserve" "$remote_sha"
        git --git-dir="$BARE" push target "${remote_sha}:${preserve}"
        log "skip non-fast-forward push of $ref until merge commit is created"
      fi
      ;;
    refs/tags/*)
      remote_sha="$(git --git-dir="$BARE" rev-parse -q --verify "$ref" 2>/dev/null || true)"
      if [ -z "$remote_sha" ]; then
        git --git-dir="$BARE" push target "${ref}:${ref}"
      elif [ "$remote_sha" = "$local_sha" ]; then
        log "tag $ref already exists"
      else
        preserve="refs/tags/mirror-preserve/${ref#refs/tags/}-${remote_sha:0:12}"
        log "divergent tag $ref; preserving target tag as $preserve"
        git --git-dir="$BARE" update-ref "$preserve" "$remote_sha"
        git --git-dir="$BARE" push target "${remote_sha}:${preserve}"
      fi
      ;;
  esac
done < <(git --git-dir="$BARE" for-each-ref --format='%(objectname) %(refname)' refs/heads refs/tags)

# PR 引用映射为普通分支；若目标已有分叉，保留旧 SHA，绝不强制覆盖。
stage "map pull request refs"
declare -A REMOTE_HEADS
while read -r sha ref; do
  [ -n "${sha:-}" ] && REMOTE_HEADS["${ref#refs/heads/}"]="$sha"
done < <(git --git-dir="$BARE" ls-remote --heads target)

while IFS= read -r prref; do
  [ -n "$prref" ] || continue
  rest="${prref#refs/pull/}"
  num="${rest%%/*}"
  kind="${rest##*/}"
  if [ "$kind" = "head" ]; then
    dst="refs/heads/pr/${num}"
  else
    dst="refs/heads/pr/${num}-merge"
  fi
  local_sha="$(git --git-dir="$BARE" rev-parse "$prref")"
  dst_key="${dst#refs/heads/}"
  remote_sha="${REMOTE_HEADS[$dst_key]:-}"

  if [ -z "$remote_sha" ]; then
    git --git-dir="$BARE" push target "${prref}:${dst}"
  elif [ "$remote_sha" = "$local_sha" ]; then
    :
  elif git --git-dir="$BARE" merge-base --is-ancestor "$remote_sha" "$local_sha"; then
    git --git-dir="$BARE" push target "${prref}:${dst}"
  else
    preserve="refs/heads/mirror-preserve/pr-${num}-${kind}-${remote_sha:0:12}"
    log "preserve divergent PR ref: ${dst} -> ${preserve}"
    git --git-dir="$BARE" push target "${remote_sha}:${preserve}"
    git --git-dir="$BARE" push target "${prref}:${dst}"
  fi
  REMOTE_HEADS["$dst_key"]="$local_sha"
done < <(git --git-dir="$BARE" for-each-ref --format='%(refname)' refs/pull)

gh api -X PATCH "repos/${TGT}" -f default_branch="$BRANCH" >/dev/null || \
  log "WARN could not set default branch to ${BRANCH}"

# 2. 工作树、子模块、元数据 --------------------------------------------------
stage "prepare work tree"
if [ ! -d "$WORK/.git" ]; then
  git clone "$UP_URL" "$WORK"
else
  git -C "$WORK" remote remove origin 2>/dev/null || true
  git -C "$WORK" remote add origin "$UP_URL"
fi
git -C "$WORK" remote remove target 2>/dev/null || true
git -C "$WORK" remote add target "$TGT_URL"
git -C "$WORK" fetch origin "$BRANCH"
if ! git -C "$WORK" rev-parse --verify "$BRANCH" >/dev/null 2>&1; then
  git -C "$WORK" checkout -b "$BRANCH" "origin/$BRANCH"
else
  git -C "$WORK" checkout "$BRANCH"
fi
git -C "$WORK" merge --no-edit "origin/$BRANCH"

if [ -f "$WORK/.gitmodules" ]; then
  log "initializing recursive submodules"
  git -C "$WORK" submodule update --init --recursive
fi

mkdir -p "$WORK/mirror/scripts" "$WORK/mirror/metadata"
cp -f "$SCRIPT_DIR"/*.py "$WORK/mirror/scripts/"
chmod +x "$WORK/mirror/scripts/"*.py

stage "best-effort fetch external qqwry.dat"
EXTERNAL_STATE="$ASSETS/external/external-data.json"
EXTERNAL_DAT="$ASSETS/external/qqwry.gbk.dat"
run_optional external-db python3 "$SCRIPT_DIR/fetch_qqwry.py" \
  --out "$EXTERNAL_DAT" --state "$EXTERNAL_STATE" || true
if [ -f "$EXTERNAL_STATE" ]; then
  cp -f "$EXTERNAL_STATE" "$WORK/mirror/metadata/external-data.json" || true
fi

stage "collect GitHub metadata, comments and attachments"
METADATA_RC=0
run_optional metadata python3 "$SCRIPT_DIR/iploc_mirror.py" collect \
  --up "$UP" --tgt "$TGT" --dir "$DIR" --work "$WORK" || METADATA_RC=$?

stage "generate MIRROR.md"
python3 "$SCRIPT_DIR/iploc_mirror.py" docs \
  --up "$UP" --tgt "$TGT" --work "$WORK" \
  --external-data "$EXTERNAL_STATE" || true

# 3. 只新增镜像文档提交 ------------------------------------------------------
stage "commit mirror metadata"
git -C "$WORK" add MIRROR.md mirror
if git -C "$WORK" diff --cached --quiet; then
  log "no metadata changes to commit"
else
  git -C "$WORK" \
    -c user.name="Xihuan520" \
    -c user.email="624015796@qq.com" \
    commit -m "chore(mirror): archive ${UP} metadata and attachments (${RUN_ID})"
fi

if ! git -C "$WORK" push target "$BRANCH"; then
  log "push rejected; fetching target and creating a merge commit without force"
  git -C "$WORK" fetch target "$BRANCH"
  git -C "$WORK" merge --no-edit "target/$BRANCH"
  git -C "$WORK" push target "$BRANCH"
fi
COMMIT="$(git -C "$WORK" rev-parse HEAD)"
log "mirror commit=${COMMIT}"

TAG="mirror-archive-${RUN_ID}"
if git -C "$WORK" rev-parse -q --verify "refs/tags/${TAG}" >/dev/null 2>&1; then
  existing_tag_commit="$(git -C "$WORK" rev-parse "${TAG}^{commit}" 2>/dev/null || true)"
  if [ "$existing_tag_commit" != "$COMMIT" ]; then
    TAG="${TAG}-r$RANDOM"
  else
    log "reusing existing tag ${TAG} at ${COMMIT}"
  fi
fi
if ! git -C "$WORK" rev-parse -q --verify "refs/tags/${TAG}" >/dev/null 2>&1; then
  git -C "$WORK" tag "$TAG" "$COMMIT"
fi
git -C "$WORK" push target "refs/tags/${TAG}"

# Refresh bare refs from the final target so bundles include generated mirror
# commits, tags and preservation branches without rewriting Git objects.
git --git-dir="$BARE" fetch target \
  '+refs/heads/*:refs/heads/*' \
  '+refs/tags/*:refs/tags/*'

# 4. 离线归档 ---------------------------------------------------------------
stage "create offline archives"
REMOTE_REFS="${LOG_DIR}/remote-refs-${RUN_ID}.txt"
LOCAL_REFS="${LOG_DIR}/local-refs-${RUN_ID}.txt"
git ls-remote "$TGT_URL" | awk '$2 ~ /^refs\/(heads|tags)\// && $2 !~ /\^\{\}$/ {print}' > "$REMOTE_REFS"
git ls-remote "$UP_URL" | awk '$2 ~ /^refs\/(heads|tags)\// && $2 !~ /\^\{\}$/ {print}' > "$LOCAL_REFS"

BUNDLE="${ARCHIVE}/${TGT_REPO}-all-refs-${RUN_ID}.bundle"
SOURCE_TGZ="${ARCHIVE}/${TGT_REPO}-source-${TAG}.tar.gz"
FULL_TGZ="${ARCHIVE}/${TGT_REPO}-full-worktree-with-git-${TAG}.tar.gz"
META_TGZ="${ARCHIVE}/${TGT_REPO}-mirror-metadata-${RUN_ID}.tar.gz"
EXTERNAL_TGZ="${ARCHIVE}/${TGT_REPO}-external-data-${RUN_ID}.tar.gz"

git --git-dir="$BARE" bundle create "$BUNDLE" --all
git -C "$WORK" archive --format=tar.gz \
  --prefix="${TGT_REPO}-${TAG}/" -o "$SOURCE_TGZ" "$TAG"
tar -czf "$FULL_TGZ" -C "$WORK" .
tar -czf "$META_TGZ" -C "$WORK" mirror MIRROR.md
if find "$ASSETS/external" -mindepth 1 -print -quit | grep -q .; then
  tar -czf "$EXTERNAL_TGZ" -C "$ASSETS/external" .
else
  log "external directory empty; skip external archive"
fi

cp -f "$WORK/MIRROR.md" "$ARCHIVE/RELEASE-NOTES.md"

# 大文件自动 500MiB 分卷；原文件保留在本地，不删除。
OVERSIZE_LIST="$ARCHIVE/oversized-originals.txt"
: > "$OVERSIZE_LIST"
while IFS= read -r -d '' f; do
  size="$(stat -c '%s' "$f")"
  if [ "$size" -gt 1900000000 ]; then
    log "splitting oversized file: $(basename "$f") ($size bytes)"
    split -b 500m -d -a 3 --numeric-suffixes=1 "$f" "${f}.part-"
    basename "$f" >> "$OVERSIZE_LIST"
  fi
done < <(find "$ARCHIVE" -maxdepth 1 -type f \
  ! -name 'SHA256SUMS.txt' ! -name 'SHA256SUMS-FINAL.txt' -print0)

(
  cd "$ARCHIVE"
  find . -maxdepth 1 -type f \
    ! -name 'SHA256SUMS.txt' ! -name 'SHA256SUMS-FINAL.txt' \
    -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS.txt
)

# 5. Release 上传（同名覆盖，异名保留） -------------------------------------
stage "create/update GitHub Release and upload first batch"
if gh release view "$TAG" --repo "$TGT" >/dev/null 2>&1; then
  gh api "repos/${TGT}/releases/tags/${TAG}" --jq '.body' \
    > "$ARCHIVE/previous-release-body.md" 2>/dev/null || true
  gh api -X PATCH "repos/${TGT}/releases/tags/${TAG}" \
    -f name="iploc 完整镜像归档 ${RUN_ID}" \
    -f body="$(cat "$ARCHIVE/RELEASE-NOTES.md")" >/dev/null
else
  gh release create "$TAG" --repo "$TGT" \
    --title "iploc 完整镜像归档 ${RUN_ID}" \
    --notes-file "$ARCHIVE/RELEASE-NOTES.md"
fi

while IFS= read -r -d '' f; do
  base="$(basename "$f")"
  if [ "$base" = "SHA256SUMS-FINAL.txt" ]; then
    continue
  fi
  if [ ! -s "$f" ]; then
    log "skip empty file upload (local file preserved): $base"
    continue
  fi
  if grep -Fxq "$base" "$OVERSIZE_LIST"; then
    log "skip oversized original upload (split parts are uploaded): $base"
    continue
  fi
  gh release upload "$TAG" "$f" --repo "$TGT" --clobber
done < <(find "$ARCHIVE" -maxdepth 1 -type f -print0 | sort -z)

gh release view "$TAG" --repo "$TGT" --json \
  id,tagName,name,url,body,isDraft,isPrerelease,assets > "$ARCHIVE/release.json"

# 6. 校验和最终清单 ---------------------------------------------------------
stage "verify bundle, Git fsck, checksums and remote refs"
BUNDLE_RC=0
FSCK_RC=0
SUM_RC=0
git --git-dir="$BARE" bundle verify "$BUNDLE" > "$LOG_DIR/bundle-verify-${RUN_ID}.log" 2>&1 || BUNDLE_RC=$?
git --git-dir="$BARE" fsck --full > "$LOG_DIR/git-fsck-${RUN_ID}.log" 2>&1 || FSCK_RC=$?
( cd "$ARCHIVE" && sha256sum -c SHA256SUMS.txt ) \
  > "$LOG_DIR/checksum-verify-${RUN_ID}.log" 2>&1 || SUM_RC=$?

python3 "$SCRIPT_DIR/iploc_mirror.py" verify \
  --up "$UP" --target "$TGT" --branch "$BRANCH" \
  --commit "$COMMIT" --tag "$TAG" \
  --remote-refs "$REMOTE_REFS" --local-refs "$LOCAL_REFS" \
  --git-dir "$BARE" \
  --release-json "$ARCHIVE/release.json" \
  --bundle-rc "$BUNDLE_RC" --fsck-rc "$FSCK_RC" --checksum-rc "$SUM_RC" \
  --output "$ARCHIVE/RELEASE-VERIFY.json"

(
  cd "$ARCHIVE"
  find . -maxdepth 1 -type f \
    ! -name 'SHA256SUMS.txt' ! -name 'SHA256SUMS-FINAL.txt' \
    -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS-FINAL.txt
)

gh release upload "$TAG" \
  "$ARCHIVE/RELEASE-VERIFY.json" \
  "$ARCHIVE/SHA256SUMS-FINAL.txt" \
  "$ARCHIVE/release.json" \
  --repo "$TGT" --clobber

# 7. 报告与持久化 -----------------------------------------------------------
stage "copy reports and automation scripts"
cp -f "$WORK/MIRROR.md" "$REPORT_DIR/README.md"
cp -f "$ARCHIVE/RELEASE-NOTES.md" "$REPORT_DIR/RELEASE-NOTES.md"
cp -f "$ARCHIVE/RELEASE-VERIFY.json" "$REPORT_DIR/RELEASE-VERIFY.json"
cp -f "$ARCHIVE/SHA256SUMS.txt" "$REPORT_DIR/SHA256SUMS.txt"
cp -f "$ARCHIVE/SHA256SUMS-FINAL.txt" "$REPORT_DIR/SHA256SUMS-FINAL.txt"
cp -f "$ARCHIVE/release.json" "$REPORT_DIR/release.json"
cp -f "$WORK/mirror/metadata-summary.json" "$REPORT_DIR/metadata-summary.json" 2>/dev/null || true
cp -f "$LOG" "$REPORT_DIR/iploc-mirror-${RUN_ID}.log"
cp -f "$REMOTE_REFS" "$REPORT_DIR/remote-refs.txt"
cp -f "$LOCAL_REFS" "$REPORT_DIR/local-refs.txt"
mkdir -p "$REPORT_DIR/scripts"
cp -f "$SCRIPT_DIR"/* "$REPORT_DIR/scripts/"

PERSIST_DIR="/home/user/toolbox-persist/mirror-automation/iploc-${RUN_ID}"
mkdir -p "$PERSIST_DIR"
cp -f "$SCRIPT_DIR"/* "$PERSIST_DIR/"
cp -f "$LOG" "$PERSIST_DIR/run.log"

ELAPSED=$(( $(date +%s) - START_TS ))
log "DONE run_id=${RUN_ID} tag=${TAG} elapsed=${ELAPSED}s"
log "repo=https://github.com/${TGT}"
log "release=$(python3 -c 'import json;print(json.load(open("'$ARCHIVE'/release.json"))["url"])')"
log "optional failures: ${FAILURES[*]:-none}"
log "report=$REPORT_DIR"

if [ "$BUNDLE_RC" -ne 0 ] || [ "$FSCK_RC" -ne 0 ] || [ "$SUM_RC" -ne 0 ] || [ "$METADATA_RC" -ne 0 ]; then
  echo "[iploc] verification/metadata has failures; see $LOG and $REPORT_DIR"
  exit 2
fi
exit 0
