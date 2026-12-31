#!/usr/bin/env python3
"""Collect GitHub metadata, comments, attachments and generate mirror reports.

The script is intentionally resumable: successful downloads are reused and failed
attempts are recorded instead of deleting previous files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

ATTACHMENT_RE = re.compile(r"https?://[^\s\)\]\}\"'+<>]+", re.I)
TRAILING_PUNCT = ".,;:!?*_~`'\""
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_name(value: str, default: str = "file") -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    value = value.strip("._-")
    return value[:180] or default


class GitHub:
    def __init__(self, repo: str):
        self.repo = repo
        self.token = ""
        try:
            p = subprocess.run(["gh", "auth", "token"], text=True, capture_output=True, check=True)
            self.token = p.stdout.strip()
        except Exception:
            self.token = os.environ.get("GH_TOKEN", os.environ.get("GITHUB_TOKEN", ""))

    def api(self, path: str, allow_404: bool = True) -> Any:
        if not path.startswith("/"):
            path = "/" + path
        p = subprocess.run(["gh", "api", path], text=True, capture_output=True)
        if p.returncode != 0:
            if allow_404 and ("HTTP 404" in p.stderr or "Not Found" in p.stderr):
                return {"__not_found__": True, "__path__": path, "__error__": p.stderr.strip()}
            raise RuntimeError(f"gh api {path} failed: {p.stderr.strip() or p.stdout.strip()}")
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"invalid JSON for {path}: {e}; stdout={p.stdout[:500]}")

    def paginate(self, path: str, per_page: int = 100) -> list[Any]:
        separator = "&" if "?" in path else "?"
        page = 1
        out: list[Any] = []
        list_key: str | None = None
        total: int | None = None
        while True:
            data = self.api(f"{path}{separator}per_page={per_page}&page={page}")
            if isinstance(data, dict) and data.get("__not_found__"):
                return []
            if isinstance(data, dict):
                if list_key is None:
                    for key, value in data.items():
                        if isinstance(value, list):
                            list_key = key
                            break
                    if list_key is None:
                        return []
                if "total_count" in data:
                    total = int(data["total_count"])
                batch = data.get(list_key, [])
            else:
                batch = data
            if not isinstance(batch, list):
                raise RuntimeError(f"unexpected page shape for {path}: {type(batch)}")
            out.extend(batch)
            if len(batch) < per_page:
                break
            if total is not None and len(out) >= total:
                break
            page += 1
            if page > 1000:
                raise RuntimeError(f"pagination too deep for {path}")
        return out

    def download(self, url: str, dest: Path, label: str = "") -> dict[str, Any]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and dest.is_file() and dest.stat().st_size > 0:
            return {
                "url": url,
                "path": str(dest),
                "status": "cached",
                "size": dest.stat().st_size,
                "sha256": sha256_file(dest),
                "label": label,
                "downloaded_at": now_iso(),
            }

        tmp = dest.with_name(dest.name + ".part")
        if tmp.exists():
            tmp.unlink()
        cmd = [
            "curl", "-fL", "--retry", "4", "--retry-delay", "2",
            "--connect-timeout", "20", "--max-time", "1800",
            "-A", "Xihuan520-mirror-automation/1.0",
        ]
        if self.token:
            cmd += ["-H", f"Authorization: Bearer {self.token}"]
        cmd += ["-o", str(tmp), url]
        p = subprocess.run(cmd, text=True, capture_output=True)
        if p.returncode != 0:
            error = (p.stderr or p.stdout).strip()[-1000:]
            if tmp.exists() and tmp.stat().st_size > 0:
                failed = dest.with_name(dest.name + f".failed-{int(time.time())}")
                tmp.rename(failed)
                partial = str(failed)
                partial_size = failed.stat().st_size
            else:
                partial = None
                partial_size = 0
            return {
                "url": url,
                "path": str(dest),
                "status": "failed",
                "error": error,
                "partial_path": partial,
                "partial_size": partial_size,
                "label": label,
                "downloaded_at": now_iso(),
            }
        tmp.rename(dest)
        return {
            "url": url,
            "path": str(dest),
            "status": "downloaded",
            "size": dest.stat().st_size,
            "sha256": sha256_file(dest),
            "label": label,
            "downloaded_at": now_iso(),
        }


def save_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    urls = []
    for match in ATTACHMENT_RE.findall(text):
        url = match.rstrip(TRAILING_PUNCT)
        # Markdown image syntax often leaves a closing parenthesis; regex handles common cases.
        url = url.replace("\\)", ")")
        if url.startswith("http"):
            urls.append(url)
    return sorted(set(urls))


def is_attachment_url(url: str, repo: str) -> bool:
    host = re.sub(r"^https?://", "", url).split("/", 1)[0].lower()
    path = url.split("/", 3)[-1] if "://" in url else url
    if host in {"user-images.githubusercontent.com", "private-user-images.githubusercontent.com"}:
        return True
    if host == "github.com" and (
        "/user-attachments/assets/" in url
        or f"/{repo}/assets/" in url
        or f"/{repo}/releases/download/" in url
    ):
        return True
    if host == "objects.githubusercontent.com" and ("?" in url or path.endswith(IMAGE_EXT)):
        return True
    return False


def scan_text_files(root: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    skip_dirs = {".git", "node_modules", ".venv", "__pycache__"}
    for path in root.rglob("*"):
        if not path.is_file() or any(part in skip_dirs for part in path.parts):
            continue
        if path.stat().st_size > 5 * 1024 * 1024:
            continue
        if path.suffix.lower() not in {
            ".md", ".txt", ".go", ".py", ".js", ".ts", ".json", ".yaml", ".yml",
            ".sh", ".sql", ".html", ".css", ".csv", ".toml", ".mod", ".sum",
        }:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        urls = extract_urls(text)
        if urls:
            findings.append({"file": str(path.relative_to(root)), "urls": urls})
    return findings


def git_text(cwd: Path, args: list[str]) -> str:
    return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()


def collect(args: argparse.Namespace) -> int:
    up = args.up
    owner, repo = up.split("/", 1)
    run_dir = Path(args.dir)
    work = Path(args.work)
    mirror = work / "mirror"
    meta_dir = mirror / "metadata"
    issue_dir = mirror / "issues"
    pr_dir = mirror / "pulls"
    comment_dir = mirror / "comments"
    release_dir = mirror / "releases"
    action_dir = mirror / "actions"
    attach_dir = mirror / "attachments"
    for d in [meta_dir, issue_dir, pr_dir, comment_dir, release_dir, action_dir, attach_dir]:
        d.mkdir(parents=True, exist_ok=True)

    gh = GitHub(up)
    errors: list[dict[str, str]] = []
    attachments: list[dict[str, Any]] = []
    external_links: list[dict[str, Any]] = []

    def stage(name: str, fn: Any) -> Any:
        try:
            return fn()
        except Exception as e:
            errors.append({"stage": name, "error": str(e)})
            print(f"[WARN] {name} failed: {e}", file=sys.stderr)
            return None

    print(f"[collect] repo={up}")
    repo_info = stage("repo", lambda: gh.api(f"repos/{up}"))
    save_json(meta_dir / "repo.json", repo_info or {"__error__": "repo metadata unavailable"})
    parent = (repo_info or {}).get("parent") if isinstance(repo_info, dict) else None
    if parent:
        save_json(meta_dir / "parent.json", parent)

    commits = stage("commits", lambda: gh.paginate(f"repos/{up}/commits")) or []
    save_json(meta_dir / "commits.json", commits)
    (meta_dir / "commit-details").mkdir(exist_ok=True)
    for c in commits:
        sha = c.get("sha")
        if not sha:
            continue
        detail = stage(f"commit:{sha[:12]}", lambda sha=sha: gh.api(f"repos/{up}/commits/{sha}"))
        if detail is not None:
            save_json(meta_dir / "commit-details" / f"{sha}.json", detail)

    simple_lists = {
        "branches.json": f"repos/{up}/branches",
        "tags.json": f"repos/{up}/tags",
        "labels.json": f"repos/{up}/labels",
        "milestones.json": f"repos/{up}/milestones?state=all",
        "contributors.json": f"repos/{up}/contributors?per_page=100",
        "languages.json": f"repos/{up}/languages",
        "topics.json": f"repos/{up}/topics",
    }
    counts: dict[str, int] = {"commits": len(commits)}
    for filename, path in simple_lists.items():
        value = stage(filename, lambda p=path: gh.paginate(p))
        if value is None:
            value = []
        save_json(meta_dir / filename, value)
        if isinstance(value, list):
            counts[filename.replace(".json", "")] = len(value)

    releases = stage("releases", lambda: gh.paginate(f"repos/{up}/releases?per_page=100")) or []
    save_json(meta_dir / "releases.json", releases)
    for rel in releases:
        rid = rel.get("id")
        tag = safe_name(rel.get("tag_name") or str(rid), f"release-{rid}")
        rdir = release_dir / tag
        rdir.mkdir(parents=True, exist_ok=True)
        save_json(rdir / "release.json", rel)
        for asset in rel.get("assets", []) or []:
            url = asset.get("browser_download_url")
            if not url:
                continue
            dest = rdir / "assets" / f"{asset.get('id', 'asset')}-{safe_name(asset.get('name', 'asset'))}"
            result = gh.download(url, dest, f"release:{tag}:{asset.get('name')}")
            attachments.append(result)

    issues = stage("issues", lambda: gh.paginate(f"repos/{up}/issues?state=all&per_page=100"))
    if issues is None:
        issues = []
    save_json(meta_dir / "issues-index.json", issues)

    for item in issues:
        number = item.get("number")
        if number is None:
            continue
        is_pr = "pull_request" in item
        target_dir = pr_dir if is_pr else issue_dir
        prefix = "pr" if is_pr else "issue"
        detail = stage(f"{prefix}-{number}", lambda n=number: gh.api(f"repos/{up}/issues/{n}"))
        if detail is not None:
            save_json(target_dir / f"{number:04d}-{prefix}.json", detail)

        comments = stage(f"comments-{number}", lambda n=number: gh.paginate(f"repos/{up}/issues/{n}/comments")) or []
        save_json(comment_dir / f"{number:04d}-issue-comments.json", comments)

        timeline = stage(f"timeline-{number}", lambda n=number: gh.api(
            f"repos/{up}/issues/{n}/timeline", allow_404=True
        ))
        if timeline is not None and not (isinstance(timeline, dict) and timeline.get("__not_found__")):
            save_json(comment_dir / f"{number:04d}-timeline.json", timeline)

        if is_pr:
            pr = stage(f"pr-detail-{number}", lambda n=number: gh.api(f"repos/{up}/pulls/{n}"))
            if pr is not None:
                save_json(pr_dir / f"{number:04d}-pr-full.json", pr)
            reviews = stage(f"reviews-{number}", lambda n=number: gh.paginate(f"repos/{up}/pulls/{n}/reviews")) or []
            save_json(comment_dir / f"{number:04d}-reviews.json", reviews)
            review_comments = stage(
                f"review-comments-{number}",
                lambda n=number: gh.paginate(f"repos/{up}/pulls/{n}/comments"),
            ) or []
            save_json(comment_dir / f"{number:04d}-review-comments.json", review_comments)
            for review in reviews:
                for c in review.get("comments", []) or []:
                    urls = extract_urls(c.get("body", ""))
                    for url in urls:
                        if is_attachment_url(url, up):
                            dest = attach_dir / f"pr-{number:04d}" / safe_name(Path(url.split('?')[0]).name or "image")
                            attachments.append(gh.download(url, dest, f"pr-review:{number}"))

        bodies = []
        if isinstance(detail, dict):
            bodies.append((f"{prefix}-{number}-body", detail.get("body", "")))
        for c in comments:
            bodies.append((f"{prefix}-{number}-comment-{c.get('id', 'x')}", c.get("body", "")))
        if is_pr:
            for c in review_comments:
                bodies.append((f"pr-{number}-review-comment-{c.get('id', 'x')}", c.get("body", "")))

        for label, body in bodies:
            for url in extract_urls(body or ""):
                if is_attachment_url(url, up):
                    filename = safe_name(Path(url.split("?")[0]).name or f"{label}.bin")
                    dest = attach_dir / f"{prefix}-{number:04d}" / filename
                    attachments.append(gh.download(url, dest, label))

    # GitHub Actions metadata, job logs and artifacts (no-op when no workflows).
    workflows = stage("workflows", lambda: gh.paginate(f"repos/{up}/actions/workflows")) or []
    save_json(action_dir / "workflows.json", workflows)
    runs = stage("actions-runs", lambda: gh.paginate(f"repos/{up}/actions/runs?per_page=100")) or []
    save_json(action_dir / "runs.json", runs)
    (action_dir / "runs").mkdir(exist_ok=True)
    for run in runs:
        rid = run.get("id")
        if rid is None:
            continue
        rdir = action_dir / "runs" / str(rid)
        rdir.mkdir(exist_ok=True)
        save_json(rdir / "run.json", run)
        jobs = stage(f"jobs-{rid}", lambda rid=rid: gh.paginate(f"repos/{up}/actions/runs/{rid}/jobs")) or []
        save_json(rdir / "jobs.json", jobs)
        for job in jobs:
            jid = job.get("id")
            if jid:
                log = gh.api(f"repos/{up}/actions/jobs/{jid}/logs", allow_404=True)
                if isinstance(log, str) and not log.startswith("HTTP 404"):
                    (rdir / f"job-{jid}.log").write_text(log, encoding="utf-8")
        artifacts = stage(f"artifacts-{rid}", lambda rid=rid: gh.paginate(f"repos/{up}/actions/runs/{rid}/artifacts")) or []
        for artifact in artifacts:
            aid = artifact.get("id")
            if not aid:
                continue
            dest = rdir / "artifacts" / safe_name(artifact.get("name") or str(aid))
            attachments.append(gh.download(
                f"https://api.github.com/repos/{up}/actions/artifacts/{aid}/zip",
                dest.with_suffix(dest.suffix + ".zip"),
                f"actions-artifact:{rid}:{artifact.get('name')}",
            ))

    external_links = stage("external-links", lambda: scan_text_files(work)) or []
    save_json(meta_dir / "external-links.json", external_links)

    # Deduplicate attachment results by URL and preserve all attempts.
    dedup: dict[str, dict[str, Any]] = {}
    for item in attachments:
        url = item.get("url", "")
        old = dedup.get(url)
        if old is None or (item.get("status") == "downloaded" and old.get("status") == "failed"):
            dedup[url] = item
    attachments = sorted(dedup.values(), key=lambda x: (x.get("label", ""), x.get("url", "")))
    save_json(mirror / "attachments-manifest.json", attachments)

    counts.update({
        "issues": sum(1 for x in issues if "pull_request" not in x),
        "pull_requests": sum(1 for x in issues if "pull_request" in x),
        "releases": len(releases),
        "attachments": len(attachments),
        "attachments_downloaded": sum(x.get("status") in {"downloaded", "cached"} for x in attachments),
        "attachments_failed": sum(x.get("status") == "failed" for x in attachments),
        "attachments_bytes": sum(x.get("size", 0) for x in attachments if x.get("status") in {"downloaded", "cached"}),
        "external_link_files": len(external_links),
    })

    summary = {
        "collected_at": now_iso(),
        "upstream": up,
        "target": args.tgt,
        "default_branch": (repo_info or {}).get("default_branch"),
        "counts": counts,
        "errors": errors,
        "attachments": attachments,
        "external_links": external_links,
    }
    save_json(mirror / "metadata-summary.json", summary)
    print(f"[collect] counts={json.dumps(counts, ensure_ascii=False)} errors={len(errors)}")
    if errors:
        print(json.dumps(errors, ensure_ascii=False, indent=2), file=sys.stderr)
    return 0


def generate_docs(args: argparse.Namespace) -> int:
    work = Path(args.work)
    mirror = work / "mirror"
    summary_path = mirror / "metadata-summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
    counts = summary.get("counts", {})
    external_path = Path(args.external_data) if args.external_data else None
    external = json.loads(external_path.read_text(encoding="utf-8")) if external_path and external_path.exists() else None

    def git(args_list: list[str]) -> str:
        try:
            return git_text(work, args_list)
        except Exception as e:
            return f"unavailable: {e}"

    branch = git(["rev-parse", "--abbrev-ref", "HEAD"])
    head = git(["rev-parse", "HEAD"])
    upstream_head = git(["rev-parse", "origin/" + branch]) if branch not in {"unavailable", ""} else ""
    commit_count = git(["rev-list", "--count", "HEAD"])
    submodules = git(["submodule", "status", "--recursive"]) or ""
    remotes = git(["remote", "-v"])

    archive_lines = []
    archive_dir = Path(args.archive_dir) if args.archive_dir else None
    if archive_dir and archive_dir.exists():
        for p in sorted(archive_dir.iterdir()):
            if p.is_file():
                archive_lines.append(f"- `{p.name}` — {p.stat().st_size:,} bytes")

    ext_rows = []
    if external:
        for item in external.get("attempts", []):
            ext_rows.append(
                f"| `{item.get('url','')}` | {item.get('status','')} | "
                f"{item.get('size',0):,} | {item.get('error','') or item.get('path','')} |"
            )

    md = f"""# iploc 完整镜像与离线归档

