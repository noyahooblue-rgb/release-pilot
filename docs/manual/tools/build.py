"""Make the manuals, one HTML file and one PDF each, from the Markdown next door and the pictures of shots.py.

    python docs/manual/tools/build.py SHOTS OUT

Stops when a picture is missing or not used, or when the steps under a picture are fewer than the marks on it.
"""

from __future__ import annotations

import base64
import os
import re
import sys
from html import escape
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

HERE = Path(__file__).resolve().parents[1]
DOCUMENTS = {
    "总介绍-四个工具怎么配合发版": ["总介绍"],
    "发版平台": ["发版平台-介绍", "发版平台-使用手册"],
    "出包前检查": ["出包前检查-介绍", "出包前检查-使用手册"],
    "浏览器助手": ["浏览器助手-介绍", "浏览器助手-使用手册"],
}
FIGURE = re.compile(r"!\[(.+)\]\(([a-z0-9-]+)\)")

CSS = """
:root{--ink:#10243e;--sub:#3f5b7d;--line:#cfe0f3;--tint:#eef5fd;--mark:#d92d20;--link:#0b5cd6}
*{box-sizing:border-box}
body{margin:0;color:var(--ink);background:#fff;font:16px/1.75 "PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
  print-color-adjust:exact;-webkit-print-color-adjust:exact}
main{max-width:860px;margin:0 auto;padding:40px 24px 96px}
h1{font-size:34px;line-height:1.3;margin:0 0 20px}h1.part{margin-top:72px}
h2{font-size:24px;line-height:1.4;margin:48px 0 12px;padding-top:20px;border-top:1px solid var(--line)}
h1+h2{border-top:0;padding-top:0;margin-top:24px}
h3{font-size:19px;margin:32px 0 8px}h1,h2,h3{break-after:avoid;scroll-margin-top:16px}
p,ul,ol{margin:0 0 14px}
nav{background:var(--tint);border-radius:12px;padding:20px 24px;margin:0 0 32px}
nav b,nav a{display:block;padding:3px 0}nav a{color:var(--link);text-decoration:none}nav b:not(:first-child){margin-top:12px}
ol{list-style:none;padding:0;counter-reset:s}
ol li{counter-increment:s;position:relative;min-height:26px;padding-left:36px;margin-bottom:8px;break-inside:avoid}
ol li:before{content:counter(s);position:absolute;left:0;top:3px;width:22px;height:22px;border-radius:50%;
  background:var(--mark);color:#fff;font:700 13px/22px sans-serif;text-align:center}
ul{padding-left:22px}li{margin-bottom:4px}
figure{margin:12px 0 16px;break-inside:avoid}figure+ol,figcaption{break-before:avoid}p:has(+figure,+pre,+ol,+ul,+.table){break-after:avoid}
img{display:block;max-width:100%;height:auto;border:1px solid var(--line);border-radius:10px}
figcaption{font-size:14px;color:var(--sub);margin-top:4px}
.table{overflow-x:auto;margin:0 0 18px}table{border-collapse:collapse;width:100%;font-size:15px}
th,td{text-align:left;vertical-align:top;padding:9px 12px;border-bottom:1px solid var(--line)}
th{background:var(--tint);white-space:nowrap}tr{break-inside:avoid}thead{display:table-header-group}
td:first-child{font-weight:600;min-width:8em}td.no{min-width:0}
aside{background:#fff6e5;border-radius:10px;padding:12px 16px;margin:0 0 16px;break-inside:avoid}
code{background:var(--tint);border-radius:4px;padding:1px 5px;font-family:Consolas,"Noto Sans Mono",monospace;font-size:.93em}
pre{background:#10243e;color:#fff;border-radius:10px;padding:14px 18px;margin:0 0 16px;white-space:pre-wrap;
  break-inside:avoid;font:14px/1.7 Consolas,"Microsoft YaHei","Noto Sans SC",monospace}
@media print{body{font-size:10.5pt;line-height:1.65}main{max-width:none;padding:0}h1{font-size:23pt}
  h1.part{break-before:page;margin-top:0}h2{font-size:15.5pt;margin-top:9mm}h3{font-size:12pt;margin-top:6mm}
  img{width:auto;max-height:86mm}figcaption{font-size:9pt}.table{break-inside:avoid}table{font-size:9.5pt}th,td{padding:2mm 3mm}pre{font-size:9pt}}
"""

SHRINK = """async ([data, width, type, quality]) => {
  const im = new Image(); im.src = 'data:image/png;base64,' + data; await im.decode();
  const c = document.createElement('canvas');
  c.width = Math.min(width, im.width); c.height = Math.round(im.height * c.width / im.width);
  const x = c.getContext('2d'); x.imageSmoothingQuality = 'high'; x.drawImage(im, 0, 0, c.width, c.height);
  return [c.toDataURL(type, quality), c.width, c.height];
}"""

FOOTER = (
    '<div style="width:100%;text-align:center;font-size:8pt;color:#3f5b7d">'
    '<span class="pageNumber"></span> / <span class="totalPages"></span></div>'
)


def inline(text: str) -> str:
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", escape(text))
    return re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)


def blocks(source: str) -> list[str]:
    """Paragraphs; the lines between two ``` stay one block, blank lines and all."""
    found: list[str] = []
    for n, part in enumerate(re.split(r"^```\n(.*?)^```$", source, flags=re.S | re.M)):
        if n % 2:
            found.append("```" + part.rstrip("\n"))
        else:
            found += [b.strip("\n") for b in re.split(r"\n{2,}", part) if b.strip()]
    return found


