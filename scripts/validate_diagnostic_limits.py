"""Exercise the production byte limits with synthetic logs and inactive sessions."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.diagnostics import Recorder, encoded


def main():
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        root = Path(folder)
        session = Recorder(root / "logs")
        try:
            session.pending.join()
            template = dict(session.recent[-1], event="refresh.completed", result="success",
                            frames=[["src.diagnostics","safe_event",1]] * 24)
            for segment in range(12):
                sid = uuid.uuid4().hex
                file = session.directory / f"diagnostic_{sid}_0.jsonl"
                with file.open("wb") as stream:
                    seq = 0
                    while stream.tell() < 5 * 1024**2 - 4096:
                        seq += 1
                        template.update(seq=seq, session_id=sid, event_id=uuid.uuid4().hex)
                        stream.write(encoded(template)+b"\n")
            target = root/"limit.zip"
            session.export(target)
            with zipfile.ZipFile(target) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                size = sum(i.file_size for i in archive.infolist() if i.filename.startswith("logs/"))
                assert archive.testzip() is None and size <= 50*1024**2
                assert manifest["omissions"]["size_limit"] > 0
                print("event_bytes",size,"omitted_by_size",manifest["omissions"]["size_limit"])
            expired = session.directory / f"diagnostic_{uuid.uuid4().hex}_0.jsonl"
            expired.touch()
            os.utime(expired,(time.time()-15*86400,)*2)
            for _ in range(10):
                with (session.directory / f"diagnostic_{uuid.uuid4().hex}_0.jsonl").open("wb") as stream:
                    stream.truncate(5*1024**2)
            session.cleanup()
            total = sum(f.stat().st_size for f in session.directory.glob("*.jsonl"))
            assert total <= 100*1024**2 and not expired.exists()
            assert Path(session.handler.baseFilename).is_file()
            print("retained_bytes",total,"expired_removed",True)
        finally:
            session.close()


if __name__=="__main__":
    main()
