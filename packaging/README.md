# Windows 离线安装包

现场人员看《现场安装和操作说明.md》，这份是给打包的人看的。

## 打包

在任意一台能上网、有 Python 3.11+ 和 git 的机器上，从要打包的提交运行：

```cmd
python packaging\build_bundle.py
```

产物在 `dist\`，会打印大小和 SHA-256。包里自带 Python、全部依赖和服务程序，部署机不用联网。下载的每个文件都核对写定的 SHA-256。程序文件取自当前提交，工作区里没提交的改动不会进包。

依赖有变动时，按 `pyproject.toml` 重新生成 `requirements-windows.txt`。用 `pip install --dry-run --report` 时加上 `--platform win_amd64 --python-version 3.13`；只在 Windows 上需要的 `colorama` 要自己补上，因为在 Linux 上 pip 不会列出它。

平台的包里没有浏览器驱动，打开网页的是浏览器助手。助手单独打包，要另外检出 web-pilot 仓库：

```cmd
python packaging\build_bundle.py --helper ..\web-pilot
```

装进去的 web-pilot 是 `build_bundle.py` 里 `WEB_PILOT` 写定的提交，不看那个目录当前检出了什么；换新版要改这个值。助手自己多用的依赖在 `requirements-helper-windows.txt`。它解压就能用，不装服务，也不要管理员权限；浏览器用电脑上装好的 Chrome，没有就用 Edge。

## 装好以后的目录

`versions\` 下每个版本一个目录，装好就不再改；`site\` 是现场配置，`data\` 是数据。升级和换回只改 `release-pilot-service.xml` 和 `current.txt` 里的版本号。服务用自己的专用账户 `NT SERVICE\服务名` 运行，只能写 `data\` 和 `logs\`。安装时会收紧目录权限，只留管理员、系统和这个账户，因为能写这个目录的人可以重设放行人的密码。

默认只有本机 127.0.0.1:8088 能访问。安装时选了允许别的电脑访问，才会监听其他地址。

## 旧脚本

`build_offline_bundle.ps1` 已停用：它打的包里没有页面文件，装完打不开工作台，还要求部署机先装好 Python。运行它会直接报错。等非作者改掉引用它的测试后再删。
