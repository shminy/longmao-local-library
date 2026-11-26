# -*- coding: utf-8 -*-
"""FE-007 模型权重下载脚本（独立运行，不 import 本体，不污染本体包体）。

v2（2026-11-26）：URL 全部改为「实测可达」的 hf-mirror GET+Range 端点。
  - 实测：HEAD / ?download=true 会被镜像站 503；裸 GET+Range 正常返回 206。
  - YAMNet: litert-community/MediaPipe-AudioClassifier-YAMNet/yamnet.tflite = 3.94MB
  - CLAP:   Xenova/clap-htsat-unfused/onnx/audio_model_quantized.onnx = 32.7MB
            （文本塔 120MB 不下载；候选标签文本向量走预计算小文件方案）

用法：
    python download_models.py --dry-run     # 只列 URL，不联网
    python download_models.py               # 下载 + 校验 + 断点续传
    python download_models.py --plugins-dir DIR
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = (os.path.dirname(os.path.abspath(sys.executable))
           if getattr(sys, 'frozen', False) else BASE)
DATA_DIR = os.environ.get('KB_DATA_DIR') or os.path.join(APP_DIR, 'data')
DEFAULT_PLUGINS_DIR = os.path.join(DATA_DIR, 'plugins')
HF = 'https://hf-mirror.com'

UA = {'User-Agent': 'Mozilla/5.0'}

# 每个 target 含多个文件。sha256 为空则退化为大小校验。
TARGETS = [
    {
        'id': 'yamnet-tagger',
        'files': [
            {
                'rel': 'models/yamnet.tflite',
                'url': HF + '/litert-community/MediaPipe-AudioClassifier-YAMNet/resolve/main/yamnet.tflite',
                'min_bytes': 4_000_000,
                'sha256': '4d8b4a53282dc83ef04e3e7dbc4fbc98082e34e44ed798e16c3a0cdd4c584faf',
            },
            {
                'rel': 'models/yamnet_label_list.txt',
                'url': HF + '/litert-community/MediaPipe-AudioClassifier-YAMNet/resolve/main/yamnet_label_list.txt',
                'min_bytes': 5000,
                'sha256': '',
            },
        ],
    },
    {
        'id': 'clap-tagger',
        'files': [
            {
                # 保存名与 manifest 的 model 字段一致；内容来自 Xenova 量化音频塔。
                'rel': 'models/clap_int8.onnx',
                'url': HF + '/Xenova/clap-htsat-unfused/resolve/main/onnx/audio_model_quantized.onnx',
                'min_bytes': 30_000_000,
                'sha256': '',
            },
            {
                'rel': 'models/tokenizer.json',
                'url': HF + '/Xenova/clap-htsat-unfused/resolve/main/tokenizer.json',
                'min_bytes': 1000,
                'sha256': '',
            },
            {
                'rel': 'models/config.json',
                'url': HF + '/Xenova/clap-htsat-unfused/resolve/main/config.json',
                'min_bytes': 100,
                'sha256': '',
            },
            {
                'rel': 'models/preprocessor_config.json',
                'url': HF + '/Xenova/clap-htsat-unfused/resolve/main/preprocessor_config.json',
                'min_bytes': 100,
                'sha256': '',
            },
        ],
    },
]


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _valid(path, min_bytes, expected_sha):
    if not os.path.isfile(path) or os.path.getsize(path) < min_bytes:
        return False
    if expected_sha:
        try:
            return _sha256_file(path).lower() == expected_sha.lower()
        except OSError:
            return False
    return True


def _fetch(url, dest, min_bytes, expected_sha, timeout):
    """GET 流式下载到 .part，校验后 os.replace 落盘；支持 Range 断点续传。"""
    part = dest + '.part'
    offset = os.path.getsize(part) if os.path.isfile(part) else 0
    headers = dict(UA)
    if offset > 0:
        headers['Range'] = 'bytes=%d-' % offset
    req = urllib.request.Request(url, headers=headers, method='GET')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, \
                open(part, 'ab' if offset else 'wb') as f:
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
    except Exception:
        return False  # 保留 .part 供续传
    if not _valid(part, min_bytes, expected_sha):
        try:
            os.remove(part)
        except OSError:
            pass
        return False
    try:
        os.replace(part, dest)
    except OSError:
        return False
    return True


def _dry_run():
    print('FE-007 模型候选 URL（v2 实测可达，--dry-run 不联网）')
    for t in TARGETS:
        print('')
        print('[%s]' % t['id'])
        for f in t['files']:
            print('  %-34s %s' % (f['rel'], f['url']))
            print('  %-34s min=%d bytes sha256=%s' %
                  ('', f['min_bytes'], f['sha256'] or '(大小校验)'))
    return 0


def main():
    ap = argparse.ArgumentParser(description='FE-007 模型权重下载（hf-mirror GET+Range）')
    ap.add_argument('--dry-run', action='store_true', help='只列 URL，不下载')
    ap.add_argument('--plugins-dir', default=DEFAULT_PLUGINS_DIR, help='插件根目录')
    ap.add_argument('--timeout', type=int, default=120, help='单请求超时秒数')
    args = ap.parse_args()
    if args.dry_run:
        return _dry_run()

    failed = []
    for t in TARGETS:
        for f in t['files']:
            dest = os.path.join(args.plugins_dir, t['id'],
                                f['rel'].replace('/', os.sep))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if _valid(dest, f['min_bytes'], f['sha256']):
                print('[%s] 已就绪：%s (%d bytes)' %
                      (t['id'], f['rel'], os.path.getsize(dest)))
                continue
            print('[%s] 下载 %s ...' % (t['id'], f['rel']))
            if _fetch(f['url'], dest, f['min_bytes'], f['sha256'], args.timeout):
                print('[%s] 完成：%s (%d bytes)' %
                      (t['id'], f['rel'], os.path.getsize(dest)))
            else:
                print('[%s] 失败：%s' % (t['id'], f['rel']))
                failed.append(t['id'] + '/' + f['rel'])
    if failed:
        print('')
        print('以下文件下载失败：%s' % '、'.join(failed))
        print('请手动放置到 plugins/<id>/models/，详见该目录 README.md。')
        return 2
    print('全部模型文件已就绪。')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('\n已取消下载。')
        sys.exit(130)
    except Exception as ex:
        print('模型下载脚本异常：%s' % ex)
        sys.exit(2)
