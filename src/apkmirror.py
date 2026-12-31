import re
import json
import logging
from bs4 import BeautifulSoup
from urllib.parse import quote
from src import session

base_url = "https://www.apkmirror.com"
_blocked_by_cloudflare = False
_use_trawl = False
_browser_user_agent = ""


def _sync_browser_session(cookies: dict, user_agent: str = "") -> None:
    """Adopt a browser service's cookies AND its User-Agent.

    Cloudflare clearance cookies are bound to the browser's UA: syncing
    the cookies alone (the old behavior) let pages load through
    FlareSolverr but the direct APK file download then 403'd, because
    the curl_cffi session presented a different UA than the one the
    clearance was issued to (runs 38-44: six apps stuck exactly there).
    """
    global _browser_user_agent
    for name, value in (cookies or {}).items():
        session.cookies.set(name, value, domain=".apkmirror.com")
    if user_agent:
        _browser_user_agent = user_agent
        session.headers["User-Agent"] = user_agent


def download_headers() -> dict:
    """Headers for the direct APK file download: browser UA (when a
    clearance was solved) plus a same-site Referer, which APKMirror's
    download endpoint expects."""
    headers = {"Referer": base_url + "/"}
    if _browser_user_agent:
        headers["User-Agent"] = _browser_user_agent
    return headers


def refresh_clearance() -> bool:
    """Re-solve the APKMirror front page to refresh clearance cookies
    + UA after a file-download 403. Returns True when a fresh browser
    session was synced."""
    try:
        from src import flaresolverr

        result = flaresolverr.solve(base_url + "/", timeout=60, wait_seconds=5)
    except Exception as exc:
        logging.debug("APKMirror clearance refresh failed: %s", exc)
        return False
    if result and result.get("cookies"):
        _sync_browser_session(result["cookies"], result.get("user_agent", ""))
        logging.info("APKMirror clearance refreshed through FlareSolverr")
        return True
    return False


class ApkMirrorBlocked(RuntimeError):
    """APKMirror declined this runner before it served an application page."""


def _app_slug_candidates(config: dict) -> list[str]:
    """Return the small set of valid-looking APKMirror app slugs to try.

    On APKMirror the publisher slug and app slug are sometimes identical
    (for example ``/apk/pinterest/pinterest/``), while a human-readable app
    title can be much longer.  Trying the publisher as a final fallback fixes
    those genuine 404s without a site-wide search or browser automation.
    """
    candidates = [
        config.get("app_slug"),
        config.get("name"),
        config.get("org"),
    ]
    return list(dict.fromkeys(slug for slug in candidates if slug))


def _cf_get(url, **kwargs):
    """Fetch with Cloudflare handling via the CI browser service.

    When APKMirror serves a Turnstile challenge, route the request through
    trawl (the browser-rendering service already in CI). Once a challenge is
    seen, stay in trawl mode for the rest of the build instead of abandoning
    APKMirror: cookies from the rendered page are reused, and trawl is used
    again if a later request gets challenged.
    """
    global _blocked_by_cloudflare, _use_trawl
    if _blocked_by_cloudflare:
        raise ApkMirrorBlocked("APKMirror blocked this runner earlier in the build")

    kwargs.setdefault("timeout", 20)

    def _via_trawl():
        """Render the page through trawl and sync cookies to the session."""
        from src import trawl

        rendered = trawl.fetch(url)
        if rendered:
            _sync_browser_session(rendered.cookies,
                                  getattr(rendered, "user_agent", "") or "")
            logging.info("APKMirror page obtained through the CI browser service")
            return rendered
        return None

    def _via_flaresolverr():
        """Solve the Cloudflare challenge via FlareSolverr (CI Docker service).

        Trawl is not provisioned in the Auto-build workflow, but FlareSolverr
        is (it already backs APKPure/Uptodown/etc.). When APKMirror serves a
        Turnstile challenge, render the page through FlareSolverr's browser,
        sync the clearance cookies to the session, and return a response-like
        object so the normal APKMirror scraping can continue.
        """
        from src import flaresolverr

        result = flaresolverr.solve(url, timeout=60, wait_seconds=5)
        if result and result.get("html"):
            _sync_browser_session(result.get("cookies", {}),
                                  result.get("user_agent", ""))
            logging.info("APKMirror page obtained through FlareSolverr")
            return flaresolverr.FlareSolverrResponse(
                url=result.get("url", url),
                html=result["html"],
                cookies=result.get("cookies", {}),
            )
        return None

    def _via_browser():
        """Try trawl first, then FlareSolverr, to get past a Cloudflare challenge."""
        for via in (_via_trawl, _via_flaresolverr):
            try:
                rendered = via()
                if rendered:
                    return rendered
            except Exception as exc:
                logging.debug("APKMirror browser fallback failed: %s", exc)
        return None

    def _is_challenge(response) -> bool:
        if response.status_code != 403:
            return False
        body = response.text[:2000].lower()
        return response.headers.get("cf-mitigated") == "challenge" or "cloudflare" in body

    # If a previous request needed a browser, try direct first (cookies may
    # hold), then fall back to the browser services without giving up.
    if _use_trawl:
        response = session.get(url, **kwargs)
        if not _is_challenge(response):
            return response
        rendered = _via_browser()
        if rendered:
            return rendered

    response = session.get(url, **kwargs)
    if _is_challenge(response):
        # A browser-rendering service (trawl if provisioned, else the
        # FlareSolverr Docker service the workflow runs) supplies ordinary
        # page HTML/cookies past the Turnstile challenge. If neither can
        # obtain a page, preserve the existing provider fallback.
        rendered = _via_browser()
        if rendered:
            _use_trawl = True
            return rendered
        _blocked_by_cloudflare = True
        logging.warning(
            "APKMirror served a Cloudflare challenge; skipping APKMirror "
            "for this build instead of launching a browser."
        )
        raise ApkMirrorBlocked("APKMirror Cloudflare challenge")
    return response

