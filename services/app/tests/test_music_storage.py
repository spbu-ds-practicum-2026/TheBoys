"""Regression tests for music storage using an isolated PostgreSQL schema."""
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio

from services.storage import main as storage, repair_worker, seed_demo
from services.storage.placement import placement_score


@pytest_asyncio.fixture
async def storage_db():
    dsn = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not dsn:
        pytest.skip("Music storage tests require PostgreSQL")
    dsn = dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    schema = f"music_test_{uuid4().hex}"
    admin = await asyncpg.connect(dsn)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        settings = {"search_path": schema}
        async with asyncpg.create_pool(dsn, min_size=1, server_settings=settings) as pool:
            sql = Path(__file__).resolve().parents[3] / "infra/postgres/init.sql"
            await pool.execute(sql.read_text(encoding="utf-8"))
            for node in ("storage", "storage-2", "storage-3"):
                await storage.register(pool, node, f"http://{node}")
            yield pool, dsn, settings
    finally:
        try:
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        finally:
            await admin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("offline_first_holder", [False, True])
async def test_seed_publishes_two_ranked_replicas_and_keeps_pair(storage_db, monkeypatch, tmp_path, offline_first_holder):
    pool, dsn, settings = storage_db
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("INTERNAL_SECRET", "test-secret")
    files = {}
    fail_second_write = True
    expected_visible_tracks = 0

    async def connect(dsn):
        return await asyncpg.connect(dsn, server_settings=settings)

    async def handle(request):
        node = request.url.host
        assert await pool.fetchval("SELECT count(*) FROM tracks") == expected_visible_tracks
        if request.method == "PUT":
            if fail_second_write and files and node not in files:
                return httpx.Response(503)
            files[node] = await request.aread()
            return httpx.Response(201)
        assert request.headers["Range"] == "bytes=1000-1999"
        return httpx.Response(206, content=files[node][1000:2000])

    monkeypatch.setattr(seed_demo, "asyncpg", SimpleNamespace(connect=connect))
    monkeypatch.setattr(seed_demo, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(handle), **kwargs,
        ),
    ))
    with pytest.raises(httpx.HTTPStatusError):
        await seed_demo.seed_track("demo.mp3", "Boysic Demo", "Boysic", 24)
    assert len(files) == 1
    assert await pool.fetchval("SELECT count(*) FROM tracks") == 0
    assert await pool.fetchval("SELECT count(*) FROM replicas") == 0

    first_holder = next(iter(files))
    if offline_first_holder:
        await pool.execute("UPDATE node_registry SET status='dead' WHERE node_id=$1", first_holder)
    fail_second_write = False
    await seed_demo.seed_track("demo.mp3", "Boysic Demo", "Boysic", 24)
    track = await pool.fetchval("SELECT id FROM tracks")
    candidates = ("storage", "storage-2", "storage-3")
    if offline_first_holder:
        monkeypatch.setattr(storage, "root", tmp_path)
        (tmp_path / str(track)).write_bytes(files[first_holder])
        await storage.recover_replicas(pool, first_holder, startup=True)
        assert not (tmp_path / str(track)).exists()
        del files[first_holder]
    available = [n for n in candidates if not offline_first_holder or n != first_holder]
    expected = set(sorted(available, key=lambda node: placement_score(track, node))[-2:])
    assert set(files) == expected
    monkeypatch.setenv("NODE_ID", next(node for node in candidates if node not in expected))
    expected_visible_tracks = 1
    await seed_demo.seed_track("demo.mp3", "Boysic Demo", "Boysic", 24)
    await pool.execute("UPDATE replicas SET status = 'lost' WHERE track_id = $1", track)
    await seed_demo.seed_track("demo.mp3", "Boysic Demo", "Boysic", 24)
    assert set(files) == expected
    rows = await pool.fetch("SELECT node_id FROM replicas WHERE status = 'active'")
    assert {row["node_id"] for row in rows} == expected


async def add_track(pool, copies):
    track = uuid4()
    await pool.execute(
        "INSERT INTO tracks (id, title, artist, duration_s, size_bytes) VALUES ($1, 'Test', 'Test', 1, 4)",
        track,
    )
    await pool.executemany(
        "INSERT INTO replicas (track_id, node_id, status) VALUES ($1, $2, $3)",
        [(track, node, status) for node, status in copies],
    )
    return track


