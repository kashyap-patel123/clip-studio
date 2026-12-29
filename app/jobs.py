"""Background job registry for the Flask UI."""
import threading
import time
import uuid

_jobs = {}
_lock = threading.Lock()


def create(meta):
    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "status": "queued",      # queued | running | done | error
        "stage": "Starting…",
        "progress": 0,
        "created": time.time(),
        "result": None,
        "error": None,
        **meta,
    }
    with _lock:
        _jobs[job_id] = job
    return job


def get(job_id):
    return _jobs.get(job_id)


def update(job_id, **fields):
    with _lock:
        job = _jobs.get(job_id)
        if job:
            job.update(fields)


def start(job_id, target, *args):
    threading.Thread(target=target, args=(job_id, *args), daemon=True).start()
