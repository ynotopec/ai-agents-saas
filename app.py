#!/usr/bin/env python3
"""Simple FastAPI server for agents-saas dashboard. Uses K8s REST API directly."""
import os
import json
import re
import secrets
from threading import BoundedSemaphore
from urllib.error import HTTPError
from urllib.parse import urlsplit
from contextlib import asynccontextmanager
from datetime import datetime
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, SecretStr
from hermes_runtime import (WEBAPP_PASSWORD, check_webapp_image, enable_webapp,
                            render_deployment, runtime_settings, webapp_routes)

class DeployRequest(BaseModel):
    subdomain: str
    password: SecretStr | None = None
    password_confirmation: SecretStr | None = None

class ChangePasswordRequest(BaseModel):
    subdomain: str
    new_password: str

@asynccontextmanager
async def lifespan(app):
    if not DEPLOY_TOKEN.strip():
        raise RuntimeError("DEPLOY_TOKEN is required")
    yield


app = FastAPI(title="Agent SaaS Dashboard", lifespan=lifespan)
browser_auth = HTTPBasic(auto_error=False)
NAMESPACE = "demo1"
SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"

# Env vars for configurable LLM settings (defaults from local config)
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://api-llm-custom.ailab.infocepo.com/v1")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "infocepo-alias")
LLM_MODEL = os.environ.get("LLM_MODEL", "ai-thinking")
DEPLOY_TOKEN = os.environ.get("DEPLOY_TOKEN", "")
HERMES_WEBUI_PASSWORD = os.environ.get("HERMES_WEBUI_PASSWORD", "")
SUBDOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

def require_deploy_token(request: Request, x_deploy_token: str | None = Header(default=None),
                         credentials: HTTPBasicCredentials | None = Depends(browser_auth)) -> None:
    token = x_deploy_token
    if not token and credentials and credentials.username == "admin":
        if request.method != "GET" and request.headers.get("X-Dashboard-Request") != "1":
            raise HTTPException(status_code=403, detail="Missing dashboard request header")
        token = credentials.password
    if not DEPLOY_TOKEN.strip() or not token or not secrets.compare_digest(token.encode(), DEPLOY_TOKEN.encode()):
        raise HTTPException(status_code=401, detail="Dashboard authentication required",
                            headers={"WWW-Authenticate": 'Basic realm="Agents SaaS"'})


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
    except OSError:
        return None

def _api_base(resource_type):
    api_map = {
        "deployments": "apps/v1",
        "ingresses": "networking.k8s.io/v1",
        "certificates": "cert-manager.io/v1",
    }
    version = api_map.get(resource_type.split("/", 1)[0], "v1")
    if version == "v1":
        return "https://kubernetes.default.svc/api/v1"
    parts = version.split("/")
    group = parts[0]
    ver = parts[1]
    return f"https://kubernetes.default.svc/apis/{group}/{ver}"

def k8s_get(resource, label_selector=None):
    import urllib.request
    try:
        token = get_token()
        if not token:
            raise RuntimeError("Kubernetes service account token is unavailable")
        base = _api_base(resource)
        url = f"{base}/namespaces/{NAMESPACE}/{resource}"
        if label_selector:
            url += f"?labelSelector={label_selector}"
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, cafile=CA_PATH) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        raise RuntimeError(f"Cannot read {resource}") from exc

def k8s_post(resource_type, body):
    import urllib.request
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
    except HTTPError as exc:
        if resource_type == "configmaps" and exc.code == 409:
            raise HTTPException(status_code=409, detail="Subdomain already reserved") from exc
        raise RuntimeError(f"Failed to create {resource_type}: {exc}") from exc
    except Exception as e:
        raise RuntimeError(f"Failed to create {resource_type}: {e}") from e


def k8s_patch(resource_type, name, body):
    """Patch an existing K8s resource."""
    import urllib.request
    try:
        token = get_token()
        if not token:
            raise RuntimeError("Kubernetes service account token is unavailable")
        data = json.dumps(body).encode()
        base = _api_base(resource_type)
        url = f"{base}/namespaces/{NAMESPACE}/{resource_type}/{name}"
        # Use merge-patch for deployments (strategic merge doesn't work via REST API for simple patches)
        content_type = "application/merge-patch+json"
        req = urllib.request.Request(url, data=data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
            method="PATCH")
        with urllib.request.urlopen(req, cafile=CA_PATH) as resp:
            return json.loads(resp.read())
    except Exception as e:
        raise RuntimeError(f"Failed to patch {resource_type}/{name}: {e}") from e

def list_instances():
    res = k8s_get("pods", label_selector="app=agent-instance")
    # Deduplicate by agent-instance subdomain label: keep at most one pod
    # per subdomain, preferring Running pods over other phases.
    best: dict[str, dict] = {}
    for pod in res.get("items", []):
        labels = pod.get("metadata", {}).get("labels", {})
        if labels.get("app") != "agent-instance":
            continue
        name = pod["metadata"]["name"]
        name_parts = name.replace("agent-", "").split("-", 1)
        subdomain = labels.get("agent-instance") or (name_parts[1] if len(name_parts) > 1 else name)
        status = pod.get("status", {}).get("phase", "Unknown")
        entry = {
            "name": name,
            "subdomain": subdomain,
            "url": f"https://{subdomain}.ailab.infocepo.com",
            "status": status
        }
        if labels.get('hermes-webapp') == 'enabled' and any(
            condition.get('type') == 'Ready' and condition.get('status') == 'True'
            for condition in pod.get('status', {}).get('conditions', [])
        ):
            entry['webapp_url'] = entry['url'] + '/app/'
        # Prefer Running over any other phase
        if subdomain not in best or status == "Running":
            best[subdomain] = entry
    return list(best.values())

