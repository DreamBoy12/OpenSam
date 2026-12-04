# 已连接平台图标

用于 SAM 名称前的接入标识，保持原色，只显示对应通道确认在线的平台。

2026-10-28 从本机已安装应用的公开图标资源生成 96 × 96 PNG：

- `dingtalk.png`：`/Applications/DingTalk.app/Contents/Resources/AppIcon.icns`，bundle ID `com.alibaba.DingTalkMac`。
- `feishu.png`：`/Applications/Lark.app/Contents/Resources/app.icns`，bundle ID `com.bytedance.macos.feishu`。

使用 `sips -s format png` 解码并 `sips -Z 96` 缩小，透明度和原配色保留。图标及商标归对应平台所有，仅用于标识接入平台，不表示 SAM 是其官方产品。Better Icons 用于候选检索，最终采用用户本机实际 App 图标。运行时从本地 Bundle 加载，不依赖平台 App 是否安装或远程图片请求。