- 上游：<https://github.com/{args.up}>
- 目标：<https://github.com/{args.tgt}>
- 镜像生成时间（UTC）：{now_iso()}
- 当前分支：`{branch}`
- 当前提交：`{head}`
- 上游分支提交：`{upstream_head}`
- 提交总数：{commit_count}
- 许可证：BSD-3-Clause（以上游 `LICENSE` 为准）

## 镜像范围

本仓库保留上游 Git 提交历史、分支、标签、PR 引用映射、Issue/PR 元数据、评论、评审、Release 元数据、Actions 元数据、附件清单与校验信息。

统计：

| 项目 | 数量 |
|---|---:|
| 提交 | {counts.get('commits', commit_count)} |
| 分支 | {counts.get('branches', 0)} |
| 标签 | {counts.get('tags', 0)} |
| Issue（不含 PR） | {counts.get('issues', 0)} |
| PR | {counts.get('pull_requests', 0)} |
| Release | {counts.get('releases', 0)} |
| 附件 URL | {counts.get('attachments', 0)} |
| 成功获取附件 | {counts.get('attachments_downloaded', 0)} |
| 附件失败 | {counts.get('attachments_failed', 0)} |
| 外部链接文件 | {counts.get('external_link_files', 0)} |

> 上游仓库当前关闭 Issues（`has_issues=false`），因此没有可迁移的 Issue 讨论；如未来开启或存在历史 PR，脚本会归档到 `mirror/issues/`、`mirror/pulls/` 和 `mirror/comments/`。

