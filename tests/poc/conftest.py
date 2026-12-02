import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT / "lab" / "poc" / "src", Path(__file__).resolve().parent, ROOT / "scripts" / "poc"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


# A policy with every team's exceptions emptied: unit tests must not depend on which real exceptions
# (e.g. POC-101 from the live T8 run) are on main today.
import json as _json
import tempfile as _tempfile
import yaml as _yaml

_BASE_DIR = Path(_tempfile.mkdtemp(prefix="poc-base-policy-"))
BASE_POLICY_YAML = _BASE_DIR / "policy.yaml"
BASE_POLICY_JSON = _BASE_DIR / "policy.json"
def _empty_exception_blocks(text: str) -> str:
    """Textual edit (keeps the file's own formatting, which jira_to_mr's round-trip test relies on)."""
    out, skip = [], None
    for line in text.splitlines(keepends=True):
        if skip is not None:
            stripped = line.lstrip(" ")
            ind = len(line) - len(stripped)
            if stripped.strip() and (ind > skip or (ind == skip and stripped.startswith("- "))):
                continue
            skip = None
        head = line.rstrip("\n")
        if head.strip() == "exceptions:":
            ind = len(head) - len(head.lstrip(" "))
            out.append(" " * ind + "exceptions: []\n")
            skip = ind
            continue
        out.append(line)
    return "".join(out)


BASE_POLICY_YAML.write_text(_empty_exception_blocks((ROOT / "lab/poc/policy/policy.yaml").read_text()))
assert all(t["exceptions"] == [] for t in _yaml.safe_load(BASE_POLICY_YAML.read_text())["teams"].values())
_j = _json.loads((ROOT / "lab/poc/policy/policy.json").read_text())
for _t in (_j.get("teams") or {}).values():
    if "exceptions" in _t:
        _t["exceptions"] = []
BASE_POLICY_JSON.write_text(_json.dumps(_j))
