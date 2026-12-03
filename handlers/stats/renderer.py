import io
import functools

from utils.fonts import get_ui_font, get_ui_mono
from .formatting import humanize_bytes, humanize_duration, shorten_text, clamp_percent

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:
    Image = None
    ImageDraw = None
    ImageFont = None

@functools.lru_cache(maxsize=32)
def load_font(size: int, mono: bool = False, weight: int = 400):
    if not ImageFont:
        return None
    if mono:
        return get_ui_mono(size)
    return get_ui_font(size, weight=weight)

def get_text_width(font, text):
    try:
        return font.getlength(text)
    except AttributeError:
        return font.getsize(text)[0]

def draw_rounded_rect(draw, xy, radius, fill=None, outline=None, width=1):
    x0, y0, x1, y1 = xy
    try:
        draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=fill, outline=outline, width=width)
    except Exception:
        draw.rectangle([x0, y0, x1, y1], fill=fill, outline=outline, width=width)

def draw_progress_bar(draw, x, y, w, h, pct, bg, fg, radius=None):
    pct = clamp_percent(pct)
    if radius is None:
        radius = h // 2 
    
    draw_rounded_rect(draw, (x, y, x + w, y + h), radius, fill=bg)
    fill_width = int(round(w * (pct / 100.0)))
    if fill_width > 0:
        fill_width = max(fill_width, radius * 2) if fill_width > 0 else 0
        if fill_width > w: 
            fill_width = w
        draw_rounded_rect(draw, (x, y, x + fill_width, y + h), radius, fill=fg)

def _scale(val: int) -> int:
    return int(val * 1.5)


def _draw_right(draw, text, x_base, y, font, fill):
    w = get_text_width(font, text)
    draw.text((x_base - w, y), text, font=font, fill=fill)


def _draw_cpu_card(draw, card, col_w, stats, fonts, colors):
    cx0, cy0, _, _ = card
    draw.text((cx0 + _scale(24), cy0 + _scale(24)), "CPU", font=fonts["heading"], fill=colors["title"])
    cpu = stats["cpu"]
    cpu_load = clamp_percent(cpu["load"])
    draw.text((cx0 + _scale(24), cy0 + _scale(76)), "Cores", font=fonts["body"], fill=colors["muted"])
    draw.text((cx0 + _scale(130), cy0 + _scale(76)), str(cpu["cores"]), font=fonts["body"], fill=colors["body"])
    draw.text((cx0 + _scale(24), cy0 + _scale(108)), "Freq", font=fonts["body"], fill=colors["muted"])
    draw.text((cx0 + _scale(130), cy0 + _scale(108)), f"{cpu['freq']}", font=fonts["body"], fill=colors["body"])
    draw_progress_bar(draw, cx0 + _scale(24), cy0 + _scale(196), col_w - _scale(48), _scale(13), cpu_load, colors["bar_bg"], colors["accent"])
    draw.text((cx0 + _scale(24), cy0 + _scale(222)), f"Load: {cpu_load:.1f}%", font=fonts["body"], fill=colors["body"])


def _draw_sys_card(draw, card, stats, fonts, colors):
    sx0, sy0, _, _ = card
    draw.text((sx0 + _scale(24), sy0 + _scale(24)), "System + Runtime", font=fonts["heading"], fill=colors["title"])
    sysi = stats["sys"]
    runtime = stats["runtime"]
    sys_data = [
        ("Host", shorten_text(sysi["hostname"], 40)),
        ("OS", shorten_text(sysi["os"], 40)),
        ("Kernel", sysi["kernel"]),
        ("Python", sysi["python"]),
        ("Uptime", sysi["uptime"]),
        ("Node", runtime["node"]),
        ("Deno", runtime["deno"]),
        ("yt-dlp", runtime["ytdlp"]),
        ("aria2c", runtime["aria2c"]),
        ("PTB", runtime["ptb"]),
        ("HTTP", f"aiohttp {runtime['aiohttp']}"),
        ("Core", f"Pillow {runtime['pillow']} • psutil {runtime['psutil']}"),
    ]
    sys_y = sy0 + _scale(72)
    for label, val in sys_data:
        draw.text((sx0 + _scale(24), sys_y), label, font=fonts["tiny"], fill=colors["muted"])
        draw.text((sx0 + _scale(130), sys_y), f":  {val}", font=fonts["tiny"], fill=colors["body"])
        sys_y += _scale(17)


