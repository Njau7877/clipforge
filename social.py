"""Post finished clips to connected social platforms.

Uses only official, free platform APIs and the Python standard library.
Tokens are saved to data/connections.json with mode 600.
"""
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).parent
DATA_DIR = Path(os.environ.get("CLIPPER_DATA_DIR", str(BASE_DIR / "data")))
CONN_FILE = DATA_DIR / "connections.json"
ACCOUNTS_FILE = DATA_DIR / "accounts.json"

GRAPH = "https://graph.facebook.com/v27.0"
RUP_HOST = "https://rupload.facebook.com/video-upload/v27.0"
TIKTOK_CHUNK = 10 * 1024 * 1024

PLATFORMS = ("youtube", "tiktok", "instagram", "facebook")

LABELS = {
    "youtube": "YouTube (Shorts)",
    "tiktok": "TikTok",
    "instagram": "Instagram (Reels)",
    "facebook": "Facebook Page",
}

ENV_KEYS = {
    "youtube": ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET"),
    "tiktok": ("TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET"),
    "instagram": ("META_APP_ID", "META_APP_SECRET"),
    "facebook": ("META_APP_ID", "META_APP_SECRET"),
}

STATES = {}
POLL_SECONDS = 3.0
RETRY_SECONDS = 1.0


class SocialError(Exception):
    """A posting or sign-in problem the user can read."""


# ---------- small helpers ----------

def _form(params):
    return urllib.parse.urlencode(params).encode("utf-8")


def _err(data):
    if isinstance(data, dict):
        e = data.get("error")
        if isinstance(e, dict):
            return str(e.get("message") or e.get("code") or e)[:280]
        if e:
            return str(e)[:280]
        for k in ("error_description", "message"):
            if data.get(k):
                return str(data[k])[:280]
    return str(data)[:280]


def _http(method, url, *, headers=None, data=None, json_body=None, timeout=180):
    """Run one HTTP request. Return (status, parsed json or text, headers).

    A GET request retries once on a network error or a server error.
    Other methods do not retry, so a post cannot happen twice by mistake.
    """
    hdrs = dict(headers or {})
    body = data
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    status, parsed, resp_headers = 0, "", {}
    attempts = 2 if str(method).upper() == "GET" else 1
    for i in range(attempts):
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        pu = _proxy_url()
        opener = (urllib.request.build_opener(urllib.request.ProxyHandler({"http": pu, "https": pu}))
                  if pu else None)
        try:
            handle = opener.open(req, timeout=timeout) if opener else urllib.request.urlopen(req, timeout=timeout)
            with handle as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            status = e.code
            resp_headers = {k.lower(): v for k, v in (e.headers or {}).items()}
        except Exception as e:
            raw = str(e)
            status = 0
            resp_headers = {}
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
        transient = status == 0 or 500 <= status < 600
        if not transient or i == attempts - 1:
            break
        time.sleep(RETRY_SECONDS)
    return status, parsed, resp_headers


def caption_text(title, description, hashtags):
    parts = [str(p).strip() for p in (title, description, hashtags) if p and str(p).strip()]
    return "\n\n".join(parts)


# ---------- connection store ----------

def load_connections():
    try:
        data = json.loads(CONN_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_connections(data):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, CONN_FILE)


def set_connection(platform, data):
    conns = load_connections()
    conns[platform] = data
    save_connections(conns)


def drop_connection(platform):
    conns = load_connections()
    if platform in conns:
        conns.pop(platform, None)
        save_connections(conns)


def load_accounts():
    try:
        data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_accounts(data):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ACCOUNTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, ACCOUNTS_FILE)


def list_accounts(platform):
    """Return saved accounts for a platform, including the active one."""
    out = []
    stored = load_accounts().get(platform, {})
    for name, conn in stored.items():
        if isinstance(conn, dict):
            out.append({"name": name, "account": conn.get("account", ""),
                        "connected": bool(conn)})
    active = load_connections().get(platform)
    if isinstance(active, dict) and active:
        active_name = active.get("_account_name") or "default"
        if not any(a["name"] == active_name for a in out):
            out.insert(0, {"name": active_name, "account": active.get("account", ""),
                           "connected": True})
    return out


