#!/usr/bin/env python3
"""Skill market backend: browsing, install, update, uninstall.

Imported by skill-browser.py.  Standard library only.

Write safety model (see also SKILL.md / SKILL.md#市场):
  * every write target is resolved with realpath and must sit at the exact
    allowed depth below a whitelisted root:
      - ~/.agents/skills/{external,general,scenario,learned}/<name>
      - ~/.orca/bots/<bot>/skills/<name>
      - <project>/.agents/skills/<name>
  * archives go to ~/orca-archives/skill-installs/<ts>-<name>/
    with manifest.json (source, commit, per-file sha256, previous copy).
  * install/update fetch into a sibling temp dir and rename atomically;
    updates keep the old dir until the new one is verified and roll back on
    failure.  Uninstall backs up first, then rmtree()s only the skill dir.
  * the install index lives in ~/.agents/skill-market/index.json (central)
    so skill directories are never polluted with metadata files.
  * outbound HTTP only goes to a fixed host whitelist through _http_get().
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import skill_version  # noqa: E402

HOME = Path.home()
POOL = HOME / ".agents/skills"
CATEGORIES = ("external", "general", "scenario", "learned")
REGISTRY = HOME / ".agents/skill-audit.json"
BOTS_ROOT = HOME / ".orca/bots"
ARCHIVE_ROOT = HOME / "orca-archives/skill-installs"
MARKET_ROOT = HOME / ".agents/skill-market"
INDEX_FILE = MARKET_ROOT / "index.json"
CACHE_DIR = MARKET_ROOT / "cache"
GH_CACHE_FILE = CACHE_DIR / "github-cache.json"

UA = f"skillManage-market/{skill_version.read_version()} (+local skill-browser)"
TIMEOUT = 25
MAX_FILES = 300
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 25 * 1024 * 1024
MAX_POST_BYTES = 65536
MAX_CACHE_ENTRIES = 80
PLAN_TTL = 900.0

# --- outbound network whitelist (SSRF guard) -------------------------------
ALLOWED_HOSTS = {
    "www.skills.sh",
    "skills.sh",
    "api.github.com",
    "raw.githubusercontent.com",
    "github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
}

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,39}/[A-Za-z0-9_.-]{1,100}$")
BOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
GIT_ARCHIVE_RE = re.compile(r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(archive|releases/download)/")

_LOCK = threading.RLock()
_PLANS: dict = {}
_CONTENT_CACHE: dict = {}
_MARKET_CACHE: dict = {}
_GH_MEM: dict = {}


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------
class MarketError(Exception):
    status = 400
    code = "bad_request"

    def as_dict(self):
        return {"ok": False, "error": str(self), "code": self.code}


class ValidationError(MarketError):
    status = 400
    code = "validation_error"


class ForbiddenError(MarketError):
    status = 403
    code = "forbidden"


class NotFoundError(MarketError):
    status = 404
    code = "not_found"


class ConflictError(MarketError):
    status = 409
    code = "conflict"


class UpstreamError(MarketError):
    status = 502
    code = "upstream_error"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_blob_sha(data: bytes) -> str:
    head = ("blob %d\0" % len(data)).encode("ascii")
    return hashlib.sha1(head + data).hexdigest()


def _valid_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name) or name in (".", ".."):
        raise ValidationError(f"非法 skill 名称：{name!r}")
    return name


def _valid_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_RE.match(repo):
        raise ValidationError(f"非法仓库标识：{repo!r}")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise ValidationError(f"非法仓库标识：{repo!r}")
    return repo


def _valid_bot(bot: str) -> str:
    if not isinstance(bot, str) or not BOT_RE.match(bot) or bot in (".", ".."):
        raise ValidationError(f"非法 bot 名称：{bot!r}")
    return bot


def _safe_rel(parts: list[str]) -> str:
    if not parts:
        raise ValidationError("空文件路径")
    for part in parts:
        if part in ("", ".", "..") or "/" in part or "\\" in part or "\0" in part:
            raise ValidationError(f"非法相对路径：{part!r}")
    return "/".join(parts)


def _validate_url(url: str) -> str:
    """Only fixed hosts used by the two built-in sources; no page input."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise ValidationError(f"非法 URL：{exc}") from exc
    if parsed.scheme != "https":
        raise ValidationError(f"只允许 HTTPS：{url}")
    if parsed.username or parsed.password:
        raise ValidationError("URL 不允许携带账号信息")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValidationError(f"主机不在出站白名单：{host or '?'}")
    if parsed.port not in (None, 443):
        raise ValidationError("URL 不允许自定义端口")
    path = parsed.path or "/"
    decoded = urllib.parse.unquote(path)
    if ".." in decoded.split("/"):
        raise ValidationError("URL 路径不允许 ..")
    if host in ("www.skills.sh", "skills.sh"):
        if not path.startswith("/"):
            raise ValidationError("skills.sh 路径非法")
    elif host == "api.github.com":
        if not (path.startswith("/repos/") or path == "/rate_limit"):
            raise ValidationError("api.github.com 只允许仓库读取接口")
    elif host == "raw.githubusercontent.com":
        if len([p for p in path.split("/") if p]) < 4:
            raise ValidationError("raw.githubusercontent.com 路径过短")
    elif host == "github.com":
        if not GIT_ARCHIVE_RE.match(path):
            raise ValidationError("github.com 只允许 archive/release 下载路径")
    return url


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirect)


def _http_get(url: str, headers: dict | None = None, timeout: int = TIMEOUT, max_bytes: int = 30 * 1024 * 1024):
    """Whitelisted HTTP GET -> (status, headers dict, body bytes)."""
    _validate_url(url)
    request = urllib.request.Request(url, method="GET")
    request.add_header("User-Agent", UA)
    request.add_header("Accept", "*/*")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise UpstreamError(f"响应超过大小上限 {max_bytes} bytes")
            return response.status, dict(response.headers.items()), body
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(4096)
        except Exception:
            pass
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, body
    except urllib.error.URLError as exc:
        raise UpstreamError(f"网络请求失败：{url}：{exc.reason}") from exc
    except OSError as exc:
        raise UpstreamError(f"网络请求失败：{url}：{exc}") from exc


def parse_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, ""
    lines = text.splitlines()
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() in ("---", "..."):
            end = index
            break
    if end is None:
        return {}, ""
    raw = "\n".join(lines[1:end])
    data: dict = {}
    key = None
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1] in (" ", "\t"):
            if key:
                data[key] = (data[key] + " " + stripped).strip() if data[key] else stripped
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not match:
            key = None
            continue
        key = match.group(1)
        value = match.group(2).strip()
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            value = ""
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        data[key] = value
    return data, raw


# --------------------------------------------------------------------------
# cache + index (all inside ~/.agents/skill-market/)
# --------------------------------------------------------------------------
def _ensure_market_dir(sub: Path | None = None) -> Path:
    target = sub or MARKET_ROOT
    resolved_parent = target.parent.resolve() if target.parent.exists() else target.parent
    if not (_within(resolved_parent, HOME / ".agents") or _within(target, ARCHIVE_ROOT)):
        raise ForbiddenError(f"拒绝写入白名单外目录：{target}")
    target.mkdir(parents=True, exist_ok=True)
    return target


def _within(path: Path, root: Path) -> bool:
    try:
        path = Path(os.path.realpath(path))
        root = Path(os.path.realpath(root))
    except OSError:
        return False
    return path == root or root in path.parents


def _read_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def _write_json_atomic(path: Path, payload) -> None:
    _ensure_market_dir(path.parent)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    data = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def load_index() -> dict:
    with _LOCK:
        data = _read_json(INDEX_FILE, None)
        if not isinstance(data, dict) or not isinstance(data.get("skills"), dict):
            return {"version": 1, "updated_at": None, "skills": {}}
        return data


def _save_index(data: dict) -> None:
    data["version"] = 1
    data["updated_at"] = _now_iso()
    _write_json_atomic(INDEX_FILE, data)


def index_key_for(target_path: Path) -> str:
    return str(target_path)


# --------------------------------------------------------------------------
# GitHub API with ETag disk cache
# --------------------------------------------------------------------------
def _gh_cache_load() -> dict:
    with _LOCK:
        data = _read_json(GH_CACHE_FILE, None)
        if not isinstance(data, dict):
            data = {}
        return data


def _gh_cache_save(data: dict) -> None:
    with _LOCK:
        if len(data) > MAX_CACHE_ENTRIES:
            ordered = sorted(data.items(), key=lambda kv: kv[1].get("fetched_at", 0))
            data = dict(ordered[-MAX_CACHE_ENTRIES:])
        _write_json_atomic(GH_CACHE_FILE, data)


def _parse_rate_headers(headers: dict) -> dict:
    out = {}
    for key, value in (headers or {}).items():
        low = key.lower()
        if low.startswith("x-ratelimit-"):
            out[low] = value
        elif low == "retry-after":
            out[low] = value
    return out


