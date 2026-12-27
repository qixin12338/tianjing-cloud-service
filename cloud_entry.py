"""Unified single-process (138 MB RAM) launcher for Tianjing Cloud + Studio + Worker + Auto-Persistence."""
import hmac
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

SRV = Path("/srv")
CLOUD_HOME = SRV / "tianjing-cloud"
STUDIO_DIR = SRV / "tianjing" / "studio"
LOCAL_IMAGERY = SRV / "tianjing" / ".local-imagery"
STUDIO_DATA = STUDIO_DIR / "data"
VAR_DIR = CLOUD_HOME / "var"
SYNC_STAMP_LOCK = threading.Lock()


def _place_tree(src_dir: Path, dst_dir: Path) -> None:
    if not src_dir.is_dir():
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        target = dst_dir / item.name
        if item.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.move(str(item), str(target))
        elif item.is_file():
            if target.exists():
                target.unlink()
            shutil.move(str(item), str(target))


def seed_core_private_data() -> str:
    """Download core ~43 MB private data synchronously in ~2-3s so server binds port fast."""
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    token = os.environ.get("HF_TOKEN", "").strip()
    dataset_repo = os.environ.get("TJ_DATA_REPO", "gugugg/tianjing-private-data").strip()
    proxy_secret = os.environ.get("TJ_PROXY_SECRET", "").strip()

    marker = VAR_DIR / ".seeded_core_v1"
    if marker.exists():
        sec_file = VAR_DIR / ".proxy_secret"
        if not proxy_secret and sec_file.is_file():
            proxy_secret = sec_file.read_text("utf-8").strip()
        return proxy_secret

    if not token or not dataset_repo:
        print("WARN: Missing HF_TOKEN or TJ_DATA_REPO, starting without private seed", flush=True)
        return proxy_secret

    print(f"Downloading core private data from {dataset_repo} ...", flush=True)
    from huggingface_hub import snapshot_download
    seed_dir = Path("/tmp/tj_hf_seed")
    if seed_dir.exists():
        shutil.rmtree(seed_dir)

    snapshot_download(
        repo_id=dataset_repo,
        repo_type="dataset",
        local_dir=str(seed_dir),
        token=token,
        ignore_patterns=["studio_data/gf1-20160508/*"],
    )

    sec_in_repo = seed_dir / ".proxy_secret"
    if sec_in_repo.is_file():
        loaded_sec = sec_in_repo.read_text("utf-8").strip()
        if not proxy_secret:
            proxy_secret = loaded_sec

    # 1. Regions
    reg_dir = seed_dir / "regions"
    if reg_dir.is_dir():
        for p in reg_dir.iterdir():
            if p.is_file():
                shutil.move(str(p), str(SRV / p.name))

    # 2. Studio data & county.geojson
    _place_tree(seed_dir / "studio_data", STUDIO_DATA)
    LOCAL_IMAGERY.mkdir(parents=True, exist_ok=True)
    if (STUDIO_DATA / "county.geojson").is_file():
        shutil.copy2(STUDIO_DATA / "county.geojson", LOCAL_IMAGERY / "county.geojson")
    (STUDIO_DATA / ".initialized").touch()

    # 3. Cloud var
    _place_tree(seed_dir / "var", VAR_DIR)
    for sub in ("objects", "scratch", "maintenance", "releases", "backups"):
        (VAR_DIR / sub).mkdir(parents=True, exist_ok=True)
    if proxy_secret:
        (VAR_DIR / ".proxy_secret").write_text(proxy_secret, encoding="utf-8")

    shutil.rmtree(seed_dir, ignore_errors=True)
    shutil.rmtree(Path.home() / ".cache" / "huggingface", ignore_errors=True)
    marker.touch()
    print("Core private data ready!", flush=True)
    return proxy_secret


def download_heavy_cog_background() -> None:
    """Download 448 MB GF-1 cog.tif in background right after port binding."""
    target_cog = STUDIO_DATA / "gf1-20160508" / "cog.tif"
    if target_cog.is_file() and target_cog.stat().st_size > 100_000_000:
        return
    token = os.environ.get("HF_TOKEN", "").strip()
    dataset_repo = os.environ.get("TJ_DATA_REPO", "gugugg/tianjing-private-data").strip()
    if not token or not dataset_repo:
        return
    try:
        from huggingface_hub import hf_hub_download
        tmp_dir = Path("/tmp/tj_cog_dl")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        print("Background downloading GF-1 448MB cog.tif ...", flush=True)
        downloaded = Path(hf_hub_download(
            repo_id=dataset_repo,
            repo_type="dataset",
            filename="studio_data/gf1-20160508/cog.tif",
            local_dir=str(tmp_dir),
            token=token,
        ))
        target_cog.parent.mkdir(parents=True, exist_ok=True)
        part = target_cog.parent / ".cog.tif.part"
        shutil.move(str(downloaded), str(part))
        os.replace(part, target_cog)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        shutil.rmtree(Path.home() / ".cache" / "huggingface", ignore_errors=True)
        print("GF-1 448MB cog.tif is now live!", flush=True)
    except Exception as exc:
        print(f"WARN: Background cog.tif sync skipped or pending: {exc}", flush=True)


