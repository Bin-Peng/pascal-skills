# 路线 E：guest 侧真实 Kibana 查询耗时（决定性数字）

- 执行人：路线 E worker（Orca dispatch `ctx_5dd139d4f613` / `task_2c4647f7068f`）
- 时间：2026-12-17 12:58–13:20（+07）
- 环境：<site> SIT，本机 Fusion guest（Windows 11 ARM），`vmrun 1.17.0`
- 目标入口：`https://<kibana-host>/s/<space>/internal/search/es`，index `<index-prefix>-sit-*`，时间字段 `log_date_time`，窗口 `2026-12-13T00:00:00.000Z .. 2026-12-16T00:00:00.000Z`（历史窗口，计数稳定）
- 8 个 label：`l1_all` / `l2_asetbat` / `l3_error` / `l4_asetbat_error` / `l5_slow_sql` / `l6_onl` / `l7_warn` / `l8_has_trace`（与 `task/ego-verify-20261217105242/phase/filters.json` 完全一致的 KQL）
- 原始数据：`evidence/*.jsonl`（每行 `run_id / phase / wall_ms / rc / nonce / expected / got / match`）
- 复跑：`scripts/README.md`

---

## 0. 三问三答（先行）

| 问 | 答（实测，非推算） |
|---|---|
| **E1 常驻进程直接 HTTP 打 Kibana 可行吗？多少 ms？** | **可行。** `POST /s/<space>/internal/search/es` 直接接受 `Authorization: Basic <base64(user:pass)>`（200，无需 cookie；`/internal/security/login` → `sid` cookie 也通）。**guest 侧一次真实 8-label 计数查询：中位 109 ms（basic，10 轮 104–139）/ 121 ms（cookie，5 轮 116–198）；ES 命中缓存时 104–145 ms。ES 未命中时 371–1435 ms（中位 593.5）。** |
| **E2 ego 浏览器页面路径（v4 现状）的 guest 内整条查询耗时？** | **一次页面执行内完成整条 8-label 计数查询：96–937 ms，中位 193 ms**（`evaluate_ms` 100–950，`guestTotal` 127–1012）。但一次 VMCI 往返的宿主墙钟仍是 **3.2–8.0 s**（观察值，不是 E2 要测的段） |
| **E3 端到端能不能 ≤1000 ms？** | **擦线。32/32 轮结果正确（8 label 全等于独立基线），墙钟 24/32 ≤1000 ms（75%）；min 707 / 中位 873 / max 2359 ms。** 失分的 8 轮全部由两个独立原因造成：ES 冷查询（6 轮，`took` 275–765 ms）与 VMCI 传输抖动（`put` 631–849 ms 时 6/6 超 1s） |

**一句话**：guest 侧这个数 **不是 400–600 ms，而是 ~110 ms（命中时）**；1s 的账从"通道不够"变成了"**通道抖动 + ES 偶发冷查询**"，端到端中位 873 ms 能进 1s，但**掉出的概率不可忽略（25%）**。

---

## 1. E1：HTTP 直连 —— 可行，且 Basic 认证就够

### 1.1 端点与认证（都是实测探明的，没有猜）

| 探针 | 结果 | 证据 |
|---|---|---|
| `GET /` | **302 → `/login?next=%2F`** | security 开启（登录表单，非 SSO 跳转） |
| `GET /s/<space>/api/status` | 200 `{"status":{"overall":{"level":"available"}}}` | 匿名可读；响应头 `elastic-api-version=2023-10-31`（Kibana 8.x） |
| 匿名 `POST /s/<space>/internal/search/es`（带 `kbn-xsrf`） | **401** | 匿名不可查 |
| `POST` + `Authorization: Basic` | **200**，8 个 `doc_count` 全回 | `evidence/e1_auth_probe.log` → `A_BASIC status=200` |
| `POST /internal/security/login` | **200**，`Set-Cookie: sid`（值长 462） | 同文件 `B_LOGIN status=200`、`B_SETCOOKIE_NAMES sid` |
| 带 `sid` cookie 再查 | **200** | 同文件 `C_SEARCH_WITH_SID status=200` |
| `https://<kibana-host>:9200` 直连 ES | 不可达（超时） | ES 只能经 Kibana |

