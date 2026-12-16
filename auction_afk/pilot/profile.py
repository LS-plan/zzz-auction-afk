from pathlib import Path


def instance_dir(plugin_root: Path, instance_idx: int) -> Path:
    """使用工厂或设置页当前传入的账号实例号，限于本插件的数据目录。"""
    return plugin_root / "pilot" / f"instance_{instance_idx}"