def github_json(url: str, ttl: float = 300.0, max_bytes: int = 20 * 1024 * 1024) -> tuple[dict, dict]:
    """GET a whitelisted api.github.com JSON document, conditional + cached."""
    _validate_url(url)
    now = time.time()
    with _LOCK:
        mem = _GH_MEM.get(url)
        if mem and ttl > 0 and now - mem["at"] < ttl:
            return mem["body"], {"cached": True, "stale": False, "rate": {}}
    disk = _gh_cache_load()
    entry = disk.get(url)
    if entry and ttl > 0 and now - float(entry.get("fetched_at", 0)) < ttl:
        with _LOCK:
            _GH_MEM[url] = {"at": float(entry.get("fetched_at", now)), "body": entry.get("body")}
        return entry["body"], {"cached": True, "stale": False, "rate": {}}
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if entry and entry.get("etag"):
        headers["If-None-Match"] = entry["etag"]
    status, resp_headers, body = _http_get(url, headers=headers, max_bytes=max_bytes)
    rate = _parse_rate_headers(resp_headers)
    if status == 304 and entry:
        entry["fetched_at"] = now
        disk[url] = entry
        _gh_cache_save(disk)
        with _LOCK:
            _GH_MEM[url] = {"at": now, "body": entry["body"]}
        return entry["body"], {"cached": True, "not_modified": True, "stale": False, "rate": rate}
    if status == 200:
        try:
            parsed = json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise UpstreamError(f"GitHub API 返回非 JSON：{exc}") from exc
        etag = ""
        for key, value in resp_headers.items():
            if key.lower() == "etag":
                etag = value
        new_entry = {"etag": etag, "body": parsed, "fetched_at": now}
        disk[url] = new_entry
        _gh_cache_save(disk)
        with _LOCK:
            _GH_MEM[url] = {"at": now, "body": parsed}
        return parsed, {"cached": False, "stale": False, "rate": rate}
    if status in (403, 429):
        reset = rate.get("x-ratelimit-reset")
        reset_note = ""
        if reset:
            try:
                reset_note = "，重置约 " + datetime.fromtimestamp(int(reset)).strftime("%H:%M:%S")
            except (ValueError, OSError):
                reset_note = ""
        if entry:
            return entry["body"], {
                "cached": True,
                "stale": True,
                "error": f"GitHub API 限流/拒绝（HTTP {status}{reset_note}），使用旧缓存",
                "rate": rate,
            }
        raise UpstreamError(f"GitHub API 限流或拒绝（HTTP {status}{reset_note}）：{body[:200]!r}")
    if status == 404:
        raise NotFoundError(f"GitHub 上游 404：{url}")
    raise UpstreamError(f"GitHub API HTTP {status}：{body[:200]!r}")


def github_repo_meta(repo: str, refresh: bool = False) -> tuple[dict, dict]:
    repo = _valid_repo(repo)
    return github_json(f"https://api.github.com/repos/{repo}", ttl=0 if refresh else 600)


def github_commit(repo: str, ref: str, refresh: bool = False) -> tuple[str, dict]:
    repo = _valid_repo(repo)
    ref_quoted = urllib.parse.quote(ref, safe="")
    data, meta = github_json(
        f"https://api.github.com/repos/{repo}/commits/{ref_quoted}",
        ttl=0 if refresh else 300,
    )
    sha = data.get("sha") if isinstance(data, dict) else None
    if not sha or not COMMIT_RE.match(str(sha)):
        raise UpstreamError(f"无法解析 {repo}@{ref} 的 commit sha")
    return str(sha), meta


def github_tree(repo: str, ref: str, refresh: bool = False) -> tuple[str, list, dict]:
    repo = _valid_repo(repo)
    commit, meta = github_commit(repo, ref, refresh=refresh)
    tree_data, tree_meta = github_json(
        f"https://api.github.com/repos/{repo}/git/trees/{commit}?recursive=1",
        ttl=0 if refresh else 300,
    )
    tree = tree_data.get("tree") if isinstance(tree_data, dict) else None
    if not isinstance(tree, list):
        raise UpstreamError(f"无法解析 {repo}@{commit} 的 git tree")
    if tree_data.get("truncated"):
        meta = dict(meta)
        meta["truncated"] = True
    meta = dict(meta or {})
    meta.update(tree_meta or {})
    return commit, tree, meta


def raw_file_url(repo: str, commit: str, path: str) -> str:
    repo = _valid_repo(repo)
    if not COMMIT_RE.match(commit):
        raise ValidationError(f"非法 commit：{commit!r}")
    parts = path.split("/")
    _safe_rel(parts)
    quoted = "/".join(urllib.parse.quote(p, safe="") for p in parts)
    return f"https://raw.githubusercontent.com/{repo}/{commit}/{quoted}"


def github_raw(repo: str, commit: str, path: str, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    url = raw_file_url(repo, commit, path)
    status, _, body = _http_get(url, headers={"Accept": "application/vnd.github.raw"}, max_bytes=max_bytes)
    if status != 200:
        raise UpstreamError(f"raw.githubusercontent.com HTTP {status}：{path}")
    return body


# --------------------------------------------------------------------------
# source 1: skills.sh (HTML embeds Next.js RSC payload initialSkills)
# --------------------------------------------------------------------------
SKILLS_SH_VIEWS = {
    "all-time": "https://www.skills.sh/",
    "hot": "https://www.skills.sh/hot",
    "trending": "https://www.skills.sh/trending",
}
SKILLS_SH_TTL = 600.0


def _parse_skills_sh_html(html: str) -> list[dict]:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
    blob = ""
    for chunk in chunks:
        try:
            blob += json.loads('"' + chunk + '"') + "\n"
        except ValueError:
            continue
    marker = '"initialSkills":['
    index = blob.find(marker)
    if index < 0:
        raise UpstreamError("skills.sh 页面未找到 initialSkills 数据（页面结构可能已变化）")
    start = blob.find("[", index)
    try:
        arr, _ = json.JSONDecoder().raw_decode(blob[start:])
    except ValueError as exc:
        raise UpstreamError(f"skills.sh initialSkills 解析失败：{exc}") from exc
    if not isinstance(arr, list) or not arr:
        raise UpstreamError("skills.sh initialSkills 为空")
    items = []
    seen = set()
    for raw in arr:
        if not isinstance(raw, dict):
            continue
        source = str(raw.get("source") or "").strip()
        skill_id = str(raw.get("skillId") or raw.get("name") or "").strip()
        name = str(raw.get("name") or skill_id).strip()
        if not REPO_RE.match(source) or not NAME_RE.match(skill_id) or not NAME_RE.match(name):
            continue
        dedup = f"{source}:{skill_id}"
        if dedup in seen:
            continue
        seen.add(dedup)
        weekly = raw.get("weeklyInstalls") or []
        try:
            installs = int(raw.get("installs") or 0)
        except (TypeError, ValueError):
            installs = 0
        latest_week = 0
        if isinstance(weekly, list) and weekly:
            try:
                latest_week = int(weekly[-1] or 0)
            except (TypeError, ValueError):
                latest_week = 0
        items.append(
            {
                "id": "skills.sh:" + dedup,
                "provider": "skills.sh",
                "name": name,
                "skill_id": skill_id,
                "source": source,
                "repo": source,
                "installs": installs,
                "weekly_installs_latest": latest_week,
                "is_official": bool(raw.get("isOfficial")),
                "url": f"https://www.skills.sh/{source}/{skill_id}",
                "install_cmd": f"npx skills add {source}",
            }
        )
    return items


def skills_sh_list(view: str = "all-time", refresh: bool = False) -> dict:
    if view not in SKILLS_SH_VIEWS:
        raise ValidationError(f"未知 skills.sh 视图：{view!r}（可选 {', '.join(SKILLS_SH_VIEWS)}）")
    url = SKILLS_SH_VIEWS[view]
    cache_file = CACHE_DIR / f"skills-sh-{view}.json"
    now = time.time()
    with _LOCK:
        mem = _MARKET_CACHE.get(("skills.sh", view))
        if mem and not refresh and now - mem["at"] < SKILLS_SH_TTL:
            return dict(mem["data"], cached=True)
    warning = None
    disk = _read_json(cache_file, None)
    if disk and not refresh and now - float(disk.get("fetched_at_epoch", 0)) < SKILLS_SH_TTL:
        result = dict(disk["data"], cached=True, fetched_at=disk.get("fetched_at"), view=view)
        with _LOCK:
            _MARKET_CACHE[("skills.sh", view)] = {"at": float(disk.get("fetched_at_epoch", now)), "data": result}
        return result
    try:
        status, _, body = _http_get(url, headers={"Accept": "text/html"})
        if status != 200:
            raise UpstreamError(f"skills.sh HTTP {status}")
        items = _parse_skills_sh_html(body.decode("utf-8", errors="replace"))
        fetched = _now_iso()
        result = {
            "provider": "skills.sh",
            "view": view,
            "endpoint": url,
            "mode": "html-rsc-initialSkills",
            "api_note": "https://skills.sh/api/v1/* 需要 Vercel OIDC token，本机不可用；这里解析页面内嵌 initialSkills",
            "fetched_at": fetched,
            "count": len(items),
            "items": items,
            "cached": False,
        }
        _ensure_market_dir(CACHE_DIR)
        _write_json_atomic(cache_file, {"fetched_at": fetched, "fetched_at_epoch": time.time(), "data": result})
        with _LOCK:
            _MARKET_CACHE[("skills.sh", view)] = {"at": time.time(), "data": result}
        return result
    except MarketError as exc:
        if disk and isinstance(disk.get("data"), dict):
            warning = f"skills.sh 请求失败（{exc}），使用磁盘旧缓存"
            result = dict(disk["data"], cached=True, stale=True, warning=warning, view=view)
            with _LOCK:
                _MARKET_CACHE[("skills.sh", view)] = {"at": time.time(), "data": result}
            return result
        raise


# --------------------------------------------------------------------------
# source 2: anthropics/skills (GitHub API tree + raw SKILL.md)
# --------------------------------------------------------------------------
ANTHROPICS_REPO = "anthropics/skills"


def _anthropics_list(force: bool = False) -> dict:
    repo = ANTHROPICS_REPO
    meta_data, repo_meta = github_repo_meta(repo, refresh=force)
    default_branch = meta_data.get("default_branch") or "main"
    stars = meta_data.get("stargazers_count")
    desc = meta_data.get("description")
    commit, tree, tree_meta = github_tree(repo, default_branch, refresh=force)
    skills = {}
    for entry in tree:
        if entry.get("type") != "blob":
            continue
        path = entry.get("path") or ""
        parts = path.split("/")
        if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
            name = parts[1]
            if not NAME_RE.match(name):
                continue
            size = entry.get("size") or 0
            skills[name] = {"path": f"skills/{name}", "size": size}
    if not skills:
        raise UpstreamError("anthropics/skills 仓库树内未找到 skills/*/SKILL.md")
    cache_file = CACHE_DIR / f"anthropics-{commit[:12]}.json"
    cached = _read_json(cache_file, {})
    descriptions = dict(cached.get("descriptions") or {}) if isinstance(cached, dict) else {}
    missing = [name for name in sorted(skills) if name not in descriptions]
    if missing:
        for name in missing:
            try:
                body = github_raw(repo, commit, f"skills/{name}/SKILL.md", max_bytes=MAX_FILE_BYTES)
                front, _ = parse_frontmatter(body.decode("utf-8", errors="replace"))
                descriptions[name] = {
                    "description": front.get("description", ""),
                    "license": front.get("license", ""),
                    "size": len(body),
                }
            except MarketError as exc:
                descriptions[name] = {"description": "", "error": str(exc)}
        _ensure_market_dir(CACHE_DIR)
        _write_json_atomic(cache_file, {"commit": commit, "descriptions": descriptions})
    items = []
    for name in sorted(skills):
        info = descriptions.get(name) or {}
        prefix = skills[name]["path"]
        items.append(
            {
                "id": f"anthropics:{name}",
                "provider": "anthropics",
                "name": name,
                "skill_id": name,
                "source": repo,
                "repo": repo,
                "path": prefix,
                "description": info.get("description", ""),
                "license": info.get("license", ""),
                "installs": None,
                "is_official": True,
                "stars": stars,
                "commit": commit,
                "url": f"https://github.com/{repo}/tree/{default_branch}/{prefix}",
                "install_cmd": f"npx skills add {repo} --skill {name}",
            }
        )
    return {
        "provider": "anthropics",
        "view": "skills",
        "endpoint": f"https://api.github.com/repos/{repo}",
        "mode": "github-api-tree+raw",
        "fetched_at": _now_iso(),
        "commit": commit,
        "default_branch": default_branch,
        "repo": repo,
        "stars": stars,
        "repo_description": desc,
        "count": len(items),
        "items": items,
        "cached": bool(repo_meta.get("cached") or tree_meta.get("cached")),
        "rate": tree_meta.get("rate") or repo_meta.get("rate") or {},
        "warning": tree_meta.get("error") or repo_meta.get("error"),
    }


def anthropics_list(refresh: bool = False) -> dict:
    now = time.time()
    with _LOCK:
        mem = _MARKET_CACHE.get("anthropics")
        if mem and not refresh and now - mem["at"] < 600:
            return dict(mem["data"], cached=True)
    result = _anthropics_list(force=refresh)
    with _LOCK:
        _MARKET_CACHE["anthropics"] = {"at": time.time(), "data": result}
    return result


# --------------------------------------------------------------------------
# list dispatch + normalizing installed status (done in browser)
# --------------------------------------------------------------------------
def list_market(source: str, view: str | None = None, refresh: bool = False) -> dict:
    if source == "skills.sh":
        return skills_sh_list(view or "all-time", refresh=refresh)
    if source == "anthropics":
        return anthropics_list(refresh=refresh)
    raise ValidationError("source 必须是 skills.sh 或 anthropics")


# --------------------------------------------------------------------------
# resolving a skill directory inside a repo
# --------------------------------------------------------------------------
def _find_skill_prefix(tree: list, skill_id: str) -> str | None:
    """Find the directory containing SKILL.md for skill_id; shallowest wins."""
    candidates = []
    for entry in tree:
        if entry.get("type") != "blob":
            continue
        path = entry.get("path") or ""
        if not path.endswith("/SKILL.md") and path != "SKILL.md":
            continue
        directory = path.rsplit("/", 1)[0] if "/" in path else ""
        parts = directory.split("/") if directory else []
        if skill_id in parts:
            candidates.append((len(parts), directory, path))
    if not candidates:
        # also accept top-level <skill_id>/SKILL.md (already covered) or
        # directory basename == skill_id (covered by `in parts`).
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][1]


