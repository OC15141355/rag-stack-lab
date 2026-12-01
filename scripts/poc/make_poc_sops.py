#!/usr/bin/env python3
"""Generate lab/secrets/poc.sops.yaml: fresh random values, encrypted in-process with `sops encrypt`.

Values are generated here and piped straight into sops (stdin -> stdout); nothing is printed or written in
plaintext. Encryption needs only the PUBLIC recipient from .sops.yaml (the lab rule for lab/secrets/).
The Keycloak realm (lab/poc/keycloak/realm.template.json + users.json) is rendered with the generated client
secrets and user password and stored as Secret poc-keycloak-realm.

NVIDIA_API_KEY is a placeholder: the real key lives only in the Phase A secrets, which this script cannot (and
must not) decrypt. Before T4's single real chat the operator sets it with the lab key:
  sops set lab/secrets/poc.sops.yaml '["stringData"]["NVIDIA_API_KEY"]' ... (see lab/poc/README.md).
Usage: uv run --with pyyaml python3 scripts/poc/make_poc_sops.py [--out lab/secrets/poc.sops.yaml]
"""
from __future__ import annotations

import argparse
import json
import secrets
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
NS = "raglab-poc"
KC = ROOT / "lab" / "poc" / "keycloak"
NVIDIA_PLACEHOLDER = "placeholder-set-from-phase-a-before-T4"
TEAMS = ["team-a", "team-b", "team-c"]


def tok(n: int = 32) -> str:
    return secrets.token_urlsafe(n)


def secret(name: str, data: dict) -> dict:
    assert name.startswith("poc-")
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": NS}, "type": "Opaque",
            "stringData": data}


def realm(values: dict) -> str:
    text = (KC / "realm.template.json").read_text()
    for k in ("POC_BROKER_CLIENT_SECRET", "POC_REVOKER_CLIENT_SECRET", "POC_GRAFANA_CLIENT_SECRET"):
        text = text.replace("${" + k + "}", values[k])
    assert "${" not in text
    r = json.loads(text)
    users = json.loads((KC / "users.json").read_text())["users"]
    for u in users:
        r["users"].append({
            "id": u["id"], "username": u["username"], "enabled": True, "emailVerified": True,
            "email": f"{u['username']}@poc.invalid", "firstName": u["username"].capitalize(), "lastName": "Poc",
            "credentials": [{"type": "password", "value": values["POC_USER_PASSWORD"], "temporary": False}],
            "groups": [f"/{g}" for g in u["groups"]]})
    return json.dumps(r, indent=1)


def build() -> list[dict]:
    kc = {"KC_BOOTSTRAP_ADMIN_USERNAME": "poc-kc-admin", "KC_BOOTSTRAP_ADMIN_PASSWORD": tok(),
          "POC_BROKER_CLIENT_SECRET": tok(), "POC_REVOKER_CLIENT_SECRET": tok(), "POC_GRAFANA_CLIENT_SECRET": tok(),
          "POC_USER_PASSWORD": tok(18)}
    db = {"POSTGRES_PASSWORD": tok(), "BIFROST_DB_PASSWORD": tok(), "POC_BROKER_DB_PASSWORD": tok(),
          **{"POC_DB_PASSWORD_" + t.replace("-", "_").upper(): tok() for t in TEAMS}}
    return [
        secret("poc-bifrost-env", {"BIFROST_ADMIN_USER": "poc-admin", "BIFROST_ADMIN_PASSWORD": tok(),
                                   "BIFROST_ENCRYPTION_KEY": tok(), "MOCK_UPSTREAM_KEY": tok(),
                                   "NVIDIA_API_KEY": NVIDIA_PLACEHOLDER}),
        secret("poc-db", db),
        secret("poc-keycloak", kc),
        secret("poc-keycloak-realm", {"poc-realm.json": realm(kc)}),
        secret("poc-grafana", {"GF_SECURITY_ADMIN_USER": "poc-grafana-admin", "GF_SECURITY_ADMIN_PASSWORD": tok()}),
        secret("poc-proxy-tokens", {f"POC_PROXY_TOKEN_{c}": tok() for c in
                                    ("BROKER", "RECONCILER", "REVOKER", "PROMETHEUS", "TESTER")}),
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="lab/secrets/poc.sops.yaml")
    a = ap.parse_args()
    plain = yaml.safe_dump_all(build(), sort_keys=False, default_flow_style=False)
    r = subprocess.run(["sops", "encrypt", "--filename-override", a.out, "--input-type", "yaml", "--output-type", "yaml",
                        "/dev/stdin"], input=plain, capture_output=True, text=True, cwd=ROOT)
    del plain
    if r.returncode != 0:
        print("make_poc_sops: sops encrypt failed (output suppressed)", file=sys.stderr)
        return 1
    if "ENC[AES256_GCM" not in r.stdout or "sops:" not in r.stdout:
        print("make_poc_sops: sops output does not look encrypted; refusing to write", file=sys.stderr)
        return 1
    (ROOT / a.out).write_text(r.stdout)
    print(f"make_poc_sops: wrote {a.out} (6 Secrets, namespace {NS}; values not shown)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
