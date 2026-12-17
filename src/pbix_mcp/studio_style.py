"""Report styling for pbix Studio: theme, page and visual container formatting.

Power BI resolves a visual's look from three layers, later ones winning:

1. the base theme (``SharedResources/BaseThemes/<name>.json``),
2. the report's custom theme (``RegisteredResources/<name>.json``),
3. the visual's own formatting (``vcObjects`` / ``objects`` in the layout).

Within a theme, ``visualStyles[<visualType>]["*"]`` overrides
``visualStyles["*"]["*"]``. Font sizes are in points; the canvas works in CSS
pixels, so the browser multiplies by 4/3.

Colors come as plain strings in themes and as expressions in the layout:
``{"solid": {"color": {"expr": {"Literal": {"Value": "'#FFFFFF'"}}}}}`` or a
theme reference ``{"ThemeDataColor": {"ColorId": 2, "Percent": -0.25}}``,
where ColorId 0 is the theme background, 1 the foreground and 2.. the data
colors, and Percent lightens (positive) or darkens (negative).
"""

from __future__ import annotations

import copy
import json
import os
import re
from typing import Any

DEFAULT_COLORS = ["#118DFF", "#12239E", "#E66C37", "#6B007B", "#E044A7", "#744EC2", "#D9B300", "#D64550"]
DEFAULT_TEXT = {
    "title": {"fontSize": 12, "fontFace": "Segoe UI Semibold", "color": "#252423"},
    "label": {"fontSize": 9, "fontFace": "Segoe UI", "color": "#252423"},
    "header": {"fontSize": 12, "fontFace": "Segoe UI Semibold", "color": "#252423"},
    "callout": {"fontSize": 45, "fontFace": "DIN", "color": "#252423"},
}
# Visual types whose title is off unless the report turns it on (Desktop's defaults).
TITLE_OFF = {"card", "multiRowCard", "cardVisual", "tableEx", "pivotTable", "slicer", "advancedSlicerVisual", "listSlicer", "textbox",
             "shape", "image", "actionButton", "basicShape", "group", "kpi"}
NO_CONTAINER = {"textbox", "shape", "image", "actionButton", "basicShape", "group"}


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _merge(base: Any, over: Any) -> Any:
    """Deep merge for theme JSON; lists of one property bag merge item-wise."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = _merge(base.get(k), v) if k in base else copy.deepcopy(v)
        return out
    if (isinstance(base, list) and isinstance(over, list) and base and over
            and all(isinstance(x, dict) for x in base + over)):
        merged = _merge(base[0], over[0])
        return [merged] + [copy.deepcopy(x) for x in over[1:]]
    return copy.deepcopy(over) if over is not None else copy.deepcopy(base)


def load_theme(work_dir: str, layout: dict) -> dict:
    """The report's effective theme: base theme with the custom theme over it."""
    try:
        coll = json.loads(layout.get("config") or "{}").get("themeCollection") or {}
    except (TypeError, ValueError):
        coll = {}
    res = os.path.join(work_dir, "Report", "StaticResources")
    base: dict = {}
    name = (coll.get("baseTheme") or {}).get("name")
    if name:
        base = _read_json(os.path.join(res, "SharedResources", "BaseThemes", f"{name}.json"))
    custom: dict = {}
    cname = (coll.get("customTheme") or {}).get("name")
    if cname:
        for folder in ("RegisteredResources", os.path.join("SharedResources", "BaseThemes")):
            path = os.path.join(res, folder, cname)
            if os.path.isfile(path):
                custom = _read_json(path)
                break
    theme = _merge(base, custom) if custom else base
    theme.setdefault("dataColors", DEFAULT_COLORS)
    text = theme.get("textClasses") or {}
    theme["textClasses"] = {k: {**v, **(text.get(k) or {})} for k, v in DEFAULT_TEXT.items()}
    return theme


# ---------------------------------------------------------------------------
# Values and colors
# ---------------------------------------------------------------------------

def _hex(color: str) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})([0-9a-fA-F]{2})?", color.strip())
    if not m:
        m3 = re.fullmatch(r"#?([0-9a-fA-F]{3})", color.strip())
        if not m3:
            return None
        return tuple(int(c * 2, 16) for c in m3.group(1))  # type: ignore[return-value]
    h = m.group(1)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def shade(color: str, percent: float) -> str:
    """Lighten (percent > 0, toward white) or darken (< 0, toward black) like the color picker."""
    rgb = _hex(color)
    if rgb is None or not percent:
        return color
    target = 255 if percent > 0 else 0
    p = min(1.0, abs(percent))
    return "#" + "".join(f"{round(c + (target - c) * p):02X}" for c in rgb)


def theme_color(theme: dict, color_id: int, percent: float = 0.0) -> str:
    if color_id == 0:
        base = theme.get("background") or "#FFFFFF"
    elif color_id == 1:
        base = theme.get("foreground") or "#252423"
    else:
        colors = theme.get("dataColors") or DEFAULT_COLORS
        base = colors[(color_id - 2) % len(colors)]
    return shade(base, percent)


def value(v: Any, theme: dict) -> Any:
    """A formatting property as a plain Python value (colors as '#RRGGBB')."""
    if isinstance(v, dict):
        if "solid" in v:
            return value((v["solid"] or {}).get("color"), theme)
        if "expr" in v:
            return value(v["expr"], theme)
        if "Literal" in v:
            from pbix_mcp.studio import _literal

            return _literal((v["Literal"] or {}).get("Value"))
        if "ThemeDataColor" in v:
            t = v["ThemeDataColor"] or {}
            return theme_color(theme, int(t.get("ColorId", 0)), float(t.get("Percent", 0) or 0))
        if "color" in v:
            return value(v["color"], theme)
        return None
    if isinstance(v, str) and v == "null":
        return None
    return v


