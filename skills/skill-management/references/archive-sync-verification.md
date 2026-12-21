# 归档同步验收：把「看起来一样」变成「能证明一样」

把一个运行中的 skill 合入归档层（pascal-skills），或把归档回流到运行库时用这份清单。
前提：运行库是**在用基线**，归档是**副本**。验收目标是证明三件事，全部机器化，不靠眼读 diff：

1. 归档没丢在用版的任何既有修订。
2. 两侧差异**全是**预期的脱敏/文档修订，没有语义分叉。
3. 文档里的命令示例**真能执行**——文档缺陷会在同步时被一起搬走。

## 1. 先用 git apply 证等价，别逐行读

有 pending 补丁时，等价性可以精确证明而不是估计：

```bash
git -C <repo> apply --check <pending.diff>        # 能干净应用到基线
git -C <repo> checkout -q <base_sha> -- . && git apply <pending.diff>
# 得出的树哈希必须 == 归档版文件哈希
```

落地后表述是「在用基线 + pending.diff = 归档版（hash 一致）」，而不是「我看了一遍差不多」。这一步过了，后面才允许动文件。

## 2. 判据句抽取：证明「规则一条没丢」

正文重写（脱敏、重排、合并段）之后，章节对比会全部报红，没有决策价值。改用**判据句锚点**：

```python
import pathlib, re
RT = pathlib.Path(RUN_SKILL_MD).read_text()
AT = pathlib.Path(ARCH_SKILL_MD).read_text()
RT_SENTS = [l.strip() for l in RT.splitlines()
            if re.search(r"(必须|不要|禁止|绝不|不可|硬顶|只认|不能|never|must|do not)", l)]
```

对每条判据取一个**不可丢锚点**（如 `new_tab`、`daemon PID`、`host wall`、`--port <port> stop`），
逐个断言在归档里存在。判据句数量不会因为重写而变；锚点缺失就是真丢行，要补回去。

只比对「章节标题」是错的：重写必然改标题，会把 0 条丢失报成大量丢失。

## 3. AST 结构指纹：证明「代码语义没分叉」

脚本类文件不要用行数增减去判断。取结构指纹，比「有哪些 class/def/参数」：

```python
import ast

def shape(src):
    out = []
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.append("%s:%s:%d" % (type(n).__name__, n.name, len(n.body)))
        elif isinstance(n, ast.arg):
            out.append("arg:%s" % n.arg)
    return sorted(out)
```

判读方式：

- 结构指纹相同 → 差异一定是脱敏（主机/路径/站点名→环境变量）或注释，可放行。
- 结构指纹不同 → **逐一解释每个差异**。可接受的只有两类：脱敏引入的**可选**参数（`bu_dir=None`，向后兼容）、
  被删掉的硬编码常量。其余都算语义分叉，停下来问 owner。

同时用 sha256 分组报告，让「逐字节相同」的文件一眼可见——这类文件不需要再审：

```python
rows = [(rel, sha(RUN/rel)[:12], sha(ARCH/rel)[:12]) for rel in FILES]
# 相同 → 无站点内容；不同 → 必须落在上面两类之一
```

两点纪律：

- **逐文件列出相同集，不写数量。** 「三个脚本逐字节相同」无法区分是哪三个；实际常见形态是辅助脚本（bridge / session / connect）相同、
  主脚本（ego、cdp、transport）全不同。结论里写文件名，不写「3 个一致」。
- **自己跑哈希，不引用 worker 自报的哈希。** 自报是声明不是证据，尤其在多个 harness 先后改过同一目录时，要以当场 `sha256` 为准。
- **自己也跑一遍自检，不引用 worker 自报的项数与「全过」。** 项数从 32 变成 39 这种数字只有复跑过才有意义；复跑还能顺带证明自检真的解析到归档版而不是运行库那份同名脚本。

脱敏还有一个隐藏风险：把**硬编码默认值改成空**（`DEFAULT_VM_DRIVER = ""`）会让脚本从「能跑」变「必须显式传参」。
这算行为变更，不是纯脱敏，要在正文里写明「必须显式给」，否则下一个人撞 `KeyError` 而不是得到友好报错。

## 4. 文档示例实跑：文档缺陷会被同步一起搬走

