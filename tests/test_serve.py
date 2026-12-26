import sys, os, time, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import serve
import social


def _setup(monkeypatch, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(serve, "WORK_DIR", work)
    monkeypatch.setattr(social, "DATA_DIR", tmp_path)
    monkeypatch.setattr(social, "CONN_FILE", tmp_path / "connections.json")
    monkeypatch.setattr(social, "POLL_SECONDS", 0)
    with serve.JOB_LOCK:
        serve.JOBS.clear()
    return work


def test_safe_name_strips_folders():
    assert serve.safe_name("../../etc/notes.txt") == "notes.txt"
    assert serve.safe_name("folder/clip.mp4") == "clip.mp4"
    assert serve.safe_name("") == "input.mp4"
    assert serve.safe_name("..") == "input.mp4"


def test_clamp_int():
    assert serve.clamp_int("30", 10, 5, 180) == 30
    assert serve.clamp_int("999", 10, 5, 180) == 180
    assert serve.clamp_int("1", 10, 5, 180) == 5
    assert serve.clamp_int("x", 20, 5, 180) == 20


def test_cleanup_old_work_removes_old_and_keeps_new(monkeypatch, tmp_path):
    work = _setup(monkeypatch, tmp_path)
    old = work / "oldjob"
    old.mkdir()
    (old / "clip_1_final.mp4").write_text("x")
    fresh = work / "freshjob"
    fresh.mkdir()
    active = work / "activejob"
    active.mkdir()
    past = time.time() - 4 * 3600
    os.utime(old, (past, past))
    os.utime(active, (past, past))
    with serve.JOB_LOCK:
        serve.JOBS["activejob"] = {"id": "activejob", "status": "review", "created_at": past}
    serve.cleanup_old_work()
    assert not old.exists()
    assert fresh.exists()
    assert active.exists()   # a running job is never removed
    assert "activejob" in serve.JOBS


def test_cleanup_old_work_drops_finished_job_entry(monkeypatch, tmp_path):
    work = _setup(monkeypatch, tmp_path)
    old = work / "donejob"
    old.mkdir()
    past = time.time() - 4 * 3600
    os.utime(old, (past, past))
    with serve.JOB_LOCK:
        serve.JOBS["donejob"] = {"id": "donejob", "status": "done", "created_at": past}
    serve.cleanup_old_work()
    assert not old.exists()
    assert "donejob" not in serve.JOBS


def test_prune_jobs_only_old_finished(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    past = time.time() - 30 * 3600
    with serve.JOB_LOCK:
        serve.JOBS["a"] = {"id": "a", "status": "done", "created_at": past, "posting": False}
        serve.JOBS["b"] = {"id": "b", "status": "error", "created_at": past}
        serve.JOBS["c"] = {"id": "c", "status": "done", "created_at": time.time()}
        serve.JOBS["d"] = {"id": "d", "status": "review", "created_at": past}
        serve.JOBS["e"] = {"id": "e", "status": "done", "created_at": past, "posting": True}
    serve.prune_jobs()
    assert set(serve.JOBS) == {"c", "d", "e"}


def test_heavy_lock_is_one_at_a_time(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    with serve.JOB_LOCK:
        serve.JOBS["j1"] = {"id": "j1", "status": "queued", "progress": 0.0, "message": "Queued."}
        serve.JOBS["j2"] = {"id": "j2", "status": "queued", "progress": 0.0, "message": "Queued."}
    assert serve.acquire_heavy("j1")
    started = threading.Event()

    def second():
        serve.acquire_heavy("j2")
        started.set()
        serve.release_heavy()

    t = threading.Thread(target=second, daemon=True)
    t.start()
    time.sleep(0.2)
    assert not started.is_set()
    assert serve.JOBS["j2"]["status"] == "queued"
    assert "Waiting" in serve.JOBS["j2"]["message"]
    serve.release_heavy()
    assert started.wait(3.0)
    t.join(3.0)


def test_merge_posts_keeps_other_clips():
    old = [{"index": 1, "platform": "youtube", "ok": True}]
    new = [{"index": 2, "platform": "youtube", "ok": True}]
    out = serve.merge_posts(old, new)
    assert len(out) == 2
    out2 = serve.merge_posts(out, [{"index": 1, "platform": "youtube", "ok": True, "url": "u2"}])
    assert len(out2) == 2
    assert [r for r in out2 if r["index"] == 1][0]["url"] == "u2"


def test_run_post_skips_already_posted_pair(monkeypatch, tmp_path):
    work = _setup(monkeypatch, tmp_path)
    clip1 = {"index": 1, "path": str(work / "c1.mp4"), "title": "T", "description": "D", "hashtags": "#x"}
    clip2 = {"index": 2, "path": str(work / "c2.mp4"), "title": "T2", "description": "D2", "hashtags": "#y"}
    calls = []

    def fake_post(platform, path, url, title, desc, tags, public=True):
        calls.append((platform, path))
        return {"ok": True, "platform": platform, "label": platform, "url": "https://post/" + platform}

    monkeypatch.setattr(social, "post_to", fake_post)
    with serve.JOB_LOCK:
        serve.JOBS["job1"] = {"id": "job1", "status": "done", "posting": True, "posts": [
            {"index": 1, "platform": "youtube", "ok": True,
             "label": "YouTube (Shorts)", "url": "https://done/1"}]}
    serve.run_post("job1", [clip1, clip2], ["youtube"])
    assert calls == [("youtube", clip2["path"])]
    posts = serve.JOBS["job1"]["posts"]
    assert len(posts) == 2
    assert serve.JOBS["job1"]["posting"] is False
    by_idx = {r["index"]: r for r in posts}
    assert by_idx[1]["url"] == "https://done/1"
    assert by_idx[2]["ok"] is True


def test_disk_has_room_toggle(monkeypatch, tmp_path):
    work = _setup(monkeypatch, tmp_path)
    assert work.exists()
    monkeypatch.setenv("CLIPPER_MIN_FREE_MB", "1")
    assert serve.disk_has_room() is True
    monkeypatch.setenv("CLIPPER_MIN_FREE_MB", "999999999")
    assert serve.disk_has_room() is False


def test_active_job_count_ignores_finished(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    with serve.JOB_LOCK:
        serve.JOBS["a"] = {"id": "a", "status": "done"}
        serve.JOBS["b"] = {"id": "b", "status": "error"}
        serve.JOBS["c"] = {"id": "c", "status": "processing"}
        serve.JOBS["d"] = {"id": "d", "status": "review"}
    assert serve.active_job_count() == 2