def add_account(platform, name, data):
    """Save an extra account for a platform without overwriting the active one."""
    if not name:
        name = data.get("account") or "account"
    accs = load_accounts()
    accs.setdefault(platform, {})[str(name)] = data
    save_accounts(accs)


def switch_account(platform, name):
    """Make a saved account the active one."""
    if name == "default":
        return True
    stored = load_accounts().get(platform, {})
    if name not in stored:
        return False
    conn = dict(stored[name])
    conn["_account_name"] = name
    set_connection(platform, conn)
    return True


def remove_account(platform, name):
    accs = load_accounts()
    if platform in accs and name in accs[platform]:
        accs[platform].pop(name, None)
        save_accounts(accs)
        return True
    return False


def _env(name):
    return os.environ.get(name, "").strip()


def _proxy_url():
    """Return a proxy URL if one is set. Keeps work traffic off the home IP."""
    for name in ("CLIPPER_PROXY_URL", "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        v = os.environ.get(name, "").strip()
        if v:
            return v
    return ""


def provider_config(platform):
    keys = ENV_KEYS[platform]
    return {k: _env(k) for k in keys}


def missing_env(platform):
    return [k for k, v in provider_config(platform).items() if not v]


def get_connection(platform):
    """Return saved tokens, or tokens given as Render environment variables."""
    conn = load_connections().get(platform)
    if isinstance(conn, dict) and conn:
        return conn
    if platform == "youtube" and _env("YOUTUBE_REFRESH_TOKEN"):
        return {"refresh_token": _env("YOUTUBE_REFRESH_TOKEN"), "account": "from env"}
    if platform == "tiktok" and _env("TIKTOK_ACCESS_TOKEN") and _env("TIKTOK_OPEN_ID"):
        return {"access_token": _env("TIKTOK_ACCESS_TOKEN"),
                "open_id": _env("TIKTOK_OPEN_ID"), "account": "from env"}
    if platform == "instagram" and _env("INSTAGRAM_TOKEN") and _env("INSTAGRAM_USER_ID"):
        return {"access_token": _env("INSTAGRAM_TOKEN"),
                "user_id": _env("INSTAGRAM_USER_ID"), "account": "from env"}
    if platform == "facebook" and _env("FACEBOOK_TOKEN") and _env("FACEBOOK_PAGE_ID"):
        return {"access_token": _env("FACEBOOK_TOKEN"),
                "page_id": _env("FACEBOOK_PAGE_ID"), "account": "from env"}
    return None


def connection_status():
    out = []
    for p in PLATFORMS:
        conn = get_connection(p) or {}
        missing = missing_env(p)
        out.append({
            "platform": p,
            "label": LABELS[p],
            "connected": bool(conn),
            "account": conn.get("account", "") if conn else "",
            "can_connect": not missing,
            "needs": missing,
            "connect_url": f"/connect/{p}" if not missing else None,
        })
    return out


# ---------- sign-in (OAuth) ----------

def new_state(platform, redirect_uri):
    state = secrets.token_urlsafe(24)
    now = time.time()
    for k in [k for k, v in STATES.items() if now - v["ts"] > 900]:
        STATES.pop(k, None)
    STATES[state] = {"platform": platform, "redirect_uri": redirect_uri, "ts": now}
    return state


def pop_state(state):
    return STATES.pop(state, None)


def auth_url(platform, base_url):
    if platform not in PLATFORMS:
        raise SocialError("Unknown platform.")
    missing = missing_env(platform)
    if missing:
        raise SocialError("Add " + " and ".join(missing) + " to the Render environment first.")
    redirect_uri = base_url.rstrip("/") + f"/oauth/{platform}/callback"
    state = new_state(platform, redirect_uri)
    cfg = provider_config(platform)
    if platform == "youtube":
        q = {
            "client_id": cfg["YOUTUBE_CLIENT_ID"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "https://www.googleapis.com/auth/youtube.upload",
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(q)
    if platform == "tiktok":
        q = {
            "client_key": cfg["TIKTOK_CLIENT_KEY"],
            "scope": "user.info.basic,video.publish",
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": state,
        }
        return "https://www.tiktok.com/v2/auth/authorize/?" + urllib.parse.urlencode(q)
    q = {
        "client_id": cfg["META_APP_ID"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "state": state,
        "scope": "pages_show_list,pages_read_engagement,pages_manage_posts,"
                 "instagram_basic,instagram_content_publish",
    }
    return "https://www.facebook.com/v27.0/dialog/oauth?" + urllib.parse.urlencode(q)


def exchange_code(platform, code, state):
    """Swap the login code for tokens. Return the platforms that got connected."""
    st = pop_state(state)
    if not st or st.get("platform") != platform:
        raise SocialError("This connect link expired. Click Connect again.")
    redirect_uri = st["redirect_uri"]
    cfg = provider_config(platform)

    if platform == "youtube":
        status, data, _ = _http(
            "POST", "https://oauth2.googleapis.com/token",
            data=_form({
                "code": code, "client_id": cfg["YOUTUBE_CLIENT_ID"],
                "client_secret": cfg["YOUTUBE_CLIENT_SECRET"],
                "redirect_uri": redirect_uri, "grant_type": "authorization_code",
            }),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if status != 200 or not isinstance(data, dict) or "access_token" not in data:
            raise SocialError("YouTube sign-in failed: " + _err(data))
        conn = load_connections().get("youtube", {})
        conn["access_token"] = data["access_token"]
        conn["expires_at"] = time.time() + int(data.get("expires_in", 3600)) - 60
        if data.get("refresh_token"):
            conn["refresh_token"] = data["refresh_token"]
        name = "YouTube channel"
        status, info, _ = _http(
            "GET", "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
            headers={"Authorization": f"Bearer {data['access_token']}"})
        if status == 200 and isinstance(info, dict) and info.get("items"):
            name = info["items"][0].get("snippet", {}).get("title") or name
        conn["account"] = name
        conn["_account_name"] = name
        set_connection("youtube", conn)
        add_account("youtube", name, conn)
        return ["youtube"]

    if platform == "tiktok":
        status, data, _ = _http(
            "POST", "https://open.tiktokapis.com/v2/oauth/token/",
            data=_form({
                "client_key": cfg["TIKTOK_CLIENT_KEY"],
                "client_secret": cfg["TIKTOK_CLIENT_SECRET"],
                "code": code, "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            }),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if status != 200 or not isinstance(data, dict) or "access_token" not in data:
            raise SocialError("TikTok sign-in failed: " + _err(data))
        name = "TikTok account"
        status, info, _ = _http(
            "GET", "https://open.tiktokapis.com/v2/user/info/?fields=display_name,username",
            headers={"Authorization": f"Bearer {data['access_token']}"})
        if status == 200 and isinstance(info, dict):
            user = (info.get("data") or {}).get("user") or {}
            name = user.get("username") or user.get("display_name") or name
        tiktok_conn = {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token", ""),
            "open_id": data.get("open_id", ""),
            "expires_at": time.time() + int(data.get("expires_in", 86400)),
            "account": name,
            "_account_name": name,
        }
        set_connection("tiktok", tiktok_conn)
        add_account("tiktok", name, tiktok_conn)
        return ["tiktok"]

    # Meta: one login connects the Facebook Page and its linked Instagram account.
    status, data, _ = _http(
        "GET", GRAPH + "/oauth/access_token?" + urllib.parse.urlencode({
            "client_id": cfg["META_APP_ID"], "client_secret": cfg["META_APP_SECRET"],
            "redirect_uri": redirect_uri, "code": code,
        }))
    if status != 200 or not isinstance(data, dict) or "access_token" not in data:
        raise SocialError("Meta sign-in failed: " + _err(data))
    short_token = data["access_token"]
    status, ll, _ = _http(
        "GET", GRAPH + "/oauth/access_token?" + urllib.parse.urlencode({
            "grant_type": "fb_exchange_token", "client_id": cfg["META_APP_ID"],
            "client_secret": cfg["META_APP_SECRET"], "fb_exchange_token": short_token,
        }))
    user_token = ll["access_token"] if status == 200 and isinstance(ll, dict) and ll.get("access_token") else short_token
    status, pages, _ = _http(
        "GET", GRAPH + "/me/accounts?" + urllib.parse.urlencode({
            "fields": "id,name,access_token,instagram_business_account{id,username}",
            "access_token": user_token,
        }))
    if status != 200 or not isinstance(pages, dict) or not pages.get("data"):
        raise SocialError("No Facebook Page found for this login: " + _err(pages))
    page = None
    for p in pages["data"]:
        if not p.get("access_token"):
            continue
        if page is None or p.get("instagram_business_account"):
            page = p
        if p.get("instagram_business_account"):
            break
    if not page:
        raise SocialError("This login cannot manage a Facebook Page.")
    page_token = page["access_token"]
    connected = []
    fb_name = page.get("name", "Facebook Page")
    fb_conn = {
        "access_token": page_token, "page_id": page["id"],
        "account": fb_name, "_account_name": fb_name,
    }
    set_connection("facebook", fb_conn)
    add_account("facebook", fb_name, fb_conn)
    connected.append("facebook")
    ig = page.get("instagram_business_account") or {}
    if ig.get("id"):
        ig_name = ig.get("username") or "Instagram account"
        ig_conn = {
            "access_token": page_token, "user_id": ig["id"],
            "account": ig_name, "page_id": page["id"],
            "_account_name": ig_name,
        }
        set_connection("instagram", ig_conn)
        add_account("instagram", ig_name, ig_conn)
        connected.append("instagram")
    return connected


# ---------- posting ----------

def _yt_token(conn):
    if conn.get("access_token") and float(conn.get("expires_at") or 0) > time.time() + 60:
        return conn["access_token"]
    if not conn.get("refresh_token"):
        if conn.get("access_token"):
            return conn["access_token"]
        raise SocialError("YouTube is not connected.")
    cfg = provider_config("youtube")
    if not cfg["YOUTUBE_CLIENT_ID"] or not cfg["YOUTUBE_CLIENT_SECRET"]:
        raise SocialError("Add YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET so ClipForge can refresh the YouTube sign-in.")
    status, data, _ = _http(
        "POST", "https://oauth2.googleapis.com/token",
        data=_form({
            "client_id": cfg["YOUTUBE_CLIENT_ID"], "client_secret": cfg["YOUTUBE_CLIENT_SECRET"],
            "refresh_token": conn["refresh_token"], "grant_type": "refresh_token",
        }),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if status != 200 or not isinstance(data, dict) or "access_token" not in data:
        raise SocialError("YouTube sign-in expired. Connect YouTube again. " + _err(data))
    saved = load_connections().get("youtube")
    if saved and saved.get("refresh_token") == conn.get("refresh_token"):
        saved["access_token"] = data["access_token"]
        saved["expires_at"] = time.time() + int(data.get("expires_in", 3600)) - 60
        set_connection("youtube", saved)
    return data["access_token"]


def post_youtube(conn, video_path, title, description, hashtags, public=True):
    token = _yt_token(conn)
    size = os.path.getsize(video_path)
    tags = [h.lstrip("#") for h in (hashtags or "").split() if h][:15]
    meta = {
        "snippet": {
            "title": (title or "Clip")[:100],
            "description": caption_text(title, description, hashtags)[:4900],
            "tags": tags,
            "categoryId": "22",
        },
        "status": {"privacyStatus": "public" if public else "private",
                   "selfDeclaredMadeForKids": False},
    }
    status, data, headers = _http(
        "POST",
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Length": str(size),
                 "X-Upload-Content-Type": "video/mp4"},
        json_body=meta,
    )
    location = headers.get("location")
    if status not in (200, 201) or not location:
        raise SocialError("YouTube upload start failed: " + _err(data))
    with open(video_path, "rb") as f:
        raw = f.read()
    status, data, _ = _http("PUT", location, data=raw,
                            headers={"Content-Type": "video/mp4", "Content-Length": str(size)})
    if status not in (200, 201) or not isinstance(data, dict) or not data.get("id"):
        raise SocialError("YouTube upload failed: " + _err(data))
    vid = data["id"]
    return {"ok": True, "id": vid, "url": f"https://www.youtube.com/shorts/{vid}"}


def _tiktok_info(token):
    status, data, _ = _http(
        "POST", "https://open.tiktokapis.com/v2/post/publish/creator_info/query/",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"},
        data=b"",
    )
    if status == 200 and isinstance(data, dict) and isinstance(data.get("data"), dict):
        return data["data"]
    return {}


def _tiktok_token(conn):
    """Return a usable TikTok token. Refresh it when it has expired."""
    token = conn.get("access_token")
    expires = float(conn.get("expires_at") or 0)
    if token and (not expires or expires > time.time() + 60):
        return token
    if not conn.get("refresh_token"):
        if token:
            return token
        raise SocialError("TikTok is not connected.")
    cfg = provider_config("tiktok")
    if not cfg["TIKTOK_CLIENT_KEY"] or not cfg["TIKTOK_CLIENT_SECRET"]:
        if token:
            return token
        raise SocialError("Add TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET so ClipForge can refresh the TikTok sign-in.")
    status, data, _ = _http(
        "POST", "https://open.tiktokapis.com/v2/oauth/token/",
        data=_form({
            "client_key": cfg["TIKTOK_CLIENT_KEY"],
            "client_secret": cfg["TIKTOK_CLIENT_SECRET"],
            "grant_type": "refresh_token",
            "refresh_token": conn["refresh_token"],
        }),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if status != 200 or not isinstance(data, dict) or "access_token" not in data:
        if token:
            return token
        raise SocialError("TikTok sign-in expired. Connect TikTok again. " + _err(data))
    saved = load_connections().get("tiktok")
    if saved and saved.get("refresh_token") == conn.get("refresh_token"):
        saved["access_token"] = data["access_token"]
        saved["expires_at"] = time.time() + int(data.get("expires_in", 86400))
        if data.get("refresh_token"):
            saved["refresh_token"] = data["refresh_token"]
        set_connection("tiktok", saved)
    return data["access_token"]


def post_tiktok(conn, video_path, title, hashtags, public=True):
    token = _tiktok_token(conn)
    info = _tiktok_info(token)
    options = info.get("privacy_level_options") or ["PUBLIC_TO_EVERYONE", "SELF_ONLY"]
    if public and "PUBLIC_TO_EVERYONE" in options:
        level = "PUBLIC_TO_EVERYONE"
    elif "SELF_ONLY" in options:
        level = "SELF_ONLY"
    else:
        level = options[0]
    size = os.path.getsize(video_path)
    chunk = size if size <= 64 * 1024 * 1024 else TIKTOK_CHUNK
    count = max(1, (size + chunk - 1) // chunk)
    cap = caption_text(title, "", hashtags)[:2200]

    def init(privacy):
        return _http(
            "POST", "https://open.tiktokapis.com/v2/post/publish/video/init/",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json; charset=UTF-8"},
            json_body={
                "post_info": {"title": cap, "privacy_level": privacy,
                              "disable_duet": False, "disable_comment": False,
                              "disable_stitch": False},
                "source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                "chunk_size": chunk, "total_chunk_count": count},
            },
        )

    def code_of(data):
        return str((data.get("error") or {}).get("code") or "") if isinstance(data, dict) else ""

    status, data, _ = init(level)
    code = code_of(data)
    if (status != 200 or code not in ("", "ok")) and level != "SELF_ONLY":
        # Apps that did not pass TikTok's audit can post only to the owner.
        status, data, _ = init("SELF_ONLY")
        code = code_of(data)
        if status == 200 and code in ("", "ok"):
            level = "SELF_ONLY"
    if status != 200 or not isinstance(data, dict) or code not in ("", "ok") or not data.get("data"):
        raise SocialError("TikTok post failed: " + _err(data))
    d = data["data"]
    upload_url = d.get("upload_url")
    publish_id = d.get("publish_id")
    if not upload_url:
        raise SocialError("TikTok did not return an upload link.")
    with open(video_path, "rb") as f:
        raw = f.read()
    for i in range(count):
        part = raw[i * chunk:(i + 1) * chunk]
        first = i * chunk
        last = first + len(part) - 1
        st, up, _ = _http("PUT", upload_url, data=part, headers={
            "Content-Type": "video/mp4",
            "Content-Length": str(len(part)),
            "Content-Range": f"bytes {first}-{last}/{size}",
        })
        if st not in (200, 201, 206):
            raise SocialError("TikTok upload failed: " + _err(up))
    note = ""
    if level == "SELF_ONLY":
        note = "Posted as private. TikTok only allows public posts after it audits the app."
    return {"ok": True, "id": publish_id, "url": None, "note": note}


def post_instagram(conn, video_url, caption):
    token = conn.get("access_token")
    ig = conn.get("user_id")
    if not token or not ig:
        raise SocialError("Instagram is not connected. Use a professional account linked to a Facebook Page.")
    status, data, _ = _http(
        "POST", f"{GRAPH}/{ig}/media",
        data=_form({"media_type": "REELS", "video_url": video_url,
                    "caption": caption[:2200], "share_to_feed": "true",
                    "access_token": token}),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if status != 200 or not isinstance(data, dict) or not data.get("id"):
        raise SocialError("Instagram upload start failed: " + _err(data))
    cid = data["id"]
    ready = False
    for _ in range(30):
        time.sleep(POLL_SECONDS)
        st, info, _ = _http("GET", f"{GRAPH}/{cid}?" + urllib.parse.urlencode(
            {"fields": "status_code,status", "access_token": token}))
        if st != 200 or not isinstance(info, dict):
            continue
        code = info.get("status_code")
        if code == "FINISHED":
            ready = True
            break
        if code == "ERROR":
            raise SocialError("Instagram could not process the video: " + _err(info))
    if not ready:
        raise SocialError("Instagram is still processing the video. Try again in a minute.")
    status, data, _ = _http(
        "POST", f"{GRAPH}/{ig}/media_publish",
        data=_form({"creation_id": cid, "access_token": token}),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if status != 200 or not isinstance(data, dict) or not data.get("id"):
        raise SocialError("Instagram publish failed: " + _err(data))
    mid = data["id"]
    url = None
    st, info, _ = _http("GET", f"{GRAPH}/{mid}?" + urllib.parse.urlencode(
        {"fields": "permalink", "access_token": token}))
    if st == 200 and isinstance(info, dict) and info.get("permalink"):
        url = info["permalink"]
    return {"ok": True, "id": mid, "url": url}


def post_facebook(conn, video_url, caption):
    token = conn.get("access_token")
    page = conn.get("page_id")
    if not token or not page:
        raise SocialError("Facebook Page is not connected.")
    # Reels flow: start, send the file link, finish as published.
    status, data, _ = _http(
        "POST", f"{GRAPH}/{page}/video_reels",
        data=_form({"upload_phase": "start", "access_token": token}),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if status == 200 and isinstance(data, dict) and data.get("video_id"):
        vid = data["video_id"]
        upload_url = data.get("upload_url") or f"{RUP_HOST}/{vid}"
        st, up, _ = _http("POST", upload_url,
                          headers={"Authorization": f"OAuth {token}", "file_url": video_url},
                          data=b"")
        if st == 200:
            st2, fin, _ = _http(
                "POST", f"{GRAPH}/{page}/video_reels",
                data=_form({"upload_phase": "finish", "video_id": vid,
                            "video_state": "PUBLISHED", "description": caption[:2200],
                            "access_token": token}),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if st2 == 200 and isinstance(fin, dict) and fin.get("success"):
                return {"ok": True, "id": vid,
                        "url": f"https://www.facebook.com/{page}/videos/{vid}"}
    # Fallback: normal Page video post with a hosted file link.
    status, data, _ = _http(
        "POST", f"{GRAPH}/{page}/videos",
        data=_form({"file_url": video_url, "description": caption[:2200],
                    "access_token": token}),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if status != 200 or not isinstance(data, dict) or not data.get("id"):
        raise SocialError("Facebook post failed: " + _err(data))
    vid = data["id"]
    return {"ok": True, "id": vid, "url": f"https://www.facebook.com/{page}/videos/{vid}"}


def post_to(platform, video_path, video_url, title, description, hashtags, public=True):
    """Post one clip to one connected platform. Never raises."""
    label = LABELS.get(platform, platform)
    conn = get_connection(platform)
    if not conn:
        return {"ok": False, "platform": platform, "label": label,
                "message": label + " is not connected."}
    try:
        if platform == "youtube":
            r = post_youtube(conn, video_path, title, description, hashtags, public=public)
        elif platform == "tiktok":
            r = post_tiktok(conn, video_path, title, hashtags, public=public)
        elif platform == "instagram":
            r = post_instagram(conn, video_url, caption_text(title, description, hashtags))
        elif platform == "facebook":
            r = post_facebook(conn, video_url, caption_text(title, description, hashtags))
        else:
            return {"ok": False, "platform": platform, "label": label,
                    "message": "Unknown platform."}
        r["platform"] = platform
        r["label"] = label
        return r
    except Exception as e:
        return {"ok": False, "platform": platform, "label": label,
                "message": str(e)[:300]}
