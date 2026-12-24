<div align="center">
  <img src="docs/logo.png" width="112" alt="雲·备份">
  <h1>云微信备份</h1>
  <p><b>把微信里看不见的聊天记录，变成可查、可导出、可加密保存的明文。</b></p>
</div>

Windows 桌面应用。一键扫描本机微信数据 → 自动解密 → 会话按微信里的样子列出来，能搜、能复制、能整表导出成 Excel，也能挂定时任务做增量备份。

全程只读：不改动微信任何文件，不联网上传，密钥不出这台电脑。

> **仓库里不含任何微信数据。** 安装包也不含。所有数据都在使用者自己的机器上扫描、解密、存储。

![引导页](docs/screenshot-boot.png)

## 界面

| 会话列表 | 聊天记录 |
| --- | --- |
| ![会话列表](docs/screenshot-chats.png) | ![聊天记录](docs/screenshot-chat.png) |

![导出](docs/screenshot-export.png)

## 功能

| 能力 | 说明 |
| --- | --- |
| 自动发现账号 | 扫描 `xwechat_files` 下的全部微信账号，多开也能识别 |
| 扫描范围可选 | 自动查常见位置（几秒）／全盘逐层找／只扫勾选的磁盘，藏在深层的目录也能挖出来 |
| 免密解密 | 从微信进程内存取 SQLCipher 密钥，不需要输入密码、不需要管理员权限 |
| 增量入库 | 首次全量，之后只追加新消息，60 秒内跑完一轮 |
| 会话浏览 | 群聊/单聊分列，消息按时间轴排列，连续同人消息自动合并 |
| 全文搜索 | 中文逐字索引，两个字的关键词也在 20~70 ms 内出结果 |
| 单条复制 | 任意一条消息、或整段会话一键复制成纯文本 |
| 整库导出 | CSV / HTML / TXT / JSON 四种格式，流式写盘，24 万条的群也不会爆内存 |
| 导出加密 | 可选 AES-256 密码打包成 zip，加密后自动删除明文 |
| 定时备份 | 注册 Windows 计划任务，关掉窗口照常增量备份 |
| 缓存清理 | 设置页一键清掉扫描与抓密钥留下的临时文件，归档库、密钥、导出结果不动 |
| 退出即净 | 关窗口时把自己拉起的 WebView2 与后台子进程一并收掉，任务管理器不留残余 |

## 快速开始

### 方式一：直接用发行版

到 [Releases](../../releases) 下载 `云微信备份.exe`，双击即可，不需要装 Python。若 Releases 里还没有构建产物，用下面的「打包成单文件 exe」自己构建一次即可，产物同样是单文件。

首次打开是引导页，点「扫描微信」，接下来自动完成定位 → 取钥 → 解密 → 入库，进度实时显示。

微信数据不在默认位置的话，引导页上面可以把扫描范围切成「全盘」（每个盘逐层往下找）或「指定盘」（勾选要扫的磁盘）。全盘会慢一些，几块大盘大概几分钟。

### 方式二：从源码运行

```bash
git clone https://github.com/yunye88/yun-wechat-backup.git
cd yun-wechat-backup
pip install -r requirements.txt
python -m wxarchive.app
```

要求 Windows 10/11 + Python 3.10 以上，需要 WebView2 运行时（Win11 自带，Win10 一般随 Edge 装好）。

### 打包成单文件 exe

```bash
python -m PyInstaller --onefile --windowed --name "云微信备份" ^
  --icon "wxarchive\ui\web\assets\logo.ico" ^
  --add-data "<绝对路径>\wxarchive\ui\web;wxarchive/ui/web" ^
  --collect-all webview ^
  --hidden-import clr --hidden-import clr_loader --hidden-import pythonnet ^
  run.py
```

产物在 `dist\云微信备份.exe`，约 16 MB。

## 使用流程

1. **扫描** — 引导页点「扫描微信」，程序自己找数据目录和账号。
2. **解密** — 从微信进程读密钥，对数据库快照逐页解密，合并 WAL 后写入归档库。
3. **浏览** — 左侧选会话，右侧看消息；顶部搜索框可跨会话全文检索。
4. **导出** — 「导出」页选范围（全部会话 / 当前会话）、格式、是否加密，开始导出。

数据默认放在 exe 同级的 `data/`：

```
data/
  archive.db      归档库（明文 SQLite，约等于微信消息体量）
  keys.dat        密钥库（Windows DPAPI 加密，换账户/换机器解不开）
  exports/        导出文件
  auto_backup.bat 定时任务调用的批处理
  sync.log        同步流水（UTF-8）
```

定时备份由界面上的开关注册 Windows 计划任务（默认每 6 小时），到点执行 `data/auto_backup.bat`，它直接调用同目录上一级的 exe 做静默增量同步，关掉窗口也照常运行。

