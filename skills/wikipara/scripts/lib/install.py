"""install 首装 / 重装（规格 §4.2 / §6；技术方案 §9.3）。

切片归属：S1 最小版（复制覆盖集 + digest，**不置只读**）；S6 定稿（只读位 444/555、
副本内锁的 verify_lock 两模式、失败注入与社区 skill 豁免的完整面）。

写边界：**只写 `<W>/.agents/skills/wikipara`**，`<W>` 内其他路径零写入；
不写 `<ER>` 记录（规格 V2.7 B-6，digest 由发布 worker 记入发布证据）。
首装免令牌；换代不归这里（必须走 `upgrade --approve`）。

复制集 == `skillpack.locked_file_set(source)`（B1 三集合同源：锁 keys / digest 输入 /
install 复制集），外加只读锁副本 `skills-lock.json` 自身。
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from lib import jsonio, skillpack
from lib.errors import Failed, Refused

COPY_DIR = Path(".agents") / "skills" / "wikipara"


def _rel_dest(vault: Path, dest: Path, rel: str) -> str:
    return (dest / rel).relative_to(vault).as_posix()


def _verify_source(source: Path) -> dict:
    """§9.3 步骤 2：源包自校验（锁 vs 文件）。不一致 = 发布侧损坏，不能装。"""
    lock_path = source / "skills-lock.json"
    if not lock_path.is_file():
        raise Refused("source_missing_lock", f"源包缺 skills-lock.json：{lock_path}")
    lock = jsonio.read_json(lock_path)
    files = skillpack.locked_file_set(source)
    if sorted(lock.get("files", {})) != sorted(files):
        raise Refused("source_lock_mismatch",
                      "源包锁 files 键集与覆盖集不一致（B1 三集合必须同源）")
    for rel in files:
        got = skillpack.file_sha256(source / rel)
        if lock["files"][rel] != got:
            raise Refused("source_lock_mismatch", f"源包文件 hash 与锁不符：{rel}")
    if lock.get("pack_digest") != skillpack.pack_digest(source):
        raise Refused("source_lock_mismatch", "源包 pack_digest 与锁不符")
    return lock


def install(vault: Path, source: Path) -> dict:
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
    dest = vault / COPY_DIR
    files = skillpack.locked_file_set(source)

    written: "list[str]" = []
    tmp = dest.with_name(dest.name + ".tmp-install")
    try:
        if tmp.exists():
            shutil.rmtree(tmp)
        for rel in [*files, "skills-lock.json"]:
            target = tmp / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / rel, target)
        if dest.exists():
            shutil.rmtree(dest)
        tmp.replace(dest)
    except OSError as exc:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        raise Failed("install_write_failed", str(exc))

    written = [_rel_dest(vault, dest, rel) for rel in [*files, "skills-lock.json"]]
    digest = skillpack.pack_digest(dest)          # 副本内 digest（排除锁自身）
    if digest != lock.get("pack_digest") and digest != skillpack.pack_digest(source):
        raise Failed("install_digest_mismatch",
                     f"副本 digest {digest} 与源 {lock.get('pack_digest')} 不一致")
    version = lock.get("version") or skillpack.read_manifest_version(source)
    return {
        "status": "installed",
        "vault": str(vault),
        "source": str(source),
        "version": version,
        "pack_digest": digest,
        "files_written": sorted(written),
        "vault_dirty": True,   # R2：install 写库内 → 调用者须提交后再 apply（§9.3）
        "readonly": False,     # S1 最小版不置只读；S6 定稿
    }


def report_json(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2)
