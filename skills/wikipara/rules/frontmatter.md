applies_to: `<W>/raw/**` 的来源快照、`<W>/wiki/**` 的兼容页
normative: MUST（frontmatter 缺字段默认 WARN；`--strict` 下按 ERROR）

# frontmatter 最小要求

## 来源快照（`raw/` 里带来源元数据的页）

五个字段必须齐且非空：`source_path`、`source_kind`、`ingested`、`sha256`、`retention`。
只有**已经声明了其中任一字段**的页才进入来源契约检查——`raw/` 里的普通笔记、
Flomo 式短记不强行补知识页字段（规格 §4 规则束「最小要求」的含义就在这）。

`sha256` 的口径与 `lint_content.py` 完全一致，别自己发明：
**去掉 frontmatter 之后的正文**，`lstrip("\n")`，UTF-8 编码，取 sha256 小写 hex。
（`python3 scripts/lint_content.py --vault <W> --hash <相对路径>` 可直接算。）

`retention: immutable` 表示快照不可变：正文被改过就是 `hash` 类 ERROR。
这条 ERROR 是**唯一默认关停来源**（规格 §5 不变式 R9）：基线里出现它，
`apply` / `upgrade` 必须停在退出码 3（`aborted-kill-condition`），已建的证据根上
写记录 + 日志，绝不再动库内任何文件。

`retention: local-only` 用来表达「仅本机、不进来源契约」。
`raw/secret/**` **不套**本契约（哈希对凭据无意义，见 `secret-handling.md`）。

## 兼容与导航页（`wiki/`）

- `wiki/` 页只做转向与导航，字段用 `title`、`type`、`status`、`created`、`updated`、`tags`。
- `tags` **必须写成行内列表**（`tags: [a, b]`）：多行 YAML 列表会被本包的解析器
  当成缺字段（这是既有的坑，别再踩）。
- `wiki/` 不参与知识页类检查（长度、重合度、来源五字段）。知识层取自
  `default-manifest.json.knowledge_roots`，当前定案是 `raw/notes` + `raw/projects`。

## 通用

- 库里**不要**放任何 schema / 模板 / 脚本副本（`raw/**/schema|templates|scripts` 是黑名单）。
  规则与模板的入口只有一个：运行时副本 `.agents/skills/wikipara/`（受锁只读）。
- 版本声明行由工具写、不由人写：`<!-- wikipara: version=<x.y.z> installed=<YYYY-MM-DD> -->`。
  它缺失、不可解析或与库实际不符 → `plan` / `apply` 退出码 2，用
  `upgrade --repair --approve <令牌>` 修复（规格 §15.3）。


spec_refs: 规格 §3、§5、§8.1、§15.3、§10.4 Q1；技术方案 §8.2
