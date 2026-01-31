# VPCK v1 语音包格式

## 文件结构

```
偏移        内容
0x00       Header (52B)
0x34       Entry[N] (N×16B)
0x34+N×16  PCM 数据区
```

## Header (52 字节)

| 偏移 | 类型 | 字段 | 值 |
|-----|------|-----|-----|
| 0x00 | char[4] | magic | `"VPCK"` |
| 0x04 | u16 | version | `1` |
| 0x06 | u16 | header_size | `52` |
| 0x08 | u32 | entry_count | N |
| 0x0C | u32 | entries_size | N×16 |
| 0x10 | u32 | data_crc32 | CRC32(0x34 到文件末尾) |
| 0x14 | u8[32] | reserved | 全 0 |

## Entry (16 字节)

| 偏移 | 类型 | 字段 | 说明 |
|-----|------|-----|------|
| 0x00 | u32 | clip_id | CRC32(clipId 字符串 UTF-8) |
| 0x04 | u32 | offset | PCM 在文件中的绝对偏移 |
| 0x08 | u32 | length | PCM 字节长度 |
| 0x0C | u32 | crc32 | CRC32(该段 PCM) |

## 标准CRC32 参数

- 多项式: `0xEDB88320`
- 初始值: `0xFFFFFFFF`
- 异或值: `0xFFFFFFFF`

## 规则

- 所有整数小端序
- clipId 必须唯一
- PCM 数据按 Entry 顺序拼接，不做格式转换