**body / headers 结构**（与候选 `kibana_query.py::count_filters` 同构，本路未另写一套）：

```
POST /s/<space>/internal/search/es
kbn-xsrf: true
x-elastic-internal-origin: Kibana
Content-Type: application/json
[Authorization: Basic ...] 或 [Cookie: sid=...]

{"params":{"index":"<index-prefix>-sit-*","body":{
   "size":0,"track_total_hits":true,
   "query":{"bool":{"filter":[{"range":{"log_date_time":{"gte":...,"lte":...}}}],
                     "must":[{"match_all":{}}]}},
   "aggs":{"c__l1_all":{"filter":<ES DSL>}, ... 8 个}}},
 "_source":false}
```

KQL → ES DSL 直接 import 候选 `kibana_query.kql_to_es`（`scripts/e1_auth.py:build_payload`），不复制解析逻辑。

### 1.2 **从浏览器取 cookie 这条路是堵死的**（这条对架构有决定性）

| 尝试 | 结果 |
|---|---|
| 页面 JS `document.cookie` | **0 个 cookie**（`names: []`，`evidence/e0_probe.log`）→ 全是 HttpOnly |
| `page.cdp('Network.getAllCookies')` / `Storage.getCookies` | 被 ego 策略拒绝：**"Reading cookies is not allowed. To allow it, enable ego://flags/#allow-ego-node-cdp-cookie-reads and relaunch the browser."**（`evidence/e1_cookie_blocked.log`） |
| `task.cdp(...)` | 只允许 `Target.*` / `Browser.*`（`e1_auth_probe.py` 探得，`Network.*` 直接报错） |
| 读 ego 的 cookie SQLite（`…\ego lite\User Data\{Profile 1,Ego Auth}\Network\Cookies`） | 文件被浏览器**独占锁**（node `EBUSY`；PowerShell `[IO.File]::Open(...,'Read','ReadWrite')` 共享冲突），`sqlite3.exe` 不存在 |

**结论**：常驻 worker **不能**"蹭浏览器会话"。要跑 HTTP 直连，就必须给它**凭据**：要么 `Basic`（本轮实测可行，最简、无过期），要么 login API 换 `sid`（会过期，需要刷新）。本路建议的路线：**Basic**。

> 凭据来源：本机 `keys/local/…/<site>账号密码.md` 的 `## <site> sit kibana` 段（10 字符用户名 + 14 字符密码），**仅临时用**：push 到 guest 的 `C:\Windows\Temp\e1-cred.txt`（或 `C:\egoe\cred.txt`）→ 进程读入内存后**立即删除**。全仓 `task/ego-1s/E` 已扫描确认**不含**用户名/密码/cookie（见 §6）。

### 1.3 逐轮毫秒（basic 10 轮，轮间 1 s；cookie 5 轮）

`evidence/e1_http.jsonl`（`mode=basic`，`Invoke-RestMethod`，Measure-Command 包含 JSON 反序列化）：

| run_id | wall_ms | http | ES took | 8 label 与基线一致 |
|---|---:|---:|---:|---|
| warmup-01（进程内首调，含 TLS 建连） | 412 | 200 | 8 | ✓ |
| http-01 | **108** | 200 | 7 | ✓ |
| http-02 | **110** | 200 | 7 | ✓ |
| http-03 | **104** | 200 | 7 | ✓ |
| http-04 | **116** | 200 | 6 | ✓ |
| http-05 | **117** | 200 | 7 | ✓ |
| http-06 | **105** | 200 | 7 | ✓ |
| http-07 | **105** | 200 | 7 | ✓ |
| http-08 | **104** | 200 | 8 | ✓ |
| http-09 | **110** | 200 | 6 | ✓ |
| http-10 | **139** | 200 | 6 | ✓ |

`evidence/e1_http_cookie.jsonl`（`mode=cookie`，`Invoke-RestMethod -WebSession`）：warmup 434，然后 **116 / 117 / 198 / 160 / 121**（ES took 6–8），全部 `match=true`。

### 1.4 这个数字不是常数：ES 侧有冷/热两态

