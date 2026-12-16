"""Restore an abandoned network session even after its .app is removed."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
import network_scenes as engine
import session_recovery


def explicit_recovery_pending(store):
    marker = store.directory / "recovery-request.json"
    if not marker.exists():
        return False
    try:
        return store.read(marker.name, {}).get("status") != "complete"
    except (OSError, ValueError, AttributeError):
        return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--session-id", required=True)
    args = parser.parse_args()
    store = engine.Store(args.data_dir)
    recovery = store.directory / "recovery" / args.session_id
    (recovery / "ready").write_text(json.dumps({"pid": os.getpid(), "start": session_recovery.process_start(os.getpid())}))
    (recovery / "ready").chmod(0o600)
    notified = False
    while True:
        if explicit_recovery_pending(store):
            time.sleep(1)
            continue
        session = store.read(session_recovery.SESSION_FILE, {})
        if session.get("id") != args.session_id or session.get("status") in ("ready", "restored"):
            session_recovery.cleanup(store, args.session_id)
            return
        if session_recovery.abandoned(session):
            try:
                if session_recovery.restore_abandoned(engine, store, args.session_id):
                    session_recovery.cleanup(store, args.session_id)
                    return
            except Exception as error:
                # Keep the journal available for an explicit retry. The session
                # records the first attempt so authorization cannot loop here.
                (recovery / "last-error.txt").write_text(str(error))
                (recovery / "last-error.txt").chmod(0o600)
                if not notified:
                    subprocess.run(["/usr/bin/osascript", "-e", 'display notification "接管前网络尚未完全恢复，请重新打开络枢完成恢复或系统授权。" with title "络枢恢复未完成"'],
                                   capture_output=True, timeout=10)
                    notified = True
                time.sleep(60)
        time.sleep(1)


if __name__ == "__main__":
    main()
