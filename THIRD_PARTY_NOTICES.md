# 第三方组件

Windows 便携包包含 Python 3.12、Tcl/Tk 8.6、pywin32、Pillow 以及 PyInstaller 的启动程序。
它们的许可证随便携包放在 `licenses` 文件夹；Tcl/Tk 自带资源中的许可证也予以保留。

- Python：https://www.python.org/ — PSF License，附带组件条款见 `Python.txt`。
- Tcl/Tk：https://www.tcl-lang.org/ — BSD 风格许可证，见 `Tcl.txt`、`Tk.txt`。
- pywin32：https://github.com/mhammond/pywin32 — 见 `pywin32-win32-license.txt` 和 `pywin32-win32com-License.txt`。
- Pillow：https://python-pillow.org/ — MIT-CMU License，完整条款及随 wheel 附带的组件许可见 `Pillow-licenses-LICENSE`。
- PyInstaller：https://pyinstaller.org/ — GPL 及启动程序分发例外，见 `pyinstaller-COPYING.txt`。该例外允许将打包后的应用按应用自身条款分发。

`packaging/licenses/Tcl.txt` 来自 Tcl 官方仓库的 `core-8-6-branch/license.terms`，用于补齐 Windows Python 安装中未单独提供的 Tcl 许可证。

本项目的原创代码、图标和文档采用 [MIT 许可证](LICENSE)。复制或分发本项目的全部或实质性部分时，请保留版权和许可声明。第三方组件各自的版权和许可条款继续适用，分发便携包时请一并保留本说明和 `licenses` 目录。
