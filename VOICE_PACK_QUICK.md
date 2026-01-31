# Voice Pack 打包格式与逻辑（快速版）

适用范围：本仓库 `index.html` 的「语音包打包」功能生成的 `.bin` 文件。

一句话：`.bin = pack_header(52B) + entries(N*16B) + pcm_blob(按顺序直接拼接)`，全小端。

---

## 1. 输入/输出（当前打包逻辑）

- 输入：多个 PCM 文件（工具不做格式转换/校验，按**原始字节**直接打包）。
- `clipId`：默认取文件名去掉后缀（可手动改），**要求唯一**。
- 输出：一个 `.bin`（命名为 `voice_pack_<timestamp>.bin`）。

打包过程（与实现一致）：
1. 计算 `entry_count = N`，`entries_size = N * 16`，`total_size = 52 + entries_size + sum(pcm_len)`。
2. 写 header（先把 `data_crc32` 写 0 占位）。
3. 从偏移 `pcm_offset = 52 + entries_size` 开始，依次：
   - `clip_id = CRC32(UTF-8 编码的 clipId 字符串)`
   - `offset = pcm_offset`（注意：**相对文件起始的绝对偏移**）
   - `length = pcm_len`
   - `crc32 = CRC32(pcm_bytes)`
   - 把 `pcm_bytes` 拷贝到 `buffer[offset : offset+length]`，并累加 `pcm_offset`
4. 计算 `data_crc32 = CRC32(buffer[52:])`（也就是 entries + 所有 pcm_blob）。
5. 回填 header 的 `data_crc32` 字段。

---

## 2. 二进制格式（精确字段）

### 2.1 pack_header（固定 52 字节）

全部为小端（little-endian）。

| 偏移 | 大小 | 字段 | 说明 |
|---:|---:|---|---|
| 0x00 | 4  | magic | 固定：`56 50 43 4B`（ASCII "VPCK"） |
| 0x04 | 2  | version | 固定：`1` |
| 0x06 | 2  | header_size | 固定：`52`（0x34） |
| 0x08 | 4  | entry_count | 条目数 N |
| 0x0C | 4  | entries_size | `N * 16` |
| 0x10 | 4  | data_crc32 | `CRC32(file_bytes[0x34:])` |
| 0x14 | 32 | reserved | 全 0 |

### 2.2 pack_entry（每个 16 字节）

entries 紧跟在 header 后（起始偏移 0x34）。

| 偏移 | 大小 | 字段 | 说明 |
|---:|---:|---|---|
| 0x00 | 4 | clip_id | `CRC32(UTF-8 bytes of clipId)` |
| 0x04 | 4 | offset | pcm 在文件中的起始偏移（绝对偏移） |
| 0x08 | 4 | length | pcm 字节数 |
| 0x0C | 4 | crc32 | `CRC32(pcm_bytes)` |

---

## 3. CRC32（必须一致）

- 多项式：`0xEDB88320`
- 初始值：`0xFFFFFFFF`
- 每字节：`crc = table[(crc ^ b) & 0xFF] ^ (crc >>> 8)`
- 结果：`crc ^ 0xFFFFFFFF`
- `clipId` 字符串按 UTF-8 编码成字节后再算 CRC32。

---

## 4. 最小打包伪代码

```text
HEADER_SIZE = 52
ENTRY_SIZE  = 16

entries_size = N * ENTRY_SIZE
pcm_offset   = HEADER_SIZE + entries_size

write header (magic, version=1, header_size=52, entry_count=N, entries_size, data_crc32=0, reserved=0)

for clip in clips_in_order:
  clip_id = crc32(utf8(clip.clipId))
  entry.offset = pcm_offset
  entry.length = len(clip.bytes)
  entry.crc32  = crc32(clip.bytes)
  write entry
  write clip.bytes to buffer[pcm_offset:]
  pcm_offset += entry.length

data_crc32 = crc32(buffer[HEADER_SIZE:])
patch header.data_crc32 = data_crc32
```

---

## 5. 参考实现（Python，最小可用）

下面代码按本仓库的格式生成 `.bin`（只依赖标准库）：

```python
from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Iterable


def _crc32_table() -> list[int]:
    table: list[int] = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (0xEDB88320 ^ (c >> 1)) if (c & 1) else (c >> 1)
        table.append(c & 0xFFFFFFFF)
    return table


_TABLE = _crc32_table()


def crc32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc = _TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return (crc ^ 0xFFFFFFFF) & 0xFFFFFFFF


@dataclass(frozen=True)
class Clip:
    clip_id: str
    pcm: bytes


def build_voice_pack(clips: Iterable[Clip]) -> bytes:
    clips = list(clips)
    header_size = 52
    entry_size = 16

    if len({c.clip_id for c in clips}) != len(clips):
        raise ValueError("clipId 不能重复")

    entries_size = len(clips) * entry_size
    total_pcm = sum(len(c.pcm) for c in clips)
    total_size = header_size + entries_size + total_pcm

    buf = bytearray(total_size)  # 默认全 0，reserved 字段自动满足

    # header（data_crc32 先占位 0）
    struct.pack_into(
        "<4sHHIII",
        buf,
        0,
        b"VPCK",
        1,               # version
        header_size,      # header_size
        len(clips),       # entry_count
        entries_size,     # entries_size
        0,                # data_crc32 placeholder
    )

    # entries + pcm
    pos = header_size
    pcm_offset = header_size + entries_size
    for c in clips:
        clip_id_hash = crc32(c.clip_id.encode("utf-8"))
        clip_crc = crc32(c.pcm)
        struct.pack_into("<IIII", buf, pos, clip_id_hash, pcm_offset, len(c.pcm), clip_crc)
        pos += entry_size
        buf[pcm_offset:pcm_offset + len(c.pcm)] = c.pcm
        pcm_offset += len(c.pcm)

    # data_crc32 = CRC32(buf[header_size:])
    data_crc = crc32(bytes(buf[header_size:]))
    struct.pack_into("<I", buf, 0x10, data_crc)
    return bytes(buf)
```