def extract_base_version(version: str) -> str:
    """Extract base version from CLI version string which may include variant.
    
    E.g., "18.0.3.954559732-release-arm64-v8a" -> "18.0.3.954559732"
    """
    import re
    # Match version number at start, stop before -release, -beta, -alpha, or arch markers
    m = re.match(r'^(\d[\d.]*\d)(?:-(?:release|beta|alpha|arm64|armeabi|universal|x86|noarch|dpi).*)?$', version, re.IGNORECASE)
    if m:
        return m.group(1)
    # Fallback: split on known variant markers
    for marker in ['-release-', '-beta-', '-alpha-', '-arm64', '-armeabi', '-universal-', '-x86', '-noarch']:
        if marker in version.lower():
            idx = version.lower().find(marker)
            return version[:idx]
    return version


def get_build_number_for_version(version: str, config: dict) -> tuple[str | None, str]:
    """Fetch build number for a specific version from APKMirror.
    Returns (build_number, format_type) where format_type is 'parentheses' or 'build_suffix'.
    Returns the LOWEST build number found, since patches are typically made for initial builds."""
    try:
        main_url = f"{base_url}/apk/{config['org']}/{config['name']}/"
        response = _cf_get(main_url)
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            # Collect all build numbers for this version
            builds_found = []
            for link in soup.find_all('a', href=True):
                text = link.get_text()
                if version in text:
                    # Format 1: "32.30.0(1575420)" -> parentheses
                    build_match = re.search(rf'{re.escape(version)}\((\d+)\)', text)
                    if build_match:
                        builds_found.append((build_match.group(1), 'parentheses'))
                    # Format 2: "6.6 build 006" -> build suffix
                    build_match = re.search(rf'{re.escape(version)}\s+build\s+(\d+)', text, re.IGNORECASE)
                    if build_match:
                        builds_found.append((build_match.group(1), 'build_suffix'))
            
            # Return the lowest build number (patches are typically for initial builds)
            if builds_found:
                # Sort by build number (as integer) and return the lowest
                builds_found.sort(key=lambda x: int(x[0]))
                return builds_found[0]
    except Exception as e:
        logging.debug(f"Could not fetch build number: {e}")
    return None, None

