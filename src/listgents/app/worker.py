"""Background worker: claims queued jobs from the `jobs` table and runs them.

Run as its own process in production (`listgents worker`). In dev mode the web
service starts one in a thread so a single command runs everything.
"""

from __future__ import annotations

import logging
import threading
import time
import traceback
from datetime import timedelta

from sqlalchemy import select, update

from listgents.app.db import Database, InquiryRow, Job, VendorMessage, log_event, now
from listgents.app.vendor_inbox import process_vendor_reply
from listgents.app.service import Services, process_inquiry

log = logging.getLogger("listgents.worker")
MAX_ATTEMPTS = 3


def claim(db, dialect: str) -> Job | None:
    stmt = (select(Job).where(Job.status == "queued", Job.run_after <= now())
            .order_by(Job.id).limit(1))
    if dialect == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    job = db.scalar(stmt)
    if job is None:
        return None
    # Compare-and-set so two workers (or the dev "run now" button) never take the same job.
    claimed = db.execute(update(Job).where(Job.id == job.id, Job.status == "queued")
                         .values(status="running", attempts=Job.attempts + 1, updated_at=now()))
    db.commit()
    if claimed.rowcount != 1:
        return None
    db.refresh(job)
    return job


def run_job(db, svc: Services, job: Job) -> None:
    try:
        if job.kind == "process_inquiry":
            process_inquiry(db, svc, job.ref_id)
        elif job.kind == "process_vendor_reply":
            process_vendor_reply(db, svc, job.ref_id)
        elif job.kind == "review_listing":
            from listgents.app.memory import review_listing

            review_listing(db, svc, job.ref_id)
        else:
            raise ValueError(f"Unknown job kind {job.kind}")
        job = db.get(Job, job.id)
        job.status = "done"
        db.commit()
    except Exception as e:
        db.rollback()
        job = db.get(Job, job.id)
        job.last_error = f"{type(e).__name__}: {e}"[:1000]
        log.error("job %s failed: %s\n%s", job.id, e, traceback.format_exc())
        if job.attempts >= MAX_ATTEMPTS:
            job.status = "failed"
            row = db.get(InquiryRow, job.ref_id) if job.kind == "process_inquiry" else None
            if row:
                row.status = "error"
                row.error = job.last_error
                log_event(db, "processing_failed", "worker", row.realtor_id, row.id, error=job.last_error)
            vm = db.get(VendorMessage, job.ref_id) if job.kind == "process_vendor_reply" else None
            if vm:  # never lose a vendor's message: hand it to the realtor
                vm.status, vm.error = "review", job.last_error
                vm.outcome = "Couldn't read this one automatically. Please take a look."
                log_event(db, "processing_failed", "worker", vm.realtor_id, None, vendor_message_id=vm.id,
                          error=job.last_error)
        else:
            job.status = "queued"
            job.run_after = now() + timedelta(seconds=10 * 3 ** (job.attempts - 1))
        db.commit()


def run_once(database: Database, svc: Services, max_jobs: int = 50) -> int:
    done = 0
    dialect = database.engine.dialect.name
    while done < max_jobs:
        with database.session() as db:
            job = claim(db, dialect)
            if job is None:
                break
            run_job(db, svc, job)
            done += 1
    return done


def run_sweep(database: Database, svc: Services) -> None:
    from listgents.app.coordinator import close_finished
    from listgents.app.proactive import sweep

    with database.session() as db:
        report = sweep(db, svc)
        closed = close_finished(db)
        db.commit()
    if closed:
        log.info("closed %s finished listing(s)", closed)
    if report.created or report.resolved:
        log.info("proactive sweep: %s", report.summary())


def run_forever(database: Database, svc: Services, poll_seconds: float = 1.0,
                stop: threading.Event | None = None) -> None:
    stop = stop or threading.Event()
    every = svc.cfg.sweep_minutes * 60
    last_sweep = 0.0
    log.info("worker started (llm=%s, proactive sweep %s)", "live" if svc.cfg.llm_live else "mock",
             f"every {svc.cfg.sweep_minutes} min" if every else "off")
    while not stop.is_set():
        try:
            n = run_once(database, svc)
        except Exception:
            log.exception("worker loop error")
            n = 0
        if every and time.monotonic() - last_sweep >= every:
            last_sweep = time.monotonic()
            try:
                run_sweep(database, svc)
            except Exception:
                log.exception("proactive sweep error")
        if n == 0:
            stop.wait(poll_seconds)


def start_thread(database: Database, svc: Services) -> tuple[threading.Thread, threading.Event]:
    stop = threading.Event()
    t = threading.Thread(target=run_forever, args=(database, svc), kwargs={"stop": stop},
                         name="listgents-worker", daemon=True)
    t.start()
    return t, stop
