# -*- coding: utf-8 -*-
"""视频号工作流：字幕烧录 + 封面生成。"""
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).parent
MEDIA_DIR = Path(os.environ.get("VIDKIT_MEDIA", ROOT.parent))
CACHE = ROOT / "cache"
OUTPUT = ROOT / "output"
TMP = ROOT / ".tmp"
ASSETS = ROOT / "assets"          # 片尾 logo 等素材
for d in (CACHE, OUTPUT, TMP, ASSETS):
    d.mkdir(exist_ok=True)

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm", ".m4v"}
FONTS = {
    "yahei-bold": ("C:/Windows/Fonts/msyhbd.ttc", 0, "Microsoft YaHei"),
    "yahei": ("C:/Windows/Fonts/msyh.ttc", 0, "Microsoft YaHei"),
    "simhei": ("C:/Windows/Fonts/simhei.ttf", 0, "SimHei"),
}

DEFAULT_STYLE = {
    "sub": {
        "font": "yahei-bold",
        "size": 46,
        "color": "#FFFFFF",
        "outline": "#000000",
        "outline_w": 3,
        "shadow": 1,
        "bottom_margin": 190,
        "max_chars": 16,
        "bg_box": False,
        "bg_opacity": 45,
    },
    "cover": {
        "font": "yahei-bold",
        "size": 76,
        "color": "#FFFFFF",
        "accent": "#FFD400",
        "align": "center",
        "max_chars": 9,
        "line_gap": 18,
        "mask_opacity": 72,
        "mask_height": 46,
        "bottom_margin": 300,
        "stroke_w": 0,
        "stroke_color": "#000000",
        # 标题边框
        "box_style": "outline",       # none|outline|solid|lines|card
        "box_radius": 22,
        "box_pad_x": 40,
        "box_pad_y": 26,
        "box_border_w": 4,
        "box_border": "#FFFFFF",
        "box_fill": "#000000",
        "box_fill_opacity": 38,
    },
    "video": {
        "cover_lead": 1.0,            # 封面在片头停留秒数，0=不插
        "embed_poster": False,        # 同时写入 mp4 封面元数据
        "outro": "",                  # 片尾 logo 视频；assets 内文件名，或绝对路径
        "save_cover_jpg": True,
    },
    # 各步骤是否启用（字幕/封面/片尾都是可选的）
    "flow": {"wm": False, "sub": True, "cover": True, "outro": False},
}

app = FastAPI()
_jobs = {}
_asr_model = None
_asr_lock = threading.Lock()


# ---------------------------------------------------------------- utilities
def vid_of(path: Path) -> str:
    return hashlib.md5(str(path.resolve()).encode("utf-8")).hexdigest()[:12]


def run(cmd, cwd=None):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"cmd failed: {' '.join(map(str, cmd))}\n{p.stderr[-2000:]}")
    return p.stdout


def probe(path: Path):
    out = run(["ffprobe", "-v", "error",
               "-show_entries", "stream=index,codec_type,width,height,r_frame_rate",
               "-show_entries", "format=duration",
               "-of", "json", str(path)])
    d = json.loads(out)
    streams = d.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    fps = 30.0
    try:
        num, den = str(v.get("r_frame_rate", "30/1")).split("/")
        if float(den):
            fps = round(float(num) / float(den), 4)
    except Exception:
        pass
    return {
        "w": int(v.get("width") or 0),
        "h": int(v.get("height") or 0),
        "fps": fps if 0 < fps <= 120 else 30.0,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "duration": float(d.get("format", {}).get("duration") or 0),
    }


def proj_file(vid: str) -> Path:
    return CACHE / f"{vid}.json"


def load_proj(vid: str):
    f = proj_file(vid)
    if not f.exists():
        raise HTTPException(404, "未找到该视频的工程数据")
    return json.loads(f.read_text(encoding="utf-8"))


def save_proj(vid: str, data: dict):
    proj_file(vid).write_text(json.dumps(data, ensure_ascii=False, indent=2),
                              encoding="utf-8")


def style_file() -> Path:
    return CACHE / "_style.json"


def load_style():
    if style_file().exists():
        s = json.loads(style_file().read_text(encoding="utf-8"))
        merged = {k: {**v, **s.get(k, {})} for k, v in DEFAULT_STYLE.items()}
        return merged
    return json.loads(json.dumps(DEFAULT_STYLE))


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def wrap_cn(text: str, max_chars: int):
    """按字数断行，尽量在标点后断开。"""
    text = text.strip()
    if not text:
        return []
    lines, cur = [], ""
    breakers = "，。！？；、,.!?;:：… "
    for ch in text:
        cur += ch
        if len(cur) >= max_chars:
            cut = -1
            for i in range(len(cur) - 1, max(len(cur) - 5, 0) - 1, -1):
                if cur[i] in breakers:
                    cut = i + 1
                    break
            if cut > 0 and cut < len(cur):
                lines.append(cur[:cut].strip())
                cur = cur[cut:]
            else:
                lines.append(cur.strip())
                cur = ""
    if cur.strip():
        lines.append(cur.strip())
    return [l for l in lines if l]


# ------------------------------------------------------------------ frames
def extract_frame(path: Path, dest: Path, at: float = 0.0, wm_boxes=None,
                  size=None):
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if at > 0:
        cmd += ["-ss", f"{at:.3f}"]
    cmd += ["-i", str(path)]
    if wm_boxes and size:            # 封面也得去掉水印，否则封面上还留着
        vf = wm_filter(wm_boxes, size[0], size[1]).rstrip(",")
        if vf:
            cmd += ["-vf", vf]
    cmd += ["-frames:v", "1", "-q:v", "2", str(dest)]
    run(cmd)
    return dest


