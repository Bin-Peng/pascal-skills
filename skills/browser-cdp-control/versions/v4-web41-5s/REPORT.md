# web41：v4 的清理判据/覆盖顺序/诊断修复 + 真空部署冷测

- 时间：2026-12-16 04:09–04:40（+07）｜真 VMCI，独占；只写 `task/ego-5s/web41/`；v4 原样保留
- 只访问自建 `file://` 本地页；未触真实站点/VPN/锁/正式版/Pascal/repos/凭据，未提交
- 交付：`candidate/`、`baseline/`、`diff/merge.diff`（回放与 candidate 逐字节一致）、
  `tests/{negatives.py,run_v41.py}`、`tools/bench5.py`、`evidence/{negatives,v41-checks,cold,regression-v41}.json`

## 判定

| 项 | 状态 |
| --- | --- |
| `ego_lite_vm.py:528–530` 删除失败也写成功 | **已修**：不再用 `delete rc` 推断结果，改用 guest **目录清单**核验本批 nonce 前缀文件是否真的不存在 |
| `CLEAN_SENTINEL in text` 可被正文冒充 | **已修**：正文完全退出判据；控制记录改为独立文件 `<nonce>.ctl`，由 guest 在**确认两文件消失后**写出 |
| `cleanup` 字段覆盖顺序（`**cl_out` 盖掉 `ok`） | **已修**：先铺 spread 再最后写 `ok`，并给出 `accepted_by=ctl+listing/rejected` |
| 记录绑定本次请求 | **已验证**：记录内含 `nonce`，且清单按 `nonce` 前缀判定 |
| 旧版失败/新版拒绝（4 个负例） | **10/10 断言通过**：旧版在 N1/N2/N3 全部假成功，新版全部拒绝并给 reason |
| 单动作与批处理向上报错 | **已验证**：单动作异常向上抛；批处理失败带 `cleanup=`；诊断脱敏后不含正文 |
| 不确定不重放 | **保留**（提交后任何异常只报错） |
| 外批哨兵 / 脱敏 | **复验通过** |
| 真空部署冷测（不预跑，实证部署） | **实测 2 次**：6.15s / 6.13s（超限，原样保留） |
| 原四档各 6 轮 | **已跑**：16 轮超限，全部保留（见下） |

## 清理判据的最终形态

1. guest 外壳：跑完 ego 后按名删 `%~1`(请求 js) 与 `%M%`(门禁标记) → 再用 `if exist` 复核 → **只有两个都确认不存在**才写 `<nonce>.ctl`（`EGO5S_CTL ok=1 js_gone=1 marker_gone=1`），否则写 `ok=0 js_gone=… marker_gone=…`。
2. 宿主：一次 host 子进程里做 `get_f out` + `get_f ctl` + 删 out + 删 ctl + `listDirectoryInGuest`，然后
   `cleanup.ok = ctl_ok and not leftover`（`leftover` = 目录里仍以本批 nonce 开头的文件）。
   删除 rc **不作为**判据；`ctl` 缺失 → `reason=ctl_missing`；有残留 → 先按名兜底删再复核，仍残留 → `reason=leftover_present`。
3. 结果正文（可能含页面/ES 文本）**不参与**任何清理判定。

## 负例（`tests/negatives.py`，离线，脚本化 guest）

| 负例 | 旧版（web4） | 新版（web41） |
| --- | --- | --- |
| N1 删除失败（文件仍在） | `ok=True`（假成功） | `ok=False, reason=leftover_present` |
| N2 正文含 `EGO5S_CLEANED` | `ok=True`（被正文冒充） | `ok=False, reason=ctl_missing`（正文无用） |
| N3 缺控制记录 | `ok=True`（覆盖顺序 bug） | `ok=False, reason=ctl_missing` |
| clean 对照 | `ok=True` | `ok=True`（记录带 nonce：`ego-fast-…`） |

## 真空部署冷测（不预跑；一次宿主墙钟含校验与清理）

每次前都把宿主状态文件与 guest 传输目录清空，并新建 ego 空间；部署是否发生由 `stages` 里
`ensure_dir > 0` 证明（本轮 270–376ms），且状态文件由不存在变为存在。

