# OpenViking 旧分支历史参考

本目录归档旧 `Bin-Peng/openviking-pilot` 分支中、运行区当前没有或不再作为活动基线维护的文件。它们仅作历史参考，不是当前运行权威，也不应直接替代 `pilot/openviking/` 顶层文件。

## 归档映射

- `legacy/old-pilot/`：旧项目级试点客户端、验收脚本、Pi 主动召回实验、离线 tests 和合成 fixtures。
- `legacy/old-bots/`：旧逐 Bot 接入脚本（provision、agent rules、API key 初始化、验收、启停等）；旧 `memory_adapter.py` 不重复保留，当前唯一活动副本是 `../bots/memory_adapter.py`。
- 旧分支的 `README.md` 也保存在 `legacy/old-pilot/README.md`，用于追溯当时的架构和验收口径。

## 为什么不把它们放在顶层

以运行区 2026-12-26 内容为权威：当前运行区采用 `memory_adapter.py` 0.2.0 + 分组 scope + API key + 运行镜像；旧的项目级试点和旧的逐 Bot 接入流程已过时，不能制造两份同名 adapter 或两套活动入口。旧文件仍有离线测试、Pi 实验和 fixture 参考价值，因此归档而不是静默删除。

## 使用边界

- 不要从 `legacy/` 恢复密钥、token、配置或运行目录。
- 不要将 `legacy/` 脚本直接用于当前运行区；先以 `../README.md`、`../GROUP-MEMORY.md`、`../CLI-AUTH.md` 为准。
- 若要重新启用其中某个文件，先评估其路径、认证模式、脚本接口和适配器版本是否仍匹配，再移动到活动目录。