def resolve_skill_source(payload: dict, refresh: bool = False) -> dict:
    """Resolve provider/repo/skill_id -> repo, commit, source_prefix, url."""
    provider = payload.get("provider") or payload.get("source")
    if provider not in ("skills.sh", "anthropics"):
        raise ValidationError("provider 必须是 skills.sh 或 anthropics")
    skill_id = _valid_name(str(payload.get("skill_id") or payload.get("name") or ""))
    if provider == "anthropics":
        repo = ANTHROPICS_REPO
        meta_data, _ = github_repo_meta(repo, refresh=refresh)
        branch = meta_data.get("default_branch") or "main"
        commit, tree, _ = github_tree(repo, branch, refresh=refresh)
        prefix = _find_skill_prefix(tree, skill_id)
        if not prefix:
            raise NotFoundError(f"{repo}@{branch} 中找不到 skill：{skill_id}")
        if prefix != f"skills/{skill_id}":
            # anthropics list only exposes skills/<name>; still accept nested
            pass
        return {
            "provider": provider,
            "repo": repo,
            "skill_id": skill_id,
            "name": skill_id,
            "ref": branch,
            "commit": commit,
            "source_prefix": prefix,
            "source_url": f"https://github.com/{repo}/tree/{commit}/{prefix}",
            "install_cmd": f"npx skills add {repo} --skill {skill_id}",
            "tree": tree,
        }
    repo = _valid_repo(str(payload.get("repo") or payload.get("source_repo") or ""))
    meta_data, _ = github_repo_meta(repo, refresh=refresh)
    branch = meta_data.get("default_branch") or "main"
    commit, tree, _ = github_tree(repo, branch, refresh=refresh)
    prefix = _find_skill_prefix(tree, skill_id)
    if not prefix:
        raise NotFoundError(f"{repo}@{branch} 中找不到 skill 目录：{skill_id}")
    return {
        "provider": provider,
        "repo": repo,
        "skill_id": skill_id,
        "name": skill_id,
        "ref": branch,
        "commit": commit,
        "source_prefix": prefix,
        "source_url": f"https://github.com/{repo}/tree/{commit}/{prefix}",
        "install_cmd": f"npx skills add {repo}",
        "tree": tree,
    }


def _collect_prefix_entries(tree: list, prefix: str) -> list[dict]:
    """Return regular blobs under prefix, with safe relative paths."""
    prefix_clean = prefix.strip("/")
    if not prefix_clean:
        raise ValidationError("source_prefix 不能为空")
    _safe_rel(prefix_clean.split("/"))
    entries = []
    total = 0
    for entry in tree:
        if entry.get("type") != "blob":
            continue
        path = entry.get("path") or ""
        if not path.startswith(prefix_clean + "/"):
            continue
        rel = path[len(prefix_clean) + 1 :]
        parts = rel.split("/")
        _safe_rel(parts)
        mode = str(entry.get("mode") or "")
        if mode == "120000":
            raise ValidationError(f"来源包含符号链接，拒绝安装：{rel}")
        if mode and mode not in ("100644", "100755"):
            raise ValidationError(f"来源包含非普通文件（mode={mode}），拒绝安装：{rel}")
        size = int(entry.get("size") or 0)
        if size > MAX_FILE_BYTES:
            raise ValidationError(f"单个文件超过 {MAX_FILE_BYTES} bytes：{rel}")
        total += size
        if total > MAX_TOTAL_BYTES:
            raise ValidationError(f"skill 总大小超过 {MAX_TOTAL_BYTES} bytes")
        if len(entries) >= MAX_FILES:
            raise ValidationError(f"skill 文件数超过 {MAX_FILES}")
        entries.append({"rel": rel, "size": size, "blob_sha": entry.get("sha")})
    if not any(item["rel"] == "SKILL.md" for item in entries):
        raise ValidationError(f"{prefix} 下没有 SKILL.md")
    entries.sort(key=lambda item: item["rel"])
    return entries


def fetch_skill_files(source_info: dict, refresh: bool = False) -> dict:
    """Download all blobs for a skill and verify integrity + SKILL.md name.

    Returns content dict with files: [{path, data, size, sha256, blob_sha}].
    """
    repo = source_info["repo"]
    commit = source_info["commit"]
    prefix = source_info["source_prefix"]
    name = source_info["name"]
    cache_key = (repo, commit, prefix)
    with _LOCK:
        cached = _CONTENT_CACHE.get(cache_key)
        if cached and not refresh:
            return cached
    entries = source_info.get("_entries")
    if entries is None:
        entries = _collect_prefix_entries(source_info["tree"], prefix)
    files = []
    total = 0
    for item in entries:
        rel = item["rel"]
        path_in_repo = prefix.rstrip("/") + "/" + rel
        data = github_raw(repo, commit, path_in_repo)
        if len(data) != int(item["size"]) and item.get("size"):
            # GitHub raw matches tree size for text files; a mismatch means a
            # fragmented/odd blob, still verify git blob sha below.
            pass
        if item.get("blob_sha") and _git_blob_sha(data) != item["blob_sha"]:
            raise UpstreamError(f"下载校验失败（git blob sha 不一致）：{rel}")
        if len(data) > MAX_FILE_BYTES:
            raise ValidationError(f"文件超过大小上限：{rel}")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise ValidationError("skill 总大小超过上限")
        files.append(
            {
                "path": rel,
                "data": data,
                "size": len(data),
                "sha256": _sha256_bytes(data),
                "blob_sha": item.get("blob_sha") or _git_blob_sha(data),
            }
        )
    files.sort(key=lambda item: item["path"])
    _verify_skill_md(name, files)
    tree_hash = files_tree_hash([{"path": f["path"], "sha256": f["sha256"], "size": f["size"]} for f in files])
    content = {
        "provider": source_info["provider"],
        "repo": repo,
        "skill_id": source_info["skill_id"],
        "name": name,
        "ref": source_info.get("ref"),
        "commit": commit,
        "source_prefix": prefix,
        "source_url": source_info["source_url"],
        "install_cmd": source_info.get("install_cmd"),
        "fetched_at": _now_iso(),
        "files": files,
        "file_count": len(files),
        "total_size": total,
        "tree_hash": tree_hash,
    }
    with _LOCK:
        if len(_CONTENT_CACHE) > 40:
            _CONTENT_CACHE.clear()
        _CONTENT_CACHE[cache_key] = content
    return content