## Git 引用说明

- 普通分支和标签按非强制更新推送；若远端出现分叉，旧 SHA 会另存为 `mirror-preserve/` 分支，不删除、不覆盖。
- GitHub 不允许直接推送 `refs/pull/*`，脚本将 PR head 映射为 `pr/<编号>`，merge 引用映射为 `pr/<编号>-merge`。
- 本地裸仓库同时保存原始 `refs/pull/*` 引用，并生成 `git bundle`。
- 若存在 Git 子模块，会递归初始化并在 `mirror/submodule-status.txt` 记录固定版本。

## 外部 IP 数据库（qqwry.dat）

上游 README 明确说明：仓库不再附带 `qqwry.dat`，可通过 `iploc-fetch` 从纯真官网获取；该数据的版权与再分发限制以上游说明和纯真官网条款为准。

本次自动化尝试记录：

{chr(10).join(ext_rows) if ext_rows else '- 未执行外部数据库获取，或没有可展示的尝试结果。'}

即使获取成功，默认也不把该数据提交到 Git 或上传为公开 Release 附件；只在本地 `assets/external/` 保存并生成 SHA-256。需要再分发时，应先确认纯真授权范围。可复跑脚本：`scripts/fetch-qqwry.sh`。

## 离线归档文件

{chr(10).join(archive_lines) if archive_lines else '- 归档包将在生成后由发布流程上传到 GitHub Release。'}

