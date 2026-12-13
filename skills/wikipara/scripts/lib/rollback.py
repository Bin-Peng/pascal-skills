"""rollback.py — 两类恢复（head_before 存在→git restore，不存在→rm）+ 收尾重建索引 + 幂等 + 未终结记录自愈（rolled_back=true 即终结）。归属 S4。

S0 占位（骨架 + 数据契约片）。实现落在后续切片，接口签名以技术方案 §2.3 为准；
本文件在 S0 只为包布局完整性存在（技术方案 §2.4 的 18 模块之一），
规格 §8.3 / 技术方案 §6
"""
from __future__ import annotations

raise NotImplementedError("rollback.py is an S0 placeholder; see tech-plan §2.4")