# --------------------------------------------------------------------- ASR
def get_asr():
    global _asr_model
    with _asr_lock:
        if _asr_model is None:
            from funasr import AutoModel
            import torch
            dev = "cuda:0" if torch.cuda.is_available() else "cpu"
            _asr_model = AutoModel(model="paraformer-zh", vad_model="fsmn-vad",
                                   punc_model="ct-punc", device=dev,
                                   disable_update=True, disable_pbar=True,
                                   disable_log=True)
    return _asr_model


def mean_volume(path: Path):
    """返回平均音量 dB；无音轨或异常返回 None。"""
    try:
        p = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path),
                            "-af", "volumedetect", "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        for line in p.stderr.splitlines():
            if "mean_volume:" in line:
                return float(line.split("mean_volume:")[1].split("dB")[0])
    except Exception:
        pass
    return None


def transcribe(path: Path):
    wav = TMP / f"{uuid.uuid4().hex}.wav"
    try:
        run(["ffmpeg", "-y", "-v", "error", "-i", str(path),
             "-ac", "1", "-ar", "16000", "-vn", str(wav)])
        res = get_asr().generate(input=str(wav), sentence_timestamp=True,
                                 batch_size_s=300)
        subs = []
        for s in (res[0].get("sentence_info") or []):
            t = (s.get("text") or "").strip()
            if not t:
                continue
            subs.append({"start": round(s["start"] / 1000, 3),
                         "end": round(s["end"] / 1000, 3), "text": t})
        if not subs and res[0].get("text"):
            subs = [{"start": 0.0, "end": 5.0, "text": res[0]["text"].strip()}]
        return subs
    finally:
        wav.unlink(missing_ok=True)


# --------------------------------------------------------------- 水印检测
# 角落搜索区（相对坐标 x0,y0,x1,y1）
WM_CORNERS = {"tl": (0, 0, .60, .16), "tr": (.40, 0, 1, .16),
              "bl": (0, .84, .60, 1), "br": (.40, .84, 1, 1)}


def detect_watermarks(path: Path, corners=("tl", "br"), n=28, pad=4):
    """找角落里"画面在动、它不动"且有边缘的区域 = 固定水印。
    形态学只用于把断开的笔画分组，边框仍按原始像素算，避免膨胀导致虚胖。"""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    idxs = np.linspace(0, max(total - 2, 0), min(n, max(total, 1))).astype(int)
    frames = []
    for i in idxs:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(i))
        ok, f = cap.read()
        if ok:
            frames.append(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32))
    cap.release()
    if len(frames) < 4:
        return {"w": 0, "h": 0, "boxes": []}

    st = np.stack(frames)
    H, W = st.shape[1:]
    std = st.std(0)
    mean = st.mean(0)
    grad = np.abs(cv2.Laplacian(cv2.GaussianBlur(mean, (3, 3), 0), cv2.CV_32F))
    s_thr = max(float(np.percentile(std, 15)), 2.0)
    g_thr = max(float(np.percentile(grad, 88)), 3.5)
    raw = ((std < s_thr) & (grad > g_thr)).astype(np.uint8)
    grouped = cv2.morphologyEx(
        raw, cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_RECT, (25, 9)))

    boxes = []
    for name in corners:
        if name not in WM_CORNERS:
            continue
        rx0, ry0, rx1, ry1 = WM_CORNERS[name]
        x0, y0 = int(rx0 * W), int(ry0 * H)
        x1, y1 = int(rx1 * W), int(ry1 * H)
        g_sub, r_sub = grouped[y0:y1, x0:x1], raw[y0:y1, x0:x1]
        ch, cw = g_sub.shape
        if r_sub.mean() > 0.35:      # 整个角落几乎都静止，判断不可靠
            continue
        nlab, lab, stats, _ = cv2.connectedComponentsWithStats(g_sub, 8)
        cands = []
        for k in range(1, nlab):
            if stats[k][4] < 40:
                continue
            ys, xs = np.where((lab == k) & (r_sub > 0))   # 用原始像素定边框
            if len(xs) < 30:
                continue
            bx, by = int(xs.min()), int(ys.min())
            bw, bh = int(xs.max() - bx + 1), int(ys.max() - by + 1)
            if bw < 12 or bh < 8 or bw > cw * .99 or bh > ch * .99:
                continue
            cands.append([bx, by, bw, bh, int(len(xs))])
        if not cands:
            continue
        # 水印常被断成几段（笔画对比度不均），把同一行、间距近的合并成整条
        cands.sort(key=lambda c: -c[4])
        bx, by, bw, bh, npx = cands[0]
        for _ in range(len(cands)):
            merged = False
            for c in cands:
                cx, cy, cw_, chh, cn = c
                if c[:4] == [bx, by, bw, bh]:
                    continue
                v_ov = min(by + bh, cy + chh) - max(by, cy)
                gap = max(bx - (cx + cw_), cx - (bx + bw))   # 水平间隙
                if v_ov > 0.45 * min(bh, chh) and gap < 60:
                    nx, ny = min(bx, cx), min(by, cy)
                    bw = max(bx + bw, cx + cw_) - nx
                    bh = max(by + bh, cy + chh) - ny
                    bx, by, npx = nx, ny, npx + cn
                    c[:4] = [bx, by, bw, bh]
                    merged = True
            if not merged:
                break
        if bw > cw * .99:
            continue
        conf = min(1.0, npx / max(bw * bh, 1) * 2.2)
        # 外扩一点，保证盖住反锯齿边缘
        ax, ay = max(0, x0 + bx - pad), max(0, y0 + by - pad)
        aw, ah = min(bw + pad * 2, W - ax), min(bh + pad * 2, H - ay)
        boxes.append({"corner": name, "x": ax, "y": ay, "w": aw, "h": ah,
                      "conf": round(float(conf), 2)})
    return {"w": W, "h": H, "boxes": boxes}


