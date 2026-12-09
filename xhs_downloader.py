"""
小红书无水印图片 / 视频 / Live 图下载器

用法：
    1. 把分享文本 / 链接粘贴到 input.txt（每行一条，可以直接粘贴 App 里“复制链接”得到的整段文字）
    2. 运行：python xhs_downloader.py
    3. 文件保存在 output/<标题>_<笔记ID>/ 下
       图文笔记：01.jpg、02.jpg…，Live 图另有 01_live.mp4 等动态视频（网页只提供无声版本）；
       视频笔记：video.mp4 + cover（封面）
       每个文件夹里的 meta.json 记录作者、正文等信息和下载完成标志，
       再次运行时已完成的笔记会直接跳过，没下完的会接着下载缺少的文件。

可选：如果遇到“需要登录”而拿不到数据，把浏览器里 xiaohongshu.com 的 Cookie 粘贴到 cookie.txt。
只依赖 Python 标准库。

整体流程：
    input.txt → extract_urls 找出链接 → resolve_note_url 展开短链得到笔记ID和 xsec_token
    → find_existing 已下载完就跳过 → fetch_note 打开笔记页、读出 __INITIAL_STATE__
    → download_note_files 下载原图 / 原视频 / Live 视频 → write_meta 写 meta.json
"""

import gzip
import http.cookiejar
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

# ================================================================ 配置

BASE_DIR = Path(__file__).resolve().parent
INPUT_FILE = BASE_DIR / "input.txt"
OUTPUT_DIR = BASE_DIR / "output"
COOKIE_FILE = BASE_DIR / "cookie.txt"
META_NAME = "meta.json"

UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REFERER = "https://www.xiaohongshu.com/"

# 原图 CDN，按顺序尝试
IMAGE_HOSTS = [
    "https://sns-img-bd.xhscdn.com/",
    "https://ci.xiaohongshu.com/",
    "https://sns-img-qc.xhscdn.com/",
]

# 原视频 CDN，按顺序尝试（后两个测试时速度较慢）
VIDEO_HOSTS = [
    "https://sns-video-bd.xhscdn.com/",
    "https://sns-video-al.xhscdn.com/",
    "https://sns-bak-v1.xhscdn.com/",
    "https://sns-video-qc.xhscdn.com/",
    "https://sns-video-hw.xhscdn.com/",
]

URL_RE = re.compile(
    r"https?://(?:www\.)?(?:xhslink\.(?:com|cn)|xiaohongshu\.com|rednote\.com)/[^\s，。！!？?【】\"'<>]*"
    r"(?:\?[^\s，。！？【】\"'<>]*)?",
    re.I,
)
# 笔记页路径：/explore/ID、/discovery/item/ID、/search_result/ID、/user/profile/用户ID/ID
NOTE_ID_RE = re.compile(
    r"/(?:explore|discovery/item|item|search_result|user/profile/[0-9a-f]{24})/([0-9a-f]{24})",
    re.I,
)


# ================================================================ 工具

def show_path(p: Path) -> str:
    """打印用：在项目目录内就显示相对路径，否则显示完整路径。"""
    try:
        return str(p.resolve().relative_to(BASE_DIR))
    except ValueError:
        return str(p)


def safe_name(s: str, limit: int = 40) -> str:
    """把标题变成合法的 Windows 文件夹名。"""
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", s).strip(" ._")
    return s[:limit] or "untitled"