## 目录结构

```text
mirror/
├── metadata/                 # 仓库、提交、分支、标签、Release、Actions 等原始 JSON
├── issues/                   # Issue 详情
├── pulls/                    # PR 详情
├── comments/                 # Issue/PR 评论、评审、时间线
├── releases/                 # Release 详情及附件
├── actions/                  # Actions 工作流、运行、日志和制品
├── attachments/              # 从评论、Release、Actions 下载的附件
├── attachments-manifest.json # 所有附件 URL、状态、大小和 SHA-256
├── external-links.json       # 源码和文档中发现的外部链接
└── metadata-summary.json     # 汇总统计和采集错误
```

## 校验

- `SHA256SUMS.txt`：归档文件校验和。
- `SHA256SUMS-FINAL.txt`：包含最终校验文件自身之外的完整清单。
- `bundle-verify.log`：`git bundle verify` 结果。
- `git-fsck.log`：裸仓库 `git fsck --full` 结果。
- `checksum-verify.log`：`sha256sum -c` 结果。
- `RELEASE-VERIFY.json`：远端引用、Bundle、fsck、校验和与 Release 资产核对结果。

## 复跑

```bash
bash scripts/iploc-full-mirror.sh
```

脚本幂等设计：已存在的本地克隆和成功附件会复用；远端分支采用快进或保留分叉引用，不执行 `force push`、`git push --delete`、Release 资产删除或历史重写。
"""
    (work / "MIRROR.md").write_text(md, encoding="utf-8")
    (mirror / "submodule-status.txt").write_text(submodules + "\n", encoding="utf-8")
    (mirror / "remote-v.txt").write_text(remotes + "\n", encoding="utf-8")
    print(f"[docs] wrote {work / 'MIRROR.md'}")
    return 0


def verify(args: argparse.Namespace) -> int:
    def is_ancestor(source_sha: str, target_sha: str) -> bool:
        if source_sha == target_sha:
            return True
        if not args.git_dir:
            return False
        p = subprocess.run(
            ["git", "--git-dir", args.git_dir, "merge-base", "--is-ancestor", source_sha, target_sha],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return p.returncode == 0

    report = {
        "verified_at": now_iso(),
        "upstream": args.up,
        "target": args.target,
        "branch": args.branch,
        "commit": args.commit,
        "tag": args.tag,
        "bundle_rc": args.bundle_rc,
        "fsck_rc": args.fsck_rc,
        "checksum_rc": args.checksum_rc,
        "remote_ref_count": None,
        "local_ref_count": None,
        "remote_refs_match": False,
        "release_assets": [],
        "errors": [],
    }

    def parse_refs(path: Path) -> dict[str, str]:
        if not path.exists():
            return {}
        result = {}
        for line in path.read_text().splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[1].startswith("refs/"):
                result[parts[1]] = parts[0]
        return result

    target_refs = parse_refs(Path(args.remote_refs))
    source_refs = parse_refs(Path(args.local_refs))
    report["remote_ref_count"] = len(target_refs)
    report["local_ref_count"] = len(source_refs)

    # The target intentionally contains PR-mapped branches, mirror-preserve
    # branches and generated mirror tags.  The completeness requirement is that
    # every upstream head/tag SHA is present in the target.
    missing = []
    non_ancestors = []
    for ref, sha in source_refs.items():
        target_sha = target_refs.get(ref)
        if target_sha is None:
            missing.append({"ref": ref, "source_sha": sha, "target_sha": None})
        elif not is_ancestor(sha, target_sha):
            non_ancestors.append({"ref": ref, "source_sha": sha, "target_sha": target_sha})
    report["missing_upstream_refs"] = missing
    report["upstream_refs_not_ancestors"] = non_ancestors
    report["target_extra_refs"] = sorted(set(target_refs) - set(source_refs))
    report["remote_refs_complete"] = not missing and not non_ancestors
    report["remote_refs_match"] = report["remote_refs_complete"]
    if missing:
        report["errors"].append(f"{len(missing)} upstream refs missing in target")
    if non_ancestors:
        report["errors"].append(f"{len(non_ancestors)} upstream refs are not ancestors of target")

    release_json = Path(args.release_json)
    if release_json.exists():
        rel = json.loads(release_json.read_text(encoding="utf-8"))
        report["release_url"] = rel.get("url") or rel.get("html_url")
        report["release_assets"] = [
            {"name": a.get("name"), "size": a.get("size"), "download_count": a.get("download_count")}
            for a in rel.get("assets", [])
        ]

    for name, rc in [("bundle", args.bundle_rc), ("fsck", args.fsck_rc), ("checksum", args.checksum_rc)]:
        if rc not in (0, None):
            report["errors"].append(f"{name}_failed_rc={rc}")

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    save_json(out, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not report["errors"] else 2


def main() -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("collect")
    c.add_argument("--up", required=True)
    c.add_argument("--tgt", required=True)
    c.add_argument("--dir", required=True)
    c.add_argument("--work", required=True)
    c.set_defaults(func=collect)

    d = sub.add_parser("docs")
    d.add_argument("--up", required=True)
    d.add_argument("--tgt", required=True)
    d.add_argument("--work", required=True)
    d.add_argument("--archive-dir")
    d.add_argument("--external-data")
    d.set_defaults(func=generate_docs)

    v = sub.add_parser("verify")
    v.add_argument("--up", required=True)
    v.add_argument("--target", required=True)
    v.add_argument("--branch", required=True)
    v.add_argument("--commit", required=True)
    v.add_argument("--tag", required=True)
    v.add_argument("--remote-refs", required=True)
    v.add_argument("--local-refs", required=True)
    v.add_argument("--git-dir")
    v.add_argument("--release-json", required=True)
    v.add_argument("--output", required=True)
    v.add_argument("--bundle-rc", type=int, default=0)
    v.add_argument("--fsck-rc", type=int, default=0)
    v.add_argument("--checksum-rc", type=int, default=0)
    v.set_defaults(func=verify)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
