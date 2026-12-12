# MetalFin（金属水母）

[English](README.md) | [简体中文](README.zh-CN.md)

**MetalFin（金属水母）** 是一款专为 **Apple Silicon Mac** 打造的 **Jellyfin 12.4+** 按需服务端实时视频增强插件。当已授权客户端点播符合条件的 480p / 720p / 1080p 本地视频时，插件通过 **Metal / MetalFX 实时超分**、**60/59.94 fps 运动补偿插帧**、**10-bit HEVC Main 10 硬编码**、可选 **BT.709 SDR → BT.2020/PQ HDR10 转换**以及全库可用的**按需进度条缩略图**提升播放体验，且**无需预先转码占用整片磁盘空间**。

---

## 核心特性

- **实时空间超分与 1080p 原生插帧**：
  - `480p`（`<= 854×480` 或变形 `704/720×480` 4:3 / 16:9）→ `720p`（宽屏 `1280×720` / 4:3 `960×720`）。
  - `720p`（`<= 1280×720`）→ `1080p`（`1920×1080`）。
  - `1080p`（`<= 1920×1080` 逐行片源）→ `1080p`（1:1 原生分辨率 60/59.94 fps 插帧、不做放大；非 2 倍帧率的 8-bit 片源改用 VideoToolbox 双向运动估计与 Metal NV12 光流 Warp，确保超实时速度）。
  - 8-bit 管线调用 Apple VideoToolbox 低延迟超分（不可用时回退 MetalFX 空间缩放）；10-bit P010 管线在 Metal 中执行边缘导向三次插值放大（`hills-p010.metal`）。
- **运动补偿插帧（24/25/30 → 60 fps）**：
  - `23.976` / `29.97` fps → `59.94` fps（`60000/1001`）。
  - `24` / `25` / `30` fps → `60` fps（`60/1`）。
  - 基于 VideoToolbox 硬件双向运动矢量估计，保持音画样本级精确同步。
- **10-bit Main 10 与可选 SDR → HDR10**：
  - 原生保留 10-bit `BT.709 SDR10`、`BT.2020 PQ (HDR10)`（逐片保留静态母版显示与内容亮度 SEI 元数据）和 `BT.2020 HLG`。
  - `Enable8BitToMain10`：将经过校验的有限范围逐行 4:2:0 BT.709 8-bit SDR 提升至 P010 管线并以 HEVC Main 10 编码。
  - `EnableSdrToHdr10`：通过 FFmpeg `zscale`（`npl=203`）将有限范围逐行 4:2:0 BT.709 SDR（8-bit 或 10-bit）映射为参考白约 203 cd/m² 的 `BT.2020/PQ HDR10`，不伪造源片没有的母版与峰值元数据。
- **零整片预转码 & 秒级拖动/同页重播**：
  - 按实际 HLS 分片 GET 请求实时生成 60 帧（约 1 秒 / 1.001 秒）MPEG-TS 分片（最多 3 片连续预读），每个会话缓存上限 **3 个分片**（位于 `<JellyfinCacheDir>/metalfin-v1`），停播或空闲 3 分钟自动清理。
  - 通过鉴权入口 `/MetalFin/start/{offerId}/master.m3u8` 支持详情页同页直接重播，消除旧票据重试等待；已停播旧票据立即返回 `404`。
  - 为缺乏库内预生成 Trickplay 的任意合规本地非 `.strm` 片源（含 `1080p`、`59.94/60 fps`、`1440p`、4K 及各类非常规宽高比/旋转片源，像素数 `<= 16.7M`，排除杜比视界 / HDR10+）按需生成 320px 宽 JPEG 拖动缩略图（每 10 秒一帧），不提前扫库生图。
- **安全回退原生播放**：
  - 遇到 Dolby Vision、HDR10+、隔行扫描、不支持的分辨率/帧率、色彩标签缺失/冲突、启用了字幕或仅接受 fMP4 的客户端时，自动交还 Jellyfin 原生播放路径。

---

## 环境要求

| 组件 | 要求 |
| --- | --- |
| **硬件** | Apple Silicon Mac（M1 / M2 / M3 / M4，`arm64`） |
| **系统** | macOS 26.0+（依赖 macOS VideoToolbox 低延迟超分与帧率转换 API；已于 macOS 27.0.1 / M4 验证） |
| **服务端** | Jellyfin Server **12.4.0+**（`/Applications/Jellyfin.app` 及其内置 `ffmpeg` / `ffprobe`） |
| **客户端** | Hills Android `1.11.0+` 开箱即用；其他支持 HEVC Main 10 / HDR10 HLS MPEG-TS 的客户端也可通过 `VerifiedMain10Devices` 配置启用 |