def props(objects: dict | None, name: str, theme: dict) -> dict:
    """The first (default-selector) property bag of ``objects[name]``, resolved."""
    for entry in (objects or {}).get(name) or []:
        if not isinstance(entry, dict) or (entry.get("selector") and entry["selector"].get("metadata")):
            continue
        bag = entry.get("properties", entry)
        return {k: value(v, theme) for k, v in bag.items() if k not in ("$id", "selector")}
    return {}


def _layered(theme: dict, vtype: str, single: dict, name: str, own: str = "vcObjects") -> dict:
    styles = theme.get("visualStyles") or {}
    out: dict = {}
    for layer in ((styles.get("*") or {}).get("*"), (styles.get(vtype) or {}).get("*")):
        out.update({k: v for k, v in props(layer, name, theme).items() if v is not None})
    out.update({k: v for k, v in props(single.get(own), name, theme).items() if v is not None})
    return out


def _font(face: Any) -> str:
    face = str(face or "Segoe UI")
    return face if "," in face else f"'{face}', 'Segoe UI', sans-serif"


# ---------------------------------------------------------------------------
# What the canvas needs
# ---------------------------------------------------------------------------

def page_style(theme: dict, section: dict) -> dict:
    try:
        cfg = json.loads(section.get("config") or "{}")
    except (TypeError, ValueError):
        cfg = {}
    styles = (theme.get("visualStyles") or {}).get("page") or {}
    bg = props(styles.get("*"), "background", theme)
    bg.update({k: v for k, v in props(cfg.get("objects"), "background", theme).items() if v is not None})
    color = bg.get("color") or "#FFFFFF"
    transparency = bg.get("transparency")
    if transparency is None:
        transparency = 100 if not bg.get("color") else 0
    return {"background": color, "transparency": float(transparency)}


def visual_style(theme: dict, vtype: str, single: dict) -> dict:
    """Container (background, border, shadow, padding) and title formatting for one visual."""
    text = theme["textClasses"]
    t = _layered(theme, vtype, single, "title")
    bg = _layered(theme, vtype, single, "background")
    border = _layered(theme, vtype, single, "border")
    shadow = _layered(theme, vtype, single, "dropShadow")
    pad = _layered(theme, vtype, single, "padding")
    container = vtype not in NO_CONTAINER
    show_title = t.get("show")
    if show_title is None:
        show_title = vtype not in TITLE_OFF
    return {
        "title": {
            "show": bool(show_title),
            "text": t.get("text"),
            "fontSize": float(t.get("fontSize") or text["title"]["fontSize"]),
            "fontFamily": _font(t.get("fontFamily") or text["title"]["fontFace"]),
            "color": t.get("fontColor") or text["title"]["color"],
            "bold": bool(t.get("bold")), "italic": bool(t.get("italic")),
            "alignment": str(t.get("alignment") or "left").lower(),
            "background": t.get("background"),
            "wrap": t.get("titleWrap") is not False,
        },
        "background": {
            "show": container and bg.get("show", True) is not False,
            "color": bg.get("color") or "#FFFFFF",
            "transparency": float(bg.get("transparency") or 0),
        },
        "border": {
            "show": container and bool(border.get("show")),
            "color": border.get("color") or "#B3B0AD",
            "radius": float(border.get("radius") or 0),
            "width": float(border.get("width") or 1),
        },
        "shadow": container and bool(shadow.get("show")),
        "padding": [float(pad.get(k) or 0) for k in ("top", "right", "bottom", "left")] if pad else None,
        "label": {"fontFamily": _font(text["label"]["fontFace"]), "color": text["label"]["color"]},
    }


def slicer_style(theme: dict, single: dict) -> dict:
    """How a slicer is drawn: its mode, header and item text."""
    data = _layered(theme, "slicer", single, "data", "objects")
    header = _layered(theme, "slicer", single, "header", "objects")
    items = _layered(theme, "slicer", single, "items", "objects")
    general = _layered(theme, "slicer", single, "general", "objects")
    selection = _layered(theme, "slicer", single, "selection", "objects")
    date = _layered(theme, "slicer", single, "date", "objects")
    slider = _layered(theme, "slicer", single, "slider", "objects")
    text = theme["textClasses"]
    mode = str(data.get("mode") or "Basic")
    return {
        "mode": mode,  # Basic (list), Dropdown, Between, Before, After, Relative...
        "orientation": "horizontal" if str(general.get("orientation")) in ("1", "1.0", "Horizontal") else "vertical",
        "single": bool(selection.get("strictSingleSelect")),
        "selectAll": bool(selection.get("selectAllCheckboxEnabled")),
        "header": {
            "show": header.get("show", True) is not False,
            "text": header.get("text"),
            "fontSize": float(header.get("textSize") or text["header"]["fontSize"]),
            "fontFamily": _font(header.get("fontFamily") or text["header"]["fontFace"]),
            "color": header.get("fontColor") or text["header"]["color"],
        },
        "items": {
            "fontSize": float(items.get("textSize") or date.get("textSize") or 10),
            "fontFamily": _font(items.get("fontFamily") or text["label"]["fontFace"]),
            "color": items.get("fontColor") or text["label"]["color"],
        },
        "slider": slider.get("show", True) is not False,
    }
