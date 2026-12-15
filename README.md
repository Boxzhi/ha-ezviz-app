# EZVIZ App for Home Assistant

非官方萤石中国区 App 账号集成，Domain：`ezviz_app`。当前源码基线为 **v1.3.7**，含原创 A1 集成图标。

## 功能

- 单账号多摄像头、设备发现、手动添加、短信验证及重新认证。
- WebRTC 优先，按客户端和连接情况回退至 MSE / go2rtc HLS / HA HLS。
- 实时视频、音频、视频诊断、只读画质标识、截图、全屏及画中画。
- 不覆盖共享 go2rtc YAML，不修改其他摄像头。

## 环境与安装

HACS：添加 `https://github.com/Boxzhi/ha-ezviz-app` 为自定义仓库（Integration），下载对应版本并重启 HA。已手动安装同域名的用户请先备份代码及自定义资源，不删除已有集成配置实例。以下为手动安装及配置方式。

当前基线曾在 HA Core 2026.12.2 及 Luxe go2rtc 1.10.0-luxe.1-rc.1 上使用。其他版本尚未完成兼容性矩阵。WebRTC/MSE/go2rtc HLS 播放依赖已安装的 WebRTC Camera 前端及可访问的 go2rtc 服务，具体兼容性以实机为准。

1. 备份 HA。将 `custom_components/ezviz_app/` 复制至 `/config/custom_components/`，重启 HA Core。已安装相同 Domain 的用户可备份后覆盖，无需重新登录。
2. 设置 → 设备与服务 → 添加集成 → EZVIZ App，按提示登录中国区 App 账号、选择设备、填写通道及设备验证码。
3. 检查 Lovelace 模块资源 `/ezviz_app/static/ezviz-camera-card.js?v=1.3.7`。存储模式尝试自动注册，未注册则手动添加。保留现有 WebRTC Camera 资源。
4. 参照 `examples/dashboard.yaml` 添加卡片，替换为自己的设备序列号。不要覆盖整份现有仪表盘。

```yaml
type: custom:ezviz-camera-card
device_serial: YOUR_CAMERA_SERIAL
autoplay: false
muted: true
```

产品图可通过 `product_image` 指向有权使用的本地图片。公开源码候选包暂不包含两张旧产品照片（再分发授权待核实），缺图时现有卡片回退到通用摄像头图标。不影响媒体播放逻辑。

## 安全与注意事项

- HA config entry 保存会话 Token、设备验证码等，请保护 HA 备份；不要公开账号、Token、设备验证码、真实序列号或家庭信息。
- go2rtc 原生服务不等同于 HA 实体级 ACL，不要向公网开放 1984/8554 等端口；如局域网不可信，应独立配置访问控制。
- 项目非萤石或 Home Assistant 官方产品，请遵循服务条款。
- 第三方代码原有 MIT 许可证与版权声明保留在集成目录，详见 `THIRD_PARTY_NOTICES.md`。项目原创部分的许可证尚待维护者确认。

## 开发与验证

`offline_tests/` 保留原有离线回归测试；需 Python、aiohttp、cryptography、FFmpeg/FFprobe，以及浏览器专项所需的 Playwright/Chromium。图片相关浏览器测试需要自行提供获授权的两张本地 WebP，见 `frontend/assets/README.md`。

CI 初始配置仅检查 Python/JSON/JS 语法；不能代替实际 HA 与摄像头播放验收。详见 `CHANGELOG.md`。