@pytest.mark.asyncio
async def test_worker_reclaims_job_and_retries_without_target(storage_db, monkeypatch):
    pool, _, _ = storage_db
    track = await add_track(pool, [("storage", "active")])
    first_job = await repair_worker.claim(pool, "worker-one")
    await pool.execute("UPDATE node_registry SET status = 'dead' WHERE node_id <> 'storage'")
    await repair_worker.repair(pool, None, first_job)
    assert await pool.fetchval("SELECT status FROM jobs") == "running"

    await pool.execute("UPDATE jobs SET lease_until = now() - interval '1 second'")
    await storage.register(pool, "storage-2", "http://storage-2")
    second_job = await repair_worker.claim(pool, "worker-two")
    assert second_job["id"] == first_job["id"]
    assert second_job["fencing_token"] == first_job["fencing_token"] + 1

    async def copy_track(client, track_id, source, target, job):
        assert track_id == track
        assert source == "http://storage"
        assert target == "http://storage-2"
        await pool.execute("UPDATE node_registry SET status = 'dead' WHERE node_id = 'storage-2'")

    monkeypatch.setattr(repair_worker, "copy_track", copy_track)
    await repair_worker.repair(pool, None, second_job)
    assert await pool.fetchval("SELECT status FROM jobs") == "running"
    assert await pool.fetchval("SELECT count(*) FROM replicas WHERE status = 'active'") == 1

    await storage.register(pool, "storage-2", "http://storage-2")

    async def successful_copy(client, track_id, source, target, job):
        assert track_id == track

    monkeypatch.setattr(repair_worker, "copy_track", successful_copy)
    await repair_worker.repair(pool, None, first_job)
    assert await pool.fetchval("SELECT status FROM jobs") == "running"
    assert await pool.fetchval("SELECT count(*) FROM replicas WHERE status = 'active'") == 1
    await repair_worker.repair(pool, None, second_job)
    assert await pool.fetchval("SELECT status FROM jobs") == "completed"
    assert await pool.fetchval("SELECT count(*) FROM replicas WHERE status = 'active'") == 2


@pytest.mark.asyncio
async def test_returning_storage_reactivates_only_two_intact_replicas(storage_db, monkeypatch, tmp_path):
    pool, _, _ = storage_db
    track = await add_track(pool, [(node, "lost") for node in ("storage", "storage-2", "storage-3")])
    monkeypatch.setattr(storage, "root", tmp_path)
    path = tmp_path / str(track)
    path.write_bytes(b"bad")
    await storage.recover_replicas(pool, "storage-3")
    assert await pool.fetchval("SELECT count(*) FROM replicas WHERE status = 'active'") == 0

    path.write_bytes(b"mp3!")
    path.with_suffix(".sha256").write_bytes(hashlib.sha256(b"mp3!").digest())
    await storage.recover_replicas(pool, "storage")
    await storage.recover_replicas(pool, "storage-2")
    await storage.recover_replicas(pool, "storage-3")
    rows = await pool.fetch("SELECT node_id FROM replicas WHERE status = 'active'")
    assert {row["node_id"] for row in rows} == {"storage", "storage-2"}
    monkeypatch.setenv("INTERNAL_SECRET", "storage-test")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=storage.app), base_url="http://storage",
    ) as client:
        response = await client.get(
            f"/blobs/{track}", headers={"Range": "bytes=1-2", "X-Internal-Secret": "storage-test"},
        )
    assert response.status_code == 206
    assert response.content == b"p3"

    await pool.execute("INSERT INTO jobs (task_type, track_id) VALUES ('replicate', $1)", track)
    job = await repair_worker.claim(pool, "worker-one")
    await repair_worker.repair(pool, None, job)
    assert await pool.fetchval("SELECT status FROM jobs") == "completed"

