from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from services.storage.main import _publish_blob


def test_concurrent_publication_never_replaces_winner(tmp_path):
    target = tmp_path / "track"
    ready = Barrier(2)

    def publish(name):
        staging = tmp_path / name
        staging.write_bytes(name.encode())
        ready.wait(timeout=5)
        try:
            _publish_blob(staging, target)
            return name
        except FileExistsError:
            return None
        finally:
            staging.unlink(missing_ok=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, ["first", "second"]))
    assert results.count(None) == 1
    winner = next(name for name in results if name is not None)
    assert target.read_bytes() == winner.encode()
