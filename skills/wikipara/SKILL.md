---
name: wikipara
description: "维护一个按 WikiPARA 规则建立的 Markdown 知识库（外部目标库，不是本仓库自己）。该用：已知目标库根（绝对路径），要对它做入库归位、目录索引重建、内容 lint / 断链与 frontmatter 检查、归档、审计「这个库是否合规」、或把库内已有方案应用到该库——库根明确时即可调用。不该用：普通 Obsidian/笔记编辑、目标库不是 WikiPARA 库（无 AGENTS.md 薄标记与 raw 七分区）、要改 wikipara skill 自身的规则或发布新版本（归 AI 公司演进台账）、要向外部发布或联网、拿不到显式库根只能靠猜路径。需要哪些输入：--vault <库根绝对路径> 必填（无默认、无环境变量回退）；--path <库内相对路径> 可选可重复；写操作还需 --evidence-root <库外绝对路径>。"
version: 2.0.0
author: AI Company
license: MIT
metadata:
  hermes:
    tags: [wiki, para, knowledge-base, markdown, notes, maintenance]
spec_refs: [规格 V2.7 §1.3, §4, §6, §15]
---

# WikiPARA 维护 skill

维护**外部**目标库：库由本 skill 建立或收编，规则随包发布并被 hash 锁住。
调用者是按职责路由过来的 AI agent，不是人。本文件是薄入口：只写能力、触发条件、
动作边界与规则索引，**规则正文不在此**（见 `rules/`）。

## 调用

```bash
M=<本包>/scripts/maintenance.py            # 日常维护用运行时副本 <W>/.agents/skills/wikipara
python3 "$M" plan    --vault <W> [--path <rel>]... [--evidence-root <ER>] --json
python3 "$M" apply   --vault <W> --evidence-root <ER> [--path <rel>]... [--json]
python3 "$M" verify  --vault <W> --evidence-root <ER> --run <run_id> [--json]
python3 "$M" rollback --vault <W> --evidence-root <ER> --run <run_id>
python3 "$M" install --vault <W> [--source <AUTH_PACK>] [--json]
# upgrade（含 --check / --repair）必须从权威源 pascal-skills/skills/wikipara 执行
python3 <AUTH_PACK>/scripts/maintenance.py upgrade --vault <W> --evidence-root <ER> \
        --check | --approve <令牌> | --repair --approve <令牌>
python3 <本包>/scripts/create_vault.py --vault <W>          # 建新库骨架（无 system/）
```

退出码（规格 §6 单一来源，别猜）：`0` 成功或阻断型待批；`1` 回归/回滚失败/证据不一致；
`2` 前置拒绝（**零写入**，不建证据根）；`3` 关停条件（写记录+日志）；`4` 库已挂起（零写入）。

## 动作边界（规格 §5）

- **auto-apply（唯一免审批的写入）**：目录 `index.md` 重建。`raw/secret/index.md` 除外。
- **report-only**：内容 lint 发现（类别以 `scripts/lint_content.py` 实际输出为准）、
  `wiki/` 未登记页、`raw/inbox/` 滞留 > 7 天、contested / stale / low 清单。只报告。
- **blocking（阻断型）**：改写 / 删除 / 移动 / 归档 `raw/` 内来源与正文、改 `wiki/` 页、
  删改根级 Markdown、改规则、外发联网 → `apply --intent {edit,delete,move,archive} --path P`
  表达该请求，结果是**库内零写入** + `outcome: pending-approval-only` + 给出审批归口。
  **本 skill 不代你写正文**——要写就走库所有者审批。
- **advisory（仅登记型）**：`raw/secret/**` 的路径级登记，永不阻断任何东西。
- **受控写入**：目录结构变更与版本换代只能走 `upgrade --approve <所有者令牌>`；
  `install` 只写 `<W>/.agents/skills/wikipara`（首装免令牌）。

## 边界与安全

- 目标库路径只认 `--vault`：无默认、无 `WIKI_PATH` 等环境变量回退、无记忆路径。
- 运行记录、维护日志、验收证据全在**库外**（`--evidence-root`，必须绝对路径）；
  库里不留 `runs/`、日志、验收报告、规则副本。
- `raw/secret/` 只做路径枚举：不 open、不哈希、不复制，内容不进任何输出。
- 符号链接：解析后落在 `raw/secret/**` 的一律跳过（文件与目录都算）；**目录符号链接不跟随、
  不索引**（防越界写库外，也防绕过 secret 防护）；断链的 `*.md` 只报 `broken-link` 类 finding，
  不会让 plan/apply/verify 停摆。
- 不 commit 目标库（提交权归库所有者）；不改 `AGENTS.md` 以外的声明来源。
- 零第三方依赖（Python 3.9+ 标准库）；不联网。

## 规则入口

| 主题 | 文件 |
| --- | --- |
| 目录索引与副本/锁口径 | `rules/index-rules.md` |
| 分区、归位、结构变更与令牌 | `rules/raw-partitions.md` |
| frontmatter 与来源快照 | `rules/frontmatter.md` |
| secret 处理 | `rules/secret-handling.md` |
| lint 类别与严重级别 | `rules/lint-categories.md` |
| 规格 MUST → 规则/测试映射 | `rules/COVERAGE.md` |

数据契约：`schemas/*.schema.json`；默认目录清单：`default-manifest.json`；
骨架与索引模板：`templates/`；包完整性：`skills-lock.json`。

## 安装与换代

权威源 = `pascal-skills/skills/wikipara`（版本与 hash 只在此改）。
运行时副本 = `<W>/.agents/skills/wikipara`，由 `install` 写入并置只读（444/555），
**不得本地编辑**；副本 hash 不符时 `plan` / `apply` 拒绝，`upgrade` / `--repair` /
`install` 可运行以修复。归档副本在发布时由发布岗位同步。
