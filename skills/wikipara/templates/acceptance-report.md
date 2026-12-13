<!-- S0 交付（技术方案 §3.3 / §11.2 group3、§11.6）。验收证据模板：验收 worker
     把每条命令的 argv/退出码/stdout/stderr 逐段落进本模板，落
     <ER>/<vid>/<head_before>/acceptance-<run_id>.md（规格 §10.4 组 3 第 1 条：
     plan/verify/rollback 不写记录，其输出由验收 worker 捕获到这里）。 -->
# Acceptance report · {run_id}

- vault: `{vault}`
- vault_id: `{vault_id}`
- head_before: `{head_before}`
- evidence_root: `{evidence_root}`
- skill pack / version: `{pack_path}` / `{skill_version}`
- 日期: {date}

## 命令序列

### {n}. `{argv}`

- exit: {exit_code}
- stdout:

```text
{stdout}
```

- stderr:

```text
{stderr}
```

- 判定: PASS / FAIL（依据规格 §10.x 第 {clause} 条）

## 库内零过程产物断言

- `test ! -d {vault}/runs` → {exit_code}
- 库内 index.md 之外改写集合 == 记录 `evidence_surface.indexes_rebuilt` → PASS/FAIL

## 迁移成本（组 3 第 3 条 / B8 第二异构库）

- 步骤数: {steps}
- 人工决策点: {manual_points}
- 耗时: {duration}
- 失败重试次数: {retries}

## 结论

{conclusion}