def discover_app_main_url(config: dict) -> str | None:
    """Use APKMirror's search endpoint to discover the correct main app page URL when
    the configured 'org/name' combination doesn't match APKMirror's actual URL slugs.
    
    For example, config has org='duolingo', name='duolingo' but the actual page is at
    /apk/duolingo/duolingo-duolingo/. This function searches APKMirror and finds the
    correct main page URL by matching the org and the package name (most reliable).
    
    Returns the full main page URL if found, or None if discovery fails."""
    try:
        org = config.get('org', '')
        name = config.get('name', '')
        package = config.get('package', '')
        
        # Build search query - use package name if available (most precise), else app name
        # Strip ".apk" or trailing dashes from name for cleaner search
        query_terms = []
        if package:
            query_terms.append(package)
        if name:
            query_terms.append(name.replace('-', ' '))
        
        for query in query_terms:
            search_url = f"{base_url}/?post_type=app_release&searchtype=app&s={quote(query)}"
            logging.info(f"Searching APKMirror for app: {search_url}")
            
            try:
                response = _cf_get(search_url)
                if response.status_code != 200:
                    continue
                
                soup = BeautifulSoup(response.content, "html.parser")
                
                # Find all /apk/{org}/{slug}/ links - these are candidate main app pages
                # We prioritize matches under the same 'org' as the config
                found_links = set()
                for link in soup.find_all('a', href=True):
                    href = link['href']
                    # Match pattern /apk/{org}/{slug}/ but NOT /apk/{org}/{slug}/{anything-else}
                    m = re.match(r'^(/apk/[a-z0-9._-]+/[a-z0-9._-]+/)$', href)
                    if m:
                        found_links.add(m.group(1))
                
                if not found_links:
                    continue
                
                # Prefer links under the configured org
                org_links = [link for link in found_links if link.startswith(f"/apk/{org}/")]
                
                # Among org-matching links, find the one most likely to be the right app
                # Strategy: pick one whose slug contains the configured name as a substring
                # If multiple, prefer the shorter slug (more "exact" match)
                candidates = org_links if org_links else list(found_links)
                
                # Filter candidates: prefer those containing 'name' in the slug
                name_matches = [link for link in candidates if name and name in link]
                if name_matches:
                    candidates = name_matches
                
                # Sort by slug length (shorter = more specific match)
                candidates.sort(key=lambda x: len(x))
                
                if candidates:
                    discovered = base_url + candidates[0]
                    logging.info(f"✓ Discovered main app page via search: {discovered}")
                    return discovered
            except Exception as e:
                logging.debug(f"Error during search query '{query}': {e}")
                continue
        
        logging.debug("No matching app found via search")
        return None
        
    except Exception as e:
        logging.debug(f"Error in discover_app_main_url: {e}")
        return None

def _scrape_release_url_from_soup(soup, version: str, config: dict, build_number: str = None, build_format: str = None) -> str | None:
    """Scan a BeautifulSoup-parsed main app page for a release link matching the version.
    Returns the full release page URL if found, else None."""
    # Generate version variations (original + stripped of leading zeros like 26.04.05 -> 26.4.5)
    version_variants = [version]
    clean_v = ".".join(str(int(p)) if p.isdigit() else p for p in version.split('.'))
    if clean_v != version:
        version_variants.append(clean_v)

    app_slug = (config.get('name') or config.get('app_slug') or '').lower()

    for v in version_variants:
        version_parts = v.split('.')
        min_depth = 2 if len(version_parts) >= 2 else 1
        
        for i in range(len(version_parts), min_depth - 1, -1):
            current_ver = ".".join(version_parts[:i])
            current_ver_dash = "-".join(version_parts[:i])
            
            candidates = []
            for link in soup.find_all('a', href=True):
                href = link['href'].lower()
                if not href.startswith('/apk/'):
                    continue
                # Ensure the link belongs to this app
                if app_slug and app_slug not in href:
                    continue
                # Check version pattern properly bounded
                ver_pattern = re.escape(current_ver_dash)
                if re.search(rf'(?:^|[/-]){ver_pattern}(?:[/-]|$)', href):
                    # Skip excluded variants (e.g., beta when config says exclude_variant=beta)
                    exclude = config.get('exclude_variant', '')
                    if exclude and exclude.lower() in href.lower():
                        continue
                    # A beta/alpha page slug also ends in -release
                    # (…-2026-11-20-beta-release); it is not the release
                    # channel and must not win over / masquerade as it.
                    slug = href.rstrip('/')
                    priority = 0 if slug.endswith('-release') and '-beta-' not in slug and '-alpha-' not in slug else 1
                    candidates.append((priority, link['href']))
            
            if candidates:
                candidates.sort(key=lambda x: (x[0], len(x[1])))
                chosen = candidates[0][1]
                full_url = base_url + chosen
                logging.info(f"✓ Found release page on main listing for {current_ver}: {full_url}")
                return full_url
    
    return None

