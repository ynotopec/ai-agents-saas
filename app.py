#!/usr/bin/env python3
"""Simple FastAPI server for agents-saas dashboard. Uses K8s REST API directly."""
import os
import hashlib
import json
import re
from datetime import datetime
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

class DeployRequest(BaseModel):
    subdomain: str

app = FastAPI(title="Agent SaaS Dashboard")
NAMESPACE = "demo1"
SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"

# Env vars for configurable LLM settings (defaults from local config)
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://api-nothink.ailab.infocepo.com/v1")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "infocepo-alias")
LLM_MODEL = os.environ.get("LLM_MODEL", "ai-thinking")
SUBDOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

def validate_subdomain(subdomain: str) -> str:
    """Return a Kubernetes/DNS-safe subdomain or raise ValueError."""
    normalized = subdomain.strip()
    if not SUBDOMAIN_RE.fullmatch(normalized):
        raise ValueError(
            "Subdomain must be 1-63 characters and contain only lowercase "
            "letters, numbers, and single hyphens between characters."
        )
    if "--" in normalized:
        raise ValueError("Subdomain must not contain consecutive hyphens.")
    return normalized

def get_token():
    try:
        with open(SA_TOKEN_PATH) as f:
            return f.read().strip()
    except:
        return None

def _api_base(resource_type):
    api_map = {
        "deployments": "apps/v1",
        "ingresses": "networking.k8s.io/v1",
        "certificates": "cert-manager.io/v1",
    }
    version = api_map.get(resource_type, "v1")
    if version == "v1":
        return f"https://kubernetes.default.svc/api/v1"
    parts = version.split("/")
    group = parts[0]
    ver = parts[1]
    return f"https://kubernetes.default.svc/apis/{group}/{ver}"

def k8s_get(resource, label_selector=None):
    import urllib.request
    try:
        token = get_token()
        if not token:
            return []
        base = _api_base(resource)
        url = f"{base}/namespaces/{NAMESPACE}/{resource}"
        if label_selector:
            url += f"?labelSelector={label_selector}"
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, cafile=CA_PATH) as resp:
            return json.loads(resp.read())
    except Exception:
        return {"items": []}

def k8s_post(resource_type, body):
    import urllib.request
    import sys
    try:
        token = get_token()
        if not token:
            raise RuntimeError("Kubernetes service account token is unavailable")
        data = json.dumps(body).encode()
        base = _api_base(resource_type)
        url = f"{base}/namespaces/{NAMESPACE}/{resource_type}"
        req = urllib.request.Request(url, data=data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, cafile=CA_PATH) as resp:
            resp.read()
        return True
    except Exception as e:
        raise RuntimeError(f"Failed to create {resource_type}: {e}") from e

def list_instances():
    res = k8s_get("pods", label_selector="app=agent-instance")
    instances = []
    for pod in res.get("items", []):
        labels = pod.get("metadata", {}).get("labels", {})
        if labels.get("app") == "agent-instance":
            name = pod["metadata"]["name"]
            name_parts = name.replace("agent-", "").split("-", 1)
            subdomain = labels.get("agent-instance") or (name_parts[1] if len(name_parts) > 1 else name)
            instances.append({
                "name": name,
                "subdomain": subdomain,
                "url": f"https://{name}.{subdomain}.ailab.infocepo.com",
                "status": pod.get("status", {}).get("phase", "Unknown")
            })
    return instances

