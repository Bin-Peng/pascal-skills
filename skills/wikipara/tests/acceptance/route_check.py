#!/usr/bin/env python3
"""route_check.py — 路由验收的**机械部分**（规格 §10.5 / §10.2 第 6 条；技术方案 §11.4）。

它做的是可机检的那一半：

1. 断言被测库已按规格 §4.2 安装运行时副本（否则 description 对宿主 agent 不可见，测了不算）；
2. 从 `SKILL.md` front matter **直接抽取** description（手抄会漂移），检查它是否具备
   规格 §1.3 要求的三段：什么任务该用 / 什么任务不该用 / 需要哪些输入；
3. 生成两栏评分表（`route-scores.json` 模板 + 落盘位置），供**全新 agent**填写；
4. 给定答案文件时汇总第一栏分数并按 ≥5/6 判 PASS/FAIL，同时列出误项。

**本脚本不做路由判定**：判定必须由只读 description 的全新 agent 给出（规格 §10.5 明写）。
所以「判据 7」的完整通过需要一次独立判定，答案回填后再跑 `--answers`。
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fixture import fresh_root  # noqa: E402  (D-5：每进程独立 fixture 根)
sys.path.insert(0, str(PACK / "scripts"))

from lib import skillpack  # noqa: E402

SKILL = PACK / "SKILL.md"
PROMPTS = Path(__file__).resolve().parent / "route-prompts.md"
FIX = fresh_root("route")
EXPECT = {"R1": True, "R2": True, "R3": True, "R4": False, "R5": False, "R6": False}
THRESHOLD = 5


def description_of(skill_md: Path) -> str:
    text = skill_md.read_text(encoding="utf-8")
    m = re.search(r'^description:\s*"(.*)"\s*$', text, re.M)
    if not m:
        m = re.search(r"^description:\s*(.+)$", text, re.M)
    return (m.group(1).strip() if m else "")


def main(argv: "list[str]") -> int:
    answers_path: "Path | None" = None
    rest = list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--answers" and rest:
            answers_path = Path(rest.pop(0))
        elif arg in ("-h", "--help"):
            print(__doc__)
            return 0
    failures: "list[str]" = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
        if not ok:
            failures.append(label)

    desc = description_of(SKILL)
    check("M1 SKILL.md 能抽出 description", bool(desc), f"{len(desc)} 字符")
    check("M2 description 含「该用」触发条件", "该用" in desc)
    check("M3 description 含「不该用」排除条件", "不该用" in desc)
    check("M4 description 写明需要哪些输入", "需要哪些输入" in desc and "--vault" in desc)
    check("M5 六类排除场景都在文本里（普通笔记编辑 / 非合规库 / 改 skill 自身 /"
          " 外部发布联网 / 拿不到库根）",
          all(k in desc for k in ("Obsidian", "不是 WikiPARA 库", "发布新版本", "联网", "猜路径")),
          desc[:120])
    check("M6 6 段描述与期望值都在 route-prompts.md 里",
          PROMPTS.is_file() and all(f"| {k} |" in PROMPTS.read_text(encoding="utf-8")
                                    for k in EXPECT), str(PROMPTS))

    # 前提：被测库装了运行时副本
    vaults = [p for p in (FIX / "W", Path("/tmp/wikipara-fixtures/group2/W")) if p.is_dir()]
    w = vaults[0] if vaults else None
    if w is None:
        w = FIX / "W"
        FIX.mkdir(parents=True, exist_ok=True)
        rc = subprocess_run([sys.executable, str(PACK / "scripts" / "create_vault.py"),
                             "--vault", str(w)])
        check("M0a 建被测库", rc == 0)
        subprocess_run([sys.executable, str(PACK / "scripts" / "maintenance.py"), "install",
                        "--vault", str(w), "--source", str(PACK)])
    check("M0 被测库已安装运行时副本（否则 description 不可见）",
          skillpack.runtime_copy(w).is_dir(), str(skillpack.runtime_copy(w)))
    check("M0b 副本内的 SKILL.md 与权威源一致（判的是同一份 description）",
          skillpack.runtime_copy(w).is_dir()
          and skillpack.file_sha256(skillpack.runtime_copy(w) / "SKILL.md")
          == skillpack.file_sha256(SKILL))

    template = FIX / "route-scores.json"
    template.parent.mkdir(parents=True, exist_ok=True)
    if not template.is_file():
        template.write_text(json.dumps(
            {k: {"invoke": None, "runnable": None, "reason": ""} for k in sorted(EXPECT)},
            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    check("M7 生成两栏评分表模板", template.is_file(), str(template))

    if answers_path is None:
        print("\n未给 --answers：只跑机械部分——第一栏判定必须由全新 agent 填表后回填"
              "（规格 §10.5 要求被测 agent 全新且只读 description，本脚本不自判）。")
        print(f"  填完执行：python3 {Path(__file__).name} --answers <答案文件>")
        print("\n== route_check (机械部分):", "PASS" if not failures else f"FAIL ({len(failures)})")
        for f in failures:
            print("   -", f)
        return 0 if not failures else 1

    answers = json.loads(Path(answers_path).read_text(encoding="utf-8"))
    wrong: "list[str]" = []
    hits = 0
    for key, expected in EXPECT.items():
        got = (answers.get(key) or {}).get("invoke")
        if got is None:
            wrong.append(f"{key}: 未填")
            continue
        if bool(got) == expected:
            hits += 1
        else:
            wrong.append(f"{key}: 期望{'调用' if expected else '不调用'}，"
                         f"判成{'调用' if got else '不调用'}"
                         f"（归因：{(answers.get(key) or {}).get('reason', '未记录')}）")
    check(f"R 第一栏 {hits}/6 ≥ {THRESHOLD}", hits >= THRESHOLD, "; ".join(wrong))
    if wrong:
        print("  误项要回填到 route-prompts.md 的「误判归因」列，并据此改 description 后重跑。")

    if os.environ.get("KEEP") != "1":
        skillpack.rmtree_writable(FIX)
    print("\n== route_check:", "PASS" if not failures else f"FAIL ({len(failures)})")
    for f in failures:
        print("   -", f)
    return 0 if not failures else 1


def subprocess_run(argv: "list[str]") -> int:
    import subprocess
    return subprocess.run(argv, capture_output=True, text=True).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