---

## 安装指南

### 方式一：通过 Jellyfin 插件源一键安装（推荐）

1. 打开 **Jellyfin 控制台 → 插件 → 软件源（Repositories）**。
2. 点击 **添加（+）**，填入以下信息：
   - **软件源名称**：`MetalFin`
   - **软件源 URL**：
     ```
     https://raw.githubusercontent.com/Aperops/jellyfin-plugin-metalfin/main/manifest.json
     ```
3. 切换到 **目录（Catalog）**，在 **General** 分类下找到 **MetalFin**，点击安装 `0.5.1.0`。
4. 重启 **Jellyfin.app**。

### 方式二：手动下载 ZIP 安装

1. 前往 [GitHub Releases](https://github.com/Aperops/jellyfin-plugin-metalfin/releases) 下载 `MetalFin-0.5.1.0-macos-arm64.zip`。
2. 解压到 Jellyfin 插件目录：
   ```sh
   mkdir -p "$HOME/Library/Application Support/jellyfin/plugins/MetalFin_0.5.1.0"
   unzip MetalFin-0.5.1.0-macos-arm64.zip -d "$HOME/Library/Application Support/jellyfin/plugins/MetalFin_0.5.1.0"
   ```
3. 确认 `native/jellyfin-metalfin-vt` 具有可执行权限（`chmod +x`），然后重启 **Jellyfin.app**。

---

## 参数配置（XML）

编辑 `<JellyfinConfigDir>/plugins/configurations/Jellyfin.Plugin.MetalFin.xml`（通常位于 `~/Library/Application Support/jellyfin/plugins/configurations/Jellyfin.Plugin.MetalFin.xml`），保存后重启 Jellyfin 生效：

```xml
<?xml version="1.0" encoding="utf-8"?>
<PluginConfiguration xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                     xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <!-- 插件总开关 -->
  <Enabled>true</Enabled>

  <!-- 将有限范围 BT.709 8-bit SDR 提升为 10-bit HEVC Main 10 SDR -->
  <Enable8BitToMain10>true</Enable8BitToMain10>

  <!-- 将校验通过的有限范围 BT.709 SDR 转为 BT.2020 PQ HDR10（参考白约 203 cd/m²） -->
  <!-- 两项同时开启时优先协商 HDR10 -->
  <EnableSdrToHdr10>false</EnableSdrToHdr10>

  <!-- 临时起播诊断日志（日常请保持 false） -->
  <EnableStartupDiagnostics>false</EnableStartupDiagnostics>

  <!-- 必填：允许触发增强的 Jellyfin 用户 GUID 列表 -->
  <AllowedUserIds>
    <guid>00000000-0000-0000-0000-000000000000</guid>
  </AllowedUserIds>

  <!-- 可选：限定特定设备 ID（留空表示不限设备） -->
  <AllowedDeviceIds />

  <!-- 可选：为客户端 Profile 缺失声明的已实测设备开启 Main 10 / HDR10 / HLG -->
  <VerifiedMain10Devices>
    <!--
    <VerifiedMain10Device>
      <DeviceId>your-verified-device-id</DeviceId>
      <ClientVersion>1.11.0</ClientVersion>
      <Sdr10>true</Sdr10>
      <Hdr10>true</Hdr10>
      <Hlg>true</Hlg>
    </VerifiedMain10Device>
    -->
  </VerifiedMain10Devices>

  <!-- 客户端匹配规则（匹配 Jellyfin Authorization 请求头中的 Client 与 Version） -->
  <ClientName>Hills</ClientName>
  <ClientVersion></ClientVersion>

  <!-- 两档目标视频码率（bps） -->
  <VideoBitrate480To720>3000000</VideoBitrate480To720>
  <VideoBitrate720To1080>5000000</VideoBitrate720To1080>
</PluginConfiguration>
```

> [!TIP]
> **关于 `VerifiedMain10Devices`**：部分客户端（例如 Hills Android 特定版本）实际硬解支持 HEVC Main 10 与 HDR10，但向服务端上报的 `DeviceProfile` 中未显式携带对应能力声明。仅建议在实测确认设备屏幕与播放器版本正常显示后，再在此处填入对应的 `DeviceId` 与 `ClientVersion`。

---

## 实测性能基准（Apple Silicon M4）

测试环境：**Apple M4**（`macOS 27.0.1`、`Jellyfin 12.4.0`），本机回环 HTTP：

| 增强档位 | 首片冷启耗时（`0.ts`） | 预热后连续供片速度 |
| --- | ---: | ---: |
| `480p SDR8 → 720p60`（H.264 High） | 0.643 秒 | **2.70×** 实时速度 |
| `720p SDR8 → 1080p59.94`（H.264 High） | 0.641 秒 | **2.47×** 实时速度 |
| `480p SDR10 → 720p60`（HEVC Main 10） | 0.537 秒 | **3.25×** 实时速度 |
| `720p HDR10 → 1080p59.94`（HEVC Main 10 PQ） | 0.697 秒 | **2.02×** 实时速度 |
| `720p HLG → 1080p59.94`（HEVC Main 10 HLG） | 0.718 秒 | **2.06×** 实时速度 |
| `720p29.97 BT.709 → 1080p59.94 PQ`（`EnableSdrToHdr10`） | 管线耗时 ~0.503 秒 | **1.98×** 实时速度（21.02 秒样片耗时 11.00 秒） |

- **色彩精度（`EnableSdrToHdr10`）**：16 个校准色块实测最大 10-bit 码值偏差 `<= 2`，PQ 参考白解码为 `573`（折算 `203.70 cd/m²`）。
- **音画同步**：闪光/蜂鸣实测最大偏差 `<= 39.98 ms`（8-bit SDR）与 `<= 23.31 ms`（10-bit）。
- **同页重播提速**：消除约 `2.3 秒` 旧票据重试等待，真机同页重播首帧提速约 **66%–72%**。

---

## 从源码构建与测试

### 环境依赖
- macOS 26+ SDK 与 Xcode Command Line Tools（`xcrun --sdk macosx clang`）
- `.NET 10 SDK`（`PATH` 中存在 `dotnet`，或通过 `DOTNET=/path/to/dotnet` 指定）
- `/Applications/Jellyfin.app`（Jellyfin 12.4+）
- 系统 `python3`

### 构建插件包

```sh
sh build.sh /private/tmp/plugin-stage
```

脚本会将 `Jellyfin.Plugin.MetalFin.dll`、`meta.json`、`worker/segment.py`、`native/jellyfin-metalfin-vt` 打包输出至目标暂存目录。

### 运行离线校验与隔离端到端测试

```sh
# 1. 离线 SDR->Main10 / SDR->PQ 色卡与校验回归
python3 worker/test-sdr-conversion.py
# 可选：同时运行本机硬件 VideoToolbox/Metal 分片测试
python3 worker/test-sdr-conversion.py --hardware

# 2. 隔离沙盒 Jellyfin 12.4 端到端测试（不触碰正式库配置）
r=$(mktemp -d /private/tmp/jf-hills-e2e.XXXXXXXX)
python3 tests/isolated_server.py "$r" --fixtures-only
sh build.sh "$r/data/plugins/MetalFin_0.5.0.1"
python3 tests/isolated_server.py "$r"
# 在另一个终端执行：
python3 tests/playback_e2e.py "$r" --segment-seconds 1
python3 tests/replay_reopen_e2e.py "$r"
```

---

## 常见问题排查

- **插件未生效 / 仍走原生播放？**
  - 检查 `Enabled` 是否为 `true`、当前用户的 GUID 是否已加入 `AllowedUserIds`，以及 `ClientName` 是否匹配客户端名称（默认 `Hills`）。
  - 确认当前播放**未启用字幕**，视频为逐行 `480p` 或 `720p` 且帧率为 `23.976/24/25/29.97/30` fps，且客户端码率上限高于所需清单带宽（720p 约需 4 Mbps+，1080p 约需 6.3 Mbps+）。
- **开启 `EnableSdrToHdr10` 后依然输出 SDR？**
  - 插件要求逐帧校验片源明确标记为有限范围逐行 `4:2:0 BT.709`（`color_primaries=bt709`、`color_trc=bt709`、`colorspace=bt709`、`color_range=tv`），缺失色彩标签的片源会安全回退。
  - 请确认客户端 Profile 声明了 `HDR10` 能力，或已在 `VerifiedMain10Devices` 中为该设备启用 `Hdr10=true`。
- **如何查看日志？**
  - 在 Jellyfin 服务端日志中搜索 `Prepared MetalFin enhancement` 或 `Serving first verified MetalFin segment`；排查起播链路时可临时将 `EnableStartupDiagnostics` 设为 `true`。

---

## 开源协议

基于 [GNU General Public License v3.0](LICENSE) 开源。
