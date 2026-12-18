"""Render isolated /app resources when Traefik Middleware CRDs are unavailable.
Input: enabled Deployment JSON. Output: Kubernetes List; publish Ingress last.
"""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes_runtime import webapp_routes


def resources(deployment, domain):
    service, ingress = webapp_routes(deployment, domain)
    upstream = service['metadata']['name']
    name = upstream + '-proxy'
    meta = {'name': name, 'namespace': service['metadata']['namespace']}
    labels = {'app': name}
    del ingress['metadata']['annotations']['traefik.ingress.kubernetes.io/router.middlewares']
    path = ingress['spec']['rules'][0]['http']['paths'][0]
    path['backend']['service'] = {'name': name, 'port': {'number': 8080}}
    config = '''
pid /tmp/nginx.pid;
error_log /dev/stderr warn;
events {}
http {
  access_log off;
  client_body_temp_path /tmp/body;
  proxy_temp_path /tmp/proxy;
  fastcgi_temp_path /tmp/fastcgi;
  uwsgi_temp_path /tmp/uwsgi;
  scgi_temp_path /tmp/scgi;
  map $http_upgrade $connection_upgrade { default upgrade; '' close; }
  server {
    listen 8080;
    absolute_redirect off;
    location = /app { return 308 /app/$is_args$args; }
    location /app/assets/ {
      gzip on;
      gzip_vary on;
      gzip_min_length 1024;
      gzip_types text/javascript application/javascript text/css image/svg+xml;
      proxy_set_header Host $host;
      proxy_set_header X-Forwarded-Prefix /app;
      proxy_set_header X-Forwarded-Proto https;
      proxy_pass http://UPSTREAM:9120/assets/;
    }
    location /app/ {
      client_max_body_size 64m;
      proxy_pass http://UPSTREAM:9120/;
      proxy_http_version 1.1;
      proxy_set_header Host $host;
      proxy_set_header X-Forwarded-Prefix /app;
      proxy_set_header X-Forwarded-Proto https;
      proxy_set_header X-Forwarded-Host $host;
      proxy_set_header X-Forwarded-For $remote_addr;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection $connection_upgrade;
      proxy_buffering off;
      proxy_read_timeout 3600s;
    }
    location / { return 404; }
  }
}
'''.replace('UPSTREAM', upstream)
    container = {'name': 'proxy', 'image': 'nginx@sha256:5616878291a2eed594aee8db4dade5878cf7edcb475e59193904b198d9b830de',
                 'securityContext': {'runAsNonRoot': True, 'runAsUser': 101, 'allowPrivilegeEscalation': False,
                                     'capabilities': {'drop': ['ALL']}},
                 'command': ['sh', '-ec', 'cat > /tmp/nginx.conf <<\'CONF\'\n' + config + 'CONF\nexec nginx -c /tmp/nginx.conf -g "daemon off;"'],
                 'readinessProbe': {'tcpSocket': {'port': 8080}},
                 'resources': {'limits': {'cpu': '500m', 'memory': '128Mi'}}}
    proxy = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': meta,
             'spec': {'replicas': 1, 'selector': {'matchLabels': labels}, 'template': {
                 'metadata': {'labels': labels}, 'spec': {'automountServiceAccountToken': False, 'containers': [container]}}}}
    front = {'apiVersion': 'v1', 'kind': 'Service', 'metadata': meta,
             'spec': {'selector': labels, 'ports': [{'port': 8080, 'targetPort': 8080}]}}
    return [service, proxy, front, ingress]


if __name__ == '__main__':
    print(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': resources(json.load(sys.stdin), sys.argv[1])}))
