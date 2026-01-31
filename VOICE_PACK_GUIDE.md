# 语音资源方案说明（MP3 vs PCM / 语音包拼接 / TTS / 更新协议）

本文面向当前 `card_v1` 工程，目标是用 **最 KISS** 的方式把“初始配置下发”与“语音资源更新”彻底解耦：语音资源通过独立 MQTT 主题与命令管理；设备侧只做最小职责（下载/校验/落盘/播放），复杂的“新增/替换”优先放服务端完成（DRY/YAGNI）。

## 0. 现状约束（代码基线）

- 音频分区：`audio`，数据区起始偏移 `0x1000`（`main/audio_storage.h:10`、`main/audio_storage.h:13`）。
- 音频存储模型：单 blob（写入会整分区擦除，再写 header + data），header 记录 `data_len/data_crc32/url_crc32`（`main/audio_storage.h:15`）。
- 播放模型：从分区按 offset/len 读数据，按 **PCM16 单声道** 扩展为立体声后写入 I2S（`main/i2s_player.c:153`、`main/i2s_player.c:205`）。
- 采样率：由宏 `AUDIO_I2S_SAMPLE_RATE_HZ` 决定（当前值为 90000，需与实际 PCM 匹配，否则会变调/变速）（`main/i2s_player.h:17`）。
- MQTT 任务订阅：设备订阅 `card-v1/<deviceId>/task/+`（`main/mqtt.c:736`）。
- 目前语音播放任务：`voiceAlert` 不带“播放哪一段”的参数，直接调用 `audio_manager_play_blocking()` 播放当前缓存（`main/task_handler.c:305`、`main/audio_manager.c:222`）。

因此：要支持“多条语音”，最小改动路线不是“多文件存储”，而是把多条 PCM **封装成一个语音包（voice pack）** 存到同一 blob 中；播放时根据 `clipId -> (offset,len)` 选择片段。

---

## 1) MP3 与 PCM 对比（面向 ESP32/低功耗场景）

| 维度 | PCM（裸音频） | MP3（压缩音频） |
|---|---|---|
| 存储/带宽 | 大（典型比 MP3 大 5~15 倍，取决于码率/采样率） | 小（适合蜂窝/弱网/频繁更新） |
| 设备端复杂度 | 低：几乎无需解码，直接 I2S 播放 | 高：需要 MP3 解码器（CPU/栈/堆），异常路径更多 |
| 实时性/延迟 | 低延迟，确定性强 | 解码引入额外延迟，确定性较差 |
| 功耗 | I/O 多但 CPU 少；总体可控 | CPU 开销更大，功耗上升（与实现/码率有关） |
| 音质 | 取决于采样率/位深；无压缩失真 | 有损压缩；低码率可能有明显失真 |
| 工具链 | 简单（TTS 直接转 PCM 即可） | 需要编码/解码链路；调参更多 |
| 失败模式 | 主要是“数据损坏/格式不匹配” | 额外包含“解码崩溃/卡顿/内存不足/码流不兼容” |

**KISS 建议**：若设备端资源紧张、追求稳定与可维护，优先 **PCM**。若未来确实遇到“语音包过大/更新频繁导致流量不可接受”，再评估 MP3（或更轻的 ADPCM/Opus）作为第二阶段优化（YAGNI）。

---

## 2) 如何拼接语音包（PCM Voice Pack）

### 2.1 统一 PCM 规格（强约束，避免播放端复杂度）

建议全包统一为：
- 编码：PCM signed 16-bit little-endian（s16le）
- 声道：mono（播放时设备侧扩展成 stereo）
- 采样率：与 `AUDIO_I2S_SAMPLE_RATE_HZ` 一致（`main/i2s_player.h:17`）

这样设备端播放逻辑永远不需要“按 clip 重配 I2S”，符合 KISS。

### 2.2 语音包二进制布局（建议）

语音包放在 `audio_storage` 的 data 区（也就是 `AUDIO_STORAGE_DATA_OFFSET` 之后），结构如下：

```
| pack_header | entries[entry_count] | pcm_blob_0 | pcm_blob_1 | ... |
```

建议定义（小端）：

