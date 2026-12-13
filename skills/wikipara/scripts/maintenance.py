#!/usr/bin/env python3
"""maintenance.py — wikipara CLI 入口（六子命令）。

切片归属：S0 交付「参数面 + ① check_params」；GATE 的 ②–⑦ 与各子命令执行体
在 S2–S8 落库（技术方案 §4 / 派工单 §4）。未实现分支一律以
NotImplementedError 退出（退出码 70 = EX_SOFTWARE），**绝不产生任何写入**，
保证 S0 骨架对目标库与证据根都是零副作用的。

命令面（技术方案 §4.1；除参数位置外逐字对应规格 §6，参数位置经业主确认——
审批记录第 26 条：check_params 仅参数语法与路径形态，排在挂起判定之前）：

  plan     --vault W [--path P]... [--evidence-root ER] [--json] [--out F]
  apply    --vault W --evidence-root ER [--path P]...
           [--intent {edit,delete,move,archive} --path P]... [--json]
  verify   --vault W --evidence-root ER --run RID [--json]
  rollback --vault W --evidence-root ER --run RID
  install  --vault W [--evidence-root ER] [--source PACK] [--json]
  upgrade  --vault W --evidence-root ER
           {--check | --approve TOKEN | --repair --approve TOKEN}
           [--intent K --path P]... [--json]

加性参数共三条（O1，均为可选、默认关闭，不给时行为与规格逐字一致）：
`apply --intent`（R1）、`upgrade --intent`（B3：给了即 2、零写入）、
`install --source`。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import paths  # noqa: E402
from lib.errors import ExitCode, Refused, WikiparaError  # noqa: E402

PACK = Path(__file__).resolve().parents[1]

INTENTS = ("edit", "delete", "move", "archive")
NOT_IMPLEMENTED = 70  # EX_SOFTWARE：S0 骨架未实现分支的显式出口（零写入）


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="maintenance.py",
        description="wikipara 维护 skill CLI（plan/apply/verify/rollback/install/upgrade）",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_vault(p):
        p.add_argument("--vault", required=True,
                       help="目标库根（绝对路径；无默认、无环境变量回退）")

    p = sub.add_parser("plan", help="只读扫描，产出候选清单（零文件写入）")
    add_vault(p)
    p.add_argument("--path", action="append", default=[])
    p.add_argument("--evidence-root", default=None)
    p.add_argument("--out", default=None)
    p.add_argument("--intent", choices=INTENTS, default=None,
                   help="plan 不接受 --intent（规格 V2.7 B-4：blocking 不由 plan 产出）")
    p.add_argument("--json", action="store_true")

    a = sub.add_parser("apply", help="执行 auto-apply（仅索引重建）并写库外证据")
    add_vault(a)
    a.add_argument("--path", action="append", default=[])
    a.add_argument("--evidence-root", required=True)
    a.add_argument("--intent", choices=INTENTS, default=None,
                   help="调用者显式内容写入请求（R1）：给了即整次 pending-approval-only")
    a.add_argument("--json", action="store_true")

    v = sub.add_parser("verify", help="记录 vs 现状的回归比对（只读）")
    add_vault(v)
    v.add_argument("--evidence-root", required=True)
    v.add_argument("--run", required=True)
    v.add_argument("--json", action="store_true")

    r = sub.add_parser("rollback", help="按记录回滚（restore/rm 两类，幂等）")
    add_vault(r)
    r.add_argument("--evidence-root", required=True)
    r.add_argument("--run", required=True)
    r.add_argument("--json", action="store_true")

    i = sub.add_parser("install", help="从权威源首装/重装运行时副本（只写副本目录）")
    add_vault(i)
    i.add_argument("--evidence-root", default=None,
                   help="仅做语法校验、不使用；install 不写 ER 记录（规格 B-6）")
    i.add_argument("--source", default=None,
                   help="权威源包根（默认 = 本脚本自身包根，O1）")
    i.add_argument("--json", action="store_true")

    u = sub.add_parser("upgrade", help="目录迁移：--check / --approve / --repair（必须从权威源执行）")
    add_vault(u)
    u.add_argument("--evidence-root", required=True)
    # 规格 §6 的三种形态：--check | --approve TOKEN | --repair --approve TOKEN。
    # --repair 与 --approve 必须同现，所以不能做成 mutually_exclusive_group。
    u.add_argument("--check", action="store_true")
    u.add_argument("--approve", metavar="TOKEN", default=None)
    u.add_argument("--repair", action="store_true")
    u.add_argument("--path", action="append", default=[],
                   help="仅与 --intent 同现（upgrade 本身不使用 --path，规格 §6）")
    u.add_argument("--intent", choices=INTENTS, default=None,
                   help="给了即 2、零写入（B3：存在阻断型写入请求时不得 upgrade）")
    u.add_argument("--json", action="store_true")
    return ap


def check_params(args, argv) -> None:
    """GATE ①（仅参数语法与路径形态；B4 业主定案位置在挂起之前）。

    返回解析出的 ctx 原料；一切不合格 → Refused(2)、零写入、仅 stderr 结构化原因。
    """
    vault = paths.resolve_vault(args.vault)
    need_er = args.cmd in ("apply", "verify", "rollback", "upgrade")
    er = paths.evidence_root(vault, args.evidence_root, required=need_er)

    paths_arg = getattr(args, "path", None) or []
    intent = getattr(args, "intent", None)
    rel_paths = [paths.normalize_relpath(vault, p) for p in paths_arg]

    if args.cmd in ("verify", "rollback") and not paths.RUN_ID_RE.match(args.run):
        raise Refused("bad_run_id", f"--run 形态非法：{args.run!r}")

    if args.cmd == "plan" and intent is not None:
        raise Refused(
            "intent_on_plan",
            "plan 是只读检测，不产出 blocking（规格 V2.7 B-4）；写入请求请用 apply --intent")

    if intent is not None:
        # §4.1 语义 1：--intent 必须与 --path 同现；给 intent 时那批 --path 仍须形态合法
        if not rel_paths:
            raise Refused("intent_without_path",
                          "--intent 必须与 --path 同现（技术方案 §4.1 语义 1）")
        for p in rel_paths:
            paths.normalize_relpath(vault, p)  # 形态复核（幂等）

    if args.cmd == "upgrade" and intent is not None:
        # B3：形态冲突在 ① 直接 Refused，「已挂起 + upgrade --intent」亦按 2（B4 定案）
        raise Refused(
            "intent_on_upgrade",
            "存在阻断型内容写入请求时不得执行 upgrade（规格 §6）；先处理 blocking，再升级")

    if args.cmd == "upgrade" and paths_arg and intent is None:
        raise Refused("path_on_upgrade", "upgrade 不使用 --path（规格 §6）")

    if args.cmd == "upgrade":
        given = [bool(args.check), bool(args.repair), bool(args.approve)]
        if not any(given):
            raise Refused("upgrade_form_missing",
                          "upgrade 必须给 --check | --approve <令牌> | --repair --approve <令牌>（规格 §6）")
        if args.check and (args.approve or args.repair):
            raise Refused("upgrade_form_conflict",
                          "--check 只读，不得与 --approve/--repair 同现（规格 §6）")
        if args.repair and not args.approve:
            raise Refused("repair_without_token",
                          "--repair 必须带有效审批令牌 --approve <path>（规格 §6）")

    if args.cmd == "plan" and getattr(args, "out", None):
        out = Path(args.out)
        if not out.is_absolute():
            raise Refused("relative_out", f"--out 必须是库外绝对路径：{args.out!r}")
        rp = out.resolve()
        if rp == vault or vault in rp.parents:
            raise Refused("out_inside_vault", f"--out 不得位于库内：{args.out!r}")
        if not out.parent.is_dir():
            raise Refused("out_parent_missing", f"--out 父目录不存在：{str(out.parent)!r}")
        if out.is_dir():
            raise Refused("out_is_dir", f"--out 指向已存在目录：{args.out!r}")

    if args.cmd == "install":
        src = Path(args.source) if args.source else Path(__file__).resolve().parents[1]
        if not src.is_dir():
            raise Refused("source_missing", f"--source 不是目录：{str(src)!r}")

    return {"vault": vault, "er": er, "rel_paths": rel_paths}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv)
    try:
        ctx = check_params(args, argv)  # ① 参数形态（S0 起可用）
        if args.cmd == "plan":
            from lib import pipeline
            op = pipeline.PlanOperation(output=getattr(args, "out", None),
                                        as_json=args.json,
                                        judges_suspend=ctx["er"] is not None)
            gate_ctx = pipeline.Ctx(
                vault=ctx["vault"],
                vid=paths.vault_id(ctx["vault"]),
                pack=PACK,
                tools_pack=ctx["vault"] / pipeline.RUNTIME_COPY,
                argv=argv,
                er=ctx["er"],
                rel_paths=ctx["rel_paths"],
            )
            return pipeline.run(op, gate_ctx)
        if args.cmd == "apply":
            from lib import pipeline
            intent = ({"kind": args.intent, "paths": ctx["rel_paths"]}
                      if getattr(args, "intent", None) else None)
            gate_ctx = pipeline.Ctx(
                vault=ctx["vault"],
                vid=paths.vault_id(ctx["vault"]),
                pack=PACK,
                tools_pack=ctx["vault"] / pipeline.RUNTIME_COPY,
                argv=argv,
                er=ctx["er"],
                rel_paths=[] if intent else ctx["rel_paths"],
                intent=intent,
                as_json=bool(args.json),
            )
            return pipeline.run(pipeline.ApplyOperation(), gate_ctx)
        if args.cmd in ("verify", "rollback"):
            from lib import pipeline, rollback as rollback_mod, verify as verify_mod
            op = (verify_mod.VerifyOperation(args.run, bool(args.json)) if args.cmd == "verify"
                  else rollback_mod.RollbackOperation(args.run, bool(args.json)))
            gate_ctx = pipeline.Ctx(
                vault=ctx["vault"],
                vid=paths.vault_id(ctx["vault"]),
                pack=PACK,
                tools_pack=ctx["vault"] / pipeline.RUNTIME_COPY,
                argv=argv,
                er=ctx["er"],
                as_json=bool(args.json),
            )
            return pipeline.run(op, gate_ctx)
        if args.cmd == "upgrade":
            from lib import pipeline, upgrade
            mode = "check" if args.check else ("repair" if args.repair else "approve")
            try:
                op = upgrade.UpgradeOperation(mode, bool(args.json),
                                              token_path=getattr(args, "approve", None))
            except Refused as exc:
                print(f"refused[{exc.code.name}]: {exc}", file=sys.stderr)
                return int(exc.code)
            except NotImplementedError as exc:
                print(f"not-implemented: {exc}", file=sys.stderr)
                return NOT_IMPLEMENTED
            gate_ctx = pipeline.Ctx(
                vault=ctx["vault"],
                vid=paths.vault_id(ctx["vault"]),
                pack=PACK,
                tools_pack=ctx["vault"] / pipeline.RUNTIME_COPY,
                argv=argv,
                er=ctx["er"],
                as_json=bool(args.json),
            )
            return pipeline.run(op, gate_ctx)
        if args.cmd == "install":
            # S1：install 最小版（复制覆盖集 + digest，不置只读；S6 定稿）
            from lib import install as install_mod
            source = Path(args.source) if args.source else Path(__file__).resolve().parents[1]
            result = install_mod.install(ctx["vault"], source)
            if args.json:
                print(install_mod.report_json(result))
            else:
                print(f"installed {result['vault']}/.agents/skills/wikipara "
                      f"(version={result['version']} files={len(result['files_written'])})")
                print(f"pack_digest={result['pack_digest']}")
            return 0
        # ②–⑦ 属于后续切片（suspend/preflight/baseline/ER/kill/执行）。
        # S0 骨架到此为止：绝不在未实现的状态下触碰库或证据根。
        raise NotImplementedError(
            f"{args.cmd}: 命令面与 ①–⑦ 中本片未覆盖的部分；"
            f"GATE ②–⑦ 与执行体按派工单在 S2–S8 落库（零写入边界见文件头）")
    except WikiparaError as e:
        tag = {ExitCode.REFUSED: "refused", ExitCode.SUSPENDED: "suspended",
               ExitCode.ABORTED: "aborted", ExitCode.FAILED: "failed"}.get(e.code, "error")
        print(f"{tag}[{e.code.name}]: {e}", file=sys.stderr)
        return int(e.code)
    except NotImplementedError as e:
        print(f"not-implemented: {e}", file=sys.stderr)
        return NOT_IMPLEMENTED


if __name__ == "__main__":
    sys.exit(main())
