"""Web 可视化界面：应用分类 / 一键发布 / 状态查询。

纯标准库实现（http.server），不依赖 Flask/FastAPI。
启动：appstore web --port 8090 [--host 0.0.0.0] [--board-config config/board.json]
API：
  GET  /                      App发布中枢页面（未登录时前端显示登录层）
  GET  /api/apps              应用目录（分类+应用）
  GET  /api/platforms         平台注册表
  GET  /api/config            App发布中枢配置信息（含登录/飞书状态）
  GET  /api/session           当前登录会话（无需登录）
  GET  /api/share-image       状态分享图 PNG（登录后可用）
  GET  /api/validate          校验凭证（返回 ok 列表）
  POST /api/login             {username, password} → 会话 Cookie
  POST /api/logout            退出登录
  POST /api/publish           {app_id, platform|all, dry_run, auto_review?}（publisher / owner；
                              auto_review 缺省为 true，即 Google 提交后自动送审）
  POST /api/status            {app_id, platform?}（viewer 可用）
  GET  /api/users             用户列表（owner 看全部；其他角色只返回自己）
  POST /api/users             {username, password, role, apps?} 新增（仅 owner，密码自动哈希落盘）
  POST /api/users/update      {username, password?, role?, apps?}（owner：改密码/角色/授权应用；
                              其他角色：只能改自己的密码，role/apps 字段会被拒绝）
  POST /api/users/delete      {username} 删除（仅 owner）
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .apk_meta import extract_apk_icon, parse_build, parse_apk
from . import jenkins
from .harmony_meta import read_harmony_meta
from .base import StoreError, TaskKilledError
from .error_hints import add_hints, error_hint
from .catalog import get_catalog
from .config import load_credentials
from .models import Platform
from .registry import get_adapter, list_platforms
from . import board_config
from . import feishu_bot

PLATFORM_VALUES = {p.value for p in Platform}

# Apple 也参与发布（提交 TestFlight 已上传的构建，不参与打包）
PUBLISH_PLATFORMS = set(PLATFORM_VALUES)
# 「全部平台」默认不含 Apple：只有显式勾选（或选了苹果构建）才发，避免没配密钥的账号被拖失败
ALL_PLATFORMS = PUBLISH_PLATFORMS - {"apple"}


def app_platforms(app, credentials):
    """按包名判断配置范围；只返回平台名，不传出密钥或依赖在线校验。"""
    package = app.get('package_name')
    harmony = app.get('huawei_harmony_package')
    query, publish = [], []
    required = {'oppo': ('client_id', 'client_secret'), 'honor': ('client_id', 'client_secret'),
                'huawei': ('client_id', 'client_secret'), 'vivo': ('access_key', 'access_secret'),
                'xiaomi': ('email', 'password', 'public_key'), 'google': ('service_account_json',)}

    def complete(entry, keys):
        return isinstance(entry, dict) and all(str(entry.get(k) or '').strip() for k in keys)

    android_ready = harmony_ready = False
    for key, config in credentials.items():
        if not package or key not in PLATFORM_VALUES or not isinstance(config, dict):
            continue
        apps = config.get('apps')
        if apps is not None and not isinstance(apps, dict):
            continue
        entry = apps.get(package) if apps is not None else config
        can_publish = True
        if key == 'apple':
            if not entry:
                continue
            aid = entry.get('app_id') if isinstance(entry, dict) else entry
            if not aid and not (isinstance(entry, dict) and entry.get('api_key')):
                continue
            api_key = entry.get('api_key') if isinstance(entry, dict) else None
            can_publish = str(aid or '').strip().isdigit() and complete(
                api_key or config.get('api_key'), ('issuer_id', 'key_id', 'private_key_path'))
        elif key == 'qq':
            if not (entry if apps is not None else config.get('app_id')) or not complete(config, ('user_id', 'access_secret')):
                continue
        elif key == 'huawei':
            if isinstance(entry, str):
                entry = dict(client_id=entry, client_secret=config.get('client_secret'))
            android_ready = complete(entry, required[key]) and entry.get('app_kind') != 'harmony'
            sub = (apps or {}).get(harmony) if harmony else None
            harmony_ready = complete(sub, (*required[key], 'app_id')) and sub.get('app_kind') == 'harmony'
            if not (android_ready or harmony_ready):
                continue
        else:
            if key == 'google' and isinstance(entry, str):
                entry = {'service_account_json': entry}
            if key not in required or not complete(entry, required[key]):
                continue
        query.append(key)
        if can_publish and not app.get('query_only'):
            publish.append(key)
    return dict(query_platforms=query, publish_platforms=publish, apple_ready='apple' in publish,
                huawei_android_ready=android_ready, harmony_ready=harmony_ready)

# ---- 任务持久化 ----
# APPSTORE_HISTORY_FILE 供测试隔离：跑测试服务/模拟脚本时指到临时文件，
# 避免误写误删真实发布历史（config/tasks_history.json）
_HISTORY_FILE = os.environ.get("APPSTORE_HISTORY_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "config", "tasks_history.json")
_LIVE_CACHE_FILE = os.environ.get("APPSTORE_LIVE_CACHE_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "config", "live_versions_cache.json")
_HISTORY_MAX = 500  # 仅限制 /api/tasks 返回给前端的条数（落盘不裁剪，历史永久保留）

_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")


def _load_index_html() -> str:
    """优先读外部模板文件；缺失回退内嵌。"""
    p = os.path.join(_TEMPLATE_DIR, "index.html")
    try:
        return open(p, encoding="utf-8").read()
    except OSError:
        return INDEX_HTML_FALLBACK


INDEX_HTML_FALLBACK = r"""<html><body><h1>模板文件缺失</h1><p>请创建 app_store/templates/index.html</p></body></html>
"""

INDEX_HTML = _load_index_html()


def _json_response(handler: BaseHTTPRequestHandler, payload: Any, status: int = 200) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _html_response(handler: BaseHTTPRequestHandler, html: str, status: int = 200) -> None:
    body = html.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


_ICON_EXTS = ((".png", "image/png"), (".webp", "image/webp"), (".jpg", "image/jpeg"), (".jpeg", "image/jpeg"))


def _bytes_response(handler: BaseHTTPRequestHandler, body: bytes, ctype: str, status: int = 200) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "public, max-age=86400")
    handler.end_headers()
    handler.wfile.write(body)


def _http_get_bytes(url: str, timeout: int = 30) -> tuple:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip() or "application/octet-stream"
    return data, ctype


def _play_store_icon(package_name: str) -> tuple:
    """Google Play 商店页抓应用图标（read-only，页面服务端渲染含图标 img）。"""
    from urllib.parse import quote
    url = "https://play.google.com/store/apps/details?id=" + quote(package_name)
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        html = resp.read().decode("utf-8", "replace")
    m = re.search(r'https://play-lh\.googleusercontent\.com/[A-Za-z0-9_-]+', html)
    if not m:
        raise StoreError("Play 商店页未找到图标 URL")
    return _http_get_bytes(m.group(0))


_BUILDS_GRACE_SECS = 15 * 60  # 刚上传尚未绑定的文件保护期（上传后前端数秒内即绑定，15 分钟足够兜住并发/慢操作）


def _builds_root() -> str:
    """安装包落盘根目录（上传与清理共用，避免两处路径不一致）。"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "builds")


def _cleanup_unreferenced_builds(catalog) -> Dict[str, Any]:
    """删除 builds/{apk,aab,app}/ 下未被任何应用引用的安装包。

    只扫 builds/ 指定子目录（catalog 里可能引用 Downloads 等外部路径，绝不碰）；
    修改时间在保护期内的文件跳过（刚上传、尚未绑定到应用的新包不误删）。
    任何失败只跳过该文件，不影响调用方。
    相对路径基准与 catalog.json 所在目录（catalog.base_dir）保持一致，
    避免服务器从其他工作目录启动时误判引用、误删在用安装包。
    """
    base_dir = str(getattr(catalog, "base_dir", "") or os.path.dirname(os.path.abspath(Handler.catalog_path)))
    builds_root = _builds_root()
    refs = set()
    for a in catalog.all_apps():
        for f in ("apk_build", "aab_build"):
            v = str(a.get(f) or "").strip()
            if v:
                refs.add(os.path.normpath(v if os.path.isabs(v) else os.path.join(base_dir, v)))
    removed, freed = [], 0
    now = time.time()
    with _task_lock:
        for pending in _PENDING_PATHS.values():
            harmony = pending.get('harmony_version') or {}
            refs.update(filter(None, (pending.get('apk'), pending.get('aab'), harmony.get('artifact_path'))))
    for sub in ("apk", "aab", "app"):
        d = os.path.join(builds_root, sub)
        if not os.path.isdir(d) or os.path.islink(d):
            continue
        for fn in os.listdir(d):
            if sub == 'app' and not fn.startswith('build-'):
                continue
            if not fn.lower().endswith("." + sub):
                continue
            p = os.path.normpath(os.path.join(d, fn))
            if p in refs:
                continue
            try:
                if now - os.path.getmtime(p) < (86400 if sub == 'app' else _BUILDS_GRACE_SECS):
                    continue  # 保护期内的新文件
                freed += os.path.getsize(p)
                os.remove(p)
                removed.append(fn)
            except OSError:
                pass
    return {"removed": removed, "freed": freed}


_BODY_MAX_BYTES = 10 * 1024 * 1024  # JSON 请求体上限（上传接口走 multipart，不受此限）


_GOOGLE_PROBE_TIMEOUT = 12  # 秒；凭证校验时换取 Google access token 的最长等待


def _cred_file_refs(creds: Dict[str, Any], key: str) -> List[Tuple[str, str]]:
    """收集某平台 credentials 里引用的本地凭证文件，返回 [(用途说明, 文件路径)]。"""
    cfg = creds.get(key) or {}
    refs: List[Tuple[str, str]] = []
    if key == "google":
        apps = cfg.get("apps") or {}
        for name, v in (apps or {"": cfg}).items():
            p = v.get("service_account_json") if isinstance(v, dict) else v
            if isinstance(p, str) and p:
                refs.append((f"google.{name or '默认'} service_account_json", p))
    elif key == "xiaomi":
        apps = cfg.get("apps") or {}
        for name, v in (apps or {"": cfg}).items():
            p = v.get("public_key") if isinstance(v, dict) else ""
            if p:
                refs.append((f"xiaomi.{name or '默认'} public_key", str(p)))
    elif key == "apple":
        p = (cfg.get("api_key") or {}).get("private_key_path") or ""
        if p:
            refs.append(("apple api_key.private_key_path", str(p)))
    return refs


def _app_names(creds: Dict[str, Any], key: str) -> List[str]:
    """返回某平台 credentials.apps 里配置的包名列表。"""
    apps = (creds.get(key) or {}).get("apps")
    if isinstance(apps, dict):
        return [str(k) for k in apps.keys()]
    return []