def fmt_time(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def to_int(v):
    """互动数一般是数字字符串；遇到“1万+”这类就原样保留。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return v or 0


def get_token(url: str) -> str:
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("xsec_token", [""])[0]


# ================================================================ 网络

_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def load_cookie() -> str:
    if not COOKIE_FILE.exists():
        return ""
    # 从浏览器复制时可能带换行，请求头里不能有换行
    return " ".join(COOKIE_FILE.read_text(encoding="utf-8").split())


def http_get(url: str, ua: str = UA_DESKTOP, referer: str = "", cookie: str = "",
             retries: int = 3, timeout: int = 20) -> tuple[str, int, bytes]:
    """GET 一个地址，返回 (最终地址, 状态码, 内容)。失败自动重试。"""
    headers = {
        "User-Agent": ua,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept-Encoding": "gzip",
    }
    if referer:
        headers["Referer"] = referer
    if cookie:
        headers["Cookie"] = cookie
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with _opener.open(req, timeout=timeout) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return resp.geturl(), resp.status, data
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(1 + i)
    raise RuntimeError(f"请求失败: {url} ({last_err})")


def download_file(url: str, path: Path, timeout: int = 30) -> int:
    """流式下载 mp4 到 path，边下边显示进度，返回字节数。
    先写 .part 临时文件，核对 Content-Length 和 mp4 文件头，都没问题才改名。"""
    tmp = path.with_name(path.name + ".part")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA_DESKTOP, "Referer": REFERER})
        with _opener.open(req, timeout=timeout) as resp, open(tmp, "wb") as f:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while chunk := resp.read(256 * 1024):
                f.write(chunk)
                done += len(chunk)
                if total:
                    print(f"\r      {done / 1048576:.1f} / {total / 1048576:.1f} MB "
                          f"({done * 100 // total}%)", end="", flush=True)
            print("\r" + " " * 50 + "\r", end="")
        if total and done != total:
            raise RuntimeError(f"文件不完整 {done}/{total} 字节")
        with open(tmp, "rb") as f:
            if f.read(12)[4:8] != b"ftyp":
                raise RuntimeError("下载到的不是 mp4 文件")
        tmp.replace(path)
        return done
    finally:
        tmp.unlink(missing_ok=True)  # 成功时已改名，这里只清理失败留下的临时文件


# ================================================================ 链接解析

def extract_urls(text: str) -> list[str]:
    """从分享文本里找出所有小红书链接（去重，保持顺序）。"""
    urls = []
    for m in URL_RE.finditer(text):
        u = m.group(0).rstrip(".,，。)")
        if u not in urls:
            urls.append(u)
    return urls


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def resolve_note_url(url: str) -> tuple[str, str]:
    """返回 (笔记ID, 带 xsec_token 的完整链接)。短链会被展开。"""
    m = NOTE_ID_RE.search(url)
    if m:
        return m.group(1), url
    if "xhslink." not in url.lower():
        raise RuntimeError("不是单篇笔记的链接（可能是用户主页或搜索列表），已跳过")
    # 短链：只取第一跳的 302 Location，再往后跳会被带到登录页
    req = urllib.request.Request(url, headers={"User-Agent": UA_MOBILE})
    try:
        urllib.request.build_opener(_NoRedirect).open(req, timeout=15)
        raise RuntimeError("短链没有跳转")
    except urllib.error.HTTPError as e:  # 禁止自动跳转后，302 会以 HTTPError 的形式抛出
        loc = e.headers.get("Location", "")
    m = NOTE_ID_RE.search(loc)
    if not m:
        raise RuntimeError(f"无法从短链解析笔记ID: {loc or url}")
    return m.group(1), loc


# ================================================================ 笔记页面解析

def parse_initial_state(html: str) -> dict:
    """页面把笔记数据写在 window.__INITIAL_STATE__ 里；它是 JS 对象，要把 undefined 换成 null。"""
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*(.*?)</script>", html, re.S)
    if not m:
        raise RuntimeError("页面中没有找到 __INITIAL_STATE__")
    raw = re.sub(r"\bundefined\b", "null", m.group(1).strip().rstrip(";"))
    return json.loads(raw)


def find_note(state: dict, note_id: str) -> dict | None:
    # 手机版网页
    try:
        n = state["noteData"]["data"]["noteData"]
        if n and n.get("imageList") is not None:
            return n
    except (KeyError, TypeError):
        pass
    # 电脑版网页
    try:
        m = state["note"]["noteDetailMap"]
        if note_id in m:
            return m[note_id]["note"]
        for v in m.values():
            if v.get("note", {}).get("imageList"):
                return v["note"]
    except (KeyError, TypeError, AttributeError):
        pass
    return None


def fetch_note(note_id: str, full_url: str) -> dict:
    """打开笔记页面，返回笔记数据。先试手机版（不用登录），再试电脑版。"""
    token = get_token(full_url)
    query = urllib.parse.urlencode({"xsec_token": token, "xsec_source": "app_share"}) if token else ""
    cookie = load_cookie()
    attempts = [
        (f"https://www.xiaohongshu.com/discovery/item/{note_id}?{query}", UA_MOBILE),
        (f"https://www.xiaohongshu.com/explore/{note_id}?{query}", UA_DESKTOP),
    ]
    last = ""
    for url, ua in attempts:
        try:
            final, _, data = http_get(url, ua=ua, cookie=cookie)
            if "/login" in final or "/404" in final:
                last = f"被重定向到 {final.split('?')[0]}"
                continue
            note = find_note(parse_initial_state(data.decode("utf-8", "ignore")), note_id)
            if note and (note.get("imageList") or note.get("video")):
                return note
            last = "页面里没有图片或视频数据（可能需要登录）"
        except Exception as e:  # noqa: BLE001
            last = str(e)
    raise RuntimeError(last + "；可尝试在 cookie.txt 中填入登录后的 Cookie")


# ================================================================ 图片

def image_key(img: dict) -> str:
    """取图片在 CDN 上的原始 key（例如 notes_pre_post/1040g...），用它拼原图地址就没有水印。"""
    if img.get("fileId"):
        return img["fileId"]
    if img.get("traceId"):
        return img["traceId"]
    url = img.get("urlDefault") or img.get("url") or ""
    if not url and img.get("infoList"):
        url = img["infoList"][0].get("url", "")
    # 从带水印的地址反推：去掉 !处理参数，再去掉开头的 时间戳/签名 两段
    parts = urllib.parse.urlparse(url).path.lstrip("/").split("!")[0].split("/")
    if len(parts) >= 3 and re.fullmatch(r"\d{12}", parts[0]):
        parts = parts[2:]
    return "/".join(parts)


def sniff_ext(data: bytes) -> str | None:
    """按文件头判断图片格式（服务器给的 Content-Type 不可靠）。"""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def download_image(key: str) -> tuple[bytes, str]:
    """下载原图，返回 (内容, 扩展名)。"""
    candidates = [h + key for h in IMAGE_HOSTS]
    # 原图可能是 HEIC 等格式，让 CDN 转成 jpg/png
    candidates += [
        f"https://ci.xiaohongshu.com/{key}?imageView2/2/format/jpg/q/100",
        f"https://ci.xiaohongshu.com/{key}?imageView2/2/format/png",
    ]
    for url in candidates:
        try:
            _, status, data = http_get(url, referer=REFERER, retries=2)
        except RuntimeError:
            continue
        ext = sniff_ext(data)
        if status == 200 and ext and len(data) > 1024:
            return data, ext
    raise RuntimeError(f"所有原图地址都下载失败: {key}")


# ================================================================ 视频 / Live 图

def stream_urls(stream: dict, codecs=("h264", "h265")) -> list[str]:
    """从 stream 字典里取出所有播放地址：分辨率高的优先，同分辨率按 codecs 顺序。
    默认 h264 在前，因为 Windows 自带播放器不装扩展就放不了 h265。"""
    streams = [s for codec in codecs for s in (stream.get(codec) or [])]
    streams.sort(key=lambda s: (s.get("width") or 0) * (s.get("height") or 0), reverse=True)
    urls = []
    for s in streams:
        for u in [s.get("masterUrl")] + (s.get("backupUrls") or []):
            if u and u not in urls:
                urls.append(u)
    return urls


def video_candidates(video: dict) -> list[tuple[str, bool]]:
    """返回 [(地址, 是否无水印)]：originVideoKey 拼出的原视频在前，网页的转码版（带移动水印）兜底。"""
    result = []
    key = (video.get("consumer") or {}).get("originVideoKey")
    if key:
        result += [(h + key, True) for h in VIDEO_HOSTS]
    stream = (video.get("media") or {}).get("stream") or {}
    result += [(u, False) for u in stream_urls(stream)]
    return result


def download_video(video: dict, path: Path) -> bool | None:
    """下载视频笔记。返回 True=无水印原视频，False=带水印转码版，None=失败。"""
    candidates = video_candidates(video)
    if not candidates:
        print("    视频: 页面里没有视频地址")
        return None
    for url, clean in candidates:
        try:
            size = download_file(url, path)
            note = "无水印原视频" if clean else "转码版，带水印（原视频下载失败）"
            print(f"    视频: {path.name}  {size / 1048576:.1f} MB  [{note}]")
            return clean
        except Exception as e:  # noqa: BLE001
            print(f"    视频地址失败，换下一个: {urllib.parse.urlparse(url).netloc} ({e})")
    print("    视频: 所有地址都下载失败")
    return None


def is_live(img: dict) -> bool:
    return bool(img.get("livePhoto")) and bool(stream_urls(img.get("stream") or {}))


def download_live(img: dict, path: Path) -> int | None:
    """下载 Live 图的动态部分。网页给的版本无水印（已截帧核对），但也没有声音。
    返回字节数，失败返回 None。"""
    for url in stream_urls(img.get("stream") or {}):
        try:
            return download_file(url, path)
        except Exception as e:  # noqa: BLE001
            print(f"      Live 地址失败，换下一个: {urllib.parse.urlparse(url).netloc} ({e})")
    return None


# ================================================================ 下载一篇笔记的文件

def save_images(images: list, folder: Path, names: list[str], have: dict[str, str]) -> list[str]:
    """下载图片（Live 图连同动态视频 xx_live.mp4），返回成功的文件名列表。
    have: 上次已下载好的 {文件名主干: 文件名}，直接复用。"""
    saved = []
    for i, (img, name) in enumerate(zip(images, names), 1):
        tag = f"    [{i}/{len(images)}]"
        if name in have:
            saved.append(have[name])
            print(f"{tag} {have[name]}  已存在，跳过")
        else:
            try:
                data, ext = download_image(image_key(img))
                path = folder / f"{name}.{ext}"
                path.write_bytes(data)
                saved.append(path.name)
                print(f"{tag} {path.name}  {len(data) // 1024} KB")
            except Exception as e:  # noqa: BLE001
                print(f"{tag} 失败: {e}")

        if not is_live(img):
            continue
        live = f"{name}_live"
        if live in have:
            saved.append(have[live])
            print(f"{tag} {have[live]}  已存在，跳过")
            continue
        path = folder / f"{live}.mp4"
        size = download_live(img, path)
        if size is None:
            print(f"{tag} {path.name}  Live 视频下载失败")
        else:
            saved.append(path.name)
            print(f"{tag} {path.name}  {size // 1024} KB  [Live 动态视频]")
    return saved


def download_note_files(note: dict, folder: Path, meta: dict, old: dict) -> tuple[list[str], bool, int]:
    """下载一篇笔记的全部文件，返回 (成功的文件名列表, 是否全部完成, 新下载的文件数)。
    old 是上次的 meta.json，里面记录过、且还在磁盘上的文件直接复用。"""
    have = {Path(f).stem: f for f in old.get("files") or [] if (folder / f).exists()}
    images = note.get("imageList") or []
    files, complete, new = [], True, 0

    if meta["type"] == "video" and note.get("video"):
        print(f"  视频笔记 -> {show_path(folder)}")
        old_clean = (old.get("video") or {}).get("watermarkFree")
        if "video" in have and old_clean:
            clean = True
            print("    视频: video.mp4  已存在，跳过")
        else:
            clean = download_video(note["video"], folder / "video.mp4")
            new += clean is not None
            if clean is None and "video" in have:
                clean = False  # 这次没下成，但上次的带水印版本还在，保留它
        if clean is not None:
            files.append("video.mp4")
        # 带水印的兜底版本不算完成，下次运行会再尝试下载原视频
        complete &= clean is True
        meta["video"]["watermarkFree"] = clean is True
        targets, names = images[:1], ["cover"]  # 视频笔记的 imageList 是封面
    else:
        print(f"  共 {len(images)} 张图片 -> {show_path(folder)}")
        targets, names = images, [f"{i:02d}" for i in range(1, len(images) + 1)]

    live_count = sum(is_live(img) for img in targets)
    if live_count:
        print(f"  其中 {live_count} 张是 Live 图，会同时下载动态视频")
    saved = save_images(targets, folder, names, have)
    new += sum(1 for f in saved if f not in have.values())
    files += saved
    complete &= len(saved) == len(targets) + live_count

    meta["imageCount"] = len(targets)
    meta["livePhotoCount"] = live_count
    return files, complete, new


# ================================================================ meta.json / 断点续传

def read_meta(folder: Path) -> dict:
    try:
        return json.loads((folder / META_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_meta(folder: Path, meta: dict) -> None:
    tmp = folder / (META_NAME + ".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(folder / META_NAME)  # 先写临时文件再改名，中途中断也不会留下损坏的 json


def find_existing(note_id: str) -> tuple[Path | None, dict]:
    """在 output 里找这篇笔记的文件夹（标题可能变了，所以按 _笔记ID 结尾匹配）。"""
    for folder in OUTPUT_DIR.glob(f"*_{note_id}"):
        if folder.is_dir():
            return folder, read_meta(folder)
    return None, {}


def is_complete(folder: Path, meta: dict) -> bool:
    files = meta.get("files") or []
    return bool(meta.get("completed")) and bool(files) and all((folder / f).exists() for f in files)


def build_meta(note: dict, note_id: str, full_url: str, share_url: str) -> dict:
    user = note.get("user") or {}
    inter = note.get("interactInfo") or {}
    token = get_token(full_url)
    meta = {
        "noteId": note_id,
        "type": "video" if note.get("type") == "video" else "image",
        "title": note.get("title") or "",
        "desc": note.get("desc") or "",
        "tags": [t.get("name") for t in (note.get("tagList") or []) if t.get("name")],
        "author": {
            "userId": user.get("userId", ""),
            "nickname": user.get("nickName") or user.get("nickname") or "",
            "avatar": user.get("avatar", ""),
            "homepage": f"https://www.xiaohongshu.com/user/profile/{user['userId']}" if user.get("userId") else "",
        },
        "publishTime": fmt_time(note.get("time")),
        "lastUpdateTime": fmt_time(note.get("lastUpdateTime")),
        "stats": {
            "likes": to_int(inter.get("likedCount")),
            "collects": to_int(inter.get("collectedCount")),
            "comments": to_int(inter.get("commentCount")),
            "shares": to_int(inter.get("shareCount")),
        },
        "noteUrl": f"https://www.xiaohongshu.com/explore/{note_id}"
                   + (f"?xsec_token={urllib.parse.quote(token)}&xsec_source=app_share" if token else ""),
        "shareUrl": share_url,
    }
    if meta["type"] == "video":
        meta["video"] = {"duration": ((note.get("video") or {}).get("capa") or {}).get("duration")}
    return meta


# ================================================================ 主流程

def process(url: str) -> tuple[str, int]:
    """处理一条链接，返回 (状态, 新下载的文件数)。状态：done / skipped / partial。"""
    note_id, full_url = resolve_note_url(url)

    folder, old = find_existing(note_id)
    if folder and is_complete(folder, old):
        print(f"  已下载过，跳过 -> {show_path(folder)}")
        return "skipped", 0

    note = fetch_note(note_id, full_url)
    title = note.get("title") or (note.get("desc") or "").split("\n")[0] or note_id
    if folder is None:
        folder = OUTPUT_DIR / f"{safe_name(title)}_{note_id}"
        folder.mkdir(parents=True, exist_ok=True)
    print(f"  标题: {title}")

    meta = build_meta(note, note_id, full_url, url)
    files, complete, new = download_note_files(note, folder, meta, old)
    meta.update({
        "files": files,
        "downloadTime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "completed": complete,
    })
    write_meta(folder, meta)
    if not complete:
        print("  部分文件下载失败，下次运行会继续下载缺少的文件")
    return ("done" if complete else "partial"), new


def main() -> None:
    if not INPUT_FILE.exists():
        INPUT_FILE.write_text("", encoding="utf-8")
        print(f"已创建 {INPUT_FILE.name}，请把小红书分享链接粘贴进去后重新运行。")
        return
    urls = extract_urls(INPUT_FILE.read_text(encoding="utf-8", errors="ignore"))
    if not urls:
        print(f"{INPUT_FILE.name} 中没有找到小红书链接。")
        return

    OUTPUT_DIR.mkdir(exist_ok=True)
    total, skipped, failed = 0, 0, []
    for n, url in enumerate(urls, 1):
        print(f"[{n}/{len(urls)}] {url}")
        try:
            status, count = process(url)
            total += count
            if status == "skipped":
                skipped += 1
                continue  # 没请求页面，不用等
            if status == "partial":
                failed.append(url)
        except Exception as e:  # noqa: BLE001
            print(f"  失败: {e}")
            failed.append(url)
        time.sleep(1)  # 放慢请求，避免被限流

    print(f"\n完成：新下载 {total} 个文件，跳过 {skipped} 篇已下载的笔记，保存在 {OUTPUT_DIR}")
    if failed:
        print(f"{len(failed)} 条链接没有完全成功（下载失败的部分重新运行会继续）：")
        for u in failed:
            print("  " + u)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
