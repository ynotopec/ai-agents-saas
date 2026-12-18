# WebUI sur `/` et WebApp sur `/app/`

Le dashboard FastAPI du SaaS reste en place. Les nouvelles instances et celles
migrées par `repair-existing-hermes.py` ont deux conteneurs permanents. La WebApp
est intégrée à la passerelle Hermes. L’ancien conteneur `hermes-dashboard`
écoutait uniquement sur 127.0.0.1:9119 et n’est plus déployé.

La WebApp est désactivée par défaut. L’image Agent du 24 septembre ne la contient
pas. Pour retirer seulement l’ancien conteneur, suivre la
[migration standard](hermes-runtime-repair.md) avec la release habituelle.

## Préparer une release candidate

Choisir un tag officiel fixe de l’Agent contenant le bundle Desktop Webapp,
la configuration administrée, `webapp.public_url` et le fournisseur de connexion
par mot de passe. Le script interroge Docker Hub et conserve le digest WebUI
courant. Il vérifie le délai de publication et les architectures. Seul un test
du couple permet de confirmer sa compatibilité, notamment les imports Python
de l’Agent dans la WebUI.

Depuis la racine du dépôt, dans un shell dédié avec Docker et kubectl disponibles,
définir `TAG` et `DEPLOYMENT` pour une instance de test sans données sensibles.

```bash
set -eu
: "${TAG:?Tag versionné requis}" "${DEPLOYMENT:?Deployment canari requis}"
candidate=$(mktemp)
python3 scripts/webapp-candidate.py "$TAG" > "$candidate"
export HERMES_RELEASE_FILE="$candidate"
python3 scripts/hermes-release.py check
HERMES_WEBAPP_ENABLED=true bash scripts/test-hermes-images.sh
```

En cas d’échec, conserver la release actuelle. Ne pas promouvoir une image
incompatible. Les tests Docker utilisent des identifiants jetables.

## Activer une instance existante

Cette intégration cible la classe `public` gérée par Traefik avec le fournisseur
Kubernetes CRD et le namespace `demo1`. Le middleware retire `/app` et fournit
`X-Forwarded-Prefix`. L’Ingress HTTPS dédié réutilise le certificat de la racine.
Il ne publie pas l’API de la passerelle sur 8642. Les deux interfaces partagent
une origine et s’adressent au même propriétaire, qui a accès au terminal.

Mettre d’abord à jour le dashboard SaaS via `./scripts/update-dashboard.sh`
pour que la rotation du mot de passe mette à jour les deux conteneurs.
La WebUI doit déjà utiliser un Secret non facultatif. Choisir un mot de passe
fort sans espaces aux extrémités. Sauvegarder les volumes avant de changer
de version, car Hermes peut faire évoluer le format de ses données.

```bash
kubectl config current-context
kubectl apply -f manifests/07-webapp-middleware.yaml
python3 scripts/repair-existing-hermes.py demo1 --deployment "$DEPLOYMENT" --webapp
python3 scripts/repair-existing-hermes.py demo1 --deployment "$DEPLOYMENT" --webapp --apply
python3 scripts/hermes-release.py validate --namespace demo1 --deployment "$DEPLOYMENT"
```

Le test sans `--apply` vérifie les routes en dry-run serveur. Le script avec
`--apply` sauvegarde le Deployment et démarre la nouvelle version avec une
interruption liée à la stratégie Recreate. Une annotation fournit la configuration
WebApp en lecture seule via la Downward API. La sonde vérifie le bundle, la
passerelle et le refus HTTP 401 avec connexion vers `/app/login`. En cas
d’échec du rollout, le script tente de restaurer le template précédent.
Le Service et l’Ingress supplémentaires sont appliqués après le rollout.
Si cette dernière étape échoue, vérifier les deux objets puis corriger et
relancer la commande. Le validateur de chat consomme des tokens.