def _watched_state_signature() -> dict[str, float]:
    sig: dict[str, float] = {}
    for p in [
        VAR_DIR / "cloud.db",
        VAR_DIR / "cloud.db-wal",
        STUDIO_DATA / "analysis.zip",
    ]:
        if p.is_file():
            sig[str(p)] = p.stat().st_mtime
    for folder in [
        VAR_DIR / "objects",
        VAR_DIR / "backups",
        VAR_DIR / "maintenance",
        STUDIO_DATA / "projects" / "rongcheng" / "permanent",
        STUDIO_DATA / "projects" / "rongcheng" / "results",
    ]:
        if folder.is_dir():
            for f in folder.rglob("*"):
                if f.is_file() and not f.name.startswith("."):
                    sig[str(f)] = f.stat().st_mtime
    return sig


def persistence_sync_loop() -> None:
    """Periodically back up runtime database & user files back to private dataset."""
    token = os.environ.get("HF_TOKEN", "").strip()
    dataset_repo = os.environ.get("TJ_DATA_REPO", "gugugg/tianjing-private-data").strip()
    if not token or not dataset_repo:
        return
    last_sig = _watched_state_signature()
    from huggingface_hub import CommitOperationAdd, HfApi
    api = HfApi(token=token)

    while True:
        time.sleep(25)
        try:
            cur_sig = _watched_state_signature()
            if cur_sig == last_sig:
                continue
            # Ignore pure worker_heartbeat writes unless non-DB files changed or 5 min passed
            changed_keys = {k for k in set(cur_sig) | set(last_sig) if cur_sig.get(k) != last_sig.get(k)}
            only_db = changed_keys <= {str(VAR_DIR / "cloud.db"), str(VAR_DIR / "cloud.db-wal")}
            if only_db:
                # Check if users/projects/files/jobs/logs/maintenance changed
                with sqlite3.connect(str(VAR_DIR / "cloud.db")) as conn:
                    counts = tuple(
                        conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                        for t in ("users", "projects", "files", "jobs", "logs")
                    )
                    m_val = conn.execute("SELECT value FROM system_state WHERE key='maintenance'").fetchone()
                db_fingerprint = (counts, m_val[0] if m_val else "")
                if getattr(persistence_sync_loop, "_last_dbfp", None) == db_fingerprint:
                    last_sig = cur_sig
                    continue
                persistence_sync_loop._last_dbfp = db_fingerprint  # type: ignore[attr-defined]

            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                ops = []
                # Safe SQLite backup
                snap_db = tmp_path / "cloud.db"
                s_c = sqlite3.connect(str(VAR_DIR / "cloud.db"))
                d_c = sqlite3.connect(str(snap_db))
                try:
                    s_c.backup(d_c)
                finally:
                    s_c.close()
                    d_c.close()
                ops.append(CommitOperationAdd(path_in_repo="var/cloud.db", path_or_fileobj=str(snap_db)))

                for k in changed_keys:
                    kp = Path(k)
                    if not kp.is_file() or kp.name in ("cloud.db", "cloud.db-wal", "cloud.db-shm"):
                        continue
                    if kp.is_relative_to(VAR_DIR):
                        rel = "var/" + kp.relative_to(VAR_DIR).as_posix()
                        ops.append(CommitOperationAdd(path_in_repo=rel, path_or_fileobj=str(kp)))
                    elif kp.is_relative_to(STUDIO_DATA):
                        rel = "studio_data/" + kp.relative_to(STUDIO_DATA).as_posix()
                        ops.append(CommitOperationAdd(path_in_repo=rel, path_or_fileobj=str(kp)))

                if ops:
                    api.create_commit(
                        repo_id=dataset_repo,
                        repo_type="dataset",
                        operations=ops,
                        commit_message="Auto-persist runtime state from Tianjing Cloud",
                    )
                    print(f"Auto-persisted {len(ops)} item(s) to private storage.", flush=True)
            last_sig = _watched_state_signature()
        except Exception as exc:
            print(f"WARN: Auto-persist cycle error: {exc}", flush=True)


