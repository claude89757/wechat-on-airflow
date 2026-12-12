# iOS App Store 审核、中国区 ICP 备案与上架操作手册

> 对应架构决策：[ADR 0017](../adr/0017-ios-native-app.md)

## 1. 上架前 4 项基础物料核对

1. **Apple Developer Team ID & Bundle ID**：
   - `ios/Config/Base.xcconfig` 已配置 `DEVELOPMENT_TEAM = A2YR8HBQKY`、`APP_BUNDLE_ID = com.zacks.tennisalerts`、`WIDGET_BUNDLE_ID = $(APP_BUNDLE_ID).widgets`、`APP_GROUP_ID = group.$(APP_BUNDLE_ID)`。
   - 在 Apple Developer 后台为两个 Bundle ID 开启对应 Capabilities：
     - 主 App：`Sign in with Apple`、`Push Notifications`、`Time Sensitive Notifications`、`App Groups`、`In-App Purchase`。
     - Widget Extension：`App Groups`。
2. **VPS Root-Owned Secrets**（存放在 `/etc/wechat-on-airflow/secrets/`，属主 `root:0`，权限 `0640` 以允许容器组 `0` 只读挂载）：
   - `apple_bundle_id`、`apple_team_id`
   - `apple_siwa_key_id`、`apple_siwa_key.p8`（用于 `/auth/token` 与删号 `/auth/revoke`）
   - `apple_apns_key_id`、`apple_apns_key.p8`（用于 APNs HTTP/2 推送）
3. **GitHub Environment `ios-release` Secrets / Variables**（供 `.github/workflows/ios-release.yml` 使用）：
   - Secrets：`APPLE_TEAM_ID`、`APPLE_DIST_CERT_P12_BASE64`、`APPLE_DIST_CERT_PASSWORD`、`APPLE_APP_PROFILE_BASE64`、`APPLE_WIDGET_PROFILE_BASE64`、`IOS_BUILD_KEYCHAIN_PASSWORD`、`ASC_KEY_ID`、`ASC_ISSUER_ID`、`ASC_PRIVATE_KEY_BASE64`。
   - Variables：`ASC_APP_ID`、`IOS_APP_BUNDLE_ID`、`IOS_API_BASE_URL`。
4. **App Store Connect Webhook 配置**：
   - Production Server URL：`https://courts.zacks.vision/api/ios/apple/notifications`
   - Sandbox Server URL：`https://courts.zacks.vision/api/ios/apple/notifications`（或测试环境域名）

## 2. 中国区 ICP 备案与兜底切换流程

### 策略 A：提审前先咨询 & 尝试免备案说明
- 联网 + SIWA + APNs + IAP 的 App 走「个人免备案邮件申诉」当前被拒概率较高，但可在提交前结合以下定位核实。
- 并行向阿里云 / 腾讯云备案客服确认 **广东省管局** 对个人主体办理含内购订阅效率工具 App 备案的当前口径；若受限，可转个体工商户主体。

### 策略 B：零代码改动切换国内备案域名（兜底）
1. 在国内云厂商（如深圳/广州节点轻量服务器）绑定已实名域名并完成网站 ICP 备案与 App ICP 备案，获取 `粤ICP备XXXXXXXX号-XA`。
2. 在国内节点配置极简 HTTPS 反代，将 `/api/ios/*` 转发至现有 `zacks-api` 入口（**App Store Server Notifications V2 Webhook 仍保留走海外 Cloudflare 转发，APNs 仍从海外 VPS 直连苹果**）。
3. 仅修改 `ios/Config/Release.xcconfig` 中的 `API_BASE_URL`（以及 GitHub Variable `IOS_API_BASE_URL`），重打构建提交即可，**SwiftUI 与 Python 业务代码零重写**。

## 3. App Review 审核备注模板（解决中美时差 + 5.2.2 说明）

在 App Store Connect → `App Review Information` → `Notes` 中填写（中英双语更佳）：

```text
1. Timezone & Court Hours Notice:
This utility monitors public Shenzhen tennis court availability in Asia/Shanghai (UTC+8).
Most venues operate between 08:00 and 22:00 UTC+8. During Shenzhen overnight hours (00:00-08:00 UTC+8,
which coincides with US Pacific daytime), venues may legitimately show 0 open slots and display an
off-hours status banner.

2. Testing Push Notifications Anytime:
After signing in with Sign in with Apple and granting notification permission, go to
"我的 (Account) -> 给自己发一条测试推送 (Send Self-Test Push)". A real APNs alert will be delivered
to your test device within seconds. Long-press the notification on the lock screen to test the
background "暂停该日提醒 (Pause Date)" action.

3. Product Positioning & Non-Affiliation:
This app is a personal tennis scheduling and alert utility. Subscription tiers pay strictly for
alert frequency, rule limits, Time Sensitive notification priority, and native WidgetKit widgets.
We are not affiliated with any venue operator; users complete all bookings directly via each venue's
official channel.

4. Account Deletion:
Instant self-service account deletion (including Apple /auth/revoke) is available at
"我的 (Account) -> 删除账号并清除数据 (Delete Account)".
```

## 4. 审核演示录屏分镜（建议 60–90 秒，深圳白天录制）
1. 游客态打开 App：展示「噜噜」状态卡 + 31 家场馆实时空位列表 + 筛选「仅看有空场」。
2. 点开有空位的场馆详情：展示分日期场次 + 点击「一键复制订场小程序口令」震动反馈。
3. 切到「订阅」Tab：用 Sign in with Apple 一键登录 → 创建一条晚间盯场规则 → 点击「今天」快捷静音。
4. 切到「我的」Tab：展示 Pro 付费墙（StoreKit 2 Sandbox 7 天试用购买与恢复购买）→ 点「给自己发一条测试推送」→ 锁屏收到带网球提示音的通知并长按点「暂停该日提醒」。
5. 回到桌面：展示主屏幕小组件与锁屏小组件实时显示空位数。
