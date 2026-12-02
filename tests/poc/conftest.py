import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT / "lab" / "poc" / "src", Path(__file__).resolve().parent, ROOT / "scripts" / "poc"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


# Unit tests use a FROZEN policy fixture (3 teams, no exceptions), never the live lab/poc/policy files: the live
# policy changes by design (live T8 added an exception, T9 removes a team) and must not break unit tests.
# CI validates the live files separately (schema + render drift).
BASE_POLICY_YAML = ROOT / "tests/poc/fixtures/policy/policy.yaml"
BASE_POLICY_JSON = ROOT / "tests/poc/fixtures/policy/policy.json"
