"""Cache operation lifetimes and shared status reads."""

from contextlib import contextmanager, nullcontext

from .cache import HealthCache


@contextmanager
def cache_operation(path, mode):
    cache = HealthCache(path)
    lock = (
        cache.publication_lock()
        if mode == "read"
        else cache.sync_lock()
        if mode == "sync"
        else nullcontext()
    )
    with lock:
        yield cache


def cache_status(cache, *, statuses_first=False):
    with cache.publication_lock():
        if statuses_first:
            statuses = cache.all_sync_status()
            summary = cache.global_inventory()
        else:
            summary = cache.global_inventory()
            statuses = cache.all_sync_status()
    return summary, statuses


def sync_status(cache):
    summary, states = cache_status(cache)
    return {
        "records": summary.get("records", 0),
        "manifests_with_records": summary.get("manifests_with_records", 0),
        "encrypted_records": summary.get("encrypted_records", 0),
        "records_with_files": summary.get("records_with_files", 0),
        "records_with_download_urls": summary.get("records_with_download_urls", 0),
        "sync_states_count": len(states),
        "sync_states": states,
    }


def refresh_status(cache):
    status = sync_status(cache)
    status["sync_in_progress"] = cache.sync_in_progress()
    return status
