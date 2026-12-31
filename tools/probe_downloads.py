#!/usr/bin/env python3
"""Probe alternative APK/APKS download sources for the pinned versions that
currently fail to download in CI (instagram/youtube/discord/pinterest).

Run from a GitHub Actions runner (see .github/workflows/probe-downloads.yml)
because runner egress is what matters. A source is WORKING only if it
delivers the exact pinned version (versionCode verified from the file).
Prints one verdict line per source/app; downloads are capped and deleted.
"""
import json
import re
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import quote, urljoin

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from curl_cffi import requests
    S = requests.Session(impersonate="chrome131")
except Exception:  # pragma: no cover
    import requests
    S = requests.Session()
S.headers.update({
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
})

APPS = {
    "instagram": ("com.instagram.android", "458.0.0.58.163", 386421780),
    "youtube": ("com.google.android.youtube", "21.35.448", None),
    "discord": ("com.discord", "351.11", 351011),
    "pinterest": ("com.pinterest", "14.47.0", None),
}
MAX_BYTES = 300 * 1024 * 1024


def fetch(url, timeout=30, **kw):
    return S.get(url, timeout=timeout, allow_redirects=True, **kw)


def is_cf(text):
    t = text[:4000].lower()
    return "just a moment" in t or "cf-chl" in t or "attention required" in t


def page_info(url, needles=()):
    t0 = time.time()
    try:
        r = fetch(url)
        txt = r.text if r.status_code == 200 else ""
        found = [n for n in needles if n in txt]
        return (r, f"status={r.status_code} len={len(txt)} cf={is_cf(txt)} "
                   f"found={found} final={r.url[:95]} {time.time()-t0:.1f}s")
    except Exception as e:
        return None, f"ERROR {type(e).__name__}: {str(e)[:110]}"


def verify_download(url, app, ver, want_code, referer=None):
    """Download (capped), verify zip + versionCode. Returns verdict str."""
    t0 = time.time()
    headers = {"Referer": referer} if referer else {}
    try:
        r = S.get(url, timeout=60, stream=True, headers=headers)
        if r.status_code != 200:
            return f"download status={r.status_code} final={r.url[:95]}"
        path = Path(f"/tmp/probe-{app}.bin")
        size = 0
        with path.open("wb") as f:
            for chunk in r.iter_content(1 << 20):
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_BYTES:
                    break
                f.write(chunk)
        dt = max(time.time() - t0, 0.01)
        if not zipfile.is_zipfile(path):
            head = path.read_bytes()[:80]
            path.unlink(missing_ok=True)
            return f"downloaded {size}B not-zip head={head!r} final={r.url[:95]}"
        from src.utils import apk_version_code
        code = apk_version_code(path)
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
        splits = [n for n in names if n.endswith(".apk")]
        path.unlink(missing_ok=True)
        verdict = "WORKING" if (want_code is None or code == want_code) else "WRONG-VARIANT"
        return (f"{verdict} size={size/1e6:.1f}MB {size/1e6/dt:.1f}MB/s "
                f"versionCode={code} want={want_code} splits={len(splits)} "
                f"final={r.url[:95]}")
    except Exception as e:
        return f"download ERROR {type(e).__name__}: {str(e)[:110]}"


def links_matching(html, base, pattern):
    out = []
    for href in re.findall(r'href=["\']([^"\']+)["\']', html):
        if re.search(pattern, href, re.I):
            out.append(urljoin(base, href.replace("&amp;", "&")))
    return list(dict.fromkeys(out))


# ---------- deep probes (try to actually download) ----------

def probe_aptoide_api(app, pkg, ver, code):
    base = "https://ws75.aptoide.com/api/7/"
    r, info = page_info(f"{base}listAppVersions?package_name={pkg}&limit=100")
    if not r or r.status_code != 200:
        return info
    try:
        data = r.json()
    except Exception:
        return info + " bad-json"
    items = data.get("list") or ((data.get("datalist") or {}).get("list")) or []
    vers = [(it.get("file", {}).get("vername"), it.get("file", {}).get("vercode"))
            for it in items if it.get("package") == pkg]
    hit = [v for v in vers if v[0] and ver in v[0]]
    out = f"versions={len(vers)} newest={vers[:3]} hit={hit}"
    if hit:
        vc = hit[0][1]
        r2, info2 = page_info(f"{base}getAppMeta?package_name={pkg}&vercode={vc}")
        try:
            path = r2.json()["data"]["file"]["path"]
            out += " | " + verify_download(path, app, ver, code)
        except Exception as e:
            out += f" | meta {info2} err={e}"
    return out