def _verify_skill_md(name: str, files: list) -> None:
    entry = None
    for item in files:
        if item["path"] == "SKILL.md":
            entry = item
            break
    if entry is None:
        raise ValidationError("缺少 SKILL.md")
    text = entry["data"].decode("utf-8", errors="replace")
    front, _ = parse_frontmatter(text)
    declared = (front.get("name") or "").strip()
    if not declared:
        raise ValidationError("SKILL.md front matter 缺少 name，拒绝安装")
    if declared != name:
        raise ValidationError(f"SKILL.md name={declared!r} 与目录名 {name!r} 不一致，拒绝安装")
    if not text.strip():
        raise ValidationError("SKILL.md 为空")


def files_tree_hash(files: list) -> str:
    """Stable hash over sorted (path,size,sha256) entries."""
    rows = []
    for item in sorted(files, key=lambda x: x["path"]):
        rows.append(f"{item['path']}\t{int(item['size'])}\t{item['sha256']}")
    return _sha256_bytes("\n".join(rows).encode("utf-8"))


def local_tree_info(root: Path) -> dict:
    """Hash an installed skill directory without following symlinks."""
    files = []
    total = 0
    root_real = root.resolve(strict=True)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            full = Path(dirpath) / name
            try:
                st = full.lstat()
            except OSError:
                continue
            rel = str(full.relative_to(root))
            if stat.S_ISLNK(st.st_mode):
                files.append({"path": rel, "size": 0, "sha256": "symlink", "symlink": os.readlink(full)})
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            data = full.read_bytes()
            total += len(data)
            files.append({"path": rel, "size": len(data), "sha256": _sha256_bytes(data)})
    files.sort(key=lambda x: x["path"])
    return {
        "path": str(root_real),
        "files": files,
        "file_count": len(files),
        "total_size": total,
        "tree_hash": files_tree_hash(files),
        "local_modified": False,
    }


# --------------------------------------------------------------------------
# path / target whitelist validation
# --------------------------------------------------------------------------
def _pool_real() -> Path:
    if not POOL.is_dir() or POOL.is_symlink():
        raise ForbiddenError(f"公共池不存在或为软链：{POOL}")
    return POOL.resolve(strict=True)


def _bots_real() -> Path:
    if not BOTS_ROOT.is_dir():
        raise ForbiddenError(f"Bot 根目录不存在：{BOTS_ROOT}")
    return BOTS_ROOT.resolve(strict=True)


def _project_real(project_value: str, create: bool = False) -> Path:
    if not isinstance(project_value, str) or not project_value.strip():
        raise ValidationError("缺少项目路径")
    raw = Path(os.path.expanduser(project_value.strip()))
    if not raw.is_absolute():
        raise ValidationError("项目路径必须是绝对路径（可写 ~/...）")
    if not raw.exists() or not raw.is_dir():
        raise ValidationError(f"项目根目录不存在或不是目录：{raw}")
    real = raw.resolve(strict=True)
    forbidden = {Path("/"), HOME.resolve(strict=True)}
    for root in (POOL.resolve() if POOL.exists() else None, BOTS_ROOT.resolve() if BOTS_ROOT.exists() else None,
                 ARCHIVE_ROOT if ARCHIVE_ROOT.exists() else None, MARKET_ROOT if MARKET_ROOT.exists() else None):
        if root is not None:
            forbidden.add(root)
    if real in forbidden:
        raise ForbiddenError(f"拒绝把该路径当作项目根：{real}")
    for guarded in (POOL, BOTS_ROOT, ARCHIVE_ROOT, MARKET_ROOT):
        if guarded.exists() and _within(real, guarded):
            raise ForbiddenError(f"项目根不能位于受管目录内：{real}")
    if create:
        agents = real / ".agents"
        if agents.is_symlink():
            raise ForbiddenError(f"项目的 .agents 是软链，拒绝写入：{agents}")
        if agents.exists():
            if agents.resolve(strict=True) != agents:
                raise ForbiddenError(f"项目的 .agents 路径异常：{agents}")
            if not agents.is_dir():
                raise ValidationError(f"项目的 .agents 不是目录：{agents}")
        skills = agents / "skills"
        if skills.is_symlink():
            raise ForbiddenError(f"项目的 skills 是软链，拒绝写入：{skills}")
        if skills.exists():
            if not skills.is_dir():
                raise ValidationError(f"项目的 skills 不是目录：{skills}")
            if skills.resolve(strict=True) != skills:
                raise ForbiddenError(f"项目的 skills 路径异常：{skills}")
    return real


def resolve_root(spec: dict, create: bool = False) -> tuple[Path, dict]:
    """Validate target spec and return (allowed parent real dir, normalized spec)."""
    layer = spec.get("layer")
    if layer == "public":
        category = spec.get("category")
        if category not in CATEGORIES:
            raise ValidationError(f"公共池分类必须是 {', '.join(CATEGORIES)} 之一")
        pool_real = _pool_real()
        cat = POOL / category
        if not cat.exists():
            if not create:
                raise NotFoundError(f"分类目录不存在：{cat}")
            cat.mkdir(mode=0o755)
        if cat.is_symlink() or not cat.is_dir():
            raise ForbiddenError(f"分类路径不是实体目录：{cat}")
        cat_real = cat.resolve(strict=True)
        if cat_real.parent != pool_real or cat_real.name != category:
            raise ForbiddenError(f"分类目录 realpath 越界：{cat_real}")
        return cat_real, {"layer": "public", "category": category}
    if layer == "bot":
        bot = _valid_bot(str(spec.get("bot") or ""))
        bots_real = _bots_real()
        bot_dir = BOTS_ROOT / bot
        if bot_dir.is_symlink() or not bot_dir.is_dir():
            raise NotFoundError(f"Bot 目录不存在：{bot_dir}")
        bot_real = bot_dir.resolve(strict=True)
        if bot_real.parent != bots_real:
            raise ForbiddenError(f"Bot 目录 realpath 越界：{bot_real}")
        skills = bot_real / "skills"
        if skills.is_symlink():
            raise ForbiddenError(f"Bot skills 是软链：{skills}")
        if not skills.exists():
            if create:
                skills.mkdir(mode=0o755)
            else:
                return skills, {"layer": "bot", "bot": bot}
        if not skills.is_dir():
            raise ValidationError(f"Bot skills 不是目录：{skills}")
        skills_real = skills.resolve(strict=True)
        if skills_real.parent != bot_real or skills_real.name != "skills":
            raise ForbiddenError(f"Bot skills realpath 越界：{skills_real}")
        return skills_real, {"layer": "bot", "bot": bot}
    if layer == "project":
        project = _project_real(str(spec.get("project") or ""), create=create)
        agents = project / ".agents"
        skills = agents / "skills"
        if agents.is_symlink() or skills.is_symlink():
            raise ForbiddenError(f"项目 .agents/skills 含软链，拒绝写入：{skills}")
        if not skills.exists():
            if create:
                agents.mkdir(mode=0o755, exist_ok=True)
                skills.mkdir(mode=0o755)
            else:
                return skills, {"layer": "project", "project": str(project)}
        if not skills.is_dir() or not agents.is_dir():
            raise ValidationError(f"项目 skills 不是目录：{skills}")
        skills_real = skills.resolve(strict=True)
        if skills_real.parent != agents.resolve(strict=True) or skills_real.name != "skills":
            raise ForbiddenError(f"项目 skills realpath 越界：{skills_real}")
        return skills_real, {"layer": "project", "project": str(project)}
    raise ValidationError("目标层级必须是 public / bot / project 之一")


def _check_target_depth(target_real: Path, root_real: Path, layer_meta: dict, name: str) -> None:
    if target_real.name != name:
        raise ForbiddenError(f"目标目录名不符：{target_real}")
    if target_real.parent != root_real:
        raise ForbiddenError(f"目标必须直接位于允许根目录之下：{target_real}")
    if layer_meta["layer"] == "public":
        pool_real = _pool_real()
        rel = target_real.relative_to(pool_real).parts
        if len(rel) != 2 or rel[0] != layer_meta["category"] or rel[1] != name:
            raise ForbiddenError(f"公共池只允许 <分类>/<name> 这一层：{target_real}")
    elif layer_meta["layer"] == "bot":
        bot_real = (BOTS_ROOT / layer_meta["bot"]).resolve(strict=True)
        rel = target_real.relative_to(bot_real).parts
        if len(rel) != 2 or rel[0] != "skills" or rel[1] != name:
            raise ForbiddenError(f"Bot 私有只允许 skills/<name>：{target_real}")
    elif layer_meta["layer"] == "project":
        project_real = Path(layer_meta["project"]).resolve(strict=True)
        rel = target_real.relative_to(project_real).parts
        if len(rel) != 3 or rel[0] != ".agents" or rel[1] != "skills" or rel[2] != name:
            raise ForbiddenError(f"项目只允许 .agents/skills/<name>：{target_real}")


def validate_target(spec: dict, name: str, must_exist: bool = False, create_root: bool = False) -> dict:
    name = _valid_name(name)
    root_real, meta = resolve_root(spec, create=create_root)
    candidate = root_real / name
    if candidate.is_symlink():
        raise ForbiddenError(f"目标是软链，拒绝写入/删除：{candidate}")
    exists = candidate.exists()
    if must_exist and not exists:
        raise NotFoundError(f"目标不存在：{candidate}")
    if exists:
        if not candidate.is_dir():
            raise ValidationError(f"目标已存在且不是目录：{candidate}")
        real = candidate.resolve(strict=True)
        _check_target_depth(real, root_real, meta, name)
    else:
        real = candidate
    out = dict(meta)
    out.update({"name": name, "root": str(root_real), "path": str(candidate), "exists": exists})
    return out