def wm_filter(boxes, W, H):
    """把水印框转成 delogo 滤镜串（末尾带逗号，可直接拼接）。
    delogo 用框四周的像素插值填补，对半透明水印效果最自然。"""
    parts = []
    for b in boxes:
        # delogo 需要框外留 1px 取样，贴边时内缩
        x = max(1, int(b["x"]))
        y = max(1, int(b["y"]))
        w = max(2, min(int(b["w"]), W - 1 - x))
        h = max(2, min(int(b["h"]), H - 1 - y))
        parts.append(f"delogo=x={x}:y={y}:w={w}:h={h}:show=0")
    return "".join(p + "," for p in parts)


# --------------------------------------------------------------------- ASS
def ass_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def ass_color(hexstr, alpha=0):
    r, g, b = hex_rgb(hexstr)
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


def build_ass(subs, style, w, h):
    st = style["sub"]
    fname = FONTS[st["font"]][2]
    bold = -1 if "bold" in st["font"] else 0
    border_style = 3 if st.get("bg_box") else 1
    back = ass_color("#000000", 255 - int(255 * st.get("bg_opacity", 45) / 100))
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{fname},{st['size']},{ass_color(st['color'])},{ass_color(st['color'])},{ass_color(st['outline'])},{back},{bold},0,0,0,100,100,0,0,{border_style},{st['outline_w']},{st['shadow']},2,40,40,{st['bottom_margin']},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    rows = []
    for s in subs:
        txt = "\\N".join(wrap_cn(s["text"], st["max_chars"]))
        txt = txt.replace("\n", "")
        rows.append(f"Dialogue: 0,{ass_time(s['start'])},{ass_time(s['end'])},"
                    f"Main,,0,0,0,,{txt}")
    return head + "\n".join(rows) + "\n"


