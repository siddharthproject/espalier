import sys

if len(sys.argv) > 1 and sys.argv[1] in ("guard", "stop-check", "mcp"):
    from semantic_os.connect import main as connect_main

    raise SystemExit(connect_main(sys.argv[1:]))

from semantic_os.cli import main

raise SystemExit(main())
