"""Rank storage nodes consistently during seeding and repair."""
import hashlib


def placement_score(track_id, node_id):
    return hashlib.sha256(f"{track_id}:{node_id}".encode()).digest()
