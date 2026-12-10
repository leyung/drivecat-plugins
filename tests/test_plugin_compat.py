"""路由鉴权依赖、沙箱钩子日志与清单兼容性测试（纯标准库 unittest）。"""

from contextlib import contextmanager
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]


def _make_stub_modules(base_name: str, with_auth_deps: bool):
    """构造加载插件 main.py 所需的最小宿主机桩模块。"""
    created = {}

    fastapi_mod = types.ModuleType("fastapi")
    fastapi_responses_mod = types.ModuleType("fastapi.responses")

    class _FakeRouter:
        def __init__(self, dependencies=None, **kwargs):
            self.dependencies = list(dependencies or [])

        def _noop(self, *args, **kwargs):
            return lambda fn: fn

        get = post = delete = put = _noop

    class _FakeDepends:
        def __init__(self, dependency):
            self.dependency = dependency

        def __eq__(self, other):
            return isinstance(other, _FakeDepends) and other.dependency is self.dependency

    class _FakeHTTPException(Exception):
        def __init__(self, status_code: int, detail: str = ""):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    fastapi_mod.APIRouter = _FakeRouter
    fastapi_mod.Depends = _FakeDepends
    fastapi_mod.HTTPException = _FakeHTTPException
    fastapi_mod.Query = lambda default=None, **kwargs: default
    fastapi_responses_mod.StreamingResponse = object

    pydantic_mod = types.ModuleType("pydantic")
    pydantic_mod.BaseModel = type("BaseModel", (), {})
    pydantic_mod.Field = lambda default=None, **kwargs: default

    app_mod = types.ModuleType("app")
    app_mod.__path__ = []
    plugin_mod = types.ModuleType("app.plugin")
    plugin_mod.__path__ = []
    base_mod = types.ModuleType(base_name)

    class _PluginMeta:
        def __init__(self, **kwargs):
            self.data = kwargs

    base_mod.PluginContext = object
    base_mod.PluginInterface = type("PluginInterface", (), {})
    base_mod.PluginMeta = _PluginMeta

    created.update({
        "fastapi": fastapi_mod,
        "fastapi.responses": fastapi_responses_mod,
        "pydantic": pydantic_mod,
        "app": app_mod,
        "app.plugin": plugin_mod,
        "app.plugin.base": base_mod,
    })

    fake_get_current_user = None
    if with_auth_deps:
        auth_mod = types.ModuleType("app.auth")
        auth_mod.__path__ = []
        deps_mod = types.ModuleType("app.auth.deps")

        def get_current_user():
            return "admin"

        deps_mod.get_current_user = get_current_user
        fake_get_current_user = get_current_user
        created["app.auth"] = auth_mod
        created["app.auth.deps"] = deps_mod

    return created, _FakeDepends, fake_get_current_user


@contextmanager
def _load_plugin_main_isolated(plugin_name: str, base_name: str, with_auth_deps: bool):
    plugin_dir = ROOT / "plugins" / plugin_name
    main_path = plugin_dir / "main.py"
    stubs, depends_cls, fake_user = _make_stub_modules(base_name, with_auth_deps)

    # 备份并替换 sys.modules 与 sys.path，在上下文内保持桩有效，退出时还原
    saved_modules = dict(sys.modules)
    saved_path = list(sys.path)
    try:
        for k in list(sys.modules):
            if k == "app" or k.startswith(("app.", "fastapi", "pydantic")):
                sys.modules.pop(k, None)
        sys.modules.update(stubs)

        spec_name = f"_test_compat_{plugin_name}_{base_name}_{with_auth_deps}"
        spec = importlib.util.spec_from_file_location(spec_name, main_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec_name] = module
        spec.loader.exec_module(module)
        yield module, depends_cls, fake_user
    finally:
        sys.modules.clear()
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path


class TestPluginCompatibility(unittest.TestCase):
    PLUGINS = ("file-cleaner", "deferred-reupload", "emby-refresh")

    def test_auth_dependencies_host_devrt_and_fail_closed(self):
        for name in self.PLUGINS:
            with self.subTest(plugin=name):
                # 1. 真实宿主：存在 app.auth.deps.get_current_user -> 返回 [Depends(get_current_user)]
                with _load_plugin_main_isolated(
                    name, "app.plugin.base", with_auth_deps=True
                ) as (mod, depends_cls, fake_user):
                    deps = mod._auth_dependencies()
                    self.assertEqual(deps, [depends_cls(fake_user)])

                # 2. DevRT / 测试桩宿主：base.__name__ != "app.plugin.base" 且无 auth -> 返回 []
                with _load_plugin_main_isolated(
                    name, "devrt.stubs", with_auth_deps=False
                ) as (mod_devrt, _, _):
                    self.assertEqual(mod_devrt._auth_dependencies(), [])

                # 3. 真实宿主缺少 app.auth.deps -> 必须抛出 ImportError，绝不悄悄放开
                with _load_plugin_main_isolated(
                    name, "app.plugin.base", with_auth_deps=False
                ) as (mod_broken, _, _):
                    with self.assertRaises(ImportError):
                        mod_broken._auth_dependencies()

    def test_emby_capture_hook_event_logs_failures_safely(self):
        with _load_plugin_main_isolated("emby-refresh", "devrt.stubs", with_auth_deps=False) as (mod, _, _):
            with tempfile.TemporaryDirectory() as tmp:
                # 用普通文件冒充目录，使 EmbyState(file_path) 必然报错触发异常分支
                not_a_dir = Path(tmp) / "not_a_dir"
                not_a_dir.write_text("x", encoding="utf-8")

                # 1. 新版宿主：经 ctx.logger.warning 上报，只含钩子名与异常类型名
                mock_logger = MagicMock()
                ctx_new = SimpleNamespace(data={"filename": "secret/movie.mkv"}, logger=mock_logger)
                mod.capture_hook_event(str(not_a_dir), "after_upload", ctx_new)
                mock_logger.warning.assert_called_once()
                msg = mock_logger.warning.call_args[0][0]
                self.assertIn("after_upload", msg)
                self.assertIn("FileExistsError", msg)
                self.assertNotIn("secret/movie.mkv", msg)

                # 2. 旧版宿主（无 ctx.logger）：回退标准库 logging，不抛异常
                ctx_old = SimpleNamespace(data={"filename": "a.mkv"})
                with self.assertLogs(mod.__name__, level="WARNING") as cm:
                    mod.capture_hook_event(str(not_a_dir), "after_sync", ctx_old)
                self.assertTrue(any("after_sync" in line for line in cm.output))

                # 3. logger 本身故障时仍静默隔离，绝不阻断宿主
                broken_logger = MagicMock()
                broken_logger.warning.side_effect = RuntimeError("logger down")
                ctx_broken_log = SimpleNamespace(data={}, logger=broken_logger)
                mod.capture_hook_event(str(not_a_dir), "after_transfer", ctx_broken_log)

    def test_manifests_follow_official_rules(self):
        for name in self.PLUGINS:
            manifest = json.loads((ROOT / "plugins" / name / "manifest.json").read_text(encoding="utf-8"))
            self.assertNotIn("version", manifest)
            self.assertNotIn("changelog", manifest)

        fc_manifest = json.loads((ROOT / "plugins" / "file-cleaner" / "manifest.json").read_text(encoding="utf-8"))
        hooks = fc_manifest["ui"]["hooks"]
        self.assertEqual(hooks[0]["match"], {"is_dir": True, "multi": True})


if __name__ == "__main__":
    unittest.main()
