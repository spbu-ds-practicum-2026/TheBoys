"""Regression tests for music storage using an isolated PostgreSQL schema."""
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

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
async def test_seed_publishes_two_ranked_replicas_and_keeps_pair(storage_db, monkeypatch):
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
        await seed_demo.main()
    assert len(files) == 1
    assert await pool.fetchval("SELECT count(*) FROM tracks") == 0
    assert await pool.fetchval("SELECT count(*) FROM replicas") == 0

    fail_second_write = False
    await seed_demo.main()
    track = await pool.fetchval("SELECT id FROM tracks")
    candidates = ("storage", "storage-2", "storage-3")
    expected = set(sorted(candidates, key=lambda node: placement_score(track, node))[-2:])
    assert set(files) == expected
    monkeypatch.setenv("NODE_ID", next(node for node in candidates if node not in expected))
    expected_visible_tracks = 1
    await seed_demo.main()
    await pool.execute("UPDATE replicas SET status = 'lost' WHERE track_id = $1", track)
    await seed_demo.main()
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
async def test_catalog_folder_publishes_multiple_tracks_once(storage_db, monkeypatch, tmp_path):
    pool, dsn, settings = storage_db
    (tmp_path / "catalog.csv").write_text(
        "file,title,artist,duration_s\none.mp3,First,Artist A,10\ntwo.mp3,Second,Artist B,12\n",
        encoding="utf-8",
    )
    files = {}
    for filename in ("one.mp3", "two.mp3"):
        (tmp_path / filename).write_bytes(filename.encode() * 500)

    async def connect(dsn):
        return await asyncpg.connect(dsn, server_settings=settings)

    async def handle(request):
        url = str(request.url)
        if request.method == "PUT":
            files[url] = await request.aread()
            return httpx.Response(201)
        return httpx.Response(206, content=files[url][1000:2000])

    monkeypatch.setattr(seed_demo, "asyncpg", SimpleNamespace(connect=connect))
    monkeypatch.setattr(seed_demo, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs),
    ))
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("INTERNAL_SECRET", "test")
    monkeypatch.setenv("MUSIC_CATALOG_DIR", str(tmp_path))
    await seed_demo.main()
    await seed_demo.main()
    rows = await pool.fetch("""
        SELECT title, artist, duration_s, count(DISTINCT r.node_id)
        FROM tracks t JOIN replicas r ON t.id = r.track_id
        WHERE r.status = 'active' GROUP BY t.id ORDER BY title
    """)
    assert [tuple(row) for row in rows] == [("First", "Artist A", 10, 2), ("Second", "Artist B", 12, 2)]
    assert len(files) == 4
