# tools/ — 归档流水线

这个目录放「把新作品抓下来」的脚本。构建和展示在 `scripts/`，两边合起来是一条完整的流水线：

```
抖音 / 小红书
     ↓  tools/fetch_new_works.py（抓原图、写 info.json）
抖音源/ 、小红书源/
     ↓  scripts/build_library.py（生成缩略图、算裁边、写 data/library.js）
data/library.js
     ↓  scripts/build_index.py（生成人类可读清单）
INDEX.md + 站点
```

---

## fetch_new_works.py

增量抓取抖音新作品。**只抓没归档过的**，已归档的按 `aweme_id` 跳过。

### 用法

```bash
# 1. 先看有没有新的（不下载）
python3 tools/fetch_new_works.py

# 2. 确认后下载
python3 tools/fetch_new_works.py --download

# 3. 列表接口被限流时，直接指定作品 ID
python3 tools/fetch_new_works.py --download --ids 7713165483583516603,7706132517041007345
```

跑完记得重建站点数据：

```bash
python3 scripts/build_library.py
python3 scripts/build_index.py
```

### 依赖

```bash
pip install playwright Pillow
```

浏览器用**系统 Chrome**，不下载 Playwright 自带的 Chromium（那个要额外几百 MB）。路径默认是 macOS 的
`/Applications/Google Chrome.app/...`，别的系统用环境变量覆盖：

```bash
CHROME_PATH=/usr/bin/google-chrome python3 tools/fetch_new_works.py
```

---

## 为什么取图逻辑长这样

抖音的公开数据路径在 2025 年底到 2026 年初收紧了三次，现在能用的组合只剩一套。这些结论都是实测出来的，不是猜的：

| 曾经的路径 | 现状 |
|---|---|
| `aweme/v1/web/aweme/detail/` 详情接口 | **已失效**，PC 的 `/video/<id>` 和 `/note/<id>` 都不再触发 |
| 移动端 `/share/video/<id>` 分享页 | **已废**，返回「请尝试在抖音内观看」 |
| React fiber 里的 `url_list` | 还能拿到，但**常带 `:1918:1440` 缩放参数**，是缩水版 |
| 移动端 user 列表接口 | **仍可用**，免登录，首屏 15 条，而且给**精确点赞数** |

所以现在的做法是：

1. **找新增 + 精确点赞** → 移动端 `iesdouyin.com/share/user/<sec_uid>`，拦 `/web/api/v2/aweme/post/`
2. **取原图** → 打开 PC 作品页，读 DOM 里 `<img>` 的 `currentSrc`
3. **元数据兜底** → 列表接口的 `desc` / `create_time` / `statistics`，加 DOM 上的评论收藏转发

第 2 步是关键。`currentSrc` 用的模板是：

```
...~tplv-dy-aweme-images:q75.webp?biz_tag=...
```

**这个模板不带 `:w:h` 缩放参数**，服务端直接返回原图分辨率。实测一条 2878×2160 的图，下载下来和之前归档的版本 **md5 完全一致**——也就是说这条路径不会降画质。

而 fiber 里那条是：

```
...~tplv-dy-aweme-images-v2:1918:1440:q75.webp
```

1918×1440，明显缩过。所以脚本里 `url_rank()` 把无缩放模板排第一，fiber 那条只当备选。

> 顺带一句实话：这是抖音给的**无水印最高档**，q75 WebP 有损编码，不是无损原始文件。改模板参数去要更高清会返回 403（签名和模板绑定），试过了。

### 图文多图的顺序问题

多图作品要**边点右箭头边抓**：每翻一页抓一次 DOM，新出现的图追加在后面。这样顺序就是作品里的顺序。

不能等所有图都加载完再一次性抓——DOM 里预加载的顺序不保证对。脚本里另有一层保险：如果 fiber 恰好给了图片列表，就用它的顺序重排。

---

## 统计数字怎么取

两个来源，各有各的坑：

| 数字 | 来源 | 坑 |
|---|---|---|
| 点赞 | 移动端列表接口 | 精确整数，比如 14845 |
| 点赞（备选） | PC 页面 DOM | 只给「1.5万」这种模糊值 |
| 评论 / 收藏 / 转发 | PC 页面 DOM | 数量级小的时候是精确的 |

`merge_stats()` 的规则：点赞优先用移动端精确值，其余用 DOM。所以站点上显示的 14845 是真数，不是 1.5 万取整。

---

## 没有归档进来的脚本

`.workbuddy-ai/scripts/` 里还有 9 个历史脚本（`fetch_logged_in.py`、`fill_gaps.py`、`scroll_list.py` 等），那是 2025 年 10 月为了凑齐最初 61 部作品写的，全部依赖扫码登录态、逻辑也过期了。没有搬进来，因为它们对别人没用，反而误导。

需要登录态的脚本都指向 `.workbuddy-ai/browser-profile/`，那个目录（登录 cookie）**永远不进版本库**。

---

## 和 video-parse 的关系

[`poboll/video-parse`](https://github.com/poboll/video-parse) 是通用解析器，支持抖音和小红书，有统一的 Platform 抽象和测试。

这里不是它的替代品，是**这个仓库专用的流水线**：写死小天才的 `sec_uid`、按作品标题建文件夹、直接产出 `info.json` 和站点数据。

要解析别人的作品，用 video-parse；要维护这个归档站，用这里。