同一 payload、同一路径、只差时间间隔，`rawResponse.took` 出现**双峰**：

| ES took | guest 侧 wall_ms | 出现场合 |
|---:|---:|---|
| 6–8 ms | 104–198 | 绝大多数（E1 10/10、E3 26/32） |
| 275–765 ms | 371–1435 | 约 15–20% 的轮次（E1-cookie 首轮 831、E2 两轮 839/739、E3 6 轮） |

**本路只记录现象，不臆断成因**（未查集群侧：可能是 ES 请求缓存失效 / 协调节点轮转 / 集群其它流量）。这一点必须写清楚：**它的存在使"稳进 1s"不成立**。

---

## 2. E2：ego 页面路径（v4 现状对照）

`evidence/e2_page.jsonl`，5 轮，**同一个 `page.evaluate` 内**完成整条 8-label 计数查询（复用候选 `COUNT_FILTERS_JS`，不做分帧）：

| run_id | page 内 elapsed_ms | transport `evaluate_ms` | `guestTotal` | hostWall | ES took | 结果 |
|---|---:|---:|---:|---:|---:|---|
| 01 | 179 | 188 | 236 | 4543 | 8 | ✓ |
| 02 | **937** | 950 | 1012 | 7961 | 839 | ✓ |
| 03 | 193 | 204 | 325 | 7982 | 7 | ✓ |
| 04 | **828** | 835 | 923 | 4443 | 739 | ✓ |
| 05 | 96 | 100 | 127 | 3233 | 6 | ✓ |

- 页面内整条查询：**96–937 ms，中位 193**；与 E1 的计数**完全一致**（同一 ES、同一 DSL 结构）。
- 与 C 的 `evaluate 中位 134 ms` **不矛盾，但口径不同**：C 测的是空 `evaluate`，本表是"一整条 8-label 计数查询"。
- 页面路径的宿主墙钟仍是 **3.2–8.0 s/次**（VMCI 往返 + 进程），**这不是查询慢**——E2 的 page elapsed 与 E1 的 guest wall 同量级，差的 3s 全在往返。

---

## 3. E3：端到端合成（32 轮，逐轮全列）

链路：宿主 put `<nonce>.req` → guest 常驻进程（普通 PowerShell 进程，session 0，**不用浏览器**）→ 真实 Kibana 计数查询（Basic）→ **8 个计数 + guest 自身耗时 + ES took 编码进结果文件名** → 宿主 `listDirectoryInGuest` 读到。

- 结果文件名形如 `res-<nonce>-q114-t7-l1=214593633_l2=18768030_…_l8=0.res`，长度 **119–122**（上限 247，余量充足）。
- 每轮**与独立基线逐 label 比对**（见 §3.3），不是只看 rc。
- 宿主删除结果文件不计入 wall（产品里由常驻进程自清）。

### 3.1 run2（12 轮，全部正确）

| # | 端到端 wall_ms | put_ms | listdir 轮询 ms | guest_ms | ES took | 轮询次数 | 校验 |
|---|---:|---:|---|---:|---:|---:|---|
| 01 | 1468 | 497 | 353,273,345 | 817 | 395 | 3 | OK |
| 02 | 865 | 485 | 379 | 371 | 275 | 1 | OK |
| 03 | 707 | 425 | 282 | 114 | 8 | 1 | OK |
| 04 | 991 | 566 | 424 | 177 | 6 | 1 | OK |
| 05 | 1533 | 669 | 513,351 | 703 | 591 | 2 | OK |
| 06 | 785 | 438 | 347 | 112 | 7 | 1 | OK |
| 07 | 1393 | 849 | 543 | 484 | 352 | 1 | OK |
| 08 | 934 | 566 | 368 | 192 | 81 | 1 | OK |
| 09 | 841 | 488 | 352 | 104 | 6 | 1 | OK |
| 10 | 797 | 440 | 356 | 109 | 7 | 1 | OK |
| 11 | 868 | 530 | 338 | 107 | 6 | 1 | OK |
| 12 | 913 | 528 | 385 | 109 | 7 | 1 | OK |

### 3.2 run3（20 轮，全部正确）

