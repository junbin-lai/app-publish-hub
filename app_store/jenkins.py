"""Read-only Jenkins artifact access. Never accept a URL or path from the client."""

import hashlib
import zipfile
import json
import os
import re
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

from .base import StoreError


_CONFIG = Path(__file__).resolve().parents[1] / 'config' / 'jenkins.json'
_KINDS = ('apk', 'aab', 'app')
_MAX_SIZE = 2 * 1024 ** 3
_MAX_JSON = 4 * 1024 ** 2
_SLOTS = threading.BoundedSemaphore(3)
_PREVIEWS = threading.BoundedSemaphore(3)


def _safe_path(value):
    # Accept literal Jenkins relative paths only, not pre-encoded URLs.
    return (isinstance(value, str) and 0 < len(value) <= 2048
            and not re.search(r'[\x00-\x1f\x7f\\%:?#]', value)
            and all(part not in ('', '.', '..') and part == part.strip()
                    for part in value.split('/')))


def _config(app_id):
    try:
        path = Path(os.environ.get('APPSTORE_JENKINS_CONFIG') or _CONFIG)
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if data.get('enabled', True) is not True:
            raise StoreError('Jenkins 未启用，请使用本地上传')
        base = data['base_url'].strip().rstrip('/')
        url = urlsplit(base)
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
                or url.query or url.fragment or re.search(r'[\s\\%?#]', base)
                or (url.path and not _safe_path(url.path[1:])) or url.port == 0):
            raise ValueError
        auth = (data['username'].strip(), data['api_token'].strip())
        if not all(auth) or ':' in auth[0]:
            raise ValueError
        jobs = data['jobs'].get(app_id, {})
        allowed = {k: jobs[k] for k in _KINDS if k in jobs and _safe_path(jobs[k])}
        limit = max(1, min(100, int(data.get('build_limit', 20))))
        timeout = max(1, min(120, int(data.get('timeout', 30))))
        return base, auth, allowed, limit, timeout
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        raise StoreError('Jenkins 配置不可用，请检查服务端配置或使用本地上传') from None


def kinds(app_id: str) -> list[str]:
    try:
        return list(_config(app_id)[2])
    except StoreError:
        return []


@contextmanager
def _client(app_id, kind, preview=False):
    base, auth, jobs, limit, timeout = _config(app_id)
    if kind not in _KINDS or kind not in jobs:
        raise StoreError('当前应用未配置该类型的 Jenkins 构建')
    slots = _PREVIEWS if preview else _SLOTS
    if not slots.acquire(blocking=False):
        raise StoreError('Jenkins 请求较多，请稍后重试')
    try:
        job = jobs[kind]
        root = base + ''.join('/job/' + quote(part, safe='') for part in job.split('/'))
        with requests.Session() as session:
            session.trust_env = False  # no ambient proxies, netrc or browser cookies
            session.auth = auth
            session.headers['Accept-Encoding'] = 'identity'
            yield session, root, job, limit, timeout
    except requests.Timeout:
        raise StoreError('Jenkins 请求超时，请稍后重试') from None
    except (requests.RequestException, ValueError, OSError, RecursionError, OverflowError):
        raise StoreError('Jenkins 读取失败，请检查网络、归档或本地存储') from None
    finally:
        slots.release()


def _check_response(response, **kwargs):
    # Reject before requests prepares a redirected request or consumes its body.
    if response.status_code in (401, 403):
        raise StoreError('Jenkins 认证失败或无读取权限')
    if response.status_code != 200:
        raise StoreError(f'Jenkins 请求失败（HTTP {response.status_code}）')
    if 'html' in response.headers.get('Content-Type', '').lower():
        raise StoreError('Jenkins 返回了网页，请检查认证和归档权限')


def _chunks(session, url, timeout, maximum, seconds, params=None):
    deadline = time.monotonic() + seconds
    with session.get(url, params=params, stream=True, allow_redirects=False,
                     timeout=(min(10, timeout), timeout), hooks={'response': _check_response}) as r:
        length = r.headers.get('Content-Length')
        expected = int(length) if length is not None else None
        if expected is not None and not 0 <= expected <= maximum:
            raise StoreError('Jenkins 数据超过大小限制（单包上限 2 GB）')
        size = 0
        for chunk in r.iter_content(128 * 1024):
            size += len(chunk)
            if size > maximum:
                raise StoreError('Jenkins 数据超过大小限制（单包上限 2 GB）')
            if time.monotonic() > deadline:
                raise StoreError('Jenkins 读取超时')
            yield chunk
        if not size or (expected is not None and expected != size):
            raise StoreError('Jenkins 返回的文件为空或不完整')


def _artifacts(client, app_id, kind):
    session, root, job, limit, timeout = client
    # 混合流水线可能连续构建 iOS、调试版本或失败；按有效构建数截取。
    tree = 'builds[number,result,timestamp,artifacts[relativePath]]{0,100}'
    data = json.loads(b''.join(_chunks(session, root + '/api/json', timeout, _MAX_JSON,
                                       timeout, {'tree': tree})))
    if not isinstance(data, dict) or not isinstance(data.get('builds'), list):
        raise StoreError('Jenkins 未返回有效的构建列表')
    rows = []
    for build in data['builds'][:100]:
        if not isinstance(build, dict) or build.get('result') != 'SUCCESS':
            continue
        number, timestamp = build.get('number'), build.get('timestamp')
        if type(number) is not int or number <= 0 or type(timestamp) is not int or timestamp < 0:
            continue
        if not isinstance(build.get('artifacts'), list):
            continue
        for artifact in build['artifacts']:
            path = artifact.get('relativePath') if isinstance(artifact, dict) else None
            if not _safe_path(path) or not path.lower().endswith('.' + kind):
                continue
            key = json.dumps([app_id, kind, root, number, timestamp, path]).encode()
            row = {'id': hashlib.sha256(key).hexdigest(), 'number': number,
                   'timestamp': timestamp, 'file_name': path.rsplit('/', 1)[-1], 'job': job}
            rows.append((row, path))
    numbers = set(sorted({row['number'] for row, _ in rows}, reverse=True)[:limit])
    return sorted((pair for pair in rows if pair[0]['number'] in numbers),
                  key=lambda x: x[0]['number'], reverse=True)


