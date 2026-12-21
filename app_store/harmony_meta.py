"""Read release .app metadata without extracting files by archive-controlled paths."""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import tempfile
import zipfile
import zlib

from .base import StoreError


def _archive(stream):
    # Bound central-directory allocation before ZipFile builds its in-memory index.
    stream.seek(0, os.SEEK_END)
    end = stream.tell()
    stream.seek(max(0, end - 65557))
    tail = stream.read()
    record = tail.rfind(b'PK\x05\x06')
    if record < 0 or record + 22 > len(tail):
        raise StoreError('鸿蒙安装包 ZIP 结构无效')
    count, size = struct.unpack_from('<HI', tail, record + 10)
    if count > 50000 or size > 16 * 1024 * 1024 or tail[record-20:record-16] == b'PK\x06\x07':
        raise StoreError('鸿蒙安装包目录过大或使用了暂不支持的 ZIP64')
    return zipfile.ZipFile(stream)


def _manifest(archive, filename):
    entries = [e for e in archive.infolist() if e.filename == filename]
    if len(entries) != 1 or entries[0].file_size > 2 * 1024 * 1024:
        raise StoreError(f'鸿蒙安装包缺少 {filename}、内容重复或过大')
    return json.loads(archive.read(entries[0]).decode('utf-8-sig'))


def read_harmony_meta(path):
    """核对外层签名块结构和 HAP 的发布元数据；证书信任及签名有效性由 AGC 验证。"""
    try:
        with open(path, 'rb') as source, _archive(source) as app:
            source.seek(app.start_dir - 32)
            count, size, magic, _ = struct.unpack('<IQ16sI', source.read(32))
            if magic not in (b'<hap sign block>', b'HAP Sig Block 42') or not count or not 32 + 12 * count < size <= app.start_dir:
                raise StoreError('鸿蒙 APP 缺少有效签名块，请选择正式签名的 .app 文件')
            summary = _manifest(app, 'pack.info')['summary']['app']
            name = summary['bundleName']
            version = summary['version']['name']
            code = summary['version']['code']
            if not (isinstance(name, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,127}', name)
                    and isinstance(version, str) and version.strip() and version.isprintable()
                    and type(code) is int and code > 0):
                raise StoreError('鸿蒙 APP 包名或版本信息无效')
            modules = [entry for entry in app.infolist() if entry.filename.lower().endswith('.hap')]
            if not modules or len(modules) > 128 or sum(e.file_size for e in modules) > 4 * 1024**3:
                raise StoreError('鸿蒙 APP 缺少 HAP 模块或模块总量过大')
            for entry in modules:
                with tempfile.TemporaryFile() as tmp, app.open(entry) as module:
                    shutil.copyfileobj(module, tmp, length=1024 * 1024)
                    with _archive(tmp) as hap:
                        info = _manifest(hap, 'module.json')['app']
                        if info.get('debug') is not False or info.get('buildMode') != 'release':
                            raise StoreError('鸿蒙 HAP 不是可确认的 Release 包，禁止提交')
                        if (info['bundleName'], info['versionName'], info['versionCode']) != (name, version, code):
                            raise StoreError('鸿蒙 APP 与 HAP 模块的包名或版本不一致')
            return {'package_name': name, 'version_name': version, 'version_code': code}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            zipfile.BadZipFile, EOFError, zlib.error, struct.error) as exc:
        if isinstance(exc, StoreError):
            raise
        raise StoreError('无法解析鸿蒙 APP，请检查是否为完整的已签名 Release 安装包') from exc