| 形态 | 第1次 | 第2次 |
| --- | --- | --- |
| A 同批 goto+读（一次调用） | **6154ms** | **6127ms** |
| B 分两次调用（部署+goto / 读取） | 5938 + 4022 = **9960ms** | 6157 + 4240 = **10397ms** |

阶段（冷 A，第1次）：`resolve_dir 29 / ensure_dir 376 / push_script 1081 / run 2510 / pull+out_delete 2060`。
**这三行都是超限值（>5000ms）且都是真实冷启动**，不折算、不预热。

## 原四档回归（v41，各 6 轮，`evidence/regression-v41.json`）

| 场景 | 每轮 ms | 最大 | 正确 | ≤5000ms |
| --- | --- | --- | --- | --- |
| 已开页 10 读（暖） | 4189/4119/3896/4439/4224/4458 | 4458 | 6/6 | 6/6 |
| 冷开 5 步（冷） | 5122/5059/6248/6214/5204/5003 | 6248 | 6/6 | **0/6** |
| 复用 5 步（暖） | 3937/4166/4173/4070/4150/5234 | 5234 | 6/6 | **5/6** |
| 原 7 步（冷/暖） | 4153 / 4155/4067/5043/5184/5109 | 5184 | 6/6 | 3/6 |
| 公网 example.com | 9780 / 6875/5638/5999/5765/5464 | 9780 | 6/6 | **0/6** |

**共 16 轮超限，全部保留**（逐轮明细在 `summarize` 输出与 JSON 里）。原因清楚：权威清理每批多 5 次 VMCI 调用，
`pull+out_delete` 段从 v3 的 ~0.5s 涨到 2.0–2.1s，每批 +1.1–1.5s。

**代价与可选项（下一轮决策）**：把「删 out/ctl」的 rc 严格当判据（文件此刻必然存在，rc≠0 即真失败），
可以省掉最后那次目录清单（−0.35s/批）；但「删除失败」就退回到「靠 rc 判」而不是「靠清单核验」。
本轮按协调方的要求选了更强的「清单核验」，并把代价如实列出。

## N4 超时迟写（真机）

`timeout=14`（host bound 19s）+ 一个 22s 才写结果的 runner：宿主 19s 放弃，报
`NOT replayed; late_write_possible=true; cleanup={…}`；再观察 9s 后目录里**确实出现**
`<nonce>.ctl` 与 `<nonce>.out`（迟写），清单如实记录随后显式删除并复核为空 —— 不谎称零残留。

## 未测 / 边界

- 未做真并发双批对撞（隔离性由「只删本批 nonce 名字」+ 外批哨兵存活验证）。
- 真实 Kibana/ES 与站点耗时未测（本表毫秒只是本机传输+清理能力）。
- 合入仍需 skill owner 解锁 `browser-cdp-control`（仍在 `locked(38)`），本轮未解锁、未安装。

## 复跑

```bash
cd task/ego-5s/web41
python3 tests/negatives.py                      # 10 项：旧版失败/新版拒绝
python3 tests/run_v41.py                        # 13 项：隔离/脱敏/真空冷测×2形态/N4 迟写
python3 tools/bench5.py --variant fast --scenario all --rounds 6 --out evidence/regression-v41.json
```

---

# 追加：按协调方复查意见的修正（残留复查 / fast_cleanup 终态 / 分帧单文件 / 公网禁用）

## A. 失败残留与 fast_cleanup（msg_c10645b1b83e）