def table(lines: list[str]) -> str:
    rows = [
        [inline(c.strip()) for c in line.strip("|").split("|")]
        for line in lines
        if not re.fullmatch(r"[|\s-]+", line)
    ]
    head = "".join(f"<th>{c}</th>" for c in rows[0])
    body = "".join(
        "<tr>" + "".join(f"<td{' class=no' if c.isdigit() else ''}>{c}</td>" for c in row) + "</tr>"
        for row in rows[1:]
    )
    return f'<div class="table"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def render(names: list[str], picture: dict[str, str]) -> str:
    """The title, the contents and the text of one document."""
    toc: list[str] = []
    text: list[str] = []
    title = names[0].partition("-")[0]
    for name in names:
        for block in blocks((HERE / f"{name}.md").read_text(encoding="utf-8")):
            lines = block.split("\n")
            if block.startswith("```"):
                text.append(f"<pre>{escape(block[3:])}</pre>")
            elif m := re.fullmatch(r"(#{1,3}) (.+)", block):
                level, words = len(m[1]), inline(m[2])
                anchor = f"s{len(text)}"
                if level == 1 and len(names) == 1:
                    title = m[2]
                    continue
                if level < 3:
                    toc.append(
                        f"<b>{words.partition('：')[2]}</b>"
                        if level == 1
                        else f'<a href="#{anchor}">{words}</a>'
                    )
                part = ' class="part"' if level == 1 and len(toc) > 1 else ""
                text.append(f'<h{level} id="{anchor}"{part}>{words}</h{level}>')
            elif m := FIGURE.fullmatch(block):
                text.append(
                    f"<figure>{picture[m[2]]}<figcaption>{inline(m[1])}</figcaption></figure>"
                )
            elif block.startswith("|"):
                text.append(table(lines))
            elif re.match(r"\d+\. ", block):
                text.append(
                    "<ol>"
                    + "".join(f"<li>{inline(x.partition('. ')[2])}</li>" for x in lines)
                    + "</ol>"
                )
            elif block.startswith("- "):
                text.append("<ul>" + "".join(f"<li>{inline(x[2:])}</li>" for x in lines) + "</ul>")
            elif block.startswith("> "):
                text.append(f"<aside>{inline(block[2:])}</aside>")
            else:
                text.append(f"<p>{inline(block)}</p>")
    return (
        f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f"<title>{escape(title)}</title><style>{CSS}</style></head><body><main><h1>{escape(title)}</h1><nav>{''.join(toc)}</nav>\n"
        + "\n".join(text)
        + "\n</main></body></html>\n"
    )


def check(shots: Path) -> list[str]:
    """The names of the pictures, once every one is there, used, and has a step for each of its marks."""
    used: list[str] = []
    wrong: list[str] = []
    for name in (n for names in DOCUMENTS.values() for n in names):
        found = blocks((HERE / f"{name}.md").read_text(encoding="utf-8"))
        for here, following in zip(found, [*found[1:], ""], strict=True):
            if not (m := FIGURE.fullmatch(here)):
                continue
            used.append(m[2])
            if not (shots / f"{m[2]}.png").exists():
                wrong.append(f"{name}：没有截图 {m[2]}")
                continue
            marks = int((shots / f"{m[2]}.marks").read_text(encoding="utf-8"))
            steps = len(re.findall(r"^\d+\. ", following, flags=re.M))
            if steps < marks:
                wrong.append(f"{name}：{m[2]} 上有 {marks} 个编号，下面只有 {steps} 步")
    wrong += [f"没有用到截图 {p.stem}" for p in sorted(shots.glob("*.png")) if p.stem not in used]
    if wrong:
        raise SystemExit("\n".join(wrong))
    return used


def pictures(
    page: Page, shots: Path, names: list[str], width: int, kind: str, quality: float
) -> dict[str, str]:
    tags = {}
    for name in names:
        data = base64.b64encode((shots / f"{name}.png").read_bytes()).decode()
        url, w, h = page.evaluate(SHRINK, [data, width, kind, quality])
        tags[name] = f'<img src="{url}" width="{w // 2}" height="{h // 2}" alt="">'
    return tags


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("用法：python docs/manual/tools/build.py 截图目录 输出目录")
    shots, out = Path(sys.argv[1]), Path(sys.argv[2])
    names = check(shots)
    out.mkdir(parents=True, exist_ok=True)
    margin = {"top": "16mm", "bottom": "18mm", "left": "15mm", "right": "15mm"}
    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        )
        page = browser.new_page()
        web = pictures(page, shots, names, 1720, "image/webp", 0.82)
        # A PDF keeps a JPEG as it is; WebP would be unpacked into a large bitmap.
        paper = pictures(page, shots, names, 1400, "image/jpeg", 0.8)
        for title, sources in DOCUMENTS.items():
            (out / f"{title}.html").write_text(render(sources, web), encoding="utf-8")
            page.set_content(render(sources, paper), wait_until="load")
            page.pdf(
                path=out / f"{title}.pdf", format="A4", margin=margin, print_background=True, outline=True, tagged=True,
                display_header_footer=True, header_template="<span></span>", footer_template=FOOTER,
            )  # fmt: skip
            print("ok  ", title)
        browser.close()


if __name__ == "__main__":
    main()
