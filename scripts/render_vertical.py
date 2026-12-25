#!/usr/bin/env python3
"""
竖屏短视频渲染器 (1080x1920, TikTok / Reels / YouTube Shorts)

从 edit_plan.json (format: "vertical") 渲染竖屏成品:
  1. 逐片段裁剪，横屏素材重新构图，竖屏素材直接使用
  2. 拼接
  3. 烧录钩子标题、字幕、结尾引导，文字全部避开平台按钮
  4. 自检尺寸、帧率、音轨、音画时长差

用法:
    python3 render_vertical.py \
        --analysis analysis/clip_analysis.json \
        --plan edit_plan_fixed.json \
        --footage footage/ \
        --out output/ \
        [--cta "Video penuh: tekan pautan di bawah"] \
        [--name final_shorts.mp4] \
        [--font /path/to/font.ttf]

依赖: ffmpeg, Python 3.9+, Pillow（不需要 drawtext / libass）
"""
import argparse, json, os, re, shutil, subprocess, sys
from PIL import Image, ImageDraw, ImageFont

W, H, FPS = 1080, 1920, 30

# 三个平台通用的文字安全区（取保守值）：
# 上方避开顶栏，下方避开文案/音乐栏，左右对称避开右侧按钮
SAFE_L, SAFE_R = 140, 940
SAFE_T, SAFE_B = 290, 1440

HOOK_SECONDS = 3.0
CTA_SECONDS = 3.0
HOOK_SIZE, SUB_SIZE = 88, 64

CJK = r"\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff"
CJK_PUNCT = r"\u2026\u3000-\u303f\uff00-\uffef"
FONTS_CJK = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
]
FONTS_LATIN = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"❌ 命令失败: {' '.join(cmd)}\n{r.stderr[-2000:]}")
    return r


