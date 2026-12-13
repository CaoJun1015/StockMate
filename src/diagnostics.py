"""Local diagnostic events. No Qt or business database dependencies."""
from __future__ import annotations

import collections
from functools import lru_cache, wraps
import contextvars
from contextlib import contextmanager
import hashlib
import json
import logging
import os
import platform
import queue
import re
import stat
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from src.version import APP_VERSION

session = None
span = contextvars.ContextVar("span", default=(None, None))
refresh_details = contextvars.ContextVar("refresh_details", default=None)
refresh_reason = contextvars.ContextVar("refresh_reason", default="manual")
action = contextvars.ContextVar("action", default=("", None))
EVENTS = set("session.started session.closed action.started action.completed validation.completed supplier.resolved transaction.started transaction.completed refresh.requested refresh.started refresh.completed query.completed error database.selected database.path_changed migration.started migration.completed restore.started restore.completed state.changed background.pending logger.events_dropped".split())
RESULTS = set("started success failed rejected ignored cancelled partial_success incomplete unknown committed rolled_back selected exact_match created skipped passed enabled disabled".split())
ACTIONS = set("startup receipt shipment receipt_payment supplier_payment sale_return purchase_return shipment_detail sn_lookup refresh restore migration export background".split())
ERROR_TEXT = {
    "NO_SELECTION": "缺少选择", "INVALID_ORDER_STATE": "订单状态不允许",
    "SUPPLIER_NAME_ID_MISMATCH": "供应商选择与名称不一致", "SUPPLIER_AMBIGUOUS": "供应商存在重名",
    "SUPPLIER_DELETED": "供应商已删除或不可用", "INSUFFICIENT_STOCK": "库存不足",
    "SN_INVALID": "序列号校验失败", "DB_READONLY": "数据库只读", "DB_LOCKED": "数据库被占用",
    "DB_MIGRATION_FAILED": "数据库迁移失败", "DB_VERSION_NEWER": "需要支持更高数据库版本的程序",
    "DB_PATH_CHANGED": "本次观察到的数据库位置发生变化", "REFRESH_FAILED": "页面刷新失败",
    "BACKGROUND_TASK_FAILED": "后台任务失败", "UNEXPECTED_EXCEPTION": "未预期异常",
    "REFRESH_DEFERRED": "页面未显示，切换时刷新",
    "UNCHANGED_FILTER": "筛选条件未变化", "LOG_WRITE_FAILED": "诊断记录受限", "EXPORT_FAILED": "诊断包导出失败",
    "INSTANCE_BUSY": "已有实例运行", "LOCK_FAILED": "无法取得实例锁",
}
CODES = set(ERROR_TEXT)
HEX = re.compile("[0-9a-f]{32}")
LOG_NAME = re.compile(r"diagnostic_([0-9a-f]{32})_0\.jsonl(?:\.\d+)?")
ROOT = Path(__file__).resolve().parents[1]
EXCEPTIONS = set("RuntimeError ValueError TypeError IntegrityError OperationalError DatabaseError PermissionError OSError ImportError ModuleNotFoundError DatabaseMigrationError NewerDatabaseError DatabaseRestoreError ServiceError AssertionError".split())


