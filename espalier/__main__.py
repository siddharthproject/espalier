import sys

if len(sys.argv) > 1 and sys.argv[1] in ("guard", "stop-compile", "stop-check", "mcp"):
    from espalier.connect import main as connect_main

    raise SystemExit(connect_main(sys.argv[1:]))

from espalier.cli import main

raise SystemExit(main())