归档同步最容易被漏的一步。两侧文本一样，不代表文档是对的——**运行版里的错别字会原样进归档**。

发现方式：给每个示例构造最小可执行形态，不碰真实后端。

- CLI 形态：用真实子进程跑 `--help` 级解析，只验 argparse 接受。
  ```bash
  python3 scripts/<cli>.py <subcmd> --port 9222 --help
  ```
- 业务路径：注入 **fake transport / stub adapter**，走真实 `main()` 或 `run_batch()`，断言返回字段存在。

实际遇到的两类缺陷，都可能在**两侧同时存在**（运行版本来就写错）：

| 缺陷 | 症状 | 通用规则 |
|---|---|---|
| 全局参数写成子命令参数 | `status --port 9222` → `rc=2 unrecognized arguments` | argparse 全局 opt（`--port`/`--verbose`）必须写在子命令**前**；写文档时按实际解析顺序写，别按语序顺手写 |
| 包装命令的返回结构描述错 | 文档说返回标签数组，实际是批处理信封（数组在 `results[0].result`） | 包装命令（内部走 batch/single-op 的那层）返回**批处理信封**：内层结果在 `results[0].result`，外层还有 `n_ok` / `remaining_skipped` 等批处理字段。写示例前先 stub 跑一次看顶层键 |
| 同一 skill 内两个 CLI 的同名子命令信封层级不同 | 文档按其中一个 CLI 的形状推另一个，示例对一半；直接取值抛 `KeyError` | 单动作直连版返回**传输信封**（值在顶层 `value`，键集 `ok/value/timing/used`），不是裸数组；批处理版返回批处理信封。文档分 CLI 各写一段取值代码，各注明先查 `ok`（批处理查 `results[0].ok`）再取值，并各自断言成功与失败两套键集 |

把这两类变成**回归守卫**，而不是这次修完就算：

- 守卫：扫正文，凡 `chrome_session` 类调用中 `--port` 出现在子命令之后即 FAIL。
- 守卫：断言正文里对包装命令输出结构的描述包含「信封/`results[0]`」字样，且对单动作直连版写的是顶层 `value`；两个 CLI 各断言一次成功与失败的键集。
- 头部注释（docstring、用法示例）与正文会各自漂移：**正文是权威口径**，头部注释只是历史残留。验收时分别记录两份的 mtime 与哈希，报告里分开写，不要求两版逐字节一致，也不因为头部注释旧就判同步失败。
- 守卫：把所有文档示例的 argv 交给 `argparse` 解析一次，全部必须接受。

自检还要证明**它测的是归档版**：运行库和归档同时存在同名脚本时，`import` 可能悄悄解析到运行库，测试全绿而归档其实是坏的。
要求自检打印被导入模块的真实路径（如 `module=/…/pascal-skills/skills/<name>/scripts/<adapter>.py`），并对此断言行。

### 4.0 桩替换模块级缝隙：`runpy.run_path` 会静默失效

要给「返回值结构」写离线断言，必须替换脚本内部的传输/后端函数。**用 `importlib`，不要用 `runpy.run_path`**：

```python
import importlib.util, sys
spec = importlib.util.spec_from_file_location("stubbed_" + P.stem, str(P))
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
m.run_request = lambda req, timeout: {"ok": True, "value": TABS, ...}   # 真生效
```

原因：`runpy.run_path` 返回的是模块 globals 的**副本**，改那个 dict 不影响模块内函数实际解析到的名字。
桩会**静默不生效**，测试于是跑真传输——表现是报一条与本次改动毫无关系的环境错（如「guest bridge not found」），
很容易被误判成环境问题而放弃断言。判据：桩既然注入了，失败信息里就不该再出现真实后端名称。

主块入口按脚本形态分两种：

- CLI 写在 `if __name__ == "__main__":` 里 → `m.__dict__["__name__"] = "__main__"` 后把该块 `exec` 进 `m.__dict__`。
- CLI 是 `main()` 函数 → 直接 `raise SystemExit(m.main())`。

两者都要先设 `sys.argv = [str(P)] + <子命令参数>`。

### 4.0.1 失败信封的键是**不存在**，不是 `null`

断言成功路径的键集合还不够，必须断言失败路径：成功的 `{ok, value, timing, used}` 在失败时变成 `{ok:false, error, timing, used}`——
`value` / `result` **整个键消失**。所以「先查 `ok` 再取值」不是风格建议，直接取值抛 `KeyError`。

