"""install 首装 / 重装（规格 §4.2 / §6；技术方案 §9.3）。

切片归属：S1 交付最小版；**S6 定稿**——只读位（文件 444 / 目录 555）、
源包自校验走 `skillpack.verify_lock(mode="auth")`、重装前先 `chmod_writable`
（否则对只读目录 rmtree 直接 EACCES）、写入失败一律 Failed(1)。

写边界：**只写 `<W>/.agents/skills/wikipara`**，`<W>` 内其他路径零写入；
不写 `<ER>` 记录（规格 V2.7 B-6，digest 由发布 worker 记入发布证据）。
首装免令牌；换代不归这里（必须走 `upgrade --approve`）。

复制集 == `skillpack.locked_file_set(source)`（B1 三集合同源：锁 keys / digest 输入 /
install 复制集），外加只读锁副本 `skills-lock.json` 自身。
"""
from __future__ import annotations

import json
from pathlib import Path

from lib import skillpack
from lib.errors import Failed, Refused


def _verify_source(source: Path) -> dict:
    """§9.3 步骤 2：源包自校验（三重校验的唯一实现在 skillpack.verify_lock，mode="auth"）。
    不一致 → 2：发布侧自身损坏，不能拿来装库。"""
    result = skillpack.verify_lock(source, mode="auth")
    if not result.ok:
        raise Refused("source_lock_mismatch", "; ".join(result["problems"]))
    return skillpack.read_lock(source)


def install(vault: Path, source: Path, *, readonly: bool = True) -> dict:
    """执行首装/重装，返回报告 dict（maintenance.py install --json 直接输出）。"""
    vault = Path(vault).resolve()
    source = Path(source).resolve()
    if not vault.is_dir():
        raise Refused("vault_missing", f"库根不存在：{vault}")
    if not (vault / "AGENTS.md").is_file():
        raise Refused("not_compliant_vault", "库根缺 AGENTS.md（规格 §3 最小形态）")
    if not (source / "default-manifest.json").is_file():
        raise Refused("source_missing_manifest", f"源包缺 default-manifest.json：{source}")

    lock = _verify_source(source)
    dest = vault / skillpack.RUNTIME_SUBPATH
    try:
        copied = skillpack.install_copy(source, dest, readonly=readonly)
    except OSError as exc:
        raise Failed("install_write_failed", f"{type(exc).__name__}: {exc}")

    files_written = sorted((dest / rel).relative_to(vault).as_posix() for rel in copied)
    digest = skillpack.pack_digest(dest)
    if digest != lock.get("pack_digest"):
        raise Failed("install_digest_mismatch",
                     f"副本 digest {digest} 与源锁 {lock.get('pack_digest')} 不一致")
    version = lock.get("version") or skillpack.read_manifest_version(source)
    return {
        "status": "installed",
        "vault": str(vault),
        "source": str(source),
        "version": version,
        "pack_digest": digest,
        "files_written": files_written,
        "vault_dirty": True,   # R2：install 写库内 → 调用者须提交后再 apply（§9.3）
        "readonly": bool(readonly),
        "copy_path": dest.relative_to(vault).as_posix(),
    }


def report_json(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2)
