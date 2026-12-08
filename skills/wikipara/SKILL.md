---
name: wikipara
description: "Use when filing or maintaining WikiPARA documents."
version: 1.1.0
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [wiki, para, knowledge-base, markdown, notes]
    related_skills: [obsidian]
  requires:
    - 目标库根的 AGENTS.md        # 规则入口，缺失就停，不要凭本 skill 推断
    - 目标库 system/scripts/      # lint_content.py、update_indexes.py（--check）
  mirror: https://github.com/Bin-Peng/parawiki/blob/main/skills/wikipara/SKILL.md
---

> **同源说明**：本文件与 [parawiki](https://github.com/Bin-Peng/parawiki) 仓库的 `skills/wikipara/SKILL.md` 是同一份 skill。改动先提到 parawiki（那里是权威，配 `bootstrap/` 与 `system/` 一起发布），再同步一份到这里。本仓库只做版本备份与集中索引。

# WikiPARA

WikiPARA is the user's replacement for the former `llm-wiki` workflow. It maintains an interlinked Markdown knowledge base using PARA-style source placement plus local page-type conventions.

## Authoritative rules: target `AGENTS.md`

The target Wiki root must be **set explicitly** — there is no built-in default:

1. Use the path the user names in the request, if any.
2. Otherwise use `WIKI_PATH`.
3. If neither exists, stop and ask the user for the target root. Do not guess, and do not fall back to `$HOME/wiki`, `$HOME/Documents/Workspace/wiki`, or any other remembered path — a wrong root means writing into the wrong repository.

`WIKI_PATH` identifies the repository/vault root, not the `wiki/` knowledge subdirectory. Durable knowledge pages normally live under `<WIKI_ROOT>/wiki/`.

Before any write, ingest, query filing, migration, archive, or lint operation:

1. Read `<WIKI_ROOT>/AGENTS.md`. This is the authoritative document-maintenance rule file for that Wiki.
2. Read `<WIKI_ROOT>/index.md`, `<WIKI_ROOT>/wiki/index.md`, and the tail of `<WIKI_ROOT>/wiki/log.md`.
3. Follow `AGENTS.md` links into `system/` for detailed rules.
4. Search the target tree for existing pages before creating or updating anything.

When the user says “write to the Wiki” without a more specific path, write durable knowledge pages under `<WIKI_ROOT>/wiki/`; do not write loose pages at the repository root. Source material belongs under `<WIKI_ROOT>/raw/`, rules and workflows under `<WIKI_ROOT>/system/`, and root/index/log changes are made only when required by `AGENTS.md`.

Do **not** silently use `SCHEMA.md` as the rule source. Read it only when `<WIKI_ROOT>/AGENTS.md` explicitly points to it as a local format reference or the user asks for a historical comparison. If `<WIKI_ROOT>/AGENTS.md` is missing, stop before writing and report that the target Wiki has no active rule file.

`AGENTS.md` may define local layout, frontmatter, naming, source-integrity, indexing, archive, approval, and lint rules. Follow it over this skill whenever they differ.

## Scope and path safety

- `WIKI_PATH` is the WikiPARA repository/vault root; it must be set explicitly (by the user's request or the environment) and may be a symlink.
- `<WIKI_ROOT>/wiki/` is the default durable-knowledge destination when the user says “write to Wiki”.
- `OBSIDIAN_VAULT_PATH` is a separate variable; in the current setup it resolves to the same real directory, but path roles remain distinct.
- Confirm the resolved target path before writing and preserve the symlink rather than replacing it with a directory.
- Preserve the target's existing directory and frontmatter conventions; do not impose this skill's examples over `AGENTS.md`.

## When to use

Use this skill when the user asks to put a document into the Wiki, ingest a source, query or maintain the knowledge base, create/update a knowledge page, or lint/audit/archive Wiki content. Do not use it for an Obsidian-note-only edit unless the user explicitly names the Obsidian vault.

## Core model

Keep sources, knowledge, process records, and rules separate according to the target `AGENTS.md`. PARA placement organizes sources; page types and links organize knowledge. Do not duplicate the same conclusion across multiple pages without a canonical owner and explicit links.

## Ingest workflow

1. Resolve `WIKI_ROOT` and read `AGENTS.md`, the root `index.md`, `<WIKI_ROOT>/wiki/index.md`, and recent `<WIKI_ROOT>/wiki/log.md`.
2. Search existing pages, entities, topics, projects, and sources, especially under `<WIKI_ROOT>/wiki/`.
3. Capture or locate the raw source under `<WIKI_ROOT>/raw/` using the target rules; do not rewrite raw evidence into a conclusion page.
4. Update an existing canonical page or create a new page under `<WIKI_ROOT>/wiki/` only when the target thresholds allow it.
5. Preserve dates, provenance, confidence, contradictions, and source links required by `AGENTS.md`.
6. Update target navigation/index files and append the required log entry.
7. Run the target Wiki's documented checks and report their real output.
8. Report every file created, updated, moved, or deliberately left unchanged.

For web research, use grounded citations and preserve source fidelity. Never claim a source was fully read when retrieval returned only a truncated window.

## Query workflow

Read the target index and relevant knowledge pages first; search the tree when needed; distinguish facts, interpretations, assumptions, contradictions, and open questions; cite pages used; file only durable answers permitted by `AGENTS.md`; then update navigation and logs.

## Update and archive workflow

Prefer updating a canonical page over creating duplicates. Never silently overwrite conflicts. Before moving/deleting sources, follow the target approval rule. Use the target's documented archive/supersession mechanism; do not assume `_archive/` or deletion is correct. For historical absorption, distinguish rewrite, merge, reject, pending, and verbatim-copy paths and require the target's explicit rules for verbatim copies.

## Lint and verification

Use the target Wiki's own lint and index commands from `AGENTS.md`. Do not run a copied script against the wrong tree and report its numbers as the target's health. Verify target path, source/knowledge placement, frontmatter, links, index coverage, contradictions, secrets, Git scope, and actual check output. If no lint command exists, report the gap instead of inventing a green result.

## 把库里已有的方案应用到目标库

用户说「搜一下 wiki 里是不是有 X 方案，把它应用到某个目录」时，顺序是**先核对、再动手**：

1. 定位三处载体：`wiki/topics/*.md`（方案说明页）、`raw/**`（原文或不可变快照）、
   `system/governance/decision-records.md`（已定档的决策）。
2. **逐项核对目标库是否已经实现**：分层目录、规则入口 `AGENTS.md`、`index/log/backlog`、脚本。
   方案页往往写在实施之后，答案常常是「早就落地了」——此时正确交付是对照表，不是搬文件。
3. 用库自己的检查证明现状：`python3 system/scripts/lint_content.py --quiet` 与
   `python3 system/scripts/update_indexes.py --check`。**后者必须带 `--check`**，不带就会写索引文件。
4. 只补真缺口，并按风险分档：口径/命名/schema 变更属 `system/governance/human-in-the-loop.md`
   的「需人工判断」，停下来问；补索引、补链接属可选自动动作。
5. 报告形状：已实现对照表 + 实测输出 → 缺口清单 → 收敛成**一个**待用户拍板的问题。

## 方案对应的 skill 丢失时：从 raw 快照逐字节还原

- 快照 frontmatter 里的 `sha256` 覆盖的是其后的正文（通常从快照里第二个 `---` 块开始）。
  还原：`tail -n +<skill frontmatter 起始行> <snapshot> > <dest>/SKILL.md`，再 `shasum -a 256`
  与记录值比对；**对不上就停**，不要把近似内容装进技能库。
- 安装位置走本机 SSOT：真身放 `~/.agents/skills/<name>/`，再 `ln -sfn` 到 `~/.hermes/skills/<name>`
  与 `~/.codex/skills/<name>`。别把真身直接写进 `~/.hermes/skills`——Hermes 同时挂 `external_dirs`，
  会出现两份实体。
- 别照着 `wiki/topics/*.md` 的方案散文重写 skill：那是二次创作，会静默漂移；快照才是原文。
- 装完用 `skill_view(name)` 验证：`success: true` 且 `readiness_status: available`。

## Common pitfalls

1. Skipping the target directory's `AGENTS.md` or assuming rules from another repository; read `AGENTS.md` and follow its links to the actual maintenance rules.
2. Assuming a default root path. Resolve the root from the user's request or `WIKI_PATH`; if neither is set, ask instead of writing somewhere plausible-looking.
3. Copying raw text into knowledge pages instead of writing a linked synthesis.
4. Creating duplicates without searching the target tree.
5. Treating index/log files as ordinary content instead of following local rules.
6. Changing rules during an ingest without separating the rule change.
7. Reporting configured as healthy without running checks.
8. Writing secrets into raw files, pages, logs, citations, or frontmatter.
9. **`tags` 必须写成行内列表**：`tags: [a, b]`。块状写法（`tags:` 换行再 `- a`）在本仓库会被 lint 判成「缺少字段 tags」，而旁边既有页面可能正是块状——别照着抄。新建页后先跑一次 lint，看到这条就改成行内再复跑。
10. **报 lint 结果前先分清谁改的**：跑 `git status --porcelain` 确认哪些文件是本次动的。目标仓库常留着早先的未提交/未跟踪目录，它们的 hash/frontmatter 报错与本次无关；不区分就会把别人的问题报成自己的，或者只看总数、漏掉自己引入的那条。
11. **方案页里的路径/环境假设会过期，引用前先验**：文档写着「`WIKI_PATH` 是软链」，实测可能是环境变量直指真实路径、软链并不存在。写任何路径陈述前 `ls -ld` 验一次；不复述文档当事实，也不为对齐文档去创建多余软链。
12. **口径冲突交人，schema 更名需明确授权**：`AGENTS.md` / `README.md` 的自述名与主题页结论矛盾时，先按 `system/schema/conflict-schema.md` 报冲突并请用户裁决；schema 文件名常被多处 wikilink 与索引引用，重命名属结构性变更，只有在用户明确下了这道指令后才执行，执行后必须跑 `update_indexes.py` + `lint_content.py` 并改写全部引用。

## Verification checklist

- [ ] Target Wiki path resolved and confirmed (explicit request or `WIKI_PATH`; never a guessed default).
- [ ] Target `<WIKI_ROOT>/AGENTS.md` read before any write.
- [ ] Target index and recent `<WIKI_ROOT>/wiki/log.md` read.
- [ ] Existing pages searched before creation.
- [ ] Source and knowledge layers kept separate.
- [ ] Local conventions followed.
- [ ] Target checks run or the missing check reported.
- [ ] No secrets or unrelated repository changes included.