def find_release_page_from_main(version: str, config: dict, build_number: str = None, build_format: str = None) -> str | None:
    """Scrape the main app listing page on APKMirror to find the correct release page URL
    for a specific version. This avoids URL construction from config fields, which may not
    match APKMirror's actual URL slugs (e.g., 'duolingo' vs 'duolingo-language-lessons').
    
    Strategy:
    1. Try the configured main page (org/name from config)
    2. If that 404s, use APKMirror search to discover the correct main page URL
    3. Scrape release links from whichever main page works
    
    Returns the full release page URL if found, or None if scraping fails."""
    try:
        # Step 1: Try configured main page first (works for most apps)
        main_url = f"{base_url}/apk/{config['org']}/{config['name']}/"
        response = _cf_get(main_url)
        
        soup = None
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            result = _scrape_release_url_from_soup(soup, version, config, build_number, build_format)
            if result:
                return result
            logging.debug(f"Main page accessible but no version match: {main_url}")
        else:
            logging.info(f"Configured main page returned {response.status_code}: {main_url}")
        
        # Step 2: If configured main page failed or didn't yield a match, try discovering
        # the correct main page via APKMirror's search endpoint
        discovered_url = discover_app_main_url(config)
        if discovered_url and discovered_url != main_url:
            logging.info(f"Trying discovered main page: {discovered_url}")
            response = _cf_get(discovered_url)
            if response.status_code == 200:
                soup = BeautifulSoup(response.content, "html.parser")
                result = _scrape_release_url_from_soup(soup, version, config, build_number, build_format)
                if result:
                    return result
        
        logging.debug(f"Could not find release page URL from main listing for version {version}")
        return None
        
    except Exception as e:
        logging.debug(f"Error scraping main page for release URL: {e}")
        return None

