#!/usr/bin/env python3
"""增量抓取抖音新作品（图文 / 视频），拿最高清无水印档。

流程：
  1. 移动端分享页（iesdouyin）拦截 /web/api/v2/aweme/post/ 拿最新一页作品，
     与本地 抖音源/*/info.json 的 aweme_id 比对，找出新增。
     这个接口同时给出**精确点赞数**（PC 页面只显示「1.5万」这种模糊值）。
  2. 新增作品逐个打开 PC 端 https://www.douyin.com/note/<id>（图文）
     或 /video/<id>（视频）。
  3. 取图**优先读 DOM 里 <img> 的 currentSrc**：
       模板 tplv-dy-aweme-images:q75.webp 不带 :w:h 缩放参数，
       服务端直接返回原图分辨率（实测 2878×2160），无水印。
     React fiber 里的 url_list 反而常带 :1918:1440 缩放，所以只当兜底。
  4. 下载到 抖音源/<标题>/01.webp…，写 info.json。

2026-11 起的变化（别再走老路）：
  - PC /video/<id> 和 /note/<id> 都不再触发 /aweme/v1/web/aweme/detail/
  - 移动端 /share/video/<id> 分享页已废，返回「请尝试在抖音内观看」
  - fiber 里的 meta 常为 null，图片 url_list 带缩放参数
  - 能用的组合：移动端 user 列表接口（精确点赞）+ PC 页面 DOM 取原图 URL

用法（在仓库根目录执行）：
  python3 tools/fetch_new_works.py           # 只列出新增
  python3 tools/fetch_new_works.py --download # 下载
  python3 tools/fetch_new_works.py --download --ids 7713165483583516603

依赖：playwright（用系统 Chrome，不下载 Chromium）+ Pillow
"""
import asyncio
import datetime
import json
import os
import re
import sys
import urllib.request

from playwright.async_api import async_playwright

# 仓库根目录 = 本文件上一级（tools/ 的父目录）。不写死绝对路径，
# 换机器 clone 下来也能直接跑。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "抖音源")
# 系统 Chrome 路径，可用环境变量 CHROME_PATH 覆盖（Linux / Windows 用得上）
CHROME = os.environ.get("CHROME_PATH") or \
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SEC_UID = "MS4wLjABAAAAZpTz6a55SPliaMyIJZ20O5478KGwf_tF1YR2mYe_5yU"
MUA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
       "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HDRS = {"User-Agent": UA, "Referer": "https://www.douyin.com/"}

DO_DOWNLOAD = "--download" in sys.argv
# 直接指定作品 ID（列表接口被限流时用）：--ids 7706132517041007345,7705414332343686641
FORCE_IDS = []
if "--ids" in sys.argv:
    i = sys.argv.index("--ids")
    if i + 1 < len(sys.argv):
        FORCE_IDS = [x.strip() for x in sys.argv[i + 1].split(",") if x.strip()]

# 抖音图片模板优先级：数字越小越优先
#   0 = tplv-dy-aweme-images:q75.webp  无缩放 → 服务端返回原图分辨率（无水印）
#   1 = tplv-dy-aweme-images:...       带 :w:h 缩放（fiber 里常见）
#   2 = ~noop.jpeg                     封面原图（pcweb_cover）
#   3 = aweme-images-v2                旧模板
_TPL_ORIGINAL = re.compile(r"tplv-dy-aweme-images:q75\.webp")
_TPL_SCALED = re.compile(r"tplv-dy-aweme-images(?!:q75\.webp)")
_TPL_NOOP = re.compile(r"~noop\.jpeg")
_TPL_V2 = re.compile(r"aweme-images-v2")
# 从 URL 里抠资源 uri 当去重 key：
#   .../tos-cn-i-0813c000-ce/oIWFA4eq...~tplv-dy-aweme-images:q75.webp?...
_URI_RE = re.compile(r"/(tos-cn-[^/]+/[^~?]+)")


