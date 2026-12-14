"""Optional in-memory 2x Retina HD diverging bar chart card PNG renderer for Telegram sendPhoto.

- Zero mandatory third-party dependencies: if Pillow (`PIL`) is not installed, returns None so callers
  gracefully fall back to the clean native Telegram `<blockquote>` card.
- Zero files written to disk or Git: renders strictly into an in-memory `io.BytesIO` PNG buffer.
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

from event_radar.sentiment import MACRO_FALLBACK_SECTOR, MarketSentimentSnapshot, SectorSentimentRow

_BOLD_CJK_FONT_CANDIDATES: tuple[tuple[str, int], ...] = (
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 2),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
    ("/usr/share/fonts/truetype/noto/NotoSansSC-Bold.ttf", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
    ("/System/Library/Fonts/PingFang.ttc", 0),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ("C:/Windows/Fonts/msyhbd.ttc", 0),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
)

_REGULAR_CJK_FONT_CANDIDATES: tuple[tuple[str, int], ...] = (
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/noto/NotoSansSC-Regular.ttf", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
    ("/System/Library/Fonts/PingFang.ttc", 0),
    ("C:/Windows/Fonts/msyh.ttc", 0),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0),
)

_WINDOW_ZH = {
    "rolling": "综合存续",
    "pre_open": "盘前增量",
    "session_day": "今日盘面",
    "post_close": "盘后增量",
    "full": "综合存续",
    "morning": "早间盘前",
    "evening": "晚间盘后预演",
}

# Institutional Dark Terminal Palette (crisp inside both light & dark Telegram bubbles)
_BG_OUTER = (11, 18, 32)
_BG_CARD = (17, 24, 39)
_BORDER_CARD = (31, 45, 69)
_BG_PINNED = (23, 34, 54)
_BG_BRIEF = (21, 31, 49)
_ACCENT_BLUE = (59, 130, 246)
_ACCENT_AMBER = (217, 119, 6)
_TRACK_BG = (30, 41, 59)
_TRACK_BORDER = (44, 58, 82)
_AXIS_COLOR = (100, 116, 139)
_DIVIDER = (38, 51, 74)

_TEXT_MAIN = (248, 250, 252)
_TEXT_SUB = (148, 163, 184)
_TEXT_MUTED = (100, 116, 139)

_GREEN = (34, 197, 94)
_GREEN_TEXT = (74, 222, 128)
_GREEN_BG = (20, 56, 38)

_RED = (239, 68, 68)
_RED_TEXT = (248, 113, 113)
_RED_BG = (66, 26, 33)

# Backwards-compatible aliases
_BULL = _GREEN
_BULL_TEXT = _GREEN_TEXT
_BULL_BG = _GREEN_BG
_BEAR = _RED
_BEAR_TEXT = _RED_TEXT
_BEAR_BG = _RED_BG

_WARN = (245, 158, 11)
_WARN_TEXT = (251, 191, 36)
_WARN_BG = (64, 48, 20)

_NEU_BG = (30, 41, 59)
_CHIP_BG = (30, 45, 68)
_CHIP_TEXT = (186, 214, 247)

# Strip supplementary-plane emojis / variation selectors so Linux NotoSansCJK never draws tofu boxes
_NON_BMP_RE = re.compile(r"[\U00010000-\U0010FFFF\u2600-\u27BF\uFE0E\uFE0F]")


def _clean_font_text(text: str) -> str:
    return re.sub(r"\s+", " ", _NON_BMP_RE.sub("", text or "")).strip()


def _palette_for_scheme(color_scheme: str) -> dict[str, tuple[int, int, int]]:
    """Return semantic bull/bear colors ('cn' = red-up/green-down default; 'intl' = green-up/red-down)."""
    if (color_scheme or "cn").strip().lower() == "intl":
        return {
            "bull": _GREEN,
            "bull_text": _GREEN_TEXT,
            "bull_bg": _GREEN_BG,
            "bull_bar_txt": _BG_OUTER,
            "bear": _RED,
            "bear_text": _RED_TEXT,
            "bear_bg": _RED_BG,
            "bear_bar_txt": _TEXT_MAIN,
        }
    return {
        "bull": _RED,
        "bull_text": _RED_TEXT,
        "bull_bg": _RED_BG,
        "bull_bar_txt": _TEXT_MAIN,
        "bear": _GREEN,
        "bear_text": _GREEN_TEXT,
        "bear_bg": _GREEN_BG,
        "bear_bar_txt": _BG_OUTER,
    }


def _load_font(image_font_mod: Any, size: int, bold: bool = False) -> Any:
    candidates = _BOLD_CJK_FONT_CANDIDATES if bold else _REGULAR_CJK_FONT_CANDIDATES
    for path_str, index in candidates:
        if Path(path_str).is_file():
            try:
                return image_font_mod.truetype(path_str, size=size, index=index)
            except Exception:  # noqa: BLE001
                try:
                    return image_font_mod.truetype(path_str, size=size)
                except Exception:  # noqa: BLE001
                    continue
    return image_font_mod.load_default()


def _regime_style(
    regime: str,
    palette: dict[str, tuple[int, int, int]] | None = None,
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    pal = palette or _palette_for_scheme("cn")
    if regime in ("多头主线", "偏多催化", "暖风偏多"):
        return pal["bull_bg"], pal["bull_text"]
    if regime in ("风险密集", "偏空承压", "偏冷承压", "风险偏多"):
        return pal["bear_bg"], pal["bear_text"]
    if regime in ("多空分歧", "结构分化", "多空拉锯"):
        return _WARN_BG, _WARN_TEXT
    return _NEU_BG, _TEXT_SUB


def _net_color(
    net: float,
    palette: dict[str, tuple[int, int, int]] | None = None,
) -> tuple[int, int, int]:
    pal = palette or _palette_for_scheme("cn")
    if net >= 10.0:
        return pal["bull_text"]
    if net <= -10.0:
        return pal["bear_text"]
    return _WARN_TEXT


def _wrap_cjk_lines(
    draw: Any,
    text: str,
    font: Any,
    max_width: float,
    max_lines: int = 3,
) -> list[str]:
    """Wrap CJK + ASCII plain text cleanly within pixel budget."""
    clean = _clean_font_text(text)
    if not clean:
        return []
    lines: list[str] = []
    cur = ""
    for ch in clean:
        cand = cur + ch
        if draw.textlength(cand, font=font) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            if len(lines) >= max_lines:
                # Truncate last line neatly with ellipsis
                last = lines[-1]
                while last and draw.textlength(last + "…", font=font) > max_width:
                    last = last[:-1]
                lines[-1] = last + "…"
                return lines
            cur = ch
    if cur:
        if len(lines) < max_lines:
            lines.append(cur)
        else:
            last = lines[-1]
            while last and draw.textlength(last + "…", font=font) > max_width:
                last = last[:-1]
            lines[-1] = last + "…"
    return lines


def _draw_pill(
    draw: Any,
    x: int,
    y: int,
    text: str,
    font: Any,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
    pad_x: int = 12,
    pad_y: int = 5,
    right_align: bool = False,
) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    w = tw + pad_x * 2
    h = th + pad_y * 2
    left = x - w if right_align else x
    draw.rounded_rectangle((left, y, left + w, y + h), radius=h // 2, fill=bg)
    draw.text((left + pad_x, y + pad_y - bbox[1]), text, font=font, fill=fg)
    return w


def render_sentiment_card_png(
    snapshot: MarketSentimentSnapshot,
    max_industries: int = 11,
    *,
    color_scheme: str = "cn",
    one_liner: str = "",
    weather_label: str = "",
    hot_words: list[str] | None = None,
) -> bytes | None:
    """Render a 2x Retina dark-terminal diverging bar chart card into in-memory PNG bytes.

    Defaults to A-share ``cn`` convention (红多绿空); pass ``color_scheme="intl"`` for green-up/red-down.
    Returns None gracefully if optional Pillow (`PIL`) is unavailable or no active sectors exist.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None

    active = [s for s in snapshot.sectors if s.bull_score > 0 or s.bear_score > 0]
    if not active:
        return None

    macro_row = next((s for s in active if s.sector == MACRO_FALLBACK_SECTOR), None)
    industry_rows = [s for s in active if s.sector != MACRO_FALLBACK_SECTOR][:max_industries]
    if macro_row is None and not industry_rows:
        return None

    pal = _palette_for_scheme(color_scheme)

    # Fonts (2x Retina scale on 1200px canvas)
    f_title = _load_font(ImageFont, 34, bold=True)
    f_sub = _load_font(ImageFont, 21, bold=False)
    f_head = _load_font(ImageFont, 20, bold=True)
    f_sector = _load_font(ImageFont, 25, bold=True)
    f_meta = _load_font(ImageFont, 18, bold=False)
    f_num = _load_font(ImageFont, 26, bold=True)
    f_pill = _load_font(ImageFont, 19, bold=True)
    f_pin = _load_font(ImageFont, 16, bold=True)
    f_bar_val = _load_font(ImageFont, 16, bold=True)
    f_brief = _load_font(ImageFont, 20, bold=False)
    f_chip = _load_font(ImageFont, 16, bold=True)
    f_footer = _load_font(ImageFont, 18, bold=False)

    # Layout constants
    width = 1200
    outer_pad = 24
    inner_pad = 34
    header_h = 144
    col_head_h = 44
    macro_h = 84 if macro_row is not None else 0
    divider_h = 22 if (macro_row is not None and industry_rows) else 0
    row_h = 68
    footer_h = 54

    # Pre-measure optional plain-language briefing & hot-words banner
    clean_one_liner = _clean_font_text(one_liner)
    clean_weather = _clean_font_text(weather_label)
    clean_words = [_clean_font_text(w) for w in (hot_words or []) if _clean_font_text(w)][:6]

    probe_img = Image.new("RGB", (10, 10), _BG_OUTER)
    probe_draw = ImageDraw.Draw(probe_img)
    brief_inner_w = (width - outer_pad * 2 - inner_pad * 2) - 44
    brief_lines = _wrap_cjk_lines(probe_draw, clean_one_liner, f_brief, brief_inner_w, max_lines=3)
    has_brief_banner = bool(brief_lines or clean_words)
    brief_banner_h = 0
    if has_brief_banner:
        brief_banner_h = 48  # top label row + padding
        if brief_lines:
            brief_banner_h += len(brief_lines) * 30 + 6
        if clean_words:
            brief_banner_h += 38
        brief_banner_h += 14  # bottom gap before table header

    card_h = (
        inner_pad
        + header_h
        + brief_banner_h
        + col_head_h
        + macro_h
        + divider_h
        + len(industry_rows) * row_h
        + footer_h
        + 26
    )
    height = card_h + outer_pad * 2

    img = Image.new("RGB", (width, height), _BG_OUTER)
    draw = ImageDraw.Draw(img)

    # Main rounded card container
    c_left = outer_pad
    c_top = outer_pad
    c_right = width - outer_pad
    c_bottom = height - outer_pad
    draw.rounded_rectangle(
        (c_left, c_top, c_right, c_bottom),
        radius=24,
        fill=_BG_CARD,
        outline=_BORDER_CARD,
        width=2,
    )

    x_left = c_left + inner_pad
    x_right = c_right - inner_pad
    y = c_top + inner_pad

    # ---- Header ----
    win_zh = _WINDOW_ZH.get(snapshot.window, snapshot.window)
    title_text = f"Event Radar · {snapshot.date}（{win_zh}）"
    draw.text((x_left, y), title_text, font=f_title, fill=_TEXT_MAIN)

    target_txt = _clean_font_text(snapshot.target_session_label) or f"规则 {snapshot.rules_version}"
    draw.text((x_left, y + 48), f"目标：{target_txt}", font=f_sub, fill=_TEXT_SUB)

    meta_parts = [f"新增 {snapshot.fresh_events}"]
    if snapshot.carried_events:
        meta_parts.append(f"存续 {snapshot.carried_events}")
    if snapshot.dedup_merged:
        meta_parts.append(f"跨源去重 {snapshot.dedup_merged}")
    if snapshot.stale_skipped:
        meta_parts.append(f"滤除>48h旧闻 {snapshot.stale_skipped}")
    if snapshot.superseded_count:
        meta_parts.append(f"反转覆盖 {snapshot.superseded_count}")
    meta_parts.append("统一时区 UTC+8")
    draw.text((x_left, y + 84), "  ·  ".join(meta_parts), font=f_meta, fill=_TEXT_MUTED)

    # Top-right market regime pill + polarity breakdown
    r_bg, r_fg = _regime_style(snapshot.market_regime, pal)
    _draw_pill(
        draw,
        x=x_right,
        y=y + 2,
        text=snapshot.market_regime,
        font=f_pill,
        bg=r_bg,
        fg=r_fg,
        pad_x=16,
        pad_y=7,
        right_align=True,
    )

    pol_parts = [
        (f"利多 {snapshot.pos_total}", pal["bull_text"]),
        ("  ·  ", _TEXT_MUTED),
        (f"利空 {snapshot.neg_total}", pal["bear_text"]),
        ("  ·  ", _TEXT_MUTED),
        (f"混合 {snapshot.mixed_total}", _WARN_TEXT),
    ]
    total_pol_w = sum(draw.textlength(t, font=f_sub) for t, _ in pol_parts)
    px = x_right - total_pol_w
    for txt, col in pol_parts:
        draw.text((px, y + 48), txt, font=f_sub, fill=col)
        px += draw.textlength(txt, font=f_sub)

    # Header bottom rule
    y += header_h - 16
    draw.line((x_left, y, x_right, y), fill=_DIVIDER, width=2)
    y += 16

    # ---- Optional Plain-Language Briefing + Hot Words Banner ----
    if has_brief_banner:
        box_h = brief_banner_h - 14
        draw.rounded_rectangle(
            (x_left, y, x_right, y + box_h),
            radius=14,
            fill=_BG_BRIEF,
            outline=_BORDER_CARD,
            width=1,
        )
        draw.rounded_rectangle(
            (x_left, y + 10, x_left + 6, y + box_h - 10),
            radius=3,
            fill=_ACCENT_AMBER,
        )
        bx = x_left + 22
        by = y + 12
        tag_w = _draw_pill(
            draw,
            x=bx,
            y=by,
            text="一眼看懂今日大白话",
            font=f_pin,
            bg=_WARN_BG,
            fg=_WARN_TEXT,
            pad_x=10,
            pad_y=4,
        )
        if clean_weather:
            draw.text((bx + tag_w + 14, by + 3), clean_weather, font=f_meta, fill=_TEXT_SUB)
        by += 36
        for ln in brief_lines:
            draw.text((bx, by), ln, font=f_brief, fill=_TEXT_MAIN)
            by += 30
        if clean_words:
            by += 4
            cx = bx
            for w in clean_words:
                chip_txt = f"#{w}"
                est_w = int(draw.textlength(chip_txt, font=f_chip)) + 24
                if cx + est_w > x_right - 16:
                    break
                drawn_w = _draw_pill(
                    draw,
                    x=cx,
                    y=by,
                    text=chip_txt,
                    font=f_chip,
                    bg=_CHIP_BG,
                    fg=_CHIP_TEXT,
                    pad_x=10,
                    pad_y=4,
                )
                cx += drawn_w + 10
        y += brief_banner_h

    # ---- Column Geometry ----
    col_label_x = x_left
    track_left = x_left + 278
    track_right = x_right - 224
    track_mid = (track_left + track_right) // 2
    half_track_w = (track_right - track_left) // 2 - 4
    net_right_x = x_right - 122
    badge_right_x = x_right

    # Column headings
    draw.text((col_label_x + 4, y + 6), "行业 / 真实场内 ETF", font=f_head, fill=_TEXT_MUTED)
    draw.text((track_left + 4, y + 6), "← 利空风险", font=f_head, fill=pal["bear_text"])
    bull_h = "利多催化 →"
    draw.text(
        (track_right - draw.textlength(bull_h, font=f_head) - 4, y + 6),
        bull_h,
        font=f_head,
        fill=pal["bull_text"],
    )
    net_h = "净值"
    draw.text((net_right_x - draw.textlength(net_h, font=f_head), y + 6), net_h, font=f_head, fill=_TEXT_MUTED)
    st_h = "状态"
    draw.text((badge_right_x - draw.textlength(st_h, font=f_head) - 18, y + 6), st_h, font=f_head, fill=_TEXT_MUTED)

    y += col_head_h

    # Industry scaling pool (excludes macro so macro volume never squishes sectors)
    scale_pool = industry_rows or ([macro_row] if macro_row is not None else [])
    industry_scale = max([40.0] + [max(r.bull_score, r.bear_score) for r in scale_pool])

    def _draw_row(row: SectorSentimentRow, row_y: int, h: int, is_macro: bool) -> None:
        if is_macro:
            draw.rounded_rectangle(
                (x_left - 8, row_y, x_right + 8, row_y + h - 4),
                radius=14,
                fill=_BG_PINNED,
                outline=_BORDER_CARD,
                width=1,
            )
            draw.rounded_rectangle(
                (x_left - 8, row_y + 10, x_left - 2, row_y + h - 14),
                radius=3,
                fill=_ACCENT_BLUE,
            )

        cy = row_y + (h - 4) // 2
        label_y = row_y + (12 if is_macro else 8)
        lx = col_label_x + 8

        if is_macro:
            pin_w = _draw_pill(
                draw,
                x=lx,
                y=label_y + 6,
                text="置顶",
                font=f_pin,
                bg=_ACCENT_BLUE,
                fg=_TEXT_MAIN,
                pad_x=8,
                pad_y=3,
            )
            draw.text((lx + pin_w + 8, label_y), row.sector, font=f_sector, fill=_TEXT_MAIN)
            meta_txt = f"全市场大盘 · {row.pos_count}多 / {row.neg_count}空"
        else:
            draw.text((lx, label_y), row.sector, font=f_sector, fill=_TEXT_MAIN)
            etf_disp = (
                f"{row.etf_name}{'(代理)' if row.etf_is_proxy else ''} {row.etf_symbol}"
                if row.etf_name
                else row.etf_symbol
            )
            meta_txt = f"{etf_disp} · {row.pos_count}多/{row.neg_count}空"

        draw.text((lx, label_y + 34), meta_txt, font=f_meta, fill=_TEXT_SUB)

        # Recessed diverging track
        bar_h = 28 if is_macro else 24
        bar_top = cy - bar_h // 2
        bar_bot = bar_top + bar_h
        draw.rounded_rectangle(
            (track_left, bar_top, track_right, bar_bot),
            radius=7,
            fill=_TRACK_BG,
            outline=_TRACK_BORDER,
            width=1,
        )

        row_scale = max(40.0, row.bull_score, row.bear_score) if is_macro else industry_scale

        # Bear bar (left of center axis)
        if row.bear_score > 0:
            bear_w = max(8, min(half_track_w, int(round((row.bear_score / row_scale) * half_track_w))))
            bx1 = track_mid - 2 - bear_w
            bx2 = track_mid - 2
            draw.rounded_rectangle((bx1, bar_top + 2, bx2, bar_bot - 2), radius=5, fill=pal["bear"])
            if bear_w >= 62:
                btxt = f"-{int(round(row.bear_score))}"
                draw.text((bx1 + 9, cy), btxt, font=f_bar_val, fill=pal["bear_bar_txt"], anchor="lm")

        # Bull bar (right of center axis)
        if row.bull_score > 0:
            bull_w = max(8, min(half_track_w, int(round((row.bull_score / row_scale) * half_track_w))))
            gx1 = track_mid + 2
            gx2 = track_mid + 2 + bull_w
            draw.rounded_rectangle((gx1, bar_top + 2, gx2, bar_bot - 2), radius=5, fill=pal["bull"])
            if bull_w >= 62:
                gtxt = f"+{int(round(row.bull_score))}"
                draw.text((gx2 - 9, cy), gtxt, font=f_bar_val, fill=pal["bull_bar_txt"], anchor="rm")

        # Crisp center axis
        draw.line((track_mid, bar_top - 4, track_mid, bar_bot + 4), fill=_AXIS_COLOR, width=2)

        # Net score right-aligned and vertically centered
        net_i = int(round(row.net_score))
        net_txt = f"{net_i:+d}" if net_i != 0 else "0"
        draw.text((net_right_x, cy), net_txt, font=f_num, fill=_net_color(row.net_score, pal), anchor="rm")

        # Status badge pill right-aligned
        p_bg, p_fg = _regime_style(row.regime, pal)
        _draw_pill(
            draw,
            x=badge_right_x,
            y=cy - 16,
            text=row.regime,
            font=f_pill,
            bg=p_bg,
            fg=p_fg,
            pad_x=13,
            pad_y=5,
            right_align=True,
        )

    if macro_row is not None:
        _draw_row(macro_row, y, macro_h, is_macro=True)
        y += macro_h
        if industry_rows:
            draw.line((x_left, y + 6, x_right, y + 6), fill=_DIVIDER, width=2)
            y += divider_h

    for idx, row in enumerate(industry_rows):
        _draw_row(row, y, row_h, is_macro=False)
        y += row_h
        if idx < len(industry_rows) - 1:
            draw.line((x_left + 8, y - 2, x_right - 8, y - 2), fill=(24, 34, 52), width=1)

    # ---- Footer ----
    y += 22
    draw.line((x_left, y, x_right, y), fill=_DIVIDER, width=1)
    scheme_lbl = "红多绿空(A股配色)" if (color_scheme or "cn").lower() != "intl" else "绿多红空(国际配色)"
    footer_left = f"{scheme_lbl} · L1 客观事实去重 + 交易日衰减（不构成投资建议）"
    footer_right = "点击下方按钮打开双云图与逐条明细"
    draw.text((x_left + 4, y + 16), footer_left, font=f_footer, fill=_TEXT_MUTED)
    draw.text(
        (x_right - draw.textlength(footer_right, font=f_footer) - 4, y + 16),
        footer_right,
        font=f_footer,
        fill=_TEXT_SUB,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()

