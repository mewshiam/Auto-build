"""APKPure mirror (https://apkpure.net).

Primary path: APKPure's official app API (tapi.pureapk.com), which needs no
Cloudflare bypass. Falls back to FlareSolverr page scraping for older
versions the API does not list (it returns only the ~20 latest).

API: GET https://tapi.pureapk.com/v3/get_app_his_version
     params: package_name, hl=en
     returns: version_list[] with version_name and asset.urls[0] (direct link)
"""

import logging
import re

from bs4 import BeautifulSoup

from src import session, flaresolverr, utils

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept-Language': 'en-US,en;q=0.9',
    'Referer': 'https://apkpure.net/'
}

# Mimics the APKPure Android app so tapi.pureapk.com serves us like a client.
API_URL = "https://tapi.pureapk.com/v3/get_app_his_version"
API_HEADERS = {
    "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 13; Pixel 5 Build/TQ3A.230901.001); APKPure/3.20.34 (Aegon)",
    "Ual-Access-Businessid": "projecta",
    "Ual-Access-ProjectA": '{"device_info":{"abis":["x86_64","arm64-v8a","x86","armeabi-v7a","armeabi"],"android_id":"50f838123d9a9c94","brand":"google","country":"United States","country_code":"US","imei":"","language":"en-US","manufacturer":"Google","mode":"Pixel 5","os_ver":"33","os_ver_name":"13","platform":1,"product":"redfin","screen_height":1080,"screen_width":1920},"host_app_info":{"build_no":"468","channel":"","md5":"6756e53158d6f6c013650a40d8f1147b","pkg_name":"com.apkpure.aegon","sdk_ver":"3.20.34","version_code":3203427,"version_name":"3.20.34"}}',
    "Connection": "Keep-Alive",
    "Accept-Encoding": "gzip",
}


# The API list does not change during a build, but it was fetched twice
# per candidate version (get_download_links + get_download_link) -- 12
# calls for pinterest's 6 candidates in run 72. Cache per package.
_api_cache: dict[str, list | None] = {}
_api_sample_logged: set[str] = set()


def _api_versions(package: str):
    """Return the API's version list for a package, or None on failure."""
    if package in _api_cache:
        return _api_cache[package]
    versions = _fetch_api_versions(package)
    _api_cache[package] = versions
    return versions


def _fetch_api_versions(package: str):
    try:
        res = session.get(
            API_URL,
            headers=API_HEADERS,
            params={"package_name": package, "hl": "en"},
            timeout=20,
        )
        if res.status_code != 200:
            logging.debug(f"APKPure API returned {res.status_code} for {package}")
            return None
        data = res.json()
        versions = data.get("version_list") or []
        if versions:
            logging.info(f"APKPure API: {len(versions)} versions for {package}")
        return versions or None
    except Exception as e:
        logging.debug(f"APKPure API failed for {package}: {e}")
        return None


def _log_api_sample(package: str, versions) -> None:
    """Once per package, log what the API actually lists.

    Run 72: "20 versions" yet no downloadable match for any candidate --
    without the names there is no way to tell absent versions from
    present-but-asset-less entries or a naming mismatch.
    """
    if package in _api_sample_logged or not versions:
        return
    _api_sample_logged.add(package)
    sample = [(v.get("version_name") or "?").strip()
              + ("" if _api_download_url(v) else " (no asset)")
              for v in versions[:5]]
    logging.info(f"APKPure API lists for {package}: {sample} ...")


def _version_name_matches(name: str, version: str) -> bool:
    if not name:
        return False
    if name == version.strip():
        return True
    fn, rn = utils.normalize_version(name), utils.normalize_version(version)
    return bool(fn) and bool(rn) and fn == rn


def _api_match(versions, version: str):
    """Find the API entry matching the requested version.

    Prefers entries that actually have download URLs, since some API entries
    list a version without usable assets.
    """
    # First pass: matching version WITH download URLs
    for v in versions:
        if _version_name_matches((v.get("version_name") or "").strip(), version):
            if _api_download_url(v):
                return v
    # Second pass: matching version even without URLs (caller decides)
    for v in versions:
        if _version_name_matches((v.get("version_name") or "").strip(), version):
            return v
    return None


