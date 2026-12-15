#!/usr/bin/env python3
"""Plan or migrate agent-saas deployments, one at a time, retaining all PVCs."""
import argparse
import datetime
import json
import os
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from hermes_runtime import (WEBAPP_ANNOTATION, enable_webapp, repair_pod_spec,
                            runtime_settings, webapp_routes)


def plan(deployment, images=None, *, webapp=False):
    """Produce a guarded merge patch without altering the source object."""
    name = deployment["metadata"]["name"]
    template = json.loads(json.dumps(deployment["spec"]["template"]))
    template["spec"] = repair_pod_spec(template["spec"], name, images=images)
    if WEBAPP_ANNOTATION in template.get("metadata", {}).get("annotations", {}) and not webapp:
        raise ValueError(f"{name} already serves /app. Use --webapp with its compatible release.")
    if webapp:
        enable_webapp(template, webapp_domain(deployment))
    return {"metadata": {"resourceVersion": deployment["metadata"]["resourceVersion"]},
            "spec": {"progressDeadlineSeconds": max(1800, deployment["spec"].get("progressDeadlineSeconds", 600)),
                     "strategy": {"type": "Recreate", "rollingUpdate": None}, "template": template}}


def webapp_domain(deployment):
    labels = deployment["spec"]["selector"]["matchLabels"]
    if not labels.get("agent-instance") or not labels.get("agent-hash"):
        raise ValueError("Missing instance selector for Webapp")
    return labels["agent-instance"] + ".ailab.infocepo.com"


def private_json(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("namespace", nargs="?", default="demo1")
    parser.add_argument("--deployment", action="append", help="Canary deployment name; repeat to select instances")
    parser.add_argument("--webapp", action="store_true", help="Enable /app for explicitly selected deployments")
    parser.add_argument("--apply", action="store_true", help="Apply the plan (default is read-only)")
    parser.add_argument("--backup-dir", default="hermes-runtime-backups/" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    parser.add_argument("--timeout", default="35m")
    args = parser.parse_args(argv)
    if args.webapp and not args.deployment:
        parser.error("--webapp requires --deployment")
    images = runtime_settings()
    base = ["kubectl", "-n", args.namespace]

    def kubectl(*command, input=None):
        return subprocess.run(base + list(command), input=input, text=True, check=True,
                              stdout=subprocess.PIPE).stdout

    deployments = json.loads(kubectl("get", "deployment", "-l", "app=agent-instance", "-o", "json"))["items"]
    if args.deployment:
        selected = set(args.deployment)
        deployments = [d for d in deployments if d["metadata"]["name"] in selected]
        missing = selected - {d["metadata"]["name"] for d in deployments}
        if missing:
            raise ValueError("Unknown agent-instance deployments: " + ", ".join(sorted(missing)))
    # Validate every target before the first mutation. Never apply a partial plan
    # because a later deployment had an unsupported layout or missing API key.
    plans = [(d, plan(d, images, webapp=args.webapp)) for d in sorted(deployments, key=lambda d: d["metadata"]["name"])]
    routes = {}
    if args.webapp:
        kubectl("get", "middleware.traefik.io", "agents-saas-strip-app", "-o", "name")
        for deployment, patch in plans:
            name = deployment["metadata"]["name"]
            updated = {"metadata": deployment["metadata"], "spec": {
                "selector": deployment["spec"]["selector"], "template": patch["spec"]["template"]}}
            resources = webapp_routes(updated, webapp_domain(deployment))
            routes[name] = json.dumps({"apiVersion": "v1", "kind": "List", "items": resources})
            kubectl("apply", "--dry-run=server", "-f", "-", input=routes[name])
    for deployment, _ in plans:
        print(("Migrate" if args.apply else "Plan") + ": " + deployment["metadata"]["name"], flush=True)
    if not args.apply or not plans:
        print("No changes applied." if not args.apply else "No matching deployments.")
        return
    for _, patch in plans:
        patch["spec"]["template"].setdefault("metadata", {}).setdefault("annotations", {})["agent-saas/runtime-repair-at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    backup_dir = pathlib.Path(args.backup_dir)
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    for deployment, patch in plans:
        name = deployment["metadata"]["name"]
        private_json(backup_dir / (name + ".before.json"), deployment)
        private_json(backup_dir / (name + ".patch.json"), patch)
    print("Deployment backups: " + str(backup_dir), flush=True)
    for deployment, _ in plans:
        name = deployment["metadata"]["name"]
        kubectl("patch", "deployment", name, "--type=merge", "--patch-file",
                str(backup_dir / (name + ".patch.json")))
        try:
            subprocess.run(base + ["rollout", "status", "deployment/" + name, "--timeout=" + args.timeout], check=True)
        except subprocess.CalledProcessError:
            print("Rollout failed for " + name + "; restoring its previous template and stopping.", file=sys.stderr)
            current = json.loads(kubectl("get", "deployment", name, "-o", "json"))
            rollback = {"metadata": {"resourceVersion": current["metadata"]["resourceVersion"]},
                        "spec": {"template": deployment["spec"]["template"],
                                 "strategy": dict(deployment["spec"].get("strategy", {})),
                                 "progressDeadlineSeconds": deployment["spec"].get("progressDeadlineSeconds", 600)}}
            if args.webapp and WEBAPP_ANNOTATION not in deployment["spec"]["template"].get("metadata", {}).get("annotations", {}):
                meta = rollback["spec"]["template"].setdefault("metadata", {})
                meta.setdefault("annotations", {})[WEBAPP_ANNOTATION] = None
                meta.setdefault("labels", {})["hermes-webapp"] = None
            if rollback["spec"]["strategy"].get("type") == "Recreate":
                rollback["spec"]["strategy"]["rollingUpdate"] = None
            with tempfile.TemporaryDirectory() as temp:
                file = pathlib.Path(temp) / "rollback.json"
                private_json(file, rollback)
                kubectl("patch", "deployment", name, "--type=merge", "--patch-file", str(file))
            raise
        if args.webapp:
            kubectl("apply", "-f", "-", input=routes[name])
            print("Webapp: https://" + webapp_domain(deployment) + "/app/")
        print("Ready: " + name, flush=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError) as exc:
        print("Migration stopped: " + str(exc), file=sys.stderr)
        sys.exit(1)