把这条写进自检的方式：捕获取值操作的异常类型并断言它是 `KeyError`，而不是断言返回值为 `None`。
同理要断言**两个层级不同的 CLI 不可互换**（单动作取 `value`、批处理取 `results[0].result`），否则文档把两者混写的错误不会被发现。

收尾：临时 harness 用完 `unlink(missing_ok=True)`，别留在技能目录里；再跑 `git diff --check` 与全目录哈希对照，证明只动了目标文件。

## 4.1 回流方向：归档 → 运行库是最小同步，不是整树覆盖

归档要跨机器用，所以被脱敏；运行版带本地站点/主机参数。方向和风险都不对称：

| 方向 | 允许的动作 | 禁止 |
| --- | --- | --- |
| 运行库 → 归档 | 先证运行版是归档的章节超集，再合入 + 脱敏；有差集用锚点补丁 | 整文件重写（会抹掉归档独有小节）；带走站点 token |
| 归档 → 运行库 | 只同步具体修正（脚本行为修复、文档缺陷、示例） | `cp -R` / `rsync` 整目录覆盖，会把脱敏占位符和归档专用变量写进在用版 |

派发这类同步时在指令里写死：只改哪几个文件、保留本地参数、不复制归档专用变量与扫描测试、
先记录修改前哈希作为基线、离线验证（argparse 解析 + stub 输出结构），不碰 VMCI/网络/浏览器，不提交不推送。
落盘动作与落盘后的四项验收按 §4.2 执行。

归档侧可能已经被别人（另一个 harness、另一个 worker）补过章节，而运行版没有。此时「把运行版整份写回归档」= 删掉那些章节。
落笔前后的可机检判据：

```python
def heads(p): return [l.rstrip() for l in p.read_text().splitlines() if l.startswith("## ")]
# 归档独有 = 不能覆盖的证据
arch_only = set(heads(ARCH)) - set(heads(RUN))
assert not arch_only, arch_only
```

章节集一旦不等，动作就从「整文件写」降级为「锚点插入新增段」。改完必须回到两侧章节数各出现 1 次（`text.count(h) == 1`）——注入型改动最常见的坏形态不是丢段，是同一段出现两份。

改的是受 `hermes curator lock` 保护的运行版 skill 时：先确认授权范围，只在必要时临时解锁，
用 `trap`/`finally` 保证成败都回锁，并在交付里给出解锁前后 `curator status` 与锁字段的证据。

锁是按**名字**生效的：`skill_manage` 的 patch / write_file / delete 对同名 skill 一律拒绝，**包括归档层那份**。
所以锁住时改归档不要走 `skill_manage`，用文件工具直接改 `pascal-skills/skills/<name>/` 下的文件（归档不是加载层，改它不影响运行库）。
锁住不是交白卷的理由：先把归档改对、自检全绿，再把「运行版需同步哪几处」当待 owner 决定项写进差异清单。

### 4.1.1 用户锁挡住运行库写入时

Hermes 的用户级 curator 锁不只拦 `skill_manage`，对运行库路径的 cp / 脚本写入同样拒绝（原文含 `locked by the user`）。判定：

```bash
hermes curator status | grep -o 'locked ([0-9]*).*'   # 名字是否在 locked 名单
ls -la ~/.hermes/profiles/<profile>/skills/.locks/      # 文件名 = sha256(skill 名) + .lock
```

- 解锁只由 owner 执行 `hermes curator unlock <name>`，且必须在**本会话所用的 profile** 下跑（锁按 profile 生效，见 4.1.2）；不删锁文件、不改权限绕过。
- 归档层（pascal-skills）不受此锁影响：先把归档改对提交，再把运行库列成待决定项，写明「解锁后要同步哪几个文件、运行库各文件当前哈希」。
- 备份要双树 + 指纹：归档与运行库各备一份（排除 `__pycache__`），每文件 `shasum -a 256` 落成清单，事后 `diff` 当前树对清单证明「未动的那侧一字未改」。

### 4.1.2 锁按 profile 生效：owner 解锁后写入仍被拒，先查落在哪个 profile

