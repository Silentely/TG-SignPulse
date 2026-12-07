"""插件应用服务与启动入口的依赖边界。"""

from pathlib import Path


def test_plugin_bootstrap_and_service_do_not_depend_on_plugin_routes():
    backend = Path(__file__).resolve().parents[1] / "backend"
    for relative_path in ("main.py", "services/plugins.py"):
        source = (backend / relative_path).read_text(encoding="utf-8")
        assert "backend.api.routes.plugins" not in source


def test_plugin_startup_syncs_saved_registry_state(monkeypatch):
    from backend.services import config, plugins

    settings = {
        "disabled_plugins": ["off", "absent"],
        "community_plugins_gate_off_enabled": ["manual"],
    }
    config_service = config.get_config_service()
    monkeypatch.setattr(config_service, "get_global_settings", lambda: settings)
    events = []
    registry = plugins.PluginRegistry

    def reload_plugins():
        events.append("reload")
        return 2

    monkeypatch.setattr(registry, "reload_all_plugins", reload_plugins)
    monkeypatch.setattr(registry, "list_plugins", lambda: {"off": None, "on": None})
    monkeypatch.setattr(
        registry,
        "set_disabled",
        lambda name, *, disabled: events.append((name, disabled)),
    )
    monkeypatch.setattr(registry, "set_gate_off_enabled_plugins", events.append)
    assert plugins.initialize_plugins_registry() == (2, 2)
    assert events == ["reload", ("off", True), ("on", False), {"manual"}]
