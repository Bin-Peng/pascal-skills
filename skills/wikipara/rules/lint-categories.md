applies_to: `<W>/**/*.md`，随包 `scripts/lint_content.py`
normative: MUST

# lint 类别与严重级别

**类别集合以随包 `lint_content.py` 的实际输出为准**（规格 §5：不写死数量与清单）。
唯一真源是模块里的 `CATEGORY_REGISTRY`；本文件只解释语义，不复制清单——
复制就会出现第二份真相（历史上这个坑被点名过）。

```bash
python3 scripts/lint_content.py --vault <W> --json | python3 -m json.tool
```

顶层三键形状冻结：`errors`(int)、`warnings`(int)、`findings`(数组)；
`categories` / `findings_count` 是附加键，消费方不得依赖它们替代前三键。
`findings_count = len(findings)`，从同一份输出派生，**不得重跑凑数**（规格 §8.1）。

## 两条不变式（MUST）

1. **`hash` 类必须是 ERROR 且是关停来源**。判定不看类别名字面，看注册表标记：
   `severity == ERROR` 且 `CATEGORY_REGISTRY[cat]["kill_condition"] is True` →
   `Aborted`，退出码 3，`outcome: aborted-kill-condition`，写记录 + 日志 + 提交证据根，
   且必须在建证据根**之后**（规格 §8.4 不变式：3 必已建 ER、4 不建 ER）。
   基线里没有 hash ERROR ⇒ 库状态可疑，`verify` 会判回归。
2. **WARN 走棘轮**：新增 WARN 只记录、不阻塞（规格 §8.1）。回归判定只认
   新增 ERROR 与新增 missing/stale。

## 未知类别（O4）

findings 里出现注册表外的 `category`：**不 KeyError、不静默放过、也不误关停**。
ERROR 级 → 记进 `unknown_categories`，本次运行判 `failed`（退出码 1）；
WARN/INFO 级只记录。发布门另有一条断言「lint 实际输出的类别集 ⊆ 注册表」，
防的是工具回退或输出漂移悄悄混进验收。

## 知识层与 `wiki/` 的分工（R9 定案）

- 参与知识页类检查（frontmatter 契约、长度、无入链、重合等）的根目录 =
  `default-manifest.json.knowledge_roots`，定案为 `raw/notes` + `raw/projects`。
  可用 `--roots` 临时覆盖，但**报告口径以 manifest 为准**。
- `wiki/` **不再当知识层**：它只做导航一致性（`wiki-nav` 类别）——兼容转向页的
  目标是否存在、页面是否登记进 `wiki/index.md`、是否孤儿转向页。
  一页 `wiki/` 页再长也不因长度或重合度被判（它不该承载正文；承载正文本身是
  分区规则里的事，见 `raw-partitions.md`）。

## 归属判定

lint 报的是**现状**，不是「谁改坏了」。要定位改动来源，用库的 git 历史
（`git -C <W> log -p -- <path>`）与库外记录里的 `head_before` 对比，
不要指望 lint 输出作者。


spec_refs: 规格 §5、§6、§8.1、§8.4；技术方案 §8.1、§8.2