锁记录读的是**当前会话 profile** 的 `skills/.usage.json`（`HERMES_HOME=~/.hermes/profiles/<profile>`），
不是 `~/.hermes/skills/.usage.json`（default）。owner 在没切 profile 的 shell 里 unlock，改动落在 default 那份，
本会话仍 `locked: true`，写入照旧被拒。判定只用三行只读命令：

```bash
echo "$HERMES_HOME"                                                   # 本会话的 profile
python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print(d.get("skills",d).get("<name>",{}).get("locked"))' ~/.hermes/profiles/<profile>/skills/.usage.json
stat -f "%Sm %N" ~/.hermes/skills/.usage.json ~/.hermes/profiles/<profile>/skills/.usage.json
```

- 被拒后**不要**连着重试 unlock 或改 `.usage.json` / `.locks/`：agent 调 unlock 会被 policy 直接拒绝，锁记录不是可绕的对象。
- 证据落两行：本会话 profile 的 `locked` 与 mtime（owner 说解锁后仍应未变），对照 default 那份 `locked=False`——即「解错了 profile」。
- 汇报话术：不说「已解锁」；写清本会话 profile 的 `locked` 值，让 owner 在他的终端跑 `hermes -p <profile> curator unlock <name>`（或 Desktop 该 profile 的锁开关）；别只说“切到该 profile”，他终端默认会落回 default（原因见下）。
- 锁没真正解除前运行库一字不动：候选修复只放备份目录的 staging 副本里做完离线验证并留档，报告写「候选已验、运行库未动」。

#### 怎么选 profile：`-p` > 父目录是 `profiles` 的 `HERMES_HOME` > sticky `active_profile`（缺文件 = default）

`hermes_cli/main.py` 的 `_apply_profile_override()` 在任何模块导入前决定 `HERMES_HOME`：

1. `-p NAME` / `--profile NAME` / `--profile=NAME` → 直接覆盖 `HERMES_HOME`，最高优先级；**写在子命令前后都生效**。
2. 无 `-p`、`HERMES_HOME` 已设且 `Path(HERMES_HOME).parent.name == "profiles"` → 用它，不读 sticky。
3. 否则读 `~/.hermes/active_profile`；文件不存在 → **default**。

⇒ agent 会话被注入 `HERMES_HOME=~/.hermes/profiles/<profile>` 命中第 2 条，本会话看到的永远是它；
而 owner 在未 `export HERMES_HOME` 的终端里裸跑 `hermes …` 走第 3 条落到 default——这就是「解锁打在 default 上」的全部机制。
**给 owner 的每条命令都显式带 `-p <profile>`**（`hermes -p <profile> curator unlock <name>`），不依赖他终端默认。

- **`hermes profile list` 的 `◆` 不能当判据**：它取本进程 `HERMES_HOME` 推导出的 `get_active_profile_name()`，
  agent 会话里恒标本 profile、用户终端恒标 default。判「他的终端会写到谁」看 `hermes profile` 的 `Active profile:` / `Path:` 两行；
  判「解到没有」看 `hermes -p <profile> curator status` 的 `locked (N)` 名单里还有没有该名字（还要回查 `.usage.json` 的 `locked` 为 `False`）。
- 「Only the user can unlock a skill」是 **terminal 工具层**守卫（`tools/skill_lock.py` 的 `_check_unlock`，由 `terminal_tool_guards` 调用），**不在 CLI 里**：
  别对 owner 说「你跑同一条也会被拒」，他自己 shell 里同一命令正常执行。
  CLI 子命令本身（`hermes_cli/curator.py` 的 `_cmd_unlock` → `tools/skill_usage.py` 的 `set_locked`）是普通实现，不拦人；拦人的只有工具层。

#### 派一个 worker / subagent 去执行 unlock 是无效路径，别按这个思路返工

`_check_unlock` 只匹配**命令行文本**（首词 `hermes` 且 `curator` 之后出现 `unlock`，以及 `hermes_cli.main` 这类 python 入口 + curator + unlock），
**不看 profile、不看调用者身份**。所以加 `-p`、走 alias、换 subagent、换 Orca worker、经 `execute_code` 发出，全部落在同一条守卫上被拒。
「换个 harness 执行」只有在**不经过 Hermes 工具层**时才有意义。

可用的真实通道只有两个，给 owner 的话术要点明「别用 agent 的 terminal / execute_code 发这条」：