```c
// pack_header：固定长度，便于校验与扩展
typedef struct __attribute__((packed)) {
    uint32_t magic;        // 'VPCK'
    uint16_t version;      // 1
    uint16_t header_size;  // sizeof(pack_header_t)
    uint32_t entry_count;  // 条目数
    uint32_t entries_size; // entries 总字节数（便于跳转）
    uint32_t data_crc32;   // 整个“entries + pcm_blobs”的 CRC32（可选但推荐）
    uint32_t reserved[8];
} pack_header_t;

// entries：固定长度，查找简单
typedef struct __attribute__((packed)) {
    uint32_t clip_id;      // 建议：CRC32(clipName)，支持“同名覆盖”
    uint32_t offset;       // 相对 pack 起始（pack_header 起点）的偏移
    uint32_t length;       // PCM 字节数
    uint32_t crc32;        // 该片段 CRC32（可选）
} pack_entry_t;
```

说明：
- `clip_id` 用 CRC32(clipName) 是为了让设备端处理更简单：服务端/客户端仍可用字符串管理；设备只存 uint32。
- `offset/length` 都以“语音包起点”为基准。播放时把 `offset` 换算成分区数据区偏移即可。
- 覆盖：同一个 `clipName` 对应的 `clip_id` 相同；新包里该条目指向新的 PCM 段即可实现覆盖。

### 2.3 语音包生成（拼接）步骤

服务端（或构建工具）做以下步骤即可（设备端不参与“新增/合并”，只负责整体替换）：

1. 规范化每段音频为统一 PCM（见第 3 节）。
2. 为每段分配 `clipName`（例如 `drunk_warn`、`card_check`），计算 `clip_id=CRC32(clipName)`。
3. 依次写入 `pack_header`（先占位）与 `entries[]`（先占位）。
4. 顺序拼接 `pcm_blob_i`，记录每段 `offset/length/crc32` 回填到 `entries[i]`。
5. 计算全包 `data_crc32`，回填 `pack_header`。

**注意**：为了避免设备端“找不到 clip”，建议服务端确保：
- `clip_id` 唯一（同名覆盖则只保留一个条目，避免重复）。
- `entry_count` 不超过设备侧上限（如 64/128）。

### 2.4 播放多条语音（设备侧行为）

播放时：
1. 从分区 data 区读取 `pack_header + entries[]`；
2. 根据 `clip_id` 找到条目；
3. 调用 `i2s_player_play_from_audio_partition(data_base + entry.offset, entry.length)` 播放。

其中 `data_base` 是 `AUDIO_STORAGE_DATA_OFFSET`（`main/audio_storage.h:13`）。

为了最小改动：
- 现有 `voiceAlert` 任务可新增字段 `clipId`（字符串或 uint32）；不带则播放默认 clip（如 `default`）。

---

## 3) 文字转语音（TTS）到 PCM 的推荐流程

### 3.1 TTS 在哪里做？

**KISS 建议**：TTS 全部放在服务端/云端做，设备端只接收 PCM 包。
- 优点：设备端不引入 TTS/解码库，稳定性高、功耗低。
- 缺点：需要服务端具备 TTS 能力（但这本来就更适合服务器做）。

### 3.2 统一输出为 PCM（示例命令）

无论 TTS 引擎输出 WAV 还是 MP3，最终都转换成设备统一的 PCM（s16le + mono + SR）：

```bash
# 示例：把 input.wav 转成 16-bit little-endian、单声道、采样率=SR 的裸 PCM
ffmpeg -y -i input.wav -ac 1 -ar SR -f s16le output.pcm
```

其中 `SR` 要与设备侧 `AUDIO_I2S_SAMPLE_RATE_HZ` 一致（`main/i2s_player.h:17`）。

### 3.3 clipId/命名建议

- 建议统一采用 `clipName`（可读字符串）作为业务标识，例如：
  - `default`（兜底）
  - `drunk_warn`
  - `card_check`
- 设备端采用 `clip_id = CRC32(clipName)` 存储与查找（固定 4 字节）。
- MQTT 下发可以同时支持：
  - `clipId`（字符串）：设备收到后 CRC32
  - `clipId32`（数字）：直接使用（便于某些平台不用算 CRC）

---

## 4) 更新的格式与操作（独立主题 + 任务命令）

### 4.1 主题（Topics）

沿用现有任务订阅前缀（`main/mqtt.c:736`）：

- 下发更新任务：
  - `card-v1/<deviceId>/task/voicePackUpdate`
  - `card-v1/<deviceId>/task/voicePackReset`（清空/回退）
  - （可选）`card-v1/<deviceId>/task/voicePackQuery`