def _draw_res_card(draw, card, col_w, stats, fonts, colors):
    rx0, ry0, rx1, _ = card
    draw.text((rx0 + _scale(24), ry0 + _scale(24)), "Memory + Disk", font=fonts["heading"], fill=colors["title"])
    right_align_x = rx1 - _scale(24)

    ram = stats["ram"]
    ram_pct = clamp_percent(ram["pct"])
    draw.text((rx0 + _scale(24), ry0 + _scale(70)), "RAM", font=fonts["body"], fill=colors["title"])
    _draw_right(draw, f"{humanize_bytes(ram['used'])} / {humanize_bytes(ram['total'])}", right_align_x, ry0 + _scale(70), fonts["body"], colors["muted"])
    draw_progress_bar(draw, rx0 + _scale(24), ry0 + _scale(98), col_w - _scale(48), _scale(13), ram_pct, colors["bar_bg"], colors["accent"])
    draw.text((rx0 + _scale(24), ry0 + _scale(118)), f"{ram_pct:.1f}%", font=fonts["small"], fill=colors["body"])

    swap = stats["swap"]
    swap_pct = clamp_percent(swap["pct"])
    draw.text((rx0 + _scale(24), ry0 + _scale(156)), "Swap", font=fonts["body"], fill=colors["title"])
    if int(swap["total"] or 0) > 0:
        _draw_right(draw, f"{humanize_bytes(swap['used'])} / {humanize_bytes(swap['total'])}", right_align_x, ry0 + _scale(156), fonts["body"], colors["muted"])
        draw_progress_bar(draw, rx0 + _scale(24), ry0 + _scale(184), col_w - _scale(48), _scale(13), swap_pct, colors["bar_bg"], colors["accent_soft"])
    else:
        _draw_right(draw, "N/A", right_align_x, ry0 + _scale(156), fonts["body"], colors["muted"])

    disk = stats["disk"]
    disk_pct = clamp_percent(disk["pct"])
    draw.text((rx0 + _scale(24), ry0 + _scale(224)), "Disk (/)", font=fonts["body"], fill=colors["title"])
    disk_info = f"{humanize_bytes(disk['used'])} / {humanize_bytes(disk['total'])}   •   Used {disk_pct:.1f}%   •   Free {humanize_bytes(disk['free'])}"
    _draw_right(draw, disk_info, right_align_x, ry0 + _scale(224), fonts["small"], colors["muted"])
    draw_progress_bar(draw, rx0 + _scale(24), ry0 + _scale(252), col_w - _scale(48), _scale(13), disk_pct, colors["bar_bg"], colors["accent"])


def _draw_net_card(draw, card, stats, net_speed, fonts, colors):
    nx0, ny0, nx1, _ = card
    draw.text((nx0 + _scale(24), ny0 + _scale(24)), "Host Traffic", font=fonts["heading"], fill=colors["title"])
    net = stats["net"]
    draw.text((nx0 + _scale(24), ny0 + _scale(70)), "RX Total", font=fonts["body"], fill=colors["muted"])
    draw.text((nx0 + _scale(140), ny0 + _scale(70)), str(humanize_bytes(net["rx"])), font=fonts["body"], fill=colors["body"])
    draw.text((nx0 + _scale(24), ny0 + _scale(102)), "TX Total", font=fonts["body"], fill=colors["muted"])
    draw.text((nx0 + _scale(140), ny0 + _scale(102)), str(humanize_bytes(net["tx"])), font=fonts["body"], fill=colors["body"])

    try:
        if isinstance(net_speed, dict):
            rxps = float(net_speed.get("rxps") or 0)
            txps = float(net_speed.get("txps") or 0)
            max_bps = float(net_speed.get("max_bps") or (10 * 1024 * 1024))
        else:
            rxps, txps = net_speed
            max_bps = 10 * 1024 * 1024

        rxp = min(100.0, max(0.0, (rxps / max_bps) * 100.0))
        txp = min(100.0, max(0.0, (txps / max_bps) * 100.0))

        draw.text((nx0 + _scale(24), ny0 + _scale(146)), "Speed", font=fonts["body"], fill=colors["title"])
        draw.text((nx0 + _scale(24), ny0 + _scale(174)), "RX/s", font=fonts["small"], fill=colors["muted"])
        draw.text((nx0 + _scale(80), ny0 + _scale(174)), f"{humanize_bytes(int(rxps))}/s", font=fonts["small"], fill=colors["body"])
        draw.text((nx0 + _scale(24), ny0 + _scale(200)), "TX/s", font=fonts["small"], fill=colors["muted"])
        draw.text((nx0 + _scale(80), ny0 + _scale(200)), f"{humanize_bytes(int(txps))}/s", font=fonts["small"], fill=colors["body"])

        bar_x = nx0 + _scale(64)
        bar_w = (nx1 - _scale(24)) - bar_x
        draw.text((nx0 + _scale(24), ny0 + _scale(234)), "RX", font=fonts["small"], fill=colors["title"])
        draw_progress_bar(draw, bar_x, ny0 + _scale(236), bar_w, _scale(12), rxp, colors["bar_bg"], colors["accent"])
        draw.text((nx0 + _scale(24), ny0 + _scale(258)), "TX", font=fonts["small"], fill=colors["title"])
        draw_progress_bar(draw, bar_x, ny0 + _scale(260), bar_w, _scale(12), txp, colors["bar_bg"], colors["accent_soft"])
    except Exception:
        pass


