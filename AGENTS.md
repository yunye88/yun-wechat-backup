# 给 AI 助手看的项目约定

## 每次改完代码都必须做的事

1. **升版本号并发版**，别把改动留在本地。改动分三类：
   - 修 bug、调文案、改样式、补文档 → `python tools/release.py patch "改了什么"`
   - 加功能、加选项 → `python tools/release.py minor "加了什么"`
   - 归档库结构变更、老档案需要重建、用法跟以前不一样 → `python tools/release.py major "动了什么"`
   - 只改了文档不想重新打包：加 `--no-build`
2. 发版脚本会自己改 `wxarchive/version.py`、打包、提交、打 tag、推 GitHub、建 Release 并传 exe。不要手改版本号，也不要手打 tag。
3. 发完在回复里说清楚：新版本号、Release 地址、这次改了什么。

## 硬约束

- **仓库里不能出现任何微信数据**。`data/`、`*.exe`、日志、`keys.dat` 都在 `.gitignore` 里，这条不能破。安装包里也不能塞数据，程序装好后自己扫描。
- **版本号唯一来源是 `wxarchive/version.py`**。界面、窗口标题、Release 标签都从这里推，前端不许写死。
- **UI 按 Apple HIG**：深色不用纯黑（`#1c1c1e` 底、`#2c2c2e` 卡片、`#333336` 抬高层），跟随系统不给应用内亮暗开关，正文对比度 ≥ 4.5:1，内容层不用毛玻璃。
- **中文优先**。代码注释、界面文案、README、Release 说明都用中文。

## 改代码前先看

- 界面：`wxarchive/ui/web/`（index.html / style.css / app.js），无框架，原生 JS
- 桥：`wxarchive/ui/bridge.py`，新增后端方法不用注册路由，`<Api 方法名>` 自动映射到 `/api/<方法名>`
- 定位微信目录：`wxarchive/core/locate.py`
- 桌面壳与退出清理：`wxarchive/app.py`

## 验收方式

改完界面要用真截图看，别只看代码：

```bash
# 1. 起一个没有窗口的临时服务（自己写 tools/serve_tmp.py，用完删）
python tools/serve_tmp.py
# 2. 用本机 Edge 截深色图（playwright，channel="msedge"，color_scheme="dark"）
#    注意：每个 URL 必须新开 page，同一个 page 只改 hash 不会重新加载
```

改完 exe 相关逻辑，要实机起一次、点关闭、再查任务管理器确认没有残留进程。