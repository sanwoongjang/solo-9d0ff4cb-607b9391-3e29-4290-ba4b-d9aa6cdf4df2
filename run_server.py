#!/usr/bin/env python3
"""本地开发启动器（隔离模式，自动加载 .pylibs 中的依赖）。

生产/容器内请使用 docker compose；本地无 pip 环境时用本脚本启动：
    python3 -I run_server.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, ".pylibs"))
sys.path.insert(0, ROOT)

from app import create_app  # noqa: E402

if __name__ == "__main__":
    app = create_app(data_root=os.environ.get("VIBRATION_DATA_ROOT", os.path.join(ROOT, "data")))
    app.run(host="0.0.0.0", port=8000, threaded=True)
