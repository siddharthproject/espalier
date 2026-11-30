"""A small example project for the welcome screen: a checkout flow, designed but not built yet."""
from __future__ import annotations

from pathlib import Path

from espalier.workspace import Project

CHECKOUT = """%% flow: checkout
%% rule charge_card: never charges more than the priced total
%% rule: a customer is never charged for an out-of-stock cart
flowchart LR
    load_cart[Load cart] --> price_cart[Price cart]
    price_cart --> in_stock{In stock?}
    in_stock -->|yes| charge_card[Charge card]
    in_stock -->|no| out_of_stock[Tell customer it's out of stock]
"""

README = """# Checkout (an Espalier example)

A design with no code yet. Try, in the studio:

1. Click a box to see its rules; double-click to open what's inside once a plan fills it in.
2. **▶ Plan**: an agent works out how each box works (inner layers, decisions) and asks you
   about anything your design doesn't settle.
3. **▶ Build**: an agent writes the code; Espalier checks it against the design and waits for
   your approval before recording a version.
"""


def create_example(parent: Path) -> Project:
    target = parent / "espalier-example-checkout"
    n = 2
    while target.exists():
        target, n = parent / f"espalier-example-checkout-{n}", n + 1
    project = Project.init(target, flow="checkout")
    project.save_draft("checkout", CHECKOUT, note="example")
    (target / "README.md").write_text(README)
    return project