def probe(path):
    r = run(["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path])
    return json.loads(r.stdout)


# ── 文字 ──────────────────────────────────────────────

def find_font(text, override=None):
    if override:
        return override
    # 中文字体也能显示马来文/英文，反过来不行
    has_cjk = re.search(f"[{CJK}]", text)
    for path in (FONTS_CJK if has_cjk else FONTS_LATIN + FONTS_CJK):
        if os.path.exists(path):
            return path
    sys.exit("❌ 找不到可用字体，请用 --font 指定")


def wrap(text, font, max_w):
    """按宽度换行：马来文/英文按词，中文按字（标点跟随前一个字）"""
    tokens = re.findall(
        f"[{CJK}][{CJK_PUNCT}]*\\s*|[^\\s{CJK}]+\\s*", text.strip())
    lines, cur = [], ""
    for tok in tokens:
        if cur and font.getlength((cur + tok).rstrip()) > max_w:
            lines.append(cur.rstrip())
            cur = tok
        else:
            cur += tok
    if cur.strip():
        lines.append(cur.rstrip())
    return lines


def balanced_wrap(text, font):
    """行数不变的前提下尽量收窄，避免最后一行只剩一个词"""
    max_w = SAFE_R - SAFE_L - 20  # 留出描边
    lines = wrap(text, font, max_w)
    for w in range(max_w - 20, 200, -20):
        narrower = wrap(text, font, w)
        if len(narrower) > len(lines) or \
                max(font.getlength(x) for x in narrower) > w:
            break
        lines = narrower
    return lines


def draw_block(draw, text, font_path, size, max_lines, top=None, bottom=None):
    """居中画一段文字；放不下就缩小字号。top/bottom 二选一"""
    while True:
        font = ImageFont.truetype(font_path, size)
        lines = balanced_wrap(text, font)
        fits = max(font.getlength(x) for x in lines) <= SAFE_R - SAFE_L - 20
        if (len(lines) <= max_lines and fits) or size <= 32:
            break
        size -= 4
    line_h = int(size * 1.25)
    y = top if top is not None else bottom - line_h * len(lines)
    for line in lines:
        draw.text((W // 2, y + line_h // 2), line, font=font, anchor="mm",
                  fill=(255, 255, 255, 255),
                  stroke_width=max(4, size // 12), stroke_fill=(0, 0, 0, 255))
        y += line_h


def split_pages(text, start, end, font):
    """长句拆成每页最多2行，按字数比例分配时间"""
    lines = balanced_wrap(text, font)
    pages = [lines[i:i + 2] for i in range(0, len(lines), 2)]
    total = sum(len(x) for x in lines) or 1
    out, t = [], start
    for page in pages:
        dur = (end - start) * sum(len(x) for x in page) / total
        sep = "" if re.search(f"[{CJK}{CJK_PUNCT}]$", page[0]) else " "
        out.append((t, t + dur, sep.join(page)))
        t += dur
    return out


# ── 片段 ──────────────────────────────────────────────

def reframe_filter(clip, src_w, src_h):
    """crop=裁成满屏  blur=完整画面+模糊背景。竖屏素材默认裁满"""
    mode = clip.get("reframe") or "crop"
    if mode == "blur" and src_w > src_h:
        return (f"split[a][b];"
                f"[a]scale=270:480:force_original_aspect_ratio=increase,"
                f"crop=270:480,boxblur=10:2,scale={W}:{H},eq=brightness=-0.15[bg];"
                f"[b]scale={W}:-2[fg];[bg][fg]overlay=0:(H-h)/2")
    fx = min(1.0, max(0.0, float(clip.get("focus_x", 0.5))))
    return (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H}:(iw-ow)*{fx}:(ih-oh)/2")


def render_segment(clip, footage, out_path):
    """裁剪一个片段，返回精确到帧的时长"""
    src = os.path.join(footage, clip["file"])
    info = probe(src)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    has_audio = any(s["codec_type"] == "audio" for s in info["streams"])

    # 手机竖拍常存成横屏像素 + 旋转标记，ffmpeg 会自动转正，这里要同步换算
    w, h = video["width"], video["height"]
    rotation = next((d["rotation"] for d in video.get("side_data_list", [])
                     if "rotation" in d), 0)
    if abs(int(rotation)) % 180 == 90:
        w, h = h, w

    start = float(clip["start"])
    end = min(float(clip["end"]), float(info["format"]["duration"]))
    frames = round((end - start) * FPS)
    if frames < 1:
        sys.exit(f"❌ 片段区间无效: {clip['file']} {clip['start']}-{clip['end']}")
    dur = frames / FPS

    # 没有音轨的素材补静音，否则拼接后声音会错位
    audio_in = [] if has_audio else \
        ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    audio_src = "0:a:0" if has_audio else "1:a"
    run(["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", src, *audio_in,
         "-filter_complex",
         f"[0:v:0]{reframe_filter(clip, w, h)},setsar=1,fps={FPS},"
         f"tpad=stop=-1:stop_mode=clone,format=yuv420p[v];"
         f"[{audio_src}]aresample=48000,apad[a]",
         "-map", "[v]", "-map", "[a]", "-t", f"{dur:.6f}",
         "-c:v", "libx264", "-preset", "medium", "-crf", "16",
         # 中间片段用 PCM，避免多段 AAC 拼接后的时间戳误差
         "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", out_path])
    return dur


# ── 字幕时间轴 ─────────────────────────────────────────

def clip_captions(clip, transcripts):
    """clip.captions（翻译/校对后的字幕）优先，否则用素材转录"""
    segs = clip.get("captions")
    if segs is None:
        segs = transcripts.get(clip["file"], [])
    cs, ce = float(clip["start"]), float(clip["end"])
    for s in segs:
        a, b = max(cs, float(s["start"])), min(ce, float(s["end"]))
        if b - a > 0.1 and s["text"].strip():
            yield a - cs, b - cs, s["text"].strip()


def build_overlay(events, total, work_dir):
    """把所有文字合成一条透明图片序列，只需要 overlay 一次"""
    os.makedirs(work_dir, exist_ok=True)
    cuts = sorted({0, round(total * FPS)} |
                  {round(t * FPS) for e in events for t in e[:2]})
    cuts = [c for c in cuts if 0 <= c <= round(total * FPS)]
    lines = ["ffconcat version 1.0"]
    for i, (a, b) in enumerate(zip(cuts, cuts[1:])):
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        for start, end, kwargs in events:
            if round(start * FPS) <= a and round(end * FPS) >= b:
                draw_block(draw, **kwargs)
        name = f"text_{i:04d}.png"
        img.save(os.path.join(work_dir, name))
        lines += [f"file '{name}'", f"duration {(b - a) / FPS:.6f}"]
    lines.append(f"file '{name}'")  # concat demuxer 会忽略最后一张的时长
    list_path = os.path.join(work_dir, "overlay.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return list_path


def is_silent(concat_path):
    """全程静音时 loudnorm 会输出无效数据，需要跳过"""
    r = run(["ffmpeg", "-hide_banner", "-f", "concat", "-safe", "0", "-i", concat_path,
             "-vn", "-af", "volumedetect", "-f", "null", "-"])
    m = re.search(r"max_volume: (\S+) dB", r.stderr)
    return m is None or float(m.group(1)) < -70


# ── 自检 ──────────────────────────────────────────────

def check(path, expected):
    info = probe(path)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    vd = float(v["duration"])
    ad = float(a["duration"]) if a else 0.0
    results = [
        (f"尺寸 {v['width']}x{v['height']}", (v["width"], v["height"]) == (W, H)),
        (f"帧率 {v['r_frame_rate']}", v["r_frame_rate"] == f"{FPS}/1"),
        (f"时长 {vd:.2f}s (方案 {expected:.2f}s)", abs(vd - expected) < 0.05),
        (f"音画时长差 {abs(vd - ad):.3f}s", a is not None and abs(vd - ad) < 0.05),
    ]
    for label, ok in results:
        print(f"  {'✓' if ok else '❌'} {label}")
    if vd > 180:
        print("  ⚠ 超过3分钟，YouTube 不会当作 Shorts")
    return all(ok for _, ok in results)


def main():
    parser = argparse.ArgumentParser(description="竖屏短视频渲染器 (1080x1920)")
    parser.add_argument("--analysis", required=True, help="clip_analysis.json 路径")
    parser.add_argument("--plan", required=True, help="edit_plan.json 路径")
    parser.add_argument("--footage", required=True, help="素材文件夹路径")
    parser.add_argument("--out", default="output", help="输出目录 (默认: output)")
    parser.add_argument("--name", default="video_no_bgm.mp4", help="成品文件名")
    parser.add_argument("--cta", default=None, help="覆盖方案里的结尾引导文字")
    parser.add_argument("--font", default=None, help="字体文件路径")
    args = parser.parse_args()

    with open(args.plan, encoding="utf-8") as f:
        plan = json.load(f)
    with open(args.analysis, encoding="utf-8") as f:
        analysis = json.load(f)
    if plan.get("format") != "vertical":
        sys.exit('❌ 方案不是竖屏模式（缺少 "format": "vertical"）')

    transcripts = {c["filename"]: c.get("audio", {}).get("transcript", [])
                   for c in analysis if "filename" in c}
    clips = [c for sec in plan["structure"] for c in sec["clips"]]
    work = os.path.join(args.out, "vertical")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)

    print("Step 1: 裁剪片段...")
    subs, t = [], 0.0
    with open(os.path.join(work, "concat.txt"), "w", encoding="utf-8") as f:
        for i, clip in enumerate(clips, 1):
            name = f"seg_{i:03d}.mkv"
            dur = render_segment(clip, args.footage, os.path.join(work, name))
            f.write(f"file '{name}'\n")
            subs += [(t + a, min(t + b, t + dur), text)
                     for a, b, text in clip_captions(clip, transcripts)]
            print(f"  ✓ {name} {clip['file']} {dur:.2f}s")
            t += dur

    print("\nStep 2: 生成钩子、字幕、结尾引导...")
    hook = plan.get("hook", "").strip()
    cta = (plan.get("cta", "") if args.cta is None else args.cta).strip()
    font_path = find_font(hook + cta + "".join(s[2] for s in subs), args.font)
    sub_font = ImageFont.truetype(font_path, SUB_SIZE)
    events = []
    hook_end = min(HOOK_SECONDS, t) if hook else 0.0
    if hook:
        events.append((0.0, hook_end, dict(
            text=hook, font_path=font_path, size=HOOK_SIZE, max_lines=3, top=SAFE_T)))
    if cta and t > hook_end:
        # 与钩子同一位置，不会压到底部字幕
        events.append((max(hook_end, t - CTA_SECONDS), t, dict(
            text=cta, font_path=font_path, size=HOOK_SIZE, max_lines=3, top=SAFE_T)))
    for start, end, text in subs:
        for a, b, page in split_pages(text, start, end, sub_font):
            events.append((a, b, dict(
                text=page, font_path=font_path, size=SUB_SIZE, max_lines=2,
                bottom=SAFE_B)))
    overlay = build_overlay(events, t, os.path.join(work, "text"))
    print(f"  ✓ {len(subs)} 句字幕, 字体 {font_path}")
    if not subs:
        print("  ⚠ 没有字幕：检查 transcript 或 captions 字段")

    print("\nStep 3: 拼接并烧录文字...")
    out_path = os.path.join(args.out, args.name)
    concat = os.path.join(work, "concat.txt")
    loudness = "loudnorm=I=-14:TP=-1.5:LRA=11,"
    if is_silent(concat):
        print("  ⚠ 全程没有声音，跳过响度统一")
        loudness = ""
    run(["ffmpeg", "-y",
         "-f", "concat", "-safe", "0", "-i", concat,
         "-f", "concat", "-safe", "0", "-i", overlay,
         "-filter_complex",
         "[0:v][1:v]overlay=0:0:eof_action=repeat,format=yuv420p[v];"
         f"[0:a]{loudness}aresample=48000[a]",
         "-map", "[v]", "-map", "[a]", "-t", f"{t:.6f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "medium", "-crf", "18",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out_path])

    print("\nStep 4: 自检...")
    if not check(out_path, t):
        sys.exit("❌ 自检未通过")
    print(f"\n✅ {out_path}")


if __name__ == "__main__":
    main()