- owner 自己的终端窗口；
- Orca 原生终端（与 Hermes 工具层无关）：`orca terminal create --worktree path:<repo> --title UNLOCK --keep-open --json` → 取 `result.terminal.handle` → `orca terminal send --terminal <handle> --text 'hermes -p <profile> curator unlock <name>' --enter` → `orca terminal read --terminal <handle>`。

解锁前后都用 `hermes -p <profile> curator status | grep -c <name>` 取证（期望 1 → 0），并回查本 profile `.usage.json` 的 `locked`。
被拒时不要改 `.usage.json`、不写 `.locks/`、不改名复制技能、不 patch 守卫——那是绕过而不是完成任务。
- `curator status` ↔ `unlock` 读写同一份 `get_hermes_home()/skills/.usage.json`（`_usage_file()`），不存在「status 看 A、unlock 写 B」。
- `.usage.json` 顶层直接是 `{技能名: 记录}`，没有 `skills` 键；核对单行：
  `python3 -c "import json;print(json.load(open('<profile>/skills/.usage.json'))['<name>']['locked'])"` → `False`。
- 查「是不是同名不同实现」用 `which -a hermes` + 对锁相关模块（`tools/skill_lock.py`）`shasum -a256` 对比即可定案，
  不必逐份读 wrapper；实现一致时决定项只剩 `-p` / `HERMES_HOME`。

### 4.1.3 同步前查文档声明的环境变量是否真被脚本读取

```bash
grep -c "EGO_SPACE\|EGO_ALLOWED_HOSTS" <skill>/scripts/*.py
```

0 命中 = 归档版读 env、运行版硬编码默认值；把文档同步过去就是发布脚本做不到的承诺。
这类分叉是既有的、往往两侧文档都写着同一句：停下报告，不动 scripts，也不要只把文档改得含糊了事。

### 4.1.4 版本台账与实体文件不符时先证伪

`versions/` 台账写的「SKILL.md x.y.z / N 字节 / sha」与实体不符（头部仍是旧版本号、哈希查无此物）时：

```bash
git -C <repo> cat-file --batch-all-objects --batch-check='%(objectname) %(objectsize)' | grep '^<claimed hash>'
```

- 无命中 = 该版本对象从未入库，台账是手写预期值。按实体事实改台账（实际字节/hash），并确认「新增章节是否早在旧版提交里就在」——若是，实质只是版本号对齐，提交信息照实写，不要编造新增章节。
- 改的时候 `SKILL.md` 头部 `version` 与 `versions/README.md` 表两处必须同时对齐，别只改台账。

### 4.2 落盘到运行库后的四项验证，与「既有失败」定级

归档→运行库真正落盘后（逐文件 `cp -p`，不用整树覆盖），证据必须取自**落盘后的运行库**，不是 staging 副本：

1. **哈希三方比对**：staging / 修改前 / 修改后各一份 `sha256` 清单。目标文件断言 `staging == after`；非目标文件断言 `before == after`，再跑一次 `diff` 取 `IDENTICAL`。结论按文件名列出相同集，不写「N 个一致」。
2. **环境兼容与文档检查对着运行库跑**：env 测试的路径参数指向 `<runtime>/scripts`，doccheck 指向运行库根。对着 staging 跑只证明候选正确，不证明落盘正确。
3. **语法检查不许污染目录**：`py_compile` 会在脚本旁生成 `__pycache__`，把「只改了 3 个文件」变成「多出 N 个新文件」。定向到树外：
   ```bash
   PYTHONPYCACHEPREFIX=/tmp/pycache-verify python3 -m py_compile <runtime>/scripts/a.py <runtime>/scripts/b.py
   ```
   收尾用 `stat -f '%Sm %N' <runtime>/scripts/__pycache__/*.pyc` 证明所有 `.pyc` 的 mtime 都早于本次作业。
4. **离线自检要与改前基线逐项比**，不是只看「35/39 通过」这个数：同一套测试在**修改前的运行库副本**与**修改后的运行库副本**上各跑一次，比较失败项**集合**是否相同。

