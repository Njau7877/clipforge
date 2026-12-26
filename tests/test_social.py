import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import social

ENV = ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "TIKTOK_CLIENT_KEY",
       "TIKTOK_CLIENT_SECRET", "META_APP_ID", "META_APP_SECRET",
       "YOUTUBE_REFRESH_TOKEN", "TIKTOK_ACCESS_TOKEN", "TIKTOK_OPEN_ID",
       "INSTAGRAM_TOKEN", "INSTAGRAM_USER_ID", "FACEBOOK_TOKEN", "FACEBOOK_PAGE_ID")


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(social, "DATA_DIR", tmp_path)
    monkeypatch.setattr(social, "CONN_FILE", tmp_path / "connections.json")
    monkeypatch.setattr(social, "POLL_SECONDS", 0)
    social.STATES.clear()
    for k in ENV:
        monkeypatch.delenv(k, raising=False)


def test_status_needs_env(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    st = {p["platform"]: p for p in social.connection_status()}
    assert set(st) == {"youtube", "tiktok", "instagram", "facebook"}
    assert st["youtube"]["connected"] is False and st["youtube"]["can_connect"] is False
    assert "YOUTUBE_CLIENT_ID" in st["youtube"]["needs"]
    assert st["instagram"]["needs"] == ["META_APP_ID", "META_APP_SECRET"]


def test_connection_saved_and_loaded(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    assert social.get_connection("tiktok") is None
    social.set_connection("tiktok", {"access_token": "t", "open_id": "o", "account": "me"})
    c = social.get_connection("tiktok")
    assert c["account"] == "me"
    assert (social.CONN_FILE.stat().st_mode & 0o777) == 0o600
    st = {p["platform"]: p for p in social.connection_status()}
    assert st["tiktok"]["connected"] is True and st["tiktok"]["account"] == "me"
    social.drop_connection("tiktok")
    assert social.get_connection("tiktok") is None


def test_auth_urls(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "cid")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "sec")
    monkeypatch.setenv("TIKTOK_CLIENT_KEY", "tkey")
    monkeypatch.setenv("TIKTOK_CLIENT_SECRET", "tsec")
    monkeypatch.setenv("META_APP_ID", "mid")
    monkeypatch.setenv("META_APP_SECRET", "msec")
    yt = social.auth_url("youtube", "https://clip.example")
    assert yt.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "client_id=cid" in yt
    assert "redirect_uri=https%3A%2F%2Fclip.example%2Foauth%2Fyoutube%2Fcallback" in yt
    assert "youtube.upload" in yt and "access_type=offline" in yt
    tt = social.auth_url("tiktok", "https://clip.example")
    assert tt.startswith("https://www.tiktok.com/v2/auth/authorize/?")
    assert "client_key=tkey" in tt and "video.publish" in tt
    fb = social.auth_url("instagram", "https://clip.example")
    assert fb.startswith("https://www.facebook.com/v27.0/dialog/oauth?")
    assert "instagram_content_publish" in fb and "pages_manage_posts" in fb
    # One-time state.
    assert len(social.STATES) == 3


def test_auth_url_without_env_raises(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    try:
        social.auth_url("youtube", "https://clip.example")
        assert False, "expected SocialError"
    except social.SocialError as e:
        assert "YOUTUBE_CLIENT_ID" in str(e)


def test_exchange_code_youtube(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "cid")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "sec")
    url = social.auth_url("youtube", "https://clip.example")
    state = url.split("state=")[1].split("&")[0]

    def fake(method, u, **kw):
        if "oauth2.googleapis.com/token" in u:
            return 200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}, {}
        if "youtube/v3/channels" in u:
            return 200, {"items": [{"snippet": {"title": "My Channel"}}]}, {}
        return 404, {}, {}

    monkeypatch.setattr(social, "_http", fake)
    got = social.exchange_code("youtube", "code1", state)
    assert got == ["youtube"]
    conn = social.get_connection("youtube")
    assert conn["refresh_token"] == "rt" and conn["account"] == "My Channel"
    # State cannot be used twice.
    try:
        social.exchange_code("youtube", "code1", state)
        assert False, "expected SocialError"
    except social.SocialError:
        pass


