# 介绍和使用手册

给第一次用的同事看。四份成品，每份一个网页文件和一个 PDF：

| 成品 | 源文件 |
| --- | --- |
| 四个工具怎么配合发一次版 | 总介绍.md |
| 发版平台 | 发版平台-介绍.md、发版平台-使用手册.md |
| 出包前检查 | 出包前检查-介绍.md、出包前检查-使用手册.md |
| 浏览器助手 | 浏览器助手-介绍.md、浏览器助手-使用手册.md |

中转站的手册在它自己的“帮助”页里。

截图由脚本在本机的演示服务上自动拍，全部是虚构数据。界面或文字改了，就重跑一遍，不要手工截图：

```sh
python docs/manual/tools/shots.py /tmp/shots         # 全部重拍；后面写 pilot、precheck、helper 只拍一部分
python docs/manual/tools/build.py /tmp/shots /tmp/manual  # 生成网页和 PDF
```

- 要先装 `.[dev]`；拍浏览器助手还要装 web-pilot。用已有的 Chromium 时设 `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH`。系统要有中文字体。
- 有一步对不上，`shots.py` 会停下。图上的编号来自它的标记，顺序要和图下面的步骤号一致。
- 正文引用了没有的截图、拍了却没用的截图、编号步骤比标记少，`build.py` 都会停下。
- 图片、网页和 PDF 不进仓库。
