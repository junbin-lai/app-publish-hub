# -*- coding: utf-8 -*-
"""华为 AppGallery 适配器（Publishing API v2，Android）。

发布流程（基于华为 AppGallery Publishing API v2 官方接口行为）：
1. appid-list -> 获取 appId
2. upload-url -> 获取上传地址 + authCode
3. multipart 直传 APK 到 FileServer
4. PUT app-file-info -> 绑定上传文件到版本（fileType=5 APK）
5. PUT app-info -> 更新更新说明（可选）
6. app-submit -> 提交发布（APK 解析中自动轮询重试）
7. app-info -> 查询已上架版本
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Tuple

from ..base import StoreAdapter, StoreError, TaskKilledError
from ..harmony_meta import read_harmony_meta
from ..models import AuditState, Platform, Release, SubmitResult, StoreStatus, short_schedule, utcnow_iso
from ..upload_progress import ProgressFile, apk_upload_name, make_multipart_monitor

_DOMAIN = "https://connect-api.cloud.huawei.com"
# 仅信任本进程实际上传且回读核验成功的绑定；重启或切包后退回人工确认。
_verified_drafts = {}
_draft_lock = threading.Lock()


# 连接和读取分别限时。重试不保证切换 DNS 结果或网络出口。
_CONNECT_TIMEOUT = 20
_READ_TIMEOUT = 60
_COMPILE_PATH = '/api/publish/v3/package/compile/status'
_VERSION_LIST_PATH = '/api/publish/v3/version/brief-info/list'
_DRAFT_QUERIES = {('GET', '/api/publish/v3/app-info'), ('POST', _VERSION_LIST_PATH)}


def _connection_failed(exc: BaseException) -> bool:
    """判断异常是否发生在「连接尚未建立」阶段。

    requests 把建连失败和读取中断都归为 ConnectionError/Timeout，
    只能看 urllib3 的 reason 区分：连接没建立时 reason 是 NewConnectionError
    （内部就是 ConnectTimeoutError）。这类请求肯定没到服务器，
    重试不会造成重复绑定/重复提审；读取阶段的失败则不能重试。
    """
    import requests
    reason = getattr(exc, "reason", None)
    if reason is not None:
        return type(reason).__name__ in ("NewConnectionError", "ConnectTimeoutError") \
            or "NewConnectionError" in repr(reason) or "ConnectTimeout" in repr(reason)
    # 没有 reason 时只能看类型：ConnectTimeout 一定是建连阶段；
    # ConnectionError/ReadTimeout 可能是传输中断，保守按「不可重试」处理，
    # 宁可失败让上层核对结果，也不能对非幂等接口重复发送。
    return isinstance(exc, requests.ConnectTimeout)


def _http_request(method: str, url: str, *, retries: int = 3, **kwargs) -> Any:
    """仅明确的只读查询可重试读取中断；解包状态由外层轮询控制。"""
    import requests
    path = urllib.parse.urlsplit(url).path
    draft_query = (method, path) in _DRAFT_QUERIES
    if path == _COMPILE_PATH:
        retries = 1
    kwargs.setdefault("timeout", (_CONNECT_TIMEOUT, _READ_TIMEOUT))
    last = None
    for attempt in range(retries):
        try:
            return requests.request(method, url, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as exc:
            last = exc
            if isinstance(exc, requests.exceptions.SSLError):
                raise
            if draft_query and attempt == retries - 1:
                label = '版本列表' if path == _VERSION_LIST_PATH else '当前版本'
                raise StoreError(f'华为草稿核对网络异常：{label}查询连续 {retries} 次未成功（{type(exc).__name__}），请刷新草稿核对，勿重复上传') from exc
            if not draft_query and (not _connection_failed(exc) or attempt == retries - 1):
                raise
            time.sleep(0.8 * (2 ** attempt))
    raise last  # pragma: no cover - 循环内必然 return 或 raise


def _agc_time_utc8(text: Any):
    """AGC 返回的时间换算成北京时间（UTC+8），解析失败返回 None。

    文档（v3 app-info）：releaseTime / updateTime 都是「UTC 时间格式：
    yyyy-mm-dd hh:mm:ss」——即不带时区后缀，值本身是 UTC。直接当本地时间显示
    会整体早 8 小时，所以展示前必须换算。
    """
    import datetime as _dt
    s = str(text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = _dt.datetime.strptime(s, fmt).replace(tzinfo=_dt.timezone.utc)
            return dt.astimezone(_dt.timezone(_dt.timedelta(hours=8)))
        except ValueError:
            continue
    return None


def _agc_pending_time(release_time: Any) -> str:
    """从 AGC 的 releaseTime 里取「定时上架时间」（北京时间 MM-DD HH:MM）。

    只有换算后仍在未来时才当定时时间用；过去的时间说明它是线上版本的上架时间，
    不是本次预约时间，返回空串（AGC 没有接口返回待上架版本的预约时间）。
    """
    import datetime as _dt
    local = _agc_time_utc8(release_time)
    if local is not None and local > _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))):
        # 复用 short_schedule：跨年会自动带上年份（2027-01-01 15:52）
        return short_schedule(local.strftime("%Y-%m-%d %H:%M"))
    return ""


class HuaweiAdapter(StoreAdapter):
    platform = Platform.HUAWEI
    display_name = "华为 AppGallery"
    availability = "ready"
    required_credential_fields = ()

    def __init__(self, credentials: Dict[str, Any]) -> None:
        super().__init__(credentials)
        self._apps = self.credentials.get("apps") or {}
        self._cid = self.credentials.get("client_id") or ""
        self._csec = self.credentials.get("client_secret") or ""
        # OAuth token 缓存：pkg -> (token, 过期时间戳)，加锁保证并发安全
        self._token_cache: Dict[str, Tuple[str, float]] = {}
        self._token_lock = threading.Lock()

    def _cred_for(self, pkg: str) -> dict:
        if self._apps:
            c = self._apps.get(pkg) or {}
            # 兼容 apps[pkg] 直接写 client_id 字符串的简写形式
            if isinstance(c, str):
                c = {"client_id": c, "client_secret": self._csec}
            if not c.get("client_id"):
                raise StoreError(f"华为凭证 apps 中没有 {pkg}")
            return c
        return {"client_id": self._cid, "client_secret": self._csec}

    # token 过期前提前续期的余量（秒）
    _TOKEN_REFRESH_MARGIN = 60

    def _token(self, pkg: str, force_refresh: bool = False) -> str:
        import requests
        now = time.time()
        with self._token_lock:
            if not force_refresh:
                cached = self._token_cache.get(pkg)
                # 命中缓存且距过期还有余量时直接复用
                if cached and cached[1] - now > self._TOKEN_REFRESH_MARGIN:
                    return cached[0]
            cred = self._cred_for(pkg)
            r = _http_request(
                "POST", f"{_DOMAIN}/api/oauth2/v1/token",
                json={
                    "grant_type": "client_credentials",
                    "client_id": cred.get("client_id"),
                    "client_secret": cred.get("client_secret"),
                },
            )
            try:
                d = r.json()
            except Exception:
                raise StoreError(f"华为 OAuth 返回非JSON: HTTP {r.status_code} {r.text[:200]}")
            tok = d.get("access_token")
            if not tok:
                # 只保留错误码/描述，不把整个响应体（可能含敏感字段）写进异常
                err = d.get("error") or d.get("ret", {}).get("code") or f"HTTP {r.status_code}"
                desc = d.get("error_description") or d.get("sub_error") or ""
                raise StoreError(f"华为 OAuth 失败: [{err}] {desc}".strip())
            # 华为 token 默认 1 小时有效，按返回的 expires_in 记录过期时间
            try:
                expires_in = int(d.get("expires_in") or 3600)
            except (ValueError, TypeError):
                expires_in = 3600
            self._token_cache[pkg] = (tok, now + expires_in)
            return tok

    def _headers(self, pkg: str, force_refresh: bool = False) -> dict:
        return {
            "client_id": self._cred_for(pkg)["client_id"],
            "Authorization": "Bearer " + self._token(pkg, force_refresh=force_refresh),
        }

    def _get(self, path: str, params: dict, pkg: str, *, pending_codes=()) -> dict:
        r = _http_request("GET", _DOMAIN + path, params=params, headers=self._headers(pkg))
        if r.status_code == 401:
            # token 失效：强制刷新后重试一次
            r = _http_request("GET", _DOMAIN + path, params=params,
                              headers=self._headers(pkg, force_refresh=True))
        d = self._parse_json(r, path)
        if d.get("ret", {}).get("code") in pending_codes:
            return d
        if d.get("ret", {}).get("code") != 0:
            raise StoreError("华为 " + path + ": " + str(d))
        return d

    def _post(self, path: str, pkg: str, query: dict = None, body: dict = None,
              extra_headers: dict = None) -> dict:
        import requests
        url = _DOMAIN + path
        if query:
            url += "?" + urllib.parse.urlencode(query)

        def _hdrs(force: bool = False) -> dict:
            h = self._headers(pkg, force_refresh=force)
            if extra_headers:
                h.update(extra_headers)
            return h

        r = _http_request("POST", url, json=body, headers=_hdrs())
        if r.status_code == 401:
            r = _http_request("POST", url, json=body, headers=_hdrs(True))
        d = self._parse_json(r, path)
        if d.get("ret", {}).get("code") != 0:
            raise StoreError("华为 " + path + ": " + str(d))
        return d

    def _put(self, path: str, pkg: str, query: dict = None, body: dict = None) -> dict:
        """PUT 请求（app-file-info / app-info 用 PUT）。"""
        import requests
        url = _DOMAIN + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        r = _http_request("PUT", url, json=body, headers=self._headers(pkg))
        if r.status_code == 401:
            r = _http_request("PUT", url, json=body,
                              headers=self._headers(pkg, force_refresh=True))
        d = self._parse_json(r, path)
        if d.get("ret", {}).get("code") != 0:
            raise StoreError("华为 " + path + ": " + str(d))
        return d

    @staticmethod
    def _parse_json(r, path: str) -> dict:
        """校验 HTTP 状态码并解析 JSON，失败统一包装为 StoreError。"""
        if r.status_code >= 400:
            raise StoreError(f"华为 {path}: HTTP {r.status_code} {r.text[:200]}")
        try:
            return r.json()
        except Exception:
            raise StoreError(f"华为 {path} 返回非JSON: HTTP {r.status_code} {r.text[:200]}")

    def _submit_with_retry(self, path: str, pkg: str, query: dict = None,
                           max_attempts: int = 8, interval: int = 30) -> dict:
        """提交发布，APK 解析中(204144660 parsing / 204144727 compiling)时轮询重试。

        华为解析 APK 需 1-2 分钟（大包更久），报解析中错误应重试
        而非直接失败。每次失败都提示去 AGC 后台完成。
        """
        import time as _t
        import requests
        last_payload: dict = {}
        for attempt in range(max_attempts):
            url = _DOMAIN + path
            if query:
                url += "?" + urllib.parse.urlencode(query)
            r = requests.post(url, json={}, headers=self._headers(pkg), timeout=60)
            try:
                d = r.json()
            except Exception:
                raise StoreError(f"华为提交返回非JSON: {r.status_code} {r.text[:200]}")
            last_payload = d
            ret = d.get("ret") or {}
            code = ret.get("code")
            if code == 0:
                return d
            msg = str(ret.get("msg", "") or ret.get("message", "")).lower()
            # 解析中/编译中 → 重试；msg 为空时仅按错误码兜底判定（华为偶发不带 msg）
            parsing = code in (204144660, 204144727) and (
                not msg or
                "parsing" in msg or "parse" in msg or "解析" in msg or
                "compil" in msg or "编译" in msg or "try again" in msg
            )
            if not parsing:
                raise StoreError(
                    f"华为 {path}: [{code}] {ret.get('msg', ret)}"
                    f"（APK 已上传成功，若需手动可在 AGC 后台完成：https://developer.huawei.com/consumer/cn/console）"
                )
            if attempt < max_attempts - 1:
                _t.sleep(interval)
        raise StoreError(
            f"华为提交超时（APK 仍在处理，可在 AGC 后台完成：https://developer.huawei.com/consumer/cn/console）"
        )

    # ---------- 查询 ----------
    def query_status(self, package_name: str, harmony_package: str = "") -> StoreStatus:
        """查询华为应用状态。

        harmony_package 非空时（如 Android 包名 com.example.app），
        同时查询 Android（v2）与 HarmonyOS（v3）版本并合并到同一状态卡片。
        """
        pk = package_name
        cred = self._cred_for(pk)
        app_kind = cred.get("app_kind", "android")

        # HarmonyOS 应用：直接用 v3 查询
        if app_kind == "harmony":
            h_app_id = str(cred.get("app_id") or "").strip()
            if not h_app_id:
                raise StoreError(f"Harmony({pk}) 凭证缺 app_id")
            return self._query_harmony(pk, h_app_id)

        # Android：v2 接口（appid-list → app-info）
        d = self._get("/api/publish/v2/appid-list", {"packageName": pk}, pk)
        appids = d.get("appids") or []
        app_id = None
        for a in appids:
            if a.get("value"):
                app_id = a["value"]
                break
        if not app_id:
            raise StoreError(f"华为未找到 {pk} 的 appId（需先在 AGC 创建应用）")

        s = self._query_android(pk, app_id)

        # 该应用还关联了 Harmony 包名 → 一并查询并合并展示
        if harmony_package:
            try:
                hcred = self._apps.get(harmony_package) or {}
                h_app_id = hcred.get("app_id") or ""
                if h_app_id:
                    hs = self._query_harmony(harmony_package, h_app_id)
                    # 已上架版本（标注平台）
                    android_names = [str(n) + "（Android）" for n in s.live_version_names]
                    hnames = [str(n) + "（Harmony）" for n in hs.live_version_names]
                    s.live_version_names = android_names + hnames
                    s.live_version_codes = list(s.live_version_codes) + list(hs.live_version_codes)
                    # 审核中/草稿版本（标注平台，与已上架版本一致）
                    s.reviewing_version_names = ([str(n) + "（Android）" for n in s.reviewing_version_names]
                                                 + [str(n) + "（Harmony）" for n in hs.reviewing_version_names])
                    s.draft_version_names = ([str(n) + "（Android）" for n in s.draft_version_names]
                                             + [str(n) + "（Harmony）" for n in hs.draft_version_names])
                    # 审核状态文字（两平台都保留，标注平台）
                    notes = []
                    if s.audit_note:
                        notes.append(s.audit_note + "（Android）")
                    if hs.audit_note:
                        notes.append(hs.audit_note + "（Harmony）")
                    s.audit_note = "；".join(notes)
                    # 状态合并：任一审核中→审核中；任一待发布→待发布；均通过才已上架
                    if AuditState.REVIEWING in (s.state, hs.state):
                        s.state = AuditState.REVIEWING
                    elif AuditState.PENDING in (s.state, hs.state):
                        s.state = AuditState.PENDING
                    elif AuditState.REJECTED in (s.state, hs.state):
                        s.state = AuditState.REJECTED
                    s.review_message = (s.review_message + "；" if s.review_message else "") + hs.review_message
                    s.raw = {"android": s.raw, "harmony": hs.raw}
                else:
                    s.review_message = (s.review_message + "；" if s.review_message else "") + f"Harmony({harmony_package}) 凭证缺 app_id"
            except StoreError as e:
                s.review_message = (s.review_message + "；" if s.review_message else "") + f"Harmony 查询失败: {e}"
        return s

    def _query_android(self, pkg: str, app_id: str) -> StoreStatus:
        """Android：v2 app-info 查询版本状态。"""
        dd = self._get("/api/publish/v2/app-info", {"appId": app_id, "lang": "zh-CN"}, pkg)
        ai = dd.get("appInfo") or {}
        live_version = ai.get("onShelfVersionNumber") or ""
        live_vcode = ai.get("onShelfVersionCode") or None
        curr_version = ai.get("versionNumber") or ""
        curr_vcode = ai.get("versionCode") or None
        release_state = ai.get("releaseState")
        # releaseState: 0=已上架 1=审核不通过 2=已下架 3=待上架 4=审核中
        # 5=升级审核中 6=申请下架 7=草稿 8=升级审核不通过 12=预审中
        if release_state in (4, 5, 12):
            state = AuditState.REVIEWING
        elif release_state == 3:
            state = AuditState.PENDING  # 审核通过待上架
        elif release_state == 0:
            state = AuditState.PUBLISHED
        elif release_state in (1, 8):
            state = AuditState.REJECTED
        elif release_state == 7:
            state = AuditState.DRAFT
        else:
            state = AuditState.UNKNOWN
        # 已上架版本
        live_names = [str(live_version)] if live_version else []
        live_codes = [int(live_vcode)] if live_vcode else []
        # 版本归类按 releaseState：仅真正"审核中"(4/5/12)才进 reviewing；
        # 待上架(3)/拒绝(1,8)的版本由 audit_note 文字表达（不再误标"审核中"），草稿(7)进 draft
        reviewing_names = []
        draft_names = []
        pending_names: List[str] = []
        pending_time = ""
        if curr_version and curr_version != live_version:
            if release_state in (4, 5, 12):
                reviewing_names = [str(curr_version)]
            elif release_state == 7:
                draft_names = [str(curr_version)]
        # 审核状态文字（标准化）
        note = ""
        if release_state in (4, 5, 12):
            note = f"{curr_version} 审核中" if curr_version else "审核中"
        elif release_state in (1, 8):
            note = f"{curr_version} 审核未通过" if curr_version else "审核未通过"
        elif release_state == 3:
            # 待上架/预约上架：待发布版本单独成行；releaseTime 只有在换算后仍是未来
            # 时间时才算本次定时时间（详见 _agc_pending_time），不能拿线上版本的上架时间冒充
            note = f"{curr_version} 审核通过" if curr_version else "审核通过"
            pending_names = [str(curr_version)] if curr_version else []
            pending_time = _agc_pending_time(ai.get("releaseTime"))
        elif release_state == 0:
            note = ""  # 已上架由徽章/已上架版本行表达，不进审核状态
        return StoreStatus(
            self.platform, pkg, state,
            live_version_names=live_names, live_version_codes=live_codes,
            reviewing_version_names=reviewing_names,
            draft_version_names=draft_names,
            pending_version_names=pending_names,
            pending_release_time=pending_time,
            audit_note=note,
            review_message=f"releaseState={release_state}",
            raw=dd, checked_at=utcnow_iso(),
        )

    def _query_harmony(self, pkg: str, app_id: str) -> StoreStatus:
        """HarmonyOS：v3 app-info 直接按 appId 查询。"""
        dd = self._get("/api/publish/v3/app-info", {"appId": app_id}, pkg)
        ai = dd.get("appInfo") or {}
        live_version = ai.get("onShelfVersionNumber") or ""
        curr_version = ai.get("versionNumber") or ""
        vcode = ai.get("onShelfVersionCode") or ai.get("versionCode") or 0
        release_state = ai.get("releaseState")
        live_names = [str(live_version)] if live_version else []
        codes = [int(vcode)] if vcode else []
        if release_state in (4, 5, 12):
            state = AuditState.REVIEWING
        elif release_state == 3:
            state = AuditState.PENDING
        elif release_state == 0:
            state = AuditState.PUBLISHED
        elif release_state in (1, 8):
            state = AuditState.REJECTED
        elif release_state == 7:
            state = AuditState.DRAFT
        else:
            state = AuditState.UNKNOWN
        # 同 _query_android：仅真正"审核中"才进 reviewing，草稿进 draft，其余由 note 表达
        reviewing_names = []
        draft_names = []
        pending_names: List[str] = []
        pending_time = ""
        if curr_version and curr_version != live_version:
            if release_state in (4, 5, 12):
                reviewing_names = [str(curr_version)]
            elif release_state == 7:
                draft_names = [str(curr_version)]
        note = ""
        if release_state in (4, 5, 12):
            note = f"{curr_version} 审核中" if curr_version else "审核中"
        elif release_state in (1, 8):
            note = f"{curr_version} 审核未通过" if curr_version else "审核未通过"
        elif release_state == 3:
            # 待上架/预约上架：待发布版本单独成行；releaseTime 只有在换算后仍是未来
            # 时间时才算本次定时时间（详见 _agc_pending_time），不能拿线上版本的上架时间冒充
            note = f"{curr_version} 审核通过" if curr_version else "审核通过"
            pending_names = [str(curr_version)] if curr_version else []
            pending_time = _agc_pending_time(ai.get("releaseTime"))
        elif release_state == 0:
            note = ""  # 已上架由徽章/已上架版本行表达，不进审核状态
        return StoreStatus(
            self.platform, pkg, state,
            live_version_names=live_names, live_version_codes=codes,
            reviewing_version_names=reviewing_names,
            draft_version_names=draft_names,
            pending_version_names=pending_names,
            pending_release_time=pending_time,
            audit_note=note,
            review_message=f"releaseState={release_state}",
            raw=dd, checked_at=utcnow_iso(),
        )

    def list_harmony_versions(self, pkg: str) -> List[Dict[str, Any]]:
        """拉取 AGC「软件包管理」里该 HarmonyOS 应用已上传的版本（v3 version/brief-info/list）。

        返回 [{version_name, version_code, build_version, version_id, package_id,
              state, release_type, update_time}]，按 versionCode 倒序。
        这是只读查询，既用于选择已有草稿，也用于新包绑定后核对。
        """
        cred = self._cred_for(pkg)
        app_id = str(cred.get("app_id") or "")
        if not app_id:
            raise StoreError(f"华为凭证 apps[{pkg}] 缺少 app_id（HarmonyOS 发布必填）")
        d = self._post(_VERSION_LIST_PATH, pkg,
                       body={"packageName": pkg}, extra_headers={"appId": app_id})
        rows: List[Dict[str, Any]] = []
        for v in d.get("versionList") or []:
            for p in v.get("packageList") or []:
                rows.append({
                    "version_name": str(p.get("versionName") or ""),
                    "version_code": p.get("versionCode"),
                    "build_version": str(p.get("buildVersion") or ""),
                    "version_id": str(v.get("versionId") or ""),
                    "package_id": str(p.get("packageId") or ""),
                    "state": v.get("state"),
                    "release_type": v.get("releaseType"),
                    "update_time": v.get("updateTime"),
                })
        # 版本号大的排前面；versionCode 缺失时退化为按 version_id 排
        rows.sort(key=lambda r: (int(r.get("version_code") or 0), r.get("version_id") or ""),
                  reverse=True)
        return rows

    @staticmethod
    def _check_harmony_file(sel: dict, pkg: str) -> str:
        path = sel.get('artifact_path')
        if not path or not os.path.isabs(path) or not os.path.isfile(path) or not path.lower().endswith('.app'):
            raise StoreError('鸿蒙 APP 文件不可用，请重新选择构建')
        expected = str(sel.get('sha256') or '').lower()
        digest = hashlib.sha256()
        with open(path, 'rb') as src:
            for chunk in iter(lambda: src.read(1024 * 1024), b''):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise StoreError('鸿蒙 APP 的 SHA-256 不一致，请重新选择构建')
        meta = read_harmony_meta(path)
        if (meta['package_name'] != pkg or sel.get('package_name', pkg) != pkg or
                meta['version_name'] != sel.get('version_name') or
                str(meta['version_code']) != str(sel.get('version_code'))):
            raise StoreError('鸿蒙 APP 包名或版本与选定构建不一致，已停止上传')
        return expected

    def harmony_plan(self, pkg, selected):
        """只读比对正式版本。版本号相同并不能证明文件相同。"""
        app_id = str(self._cred_for(pkg).get('app_id') or '')
        info = self._get('/api/publish/v3/app-info', {'appId': app_id}, pkg).get('appInfo') or {}
        state = info.get('releaseState')
        if state in (3, 4, 5, 12):
            raise StoreError('华为鸿蒙已有审核中或待上架版本，不能重复提交或覆盖草稿')
        if state not in (0, 1, 7, 8, 11, 13):
            raise StoreError('华为当前版本状态无法确认，请先在开发者后台核对')
        rows = [r for r in self.list_harmony_versions(pkg) if r['release_type'] == 1]
        active = [r for r in rows if r['state'] in (3, 4, 5, 12)]
        if active:
            raise StoreError('存在审核中或待上架的鸿蒙正式版本，请勿重复操作')
        codes = [r['version_code'] for r in rows if r['state'] == 0]
        codes.append(info.get('onShelfVersionCode'))
        if state == 0:
            codes.append(info.get('versionCode'))
        try:
            live_code = max(int(c or 0) for c in codes)
            selected_code = int(selected['version_code'])
        except (ValueError, KeyError, TypeError):
            raise StoreError('无法确认鸿蒙构建号，请刷新后重试')
        if selected_code < live_code:
            raise StoreError(f'所选鸿蒙构建号 {selected_code} 低于线上 {live_code}，已拦截')
        version_id = str(info.get('versionId') or '')
        drafts = [r for r in rows if r['state'] == 7]
        if len(drafts) > 1 or (drafts and (state != 7 or not version_id or drafts[0]['version_id'] != version_id)):
            raise StoreError('华为草稿与版本列表不一致，请刷新核对后重试')
        draft = drafts[0] if drafts else {}
        if state == 7 and info.get('versionCode') and (not draft.get('package_id') or
                str(draft.get('version_code')) != str(info['versionCode']) or
                draft.get('version_name') != info.get('versionNumber')):
            raise StoreError('华为草稿正在变化或未同步，无法安全确认软件包')
        package_id = draft.get('package_id', '')
        same = bool(package_id and str(draft['version_code']) == str(selected_code)
                    and draft['version_name'] == selected.get('version_name'))
        with _draft_lock:
            digest = _verified_drafts.get((app_id, pkg, version_id, package_id))
        mode = 'upload'
        if same:
            mode = 'reuse' if digest and digest == selected.get('sha256') else 'choose'
        return dict(mode=mode, version_id=version_id, package_id=package_id, state=state,
                    version_name=draft.get('version_name', ''), version_code=draft.get('version_code'),
                    live_code=live_code, updated=str(info.get('updateTime') or ''))

    def _confirm_plan(self, pkg, selected, metadata):
        plan = self.harmony_plan(pkg, selected)
        if plan != metadata.get('harmony_plan'):
            raise StoreError('华为草稿或版本状态已变化，请重新核对并确认')
        action = metadata.get('harmony_action')
        if action not in ('upload', 'reuse') or plan['mode'] not in ('choose', action):
            raise StoreError('请明确选择沿用华为草稿或上传所选鸿蒙包')
        return plan

    def _upload_harmony(self, app_id, pkg, path, digest, metadata):
        """上传到 AGC 下发的 OBS URL，再用本次返回的 objectId 绑定正式版本。

        OBS 的签名 URL 是一次性的，且 objectId 与本次上传绑定，
        所以连接失败时必须「重新申请地址 + 重开文件从 0 传」，不能直接重发同一个 URL。
        """
        import requests
        step = metadata.get('_step_cb')
        filename = os.path.basename(path)
        length = os.path.getsize(path)
        info = None
        # 仅当「连接/传输中断、文件未完整送达」时重来一次；拿到任何 HTTP 响应都不重试，
        # 因为此时 OBS 可能已收下文件，重传会浪费带宽且可能覆盖 objectId 关联。
        for attempt in range(1, 4):
            if step:
                step('获取鸿蒙 APP 上传地址…' if attempt == 1
                     else f'上传中断，重新申请地址后第 {attempt} 次重试…')
            response = self._get('/api/publish/v2/upload-url/for-obs', {
                'appId': app_id, 'fileName': filename, 'contentLength': length,
                'releaseType': 1, 'sha256': digest,
            }, pkg)
            candidate = response.get('urlInfo') or {}
            url = candidate.get('url') or ''
            try:
                target = urllib.parse.urlsplit(url)
                valid = (target.scheme == 'https' and target.username is None
                         and target.port in (None, 443) and not target.fragment
                         and not any(ch.isspace() or ch in '\\%' for ch in target.netloc)
                         and (target.hostname or '').endswith(('.myhuaweicloud.com', '.myhuaweicloud.cn')))
            except (ValueError, TypeError, AttributeError):
                valid = False
            if not valid:
                raise StoreError('华为 OBS 上传地址未通过安全校验，文件未上传')
            if (candidate.get('method') != 'PUT' or not candidate.get('objectId')
                    or not isinstance(candidate.get('headers'), dict)):
                raise StoreError('华为 OBS 上传参数不完整或请求方式不支持，文件未上传')
            headers = requests.structures.CaseInsensitiveDict(candidate['headers'])
            if 'Host' in headers and str(headers['Host']).lower() not in (target.hostname, target.netloc.lower()):
                raise StoreError('华为 OBS 上传地址与签名 Host 不一致，文件未上传')
            headers.setdefault('Content-Type', 'application/octet-stream')
            headers['Content-Length'] = str(length)
            if step:
                step('上传鸿蒙 APP…')
            # OBS 使用自己的签名头，绝不发送 Connect API 的 OAuth 头，也不允许重定向。
            try:
                with ProgressFile(path, length, metadata.get('_progress_cb')) as stream:
                    result = requests.put(url, headers=headers, data=stream,
                                          timeout=(_CONNECT_TIMEOUT, 300), allow_redirects=False)
                    if result.status_code != 200 or stream.tell() != length:
                        raise StoreError(f'鸿蒙 APP 上传未完成（HTTP {result.status_code}），未绑定草稿')
            except StoreError:
                raise
            except requests.RequestException as exc:
                if not _connection_failed(exc) or attempt == 3:
                    raise StoreError(f'鸿蒙 APP 上传异常（{type(exc).__name__}），未绑定草稿') from None
                time.sleep(0.8 * (2 ** (attempt - 1)))
                continue
            info = candidate
            break
        if info is None:
            raise StoreError('鸿蒙 APP 上传未完成，未绑定草稿')
        if step:
            step('已上传文件，绑定前再次检查华为草稿…')
        self._confirm_plan(pkg, metadata['harmony_version'], metadata)
        if step:
            step('将鸿蒙 APP 绑定到正式发布草稿…')
        bound = self._put('/api/publish/v3/app-package-info', pkg,
                          query={'appId': app_id, 'releaseType': 1, 'releasePhase': 0},
                          body={'fileName': filename, 'objectId': info['objectId']})
        package_id = str(bound.get('packageId') or '').strip()
        if not package_id:
            raise StoreError('华为未返回绑定后的 packageId，未提交审核，请核对草稿')
        return package_id

    def _wait_harmony_compile(self, app_id, pkg, package_id, step):
        import requests
        pending = (204144719, 204144727)
        failures = checks = 0
        deadline = time.monotonic() + 600
        while checks < 31 and time.monotonic() < deadline:
            if step:
                step(f'等待鸿蒙软件包解析（{checks + 1}/31）…')
            try:
                data = self._get(_COMPILE_PATH, {'appId': app_id, 'pkgIds': package_id},
                                 pkg, pending_codes=pending)
            except requests.exceptions.SSLError:
                raise
            except (requests.Timeout, requests.ConnectionError) as exc:
                failures += 1
                if failures >= 3 or time.monotonic() >= deadline:
                    raise StoreError(f'鸿蒙解析状态查询中断：连续 {failures} 次网络异常，软件包已绑定，解析结果未确认，未提审') from exc
                if step:
                    step(f'解析状态查询网络异常（{failures}/3），10 秒后继续查询同一软件包，不重新上传')
                time.sleep(10)
                continue
            failures = 0
            checks += 1
            if data['ret']['code'] not in pending:
                states = [s for s in data.get('pkgStateList') or [] if str(s.get('pkgId')) == package_id]
                if len(states) != 1:
                    raise StoreError('华为未返回目标鸿蒙软件包的唯一编译状态，未提审')
                status = states[0].get('successStatus')
                if type(status) is int and status == 0:
                    return
                if type(status) is not int or status != 1:
                    raise StoreError(f"华为鸿蒙软件包解析失败或状态未知：{states[0].get('errorCode', status)}，未提审")
            if checks < 31 and time.monotonic() < deadline:
                time.sleep(10)
        raise StoreError('鸿蒙解析等待结束：软件包已绑定，解析结果未确认，未提审')

    def _publish_harmony(self, release: Release, cred: dict, pkg: str,
                         dry_run: bool = False) -> SubmitResult:
        """HarmonyOS 发布：上传新 APP 并核对草稿，或提交已有的 AGC 版本。

        注意：AGC 的 app-submit 提交的是该应用当前配置的版本，接口没有「指定 packageId」
        参数；因此这里会先用 app-info 核对当前版本与所选版本是否一致，不一致直接报错，
        避免把别的版本送审。
        """
        app_id = str(cred.get("app_id") or "")
        if not app_id:
            raise StoreError(f"华为凭证 apps[{pkg}] 缺少 app_id（HarmonyOS 发布必填）")
        sel = (release.metadata or {}).get("harmony_version") or {}
        sel_name = str(sel.get("version_name") or "")
        sel_code = sel.get("version_code")
        scb = (release.metadata or {}).get("_step_cb")
        if not sel_name and sel_code in (None, ""):
            raise StoreError("华为 Harmony 发布前请先在下拉里选择要提交的构建版本")

        upload = 'artifact_path' in sel or 'sha256' in sel
        if upload:
            if cred.get('app_kind') != 'harmony':
                raise StoreError('上传鸿蒙 APP 必须配置鸿蒙应用凭证')
            digest = self._check_harmony_file(sel, pkg)
        if dry_run:
            return SubmitResult(self.platform, True,
                                f"华为 Harmony: dry-run 通过（待提交 {sel_name or sel_code}）",
                                state=AuditState.DRAFT)

        draft_only = release.metadata.get('harmony_draft_only') is True
        package_id = str(sel.get('package_id') or '')
        if upload:
            plan = self._confirm_plan(pkg, sel, release.metadata)
            if release.metadata['harmony_action'] == 'reuse':
                package_id = plan['package_id']
                if scb: scb('沿用华为当前草稿，不上传文件')
            else:
                try:
                    package_id = self._upload_harmony(app_id, pkg, sel['artifact_path'], digest, release.metadata)
                    if scb: scb(f'已绑定华为草稿，尚未提审（packageId={package_id}）')
                    self._wait_harmony_compile(app_id, pkg, package_id, scb)
                except TaskKilledError:
                    raise
                except Exception as exc:
                    raise StoreError(f'鸿蒙未提审：{exc}。重试前请先核对华为草稿，避免重复上传') from exc
        if scb: scb("核对 AGC 当前版本…")
        info = self._get("/api/publish/v3/app-info", {"appId": app_id}, pkg)
        ai = info.get("appInfo") or {}
        cur_name = str(ai.get("versionNumber") or "")
        cur_code = ai.get("versionCode")
        if (sel_name and sel_name != cur_name) or \
           (sel_code not in (None, "") and str(sel_code) != str(cur_code)):
            raise StoreError(
                f"所选版本与 AGC 当前待发布版本不一致（所选 {sel_name or '?'}/{sel_code if sel_code is not None else '?'}，"
                f"AGC 当前 {cur_name or '?'}/{cur_code if cur_code is not None else '?'}）。"
                "app-submit 只能提交 AGC 当前版本，请先在软件包管理里把该版本设为当前版本，或选择与之匹配的版本")

        version_id = str(sel.get('version_id') or '')
        if upload or package_id:
            current_id = str(ai.get('versionId') or '')
            if (not upload and version_id != current_id) or (upload and release.metadata['harmony_action'] == 'reuse' and plan['version_id'] != current_id):
                raise StoreError('当前草稿已改变，请重新选择')
            version_id = current_id
            rows = [row for row in self.list_harmony_versions(pkg) if row['version_id'] == version_id]
            if (not version_id or ai.get('releaseState') != 7 or len(rows) != 1 or
                    rows[0]['state'] != 7 or rows[0]['release_type'] != 1 or
                    rows[0]['package_id'] != package_id or rows[0]['version_name'] != sel_name or
                    str(rows[0]['version_code']) != str(sel_code)):
                raise StoreError('华为正式草稿与所选鸿蒙软件包 ID 或版本不一致，未提审，请核对草稿')
        if upload and release.metadata['harmony_action'] == 'upload':
            with _draft_lock:
                _verified_drafts[(app_id, pkg, version_id, package_id)] = digest
        if draft_only:
            text = '已保存鸿蒙软件包至华为草稿' if release.metadata.get('harmony_action') == 'upload' else '已沿用华为现有草稿，未重新上传'
            return SubmitResult(self.platform, True, f'{text}：{cur_name}（{cur_code}），未提交审核',
                                remote_reference=version_id, state=AuditState.DRAFT)

        body: Dict[str, Any] = {"releaseType": 1, "releasePhase": 0}
        online_time = (release.metadata or {}).get("online_time")
        if online_time:
            # 定时发布：前端传的是本地时间（yyyy-MM-ddTHH:mm），转成华为要求的 UTC 格式
            body["releaseTime"] = self._to_utc(online_time)
        if scb: scb(f"提交发布 {sel_name or cur_name}…")
        try:
            self._post("/api/publish/v3/app-submit", pkg, query={"appId": app_id},
                       body=body, extra_headers={"appId": app_id})
        except TaskKilledError:
            raise
        except Exception as exc:
            raise StoreError(f'鸿蒙草稿已核对，送审未确认成功：{exc}。请先查询审核状态，不要重复上传') from exc
        if scb: scb("已提交审核")
        return SubmitResult(
            self.platform, True,
            f"华为 Harmony: 已提交 {sel_name or cur_name}（versionCode {sel_code if sel_code is not None else cur_code}）审核",
            remote_reference=version_id,
            state=AuditState.SUBMITTED,
            raw={"app_id": app_id, "submitted": body},
        )

    @staticmethod
    def _to_utc(text: str) -> str:
        """本地时间字符串 -> 华为要求的 yyyy-MM-ddTHH:mm:ss+0800（解析失败原样返回）。"""
        from datetime import datetime, timedelta, timezone
        t = str(text or "").strip().replace("T", " ")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(t, fmt).replace(tzinfo=timezone(timedelta(hours=8)))
                return dt.strftime("%Y-%m-%dT%H:%M:%S+0800")
            except ValueError:
                continue
        return str(text or "")

    # ---------- 发布 ----------
    def publish(self, release: Release, dry_run: bool = False) -> SubmitResult:
        """华为发布：Android APK 上传提审 / Harmony 新包或已有草稿，可同时选择。"""
        md = release.metadata or {}
        # 只有显式选了 AGC 构建版本才走 Harmony 提审
        # （Harmony 应用信息在 catalog 的 huawei_harmony_package，包名与 Android 不同）
        harmony_pkg = str(md.get("harmony_package") or "").strip() if md.get("harmony_version") else ""
        do_harmony = bool(harmony_pkg)
        do_android = bool(release.apk_path)
        if md.get('harmony_draft_only') and (do_android or not do_harmony or not md['harmony_version'].get('artifact_path')):
            raise StoreError('仅保存草稿必须单独选择鸿蒙 APP')
        if do_android:
            try:
                do_android = self._cred_for(release.package_name).get("app_kind", "android") != "harmony"
            except StoreError:
                # 凭证缺失时仍走 Android 分支，由 _publish_android 抛出具体错误
                do_android = True

        if do_android and do_harmony:
            parts: List[str] = []
            errs: List[str] = []
            for label, call in (
                ("Android 包", lambda: self._publish_android(release, dry_run=dry_run)),
                ("Harmony", lambda: self._publish_harmony(
                    release, self._cred_for(harmony_pkg), harmony_pkg, dry_run=dry_run)),
            ):
                try:
                    parts.append(call().message)
                except StoreError as e:
                    errs.append(f"{label}: {e}")
            if errs:
                raise StoreError("；".join(errs) +
                                 ("（另一部分已提交成功，请勿重复提交）" if parts else ""))
            return SubmitResult(self.platform, True, "；".join(parts), state=AuditState.SUBMITTED)
        if do_harmony:
            return self._publish_harmony(release, self._cred_for(harmony_pkg), harmony_pkg,
                                         dry_run=dry_run)
        if do_android:
            return self._publish_android(release, dry_run=dry_run)
        raise StoreError("华为发布需要 APK 包或 Harmony 构建版本（至少提供一项）")

    def _publish_android(self, release: Release, dry_run: bool = False) -> SubmitResult:
        scb = (release.metadata or {}).get("_step_cb")
        cred = self._cred_for(release.package_name)
        if dry_run:
            # dry-run 本地校验：凭证字段齐全 + 安装包存在（与其他国内平台一致）
            if not cred.get("client_id") or not cred.get("client_secret"):
                raise StoreError("华为 dry-run：缺少 client_id/client_secret")
            if not release.apk_path or not os.path.isfile(release.apk_path):
                raise StoreError(f"华为 dry-run：APK 不存在: {release.apk_path or '(未提供)'}")
            return SubmitResult(self.platform, True, "华为: dry-run 通过", state=AuditState.DRAFT)

        pkg = release.package_name
        apk = release.apk_path
        if not apk or not os.path.isfile(apk):
            raise StoreError(f"华为 APK 不存在: {apk}")

        if scb: scb("获取华为 appId…")
        # 1) appid-list -> appId
        d = self._get("/api/publish/v2/appid-list", {"packageName": pkg}, pkg)
        appids = d.get("appids") or []
        app_id = None
        for a in appids:
            if a.get("value"):
                app_id = a["value"]
                break
        if not app_id:
            raise StoreError(f"华为未找到 {pkg} 的 appId")

        if scb: scb("获取华为上传地址…")
        # 2) upload-url（GET 返回 uploadUrl+authCode）+ 3) multipart 直传（fields: authCode/fileCount/name/parseType + file）
        import requests
        file_size = os.path.getsize(apk)
        pc = (release.metadata or {}).get("_progress_cb")
        apk_name = apk_upload_name(apk)
        if scb and apk_name != os.path.basename(apk):
            scb(f'华为上传和绑定使用短文件名：{apk_name}')
        # 上传自动重试：仅连接中断/超时重试（每次重取上传地址+authCode、重开文件从 0 重传）；
        # 拿到任何 HTTP 响应（成功或业务报错）都不重试，与荣耀/应用宝/OPPO 的重连策略一致。
        r_up = None
        last_err = None
        for attempt in range(1, 4):
            up = self._get(
                "/api/publish/v2/upload-url",
                {"appId": app_id, "releaseType": 1, "suffix": "apk"},
                pkg,
            )
            upload_url = up.get("uploadUrl") or ""
            auth_code = up.get("authCode") or ""
            if not upload_url:
                raise StoreError(f"华为未返回上传地址: {up}")
            if scb: scb("上传 APK 到华为…")
            try:
                if pc:
                    f = open(apk, "rb")
                    try:
                        fields = [
                            ("authCode", auth_code),
                            ("fileCount", "1"),
                            ("name", apk_name),
                            ("parseType", "0"),
                        ]
                        # 有进度回调时用 Monitor 流式
                        body = make_multipart_monitor(fields + [("file", (apk_name, f, "application/octet-stream"))], file_size, pc)
                        r_up = requests.post(upload_url, data=body, headers={"Content-Type": body.content_type}, timeout=600)
                    finally:
                        f.close()
                else:
                    with open(apk, "rb") as f:
                        r_up = requests.post(upload_url, data={"authCode": auth_code, "fileCount": "1", "name": apk_name, "parseType": "0"}, files={"file": (apk_name, f)}, timeout=600)
                break
            except (requests.ConnectionError, requests.Timeout) as e:
                last_err = e
                if attempt < 3:
                    if scb:
                        scb(f"上传中断（{type(e).__name__}），{2 ** attempt} 秒后第 {attempt + 1} 次重试…")
                    time.sleep(2 ** attempt)
        if r_up is None:
            raise StoreError(f"华为文件上传网络错误（已自动重试 3 次）: {last_err}")
        up_json = {}
        try:
            up_json = r_up.json()
        except Exception:
            raise StoreError(f"华为上传返回非JSON: {r_up.status_code} {r_up.text[:200]}")
        file_rsp = (up_json.get("result") or {}).get("UploadFileRsp") or {}
        if file_rsp.get("ifSuccess") != 1 and up_json.get("result", {}).get("resultCode") != "0":
            raise StoreError(f"华为上传失败: {r_up.text[:300]}")
        file_list = file_rsp.get("fileInfoList") or []
        if not file_list:
            raise StoreError(f"华为上传未返回文件信息: {r_up.text[:300]}")
        file_dest_url = file_list[0].get("fileDestUlr") or file_list[0].get("fileDestUrl") or ""
        if not file_dest_url:
            raise StoreError(f"华为上传缺 fileDestUrl: {r_up.text[:300]}")

        # 4) 绑定文件到版本（PUT app-file-info, fileType=5 APK）
        if scb: scb("绑定 APK 文件到版本…")
        self._put("/api/publish/v2/app-file-info", pkg, query={"appId": app_id, "releaseType": 1}, body={
            "fileType": 5,
            "files": [{"fileName": apk_name, "fileDestUrl": file_dest_url}],
        })

        # 5) 更新更新说明（可选）
        if release.release_notes:
            self._put("/api/publish/v2/app-info", pkg, query={"appId": app_id, "releaseType": 1}, body={"newFeatures": release.release_notes})

        # 6) 提交发布（支持定时）+ 解析中轮询
        if scb: scb("提交发布到华为 AppGallery…")
        meta = release.metadata or {}
        submit_query = {"appId": app_id, "releaseType": 1}
        ot = meta.get("online_time")
        if ot:
            import datetime as _dt
            try:
                ot_int = int(ot)
            except (ValueError, TypeError):
                try:
                    dt = _dt.datetime.strptime(str(ot).replace("T", " ")[:16], "%Y-%m-%d %H:%M")
                    ot_int = int(dt.timestamp() * 1000)
                except (ValueError, TypeError):
                    raise StoreError(f"online_time 格式错误: {ot!r}")
            # 华为 releaseTime 要求北京时间(+0800)，显式指定 UTC+8 时区，不依赖本地时区
            _tz8 = _dt.timezone(_dt.timedelta(hours=8))
            submit_query["releaseTime"] = _dt.datetime.fromtimestamp(ot_int / 1000, tz=_tz8).strftime(
                "%Y-%m-%dT%H:%M:%S+0800"
            )
        payload = self._submit_with_retry("/api/publish/v2/app-submit", pkg, query=submit_query)
        return SubmitResult(
            self.platform,
            True,
            f"华为: {payload.get('ret', {}).get('msg', '提交成功')}",
            remote_reference=str(file_dest_url),
            state=AuditState.SUBMITTED,
            raw=payload,
        )

    # ---------- 立即上线 ----------
    def release_now(self, package_name: str) -> dict:
        """审核通过但未到定时上架时间(releaseState=3 待上架)的版本改为立即上架。

        使用华为「更新版本上架时间」接口：
        PUT /api/publish/v2/on-shelf-time
          changeType=2  指定时间上架改为审核通过立即上架
          changeType=3  变更定时上架时间（releaseTime 必填）
        releaseType 目前仅支持 1=全网。

        HarmonyOS 应用也走同一个 v2 接口（该接口在「AppGallery Connect（HarmonyOS 5
        及以上）> Publishing API参考」里同样登记，AGC 只为 Harmony 提供了这一条
        「改上架时间」的接口，没有 v3 版本）；区别只是 appId 要取 Harmony 应用自己的
        ID（凭证里的 app_id），不能用 Android 的 v2 appid-list 去反查。
        """
        pkg = package_name
        cred = self._cred_for(pkg)
        is_harmony = cred.get("app_kind", "android") == "harmony"

        if is_harmony:
            app_id = str(cred.get("app_id") or "").strip()
            if not app_id:
                raise StoreError(f"华为凭证 apps[{pkg}] 缺少 app_id（HarmonyOS 立即上架必填）")
        else:
            d = self._get("/api/publish/v2/appid-list", {"packageName": pkg}, pkg)
            appids = d.get("appids") or []
            app_id = None
            for a in appids:
                if a.get("value"):
                    app_id = a["value"]
                    break
            if not app_id:
                raise StoreError(f"华为未找到 {pkg} 的 appId")

        import datetime as _dt
        # releaseTime 用北京时间(+0800)，显式指定时区，不依赖本地时区
        _tz8 = _dt.timezone(_dt.timedelta(hours=8))
        body = {
            "changeType": 2,  # 指定时间上架 → 审核通过立即上架
            # releaseTime 标记必选但 changeType=2 时以官方说明"changeType为3时有效"为准，
            # 这里传当前时间占位，避免部分网关强校验缺参
            "releaseTime": _dt.datetime.now(tz=_tz8).strftime("%Y-%m-%dT%H:%M:%S+0800"),
            "releaseType": 1,  # 全网（目前仅支持全网）
        }
        self._put("/api/publish/v2/on-shelf-time", pkg, query={"appId": app_id}, body=body)
        return {
            "app_id": app_id,
            "changeType": 2,
            "message": "已请求改为审核通过立即上架（原定时时间作废）",
        }
