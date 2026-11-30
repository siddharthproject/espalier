"""The old name of Espalier. Code that says ``from semantic_os import node`` keeps working."""
import importlib
import sys

import espalier
from espalier import *  # noqa: F403

for _name in ("annotate", "design", "rules", "checks", "boundaries", "layers", "receipt", "cli", "workspace",
              "commands", "connect", "studio", "hook", "leaks", "agents"):
    try:
        sys.modules[f"semantic_os.{_name}"] = importlib.import_module(f"espalier.{_name}")
    except ImportError:  # an optional part (e.g. the studio) failing to import must not break the old name
        pass
__all__ = espalier.__all__ if hasattr(espalier, "__all__") else []