def build_config() -> str:
    """Generate hermes config.yaml from env vars or defaults."""
    nothink_api_key = os.environ.get("NOTHINK_API_KEY", "")
    nothink_api_url = os.environ.get("NOTHINK_API_URL", "https://api-nothink.ailab.infocepo.com/v1")
    toolsets = os.environ.get("HERMES_TOOLSETS", "hermes-cli")
    password = os.environ.get("HERMES_WEBUI_PASSWORD", "")

    # Generate argon2 hash for dashboard basic_auth (argon2-cffi available via volume mount)
    try:
        from argon2 import PasswordHasher
        ph = PasswordHasher(time_cost=2, memory_cost=16384, parallelism=1, hash_len=32, salt_len=16)
        password_hash = ph.hash(password) if password else "scrypt$16384$8$1$/zBCdSlqEjlt4axsUxuDyg==$RpKCtdI5stt4gsZwAxHOj8HDWabzOwjjkwR4QvruQ2Q="
    except ImportError:
        password_hash = "scrypt$16384$8$1$/zBCdSlqEjlt4axsUxuDyg==$RpKCtdI5stt4gsZwAxHOj8HDWabzOwjjkwR4QvruQ2Q="

    return (
        f"model:\n"
        f"  default: {LLM_MODEL}\n"
        f"  provider: {LLM_PROVIDER}\n"
        f"  context_length: 262144\n"
        f"  base_url: {LLM_BASE_URL}\n"
        f"  api_key: {LLM_API_KEY}\n"
        f"providers:\n"
        f"  ai-nothink:\n"
        f"    name: ai-nothink\n"
        f"    type: openai\n"
        f"    api_url: {nothink_api_url}\n"
        f"    api_key: {nothink_api_key}\n"
        f"fallback_providers: []\n"
        f"custom_providers:\n"
        f"  - name: {LLM_PROVIDER}\n"
        f"    base_url: {LLM_BASE_URL}\n"
        f"    api_key: {LLM_API_KEY}\n"
        f"    model: {LLM_MODEL}\n"
        f"toolsets:\n"
        f"  - {toolsets}\n"
        f"dashboard:\n"
        f"  basic_auth:\n"
        f"    username: hermes\n"
        f"    password_hash: {password_hash}\n"
        f"    secret: hermes-dashboard-secret\n"
        f"    session_ttl_seconds: 2592000"
    )

