# iploc 完整镜像与离线归档

- 上游：<https://github.com/bufanyun/iploc>
- 目标：<https://github.com/Xihuan520/iploc>
- 镜像生成时间（UTC）：2026-12-31T17:38:27.898977+00:00
- 当前分支：`master`
- 当前提交：`2704c68364ffbf38c8b39cb45601783b3de1d3b7`
- 上游分支提交：`bda3e968a7940973e7597c1df8c2d56045c991dd`
- 提交总数：29
- 许可证：BSD-3-Clause（以上游 `LICENSE` 为准）

## 镜像范围

本仓库保留上游 Git 提交历史、分支、标签、PR 引用映射、Issue/PR 元数据、评论、评审、Release 元数据、Actions 元数据、附件清单与校验信息。

统计：

| 项目 | 数量 |
|---|---:|
| 提交 | 27 |
| 分支 | 1 |
| 标签 | 0 |
| Issue（不含 PR） | 0 |
| PR | 0 |
| Release | 0 |
| 附件 URL | 0 |
| 成功获取附件 | 0 |
| 附件失败 | 0 |
| 外部链接文件 | 43 |

> 上游仓库当前关闭 Issues（`has_issues=false`），因此没有可迁移的 Issue 讨论；如未来开启或存在历史 PR，脚本会归档到 `mirror/issues/`、`mirror/pulls/` 和 `mirror/comments/`。

## Git 引用说明

- 普通分支和标签按非强制更新推送；若远端出现分叉，旧 SHA 会另存为 `mirror-preserve/` 分支，不删除、不覆盖。
- GitHub 不允许直接推送 `refs/pull/*`，脚本将 PR head 映射为 `pr/<编号>`，merge 引用映射为 `pr/<编号>-merge`。
- 本地裸仓库同时保存原始 `refs/pull/*` 引用，并生成 `git bundle`。
- 若存在 Git 子模块，会递归初始化并在 `mirror/submodule-status.txt` 记录固定版本。

## 外部 IP 数据库（qqwry.dat）

上游 README 明确说明：仓库不再附带 `qqwry.dat`，可通过 `iploc-fetch` 从纯真官网获取；该数据的版权与再分发限制以上游说明和纯真官网条款为准。

本次自动化尝试记录：

| `http://update.cz88.net/ip/copywrite.rar` | failed | 0 | curl: (22) The requested URL returned error: 404 |

即使获取成功，默认也不把该数据提交到 Git 或上传为公开 Release 附件；只在本地 `assets/external/` 保存并生成 SHA-256。需要再分发时，应先确认纯真授权范围。可复跑脚本：`scripts/fetch-qqwry.sh`。

## 离线归档文件

- 归档包将在生成后由发布流程上传到 GitHub Release。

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