# ------------------------------------------------------------------- cover
def render_cover(frame: Path, title: str, style, safe_guides=False, pos=None):
    """pos=(x,y) 归一化的标题块中心；None 表示自动（水平居中 + 底边距）。
    返回 (图像, 标题块包围盒)。"""
    cs = style["cover"]
    img = Image.open(frame).convert("RGB")
    W, H = img.size

    lines = []
    for para in (title or "").split("\n"):
        lines.extend(wrap_cn(para, cs["max_chars"]) or ([""] if para == "" else []))
    lines = [l for l in lines if l != ""] or []

    fpath, fidx, _ = FONTS[cs["font"]]
    font = ImageFont.truetype(fpath, cs["size"], index=fidx)

    # 文字实际字形高度（用字体度量，避免框和文字视觉不居中）
    asc, desc = font.getmetrics()
    glyph_h = asc + desc
    line_h = cs["size"] + cs["line_gap"]
    block_h = line_h * (len(lines) - 1) + glyph_h if lines else 0

    draw = ImageDraw.Draw(img)
    pad = 56
    box_style = cs.get("box_style", "none")

    # 先拆分每行的 [高亮] 片段并测量，框和文字都要用
    rows = []
    for line in lines:
        segs, buf, accent = [], "", False
        for ch in line:
            if ch == "[":
                if buf:
                    segs.append((buf, accent))
                buf, accent = "", True
            elif ch == "]":
                if buf:
                    segs.append((buf, accent))
                buf, accent = "", False
            else:
                buf += ch
        if buf:
            segs.append((buf, accent))
        widths = [draw.textlength(s[0], font=font) for s in segs]
        rows.append((segs, widths, sum(widths)))
    max_w = max([r[2] for r in rows], default=0)
    px, py = cs.get("box_pad_x", 40), cs.get("box_pad_y", 26)
    boxed = box_style in ("solid", "card", "outline", "lines")
    # 带边框时块的实际外沿要算上内边距，用于居中与限位
    ext_x = px if boxed else 0
    ext_y = py if boxed else 0

    if pos:
        # 拖拽定位：pos 是块中心，限位保证边框不出画
        half_w, half_h = max_w / 2 + ext_x, block_h / 2 + ext_y
        cx = half_w + 12 if 2 * half_w + 24 >= W else \
            min(max(pos[0] * W, half_w + 12), W - half_w - 12)
        cy = min(max(pos[1] * H, half_h + 8), H - half_h - 8)
        blk_x0, top = cx - max_w / 2, cy - block_h / 2
    else:
        # 自动：水平按对齐方式，垂直按底边距
        top = H - cs["bottom_margin"] - block_h
        if cs["align"] == "center":
            blk_x0 = (W - max_w) / 2
        elif cs["align"] == "right":
            blk_x0 = W - pad - max_w
        else:
            blk_x0 = pad
    blk_x1 = blk_x0 + max_w

    # 边框矩形
    bx0, by0 = blk_x0 - px, top - py
    bx1, by1 = blk_x1 + px, top + block_h + py
    if not pos and box_style in ("solid", "card", "outline"):
        bx0, bx1 = max(bx0, 12), min(bx1, W - 12)

    # 底部渐变遮罩：在文字块上方完成过渡，文字所在区域保持满浓度，保证可读
    # 用实心色块时不需要遮罩，色块本身已提供对比
    if cs["mask_opacity"] > 0 and lines and box_style != "solid":
        peak = int(255 * cs["mask_opacity"] / 100)
        feather = int(cs["size"] * 1.2)
        mask_h = int(H * cs["mask_height"] / 100)
        if (by0 + by1) / 2 < H / 2:
            # 文字在上半部：改用顶部遮罩，向下淡出
            mask_top = 0
            mask_bot = min(H, int(by1) + feather)
            gh = max(mask_bot, 1)
            ramp = max(mask_bot - by1, 1)
            grad = Image.new("L", (1, gh))
            for y in range(gh):
                grad.putpixel((0, y), int(peak * min(1.0, (gh - y) / ramp)))
        else:
            # 文字在下半部：底部遮罩，向上淡出
            mask_ref = by0 if box_style in ("outline", "card", "lines") else top
            mask_top = max(0, min(H - mask_h, int(mask_ref) - feather))
            gh = H - mask_top
            ramp = max(mask_ref - mask_top, 1)
            grad = Image.new("L", (1, gh))
            for y in range(gh):
                grad.putpixel((0, y), int(peak * min(1.0, y / ramp)))
        grad = grad.resize((W, gh))
        overlay = Image.new("RGB", (W, gh), (0, 0, 0))
        base = img.crop((0, mask_top, W, mask_top + gh))
        img.paste(Image.composite(overlay, base, grad), (0, mask_top))

    # 画标题边框（半透明需走 RGBA 合成）
    if lines and box_style != "none":
        ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        bw = int(cs.get("box_border_w", 4))
        bc = hex_rgb(cs.get("box_border", "#FFFFFF"))
        fill_a = int(255 * cs.get("box_fill_opacity", 38) / 100)
        fc = hex_rgb(cs.get("box_fill", "#000000"))
        rad = int(cs.get("box_radius", 22))
        if box_style == "outline":
            od.rounded_rectangle([bx0, by0, bx1, by1], radius=rad,
                                 fill=fc + (fill_a,), outline=bc + (255,), width=bw)
        elif box_style == "solid":
            od.rounded_rectangle([bx0, by0, bx1, by1], radius=rad,
                                 fill=hex_rgb(cs["accent"]) + (255,))
        elif box_style == "card":
            od.rounded_rectangle([bx0, by0, bx1, by1], radius=max(rad, 28),
                                 fill=fc + (max(fill_a, 90),),
                                 outline=bc + (150,), width=max(bw // 2, 1))
        elif box_style == "lines":
            lw = max(bw, 3)
            od.rectangle([bx0, by0, bx1, by0 + lw], fill=bc + (255,))
            od.rectangle([bx0, by1 - lw, bx1, by1], fill=bc + (255,))
        img = Image.alpha_composite(img.convert("RGBA"), ov).convert("RGB")
        draw = ImageDraw.Draw(img)

    # 实心色块上文字要反白，否则亮底亮字看不清
    body_color = hex_rgb("#111111") if box_style == "solid" else hex_rgb(cs["color"])
    accent_color = (hex_rgb(cs["color"]) if box_style == "solid"
                    else hex_rgb(cs["accent"]))

    for i, (segs, widths, total) in enumerate(rows):
        if not segs:
            continue
        if cs["align"] == "center":
            x = blk_x0 + (max_w - total) / 2
        elif cs["align"] == "right":
            x = blk_x1 - total
        else:
            x = blk_x0
        y = top + i * line_h
        for (seg, is_accent), sw in zip(segs, widths):
            color = accent_color if is_accent else body_color
            kw = {}
            if cs.get("stroke_w"):
                kw = {"stroke_width": cs["stroke_w"],
                      "stroke_fill": hex_rgb(cs["stroke_color"])}
            draw.text((x, y), seg, font=font, fill=color, **kw)
            x += sw

    if safe_guides:
        g = ImageDraw.Draw(img, "RGBA")
        g.rectangle([0, 0, W - 1, int(H * 0.09)], fill=(255, 0, 0, 60))
        g.rectangle([0, int(H * 0.86), W - 1, H - 1], fill=(255, 0, 0, 60))
        sq = int(W)
        gy = (H - sq) // 2
        g.rectangle([0, gy, W - 1, gy + sq], outline=(0, 255, 200, 220), width=4)
    box = (int(bx0), int(by0), int(bx1), int(by1)) if lines else None
    return img, box


# ------------------------------------------------------------------ export
AFMT = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"


def burn(video: Path, subs, style, dest: Path, cover: Path = None, lead: float = 0.0,
         poster: bool = False, outro: Path = None, wm_boxes=None):
    """烧硬字幕，可选在片头接封面图、片尾接 logo 视频。
    所有片段统一到主视频的分辨率/帧率/音频格式后再拼。"""
    info = probe(video)
    W, H, FPS = info["w"], info["h"], info["fps"]
    work = TMP / uuid.uuid4().hex
    work.mkdir(parents=True, exist_ok=True)
    try:
        has_sub = bool(subs)
        if has_sub:
            (work / "sub.ass").write_text(build_ass(subs, style, W, H),
                                          encoding="utf-8-sig")
        target = dest.resolve()
        stage = (work / "stage.mp4").resolve() if poster else target
        enc = ["-c:v", "libx264", "-preset", "medium", "-crf", "20",
               "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
        # 先去水印再叠字幕，字幕才不会被 delogo 的插值糊到
        wm = wm_filter(wm_boxes, W, H) if wm_boxes else ""

        # 组装片段：封面 → 正片 → 片尾
        inputs, segs = [], []
        if cover and lead > 0:
            shutil.copy(cover, work / "cover.jpg")
            inputs.append(["-loop", "1", "-t", f"{lead}", "-i", "cover.jpg"])
            segs.append({"in": len(inputs) - 1, "dur": lead, "audio": False})
        inputs.append(["-i", str(video.resolve())])
        segs.append({"in": len(inputs) - 1, "dur": info["duration"],
                     "audio": info["has_audio"], "main": True})
        if outro:
            oi = probe(Path(outro))
            inputs.append(["-i", str(Path(outro).resolve())])
            segs.append({"in": len(inputs) - 1, "dur": oi["duration"],
                         "audio": oi["has_audio"]})

        if len(segs) == 1:
            # 只有正片：走快速路径，音频直接复制
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(video.resolve())]
            vf = wm + ("ass=sub.ass" if has_sub else "")
            if vf:
                cmd += ["-vf", vf.rstrip(",")]
            cmd += enc + ["-c:a", "copy", str(stage)]
        else:
            need_audio = any(s["audio"] for s in segs)
            if need_audio:      # 无声片段补等长静音，否则 concat 会错位
                for s in segs:
                    if not s["audio"]:
                        inputs.append(["-f", "lavfi", "-t", f"{s['dur']:.3f}",
                                       "-i", "anullsrc=r=44100:cl=stereo"])
                        s["silent"] = len(inputs) - 1
            geom = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
                    f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS},"
                    f"format=yuv420p")
            fc, vl, al = [], [], []
            for k, s in enumerate(segs):
                pre = (wm + ("ass=sub.ass," if has_sub else "")) if s.get("main") else ""
                fc.append(f"[{s['in']}:v]{pre}{geom}[v{k}]")
                vl.append(f"[v{k}]")
                if need_audio:
                    src = s["in"] if s["audio"] else s["silent"]
                    fc.append(f"[{src}:a]{AFMT}[a{k}]")
                    al.append(f"[a{k}]")
            n = len(segs)
            fc.append(f"{''.join(vl)}concat=n={n}:v=1:a=0[outv]")
            maps = ["-map", "[outv]"]
            if need_audio:
                fc.append(f"{''.join(al)}concat=n={n}:v=0:a=1[outa]")
                maps += ["-map", "[outa]", "-c:a", "aac", "-b:a", "160k"]
            cmd = ["ffmpeg", "-y", "-v", "error"]
            for i in inputs:
                cmd += i
            cmd += ["-filter_complex", ";".join(fc)] + maps + enc + [str(stage)]
        run(cmd, cwd=str(work))

        if poster and cover:
            run(["ffmpeg", "-y", "-v", "error", "-i", str(stage),
                 "-i", str(cover.resolve()), "-map", "0", "-map", "1",
                 "-c", "copy", "-c:v:1", "mjpeg", "-disposition:v:1",
                 "attached_pic", str(target)], cwd=str(work))
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------- API
class SubsIn(BaseModel):
    subs: list


