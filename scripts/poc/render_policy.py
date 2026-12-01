#!/usr/bin/env python3
"""Render lab/poc/policy/policy.yaml -> policy.json (what the pods read) after schema + semantic checks.

  render_policy.py            write policy.json
  render_policy.py --check    exit 1 if policy.json is stale or the policy is invalid (CI)
Needs PyYAML and jsonschema (uv run --with pyyaml --with jsonschema ...).
"""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
POLICY_DIR = ROOT / "lab" / "poc" / "policy"
sys.path.insert(0, str(ROOT / "lab" / "poc" / "src"))
import policy as pol  # noqa: E402

import yaml  # noqa: E402


def validate(doc: dict) -> list[str]:
    import jsonschema
    schema = json.loads((POLICY_DIR / "policy.schema.json").read_text())
    v = jsonschema.Draft202012Validator(schema)
    errs = [f"schema: {'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}" for e in v.iter_errors(doc)]
    if errs:
        return errs
    try:
        pol.check(doc)
    except pol.PolicyError as e:
        return [f"policy: {e}"]
    return []


def load_yaml(path: Path) -> dict:
    doc = yaml.safe_load(path.read_text())
    # PyYAML turns unquoted ISO dates into date objects; the schema wants strings
    return json.loads(json.dumps(doc, default=str))


def render(doc: dict) -> str:
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--policy", default=str(POLICY_DIR / "policy.yaml"))
    ap.add_argument("--out", default=str(POLICY_DIR / "policy.json"))
    a = ap.parse_args()
    doc = load_yaml(Path(a.policy))
    errs = validate(doc)
    for e in errs:
        print(f"render_policy: {e}", file=sys.stderr)
    if errs:
        return 1
    text = render(doc)
    out = Path(a.out)
    if a.check:
        if not out.is_file() or out.read_text() != text:
            print(f"render_policy: {out} is stale; run scripts/poc/render_policy.py", file=sys.stderr)
            return 1
        print(f"render_policy: OK (policy_version {pol.version_of(doc)})")
        return 0
    out.write_text(text)
    print(f"render_policy: wrote {out} (policy_version {pol.version_of(doc)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