def deploy_instance(subdomain: str) -> dict:
    """Deploy a 3-container Pod following docker-compose.three-container.yml pattern:
       hermes-agent (gateway:8642) + hermes-dashboard (dashboard:9119) + hermes-webui (chat:8787)
       All 3 share hermes-home PVC. Webui gets hermes-agent-src as read-only volume.
       Service exposes port 9119 (dashboard) via Ingress.
    """
    subdomain = validate_subdomain(subdomain)
    hash8 = hashlib.sha256(datetime.now().isoformat().encode()).hexdigest()[:8]
    name = f"agent-{hash8}-{subdomain}"
    domain = f"{name}.{subdomain}.ailab.infocepo.com"

    try:
        config = build_config()

        # 1. PersistentVolumeClaims — hermes-home (shared state) + workspace (user files)
        for pvc in [f"{name}-home", f"{name}-workspace"]:
            k8s_post("persistentvolumeclaims", {
                "apiVersion": "v1", "kind": "PersistentVolumeClaim",
                "metadata": {"name": pvc, "namespace": NAMESPACE, "labels": {"app": "agent-instance"}},
                "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "microk8s-hostpath",
                         "resources": {"requests": {"storage": "20Gi"}}}
            })

        # 2. ConfigMap — config.yaml for all containers
        k8s_post("configmaps", {
            "apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": f"{name}-config", "namespace": NAMESPACE, "labels": {"app": "agent-instance"}},
            "data": {"config.yaml": config}
        })

        # 3. Deployment — 3 sidecar containers
        deployment_body = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": name,
                "namespace": NAMESPACE,
                "labels": {
                    "app": "agent-instance",
                    "agent-instance": subdomain,
                    "agent-hash": hash8
                }
            },
            "spec": {
                "replicas": 1,
                "selector": {
                    "matchLabels": {
                        "app": "agent-instance",
                        "agent-instance": subdomain
                    }
                },
                "template": {
                    "metadata": {
                        "labels": {
                            "app": "agent-instance",
                            "agent-instance": subdomain,
                            "agent-hash": hash8
                        }
                    },
                    "spec": {
                        # Force all PVC files to be owned by uid 1000/gid 1000
                        "securityContext": {"fsGroup": 1000, "runAsUser": 1000, "runAsGroup": 1000},
                        # --- Init Containers: populate hermes-home (state) + hermes-agent-src from image ---
                        "initContainers": [
                            {
                                "name": "init-hermes-home",
                                "image": "alpine:3.19",
                                "command": ["sh", "-c"],
                                "args": [
                                    # Create directories for hermes-home state
                                    'mkdir -p /hermes-home/.hermes/webui /workspace && '\
                                    'echo "# Hermes workspace" > /workspace/.gitkeep && '\
                                    # Copy config.yaml from ConfigMap to PVC root (mounted as HERMES_HOME by containers)
                                    'if [ -f /configmap/config.yaml ]; then '\
                                    '  cp /configmap/config.yaml /hermes-home/config.yaml && '\
                                    '  echo "config.yaml copied to PVC root"; '\
                                    'fi\n'
                                ],
                                "securityContext": {"runAsUser": 0},
                                "resources": {"limits": {"cpu": "50m", "memory": "64Mi"}},
                                "volumeMounts": [
                                    {"mountPath": "/hermes-home", "name": "hermes-home"},
                                    {"mountPath": "/workspace", "name": "workspace-data"},
                                    {"mountPath": "/configmap", "name": "hermes-config", "readOnly": True}
                                ]
                            },
                            {
                                "name": "init-agent-src",
                                "image": "nousresearch/hermes-agent:latest",
                                "command": ["sh", "-c"],
                                "args": [
                                    # Copy agent source to hermes-home at root level, but under .hermes
                                    # (hidden dir, not visible to hermes-webui init script which looks
                                    # for /home/hermeswebui/.hermes/hermes-agent at the PVC mount).
                                    # The hermes-agent container reads from /opt/hermes (image).
                                    'mkdir -p /hermes-home/hermes-agent && '\
                                    'if [ -d /opt/hermes ]; then '\
                                    '  cp -r /opt/hermes/* /hermes-home/hermes-agent/ 2>/dev/null || true; '\
                                    '  echo "hermes-agent source copied to PVC root /hermes-home/hermes-agent"; '\
                                    '  ls -la /hermes-home/hermes-agent/ | head -10; '\
                                    'fi && '\
                                    '# Make PVC accessible by hermes uid 1000\n'
                                    'chown -R 1000:1000 /hermes-home 2>/dev/null || true; '\
                                    'chmod 755 /hermes-home /hermes-home/.hermes /hermes-home/.hermes/webui /workspace 2>/dev/null || true; '\
                                    'echo "PVC permissions set" && ls -la /hermes-home/\n'
                                ],
                                "securityContext": {"runAsUser": 0},
                                "resources": {"limits": {"cpu": "200m", "memory": "1Gi"}},
                                "volumeMounts": [
                                    {"mountPath": "/hermes-home", "name": "hermes-home"}
                                ]
                            },
                        ],
                        # --- Main Containers (3, docker-compose pattern) ---
                        "containers": [
                            # Container 1: hermes-agent (gateway API on port 8642)
                            # Note: bare args only (s6-overlay ENTRYPOINT handles PATH & setup)
                            # K8s adaptation: stdin/tty=True simulates Docker's interactive TTY so
                            # the gateway doesn't block waiting for a terminal. --no-supervise
                            # prevents s6-overlay from redirecting to the s6 service system.
                            {
                                "name": "hermes-agent",
                                "image": "nousresearch/hermes-agent:latest",
                                "imagePullPolicy": "Always",
                                "command": ["sh", "-c"],
                                "args": ["rm -f /home/hermes/.hermes/gateway.lock /home/hermes/.hermes/state.db-shm /home/hermes/.hermes/.gateway_pid 2>/dev/null && hermes gateway run --no-supervise --force"],
# Force bypasses the existing-gateway PID conflict guard when running as PID 1

                                "ports": [{"containerPort": 8642, "name": "gateway", "protocol": "TCP"}],
                                "env": [
                                    {"name": "HERMES_HOME", "value": "/home/hermes/.hermes"},
                                    {"name": "HERMES_UID", "value": "1000"},
                                    {"name": "HERMES_GID", "value": "1000"},
                                    {"name": "LLM_BASE_URL", "value": LLM_BASE_URL},
                                    {"name": "LLM_API_KEY", "value": LLM_API_KEY},
                                    {"name": "LLM_PROVIDER", "value": LLM_PROVIDER},
                                    {"name": "LLM_MODEL", "value": LLM_MODEL},
                                    # Allow the gateway to run under the s6-overlay root PID (container is root, cont-init drops hermes but PID 1 stays root)
                                    {"name": "HERMES_ALLOW_ROOT_GATEWAY", "value": "1"},
                                    {"name": "HERMES_ACCEPT_HOOKS", "value": "1"},
                                    {"name": "HERMES_DONT_CHECK_TTY", "value": "1"},
                                    {"name": "HERMES_DONT_CHECK_TTY", "value": "1"},
                                    {"name": "HERMES_GATEWAY_NO_SUPERVISE", "value": "1"},
                                    {"name": "MCP_DISABLE", "value": "1"},
                                ],
                                "resources": {
                                    "limits": {"cpu": "2", "memory": "4Gi"},
                                    "requests": {"cpu": "25m", "memory": "128Mi"}
                                },
                                "securityContext": {"runAsUser": 1000, "runAsGroup": 1000},
                                "volumeMounts": [
                                    {"mountPath": "/home/hermes/.hermes", "name": "hermes-home"},
                                ],
                                # Readiness probe: wait for gateway to bind 8642
                                "readinessProbe": {
                                    "exec": {"command": ["sh", "-c", "python3 -c \"import socket; s=socket.socket(); s.settimeout(2); r=s.connect_ex(('127.0.0.1',8642)); s.close(); exit(0 if r==0 else 1)\""]},
                                    "initialDelaySeconds": 300,
                                    "periodSeconds": 10,
                                    "failureThreshold": 30,
                                    "timeoutSeconds": 5
                                },
                            },
                            # Container 2: hermes-dashboard (monitoring on port 9119)
                            # Note: bare args only (s6-overlay ENTRYPOINT handles PATH & setup)
                            {
                                "name": "hermes-dashboard",
                                "image": "nousresearch/hermes-agent:latest",
                                "imagePullPolicy": "Always",
                                "command": ["hermes"],
                                "args": ["dashboard", "--host", "127.0.0.1"],
                                "ports": [{"containerPort": 9119, "name": "dashboard", "protocol": "TCP"}],
                                "env": [
                                    {"name": "PATH", "value": "/opt/hermes/bin:/opt/hermes/.venv/bin:/opt/data/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"},
                                    {"name": "HERMES_HOME", "value": "/home/hermes/.hermes"},
                                    {"name": "HERMES_UID", "value": "1000"},
                                    {"name": "HERMES_GID", "value": "1000"},
                                    {"name": "GATEWAY_HEALTH_URL", "value": "http://127.0.0.1:8642"},
                                    {"name": "HERMES_CONFIG", "value": "/etc/hermes-config/config.yaml"},
                                ],
                                "resources": {
                                    "limits": {"cpu": "500m", "memory": "512Mi"},
                                    "requests": {"cpu": "25m", "memory": "64Mi"}
                                },
                                "securityContext": {"runAsUser": 1000, "runAsGroup": 1000},
                                "volumeMounts": [
                                    {"mountPath": "/home/hermes/.hermes", "name": "hermes-home"},
                                    {"mountPath": "/etc/hermes-config", "name": "hermes-config", "readOnly": True},
                                ],
                                "depends_on": ["hermes-agent"],
                                "livenessProbe": {
                                    "exec": {"command": ["sh", "-c", "python3 -c \"import socket; s=socket.socket(); s.settimeout(2); r=s.connect_ex(('127.0.0.1',9119)); s.close(); exit(0 if r==0 else 1)\""]},
                                    "initialDelaySeconds": 60,
                                    "periodSeconds": 30,
                                    "failureThreshold": 3,
                                    "timeoutSeconds": 10
                                },
                                "readinessProbe": {
                                    "exec": {"command": ["sh", "-c", "python3 -c \"import socket; s=socket.socket(); s.settimeout(2); r=s.connect_ex(('127.0.0.1',9119)); s.close(); exit(0 if r==0 else 1)\""]},
                                    "initialDelaySeconds": 45,
                                    "periodSeconds": 15,
                                    "failureThreshold": 3,
                                    "timeoutSeconds": 10,
                                    "successThreshold": 1
                                }
                            },
                            # Container 3: hermes-webui (chat interface on port 8787)
                            {
                                "name": "hermes-webui",
                                "image": "ghcr.io/nesquena/hermes-webui:latest",
                                "imagePullPolicy": "Always",
                                "ports": [{"containerPort": 8787, "name": "webui", "protocol": "TCP"}],
                                "env": [
                                    {"name": "HERMES_WEBUI_HOST", "value": "0.0.0.0"},
                                    {"name": "HERMES_WEBUI_PORT", "value": "8787"},
                                    {"name": "HERMES_WEBUI_STATE_DIR", "value": "/home/hermeswebui/.hermes/webui"},
                                    {"name": "HERMES_API_URL", "value": "http://127.0.0.1:8642"},
                                    {"name": "HERMES_HOME", "value": "/home/hermeswebui/.hermes"},
                                    {"name": "WANTED_UID", "value": "1000"},
                                    {"name": "WANTED_GID", "value": "1000"},
                                    {"name": "HERMES_CONFIG", "value": "/etc/hermes-config/config.yaml"},
                                    # Make hermes-agent modules importable (equivalent to pip install -e .)
                                    {"name": "PYTHONPATH", "value": "/home/hermeswebui/.hermes/hermes-agent"},
                                    # Bypass setup.py build guard — must match docker-compose behaviour
                                    {"name": "HERMES_NIX_BUILD", "value": "1"},
                                ],
                                "resources": {
                                    "limits": {"cpu": "500m", "memory": "2Gi"},
                                    "requests": {"cpu": "25m", "memory": "128Mi"}
                                },
                                "securityContext": {"runAsUser": 0, "runAsGroup": 0, "fsGroup": 0},
                                "volumeMounts": [
                                    {"mountPath": "/home/hermeswebui/.hermes", "name": "hermes-home"},
                                    {"mountPath": "/workspace", "name": "workspace-data"},
                                    {"mountPath": "/etc/hermes-config", "name": "hermes-config", "readOnly": True},
                                    {"mountPath": "/home/hermeswebui/.hermes/hermes-agent", "name": "hermes-agent-src",
                                     "subPath": "hermes-agent"}
                                ],
                                "livenessProbe": {
                                    "httpGet": {"path": "/", "port": 8787},
                                    "initialDelaySeconds": 60,
                                    "periodSeconds": 30,
                                    "failureThreshold": 3,
                                    "timeoutSeconds": 10
                                },
                                "readinessProbe": {
                                    "httpGet": {"path": "/", "port": 8787},
                                    "initialDelaySeconds": 30,
                                    "periodSeconds": 15,
                                    "failureThreshold": 3,
                                    "timeoutSeconds": 10,
                                    "successThreshold": 1
                                }
                            }
                        ],
                        # --- Volumes ---
                        "volumes": [
                            {"name": "hermes-home", "persistentVolumeClaim": {"claimName": f"{name}-home"}},
                            {"name": "workspace-data", "persistentVolumeClaim": {"claimName": f"{name}-workspace"}},
                            {"name": "hermes-config", "configMap": {"name": f"{name}-config"}},
                            {"name": "hermes-agent-src", "persistentVolumeClaim": {"claimName": f"{name}-home"}}
                        ]
                    }
                }
            }
        }
        k8s_post("deployments", deployment_body)

        # 4. Service — exposes webui port 8787
        k8s_post("services", {
            "apiVersion": "v1", "kind": "Service",
            "metadata": {"name": f"{name}-svc", "namespace": NAMESPACE, "labels": {"app": "agent-instance"}},
            "spec": {"ports": [{"port": 80, "targetPort": 8787, "name": "webui"}],
                     "selector": {"app": "agent-instance", "agent-instance": subdomain}}
        })

        # 5. Ingress — TLS + cert-manager → webui (dashboard on 127.0.0.1 only)
        k8s_post("ingresses", {
            "apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
            "metadata": {"name": f"{name}-ingress", "namespace": NAMESPACE,
                         "annotations": {"cert-manager.io/cluster-issuer": "letsencrypt-prod",
                                         "nginx.ingress.kubernetes.io/ssl-redirect": "true"}},
            "spec": {
                "ingressClassName": "public",
                "tls": [{"hosts": [domain], "secretName": f"{name}-tls"}],
                "rules": [{"host": domain, "http": {"paths": [{"path": "/", "pathType": "Prefix",
                        "backend": {"service": {"name": f"{name}-svc", "port": {"number": 80}}}}]}}]
            }
        })

        return {"success": True, "name": name, "subdomain": subdomain, "hash": hash8,
                "url": f"https://{domain}",
                "urls": {
                    "webui": f"https://{domain}",
                    "gateway": f"https://{name}-gw.{subdomain}.ailab.infocepo.com"
                }}
    except Exception as e:
        return {"error": str(e)}

