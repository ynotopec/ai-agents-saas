import copy
from pathlib import Path
import runpy
import sys
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes_runtime import render_deployment, enable_webapp, WEBAPP_PASSWORD


def test_legacy_isolated_credentials_and_routes():
    deployment = render_deployment('agent-demo', 'test', 'demo', 'abcd', images=('agent', 'ui'))['items'][0]
    template = deployment['spec']['template']
    agent, ui = template['spec']['containers']
    with pytest.raises(ValueError):
        enable_webapp(template, 'demo.example.org', separate_secret='new-login')
    ui['env'] = [e for e in ui['env'] if e['name'] != 'HERMES_WEBUI_PASSWORD']
    before = copy.deepcopy(ui)
    enable_webapp(template, 'demo.example.org', separate_secret='new-login')
    assert ui == before
    auth = next(e for e in agent['env'] if e['name'] == WEBAPP_PASSWORD)
    assert auth['valueFrom']['secretKeyRef'] == {'name': 'new-login', 'key': 'password'}
    render = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/webapp-proxy.py'))['resources']
    backend, proxy, front, ingress = render(deployment, 'demo.example.org')
    assert backend['spec']['selector']['hermes-webapp'] == 'enabled'
    assert front['spec']['selector'] == proxy['spec']['template']['metadata']['labels']
    path = ingress['spec']['rules'][0]['http']['paths'][0]
    assert path['path'] == '/app' and path['backend']['service']['name'] == front['metadata']['name']
    config = proxy['spec']['template']['spec']['containers'][0]['command'][-1]
    assert 'X-Forwarded-Prefix /app;' in config and '8642' not in config
    assert 'proxy_pass http://agent-demo-app:9120/;' in config