def test_exchange_code_meta_connects_page_and_instagram(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("META_APP_ID", "mid")
    monkeypatch.setenv("META_APP_SECRET", "msec")
    url = social.auth_url("facebook", "https://clip.example")
    state = url.split("state=")[1].split("&")[0]

    def fake(method, u, **kw):
        if "/oauth/access_token" in u and "fb_exchange_token" not in u:
            return 200, {"access_token": "short"}, {}
        if "fb_exchange_token" in u:
            return 200, {"access_token": "long"}, {}
        if "/me/accounts" in u:
            return 200, {"data": [
                {"id": "p1", "name": "Page One", "access_token": "pt1"},
                {"id": "p2", "name": "Page Two", "access_token": "pt2",
                 "instagram_business_account": {"id": "ig9", "username": "brand"}},
            ]}, {}
        return 404, {}, {}

    monkeypatch.setattr(social, "_http", fake)
    got = social.exchange_code("facebook", "code2", state)
    assert got == ["facebook", "instagram"]
    fb = social.get_connection("facebook")
    assert fb["page_id"] == "p2" and fb["access_token"] == "pt2"
    ig = social.get_connection("instagram")
    assert ig["user_id"] == "ig9" and ig["account"] == "brand" and ig["access_token"] == "pt2"


def test_post_youtube(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "cid")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "sec")
    social.set_connection("youtube", {"refresh_token": "rt", "account": "chan"})
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"video-bytes")
    calls = []

    def fake(method, u, **kw):
        calls.append((method, u, kw))
        if "oauth2.googleapis.com/token" in u:
            return 200, {"access_token": "tok", "expires_in": 3600}, {}
        if "uploadType=resumable" in u:
            return 200, "", {"location": "https://upload.example/session"}
        if u == "https://upload.example/session":
            return 200, {"id": "abc123"}, {}
        return 404, {}, {}

    monkeypatch.setattr(social, "_http", fake)
    r = social.post_to("youtube", str(f), "https://clip.example/c.mp4",
                       "Money Truth", "A short description", "#shorts #money")
    assert r["ok"] is True
    assert r["url"] == "https://www.youtube.com/shorts/abc123"
    init = [c for c in calls if "uploadType=resumable" in c[1]][0]
    body = init[2]["json_body"]
    assert body["snippet"]["title"] == "Money Truth"
    assert body["status"]["privacyStatus"] == "public"
    assert "money" in body["snippet"]["tags"]
    put = [c for c in calls if c[0] == "PUT"][0]
    assert put[2]["data"] == b"video-bytes"
    assert social.get_connection("youtube")["access_token"] == "tok"


def test_post_tiktok_falls_back_to_private(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    social.set_connection("tiktok", {"access_token": "tok", "open_id": "o", "account": "me"})
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x" * 100)
    calls = []

    def fake(method, u, **kw):
        calls.append((method, u, kw))
        if "creator_info" in u:
            return 200, {"data": {"privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"]}}, {}
        if "video/init" in u:
            level = kw["json_body"]["post_info"]["privacy_level"]
            if level == "PUBLIC_TO_EVERYONE":
                return 200, {"error": {"code": "unaudited_client_can_only_post_to_private_accounts",
                                       "message": "private only"}}, {}
            return 200, {"data": {"publish_id": "p1", "upload_url": "https://upload.tiktok/v"},
                         "error": {"code": "ok"}}, {}
        if u == "https://upload.tiktok/v":
            return 201, "", {}
        return 404, {}, {}

    monkeypatch.setattr(social, "_http", fake)
    r = social.post_to("tiktok", str(f), "u", "Title", "", "#fyp")
    assert r["ok"] is True
    assert "private" in r["note"].lower()
    put = [c for c in calls if c[0] == "PUT"][0]
    assert put[2]["headers"]["Content-Range"] == "bytes 0-99/100"
    init = [c for c in calls if "video/init" in c[1]]
    assert len(init) == 2
    assert init[0][2]["json_body"]["source_info"]["total_chunk_count"] == 1