def probe_uptodown(app, pkg, ver, code):
    slug = app
    r, info = page_info(f"https://{slug}.en.uptodown.com/android/versions", [ver])
    if not r or r.status_code != 200:
        return info
    html = r.text
    # version rows carry data-version-id / download ids near the version text
    ids = []
    for m in re.finditer(re.escape(ver), html):
        window = html[max(0, m.start() - 600):m.start() + 600]
        ids += re.findall(r'(?:data-version-id|download/|\bid=)["\']?(\d{6,})', window)
    out = f"{info} candidate_ids={list(dict.fromkeys(ids))[:5]}"
    for vid in list(dict.fromkeys(ids))[:3]:
        for suffix in (f"/android/download/{vid}", f"/android/download/{vid}-x"):
            r2, info2 = page_info(f"https://{slug}.en.uptodown.com{suffix}")
            if r2 and r2.status_code == 200:
                dls = links_matching(r2.text, r2.url, r"dw\.uptodown\.com|/dwn/")
                out += f" | {suffix} {info2} dls={len(dls)}"
                if dls:
                    return out + " | " + verify_download(dls[0], app, ver, code, referer=r2.url)
    return out


def probe_apkcombo(app, pkg, ver, code):
    out = []
    for url in (f"https://apkcombo.com/{app}/{pkg}/old-versions/",
                f"https://apkcombo.com/{app}/{pkg}/download/phone-{ver}-apk",
                f"https://apkcombo.com/{app}/{pkg}/download/phone-{ver}-xapk"):
        r, info = page_info(url, [ver, "variant"])
        out.append(f"{url.split('/')[-2] or url}: {info}")
        if r and r.status_code == 200:
            dls = links_matching(r.text, r.url, r"\.(apk|xapk|apks)(\?|$)|dl\.apkcombo|/r2\?")
            if dls:
                out.append(verify_download(dls[0], app, ver, code, referer=r.url))
                break
    return " | ".join(out)


def probe_apkfab(app, pkg, ver, code):
    out = []
    for url in (f"https://apkfab.com/{app}/{pkg}/versions",
                f"https://apkfab.com/{app}/{pkg}"):
        r, info = page_info(url, [ver])
        out.append(f"{url.rsplit('/',1)[-1]}: {info}")
        if r and r.status_code == 200 and ver in r.text:
            dls = links_matching(r.text, r.url, r"download")
            ver_links = [d for d in dls if ver in d] or dls[:3]
            out.append(f"dl_links={ver_links[:3]}")
            break
    return " | ".join(out)


def probe_apkmonk(app, pkg, ver, code):
    out = []
    for url in (f"https://www.apkmonk.com/app/{pkg}/",
                f"https://www.apkmonk.com/download-app/{pkg}/"):
        r, info = page_info(url, [ver])
        out.append(f"{url}: {info}")
        if r and r.status_code == 200:
            dls = links_matching(r.text, r.url, r"download.*\.apk|/down/")
            if dls:
                out.append(f"dl_links={dls[:3]}")
    return " | ".join(out)


def probe_apksupport(app, pkg, ver, code):
    out = []
    for url in (f"https://apk.support/app/{pkg}",
                f"https://apk.support/download-app/{pkg}"):
        r, info = page_info(url, [ver])
        out.append(f"{url}: {info}")
        if r and r.status_code == 200:
            dls = links_matching(r.text, r.url, r"\.apk|download")
            if dls:
                out.append(f"dl_links={dls[:3]}")
    return " | ".join(out)


def probe_generic_old(app, pkg, ver, code, name, urls):
    out = []
    for url in urls:
        r, info = page_info(url, [ver])
        out.append(f"{url[:70]}: {info}")
        if r and r.status_code == 200 and ver in r.text:
            dls = links_matching(r.text, r.url, r"\.(apk|xapk|apks)(\?|$)")
            dl_pages = links_matching(r.text, r.url, r"download")
            if dls:
                out.append(verify_download(dls[0], app, ver, code, referer=r.url))
                break
            if dl_pages:
                out.append(f"dl_pages={[d for d in dl_pages if ver in d][:3] or dl_pages[:2]}")
    return " | ".join(out)


def probe_evozi(app, pkg, ver, code):
    r, info = page_info(f"https://apps.evozi.com/apk-downloader/?id={pkg}", [ver])
    return info + " (Play latest only by design)"


def probe_aurora(app, pkg, ver, code):
    out = []
    for url in ("https://auroraoss.com/api/auth", "https://play.auroraoss.com/api/auth"):
        try:
            r = S.post(url, json={}, timeout=25)
            ok = r.status_code == 200 and len(r.text) > 20
            out.append(f"{url}: status={r.status_code} token_like={ok} len={len(r.text)}")
        except Exception as e:
            out.append(f"{url}: ERROR {type(e).__name__}: {str(e)[:80]}")
    return " | ".join(out)


