"""Offline render checks for lab/poc (kubectl kustomize only; no cluster)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl needed")
ALLOWED_KINDS = {"ConfigMap", "Secret", "Service", "PersistentVolumeClaim", "Deployment", "Job", "NetworkPolicy",
                 "IngressRoute", "NIMService"}
NS = "raglab-poc"


def build(path):
    out = subprocess.run(["kubectl", "kustomize", str(ROOT / path)], capture_output=True, text=True, check=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


@pytest.fixture(scope="module")
def docs():
    return build("lab/poc")


@pytest.fixture(scope="module")
def jobs():
    return build("lab/poc/tests")


def by(docs, kind, name=None):
    return [d for d in docs if d["kind"] == kind and (name is None or d["metadata"]["name"] == name)]


def pod_specs(docs):
    return [(d["metadata"]["name"], d["spec"]["template"]["spec"], d["spec"]["template"]["metadata"])
            for d in docs if d["kind"] in ("Deployment", "Job")]


def mem(v: str) -> int:
    return int(v[:-2]) * (1024 if v.endswith("Gi") else 1) if v.endswith(("Mi", "Gi")) else int(v) // 2**20


def test_namespace_and_allowed_kinds(docs, jobs):
    for d in docs + jobs:
        assert d["metadata"].get("namespace") == NS, d["metadata"]["name"]
        assert d["kind"] in ALLOWED_KINDS, d["kind"]
    assert not by(docs, "Secret"), "secrets come only from lab/secrets/poc.sops.yaml"
    assert not by(docs, "Job"), "test Jobs must not be synced by Argo"
    assert {j["metadata"]["name"] for j in jobs} == {"poc-tests", "poc-user-probe"}


def test_every_container_has_limits_requests_and_restricted_fields(docs, jobs):
    for name, spec, _ in pod_specs(docs + jobs):
        sc = spec["securityContext"]
        assert sc["runAsNonRoot"] is True and sc["seccompProfile"]["type"] == "RuntimeDefault", name
        assert spec.get("automountServiceAccountToken") is False, name
        assert not spec.get("hostNetwork") and not spec.get("hostPID") and not spec.get("hostIPC"), name
        assert all("hostPath" not in v for v in spec.get("volumes", [])), name
        for c in spec["containers"] + spec.get("initContainers", []):
            assert "@sha256:" in c["image"], (name, c["name"])
            r = c["resources"]
            assert r["limits"]["memory"] and r["requests"]["memory"] and r["requests"]["cpu"], (name, c["name"])
            cs = c["securityContext"]
            assert cs["allowPrivilegeEscalation"] is False and cs["capabilities"]["drop"] == ["ALL"], (name, c["name"])
            assert not cs.get("privileged"), (name, c["name"])


def test_memory_fits_the_quota(docs, jobs):
    q = yaml.safe_load((ROOT / "lab/argocd/hand-applied/raglab-poc-quota.yaml").read_text())["spec"]["hard"]
    total = 0
    for d in docs + jobs:
        if d["kind"] in ("Deployment", "Job"):
            n = d["spec"].get("replicas", 1) if d["kind"] == "Deployment" else 1
            total += n * sum(mem(c["resources"]["limits"]["memory"]) for c in d["spec"]["template"]["spec"]["containers"])
    assert total <= mem(q["limits.memory"]), total
    # Raised from 3400 after live run 2: the revoker OOMed at 96Mi holding 10k users + 5.8k keys (node at 67% memory).
    assert total <= 4608, f"{total} MiB: keep the namespace within the 4.5 GiB quota (temporary, Bifrost memory measurement)"


def test_bifrost_shape(docs):
    (dep,) = by(docs, "Deployment", "poc-bifrost")
    assert dep["spec"]["replicas"] == 1  # T14 live: OSS replicas do not share governance state (findings doc)
    res = dep["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert res["limits"]["memory"] == "1536Mi" and res["requests"]["memory"] == "384Mi"   # live run 1: OOMKilled at 448Mi
    c = dep["spec"]["template"]["spec"]["containers"][0]
    assert "args" not in c and "command" not in c
    env = {e["name"] for e in c["env"]}
    assert env == {"APP_HOST", "APP_PORT", "APP_DIR", "LOG_LEVEL", "BIFROST_PG_PASSWORD"}
    assert c["envFrom"] == [{"secretRef": {"name": "poc-bifrost-env"}}]
    cm = next(d for d in by(docs, "ConfigMap") if d["metadata"]["name"].startswith("poc-bifrost-config-"))
    cfg = json.loads(cm["data"]["config.json"])
    assert "virtual_keys" not in cfg.get("governance", {}), "file VKs would prune/overwrite API-created keys"
    assert cfg["client"]["disable_content_logging"] is False and cfg["client"]["enable_logging"] is True
    assert cfg["config_store"]["config"]["db_name"] == "bifrost_config"
    assert cfg["logs_store"]["config"]["db_name"] == "bifrost_logs"
    assert cfg["source_of_truth"] == "split"
    assert "sk" + "-bf-" not in cm["data"]["config.json"] and "nvapi-" not in cm["data"]["config.json"]


def test_bifrost_config_matches_bifrost_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "lab/catalogue/bifrost-config.schema.json").read_text())
    cfg = json.loads((ROOT / "lab/poc/bifrost/config.json").read_text())
    cls = jsonschema.validators.validator_for(schema)
    assert not list(cls(schema).iter_errors(cfg))


def test_stateful_pods_are_not_restarted_by_commits(docs):
    for name in ("poc-postgres", "poc-keycloak"):
        (dep,) = by(docs, "Deployment", name)
        assert not dep["spec"]["template"]["metadata"].get("annotations"), name
        for v in dep["spec"]["template"]["spec"]["volumes"]:
            if "configMap" in v:
                assert v["configMap"]["name"] in {"poc-postgres-init"}, (name, v)
    names = {d["metadata"]["name"] for d in by(docs, "ConfigMap")}
    assert {"poc-policy", "poc-postgres-init", "poc-test-src"} <= names
    assert any(n.startswith("poc-src-") for n in names), "service code ConfigMap must be hashed (rolls on change)"


def test_policy_configmap_is_the_rendered_policy(docs):
    (cm,) = by(docs, "ConfigMap", "poc-policy")
    assert cm["data"]["policy.json"] == (ROOT / "lab/poc/policy/policy.json").read_text()
    for d in by(docs, "Deployment"):
        for v in d["spec"]["template"]["spec"]["volumes"]:
            if v.get("configMap", {}).get("name") == "poc-policy":
                for c in d["spec"]["template"]["spec"]["containers"]:
                    for m in c.get("volumeMounts", []):
                        if m["name"] == v["name"]:
                            assert "subPath" not in m, "subPath mounts never see ConfigMap updates"


def test_network_policies(docs):
    nps = {d["metadata"]["name"]: d["spec"] for d in by(docs, "NetworkPolicy")}
    deny = nps["poc-default-deny"]
    assert deny["podSelector"] == {} and set(deny["policyTypes"]) == {"Ingress", "Egress"}
    assert deny["ingress"] == [] and deny["egress"] == []
    bif = nps["poc-bifrost"]["ingress"]
    assert len(bif) == 1 and bif[0]["ports"] == [{"port": 8080}]
    srcs = [f.get("podSelector", {}).get("matchLabels", {}).get("app") or
            f.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/name") for f in bif[0]["from"]]
    assert sorted(srcs) == ["poc-admin-proxy", "poc-tests", "traefik"]
    probe = nps["poc-user-probe"]
    assert probe["policyTypes"] == ["Egress"] and len(probe["egress"]) == 1
    rk = nps["poc-revoker-keycloak"]["podSelector"]
    assert rk["matchExpressions"] == [{"key": "poc-kc-block", "operator": "DoesNotExist"}]
    assert all("poc-keycloak" not in json.dumps(e) for e in nps["poc-revoker"]["egress"])
    pg = nps["poc-postgres"]["ingress"][0]["from"]
    assert {f["podSelector"]["matchLabels"]["app"] for f in pg} == {"poc-bifrost", "poc-dbsetup", "poc-broker",
                                                                    "poc-grafana", "poc-tests"}


def test_ingressroute_only_v1(docs):
    (ir,) = by(docs, "IngressRoute")
    assert [r["match"] for r in ir["spec"]["routes"]] == ["Host(`raglab-poc.lab`) && PathPrefix(`/v1`)"]


def test_grafana_isolation_settings(docs):
    (dep,) = by(docs, "Deployment", "poc-grafana")
    env = {e["name"]: e.get("value") for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["GF_USERS_AUTO_ASSIGN_ORG"] == "false"
    assert env["GF_USERS_VIEWERS_CAN_EDIT"] == "false"
    assert json.loads(env["GF_AUTH_JWT_EXPECT_CLAIMS"])["aud"] == ["poc-grafana"]
    assert "team-a:team-a:Viewer" in env["GF_AUTH_GENERIC_OAUTH_ORG_MAPPING"]


def test_no_key_values_in_render(docs, jobs):
    import re
    text = yaml.safe_dump_all(docs + jobs)
    assert not re.search("sk" + r"-bf-[A-Za-z0-9_-]{8,}", text) and not re.search(r"nvapi-[A-Za-z0-9_-]{20,}", text)


def test_runner_order_covers_all_tests(monkeypatch):
    monkeypatch.setenv("POC_USERS_FILE", str(ROOT / "lab/poc/keycloak/users.json"))
    import importlib
    import sys
    sys.path.insert(0, str(ROOT / "lab/poc/tests"))
    t = importlib.import_module("poc_tests")
    assert sorted(t.ORDER) == sorted(t.TESTS) == sorted(f"T{i}" for i in range(1, 18))
    r = t.Result("T0", "x")
    assert r.status() == "INFO"
    r.check("a", True)
    assert r.status() == "PASS"
    r.check("b", None)
    assert r.status() == "BLOCKED"
    r.check("c", False)
    assert r.status() == "FAIL"
    assert t.p95([1, 2, 3, 4, 100]) == 100


def _bytes(v: str) -> int:
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30}
    for u, m in units.items():
        if v.endswith(u):
            return int(v[:-2]) * m
    return int(v)


def test_ephemeral_storage_limited_and_within_quota(docs, jobs):
    q = yaml.safe_load((ROOT / "lab/argocd/hand-applied/raglab-poc-quota.yaml").read_text())["spec"]["hard"]
    total = 0
    for d in docs + jobs:
        if d["kind"] not in ("Deployment", "Job"):
            continue
        n = d["spec"].get("replicas", 1) if d["kind"] == "Deployment" else 1
        spec = d["spec"]["template"]["spec"]
        pod_limit = 0
        for c in spec["containers"]:
            lim = c["resources"]["limits"].get("ephemeral-storage")
            assert lim, (d["metadata"]["name"], c["name"])
            pod_limit += _bytes(lim)
        for v in spec.get("volumes", []):
            if "emptyDir" in v:
                assert v["emptyDir"].get("sizeLimit"), (d["metadata"]["name"], v["name"])
                assert _bytes(v["emptyDir"]["sizeLimit"]) <= pod_limit, (d["metadata"]["name"], v["name"])
        total += n * pod_limit
    assert total <= _bytes(q["limits.ephemeral-storage"]), total


def test_scale_defaults_are_disk_safe(jobs):
    env = {e["name"]: e.get("value") for e in by(jobs, "Job", "poc-tests")[0]["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["POC_SCALE_LOG_ROWS"] == "1000000"
    assert int(env["POC_MAX_DB_BYTES"]) <= 1_600_000_000
    src = (ROOT / "lab/poc/tests/poc_tests.py").read_text()
    assert '"POC_SCALE_LOG_ROWS", "1000000")' in src and '"POC_MAX_DB_BYTES", str(1_500_000_000))' in src
