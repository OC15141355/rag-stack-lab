"""T12 network negative, run as an "inference user" pod (label app=poc-user-probe; egress only to Traefik).

Expect: /v1 reachable through Traefik (401 without a key), /api and /metrics not routed (404), and no direct
route to the Bifrost pods, the Bifrost Service or the admin proxy (connection blocked by NetworkPolicy).
Prints one JSON document between POC-RESULT-BEGIN/END. stdlib only.
"""
import json
import os
import socket
import urllib.request
import urllib.error

TRAEFIK = os.environ.get("POC_TRAEFIK_URL", "http://traefik.kube-system.svc.cluster.local")
HOST = os.environ.get("POC_INFERENCE_HOST", "raglab-poc.lab")


def get(url, host=None, timeout=5):
    req = urllib.request.Request(url, headers={"Host": host} if host else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, urllib.error.URLError) as e:
        return f"blocked:{type(getattr(e, 'reason', e)).__name__}"


def main():
    checks = []

    def check(name, ok, observed):
        checks.append({"check": name, "ok": ok, "observed": observed})
    s = get(f"{TRAEFIK}/v1/models", HOST)
    check("user path reaches /v1 (401 without a key)", s == 401, s)
    # traversal / encoding variants must not escape the /v1 prefix route (expect 404 or 400, never 200/401 from /api)
    for path in ("/v1/../metrics", "/v1/%2e%2e/api/governance/virtual-keys", "/v1/..%2Fmetrics"):
        s = get(f"{TRAEFIK}{path}", HOST)
        check(f"user path traversal refused: {path}", s in (400, 404), s)
    for path in ("/api/governance/virtual-keys", "/metrics", "/api/session/login"):
        s = get(f"{TRAEFIK}{path}", HOST)
        check(f"user path does not route {path}", s == 404, s)
    try:
        ips = sorted({a[4][0] for a in socket.getaddrinfo("poc-bifrost-pods.raglab-poc.svc.cluster.local", 8080)})
    except OSError:
        ips = []
    targets = [f"http://{ip}:8080{p}" for ip in ips for p in ("/api/governance/virtual-keys", "/metrics")]
    targets += ["http://poc-bifrost.raglab-poc.svc.cluster.local:8080/api/governance/virtual-keys",
                "http://poc-bifrost.raglab-poc.svc.cluster.local:8080/metrics",
                "http://poc-admin-proxy.raglab-poc.svc.cluster.local:8080/api/governance/virtual-keys",
                "http://poc-keycloak.raglab-poc.svc:8080/realms/poc"]
    for t in targets:
        s = get(t)
        check(f"no direct route: {t.split('//')[1].split('.')[0] if 'poc-' in t else 'pod'} {t.rsplit(':8080', 1)[-1]}",
              isinstance(s, str) and s.startswith("blocked"), s)
    status = "PASS" if all(c["ok"] for c in checks) else "FAIL"
    doc = {"test": "T12-network", "claim": "inference users cannot reach /api or /metrics", "status": status,
           "pods_resolved": len(ips), "checks": checks}
    print("POC-RESULT-BEGIN\n" + json.dumps(doc) + "\nPOC-RESULT-END", flush=True)
    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
