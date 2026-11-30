# 🎬 Bilibili / YouTube Subtitle Extractor

> 把一个视频链接变成**图文并茂的单文件 HTML**：按章节抓关键画面 + 字幕/转写文字，排好版，直接能读、能存、能进知识库。

给一个链接，出来一份这样的笔记：

```
标题 + 一句话总结
├── 核心结论（6~8 条）
├── 01 为什么要微调        ← 正文里嵌着关键帧
├── 02 提示词的天花板
├── ……
└── 附：这 N 张图是怎么来的（可溯源时间码）
```

---

## 最快用法：一句话，什么都不用装

**它不需要你打开终端。** 把视频链接粘给 AI，说清要什么，就行。

### 第一步：复制链接

在 B站 / YouTube 里点「分享 → 复制链接」，拿到类似这样的一串：

```
https://www.bilibili.com/video/BV1hbM9zrEwD
https://www.youtube.com/watch?v=Lt7KrFMcCis
```

### 第二步：粘给 AI，加上一句要求

**关键是要说「图文并茂」** —— 不说清楚，有些 AI 只会给你一段干巴巴的文字稿。

#### 场景一：只想转一个视频

```
帮我转写这个视频，生成一份图文并茂的笔记：
https://www.bilibili.com/video/BV1hbM9zrEwD
```

#### 场景二：想把整个合集都转了

合集有几十讲时会一讲一个文件，所以要说「整个合集」：

```
把这个合集转写了，每一讲生成一份图文并茂的笔记：
https://www.bilibili.com/video/BV12omoB4ExF
```

#### 场景三：想抓某个 UP 主主页下的所有视频

```
把这个 UP 主主页下面的视频都转写了，每个都生成图文并茂的笔记：
https://space.bilibili.com/123456789/video
```

#### 补充要求（可选，按需加）

| 你想要 | 就在话里加一句 |
|---|---|
| 只看某几讲 | 「只要 P3 到 P8」 |
| 画面要更清楚 | 「要 1080P 的画面」 |
| 每讲多截几张图 | 「每章多截几张图」 |
| 不要某讲 | 「P11 跳过」 |
| 存进知识库 | 「转完传进 IMA 的『蓝桥杯』文件夹」 |

### 第三步：等它跑完

一讲通常几分钟（取决于时长和有没有字幕）。跑完你会拿到一个 `.html` 文件，双击就能在浏览器里看。

---

## 效果长什么样

一篇 84 分钟的英文技术视频，产出：

| | |
|---|---|
| 篇幅 | 3,700 字（中文重述，术语保留英文） |
| 结构 | 9 个小节，每节配一张关键帧 |
| 图片 | 8 张，从 95 张候选帧里挑的 |
| 体积 | 1.08 MB（图全内嵌，单文件） |
| 体积来源 | 图片约 1 MB，样式代码不到 4 KB |

中文技术课一节 20~40 分钟，通常产出 2,000~4,000 字 + 6~10 张图。

---

## 为什么交付物是 HTML

**因为这个格式同时装得下文字和图片，而且是单个文件。**

| | Markdown | HTML（本项目的做法） |
|---|---|---|
| 图片 | 存的是相对路径，**一挪位置就全断**，在知识库里打开是一排空白方框 | base64 内嵌在文件里，图文一体，发给谁都不断 |
| 排版 | 靠阅读器自己解释，各家不一样 | 自带样式，打开就是设计好的样子 |
| 体积 | 小 | 一讲 0.5~2 MB（主要是图），照样很轻 |

所以它是目前最合适的「AI 生成的文档格式」——**一份文件，图文都在，打开就能读**。

### 刻意不加装饰

**这份 HTML 只用中性灰阶，没有彩色强调、没有图标、没有花哨的卡片。**

两个原因：

1. **体积和 token 都花在内容上**。样式代码不到 4 KB，剩下的全是图和字。
2. **颜色会替读者做判断**。一页里三处标红、五处高亮，等于什么都没强调。重点靠**字号、粗细、留白**就能立住。

