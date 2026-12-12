# -*- coding: utf-8 -*-
"""只追加的操作日志（WAL），保证崩溃后可恢复。

每条记录是一帧：``[u32 长度][u32 CRC32][JSON 负载]``。
一次确认的操作 = 一条完整写入并 fsync 的记录。
进程在写帧途中被强杀时，文件尾部会留下半帧；重开时按长度/CRC 校验，
在第一个坏帧处截断，未确认的操作被完整撤回，已确认的记录全部保留。
"""

import json
import os
import struct
import zlib

_HEADER = struct.Struct('<II')
_MAX_PAYLOAD = 64 * 1024 * 1024


def serialize_record(record):
    """把一条操作记录序列化为日志帧。"""
    payload = json.dumps(record, separators=(',', ':'), sort_keys=True).encode('utf-8')
    crc = zlib.crc32(payload) & 0xffffffff
    return _HEADER.pack(len(payload), crc) + payload


class Journal(object):
    def __init__(self, path):
        self.path = path

    def read_all(self):
        """读出全部有效记录，返回 (records, good_size)。

        good_size 是最后一个完整帧的结束偏移；其后的字节属于未确认的
        半帧（崩溃残留），应被截断。
        """
        records = []
        try:
            with open(self.path, 'rb') as fh:
                data = fh.read()
        except IOError:
            return records, 0
        off, n = 0, len(data)
        while off < n:
            if off + _HEADER.size > n:
                break
            ln, crc = _HEADER.unpack_from(data, off)
            if ln <= 0 or ln > _MAX_PAYLOAD or off + _HEADER.size + ln > n:
                break
            payload = data[off + _HEADER.size: off + _HEADER.size + ln]
            if zlib.crc32(payload) & 0xffffffff != crc:
                break
            try:
                rec = json.loads(payload.decode('utf-8'))
            except ValueError:
                break
            if not isinstance(rec, dict) or 'op' not in rec:
                break
            records.append(rec)
            off += _HEADER.size + ln
        return records, off

    def truncate(self, size):
        """把日志截断到 size，丢弃尾部的未确认半帧。"""
        with open(self.path, 'r+b') as fh:
            fh.truncate(size)
            fh.flush()
            os.fsync(fh.fileno())

    def append(self, record):
        """追加一条记录并 fsync；返回后该操作即视为已确认。"""
        blob = serialize_record(record)
        with open(self.path, 'ab') as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
