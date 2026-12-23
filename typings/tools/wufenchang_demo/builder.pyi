"""仅声明动态现场探针使用的本地五分厂建库接口。"""

from pathlib import Path
from typing import Any, ContextManager, Dict, Tuple

from flask import Flask

def build_database(database: str, start_date: str, /, *, work_parent: Path, include_seed: bool) -> Dict[str, Any]: ...
def serve_database(database: Path, work_dir: Path, /) -> ContextManager[Tuple[str, Flask]]: ...