def test_post_instagram(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    social.set_connection("instagram", {"access_token": "tok", "user_id": "178", "account": "me"})
    calls = []

    def fake(method, u, **kw):
        calls.append((method, u, kw))
        if u.endswith("/178/media"):
            return 200, {"id": "c1"}, {}
        if "/c1?" in u:
            return 200, {"status_code": "FINISHED"}, {}
        if u.endswith("/178/media_publish"):
            return 200, {"id": "m1"}, {}
        if "/m1?" in u:
            return 200, {"permalink": "https://instagram.com/reel/m1"}, {}
        return 404, {}, {}

    monkeypatch.setattr(social, "_http", fake)
    r = social.post_to("instagram", "/nope.mp4", "https://clip.example/c.mp4",
                       "Title", "Desc", "#x")
    assert r["ok"] is True and r["url"] == "https://instagram.com/reel/m1"
    body = calls[0][2]["data"].decode()
    assert "media_type=REELS" in body
    assert "video_url=https%3A%2F%2Fclip.example%2Fc.mp4" in body


def test_post_facebook_reels(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    social.set_connection("facebook", {"access_token": "pt", "page_id": "pg", "account": "Page"})
    calls = []

    def fake(method, u, **kw):
        calls.append((method, u, kw))
        if u.endswith("/pg/video_reels"):
            data = kw["data"].decode()
            if "upload_phase=start" in data:
                return 200, {"video_id": "v1", "upload_url": "https://rupload.facebook.com/v1"}, {}
            if "upload_phase=finish" in data:
                return 200, {"success": True}, {}
        if u == "https://rupload.facebook.com/v1":
            return 200, {"success": True}, {}
        return 404, {}, {}

    monkeypatch.setattr(social, "_http", fake)
    r = social.post_to("facebook", "/nope.mp4", "https://clip.example/c.mp4",
                       "Title", "Desc", "#x")
    assert r["ok"] is True and r["id"] == "v1"
    up = [c for c in calls if c[1] == "https://rupload.facebook.com/v1"][0]
    assert up[2]["headers"]["file_url"] == "https://clip.example/c.mp4"
    assert up[2]["headers"]["Authorization"] == "OAuth pt"


def test_post_facebook_falls_back_to_page_video(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    social.set_connection("facebook", {"access_token": "pt", "page_id": "pg", "account": "Page"})
    calls = []

    def fake(method, u, **kw):
        calls.append((method, u, kw))
        if u.endswith("/pg/video_reels"):
            return 400, {"error": {"message": "reels not allowed"}}, {}
        if u.endswith("/pg/videos"):
            return 200, {"id": "vid9"}, {}
        return 404, {}, {}

    monkeypatch.setattr(social, "_http", fake)
    r = social.post_to("facebook", "/nope.mp4", "https://clip.example/c.mp4",
                       "Title", "Desc", "#x")
    assert r["ok"] is True and r["id"] == "vid9"
    vids = [c for c in calls if c[1].endswith("/pg/videos")][0]
    assert "file_url=https%3A%2F%2Fclip.example%2Fc.mp4" in vids[2]["data"].decode()


def test_post_to_not_connected(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    r = social.post_to("youtube", "/nope.mp4", "u", "t", "d", "#h")
    assert r["ok"] is False and "not connected" in r["message"].lower()


def test_tiktok_token_refresh(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("TIKTOK_CLIENT_KEY", "k")
    monkeypatch.setenv("TIKTOK_CLIENT_SECRET", "s")
    social.set_connection("tiktok", {"access_token": "old", "refresh_token": "r1",
                                     "open_id": "o", "expires_at": time.time() - 10,
                                     "account": "me"})
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x" * 10)
    calls = []

    def fake(method, u, **kw):
        calls.append((method, u, kw))
        if u.endswith("/oauth/token/"):
            return 200, {"access_token": "newtok", "expires_in": 86400, "refresh_token": "r2"}, {}
        if "creator_info" in u:
            assert kw["headers"]["Authorization"] == "Bearer newtok"
            return 200, {"data": {"privacy_level_options": ["SELF_ONLY"]}}, {}
        if "video/init" in u:
            return 200, {"data": {"publish_id": "p", "upload_url": "https://up/t"},
                         "error": {"code": "ok"}}, {}
        if u == "https://up/t":
            return 201, "", {}
        return 404, {}, {}

    monkeypatch.setattr(social, "_http", fake)
    r = social.post_to("tiktok", str(f), "u", "T", "", "#a")
    assert r["ok"] is True
    saved = social.get_connection("tiktok")
    assert saved["access_token"] == "newtok" and saved["refresh_token"] == "r2"
    refresh = [c for c in calls if c[1].endswith("/oauth/token/")][0]
    assert refresh[2]["data"].decode().find("grant_type=refresh_token") >= 0


def test_http_get_retries_once_on_network_error(monkeypatch):
    attempts = {"n": 0}

    class FakeResp:
        status = 200
        headers = {"Content-Type": "application/json"}

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("network down")
        return FakeResp()

    monkeypatch.setattr(social.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(social, "RETRY_SECONDS", 0)
    st, data, _ = social._http("GET", "https://example.test/x")
    assert st == 200 and data == {"ok": True} and attempts["n"] == 2
    # POST does not retry, so a post cannot happen twice by mistake.
    attempts["n"] = 0
    st, data, _ = social._http("POST", "https://example.test/x", json_body={"a": 1})
    assert st == 0 and attempts["n"] == 1
