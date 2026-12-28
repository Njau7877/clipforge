import urllib.request
_url = "https://raw.githubusercontent.com/Njau7877/clipforge/544ae213f9378db89505af19fb3baed71959c119/downloader.py"
_src = urllib.request.urlopen(_url, timeout=30).read().decode("utf-8")
exec(compile(_src, "downloader.py", "exec"), globals())