- 结果上报（建议新增，或复用已有 `/reports/voiceCache`）：
  - `/reports/voicePack`

### 4.2 voicePackUpdate 消息格式（建议）

```json
{
  "taskId": "123",
  "url": "http://.../voice_pack.bin",
  "version": "2026.01",
  "sha256": "可选，64hex",
  "size": 123456,
  "force": false
}
```

KISS 原则下建议至少包含：`taskId + url (+ version)`；`sha256/size` 属于增强校验（推荐但可渐进）。

### 4.3 ACK 规则（与现有任务风格一致）

设备对收到的 task 在同 topic 直接回复：

```json
{ "taskId":"123", "result":"ok" }
```

原则：
- **先 ACK 再下载**：避免 EG800K/网络导致 ACK 丢失；
- ACK 的 `ok` 表示“已受理”，最终下载结果走 `/reports/voicePack` 上报。

### 4.4 更新操作流程（设备侧）

1. 收到 `voicePackUpdate`。
2. 校验参数（url 非空、长度合法、可选校验 version/sha）。
3. 立即 ACK：`result=ok`（或失败时 `result=fail` + `error`）。
4. 后台下载：
   - 使用现有 HTTP 下载路径（`main/audio_manager.c:60`），写入 `audio_storage`（会整分区擦除，天然“整包替换”）。
5. 下载完成后校验：
   - 至少校验 `audio_storage_header.data_crc32`；
   - 若语音包内部也有 `pack_header.data_crc32`，可再做一次包级校验（推荐）。
6. 上报结果：
   - `{"type":"voicePack","status":"ok","version":"...","bytes":...}`（或失败原因）。

**关于“新增 vs 替换”**：
- 设备端永远是“整体替换语音包”；
- “新增一条语音”由服务端生成新包（把旧包内容 + 新 clip 合并）并下发新版本/新 URL，设备下载即完成“新增”。

### 4.5 Reset/Query（可选但实用）

- `voicePackReset`：
  - 行为：清空 `audio` 分区（等同 `voiceErase`，`main/task_handler.c` 已有擦除能力），并上报状态。
  - 如果你需要“回到出厂预置”，KISS 的做法是：服务端再下发一次“出厂包”的 `voicePackUpdate`。
- `voicePackQuery`：
  - 行为：上报当前缓存的版本/包 hash/entry_count（需要设备端保存 `version` 或从包内读取）。

### 4.6 并发与资源占用（注意点）

当前代码中，音频下载会占用 EG800K HTTP 通道，并且 MQTT 收包处有“音频 busy 时跳过处理”的保护（见 `audio_manager_is_busy()` 的用法）。

建议更新方案中保持：
- 下载期间避免执行其它会争用 EG800K 的高频任务；
- 下载任务与播放任务互斥（已有 `i2s_player` mutex + `task_handler` voice mutex，可复用）。

---

## 5) 推荐的最小迭代拆分（供实施时参考）

1. 定义语音包格式（本文件第 2 节）+ 服务端打包工具落地。
2. 设备端新增 `voicePackUpdate` 任务处理（只做"下载整包并覆盖"）。
3. `voiceAlert` 任务增加 `clipId` 参数，按语音包目录播放指定片段。
4. 从"初始配置"中移除音频 URL 下发，语音只走独立任务主题（完成解耦）。

---

## 6) Web 打包工具生成的语音包格式（精确规范）

Web 工具（`index.html` 的"语音包打包"功能）生成的 `.bin` 文件遵循以下精确格式：

### 6.1 整体布局

```
+------------------+
|   pack_header    |  52 字节（固定）
+------------------+
|   entries[0]     |  16 字节
|   entries[1]     |  16 字节
|   ...            |
|   entries[n-1]   |  16 字节
+------------------+
|   pcm_blob_0     |  变长
|   pcm_blob_1     |  变长
|   ...            |
|   pcm_blob_n-1   |  变长
+------------------+
```

### 6.2 pack_header（52 字节）

