"""Tianjing container readiness and pre-deployment checks. Never echo credentials."""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent


class CheckError(Exception):
    pass


def require(condition, error):
    if not condition:
        raise CheckError(error)


def ready():
    host = urlsplit(os.environ["TJ_ORIGIN"]).netloc
    state = Path(os.environ["TJ_DATA_DIR"]) / "maintenance"
    require(state.is_dir() and os.access(state, os.W_OK | os.X_OK),
            "maintenance plan directory unavailable")
    for directory in (Path(os.environ["TJ_RELEASES_DIR"]), Path(os.environ["TJ_APPROVED_HASHES"]).parent):
        require(directory.is_dir() and os.access(directory, os.R_OK | os.X_OK),
                "release or approval directory unavailable")
    for path in ("/api/health", "/api/session"):
        conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=3)
        try:
            conn.request("GET", path, headers={"Host": host})
            response = conn.getresponse()
            require(response.status == 200, "API unavailable")
            body = json.load(response)
            if path == "/api/health":
                require(body.get("ok") and body.get("storage") == "s3"
                        and body.get("database") == "postgresql", "unexpected backend")
            else:
                # Session reads users via SQL, exercising a real database connection.
                require(body.get("workspace") is False and isinstance(body.get("setup"), bool),
                        "unexpected workspace or database state")
        finally:
            conn.close()


def offline():
    dockerfile = (ROOT / "Dockerfile").read_text("utf8")
    allowed = {line[1:] for line in (ROOT / ".dockerignore").read_text("utf8").splitlines()
               if line.startswith("!") and not line.endswith("/")}
    copied = {name for line in dockerfile.splitlines() if line.startswith("COPY ")
              for name in line.split()[1:-1]}
    require(copied == allowed, "Dockerfile and .dockerignore disagree")
    require({"maintenance.py", "maintenance_backup.py", "maintenance_metrics.py",
             "maintenance_release.py", "web/app.js", "web/style.css", "web/index.html"}
            <= copied, "maintenance center files missing from image")
    for name in sorted(copied):
        path = ROOT / name
        require(path.resolve() == path and path.is_file(), "missing file or link: " + name)
        if path.suffix == ".py":
            compile(path.read_bytes(), name, "exec")
    print("PASS: explicit image inputs, Python syntax")


def validate(services):
    for name, service in services.items():
        if name != "edge":
            require(not service.get("ports"), "unexpected public port on " + name)
    api = services["api"]["environment"]
    worker = services["worker"]["environment"]
    domain = services["edge"]["environment"]["TJ_DOMAIN"]
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    require(domain != "replace.example.org" and len(domain) <= 253
            and re.fullmatch(rf"(?:{label}\.)+[a-z][a-z0-9-]*[a-z0-9]", domain)
            and api.get("TJ_ORIGIN") == "https://" + domain, "invalid TJ_DOMAIN / TJ_ORIGIN")
    password = services["postgres"]["environment"]["POSTGRES_PASSWORD"]
    token = api["TJ_SETUP_TOKEN"]
    require(re.fullmatch(r"[A-Za-z0-9._~-]{32,}", password), "check POSTGRES_PASSWORD")
    require(len(token.strip()) >= 24 and token != password, "check TJ_SETUP_TOKEN")
    require("TJ_SETUP_TOKEN" not in worker, "worker must not receive TJ_SETUP_TOKEN")
    require(api["TJ_DATA_DIR"] == "/srv/tianjing/var"
            and api["TJ_RELEASES_DIR"] == "/srv/tianjing/releases"
            and api["TJ_APPROVED_HASHES"] == "/srv/tianjing/approval/approved_hashes.json",
            "unexpected maintenance paths")
    require(not services["worker"].get("volumes"), "worker may not mount maintenance paths")
    mounts = {m["target"]: m for m in services["api"].get("volumes", [])}
    sources = []
    for target, ro in (("/srv/tianjing/releases", True), ("/srv/tianjing/approval", True),
                       ("/srv/tianjing/var/maintenance", False)):
        volume = mounts.get(target, {})
        require(volume.get("type") == "bind" and bool(volume.get("read_only")) == ro,
                "invalid maintenance mount " + target)
        source = Path(volume["source"])
        require(source.is_absolute() and source.is_dir() and source.resolve() == source
                and not source.is_relative_to(ROOT) and not ROOT.is_relative_to(source),
                "prepare a dedicated external directory for " + target)
        require(all(not source.is_relative_to(p) and not p.is_relative_to(source) for p in sources),
                "maintenance directories must be separate")
        sources.append(source)
    for env in (api, worker):
        require(env["TJ_ENV"] == "production" and env["TJ_STORAGE"] == "s3"
                and env["TJ_DATABASE_URL"] == f"postgresql+psycopg://tj:{password}@postgres/tianjing",
                "unexpected database or storage configuration")
        for key in ("TJ_S3_BUCKET", "TJ_S3_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            require(env[key].strip() and env[key] == api[key], "check " + key)
        endpoint = env.get("TJ_S3_ENDPOINT", "")
        if endpoint:
            parsed = urlsplit(endpoint)
            require(parsed.scheme == "https" and parsed.hostname and not parsed.username
                    and not parsed.query and not parsed.fragment and endpoint == api.get("TJ_S3_ENDPOINT"),
                    "check TJ_S3_ENDPOINT")


def main():
    parser = argparse.ArgumentParser()
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--offline", action="store_true")
    flags.add_argument("--ready", action="store_true")
    args = parser.parse_args()
    if args.ready:
        ready()
        return
    offline()
    if args.offline:
        return
    require(shutil.which("docker"), "Docker and Compose v2 required")
    result = subprocess.run(["docker", "compose", "config", "--format", "json"],
                            cwd=ROOT, capture_output=True, timeout=30)
    require(result.returncode == 0, "check .env and docker compose config --quiet")
    validate(json.loads(result.stdout)["services"])
    print("PASS: resolved Compose settings. Live service tests still required.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Avoid printing Compose data, response bodies, URLs or parser exceptions.
        message = str(exc) if isinstance(exc, CheckError) else type(exc).__name__
        sys.exit("FAIL: " + message)
