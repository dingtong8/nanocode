#!/usr/bin/env python3
"""nanocode 统一入口。

  uv run python nanocode.py                 # 终端交互(默认)
  uv run python nanocode.py chat            # 同上
  uv run python nanocode.py web             # 启动 Web 服务(随机空闲端口 + 自动开浏览器)
  uv run python nanocode.py --port 8001     # 指定端口的 Web 服务
"""

import sys


def main() -> int:
    argv = sys.argv[1:]
    if argv and (argv[0] in ("web", "chat") or argv[0].startswith("-")):
        from nanocode_core.launch import main as launch_main

        if argv[0] not in ("web", "chat"):
            argv = ["web", *argv]
        return launch_main(argv)
    from nanocode_core.cli import main as chat_main

    chat_main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
# evolved-test-p1