@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["empty-volume", "same-size-corruption"])
async def test_fast_return_repairs_and_serves_two_full_files(storage_db, tmp_path, monkeypatch, damage):
    pool, _, _ = storage_db
    track = await add_track(pool, [("storage", "active"), ("storage-2", "active")])
    audio = b"mp3!"
    await pool.execute("UPDATE node_registry SET status='dead' WHERE node_id='storage-3'")
    monkeypatch.setenv("INTERNAL_SECRET", "test")
    monkeypatch.setattr(storage.app.state, "pool", pool, raising=False)
    for node in ("storage", "storage-2"):
        directory = tmp_path / node
        directory.mkdir()
        (directory / str(track)).write_bytes(audio)
        (directory / f"{track}.sha256").write_bytes(hashlib.sha256(audio).digest())
    path = directory / str(track)
    if damage == "empty-volume":
        path.unlink()
        path.with_suffix(".sha256").unlink()
    else:
        path.write_bytes(bytes(len(audio)))
    monkeypatch.setattr(storage, "root", directory)
    await storage.recover_replicas(pool, "storage-2", startup=True)
    job = await repair_worker.claim(pool, "worker-test")
    assert job["track_id"] == track

    async def route(request):
        monkeypatch.setattr(storage, "root", tmp_path / request.url.host)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=storage.app)) as node_client:
            return await node_client.request(request.method, str(request.url), headers=request.headers,
                                             content=await request.aread())

    async with httpx.AsyncClient(transport=httpx.MockTransport(route), headers={"X-Internal-Secret": "test"}) as client:
        await repair_worker.repair(pool, client, job)
        nodes = await pool.fetch("SELECT node_id FROM replicas WHERE track_id=$1 AND status='active'", track)
        assert len(nodes) == 2
        for row in nodes:
            response = await client.get(f"http://{row['node_id']}/blobs/{track}")
            assert response.status_code == 200 and response.content == audio

@pytest.mark.asyncio
async def test_retry_after_checksum_failure_survives_restart(storage_db, monkeypatch, tmp_path):
    pool, dsn, settings = storage_db
    track = await add_track(pool, [("storage", "active")])
    audio = b"mp3!"
    blob = tmp_path / str(track)
    checksum = blob.with_suffix(".sha256")
    monkeypatch.setattr(storage, "root", tmp_path)
    monkeypatch.setenv("INTERNAL_SECRET", "test")
    headers = {"X-Internal-Secret": "test"}
    transport = httpx.ASGITransport(app=storage.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://storage", headers=headers) as client:
        replace = Path.replace

        def fail_checksum(path, target):
            if target == checksum:
                raise OSError("injected checksum failure")
            return replace(path, target)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "replace", fail_checksum)
            assert (await client.put(f"/blobs/{track}", content=audio)).status_code == 500
        assert blob.read_bytes() == audio and not checksum.exists()
        assert (await client.put(f"/blobs/{track}", content=audio)).status_code == 204
        assert checksum.read_bytes() == hashlib.sha256(audio).digest()

    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("NODE_ID", "storage")
    monkeypatch.setenv("NODE_ENDPOINT_URL", "http://storage")
    create_pool = asyncpg.create_pool
    monkeypatch.setattr(asyncpg, "create_pool", lambda *args, **kwargs: create_pool(
        *args, server_settings=settings, **kwargs,
    ))
    async with storage.app.router.lifespan_context(storage.app):
        assert await pool.fetchval("SELECT status FROM replicas WHERE track_id=$1", track) == "active"
        async with httpx.AsyncClient(transport=transport, base_url="http://storage", headers=headers) as client:
            response = await client.get(f"/blobs/{track}")
            assert response.status_code == 200 and response.content == audio