def get_download_link(version: str, app_name: str, config: dict, arch: str = None) -> str:
    # NOTE: _blocked_by_cloudflare is deliberately NOT reset here. A
    # Cloudflare block is a property of this runner/host, not of the
    # candidate version; resetting it made pinterest re-solve the same
    # app page for all 6 candidate versions (~65s each, run 72).
    if not version:
        logging.error(f"No version provided for {app_name}")
        return None
    # Strip variant suffix from CLI version string (e.g., "18.0.3.954559732-release-arm64-v8a" -> "18.0.3.954559732")
    # The variant info is used for filtering, not URL construction.
    original_version = version
    version = extract_base_version(version)
    if version != original_version:
        logging.info(f"Stripped variant from version: {original_version} -> {version}")
    # A bundle-compatible "-release" version must not be satisfied by the
    # beta/alpha build of the same numeric version (SoundCloud
    # 2026.11.20-beta downloaded for 2026.11.20-release; every patch then
    # skipped as incompatible). Exclude those channels from the scrape so
    # the downloader falls through to the next compatible version instead.
    if original_version.lower().endswith('-release') and not config.get('exclude_variant'):
        config = {**config, 'exclude_variant': 'beta'}
        
    target_arch = arch if (arch and arch != "universal") else config.get('arch', 'universal')
    
    criteria = [config['type'], target_arch, config['dpi']]
    
    # --- UNIVERSAL URL FINDER WITH VALIDATION ---
    # Extract build number if present (e.g., "32.30.0(1575420)" -> version="32.30.0", build="1575420")
    build_number = None
    build_format = None
    
    # Check for parentheses format: "32.30.0(1575420)"
    build_match = re.search(r'\((\d+)\)$', version)
    if build_match:
        build_number = build_match.group(1)
        build_format = 'parentheses'
        version = version[:build_match.start()]
    else:
        # Check for build suffix format: "6.6 build 002"
        build_match = re.search(r'\s+build\s+(\d+)$', version, re.IGNORECASE)
        if build_match:
            build_number = build_match.group(1)
            build_format = 'build_suffix'
            version = version[:build_match.start()]
        else:
            # Try to fetch build number from APKMirror for this version
            build_number, build_format = get_build_number_for_version(version, config)
            if build_number:
                logging.info(f"Found build number {build_number} for version {version} (format: {build_format})")
    
    version_parts = version.split('.')
    found_soup = None
    correct_version_page = False
    
    # --- PRIMARY APPROACH: Scrape the main app page for the correct release URL ---
    # This is more reliable than constructing URLs from config fields, because
    # APKMirror's actual URL slugs often differ from config values
    # (e.g., 'duolingo' slug vs 'duolingo-language-lessons' actual release name)
    scraped_url = find_release_page_from_main(version, config, build_number, build_format)
    if scraped_url:
        logging.info(f"Trying scraped release URL: {scraped_url}")
        try:
            response = _cf_get(scraped_url)
            if response.status_code == 200:
                soup = BeautifulSoup(response.content, "html.parser")
                page_text = soup.get_text()
                # Quick validation: check version appears on page
                if version in page_text or version.replace('.', '-') in page_text:
                    logging.info(f"✓ Scraped release page validated: {response.url}")
                    found_soup = soup
                    correct_version_page = True
                else:
                    logging.warning(f"Scraped URL returned page but version {version} not found in content")
        except Exception as e:
            logging.warning(f"Error fetching scraped URL: {e}")

    # Once Cloudflare has challenged this runner, generated URL probes cannot
    # succeed. Stop here so one app does not emit misleading 404s for every
    # possible release slug and the configured fallback can run immediately.
    if _blocked_by_cloudflare:
        return None
    
    # --- FALLBACK: Construct URLs from config fields ---
    # Only used if scraping the main page didn't work
    if not correct_version_page:
        logging.info("Scraping didn't find the page, falling back to URL construction...")
        # Use release_prefix if available, otherwise use app name
        release_name = config.get('release_prefix', config['name'])
        app_slugs = _app_slug_candidates(config)
        
        # Loop backwards: Try full version, then strip parts
        for i in range(len(version_parts), 0, -1):
            current_ver_str = "-".join(version_parts[:i])
            
            # If build number exists, append it to the last version part in URL
            if build_number and i == len(version_parts):
                if build_format == 'build_suffix':
                    # e.g., "6-6" + "build-006" -> "6-6-build-006"
                    current_ver_str = current_ver_str + "-build-" + build_number
                else:
                    # e.g., "32-30-0" + "1575420" -> "32-30-01575420"
                    parts = version_parts[:i]
                    parts[-1] = parts[-1] + build_number
                    current_ver_str = "-".join(parts)
            
            # Generate ALL possible URL patterns in priority order
            url_patterns = []
            
            # URL-encode the release_name to handle unicode characters like ․
            encoded_release_name = quote(release_name, safe='')
            org = config.get('org', '')
            encoded_org = quote(org, safe='')

            for app_slug in app_slugs:
                encoded_name = quote(app_slug, safe='')

                # Prefer the explicit release slug; it is more stable than a
                # display name and supports apps whose title changes over time.
                url_patterns.append(f"{base_url}/apk/{org}/{encoded_name}/{encoded_release_name}-{current_ver_str}-release/")

                if release_name != app_slug:
                    url_patterns.append(f"{base_url}/apk/{org}/{encoded_name}/{encoded_name}-{current_ver_str}-release/")

                if org and org != release_name and org != app_slug:
                    url_patterns.append(f"{base_url}/apk/{org}/{encoded_name}/{encoded_org}-{current_ver_str}-release/")

                url_patterns.append(f"{base_url}/apk/{org}/{encoded_name}/{encoded_release_name}-{current_ver_str}/")

                if release_name != app_slug:
                    url_patterns.append(f"{base_url}/apk/{org}/{encoded_name}/{encoded_name}-{current_ver_str}/")

                if org and org != release_name and org != app_slug:
                    url_patterns.append(f"{base_url}/apk/{org}/{encoded_name}/{encoded_org}-{current_ver_str}/")
            
            # Remove duplicate patterns
            url_patterns = list(dict.fromkeys(url_patterns))
            
            for url in url_patterns:
                logging.info(f"Checking potential release URL: {url}")
                
                try:
                    response = _cf_get(url)
                    if response.status_code == 200:
                        soup = BeautifulSoup(response.content, "html.parser")
                        page_text = soup.get_text()

                        # APKMirror serves its 404 page with HTTP 200 through
                        # FlareSolverr, and the page echoes the requested URL
                        # (which contains the version string), so a naive
                        # version-in-text check false-positives on it. Reject
                        # APKMirror's error page explicitly.
                        title_text_404 = (soup.find('title').get_text() if soup.find('title') else '')
                        if 'whoops' in page_text.lower() and (
                            '404' in title_text_404 or '404' in page_text[:2000]
                        ):
                            logging.info(f"APKMirror 404 page (via 200) for {url}; treating as not found")
                            continue

                        # VALIDATION: Check if this page is for our EXACT version
                        # Check multiple possible version formats
                        version_checks = [
                            version,  # 6.6
                            version.replace('.', '-'),  # 6-6
                            current_ver_str,  # 6-6-build-002 (if stripped)
                            ".".join(version_parts[:i])  # 6.6 (if stripped)
                        ]
                        # APKMirror sometimes drops channel suffixes like
                        # -stable from the displayed version (351.11-stable
                        # listed as 351.11). Accept the suffix-stripped form.
                        _suffix_stripped = re.sub(
                            r'-(stable|beta|alpha|release|prod|final)$', '', version, flags=re.I
                        )
                        if _suffix_stripped != version:
                            version_checks.append(_suffix_stripped)
                            version_checks.append(_suffix_stripped.replace('.', '-'))
                        
                        # Add build suffix format if we have a build number
                        if build_number:
                            if build_format == 'build_suffix':
                                version_checks.append(f"{version} build {build_number}")  # 6.6 build 002
                                version_checks.append(f"{version.replace('.', '-')}-build-{build_number}")  # 6-6-build-002
                            else:
                                version_checks.append(f"{version}({build_number})")  # 32.30.0(1575420)
                        
                        # Also check page title and headings for version
                        title_tag = soup.find('title')
                        headings = soup.find_all(['h1', 'h2', 'h3'])
                        
                        is_correct_page = False
                        
                        # Check in page text
                        for check in version_checks:
                            if check and check in page_text:
                                # Accept version match if it's the base version or includes build info
                                if check == version or check == version.replace('.', '-') or check == current_ver_str:
                                    is_correct_page = True
                                    break
                        
                        # Check in title and headings
                        if not is_correct_page:
                            for heading in headings:
                                heading_text = heading.get_text()
                                for check in version_checks:
                                    if check and check in heading_text:
                                        is_correct_page = True
                                        break
                                if is_correct_page:
                                    break
                        
                        if not is_correct_page and title_tag:
                            title_text = title_tag.get_text()
                            for check in version_checks:
                                if check and check in title_text:
                                    is_correct_page = True
                                    break
                        
                        if is_correct_page:
                            content_size = len(response.content)
                            logging.info(f"✓ Correct version page found: {response.url}")
                            found_soup = soup
                            correct_version_page = True
                            break  # Found correct page!
                        else:
                            # Page exists but doesn't have our version as primary
                            logging.warning(f"Page found but not for version {version}: {url}")
                            # Save as fallback ONLY if we haven't found any page yet
                            if found_soup is None:
                                found_soup = soup
                                logging.warning(f"Saved as fallback page (may list multiple versions)")
                            continue
                            
                    elif response.status_code == 404:
                        logging.info(f"URL not found (404): {url}")
                        continue
                    else:
                        logging.warning(f"URL {url} returned status {response.status_code}")
                        continue
                        
                except Exception as e:
                    logging.warning(f"Error checking {url}: {str(e)[:50]}")
                    continue
            
            if correct_version_page:
                break  # Found correct page for this version part
    
    # If we didn't find the exact version page but found a fallback
    if not correct_version_page and found_soup:
        logging.warning(f"Using fallback page for {app_name} {version} (may contain multiple versions)")
    
    if not found_soup:
        logging.error(f"Could not find any release page for {app_name} {version}")
        return None
    
    # --- VARIANT FINDER (works with both exact pages and fallback pages) ---
    rows = found_soup.find_all('div', class_='table-row')
    if not rows:
        table = found_soup.find('div', class_='variants-table')
        if table:
            rows = table.find_all('div', class_='table-row')
    if not rows:
        # Markup drift fallback: any element whose class mentions a row,
        # or table rows, that carries a download-ish link.
        rows = found_soup.find_all(
            lambda tag: tag.name in ('div', 'li', 'tr')
            and any('row' in c for c in (tag.get('class') or []))
        )
    if not rows:
        rows = [
            el for el in found_soup.find_all(['div', 'li', 'tr'])
            if el.find('a', href=lambda h: h and ('download' in h.lower() or '/variant' in h.lower()))
        ]
    download_page_url = None
    
    def _row_matches(row_text: str) -> bool:
        r = row_text.lower()
        if 'variant' in r and 'arch' in r and 'version' in r:
            return False  # Skip header row

        # Type: APK and BUNDLE are interchangeable here. APKMirror labels
        # many modern apps BUNDLE even when the config says APK (and vice
        # versa); the build merges split bundles via APKEditor either way.
        c_type = (config.get('type') or '').lower()
        if c_type in ('apk', 'bundle'):
            if 'apk' not in r and 'bundle' not in r:
                return False
        elif c_type and c_type not in r:
            return False

        # Arch: a universal/noarch row works for any target. Otherwise match
        # on the individual ABI tokens, so compound targets like
        # 'arm64-v8a + armeabi' match rows listing those ABIs.
        t_arch = (target_arch or 'universal').lower()
        if 'universal' in r or 'noarch' in r:
            pass
        elif t_arch in ['universal', 'noarch', '']:
            if not any(a in r for a in ['arm64-v8a', 'armeabi-v7a', 'arm64', 'armeabi']):
                return False
        else:
            want = [a for a in ('arm64-v8a', 'armeabi-v7a', 'arm64', 'armeabi', 'x86_64', 'x86') if a in t_arch]
            if want:
                if not any(a in r for a in want):
                    return False
            elif t_arch not in r:
                return False

        c_dpi = (config.get('dpi') or 'nodpi').lower()
        if c_dpi in ['nodpi', '120-640dpi', 'all', '']:
            # All DPIs acceptable for universal/nodpi/bundle
            pass
        elif c_dpi not in r:
            return False

        return True

    # Helper to find download link in a row
    def _extract_row_link(row) -> str | None:
        for a in row.find_all('a', href=True):
            href = a['href']
            if href.endswith('#disqus_thread'):
                continue
            if '-android-apk-download' in href or href.rstrip('/').endswith('-download'):
                return _abs_url(href)
        link = row.find('a', class_='accent_color')
        if link and 'href' in link.attrs and not link['href'].endswith('#disqus_thread'):
            return _abs_url(link['href'])
        # Broader fallback: any in-row link that looks like a variant /
        # download target (APKMirror markup drifts between app pages).
        for a in row.find_all('a', href=True):
            href = a['href']
            if href.endswith('#disqus_thread'):
                continue
            low = href.lower()
            if 'download' in low or '/variant' in low or low.endswith(('.apk', '.apkm', '.xapk')):
                return _abs_url(href)
        return None

    # Try to find exact version match first
    for row in rows:
        row_text = row.get_text()
        if 'variant' in row_text.lower() and 'arch' in row_text.lower():
            continue
        
        # Check if row contains our exact version
        if version in row_text or version.replace('.', '-') in row_text:
            if _row_matches(row_text):
                download_page_url = _extract_row_link(row)
                if download_page_url:
                    break
    
    # If exact version not found, try to find any variant matching criteria
    if not download_page_url:
        for row in rows:
            row_text = row.get_text()
            if 'variant' in row_text.lower() and 'arch' in row_text.lower():
                continue
            if _row_matches(row_text):
                # Check if this looks like a variant row (has version numbers)
                if re.search(r'\d+(\.\d+)+', row_text):
                    download_page_url = _extract_row_link(row)
                    if download_page_url:
                        match = re.search(r'(\d+(\.\d+)+(\.\w+)*)', row_text)
                        if match:
                            actual_version = match.group(1)
                            logging.warning(f"Using variant {actual_version} (criteria match)")
                        break
    
    # Last resort: any variant row with a download link and a version
    # number. Better to attempt the closest variant than to fail the
    # download outright when APKMirror's labels drift from the config.
    if not download_page_url:
        for row in rows:
            row_text = row.get_text()
            if 'variant' in row_text.lower() and 'arch' in row_text.lower():
                continue
            if re.search(r'\d+(\.\d+)+', row_text):
                download_page_url = _extract_row_link(row)
                if download_page_url:
                    logging.warning(
                        f"No criteria-matching variant for {app_name} {version}; "
                        f"falling back to first variant row: {row_text[:80]!r}"
                    )
                    break

    # Page-wide fallback: single-variant release pages have no variants
    # table, just a direct download button/link. Scan the whole page for
    # any -android-apk-download target and use the first.
    if not download_page_url:
        for a in found_soup.find_all('a', href=True):
            href = a['href']
            if '-android-apk-download' in href and not href.endswith('#disqus_thread'):
                download_page_url = _abs_url(href)
                logging.warning(
                    f"No variant row for {app_name} {version}; using page-wide "
                    f"download link: {download_page_url}"
                )
                break

    if not download_page_url:
        logging.error(f"No variant found for {app_name} {version} with criteria {criteria}")
        logging.info(f"Variant search saw {len(rows)} candidate rows on the release page")
        for idx, row in enumerate(rows[:5]):  # First 5 rows
            logging.info(f"Row {idx}: {row.get_text()[:120]!r}")
        return None
    
    # --- STANDARD DOWNLOAD FLOW ---
    try:
        response = _cf_get(download_page_url)
        response.raise_for_status()
        content_size = len(response.content)
        logging.info(f"URL:{response.url} [{content_size}/{content_size}] -> Variant Page")
        soup = BeautifulSoup(response.content, "html.parser")

        sub_url = soup.find('a', class_='downloadButton')
        if sub_url:
            final_download_page_url = base_url + sub_url['href']
            response = _cf_get(final_download_page_url)
            response.raise_for_status()
            content_size = len(response.content)
            logging.info(f"URL:{response.url} [{content_size}/{content_size}] -> Download Page")
            soup = BeautifulSoup(response.content, "html.parser")

            link = _extract_final_download_link(soup, response)
            if link:
                return link
            logging.warning(
                "APKMirror download page had no extractable download link "
                f"for {app_name} {version}"
            )
    except Exception as e:
        logging.error(f"Error in download flow: {e}")

    return None


