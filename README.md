# pascal-skills

本人自建 skill 的**唯一权威副本**：内容只在这里改，版本只在这里审计；同时**与实际运行隔离**——不软链、不被 agent 直接加载，跑在 `~/.agents/skills/` 里的是从这里复制出去的运行副本。

wikipara 的权威源也在这里。parawiki 仓里的 `skills/wikipara` 归档副本已删（2026-12-21，commit df68a2d），其 `bootstrap/init_vault.py --install-skill` 已停用并在写入前退出；要建 wikipara 2.x 库直接用本仓 `skills/wikipara/scripts/create_vault.py`。

## 隔离原则（别破坏它）

- **不做软链接，不指回本机路径。** 本仓库不被任何 agent 直接加载，改它不影响任何正在用的 skill。
- 实际在用的副本在 `~/.agents/skills/<name>/`，两边是**复制关系**，不是同一份文件。
- 本仓库收录的 skill 都以此处为**权威源**，别处出现第二份就是错的。取例外：`skills/wikipara` 是**带 `scripts/` 的 skill 包**（维护引擎随包发布、以 `skills-lock.json` hash 锁定），仍以本仓库为权威源、仍不做软链——运行副本在 `~/.agents/skills/` 与被维护库的 `.agents/skills/` 都是复制关系；`skills/skill-management/scripts/` 是随包发布的只读审计/浏览脚本。其余 skill 依旧只有 skill 文本。
- `drafts/` 是本机草稿（已 `.gitignore`），不入库；`versions/` 保存历史证据快照，不当运行入口。能力声明与工具观测见 [registry](registry/README.md)—它不安装 skill。
- 公开仓库 ⇒ 一切内容必须脱敏泛化；私有细节只留在本机运行副本里。所以两边**允许不完全一致**，这不是缺陷。

## 仓库结构

```text
pascal-skills/
├── README.md
├── LICENSE                        MIT
├── .gitignore
└── skills/
    └── <skill-name>/
        └── SKILL.md               含 YAML front matter：name / description / metadata
```

约定：

- **一个 skill 一个目录**，目录名与 front matter 里的 `name` 一致。
- `description` 写清「什么时候用、什么时候别用」——它是 agent 决定要不要加载这个 skill 的唯一依据。
- **脱敏泛化**：不写具体工作区名、客户/项目代号、内网主机与路径、凭据与个人数据。平台、工具、指标口径可以写，私有的东西写成通用表述（「日志平台」「某个工作区」）。
- 不放一次性脚本的产物。

## 已有 skill

| skill | 用途 | 依赖 |
| --- | --- | --- |
| [supervised-delegation](skills/supervised-delegation/SKILL.md) | 监督式委派协议：普通复杂任务默认 `supervised-lite`（自然语言即可、B1 真实 `ask`/短 Task、Bot 唯一写 append-only 决策记录），高风险/多源冲突/关键反证/多次改向保留 `supervised` full（六字段 checkpoints、Evidence Packet、Investigation State、receipt）；`simple` 保持直接处理。支持按需 Challenge、并发 decision batch、事件驱动监督与版本兼容。 | 外部：Orca 官方 `orchestration` Skill（`"${ORCA_CLI_COMMAND:-orca}" skills get orchestration`）与 Orca CLI。 |
| [incident-dispatch](skills/incident-dispatch/SKILL.md) | 多源取证的并行分工：一次任务要同时看两个以上信息面、或同一面有多个独立条目、或要串行查十几次才凑齐时，默认用 Orca 并行派工；worker 只交事实与指针，由一人汇总。涵盖**排障、性能归因、耗时排名、对账与审计**。 | 外部：`orca` CLI（`orchestration worker-start`）。内部：§2 的派活判据引用 `model-routing`；项目内的查询方法仍由项目自己的 `incident-*` 规定（没有项目的就用通用判据）。 |
| [model-routing](skills/model-routing/SKILL.md) | magpie 路由组的用法与选组判据：什么时候给 worker 指定模型组、怎么切、五个已知坑、agent 变慢变笨怎么查。 | 外部：`magpie`（`groups` / `ls` / `visible`）。内部：被 `incident-dispatch` 引用。 |
| [wikipara](skills/wikipara/SKILL.md) | 维护按 WikiPARA 规则建立的 Markdown 知识库：入库、查询、归档、lint，以及「把库里已有方案应用到目标库」。 | 外部：目标库根的 `AGENTS.md` 与 `system/scripts/`。本仓库是权威源；parawiki 里的同份文件是 `init_vault.py --install-skill` 用的分发副本。 |
| [skill-management](skills/skill-management/SKILL.md) | skill 的归属、迁移与验收：项目/bot/公共池分层判据，公共池再分类，单一真身与投影，凭据隔离，迁移后校验清单；随包只读工具 `scripts/skill-audit.sh`（审计）与 `scripts/skill-browser.py`（三层浏览）；含 16 个运维 skill 迁移案例。 | 外部：公共池 `~/.agents/skills/AGENTS.md`、目标项目根 `AGENTS.md` 与 `.agents/skills/index.md`。内部：跨 Agent 发现机制引用 Hermes 的 `cross-agent-skill-library`，不复制。 |
| [browser-cdp-control](skills/browser-cdp-control/SKILL.md) | 用 CDP 驱动真实网页（连接、标签、求值、点击/填表、截图），五种传输（http / vm / ego-lite-vm / browser-use / browser-use-vm）；含 ego-over-VMCI 批处理执行器与超时预算链。 | 外部：Chrome 系浏览器；可选 Windows guest VM 桥（`VM_SH` 注入）与官方 `browser-use` CLI。内部：`tests/offline_selftest.py` 零网络自检，装回任何运行库前必须跑过。 |