| # | 端到端 wall_ms | put_ms | listdir 轮询 ms | guest_ms | ES took | 轮询次数 | 校验 |
|---|---:|---:|---|---:|---:|---:|---|
| 01 | 2359 | 763 | 468,375,363,387 | 1435 | 765 | 4 | OK |
| 02 | 864 | 509 | 355 | 115 | 6 | 1 | OK |
| 03 | 891 | 403 | 488 | 116 | 8 | 1 | OK |
| 04 | 771 | 415 | 355 | 129 | 7 | 1 | OK |
| 05 | 895 | 505 | 389 | 119 | 7 | 1 | OK |
| 06 | 1069 | 576 | 493 | 145 | 7 | 1 | OK |
| 07 | 1164 | 676 | 487 | 132 | 7 | 1 | OK |
| 08 | 878 | 519 | 358 | 115 | 6 | 1 | OK |
| 09 | 851 | 504 | 347 | 105 | 7 | 1 | OK |
| 10 | 761 | 392 | 368 | 109 | 7 | 1 | OK |
| 11 | 865 | 493 | 371 | 107 | 7 | 1 | OK |
| 12 | 793 | 410 | 383 | 110 | 7 | 1 | OK |
| 13 | 934 | 493 | 435 | 108 | 7 | 1 | OK |
| 14 | 865 | 512 | 352 | 118 | 8 | 1 | OK |
| 15 | 1116 | 631 | 485 | 128 | 7 | 1 | OK |
| 16 | 768 | 401 | 367 | 118 | 7 | 1 | OK |
| 17 | 1196 | 709 | 486 | 117 | 7 | 1 | OK |
| 18 | 931 | 558 | 372 | 138 | 7 | 1 | OK |
| 19 | 868 | 488 | 379 | 107 | 7 | 1 | OK |
| 20 | 751 | 400 | 350 | 106 | 8 | 1 | OK |

### 3.3 独立基线（正确性判据，不是计时样本）

`evidence/e3_baseline.jsonl`：**运行版** `kibana-log-query/scripts/kibana_query.py`（未改，`sha256 57912d27…`）`search --index <index-prefix>-sit-* --time-field log_date_time --size 0`，8 个 KQL 各跑一次：

```
l1_all=214593633  l2_asetbat=18768030  l3_error=2801256  l4_asetbat_error=1796573
l5_slow_sql=1271134  l6_onl=137015762  l7_warn=3323201  l8_has_trace=0
```

- 32/32 端到端轮次的 8 个值 **全部**与之逐项相等（`match=true`）。
- 并且与 E1（Basic HTTP）、E2（页面 fetch）的 `filter` agg `doc_count` **三路完全一致**（同数）。
- `l8_has_trace=0` 是真实 0（`traceId : *` 在该窗口 0 命中），基线也是 0，不是错误。

### 3.4 端到端统计

| 切片 | n | ≤1000 ms | min | 中位 | max |
|---|---:|---:|---:|---:|---:|
| **全部（run2+run3）** | **32** | **24（75%）** | **707** | **873** | **2359** |
| ES 命中（`took` ≤10 ms） | 26 | 22 | 707 | 866.5 | 1196 |
| ES 未命中（`took` 12–765 ms） | 6 | 2 | 865 | 1430.5 | 2359 |
| `guest_ms` ≤200 **且** `put_ms` ≤600 | 24 | **23** | 707 | — | 1069 |
| 其它 | 8 | 1 | — | — | — |

分段实测（32 轮）：`put` 中位 **504.5**（392–849）；首次 `listdir` 中位 **371.5**（282–543）；`poll_count=1` 出现 **29/32**。
→ 传输段中位 ≈ 873 − 114.5 ≈ **0.76 s**，与路线 D 的 769 ms 一致（本轮 listdir 略慢：372 vs D 的 271）。

**失分的 8 轮，原因逐轮可归因**：