class _RangeFile:
    """Seekable, bounded view of one artifact; only fetch the ZIP index and manifest."""
    def __init__(self, session, url, timeout):
        self.session, self.url, self.timeout = session, url, min(timeout, 6)
        self.position = self.start = 0
        self.buffer = b''
        self.size = None
        self.budget = 6 * 1024**2
        # Jenkins supports explicit offsets, but may ignore suffix-only ranges.
        self._fetch('bytes=0-0')
        self._fetch(f'bytes={max(0, self.size-65557)}-{self.size-1}')

    def _fetch(self, span):
        with self.session.get(self.url, headers={'Range': span}, stream=True,
                              timeout=self.timeout, allow_redirects=False) as response:
            match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''))
            if response.status_code != 206 or not match:
                raise ValueError('Range unavailable')
            start, end, size = map(int, match.groups())
            length = end - start + 1
            if not (0 <= start <= end < size <= _MAX_SIZE and length <= self.budget
                    and self.size in (None, size)):
                raise ValueError('Invalid range')
            self.budget -= length
            self.buffer = response.raw.read(length)
            if len(self.buffer) != length:
                raise ValueError('Incomplete range')
            self.start, self.size = start, size

    def seekable(self):
        return True

    def seek(self, offset, whence=0):
        self.position = (0, self.position, self.size)[whence] + offset
        if self.position < 0:
            raise OSError('Negative position')
        return self.position

    def tell(self):
        return self.position

    def read(self, n=-1):
        pos = self.position
        end = self.size if n < 0 else min(self.size, pos + n)
        if end <= pos:
            return b''
        if pos < self.start or end > self.start + len(self.buffer):
            if end - pos > self.budget:
                raise ValueError('Range budget exceeded')
            self._fetch(f'bytes={pos}-{min(self.size, max(end, pos+65536))-1}')
        if pos < self.start or end > self.start + len(self.buffer):
            raise ValueError('Mismatched range')
        self.position = end
        return self.buffer[pos-self.start:end-self.start]


def _preview(client, row, path, kind):
    session, root, _, _, timeout = client
    url = f"{root}/{row['number']}/artifact/{quote(path, safe='/')}"
    name = {'apk': 'AndroidManifest.xml', 'aab': 'base/manifest/AndroidManifest.xml', 'app': 'pack.info'}[kind]
    with zipfile.ZipFile(_RangeFile(session, url, timeout)) as archive:
        if archive.getinfo(name).file_size > 2 * 1024**2:
            raise ValueError('Manifest too large')
        data = archive.read(name)
    if kind == 'app':
        version = json.loads(data.decode('utf-8-sig'))['summary']['app']['version']
        return str(version['name']), int(version['code'])
    if kind == 'aab':
        from .apk_meta import parse_aab_manifest
        meta = parse_aab_manifest(data)
        return meta['version_name'], int(meta['version_code'])
    from loguru import logger
    logger.disable('androguard')
    from androguard.core.axml import AXMLPrinter
    manifest = AXMLPrinter(data).get_xml_obj()
    prefix = '{http://schemas.android.com/apk/res/android}'
    return manifest.get(prefix+'versionName', ''), int(manifest.get(prefix+'versionCode'), 0)


_versions = {}
_versions_lock = threading.Lock()


def list_builds(app_id: str, kind: str, preview_ids=()) -> list[dict]:
    with _client(app_id, kind, preview=bool(preview_ids)) as client:
        pairs = _artifacts(client, app_id, kind)
        for row, path in pairs:
            key = row['id']
            with _versions_lock:
                version = _versions.get(key)
            if version is None and key in preview_ids[:5]:
                try:
                    version = _preview(client, row, path, kind)
                except Exception:
                    # A missing preview must never prevent selection or full validation.
                    continue
                with _versions_lock:
                    if len(_versions) >= 1024:
                        _versions.pop(next(iter(_versions)))
                    _versions[key] = version
            if version:
                row.update(version_name=version[0], version_code=version[1])
        return [row for row, _ in pairs]


def download(app_id: str, kind: str, artifact_id: str, destination) -> dict:
    if not isinstance(artifact_id, str) or not re.fullmatch('[0-9a-f]{64}', artifact_id):
        raise StoreError('无效的 Jenkins 构建标识')
    with _client(app_id, kind) as client:
        session, root, _, _, timeout = client
        # Re-resolve against current success records, never trust browser-supplied paths.
        for row, path in _artifacts(client, app_id, kind):
            if row['id'] != artifact_id:
                continue
            url = f"{root}/{row['number']}/artifact/{quote(path, safe='/')}"
            flags = os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
            with os.fdopen(os.open(destination, flags), 'wb') as out:
                info = os.fstat(out.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_nlink != 1:
                    raise StoreError('Jenkins 下载目标必须是临时空文件')
                try:
                    for chunk in _chunks(session, url, timeout, _MAX_SIZE, 1800):
                        out.write(chunk)
                    out.flush()
                except Exception:
                    out.truncate(0)
                    raise
            return row
        raise StoreError('Jenkins 构建已失效，请刷新后重新选择')
