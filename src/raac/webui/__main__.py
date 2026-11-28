import argparse
import sys
from pathlib import Path

from .server import serve


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python -m raac.webui",
                                     description="Web UI: pre_executor -> Requirement Analyzer -> MAS")
    parser.add_argument("--workspace", help="repo dự án (chọn lại được trên web)")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--no-open", action="store_true", help="không tự mở trình duyệt")
    args = parser.parse_args(argv)
    if args.workspace and not Path(args.workspace).is_dir():
        print(f"Lỗi: workspace không tồn tại: {args.workspace}", file=sys.stderr)
        return 2
    serve(Path(args.workspace) if args.workspace else None, port=args.port, open_browser=not args.no_open)
    return 0


raise SystemExit(main())
