# pascal-skills

本人自建 skill 的**唯一权威副本**与版本备份。外部来源的 skill 不在这里维护，只收自己写的、要长期演进的那部分。

与 [parawiki](https://github.com/Bin-Peng/parawiki) 平级：parawiki 管「知识库怎么建」的规则包，本仓库管「agent 怎么干活」的 skill。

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
- 本仓库是权威副本；`~/.agents/skills/<name>/` 是落地位。改动先在这里提交，再同步过去（或做 symlink 指回来）。
- `description` 写清「什么时候用、什么时候别用」——它是 agent 决定要不要加载这个 skill 的唯一依据。
- **脱敏泛化**：不放具体工作区名、客户/项目代号、内网主机与路径、凭据与个人数据。平台、工具、指标口径可以写，私有的东西写成通用表述（「日志平台」「某个工作区」），让 skill 换个环境也能用。
- 不放一次性脚本的产物。

## 已有 skill

| skill | 用途 | 依赖 |
| --- | --- | --- |
| [incident-dispatch](skills/incident-dispatch/SKILL.md) | 多 harness 并行取证的分工协议：把现象拆成三条互不重叠的取证线（网页日志 / 本机环境 / 代码调用链），各 worker 只交事实与指针，由一个汇总方出结论。只在「一个 harness 看不全」时用。 | 外部：`orca` CLI（`orchestration worker-start`）。内部：§2 的派活判据引用 `model-routing`。 |
| [model-routing](skills/model-routing/SKILL.md) | magpie 路由组的用法与选组判据：什么时候给 worker 指定模型组、怎么切、五个已知坑、agent 变慢变笨怎么查。 | 外部：`magpie`（`groups` / `ls` / `visible`）。内部：被 `incident-dispatch` 引用；两者共同决定「哪类活派给哪条 harness」。 |
| [wikipara](skills/wikipara/SKILL.md) | 维护按 WikiPARA 规则建立的 Markdown 知识库：入库、查询、归档、lint，以及「把库里已有方案应用到目标库」。 | 外部：目标库根的 `AGENTS.md`（规则入口，缺失就停）与 `system/scripts/`（lint / 索引检查）。镜像自 [parawiki](https://github.com/Bin-Peng/parawiki) 仓库，那里是权威，改完同步到这里。 |

### 依赖关系怎么理解

- **外部依赖**是 skill 文本之外必须存在的东西：CLI、服务、目标仓库的规则文件。缺了它，skill 里的命令跑不通——先装工具，而不是改写 skill 绕过。
- **skill 之间的依赖**只写「去哪个 skill 看细则」，**不复制对方内容**。两处各写一遍必然漂移；改一处，另一处只留指针。
- 目前只有一处内部依赖：`incident-dispatch` §2 的「哪类活派给哪条 harness、哪个模型出结论」指向 `model-routing`；`model-routing` 反向指回 `incident-dispatch` 的取证分工，不重复。两者可以单独使用。
- `wikipara` 自成一体，但与 parawiki 仓库同源，**以 parawiki 为权威**，本仓库只做备份与索引。

## 安装到本机

skill 目录放进 `~/.agents/skills/` 即可被 agent 发现：

```bash
# 方式一：复制（本仓库为权威副本，安装是单向的）
cp -R skills/incident-dispatch ~/.agents/skills/

# 方式二：symlink（本机改完直接提交）
ln -s "$PWD/skills/incident-dispatch" ~/.agents/skills/incident-dispatch

# 有些 harness 也从自己的目录读，按需链过去（先确认那是真身还是链接）
ln -sfn ~/.agents/skills/<name> ~/.codex/skills/<name>
```

## 新增一个 skill

1. `mkdir -p skills/<name>`，写 `SKILL.md`（front matter 必须有 `name`、`description`）。
2. 在「已有 skill」表补一行，写清用途和依赖。
3. `git add -A && git commit -m "feat(<name>): <一句话>"`。

未在真实任务里用过至少一次的 skill 不要合进来——先当草稿留在本机，验证过再收。

## 维护节奏

- 每次改 skill 都提交，提交信息写清「为什么改」（踩了什么坑、哪条判据被推翻）。
- 一段时间没用到的 skill 不要删，先看它引用的 CLI / 平台是否还在；变了就改判据，别留着过期的路径和命令。
- 本仓库只做版本备份，不做发布渠道：别在这里挂自动化脚本或构建产物。

## License

MIT，见 [LICENSE](LICENSE)。