| 偏移 | 大小 | 字段 | 说明 |
|------|------|------|------|
| 0x00 | 4 | magic | 固定为 `0x56 0x50 0x43 0x4B`（ASCII "VPCK"） |
| 0x04 | 2 | version | 版本号，当前为 `1`（uint16 小端） |
| 0x06 | 2 | header_size | 固定为 `52`（uint16 小端） |
| 0x08 | 4 | entry_count | 片段数量（uint32 小端） |
| 0x0C | 4 | entries_size | entries 区域总字节数 = entry_count × 16（uint32 小端） |
| 0x10 | 4 | data_crc32 | 从 0x34 到文件末尾的 CRC32（uint32 小端） |
| 0x14 | 32 | reserved | 保留字段，全 0 |

### 6.3 pack_entry（每个 16 字节）

| 偏移 | 大小 | 字段 | 说明 |
|------|------|------|------|
| 0x00 | 4 | clip_id | clipName 的 CRC32 值（uint32 小端） |
| 0x04 | 4 | offset | PCM 数据相对于文件起始的偏移（uint32 小端） |
| 0x08 | 4 | length | PCM 数据字节数（uint32 小端） |
| 0x0C | 4 | crc32 | 该片段 PCM 数据的 CRC32（uint32 小端） |

### 6.4 CRC32 算法

使用标准 CRC32（多项式 0xEDB88320，初始值 0xFFFFFFFF，结果异或 0xFFFFFFFF）。

JavaScript 实现：
```javascript
const crc32 = (data) => {
    const table = new Uint32Array(256);
    for (let i = 0; i < 256; i++) {
        let c = i;
        for (let j = 0; j < 8; j++) {
            c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
        }
        table[i] = c;
    }
    let crc = 0xFFFFFFFF;
    const bytes = data instanceof Uint8Array ? data : new TextEncoder().encode(data);
    for (let i = 0; i < bytes.length; i++) {
        crc = table[(crc ^ bytes[i]) & 0xFF] ^ (crc >>> 8);
    }
    return (crc ^ 0xFFFFFFFF) >>> 0;
};
```

### 6.5 示例

假设打包 2 个文件：
- `drunk_warn.pcm`（1024 字节）
- `card_check.pcm`（2048 字节）

生成的文件结构：

```
偏移        内容
0x0000      56 50 43 4B              # magic "VPCK"
0x0004      01 00                    # version = 1
0x0006      34 00                    # header_size = 52
0x0008      02 00 00 00              # entry_count = 2
0x000C      20 00 00 00              # entries_size = 32
0x0010      XX XX XX XX              # data_crc32
0x0014      00 00 ... (32 bytes)     # reserved

0x0034      # entries[0] (drunk_warn)
            AA AA AA AA              # clip_id = CRC32("drunk_warn")
            54 00 00 00              # offset = 84 (0x54)
            00 04 00 00              # length = 1024
            BB BB BB BB              # crc32 of pcm data

0x0044      # entries[1] (card_check)
            CC CC CC CC              # clip_id = CRC32("card_check")
            54 04 00 00              # offset = 1108 (84 + 1024)
            00 08 00 00              # length = 2048
            DD DD DD DD              # crc32 of pcm data

0x0054      # pcm_blob_0 (drunk_warn, 1024 bytes)
0x0454      # pcm_blob_1 (card_check, 2048 bytes)
0x0C54      # EOF
```

### 6.6 设备端解析示例（C）

```c
// 读取并验证 header
pack_header_t header;
partition_read(AUDIO_PARTITION, 0, &header, sizeof(header));

if (header.magic != 0x4B435056) return ERR_INVALID_MAGIC;  // "VPCK" 小端
if (header.version != 1) return ERR_UNSUPPORTED_VERSION;

// 读取 entries
pack_entry_t entries[header.entry_count];
partition_read(AUDIO_PARTITION, header.header_size, entries, header.entries_size);

// 查找指定 clip
uint32_t target_id = crc32_str("drunk_warn");
for (int i = 0; i < header.entry_count; i++) {
    if (entries[i].clip_id == target_id) {
        // 播放
        i2s_player_play(entries[i].offset, entries[i].length);
        break;
    }
}
```

---

【工具调用简报】
服务: 本地 Shell
触发: 确认现状（音频分区模型/I2S 播放格式/MQTT 订阅前缀/调用关系）以便文档与代码一致
参数: `Get-Content` + 行号打印、`rg -n` 关键字检索
结果: 命中并定位 `main/audio_storage.h`、`main/audio_manager.c`、`main/i2s_player.c`、`main/i2s_player.h`、`main/mqtt.c`、`main/task_handler.c` 的关键行
状态: 成功