def probe_apkpure_cdn(app, pkg, ver, code):
    out = []
    for kind in ("APK", "XAPK"):
        for q in (f"version={ver}", f"versionCode={code}" if code else "version=latest"):
            url = f"https://d.apkpure.com/b/{kind}/{pkg}?{q}"
            out.append(f"{kind}?{q}: " + verify_download(url, app, ver, code))
    return " | ".join(out)


def probe_rustore(app, pkg, ver, code):
    r, info = page_info(
        f"https://backapi.rustore.ru/applicationData/overallInfo/{pkg}", [ver, "versionName"])
    return info


PAGE_SOURCES = [
    ("apkbe", lambda a, p: [f"https://www.apkbe.com/app/{p}"]),
    ("apk4fun", lambda a, p: [f"https://www.apk4fun.com/search/?q={quote(p)}"]),
    ("apk-dl", lambda a, p: [f"https://apk-dl.com/{p}"]),
    ("apkdog", lambda a, p: [f"https://apk.dog/{p}"]),
    ("getapk", lambda a, p: [f"https://getapk.org/{p}/"]),
    ("apklee", lambda a, p: [f"https://apklee.com/{p}/"]),
    ("apkflash", lambda a, p: [f"https://apkflash.com/{p}/"]),
    ("apksos", lambda a, p: [f"https://apksos.com/app/{p}"]),
    ("apkaward", lambda a, p: [f"https://apkaward.com/{p}/"]),
    ("apkcafe", lambda a, p: [f"https://apk.cafe/{p}"]),
    ("apkdownload-org", lambda a, p: [f"https://apkdownload.org/{p}/"]),
    ("apkpure-net", lambda a, p: [f"https://apkpure.net/{a}/{p}"]),
    ("apkresult", lambda a, p: [f"https://apkresult.com/{p}/"]),
    ("apkshub", lambda a, p: [f"https://apkshub.com/{p}/"]),
    ("apkfollow", lambda a, p: [f"https://apkfollow.com/app/{p}/"]),
    ("rexdl", lambda a, p: [f"https://rexdl.com/?s={a}"]),
    ("an1", lambda a, p: [f"https://an1.com/?s={a}"]),
    ("modyolo", lambda a, p: [f"https://modyolo.com/?s={a}"]),
    ("apkhome", lambda a, p: [f"https://apkhome.net/?s={a}"]),
    ("apkhihe", lambda a, p: [f"https://apkhihe.com/?s={a}"]),
    ("xiaomi", lambda a, p: [f"https://global.app.mi.com/details?id={p}"]),
    ("samsung", lambda a, p: [f"https://galaxystore.samsung.com/detail/{p}"]),
    ("apkmirror-rss", lambda a, p: [f"https://www.apkmirror.com/apk/{a}/{a}/feed/"]),
    ("androidpot", lambda a, p: [f"https://androidpot.net/apk-downloader?package={p}"]),
]

def probe_gplaydl(app, pkg, ver, code):
    """Anonymous Aurora-dispenser Play download of a specific versionCode
    via gplaydl 2.x (installed by the probe workflow)."""
    import shutil, subprocess, tempfile
    if not shutil.which("gplaydl"):
        return "gplaydl not installed"
    if not code:
        return "no known versionCode to request"
    auth = subprocess.run(["gplaydl", "auth"], capture_output=True, text=True, timeout=300)
    auth_tail = (auth.stdout + auth.stderr).strip().splitlines()[-2:]
    outdir = tempfile.mkdtemp(prefix="gplay-")
    t0 = time.time()
    try:
        proc = subprocess.run(
            ["gplaydl", "download", pkg, "-v", str(code), "-o", outdir],
            capture_output=True, text=True, timeout=600)
        files = sorted(str(f) for f in Path(outdir).rglob("*.apk"))
        sizes = [f"{Path(f).name}={Path(f).stat().st_size/1e6:.1f}MB" for f in files]
        tail = (proc.stdout + proc.stderr).strip().splitlines()[-3:]
        return (f"auth_rc={auth.returncode} auth_tail={auth_tail} "
                f"rc={proc.returncode} {time.time()-t0:.0f}s files={sizes} "
                f"tail={tail}")
    except Exception as e:
        return f"ERROR {type(e).__name__}: {str(e)[:140]}"