class CoverIn(BaseModel):
    vid: str
    title: str = ""
    frame_at: float = 0.0
    style: dict | None = None
    guides: bool = False
    pos: list[float] | None = None      # 标题块中心，归一化；None=自动居中
    center: bool = True                 # 水平锁定居中（只能上下拖）


class ExportIn(BaseModel):
    vids: list[str]
    do_sub: bool = True                 # 兼容旧字段
    burn_sub: bool | None = None        # 是否把字幕烧进画面
    do_cover: bool = True               # 是否另存封面 jpg
    cover_lead: float | None = None
    embed_poster: bool | None = None
    outro: str | None = None
    do_wm: bool = False                 # 是否去水印


class StyleIn(BaseModel):
    style: dict


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/videos")
def list_videos():
    out = []
    for p in sorted(MEDIA_DIR.rglob("*")):
        if p.suffix.lower() not in VIDEO_EXT or not p.is_file():
            continue
        if ROOT in p.parents:
            continue
        try:
            info = probe(p)
        except Exception:
            continue
        if not info["w"]:
            continue
        vid = vid_of(p)
        f = proj_file(vid)
        proj = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        out.append({
            "vid": vid, "name": p.name,
            "rel": str(p.relative_to(MEDIA_DIR)).replace("\\", "/"),
            "path": str(p), **info,
            "has_subs": bool(proj.get("subs")),
            "n_subs": len(proj.get("subs") or []),
            "title": (proj.get("cover") or {}).get("title", ""),
            "frame_at": (proj.get("cover") or {}).get("frame_at", 0.0),
            "pos": (proj.get("cover") or {}).get("pos"),
            "center": (proj.get("cover") or {}).get("center", True),
            "wm_n": len((proj.get("wm") or {}).get("boxes") or []),
        })
    return out


@app.get("/api/thumb/{vid}")
def thumb(vid: str, at: float = 0.0, t: float = 0):
    proj = load_proj(vid) if proj_file(vid).exists() else None
    path = Path(proj["path"]) if proj else None
    if path is None:
        for v in list_videos():
            if v["vid"] == vid:
                path = Path(v["path"])
                break
    if not path or not path.exists():
        raise HTTPException(404, "视频不存在")
    dest = TMP / f"thumb_{vid}_{at:.2f}.jpg"
    if not dest.exists():
        extract_frame(path, dest, at)
    return FileResponse(dest, media_type="image/jpeg")


@app.get("/api/video/{vid}")
def raw_video(vid: str):
    for v in list_videos():
        if v["vid"] == vid:
            return FileResponse(v["path"], media_type="video/mp4")
    raise HTTPException(404, "视频不存在")


@app.get("/api/style")
def get_style():
    return load_style()