## 导出格式

| 格式 | 适用 |
| --- | --- |
| CSV | 默认。UTF-8 带 BOM，Excel / WPS / Numbers 双击直接开，一行一条消息 |
| HTML | 自包含样式，浏览器打开就能读，适合存档和打印 |
| TXT | 纯文本，适合喂给别的工具或做检索素材 |
| JSON | 结构化，方便二次开发 |

勾选「加密后导出」会要求输入密码，用 AES-256 打包成 zip；加密完成后明文不留在磁盘上。

## 工作原理

**取钥**：微信 4.x 用 SQLCipher4 存库，密钥在进程内存里。程序按特征串定位配置结构，读出 32 字节 key 和 16 字节 salt，成功后用 DPAPI 加密存到 `keys.dat`，后续不再重复抓取。

**解密**：直接连接原库会生成 `-wal` 文件，微信会判定库损坏并重建。所以先把 `.db` / `-wal` / `-shm` 复制到临时目录，只应用同世代已提交的 WAL 帧，再在副本上按 4096 字节一页地 AES-256-CBC 解密，HMAC 校验后拼回标准 SQLite。

**入库**：微信的消息表按 `Msg_<md5(用户名)>` 分散存放，正文多为 zstd 压缩的 protobuf 片段。解析出时间、发送者、类型、正文后写入统一的 `message` 表，同时建 `ix_msg_time` 索引和 FTS5 全文索引。

**搜索**：trigram 分词要求查询 ≥3 字符，两个字的词只能回退 `LIKE`，58 万条要 1.9 秒。改成中文逐字切分写入 contentless FTS5、查询时拼成短语做相邻匹配，两字查询降到 30~70 ms。

**界面**：pywebview 只负责开一个 WebView2 窗口，前端用 `fetch('/api/<方法>')` 调后端、用 SSE 收进度。不用 pywebview 的 JS 桥是因为它在 pythonnet 下会递归序列化原生属性崩溃。

## 目录结构

```
wxarchive/
  app.py            桌面壳：pywebview 窗口 + 本地 HTTP 服务
  version.py        版本号唯一来源（发版脚本改这里）
  cli.py            命令行入口
  core/
    crypto.py       SQLCipher4 逐页解密、WAL 合并、快照
    keyring.py      内存取钥 + DPAPI 密钥库
    locate.py       数据目录与账号发现
    content.py      zstd 解压、消息类型、中文分词
    schema.py       归档库 DDL 与 FTS 索引
    ingest.py       解密库 → 归档库入库
    sync.py         同步流水线
    export.py       导出内核（四种格式 + AES-256）
    schedule.py     Windows 计划任务
  ui/
    bridge.py       界面 API
    web/            index.html / style.css / app.js / assets
```

命令行也能用：

```bash
python -m wxarchive scan            # 列出账号与数据目录
python -m wxarchive keys            # 只取密钥，看诊断
python -m wxarchive sync            # 全流程同步
python -m wxarchive search 转账      # 全文搜索
python -m wxarchive show 群名        # 查看某个会话
python -m wxarchive schedule --status
```

## 版本与发版

版本号只有一个来源：[`wxarchive/version.py`](wxarchive/version.py)。界面上的版本、窗口标题、GitHub Release 的标签都从它推出来，不在别处写死。

发版一条命令，会自己升号、打包、提交、打标签、推上去、建 Release 并附上 exe：

```bash
python tools/release.py patch "修好了导出时缺图片"   # 日常修改   1.0.0 → 1.0.1
python tools/release.py minor "新增引导页扫描范围"   # 一批新功能 1.0.1 → 1.1.0
python tools/release.py major "换成新的归档引擎"     # 重大调整   1.1.0 → 2.0.0
```

细节写在 [RELEASING.md](RELEASING.md)。

## 隐私与安全

- **只读**：不写入微信目录，只复制快照。
- **不联网**：没有任何上传接口，全部计算在本机完成。
- **密钥**：明文密钥只在内存中存在，落盘一律经 Windows DPAPI 加密，绑定当前用户账户。
- **仓库干净**：`data/`、`*.exe`、日志、密钥文件全部在 `.gitignore` 中，不会被提交。

## 已知限制

- 仅支持微信 4.x，3.x 库结构不同。
- 图片、语音、视频只建索引，不复制原件，界面里显示为占位。
- 归档库未做 `VACUUM`，体积会略大于实际数据。
- 换电脑或重装系统后 `keys.dat` 解不开，需要重新扫描一次。

## 免责声明

本工具用于备份**你自己**的微信数据。请遵守当地法律法规，不要用它获取他人数据。因使用不当造成的后果由使用者自行承担。

## License

[MIT](LICENSE)