def build_info():
    if getattr(sys, "frozen", False):
        return json.loads((Path(sys._MEIPASS) / "build_info.json").read_text(encoding="utf-8"))
    return {"app_version": APP_VERSION, "build_id": "development"}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def safe_file(path):
    # Reject reparse points including parent junctions.
    return not any(getattr(p.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                   or p.is_symlink() for p in (path, *path.parents))


def safe_event(raw):
    if not isinstance(raw, dict) or raw.get("event") not in EVENTS or raw.get("result") not in RESULTS:
        raise ValueError("invalid event")
    out = {k: raw[k] for k in ("session_id", "event_id") if HEX.fullmatch(str(raw.get(k)))}
    if len(out) != 2 or type(raw.get("seq")) != int or raw["seq"] < 1:
        raise ValueError("invalid identity")
    stamp = datetime.fromisoformat(raw["timestamp_utc"])
    if stamp.tzinfo is None:
        raise ValueError("missing offset")
    event = raw["event"]
    out.update(schema_version=1, timestamp_utc=stamp.astimezone(timezone.utc).isoformat(),
               timestamp_local=stamp.astimezone().isoformat(), event=event, seq=raw["seq"],
               phase=event.split(".")[0], result=raw["result"],
               level="ERROR" if raw["result"] in ("unknown", "failed") else "INFO")
    for key, choices in (("action", ACTIONS), ("error_code", CODES), ("exception_type", EXCEPTIONS),
                         ("trigger", {"manual", "tab", "notification", "startup"}),
                         ("db_source", {"env_override", "source", "local_appdata", "portable", "manual"})):
        out[key] = raw.get(key) if raw.get(key) in choices else None
    for key, choices in (("page", {"RecordTab", "QuotePanel", "ProductTab", "FinanceTab", "BatchDialog"}),
                         ("control", {"shipment", "receipt_payment", "sale_return", "shipment_detail", "sn_lookup"})):
        if raw.get(key) in choices:
            out[key] = raw[key]
    for key in ("action_id", "db_token", "span_id", "parent_span_id"):
        out[key] = raw.get(key) if HEX.fullmatch(str(raw.get(key))) else None
    for key in ("entity_id", "actual_schema", "supported_schema", "dropped", "row_count", "duration_ms"):
        if type(raw.get(key)) is int and 0 <= raw[key] <= 2**63-1:
            out[key] = raw[key]
    for key in ("name_matches", "enabled"):
        if type(raw.get(key)) is bool:
            out[key] = raw[key]
    for key, pattern in (("app_version", r"\d{1,3}\.\d{1,3}\.\d{1,3}"), ("build_id", r"development|[0-9a-f]{32}")):
        out[key] = raw.get(key) if re.fullmatch(pattern, str(raw.get(key))) else None
    if raw.get("transaction_state") in ("not_started", "committed", "rolled_back", "unknown"):
        out["transaction_state"] = raw["transaction_state"]
    out["frames"] = []
    for frame in raw.get("frames", [])[:24]:
        # Only code locations from shipped modules and identifiers in their bytecode.
        module, function, line = frame
        if (module, function) in code_locations() and type(line) is int:
            out["frames"].append([module, function, line])
    return out


@lru_cache(maxsize=1)
def code_locations():
    if getattr(sys, "frozen", False):
        return set(map(tuple, build_info()["locations"]))
    import ast
    locations = set()
    for path in (ROOT / "src").rglob("*.py"):
        module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
        locations.add((module, "<module>"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                locations.add((module, node.name))
    return locations


class PriorityQueue(queue.Queue):
    def offer(self, row):
        terminal = lambda item: item["event"] in ("action.completed", "transaction.completed", "session.closed", "error")
        with self.not_full:
            lost = self._qsize() >= self.maxsize
            if lost:
                if not terminal(row):
                    return 1
                for index, previous in enumerate(self.queue):
                    if not terminal(previous):
                        del self.queue[index]
                        self.unfinished_tasks -= 1
                        break
                else:
                    return 1
            self._put(row)
            self.unfinished_tasks += 1
            self.not_empty.notify()
            return int(lost)


class Lease:
    def __init__(self, path):
        import msvcrt
        self.stream = path.open("a+b")
        self.stream.seek(0)
        try:
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.stream.close()
            raise

    def close(self):
        self.stream.close()


class Storage(RotatingFileHandler):
    def doRollover(self):
        super().doRollover()
        self.cleanup()

    def handleError(self, record):
        raise OSError("diagnostic write failed")


class Recorder:
    def __init__(self, directory=None):
        self.id = uuid.uuid4().hex
        self.info = build_info()
        code_locations()  # Warm the code allowlist before UI operations.
        self.seq = self.dropped = self.processed_seq = self.reported_drops = 0
        self.first_drop = None
        self.recent = collections.deque(maxlen=500)
        self.pending = PriorityQueue(5000)
        self.previous_incomplete = False
        self.lease = None
        self.guard = threading.Lock()
        self.stopping = threading.Event()
        self.directory = self.handler = None
        self.database = {"availability": "unknown"}
        self.environment = {}
        self.restricted = False
        locations = [directory] if directory else [
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "StockMate/diagnostics",
            Path(tempfile.gettempdir()) / "StockMate/diagnostics"]
        for path in locations:
            try:
                path = Path(path).absolute()
                if path.parent.exists() and not safe_file(path.parent):
                    continue
                path.mkdir(parents=True, exist_ok=True)
                if not safe_file(path):
                    continue
                self.lease = Lease(path / f"session_{self.id}.lock")
                self.handler = Storage(path / f"diagnostic_{self.id}_0.jsonl", maxBytes=5*1024**2,
                                       backupCount=20, encoding="utf-8")
                self.directory = path
                self.handler.cleanup = self.cleanup
                self.cleanup()
                break
            except OSError:
                if self.lease:
                    self.lease.close()
                    self.lease = None
                self.restricted = True
        self.restricted = self.restricted or self.handler is None
        self.worker = threading.Thread(target=self._write, daemon=True)
        self.worker.start()
        self.record("session.started", "started")

    def cleanup(self):
        candidates = []
        total = 0
        now = time.time()
        for path in self.directory.iterdir():
            match = LOG_NAME.fullmatch(path.name)
            if match:
                try:
                    if safe_file(path):
                        info = path.stat()
                        total += info.st_size
                        candidates.append((info.st_mtime, info.st_size, path, match[1]))
                except OSError:
                    continue
        for stamp, size, path, sid in sorted(candidates):
            if sid == self.id:
                continue
            lease_path = self.directory / f"session_{sid}.lock"
            try:
                abandoned = lease_path.exists()
                if abandoned and not safe_file(lease_path):
                    continue
                lease = Lease(lease_path)
                try:
                    if abandoned:
                        self.previous_incomplete = True
                    if now - stamp > 14 * 86400 or total > 100 * 1024**2:
                        path.unlink()
                        total -= size
                finally:
                    lease.close()
                    lease_path.unlink(missing_ok=True)
            except OSError:
                continue

    def record(self, event, result, *, exc=None, **fields):
        try:
            if self.stopping.is_set():
                return None
            name, identity = action.get()
            fields["span_id"], fields["parent_span_id"] = span.get()
            if event == "action.completed" and name != "refresh":
                fields["transaction_state"] = transaction_state.get() or "not_started"
            if exc is not None:
                fields["exception_type"] = type(exc).__name__
                frames = []
                seen = set()
                while exc is not None and id(exc) not in seen and len(seen) < 5:
                    seen.add(id(exc))
                    tb = exc.__traceback__
                    while tb:
                        frames.append((tb.tb_frame.f_globals.get("__name__"), tb.tb_frame.f_code.co_name, tb.tb_lineno))
                        tb = tb.tb_next
                    exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
                fields["frames"] = frames[-24:]
            with self.guard:
                self.seq += 1
                item = safe_event(dict(self.database | fields, event=event, result=result, action=name, action_id=identity,
                    event_id=uuid.uuid4().hex, session_id=self.id, seq=self.seq, dropped=self.dropped,
                    timestamp_utc=datetime.now(timezone.utc).isoformat(), **self.info_fields()))
                self.recent.append(item)
                if self.pending.offer(item):
                    self.dropped += 1
                    if self.first_drop is None:
                        self.first_drop = time.monotonic()
            return item["event_id"]
        except Exception:
            self.restricted = True
            return None

    def info_fields(self):
        return {"app_version": APP_VERSION, "build_id": self.info["build_id"]}

    def _write(self):
        try:
            self._drain_queue()
        finally:
            try:
                if self.handler:
                    self.handler.close()
            finally:
                if self.lease:
                    self.lease.close()
                    try:
                        (self.directory / f"session_{self.id}.lock").unlink(missing_ok=True)
                    except OSError:
                        pass

    def _drain_queue(self):
        while not self.stopping.is_set() or not self.pending.empty():
            try:
                item = self.pending.get(timeout=.1)
            except queue.Empty:
                continue
            batch = [item]
            if not self.handler or self.handler.maxBytes >= 1024 * 1024:
                for _ in range(63):
                    try:
                        batch.append(self.pending.get_nowait())
                    except queue.Empty:
                        break
            try:
                if self.handler:
                    message = "\n".join(encoded(row).decode() for row in batch)
                    self.handler.emit(logging.makeLogRecord({"msg": message}))
            except Exception:
                self.restricted = True
                handler, self.handler = self.handler, None
                try:
                    handler.close()
                except OSError:
                    pass
            finally:
                self.processed_seq = batch[-1]["seq"]
                for _ in batch:
                    self.pending.task_done()
            if self.handler and self.pending.qsize() < 2500 and self.dropped > self.reported_drops:
                with self.guard:
                    self.reported_drops = self.dropped
                    started = self.first_drop
                    self.first_drop = None
                if started is not None:
                    self.record("logger.events_dropped", "incomplete", duration_ms=int((time.monotonic()-started)*1000))

    def close(self):
        if self.stopping.is_set():
            return
        self.record("session.closed", "success")
        self.stopping.set()
        self.worker.join(2)

    def snapshot(self, days=7, current_only=False, limit=None):
        with self.guard:
            until = datetime.now(timezone.utc)
            cutoff, memory, dropped = self.seq, list(self.recent), self.dropped
        deadline = time.monotonic() + 2
        while self.pending.unfinished_tasks and self.processed_seq < cutoff and time.monotonic() < deadline:
            time.sleep(.01)
        omissions = collections.Counter()
        if self.pending.unfinished_tasks and self.processed_seq < cutoff:
            omissions["flush_timeout"] += 1
        if self.restricted or not self.handler:
            omissions["storage_limited"] += 1
        omissions["queue_dropped"] = dropped
        rows = {}
        size = 0
        start = datetime.now(timezone.utc) - timedelta(days=days)

        def include(raw):
            nonlocal size
            row = safe_event(raw)
            if row["session_id"] == self.id and row["seq"] > cutoff:
                return
            if current_only and row["session_id"] != self.id:
                return
            if not start <= datetime.fromisoformat(row["timestamp_utc"]) <= until or row["event_id"] in rows:
                return
            length = len(encoded(row)) + 1
            if size + length > 50 * 1024**2:
                omissions["size_limit"] += 1
                return
            size += length
            rows[row["event_id"]] = row

        for row in reversed(memory):
            include(row)
            if limit and len(rows) >= limit:
                break
        files = []
        try:
            if self.directory and safe_file(self.directory):
                for path in self.directory.iterdir():
                    if LOG_NAME.fullmatch(path.name):
                        try:
                            if safe_file(path):
                                files.append((self.id in path.name, path.stat().st_mtime, path))
                        except OSError:
                            omissions["unreadable_file"] += 1
        except OSError:
            omissions["unreadable_directory"] += 1
        if files:
            for _, _, path in sorted(files, reverse=True):
                if limit and len(rows) >= limit:
                    break
                try:
                    with path.open("rb") as stream:
                        end = stream.seek(0, os.SEEK_END)
                        # A known segment is at most 5 MiB. Bound reads even for damaged input.
                        offset = max(0, end - 5 * 1024**2)
                        stream.seek(offset)
                        if offset:
                            omissions["oversized_segment"] += 1
                        lines = stream.read(end - offset).splitlines()
                        for line in reversed(lines[1:] if offset else lines):
                            try:
                                if len(line) > 16384:
                                    omissions["oversized"] += 1
                                    continue
                                include(json.loads(line))
                                if limit and len(rows) >= limit:
                                    break
                            except (ValueError, KeyError, TypeError, OverflowError, AttributeError, RecursionError):
                                omissions["invalid_event"] += 1
                except OSError:
                    omissions["unreadable_file"] += 1
        events = sorted(rows.values(), key=lambda r: (r["session_id"], r["seq"]))
        return events, cutoff, omissions

    def export(self, destination, days=7, current_only=False, focus_error=None, symptom=None):
        target = Path(destination)
        if target.suffix.lower() != ".zip":
            raise ValueError("诊断包必须保存为 .zip 文件")
        events, cutoff, omissions = self.snapshot(days, current_only)
        sessions, actions, logs = {}, {}, collections.defaultdict(bytearray)
        errors = []
        for row in events:
            sid = row["session_id"]
            sessions[sid] = "closed" if row["event"] == "session.closed" else ("active" if sid == self.id else "incomplete")
            logs[sid].extend(encoded(row) + b"\n")
            if row["action_id"]:
                item = actions.setdefault(row["action_id"], {"action": row["action"], "transaction": "unknown", "result": "incomplete"})
                if row["event"] == "transaction.started":
                    item["transaction"] = "unknown"
                if row["event"] == "transaction.completed":
                    item["transaction"] = row["result"]
                if row["event"] == "action.completed":
                    item["result"] = row["result"]
                    if row.get("transaction_state") == "not_started":
                        item["transaction"] = "not_started"
            if row["event"] == "error" or (row["error_code"] and row["result"] in ("failed", "rejected", "unknown")):
                errors.append(row)
        previous_seq = {}
        for row in events:
            sid = row["session_id"]
            gap = row["seq"] - previous_seq.get(sid, 0) - 1
            if gap > 0:
                omissions["missing_sequence"] += gap
            previous_seq[sid] = row["seq"]
        files = {f"logs/{sid}.jsonl": data for sid, data in logs.items()}
        env = {k:v for k,v in self.info.items() if k != "locations"}
        env.update(self.environment)
        env.update(python=platform.python_version(), windows=platform.release(), architecture=platform.machine())
        for key, value in (("environment", env), ("database_summary", self.database),
                           ("sessions", sessions), ("actions_summary", actions), ("errors", errors)):
            files[key + ".json"] = encoded(value)
        facts = [f"构建 {self.info['build_id']}，会话 {len(sessions)} 个，记录 {len(events)} 条，错误 {len(errors)} 条。"]
        labels = {"committed": "已提交", "rolled_back": "已回滚", "unknown": "未知", "partial_success": "已保存，后续操作失败", "cancelled": "已取消", "success": "成功", "incomplete": "记录不完整", "rejected": "校验拒绝", "failed": "失败", "not_started": "事务未开始"}
        if focus_error and any(row["event_id"] == focus_error for row in errors):
            facts.append(f"本次反馈关联错误 {focus_error[:8]}")
        else:
            focus_error = None
        if symptom in ("操作无法完成", "已保存但显示未更新", "数据来源疑问", "其他软件异常"):
            facts.append(f"使用者选择的问题描述：{symptom}")
        for identity, item in actions.items():
            facts.append(f"{identity[:8]} {item['action']}：事务 {labels.get(item['transaction'], item['transaction'])}，操作 {labels.get(item['result'], item['result'])}")
        if any(omissions.values()):
            facts.append("记录不完整，详见 manifest.json 中的遗漏计数。")
        facts.extend(f"错误 {r['event_id'][:8]}：{ERROR_TEXT.get(r['error_code'], '原因未知')}（{r['error_code'] or '未知'}）" for r in errors)
        files["report.txt"] = "\n".join(facts).encode()
        files["README.txt"] = f"最近 {days} 天的本地诊断。缺少结束记录时结果未知。请自行选择是否发送。".encode()
        manifest = {n: {"bytes":len(b), "sha256":hashlib.sha256(b).hexdigest()} for n,b in files.items()}
        files["manifest.json"] = encoded(dict(version=1, files=manifest, cutoff_seq=cutoff, session_id=self.id, focus_error=focus_error, omissions=omissions))
        fd, temporary = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        os.close(fd)
        try:
            with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, content in files.items():
                    archive.writestr(name, content)
            with zipfile.ZipFile(temporary) as archive:
                listed = json.loads(archive.read("manifest.json"))["files"]
                if archive.testzip() or listed != manifest or set(archive.namelist()) != set(files):
                    raise ValueError("诊断包清单验证失败")
                for name, spec in listed.items():
                    data = archive.read(name)
                    if len(data) != spec["bytes"] or hashlib.sha256(data).hexdigest() != spec["sha256"]:
                        raise ValueError("诊断包内容验证失败")
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return target


def emit(event, result, **fields):
    if session:
        return session.record(event, result, **fields)


def describe_database(path, source, actual, supported):
    if session is None:
        return
    import hmac
    key = os.urandom(32)
    scope = "session"
    if session.directory:
        config = session.directory / "path-token.key"
        try:
            if not config.exists():
                with config.open("xb") as stream:
                    stream.write(key)
            if safe_file(config):
                with config.open("rb") as stream:
                    saved = stream.read(33)
                if len(saved) == 32:
                    key, scope = saved, "installation"
        except OSError:
            pass
    def path_token(location):
        return hmac.new(key, os.fsencode(os.path.normcase(location.absolute())), hashlib.sha256).hexdigest()[:32]
    token = path_token(path)
    try:
        session.environment.update(exe_token=path_token(Path(sys.executable)), cwd_token=path_token(Path.cwd()))
    except OSError:
        session.restricted = True
    session.database = dict(availability="available" if actual is not None else "unknown", db_token=token, db_source=source, actual_schema=actual,
                            supported_schema=supported, token_scope=scope)
    try:
        info = path.stat()
        session.database.update(exists=True, size_bytes=info.st_size,
                                read_only=bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY))
    except FileNotFoundError:
        session.database["exists"] = False
    except OSError:
        session.database["availability"] = "unknown"
    emit("database.selected", "selected", **session.database)
    if scope == "installation":
        state = session.directory / "last-path-token"
        try:
            previous = None
            if state.exists() and safe_file(state):
                with state.open("rb") as stream:
                    previous = stream.read(33).decode("ascii")
            if previous and HEX.fullmatch(previous) and previous != token:
                emit("database.path_changed", "selected", error_code="DB_PATH_CHANGED")
            if previous != token:
                # Only opaque tokens are persisted. A failed comparison never blocks startup.
                temp = session.directory / f"last-path-{session.id}.tmp"
                try:
                    with temp.open("xb") as stream:
                        stream.write(token.encode("ascii"))
                    os.replace(temp, state)
                finally:
                    temp.unlink(missing_ok=True)
        except (OSError, UnicodeError):
            session.restricted = True


transaction_state = contextvars.ContextVar("transaction_state", default=None)
outcome = contextvars.ContextVar("outcome", default=None)


def transaction_event(result):
    if action.get()[1]:
        transaction_state.set(result)
        emit("transaction.started" if result == "started" else "transaction.completed", result)


def rejection(code=None):
    outcome.set("rejected")
    return emit("validation.completed", "rejected", error_code=code)


def handled(exc, code="UNEXPECTED_EXCEPTION"):
    if code == "UNEXPECTED_EXCEPTION":
        code = {5: "DB_LOCKED", 6: "DB_LOCKED", 8: "DB_READONLY"}.get(
            getattr(exc, "sqlite_errorcode", 0) & 255,
            {"InsufficientStockError": "INSUFFICIENT_STOCK", "InvalidTransitionError": "INVALID_ORDER_STATE"}.get(
                type(exc).__name__, code))
        code = getattr(exc, "diagnostic_code", None) or code
    outcome.set("failed")
    return emit("error", "failed", exc=exc, error_code=code)


def start():
    global session
    try:
        session = Recorder()
    except Exception:
        session = None



@contextmanager
def child_span():
    current, _ = span.get()
    token = span.set((uuid.uuid4().hex, current or action.get()[1]))
    try:
        yield
    finally:
        span.reset(token)


def phase(name):
    def decorate(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            emit(name + ".started", "started")
            try:
                value = fn(*args, **kwargs)
            except Exception as exc:
                emit(name + ".completed", "failed", exc=exc)
                raise
            emit(name + ".completed", "success")
            return value
        return run
    return decorate
