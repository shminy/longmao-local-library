# -*- coding: utf-8 -*-
"""音频内容嗅探：用文件头魔数判断内容是否真为音频。

设计原则（优化三，2026-11-25）：
- 扩展名/文件名是"自称"，文件头魔数才是"真相"。
- 假音频（AppleDouble / 全零 / HTML 错误页 / 乱码 / 未知头）一律拒绝。
- 白名单：只认已知音频格式签名；新增格式须显式加入，避免静默误收。
- 零第三方依赖；只读文件前若干字节，成本极低。

本模块是 A' 源头守门与 B' 存量清理的共享判据单一事实源。
"""
import os

# 真音频白名单：head -> 格式名
def sniff(head):
    """返回音频格式名；非音频返回 None。head 至少 16 字节。"""
    if not head:
        return None
    # ---- 明确的假音频签名（优先短路）----
    if head[:4] == b'\x00\x05\x16\x07':
        return None  # AppleDouble（macOS zip 元数据）
    if head[:4] == b'\x00\x00\x00\x00':
        return None  # 全零填充
    if head[:6] in (b'<TITLE', b'<html', b'<!DOC', b'<?xml'):
        return None  # HTML/XML 错误页伪装
    # ---- 真音频白名单 ----
    if head[:4] == b'RIFF' and len(head) >= 12 and head[8:12] == b'WAVE':
        return 'WAV'
    if head[:3] == b'ID3':
        return 'MP3'
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return 'MP3'
    if head[:4] == b'OggS':
        return 'OGG'
    if head[:4] == b'fLaC':
        return 'FLAC'
    if len(head) >= 8 and head[4:8] == b'ftyp':
        return 'MP4/M4A'
    if head[:4] == b'FORM' and len(head) >= 12 and head[8:12] in (b'AIFF', b'AIFC'):
        return 'AIFF'
    if head[:4] == b'MAC ':
        return 'APE'
    if head[:4] == b'\x30\x26\xB2\x75':
        return 'WMA/ASF'
    return None  # 未知头一律拒绝（宁可漏收，不可污染）


def fake_reason(head):
    """返回拒绝原因（用于日志/报告）；真音频返回 ''。"""
    if not head:
        return 'empty file'
    if head[:4] == b'\x00\x05\x16\x07':
        return 'AppleDouble metadata'
    if head[:4] == b'\x00\x00\x00\x00':
        return 'all-zero padding'
    if head[:6] in (b'<TITLE', b'<html', b'<!DOC', b'<?xml'):
        return 'HTML/XML page'
    if sniff(head):
        return ''
    return 'unknown magic ' + head[:8].hex()


def is_fake(path, read_bytes=16):
    """读文件头判断是否假音频。

    返回 (is_fake: bool, reason: str, fmt: str or None)。
    读失败（不存在/权限/掉线）按假处理，avoid 把不可读文件当真音频入库。
    """
    try:
        with open(path, 'rb') as f:
            head = f.read(read_bytes)
    except OSError as e:
        return True, 'unreadable: %s' % e, None
    fmt = sniff(head)
    if fmt:
        return False, '', fmt
    return True, fake_reason(head), None
