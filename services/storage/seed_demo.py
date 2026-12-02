"""Install the prepared MP3 catalog after starting Compose."""
import asyncio
import csv
import hashlib
import os
from pathlib import Path
from uuid import UUID

import asyncpg
import httpx

from services.storage.placement import placement_score


async def install_track(conn, path, title, artist, duration):
    audio = path.read_bytes()
    if not audio:
        raise ValueError(f"Empty audio file: {path}")
    track = UUID(bytes=hashlib.sha256(audio).digest()[:16])
    headers = {"X-Internal-Secret": os.environ["INTERNAL_SECRET"]}
    async with conn.transaction():
        inserted = await conn.fetchval(
            """INSERT INTO tracks (id, title, artist, duration_s, size_bytes)
               VALUES ($1, $2, $3, $4, $5)
               ON CONFLICT (id) DO NOTHING RETURNING id""", track, title, artist, duration, len(audio),
        )
        active_ids = set()
        known_ids = set()
        if inserted is None:
            await conn.fetchval("SELECT id FROM tracks WHERE id = $1 FOR UPDATE", track)
            replicas = await conn.fetch("""
                SELECT node_id, status FROM replicas WHERE track_id = $1
            """, track)
            known_ids = {row["node_id"] for row in replicas}
            active_ids = {row["node_id"] for row in replicas if row["status"] == "active"}
            if len(active_ids) >= 2:
                print(f"{title}: {track} already in catalog")
                return

        live_nodes = await conn.fetch("""
            SELECT node_id, endpoint_url FROM node_registry
            WHERE role = 'storage' AND status = 'alive'
              AND last_heartbeat >= now() - interval '15 seconds'
        """)
        if active_ids.difference(node["node_id"] for node in live_nodes):
            print(f"{title}: {track} is awaiting replica recovery")
            return
        nodes = sorted(live_nodes, key=lambda node: (
            node["node_id"] in active_ids,
            node["node_id"] in known_ids,
            placement_score(track, node["node_id"]),
        ), reverse=True)[:2]
        if len(nodes) < 2:
            raise RuntimeError("At least two live storage nodes are required")

        async with httpx.AsyncClient(headers=headers) as client:
            for node in nodes:
                url = f"{node['endpoint_url']}/blobs/{track}"
                (await client.put(url, content=audio)).raise_for_status()
                start = min(1000, len(audio) - 1)
                end = min(start + 999, len(audio) - 1)
                part = await client.get(url, headers={"Range": f"bytes={start}-{end}"})
                if part.status_code != 206 or part.content != audio[start:end + 1]:
                    raise RuntimeError("Storage did not return the requested MP3 bytes")

        await conn.executemany(
            """INSERT INTO replicas (track_id, node_id) VALUES ($1, $2)
               ON CONFLICT (track_id, node_id) DO UPDATE SET status = 'active'""",
            [(track, node["node_id"]) for node in nodes],
        )
    node_ids = ", ".join(node["node_id"] for node in nodes)
    print(f"{title}: {track} on {node_ids}, Range verified, catalog ready")


async def main():
    directory = Path(os.environ.get("MUSIC_CATALOG_DIR", Path(__file__).parent))
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        with (directory / "catalog.csv").open(encoding="utf-8-sig", newline="") as manifest:
            for row in csv.DictReader(manifest):
                path = (directory / row["file"]).resolve()
                if not path.is_relative_to(directory.resolve()) or path.suffix.lower() != ".mp3":
                    raise ValueError(f"Invalid MP3 path on catalog row: {row['file']}")
                await install_track(conn, path, row["title"], row["artist"], int(row["duration_s"]))
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
