"""Import-light spawn targets for synthetic remote supervisor tests."""

import time


def _hung_fake_worker(dispatch, cleanup, request, messages, start_gate):
    if not start_gate.wait(10):
        return
    if cleanup:
        request.staged_prj.with_suffix(".cleanup").write_text("cleanup", encoding="utf-8")
        messages.put({"kind": "result", "ok": True, "verified": True})
        return
    (dispatch.directory / "docker-container").touch()
    request.staged_prj.with_suffix(".started").touch()
    time.sleep(30)