def _extract_final_download_link(soup, response) -> str | None:
    """Extract the actual APK/bundle URL from an APKMirror download page.

    The canonical anchor is ``a#download-link``, but when the page is
    rendered through FlareSolverr the link is sometimes only present in a
    meta-refresh or a script/redirect. Try several patterns before giving
    up, so a rendered interstitial does not lose the download.
    """
    button = soup.find('a', id='download-link')
    if button and button.get('href'):
        return _abs_url(button['href'])

    # Meta refresh: <meta http-equiv="refresh" content="0;url=...">
    meta = soup.find('meta', attrs={'http-equiv': re.compile(r'refresh', re.I)})
    if meta and meta.get('content'):
        m = re.search(r'url\s*=\s*([^;\s]+)', meta['content'], re.I)
        if m:
            return _abs_url(m.group(1).strip('\'"'))

    # Any anchor pointing at an APK/bundle file or APKMirror's download
    # endpoint (download.php / download/?key=...).
    for a in soup.find_all('a', href=True):
        href = a['href']
        low = href.lower()
        if low.endswith(('.apk', '.apkm', '.xapk', '.apks')) or 'download.php' in low:
            return _abs_url(href)

    # Script-embedded URLs (JS redirect / countdown target).
    text = response.text if hasattr(response, 'text') else ''
    for m in re.finditer(r'https?://[^\s\'"<>]+(?:\.apk|\.apkm|\.xapk|download\.php)[^\s\'"<>]*', text):
        return m.group(0)

    return None