需要视觉设计时再提要求（「这份做成深色主题」「重点用颜色标出来」），默认就是干净的排版。

---

## 核心特性

### 画面 + 文字，缺一不出

**没有「只出文本」的模式。** 抽帧是必经步骤——一篇文章没有画面，就退化成一份字幕稿。

每讲按章节分配抽帧，抽完用感知哈希去重，再从联系表里挑 6~10 张真正有信息量的。图像始终跟着章节走，不会出现「这段文字配了张无关的图」。

### 字幕优先，三次失败后先征求授权

官方 CC 字幕和平台 AI 字幕都可以由 Agent 自动提取，并按现有优先级选择。字幕连续尝试
三次仍失败时，程序只输出待处理分P和失败原因；**必须得到用户明确同意**，才会加上
`--allow-whisper` 进入本地转写。

跨视频串台（字幕接口返回了别的视频内容）用**词汇亲和度**识别：把字幕与标题/简介做余弦相似度，正常区间 0.57~0.73，低于阈值自动切换到本地转写。所以批量跑几十讲，也不用逐篇核对字幕对不对。

### 一期一个 HTML，不合并

**每讲一个独立文件，逐篇投递知识库。**

这样做的好处是检索友好：在知识库里看到的是「P01 / P02 / …」一排条目，点哪一集看哪一集，不用在几万字的长文档里翻。图片也能保持原始清晰度——合并成单文件会超过知识库的体积上限，被迫压图。

### 认证：三档，按「干预最少」排序

B站 AI 字幕必须登录才下发。登录方式有三档，`--login auto` 依次尝试：

| 档位 | 需要什么 | 特点 |
|---|---|---|
| **长期 token**（推荐） | 一次性粘贴 SESSDATA | 之后**永不再登录**，不依赖任何外部工具，随时 `token --forget` 撤销 |
| 借 Chrome 登录态 | Chrome + opencli 扩展 | 零配置，但要开浏览器、装扩展 |
| 手机扫码 | 手机 | 兜底；二维码自己画（纯 zlib 生成 PNG，不用第三方库） |

扫码走的是**一次性设备会话**：注销只影响这一份，手机和其它设备照常，跑完自动 logout + 覆写删除。
token 与「借 Chrome」属于**借用型凭证**：只读、只清本地缓存、**绝不调用注销接口**
（否则会把你从自己的浏览器里踢下线），代码里有两道闸门挡着。

> 为什么不能直接读 Chrome 的 cookie 库？Chrome 127+ 起 Cookie 用 app-bound 加密
> （`APPB` 密钥外层由 SYSTEM DPAPI 保护），非管理员身份解不开 —— 这是浏览器
> 故意堵死的路，不是本项目的取舍。所以要么用扩展借，要么手动粘一次。

### YouTube：自研解析，只依赖 1 MB

自己实现了 InnerTube player API 调用，不引入 yt-dlp 那 20 MB 的依赖：

| | |
|---|---|
| 元信息 | 2.4s |
| 字幕 | 1.6s（6.3 万字） |
| 视频下载 | 381 MB / 2.5 分钟（8 线程并发） |

选流时同分辨率优先取小体积编码（av01 比 avc1 省 60% 流量），下载用分片并发把单连接限速的影响消掉。详见 `src/youtube_client.py`。

### 中间产物可回收

一讲 20 分钟的视频，中间会用到几百 MB 的原片和音频。跑完一条命令清掉：

```bash
python tools/cleanup.py               # 预览各项能回收多少
python tools/cleanup.py --all --yes   # 执行（进回收站，可恢复）
```

只删「对应笔记已写完」的原视频、临时音频、没被引用的候选帧。成品、转写缓存、模型一律不动。

---

## 自己跑

如果你想在本机直接跑，或者要批量处理几十讲：