def get_download_links(version: str, app_name: str, config: str) -> list[str]:
    """Return every direct download URL the API lists for this version.

    The API returns one entry per device variant of the same version, and
    the variants carry different split sets (one has the arm64-v8a config
    split, another armeabi-v7a, another extra languages/densities). Any
    single variant merged alone produces an APK missing the other ABIs, so
    the downloader fetches all of them and combines them into one bundle.
    Returns an empty list when the API has nothing for this version (the
    caller then falls back to the single-link scrape path).
    """
    package = config.get("package", "")
    versions = _api_versions(package)
    if not versions:
        return []
    entries = [v for v in versions
               if _version_name_matches((v.get("version_name") or "").strip(), version)
               and _api_download_url(v)]
    # Prefer a standalone universal APK over combining variants: when one
    # entry is a full APK whose native_code covers every ABI the variant
    # set offers, combining it with a split bundle is destructive —
    # combine_bundles unions top-level entries, so the standalone APK's
    # loose files are poured into the bundle and discarded by the split
    # merge (TikTok 48.1.3 run 72: merged arm64-only splits lacked the
    # P2P relay libraries, patch failed "found 0 target files").
    def _native_code(entry) -> set:
        codes = entry.get("native_code") or (entry.get("asset") or {}).get("native_code") or []
        return {str(c) for c in codes}
    all_abis: set = set()
    for v in entries:
        all_abis |= _native_code(v)
    for v in entries:
        asset_type = str((v.get("asset") or {}).get("type") or "").upper()
        if asset_type == "APK" and all_abis and _native_code(v) >= all_abis:
            logging.info(
                f"APKPure API: standalone universal APK for {app_name} v{version} "
                f"covers {sorted(all_abis)}; using it alone instead of "
                f"combining {len(entries)} variants"
            )
            return [_api_download_url(v)]
    urls: list[str] = []
    for v in entries:
        dl = _api_download_url(v)
        if dl not in urls:
            urls.append(dl)
    if urls:
        logging.info(f"APKPure API: {len(urls)} variant download(s) for {app_name} v{version}")
    return urls


def _api_download_url(entry) -> str | None:
    urls = (entry.get("asset") or {}).get("urls") or []
    return urls[0] if urls else None


def get_latest_version(app_name: str, config: str) -> str:
    package = config.get("package", "")

    # API first: no Cloudflare, no FlareSolverr needed.
    versions = _api_versions(package)
    if versions:
        latest = (versions[0].get("version_name") or "").strip()
        if latest:
            return latest

    # Fallback: scrape the versions page via FlareSolverr.
    url = f"https://apkpure.net/{config['name']}/{config['package']}/versions"
    try:
        response = flaresolverr.get_with_bypass(url, session=session, headers=HEADERS, timeout=60) or session.get(url, headers=HEADERS)
        response.raise_for_status()

        content_size = len(response.content)
        logging.info(f"URL:{response.url} [{content_size}/{content_size}] -> \"-\" [1]")

        soup = BeautifulSoup(response.content, "html.parser")
        version_info = soup.find('div', class_='ver-top-down')

        if version_info and 'data-dt-version' in version_info.attrs:
            return version_info['data-dt-version']

    except Exception as e:
        logging.error(f"Failed to fetch latest version for {app_name}: {e}")

    return None