@app.post("/api/style")
def set_style(body: StyleIn):
    cur = load_style()
    for k, v in (body.style or {}).items():
        cur.setdefault(k, {}).update(v)
    style_file().write_text(json.dumps(cur, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    return cur


@app.post("/api/transcribe")
def start_transcribe(body: dict):
    vids = body.get("vids") or []
    metas = {v["vid"]: v for v in list_videos()}
    job = uuid.uuid4().hex[:8]
    _jobs[job] = {"total": len(vids), "done": 0, "state": "running",
                  "current": "", "errors": [], "log": []}

    def work():
        try:
            get_asr()
        except Exception as e:
            _jobs[job].update(state="error", errors=[f"ASR 模型加载失败: {e}"])
            return
        for vid in vids:
            m = metas.get(vid)
            if not m:
                _jobs[job]["errors"].append(f"{vid} 未找到")
                _jobs[job]["done"] += 1
                continue
            _jobs[job]["current"] = m["name"]
            try:
                subs = transcribe(Path(m["path"]))
                f = proj_file(vid)
                proj = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
                proj.update({"vid": vid, "path": m["path"], "name": m["name"],
                             "w": m["w"], "h": m["h"], "duration": m["duration"],
                             "subs": subs})
                proj.setdefault("cover", {"title": "", "frame_at": 0.0})
                save_proj(vid, proj)
                if subs:
                    _jobs[job]["log"].append(f"{m['name']}：{len(subs)} 句")
                else:
                    mv = mean_volume(Path(m["path"]))
                    why = (f"音轨静音（{mv:.0f}dB）" if mv is not None and mv < -60
                           else "未检测到人声")
                    _jobs[job]["errors"].append(f"{m['name']}: 0 句 — {why}")
            except Exception as e:
                _jobs[job]["errors"].append(f"{m['name']}: {e}")
            _jobs[job]["done"] += 1
        _jobs[job]["state"] = "done"
        _jobs[job]["current"] = ""

    threading.Thread(target=work, daemon=True).start()
    return {"job": job}


@app.get("/api/job/{job}")
def job_status(job: str):
    if job not in _jobs:
        raise HTTPException(404, "任务不存在")
    return _jobs[job]


@app.get("/api/subs/{vid}")
def get_subs(vid: str):
    proj = load_proj(vid)
    return {"subs": proj.get("subs") or [], "name": proj.get("name"),
            "duration": proj.get("duration"), "w": proj.get("w"),
            "h": proj.get("h"), "cover": proj.get("cover") or {}}


@app.post("/api/subs/{vid}")
def set_subs(vid: str, body: SubsIn):
    proj = load_proj(vid)
    clean = []
    for s in body.subs:
        t = (s.get("text") or "").strip()
        if not t:
            continue
        clean.append({"start": float(s["start"]), "end": float(s["end"]),
                      "text": t})
    clean.sort(key=lambda x: x["start"])
    proj["subs"] = clean
    save_proj(vid, proj)
    return {"ok": True, "n": len(clean)}


@app.post("/api/cover/preview")
def cover_preview(body: CoverIn):
    metas = {v["vid"]: v for v in list_videos()}
    m = metas.get(body.vid)
    if not m:
        raise HTTPException(404, "视频不存在")
    style = load_style()
    if body.style:
        for k, v in body.style.items():
            style.setdefault(k, {}).update(v)
    f0 = proj_file(body.vid)
    p0 = json.loads(f0.read_text(encoding="utf-8")) if f0.exists() else {}
    wmb = ((p0.get("wm") or {}).get("boxes") or []
           if style.get("flow", {}).get("wm") else [])
    tag = "_wm" if wmb else ""
    frame = TMP / f"frm_{body.vid}_{body.frame_at:.2f}{tag}.jpg"
    if not frame.exists():
        extract_frame(Path(m["path"]), frame, body.frame_at, wmb,
                      (m["w"], m["h"]))
    img, box = render_cover(frame, body.title, style, body.guides, body.pos)
    out = TMP / f"prev_{body.vid}.jpg"
    img.save(out, quality=88)

    f = proj_file(body.vid)
    proj = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    proj.update({"vid": body.vid, "path": m["path"], "name": m["name"],
                 "w": m["w"], "h": m["h"], "duration": m["duration"]})
    proj["cover"] = {"title": body.title, "frame_at": body.frame_at,
                     "pos": body.pos, "center": body.center}
    proj.setdefault("subs", [])
    save_proj(body.vid, proj)
    return FileResponse(out, media_type="image/jpeg", headers={
        "Cache-Control": "no-store",
        "X-Box": ",".join(map(str, box)) if box else "",
        "X-Size": f"{m['w']},{m['h']}",
        "Access-Control-Expose-Headers": "X-Box,X-Size",
    })


class SubPrevIn(BaseModel):
    vid: str
    idx: int = 0
    style: dict | None = None
    guides: bool = True


@app.post("/api/sub/preview")
def sub_preview(body: SubPrevIn):
    """用 libass 渲染真实的一帧，预览效果与烧录成品完全一致。"""
    proj = load_proj(body.vid)
    subs = proj.get("subs") or []
    if not subs:
        raise HTTPException(400, "该视频还没有字幕")
    idx = max(0, min(body.idx, len(subs) - 1))
    s = subs[idx]
    style = load_style()
    if body.style:
        for k, v in body.style.items():
            style.setdefault(k, {}).update(v)
    st = style["sub"]
    W, H = proj["w"], proj["h"]
    video = Path(proj["path"])
    t = max(0.05, (s["start"] + s["end"]) / 2)

    work = TMP / uuid.uuid4().hex
    work.mkdir(parents=True, exist_ok=True)
    out = TMP / f"subprev_{body.vid}.jpg"
    try:
        (work / "sub.ass").write_text(build_ass(subs, style, W, H),
                                      encoding="utf-8-sig")
        run(["ffmpeg", "-y", "-v", "error", "-copyts", "-ss", f"{t:.3f}",
             "-i", str(video.resolve()), "-vf", "ass=sub.ass",
             "-frames:v", "1", "-q:v", "3", str(out.resolve())], cwd=str(work))
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # 字幕块位置估算（供前端拖拽热区用；中文字宽≈字号，半角≈一半）
    lines = wrap_cn(s["text"], st["max_chars"])
    n = max(len(lines), 1)
    lh = st["size"] * 1.2
    blk_h = lh * n
    bottom = H - st["bottom_margin"]
    widest = max((sum(1.0 if ord(c) > 0x2E80 else 0.55 for c in l)
                  for l in lines), default=1)
    bw = min(widest * st["size"], W - 40)
    box = (int((W - bw) / 2), int(bottom - blk_h), int((W + bw) / 2), int(bottom))

    if body.guides:
        img = Image.open(out).convert("RGB")
        g = ImageDraw.Draw(img, "RGBA")
        # 视频号底部约 14% 会被按钮/文案遮挡
        g.rectangle([0, int(H * 0.86), W - 1, H - 1], fill=(255, 60, 60, 55))
        g.line([0, int(H * 0.86), W - 1, int(H * 0.86)], fill=(255, 90, 90, 210),
               width=3)
        img.save(out, quality=88)

    return FileResponse(out, media_type="image/jpeg", headers={
        "Cache-Control": "no-store",
        "X-Box": ",".join(map(str, box)),
        "X-Size": f"{W},{H}",
        "X-Text": str(idx),
        "Access-Control-Expose-Headers": "X-Box,X-Size,X-Text",
    })


class WmDetectIn(BaseModel):
    vids: list[str]
    corners: list[str] = ["tl", "br"]


class WmPrevIn(BaseModel):
    vid: str
    boxes: list[dict] = []
    at: float | None = None
    side_by_side: bool = True


@app.post("/api/wm/detect")
def wm_detect(body: WmDetectIn):
    """批量自动检测；结果存进各视频的工程数据。"""
    metas = {v["vid"]: v for v in list_videos()}
    job = uuid.uuid4().hex[:8]
    _jobs[job] = {"total": len(body.vids), "done": 0, "state": "running",
                  "current": "", "errors": [], "log": []}

    def work():
        for vid in body.vids:
            m = metas.get(vid)
            if not m:
                _jobs[job]["done"] += 1
                continue
            _jobs[job]["current"] = m["name"]
            try:
                res = detect_watermarks(Path(m["path"]), tuple(body.corners))
                f = proj_file(vid)
                proj = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
                proj.update({"vid": vid, "path": m["path"], "name": m["name"],
                             "w": m["w"], "h": m["h"], "duration": m["duration"]})
                proj.setdefault("subs", [])
                proj.setdefault("cover", {"title": "", "frame_at": 0.0})
                old = (proj.get("wm") or {}).get("boxes")
                proj["wm"] = {"boxes": res["boxes"], "auto": True}
                save_proj(vid, proj)
                if res["boxes"]:
                    d = "、".join(f"{b['corner']} {b['w']}×{b['h']}"
                                 for b in res["boxes"])
                    _jobs[job]["log"].append(f"{m['name']}：找到 {d}")
                else:
                    _jobs[job]["log"].append(f"{m['name']}：未发现固定水印")
            except Exception as e:
                _jobs[job]["errors"].append(f"{m['name']}: {e}")
            _jobs[job]["done"] += 1
        _jobs[job]["state"] = "done"
        _jobs[job]["current"] = ""

    threading.Thread(target=work, daemon=True).start()
    return {"job": job}


@app.get("/api/wm/{vid}")
def wm_get(vid: str):
    proj = load_proj(vid)
    return {"wm": proj.get("wm") or {"boxes": [], "auto": False},
            "w": proj.get("w"), "h": proj.get("h"),
            "duration": proj.get("duration")}


@app.post("/api/wm/preview")
def wm_preview(body: WmPrevIn):
    """渲染去除前后的对比图，左原图右效果。"""
    proj = load_proj(body.vid)
    W, H = proj["w"], proj["h"]
    video = Path(proj["path"])
    at = body.at if body.at is not None else min(1.0, proj.get("duration", 2) / 3)
    work = TMP / uuid.uuid4().hex
    work.mkdir(parents=True, exist_ok=True)
    out = TMP / f"wmprev_{body.vid}.jpg"
    try:
        vf = wm_filter(body.boxes, W, H).rstrip(",")
        raw = work / "raw.jpg"
        run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.3f}",
             "-i", str(video.resolve()), "-frames:v", "1", "-q:v", "2",
             str(raw)], cwd=str(work))
        if vf:
            fixed = work / "fixed.jpg"
            run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.3f}",
                 "-i", str(video.resolve()), "-vf", vf, "-frames:v", "1",
                 "-q:v", "2", str(fixed)], cwd=str(work))
        else:
            fixed = raw
        a = Image.open(raw).convert("RGB")
        b = Image.open(fixed).convert("RGB")
        if body.side_by_side:
            gap = 8
            canvas = Image.new("RGB", (W * 2 + gap, H), (20, 22, 28))
            canvas.paste(a, (0, 0))
            canvas.paste(b, (W + gap, 0))
            d = ImageDraw.Draw(canvas)
            try:
                f = ImageFont.truetype(FONTS["yahei-bold"][0], 34, index=0)
            except Exception:
                f = None
            # 标签放底部居中，避免盖住角落的水印
            for cx, label in ((W // 2, "处理前"), (W + gap + W // 2, "处理后")):
                d.rectangle([cx - 62, H - 66, cx + 62, H - 14], fill=(0, 0, 0))
                d.text((cx - 51, H - 60), label, font=f, fill=(255, 255, 255))
            # 标出水印框位置
            for bx in body.boxes:
                d.rectangle([bx["x"], bx["y"], bx["x"] + bx["w"], bx["y"] + bx["h"]],
                            outline=(255, 90, 90), width=3)
            canvas.save(out, quality=86)
        else:
            b.save(out, quality=88)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return FileResponse(out, media_type="image/jpeg", headers={
        "Cache-Control": "no-store", "X-Size": f"{W},{H}",
        "Access-Control-Expose-Headers": "X-Size"})


@app.post("/api/wm/{vid}/save")
def wm_save(vid: str, body: dict):
    proj = load_proj(vid)
    proj["wm"] = {"boxes": body.get("boxes") or [], "auto": False}
    save_proj(vid, proj)
    return {"ok": True, "n": len(proj["wm"]["boxes"])}


def resolve_outro(val: str):
    """片尾可以是 assets 里的文件名，也可以是任意绝对路径。"""
    if not val:
        return None
    p = ASSETS / val
    if p.exists():
        return p
    p = Path(val)
    return p if p.exists() and p.is_file() else None


@app.get("/api/logos")
def list_logos():
    items = []
    for p in sorted(ASSETS.iterdir()):
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXT:
            continue
        try:
            info = probe(p)
        except Exception:
            continue
        items.append({"name": p.name, "w": info["w"], "h": info["h"],
                      "duration": round(info["duration"], 2),
                      "has_audio": info["has_audio"],
                      "size": p.stat().st_size})
    return items


@app.post("/api/logo/upload")
async def upload_logo(file: UploadFile = File(...)):
    name = Path(file.filename or "logo.mp4").name
    if Path(name).suffix.lower() not in VIDEO_EXT:
        raise HTTPException(400, f"不支持的格式：{Path(name).suffix}")
    dest = ASSETS / name
    i = 1
    while dest.exists():                      # 重名不覆盖
        dest = ASSETS / f"{Path(name).stem}_{i}{Path(name).suffix}"
        i += 1
    with dest.open("wb") as f:
        while chunk := await file.read(1 << 20):
            f.write(chunk)
    try:
        info = probe(dest)
        if not info["w"]:
            raise ValueError("没有视频流")
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, f"不是有效的视频文件：{e}")
    return {"name": dest.name, "w": info["w"], "h": info["h"],
            "duration": round(info["duration"], 2),
            "has_audio": info["has_audio"], "size": dest.stat().st_size}


@app.delete("/api/logo/{name}")
def delete_logo(name: str):
    p = ASSETS / Path(name).name
    if not p.exists():
        raise HTTPException(404, "文件不存在")
    p.unlink()
    return {"ok": True}


@app.get("/api/logo/thumb/{name}")
def logo_thumb(name: str):
    p = ASSETS / Path(name).name
    if not p.exists():
        raise HTTPException(404, "文件不存在")
    dest = TMP / f"logothumb_{p.stem}.jpg"
    if not dest.exists():
        extract_frame(p, dest, 0)
    return FileResponse(dest, media_type="image/jpeg")


@app.post("/api/export")
def start_export(body: ExportIn):
    metas = {v["vid"]: v for v in list_videos()}
    job = uuid.uuid4().hex[:8]
    _jobs[job] = {"total": len(body.vids), "done": 0, "state": "running",
                  "current": "", "errors": [], "log": [], "files": []}
    style = load_style()

    def work():
        for vid in body.vids:
            m = metas.get(vid)
            if not m:
                _jobs[job]["errors"].append(f"{vid} 未找到")
                _jobs[job]["done"] += 1
                continue
            _jobs[job]["current"] = m["name"]
            stem = Path(m["name"]).stem
            try:
                proj = load_proj(vid) if proj_file(vid).exists() else {}
                cv = proj.get("cover") or {}
                lead = (body.cover_lead if body.cover_lead is not None
                        else float(style.get("video", {}).get("cover_lead", 1.0)))
                poster = (body.embed_poster if body.embed_poster is not None
                          else bool(style.get("video", {}).get("embed_poster", False)))
                outro = resolve_outro(body.outro if body.outro is not None
                                      else style.get("video", {}).get("outro", ""))

                burn_sub = (body.burn_sub if body.burn_sub is not None
                            else body.do_sub)
                wmb = ((proj.get("wm") or {}).get("boxes") or []
                       if body.do_wm else [])
                # 只要要出封面图、或要把封面接进片头，都得先渲染封面
                cover_path = None
                if body.do_cover or lead > 0:
                    at = float(cv.get("frame_at") or 0)
                    frame = TMP / f"frm_{vid}_{at:.2f}{'_wm' if wmb else ''}.jpg"
                    if not frame.exists():
                        extract_frame(Path(m["path"]), frame, at, wmb,
                                      (m["w"], m["h"]))
                    img, _ = render_cover(frame, cv.get("title", ""), style,
                                          pos=cv.get("pos"))
                    if body.do_cover:
                        cover_path = OUTPUT / f"{stem}_封面.jpg"
                        img.save(cover_path, quality=94)
                        _jobs[job]["files"].append(cover_path.name)
                    else:
                        cover_path = TMP / f"cover_{vid}.jpg"
                        img.save(cover_path, quality=94)

                subs = (proj.get("subs") or []) if burn_sub else []
                wm_boxes = wmb
                # 全无则不必产出视频（可能只是导封面图）
                if subs or lead > 0 or outro or wm_boxes:
                    vp = OUTPUT / f"{stem}_成品.mp4"
                    burn(Path(m["path"]), subs, style, vp,
                         cover=cover_path if lead > 0 else None,
                         lead=lead, poster=poster, outro=outro,
                         wm_boxes=wm_boxes)
                    _jobs[job]["files"].append(vp.name)
                    if burn_sub and not subs:
                        _jobs[job]["errors"].append(
                            f"{m['name']}: 未识别字幕，成品不带字幕")
                elif not body.do_cover:
                    _jobs[job]["errors"].append(f"{m['name']}: 没有可导出的内容")
                _jobs[job]["log"].append(f"{m['name']} 完成")
            except Exception as e:
                _jobs[job]["errors"].append(f"{m['name']}: {e}")
            _jobs[job]["done"] += 1
        _jobs[job]["state"] = "done"
        _jobs[job]["current"] = ""

    threading.Thread(target=work, daemon=True).start()
    return {"job": job}


@app.get("/api/output")
def list_output():
    items = []
    for p in sorted(OUTPUT.iterdir(), key=lambda x: -x.stat().st_mtime):
        if p.is_file():
            items.append({"name": p.name, "size": p.stat().st_size,
                          "mtime": p.stat().st_mtime})
    return items


app.mount("/output", StaticFiles(directory=str(OUTPUT)), name="output")
app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8731, log_level="warning")
