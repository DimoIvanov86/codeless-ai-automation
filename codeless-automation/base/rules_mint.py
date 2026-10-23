"""The rules tagged `audience: mint` in rules.json, as a block for the mint prompt (via rules.py)."""
import importlib.util
from pathlib import Path

_GEN = Path(__file__).resolve().parents[1] / "rules.py"


def mint_rules():
    try:
        spec = importlib.util.spec_from_file_location("_rules_gen", _GEN)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.mint_block()
    except Exception as e:                      # a broken rules file must not stop a device run
        print(f"  (rules: could not load {_GEN.name} — running without the rule block: {e})")
        return ""
