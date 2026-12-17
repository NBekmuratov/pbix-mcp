"""Studio's report styling: theme layering, colors, titles, slicer modes."""

from __future__ import annotations

import json
import os

from pbix_mcp import studio_style as ss


def _lit(v):
    return {"expr": {"Literal": {"Value": v}}}


def _write_theme(work, folder, name, data):
    path = os.path.join(work, "Report", "StaticResources", folder, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def test_custom_theme_layers_over_base(tmp_path):
    work = str(tmp_path)
    _write_theme(work, os.path.join("SharedResources", "BaseThemes"), "CY24SU10.json", {
        "dataColors": ["#118DFF"], "background": "#FFFFFF",
        "textClasses": {"title": {"fontSize": 12, "fontFace": "DIN"}},
        "visualStyles": {"*": {"*": {"border": [{"width": 1}], "title": [{"titleWrap": True}]}}}})
    _write_theme(work, "RegisteredResources", "Exec.json", {
        "name": "Exec", "dataColors": ["#284B63", "#37A794"],
        "textClasses": {"title": {"fontSize": 14}},
        "visualStyles": {"*": {"*": {"border": [{"show": True, "radius": 5, "color": {"solid": {"color": "#FFFFFF"}}}]}},
                         "page": {"*": {"background": [{"color": {"solid": {"color": "#F3F2F1"}}, "transparency": 0}]}}}})
    layout = {"config": json.dumps({"themeCollection": {"baseTheme": {"name": "CY24SU10"},
                                                        "customTheme": {"name": "Exec.json"}}})}
    theme = ss.load_theme(work, layout)
    assert theme["dataColors"] == ["#284B63", "#37A794"]
    assert theme["textClasses"]["title"]["fontSize"] == 14 and theme["textClasses"]["title"]["fontFace"] == "DIN"
    style = ss.visual_style(theme, "lineChart", {})
    assert style["border"] == {"show": True, "color": "#FFFFFF", "radius": 5.0, "width": 1.0}
    assert style["title"]["show"] and style["title"]["fontSize"] == 14
    assert ss.page_style(theme, {}) == {"background": "#F3F2F1", "transparency": 0.0}
    # the page's own background wins, here a theme color reference: background, 10% darker
    sec = {"config": json.dumps({"objects": {"background": [{"properties": {
        "color": {"solid": {"color": {"expr": {"ThemeDataColor": {"ColorId": 0, "Percent": -0.1}}}}}}}]}})}
    assert ss.page_style(theme, sec)["background"] == "#E6E6E6"


def test_visual_formatting_overrides_theme():
    theme = ss.load_theme("/nonexistent", {})
    single = {"vcObjects": {
        "title": [{"properties": {"text": _lit("'Loans'"), "fontSize": _lit("16D"), "alignment": _lit("'center'"),
                                  "fontColor": {"solid": {"color": {"expr": {"ThemeDataColor": {"ColorId": 2, "Percent": 0}}}}}}}],
        "dropShadow": [{"properties": {"show": _lit("true")}}],
        "background": [{"properties": {"show": _lit("false")}}]}}
    st = ss.visual_style(theme, "columnChart", single)
    assert st["title"]["text"] == "Loans" and st["title"]["fontSize"] == 16 and st["title"]["alignment"] == "center"
    assert st["title"]["color"] == theme["dataColors"][0]
    assert st["shadow"] and not st["background"]["show"]
    # Desktop's defaults: a card or a slicer has no title unless turned on; a text box has no container
    assert not ss.visual_style(theme, "card", {})["title"]["show"]
    assert not ss.visual_style(theme, "slicer", {})["title"]["show"]
    assert not ss.visual_style(theme, "textbox", {"vcObjects": {"background": [{"properties": {"show": _lit("true")}}]}})["background"]["show"]


def test_shade_and_theme_colors():
    assert ss.shade("#FFFFFF", -0.1) == "#E6E6E6"
    assert ss.shade("#000000", 0.5) == "#808080"
    theme = {"dataColors": ["#111111", "#222222"]}
    assert ss.theme_color(theme, 0) == "#FFFFFF" and ss.theme_color(theme, 1) == "#252423"
    assert ss.theme_color(theme, 3) == "#222222"


def test_slicer_modes():
    theme = ss.load_theme("/nonexistent", {})
    drop = {"objects": {"data": [{"properties": {"mode": _lit("'Dropdown'")}}],
                        "header": [{"properties": {"textSize": _lit("11D")}}]}}
    st = ss.slicer_style(theme, drop)
    assert st["mode"] == "Dropdown" and st["header"]["show"] and st["header"]["fontSize"] == 11
    between = {"objects": {"data": [{"properties": {"mode": _lit("'Between'")}}],
                           "slider": [{"properties": {"show": _lit("false")}}]}}
    st = ss.slicer_style(theme, between)
    assert st["mode"] == "Between" and st["slider"] is False
    single = {"objects": {"selection": [{"properties": {"strictSingleSelect": _lit("true")}}],
                          "general": [{"properties": {"orientation": _lit("1D")}}]}}
    st = ss.slicer_style(theme, single)
    assert st["mode"] == "Basic" and st["single"] and st["orientation"] == "horizontal"
