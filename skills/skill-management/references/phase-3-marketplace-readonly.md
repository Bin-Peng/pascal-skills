# skillManage 阶段 3 Marketplace 与只读更新候选验收记录（2026-12-22）

本记录对应 `scripts/skill_assets.py` 的统一 Provider 层、`scripts/skill-browser.py` 的统一端点/页面，以及复用的 `scripts/skill_market.py` 市场与网络实现。

## 实现范围

- **统一 Provider 接口**：`Provider.browse()/search()/detail()/update_check()`，统一返回规范化的市场条目 / 更新候选；不支持的能力返回 `supported=false` + `error_code`，不伪造数据。
- **已接入 Provider**：
  - `pascal_local`：本机公共池 / Bot / 项目 Skill，按已安装视图浏览、搜索、详情；更新候选只做本地树哈希与安装索引比较。
  - `skills.sh`：复用 `skill_market.skills_sh_list()`（HTML RSC `initialSkills` + 磁盘缓存）；阶段 3 浏览/搜索/详情/更新检查走统一接口。
  - `anthropics`：复用 `skill_market.anthropics_list()` + GitHub tree/raw + ETag 缓存。
  - `harnesskit_marketplace`：D3 未定，默认 `unverified`；无真实来源证据时不请求网络、不构造地址或数据。允许后续通过 `~/.agents/skill-manage/providers.json` 显式配置，但当前仍返回 `unverified`。
- **统一更新候选**：`GET /api/provider/updates` 汇总 `update_available / up_to_date / unknown_source / local_modified / uncheckable`（缺失目录 `missing`），只读、`auto_apply=false`，不写安装索引。
- **统一端点**：`GET /api/providers`、`GET /api/provider/browse`、`GET /api/provider/search`、`GET /api/provider/detail`、`GET /api/provider/updates`。
- **页面**：市场页签新增统一 Provider 导航、Provider 浏览/详情、统一更新候选（只读）；原市场面板的安装/更新/卸载流程与字段未改。
- **脱敏**：Provider 返回的 URL 经 `sanitize_source_url` 处理；恶意 URL 的 userinfo/query/fragment 不出现在页面、API、缓存或导出。

## 本机真实只读验收（2026-12-22）

执行：

```bash
python3 -B skills/skill-management/scripts/skill-browser.py --export /tmp/skillmanage-phase3.html
python3 -B - <<'PY'
import sys; sys.path.insert(0,'skills/skill-management/scripts')
import skill_assets as sa
print(sa.filter_assets(sa.scan_all()['assets'], asset_type='skill')[:1])
PY
```

统一 Provider 本机结果（使用现有真实缓存，`refresh=false`，不新增网络请求）：

| Provider | capabilities | 浏览结果 |
| --- | --- | --- |
| `pascal_local` | browse/search/detail/update_check | 94 个已安装 Skill |
| `skills.sh` | browse/search/detail/update_check/download_plan | 568 条（all-time 缓存） |
| `anthropics` | browse/search/detail/update_check/download_plan | 19 条（GitHub tree 缓存） |
| `harnesskit_marketplace` | 全部 `false` | `unverified` / 未配置占位 |

统一更新候选（`provider=all`，只读）：94 条；其中 `unknown_source` 94（本机尚无市场安装索引记录），`update_available=0`、`up_to_date=0`、`local_modified=0`、`uncheckable=0`、`missing=0`。该结果不修改任何安装目录或索引。

现有五类扫描保持阶段 2 结果（Skill 94、MCP 20、Plugin 57、Hook 25、CLI 21；总计 217），未回归。

## 网络边界与降级（离线夹具 + 真实缓存）

