"""Worker telemetry, independent of queue intent and long-running model calls."""
import datetime as dt
import os
import threading
import uuid

from . import db

HEARTBEAT_SECONDS = 5
STALE_SECONDS = 45


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def snapshot(conn, now=None):
    row = conn.execute("SELECT * FROM worker_runtime WHERE id=1").fetchone()
    if not row:
        return {"state": "offline", "stage": "not_started", "heartbeat_at": None,
                "detail": "No worker heartbeat recorded. Start AutoApply to run the search."}
    value = dict(row)
    value.pop("run_id", None)
    now = now or dt.datetime.now(dt.timezone.utc)
    age = max(0, (now - dt.datetime.fromisoformat(value["heartbeat_at"])).total_seconds())
    value["heartbeat_age_seconds"] = int(age)
    value["state"] = ("offline" if value["stopped_at"] else
                      "unresponsive" if age > STALE_SECONDS else "online")
    if value["state"] != "offline" and not _alive(value.get("pid")):
        # Killed without shutting down (Stop script, reboot): it is gone, not hung.
        value["state"] = "offline"
        value["detail"] = "The worker stopped without shutting down. Start it again."
    return value


def _alive(pid) -> bool:
    """Whether a process with this id still exists (unknown -> assume alive)."""
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return True
    import ctypes
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == 259                          # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


class Reporter:
    def __init__(self, path):
        self.conn = db.connect(path)
        self.run_id = uuid.uuid4().hex
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        now = timestamp()
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            previous = snapshot(self.conn)
            if previous["state"] == "online":
                raise RuntimeError("A worker is already reporting for this database")
            self.conn.execute(
                "INSERT INTO worker_runtime (id,run_id,pid,started_at,heartbeat_at,stage) "
                "VALUES (1,?,?,?,?, 'starting') ON CONFLICT(id) DO UPDATE SET "
                "run_id=excluded.run_id,pid=excluded.pid,started_at=excluded.started_at,"
                "heartbeat_at=excluded.heartbeat_at,stopped_at=NULL,stage='starting',"
                "detail=NULL,job_id=NULL,next_pass_at=NULL",
                (self.run_id, os.getpid(), now, now))
        self.thread = threading.Thread(target=self._heartbeat, daemon=True, name="worker-heartbeat")
        self.thread.start()
        return self

    def _heartbeat(self):
        while not self.stop_event.wait(HEARTBEAT_SECONDS):
            try:
                self.update()
            except Exception:
                # A blocked database must show a stale heartbeat, never fake health.
                pass

    def update(self, stage=None, detail=None, job_id=None, *, finished=False, next_pass_at=None):
        with self.lock:
            fields = {"heartbeat_at": timestamp()}
            if stage is not None:
                fields.update(stage=stage, detail=detail, job_id=job_id, next_pass_at=next_pass_at)
            if finished:
                fields["last_pass_at"] = timestamp()
            with self.conn:
                self.conn.execute("UPDATE worker_runtime SET " +
                                  ",".join(f"{key}=?" for key in fields) +
                                  " WHERE id=1 AND run_id=?", (*fields.values(), self.run_id))

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=35)
        with self.lock:
            with self.conn:
                self.conn.execute("UPDATE worker_runtime SET stopped_at=?,heartbeat_at=? "
                                  "WHERE id=1 AND run_id=?", (timestamp(), timestamp(), self.run_id))
            self.conn.close()