> `skill-management` 自身属于公共池 `general/`：安装时放 `~/.agents/skills/general/skill-management/`。**2026-12-20 起公共池顶层不再建一级软链**（分类目录即唯一入口；只扫一层的 DSH 用 `customSkillDirs` 注册三个分类目录，Claude Code 在 `~/.claude/skills/` 建软链指向分类真身）；旧机器残留的兼容软链只报 `legacy top-level alias`，`~/.agents/skills/ego-browser` 是 ego lite 自动重建的已知例外。`incident-dispatch` / `model-routing` 是历史顶层实体，保持现状。

### 依赖关系怎么理解

- **外部依赖**是 skill 文本之外必须存在的东西：CLI、服务、目标仓库的规则文件。缺了它，skill 里的命令跑不通——先装工具，而不是改写 skill 绕过。
- **skill 之间的依赖**只写「去哪个 skill 看细则」，**不复制对方内容**。两处各写一遍必然漂移；改一处，另一处只留指针。
- `supervised-delegation` 的外部依赖是运行时版本匹配的 Orca 官方 `orchestration` Skill 与 Orca CLI；其 references/templates 定义监督协议与静态结构，不复制官方 CLI 细则。`incident-dispatch` 只负责多源取证的并行分工，可与本 Skill 叠加使用但不互为前置。
- `incident-dispatch` §2 的「哪类活派给哪条 harness、哪个模型出结论」指向 `model-routing`；`model-routing` 反向指回取证分工，两者可以单独使用。项目自带的 `incident-*` 是 `incident-dispatch` 的内层执行流程，不复制其连接方式、字段与边界。
- `skill-management` 不新增内部依赖：cc-switch、Hermes 分层与 Orca 来源标注指向 Hermes 的 `cross-agent-skill-library`，属于外部依赖，本仓库不复制其机制说明。
- `wikipara` 自成一体：**权威源就在本仓库**，改动只在这里做，再复制到安装位置。parawiki 里的分发副本已删，`--install-skill` 已停用，不再需要单向同步。

## 安装（单向复制）

```bash
# 把归档里的某个 skill 装到本机（之后两边各走各的）
cp -R skills/incident-dispatch ~/.agents/skills/

# 不要这样做：软链接会把归档和使用耦合成一份，破坏隔离
```

新 skill 的落点按 `~/.agents/skills/AGENTS.md`：放分类目录（2026-12-20 起顶层不再建一级软链）；示例里的 `incident-dispatch` 是历史顶层实体，保持现状。

## 核对与发布（命令）

```bash
python3 -m unittest tests/registry/test_audit.py
python3 -B -m unittest discover -s skills/skill-management/scripts/tests -t skills/skill-management/scripts -v
python3 -m unittest discover -s skills/supervised-delegation/tests -p 'test_*.py'
python3 skills/browser-cdp-control/tests/offline_selftest.py
bash skills/wikipara/tests/run_all.sh
bash skills/skill-management/scripts/skill-audit.sh --source "$PWD/skills"
bash skills/skill-management/scripts/verify-version.sh --git
```