- 出站主机白名单沿用 `skill_market.ALLOWED_HOSTS`（www.skills.sh、skills.sh、api.github.com、raw.githubusercontent.com、github.com、codeload.github.com、objects.githubusercontent.com），仅 HTTPS；重定向经 `_SafeRedirect` 再次执行同一白名单校验。
- 网络不可达：统一 Provider 返回 `ok=false`、`error_code=upstream_error` 与可读错误（不出现凭据）。
- GitHub 限流/403/429：`github_json` 在存在旧缓存时返回 `cached=true, stale=true` + 可读提示；无缓存时返回明确错误。
- 缓存离线浏览：skills.sh / anthropics 在有磁盘缓存且未强制刷新时不发起网络请求，并标注 `cached=true`。
- 阶段 3 自动化测试中的恶意 URL（userinfo/query/fragment 含假凭据）在 Provider 列表、详情、API、页面与导出中均不出现原文。

## 与现有 skillManage 市场对照

| 能力 | 现有市场面板（阶段 3 保留） | 统一 Provider（阶段 3 新增） |
| --- | --- | --- |
| skills.sh 浏览/搜索/详情 | `/api/market`、`/api/market/detail` | `/api/provider/browse|search|detail` |
| anthropics 浏览/搜索/详情 | `/api/market`、`/api/market/detail` | `/api/provider/browse|search|detail` |
| 安装/更新/卸载 | 原 `/api/market/plan|install|update|uninstall` + token/同源/备份/回滚不变 | 不提供写操作，仅只读浏览/详情/更新候选 |
| 更新检查 | `/api/market/updates`（原有实现） | `/api/provider/updates` 统一候选状态，复用同一比较基础 |
| 安装计划字段 | 原有 `provider/repo/skill_id/source_prefix/source_url/commit/target/files/tree_hash` 保留 | 不改变原字段；只读条目展示来源、版本/commit、安装状态、更新时间 |

## D1–D8 的默认假设（阶段 3）

| 编号 | 采用的可逆默认 |
| --- | --- |
| D1 | 五类只读扫描已就绪；Marketplace 只读 Provider 先行，写操作不进入阶段 3 |
| D2 | MCP/Plugin/Hook/CLI 写语义未定，保持只读；不自动启用/禁用 |
| D3 | HarnessKit Marketplace 无已验证来源，保持 `unverified`；不把 Smithery 等未经确认来源写入网络白名单 |
| D4 | 写目标与现有 Skill 白名单不变；阶段 3 不新增配置写入 |
| D5 | 行为参照 + Python 独立实现，不复制 Rust/Tauri 代码 |
| D6 | 版本源与运行副本保持只读；不回写 `pascal-skills` 或其他来源仓库 |
| D7 | 同实体按既有归并规则展示；市场同名条目不做自动覆盖 |
| D8 | 已知例外继续 info 降级，不自动清理 |

## 验证命令与结果

```bash
python3 -B -m unittest discover -s skills/skill-management/scripts/tests -t skills/skill-management/scripts -v
# 26 tests OK
python3 -m unittest tests/registry/test_audit.py
# 24 tests OK
python3 -B skills/browser-cdp-control/tests/offline_selftest.py
# 43 checks run, 0 failed
bash skills/skill-management/scripts/skill-audit.sh --source "$PWD/skills"
# exit 0
python3 -B -m py_compile skills/skill-management/scripts/*.py skills/skill-management/scripts/tests/test_skill_assets.py
node --check <页面提取脚本>
git diff --check
```

环境：Python 3.14.6；无 `cargo`/`rustc`；`--export` 与统一 Provider 浏览均无需 Rust/Tauri。

## 已知限制与后续

- 阶段 3 未接入 HarnessKit Marketplace 的真实外部来源（D3 待定）；未验证来源不发起网络请求。
- 更新候选为只读视图，不自动执行安装/更新/卸载，也不批量刷新远程仓库；写操作仍由原市场面板显式计划+确认路径承担。
- `skills.sh` 官方 API 需要 Vercel OIDC token，本机沿用页面内嵌数据解析；上游页面结构变化会返回可读错误或旧缓存降级。
- `anthropics` 无 token 时受 GitHub 60 次/小时限流影响；已有磁盘缓存可降级浏览。
- WeChat/Lark/DWS 等额外 CLI 市场与 Agent-first CLI 市场未纳入（D3/D1 后续确认）。
