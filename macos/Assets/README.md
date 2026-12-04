# SAM 应用图标

v1.1.1 使用深色圆角底板、紫青色光环，与欢迎区 Orb 及原生环形标识形成同一视觉身份。图标不表达在线或任务状态；这些仍以服务面板为准。

v1.1.2 将应用命名为 SAM，图标保持。历史生成提示词、源图文件名和 ICNS 资源名称保留，实际应用入口为 `macos/dist/SAM.app`。

- 源文件：[HarnessIcon.png](HarnessIcon.png)，1254 × 1254 RGBA，四角透明。
- 来源：2026-10-27 使用内置 imagegen 生成；未复制第三方图标库素材。
- 完整生成提示词：[icon-prompt.txt](icon-prompt.txt)。提示词期望 1024 方图，实际生成尺寸为 1254 方图，保留原图，打包时缩放。
- 维护：替换此源文件后运行 `bash macos/build.sh`。`build-icon.sh` 用系统 sips 生成 16、32、128、256、512 pt 的 1x/2x PNG，iconutil 打包至 App 的 `Contents/Resources/Harness.icns`，Info.plist 通过 `CFBundleIconFile=Harness` 引用。
- 中间尺寸与 ICNS 属于构建产物，位于忽略目录；只跟踪原图、提示词和构建脚本。无需新增运行时依赖或网络请求。

修改图标后需重新构建、签名并正常退出旧版再启动新版，避免覆盖运行中的 App。图标更换不改变应用标识、用户偏好、配置、权限或数据库。

## cyberSAM 浅色 AI 球图标

cyberSAM 沿用浅色圆角底板。v1.19.1 将中央图案更新为 App 内待命 AI 球的静态形象，使用浅色球心、紫青连续光晕与两只深色竖眼。双眼按小尺寸略微加宽。

- 源文件：[CyberSAMIcon.png](CyberSAMIcon.png)，1254 × 1254 RGBA，四角透明。
- 生成方式：从任意目录运行 `python3 /path/to/generate_cybersam_icon.py`（NumPy + Pillow）。默认更新脚本旁的源 PNG，也可传入其他输出路径预览。构建直接使用跟踪的 PNG。
- 使用方式：`bash macos/build-cybersam.sh` 会把 `HARNESS_ICON_SOURCE` 指向本文件，产出 `Contents/Resources/cyberSAM.icns`；`bash macos/build.sh` 仍使用 `HarnessIcon.png`，SAM 图标不变。
- 验收：打包后从 ICNS 检查 16、32、64 px 的两只眼睛及 128、256 px 的光晕。