@pytest.mark.asyncio
async def test_hash_placement_selects_explicit_distinct_pairs_for_fixed_tracks(storage_db, monkeypatch, tmp_path):
    """
    Verify deterministic hash-based placement across 3 live storage nodes using two fixed
    track IDs with explicitly hardcoded (independent of placement_score) distinct holder pairs:
    - Track 1 -> {"storage", "storage-2"} (excluding "storage-3")
    - Track 2 -> {"storage-3", "storage"} (excluding "storage-2")
    Routes PUT/GET through the real storage.app service with isolated per-node directories,
    verifies PUT recipients and active rows in replicas, then reads back the full files from
    each expected node via GET /blobs/{track_id} and compares byte-for-byte with the originals.
    """
    pool, dsn, settings = storage_db
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("INTERNAL_SECRET", "test-secret")
    monkeypatch.setattr(storage.app.state, "pool", pool, raising=False)

    all_nodes = ("storage", "storage-2", "storage-3")
    for node in all_nodes:
        (tmp_path / node).mkdir()

    # Precomputed fixed audio payloads and their SHA-256[:16] UUIDs + expected holder pairs
    # across live nodes ("storage", "storage-2", "storage-3") — explicitly fixed without
    # calling placement_score so regressions in placement_score cannot mask themselves.
    fixtures = [
        (
            UUID("27eafd39-388f-2df9-a70a-ca06a70c6a2e"),
            b"boysic-hash-placement-sample-04-" * 80,
            {"storage", "storage-2"},
        ),
        (
            UUID("7bc3313a-f077-3a68-beda-298c8344e021"),
            b"boysic-hash-placement-sample-01-" * 80,
            {"storage-3", "storage"},
        ),
    ]
    assert fixtures[0][2] != fixtures[1][2]

    put_targets_by_track: dict[UUID, set[str]] = {}

    async def connect(connect_dsn):
        return await asyncpg.connect(connect_dsn, server_settings=settings)

    async def route_to_storage_app(request):
        node = request.url.host
        assert node in all_nodes, f"Unexpected storage node host: {node}"
        prefix = "/blobs/"
        assert request.url.path.startswith(prefix), f"Unexpected storage path: {request.url.path}"
        tid = UUID(request.url.path[len(prefix):])
        if request.method == "PUT":
            put_targets_by_track.setdefault(tid, set()).add(node)
        monkeypatch.setattr(storage, "root", tmp_path / node)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=storage.app)) as node_client:
            return await node_client.request(
                request.method,
                str(request.url),
                headers=request.headers,
                content=await request.aread(),
            )

    monkeypatch.setattr(seed_demo, "asyncpg", SimpleNamespace(connect=connect))
    monkeypatch.setattr(seed_demo, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(route_to_storage_app), **kwargs,
        ),
    ))

    for expected_tid, payload, _ in fixtures:
        monkeypatch.setattr(
            seed_demo,
            "Path",
            lambda *_args, data=payload: SimpleNamespace(
                with_name=lambda _name: SimpleNamespace(read_bytes=lambda: data),
            ),
        )
        await seed_demo.seed_track("demo.mp3", "Boysic Demo", "Boysic", 24)
        exists = await pool.fetchval("SELECT true FROM tracks WHERE id = $1", expected_tid)
        assert exists is True, f"Expected fixed track ID {expected_tid} to be inserted into tracks"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(route_to_storage_app),
        headers={"X-Internal-Secret": "test-secret"},
    ) as reader:
        for expected_tid, payload, expected_pair in fixtures:
            # 1. Verify exact HTTP PUT file write recipients
            written_nodes = put_targets_by_track.get(expected_tid, set())
            assert written_nodes == expected_pair, (
                f"Track {expected_tid}: expected PUT writes on {expected_pair}, got {written_nodes}"
            )

            # 2. Verify exact 2 active replica rows in PostgreSQL
            rows = await pool.fetch(
                "SELECT node_id, status FROM replicas WHERE track_id = $1",
                expected_tid,
            )
            active_nodes = {row["node_id"] for row in rows if row["status"] == "active"}
            assert len(rows) == 2 and active_nodes == expected_pair, (
                f"Track {expected_tid}: expected 2 active replicas on {expected_pair}, got {rows}"
            )

            # 3. Read back full blobs from each expected holder node and verify byte-exact equality
            for node in sorted(expected_pair):
                resp = await reader.get(f"http://{node}/blobs/{expected_tid}")
                assert resp.status_code == 200, (
                    f"Track {expected_tid}: expected HTTP 200 reading from {node}, got {resp.status_code}"
                )
                assert resp.content == payload, (
                    f"Track {expected_tid}: byte mismatch when reading back from {node}"
                )

            # 4. Confirm excluded 3rd node does not hold the file (404)
            for excluded_node in sorted(set(all_nodes) - expected_pair):
                missing_resp = await reader.get(f"http://{excluded_node}/blobs/{expected_tid}")
                assert missing_resp.status_code == 404, (
                    f"Track {expected_tid}: excluded node {excluded_node} unexpectedly returned {missing_resp.status_code}"
                )