def build_config() -> str:
    """Generate hermes config.yaml from env vars or defaults."""
    nothink_api_key = os.environ.get("NOTHINK_API_KEY", "")
    nothink_api_url = os.environ.get("NOTHINK_API_URL", "https://api-llm-custom.ailab.infocepo.com/v1")
    toolsets = os.environ.get("HERMES_TOOLSETS", "hermes-cli")
    model = os.environ.get("LLM_MODEL", LLM_MODEL)
    provider = os.environ.get("LLM_PROVIDER", LLM_PROVIDER)
    base_url = os.environ.get("LLM_BASE_URL", LLM_BASE_URL)
    api_key = os.environ.get("LLM_API_KEY", LLM_API_KEY)
    context_length = os.environ.get("LLM_CONTEXT_LENGTH", "262144")
    return (
        f"model:\n"
        f"  default: {model}\n"
        f"  provider: {provider}\n"
        f"  context_length: {context_length}\n"
        f"  base_url: {base_url}\n"
        f"  api_key: {json.dumps(api_key)}\n"
        f"providers:\n"
        f"  ai-nothink:\n"
        f"    name: ai-nothink\n"
        f"    type: openai\n"
        f"    api_url: {nothink_api_url}\n"
        f"    api_key: {json.dumps(nothink_api_key)}\n"
        f"fallback_providers: []\n"
        f"custom_providers:\n"
        f"  - name: {provider}\n"
        f"    base_url: {base_url}\n"
        f"    api_key: {json.dumps(api_key)}\n"
        f"    model: {model}\n"
        f"toolsets:\n"
        f"  - {toolsets}\n"
        f"web:\n"
        f"  search_backend: ddgs\n"
        f"  extract_backend: trafilatura\n"
    )

def deploy_instance(subdomain: str, password: str | None = None,
                    password_confirmation: str | None = None) -> dict:
    subdomain = validate_subdomain(subdomain)
    # A custom password, entered twice, is mandatory for every new instance.
    if not password:
        raise ValueError("Un mot de passe est obligatoire pour déployer une instance")
    if len(password) < 4:
        raise ValueError("Le mot de passe doit contenir au moins 4 caractères")
    if not password_confirmation:
        raise ValueError("Confirmez le mot de passe")
    if password != password_confirmation:
        raise ValueError("Les mots de passe ne correspondent pas")
    hash8 = os.urandom(4).hex()  # 32-bit random, 8 hex chars
    name = f"agent-{hash8}-{subdomain}"
    domain = f"{subdomain}.ailab.infocepo.com"

    try:
        images = runtime_settings()
        webapp = os.environ.get("HERMES_WEBAPP_ENABLED", "").lower() == "true"
        if webapp:
            check_webapp_image(images[0])
            if password.strip() != password:
                raise HTTPException(status_code=400, detail="Retirez les espaces en début et fin du mot de passe WebApp")
        if len(subdomain) > 44 or subdomain.endswith("-api") or subdomain == "agents-saas":
            raise HTTPException(status_code=400, detail="Reserved or oversized subdomain")
        # Older instances predate reservations, including scaled-to-zero deployments.
        if k8s_get("deployments", label_selector=f"agent-instance={subdomain}")["items"]:
            raise HTTPException(status_code=409, detail="Subdomain already deployed")
        hosts = {domain, f"{subdomain}-api.ailab.infocepo.com"}
        if any(rule.get("host") in hosts for ing in k8s_get("ingresses")["items"]
               for rule in ing.get("spec", {}).get("rules", [])):
            raise HTTPException(status_code=409, detail="Ingress host already assigned")
        k8s_post("configmaps", {"apiVersion": "v1", "kind": "ConfigMap",
                 "metadata": {"name": f"agent-domain-{subdomain}", "namespace": NAMESPACE},
                 "data": {"owner": name}})
        k8s_post("secrets", {
            "apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": f"{name}-runtime-secrets", "namespace": NAMESPACE},
            "type": "Opaque",
            "stringData": {"password": password, "API_SERVER_KEY": secrets.token_urlsafe(32)},
        })
        config = build_config()

        # Data PVC: 20Gi, Workspace PVC: 5Gi
        pvc_specs = [
            (f"{name}-data", "20Gi"),
            (f"{name}-workspace", "5Gi"),
        ]
        for pvc_name, storage in pvc_specs:
            k8s_post("persistentvolumeclaims", {
                "apiVersion": "v1", "kind": "PersistentVolumeClaim",
                "metadata": {"name": pvc_name, "namespace": NAMESPACE, "labels": {"app": "agent-instance"}},
                "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "microk8s-hostpath",
                         "resources": {"requests": {"storage": storage}}}
            })

        k8s_post("secrets", {
            "apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": f"{name}-config", "namespace": NAMESPACE, "labels": {"app": "agent-instance"}},
            "stringData": {"config.yaml": config, "LLM_API_KEY": LLM_API_KEY}
        })

        deployment_body = render_deployment(
            name, NAMESPACE, subdomain, hash8, images=images, secret_name=f"{name}-runtime-secrets",
            llm_env={"LLM_BASE_URL": LLM_BASE_URL,
                     "LLM_PROVIDER": LLM_PROVIDER, "LLM_MODEL": LLM_MODEL},
        )["items"][0]
        if webapp:
            enable_webapp(deployment_body["spec"]["template"], domain)
        k8s_post("deployments", deployment_body)

        k8s_post("services", {
            "apiVersion": "v1", "kind": "Service",
            "metadata": {"name": f"{name}-svc", "namespace": NAMESPACE, "labels": {"app": "agent-instance"}},
            "spec": {"ports": [{"name": "webui", "port": 80, "targetPort": 8787},
                               {"name": "gateway", "port": 8642, "targetPort": 8642}],
                     "selector": {"app": "agent-instance", "agent-instance": subdomain, "agent-hash": hash8}}
        })

        if os.environ.get("EXPOSE_GATEWAY_INGRESS", "").lower() == "true":
            # Gateway ingress for port 8642 (API gateway)
            api_domain = f"{subdomain}-api.ailab.infocepo.com"
            k8s_post("ingresses", {
                "apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
                "metadata": {"name": f"{name}-gateway-ingress", "namespace": NAMESPACE,
                             "annotations": {"cert-manager.io/cluster-issuer": "letsencrypt-prod",
                                             "nginx.ingress.kubernetes.io/ssl-redirect": "true"}},
                "spec": {
                    "ingressClassName": "public",
                    "tls": [{"hosts": [api_domain], "secretName": f"{name}-gateway-tls"}],
                    "rules": [{"host": api_domain, "http": {
                        "paths": [{"path": "/", "pathType": "Prefix",
                                  "backend": {"service": {"name": f"{name}-svc", "port": {"number": 8642}}}}]
                    }}]
                }
            })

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

        result = {"success": True, "name": name, "subdomain": subdomain, "hash": hash8,
                  "url": f"https://{domain}"}
        if webapp:
            service, ingress = webapp_routes(deployment_body, domain)
            k8s_post("services", service)
            k8s_post("ingresses", ingress)
            result["webapp_url"] = f"https://{domain}/app/"
        return result
    except HTTPException:
        raise
    except Exception as e:
        return {"error": str(e)}

