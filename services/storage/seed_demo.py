"""Install the bundled demo track after starting Compose."""
import asyncio
import hashlib
import os
from pathlib import Path
from uuid import UUID

import asyncpg
import httpx

from services.storage.placement import placement_score


async def seed_track(filename, title, artist, duration):
    audio = Path(__file__).with_name(filename).read_bytes()
    track = UUID(bytes=hashlib.sha256(audio).digest()[:16])
    headers = {"X-Internal-Secret": os.environ["INTERNAL_SECRET"]}

    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        async with conn.transaction():
            inserted = await conn.fetchval(
                """INSERT INTO tracks (id, title, artist, duration_s, size_bytes)
                   VALUES ($1, $3, $4, $5, $2)
                   ON CONFLICT (id) DO NOTHING RETURNING id""", track, len(audio), title, artist, duration,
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
                    part = await client.get(url, headers={"Range": "bytes=1000-1999"})
                    if part.status_code != 206 or part.content != audio[1000:2000]:
                        raise RuntimeError("Storage did not return the requested MP3 bytes")

            await conn.executemany(
                """INSERT INTO replicas (track_id, node_id) VALUES ($1, $2)
                   ON CONFLICT (track_id, node_id) DO UPDATE SET status = 'active'""",
                [(track, node["node_id"]) for node in nodes],
            )
    finally:
        await conn.close()
    node_ids = ", ".join(node["node_id"] for node in nodes)
    print(f"{title}: {track} on {node_ids}, Range verified, catalog ready")


async def main():
    await seed_track("demo.mp3", "Boysic Demo", "Boysic", 24)
    await seed_track("mayak.mp3", "Маяк", "Север", 8)


if __name__ == "__main__":
    asyncio.run(main())
