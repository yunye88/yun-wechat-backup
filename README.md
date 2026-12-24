<div align="center">
  <img src="docs/logo.png" width="108" alt="雲·备份">
  <h1>云微信备份</h1>
  <p><b>把微信里看不见的聊天记录，变成可查、可复制、可导出的明文。</b></p>

  ![release](https://img.shields.io/github/v/release/yunye88/yun-wechat-backup?color=5856d6&label=release)
  ![platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-5856d6)
  ![license](https://img.shields.io/badge/license-MIT-5856d6)
</div>

Windows 桌面程序。打开后扫描本机微信数据 → 自动取出密钥解密 → 会话按微信里的样子列出来，能搜、能单条复制、能挑时间段和数据类型导出成 Excel，也能挂定时任务做增量备份。归档再大也不怕：可选标准 ZIP 或 LZMA2 超级压缩，还能给数据包加一道密码。

全程只读，不联网。**仓库里和安装包里都不含任何微信数据**，程序装好后在你自己的机器上扫描、解密、存储。

![引导页](docs/screenshot-boot.png)

## 界面

深色跟随系统，按 Apple HIG 的分层灰阶做（`#1c1c1e` 窗口底 / `#2c2c2e` 卡片 / `#333336` 抬高层），正文对比度都在 4.5:1 以上。

> 下面几张图里的会话、联系人、聊天内容、密钥全是**虚构示例**，由 [`tools/make_docs_shots.py`](tools/make_docs_shots.py) 渲染生成——截图走的和真实运行完全相同的界面与接口，只是数据换成了假数据，所以仓库里看不到任何人的真实聊天记录和真实密钥。

| 会话列表 | 聊天记录 |
| --- | --- |
| ![会话列表](docs/screenshot-chats.png) | ![聊天记录](docs/screenshot-chat.png) |

| 扫描完成：选要看的数据 | 导出：类型、时间段、压缩方式 |
| --- | --- |
| ![扫描完成](docs/screenshot-onboard-done.png) | ![导出](docs/screenshot-export.png) |

| 导出页底部的密钥卡 | 设置 |
| --- | --- |
| ![密钥](docs/screenshot-keys.png) | ![设置](docs/screenshot-settings.png) |

## 功能

| 能力 | 说明 |
| --- | --- |
| 自动发现账号 | 扫描 `xwechat_files` 下的全部微信账号，多开也能识别 |
| 扫描范围可选 | 自动查常见位置（几秒）／全盘逐层往下找／只扫勾选的磁盘，藏在深层的目录也能挖出来 |
| 免密解密 | 从微信进程内存读 SQLCipher 密钥，不用输密码，不需要管理员权限 |
| 增量入库 | 首次全量，之后只追加新消息，一轮 60 秒左右 |
| 会话浏览 | 群聊与单聊分列，消息按时间轴排，连续同一个人说的话自动合并 |
| 全文搜索 | 中文逐字索引，两个字的词也在 20~70 ms 内出结果 |
| 单条复制 | 任意一条消息、或整段会话一键复制成纯文本 |
| 数据类型筛选 | 文字／图片／文件／链接／语音视频／表情／其他，七类各自计数，可多选；只影响浏览、搜索、导出的默认范围，归档库始终存全部消息 |
| 时间段筛选 | 全部／近 7 天／近 30 天／近一年／自定义起止日期，会话页和导出页共用一个时间段选择器，选完立刻显示这个范围有多少条 |
| 整库导出 | CSV / HTML / TXT / JSON 四种格式，流式写盘，24 万条的群也不爆内存 |
| 数据压缩 | 不压缩（只打进一个包）／标准 ZIP（约缩到 1/3~1/4）／超级压缩（LZMA2，纯文本常见缩到 1/10），按体积和时间自己取舍 |
| 密码加密 | 可选给数据包加 AES-256 密码，加密后明文不落盘；密码 + 超级压缩会先压成 `.tar.xz` 再塞进加密 zip |
| 密钥查看与导出 | 导出页列出库密钥的条数、账号、指纹；默认掩码，点「显示明文」才展全；也能一键导出成 txt/json，同样支持加密码 |
| 定时备份 | 注册 Windows 计划任务，关掉窗口照常增量备份 |
| 图片解密 | 2025-08 之后的图片需要单独取一次密钥，导出页点「抓取」即可 |
| 缓存清理 | 设置页一键清掉扫描与抓密钥留下的临时文件，归档库、密钥、导出结果不动 |
| 退出即净 | 关窗口时把自己拉起的 WebView2 和后台子进程一并收掉，任务管理器不留残余 |

## 下载与安装

### 直接用发行版

到 [Releases](../../releases/latest) 下载 `yun-wechat-backup-<版本>-windows-x64.exe`，双击就能跑，不需要装 Python。

首次打开是引导页：选扫描范围 → 点扫描 → 自动完成定位 → 取钥 → 解密 → 入库，环形进度和四个步骤实时显示。

微信数据不在默认位置时，把扫描范围切成**全盘**（每个盘逐层往下找）或**指定盘**（勾选要扫的磁盘）。代价说明白：一块用了 200 GB 的盘全盘扫约 2 分钟，四块盘加起来要几分钟，所以默认还是「自动」。

### 从源码运行

```bash
git clone https://github.com/yunye88/yun-wechat-backup.git
cd yun-wechat-backup
pip install -r requirements.txt
python -m wxarchive.app
```

要求 Windows 10/11 + Python 3.10 以上，需要 WebView2 运行时（Win11 自带，Win10 一般随 Edge 装好）。

### 自己打包成单文件 exe

```bash
python tools/release.py --build-only          # 打包到 dist\，同时复制到项目根和桌面
```

产物约 31 MB。打包参数写在 [`tools/release.py`](tools/release.py) 的 `PYINSTALLER_CMD` 里，也可以拿去手动跑。

## 使用流程

1. **扫描** — 引导页选范围，点「重新扫描」。
2. **解密** — 从微信进程读密钥，对数据库快照逐页解密，合并 WAL 后写进归档库。
3. **挑数据** — 扫描完成后勾选想先看的类型（文字／图片／文件……），这个选择只决定浏览和导出时默认带哪几类，归档库本身是完整的，随时能改。
4. **浏览** — 左边选会话，右边看消息；头部日期条可切「全部／近 7 天／近 30 天／近一年／自定义」，右边实时显示该范围内有多少条；顶部搜索框跨会话全文检索，`Ctrl/Cmd + K` 直达。
5. **导出** — 选范围（全部会话 / 当前会话）、数据类型、时间段、格式、压缩方式，决定是否加密码，然后开始导出。导出页底部还会列出密钥概况，方便换机器时把密钥一起带走。

数据放在 exe 同级的 `data/`：

```
data/
  archive.db      归档库（明文 SQLite，体积约等于微信消息体量）
  keys.dat        密钥库（Windows DPAPI 加密，换账户或换机器解不开）
  exports/        导出文件
  auto_backup.bat 定时任务调用的批处理
  sync.log        同步流水（UTF-8）
```

定时备份由设置页的开关注册 Windows 计划任务（默认每 6 小时），到点执行 `auto_backup.bat`，直接调用上一级的 exe 做静默增量同步，窗口关着也照常跑。

## 导出格式

| 格式 | 适用 |
| --- | --- |
| CSV | 默认。UTF-8 带 BOM，Excel / WPS / Numbers 双击直接开，一行一条消息 |
| HTML | 自包含样式，浏览器打开就能读，排版按微信聊天气泡来，适合存档和打印 |
| TXT | 纯文本，适合喂给别的工具或做检索素材 |
| JSON | 结构化，方便二次开发 |

导出前可以叠加两层筛选：**数据类型**（文字／图片／文件／链接／语音视频／表情／其他，多选）+ **时间段**（全部／近 7 天／近 30 天／近一年／自定义）。界面上会实时显示「这个范围里有多少条」，条数为 0 时会直接提示，不会导出个空文件。

导出后按需打包，三种压缩方式：

| 压缩 | 算法 | 典型效果 | 适合 |
| --- | --- | --- | --- |
| 不压缩 | ZIP_STORED | 只把多份文件装进一个包（1:1） | 想要最快，或者自己留着不占空间压力 |
| 标准 ZIP | Deflate | 缩到 1/3~1/4，双击就能打开 | 日常分享、给不装额外软件的人 |
| 超级压缩 | LZMA2（`.tar.xz`） | 纯文本常见缩到 1/10；68 MB 的 CSV 实测压到 9.5 MB（13.9%），耗时约 35 秒 | 长期归档、要往外寄的东西 |

勾选「加密后导出」会要求输入密码，用 AES-256 打包成 zip；加密完成后明文不留在磁盘上。密码和超级压缩可以叠加：先压成 `.tar.xz`，再以不压缩方式装进加密 zip，用 7-Zip / WinRAR 输入密码即可逐层打开。

## 密钥

归档库里的密钥用来解开微信原始数据库。换电脑、重装系统后 `keys.dat` 解不开（DPAPI 绑定当前账户），这时可以用导出页的密钥卡把密钥带走：

- 卡片上显示库密钥条数、微信账号、指纹（SHA-256 前 12 位），默认对密钥做掩码。
- 点「显示明文」展开完整密钥；点「导出密钥文件」生成一份 txt + json 清单，可选加 AES-256 密码。
- 密钥等同于微信数据库的钥匙，导出后只放在自己的设备上，不要发到聊天群里。

## 工作原理

**取钥**：微信 4.x 用 SQLCipher4 存库，密钥在进程内存里。程序按特征串定位配置结构，读出 32 字节 key 和 16 字节 salt，成功后用 DPAPI 加密存进 `keys.dat`，之后不再重复抓。

**解密**：直接连原库会生成 `-wal` 文件，微信会判定库损坏并重建。所以先把 `.db` / `-wal` / `-shm` 复制到临时目录，只应用同世代已提交的 WAL 帧，再在副本上按 4096 字节一页做 AES-256-CBC 解密，HMAC 校验后拼回标准 SQLite。

**入库**：微信的消息表按 `Msg_<md5(用户名)>` 分散存放，正文多是 zstd 压缩的 protobuf 片段。解析出时间、发送者、类型、正文后写进统一的 `message` 表，同时建 `ix_msg_time` 索引和 FTS5 全文索引。

**搜索**：trigram 分词要求查询 ≥3 字符，两个字的词只能回退 `LIKE`，58 万条要 1.9 秒。改成中文逐字切分写入 contentless FTS5、查询时拼成短语做相邻匹配后，两字查询降到 30~70 ms。

**界面**：pywebview 只负责开一个 WebView2 窗口，前端用 `fetch('/api/<方法>')` 调后端、用 SSE 收进度。不用 pywebview 的 JS 桥，是因为它在 pythonnet 下会递归序列化原生属性然后崩掉。

## 命令行

界面里能干的事，命令行也能干，适合放进脚本或计划任务：

```bash
python -m wxarchive scan              # 列出账号与数据目录
python -m wxarchive keys              # 只取密钥，看诊断
python -m wxarchive sync              # 全流程同步
python -m wxarchive search 转账        # 全文搜索
python -m wxarchive show 群名          # 查看某个会话
python -m wxarchive export --help     # 导出
python -m wxarchive schedule --status # 定时任务状态
```

## 目录结构

```
wxarchive/
  app.py            桌面壳：pywebview 窗口 + 本地 HTTP 服务 + 退出清理
  version.py        版本号唯一来源
  cli.py            命令行入口
  core/
    crypto.py       SQLCipher4 逐页解密、WAL 合并、快照
    keyring.py      内存取钥 + DPAPI 密钥库
    locate.py       数据目录与账号发现（含全盘/指定盘扫描）
    content.py      zstd 解压、消息类型、中文分词
    schema.py       归档库 DDL 与 FTS 索引
    ingest.py       解密库 → 归档库入库
    sync.py         同步流水线
    export.py       导出内核（四种格式 + 类型/时间筛选）
    pack.py         打包：ZIP / LZMA2 超级压缩 / AES-256 加密
    schedule.py     Windows 计划任务
  ui/
    bridge.py       界面 API
    web/            index.html / style.css / app.js / assets
tools/
  release.py        发版：升号 + 打包 + 提交 + 打标签 + 建 Release
```

## 隐私与安全

- **只读**：不写入微信目录，只复制快照。
- **不联网**：没有任何上传接口，全部计算在本机完成。
- **密钥**：明文密钥只在内存里存在，落盘一律经 Windows DPAPI 加密，绑定当前用户账户；界面上默认掩码显示，主动点了才展开。
- **仓库干净**：`data/`、`*.exe`、日志、密钥文件都在 `.gitignore` 里，不会被提交；README 里的截图全部由假数据渲染，不含任何人的真实聊天内容。

## 已知限制

- 仅支持微信 4.x，3.x 库结构不同。
- 图片、语音、视频只建索引，不复制原件；图片在 2025-08 之后需要额外取一次图片密钥，取不到时显示为占位。
- 归档库未做 `VACUUM`，体积会略大于实际数据。
- 超级压缩走单线程 LZMA2，几百 MB 的包要等几十秒到几分钟，导出卡片上会显示进度和最终压缩率。
- HTML 导出带图片时会把图片解密落地，体积可能到几百 MB，压缩收益有限（图片本身已经压过）；要小就选 CSV/TXT + 超级压缩。
- 换电脑或重装系统后 `keys.dat` 解不开，需要重新扫描一次。

## 版本与发版

版本号只有一个来源：[`wxarchive/version.py`](wxarchive/version.py)。窗口标题、界面上的版本、Release 标签都从它推出来，前端不写死。

发版一条命令，升号、打包、提交、打标签、推 GitHub、建 Release 并附上 exe 全做完：

```bash
python tools/release.py patch "修好了导出时缺图片"   # 日常修改   1.0.1 → 1.0.2
python tools/release.py minor "新增会话标签"         # 一批新功能 1.0.2 → 1.1.0
python tools/release.py major "归档库换新格式"       # 重大调整   1.1.0 → 2.0.0
```

判定标准：老用户升级后**要不要重做一遍**——要，是 major；不用但能感觉到变化，是 minor；几乎感觉不到，是 patch。细节见 [RELEASING.md](RELEASING.md)。

## 免责声明

本工具用于备份**你自己**的微信数据。请遵守当地法律法规，不要用它获取他人数据。因使用不当造成的后果由使用者自行承担。

## License

[MIT](LICENSE)