| 问题 | 修正 | 证据 |
| --- | --- | --- |
| 失败路径留下本批残留，且下一次成功调用**不会**回收（per-call 只删自己） | `_fast_reclaim` 增加**限时重试**（默认 3 次、每次间隔 0.4s、总上界 `max(6s,min(timeout/2,12s))`），且只在「执行已确认结束 + 残留归属可证（文件名以本批 nonce 开头）」时重试；终态三选一 `cleaned / not_cleaned / unverified`，不再有布尔假成功 | `evidence/reclaim-audit.json`（`清洁 2 次尝试`、`重试后仍残留->not_cleaned`、`执行状态未知->unverified+not_cleaned+may_reappear`） |
| 探测失败被当成「没有残留」 | 清单命令 `rc!=0` 或输出里没有 `Directory list:` 一律判 `probe_failed -> unverified`，不再算 cleaned | 同上（`探测失败 -> ok=False 且带 probe_error`） |
| `fast_cleanup` 用 delete 返回码报 DELETED（删失败也报成功） | 改成**删完再探测目录**：`DELETED / STILL_PRESENT / UNKNOWN`，只有复核确认不存在才 `verified=true`；探测异常单独归 `UNKNOWN` | 同上（旧版 DELETED / 新版 STILL_PRESENT / 探测失败 UNKNOWN） |
| 模拟桥替代前导不能证明真实启动失败 | 真实 `bash`（5.3.20）+ `sed` 下验证 `_fast_boot` 载入 `vr/put_f/get_f/load_cfg` 均为函数；并给 `_fast_boot` 加前置断言：vm.sh 不可读或 `vr` 未定义时 `BOOT_FAIL`（rc 97/98）**以 shell 层错误退出**，不再静默变成 guest 结果 | `evidence/reclaim-audit.json`（4 项 shell/boot 断言） |

## B. 分帧单文件（单变量尝试，仅自建 file 本地页）

协调方要求「本批控制记录与结果用严格分帧封装为同一文件，由可信外壳写尾，绑定 nonce 与精确长度，正文不可伪造；保留清单核验与全部负例」。

- 实现：外壳在 ego 退出、删完本批 js/marker 后，用 `for %%A in ("%O%") do set "BODYLEN=%%~zA"` 取**追加前的精确字节数**，再 `>> "%O%" echo EGO5S_FRAME <nonce> <BODYLEN> <js_gone> <marker_gone>`；nonce 来自 `%~n1`（本批脚本文件名）。
- 宿主：一次回传（1 次 VMCI）→ 取**最后一条** `EGO5S_FRAME` → 校验 ①nonce 等于本次 nonce ②声明长度等于该尾行的字节偏移 → 通过才认为「两文件确已消失」；随后删该文件 + `listDirectoryInGuest` 核验本批 nonce 前缀零残留（**保留清单核验，未退回 rc 判据**）。
- 正文不可伪造：页面既不知道 nonce（不在页面上下文里），也不知道自己的绝对字节偏移；中段伪造只会被「取最后一条 + 偏移必须等于声明长度」拒掉（`tests/frame_safety.py` 7/7，含缺尾/nonce 不符/长度不符/中段伪造四种）。
- 调用数：5 次 → **3 次**（回传、删除、清单）。

| 单变量对比（自建本地页） | 冷（同批 goto+读，2 次） | 暖复用（5 次） |
| --- | --- | --- |
| 分帧单文件（新，默认） | 6468 / 7096 ms | 4841 / 3380 / 3612 / 3503 / 3684 ms |
| 两文件（旧，`EGO_LITE_FRAME=0`） | 6025 / 6130 ms | 6226 / 4166 / 4222 / 4267 / 4251 ms |
| 结论 | **冷样本没有改善**（噪声内偏慢，2 样本不足，如实保留） | **暖路径稳定改善 ~0.7s**（中位 3.6s vs 4.2s），且全部 ≤5s |

判定：**采纳分帧**（暖路径有实质收益、安全性由偏移+nonce+清单三重绑定保证、两文件层保留在 `EGO_LITE_FRAME=0` 可回退、全部负例与真机 13/13 仍绿）。冷路径未改善 → 冷启动仍然是 **6.0–7.1s 超限**，不下调、不预热。

## C. 公网禁用

`tools/bench5.py` 现在**默认不跑 public**，必须显式 `--allow-public` 才执行（无该参数时 `--scenario all` 自动剔除、`--scenario public` 直接返回 2）。上一轮回归里确实混入了公网 example.com（`evidence/regression-v41.json` 里 public 那一档 6 轮），此后**不再跑**任何真实站点；该档数据保留但标注为「真实站点，已禁用」。

## D. 证据与哈希绑定、未验项

