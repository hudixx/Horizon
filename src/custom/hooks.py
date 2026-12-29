"""基于 Python `sys.meta_path` 的零循环导入延迟补丁挂载器。

工作原理：
1. 在 `src/__init__.py` 中仅需一行调用即可注册本挂载器，绝不提前导入 `src.models` 等子模块，
   从而彻底避免循环导入问题。
2. 仅对精确匹配的目标上游模块名生效，其他所有模块直接放行（零额外开销）。
3. 当目标上游模块执行完原 `exec_module` 后，立刻执行对应的自定义扩展函数。
4. 若目标模块在挂载前已被加载（存在于 `sys.modules`），则立即就地补丁，保证任何导入顺序下均生效。
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import Any

# 模块补丁处理器类型签名
PatchHandler = Callable[[ModuleType], None]


class _PostExecLoader(Loader):
    """代理原始 Loader，在模块代码执行完毕后立即调用指定的自定义补丁处理器。"""

    def __init__(self, wrapped_loader: Any, handler: PatchHandler) -> None:
        # 保存原始模块加载器（例如 SourceFileLoader 或 pytest 的 AssertionRewritingHook）
        self._wrapped_loader = wrapped_loader
        # 保存加载完成后需要回调的补丁函数
        self._handler = handler

    def create_module(self, spec: ModuleSpec) -> ModuleType | None:
        # 完整透传原始加载器的模块创建逻辑
        create = getattr(self._wrapped_loader, "create_module", None)
        if create is not None:
            return create(spec)
        return None

    def exec_module(self, module: ModuleType) -> None:
        # 1. 先执行上游原版模块代码
        self._wrapped_loader.exec_module(module)
        # 2. 原版模块初始化完成后，立即注入自定义扩展
        self._handler(module)

    def __getattr__(self, name: str) -> Any:
        # 透明代理 get_source / get_data / get_filename / is_package 等方法，
        # 确保 traceback、inspect、pytest 断言重写与调试器全部正常工作
        return getattr(self._wrapped_loader, name)


class _CustomExtensionFinder(MetaPathFinder):
    """拦截精确匹配的上游模块名，并在其加载完成后挂载自定义扩展。"""

    def __init__(self, handlers: dict[str, PatchHandler]) -> None:
        # 映射表：目标模块全名 -> 补丁回调
        self._handlers = dict(handlers)
        # 重入保护集合：防止向下游 finder 查找 spec 时递归回到自身
        self._in_progress: set[str] = set()

    def find_spec(
        self,
        fullname: str,
        path: Any,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        # 非目标模块或处于重入查找中时直接返回 None，零开销放行
        handler = self._handlers.get(fullname)
        if handler is None or fullname in self._in_progress:
            return None

        self._in_progress.add(fullname)
        try:
            # 依次委托 sys.meta_path 中除自身之外的其他查找器定位原始 ModuleSpec
            for finder in list(sys.meta_path):
                if finder is self:
                    continue
                find_spec_fn = getattr(finder, "find_spec", None)
                if find_spec_fn is None:
                    continue
                spec = find_spec_fn(fullname, path, target)
                if spec is None:
                    continue
                # 仅当原始 spec 带有支持 exec_module 的 loader 时进行包装
                if spec.loader is not None and hasattr(spec.loader, "exec_module"):
                    spec.loader = _PostExecLoader(spec.loader, handler)
                return spec
            return None
        finally:
            self._in_progress.discard(fullname)


def register_module_patches(handlers: dict[str, PatchHandler]) -> None:
    """幂等注册延迟加载补丁，并对已经加载在 `sys.modules` 中的目标模块立即生效。"""
    # 1. 若尚未注册相同类型的 Finder，则插入到 sys.meta_path 首位
    already_installed = any(
        isinstance(finder, _CustomExtensionFinder) for finder in sys.meta_path
    )
    if not already_installed:
        sys.meta_path.insert(0, _CustomExtensionFinder(handlers))

    # 2. 若部分目标模块在调用前已加载进 sys.modules，立即补丁一次（各 handler 内部保证幂等）
    for module_name, handler in handlers.items():
        loaded_module = sys.modules.get(module_name)
        if loaded_module is not None:
            handler(loaded_module)