def _abs_url(href: str) -> str:
    if href.startswith('http://') or href.startswith('https://'):
        return href
    if href.startswith('//'):
        return 'https:' + href
    return base_url + href

def get_architecture_criteria(arch: str) -> dict:
    """Map architecture names to APKMirror criteria"""
    arch_mapping = {
        "arm64-v8a": "arm64-v8a",
        "armeabi-v7a": "armeabi-v7a", 
        "universal": "universal"
    }
    return arch_mapping.get(arch, "universal")
    
def get_latest_version(app_name: str, config: dict) -> str:
    # _blocked_by_cloudflare not reset: see get_download_link.
    # First try: get from main app page (e.g. /apk/org/name/)
    try:
        main_url = f"{base_url}/apk/{config['org']}/{config['name']}/"
        response = _cf_get(main_url)
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            for h5 in soup.find_all("h5", class_="appRowTitle"):
                row_text = h5.get_text(strip=True)
                if any(skip in row_text.lower() for skip in ["wear os", "daydream", "automotive", "android tv", "beta", "alpha"]):
                    continue
                match = re.search(r'(\d+(\.\d+)+)', row_text)
                if match:
                    return match.group(1)
    except Exception:
        pass
    
    # Original method (keep exactly as you had it)
    url = f"{base_url}/uploads/?appcategory={config['name']}"
    
    response = _cf_get(url)
    response.raise_for_status()
    content_size = len(response.content)
    logging.info(f"URL:{response.url} [{content_size}/{content_size}] -> \"-\" [1]")
    soup = BeautifulSoup(response.content, "html.parser")

    app_rows = soup.find_all("div", class_="appRow")
    version_pattern = re.compile(r'\d+(\.\d+)*(-[a-zA-Z0-9]+(\.\d+)*)*')

    for row in app_rows:
        title_h5 = row.find("h5", class_="appRowTitle")
        if not title_h5 or not title_h5.a:
            continue
        version_text = title_h5.a.get_text(strip=True) or ""
        if "alpha" not in version_text.lower() and "beta" not in version_text.lower():
            match = version_pattern.search(version_text)
            if match:
                version = match.group()
                version_parts = version.split('.')
                base_version_parts = []
                for part in version_parts:
                    if part.isdigit():
                        base_version_parts.append(part)
                    else:
                        break
                if base_version_parts:
                    base_version = '.'.join(base_version_parts)
                    
                    # Check for build number in parentheses like "32.30.0(1575420)"
                    build_match = re.search(r'\((\d+)\)', version_text)
                    if build_match:
                        build_number = build_match.group(1)
                        return f"{base_version}({build_number})"
                    
                    return base_version

    return None