- `evidence/manifest.json`：候选 `ego_lite_vm.py 8febfde0…`、`ego_web.py`、baseline、`diff/merge.diff` 的 sha256 + 每个证据文件的 sha256；本轮所有 JSON 内也写入 `candidate_sha256`（JSONL 回归文件除外，其哈希在 manifest 里）。
- 未验项（单列）：①冷启动路径未改善（2 样本，需更多样本才能定论）；②`fast_cleanup` 的 STILL_PRESENT 只在脚本化桥里验证过，真机没有制造「删目录失败」的场景；③分帧的伪造性只做了纯函数级断言（页面侧无法得知 nonce/绝对偏移这一性质已固化在断言里），未做「恶意 runner」威胁模型；④未做真并发双批对撞。

---

# 中断恢复记录（磁盘写满事故后的核对，未重跑任何测量）

## 事故与恢复

- 原因：上一轮用 `cat diff/*.diff > diff/merge.diff` 时，通配把**目标文件自己**也包含进去，逐次自我追加到 **57 GB**，把宿主磁盘写满（剩余 119 MiB）。
- 处置：只删除该失控文件；现宿主可用 **54 GiB**。随后**显式指定两个源文件**重新生成：`cat ego_lite_vm.diff ego_web.diff > merge.diff`（59,002 字节）。
- 按协调方要求做了「不重跑原命令、不重做已完成步骤」的完整性核对：
  1. 独立临时文件（`mktemp /tmp/mgcheck.XXXXXX`，59,002 B ≤ 1 MiB）承接「两具名源文件的拼接」；
  2. 与现存 `merge.diff` 比对 sha256：`b5cbce626772d58e…` **完全一致**，故**不需要改写**（未触发替换）；
  3. inode 互不相同：`ego_lite_vm.diff 193488321`、`ego_web.diff 193488322`、`merge.diff 193495687`；
  4. 回放校验（此前已做、结果保留）：`patch -p2` 到 baseline 副本后与候选**逐字节一致**（`ego_lite_vm 8febfde0…`、`ego_web ec66227b…`）。
- 过程核对：无 `vmrun`/`vm.sh`/本任务脚本的残留进程；未清盘、未动他人文件。

## 已有核查结论（只读取，未重跑）

| 证据 | 结论 | 绑定 |
| --- | --- | --- |
| `evidence/reclaim-audit.json` | **14/14**：失败残留限时重试（cleaned/not_cleaned/unverified）、探测失败不算已清理、`fast_cleanup` 终态 STILL_PRESENT、真实 bash 5.3.20 + `_fast_boot` 载入 `vr/put_f/get_f/load_cfg`、`BOOT_FAIL` rc 97/98 | `candidate_sha256=8febfde0…` |
| `evidence/frame-safety.json` | **7/7**：真尾接受、缺尾/nonce 不符/长度不符/中段伪造全部拒绝 | 同上 |
| `evidence/negatives.json` | **10/10**（两文件层 `EGO_LITE_FRAME=0`）：旧版假成功、新版拒绝 | 同上 |
| `evidence/v41-checks.json` | **13/13**（分帧层真机）：外批哨兵存活、脱敏、真空冷测×2 形态、末次无残留、N4 迟写如实记录 | 同上 |
| `evidence/frame-ab.json` | 14 次单变量：暖 3.5–3.7s（分帧）vs 4.2–4.3s（两文件）；冷 6.5–7.1s vs 6.0–6.1s（无改善，如实保留） | 同上 |
| `evidence/manifest.json` | 候选/基线/diff/每个证据文件的 sha256；`diff_merge=b5cbce62…` | — |

## 候选与未验项（当前终态）

- 候选：`ego_lite_vm.py 8febfde086aae92cfcb1531e0edded952715dd31004472303a78c75cab420a82`、`ego_web.py ec66227bc2f5534243443759afd5c06d34f78d070cbe4037b374968f7e6721e4`；`diff/merge.diff b5cbce626772d58e…`（59,002 B）。
- 未验项（单列）：①冷启动路径未改善（2 样本，需更多样本）；②`fast_cleanup` 的 STILL_PRESENT 只在脚本化桥验证，真机未制造「删目录失败」；③分帧伪造性只做纯函数级断言，未覆盖恶意 runner 威胁模型；④未做真并发双批对撞；⑤public 档历史数据保留但已禁用，不再作为任何结论依据。
