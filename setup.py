"""兼容旧版 pip (< 21.3) 与 setuptools (< 61) 的可编辑安装入口。

现代 pip / uv 直接读取 pyproject.toml；仅当旧版 setuptools 无法解析
PEP 621 元数据时，回退到此处声明以保证 macOS 系统自带 pip3 install -e . 可用。
"""

import setuptools

_MAJOR = int(setuptools.__version__.split(".", 1)[0])

if _MAJOR >= 61:
    setuptools.setup()
else:
    setuptools.setup(
        name="cls-telegraph",
        version="0.2.0",
        description="财联社电报 CLI - 在终端获取、筛选和实时监控财联社电报快讯",
        python_requires=">=3.8",
        py_modules=["cls_telegraph"],
        install_requires=[
            "requests>=2.28.0",
            "wcwidth>=0.2.5",
            'windows-curses>=2.3.0; sys_platform == "win32"',
        ],
        entry_points={
            "console_scripts": [
                "cls-telegraph=cls_telegraph:main",
            ],
        },
    )