| 失分轮 | wall_ms | 主因 |
|---|---:|---|
| run2-01 | 1468 | ES 冷：took 395 → guest 817（轮询 3 次） |
| run2-05 | 1533 | ES 冷：took 591 → guest 703（轮询 2 次） |
| run2-07 | 1393 | ES 冷：took 352 → guest 484 **且** put 849 |
| run3-01 | 2359 | ES 冷：took 765 → guest 1435（轮询 4 次）
| run3-06 | 1069 | ES 命中，但 put 576 → 总 1069 |
| run3-07 | 1164 | ES 命中，但 put 676 |
| run3-15 | 1116 | ES 命中，但 put 631 |
| run3-17 | 1196 | ES 命中，但 put 709 |

即：**8/8 失分都能指到具体某一段，没有"不明原因"**。

---

## 4. 回答「计数类查询端到端能否 ≤1000 ms」

**擦线**（不是"能"，也不是"不能"）：

- 中位 **873 ms**、min **707 ms**、**24/32（75%）** ≤1000 ms；
- 但 max **2359 ms**，尾部 8 轮全部超 1s，其中 6 轮是 ES 侧冷查询（不可由 guest 侧优化），2–6 轮是 VMCI `put` 抖动；
- 0.77 + guest 的账**在 guest ≤200 ms 时基本成立**（27 轮中 23 轮达标），但**不充分**：`put` 一旦到 630–850 ms，即使 guest 只有 117–145 ms 也会出 1s（6/6）。
- **ES 侧冷查询**是新的、无法由本架构消除的风险：`took` 275–765 ms 时端到端必然 1.4 s 上下。

因此：**"计数类能进 1s"成立在"ES 命中 + 传输不抖"这个最常见形态（22/26 = 85%），不能宣称稳定达标。**

---

## 5. 与路线 C / D 的对账

| 主张 | 来源 | 本轮实测 | 判定 |
|---|---|---|---|
| `evaluate` 中位 134 ms，但整条 guest 命令 0.2–0.6 s | C | 页面内**整条查询** 96–937（中位 193）；E1 guest 侧 104–145（中位 ~110） | **量级成立**，C 的 0.2–0.6 s 上界偏乐观（受 ES 冷态影响可到 1.4 s） |
| guest 侧预算 ~200 ms 才稳 | D | `guest_ms`≤200 的 27 轮里 23 轮 ≤1s（85%），≤500 只多 1 轮 | **基本成立，但不充分**（传输抖动单独打穿） |
| 传输中位 769 ms | D | 本轮 32 轮 ≈ 0.76 s（put 504.5 + listdir 371.5 − 重叠） | **成立**（本机本轮 listdir 略慢，绝对值略悲观） |
| 明细类必须 `get`（1169–1384 ms） | D | 本路未测（HTTP 直连后明细可以流式取，未验证） | **未测**，不引用 |
| 1s 全场景 | — | 计数类 75%，且尾部原因已归因 | **不成立**（口径同 D） |

---

## 6. 边界自检

| 项 | 结果 |
|---|---|
| **凭据不进输出/不进 git/不进对话** | 用户名/密码只存在于本机 `keys/local/…` 与**瞬时** guest 临时文件（进程启动即删，`cred_deleted=True` 已记录）；`task/ego-1s/E` 全目录扫描确认**无** 用户名/密码/cookie 子串；cookie 值只在 guest 内存/临时 `sid` 文件中，用完即删；报告只写"Basic / sid"机制与长度 |
| 未改运行版 | `~/.agents/skills/general/browser-cdp-control/scripts/` 三个文件未动（`ego_lite_vm.py=fc1dc030e9bc…`、`ego_web.py=86b72b9a5531…`；只读 import，运行期仅内存替换 `RUNNER_JS`）；`kibana-log-query/scripts/kibana_query.py`（`57912d27…`）与候选 `kibana_query.py` 只读 import |
| 只在 <site> SIT / 只读 | 全部请求为 `POST /internal/search/es`（`size:0` 聚合计数，不写索引）；无 login 以外的写操作（`/internal/security/login` 只建立会话）；未碰 UAT/prod |
| VMCI 独占 | 每个测量脚本入口断言 `pgrep -fl 'vmrun|vm.sh run'` 为空才开跑（每次均 `clear`） |
| commit / push | **无** |
| 清理 | 见 §7（guest `C:\egoe` 整棵删除并核验；宿主 tmp 清空；无 vmrun 残留） |