`supervised-delegation/tests` 是纯标准库、零网络的静态契约测试（YAML 子集解析 + 模板/fixture 校验），不调用 Orca 或真实环境，也不随运行包安装。`skill-audit.sh` 核对分类目录实体、池内同名、客户端投影落点与 DSH `customSkillDirs`；`CHECK` 退出码 1，`INFO` 不影响退出码。`skill-browser.py` 提供只读三层浏览（公共池 / Bot 私有 / 项目）、阶段 1/2 统一资产/来源视图（资产页左右栏与表头/行边界列宽可拖动，布局保存在浏览器 `localStorage`；Skill 详情附加显示本机翻译 Provider 状态，不覆盖原文），阶段 3 统一 Marketplace Provider / 只读更新候选（`/api/providers`、`/api/provider/*`），以及阶段 4 受控 Skill 写入（资产页受控安装表单、Skill 详情更新/卸载、操作记录回滚；支持本地路径 / 本地 Git / skills.sh / anthropics 的安装、更新、卸载与记录回滚；`/api/ops/*` 默认 dry-run，先预览目标/来源/文件差异/风险/备份位置，再以一次性 `confirm_token` 明确确认执行）。写入前自动备份到 `~/orca-archives/skill-installs/`，失败自动恢复并保留脱敏操作记录；MCP/Plugin/Hook/CLI 与 enable/disable 明确保持只读/不支持。`--export` 快照带各层正文预览，对外分享前先确认不含凭据与本机信息。发布前跑离线自检，不把 `versions/`、测试、缓存和历史证据打进运行包。

skillManage 版本治理：`skills/skill-management/VERSION`（当前 `1.1.0`）与 `BUILD`（当前 `2`）是唯一版本源；`scripts/skillManage/build.sh` 构建时注入 `Info.plist`，`skill-browser.py` 的 HTTP `Server` 头、`/api/version`、`/api/health` 返回同源版本；发布需更新 `skills/skill-management/CHANGELOG.md`、创建 annotated tag `v<semver>` 并重建 App，`scripts/verify-version.sh --git` 自动校验。

## 回流：定时核对运行副本，把改动收口回权威副本

运行副本可能被人或 agent 直接改过，所以每周反向核对一次：差异该收进来就收进来，同时判断有没有走偏。由 Orca 定时任务（每周一 09:00，名「skill 回流：比对、脱敏、提交、走偏评估」）执行，手工等价步骤：

1. **盘点**：`ls -l ~/.agents/skills`，只取真实目录（指向 `external/` 或第三方路径的 symlink 不算自建）。
2. **比对**：逐个 `diff -u` 在用的 `SKILL.md` 与仓库版本，差异分两类——
   - **判据/命令/坑变了** → 要回流；
   - **只是脱敏造成的措辞差异**（工作区名 → 通用表述）→ 正常，不算走偏。
3. **脱敏后写入**：去掉工作区名、项目代号、内网路径、个人标识；命令与判据原样保留，不为了对齐而删内容。
4. **提交**：`git commit -m 'chore(sync): <日期> 收口 <skill>：<为什么>'`，没有改动就不空提交，然后 `git push`。若发现判据丢失或泄漏，不提交、不推送，先恢复该节。

### 走偏评估（回流的重点，不是搬运）

每次回流顺带回答四条，任一条不过就说清哪条判据该改：

1. `description` 是否还准确——「什么时候用 / 什么时候别用」还成立吗？
2. 文里的命令、路径、参数今天还能跑通吗？
3. 判据有没有被一次临时结论永久化（某个模型、某条 harness 被一票判死）？
4. 交叉引用是否还成立（`incident-dispatch` ↔ `model-routing`）？对方是否已经改了段落名或删了那节？

判据级的改动由本人拍板：定时任务只搬运 + 报告，不擅自重写判据。

## 新增一个 skill

1. `mkdir -p skills/<name>`，写 `SKILL.md`（front matter 必须有 `name`、`description`）。
2. 在「已有 skill」表补一行，写清用途和依赖。
3. `git add -A && git commit -m "feat(<name>): <一句话>"`。

未在真实任务里用过至少一次的 skill 不要合进来——先当草稿留在本机，验证过再收。

## 维护节奏

- 每次改动都提交，提交信息写清「为什么改」（踩了什么坑、哪条判据被推翻）。
- 一段时间没用到的 skill 不要删，先看它引用的 CLI / 平台是否还在；变了就改判据，别留着过期的路径和命令。

## License

MIT，见 [LICENSE](LICENSE)。