def _apps_report(configured: List[str], catalog_apps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按应用目录逐个标注某平台是否已配置凭证。

    前端据此展示「哪些应用配了、哪些没配」，因此不能截断——应用再多也全量返回。
    credentials 里有、但目录里没有的包名也列出来（标记已配置），避免配置了却看不见。
    """
    seen = set()
    rows: List[Dict[str, Any]] = []
    for a in catalog_apps:
        pkg = str(a.get("package_name") or "")
        if not pkg:
            continue
        seen.add(pkg)
        rows.append({
            "name": str(a.get("name") or a.get("id") or pkg),
            "package": pkg,
            "configured": pkg in configured,
        })
    for pkg in configured:
        if pkg not in seen:
            rows.append({"name": pkg, "package": pkg, "configured": True})
    return rows


def _check_cred_files(creds: Dict[str, Any], key: str) -> Tuple[List[str], int]:
    """校验引用的凭证文件是否存在、可读、格式正确。返回 (问题列表, 可读文件数)。"""
    problems: List[str] = []
    ok_count = 0
    seen = set()
    for label, raw in _cred_file_refs(creds, key):
        p = Path(raw).expanduser()
        if str(p) in seen:
            continue
        seen.add(str(p))
        if not p.is_file():
            problems.append(f"{label} 指向的文件不存在: {p}")
            continue
        try:
            data = p.read_bytes()
        except OSError as e:
            problems.append(f"{label} 无法读取: {e}")
            continue
        if key == "google":
            try:
                info = json.loads(data.decode("utf-8"))
            except Exception as e:  # noqa: BLE001
                problems.append(f"{label} 不是合法 JSON: {e}")
                continue
            missing = [f for f in ("client_email", "private_key", "token_uri") if not info.get(f)]
            if missing:
                problems.append(f"{label} 缺少字段: {'/'.join(missing)}")
                continue
        elif key == "xiaomi":
            try:
                from cryptography.x509 import load_pem_x509_certificate

                load_pem_x509_certificate(data, None)
            except ImportError:
                pass
            except Exception as e:  # noqa: BLE001
                problems.append(f"{label} 不是合法 X509 公钥证书: {e}")
                continue
        ok_count += 1
    return problems, ok_count


def _probe_google_auth(creds: Dict[str, Any]) -> List[str]:
    """用服务账号换取一次 access token（只读、无副作用），验证私钥有效且能连上 Google。"""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account
    except ImportError:
        return []  # 依赖缺失已由 adapter.check() 报出
    info: Optional[Dict[str, Any]] = None
    for _, raw in _cred_file_refs(creds, "google"):
        try:
            p = Path(raw).expanduser()
            if p.is_file():
                info = json.loads(p.read_text(encoding="utf-8"))
                break
        except Exception:  # noqa: BLE001
            continue
    if not info:
        return []  # 文件相关问题已在 _check_cred_files 里报出
    result: Dict[str, Any] = {}

    def _run() -> None:
        try:
            cred = service_account.Credentials.from_service_account_info(
                info, scopes=["https://www.googleapis.com/auth/androidpublisher"]
            )
            cred.refresh(Request())
            result["ok"] = True
        except Exception as e:  # noqa: BLE001
            result["error"] = str(e)[:300]

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(_GOOGLE_PROBE_TIMEOUT)
    if th.is_alive():
        return [f"Google 鉴权超时（>{_GOOGLE_PROBE_TIMEOUT} 秒），检查网络或代理"]
    if result.get("error"):
        return [f"Google 鉴权失败: {result['error']}"]
    return []


def _read_body(handler: BaseHTTPRequestHandler) -> Dict[str, Any]:
    """读取 JSON 请求体；格式非法时抛 StoreError（由 do_POST 统一转成 400 JSON）。"""
    raw_len = handler.headers.get("Content-Length") or "0"
    try:
        length = int(raw_len)
    except (TypeError, ValueError):
        raise StoreError(f"非法的 Content-Length: {raw_len}")
    if length < 0:
        raise StoreError("非法的 Content-Length")
    if length > _BODY_MAX_BYTES:
        raise StoreError(f"请求体过大（上限 {_BODY_MAX_BYTES // 1024 // 1024}MB）")
    if length == 0:
        return {}
    try:
        data = json.loads(handler.rfile.read(length).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise StoreError(f"请求体不是合法 JSON: {e}")
    if not isinstance(data, dict):
        raise StoreError("请求体须为 JSON 对象")
    return data


_UPLOAD_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 单文件上传上限 2GB（email 解析需整包读入内存，峰值约 2 倍）


def _parse_multipart_upload(handler: BaseHTTPRequestHandler) -> tuple:
    """解析 multipart/form-data 上传（cgi 模块已在 Python 3.13 移除，改用 email 解析）。

    返回 (ftype, filename, file_bytes)；非法输入抛 StoreError。
    """
    from email.parser import BytesParser
    from email.policy import default as email_policy

    ctype = handler.headers.get("Content-Type", "")
    if "multipart/form-data" not in ctype:
        raise StoreError("Content-Type 须为 multipart/form-data")
    raw_len = handler.headers.get("Content-Length") or "0"
    try:
        length = int(raw_len)
    except (TypeError, ValueError):
        raise StoreError(f"非法的 Content-Length: {raw_len}")
    if length <= 0:
        raise StoreError("上传内容为空")
    if length > _UPLOAD_MAX_BYTES:
        raise StoreError(f"文件过大（上限 {_UPLOAD_MAX_BYTES // 1024 // 1024}MB）")
    body = handler.rfile.read(length)
    # email 解析器需要完整报文：把 Content-Type 头拼回请求体前再解析
    raw = b"Content-Type: " + ctype.encode("latin-1") + b"\r\n\r\n" + body
    try:
        msg = BytesParser(policy=email_policy).parsebytes(raw)
    except Exception as e:
        raise StoreError(f"上传解析失败: {e}")
    ftype, filename, data = "", "", b""
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition") or ""
        if name == "type":
            ftype = (part.get_payload(decode=True) or b"").decode("utf-8", "replace").strip().lower()
        elif name == "file":
            filename = part.get_filename() or ""
            data = part.get_payload(decode=True) or b""
    if ftype not in ("aab", "apk", "app"):
        raise StoreError("缺少或错误的 type 参数（aab|apk|app）")
    if not filename or not data:
        raise StoreError("未收到文件")
    return ftype, filename, data




def _harmony_artifact(path, app):
    directory = os.path.abspath(os.path.join(_builds_root(), 'app'))
    if (not isinstance(path, str) or os.path.dirname(path) != directory
            or not re.fullmatch(r'build-[0-9a-f]{32}\.app', os.path.basename(path))
            or os.path.islink(directory) or os.path.islink(path) or not os.path.isfile(path)):
        raise StoreError('鸿蒙包路径无效或已过期，请重新选择')
    meta = read_harmony_meta(path)
    if not meta['package_name'] or meta['package_name'] != app.get('huawei_harmony_package'):
        raise StoreError('鸿蒙软件包与当前应用不匹配，请重新选择')
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return dict(meta, artifact_path=path, sha256=digest.hexdigest())


# ---- 任务系统（异步发布 + 进度）----
_task_lock = threading.Lock()
_TASKS: dict = {}
_PENDING_PATHS: dict = {}
_FINISHED_TASKS_MAX = 200  # 内存中最多保留的已完成任务条数（超出按完成时间淘汰最旧）


def _dlog(tag: str, msg: str) -> None:
    """调试日志：关键改动点（并发拦截/历史落盘/任务状态）打详细日志，方便验证排查。

    输出到服务日志（stdout，重定向到 tmpdoc/web-8090.log），带线程名可区分并行任务。
    """
    tname = threading.current_thread().name
    print(f"[{time.strftime('%H:%M:%S')}][{tag}][{tname}] {msg}", flush=True)


# ---- 全局上传并发闸（进程级，跨任务/跨应用共享）----
_upload_sem = None
_upload_sem_lock = threading.Lock()


def _get_upload_sem() -> threading.Semaphore:
    """多应用并行发布时限制同时上传的平台数，防止上行带宽被打满。

    上限来自 board.json 的 upload_concurrency（默认 2）。首次发布时初始化。
    闸的范围覆盖整个 adapter.publish()（上传为主，也含提交与 OPPO 提交确认等
    短等待）——各适配器上传实现私有无公共缝隙，按整段限流是唯一干净切口。
    """
    global _upload_sem
    if _upload_sem is None:
        with _upload_sem_lock:
            if _upload_sem is None:
                try:
                    n = board_config.upload_concurrency(Handler.board_config_path)
                except Exception:
                    n = 2
                _upload_sem = threading.Semaphore(n)
                _dlog("上传闸", f"初始化：全局上传并发上限 {n} 路（board.json upload_concurrency 可调）")
    return _upload_sem


def _history_path():
    p = os.path.abspath(_HISTORY_FILE)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


def _preserve_mode(tmp: str, path: str) -> None:
    """原子写防权限回退：让 tmp 继承目标文件的现有权限（目标不存在时 600）。

    open(tmp,"w") 按默认 umask 创建（通常 644），os.replace 后目标文件会继承
    tmp 的权限——不处理的话每次写都会把手工收紧的权限（如 chmod 600）静默回退。
    """
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        mode = 0o600
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass


_history_loaded = False  # _load_history() 成功后置 True；防外部进程未加载即写盘清空历史


def _load_history():
    """启动时把 config/tasks_history.json 里的历史任务加载进 _TASKS（供前端展示）。

    发布历史**永久保留**，加载时不做时间/条数过滤；文件只会在任务结束时整体重写。
    """
    global _history_loaded
    try:
        with open(_history_path(), "r", encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        return
    if not isinstance(items, list):
        return
    with _task_lock:
        for it in items:
            if not isinstance(it, dict) or not it.get("id") or it.get("dry_run"):
                continue
            tid = it["id"]
            if tid not in _TASKS:
                _TASKS[tid] = it
    _history_loaded = True


def _save_history():
    """把全部稳定任务（done/error/已取消）写盘；发布历史**永久保留**，不按时间/条数淘汰。

    多应用并行发布时，不同任务可能同时结束并同时触发写盘；写盘全程持锁串行化，
    避免两个线程写同一个 .tmp 文件导致内容交叉后损坏历史。

    防呆：只有 _load_history() 执行过（服务进程正常启动）才允许写盘。
    2026-10-23 事故：在独立进程里直接调用本函数做验证，_TASKS 为空 →
    空列表覆盖了正式文件（84KB 历史被清成 2 字节）。此后未加载过历史的进程
    一律拒绝写盘并记日志。
    """
    if not _history_loaded:
        _dlog("历史落盘", "拒绝写盘：本进程未执行 _load_history（非服务进程或未完成启动），跳过以免清空历史")
        return
    t0 = time.time()
    # 先探测锁是否被占：被占说明有另一个线程正在写盘，本线程将排队等待（串行化生效的证据）
    contended = not _task_lock.acquire(blocking=False)
    if contended:
        _task_lock.acquire()
    try:
        stable = [
            v for v in _TASKS.values()
            if v.get("status") in ("done", "error", "killed")
            and not v.get("dry_run")
        ]
        stable.sort(key=lambda x: x.get("finished_at", ""), reverse=True)
        items = stable
        if contended:
            _dlog("历史落盘", f"检测到并发写盘（锁被占用，已排队获得），本次将写入 {len(items)} 条")
        tmp = _history_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=1)
        _preserve_mode(tmp, _history_path())
        os.replace(tmp, _history_path())
        _dlog("历史落盘", f"完成：落盘 {len(items)} 条，耗时 {time.time()-t0:.3f}s"
              f"（最新: {(items[0].get('finished_at') or '?') if items else '无'}）")
    except Exception as e:
        _dlog("历史落盘", f"失败: {e!r}")
    finally:
        _task_lock.release()


def _new_task(app_id, platform, dry_run, apk_path="", aab_path="", version_name=""):
    tid = uuid.uuid4().hex[:12]
    with _task_lock:
        if any(t.get('app_id') == app_id and t.get('status') == 'running' for t in _TASKS.values()):
            raise StoreError('该应用已有任务进行中，请勿重复提交')
        _TASKS[tid] = {
            "id": tid, "app_id": app_id, "platform": platform, "dry_run": dry_run,
            "version_name": version_name,
            "status": "running", "progress": 0, "stage": "准备中",
            "steps": [], "results": [], "errors": [],
            "upload": None,
            # 并行发布：按平台分组的步骤/状态/上传进度（前端点击芯片切换查看）
            "psteps": {}, "pstate": {}, "uploads": {}, "kill_req": False,
        }
        _PENDING_PATHS[tid] = {"apk": apk_path, "aab": aab_path}
    return tid


def _step(tid, msg, level="info"):
    ts = time.strftime("%H:%M:%S")
    with _task_lock:
        if tid in _TASKS:
            _TASKS[tid]["steps"].append(f"[{ts}] {msg}")


def _update(tid, **kw):
    with _task_lock:
        if tid in _TASKS:
            _TASKS[tid].update(kw)
            if kw.get("status") in ("done", "error", "killed"):
                if not _TASKS[tid].get("finished_at"):
                    _TASKS[tid]["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                # 任务结束后参数已无用处，及时释放引用
                _PENDING_PATHS.pop(tid, None)
                # 已完成任务数量超上限时淘汰最旧的，避免内存无限增长
                finished = [k for k, v in _TASKS.items()
                            if v.get("status") in ("done", "error", "killed")]
                if len(finished) > _FINISHED_TASKS_MAX:
                    finished.sort(key=lambda k: _TASKS[k].get("finished_at", ""))
                    for k in finished[: len(finished) - _FINISHED_TASKS_MAX]:
                        _TASKS.pop(k, None)
    # _save_history 有自己的锁，在外部调用避免死锁
    if kw.get("status") in ("done", "error", "killed"):
        t = _TASKS.get(tid) or {}
        _dlog("任务终态", f"tid={tid} app={t.get('app_id') or '?'} v{t.get('version_name') or '?'} "
              f"状态={kw.get('status')} 成功 {len(t.get('results') or [])} / 失败 {len(t.get('errors') or [])} "
              f"平台={t.get('platform')} → 触发历史落盘")
        _save_history()
        if t.get('harmony_draft_only'):
            return  # 草稿不发送正式发布通知，也不写正式提审表
        # 飞书群通知（异步线程，失败不影响任务结果；dry-run 不通知）
        if not kw.get("_no_notify") and not _TASKS.get(tid, {}).get("notify_started"):
            with _task_lock:
                t = _TASKS.get(tid)
                if t is not None and not t.get("dry_run"):
                    t["notify_started"] = True
                    notify_needed = True
                else:
                    notify_needed = False
            if notify_needed:
                threading.Thread(target=_notify_feishu_publish, args=(tid,), daemon=True).start()
        # 发布历史写飞书电子表格（异步线程，失败不影响任务结果；dry-run 不写；
        # 未配置 feishu.sheet / 无匹配工作表的应用静默跳过）
        with _task_lock:
            t = _TASKS.get(tid)
            if t is not None and not t.get("dry_run") and not t.get("sheet_started"):
                t["sheet_started"] = True
                threading.Thread(target=_sheet_record, args=(tid,), daemon=True).start()


def _pstep(tid: str, plat: str, msg: str, level: str = "info"):
    """按平台分组的步骤日志（并行发布时前端切换查看对应平台）。"""
    ts = time.strftime("%H:%M:%S")
    with _task_lock:
        t = _TASKS.get(tid)
        if t is not None:
            t.setdefault("psteps", {}).setdefault(plat, []).append(f"[{ts}] {msg}")


def _pstate(tid: str, plat: str, st: str):
    """平台级状态：pending / running / done / error。"""
    with _task_lock:
        t = _TASKS.get(tid)
        if t is not None:
            t.setdefault("pstate", {})[plat] = st


def _pupload(tid: str, plat: str, sent: int, total: int):
    """按平台的上传字节进度。"""
    with _task_lock:
        t = _TASKS.get(tid)
        if t is not None:
            t.setdefault("uploads", {})[plat] = {
                "sent": sent, "total": total, "pct": f"{100*sent/(total or 1):.0f}%"}


def _check_kill(tid: str):
    '''停止发布：任务被标记 kill_req 后，由各平台线程的回调调用并抛异常，中断上传/流程。'''
    with _task_lock:
        t = _TASKS.get(tid)
        if t is not None and t.get("kill_req"):
            raise TaskKilledError()


def _record_error(tid: str, plat: str, targets, msg: str, label: str = "错误", state=""):
    """平台线程失败：记录错误 + 推进整体进度（锁外再写状态，Lock 不可重入）。
    label 用于区分普通错误与手动停止（传空串则只显示 msg 本身）。"""
    item = {"platform": plat, "error": msg}
    hint = error_hint(plat, msg, state)
    if hint:
        item["hint"] = hint
    with _task_lock:
        t = _TASKS.get(tid)
        if t is not None:
            t.setdefault("errors", []).append(item)
            done_n = len(t.get("results") or []) + len(t.get("errors") or [])
            t["progress"] = min(95, 15 + int(75 * done_n / max(1, len(targets))))
    _pstate(tid, plat, "error")
    text = f"{label} {msg}" if label else msg
    _step(tid, f"  {plat}: {text}", "error")
    _pstep(tid, plat, text, "error")


def _publish_worker(tid: str):
    from .catalog import get_catalog
    from .config import load_credentials
    from .registry import get_adapter
    from .models import Platform

    with _task_lock:
        t = _TASKS.get(tid)
        if not t:
            return
        app_id, platform, dry_run = t["app_id"], t["platform"], t["dry_run"]
        params = dict(_PENDING_PATHS.get(tid, {}))
    try:
        catalog = get_catalog(Handler.catalog_path)
        creds = load_credentials(Handler.credentials_path)
        # 先解析目标平台，再构造 Release：安装包路径只按目标平台附带，
        # 避免目录里保存的其他平台旧路径（如已被清理的 APK 文件）阻塞本次发布
        available = app_platforms(catalog.get_app(app_id), creds)['publish_platforms']
        if platform == "all":
            targets = [k for k in available if k in ALL_PLATFORMS]
            # 前端选了苹果构建时，「全部」也把 Apple 带上
            if params.get("apple_build") and "apple" in available:
                targets.append("apple")
            display = "全部已配平台"
        elif "," in platform:
            parts = [p.strip() for p in platform.split(",") if p.strip() in PUBLISH_PLATFORMS]
            targets = [p for p in parts if p in creds]
            display = ", ".join(targets)
        else:
            targets = [platform] if platform in PUBLISH_PLATFORMS else [p for p in [platform] if p in creds]
            display = platform
        if not targets or any(k not in available for k in targets):
            raise StoreError('应用平台配置已变化，请刷新后重新选择')
        _step(tid, f"目标平台: {display}")
        # 回写解析后的平台列表（"all" 时前端芯片/标题能显示具体平台）
        _update(tid, platform=",".join(targets))

        # 按目标平台解析安装包路径：Google 用 AAB、国内平台用 APK；
        # 显式传入的路径优先，目录配置（aab_build/apk_build）仅在对应类型平台被发布时回落
        _app = catalog.get_app(app_id)
        _b = catalog._build_paths(_app)
        need_aab = "google" in targets
        # APK 何时必需：除华为外的国内平台必选；华为有 APK 就发 Android 包，
        # 只发华为且选了 Harmony 版本时可只用 AGC 上的包（不传本机 APK）
        harmony_pkg = str(_app.get("huawei_harmony_package") or "").strip()
        harmony_sel = bool(harmony_pkg and params.get("harmony_version"))
        apk_mandatory = any(t not in ("google", "huawei", "apple") for t in targets)
        aab_p = params.get("aab", "") or (_b["aab"] if need_aab else "")
        apk_p = params.get("apk", "")
        if not apk_p and apk_mandatory:
            apk_p = _b["apk"]
        if not apk_p and "huawei" in targets and not harmony_sel:
            apk_p = _b["apk"]  # 仅华为且未选 Harmony：沿用目录配置的 APK
        release = catalog.to_release(
            app_id=app_id,
            version_name=params.get("version_name", ""),
            version_code=params.get("version_code"),
            platform="google" if platform == "google" else "cn",
            release_notes=params.get("release_notes", ""),
            track=params.get("track", ""),
            apk_path=apk_p,
            aab_path=aab_p,
            online_time=params.get("online_time"),
            catalog_fallback=False,
        )
        release.metadata["auto_review"] = bool(params.get("auto_review"))
        release.metadata["release_mode"] = params.get("release_mode") or "staged"
        release.metadata["apple_release_type"] = params.get("apple_release_type") or ""
        release.metadata["release_notes_l10n"] = params.get("release_notes_l10n") or {}
        # 华为 Harmony：只有选了 AGC 构建版本才走 Harmony 提审；不选则华为只发 Android 包
        # （Harmony 包名与 Android 包名不同，需一并带上供适配器匹配凭证）
        if harmony_sel:
            release.metadata["harmony_package"] = harmony_pkg
            release.metadata["harmony_version"] = params["harmony_version"]
            for field in ('harmony_action', 'harmony_plan', 'harmony_draft_only'):
                release.metadata[field] = params.get(field)
        if params.get("apple_build"):
            # Apple：提交 TestFlight 已上传的构建（不传本机安装包）
            release.metadata["apple_build"] = params["apple_build"]
        _step(tid, f"包名: {release.package_name} v{release.version_name or '?'}")
        if release.version_name:
            _update(tid, version_name=release.version_name)  # 实际发布的版本号（含 catalog 回落）
        if release.version_code:
            _update(tid, version_code=release.version_code)
        # 版本标签：按任务实际发布内容组合（安卓 / 鸿蒙 / iOS，版本号不带 v 前缀），随任务持久化，
        # 供飞书通知标题、电子表格与前端历史展示。只发鸿蒙/苹果时不再显示残留的安卓 version_name。
        # 安卓段以「是否携带了安卓安装包」为准：只发鸿蒙的华为任务没有 APK/AAB，不能显示安卓版本号
        _segs: List[str] = []
        _parts: Dict[str, str] = {}
        if (apk_p or aab_p) and release.version_name:
            _segs.append(f"Android {release.version_name}")
            _parts["android"] = str(release.version_name)
        _hv = params.get("harmony_version")
        _hv_name = str(_hv.get("version_name") or "") if isinstance(_hv, dict) else ""
        if _hv_name and "huawei" in targets:
            _segs.append(f"鸿蒙 {_hv_name}")
            _parts["harmony"] = _hv_name
        _ab = params.get("apple_build")
        _ab_name = str(_ab.get("version_name") or "") if isinstance(_ab, dict) else ""
        if _ab_name and "apple" in targets:
            _segs.append(f"iOS {_ab_name}")
            _parts["ios"] = _ab_name
        # version_parts 结构化存各端版本（android/harmony/ios），飞书电子表格
        # 「版本」列用它按提审成功的平台组合出「Android：x，iOS：x，Harmony：x」
        label = ' + '.join(_segs)
        if params.get('harmony_draft_only'):
            label = '仅保存草稿 · ' + label
        _update(tid, version_label=label, version_parts=_parts)
        _update(tid, progress=8, stage="读取配置")
        # 并行发布：每个平台一个线程同时执行各自的发布流程，互不阻塞
        with _task_lock:
            if tid in _TASKS:
                _TASKS[tid]["psteps"] = {k: [] for k in targets}
                _TASKS[tid]["pstate"] = {k: "pending" for k in targets}
                _TASKS[tid]["uploads"] = {}
        _update(tid, progress=15, stage="并行发布中" if len(targets) > 1 else (f"发布 {targets[0]}" if targets else "无目标平台"))

        import copy as _copy
        from concurrent.futures import ThreadPoolExecutor

        def _run_one(key: str):
            # 每平台独立 Release 副本：上传进度/步骤回调互不覆盖（共享对象在并行下会竞争）
            rel = _copy.deepcopy(release)
            _pstate(tid, key, "running")
            _step(tid, f"→ {key}: 开始")
            _pstep(tid, key, '开始保存鸿蒙草稿' if params.get('harmony_draft_only') else '开始发布')
            try:
                adapter = get_adapter(key, creds)
                problems = adapter.check()
                if problems:
                    raise StoreError("；".join(problems))
                _step(tid, f"  {key}: 凭证校验通过")
                _pstep(tid, key, "凭证校验通过")
                # 上传进度/步骤回调：写入按平台分组的字段（前端按选中平台展示）；
                # 回调前先检查停止请求（kill_req），被停止时抛 TaskKilledError 中断当前平台线程
                def _progress_cb(sent, total):
                    _check_kill(tid)
                    _pupload(tid, key, sent, total)

                def _step_cb(msg):
                    _check_kill(tid)
                    _pstep(tid, key, msg)
                    _step(tid, f"  {key}: {msg}")
                rel.metadata["_progress_cb"] = _progress_cb
                rel.metadata["_step_cb"] = _step_cb

                # 纯停止检查（无日志副作用）：给上传后长等待环节用（如 Google
                # AAB processing 轮询最长 5 分钟，期间无进度/步骤回调，停止请求
                # 原先只能等到轮询结束才生效）
                def _kill_cb():
                    _check_kill(tid)
                rel.metadata["_kill_cb"] = _kill_cb
                # 全局上传闸：限制同时上传/发布的平台数（跨任务共享）。
                # 等待期间每 2s 响应一次停止请求，避免排队平台无法被停止
                sem = _get_upload_sem()
                waited = False
                while not sem.acquire(timeout=2):
                    if not waited:
                        waited = True
                        _step(tid, f"  {key}: 等待上传通道（已达并发上限，排队中）…")
                        _pstep(tid, key, "等待上传通道（其他平台上传中，排队）")
                        _dlog("上传闸", f"排队：{key}（app={app_id} tid={tid}）等待上传通道")
                    _check_kill(tid)  # 排队中也能被停止打断
                if waited:
                    _dlog("上传闸", f"放行：{key}（app={app_id} tid={tid}）获得上传通道")
                try:
                    res = adapter.publish(rel, dry_run=dry_run)
                finally:
                    sem.release()
                ok = bool(res.ok)
                item = {"platform": key, "ok": ok, "message": res.message,
                        "remote_reference": res.remote_reference, "state": res.state.value}
                if not ok:
                    item['hint'] = error_hint(key, res.message)
                with _task_lock:
                    t = _TASKS.get(tid)
                    if t is not None:
                        t.setdefault("results", []).append(item)
                        done_n = len(t.get("results") or []) + len(t.get("errors") or [])
                        t["progress"] = min(95, 15 + int(75 * done_n / max(1, len(targets))))
                _pstate(tid, key, "done" if ok else "error")
                _step(tid, f"  {key}: {'完成' if ok else '失败'} - {res.message}", "ok" if ok else "error")
                _pstep(tid, key, f"{'完成' if ok else '失败'} - {res.message}", "ok" if ok else "error")
            except TaskKilledError:
                _record_error(tid, key, targets, "已手动停止", label="")
            except StoreError as e:
                msg = str(e)
                if isinstance(e.__cause__, StoreError) and str(e.__cause__) not in msg:
                    msg += '\n' + str(e.__cause__)
                _record_error(tid, key, targets, msg, state=getattr(e, 'apple_state', ''))
            except Exception as e:  # 线程内兜底，单平台异常不影响其他平台线程
                # 适配器可能把回调抛出的 TaskKilledError 包装成普通异常，这里按停止请求归一处理
                if _TASKS.get(tid, {}).get("kill_req"):
                    _record_error(tid, key, targets, "已手动停止", label="")
                else:
                    _record_error(tid, key, targets, f"异常: {e}")

        if targets:
            with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                futures = [pool.submit(_run_one, key) for key in targets]
                for f in futures:
                    f.result()  # 等全部平台结束后再汇总
        with _task_lock:
            t = _TASKS.get(tid) or {}
            results = list(t.get("results") or [])
            errors = list(t.get("errors") or [])
            kill_req = bool(t.get("kill_req"))
        # 汇总：errors 非空或任一平台返回 ok=False 都视为失败（含部分失败），
        # 不能无条件标 done，否则前端会误显示「发布成功」；被手动停止的任务统一标 killed
        failed_n = len(errors) + sum(1 for r in results if not r.get("ok"))
        ok_n = sum(1 for r in results if r.get("ok"))
        if kill_req:
            final_status, final_stage = "killed", "已手动停止"
        elif failed_n == 0:
            final_status, final_stage = "done", "全部完成"
        elif ok_n > 0:
            final_status, final_stage = "error", "部分失败"
        else:
            final_status, final_stage = "error", "提审失败"
        if params.get('harmony_draft_only') and not kill_req:
            final_stage = '草稿已确认，未提审' if not failed_n else '草稿操作失败，未提审'
        _update(tid, status=final_status, progress=100, stage=final_stage,
                results=results, errors=errors)
        if kill_req:
            _step(tid, "发布已手动停止", "error")
        elif failed_n:
            _step(tid, f"共 {failed_n} 个平台失败", "error")
        else:
            _step(tid, '鸿蒙草稿核对完成，未提审' if params.get('harmony_draft_only') else '发布流程全部完成')
    except Exception as e:
        _step(tid, f"异常: {e}", "error")
        _update(tid, status="error", stage="失败", progress=100)

# ---- 登录会话（内存态；重启后需重新登录）----
_session_lock = threading.Lock()
_SESSIONS: Dict[str, Dict[str, Any]] = {}  # token -> {username, role, expires_at}
_SESSION_COOKIE = "board_session"

# viewer 也能调用的 POST 接口（只读性质）；其余 POST 一律要求 publisher/owner
_READ_ONLY_POST_PATHS = {"/api/login", "/api/logout", "/api/status", "/api/apk/meta"}


def _now_ts() -> float:
    return time.time()


def _session_clean() -> None:
    """清掉过期会话（在锁内调用）。"""
    now = _now_ts()
    for k in [k for k, v in _SESSIONS.items() if v.get("expires_at", 0) < now]:
        _SESSIONS.pop(k, None)


def _session_get(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    with _session_lock:
        _session_clean()
        s = _SESSIONS.get(token)
        if not s:
            return None
        # 滑动续期：访问即刷新过期时间（有效期由 board.json session_days 控制）
        days = board_config.session_days(Handler.board_config_path)
        s["expires_at"] = _now_ts() + days * 86400
        return {"username": s["username"], "role": s["role"], "apps": s.get("apps")}


def _session_create(username: str, role: str, apps: Optional[List[str]] = None) -> str:
    token = secrets.token_urlsafe(32)
    days = board_config.session_days(Handler.board_config_path)
    with _session_lock:
        _session_clean()
        _SESSIONS[token] = {
            "username": username, "role": role, "apps": apps,
            "expires_at": _now_ts() + days * 86400,
        }
        # 同一用户旧会话收敛（防无限累积；允许双端并存，只保留最近两个）
        mine = [k for k, v in _SESSIONS.items() if v["username"] == username]
        if len(mine) > 2:
            for k in sorted(mine)[:-2]:
                _SESSIONS.pop(k, None)
    return token


def _session_drop(token: str) -> None:
    with _session_lock:
        _SESSIONS.pop(token, None)


def _session_drop_by_user(username: str) -> None:
    """踢掉某用户的全部现有会话（改密码/改角色/删账号后调用，强制重新登录）。

    role 存在会话里，改角色必须踢会话才能生效；改密码/删账号同理。
    """
    with _session_lock:
        for k in [k for k, v in _SESSIONS.items() if v.get("username") == username]:
            _SESSIONS.pop(k, None)


def _read_cookie(handler: BaseHTTPRequestHandler, name: str) -> str:
    raw = handler.headers.get("Cookie") or ""
    try:
        jar = http_cookies.SimpleCookie()
        jar.load(raw)
        morsel = jar.get(name)
        return morsel.value if morsel else ""
    except http_cookies.CookieError:
        return ""


def _set_cookie(handler: BaseHTTPRequestHandler, name: str, value: str, max_age: int) -> None:
    """写入会话 Cookie（HttpOnly + SameSite=Lax；HTTP 内网环境不加 Secure）。"""
    handler.send_header(
        "Set-Cookie",
        f"{name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}")


def _auth_enabled() -> bool:
    return board_config.auth_enabled(Handler.board_config_path)


def _request_user(handler: BaseHTTPRequestHandler) -> Optional[Dict[str, Any]]:
    """从 Cookie 会话取当前用户；未开启鉴权时视为本机 owner 模式（全部权限）。"""
    if not _auth_enabled():
        return {"username": "", "role": "owner", "apps": None}
    return _session_get(_read_cookie(handler, _SESSION_COOKIE))


def _user_apps(user: Optional[Dict[str, Any]]) -> Optional[List[str]]:
    """当前用户可用应用范围：None = 全部应用；list = 白名单（可能为空）。"""
    if not user:
        return []
    if user.get("role") == "owner" or not _auth_enabled():
        return None
    apps = user.get("apps")
    if apps is None:  # 未配置 apps 键 = 全部应用（向后兼容旧配置）
        return None
    return [str(a) for a in apps]


def _can_app(user: Optional[Dict[str, Any]], app_id: str) -> bool:
    scope = _user_apps(user)
    return scope is None or app_id in scope


def _require_app(user: Optional[Dict[str, Any]], app_id: str) -> None:
    """无该应用权限时抛 StoreError（写接口统一转 400/403 → 前端提示）。"""
    if not _can_app(user, app_id):
        raise StoreError(f"当前账号没有应用 {app_id} 的权限，请联系 owner 授权")


def _same_origin(handler: BaseHTTPRequestHandler) -> bool:
    """写操作 POST 的 CSRF 加固：Origin 存在时必须与 Host 同源。

    SameSite=Lax Cookie 已挡跨站 POST；这里对带 Origin 的请求再做一道校验，
    防御不支持 SameSite 的老浏览器/WebView。
    """
    origin = handler.headers.get("Origin")
    if not origin:
        return True
    host = handler.headers.get("Host") or ""
    try:
        o = urlparse(origin)
        return (o.netloc or "") == host
    except Exception:
        return False


def _users_to_save(users: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 list_users() 的结果规范成写回格式：统一转 password_sha256，明文密码不落盘。

    apps 为 None 时省略该键（= 全部应用，向后兼容）；[] 表示无应用，需显式写入。
    """
    out: List[Dict[str, Any]] = []
    for u in users:
        e = {"username": u["username"], "role": u["role"]}
        if u.get("password_sha256"):
            e["password_sha256"] = u["password_sha256"]
        elif u.get("password"):
            e["password_sha256"] = hashlib.sha256(u["password"].encode("utf-8")).hexdigest()
        if u.get("apps") is not None:
            e["apps"] = list(u.get("apps") or [])
        out.append(e)
    return out


# ---- 状态查询 / 图标解析（HTTP 接口与飞书机器人共用）----

def _is_transient_query_error(msg: str) -> bool:
    """判断查询报错是否是网络类瞬时错误（并发查询时偶发 HTTPSConnectionPool 连接失败）。

    只有这类错误才重试一次；凭证缺失/包名不存在等业务错误不重试。
    """
    m = msg or ""
    for kw in ("网络", "连接", "超时", "Connection", "Timeout", "DNS", "timed out", "resolve"):
        if kw in m:
            return True
    return False


def _latest_local_release(app_id: str, platform: str) -> Optional[Dict[str, Any]]:
    """本地最近一次某平台成功提审的任务发布参数 {version_code, version_name, online_time}。

    应用宝定时发布审核通过后接口只回 audit=3（无法区分已上架/待定时发布），
    用最近一次成功提审的 version_code 与线上版本号比对来推断「待发布」。
    另外应用宝的审核状态接口不返回待审版本号，审核中时用这里的
    version_code / version_name 补上「审核中」版本，分享图才不会只剩一句文案。
    """
    best_key, best = "", None
    with _task_lock:
        for t in _TASKS.values():
            if t.get("dry_run") or t.get("app_id") != app_id:
                continue
            finished = t.get("finished_at") or ""
            if not finished:
                continue  # 进行中的任务：此时必在审核中，用不上定时推断
            results = t.get("results") or []
            if not any(isinstance(r, dict) and r.get("platform") == platform and r.get("ok")
                       for r in results):
                continue
            if finished >= best_key:
                best_key, best = finished, {
                    "version_code": t.get("version_code"),
                    "version_name": t.get("version_name"),
                    "online_time": t.get("online_time"),
                }
    if best and best.get("version_code"):
        return best
    return None


def _local_version_name_map(app_id: str, platform: str) -> Dict[int, str]:
    """本地成功提审过的 version_code -> version_name。

    小米 dev/query 只回线上版本号（onlineVersionCode），没有线上版本名，
    用它把版本号翻成名称，分享图「已上架」行才不会只显示一串数字。
    """
    m: Dict[int, str] = {}
    with _task_lock:
        for t in _TASKS.values():
            if t.get("dry_run") or t.get("app_id") != app_id:
                continue
            results = t.get("results") or []
            if not any(isinstance(r, dict) and r.get("platform") == platform and r.get("ok")
                       for r in results):
                continue
            try:
                code = int(t.get("version_code"))
            except (TypeError, ValueError):
                continue
            name = str(t.get("version_name") or "")
            if code and name:
                m[code] = name
    return m


_live_cache_lock = threading.Lock()
_live_cache_loaded = False
_LIVE_CACHE: Dict[str, Dict[str, Dict[str, Any]]] = {}


def _live_cache_path() -> str:
    p = os.path.abspath(_LIVE_CACHE_FILE)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


def _ensure_live_cache_loaded() -> None:
    global _live_cache_loaded
    if _live_cache_loaded:
        return
    try:
        with open(_live_cache_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _LIVE_CACHE.update(data)
    except Exception:
        pass
    _live_cache_loaded = True


def _sync_live_version_cache(app_id: str, platform_key: str, status_dict: Dict[str, Any]) -> None:
    """记录已确认的在架版本；当审核中/待发布/被拒且接口未返回线上版本时用本地缓存补齐。"""
    names = [str(x) for x in (status_dict.get("live_version_names") or []) if str(x)]
    codes = list(status_dict.get("live_version_codes") or [])
    state = str(status_dict.get("state") or "")
    with _live_cache_lock:
        _ensure_live_cache_loaded()
        if names or codes:
            app_cache = _LIVE_CACHE.setdefault(app_id, {})
            prev = app_cache.get(platform_key) or {}
            if prev.get("names") != names or prev.get("codes") != codes:
                app_cache[platform_key] = {
                    "names": names,
                    "codes": codes,
                    "updated_at": status_dict.get("checked_at") or "",
                }
                try:
                    path = _live_cache_path()
                    tmp = path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(_LIVE_CACHE, f, ensure_ascii=False, indent=1)
                    _preserve_mode(tmp, path)
                    os.replace(tmp, path)
                except Exception as e:
                    _dlog("已上架版本缓存写盘", f"失败: {e!r}")
        elif state in ("reviewing", "pending", "rejected", "draft", "submitted"):
            cached = (_LIVE_CACHE.get(app_id) or {}).get(platform_key) or {}
            c_names = [str(x) for x in (cached.get("names") or []) if str(x)]
            c_codes = list(cached.get("codes") or [])
            if c_names or c_codes:
                status_dict["live_version_names"] = c_names
                status_dict["live_version_codes"] = c_codes


def query_app_status(app_id: str, platform: str = "all") -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """查询某应用在各平台的状态（/api/status 与飞书机器人共用这套实现）。

    返回 (statuses, errors)，字段结构与 /api/status 响应一致。
    """
    catalog = get_catalog(Handler.catalog_path)
    app = catalog.get_app(app_id)
    package = app.get("package_name") or ""
    if not package:
        raise StoreError(f"应用 {app_id} 尚未配置 package_name")
    creds = load_credentials(Handler.credentials_path)
    huawei_harmony_pkg = str(app.get("huawei_harmony_package") or "").strip()
    configured = app_platforms(app, creds)
    available = configured['query_platforms']
    if not configured['harmony_ready']:
        huawei_harmony_pkg = ''
    subplatforms = []
    if huawei_harmony_pkg and huawei_harmony_pkg != package:
        if configured['huawei_android_ready']:
            subplatforms.append('huawei_android')
        subplatforms.append('huawei_harmony')
    raw_targets = available if platform == 'all' else [p.strip() for p in platform.split(',') if p.strip()]
    if not raw_targets or any(p not in available + subplatforms for p in raw_targets):
        raise StoreError('当前应用未配置所选查询平台，请刷新后重新选择')

    targets: List[str] = []
    for k in raw_targets:
        if k == "huawei" and subplatforms:
            for sub in subplatforms:
                if sub not in targets:
                    targets.append(sub)
        elif k not in targets:
            targets.append(k)

    def query_one(key: str) -> Dict[str, Any]:
        # 网络类瞬时错误重试一次（并发查询时偶发连接失败，重试后大多能恢复）；
        # 凭证/包名等业务错误直接抛出，不重试。
        last_err: Exception = StoreError(f"查询 {key} 失败")
        for attempt in (1, 2):
            try:
                provider = "huawei" if key in ("huawei_android", "huawei_harmony") else key
                adapter = get_adapter(provider, creds)
                if key == "huawei_android":
                    s = adapter.query_status(package)
                elif key == "huawei_harmony":
                    s = adapter.query_status(huawei_harmony_pkg)
                elif key == "huawei" and huawei_harmony_pkg:
                    s = adapter.query_status(package, huawei_harmony_pkg)
                elif key == "qq":
                    # 应用宝：带上本地最近提审记录，用于定时发布「待发布」推断
                    s = adapter.query_status(package, local_release=_latest_local_release(app_id, "qq"))
                elif key == "xiaomi":
                    # 小米：dev/query 不返回提审版本与审核状态，用本地最近提审版本
                    # 与线上版本号比对推断「审核中」（提审版本 > 线上版本）
                    s = adapter.query_status(
                        package,
                        local_release=_latest_local_release(app_id, "xiaomi"),
                        release_map=_local_version_name_map(app_id, "xiaomi"),
                    )
                else:
                    s = adapter.query_status(package)
                res = {
                    "platform": key, "state": s.state.value,
                    "live_version_codes": s.live_version_codes,
                    "live_version_names": s.live_version_names,
                    "draft_version_names": s.draft_version_names,
                    "reviewing_version_names": s.reviewing_version_names,
                    "pending_version_names": list(getattr(s, "pending_version_names", [])),
                    "pending_release_time": getattr(s, "pending_release_time", ""),
                    "beta_version_names": list(getattr(s, "beta_version_names", [])),
                    "alpha_version_names": list(getattr(s, "alpha_version_names", [])),
                    "internal_version_names": list(getattr(s, "internal_version_names", [])),
                    "audit_note": s.audit_note,
                    "review_report_url": getattr(s, "review_report_url", ""),
                    "google_release_now": bool(getattr(s, "google_release_now", False)),
                    "apple_release_now": bool(getattr(s, "apple_release_now", False)),
                    "review_message": s.review_message,
                    "checked_at": s.checked_at,
                }
                if key == "oppo":
                    current = (s.raw or {}).get("data") or {}
                    res["current_version_code"] = int(current.get("version_code") or 0)
                    res["current_version_name"] = str(current.get("version_name") or "")
                _sync_live_version_cache(app_id, key, res)
                return res
            except StoreError as e:
                last_err = e
                if attempt == 1 and _is_transient_query_error(str(e)):
                    time.sleep(0.5)
                    continue
                raise
            except Exception as e:
                last_err = e
                if attempt == 1 and _is_transient_query_error(str(e)):
                    time.sleep(0.5)
                    continue
                raise
        raise last_err

    statuses, errors = [], []
    # 多个平台并发查询：各平台接口互相独立，串行时总耗时等于各平台之和。
    # 并发上限压到 4，避免一次 8 个连接把网络压出 HTTPSConnectionPool 连接失败
    # （实测全并发时 OPPO/华为/vivo/荣耀偶发连接错误导致漏平台）。
    if len(targets) > 1:
        from concurrent.futures import ThreadPoolExecutor
        workers = min(len(targets), 4)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(query_one, key): key for key in targets}
            for fut in futures:
                key = futures[fut]
                try:
                    statuses.append(fut.result())
                except StoreError as e:
                    errors.append({"platform": key, "error": str(e)})
                except Exception as e:  # 单平台未预期异常不丢已查到的其他平台结果
                    errors.append({"platform": key, "error": f"异常: {e}"})
    else:
        for key in targets:
            try:
                statuses.append(query_one(key))
            except StoreError as e:
                errors.append({"platform": key, "error": str(e)})
            except Exception as e:
                errors.append({"platform": key, "error": f"异常: {e}"})
    add_hints({'errors': errors})
    return statuses, errors


def resolve_app_icon(app_id: str) -> Optional[bytes]:
    """解析应用图标字节（catalog.icon 显式配置 > APK 提取 > Apple artwork > Play 商店页）。

    从 /api/app/icon 抽出来的共用逻辑：HTTP 接口与飞书分享图都用。
    结果缓存到 <catalog目录>/icons/{app_id}.{ext}（与原实现一致）。
    """
    app = get_catalog(Handler.catalog_path).get_app(app_id)
    icons_dir = os.path.join(os.path.dirname(os.path.abspath(Handler.catalog_path)), "icons")
    os.makedirs(icons_dir, exist_ok=True)
    icon_ref = str(app.get("icon") or "").strip()
    src_marker = os.path.join(icons_dir, app_id + ".src")
    try:
        with open(src_marker, "r", encoding="utf-8") as f:
            cached_src = f.read().strip()
    except OSError:
        cached_src = None
    if cached_src is not None and cached_src != icon_ref:
        # icon 配置已变更：清除旧缓存与标记，走重新获取
        for _e, _c in _ICON_EXTS:
            try:
                os.remove(os.path.join(icons_dir, app_id + _e))
            except OSError:
                pass
        try:
            os.remove(src_marker)
        except OSError:
            pass
        cached_src = None
    if cached_src is not None:
        for ext, ct in _ICON_EXTS:
            p = os.path.join(icons_dir, app_id + ext)
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    return f.read()
    # 逐来源尝试
    errors: List[str] = []
    data, ctype = b"", ""
    if icon_ref:  # 显式配置优先
        try:
            if icon_ref.startswith(("http://", "https://")):
                data, ctype = _http_get_bytes(icon_ref)
            elif os.path.isfile(icon_ref):
                with open(icon_ref, "rb") as f:
                    data = f.read()
                ctype = dict(_ICON_EXTS).get(os.path.splitext(icon_ref)[1].lower(), "image/png")
            else:
                errors.append("catalog.icon 路径不存在")
        except Exception as e:
            errors.append(f"catalog.icon: {e}")
    package = app.get("package_name") or ""
    if not data:
        apk_path = str(app.get("apk_build") or "")
        if apk_path and os.path.isfile(apk_path):
            try:
                data, ctype = extract_apk_icon(apk_path)
            except Exception as e:
                errors.append(f"APK: {e}")
        else:
            errors.append("APK 未配置或不存在")
    if not data and package:
        try:
            creds = load_credentials(Handler.credentials_path)
            if creds.get("apple"):
                adapter = get_adapter("apple", creds)
                data, ctype = adapter.fetch_icon(package)
        except Exception as e:
            errors.append(f"Apple: {e}")
    if not data and package:
        try:
            data, ctype = _play_store_icon(package)
        except Exception as e:
            errors.append(f"Play: {e}")
    if not data:
        return None  # 分享图场景：没图标就画无图标版，不报错
    # 写缓存（先写临时文件再 os.replace 原子替换，避免并发读到半截文件）
    ext = next((e for e, t in _ICON_EXTS if t == ctype), ".png")
    cache_path = os.path.join(icons_dir, app_id + ext)
    try:
        tmp_path = cache_path + ".tmp"
        with open(tmp_path, "wb") as f:
            f.write(data)
        _preserve_mode(tmp_path, cache_path)
        os.replace(tmp_path, cache_path)
        tmp_src = src_marker + ".tmp"
        with open(tmp_src, "w", encoding="utf-8") as f:
            f.write(icon_ref)
        _preserve_mode(tmp_src, src_marker)
        os.replace(tmp_src, src_marker)
    except OSError:
        pass  # 缓存写失败不影响本次结果
    return data


def _notify_feishu_publish(tid: str) -> None:
    """任务结束后发飞书群通知（在独立线程里调用，失败不影响任务结果）。"""
    with _task_lock:
        t = _TASKS.get(tid) or {}
        snapshot = {
            "app_id": t.get("app_id"), "platform": t.get("platform"),
            "version_name": t.get("version_name"), "version_label": t.get("version_label"),
            "version_code": t.get("version_code"),
            "status": t.get("status"),
            "stage": t.get("stage"), "results": list(t.get("results") or []),
            "errors": list(t.get("errors") or []), "dry_run": t.get("dry_run"),
            "user": t.get("user"), "finished_at": t.get("finished_at"),
            "auto_review": bool(t.get("auto_review")),
        }
    if snapshot.get("dry_run"):
        return
    app_name = str(snapshot.get("app_id") or "")
    try:
        app = get_catalog(Handler.catalog_path).get_app(snapshot.get("app_id"))
        app_name = str(app.get("name") or snapshot.get("app_id"))
    except Exception:
        pass
    try:
        outcome = feishu_bot.notify_publish_finished(snapshot, app_name)
        if outcome == "sent":
            _step(tid, "飞书通知: 已发送", "ok")
        elif outcome == "failed":
            _step(tid, "飞书通知: 发送失败（详见服务日志）", "error")
        # 其余 skip:*（手动停止/场景未开启/未配置/未绑群等）不打步骤日志——
        # 规则上就不发通知，避免“发送中…”误导
    except Exception as e:
        _step(tid, f"飞书通知: 失败 {e}", "error")


def _sheet_record(tid: str) -> None:
    """任务结束后把发布历史写入飞书电子表格（独立线程里调用，失败不影响任务结果）。

    每个应用对应一个工作表，由 feishu_bot 按工作表名 ↔ 应用名自动匹配；
    返回 sent / failed / skip:原因，skip 按规则跳过不打步骤日志。
    """
    with _task_lock:
        t = _TASKS.get(tid) or {}
        snapshot = {
            "app_id": t.get("app_id"), "platform": t.get("platform"),
            "version_name": t.get("version_name"), "version_label": t.get("version_label"),
            "version_parts": dict(t.get("version_parts") or {}), "version_code": t.get("version_code"),
            "status": t.get("status"), "results": list(t.get("results") or []),
            "errors": list(t.get("errors") or []), "dry_run": t.get("dry_run"),
            "user": t.get("user"), "finished_at": t.get("finished_at"),
            "auto_review": bool(t.get("auto_review")),
        }
    app_id = str(snapshot.get("app_id") or "")
    app_name = app_id
    try:
        app = get_catalog(Handler.catalog_path).get_app(app_id)
        app_name = str(app.get("name") or app_id)
    except Exception:
        pass
    try:
        outcome = feishu_bot.sheet_add_record(snapshot, app_id, app_name)
        if outcome == "sent":
            _step(tid, "飞书电子表格: 已写入发布记录", "ok")
        elif outcome == "failed":
            _step(tid, "飞书电子表格: 写入失败（详见服务日志）", "error")
    except Exception as e:
        _step(tid, f"飞书电子表格: 失败 {e}", "error")


# ---- 登录/操作审计日志（config/login_log.jsonl，一行一条 JSON） ----
_AUDIT_LOG_FILE = os.environ.get("APPSTORE_AUDIT_LOG") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "config", "login_log.jsonl")
_audit_lock = threading.Lock()