```bash
git clone https://github.com/Xiaopeng212321414321413231/bilibili-youtube-subtitle-extractor
cd bilibili-youtube-subtitle-extractor
python src/bili_auth.py token --set      # 粘一次 SESSDATA，之后不用再登录
```

```bash
# 探测：哪些分P有字幕、多少时长（3 秒，不下载任何东西）
python -m src.bili_notes BV1hbM9zrEwD --probe

# 只要音频（不取字幕、不抽帧，零第三方依赖）
python extract_bilibili.py BV1hbM9zrEwD --audio-only --pages 1-3

# 跑整个合集：下载 → 抽帧 → 取字幕 → 分章 → 素材包
python -m src.bili_notes BV1hbM9zrEwD --pages 1-17 --frames 5 --cols 5

# 一讲一个 HTML
python tools/split_notes.py --bv BV1hbM9zrEwD

# 清中间产物
python tools/cleanup.py
```

> 登录已经有 token 就不必再管；没有 token 时跑到需要登录会自动出二维码，手机扫一下就行。

**给 AI agent 用**：`SKILL.md` 是完整的操作说明（怎么调、边界在哪、为什么这么设计），读完不需要再翻源码。

---

## 项目结构

```
src/
  bili_http.py         零依赖 HTTP 层（urllib 版 Session，替代 requests）
  bili_subtitle.py     B站字幕（标准库 + WBI 签名，不依赖第三方 SDK）
  bili_auth.py         登录：长期 token / 借 Chrome / 扫码
  qr_min.py            零依赖二维码（纯 zlib 生成 PNG，不用 qrcode/Pillow）
  bili_frames.py       下载视频流、按章节抽帧、感知哈希去重、联系表
  bili_notes.py        编排：字幕→分章→抽帧→底稿
  youtube_client.py    YouTube：InnerTube 解析 + 分片并发下载
  md_to_html.py        笔记 md → 单文件 HTML（图片 base64 内嵌）
tools/
  split_notes.py       合集 → 一期一个 HTML
  notes_from_local.py  本地 mp4 + srt → 同构素材（不碰任何平台 API）
  cleanup.py           清中间产物（默认 dry-run）
  safe_delete.py       安全删除：六道保护，走回收站
  ima_put.py           传文件到 IMA 知识库
```

---

## 依赖

**核心零依赖**：登录（token / 扫码）、WBI 签名、AI 字幕、音频下载只用 Python 标准库，
`git clone` 之后不用 `pip install` 就能跑。

按需开启的可选能力（见 `requirements.txt` 注释）：

```bash
pip install av                 # 抽帧（做图文笔记需要）
pip install faster-whisper     # 无字幕时本地转写（默认关闭）
pip install opencc-python-reimplemented   # 繁简转换更准（内置 392 字兜底）
pip install send2trash         # 删中间产物走回收站
pip install websockets         # 从 Chrome 借登录态（opencli 扩展那条路）
pip install -r requirements-youtube.txt   # 只有 YouTube 需要（curl_cffi 1MB）
```

**不需要 ffmpeg**：抽帧走 PyAV，音频走平台自己的流。**也没有 yt-dlp**。

全部依赖都是 MIT 兼容的宽松许可证（本项目刻意避开 GPL，例如不用 `bilibili-api-python`、不用 `zhconv`）。

---

## 自检

```bash
python selftest_subtitle.py            # 92 项离线测试（签名/三次重试/授权/缓存/会话/焚毁）
python tools/cleanup.py                # 磁盘占用体检（只看不删）
```

---

## 许可证

MIT。见 [LICENSE](LICENSE)。

## 免责与使用边界

- 仅供**个人学习与研究**：把公开视频转成文字和图，便于检索和复习。
- **不要再分发**转写内容或截图。视频版权归原作者，笔记自己看没问题，公开发布请先获得授权。
- 请遵守平台服务条款。本项目不绕过付费墙、不破解加密内容，只读取公开可访问的字幕与画面。
- 字幕/转写均为**机器生成**，可能有错。写进笔记的事实请以视频为准。
