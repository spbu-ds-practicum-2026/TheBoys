"""Internal HTTP service for immutable MP3 replicas."""
import asyncio
import errno
import hashlib
import logging
import os
import secrets
import sys
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse

async def register(pool, node_id, endpoint):
    await pool.execute(
        """INSERT INTO node_registry (node_id, role, endpoint_url)
           VALUES ($1, 'storage', $2)
           ON CONFLICT (node_id) DO UPDATE SET
               endpoint_url = EXCLUDED.endpoint_url,
               last_heartbeat = now(), status = 'alive'""",
        node_id, endpoint,
    )


def intact(path, size, track):
    try:
        with path.open("rb") as audio:
            if os.fstat(audio.fileno()).st_size != size:
                return False
            digest = hashlib.file_digest(audio, "sha256").digest()
        checksum = path.with_suffix(".sha256")
        if checksum.exists():
            return checksum.read_bytes() == digest
        # The original seed used the first 16 digest bytes as the track ID.
        return digest[:16] == track.bytes
    except FileNotFoundError:
        return False


async def recover_replicas(pool, node_id, *, startup=False):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT track_id, status FROM replicas WHERE node_id = $1
        """, node_id)
        known_here = {row["track_id"] for row in rows}
        candidates = {row["track_id"] for row in rows if startup or row["status"] == "lost"}
        # A rolled-back seed can leave an immutable blob outside the catalog.
        for path in root.glob("*"):
            try:
                track = UUID(path.name)
            except ValueError:
                continue
            if str(track) == path.name and track not in known_here:
                candidates.add(track)

        for track in candidates:
            async with conn.transaction():
                size = await conn.fetchval("SELECT size_bytes FROM tracks WHERE id=$1 FOR UPDATE", track)
                if size is None:
                    continue
                owners = await conn.fetch("""
                    SELECT node_id, status FROM replicas WHERE track_id=$1
                """, track)
                active = {r["node_id"] for r in owners if r["status"] == "active"}
                path = root / str(track)
                known = {r["node_id"] for r in owners}
                if node_id not in active and len(active) >= 2:
                    if node_id not in known:
                        path.unlink(missing_ok=True)
                        path.with_suffix(".sha256").unlink(missing_ok=True)
                    continue
                if node_id in active and not startup:
                    continue
                if node_id not in known:
                    continue
                valid = await asyncio.to_thread(intact, path, size, track)
                if not valid:
                    path.unlink(missing_ok=True)
                    path.with_suffix(".sha256").unlink(missing_ok=True)
                await conn.execute("""
                    UPDATE replicas SET status=$3 WHERE track_id=$1 AND node_id=$2
                """, track, node_id, "active" if valid else "lost")


async def heartbeat(pool, node_id, endpoint):
    while True:
        await asyncio.sleep(5)
        try:
            await register(pool, node_id, endpoint)
            await recover_replicas(pool, node_id)
        except Exception:
            logging.exception('Storage heartbeat failed')


@asynccontextmanager
async def lifespan(app):
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        yield
        return
    import asyncpg
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        app.state.pool = pool
        node_id = os.environ["NODE_ID"]
        endpoint = os.environ["NODE_ENDPOINT_URL"]
        await recover_replicas(pool, node_id, startup=True)
        await register(pool, node_id, endpoint)
        task = asyncio.create_task(heartbeat(pool, node_id, endpoint))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(lifespan=lifespan)
root = Path(os.environ.get("STORAGE_DIR", "blobs"))


def authorize(x_internal_secret: str = Header(default="")):
    expected = os.environ.get("INTERNAL_SECRET")
    if not expected or not secrets.compare_digest(x_internal_secret.encode(), expected.encode()):
        raise HTTPException(403)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/blobs/{track_id}", dependencies=[Depends(authorize)])
def read_blob(track_id: UUID):
    path = root / str(track_id)
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="audio/mpeg")


def _publish_blob(staging: Path, target: Path) -> None:
    """Atomically publish a complete file without replacing an existing replica."""
    if os.name == "nt":
        # Windows rename already fails when the destination exists.
        staging.rename(target)
        return
    if sys.platform == "linux":
        import ctypes

        rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
        if rename is not None:
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                               ctypes.c_char_p, ctypes.c_uint]
            at_fdcwd, rename_noreplace = -100, 1
            if rename(at_fdcwd, os.fsencode(staging), at_fdcwd,
                      os.fsencode(target), rename_noreplace) == 0:
                return
            code = ctypes.get_errno()
            if code not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise OSError(code, os.strerror(code), target)
    # Filesystems without no-replace rename: caller unlinks staging in finally.
    os.link(staging, target)


@app.put("/blobs/{track_id}", dependencies=[Depends(authorize)])
async def write_blob(
    track_id: UUID,
    request: Request,
    x_replication_job: int | None = Header(default=None),
    x_fencing_token: int | None = Header(default=None),
):
    root.mkdir(parents=True, exist_ok=True)
    target = root / str(track_id)
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as output:
        staging = Path(output.name)
    try:
        digest = hashlib.sha256()
        with staging.open("wb") as output:
            async for chunk in request.stream():
                output.write(chunk)
                digest.update(chunk)
        if x_replication_job is not None or x_fencing_token is not None:
            pool = getattr(request.app.state, "pool", None)
            if pool is None or x_replication_job is None or x_fencing_token is None:
                raise HTTPException(409, "Missing replication lease")
            current = await pool.fetchval(
                """SELECT id FROM jobs
                   WHERE id = $1 AND track_id = $2 AND fencing_token = $3
                     AND task_type = 'replicate' AND status = 'running'
                     AND lease_until > now()""",
                x_replication_job, track_id, x_fencing_token,
            )
            if current is None:
                raise HTTPException(409, "Replication lease expired")
        try:
            _publish_blob(staging, target)
            status = 201
        except FileExistsError:
            with target.open("rb") as existing:
                if hashlib.file_digest(existing, "sha256").digest() != digest.digest():
                    raise HTTPException(409, "Track already contains different audio")
            status = 204
        # Readers must see either the previous checksum or the complete new one.
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as checksum:
            checksum_tmp = Path(checksum.name)
        try:
            checksum_tmp.write_bytes(digest.digest())
            checksum_tmp.replace(target.with_suffix(".sha256"))
        finally:
            checksum_tmp.unlink(missing_ok=True)
        return Response(status_code=status)
    finally:
        staging.unlink(missing_ok=True)