def _resolve_by_key(key: str) -> tuple[Path, dict]:
    """Resolve an exact absolute target path, inferring layer from whitelist."""
    if not isinstance(key, str) or not key.startswith("/"):
        raise ValidationError("目标路径必须是绝对路径")
    raw = Path(key)
    if raw.name in ("", ".", "..", ".agents", "skills") or not NAME_RE.match(raw.name):
        raise ForbiddenError(f"拒绝操作该路径：{key}")
    if raw.is_symlink():
        raise ForbiddenError(f"目标是软链，拒绝操作：{key}")
    real = raw.resolve(strict=False)
    if not raw.exists():
        raise NotFoundError(f"目标不存在：{key}")
    real = raw.resolve(strict=True)
    if not real.is_dir():
        raise ValidationError(f"目标不是目录：{real}")
    name = real.name
    # public
    pool = POOL.resolve(strict=True) if POOL.is_dir() else None
    if pool is not None and _within(real, pool):
        rel = real.relative_to(pool).parts
        if len(rel) == 2 and rel[0] in CATEGORIES and rel[1] == name:
            spec = {"layer": "public", "category": rel[0]}
            return real, validate_target(spec, name, must_exist=True)
        raise ForbiddenError(f"公共池只允许删除 <分类>/<name>：{real}")
    bots = BOTS_ROOT.resolve(strict=True) if BOTS_ROOT.is_dir() else None
    if bots is not None and _within(real, bots):
        rel = real.relative_to(bots).parts
        if len(rel) == 3 and rel[1] == "skills" and rel[2] == name:
            spec = {"layer": "bot", "bot": rel[0]}
            return real, validate_target(spec, name, must_exist=True)
        raise ForbiddenError(f"Bot 私有只允许删除 skills/<name>：{real}")
    # project: .../.agents/skills/<name>
    if len(real.parts) >= 4 and real.parts[-3:-1] == (".agents", "skills"):
        project = Path(*real.parts[:-3])
        try:
            project_real = _project_real(str(project), create=False)
            if project_real == project:
                spec = {"layer": "project", "project": str(project_real)}
                return real, validate_target(spec, name, must_exist=True)
        except MarketError:
            pass
    raise ForbiddenError(f"目标不在允许的 Skill 白名单路径内：{real}")


# --------------------------------------------------------------------------
# archive + manifests
# --------------------------------------------------------------------------
def _make_archive_dir(name: str) -> Path:
    if not _within(ARCHIVE_ROOT, HOME / "orca-archives"):
        raise ForbiddenError("归档目录不在白名单")
    ARCHIVE_ROOT.mkdir(parents=True, exist_ok=True)
    base = f"{_stamp()}-{name}"
    candidate = ARCHIVE_ROOT / base
    counter = 2
    while candidate.exists():
        candidate = ARCHIVE_ROOT / f"{base}-{counter}"
        counter += 1
    candidate.mkdir(mode=0o700)
    return candidate


def _write_manifest(archive_dir: Path, manifest: dict) -> Path:
    path = archive_dir / "manifest.json"
    _write_json_atomic(path, manifest)
    return path


def _copy_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        raise ConflictError(f"备份目标已存在：{dst}")
    shutil.copytree(src, dst, symlinks=True)


def _swap_in(target: Path, files: list, name: str, log: list) -> Path | None:
    """Write files to sibling temp dir, verify, then swap into target.

    Returns the path of the moved-aside old dir (None if target was new).
    Caller must remove the old dir after committing the index, or restore it
    by calling _rollback_swap().
    """
    parent = target.parent
    token = f"{os.getpid()}-{threading.get_ident()}-{int(time.time() * 1000) % 1000000}"
    tmp = parent / f".skillmanage-tmp-{name}-{token}"
    old = parent / f".skillmanage-old-{name}-{token}"
    if tmp.exists() or old.exists():
        raise ConflictError("临时目录已存在，稍后重试")
    tmp.mkdir(mode=0o755)
    log.append(f"写入临时目录 {tmp}")
    try:
        for item in files:
            dest = tmp / item["path"]
            dest_parent = dest.parent
            dest_parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as handle:
                handle.write(item["data"])
            if item["path"] == "SKILL.md":
                os.chmod(dest, 0o644)
        # re-verify what actually landed on disk
        _verify_skill_md(name, [{"path": str(p.relative_to(tmp)), "data": p.read_bytes()} for p in tmp.rglob("*") if p.is_file()])
        if target.exists():
            if target.is_symlink():
                raise ForbiddenError(f"目标是软链，拒绝覆盖：{target}")
            os.rename(target, old)
            log.append(f"移开旧版本 -> {old}")
        os.rename(tmp, target)
        log.append(f"原子落位 {target}")
        return old if old.exists() else None
    except Exception:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        if old.exists() and not target.exists():
            os.rename(old, target)
            log.append("回滚：恢复旧版本")
        raise


def _rollback_swap(target: Path, old: Path | None, log: list) -> None:
    try:
        if target.exists():
            shutil.rmtree(target)
            log.append(f"回滚：删除新版本 {target}")
    except OSError as exc:
        log.append(f"回滚警告：删除新版本失败 {exc}")
    if old is not None and old.exists():
        try:
            os.rename(old, target)
            log.append(f"回滚：恢复旧版本 {target}")
        except OSError as exc:
            log.append(f"回滚失败：无法恢复旧版本 {old} -> {exc}")


def _commit_swap(old: Path | None, log: list) -> None:
    if old is not None and old.exists():
        shutil.rmtree(old, ignore_errors=True)
        log.append("清理旧版本临时目录")