**既有失败的定级规则**：失败集 `before == after` 时，它们是既有问题，报告写「改前改后逐项相同，本轮未引入」，**不要**为了让自检变绿去改运行库。这类断言常见形态是「要求运行库已脱敏成归档形态」（无站点主机、无硬编码 driver、零站点 token），而运行库按设计必须保留真实站点参数——改绿就是以破坏在用能力为代价，属于超出授权范围。列进报告的形态是「哪几项、断言的是什么、为什么不能改」，不是「已知问题、忽略」。

两个让这一步假红的陷阱：

- **自检断言「被测模块不在安装根下」**（例如要求模块路径不含 `~/.agents/skills`，本意是证明测的是归档副本而非装机库）。在运行库目录**就地**跑必然多出一条失败，而基线是在别处跑的，两边不可比。做法：`rsync -a --exclude '__pycache__' <runtime>/ <backup>/after-copy/`，把那套测试与脚本一起放到树外再跑，失败集就回到与基线一致。报告里单独解释这一项是「测试脚本摆放位置的产物」，不是回归。
- **`hermes skills list` 的表格列会截断长技能名**（显示成 `browser-cdp-con…`），拿完整名 `grep -c` 得 0，会被误读成「技能没注册成功」。判据改用截断前缀（`grep -c 'browser-cdp-con'`），看整行确认 Category / 状态列。命令名本身是 `skills`（复数），`hermes skill list` 会报 unknown command。

落盘后还要顺手证明没破坏装载结构：顶层软链仍指向分类目录实体（`readlink` 相对路径）、`realpath` 改前改后一致、各 agent skills 根里同名只有 1 真身 + 软链、无悬空链接、注册表里恰好 1 行。本机顶层 `ego-browser` 软链是已知例外（ego lite 每次启动/升级自动重建，owner 2026-12-21 接受，见公共池 `AGENTS.md`），不参与这几条判据，不当作回归。

## 5. 零站点 token 扫描

归档要跨机器/跨人使用，脱敏必须机器验证，不能靠记得。扫项目名、站点码、内网域名、个人路径、真实主机名：

```python
BAD = ["<客户名>", "<站点码>", "/Users/<name>", "<内网域名>"]
```

命中即 FAIL。这项要放在自检脚本里（不是一次性 grep），否则回流时又会带进去。

## 6. 证明「运行库未被本会话改动」

归档同步最容易出的信任问题：worker 声称只写归档，实际碰了运行库。用 mtime 证明：

```bash
stat -f "%Sm %N" ~/.agents/skills/<cat>/<name>/SKILL.md   # 应仍是会话开始前的时间
date "+now: %Y-%m-%d %H:%M:%S"
```

发现运行库在会话期间被别人更新过（mtime 晚于会话起点）时：那是**新基线**，必须重扫并回补归档，
不能拿会话初的快照声称「已同步」。

## 6.1 归档目录被并发 worker 同时改时怎么证明「我只加了不该删的」

同一个归档仓可能被两个任务同时命中（各自收不同版本台账）。发现手段：开工时的哈希/字节/mtime 与落笔前不一致，或目标目录里出现不是自己写的 `versions/` 子目录。

处理顺序：

1. **当成新基线**：重读文件，记下当前 `version`、字节数、`shasum`。不要用开工快照说「已同步」。
2. **定点补丁，不整文件覆盖**：只用唯一锚点替换需要改的句子；新增段落插在明确章首前。`write_file` 整文件重写会把对方内容一起抹掉。
3. **用 diff 而不是行数证明边界**：
   ```bash
   git status --porcelain --untracked-files=all <skill>/versions/   # 应只列新增目录/文件
   git diff --check                                                  # rc=0
   ```
   交付里写清「相对并发方的新基线，本会话只有 N 行删除（逐行列出意图）和新增段」，不写「已合并」。
4. **并发方的产物不改、不判对错**，只在报告里点名它是另一条工作线，避免 owner 以为是本次遗漏。

## 7. 收尾产物

- 差异清单落 `drafts/<skill>-diff-report.md`（`/drafts/` 通常已被 gitignore）。内容：
  结论 / 文件级 sha256 对照表（标注「相同」vs「已脱敏」）/ 差异性质逐文件说明 / 发现的缺陷与处置 / 实跑核验表 / 待 owner 决定项。
- **待决定项要写明「归档侧已修好、可直接取用」**，并注明运行库按约束未动。这样 owner 只需授权一次同步，不用重新判一次对错。