# 只记录这些路径（登录/登出/写操作/越权尝试）；普通浏览查询不记，避免日志噪音
_AUDIT_PATHS = {
    '/api/harmony/draft',
    "/api/jenkins/download",
    "/api/login", "/api/logout", "/api/publish", "/api/build/upload",
    "/api/apps/update", "/api/release-now", "/api/tasks/stop", "/api/tasks/clear",
    "/api/users", "/api/users/update", "/api/users/delete",
}
_AUDIT_ACTION_NAMES = {
    '/api/harmony/draft': '保存鸿蒙草稿',
    "/api/jenkins/download": "下载 Jenkins 构建",
    "/api/login": "登录", "/api/logout": "退出登录", "/api/publish": "发布应用",
    "/api/build/upload": "上传安装包", "/api/apps/update": "修改应用配置",
    "/api/release-now": "立即上线/发布", "/api/tasks/stop": "停止发布任务",
    "/api/tasks/clear": "清空发布历史",
    "/api/users": "新增用户", "/api/users/update": "修改用户", "/api/users/delete": "删除用户",
}


def _audit_log(action: str, user: str, ip: str, ok: bool, detail: str = "") -> None:
    """追加一条审计日志（JSONL：时间/IP/账号/动作/结果/说明）。写失败不影响业务。"""
    line = json.dumps({
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ip": ip or "-", "user": user or "-",
        "action": action, "ok": bool(ok), "detail": detail or "",
    }, ensure_ascii=False)
    try:
        with _audit_lock:
            os.makedirs(os.path.dirname(os.path.abspath(_AUDIT_LOG_FILE)) or ".", exist_ok=True)
            with open(_AUDIT_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass


def _client_ip(handler: BaseHTTPRequestHandler) -> str:
    try:
        return str(handler.client_address[0]) if handler.client_address else ""
    except Exception:
        return ""


# 用户管理接口集合：审计在各 handler 内做（需带操作明细），不走 _check_auth 的通用成功审计
_USER_MGMT_PATHS = {"/api/users", "/api/users/update", "/api/users/delete"}
# 用户管理读-改-写串行锁：list_users 在 save_users 的锁外读，并发增删改交错会
# 用旧快照整体覆盖 users 段（丢失更新：新建账号消失/被删账号复活）。串行化后无窗口。
_user_mgmt_lock = threading.Lock()


def _security_alert(action: str, operator: str, ip: str, detail: str,
                    ok: bool = True) -> None:
    """账号增删改等安全敏感操作：写审计日志 + 实时私聊告警（独立线程，不阻塞业务）。

    告警只发 owner 私聊绑定的 security_chat_id（机器人指令「绑定安全告警」），
    不发公共发布群；未绑定时仅写审计日志。owner 账号一旦泄露被用来增删账号，
    绑定者会立刻收到私聊告警。
    """
    _audit_log(action, operator, ip, ok, detail)
    msg = (f"⚠️ 发布中枢安全告警\n操作：{action}\n操作人：{operator or '?'}"
           f"\nIP：{ip or '-'}\n结果：{'成功' if ok else '被拒绝'}\n详情：{detail or '-'}")
    threading.Thread(target=feishu_bot.notify_security, args=(msg,), daemon=True).start()


def _lan_addresses() -> List[str]:
    """本机局域网 IPv4 列表（启动横幅展示用）。"""
    import socket
    ips: List[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))  # 不会真的发包，只为让路由选源地址
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    return ips


