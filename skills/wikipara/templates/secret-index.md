# Secret

<!-- S0 交付（技术方案 §3.3）。可选模板：raw/secret/index.md 默认不存在
     （规格 §3：若存在则纳入检查，缺失不判不合规）。本文件仅供库所有者手工
     建立时参考格式；wikipara 的任何自动路径（auto-apply / upgrade / rollback）
     都不会创建或改写 raw/secret/index.md（规格 §5：排除在重建之外）。 -->

本分区只登记路径级信息。skill 只做 `lstat` 级枚举（路径/大小/mtime），
不打开、不哈希、不复制任何内容；候选恒为仅登记型（advisory），永不阻断
auto-apply 与 upgrade。

手工维护本索引时，只写文件名与用途说明，不要把内容摘要写进来。