def parse_uri(url):
    """从抖音图片 URL 提取资源 uri（同一张图的不同模板共用这个 uri）"""
    m = _URI_RE.search(url or "")
    return m.group(1) if m else (url or "").split("?")[0]


def url_rank(url):
    """0 最好（原图无水印），数字越大越差"""
    if _TPL_ORIGINAL.search(url):
        return 0
    if _TPL_SCALED.search(url):
        return 1
    if _TPL_NOOP.search(url):
        return 2
    if _TPL_V2.search(url):
        return 3
    return 9


def parse_count(text):
    """「1.5万」→15000，「399」→399，「3.5w」→35000。解析不了返回 0"""
    if not text:
        return 0
    s = str(text).strip().replace(",", "")
    m = re.match(r"^([\d.]+)\s*([万wWkK]?)$", s)
    if not m:
        return 0
    n = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("万", "w"):
        n *= 10000
    elif unit == "k":
        n *= 1000
    return int(round(n))


def local_ids():
    """本地已归档的 aweme_id → 文件夹名"""
    out = {}
    for name in os.listdir(SRC):
        p = os.path.join(SRC, name, "info.json")
        if not os.path.exists(p):
            continue
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        aid = str(d.get("aweme_id") or "")
        if aid:
            out[aid] = name
    return out


def safe_name(desc, aweme_id, taken):
    """文件夹名：取 desc 前 40 字，去掉路径非法字符；空标题用日期兜底"""
    s = (desc or "").replace("\n", " ").strip()
    s = "".join(c for c in s if c not in '/\\:*?"<>|')
    s = s[:60].strip().rstrip(".")
    if not s:
        s = "未命名作品（%s）" % aweme_id
    base, i = s, 2
    while s in taken:
        s = "%s (%d)" % (base, i)
        i += 1
    return s