def probe_uptodown_module(app, pkg, ver, code):
    """Exercise the integrated src.uptodown mobile-API path end to end."""
    import json as _json
    from src import uptodown
    cfg_path = Path("apps/uptodown") / f"{app}.json"
    config = _json.loads(cfg_path.read_text()) if cfg_path.exists() else {
        "name": app, "package": pkg, "version": ver}
    config.setdefault("arch", "universal")
    links = uptodown.get_download_link_candidates(ver, app, config)
    out = f"candidates={len(links)}"
    for link in links[:4]:
        out += " | " + verify_download(link, app, ver, code)
        if "WORKING" in out:
            break
    return out


def probe_uptodown_debug(app, pkg, ver, code):
    import json as _json
    from bs4 import BeautifulSoup
    from src import uptodown
    cfg_path = Path("apps/uptodown") / f"{app}.json"
    config = _json.loads(cfg_path.read_text()) if cfg_path.exists() else {
        "name": app, "package": pkg, "version": ver}
    base_url, listing = uptodown._get_app_page(config, "/versions")
    if not listing:
        return f"no app page; slugs={uptodown.generate_possible_uptodown_names(config)[:5]}"
    heading = BeautifulSoup(listing.content, "html.parser").find("h1", id="detail-app-name")
    data_code = heading.get("data-code") if heading else None
    out = f"base={base_url} data_code={data_code}"
    seen = []
    for page in range(1, 16):
        response = uptodown._get(f"{base_url}/apps/{data_code}/versions/{page}")
        if not response or response.status_code != 200:
            out += f" page{page}=HTTP{getattr(response,'status_code',None)}"
            break
        try:
            entries = (response.json() or {}).get("data") or []
        except ValueError:
            out += f" page{page}=badjson"
            break
        if not entries:
            out += f" page{page}=empty"
            break
        vers = [e.get("version") for e in entries]
        seen += vers
        if any(ver in (v or "") for v in vers):
            out += f" FOUND page{page} vers={vers}"
            break
    else:
        out += " not in 15 pages"
    out += f" first={seen[:3]} last={seen[-3:]} total={len(seen)}"
    return out


def probe_androidpot(app, pkg, ver, code):
    if not code:
        return "no known versionCode"
    url = f"https://androidpot.net/apps/{pkg}/download/{code}"
    r, info = page_info(url, [ver])
    out = f"{url}: {info}"
    if r and r.status_code == 200:
        dls = links_matching(r.text, r.url, r"\.(xapk|apk)(\?|$)|/download/")
        out += f" dl_links={dls[:4]}"
        for d in dls[:3]:
            if d.rstrip("/").endswith(str(code)):
                continue
            out += " | " + verify_download(d, app, ver, code, referer=r.url)
            break
    return out


DEEP = [
    ("aptoide-api", probe_aptoide_api),
    ("uptodown", probe_uptodown),
    ("apkcombo", probe_apkcombo),
    ("apkfab", probe_apkfab),
    ("apkmonk", probe_apkmonk),
    ("apksupport", probe_apksupport),
    ("apkboat", lambda a, p, v, c: probe_generic_old(a, p, v, c, "apkboat",
        [f"https://www.apkboat.com/{p}/", f"https://www.apkboat.com/{p}/old-versions/"])),
    ("androidapksfree", lambda a, p, v, c: probe_generic_old(a, p, v, c, "aaf",
        [f"https://androidapksfree.com/{a}/{p}/", f"https://{a}.androidapks.com/"])),
    ("apkdone", lambda a, p, v, c: probe_generic_old(a, p, v, c, "apkdone",
        [f"https://apkdone.com/{a}/", f"https://apkdone.com/{a}/old-versions/"])),
    ("evozi", probe_evozi),
    ("aurora-dispenser", probe_aurora),
    ("apkpure-cdn", probe_apkpure_cdn),
    ("rustore", probe_rustore),
    ("gplaydl", probe_gplaydl),
    ("uptodown-module", probe_uptodown_module),
    ("uptodown-debug", probe_uptodown_debug),
    ("androidpot-dl", probe_androidpot),
]


def main():
    only = sys.argv[1:] or list(APPS)
    for app in only:
        pkg, ver, code = APPS[app]
        print(f"\n### {app} {pkg} v{ver} wantCode={code}", flush=True)
        for name, fn in DEEP:
            try:
                print(f"[{name}] {fn(app, pkg, ver, code)}", flush=True)
            except Exception as e:
                print(f"[{name}] ERROR {type(e).__name__}: {str(e)[:140]}", flush=True)
        for name, urlfn in PAGE_SOURCES:
            for url in urlfn(app, pkg):
                _r, info = page_info(url, [ver])
                print(f"[{name}] {info}", flush=True)


if __name__ == "__main__":
    main()