class Handler(BaseHTTPRequestHandler):
    server_version = "AppStoreBoard/0.2"
    credentials_path = "config/credentials.json"
    catalog_path = "apps/catalog.json"
    board_config_path = "config/board.json"

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    def _catalog(self):
        return get_catalog(self.catalog_path)

    def _app_denied(self, app_id: str) -> bool:
        """应用级权限校验（GET 接口用）：无权限时直接回 403 JSON 并返回 True。"""
        if _can_app(_request_user(self), app_id):
            return False
        _json_response(self, {"ok": False, "error": f"当前账号没有应用 {app_id} 的权限"}, 403)
        return True

    def _require_app_perm(self, app_id: str) -> None:
        """应用级权限校验（POST 接口用）：无权限时抛 StoreError。"""
        _require_app(_request_user(self), app_id)

    def _audit(self, action: str, ok: bool, detail: str = "") -> None:
        """handler 内记审计日志的便捷封装：自动带上当前用户/IP、截断 detail。"""
        me = _request_user(self) or {}
        _audit_log(action, me.get("username") or "?", _client_ip(self),
                   ok, str(detail or "")[:300])

    # ---- 鉴权 ----
    def _check_auth(self, path: str, write: bool) -> Optional[Tuple[int, str]]:
        """返回 (HTTP 状态码, 原因)（None = 放行）。

        - 未开启鉴权（board.json 无 users）：全部放行（本机模式）
        - 页面 / 与 /api/session、/api/login、/api/logout 不需要登录
        - 其余 API 需要登录会话；写操作额外要求 publisher/owner 角色 + 同源校验
        - 敏感写操作与越权/跨站尝试写入审计日志 config/login_log.jsonl
        """
        if not _auth_enabled():
            return None
        # 页面本身与登录态查询/登录接口不需要会话
        if path == "/" or path == "/api/session" or path in _READ_ONLY_POST_PATHS:
            return None
        user = _request_user(self)
        if user is None:
            return (401, "login")
        if write:
            if not _same_origin(self):
                if path in _AUDIT_PATHS:
                    _audit_log(_AUDIT_ACTION_NAMES.get(path, path),
                               user.get("username") or "?", _client_ip(self), False,
                               "跨站请求被拒绝")
                return (403, "origin")
            if user.get("role") not in ("publisher", "owner") and path != "/api/users/update":
                # /api/users/update 例外：viewer 也可改**自己的**密码，越权由 handler 内校验
                if path in _USER_MGMT_PATHS:
                    # viewer 试图碰用户管理接口：安全告警（可能是账号被盗后试探）
                    _security_alert("用户管理越权尝试", user.get("username") or "?",
                                    _client_ip(self),
                                    f"{_AUDIT_ACTION_NAMES.get(path, path)}：只读账号尝试管理用户",
                                    ok=False)
                elif path in _AUDIT_PATHS:
                    _audit_log(_AUDIT_ACTION_NAMES.get(path, path),
                               user.get("username") or "?", _client_ip(self), False,
                               "viewer 只读账号尝试写操作被拒绝")
                return (403, "role")
            # 写操作的真实结果由各 handler 内记审计（成功/失败/原因）；
            # 鉴权层不预记 ok=true——避免操作实际失败时审计仍显示成功
        return None

    def _auth_error_response(self, status: int, reason: str = "") -> None:
        if status == 401:
            _json_response(self, {"ok": False, "error": "未登录或会话已过期，请先登录"}, 401)
        elif reason == "origin":
            _json_response(self, {"ok": False, "error": "跨站请求被拒绝（Origin 校验未通过）"}, 403)
        else:
            _json_response(self, {"ok": False, "error": "无权执行该操作（发布类操作需要 publisher 账号，当前为只读 viewer）"}, 403)

    # ---- GET ----
    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            denied = self._check_auth(path, write=False)
            if denied:
                return self._auth_error_response(denied[0], denied[1])
            if path == "/":
                return _html_response(self, INDEX_HTML)
            if path == "/api/apps":
                catalog = self._catalog()
                me = _request_user(self)
                scope = _user_apps(me)
                apps = [a for a in catalog.all_apps() if scope is None or a["id"] in scope]
                # 分类只保留有可见应用的项，避免空分类出现在侧栏
                cats = [c for c in catalog.categories()
                        if any(a.get("category") == c for a in apps)]
                credentials = load_credentials(self.credentials_path)
                payload_apps = []
                for a in apps:
                    item = catalog.status_payload(a["id"])
                    item.update(app_platforms(a, credentials))
                    if (me or {}).get('role') in ('owner', 'publisher') and not a.get('query_only'):
                        item['jenkins_kinds'] = jenkins.kinds(a['id'])
                    payload_apps.append(item)
                payload = {
                    "categories": [{"name": c} for c in cats],
                    "apps": payload_apps,
                }
                return _json_response(self, payload)
            if path == '/api/jenkins/builds':
                qs = parse_qs(urlparse(self.path).query)
                app_id = qs.get('app_id', [''])[0]
                if (_request_user(self) or {}).get('role') not in ('owner','publisher'):
                    return self._auth_error_response(403, 'role')
                if self._app_denied(app_id):
                    return
                try:
                    self._build_app(app_id)
                    rows = jenkins.list_builds(app_id, qs.get('kind', [''])[0], qs.get('preview', []))
                except StoreError as e:
                    return _json_response(self, {'ok': False, 'error': str(e)}, 400)
                return _json_response(self, {'ok': True, 'builds': rows})
            if path == "/api/app/icon":
                return self._api_app_icon()
            if path == "/api/google/bundles":
                return self._api_google_bundles()
            if path == "/api/harmony/versions":
                return self._api_harmony_versions()
            if path == "/api/apple/builds":
                return self._api_apple_builds()
            if path == "/api/google/apk/check":
                return self._api_google_apk_check()
            if path == "/api/google/apk":
                return self._api_google_apk()
            if path == "/api/platforms":
                return _json_response(self, list_platforms())
            if path == "/api/session":
                return self._api_session()
            if path == "/api/share-image":
                return self._api_share_image()
            if path == "/api/config":
                return self._api_config()
            if path == "/api/users":
                return self._api_users()
            if path == "/api/validate":
                return self._api_validate()
            if path == "/api/files":
                return self._api_files()
            if path.startswith("/api/tasks/"):
                tid = path.split("/")[-1]
                import copy as _c
                with _task_lock:
                    # 并行发布时工作线程会持续 append 各平台字段，必须快照后再序列化
                    task = _c.deepcopy(_TASKS.get(tid, {"error": "not found"}))
                if task.get("app_id") and self._app_denied(str(task["app_id"])):
                    return
                return _json_response(self, add_hints(task))
            if path == "/api/tasks":
                import copy as _c2
                # light=1 只返回 running 列表：前端侧栏角标每几秒刷一次，
                # 不带全量历史，避免并行发布时反复 deepcopy/传输 200 条记录
                qs_light = (parse_qs(urlparse(self.path).query).get("light") or [""])[0] == "1"
                scope = _user_apps(_request_user(self))
                def _visible(v):
                    return scope is None or (v.get("app_id") or "") in scope
                with _task_lock:
                    running = [_c2.deepcopy(v) for v in _TASKS.values()
                               if v.get("status") in ("running",) and _visible(v)]
                    if qs_light:
                        return _json_response(self, {"running": running})
                    # dry-run 校验任务不进历史列表
                    history = [_c2.deepcopy(v) for v in _TASKS.values()
                               if v.get("status") in ("done", "error", "killed")
                               and not v.get("dry_run") and _visible(v)]
                history.sort(key=lambda x: x.get("finished_at", ""), reverse=True)
                return _json_response(self, {"running": running, "history": [add_hints(t) for t in history[:_HISTORY_MAX]]})
            return _json_response(self, {"error": "not found"}, 404)
        except Exception as e:
            platform = {'/api/apple/builds': 'apple', '/api/harmony/versions': 'huawei_harmony',
                        '/api/google/bundles': 'google', '/api/google/apk': 'google',
                        '/api/google/apk/check': 'google'}.get(path)
            if platform:
                return _json_response(self, {'ok': False, 'error': str(e),
                                            'hint': error_hint(platform, e)}, 500)
            return _json_response(self, {"error": str(e)}, 500)

    # ---- POST ----
    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            denied = self._check_auth(path, write=True)
            if denied:
                return self._auth_error_response(denied[0], denied[1])
            if path == "/api/build/upload":
                # 上传解析/校验失败也要返回 JSON 错误，不能让连接直接断开
                return self._api_build_upload()
            body = _read_body(self)
            if path == '/api/harmony/plan':
                app = self._build_app(body.get('app_id'))
                selected = body.get('harmony_version') or {}
                if not isinstance(selected, dict):
                    raise StoreError('请先选择鸿蒙安装包')
                actual = _harmony_artifact(selected.get('artifact_path'), app)
                if selected.get('sha256') != actual['sha256']:
                    raise StoreError('构建文件已改变，请重新选择')
                adapter = get_adapter('huawei', load_credentials(self.credentials_path))
                plan = adapter.harmony_plan(actual['package_name'], actual)
                return _json_response(self, {'ok': True, 'plan': plan})
            if path == '/api/harmony/draft':
                return self._api_publish(body, draft_only=True)
            if path == '/api/jenkins/download':
                return self._receive_build(body.get('app_id'), body.get('kind'), artifact_id=body.get('id'))
            if path == "/api/login":
                return self._api_login(body)
            if path == "/api/logout":
                return self._api_logout()
            if path == "/api/publish":
                return self._api_publish(body)
            if path == "/api/status":
                return self._api_status(body)
            if path == "/api/apps/update":
                return self._api_update_app(body)
            if path == "/api/apk/meta":
                return self._api_apk_meta(body)
            if path == "/api/release-now":
                try:
                    return self._api_release_now(body)
                except Exception as exc:
                    platform = str(body.get('platform') or '').lower()
                    return _json_response(self, {'ok': False, 'error': str(exc),
                                                'hint': error_hint(platform, exc)},
                                          400 if isinstance(exc, StoreError) else 500)
            if path == "/api/tasks/stop":
                return self._api_tasks_stop(body)
            if path == "/api/tasks/clear":
                return self._api_tasks_clear(body)
            if path == "/api/users":
                return self._api_users_create(body)
            if path == "/api/users/update":
                return self._api_users_update(body)
            if path == "/api/users/delete":
                return self._api_users_delete(body)
            return _json_response(self, {"error": "not found"}, 404)
        except StoreError as e:
            return _json_response(self, {"ok": False, "error": str(e)}, 400)
        except Exception as e:
            return _json_response(self, {"ok": False, "error": str(e)}, 500)

    # ---- 鉴权接口 ----
    def _api_session(self):
        user = _request_user(self)
        if user is None:
            return _json_response(self, {"authenticated": False, "auth_enabled": _auth_enabled()})
        return _json_response(self, {
            "authenticated": True, "auth_enabled": _auth_enabled(),
            "username": user.get("username") or "本机模式", "role": user.get("role") or "owner",
            "apps": _user_apps(user),
        })

    def _api_login(self, body: Dict[str, Any]):
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        if not username or not password:
            raise StoreError("请输入用户名和密码")
        found = board_config.check_login(self.board_config_path, username, password)
        if not found:
            time.sleep(0.6)  # 失败延迟，增加暴力尝试成本
            _audit_log("登录", username or "?", _client_ip(self), False, "用户名或密码错误")
            return _json_response(self, {"ok": False, "error": "用户名或密码错误"}, 401)
        _audit_log("登录", found["username"], _client_ip(self), True,
                   "角色 " + found["role"])
        token = _session_create(found["username"], found["role"], found.get("apps"))
        days = board_config.session_days(self.board_config_path)
        body_resp = {"ok": True, "username": found["username"], "role": found["role"],
                     "apps": found.get("apps")}
        body_bytes = json.dumps(body_resp, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body_bytes)))
        _set_cookie(self, _SESSION_COOKIE, token, days * 86400)
        self.end_headers()
        self.wfile.write(body_bytes)

    def _api_logout(self):
        user = _request_user(self)
        _audit_log("退出登录", (user or {}).get("username") or "?", _client_ip(self), True)
        _session_drop(_read_cookie(self, _SESSION_COOKIE))
        body_bytes = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body_bytes)))
        _set_cookie(self, _SESSION_COOKIE, "", 0)  # 立即过期
        self.end_headers()
        self.wfile.write(body_bytes)

    # ---- 用户管理（仅 owner）----
    def _require_owner(self) -> Optional[str]:
        """用户管理接口的权限门槛：开启鉴权且当前会话是 owner。返回错误文案（None=放行）。"""
        if not _auth_enabled():
            return "未开启登录鉴权（本机直连模式没有账号体系，无用户可管理）"
        user = _request_user(self)
        if not user:
            return "未登录或会话已过期，请先登录"
        if user.get("role") != "owner":
            # publisher 越过了写操作门槛但尝试用户管理：安全告警（owner 账号权限边界被试探）
            _security_alert("用户管理越权尝试", user.get("username") or "?",
                            _client_ip(self),
                            f"角色 {user.get('role')} 尝试访问 {urlparse(self.path).path}",
                            ok=False)
            return "仅 owner（超级管理员）账号可管理用户"
        return None

    def _api_users(self):
        """账号列表：owner 返回全部；publisher / viewer 只返回自己（用于「我的账号」改密码）。"""
        me = _request_user(self)
        if not me:
            return _json_response(self, {"ok": False, "error": "未登录或会话已过期，请先登录"}, 401)
        users = [{"username": u["username"], "role": u["role"], "apps": u.get("apps")}
                 for u in board_config.list_users(self.board_config_path)]
        if me.get("role") != "owner":
            users = [u for u in users if u["username"] == me.get("username")]
        return _json_response(self, {"ok": True, "users": users})

    def _normalize_user_apps(self, raw: Any) -> Optional[List[str]]:
        """校验并规范化用户授权应用列表。

        None/缺省 = 全部应用（向后兼容）；列表 = 指定应用（空列表 = 无应用）。
        列表里出现 catalog 中不存在的 app_id 直接报错，避免配置错字导致权限形同虚设。
        """
        if raw is None:
            return None
        if not isinstance(raw, list):
            raise StoreError("apps 必须是应用 id 列表（不传 = 全部应用）")
        ids = []
        for a in raw:
            sid = str(a or "").strip()
            if sid and sid not in ids:
                ids.append(sid)
        if ids:
            known = {x["id"] for x in self._catalog().all_apps()}
            unknown = [x for x in ids if x not in known]
            if unknown:
                raise StoreError(f"应用不存在：{', '.join(unknown)}")
        return ids

    def _api_users_create(self, body: Dict[str, Any]):
        err = self._require_owner()
        if err:
            return _json_response(self, {"ok": False, "error": err}, 403)
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        role = str(body.get("role") or "").strip().lower()
        apps = self._normalize_user_apps(body.get("apps"))
        with _user_mgmt_lock:
            users = board_config.list_users(self.board_config_path)
            if not username or len(username) > 32:
                raise StoreError("用户名必填且不超过 32 个字符")
            if any(u["username"] == username for u in users):
                raise StoreError(f"用户名 {username} 已存在")
            if len(password) < 6:
                raise StoreError("密码至少 6 位")
            if role not in board_config.ROLES:
                raise StoreError("角色必须是 owner / publisher / viewer")
            if role == "owner":
                apps = None  # owner 恒为全部应用，不写授权列表以免误读为受限
            users.append({
                "username": username, "role": role, "apps": apps,
                "password_sha256": hashlib.sha256(password.encode("utf-8")).hexdigest(),
            })
            if not board_config.save_users(self.board_config_path, _users_to_save(users)):
                raise StoreError("写入 board.json 失败（文件权限或磁盘问题）")
        me = _request_user(self) or {}
        _security_alert("新增用户", me.get("username") or "?", _client_ip(self),
                        f"新增账号 {username}，角色 {role}"
                        + ("，应用 全部" if apps is None else f"，应用 {len(apps)} 个：{','.join(apps) or '无'}"))
        return _json_response(self, {"ok": True, "username": username, "role": role})

    def _api_users_update(self, body: Dict[str, Any]):
        """改密码/角色/授权应用（不改用户名）；变更后踢掉该用户现有会话强制重新登录。

        owner 可改任意账号的角色/授权/密码；publisher / viewer 只能改**自己的密码**，
        提交 role / apps 字段会被拒绝（防止借改密接口给自己提权）。
        """
        if not _auth_enabled():
            raise StoreError("未开启登录鉴权（本机直连模式没有账号体系，无密码可改）")
        me = _request_user(self) or {}
        is_owner = me.get("role") == "owner"
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        role = str(body.get("role") or "").strip().lower()
        apps_provided = "apps" in body
        if not is_owner:
            if username and username != (me.get("username") or ""):
                _security_alert("越权修改他人账号", me.get("username") or "?",
                                _client_ip(self), f"尝试修改账号 {username} 的密码", ok=False)
                raise StoreError("只能修改自己的密码")
            username = me.get("username") or ""
            if role or apps_provided:
                _security_alert("越权修改账号属性", me.get("username") or "?",
                                _client_ip(self), "尝试通过改密接口修改角色/应用授权", ok=False)
                raise StoreError("角色与应用授权只能由 owner 修改")
            if not password:
                raise StoreError("请填写新密码（至少 6 位）")
        apps = self._normalize_user_apps(body.get("apps")) if (is_owner and apps_provided) else None
        with _user_mgmt_lock:
            users = board_config.list_users(self.board_config_path)
            target = next((u for u in users if u["username"] == username), None)
            if not target:
                raise StoreError(f"用户 {username or '?'} 不存在")
            if password and len(password) < 6:
                raise StoreError("密码至少 6 位")
            if role and role not in board_config.ROLES:
                raise StoreError("角色必须是 owner / publisher / viewer")
            new_role = role or target["role"]
            if new_role == "owner":
                apps = None  # owner 恒为全部应用，清掉历史授权限制
            if target["role"] == "owner" and new_role != "owner" \
                    and sum(1 for u in users if u["role"] == "owner") <= 1:
                raise StoreError("必须保留至少一个 owner 账号，不能降级最后一个 owner")
            old_role = target["role"]
            old_apps = target.get("apps")
            changed = []
            if password:
                target["password_sha256"] = hashlib.sha256(password.encode("utf-8")).hexdigest()
                changed.append("重置密码")
            if role and role != old_role:
                target["role"] = role
                changed.append(f"角色 {old_role} → {role}")
            if apps_provided and apps != old_apps:
                target["apps"] = apps
                changed.append("应用授权 " + ("全部" if old_apps is None else f"{len(old_apps)} 个")
                               + " → " + ("全部" if apps is None else (f"{len(apps)} 个：{','.join(apps)}" if apps else "无")))
            if not changed:
                raise StoreError("没有需要修改的内容（请填写新密码、选择不同角色或调整应用授权）")
            if not board_config.save_users(self.board_config_path, _users_to_save(users)):
                raise StoreError("写入 board.json 失败（文件权限或磁盘问题）")
            _session_drop_by_user(username)
        _security_alert("修改密码（本人）" if not is_owner else "修改用户",
                        me.get("username") or "?", _client_ip(self),
                        f"账号 {username}：{('，'.join(changed))}")
        return _json_response(self, {"ok": True})

    def _api_users_delete(self, body: Dict[str, Any]):
        err = self._require_owner()
        if err:
            return _json_response(self, {"ok": False, "error": err}, 403)
        username = str(body.get("username") or "").strip()
        me = _request_user(self) or {}
        if username == (me.get("username") or ""):
            raise StoreError("不能删除当前登录的账号")
        with _user_mgmt_lock:
            users = board_config.list_users(self.board_config_path)
            target = next((u for u in users if u["username"] == username), None)
            if not target:
                raise StoreError(f"用户 {username or '?'} 不存在")
            if target["role"] == "owner" and sum(1 for u in users if u["role"] == "owner") <= 1:
                raise StoreError("必须保留至少一个 owner 账号，不能删除最后一个 owner")
            old_role = target["role"]
            users = [u for u in users if u["username"] != username]
            if not board_config.save_users(self.board_config_path, _users_to_save(users)):
                raise StoreError("写入 board.json 失败（文件权限或磁盘问题）")
            _session_drop_by_user(username)
        _security_alert("删除用户", (me.get("username") or "?"), _client_ip(self),
                        f"删除账号 {username}，原角色 {old_role}")
        return _json_response(self, {"ok": True})

    def _api_config(self):
        user = _request_user(self)
        fs_state = feishu_bot.state()
        return _json_response(self, {
            "credentials": self.credentials_path,
            "catalog": self.catalog_path,
            "board_config": self.board_config_path,
            "auth_enabled": _auth_enabled(),
            "username": (user or {}).get("username") or "",
            "role": (user or {}).get("role") or "owner",
            "apps": _user_apps(user),
            "feishu": fs_state,
            # 更新说明默认文案（board.json release_notes.defaults，未配置则空 → 前端不预填）
            "release_notes_default": board_config.release_notes_default(self.board_config_path),
        })

    def _api_share_image(self):
        """服务端渲染的状态分享图 PNG（与前端「分享」按钮出的图同款设计）。

        用途：飞书机器人发图、脚本/CI 直接取图、前端可选统一改走这张。
        """
        qs = parse_qs(urlparse(self.path).query)
        app_id = (qs.get("app_id") or [""])[0].strip()
        if not app_id:
            raise StoreError("缺少 app_id")
        if self._app_denied(app_id):
            return
        from .share_image import render_status_image
        app = self._catalog().get_app(app_id)
        name = str(app.get("name") or app_id)
        statuses, errors = query_app_status(app_id)
        if not statuses:
            raise StoreError("没有查到任何平台状态" + (f"（{errors[0]['error']}）" if errors else ""))
        checked_at = next((s.get("checked_at") or "" for s in statuses), "")
        icon_bytes = None
        try:
            icon_bytes = resolve_app_icon(app_id)
        except Exception:
            icon_bytes = None
        png = render_status_image(name, statuses, icon_bytes=icon_bytes, checked_at=checked_at)
        if not png:
            raise StoreError("分享图生成失败（Pillow 未安装？pip install Pillow）")
        return _bytes_response(self, png, "image/png")

    # ---- 实现 ----
    def _api_validate(self):
        creds = load_credentials(self.credentials_path)
        try:
            catalog_apps = self._catalog().all_apps()
        except Exception:
            catalog_apps = []
        rows = []
        for key in creds:
            if key not in PLATFORM_VALUES:
                continue
            notes = []
            try:
                adapter = get_adapter(key, creds)
                problems = list(adapter.check())
            except StoreError as e:
                rows.append({
                    "platform": key,
                    "ok": False,
                    "message": str(e),
                    "publish": key in PUBLISH_PLATFORMS,
                    "apps": _apps_report(_app_names(creds, key), catalog_apps),
                })
                continue
            file_problems, file_ok = _check_cred_files(creds, key)
            problems.extend(file_problems)
            if file_ok and not file_problems:
                notes.append(f"{file_ok} 个凭证文件可读")
            if key == "google" and not problems:
                net_problems = _probe_google_auth(creds)
                problems.extend(net_problems)
                if not net_problems:
                    notes.append("鉴权成功")
            rows.append({
                "platform": key,
                "ok": not problems,
                "message": "；".join(problems) if problems else " · ".join(notes),
                # apple 只支持状态查询，不参与发布，前端据此标「查询凭证 / 发布凭证」
                "publish": key in PUBLISH_PLATFORMS,
                "apps": _apps_report(_app_names(creds, key), catalog_apps),
            })
        return _json_response(self, {"validated": rows})


    def _api_files(self):
        """返回本机可选的 AAB/APK 列表，供前端选择。"""
        catalog = self._catalog()
        return _json_response(self, catalog.detect_local_builds())

    def _build_app(self, app_id):
        if not isinstance(app_id, str) or not app_id:
            raise StoreError('请选择应用')
        self._require_app_perm(app_id)
        app = self._catalog().get_app(app_id)
        if app.get('query_only'):
            raise StoreError('仅查询应用不能导入构建')
        return app

    def _api_build_upload(self):
        """接收前端选择的 AAB/APK/APP 文件并保存到工作区 builds/ 目录。

        浏览器 file input 拿不到本地绝对路径，所以通过上传方式把文件
        落到后端（127.0.0.1 本地，大文件也快），返回后端真实路径。
        multipart 表单字段：type = aab|apk|app, file = 文件
        multipart 解析基于 email 模块（cgi 已在 Python 3.13 移除）；
        需整包读入内存，因此有单文件大小上限（_UPLOAD_MAX_BYTES）。
        """
        try:
            ftype, filename, data = _parse_multipart_upload(self)
        except StoreError as e:
            self._audit("上传安装包", False, str(e))
            raise

        ext = os.path.splitext(filename)[1].lower()
        expected_ext = "." + ftype
        if ext != expected_ext:
            err = StoreError(
                f"文件类型不匹配：type={ftype} 要求 {expected_ext} 文件，收到 {ext or '无扩展名'}"
            )
            self._audit("上传安装包", False, str(err))
            raise err

        app_id = parse_qs(urlparse(self.path).query).get('app_id', [''])[0]
        return self._receive_build(app_id, ftype, data=data, filename=filename)

    def _receive_build(self, app_id, kind, *, data=None, filename='', artifact_id=None):
        """两种来源共用文件校验。下载中只写临时目录，失败不留下可选文件。"""
        if kind not in ('apk', 'aab', 'app'):
            raise StoreError('不支持的安装包类型')
        remote = data is None
        app = self._build_app(app_id) if remote or app_id or kind == 'app' else None
        action = '下载 Jenkins 构建' if remote else '上传安装包'
        directory = os.path.abspath(os.path.join(_builds_root(), kind))
        if os.path.islink(directory):
            raise StoreError('构建目录不能是符号链接')
        os.makedirs(directory, exist_ok=True)
        name = 'build-' + uuid.uuid4().hex + '.' + kind
        result = {'ok': True, 'type': kind}
        try:
            with tempfile.TemporaryDirectory(dir=directory) as temp:
                partial = os.path.join(temp, name)
                with open(partial, 'xb') as out:
                    if not remote:
                        out.write(data)
                if remote:
                    result['artifact'] = jenkins.download(app_id, kind, artifact_id, partial)
                    filename = result['artifact']['file_name']
                if kind != 'app':
                    # 保留渠道、版本等原始文件名信息，随机后缀避免同秒上传互相覆盖。
                    stem = re.sub(r'[^\w.-]', '_', os.path.splitext(os.path.basename(filename))[0])[:60]
                    name = (stem.strip('.') or 'package') + '-' + name
                    meta = parse_build(partial)
                    if app and (not meta.get('package_name') or meta['package_name'] != app.get('package_name')):
                        raise StoreError('安装包包名与当前应用不一致，请重新选择')
                    result['meta'] = meta
                path = os.path.join(directory, name)
                result.update(path=path, name=name)
                os.replace(partial, path)
                if kind == 'app':
                    try:
                        result['harmony_version'] = _harmony_artifact(path, app)
                    except Exception:
                        os.unlink(path)
                        raise
        except Exception as e:
            self._audit(action, False, f'{app_id} · {kind} · {type(e).__name__}')
            if isinstance(e, StoreError):
                raise
            raise StoreError('构建导入失败，请检查文件格式与磁盘空间') from None
        source = result.get('artifact') or {}
        self._audit(action, True, f"{app_id} · {source.get('job','本地')} #{source.get('number','-')} · {os.path.basename(filename)} · {name}")
        # 每次上传后清理 builds/ 下不再被任何应用引用的旧包（同版本重复上传也不例外），
        # 防止大文件无限堆积；保护期内（刚上传未绑定）与仍被引用（含发布任务在用）的文件不删。
        # 前端上传后随即绑定新包（apps/update），届时上一版旧包转为未引用，同样在此被回收。
        try:
            cleanup = _cleanup_unreferenced_builds(self._catalog())
        except Exception:
            cleanup = None
        if cleanup and cleanup.get("removed"):
            self._audit("清理旧安装包", True,
                        f"删除 {len(cleanup['removed'])} 个文件，释放 {cleanup['freed'] // (1024 * 1024)}MB")
        return _json_response(self, result)

    def _api_update_app(self, body: Dict[str, Any]):
        app_id = body.get("app_id") or ""
        if not app_id:
            raise StoreError("缺少 app_id")
        try:
            self._require_app_perm(app_id)
        except StoreError as e:
            self._audit("修改应用配置", False, f"应用 {app_id}：{e}")
            raise
        fields = {k: v for k, v in body.items() if k != "app_id"}
        catalog = self._catalog()
        try:
            catalog.update_app(app_id, fields)
        except StoreError as e:
            self._audit("修改应用配置", False, f"应用 {app_id}：{e}")
            raise
        self._audit("修改应用配置", True,
                    f"应用 {app_id} · 字段 {'/'.join(sorted(fields)) or '无'}")
        # 绑定/更换安装包时，自动回收 builds/ 下未被任何应用引用的旧包
        cleanup = None
        if "apk_build" in fields or "aab_build" in fields:
            try:
                cleanup = _cleanup_unreferenced_builds(catalog)
            except Exception:
                cleanup = None
        return _json_response(self, {"ok": True, "app": catalog.status_payload(app_id), "cleanup": cleanup})

    def _api_apk_meta(self, body: Dict[str, Any]):
        """解析 APK 元数据（package/versionName/versionCode/label）。"""
        path = body.get("path") or ""
        if not path:
            raise StoreError("缺少 path")
        info = parse_build(path)
        return _json_response(self, {"ok": True, **info})

    def _api_release_now(self, body: Dict[str, Any]):
        """审核通过待上架的版本改为立即上架 / 立即发布。

        华为（含鸿蒙）：on-shelf-time changeType=2（原定时时间作废）；
        Google：production 轨道分阶段发布改为 100% 全量；
        Apple：PENDING_DEVELOPER_RELEASE 的版本创建 release request 立即上架。
        其余平台适配器 release_now 默认抛 StoreError，前端不会展示按钮。
        """
        app_id = body.get("app_id") or ""
        if not app_id:
            raise StoreError("缺少 app_id")
        self._require_app_perm(app_id)
        app = self._catalog().get_app(app_id)
        package = app.get("package_name") or ""
        if not package:
            raise StoreError(f"应用 {app_id} 尚未配置 package_name")
        platform = (body.get("platform") or "").lower()
        if not platform:
            raise StoreError("缺少 platform（如 huawei / huawei_harmony / google）")
        # 华为鸿蒙是华为卡片拆出来的子平台：适配器与凭证都走 huawei，
        # 包名换成 catalog 里的 huawei_harmony_package（与 Android 包名不同）
        if platform == "huawei_harmony":
            package = str(app.get("huawei_harmony_package") or "").strip()
            if not package:
                raise StoreError(f"应用 {app_id} 未配置 huawei_harmony_package")
        # 前端按钮传的是卡片自己的 platform（huawei / huawei_android / huawei_harmony），
        # 三者都是同一个华为适配器和同一套凭证
        adapter_platform = ("huawei" if platform in ("huawei", "huawei_android", "huawei_harmony")
                            else platform)
        creds = load_credentials(self.credentials_path)
        if adapter_platform not in creds:
            raise StoreError(f"未配置 {adapter_platform} 凭证")
        adapter = get_adapter(adapter_platform, creds)
        # 审计记录真实执行结果（鉴权层不预记，避免操作实际失败时审计仍显示成功）
        action = {"huawei": "华为立即上线", "huawei_android": "华为立即上线",
                  "huawei_harmony": "华为鸿蒙立即上线",
                  "google": "Google 全量发布",
                  "apple": "Apple 立即发布"}.get(platform, "立即上线")
        try:
            result = adapter.release_now(package)
        except StoreError as e:
            self._audit(action, False, str(e))
            raise
        self._audit(action, True, (result or {}).get("message") or "")
        return _json_response(self, {
            "ok": True, "platform": platform, "package": package, "result": result,
        })

    def _api_app_icon(self):
        """应用图标（供前端分享图）：解析逻辑在共用函数 resolve_app_icon 里。

        结果缓存到 <catalog目录>/icons/{app_id}.{ext}，浏览器侧另有 max-age 缓存。
        """
        qs = parse_qs(urlparse(self.path).query)
        app_id = (qs.get("app_id") or [""])[0].strip()
        if not app_id:
            raise StoreError("缺少 app_id")
        if self._app_denied(app_id):
            return
        data = resolve_app_icon(app_id)
        if data is None:
            raise StoreError(
                "未找到应用图标；可在 catalog 为应用配置 icon 字段（本地路径或 URL）")
        # 缓存里必有扩展名信息，直接按缓存文件类型回
        icons_dir = os.path.join(os.path.dirname(os.path.abspath(self.catalog_path)), "icons")
        for ext, ct in _ICON_EXTS:
            p = os.path.join(icons_dir, app_id + ext)
            if os.path.isfile(p):
                return _bytes_response(self, data, ct)
        return _bytes_response(self, data, "image/png")

    def _api_harmony_versions(self):
        """华为 Harmony：AGC 软件包管理里已上传的构建版本列表（供发布前选择）。

        返回 [{version_name, version_code, build_version, version_id, package_id,
               state, release_type, update_time}]，按 versionCode 倒序。
        """
        qs = parse_qs(urlparse(self.path).query)
        app_id = (qs.get("app_id") or [""])[0].strip()
        if not app_id:
            raise StoreError("缺少 app_id")
        if self._app_denied(app_id):
            return
        app = self._catalog().get_app(app_id)
        # Harmony 版本走 Harmony 包（huawei_harmony_package），与 Android 包名不同
        package = str(app.get("huawei_harmony_package") or app.get("package_name") or "").strip()
        if not package:
            raise StoreError("该应用未配置包名（package_name）")
        creds = load_credentials(self.credentials_path)
        hw_apps = ((creds.get("huawei") or {}).get("apps") or {})
        cred = hw_apps.get(package)
        if not cred:
            raise StoreError(f"未配置华为凭证（credentials.json huawei.apps['{package}']）")
        if str((cred or {}).get("app_kind") or "") != "harmony":
            raise StoreError(f"{package} 不是 HarmonyOS 应用（华为凭证缺少 app_kind=harmony）")
        adapter = get_adapter("huawei", creds)
        rows = adapter.list_harmony_versions(package)
        return _json_response(self, {"ok": True, "package_name": package, "versions": rows})

    def _api_apple_builds(self):
        """Apple：TestFlight 已上传的构建列表（供发布前勾选，不参与打包）。

        返回 [{build_id, version_name, build_number, processing_state, uploaded_date}]，
        按上传时间倒序，已过期构建不返回。
        """
        qs = parse_qs(urlparse(self.path).query)
        app_id = (qs.get("app_id") or [""])[0].strip()
        if not app_id:
            raise StoreError("缺少 app_id")
        if self._app_denied(app_id):
            return
        app = self._catalog().get_app(app_id)
        package = str(app.get("package_name") or "").strip()
        if not package:
            raise StoreError("该应用未配置包名（package_name）")
        creds = load_credentials(self.credentials_path)
        apple_cfg = creds.get("apple") or {}
        entry = (apple_cfg.get("apps") or {}).get(package)
        key = (entry.get("api_key") if isinstance(entry, dict) else None) \
            or apple_cfg.get("api_key") or {}
        if not key:
            raise StoreError(
                f"应用 {package} 未配置 Apple API 密钥"
                "（credentials.json apple.apps.<包名>.api_key 或 apple.api_key）"
            )
        adapter = get_adapter("apple", creds)
        rows = adapter.list_builds(package)
        return _json_response(self, {"ok": True, "package_name": package, "builds": rows})

    def _api_google_bundles(self):
        """Google Play 已上传的 App Bundle 版本列表（供下载面板选择版本）。

        返回 [{version_code, version_name, release_status}]，按版本号倒序。
        Google API 不提供上传时间/安装人数，由前端展示占位符。
        """
        qs = parse_qs(urlparse(self.path).query)
        app_id = (qs.get("app_id") or [""])[0].strip()
        if not app_id:
            raise StoreError("缺少 app_id")
        if self._app_denied(app_id):
            return
        app = self._catalog().get_app(app_id)
        package = str(app.get("package_name") or "").strip()
        if not package:
            raise StoreError("该应用未配置包名（package_name）")
        creds = load_credentials(self.credentials_path)
        if not creds.get("google"):
            raise StoreError("未配置 Google 凭证（credentials.json google 段）")
        adapter = get_adapter("google", creds)
        rows = adapter.list_bundle_versions(package)
        # Google API 不提供未发布/历史版本的 versionName（Play Console 网页是内部数据源），
        # 合并本地缓存：下载过的版本会从 APK 清单解析出真实版本名
        cached = self._google_cached_version_names()
        pkg_names = cached.get(package) or {}
        for row in rows:
            if not row.get("version_name"):
                vname = pkg_names.get(str(row.get("version_code")))
                if vname:
                    row["version_name"] = vname
        return _json_response(self, {"ok": True, "package_name": package, "bundles": rows})

    def _downloads_dir(self) -> str:
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(self.catalog_path))), "downloads"
        )

    def _google_version_names_path(self) -> str:
        return os.path.join(self._downloads_dir(), "version-names.json")

    def _google_cached_version_names(self) -> Dict[str, Dict[str, str]]:
        """读本地版本名称缓存 {package: {version_code: version_name}}。"""
        path = self._google_version_names_path()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _remember_google_version_name(self, package: str, version_code: int, apk_path: str) -> None:
        """从已下载的签名 APK 解析 versionName 落盘缓存（供版本列表补全名称列）。"""
        names = self._google_cached_version_names()
        pkg_map = names.get(package) or {}
        if str(version_code) in pkg_map:
            return  # 已解析过
        try:
            meta = parse_apk(apk_path)
        except Exception:
            return  # 解析失败不影响下载本身
        vname = str(meta.get("version_name") or "").strip()
        if not vname:
            return
        pkg_map[str(version_code)] = vname
        names[package] = pkg_map
        path = self._google_version_names_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(names, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            _preserve_mode(tmp, path)
            os.replace(tmp, path)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _api_google_apk_check(self):
        """下载前快速预检（JSON）：本地有缓存直接返回，否则向 Google 发 1 字节 Range 探活。

        前端先调本接口：未生成好/出错时给出明确提示，而不是让浏览器盲下载得到 0KB 文件；
        返回 size 后浏览器立即知道文件总大小，下载条很快出现。
        """
        qs = parse_qs(urlparse(self.path).query)
        app_id = (qs.get("app_id") or [""])[0].strip()
        try:
            version_code = int((qs.get("version_code") or [""])[0])
        except ValueError:
            raise StoreError("version_code 必须是整数")
        if not app_id:
            raise StoreError("缺少 app_id")
        if self._app_denied(app_id):
            return
        app = self._catalog().get_app(app_id)
        package = str(app.get("package_name") or "").strip()
        if not package:
            raise StoreError("该应用未配置包名（package_name）")
        safe_pkg = re.sub(r"[^A-Za-z0-9._-]", "_", package)
        dest = os.path.join(self._downloads_dir(), f"{safe_pkg}-{version_code}.apk")
        if os.path.isfile(dest):
            return _json_response(self, {"ok": True, "ready": True, "cached": True,
                                         "size": os.path.getsize(dest)})
        creds = load_credentials(self.credentials_path)
        if not creds.get("google"):
            raise StoreError("未配置 Google 凭证（credentials.json google 段）")
        adapter = get_adapter("google", creds)
        result = adapter.probe_signed_apk(package, version_code)
        result["cached"] = False
        if not result.get('ok'):
            result['hint'] = error_hint('google', result.get('error'))
        return _json_response(self, result, 200 if result.get("ok") else 409)

    def _api_google_apk(self):
        """下载指定 Bundle 版本的签名 APK（universal 整包，Play App Signing 密钥签名）。

        已缓存（downloads/{包名}-{versionCode}.apk）直接从本地发；未缓存则流式透传：
        边从 Google 拉边转发给浏览器（分块小、实时 flush，下载条持续有进度），完成后落盘缓存。
        前端应先调 /api/google/apk/check 确认 APK 已生成，避免未就绪时得到 0KB 文件。
        """
        qs = parse_qs(urlparse(self.path).query)
        app_id = (qs.get("app_id") or [""])[0].strip()
        try:
            version_code = int((qs.get("version_code") or [""])[0])
        except ValueError:
            raise StoreError("version_code 必须是整数")
        if not app_id:
            raise StoreError("缺少 app_id")
        if self._app_denied(app_id):
            return
        app = self._catalog().get_app(app_id)
        package = str(app.get("package_name") or "").strip()
        if not package:
            raise StoreError("该应用未配置包名（package_name）")
        # 文件名只允许包名字符（Android 包名规则），防路径注入
        safe_pkg = re.sub(r"[^A-Za-z0-9._-]", "_", package)
        # 版本名（如 3.6.1）：优先用本地从 APK 清单解析出的真实名称，
        # 首次下载时用前端从版本列表带过来的 name；只保留安全字符防响应头注入
        vname = (self._google_cached_version_names().get(package) or {}).get(str(version_code)) or ""
        if not vname:
            vname = (qs.get("version_name") or [""])[0]
        vname = re.sub(r"[^A-Za-z0-9._-]", "", str(vname)).strip("._-")[:40]
        fname = f"{safe_pkg}-{vname}({version_code}).apk" if vname else f"{safe_pkg}-{version_code}.apk"
        # 本地缓存路径保持不变（只按 versionCode 命名），改名只影响下载后的文件名
        dest = os.path.join(self._downloads_dir(), f"{safe_pkg}-{version_code}.apk")
        if not os.path.isfile(dest):
            creds = load_credentials(self.credentials_path)
            if not creds.get("google"):
                raise StoreError("未配置 Google 凭证（credentials.json google 段）")
            adapter = get_adapter("google", creds)
            # 首次拉取：流式透传给浏览器——先从 Google 读到第一块拿到总大小再发响应头，
            # 浏览器下载条立即出现（有总大小即显示百分比进度），之后边从 Google 拉边转发；
            # 同时写独立命名的 .part 临时文件（并发拉取互不干扰），全部完成后原子改名入缓存，
            # 下载中断不会留下半成品被后续请求命中
            # downloads 目录不进部署包（首次下载时可能还不存在），写临时文件前先建目录
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            part = dest + ".part-" + uuid.uuid4().hex[:8]
            stream = None
            try:
                stream = adapter.stream_signed_apk(package, version_code, part)
                total = next(stream)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                if total:
                    self.send_header("Content-Length", str(total))
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                # 立即把响应头推给浏览器：下载弹窗立刻出现，不必等首个数据块
                self.wfile.flush()
                received = 0
                try:
                    for chunk in stream:
                        self.wfile.write(chunk)
                        # 每块实时 flush：浏览器持续看到字节数增长，而非长时间卡在 0 B/s
                        self.wfile.flush()
                        received += len(chunk)
                except (ConnectionError, BrokenPipeError):
                    # 浏览器取消/断开：正常现象，停止拉取（finally 清理临时文件）
                    return
                # 完整性校验：实传字节数与总大小不符（中途被掐但 socket 未报错）时不入缓存
                if total and received != total:
                    raise StoreError(f"下载不完整：已收到 {received} / {total} 字节")
                os.replace(part, dest)
                self._remember_google_version_name(package, version_code, dest)
                return
            finally:
                if stream is not None:
                    stream.close()
                if os.path.isfile(part):
                    try:
                        os.remove(part)
                    except OSError:
                        pass
        # 顺带把该版本的真实 versionName 解析进本地缓存（版本列表显示用）
        self._remember_google_version_name(package, version_code, dest)
        size = os.path.getsize(dest)
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.android.package-archive")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(dest, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _api_tasks_stop(self, body: Dict[str, Any]):
        '''停止运行中的发布任务：置 kill_req 标记，各平台线程在下一次进度/步骤回调处中断。'''
        tid = str(body.get("task_id") or "").strip()
        if not tid:
            raise StoreError("缺少 task_id")
        with _task_lock:
            t = _TASKS.get(tid)
            if t is None:
                self._audit("停止发布", False, f"任务 {tid} 不存在")
                return _json_response(self, {"ok": False, "error": "任务不存在"}, 404)
            if not _can_app(_request_user(self), str(t.get("app_id") or "")):
                self._audit("停止发布", False,
                            f"无应用 {t.get('app_id')} 权限，已拒绝停止任务 {tid}")
                return _json_response(self, {"ok": False, "error": "当前账号没有该应用的权限"}, 403)
            if t.get("status") != "running":
                self._audit("停止发布", False,
                            f"任务 {tid}（{t.get('app_id') or '?'}）已结束，无需停止")
                return _json_response(self, {"ok": False, "error": "任务已结束，无需停止"}, 400)
            t["kill_req"] = True
            t["stage"] = "正在停止…"
        self._audit("停止发布", True,
                    f"任务 {tid}（{t.get('app_id') or '?'} v{t.get('version_name') or '?'}）")
        _step(tid, "收到停止请求，正在中断各平台上传…")
        return _json_response(self, {"ok": True})

    def _api_tasks_clear(self, body: Dict[str, Any]):
        """清空发布历史：删除落盘文件 + 清理内存中的稳定任务。

        两道防护（2026-09-23 起）：
        1. 必须显式传 {"confirm": true} 才执行——防止随手/脚本误调（前端没有清空按钮，
           这个接口只给脚本用，多一步确认不影响日常使用）
        2. 清空前自动备份：tasks_history.json.bak（最近一次）+ 带时间戳的
           tasks_history.json.bak-YYYYmmdd-HHMMSS（保留最近 5 份，多次清空也不会
           把上一次的备份覆盖掉），随时可找回。
        """
        # 第一道闸：必须显式确认（{"confirm": true}），防止随手调用误清历史
        if not (isinstance(body, dict) and body.get("confirm")):
            err = StoreError(
                "清空发布历史需要显式确认：请求体传 {\"confirm\": true}；"
                "执行前会自动备份到 config/tasks_history.json.bak-<时间戳>")
            self._audit("清空发布历史", False, "缺少显式确认参数，已拒绝")
            raise err
        # 第二道闸：清空是全库操作，只允许 owner（publisher 只限授权应用，无法只清部分）
        me = _request_user(self) or {}
        if me.get("role") != "owner":
            self._audit("清空发布历史", False, "非 owner 尝试清空发布历史，已拒绝")
            _security_alert("越权清空历史", me.get("username") or "?", _client_ip(self),
                            "非 owner 尝试清空发布历史", ok=False)
            raise StoreError("仅 owner 账号可清空发布历史")
        # 第三道闸：先备份再删除（防误清不可恢复）
        try:
            if os.path.isfile(_HISTORY_FILE):
                import glob
                import shutil
                shutil.copyfile(_HISTORY_FILE, _HISTORY_FILE + ".bak")
                stamp = time.strftime("%Y%m%d-%H%M%S")
                shutil.copyfile(_HISTORY_FILE, f"{_HISTORY_FILE}.bak-{stamp}")
                # 只保留最近 5 份时间戳备份（只清理 .bak-<数字> 形式，不动手工备份）
                olds = sorted(glob.glob(_HISTORY_FILE + ".bak-[0-9]*"))
                for p in olds[:-5]:
                    try:
                        os.remove(p)
                    except OSError:
                        pass
        except Exception:
            pass
        # 删除落盘历史文件
        try:
            if os.path.isfile(_HISTORY_FILE):
                os.remove(_HISTORY_FILE)
        except Exception:
            pass
        # 清理内存：只保留运行中的任务
        with _task_lock:
            keep = {k: v for k, v in _TASKS.items() if v.get("status") == "running"}
            for k in list(_TASKS.keys()):
                if k not in keep:
                    _TASKS.pop(k, None)
                    _PENDING_PATHS.pop(k, None)
        self._audit("清空发布历史", True, "已清空（执行前自动备份）")
        return _json_response(self, {"ok": True, "cleared": True})

    def _api_publish(self, body: Dict[str, Any], *, draft_only=False):
        if draft_only:
            if (body.get('platform') != 'huawei' or body.get('apk_path') or body.get('aab_path')
                    or body.get('apple_build') or body.get('auto_review') is not False):
                raise StoreError('仅保存鸿蒙草稿不能包含其他平台、安装包或送审操作')
        elif body.get('harmony_draft_only'):
            raise StoreError('请使用独立的鸿蒙草稿入口')
        app_id = body.get("app_id") or ""
        if not app_id:
            raise StoreError("缺少 app_id")
        platform = (body.get("platform") or "all").lower()
        dry_run = bool(body.get("dry_run"))
        version_name = body.get("version_name") or ""
        me = _request_user(self) or {}
        _pub_user = me.get("username") or "?"
        # 应用级权限：越权发布要留审计并告警（可能是账号被盗/试探他人应用）
        if not _can_app(me, app_id):
            _audit_log("发布应用", _pub_user, _client_ip(self), False,
                       f"无应用 {app_id} 权限，已拒绝")
            _security_alert("发布越权尝试", _pub_user, _client_ip(self),
                            f"尝试发布未授权应用 {app_id}", ok=False)
            raise StoreError(f"当前账号没有应用 {app_id} 的发布权限，请联系 owner 授权")
        # 审计真实结果：同步校验全部通过后在创建任务前记成功；
        # 各校验被拒时先记失败原因再抛出，避免审计显示成功但实际未创建任务
        # 仅查询应用不允许发布
        app = self._catalog().get_app(app_id)
        if app.get("query_only"):
            self._audit("发布应用", False, f"应用 {app_id} 标记为仅查询，已拒绝")
            raise StoreError("应用 {id} 标记为仅查询（query_only），不支持发布操作".format(id=app_id))
        configured = app_platforms(app, load_credentials(self.credentials_path))
        available = configured['publish_platforms']
        if not str(body.get('platform', 'all') or '').strip():
            raise StoreError('请选择提审平台')
        if platform == 'all':
            selected = [k for k in available if k != 'apple' or body.get('apple_build')]
        else:
            selected = list(dict.fromkeys(k.strip() for k in platform.split(',') if k.strip()))
        if not selected or any(k not in available for k in selected):
            raise StoreError('当前应用未配置所选提审平台，请刷新后重新选择')
        if body.get('harmony_version') and not configured['harmony_ready']:
            raise StoreError('当前应用未配置鸿蒙发布凭证')
        if 'huawei' in selected and not configured['huawei_android_ready'] and (not body.get('harmony_version') or body.get('apk_path') or any(k not in ('google','apple','huawei') for k in selected)):
            raise StoreError('华为仅配置了鸿蒙，请单独选择鸿蒙包，不要同时提交 Android 包')
        # 同一应用不允许并发发布（不同应用互不影响）：双开页面/手快连点会重复向
        # 各平台提交同一版本，必须在任务创建前拦下
        with _task_lock:
            dup = [v for v in _TASKS.values()
                   if v.get("status") == "running" and v.get("app_id") == app_id]
            all_running = [v for v in _TASKS.values() if v.get("status") == "running"]
            if dup:
                started = dup[0].get("steps") and dup[0]["steps"][0][:19] or "?"
                _dlog("并发拦截", f"拦截同应用重复发布：app={app_id} 操作者={_pub_user}；"
                      f"已有任务 tid={dup[0].get('id') or '?'} v{dup[0].get('version_name') or '?'} "
                      f"发起者={dup[0].get('user') or '?'} 起始={started}；"
                      f"当前全部运行中任务 {len(all_running)} 个（{', '.join((v.get('app_id') or '?') for v in all_running)}）")
                self._audit("发布应用", False,
                            f"应用 {app_id} 已有发布任务进行中（{started} 起，操作者 "
                            f"{dup[0].get('user') or '?'}），已拒绝重复发布")
                raise StoreError(
                    "应用 {id} 已有发布任务进行中（{started} 起，操作者 {user}），"
                    "请等它结束或先停止，再发起新的发布".format(
                        id=app_id, started=started, user=dup[0].get("user") or "?"))
            _dlog("并发拦截", f"校验通过：app={app_id} 操作者={_pub_user} 无同应用运行任务"
                  f"（其他运行中任务 {len(all_running)} 个：{', '.join((v.get('app_id') or '?') for v in all_running) or '无'}）")
        platform = ','.join(selected)
        dry_run = bool(body.get("dry_run"))
        version_name = body.get("version_name") or ""
        version_code = body.get("version_code")
        release_notes = body.get("release_notes") or ""
        release_notes_l10n = body.get("release_notes_l10n") or {}
        track = body.get("track") or ""
        apk_path = body.get("apk_path") or ""
        aab_path = body.get("aab_path") or ""
        online_time = body.get("online_time") or None
        harmony_version = body.get("harmony_version") or None
        if draft_only and (not isinstance(harmony_version, dict) or not harmony_version.get('artifact_path')):
            raise StoreError('请先选择 Jenkins 或本地鸿蒙安装包')
        if harmony_version:
            if not isinstance(harmony_version, dict) or not app.get('huawei_harmony_package'):
                raise StoreError('当前应用的鸿蒙构建无效')
            if not draft_only and body.get('auto_review') is False:
                raise StoreError('请使用独立的鸿蒙草稿入口，避免误提审')
            if platform != 'all' and 'huawei' not in platform.split(','):
                raise StoreError('请选择华为平台')
            if 'artifact_path' not in harmony_version and not (harmony_version.get('version_id') and harmony_version.get('package_id')):
                raise StoreError('缺少华为草稿或软件包标识，请刷新后重新选择')
            if 'artifact_path' in harmony_version or 'sha256' in harmony_version:
                actual = _harmony_artifact(harmony_version.get('artifact_path'), app)
                if any(actual[k] != harmony_version.get(k) for k in ('sha256','version_name','version_code')):
                    raise StoreError('鸿蒙构建已变化，请重新选择')
                harmony_version = actual
                if not dry_run:
                    if body.get('harmony_action') not in ('reuse', 'upload') or not isinstance(body.get('harmony_plan'), dict):
                        raise StoreError('请先核对鸿蒙草稿并确认操作')
                    adapter = get_adapter('huawei', load_credentials(self.credentials_path))
                    adapter._confirm_plan(actual['package_name'], actual, body)
                if draft_only:
                    version_name, version_code = actual['version_name'], actual['version_code']
                    online_time = None
        # Apple：提交 TestFlight 已上传的构建（build_id + 版本号 + 构建号）
        apple_build = body.get("apple_build") or None
        # 未传 auto_review 时默认自动送审（页面已去掉该开关；脚本显式传 false 才存草稿）
        auto_review = True if body.get("auto_review") is None else bool(body.get("auto_review"))
        release_mode = body.get("release_mode") or "staged"
        # Apple 发布方式：MANUAL 手动 / AUTOMATIC 自动 / SCHEDULED 定时（定时需配合 online_time）
        apple_release_type = str(body.get("apple_release_type") or "").strip().upper()
        if apple_release_type and apple_release_type not in ("MANUAL", "AUTOMATIC", "SCHEDULED"):
            raise StoreError(f"apple_release_type 无效: {apple_release_type}，可选 MANUAL / AUTOMATIC / SCHEDULED")

        # 前置校验：APK/AAB 包名必须与应用目录中的 package_name 一致
        for label, p in (("AAB", aab_path), ("APK", apk_path)):
            if not p:
                continue
            try:
                meta = parse_build(p)
            except StoreError as e:
                self._audit("发布应用", False, f"应用 {app_id}：{label} 解析失败（{e}）")
                raise StoreError(f"{label} 解析失败: {e}")
            real = meta.get("package_name") or ""
            expected = app.get("package_name") or ""
            if expected and real and real != expected:
                self._audit("发布应用", False,
                            f"应用 {app_id}：{label} 包名不符（{real} ≠ {expected}），已拒绝")
                raise StoreError(
                    f"安装包包名与当前应用不一致！{label} 内包名={real}，"
                    f"应用 {app_id} 配置包名={expected}。请选择正确的安装包"
                )

        # 全部同步校验通过，记成功审计（异步执行结果由发布历史/飞书通知另行展示）
        _audit_log('保存鸿蒙草稿' if draft_only else '发布应用', _pub_user, _client_ip(self), True,
                   f"应用 {app_id} · 平台 {platform} · v{version_name or '?'}"
                   + (" · dry-run 仅校验" if dry_run else ""))

        # 创建异步任务（记录操作者，供发布历史与飞书通知展示）
        user = _request_user(self) or {}
        tid = _new_task(app_id, platform, dry_run, apk_path=apk_path, aab_path=aab_path,
                        version_name=version_name)
        with _task_lock:
            _TASKS[tid]["user"] = user.get("username") or ""
            # auto_review 同时存进任务本身：任务结束时 _PENDING_PATHS 会被清掉，
            # 飞书通知要靠它判断 Google 是否真的送审（自动送审才算送审成功）
            _TASKS[tid]["auto_review"] = auto_review
            _TASKS[tid]['harmony_draft_only'] = draft_only
            _TASKS[tid]["release_mode"] = release_mode
            _TASKS[tid]["apple_release_type"] = apple_release_type
            # 定时发布推断要用（应用宝接口无「待发布」状态，需比对本地提审版本号）：
            # 一并存进任务本身，随历史 JSON 持久化，重启后仍可查
            _TASKS[tid]["online_time"] = online_time
            _TASKS[tid]["version_code"] = version_code
            _PENDING_PATHS[tid].update({
                "version_name": version_name, "version_code": version_code,
                "release_notes": release_notes, "release_notes_l10n": release_notes_l10n, "track": track,
                "online_time": online_time,
                "harmony_version": harmony_version,
                'harmony_draft_only': draft_only,
                'harmony_action': body.get('harmony_action'),
                'harmony_plan': body.get('harmony_plan'),
                "apple_build": apple_build,
                "auto_review": auto_review,
                "release_mode": release_mode,
                "apple_release_type": apple_release_type,
            })
        _step(tid, '只处理鸿蒙草稿，不提交审核' if draft_only else '任务已创建，后台发布中...')

        t = threading.Thread(target=_publish_worker, args=(tid,), daemon=True)
        t.start()
        _step(tid, "后台线程启动")

        return _json_response(self, {"ok": True, "task_id": tid})

    def _api_status(self, body: Dict[str, Any]):
        app_id = body.get("app_id") or ""
        if not app_id:
            raise StoreError("缺少 app_id")
        self._require_app_perm(app_id)
        app = self._catalog().get_app(app_id)
        package = app.get("package_name") or ""
        statuses, errors = query_app_status(app_id, str(body.get('platform', 'all') or '').lower())
        return _json_response(self, {"ok": not errors or bool(statuses), "app_id": app_id, "package": package, "statuses": statuses, "errors": errors})


def run_server(
    host: str = "127.0.0.1",
    port: int = 8090,
    credentials_path: str = "config/credentials.json",
    catalog_path: str = "apps/catalog.json",
    open_browser: bool = False,
    board_config_path: str = "config/board.json",
) -> int:
    Handler.credentials_path = credentials_path
    Handler.catalog_path = catalog_path
    Handler.board_config_path = board_config_path

    auth_on = board_config.auth_enabled(board_config_path)
    is_loopback = host in ("127.0.0.1", "localhost", "::1", "")
    if not is_loopback and not auth_on:
        raise StoreError(
            "局域网/公网访问必须先开启登录鉴权：请在 config/board.json 配置 users"
            "（模板见 config/example.board.json，说明见 docs/WEB_GUIDE.md），"
            "再绑定非 127.0.0.1 地址。App发布中枢能执行真实发布，不能不开鉴权暴露到网内。"
        )

    # 通知卡片「打开App发布中枢」按钮用实际可达地址（绑 0.0.0.0 时取局域网 IP）
    lan_ips = _lan_addresses()
    display_host = host if host not in ("0.0.0.0", "::", "") else (lan_ips[0] if lan_ips else "127.0.0.1")
    board_url = f"http://{display_host}:{port}/"

    # 给飞书机器人注入运行环境（状态查询/图标/应用列表/访问地址）
    feishu_bot.configure(
        board_config_path=board_config_path,
        query_status=query_app_status,
        icon=resolve_app_icon,
        apps=lambda: get_catalog(catalog_path).all_apps(),
        board_url=board_url,
        log=lambda msg: _dlog("飞书", msg),
        get_app=lambda app_id: get_catalog(catalog_path).get_app(app_id),
    )

    _load_history()
    # 启动后异步同步飞书电子表格：为每个应用补齐同名工作表（失败不影响 App发布中枢启动）
    def _sync_sheet():
        try:
            names = [str(a.get("name") or a.get("id") or "")
                     for a in get_catalog(catalog_path).all_apps()]
            feishu_bot.sheet_sync(names)
        except Exception as e:
            print(f"[飞书] 电子表格同步异常: {e}", flush=True)
    threading.Thread(target=_sync_sheet, daemon=True).start()
    httpd = ThreadingHTTPServer((host, port), Handler)
    # 启动横幅全部带 flush=True：后台(nohup)运行时日志文件能立刻看到
    if is_loopback:
        print(f"🖥  App发布中枢已启动: http://127.0.0.1:{port}/", flush=True)
    else:
        print(f"🖥  App发布中枢已启动（局域网模式，监听 {host}:{port}）", flush=True)
        for ip in lan_ips:
            print(f"   同网段访问: http://{ip}:{port}/", flush=True)
        if not lan_ips:
            print(f"   未探测到局域网 IP，请用本机 IP 访问 {port} 端口", flush=True)
    print(f"   凭证: {credentials_path}", flush=True)
    print(f"   目录: {catalog_path}", flush=True)
    print(f"   App发布中枢配置: {board_config_path}（登录鉴权: {'已开启' if auth_on else '未开启（本机直连模式）'}）", flush=True)
    if auth_on:
        names = ", ".join(u["username"] + "(" + u["role"] + ")" for u in board_config.list_users(board_config_path))
        print(f"   账号: {names}", flush=True)
    # 飞书机器人（board.json 配了 feishu.app_id/app_secret 才启动长连接）
    fs_state = feishu_bot.state()
    if fs_state["enabled"]:
        if feishu_bot.start():
            bind = "已绑定" if fs_state.get("bound_chat") else "未绑定（在群里 @机器人 发送「绑定通知群」）"
            print(f"   飞书机器人: 长连接启动中；发布通知群{bind}", flush=True)
    else:
        print("   飞书机器人: 未配置（board.json feishu 段，可选功能）", flush=True)
    print("   按 Ctrl+C 停止", flush=True)
    if open_browser:
        try:
            webbrowser.open(f"http://127.0.0.1:{port}/")
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(run_server())