def get_download_link(version: str, app_name: str, config: str) -> str:
    package = config.get("package", "")

    # API first: direct download URL, no Cloudflare.
    versions = _api_versions(package)
    if versions:
        entry = _api_match(versions, version)
        if entry:
            dl = _api_download_url(entry)
            if dl:
                logging.info(f"APKPure API download link for {app_name} v{version}")
                return dl
        _log_api_sample(package, versions)
        logging.info(f"APKPure API has no downloadable {version} for {app_name}; trying FlareSolverr fallback")

    # Fallback: scrape the download page via FlareSolverr (for older versions).
    url = f"https://apkpure.net/{config['name']}/{config['package']}/download/{version}"

    try:
        response = flaresolverr.get_with_bypass(url, session=session, headers=HEADERS, timeout=60) or session.get(url, headers=HEADERS)
        response.raise_for_status()
        # Carry the solved clearance into the session so the file
        # download that follows presents the cookies + bound UA.
        # Run 72: page solved, generic link found, download 403 for
        # every pinterest/discord version -- the clearance was dropped.
        cookies = getattr(response, "cookies", None)
        if cookies:
            flaresolverr.apply_clearance(
                session, cookies,
                getattr(response, "user_agent", ""),
                domains=(".apkpure.net", ".apkpure.com"))

        content_size = len(response.content)
        logging.info(f"URL:{response.url} [{content_size}/{content_size}] -> \"-\" [1]")

        soup = BeautifulSoup(response.content, "html.parser")

        # 1) Common direct download anchor (id=download_link)
        download_link = soup.find('a', id='download_link')
        if download_link and download_link.get('href'):
            href = download_link['href']
            # Return any d.apkpure.com link or XAPK-like link
            if 'd.apkpure.com' in href or '/b/XAPK/' in href or href.lower().endswith(('.xapk', '.zip')):
                return href
            # Some pages use relative or intermediate links; still return them to be followed.
            return href

        # 2) Some pages embed a 'data-href' attribute on the download button/container
        btn = soup.find(attrs={'data-href': True})
        if btn:
            href = btn['data-href']
            if href:
                return href

        # 3) Regex search for d.apkpure.com XAPK/APK delivery endpoints
        html = response.text
        match = re.search(r'href=[\'\"]?(https?://d\.apkpure\.com/b/(?:XAPK|APK)/[^\'\">]+)[\'\">]?', html, flags=re.IGNORECASE)
        if match:
            dl_url = match.group(1).replace("&amp;", "&")
            logging.info(f"APKPure direct link found via regex for {app_name}")
            return dl_url

        # 4) Regex for direct .xapk/.zip/.apk links sometimes used.
        # Keep the query string: signed delivery URLs 403 without it
        # (the old pattern stopped at ".apk", dropping "?sig=...").
        # Exclude APKPure's own-app promo link (apkpure.net/apkpure/com.apk
        # is the first .apk href on download pages; run 81 pinterest and
        # run 72 discord both "downloaded" it and 403'd). Prefer a link
        # naming the package or version.
        generic = [m.group(1).replace("&amp;", "&") for m in re.finditer(
            r'href=[\'\"]?(https?://[^\'\">]+\.(?:xapk|zip|apk)(?:\?[^\'\">]*)?)[\'\">]?',
            html, flags=re.IGNORECASE)
            if "/apkpure/com.apk" not in m.group(1)
            # Promo links (windows.apk etc.) name neither package nor
            # version; a real delivery link names at least one.
            and (package in m.group(1) or version in m.group(1))]
        if generic:
            dl_url = generic[0]
            # Log host+path (never the query: signed URLs) so a 403 on
            # this last-resort link is diagnosable from the build log.
            from urllib.parse import urlparse
            parsed = urlparse(dl_url)
            logging.info(f"APKPure direct link found (generic) for {app_name}: "
                         f"{parsed.netloc}{parsed.path}")
            return dl_url

        # 5) Some pages render JSON or JS variables with download_url
        match = re.search(r'download_url["\']?\s*[:=]\s*[\'\"]([^\'\"]+)[\'\"]', html, flags=re.IGNORECASE)
        if match:
            dl_url = match.group(1).replace("&amp;", "&")
            logging.info(f"APKPure download_url found in page for {app_name}")
            return dl_url

    except Exception as e:
        logging.error(f"Failed to fetch download link for {app_name} v{version}: {e}")

    return None