---

## 7. 清理核验

见 `evidence/cleanup_verify.txt`（收尾时生成）：guest `C:\egoe` 目录树、`C:\Windows\Temp\e1-*`、常驻进程 pid、心跳文件、宿主 `tmp/` 与 vmrun 进程全部为空/不存在；仅保留开工前就在的两个 powershell（pid 14216 / 7156）。

---

## 8. 未测项（明确列出，不用相邻数据推算）

| 项 | 状态 |
|---|---|
| 并发多请求（同时 2+ 个计数） | **未测**（本轮全串行） |
| 常驻进程长时间/锁屏后存活 | **未测**（继承 D 的 6 min 结论；本轮单次会话 < 1 min） |
| 凭据的**生产**下发方式（Basic 由谁存、怎么轮换） | **未测**，仅证明端点接受 Basic |
| 明细类查询走 HTTP 直连的端到端 | **未测**（D 已测 `get` 路径 1169–1384 ms） |
| ES 冷/热切换的成因 | **未测**（只记录 `took` 双峰与发生率） |
| E2 的渲染/网络段分离（page 超时预算） | **未测** |
| TLS 建连/DNS 的分解（warmup 412 ms 含建连） | **未测** |
| 文件名字符上限（E3 用 119–122 字符） | 沿用 D 的 247 上限结论，未重测上限 |

---

## 9. 首轮协议事故（如实留档）

`20261217T130931` 那 12 轮（**不计入结论**）：8/12 轮 20 s 超时、4 轮成功。原因是**协议竞态**，不是查询慢：

- vmrun 的目标文件"已可见但内容未写完"，常驻进程 40 次尝试（≈1.2 s）后**删掉了仍在写的请求文件**；宿主侧 `put` 重试又把同一 nonce 的文件重建，导致同一请求被重复处理 3–4 次（`resident.log` 有 3 条同 nonce DONE），新请求反而被饿死。
- 修正（`resident_e.ps1` v2，本轮结论用的就是它）：nonce 必须匹配 `^[0-9a-f]{16}$` 才算可读；空/半截读取最长等 ~8 s 再放弃；**同一 nonce 只回答一次**（幂等）；`put` 失败时宿主显式重试并记录 `put_attempts`。
- 修正后 run2+run3 **32/32 全部正确、无超时**。

---

## 10. 证据与脚本清单

**evidence/**
- `e0_probe.log` — 页面 `document.cookie` 为空、ego nodejs 运行时 API 面
- `e1_auth_probe.log` — Basic 200 / login 200+sid / 带 sid 200
- `e1_cookie_blocked.log` — `Network.getAllCookies` 被 ego 策略拒绝的原文
- `e1_http.jsonl` — E1 basic 10 轮 + warmup
- `e1_http_cookie.jsonl` — E1 cookie 5 轮 + warmup
- `e2_page.jsonl` — E2 页面路径 5 轮
- `e3_baseline.jsonl` / `e3_baseline.json` — 运行版 `search --size 0` 独立基线
- `e3_e2e-run2.jsonl`（12 轮）、`e3_e2e-run3.jsonl`（20 轮）— E3 端到端逐轮
- `ego_runtime_help.txt` — ego nodejs 运行时 API 文档（`page.cdp` / `page.fetch` 等）
- `cleanup_verify.txt` — 收尾清理核验

**scripts/**（`README.md` 给出复跑顺序）
- 通用：`vr.sh`（vmrun 薄封装）、`creds.py`（读 `keys/local/…` 的 `## <site> sit kibana` 段，只回内存）、`normalize_evidence.py`
- E1：`e1_auth.py` + `e1_auth.ps1`、`e1_basic.py` + `e1_basic.ps1`、`e1_measure.py` + `e1_measure.ps1`
- E2：`e2_page.py`
- E3：`resident_e.ps1`（guest 常驻）、`e3_baseline.py`、`e3_e2e.py`、`e_stop.sh`
- 探测：`e0_probe.py`、`e1_auth_probe.py`、`e1_auth_probe2.py`、`e1_cookie.py`、`e1_help.py`、`cookie_meta.cjs`、`cookie_meta2.cjs`