def _draw_bot_card(draw, card, right_col_x, stats, fonts, colors):
    bx0, by0, _, _ = card
    diag = stats.get("diagnostics") or {}
    process = diag.get("process") or {}
    draw.text((bx0 + _scale(24), by0 + _scale(24)), "Bot Process", font=fonts["heading"], fill=colors["title"])
    proc_left = [
        ("Uptime", humanize_duration(process.get("uptime"))),
        ("RSS", humanize_bytes(process.get("rss"))),
        ("CPU", f"{process.get('cpu', 0.0):.1f}% (1 core = 100%)"),
        ("Threads", str(process.get("threads", "N/A"))),
    ]
    proc_right = [
        ("FDs", str(process.get("fds", "N/A"))),
        ("Loop sample", f"{diag.get('loop_delay_ms', 0.0):.1f} ms"),
        ("API mode", str(diag.get("api_mode", "N/A"))),
        ("Quote API", str(diag.get("quote", "N/A"))),
    ]
    for rows, col_x in ((proc_left, bx0 + _scale(24)), (proc_right, right_col_x + _scale(24))):
        row_y = by0 + _scale(64)
        for label, val in rows:
            draw.text((col_x, row_y), label, font=fonts["small"], fill=colors["muted"])
            draw.text((col_x + _scale(130), row_y), str(val), font=fonts["small"], fill=colors["body"])
            row_y += _scale(30)


def render_dashboard(stats, net_speed=(0.0, 0.0)):
    if not Image or not ImageDraw or not ImageFont:
        return None

    width, height = 1920, 1560
    colors = {
        "title": (13, 20, 30),
        "body": (51, 65, 85),
        "muted": (100, 116, 139),
        "bar_bg": (226, 232, 240),
        "accent": (236, 72, 153),
        "accent_soft": (249, 168, 212),
    }
    card_border = (216, 224, 238)

    img = Image.new("RGB", (width, height), (244, 247, 251))
    grad = Image.new("RGB", (1, height))
    for y in range(height):
        t = y / max(1, height - 1)
        grad.putpixel((0, y), (
            int(230 + (255 - 230) * t),
            int(238 + (255 - 238) * t),
            int(245 + (255 - 245) * t),
        ))
    img.paste(grad.resize((width, height)), (0, 0))
    draw = ImageDraw.Draw(img)

    fonts = {
        "title": load_font(_scale(36), weight=700),
        "heading": load_font(_scale(24), weight=600),
        "body": load_font(_scale(18), weight=400),
        "small": load_font(_scale(15), weight=400),
        "tiny": load_font(_scale(14), weight=500),
    }

    draw.text((_scale(40), _scale(40)), "System Stats", font=fonts["title"], fill=colors["title"])

    margin = _scale(40)
    gap = _scale(24)
    col_w = (width - margin * 2 - gap) // 2
    left_x = margin
    right_x = margin + col_w + gap

    y1, h1 = _scale(120), _scale(290)
    y2, h2 = y1 + h1 + gap, _scale(300)
    y3, h3 = y2 + h2 + gap, _scale(230)

    cpu_card = (left_x, y1, left_x + col_w, y1 + h1)
    sys_card = (right_x, y1, right_x + col_w, y1 + h1)
    res_card = (left_x, y2, left_x + col_w, y2 + h2)
    net_card = (right_x, y2, right_x + col_w, y2 + h2)
    bot_card = (margin, y3, width - margin, y3 + h3)

    for rect in (cpu_card, sys_card, res_card, net_card, bot_card):
        draw_rounded_rect(draw, rect, _scale(24), fill=(255, 255, 255), outline=card_border, width=1)

    _draw_cpu_card(draw, cpu_card, col_w, stats, fonts, colors)
    _draw_sys_card(draw, sys_card, stats, fonts, colors)
    _draw_res_card(draw, res_card, col_w, stats, fonts, colors)
    _draw_net_card(draw, net_card, stats, net_speed, fonts, colors)
    _draw_bot_card(draw, bot_card, right_x, stats, fonts, colors)

    bio = io.BytesIO()
    bio.name = "stats.png"
    img.save(bio, format="PNG", compress_level=3)
    bio.seek(0)
    return bio
