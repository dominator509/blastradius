import os
import subprocess

import pytest

FILES = {
    "shop/__init__.py": '"""Tiny shop."""\n',
    "shop/money.py": '"""Money helpers."""\n\ndef cents(x):\n    """Convert dollars to cents."""\n    return int(round(x * 100))\n\ndef unused_helper():\n    return 1\n',
    "shop/cart.py": '"""Shopping cart."""\nfrom shop.money import cents\n\ndef total(items):\n    """Sum item prices in cents."""\n    return sum(cents(i) for i in items)\n',
    "shop/checkout.py": '"""Checkout flow."""\nfrom shop import cart\nfrom shop.tax import add_tax\n\ndef pay(items):\n    """Charge the customer."""\n    return add_tax(cart.total(items))\n',
    "shop/tax.py": '"""Sales tax."""\nfrom shop.money import cents\n\ndef add_tax(c):\n    """Add tax to a cents amount."""\n    return c + cents(0.01) * 0\n',
    "shop/loop_a.py": "from shop import loop_b\n\ndef a():\n    return loop_b.b()\n",
    "shop/loop_b.py": "from shop import loop_a\n\ndef b():\n    return loop_a.a\n",
    "shop/report.py": '"""Reports."""\nfrom shop.checkout import pay\n\ndef daily():\n    """Daily revenue report."""\n    return pay([1])\n',
}


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=demo", "-c", "user.email=demo@example.invalid", "-C", str(root), *args],
                   check=True, capture_output=True)


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    for rel, body in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    # money.py and report.py change together with no import between them: hidden coupling
    for i in range(3):
        for f in ("shop/money.py", "shop/report.py"):
            with open(root / f, "a") as fh:
                fh.write(f"# change {i}\n")
        _git(root, "commit", "-q", "-am", f"tweak {i}")
    return str(root)