Dans un navigateur privé, vérifier la WebUI à la racine, puis ouvrir
`https://<sous-domaine>.ailab.infocepo.com/app/`. Vérifier que la connexion
est obligatoire, utiliser `admin` et le mot de passe de l’instance, puis tester
le chargement des assets, les WebSockets, un chat et la déconnexion.
Vérifier que les requêtes WebApp restent sous `/app/`. Tester aussi une
rotation sur le canari et attendre la fin du redémarrage.

## Variante pour une ancienne WebUI avec authentification locale

Ne pas écraser le hash local. Après sauvegarde à froid, préparer le template avec
`repair_pod_spec` et passer `separate_secret=` à `enable_webapp` (Secret dédié,
clé `password`, utilisateur `admin`). Cette variante refuse une WebUI avec
`HERMES_WEBUI_PASSWORD` déjà défini. La première rotation via le SaaS unifie
les deux mots de passe. Ne pas utiliser la migration standard telle quelle sur
ce montage : les anciens sélecteurs peuvent ne pas avoir `agent-hash`.

Avec la WebUI 0.52.404 et la passerelle v1.0.2, conserver pour `init-agent-src`
le digest du code Python de l'ancienne WebUI : avec les sources v1.0.2,
`run_agent` échoue à importer `dotenv`. Le conteneur Agent et le reconciler
utilisent le digest v1.0.2. Vérifier les extensions dans les deux runtimes : les
plugins synchronisés par le nouvel Agent peuvent être trop récents pour la WebUI.
Ne pas généraliser cette combinaison aux autres déploiements.

Si la création des Middleware Traefik est interdite, `scripts/webapp-proxy.py`
prend le Deployment activé en JSON sur stdin et le domaine en argument. La liste
rendue contient le Service interne, un proxy nginx sans jeton de compte de
service, son Service puis l'Ingress. Appliquer les trois premiers avant le
dernier, vérifier la disponibilité et le 401 sous `/app/api/sessions` avant de
publier. Le proxy doit être supprimé séparément lors d'un retour arrière.
Conserver le Service interne pendant les redémarrages du proxy (résolution DNS
au démarrage). Le mode standard avec middleware reste le défaut.

## Nouvelles créations via FastAPI

Après validation du canari uniquement, conserver le manifeste candidat
dans la gestion des releases et sauvegarder le manifeste actif. La modification
de la ConfigMap change le couple d’images des futures créations.

```bash
kubectl -n demo1 get configmap agents-saas-release -o jsonpath='{.data.hermes-images\.json}' > hermes-before.json
kubectl -n demo1 create configmap agents-saas-release \
  --from-file=hermes-images.json="$HERMES_RELEASE_FILE" --dry-run=client -o yaml | kubectl apply -f -
kubectl -n demo1 set env deployment/agents-saas HERMES_WEBAPP_ENABLED=true
kubectl -n demo1 rollout status deployment/agents-saas
```

Le résultat de `POST /api/deploy` ajoute `webapp_url` et conserve `url`.
Le script autonome `deploy-agent.sh` crée une instance WebUI seule.
Le chart Helm autonome reste inchangé.

## Retour arrière

Pour les futures créations, retirer la variable et restaurer la ConfigMap.
Pour le canari, supprimer uniquement les routes supplémentaires et revenir à
la révision précédant la migration, identifiée dans l’historique.
Vérifier les références de Secrets si une rotation a eu lieu entre-temps.

```bash
kubectl -n demo1 set env deployment/agents-saas HERMES_WEBAPP_ENABLED-
kubectl -n demo1 create configmap agents-saas-release \
  --from-file=hermes-images.json=hermes-before.json --dry-run=client -o yaml | kubectl apply -f -
kubectl -n demo1 delete ingress,service "${DEPLOYMENT}-app" --ignore-not-found
kubectl -n demo1 rollout history deployment/"$DEPLOYMENT"
kubectl -n demo1 rollout undo deployment/"$DEPLOYMENT" --to-revision="${REVISION:?Révision avant migration}"
kubectl -n demo1 rollout status deployment/"$DEPLOYMENT"
```

La restauration du Deployment ne restaure pas le contenu des PVC.