@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(CONTENT)

@app.get("/api/instances")
def api_instances(_: None = Depends(require_deploy_token)):
    return JSONResponse(list_instances())

@app.post("/api/deploy")
def api_deploy(req: DeployRequest):
    try:
        result = deploy_instance(req.subdomain,
                                 req.password.get_secret_value() if req.password else None,
                                 req.password_confirmation.get_secret_value() if req.password_confirmation else None)
        if "error" in result:
            raise HTTPException(status_code=502, detail=result["error"])
        return JSONResponse(result)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise

def change_password(subdomain: str, new_password: str) -> dict:
    """Rotate a Secret-backed WebUI password using upstream native hashing."""
    if not new_password or len(new_password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters")

    subdomain = validate_subdomain(subdomain)

    deployments = k8s_get("deployments", label_selector=f"app=agent-instance,agent-instance={subdomain}")["items"]
    if not deployments:
        raise HTTPException(status_code=404, detail="Unknown instance")
    if len(deployments) != 1:
        raise HTTPException(status_code=409, detail="Ambiguous instance")
    deployment = deployments[0]
    deployment_name = deployment["metadata"]["name"]
    containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    webui = next((c for c in containers if c.get("name") == "hermes-webui"), None)
    if webui is None:
        raise HTTPException(status_code=502, detail="Cannot find WebUI deployment")
    app_passwords = [e for c in containers if c["name"] == "hermes-agent"
                     for e in c.get("env", []) if e["name"] == WEBAPP_PASSWORD]
    if app_passwords and new_password.strip() != new_password:
        raise HTTPException(status_code=400, detail="WebApp requires a password without surrounding whitespace")
    secret_name = f"{deployment_name}-password-{secrets.token_hex(4)}"
    k8s_post("secrets", {
        "apiVersion": "v1", "kind": "Secret",
        "metadata": {"name": secret_name, "namespace": NAMESPACE},
        "type": "Opaque", "stringData": {"password": new_password},
    })
    webui["env"] = [e for e in webui.get("env", []) if e["name"] != "HERMES_WEBUI_PASSWORD"] + [
        {"name": "HERMES_WEBUI_PASSWORD", "valueFrom":
         {"secretKeyRef": {"name": secret_name, "key": "password"}}}]
    for item in app_passwords:
        item.clear()
        item.update(name=WEBAPP_PASSWORD, valueFrom={"secretKeyRef": {"name": secret_name, "key": "password"}})
    rollout_body = {"spec": {"template": {"spec": {"containers": containers},
                    "metadata": {"annotations": {"password-changed-at": datetime.now().isoformat()}}}}}
    version = deployment.get("metadata", {}).get("resourceVersion")
    if version:
        rollout_body["metadata"] = {"resourceVersion": version}
    k8s_patch("deployments", deployment_name, rollout_body)

    return {"success": True, "subdomain": subdomain}


@app.post("/api/change-password")
def api_change_password(req: ChangePasswordRequest, _: None = Depends(require_deploy_token)):
    try:
        return JSONResponse(change_password(req.subdomain, req.new_password))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


class WebExtractRequest(BaseModel):
    urls: list[str] = Field(max_length=8)


@app.get("/health")
def health():
    return {"status": "ok"}


extract_slots = BoundedSemaphore(2)
MAX_PAGE_BYTES = 1024 * 1024


@app.post("/api/web-extract")
def api_web_extract(req: WebExtractRequest, _: None = Depends(require_deploy_token)):
    import httpx
    import trafilatura

    proxy = os.environ.get("WEB_EXTRACT_PROXY")
    if not proxy:
        raise HTTPException(status_code=503, detail="Extraction requires a filtering egress proxy")
    for url in req.urls:
        try:
            parts = urlsplit(url)
            valid = (len(url) <= 2048 and parts.scheme == "https" and parts.hostname
                     and not parts.username and not parts.password and parts.port in (None, 443))
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(status_code=400, detail="Expected HTTPS URLs on port 443")
    if not extract_slots.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="Extractor busy")
    try:
        with httpx.Client(proxy=proxy, timeout=10, trust_env=False, follow_redirects=False,
                          headers={"Accept-Encoding": "identity"}) as client:
            return extract_pages(client, req.urls, trafilatura.extract)
    finally:
        extract_slots.release()


