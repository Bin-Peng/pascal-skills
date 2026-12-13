"""suspend.py — 挂起计次（连续 3 次 failed → 挂起；计次在运行开始时；未终结记录跳过不计；排除 upgrade-* 与 manual-reset.json）+ 复位生效判定（已提交才生效；时区解析比较）。归属 S5。

S0 占位（骨架 + 数据契约片）。实现落在后续切片，接口签名以技术方案 §2.3 为准；
本文件在 S0 只为包布局完整性存在（技术方案 §2.4 的 18 模块之一），
规格 §8.4 / 技术方案 §11.1
"""
from __future__ import annotations

raise NotImplementedError("suspend.py is an S0 placeholder; see tech-plan §2.4")