@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(CONTENT)

@app.get("/api/instances")
def api_instances():
    return JSONResponse(list_instances())

@app.post("/api/deploy")
def api_deploy(req: DeployRequest):
    try:
        return JSONResponse(deploy_instance(req.subdomain))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

@app.get("/health")
def health():
    return {"status": "ok"}

CONTENT = """<!DOCTYPE html>
<html lang="fr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Agents SaaS Dashboard</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #f5f5f5; color: #333; }
        .container { max-width: 800px; margin: 0 auto; padding: 2rem; }
        h1 { font-size: 2rem; margin-bottom: 1rem; color: #1a73e8; }
        .card { background: white; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); padding: 2rem; margin-bottom: 1rem; }
        .form-group { margin-bottom: 1rem; }
        label { display: block; margin-bottom: 0.5rem; font-weight: 500; }
        input[type="text"] { width: 100%; padding: 0.75rem; border: 1px solid #ddd; border-radius: 4px; font-size: 1rem; }
        input:focus { outline: none; border-color: #1a73e8; box-shadow: 0 0 0 2px rgba(26,115,232,0.2); }
        button { background: #1a73e8; color: white; padding: 0.75rem 1.5rem; border: none; border-radius: 4px; font-size: 1rem; cursor: pointer; }
        button:hover { background: #1557b0; }
        button:disabled { background: #ccc; cursor: not-allowed; }
        .result { margin-top: 1rem; padding: 1rem; border-radius: 4px; }
        .success { background: #d4edda; color: #155724; border: 1px solid #c3e6cb; }
        .error { background: #f8d7da; color: #721c24; border: 1px solid #f5c6cb; }
        .instances { margin-top: 2rem; }
        .instances h2 { margin-bottom: 1rem; }
        .instance-item { background: #f8f9fa; padding: 1rem; border-radius: 4px; margin-bottom: 0.5rem; display: flex; justify-content: space-between; align-items: center; }
        .instance-item a { color: #1a73e8; text-decoration: none; }
        .instance-item a:hover { text-decoration: underline; }
    </style>
</head>
<body>
    <div class="container">
        <h1>🚀 Agents SaaS Dashboard</h1>
        <div class="card">
            <h2>Déployer une nouvelle instance</h2>
            <form id="deploy-form">
                <div class="form-group">
                    <label for="subdomain">Sous-domaine :</label>
                    <input type="text" id="subdomain" name="subdomain" placeholder="ex: mon-projet" required>
                </div>
                <button type="submit" id="deploy-btn">Déployer</button>
            </form>
            <div id="result"></div>
        </div>
        <div class="instances">
            <h2>Instances existantes</h2>
            <div id="instances-list">Chargement...</div>
        </div>
    </div>
    <script>
        async function deploy(e) {
            e.preventDefault();
            const subdomain = document.getElementById('subdomain').value;
            const btn = document.getElementById('deploy-btn');
            const result = document.getElementById('result');
            btn.disabled = true;
            btn.textContent = 'Déploiement...';
            try {
                const resp = await fetch('/api/deploy', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ subdomain })
                });
                const data = await resp.json();
                if (data.success) {
                    result.innerHTML = '<div class="result success">✅ Déployé !<br><a href="' + data.url + '" target="_blank">' + data.url + '</a></div>';
                    document.getElementById('subdomain').value = '';
                    loadInstances();
                } else {
                    result.innerHTML = '<div class="result error">❌ ' + (data.error || 'Erreur') + '</div>';
                }
            } catch (err) {
                result.innerHTML = '<div class="result error">❌ ' + err.message + '</div>';
            } finally {
                btn.disabled = false;
                btn.textContent = 'Déployer';
            }
        }
        async function loadInstances() {
            const list = document.getElementById('instances-list');
            try {
                const resp = await fetch('/api/instances');
                const instances = await resp.json();
                if (instances.length === 0) {
                    list.innerHTML = '<p>Aucune instance.</p>';
                    return;
                }
                list.innerHTML = instances.map(i =>
                    '<div class="instance-item"><strong>' + i.subdomain + '</strong> → <a href="' + i.url + '" target="_blank">' + i.url + '</a></div>'
                ).join('');
            } catch (err) {
                list.innerHTML = '<p>Erreur : ' + err.message + '</p>';
            }
        }
        document.getElementById('deploy-form').addEventListener('submit', deploy);
        loadInstances();
    </script>
</body>
</html>"""

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=8000, workers=1)