async def list_recent():
    """移动端分享页拿最新一页作品（含精确点赞）"""
    items = {}
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=CHROME, headless=True,
                                    args=["--disable-blink-features=AutomationControlled", "--no-sandbox"])
        ctx = await b.new_context(user_agent=MUA, viewport={"width": 390, "height": 844},
                                  is_mobile=True, has_touch=True, locale="zh-CN")
        await ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
        page = await ctx.new_page()

        async def on_resp(r):
            if "/web/api/v2/aweme/post/" in r.url:
                try:
                    d = await r.json()
                    for it in (d.get("aweme_list") or []):
                        aid = it.get("aweme_id")
                        if aid:
                            items.setdefault(aid, it)
                except Exception:
                    pass

        page.on("response", lambda r: asyncio.ensure_future(on_resp(r)))
        await page.goto(f"https://www.iesdouyin.com/share/user/{SEC_UID}",
                        wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(8000)
        for _ in range(6):
            await page.mouse.wheel(0, 2200)
            await page.wait_for_timeout(1800)
        await b.close()
    return items


async def detail(aweme_id, is_image):
    """打开 PC 作品页，取图片 / 视频 / 统计。

    图片以 DOM 的 currentSrc 为准（原图模板），fiber 只当兜底和补元数据。
    返回 {images, video_urls, meta, dom_stats, debug}
    """
    path = "note" if is_image else "video"
    out = {"images": [], "video_urls": [], "meta": {}, "dom_stats": {}, "debug": {}}
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=CHROME, headless=True,
                                    args=["--disable-blink-features=AutomationControlled", "--no-sandbox"])
        ctx = await b.new_context(user_agent=UA, viewport={"width": 1440, "height": 1000}, locale="zh-CN")
        await ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
        page = await ctx.new_page()
        await page.goto(f"https://www.douyin.com/{path}/{aweme_id}",
                        wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(7000)

        # 图文有多张时，点下一张让后面的图也进 DOM。
        # 每翻一页就抓一次，保证顺序 = 作品里的顺序（DOM 里预加载的顺序不一定对）。
        dom_imgs = []

        async def grab_dom():
            got = await page.evaluate("""() => Array.from(document.querySelectorAll('img')).map(el => ({
                src: el.currentSrc || el.src || '',
                w: el.naturalWidth || 0,
                h: el.naturalHeight || 0,
            }))""")
            for g in got:
                if g["w"] < 600:
                    continue
                if not re.search(r"douyinpic\.com|byteimg\.com", g["src"]):
                    continue
                if not re.search(r"tplv-dy-aweme-images|aweme-images-v2|~noop\.jpeg", g["src"]):
                    continue
                dom_imgs.append(g)

        await grab_dom()
        for _ in range(20):
            try:
                btn = await page.query_selector('button[data-e2e="arrow-right"], .swiper-button-next')
                if not btn:
                    break
                await btn.click(timeout=1200)
                await page.wait_for_timeout(800)
                await grab_dom()
            except Exception:
                break

        # fiber：补 meta（desc / statistics / 视频码率档）+ 图片顺序参考
        fiber = await page.evaluate("""() => {
            function fiberKey(el){ return Object.keys(el).find(k=>k.startsWith('__reactFiber$')); }
            let meta = null, imgs = [];
            const seen = {};
            for (const el of Array.from(document.querySelectorAll('img'))) {
                const fk = fiberKey(el); if (!fk) continue;
                let f = el[fk], depth = 0;
                while (f && depth < 60) {
                    const pr = f.memoizedProps;
                    if (pr && typeof pr === 'object') {
                        const arr = Array.isArray(pr.data) ? pr.data : (pr.data ? [pr.data] : []);
                        for (const x of arr) {
                            if (!x || typeof x !== 'object') continue;
                            const urls = x.url_list || x.urlList;
                            if (Array.isArray(urls) && urls.length && (x.width || x.uri)) {
                                const k = x.uri || urls[0];
                                if (!seen[k]) { seen[k] = 1;
                                    imgs.push({uri: x.uri || null, width: x.width || 0,
                                               height: x.height || 0, urls: urls.slice(0, 6)}); }
                            }
                            if (x.aweme_id && (x.desc !== undefined || x.statistics)) {
                                meta = {
                                    aweme_id: x.aweme_id, desc: x.desc || '',
                                    create_time: x.create_time || 0,
                                    statistics: x.statistics || {},
                                    author: x.author || {},
                                    aweme_type: x.aweme_type,
                                    duration: (x.video || {}).duration,
                                    video: x.video ? {
                                        bit_rate: (x.video.bit_rate || []).map(function(b){
                                            return {width: b.width, height: b.height, bit_rate: b.bit_rate,
                                                    gear_name: b.gear_name,
                                                    urls: ((b.play_addr || {}).url_list || []).slice(0, 2)};
                                        }),
                                        play: ((x.video.play_addr || {}).url_list || []).slice(0, 2),
                                    } : null,
                                };
                            }
                        }
                    }
                    f = f.return; depth++;
                }
            }
            return {meta: meta, imgs: imgs};
        }""")
        out["meta"] = fiber.get("meta") or {}

        # 统计：DOM 选择器（图文页也有效），模糊值后面会被移动端精确点赞覆盖
        out["dom_stats"] = await page.evaluate("""() => {
            const pick = (sels) => {
                for (const s of sels) {
                    const e = document.querySelector(s);
                    if (e) { const t = (e.textContent || '').trim(); if (t) return t; }
                }
                return '';
            };
            return {
                digg: pick(['[data-e2e="video-player-digg"]', '[data-e2e="like-count"]']),
                comment: pick(['[data-e2e="feed-comment-icon"]', '[data-e2e="comment-count"]']),
                collect: pick(['[data-e2e="video-player-collect"]', '[data-e2e="collect-count"]']),
                share: pick(['[data-e2e="video-player-share"]', '[data-e2e="share-count"]']),
            };
        }""")

        # 视频：DOM 里的 <video> 兜底（fiber 有 bit_rate 就用 fiber 的最高档）
        out["video_urls"] = await page.evaluate(
            """() => Array.from(document.querySelectorAll('video'))
                 .map(v => v.currentSrc || v.src || '').filter(Boolean)""")

        # ── 图片去重 + 排序 ──
        # 每个 uri 只留最优 URL（无缩放原图优先）；顺序按 DOM 首次出现顺序
        by_uri = {}
        order = []
        for g in dom_imgs:
            uri = parse_uri(g["src"])
            if not uri:
                continue
            cur = by_uri.get(uri)
            if cur is None:
                by_uri[uri] = {"uri": uri, "width": g["w"], "height": g["h"], "urls": [g["src"]]}
                order.append(uri)
            else:
                if g["w"] > cur["width"]:
                    cur["width"], cur["height"] = g["w"], g["h"]
                if g["src"] not in cur["urls"]:
                    cur["urls"].append(g["src"])
        # 同一个 uri 的 URL 按模板质量排序
        for uri in order:
            by_uri[uri]["urls"].sort(key=url_rank)

        # 如果 fiber 里有图片顺序，按它排（DOM 顺序偶尔会乱）
        fiber_uris = [parse_uri((im.get("urls") or [""])[0]) or im.get("uri")
                      for im in (fiber.get("imgs") or [])]
        fiber_uris = [u for u in fiber_uris if u]
        if fiber_uris:
            pos = {u: i for i, u in enumerate(fiber_uris)}
            order.sort(key=lambda u: pos.get(u, 999))

        images = [by_uri[u] for u in order]

        # DOM 一张没抓到（比如被登录弹窗挡住）→ 退回 fiber 的 url_list
        if not images:
            for im in (fiber.get("imgs") or []):
                urls = sorted((im.get("urls") or []), key=url_rank)
                if not urls:
                    continue
                images.append({"uri": im.get("uri") or parse_uri(urls[0]),
                               "width": im.get("width") or 0, "height": im.get("height") or 0,
                               "urls": urls})
            out["debug"]["fallback"] = "fiber"

        out["images"] = images
        out["debug"]["domImgs"] = len(dom_imgs)
        out["debug"]["fiberImgs"] = len(fiber.get("imgs") or [])
        await b.close()
    return out


def download(url, path):
    req = urllib.request.Request(url, headers=HDRS)
    with urllib.request.urlopen(req, timeout=300) as r:
        blob = r.read()
    with open(path, "wb") as f:
        f.write(blob)
    return len(blob)


def sniff(blob):
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if blob[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    return ".bin"


def id_time(aweme_id):
    """抖音 aweme_id 是雪花 ID：高 32 位就是发帖秒级时间戳。
    移动端精简接口不给 create_time 时用它兜底。"""
    try:
        return int(aweme_id) >> 32
    except Exception:
        return 0


def merge_stats(dom_stats, mobile_stats):
    """合并统计：点赞优先用移动端精确值，其余用 DOM 上的数字。
    PC 页面的点赞常是「1.5万」这种模糊值，移动端列表接口给的是精确整数。"""
    out = {}
    for k, src in (("comment_count", "comment"), ("collect_count", "collect"), ("share_count", "share")):
        n = parse_count((dom_stats or {}).get(src))
        if n:
            out[k] = n
    exact = (mobile_stats or {}).get("digg_count")
    if isinstance(exact, int) and exact > 0:
        out["digg_count"] = exact
    else:
        n = parse_count((dom_stats or {}).get("digg"))
        if n:
            out["digg_count"] = n
    return out


async def main():
    have = local_ids()
    print("本地已归档:", len(have), "条")
    items = await list_recent()
    if not items:
        print("列表接口没返回，重试一次…")
        await asyncio.sleep(3)
        items = await list_recent()
    print("线上最新页:", len(items), "条")
    if FORCE_IDS:
        for aid in FORCE_IDS:
            items.setdefault(aid, {"aweme_id": aid, "desc": "", "aweme_type": 68})
    new = []
    for aid, it in items.items():
        if aid not in have:
            ct = it.get("create_time") or id_time(aid)
            ds = datetime.datetime.fromtimestamp(ct).strftime("%Y-%m-%d") if ct else "?"
            new.append((aid, it))
            print("  ★ 新增", aid, ds, (it.get("desc") or "")[:40])
    if not new:
        print("没有新增作品。")
        return
    if not DO_DOWNLOAD:
        print("\n（只列清单，加 --download 才下载）")
        return

    taken = set(os.listdir(SRC))
    for aid, it in new:
        desc = it.get("desc") or ""
        is_image = bool(it.get("images")) or it.get("aweme_type") == 68
        print("\n" + "=" * 60)
        print("抓详情:", aid, "|", "图文" if is_image else "视频", "|", desc[:40])
        d = await detail(aid, is_image)
        imgs = d["images"]
        meta = d["meta"]
        if not imgs:
            print("  !! 没抓到图片，跳过 | debug:", d.get("debug"))
            continue
        print("  图片", len(imgs), "张，尺寸:",
              [(i["width"], i["height"]) for i in imgs][:6],
              "| debug:", d.get("debug"))

        name = safe_name(desc or meta.get("desc"), aid, taken)
        taken.add(name)
        outdir = os.path.join(SRC, name)
        os.makedirs(outdir, exist_ok=True)

        from PIL import Image
        import io
        files = []
        for idx, im in enumerate(imgs, 1):
            urls = im.get("urls") or []
            urls = sorted(urls, key=url_rank)   # 原图模板优先
            blob = None
            for u in urls:
                try:
                    req = urllib.request.Request(u, headers=HDRS)
                    with urllib.request.urlopen(req, timeout=300) as r:
                        blob = r.read()
                    break
                except Exception as e:
                    print("    下载失败", str(e)[:60])
            if not blob:
                continue
            ext = sniff(blob)
            fn = "%02d%s" % (idx, ext)
            open(os.path.join(outdir, fn), "wb").write(blob)
            w, h = Image.open(io.BytesIO(blob)).size
            files.append({"file": fn, "width": w, "height": h})
            print("    %s %dx%d %.0fKB" % (fn, w, h, len(blob) / 1024))

        # 视频作品：fiber 的 bit_rate 最高档 > DOM 的 currentSrc
        video = None
        if not is_image:
            best = None
            brs = ((meta.get("video") or {}).get("bit_rate") or [])
            if brs:
                brs = sorted(brs, key=lambda b: (b.get("bit_rate") or 0), reverse=True)
                best = (brs[0].get("urls") or [None])[0]
            if not best:
                best = ((meta.get("video") or {}).get("play") or [None])[0]
            if not best and d.get("video_urls"):
                best = d["video_urls"][0]
            if best:
                vfn = "video.mp4"
                try:
                    download(best, os.path.join(outdir, vfn))
                    video = {"file": vfn, "url": best}
                    print("    视频已下载:", vfn)
                except Exception as e:
                    print("    视频下载失败:", str(e)[:80])

        ct = meta.get("create_time") or it.get("create_time") or id_time(aid)
        stats = merge_stats(d.get("dom_stats"), it.get("statistics"))
        if not stats:
            stats = meta.get("statistics") or {}
        info = {
            "aweme_id": aid,
            "标题": name,
            "发布时间": datetime.datetime.fromtimestamp(ct).strftime("%Y-%m-%d") if ct else "",
            "create_time": ct,
            "作者": {
                "nickname": (meta.get("author") or {}).get("nickname") or "小天才.",
                "unique_id": "Xiaotiancaiylt",
                "sec_uid": SEC_UID,
                "signature": "阳谋无解\n抵制虐待动物",
            },
            "统计": stats,
            "类型": "图文" if is_image else "视频",
            "作品链接": "https://www.douyin.com/%s/%s" % ("note" if is_image else "video", aid),
            "媒体": {"kind": "image", "images": files},
            "live_photos": [],
        }
        if video:
            info["媒体"]["video"] = video
        json.dump(info, open(os.path.join(outdir, "info.json"), "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print("  ✓ 已写入", outdir)


if __name__ == "__main__":
    asyncio.run(main())
