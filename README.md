# Agents SaaS — Deploy from Zero

**Runtime Hermes :** images officielles fixes, publiées depuis au moins sept jours.
Voir [la procédure de correction et migration](docs/hermes-runtime-repair.md)
pour les instances existantes, futures et les releases Helm.

Dashboard FastAPI pour gérer des instances Hermes sur Kubernetes. Crée, liste et gère des agents avec interface WebUI, sans Helm ni manifests statiques.

## Architecture

- **Un Deployment par instance** nommé `agent-{hash8}-{subdomain}` (ex: `agent-9ae62006-vjourne-agent`).
- **Deux conteneurs permanents** par instance, `hermes-agent` (8642) et `hermes-webui` (8787). Le conteneur `hermes-dashboard` (9119) est retiré.
- **WebUI** sur `/` et [WebApp native facultative sur `/app/`](docs/webapp.md), servie par la passerelle sur 9120 avec Traefik. La version Agent de septembre reste en mode WebUI seule.
- **2 PVCs** : `{name}-data` (config, sessions), `{name}-workspace` (fichiers de travail).
- **2 Secrets par instance** pour la configuration LLM et les identifiants WebUI/passerelle. Une ConfigMap réserve le sous-domaine.
- **1 Ingress** par instance avec cert-manager TLS sur `*.ailab.infocepo.com`.
- **Isolation Kubernetes** : les pods Hermes ne montent aucun token de ServiceAccount et ne peuvent donc pas réutiliser les droits Kubernetes du namespace.

## Quick Start

### Lancer localement (dev)

```bash
cd agent-saas
pip install fastapi uvicorn pydantic argon2-cffi
read -rsp "DEPLOY_TOKEN: " DEPLOY_TOKEN && export DEPLOY_TOKEN
python3 app.py
# Dashboard accessible sur http://localhost:8000
```

### Déployer sur Kubernetes (production)

Voir [DEPLOY_GUIDE.md](./DEPLOY_GUIDE.md) pour l'installation complète sur un cluster vierge.

```bash
# 1. Prérequis : ingress controller + cert-manager
# 2. Appliquer les manifests
kubectl apply -f manifests/01-rbac.yaml -n demo1
kubectl -n demo1 create secret generic agents-saas-secrets \
  --from-literal=LLM_API_KEY='<llm-api-key>' \
  --from-literal=DEPLOY_TOKEN='<random-dashboard-token>'
kubectl -n demo1 create configmap agents-saas-release \
  --from-file=hermes-images.json=releases/hermes-images.json \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap agents-saas-app \
  --from-file=app.py=app.py \
  --from-file=hermes_runtime.py=hermes_runtime.py \
  --from-file=release_policy.py=release_policy.py \
  --dry-run=client -o yaml | kubectl apply -f - -n demo1
kubectl apply -f manifests/03-deployment.yaml -n demo1
kubectl apply -f manifests/04-service.yaml -n demo1
kubectl apply -f manifests/05-ingress.yaml -n demo1

# 3. Vérifier
kubectl -n demo1 rollout status deploy/agents-saas --timeout=60s
```

### Mettre à jour le dashboard existant

```bash
./scripts/update-dashboard.sh
```

La commande cible le dashboard dans `demo1`. Un second passage à état identique ne redémarre aucun pod. Les agents en place conservent leurs clés et leurs volumes. Voir la [procédure de vérification et de reprise](DEPLOY_GUIDE.md#mise-à-jour-du-dashboard-existant).

### Choisir le mot de passe à la création

Tout visiteur peut créer un agent depuis le formulaire public.
Le formulaire demande ensuite le mot de passe propre à la nouvelle instance et sa confirmation.
L’inventaire, la réinitialisation des mots de passe et l’extraction web exigent une authentification administrateur.

### Corriger les instances Hermes existantes

Mettre à jour le code ne retire pas le token des pods déjà démarrés. Le script
de migration applique `automountServiceAccountToken: false` à tous les
Deployments portant le label `app=agent-instance`, attend leur redémarrage et
vérifie qu'aucun nouveau pod ne contient de volume `kube-api-access-*` :

```bash
# Le namespace vaut demo1 par défaut ; passez-le en argument s'il est différent.
./scripts/harden-existing-hermes.sh demo1
```

La même correction peut être appliquée manuellement :

```bash
kubectl -n demo1 get deployment -l app=agent-instance -o name |
while read -r deploy; do
  kubectl -n demo1 patch "$deploy" --type=merge \
    -p '{"spec":{"template":{"spec":{"automountServiceAccountToken":false}}}}'
done

kubectl -n demo1 rollout status deployment -l app=agent-instance --timeout=5m
```

Le changement du template déclenche automatiquement le remplacement des pods :
il est important d'attendre la fin du rollout, car les anciens pods conservent
leur token jusqu'à leur suppression. Pour finir, vérifiez aussi les éventuels
`RoleBinding`/`ClusterRoleBinding` accordés au ServiceAccount `default` et
supprimez ceux qui ne sont pas nécessaires.

## API

### `POST /api/deploy`

Déploie une nouvelle instance agent.

```bash
curl -X POST http://localhost:8000/api/deploy \
  -H "Content-Type: application/json" \
  -d '{"subdomain": "my-agent","password":"<mot-de-passe>","password_confirmation":"<mot-de-passe>"}'
```

Réponse :
```json
{
  "name": "agent-9ae62006-my-agent",
  "subdomain": "my-agent",
  "url": "https://my-agent.ailab.infocepo.com",
  "status": "deploying"
}
```

### `GET /api/instances`

Liste toutes les instances déployées.

```bash
curl -H "X-Deploy-Token: $DEPLOY_TOKEN" http://localhost:8000/api/instances
```

### `GET /health`

Retourne le statut de l'application.

```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

## Configuration

L'application se configure via des variables d'environnement :

| Variable | Défaut | Description |
|----------|--------|-------------|
| `LLM_BASE_URL` | `https://api-nothink.ailab.infocepo.com/v1` | Endpoint API LLM |
| `LLM_API_KEY` | (secret) | Clé API LLM |
| `LLM_PROVIDER` | `infocepo-alias` | Nom du provider |
| `LLM_MODEL` | `ai-thinking` | Modèle par défaut |
| `HERMES_WEBAPP_ENABLED` | `false` | Activer /app/ pour les créations via API après validation du canari et installation du middleware Traefik |
| `EXPOSE_GATEWAY_INGRESS` | `false` | Publier la passerelle API des nouvelles instances |
| `WEB_EXTRACT_PROXY` | vide | Proxy filtrant obligatoire pour activer l’extraction |
| `DEPLOY_TOKEN` | (secret) | Jeton des opérations administratives |

## Structure

```
agent-saas/
├── app.py              # FastAPI dashboard (deploy par ConfigMap)
├── deploy-agent.sh     # Script pour déployer une instance agent individuelle
├── deploy-agent-example.sh  # Exemple de déploiement avec variables
├── .env.example        # Variables d'environnement
├── manifests/          # Manifests K8s complets pour installer le SaaS
│   ├── 01-rbac.yaml    # ServiceAccount, Role, RoleBinding
│   ├── 03-deployment.yaml  # Deployment agents-saas
│   ├── 04-service.yaml     # Service ClusterIP
│   ├── 05-ingress.yaml     # Ingress avec TLS cert-manager
│   └── 06-clusterissuer.yaml # ClusterIssuer Let's Encrypt
├── charts/             # Helm chart pour les instances (pas le SaaS)
│   └── hermes-webui/
├── tests/              # Tests pytest
└── DEPLOY_GUIDE.md     # Guide complet d'installation
```
