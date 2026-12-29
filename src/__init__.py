"""Horizon package metadata."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("horizon")
except PackageNotFoundError:
    # A source checkout can run without an installed distribution.
    import tomllib
    from pathlib import Path

    with (Path(__file__).resolve().parents[1] / "pyproject.toml").open("rb") as project:
        __version__ = tomllib.load(project)["project"]["version"]

# 加载本地外挂扩展（零修改上游核心业务源码，减少后续合并冲突）
from .custom import install_custom_extensions as _install_custom_extensions

_install_custom_extensions()
