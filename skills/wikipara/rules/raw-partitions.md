applies_to: `<W>/raw/**`、`<W>/wiki/**`、`<W>/AGENTS.md`、`<W>/index.md`
normative: MUST

# 分区、归位与结构变更

## 合规库最小形态（规格 §3，口径 C）

缺任何一项就**前置拒绝（退出码 2、零写入）**，不做猜测性回退：

- `AGENTS.md` 薄标记，含机读版本声明行（供 `upgrade --repair` 维护，手改即作废）；
- 根 `index.md`；
- `raw/` 七个默认分区：`inbox`、`notes`、`projects`、`archive`、`assets`、`secret`、
  `AIHome`，各带 `index.md`；`AIHome/` 下 `Roles/`、`Cron-Tasks/` 各带 `index.md`；
- `wiki/` 只做兼容转向与导航，**不承载第二份知识正文**，也不写维护日志。

`raw/secret/index.md` 是**可选文件**：存在则纳入检查，缺失不判不合规、不计入清单差异、
不要求任何升级去创建它。

## 具名路径黑名单（可机检，不是「看到多余目录就报」）

禁止出现在库里：`system/`、`docs/rules/`、库根 `scripts/`、库根 `runs/`、
`maintenance-log.md`、`acceptance-*.md`、`raw/**/schema/`、`raw/**/templates/`、
`raw/**/scripts/`。**`.agents/skills/**` 整棵子树豁免**（社区 skill 与 wikipara 副本都允许，
带 `references/`、`scripts/` 也不判违规，且不参与合规判定与 digest）；
项目自有的主题目录（如 `raw/notes/Learning/`）不检、不算差异、升级不得删除。

## 归位与生命周期

`inbox`（暂存）→ `notes` / `projects` / `assets` / `AIHome`（长期）→ `archive`（完结）。
**归位 = 移动 = 改写**：属于 `blocking`，只能由库所有者审批后执行，
绝不在 auto-apply 里发生。全库类 report-only 候选（inbox 滞留 > 7 天、
contested / `status: stale` / `confidence: low`、`wiki/` 未登记页）不受 `--path` 收窄，
输出恒标 `scope: whole-vault`。

## 目录结构变更只能走 upgrade（规格 §5/§15）

- 结构变更**永不属于 auto-apply**；`apply` 遇到版本不一致只拒绝、提示先 `upgrade`。
- 三个形态，写边界固定：
  - `--check`：只读。库内零写入，只写库外影响清单
    `<ER>/<vid>/<head_before>/upgrade-impact-<impact_hash>.json`；有无变更都返回 0。
  - `--approve <令牌>`：只做清单列出的变更（建目录、补 `index.md`、重写 `AGENTS.md`
    声明、换代副本），外加必要的索引重建。
  - `--repair <令牌>`：只重写声明 + 换代副本，**不动目录结构**；令牌若配了含目录变更的
    影响清单，一律拒绝（2）并提示改走 `--approve`。
- `upgrade` 必须从**权威源**执行；`--check` / `--repair` 在副本被篡改时仍要能跑（修复通道）。

## 令牌：执行者不得自签（S8 收口，从 `rules/README.md` 迁来）

- `<ER>/<vid>/upgrade-approval-<from>-to-<to>.json` 与 `upgrade-revocations.json`
  **只能由库所有者（协调者可代记）写**。skill 只读它们；CLI 与 `lib/upgrade.py`
  不提供任何 mint / issue / sign 能力——这不是「暂未实现」，而是规格 §15.1/§15.5 的硬要求
  （`test_token.NoSelfMinting` 钉住）。
- 令牌必须在 `<W>` 外；撤销是单向降权（`valid → revoked`，不可恢复），
  撤销记录 append-only。
- 校验顺序：存在与可解析 → `status=valid` → 未被撤销 → `from` 对上（`--repair` 且声明
  不可解析时按 B7 降级链取副本版本，副本也不可用则跳过 `from`）→ `to` 等于权威版 →
  `impact_hash` 与当前清单重算值相等 → 未过期。时间一律解析后比较，**禁止字符串比较**。
- 挂起态（连续 3 次 failed）下 `upgrade` 返回 4；存在阻断型内容写入请求时返回 2；
  仅登记型（含 `raw/secret/` 候选）**永不阻断** `upgrade` 与 auto-apply。


spec_refs: 规格 §3、§5、§6、§15.1–§15.6；技术方案 §10.2、§10.6