def extract_pages(client, urls, extract):
    import httpx
    from time import monotonic

    results = []
    deadline = monotonic() + 30
    for url in urls:
        content = None
        extractor = "trafilatura-inline"
        try:
            if monotonic() < deadline:
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    if resp.headers.get("Content-Encoding", "identity").lower() == "identity":
                        page = bytearray()
                        for chunk in resp.iter_raw():
                            if len(page) + len(chunk) > MAX_PAGE_BYTES or monotonic() >= deadline:
                                break
                            page.extend(chunk)
                        else:
                            content = extract(bytes(page), url=url, include_comments=False,
                                              favor_precision=True, output_format="markdown")
        except (httpx.HTTPError, ValueError):
            pass

        if content and len(content.strip()) > 10:
            results.append({
                "url": url,
                "title": "",
                "content": content.strip(),
                "error": None,
                "metadata": {"extractor": extractor or "unknown", "format": "markdown"},
            })
        else:
            results.append({
                "url": url,
                "title": "",
                "content": "",
                "error": "No extractable content found",
                "metadata": {},
            })
    return {"results": results}

CONTENT = """<!DOCTYPE html>
<html lang="fr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Hermes · Console des agents</title>
    <style>
        :root { --ink:#14273d; --soft:#53667a; --line:#d7dfe4; --teal:#08675f; --paper:#f6f7f5; }
        * { box-sizing:border-box }
        [hidden] { display:none !important }
        body { margin:0; font:1rem/1.5 system-ui,sans-serif; color:var(--ink); background:var(--paper) }
        h1,h2,p { margin:0 }
        h1,h2,.brand { letter-spacing:-.045em; line-height:1.13 }
        h1 { font-size:clamp(2rem,4vw,3.55rem); font-weight:620; max-width:9em }
        h2 { font-size:1.8rem; font-weight:650 }
        a { color:var(--teal); text-underline-offset:4px }
        button,a,input { font:inherit; transition:background .18s, border-color .18s }
        button,a { touch-action:manipulation }
        button,.action { cursor:pointer; padding:0 18px; min-height:46px; border:1px solid transparent; border-radius:12px; background:var(--ink); color:white; display:inline-flex; align-items:center; justify-content:center; gap:10px; text-decoration:none; font-size:.91rem; font-weight:600 }
        button:hover,.action:hover { background:#294967 }
        button:disabled { opacity:.65; cursor:wait }
        :focus-visible { outline:3px solid #ca551f; outline-offset:3px }
        .wrap { width:min(1136px,92%); margin:auto }
        header,.brand,nav,.row,.tools,.filters,li,.identity { display:flex; align-items:center; gap:12px }
        header,li,.tools { justify-content:space-between }
        header { padding:24px 0; border-bottom:1px solid var(--line) }
        .brand { font-size:1.45rem; font-weight:730; text-decoration:none; color:inherit; gap:9px }
        .brand span { color:var(--soft); font-weight:450 }
        nav a,nav button,.quiet { border:1px solid var(--line); background:white; color:var(--ink); font-size:.875rem; font-weight:600; text-decoration:none; padding:0 16px; border-radius:12px; min-height:42px; display:inline-flex; align-items:center; gap:10px }
        nav a:hover,nav button:hover,.quiet:hover,.eye:hover,.filters button:hover { background:#e8eeed }
        main { margin:clamp(26px,6vh,80px) 0; display:grid; grid-template-columns:1.05fr 1fr; background:white; border:1px solid #dee4e6; border-radius:28px; box-shadow:0 22px 65px -32px #22395738; overflow:hidden }
        .scene { position:relative; isolation:isolate; display:flex; flex-direction:column; padding:clamp(32px,4vw,60px); min-height:610px; color:white; background:#0d243d }
        .scene>svg { position:absolute; inset:auto 0 0; width:100%; height:100%; z-index:-1 }
        .eyebrow { font-size:.73rem; font-weight:700; letter-spacing:.16em; text-transform:uppercase; display:flex; gap:10px; align-items:center; margin-bottom:22px; color:#ffe2bc }
        .eyebrow::before { content:''; width:21px; height:2px; background:#ffb178 }
        .panel { padding:clamp(30px,4vw,64px); align-self:center; min-width:0 }
        .panel p,#feedback,small,.muted { color:var(--soft); font-size:.92rem }
        .panel p { margin:10px 0 26px }
        label { display:block; font-size:.88rem; font-weight:600; margin-bottom:7px }
        input { border:1px solid #bdcbd3; border-radius:11px; color:inherit; background:white; min-width:0; width:100%; padding:0 14px; height:48px }
        input::placeholder { color:#65778a }
        input:focus { border-color:var(--teal) }
        .form-group { margin:0 0 18px }
        .password-row,.search { position:relative }
        .password-row input { padding-right:52px }
        .eye { position:absolute; right:3px; top:3px; background:transparent; color:var(--soft); min-height:42px; width:42px; padding:0; border-radius:8px }
        .eye[aria-pressed=true] { background:#dcefea; color:var(--teal) }
        small { font-size:.8rem; display:block; margin-top:5px; overflow-wrap:anywhere }
        button[type=submit] { width:100%; min-height:51px; margin-top:8px; background:var(--teal); font-size:1rem }
        button[type=submit]:hover { background:#064d46 }
        .switch { display:block; text-align:center; font-size:.88rem; font-weight:550; margin-top:20px }
        [role=alert]:not(:empty),#result:not(:empty) { background:#fff1e9; color:#902e16; border-radius:10px; padding:14px; margin-top:18px; overflow-wrap:anywhere; font-size:.9rem }
        #result.success { background:#e6f5ee; color:#155f50 }
        #result a { display:block; margin-top:5px }
        .dashboard { display:block }
        .dashboard .scene { min-height:0; padding:40px 5%; background:linear-gradient(90deg,#0d243d,#11304a); overflow:hidden }
        .dashboard .scene>svg { width:55%; left:auto; mask-image:linear-gradient(90deg,transparent,#000 38%) }
        .dashboard h1 { font-size:clamp(2rem,4vw,3rem) }
        #inventory { padding:28px 5% }
        .tools,.filters { flex-wrap:wrap }
        .search { flex:1; min-width:min(100%,240px); max-width:440px }
        .search svg { position:absolute; top:14px; left:14px; color:var(--soft) }
        .search input { padding-left:44px }
        .filters { gap:6px; margin:22px 0 }
        .filters button { background:transparent; color:var(--soft); padding:0 14px; min-height:40px; border-radius:30px }
        .filters button[aria-pressed=true] { color:white; background:var(--ink) }
        ul { list-style:none; margin:12px 0 0; padding:0 }
        li { border-top:1px solid var(--line); padding:19px 0; flex-wrap:wrap }
        .identity { flex:1; min-width:min(290px,100%); overflow-wrap:anywhere }
        .avatar { display:grid; place-items:center; color:var(--teal); background:#e4f2ee; border-radius:13px; width:44px; height:44px; font-size:.9rem; font-weight:700; flex:none }
        li:nth-child(3n+2) .avatar { background:#ffefdb; color:#903f1e }
        li:nth-child(3n) .avatar { background:#eaeafa; color:#454383 }
        .status { font-size:.8rem; font-weight:600; margin-right:12px; color:#845118 }
        .status::before { content:''; display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:7px; background:currentColor }
        .Running { color:#087461 } .Failed { color:#b43220 }
        @media(max-width:850px) {
            main { grid-template-columns:1fr; margin:20px 0; border-radius:20px }
            .scene,.dashboard .scene { min-height:205px; padding:28px; overflow:hidden }
            .scene>svg,.dashboard .scene>svg { width:70%; left:auto; mask-image:linear-gradient(90deg,transparent,#000 45%) }
            h1,.dashboard h1 { max-width:55%; font-size:clamp(1.7rem,5vw,2.4rem) }
            .panel,#inventory { padding:28px 5% }
            .eyebrow { margin-bottom:13px; font-size:.65rem }
            header { padding:16px 0 }
            .brand span { display:none }
        }
        @media(max-width:560px) {
            .scene,.dashboard .scene { padding:22px; min-height:180px }
            .brand { font-size:1.1rem; gap:5px }
            nav { gap:6px } nav a,nav button { padding:0 9px; font-size:.8rem }
            nav svg { display:none }
            h2 { font-size:1.55rem }
            .filters button { padding:0 9px; font-size:.81rem }
            .identity { min-width:100% }
            .tools>* { max-width:none; flex:auto }
            .row { flex-wrap:wrap }
        }
        @media(min-width:561px) {
            .dashboard .scene>svg { height:auto; bottom:50%; transform:translateY(35%) }
        }
        @media(min-width:561px) and (max-width:850px) {
            .scene>svg { height:auto; bottom:50%; transform:translateY(35%) }
        }
        @media(max-width:410px) {
            header:has(#exit:not([hidden])) .brand { font-size:0; gap:0 }
            nav a,nav button { padding:0 7px; font-size:.77rem }
        }
        @media(prefers-reduced-motion:no-preference) {
            .orbit { animation:drift 24s linear infinite }
            @keyframes drift { to { stroke-dashoffset:-120 } }
        }
        @media(prefers-reduced-motion:reduce) { * { transition:none } }
    </style>
</head>
<body>
<div class="wrap">
    <header>
        <a class="brand" href="#nouveau" aria-label="Hermes · Créer un agent">
            <svg width="36" height="36" viewBox="0 0 40 40" aria-hidden="true"><rect width="40" height="40" rx="13" fill="#14273d"/><path fill="#ffbc80" d="M7 29 18 9h6L13 29zM18 29l8-15 6 15z"/></svg>
            Hermes <span>/ Agents</span>
        </a>
        <nav aria-label="Espace personnel">
            <a href="#connexion" id="access">Connexion</a>
            <a href="#nouveau" id="create" hidden>Créer un agent</a>
            <a href="#agents" id="manage" hidden>Mes agents</a>
            <button id="exit" hidden>Déconnexion</button>
        </nav>
    </header>
    <main>
        <div class="scene">
            <div class="eyebrow">Console Hermes</div>
            <h1 tabindex="-1">Votre agent, à votre adresse.</h1>
            <svg viewBox="0 0 560 640" preserveAspectRatio="xMidYMax slice" aria-hidden="true">
                <defs>
                    <linearGradient id="sky" x2="0" y2="1"><stop stop-color="#0d243d"/><stop offset=".4" stop-color="#164462"/><stop offset=".64" stop-color="#71999c"/><stop offset=".74" stop-color="#ffc795"/></linearGradient>
                    <linearGradient id="sun" x2="0" y2="1"><stop stop-color="#fff5c7"/><stop offset="1" stop-color="#ff8347"/></linearGradient>
                    <radialGradient id="halo"><stop stop-color="#ffc07e" stop-opacity=".82"/><stop offset="1" stop-color="#ffbe76" stop-opacity="0"/></radialGradient>
                    <linearGradient id="lake" x2="0" y2="1"><stop stop-color="#f3bb91"/><stop offset=".33" stop-color="#608f98"/><stop offset="1" stop-color="#173f57"/></linearGradient>
                    <pattern id="stars" width="113" height="127" patternUnits="userSpaceOnUse"><circle cx="14" cy="12" r=".8" fill="white"/><circle cx="73" cy="89" r="1.2" fill="#ffe8be"/><circle cx="90" cy="30" r=".55" fill="white"/></pattern>
                    <path id="pine" d="M0 0 -7 18 -4 17 -11 31 -6 29 -15 44 -2 41 -2 50 2 50 2 41 15 44 6 29 11 31 4 17 7 18Z"/>
                </defs>
                <rect width="560" height="640" fill="url(#sky)"/>
                <rect width="560" height="420" fill="url(#stars)" opacity=".55"/>
                <circle cx="355" cy="401" r="203" fill="url(#halo)"/>
                <g stroke="#ffebc5" opacity=".6" fill="none">
                    <circle cx="355" cy="401" r="116" stroke-width=".65"/>
                    <circle class="orbit" cx="355" cy="401" r="152" stroke-dasharray="1 5"/>
                    <ellipse cx="355" cy="401" rx="298" ry="74" transform="rotate(-22 355 401)" stroke-width=".8"/>
                </g>
                <circle cx="355" cy="401" r="86" fill="url(#sun)"/>
                <g fill="#fff1cc"><circle cx="355" cy="285" r="5"/><circle cx="213" cy="347" r="3"/><path d="M487 183l2 11 10 2-10 2-2 11-2-11-10-2 10-2z"/></g>
                <path fill="#b88372" d="M0 420l114-53 93 47 45-22 60 31 46-19 42 13 95-60 65-10v145H0z"/>
                <path fill="#526d80" d="M0 365l61 14 66-39 43 23 25 27 58 21 41 31 21 8 103-24 47-42 61-19 34-28v155H0z"/>
                <path fill="#29536b" d="M0 356l63 28 26-9 49 36 42 7 50 36 66 15 108-9 82-52 74-12v108H0z"/>
                <path fill="url(#lake)" d="M0 468h560v172H0z"/>
                <path fill="#ffda9d" d="M258 469h184l-103 6 77 3-112 4 81 4-75 3 48 3-90 3 100 3-45 3 29 4-62-3 15-2-86-3 66-9-33-4 45-5-27-4 65-4z"/>
                <path stroke="#ffdebb" opacity=".75" d="M248 511h76m-57 8h26m-96 6h64m54-7h34m-128 22h54m-83 13h39m50-21h32"/>
                <path fill="#17394f" d="M0 395q66 9 118 46l100 34 47 7H0zm560 12-55 19-64 39-66 16 185 5z"/>
                <g fill="#102a42"><use href="#pine" transform="translate(50 408) scale(2)"/><use href="#pine" transform="translate(91 445)"/><use href="#pine" transform="translate(502 435) scale(1.5)"/>
                <path d="M0 467l186 40-96 12 58 27 189 94H0zm560-13-61 36-121 17 65 7-103 20 220 65z"/></g>
                <g fill="#091f34"><use href="#pine" transform="translate(43 433) scale(3)"/><use href="#pine" transform="translate(112 499) scale(2)"/><use href="#pine" transform="translate(478 472) scale(2.5)"/><use href="#pine" transform="translate(525 404) scale(4)"/><path d="M0 506q146 71 215 78l109 20 236-95v131H0z"/></g>
            </svg>
        </div>
        <section class="panel" id="creation">
            <h2>Créer un agent</h2>
            <p>Choisissez son adresse et protégez son accès.</p>
            <form id="deploy-form">
                <div class="form-group">
                    <label for="subdomain">Sous-domaine</label>
                    <input type="text" id="subdomain" name="subdomain" placeholder="mon-projet" required maxlength="63"
                           pattern="[a-z0-9]+(-[a-z0-9]+)*" aria-describedby="address" autocapitalize="none" spellcheck="false">
                    <small id="address">mon-projet.ailab.infocepo.com</small>
                </div>
                <div class="form-group">
                    <label for="instance-password">Mot de passe</label>
                    <div class="password-row">
                        <input type="password" id="instance-password" autocomplete="new-password"
                               minlength="4" required aria-describedby="password-hint">
                        <button type="button" id="toggle-password" class="eye" aria-label="Afficher les mots de passe"
                                aria-pressed="false"><svg width="21" height="21" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.7" fill="none" aria-hidden="true"><path d="M2 12Q12 -3 22 12Q12 27 2 12Z"/><circle cx="12" cy="12" r="3"/></svg></button>
                    </div>
                    <small class="hint" id="password-hint">4 caractères minimum.</small>
                </div>
                <div class="form-group" id="password-confirmation-group">
                    <label for="password-confirmation">Confirmer le mot de passe</label>
                    <input type="password" id="password-confirmation" autocomplete="new-password" minlength="4" required>
                </div>
                <button type="submit" id="deploy-btn">Déployer mon agent</button>
            </form>
            <div id="result" role="status"></div>
        </section>
        <section class="panel" id="auth-panel" hidden>
            <h2>Connexion</h2>
            <p>Utilisez votre compte d’administration pour consulter les agents déployés.</p>
            <form id="login">
                <div class="form-group">
                    <label for="username">Identifiant</label>
                    <input id="username" autocomplete="username" value="admin" required>
                </div>
                <label for="secret">Mot de passe administrateur</label>
                <div class="password-row">
                    <input id="secret" type="password" autocomplete="current-password" required>
                    <button class="eye" id="reveal" type="button" aria-label="Afficher le mot de passe" aria-pressed="false"><svg width="21" height="21" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.7" fill="none" aria-hidden="true"><path d="M2 12Q12 -3 22 12Q12 27 2 12Z"/><circle cx="12" cy="12" r="3"/></svg></button>
                </div>
                <div id="login-error" role="alert"></div>
                <button type="submit" id="submit-login">Se connecter</button>
            </form>
            <a class="switch" href="#nouveau">Créer un agent sans se connecter</a>
        </section>
        <section id="inventory" aria-label="Liste des agents" hidden>
            <div class="tools">
                <div class="search">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="m15 15 7 7"/></svg>
                    <input id="query" type="search" aria-label="Rechercher un agent" placeholder="Rechercher un agent…">
                </div>
                <button class="quiet" id="refresh">Actualiser</button>
            </div>
            <div class="filters" role="group" aria-label="Filtrer par état">
                <button data-filter="all" aria-pressed="true">Tous</button>
                <button data-filter="Running" aria-pressed="false">En cours</button>
                <button data-filter="Pending" aria-pressed="false">En attente</button>
                <button data-filter="other" aria-pressed="false">Autres</button>
            </div>
            <div id="refresh-error" role="alert"></div>
            <div id="feedback" role="status"></div>
            <ul id="agent-list"></ul>
        </section>
    </main>
</div>
    <script>
        const passwordInput = document.getElementById('instance-password');
        const confirmationInput = document.getElementById('password-confirmation');
        const passwordToggle = document.getElementById('toggle-password');
        function validatePasswords() {
            confirmationInput.setCustomValidity(
                confirmationInput.value && confirmationInput.value !== passwordInput.value
                    ? 'Les mots de passe ne correspondent pas' : '');
        }
        passwordInput.addEventListener('input', validatePasswords);
        confirmationInput.addEventListener('input', validatePasswords);
        passwordToggle.addEventListener('click', () => {
            const show = passwordInput.type === 'password';
            passwordInput.type = confirmationInput.type = show ? 'text' : 'password';
            passwordToggle.setAttribute('aria-pressed', String(show));
            passwordToggle.setAttribute('aria-label', show ? 'Masquer les mots de passe' : 'Afficher les mots de passe');
        });

        async function deploy(e) {
            e.preventDefault();
            const subdomain = document.getElementById('subdomain').value;
            validatePasswords();
            if (!passwordInput.value || !confirmationInput.value) {
                (passwordInput.value ? confirmationInput : passwordInput).reportValidity();
                return;
            }
            if (passwordInput.value !== confirmationInput.value) {
                confirmationInput.setCustomValidity('Les mots de passe ne correspondent pas');
                confirmationInput.reportValidity();
                return;
            }
            const payload = { subdomain,
                password: passwordInput.value,
                password_confirmation: confirmationInput.value };
            const btn = document.getElementById('deploy-btn');
            const result = document.getElementById('result');
            result.className = '';
            result.textContent = '';
            btn.disabled = true;
            btn.textContent = 'Déploiement...';
            try {
                const resp = await fetch('/api/deploy', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const data = await resp.json();
                if (resp.status !== 200 || !data.success) {
                    result.textContent = typeof data.detail === 'string' ? data.detail :
                        'Déploiement impossible. Vérifiez les informations saisies.';
                    return;
                }
                document.getElementById('subdomain').value = '';
                passwordInput.value = confirmationInput.value = '';
                passwordInput.type = confirmationInput.type = 'password';
                passwordToggle.setAttribute('aria-pressed', 'false');
                passwordToggle.setAttribute('aria-label', 'Afficher les mots de passe');
                result.className = 'success';
                result.textContent = 'Démarrage en cours…';
                addLinks(result, data, true);
                document.dispatchEvent(new Event('deployed'));
            } catch {
                result.textContent = 'Impossible de confirmer le déploiement. Vérifiez votre connexion.';
            } finally {
                btn.disabled = false;
                btn.textContent = 'Déployer mon agent';
            }
        }

        function addLinks(container, agent, created = false) {
            function link(url, label) {
                const a = document.createElement('a');
                a.href = url;
                a.textContent = label;
                a.target = '_blank';
                a.rel = 'noopener noreferrer';
                if (!created) {
                    a.className = 'action';
                    a.setAttribute('aria-label', label + ' · ' + agent.subdomain + ' (nouvel onglet)');
                }
                container.append(a);
            }
            if (!agent.url) return;
            const base = new URL(agent.url);
            if (base.protocol !== 'https:') return;
            link(base.href, created ? base.hostname : 'Ouvrir ↗');
            if (agent.webapp_url) {
                const app = new URL(agent.webapp_url, base);
                if (app.origin === base.origin && ['/app', '/app/'].includes(app.pathname)) {
                    link(app.href, created ? 'WebApp Hermes (identifiant admin)' : 'WebApp ↗');
                }
            }
        }
        document.getElementById('deploy-form').addEventListener('submit', deploy);
    </script>
    <script type="module">
        const byId = id => document.getElementById(id);
        const filters = document.querySelectorAll('[data-filter]');
        const statuses = { Running:'En cours', Pending:'En attente', Failed:'Échec', Succeeded:'Terminé', Unknown:'Inconnu' };
        let agents = [], filter = 'all', updated = '', auth = '', request;

        function route() {
            const login = !auth && ['#connexion','#agents'].includes(location.hash);
            const dashboard = auth && location.hash !== '#nouveau';
            byId('creation').hidden = !!(login || dashboard);
            byId('auth-panel').hidden = !login;
            byId('inventory').hidden = !dashboard;
            byId('access').hidden = login || !!auth;
            byId('exit').hidden = !auth;
            byId('create').hidden = !dashboard;
            byId('manage').hidden = !auth || !!dashboard;
            document.querySelector('main').classList.toggle('dashboard', !!dashboard);
            const heading = document.querySelector('h1');
            heading.textContent = dashboard ? 'Mes agents' : login ? 'Espace admin.' : 'Votre agent, à votre adresse.';
            document.title = (dashboard ? 'Mes agents' : login ? 'Connexion' : 'Créer un agent') + ' · Hermes';
            if (!login) {
                byId('secret').value = '';
                byId('secret').type = 'password';
                byId('reveal').setAttribute('aria-pressed','false');
                byId('login-error').textContent = '';
                if (!auth) request?.abort();
            }
            if (byId('creation').hidden && passwordInput.type === 'text') passwordToggle.click();
        }
        window.addEventListener('hashchange', () => {
            route();
            document.querySelector('h1').focus({preventScroll:true});
        });
        route();

        function address() {
            byId('address').textContent = (byId('subdomain').value || 'mon-projet') + '.ailab.infocepo.com';
        }
        byId('subdomain').addEventListener('input', address);
        document.addEventListener('deployed', () => {
            address();
            if (auth) loadAgents(auth);
        });
        byId('reveal').onclick = () => {
            const show = byId('secret').type === 'password';
            byId('secret').type = show ? 'text' : 'password';
            byId('reveal').setAttribute('aria-pressed', String(show));
        };

        function matches(agent, key) {
            if (key === 'all') return true;
            if (key === 'other') return !['Running','Pending'].includes(agent.status);
            return agent.status === key;
        }
        function render() {
            const query = byId('query').value.trim().toLowerCase();
            const found = agents.filter(item => [item.subdomain,item.url,item.name].some(value =>
                value?.toLowerCase().includes(query)));
            filters.forEach(button => {
                const key = button.dataset.filter;
                button.setAttribute('aria-pressed', String(key === filter));
                button.textContent = button.dataset.label + ' · ' + found.filter(item => matches(item,key)).length;
            });
            const visible = found.filter(item => matches(item, filter));
            const count = visible.length;
            byId('feedback').textContent = (!agents.length ? 'Aucun agent déployé.' : !count ?
                'Aucun résultat. Modifiez la recherche ou le filtre.' : count + (count > 1 ? ' agents' : ' agent')) +
                ' · Mise à jour à ' + updated;
            byId('agent-list').replaceChildren(...visible.map(item => {
                const li = document.createElement('li');
                li.innerHTML = '<div class="identity"><span class="avatar" aria-hidden="true"></span>' +
                    '<div><strong></strong><small></small></div></div><span class="status"></span><div class="row"></div>';
                li.querySelector('.avatar').textContent = item.subdomain.slice(0,2).toUpperCase();
                li.querySelector('strong').textContent = item.subdomain;
                li.querySelector('small').textContent = item.url.replace('https://','');
                const state = li.querySelector('.status');
                state.textContent = statuses[item.status] || statuses.Unknown;
                if (['Running','Failed'].includes(item.status)) state.classList.add(item.status);
                addLinks(li.querySelector('.row'), item);
                return li;
            }));
        }
        filters.forEach(button => {
            button.dataset.label = button.textContent;
            button.onclick = () => { filter = button.dataset.filter; render(); };
        });
        byId('query').oninput = render;

        function clearSession() {
            request?.abort();
            auth = '';
            agents = [];
            byId('query').value = '';
            filter = 'all';
            byId('agent-list').replaceChildren();
            byId('feedback').textContent = '';
            byId('refresh-error').textContent = '';
            filters.forEach(button => { button.textContent = button.dataset.label; });
            byId('result').textContent = '';
            if (passwordInput.type === 'text') passwordToggle.click();
            byId('deploy-form').reset();
            validatePasswords();
            address();
            location.hash = 'connexion';
            route();
        }
        byId('exit').onclick = clearSession;
        byId('refresh').onclick = () => loadAgents(auth);
        byId('login').onsubmit = event => {
            event.preventDefault();
            const credentials = byId('username').value + ':' + byId('secret').value;
            loadAgents('Basic ' + btoa(Array.from(new TextEncoder().encode(credentials),
                byte => String.fromCharCode(byte)).join('')));
        };

        // The API uses Basic authentication. Keep the header only in this page's memory.
        async function loadAgents(header) {
            request?.abort();
            request = new AbortController();
            const { signal } = request;
            const login = !auth;
            const button = byId(login ? 'submit-login' : 'refresh');
            const error = byId(login ? 'login-error' : 'refresh-error');
            error.textContent = '';
            button.disabled = true;
            button.textContent = login ? 'Connexion…' : 'Actualisation…';
            try {
                const api = new URL('/api/', location.origin);
                const response = await fetch(new URL('instances', api), {
                    headers: { Authorization: header }, credentials:'omit', cache:'no-store', redirect:'error', signal
                });
                if (response.status === 401) {
                    if (!login) clearSession();
                    byId('login-error').textContent = login ? 'Identifiant ou mot de passe incorrect.' : 'Veuillez vous reconnecter.';
                    return;
                }
                if (!response.ok) throw new Error();
                const data = await response.json();
                if (signal.aborted) return;
                agents = data.sort((a,b) => a.subdomain.localeCompare(b.subdomain,'fr'));
                updated = new Date().toLocaleTimeString('fr-FR');
                render();
                auth = header;
                if (login) {
                    location.hash = 'agents';
                    route();
                }
            } catch {
                if (!signal.aborted) error.textContent = 'Impossible de charger les agents. Réessayez dans un instant.';
            } finally {
                button.disabled = false;
                button.textContent = login ? 'Se connecter' : 'Actualiser';
            }
        }
    </script>
</body>
</html>"""

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=8000, workers=1)
