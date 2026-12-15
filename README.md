# EZVIZ App for Home Assistant

面向萤石中国区 App 账号的非官方 Home Assistant 集成，支持多摄像头接入、实时音视频播放及自定义 Lovelace 卡片。

[![GitHub Release](https://img.shields.io/github/v/release/Boxzhi/ha-ezviz-app)](https://github.com/Boxzhi/ha-ezviz-app/releases/latest)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/Boxzhi/ha-ezviz-app)

## 主要功能

- 单账号管理多台摄像头，支持设备发现、手动添加、短信验证及重新认证。
- 实时音视频播放，WebRTC 优先，按连接情况回退至 MSE 或 HLS。
- 视频诊断、画质标识（只读）、截图、全屏及画中画。
- 双指或滚轮数字缩放（1–4 倍）、放大后拖动、双击放大或复位。
- 支持云台的设备自动显示悬浮摇杆，支持四方向短按、长按与拖动控制，带超时停止保护。
- 自定义摄像头卡片，不覆盖共享 go2rtc 配置或其他摄像头的流。

## 使用要求

- 萤石中国区 App 账号及支持的摄像头。
- Home Assistant。
- 使用 WebRTC / MSE / go2rtc HLS 播放时，需安装 WebRTC Camera 前端并配置可访问的 go2rtc 服务。

已验证环境：Home Assistant Core 2026.12.2、Luxe go2rtc 1.10.0-luxe.1-rc.1。其他版本及设备的兼容性以实机测试为准。

## 安装

### HACS（推荐）

1. 打开 HACS → 自定义仓库。
2. 添加仓库 `https://github.com/Boxzhi/ha-ezviz-app`，类别选择「集成」。
3. 搜索 EZVIZ App，下载并重启 Home Assistant。

### 手动安装

从 [Releases](https://github.com/Boxzhi/ha-ezviz-app/releases/latest) 下载 `ezviz_app.zip`，解压后将 `ezviz_app` 目录放入 `/config/custom_components/`，重启 Home Assistant。

如需切换安装方式，先备份集成代码及自定义资源，保留已有集成配置实例。

## 配置

1. 进入设置 → 设备与服务 → 添加集成 → EZVIZ App。
2. 按提示登录萤石中国区 App 账号，选择设备，填写通道及设备验证码。
3. 在仪表盘中添加自定义摄像头卡片。

```yaml
type: custom:ezviz-camera-card
device_serial: YOUR_CAMERA_SERIAL
autoplay: false
muted: true
```

将 `YOUR_CAMERA_SERIAL` 替换为实际设备序列号。更多示例见 [examples/dashboard.yaml](examples/dashboard.yaml)。

Lovelace 存储模式下集成尝试自动注册卡片资源。如果未注册，请手动添加 JavaScript 模块 `/ezviz_app/static/ezviz-camera-card.js`，并保留 WebRTC Camera 的现有资源。

可通过 `product_image` 配置有权使用的本地产品图片；未配置时使用通用摄像头图标。

## 安全与问题反馈

- 请妥善保护 HA 配置及备份，不要公开账号、Token、设备验证码或真实序列号。
- 不要直接向公网开放 go2rtc 的 1984 / 8554 等端口；按需配置访问控制。
- 如遇问题，请在 [Issues](https://github.com/Boxzhi/ha-ezviz-app/issues) 提交脱敏日志、HA 版本及设备型号。

## 开发与许可证

离线测试位于 `offline_tests/`。版本更新见 [CHANGELOG.md](CHANGELOG.md)。

本项目与萤石及 Home Assistant 官方无隶属关系，请遵守相关服务条款。第三方代码保留原有版权及许可证，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。项目原创部分的许可证尚待维护者确认。
