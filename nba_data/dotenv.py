"""极简 .env 加载器（零依赖，支持 python-dotenv 常见写法）。

用法：必须在导入 nba_llm_pipeline / nba_data 之前调用 load_dotenv()，
     因为这些模块在 import 时就读取环境变量（模块级 os.getenv）。

支持的写法：
  KEY=value
  KEY="value with # or spaces"
  export KEY=value          # export 前缀
  # 注释 / 空行
绑定优先级：环境变量中已存在的键默认优先于 .env（override=False），
即「真实环境变量可以覆盖 .env」，便于临时调试不改动文件。
"""
from __future__ import annotations

import os

_CANDIDATES = None


def default_path() -> str:
    """依次找：当前工作目录/.env -> 项目根目录/.env（本项目目录/..）。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, ".env")


def _read_text(path: str) -> str:
    """容忍编码：记事本另存常把 .env 变 GBK/ANSI。读失败就在导入期抛
    UnicodeDecodeError，整个程序连 --help 都起不来。"""
    for enc in ("utf-8-sig", "gbk", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def load_dotenv(path: str | None = None, override: bool = False) -> str | None:
    """加载 .env 到 os.environ。成功返回实际路径，找不到返回 None（静默，不报错）。"""
    if path is None:
        path = os.path.join(os.getcwd(), ".env")
        if not os.path.isfile(path):
            path = default_path()
    if not path or not os.path.isfile(path):
        return None
    parsed = 0
    for raw in _read_text(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:                         # 未加引号时的行内注释
            value = value.split(" #", 1)[0].strip()
        if not key:
            continue
        parsed += 1                                  # 解析到的键数（与是否写入无关）
        if override or not os.environ.get(key):       # 空串视为未设置
            os.environ[key] = value
    if parsed == 0:
        # 注意：判据必须是「解析到几个键」，不能数「写入了几个」——
        # 重复调用时变量早已在环境里，用写入数会误报。
        print(f"[warn] {path} 里没有 KEY=VALUE 配置行，跳过（文件放错了？）")
    return path