class ProxyGatewayASGI:
    def __init__(self, inner, public_host: str, proxy_secret: str):
        self.inner = inner
        self.public_host_bytes = public_host.encode("latin1")
        self.proxy_secret = proxy_secret

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        raw_headers = scope.get("headers", [])

        given_secret = ""
        client_ip = None
        filtered = []
        for k, v in raw_headers:
            kl = k.lower()
            if kl == b"x-tj-proxy-secret":
                given_secret = v.decode("latin1", errors="ignore")
                continue
            if kl == b"x-tj-client-ip":
                client_ip = v.decode("latin1", errors="ignore").strip()
                continue
            if kl == b"host":
                continue
            filtered.append((k, v))

        authorized = bool(self.proxy_secret) and hmac.compare_digest(given_secret, self.proxy_secret)

        if not authorized:
            if path == "/api/health" and method in ("GET", "HEAD"):
                body = b'{"ok":true,"gateway":"ready"}'
                await send({
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                        (b"cache-control", b"no-store"),
                    ],
                })
                await send({"type": "http.response.body", "body": b"" if method == "HEAD" else body})
                return

            body = json.dumps({"detail": "请通过正式入口访问: https://" + self.public_host_bytes.decode()}, ensure_ascii=False).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return

        filtered.append((b"host", self.public_host_bytes))
        has_cl = any(k.lower() == b"content-length" for k, _ in filtered)
        if method in ("POST", "PATCH", "PUT") and not has_cl:
            chunks = []
            total = 0
            max_cap = 1025 * 1024 * 1024
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    return
                piece = msg.get("body", b"")
                if piece:
                    total += len(piece)
                    if total > max_cap:
                        body = json.dumps({"detail": "请求体长度无效或过大"}, ensure_ascii=False).encode("utf-8")
                        await send({
                            "type": "http.response.start",
                            "status": 413,
                            "headers": [(b"content-type", b"application/json; charset=utf-8"), (b"content-length", str(len(body)).encode())],
                        })
                        await send({"type": "http.response.body", "body": body})
                        return
                    chunks.append(piece)
                if not msg.get("more_body", False):
                    break
            full_body = b"".join(chunks)
            filtered.append((b"content-length", str(len(full_body)).encode("latin1")))
            sent = False
            async def replay_receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": full_body, "more_body": False}
                return await receive()
            receive_fn = replay_receive
        else:
            receive_fn = receive

        new_scope = dict(scope)
        new_scope["scheme"] = "https"
        new_scope["headers"] = filtered
        if client_ip:
            new_scope["client"] = (client_ip, 0)
        await self.inner(new_scope, receive_fn, send)


def main() -> None:
    public_host = os.environ.get("TJ_PUBLIC_HOST", "tianjing.netlify.app").strip()
    os.environ["TJ_ORIGIN"] = f"https://{public_host}"
    os.environ["TJ_DATA_DIR"] = str(VAR_DIR)
    os.environ["TJ_STUDIO_PORT"] = "4183"

    proxy_secret = seed_core_private_data()

    os.chdir(CLOUD_HOME)
    sys.path.insert(0, str(CLOUD_HOME))
    sys.path.insert(0, str(STUDIO_DIR))

    import db
    db.init()

    # Start Studio server in-process thread (saves ~180 MB RAM vs separate process!)
    import server as studio_server
    studio_httpd = studio_server.serve(4183)
    threading.Thread(target=studio_httpd.serve_forever, daemon=True, name="tj-studio").start()
    print("In-process Studio server listening on 127.0.0.1:4183", flush=True)

    # Start Worker loop in-process thread (saves ~100 MB RAM vs separate process!)
    import worker
    threading.Thread(target=worker.main, daemon=True, name="tj-worker").start()
    print("In-process Worker queue active", flush=True)

    # Start background 448MB GF-1 COG download & runtime state auto-persistence
    threading.Thread(target=download_heavy_cog_background, daemon=True, name="tj-cog-sync").start()
    threading.Thread(target=persistence_sync_loop, daemon=True, name="tj-persist").start()

    import app as cloud_app
    import uvicorn

    wrapped = ProxyGatewayASGI(cloud_app.app, public_host=public_host, proxy_secret=proxy_secret)
    port = int(os.environ.get("PORT", "10000"))
    uvicorn.run(wrapped, host="0.0.0.0", port=port, proxy_headers=False)


if __name__ == "__main__":
    main()
