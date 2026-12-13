applies_to: `<W>/raw/secret/**`
normative: MUST

# secret 处理（路径级，永不读内容）

`raw/secret/` 存凭据。本包对它的能力边界是**结构性的**，不靠「记得别读」：

1. **只允许**目录遍历与 `lstat`/`stat` 级元数据（路径、大小、mtime）。
2. **禁止** `open`/`read`/`sha256`/复制，或把内容写进候选、记录、日志、stdout。
   实现上 `lint_content.walk_md()` 在遍历阶段就把 `raw/secret` 整棵排除，
   `read_text()` 是 lint 侧唯一读入口（单测用 mock 断言它从未被 secret 路径调用）；
   候选枚举只用 `os.scandir` + `is_file(follow_symlinks=False)`，符号链接不跟随、不打开。
3. 移植旧脚本时的 `chmod 600 / 700` 副作用**已删除**：secret 的权限归库所有者管，
   对本包来说任何 `chmod` 都算「对 secret 动手」。

**符号链接不得成为后门**：任何遍历都拒绝跟随解析后落在 `raw/secret/**` 的符号链接
（从 `raw/notes/x`、从库根、目录级链接三种形态都一样），`raw/secret/` 内的 symlink 只做
`lstat` 登记、不解析目标。实现落在安全遍历原语（`lib/paths.walk_tree`）+ 读入口守卫
（lint 的 `read_text` / 索引的 `_read_index_safely`）两层，单测 `test_secret_symlink.py`。

唯一例外：`raw/secret/index.md` 自身允许**只读比对**（stale 判定必须读它，
见规格 §10.1 组 2 第 4 步）；它不会因此被重建或被写入任何证据内容。

## 候选形态（规格 §5 契约，逐字）

每个常规文件（含 `index.md`）产出一条**仅登记型**（advisory）候选：

`{"type": "secret-path", "target": "raw/secret/<name>", "detail": "路径级仅登记型待批，未读取内容"}`

`scope` 恒为 `whole-vault`：**不受 `--path` 收窄**，永远全库评估。

## 威胁模型（D-12：写清防护边界，别把它当沙箱）

- **防护范围（本包负责）**：路径级排除——`raw/secret/**` 不进入任何读取/索引/枚举内容
  的路径；符号链接无论从库内哪个位置进入，只要解析后落在 `raw/secret/**` 就拒绝
  （遍历层 + 读入口层双闸）。
- **不防护（明确不承诺）**：① **硬链接**（同一 inode 两个路径，路径级判断无法区分）；
  ② **挂载点 / bind mount / 目录联接**；③ **外部程序**直接读 `raw/secret`（编辑器、
  同步盘、备份、CI）——本包不控制它们，也不声称能加密凭据。
- **可执行自检（建议库所有者定期跑）**：用 inode 比对找硬链接，用 readlink 找指向 secret
  的链接：`find <W>/raw/notes <W>/raw/projects -type f -exec ls -i {} \;` 与
  `find <W>/raw/secret -type f -exec ls -i {} \;` 取交集；后者非空即删链接并轮换凭据；
  `find <W> -type l -exec readlink -f {} \; | grep /raw/secret/` 有输出就删链接；
  `findmnt -R <W>/raw` 出现非预期挂载则先卸载再维护。

## 三条不变式（MUST）

- **仅登记型永不阻断** auto-apply 与 `upgrade`（规格 §5 不变式 B1）。有 canary 时
  `apply` 仍正常重建索引、`outcome` 写 `succeeded`；`upgrade --check` / `--approve` 仍返回 0。
  只有**阻断型**（调用者显式 `--intent` 请求的内容写入）才触发 `pending-approval-only`。
- **路径优先于动作**：`--intent delete/move/archive/edit --path raw/secret/**` 一律
  仍归仅登记型，**不得**升级为 blocking；若本次所有 intent 目标都落在 `raw/secret/`，
  本次运行就没有 blocking，正常走 auto-apply。
- **`raw/secret/index.md` 排除在 auto-apply 重建之外**：它缺失或 stale 只如实报告，
  不修复、不触发退出码 2、不要求 upgrade 创建；`indexes_rebuilt` 里永不出现它
  （守卫 `evidence.assert_no_secret_index()` 在 apply / upgrade / rollback 三条记录
  写入路径上共用，命中即 `failed`）。

## 删除与移动

`raw/secret/` 路径的删除或移动请求恒归**仅登记型**（只登记、不执行）——
凭据的处置是库所有者的动作，不是维护运行能代办的。


spec_refs: 规格 §3、§5、§7、§10.1 组 2、§10.4；技术方案 §7.3
