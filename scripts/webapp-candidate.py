"""Print a candidate release from a fixed Docker Hub Agent tag. Never change live pins."""
import json
from pathlib import Path
import re
import sys
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from release_policy import check_release, production_file, read_json
from hermes_runtime import check_webapp_image


def candidate(tag):
    if not re.fullmatch(r"v?\d+\.\d+\.\d+(?:\.\d+)?", tag):
        raise ValueError("Provide a fixed numeric Agent release tag")
    url = "https://hub.docker.com/v2/repositories/nousresearch/hermes-agent/tags/" + tag
    with urllib.request.urlopen(url, timeout=20) as response:
        info = json.load(response)
    if info["name"] != tag:
        raise ValueError("Unexpected registry tag")
    pins = read_json(production_file())
    record = {"schema_version": 1, "webui": pins["webui"], "agent": {
        "tag": tag, "image": "nousresearch/hermes-agent@" + info["digest"],
        "published_at": info["last_updated"],
        "architectures": sorted({i["architecture"] for i in info["images"]
                                 if i.get("os") == "linux" and i.get("architecture") in ("amd64", "arm64")})}}
    agent, _ = check_release(record)
    check_webapp_image(agent)
    return record


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python3 scripts/webapp-candidate.py TAG")
    print(json.dumps(candidate(sys.argv[1]), indent=2))
