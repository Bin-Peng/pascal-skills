# skillManage 版本说明

skillManage 的版本号、App build 号、服务端标识、Git tag 与安装包统一由
`VERSION` / `BUILD` 驱动，历史发布见 git annotated tag（`v1.1.0` 起）。

## 1.1.0 — 2026-12-23（App build 2）

这是 skillManage 首次建立版本号治理的发布；相对此前的 `1.0`（App build 1，
无 Git tag）汇总了 2026-12-21 至 2026-12-23 已合入 main 的能力：

### 阶段 1-4 能力

- **阶段 1 统一只读扫描**：新增 `skill_assets.py` 统一资产/来源模型，覆盖
  公共池、Bot 私有、项目、客户端投影、市场索引与缓存；`skill-browser.py`
  新增 `/api/assets`、`/api/sources`，页面新增「资产」「来源」页签；
  扫描保持只读、URL 脱敏、同名不自动合并。
- **阶段 2 只读适配**：MCP、Plugin、Hook、CLI 四类接入只读发现；
  `AssetAdapter` 与 `Provider` 能力矩阵可查询；凭据值不进入模型；
  Market Provider 包含 `pascal_local`、`skills.sh`、`anthropics` 与
  `harnesskit_marketplace` 占位。
- **阶段 3 统一 Marketplace**：`/api/providers`、`/api/provider/*`
  统一浏览、搜索、详情与只读更新候选；`skills.sh` / `anthropics` 复用
  既有缓存、主机白名单、重定向校验与限流降级；HarnessKit Marketplace
  未验证前保持 `unverified`，不联网、不伪造数据。
- **阶段 4 受控写入**：新增 `skill_ops.py`，统一
  `OperationPlan`/`OperationRecord`；`/api/ops/plan` 默认 dry-run，
  `/api/ops/execute` 必须显式确认并携带一次性 `confirm_token`；支持
  Skill 的 install / update / uninstall / rollback，MCP/Plugin/Hook/CLI
  与 enable/disable 明确只读/不支持。

### 界面与交互

- **资产页分栏与列宽拖拽**：左侧筛选栏（180–420px）与右侧详情栏
  （260–760px）可拖动分隔条；表头和可见资产行 6 列边界均有 10px 拖动
  手柄，表头/行同步横向滚动；布局只保存在浏览器 `localStorage`，不写
  被扫描目录。
- **翻译状态区**：Skill 详情集成「自动翻译 / 翻译补充」及本机 Provider
  状态（`/api/translation/status`、`/api/translation`）；语言包未安装时
  明确显示不可用与重试入口，不覆盖原文、不伪造译文。
- **深浅色主题**：支持 `auto / light / dark` 手动切换，`--export` 静态快照
  同样可用。
- **受控写入 UI**：资产页提供安装预览表单、Skill 更新/卸载预览与操作
  记录回滚入口；只有预览确认后才调用写端点，静态快照与无 token 页面禁用
  写按钮。

### 备份、回滚与测试

- **写入回滚**：安装/更新/卸载/回滚前自动归档至
  `~/orca-archives/skill-installs/<timestamp>-<name>/`，保存 `backup/`、
  `manifest.json` 与脱敏操作记录；写入采用同父临时目录 + 原子 rename，
  落盘后校验 `tree_hash`，失败或回滚时再备份当前状态并恢复旧树。
- **版本治理**：新增 `VERSION`（semver `1.1.0`）、`BUILD`（单调递增
  App build `2`）与 `scripts/skill_version.py`；`build.sh` 从版本源注入
  `Info.plist`；`skill-browser.py` 的 HTTP `Server` 头、`/api/version`、
  `/api/health` 与 `skill_market.py` User-Agent 均读取同一版本源。
- **自动校验**：新增 `scripts/verify-version.sh` 与
  `scripts/tests/test_version.py`，检查版本/构建号格式、模板占位符、
  App Info.plist、HTTP 返回、服务端 header、Git tag 与远程状态。
- **测试结果**：`python3 -B -m unittest discover -s skills/skill-management/scripts/tests -t skills/skill-management/scripts -v`
  共 51 项通过（阶段 1-4 原有 46 项 + 版本一致性 5 项）；
  `python3 -m unittest tests/registry/test_audit.py` 24 项通过；
  `scripts/verify-version.sh --git` 通过。

## 版本治理约定（1.1.0 起）

每次发布必须按同一提交同步完成以下项目，缺一不可：

1. 递增 `skills/skill-management/VERSION` 的 semver（如 `1.1.0` → `1.2.0`）。
2. 递增 `skills/skill-management/BUILD` 的正整数 App build（单调，不得回退）。
3. 在 `CHANGELOG.md` 添加对应版本说明。
4. 提交并推送后，在 main 的最终 commit 上创建并推送同名 annotated tag（`v<semver>`）。
5. 从合并后的 main 同步运行库并用 `scripts/skillManage/build.sh` 重新构建安装 App；
   旧版本 App 与运行库脚本先备份。
6. 运行 `scripts/verify-version.sh --git` 和测试套件，确认版本源、App
   `Info.plist`、HTTP 版本、Git tag 与远端一致。

旧版 `1.0`（App build 1）仅作为治理前的历史基线，未创建 Git tag；从
`1.1.0` 起所有版本都必须具备上述同步证据。