# --------------------------------------------------------------------------
# plan builders
# --------------------------------------------------------------------------
def _plan_id(plan_body: dict) -> str:
    canonical = json.dumps(plan_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _sha256_bytes(canonical.encode("utf-8"))


def _remember_plan(plan: dict) -> dict:
    now = time.time()
    with _LOCK:
        expired = [key for key, value in _PLANS.items() if now - value["at"] > PLAN_TTL]
        for key in expired:
            _PLANS.pop(key, None)
        while len(_PLANS) >= 50:
            oldest = min(_PLANS.items(), key=lambda kv: kv[1]["at"])[0]
            _PLANS.pop(oldest, None)
        _PLANS[plan["plan_id"]] = {"at": now, "plan": plan}
    return plan


def _lookup_plan(plan_id: str) -> dict | None:
    if not isinstance(plan_id, str) or not re.match(r"^[0-9a-f]{64}$", plan_id):
        return None
    with _LOCK:
        entry = _PLANS.get(plan_id)
        if not entry:
            return None
        if time.time() - entry["at"] > PLAN_TTL:
            _PLANS.pop(plan_id, None)
            return None
        return entry["plan"]


def _source_from_payload(payload: dict) -> dict:
    provider = payload.get("provider") or payload.get("source")
    if provider not in ("skills.sh", "anthropics"):
        raise ValidationError("provider 必须是 skills.sh 或 anthropics")
    skill_id = _valid_name(str(payload.get("skill_id") or payload.get("name") or ""))
    repo = ANTHROPICS_REPO if provider == "anthropics" else _valid_repo(str(payload.get("repo") or ""))
    return {"provider": provider, "repo": repo, "skill_id": skill_id}


def plan_install(payload: dict) -> dict:
    if payload.get("action") not in (None, "install"):
        raise ValidationError("plan_install 只处理 action=install")
    source = _source_from_payload(payload)
    target_spec = payload.get("target") or {}
    if not isinstance(target_spec, dict):
        raise ValidationError("target 必须是对象")
    overwrite = bool(payload.get("overwrite", False))
    name = source["skill_id"]
    if target_spec.get("name") and target_spec.get("name") != name:
        raise ValidationError(f"目标名 {target_spec.get('name')!r} 必须与 skill 名 {name!r} 一致")
    target = validate_target(target_spec, name, must_exist=False, create_root=False)
    if target["exists"] and not overwrite:
        raise ConflictError(f"目标已存在同名 skill：{target['path']}；确认覆盖（会先备份旧版本）请显式选择 overwrite")
    old_hash = None
    if target["exists"]:
        old_hash = local_tree_info(Path(target["path"]))["tree_hash"]
    resolved = resolve_skill_source(source)
    entries = _collect_prefix_entries(resolved["tree"], resolved["source_prefix"])
    content = fetch_skill_files(dict(resolved, _entries=entries))
    file_list = [
        {"path": f["path"], "size": f["size"], "sha256": f["sha256"], "blob_sha": f["blob_sha"]}
        for f in content["files"]
    ]
    warnings = []
    if content["provider"] == "skills.sh":
        warnings.append(
            f"安装来源为 skills.sh 目录（{content['repo']}）；官方 CLI 是 `{content.get('install_cmd')}`，"
            "但 CLI 会直接写扁平目录/客户端软链，本工具不调用它，改为按本机治理规则落到所选层级。"
        )
    plan_body = {
        "action": "install",
        "name": name,
        "provider": content["provider"],
        "repo": content["repo"],
        "skill_id": content["skill_id"],
        "source_prefix": content["source_prefix"],
        "source_url": content["source_url"],
        "commit": content["commit"],
        "ref": content.get("ref"),
        "target": {
            "layer": target["layer"],
            "category": target.get("category"),
            "bot": target.get("bot"),
            "project": target.get("project"),
            "path": target["path"],
            "root": target["root"],
        },
        "overwrite": overwrite,
        "exists": target["exists"],
        "existing_tree_hash": old_hash,
        "tree_hash": content["tree_hash"],
        "files": file_list,
    }
    plan = {
        "ok": True,
        **plan_body,
        "file_count": len(file_list),
        "total_size": content["total_size"],
        "warnings": warnings,
        "archive_root": str(ARCHIVE_ROOT),
        "plan_id": _plan_id(plan_body),
        "expires_in": int(PLAN_TTL),
    }
    _remember_plan(plan)
    return plan


def _installed_entry_from_content(target: dict, content: dict, archive_dir: Path, installed_at: str) -> dict:
    return {
        "name": content["name"],
        "layer": target["layer"],
        "category": target.get("category"),
        "bot": target.get("bot"),
        "project": target.get("project"),
        "path": target["path"],
        "root": target["root"],
        "source": {
            "provider": content["provider"],
            "repo": content["repo"],
            "skill_id": content["skill_id"],
            "source_prefix": content["source_prefix"],
            "source_url": content["source_url"],
            "ref": content.get("ref"),
            "install_cmd": content.get("install_cmd"),
        },
        "commit": content["commit"],
        "fetched_at": content["fetched_at"],
        "installed_at": installed_at,
        "updated_at": installed_at,
        "file_count": content["file_count"],
        "total_size": content["total_size"],
        "tree_hash": content["tree_hash"],
        "files": [
            {"path": f["path"], "size": f["size"], "sha256": f["sha256"], "blob_sha": f["blob_sha"]}
            for f in content["files"]
        ],
        "archive": str(archive_dir),
    }


def execute_install(payload: dict) -> dict:
    plan_id = payload.get("plan_id")
    if not plan_id or not _lookup_plan(plan_id):
        raise ValidationError("缺少有效 plan_id：请先调用 /api/market/plan 查看计划，再确认安装")
    # Recompute from current state; commit/content cache makes this cheap and
    # guarantees the plan the user confirmed still matches reality.
    fresh_plan = plan_install(payload)
    if fresh_plan["plan_id"] != plan_id:
        raise ConflictError("计划已变化（来源 commit、文件或目标状态改变），请重新查看计划并确认")
    plan = fresh_plan
    target_info = plan["target"]
    spec = {"layer": target_info["layer"], "category": target_info.get("category"),
            "bot": target_info.get("bot"), "project": target_info.get("project")}
    # Re-validate target at execution time
    name = plan["name"]
    target = validate_target(spec, name, must_exist=False, create_root=True)
    if target["path"] != plan["target"]["path"]:
        raise ConflictError("目标路径与计划不一致，请重新确认")
    if plan["exists"] and not plan["overwrite"]:
        raise ConflictError(f"目标在确认后出现同名目录：{target['path']}")

    resolved = resolve_skill_source({
        "provider": plan["provider"],
        "repo": plan["repo"],
        "skill_id": plan["skill_id"],
    })
    if resolved["commit"] != plan["commit"] or resolved["source_prefix"] != plan["source_prefix"]:
        raise ConflictError("来源在确认后发生变化，请重新查看计划")
    content = fetch_skill_files(resolved)
    if content["tree_hash"] != plan["tree_hash"]:
        raise ConflictError("来源文件在确认后发生变化，请重新查看计划")

    log = []
    archive_dir = _make_archive_dir(name)
    manifest = {
        "version": 1,
        "action": "install",
        "status": "in_progress",
        "timestamp": _now_iso(),
        "name": name,
        "target": target["path"],
        "layer": target["layer"],
        "category": target.get("category"),
        "bot": target.get("bot"),
        "project": target.get("project"),
        "source": {
            "provider": content["provider"],
            "repo": content["repo"],
            "skill_id": content["skill_id"],
            "source_prefix": content["source_prefix"],
            "source_url": content["source_url"],
            "commit": content["commit"],
            "ref": content.get("ref"),
            "fetched_at": content["fetched_at"],
        },
        "files": plan["files"],
        "file_count": content["file_count"],
        "total_size": content["total_size"],
        "tree_hash": content["tree_hash"],
        "overwrite": bool(plan["overwrite"]),
        "backup_dir": None,
        "previous_files": None,
        "archive_dir": str(archive_dir),
        "log": log,
    }
    _write_manifest(archive_dir, manifest)
    old = None
    swapped = False
    try:
        if target["exists"]:
            backup_dir = archive_dir / "backup"
            log.append(f"备份旧版本 {target['path']} -> {backup_dir}")
            _copy_tree(Path(target["path"]), backup_dir)
            prev = local_tree_info(backup_dir)
            manifest["backup_dir"] = str(backup_dir)
            manifest["previous_files"] = prev["files"]
            manifest["previous_tree_hash"] = prev["tree_hash"]
            _write_manifest(archive_dir, manifest)
        old = _swap_in(Path(target["path"]), content["files"], name, log)
        swapped = True
        _verify_skill_md(name, [{"path": f["path"], "data": f["data"]} for f in content["files"]])
        # Read back from disk to confirm landed content
        landed = local_tree_info(Path(target["path"]))
        if landed["tree_hash"] != content["tree_hash"]:
            raise ValidationError("落盘后 tree_hash 校验不一致")
        _commit_swap(old, log)
        old = None
        now = _now_iso()
        index = load_index()
        entry = _installed_entry_from_content(target, content, archive_dir, now)
        index["skills"][index_key_for(Path(target["path"]))] = entry
        _save_index(index)
        manifest["status"] = "success"
        manifest["completed_at"] = _now_iso()
        manifest["log"] = log
        manifest_path = _write_manifest(archive_dir, manifest)
        return {
            "ok": True,
            "action": "install",
            "status": "success",
            "rolled_back": False,
            "name": name,
            "target": target,
            "source": entry["source"],
            "commit": content["commit"],
            "file_count": content["file_count"],
            "total_size": content["total_size"],
            "tree_hash": content["tree_hash"],
            "archive_dir": str(archive_dir),
            "manifest": str(manifest_path),
            "backup_dir": manifest.get("backup_dir"),
            "index_key": index_key_for(Path(target["path"])),
            "log": log,
            "result": {
                "ok": True,
                "status": "success",
                "name": name,
                "path": target["path"],
                "manifest": str(manifest_path),
            },
        }
    except Exception as exc:
        rolled_back = False
        if swapped:
            if old is not None:
                _rollback_swap(Path(target["path"]), old, log)
            elif Path(target["path"]).exists():
                shutil.rmtree(Path(target["path"]), ignore_errors=True)
                log.append(f"回滚：删除新安装目录 {target['path']}")
            rolled_back = True
        manifest["status"] = "rolled_back" if rolled_back else "failed"
        manifest["error"] = f"{type(exc).__name__}: {exc}"
        manifest["completed_at"] = _now_iso()
        manifest["log"] = log
        try:
            _write_manifest(archive_dir, manifest)
        except Exception:
            pass
        if isinstance(exc, MarketError):
            raise
        raise MarketError(f"安装失败：{exc}") from exc


# --------------------------------------------------------------------------
# uninstall
# --------------------------------------------------------------------------
def plan_uninstall(payload: dict) -> dict:
    target_spec = payload.get("target")
    key = payload.get("key") or payload.get("path")
    if isinstance(target_spec, dict):
        name = _valid_name(str(target_spec.get("name") or ""))
        target = validate_target(target_spec, name, must_exist=True, create_root=False)
    elif key:
        real, target = _resolve_by_key(str(key))
        target["path"] = str(real)
    else:
        raise ValidationError("卸载需要 target 或 key（绝对路径）")
    path = Path(target["path"])
    info = local_tree_info(path)
    plan_body = {
        "action": "uninstall",
        "name": target["name"],
        "target": {
            "layer": target["layer"],
            "category": target.get("category"),
            "bot": target.get("bot"),
            "project": target.get("project"),
            "path": target["path"],
            "root": target["root"],
        },
        "files": info["files"],
        "tree_hash": info["tree_hash"],
    }
    plan = {
        "ok": True,
        **plan_body,
        "file_count": info["file_count"],
        "total_size": info["total_size"],
        "archive_root": str(ARCHIVE_ROOT),
        "plan_id": _plan_id(plan_body),
        "warnings": [
            "卸载只删除该 skill 自己的目录，不会自动修改 ~/.claude/skills 等客户端投影；"
            "若仍有投影指向它，审计会报悬空软链。"
        ],
        "expires_in": int(PLAN_TTL),
    }
    _remember_plan(plan)
    return plan


def execute_uninstall(payload: dict) -> dict:
    plan_id = payload.get("plan_id")
    fresh = plan_uninstall(payload)
    if not plan_id or fresh["plan_id"] != plan_id:
        raise ConflictError("计划已变化（文件或目标状态改变），请重新查看计划并确认")
    target_info = fresh["target"]
    spec = {"layer": target_info["layer"], "category": target_info.get("category"),
            "bot": target_info.get("bot"), "project": target_info.get("project")}
    name = fresh["name"]
    target = validate_target(spec, name, must_exist=True, create_root=False)
    real = Path(target["path"]).resolve(strict=True)
    if str(real) != target["path"]:
        raise ForbiddenError("目标 realpath 与校验路径不一致")
    log = []
    archive_dir = _make_archive_dir(name)
    manifest = {
        "version": 1,
        "action": "uninstall",
        "status": "in_progress",
        "timestamp": _now_iso(),
        "name": name,
        "target": target["path"],
        "layer": target["layer"],
        "category": target.get("category"),
        "bot": target.get("bot"),
        "project": target.get("project"),
        "files": fresh["files"],
        "file_count": fresh["file_count"],
        "total_size": fresh["total_size"],
        "tree_hash": fresh["tree_hash"],
        "backup_dir": None,
        "archive_dir": str(archive_dir),
        "log": log,
    }
    _write_manifest(archive_dir, manifest)
    backup_dir = archive_dir / "backup"
    try:
        log.append(f"备份 {real} -> {backup_dir}")
        _copy_tree(real, backup_dir)
        backed = local_tree_info(backup_dir)
        if backed["tree_hash"] != fresh["tree_hash"]:
            raise ValidationError("备份校验不一致，取消删除")
        manifest["backup_dir"] = str(backup_dir)
        manifest["previous_files"] = backed["files"]
        _write_manifest(archive_dir, manifest)
        # Final guard immediately before deletion
        target_again = validate_target(spec, name, must_exist=True, create_root=False)
        if target_again["path"] != target["path"] or target_again["root"] != target["root"]:
            raise ForbiddenError("删除前二次校验失败")
        if Path(target["path"]).is_symlink():
            raise ForbiddenError("删除前发现目标是软链，拒绝删除")
        shutil.rmtree(real)
        log.append(f"已删除 {real}")
        if real.exists():
            raise ValidationError("删除后目录仍存在")
        index = load_index()
        removed_index = False
        if index["skills"].pop(target["path"], None) is not None:
            _save_index(index)
            removed_index = True
        manifest["status"] = "success"
        manifest["removed_index_entry"] = removed_index
        manifest["completed_at"] = _now_iso()
        manifest["log"] = log
        manifest_path = _write_manifest(archive_dir, manifest)
        return {
            "ok": True,
            "action": "uninstall",
            "status": "success",
            "rolled_back": False,
            "name": name,
            "target": target,
            "deleted_path": str(real),
            "file_count": fresh["file_count"],
            "total_size": fresh["total_size"],
            "archive_dir": str(archive_dir),
            "backup_dir": str(backup_dir),
            "manifest": str(manifest_path),
            "removed_index_entry": removed_index,
            "log": log,
            "result": {
                "ok": True,
                "status": "success",
                "name": name,
                "path": str(real),
                "backup_dir": str(backup_dir),
                "manifest": str(manifest_path),
            },
        }
    except Exception as exc:
        rolled_back = False
        # Restore from backup if deletion was partial / index untouched
        if backup_dir.exists() and (not real.exists() or local_tree_info(real)["tree_hash"] != fresh["tree_hash"]):
            try:
                if real.exists():
                    shutil.rmtree(real)
                _copy_tree(backup_dir, real)
                rolled_back = True
                log.append("回滚：从备份恢复目录")
            except Exception as restore_exc:
                log.append(f"回滚失败：{restore_exc}")
        manifest["status"] = "rolled_back" if rolled_back else "failed"
        manifest["error"] = f"{type(exc).__name__}: {exc}"
        manifest["completed_at"] = _now_iso()
        manifest["log"] = log
        try:
            _write_manifest(archive_dir, manifest)
        except Exception:
            pass
        if isinstance(exc, MarketError):
            raise
        raise MarketError(f"卸载失败：{exc}") from exc


# --------------------------------------------------------------------------
# update check + update plan/execute
# --------------------------------------------------------------------------
def _compare_file_sets(stored_files: list, new_entries: list) -> dict:
    old = {f["path"]: f.get("blob_sha") or f.get("sha256") for f in (stored_files or [])}
    new = {e["rel"]: e.get("blob_sha") for e in (new_entries or [])}
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    modified = sorted(k for k in set(old) & set(new) if old[k] and new[k] and old[k] != new[k])
    same = not added and not removed and not modified
    return {"same": same, "added": added, "modified": modified, "removed": removed}


def _entry_spec(entry: dict) -> dict:
    return {
        "layer": entry.get("layer"),
        "category": entry.get("category"),
        "bot": entry.get("bot"),
        "project": entry.get("project"),
    }


def check_updates(force: bool = False, keys: list | None = None) -> dict:
    """Check every indexed skill (or selected keys) against its upstream source."""
    index = load_index()
    entries = index["skills"]
    if keys:
        selected = {k: entries[k] for k in keys if k in entries}
    else:
        selected = entries
    # group by repo to reuse commit/tree calls
    by_repo = {}
    for key, entry in selected.items():
        src = entry.get("source") or {}
        repo = src.get("repo")
        if not repo or src.get("provider") not in ("skills.sh", "anthropics"):
            by_repo.setdefault(None, []).append((key, entry))
            continue
        by_repo.setdefault(repo, []).append((key, entry))
    results = []
    summary = {"update_available": 0, "up_to_date": 0, "unknown_source": 0, "error": 0, "local_modified": 0, "missing": 0}
    repo_state = {}
    for repo, items in by_repo.items():
        if repo is None:
            for key, entry in items:
                results.append(_update_item(key, entry, "unknown_source", error="索引缺少来源 repo"))
                summary["unknown_source"] += 1
            continue
        state = {"commit": None, "tree": None, "error": None, "warning": None}
        try:
            meta_data, repo_meta = github_repo_meta(repo, refresh=force)
            branch = meta_data.get("default_branch") or "main"
            commit, tree, tree_meta = github_tree(repo, branch, refresh=force)
            state["commit"] = commit
            state["tree"] = tree
            state["branch"] = branch
            state["warning"] = tree_meta.get("error") or repo_meta.get("error")
        except MarketError as exc:
            state["error"] = str(exc)
        repo_state[repo] = state
        for key, entry in items:
            item = _update_item(key, entry, None)
            local_path = Path(entry.get("path") or key)
            if not local_path.is_dir() or local_path.is_symlink():
                item["status"] = "missing"
                item["error"] = "本机目录不存在或已变成软链"
                summary["missing"] += 1
                results.append(item)
                continue
            # local modification check
            try:
                local = local_tree_info(local_path)
                local_modified = local["tree_hash"] != entry.get("tree_hash")
            except OSError as exc:
                item["status"] = "error"
                item["error"] = f"读取本地目录失败：{exc}"
                summary["error"] += 1
                results.append(item)
                continue
            item["local_modified"] = bool(local_modified)
            if local_modified:
                summary["local_modified"] += 1
            if state["error"]:
                # fall back to cached "unknown"? report error with message
                item["status"] = "error"
                item["error"] = state["error"]
                summary["error"] += 1
                results.append(item)
                continue
            latest_commit = state["commit"]
            item["latest_commit"] = latest_commit
            item["branch"] = state.get("branch")
            if state.get("warning"):
                item["warning"] = state["warning"]
            if latest_commit == entry.get("commit"):
                item["status"] = "up_to_date"
                summary["up_to_date"] += 1
                results.append(item)
                continue
            # commit moved: compare the skill's blob shas in the new tree
            prefix = (entry.get("source") or {}).get("source_prefix")
            try:
                if not prefix:
                    resolved = resolve_skill_source({
                        "provider": entry["source"]["provider"],
                        "repo": repo,
                        "skill_id": entry["source"]["skill_id"],
                    }, refresh=True)
                    prefix = resolved["source_prefix"]
                    item["resolved_prefix"] = prefix
                new_entries = _collect_prefix_entries(state["tree"], prefix)
            except MarketError as exc:
                item["status"] = "error"
                item["error"] = f"上游无法解析此 skill：{exc}"
                summary["error"] += 1
                results.append(item)
                continue
            diff = _compare_file_sets(entry.get("files") or [], new_entries)
            item["changed"] = {"added": diff["added"], "modified": diff["modified"], "removed": diff["removed"]}
            if diff["same"]:
                item["status"] = "up_to_date"
                item["note"] = "上游 commit 前进了，但该 skill 目录文件未变"
                summary["up_to_date"] += 1
            else:
                item["status"] = "update_available"
                summary["update_available"] += 1
            results.append(item)
    return {
        "ok": True,
        "generated_at": _now_iso(),
        "index_path": str(INDEX_FILE),
        "items": results,
        "summary": summary,
        "warnings": [],
    }


def _update_item(key: str, entry: dict, status: str | None, error: str | None = None) -> dict:
    src = entry.get("source") or {}
    return {
        "key": key,
        "name": entry.get("name"),
        "path": entry.get("path") or key,
        "layer": entry.get("layer"),
        "category": entry.get("category"),
        "bot": entry.get("bot"),
        "project": entry.get("project"),
        "source": src,
        "installed_commit": entry.get("commit"),
        "latest_commit": None,
        "status": status or "unknown_source",
        "local_modified": False,
        "error": error,
    }


def plan_update(payload: dict) -> dict:
    keys = payload.get("keys")
    all_flag = bool(payload.get("all"))
    refresh = bool(payload.get("refresh", False))
    index = load_index()
    entries = index["skills"]
    if all_flag:
        selected_keys = sorted(entries.keys())
    elif isinstance(keys, list) and keys:
        selected_keys = []
        for key in keys:
            if not isinstance(key, str):
                raise ValidationError("keys 必须是路径字符串列表")
            selected_keys.append(key)
    else:
        raise ValidationError("更新需要 keys 列表或 all=true")
    # validate each key path is still a legal target path (for indexed ones)
    check_items = {item["key"]: item for item in check_updates(force=refresh, keys=selected_keys)["items"]}
    plan_items = []
    for key in selected_keys:
        entry = entries.get(key)
        if entry is None:
            # try resolving as existing path to report unindexed -> unknown source
            plan_items.append(
                {
                    "key": key,
                    "name": Path(key).name,
                    "path": key,
                    "status": "unknown_source",
                    "error": "本机索引里没有来源记录，无法检查更新",
                }
            )
            continue
        item = check_items.get(key) or _update_item(key, entry, "error", "未返回检查结果")
        try:
            target = validate_target(_entry_spec(entry), entry["name"], must_exist=True, create_root=False)
            if target["path"] != entry.get("path"):
                raise ForbiddenError("索引路径与白名单解析结果不一致")
        except MarketError as exc:
            item["status"] = "error"
            item["error"] = str(exc)
        status = item["status"]
        plan_items.append(
            {
                "key": key,
                "name": entry.get("name"),
                "path": entry.get("path"),
                "layer": entry.get("layer"),
                "category": entry.get("category"),
                "bot": entry.get("bot"),
                "project": entry.get("project"),
                "status": status,
                "source": entry.get("source"),
                "installed_commit": entry.get("commit"),
                "latest_commit": item.get("latest_commit"),
                "local_modified": item.get("local_modified", False),
                "changed": item.get("changed"),
                "error": item.get("error"),
                "warning": item.get("warning"),
                "note": item.get("note"),
            }
        )
    executable = [i for i in plan_items if i["status"] == "update_available"]
    plan_body = {
        "action": "update",
        "items": plan_items,
        "executable_keys": [i["key"] for i in executable],
        "tree_hash_placeholder": None,
    }
    # plan_id must reflect exact new commits of executable items
    plan_body["tree_hash_placeholder"] = _sha256_bytes(
        json.dumps(
            [(i["key"], i["latest_commit"], i.get("changed")) for i in executable],
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    )
    plan = {
        "ok": True,
        "action": "update",
        "items": plan_items,
        "executable_keys": [i["key"] for i in executable],
        "skipped": [i for i in plan_items if i["status"] != "update_available"],
        "summary": {
            "update_available": sum(1 for i in plan_items if i["status"] == "update_available"),
            "up_to_date": sum(1 for i in plan_items if i["status"] == "up_to_date"),
            "unknown_source": sum(1 for i in plan_items if i["status"] == "unknown_source"),
            "error": sum(1 for i in plan_items if i["status"] == "error"),
        },
        "all": all_flag,
        "refresh": refresh,
        "plan_id": _plan_id(plan_body),
        "expires_in": int(PLAN_TTL),
        "warnings": [
            "更新会先备份旧版本到 ~/orca-archives/skill-installs/，再覆盖并校验；单项失败自动回滚。"
        ],
    }
    _remember_plan(plan)
    return plan


def execute_update(payload: dict) -> dict:
    plan_id = payload.get("plan_id")
    fresh = plan_update(payload)
    if not plan_id or fresh["plan_id"] != plan_id:
        raise ConflictError("更新计划已变化（上游或本机状态改变），请重新检查并确认计划")
    executable = [item for item in fresh["items"] if item["status"] == "update_available"]
    results = []
    if not executable:
        return {
            "ok": True,
            "action": "update",
            "status": "success",
            "results": [],
            "summary": {"updated": 0, "failed": 0, "skipped": len(fresh["items"])},
            "log": ["没有需要更新的 skill"],
            "plan_id": fresh["plan_id"],
        }
    index = load_index()
    for item in executable:
        key = item["key"]
        entry = index["skills"].get(key)
        if not entry:
            results.append({"ok": False, "action": "update", "status": "failed", "name": item["name"], "key": key, "error": "索引条目消失"})
            continue
        try:
            result = _execute_update_one(entry, fresh.get("refresh", False))
            result["key"] = key
            results.append(result)
        except MarketError as exc:
            results.append(
                {
                    "ok": False,
                    "action": "update",
                    "status": "failed",
                    "rolled_back": False,
                    "name": item["name"],
                    "key": key,
                    "error": str(exc),
                    "log": [],
                }
            )
            if exc.status == 409:
                # target/plan changed mid-run: stop further writes
                break
    failed = sum(1 for r in results if not r.get("ok"))
    return {
        "ok": failed == 0,
        "action": "update",
        "status": "success" if failed == 0 else "partial_failure",
        "results": results,
        "summary": {"updated": len(results) - failed, "failed": failed, "skipped": len(fresh["items"]) - len(executable)},
        "plan_id": fresh["plan_id"],
    }


def _execute_update_one(entry: dict, refresh: bool) -> dict:
    name = entry["name"]
    spec = _entry_spec(entry)
    target = validate_target(spec, name, must_exist=True, create_root=False)
    if target["path"] != entry.get("path"):
        raise ForbiddenError("索引路径与白名单校验结果不一致")
    src = entry.get("source") or {}
    resolved = resolve_skill_source(
        {"provider": src.get("provider"), "repo": src.get("repo"), "skill_id": src.get("skill_id")},
        refresh=refresh,
    )
    entries = _collect_prefix_entries(resolved["tree"], resolved["source_prefix"])
    content = fetch_skill_files(dict(resolved, _entries=entries), refresh=refresh)
    log = []
    archive_dir = _make_archive_dir(name)
    manifest = {
        "version": 1,
        "action": "update",
        "status": "in_progress",
        "timestamp": _now_iso(),
        "name": name,
        "target": target["path"],
        "layer": target["layer"],
        "category": target.get("category"),
        "bot": target.get("bot"),
        "project": target.get("project"),
        "source": {
            "provider": content["provider"],
            "repo": content["repo"],
            "skill_id": content["skill_id"],
            "source_prefix": content["source_prefix"],
            "source_url": content["source_url"],
            "commit": content["commit"],
            "ref": content.get("ref"),
            "fetched_at": content["fetched_at"],
        },
        "previous_commit": entry.get("commit"),
        "new_commit": content["commit"],
        "previous_tree_hash": entry.get("tree_hash"),
        "new_tree_hash": content["tree_hash"],
        "files": [
            {"path": f["path"], "size": f["size"], "sha256": f["sha256"], "blob_sha": f["blob_sha"]}
            for f in content["files"]
        ],
        "file_count": content["file_count"],
        "total_size": content["total_size"],
        "archive_dir": str(archive_dir),
        "backup_dir": None,
        "log": log,
    }
    _write_manifest(archive_dir, manifest)
    old = None
    swapped = False
    backup_dir = archive_dir / "backup"
    try:
        log.append(f"备份旧版本 {target['path']} -> {backup_dir}")
        _copy_tree(Path(target["path"]), backup_dir)
        prev = local_tree_info(backup_dir)
        manifest["backup_dir"] = str(backup_dir)
        manifest["previous_files"] = prev["files"]
        _write_manifest(archive_dir, manifest)
        old = _swap_in(Path(target["path"]), content["files"], name, log)
        swapped = True
        landed = local_tree_info(Path(target["path"]))
        if landed["tree_hash"] != content["tree_hash"]:
            raise ValidationError("更新后落盘校验不一致")
        _commit_swap(old, log)
        old = None
        now = _now_iso()
        index = load_index()
        existing = index["skills"].get(entry["path"]) or {}
        installed_at = existing.get("installed_at") or now
        new_entry = _installed_entry_from_content(target, content, archive_dir, installed_at)
        new_entry["previous_commit"] = entry.get("commit")
        index["skills"][entry["path"]] = new_entry
        _save_index(index)
        manifest["status"] = "success"
        manifest["completed_at"] = _now_iso()
        manifest["log"] = log
        manifest_path = _write_manifest(archive_dir, manifest)
        return {
            "ok": True,
            "action": "update",
            "status": "success",
            "rolled_back": False,
            "name": name,
            "target": target,
            "previous_commit": entry.get("commit"),
            "commit": content["commit"],
            "file_count": content["file_count"],
            "total_size": content["total_size"],
            "tree_hash": content["tree_hash"],
            "archive_dir": str(archive_dir),
            "backup_dir": str(backup_dir),
            "manifest": str(manifest_path),
            "log": log,
            "result": {"ok": True, "status": "success", "name": name, "path": target["path"]},
        }
    except Exception as exc:
        rolled_back = False
        if swapped:
            if old is not None:
                _rollback_swap(Path(target["path"]), old, log)
                rolled_back = True
            elif not Path(target["path"]).exists() and backup_dir.exists():
                try:
                    _copy_tree(backup_dir, Path(target["path"]))
                    rolled_back = True
                    log.append("回滚：从备份恢复")
                except Exception as restore_exc:
                    log.append(f"回滚失败：{restore_exc}")
        manifest["status"] = "rolled_back" if rolled_back else "failed"
        manifest["error"] = f"{type(exc).__name__}: {exc}"
        manifest["completed_at"] = _now_iso()
        manifest["log"] = log
        try:
            _write_manifest(archive_dir, manifest)
        except Exception:
            pass
        if isinstance(exc, MarketError):
            raise
        raise MarketError(f"更新失败：{exc}") from exc


# --------------------------------------------------------------------------
# detail preview
# --------------------------------------------------------------------------
def fetch_remote_skill_md(payload: dict, refresh: bool = False) -> dict:
    provider = payload.get("provider") or payload.get("source")
    if provider not in ("skills.sh", "anthropics"):
        raise ValidationError("provider 必须是 skills.sh 或 anthropics")
    skill_id = _valid_name(str(payload.get("skill_id") or payload.get("name") or ""))
    source = _source_from_payload({"provider": provider, "skill_id": skill_id, "repo": payload.get("repo")})
    resolved = resolve_skill_source(source, refresh=refresh)
    entries = _collect_prefix_entries(resolved["tree"], resolved["source_prefix"])
    path = resolved["source_prefix"].rstrip("/") + "/SKILL.md"
    data = github_raw(resolved["repo"], resolved["commit"], path)
    text = data.decode("utf-8", errors="replace")
    front, raw = parse_frontmatter(text)
    return {
        "ok": True,
        "provider": provider,
        "repo": resolved["repo"],
        "skill_id": skill_id,
        "name": skill_id,
        "commit": resolved["commit"],
        "source_prefix": resolved["source_prefix"],
        "source_url": resolved["source_url"],
        "frontmatter": front,
        "frontmatter_raw": raw,
        "content": text,
        "file_count": len(entries),
        "total_size": sum(int(e.get("size") or 0) for e in entries),
        "files": [e["rel"] for e in entries],
        "fetched_at": _now_iso(),
    }


def market_status() -> dict:
    return {
        "index_path": str(INDEX_FILE),
        "index_exists": INDEX_FILE.is_file(),
        "archive_root": str(ARCHIVE_ROOT),
        "pool_root": str(POOL),
        "bots_root": str(BOTS_ROOT),
        "categories": list(CATEGORIES),
    }


def reset_memory_cache() -> None:
    with _LOCK:
        _MARKET_CACHE.clear()
        _CONTENT_CACHE.clear()
        _GH_MEM.clear()
        _PLANS.clear()
