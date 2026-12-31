import json
import logging
import re
import os
from sys import exit
from pathlib import Path
from os import getenv
import subprocess
import shutil
from src import (
    utils,
    downloader
)

def _should_retry_with_older_version(output: str | None) -> bool:
    """Detect common patterns that indicate the chosen app version is not
    actually compatible with the selected patches (fingerprint mismatch, etc.)."""
    if not output:
        return False
    t = output.lower()
    return (
        "failed to match the fingerprint" in t
        or "patch.patchexception" in t
        or ("fingerprint" in t and "failed" in t)
        or "patching aborted" in t
    )

_APPLYING_ZERO_PATCHES = re.compile(r"applying\s+0\s+patches\b", re.IGNORECASE)
_FILTERING_PATCHES = re.compile(
    r"Filtering patches for\s+(\S+)\s+v(\S+(?:\s+build\s+\d+|\s*\(\d+\))?)",
    re.IGNORECASE,
)
_BUILD_SUFFIX = re.compile(r"(?:\s+build\s+\d+|\s*\(\d+\))\s*$", re.IGNORECASE)

def _version_without_build(version: str) -> str:
    """Drop a trailing `` build <digits>`` or parenthetical build number."""
    return _BUILD_SUFFIX.sub("", version).strip()


def _force_build() -> bool:
    """True when the workflow asked for a forced build (bypass the skip)."""
    return getenv("FORCE_BUILD", "").strip().lower() in ("1", "true", "yes")


def _previous_version(app_name: str, source: str, arch: str) -> str:
    """Previously released version for one app|source|arch, or "" if unknown.

    Prefers env PREV_VERSION (set by the workflow from the release manifest);
    falls back to reading PREV_MANIFEST_PATH directly. Handles both manifest
    shapes: {"entries": [...]} and {"entries": {key: {...}}}.
    """
    prev = getenv("PREV_VERSION", "").strip()
    if prev:
        return prev
    manifest_path = getenv("PREV_MANIFEST_PATH", "").strip()
    if not manifest_path:
        return ""
    try:
        data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except Exception as e:
        logging.warning(f"Could not read previous manifest {manifest_path}: {e}")
        return ""
    entries = data.get("entries", []) if isinstance(data, dict) else []
    key = f"{app_name}|{source}|{arch}"
    if isinstance(entries, dict):
        rec = entries.get(key) or {}
        return (rec.get("resolved_version") or "").strip()
    for rec in entries:
        if isinstance(rec, dict) and rec.get("key") == key:
            return (rec.get("resolved_version") or "").strip()
    return ""


def _compare_versions(version: str, prev_version: str) -> int:
    """Compare two versions: -1 if version < prev, 0 if equal, 1 if newer.

    Uses utils.normalize_version (list[int], dotted numeric parts + build
    number), padded with zeros so "14.45" and "14.45.0" compare equal.
    """
    a = utils.normalize_version(_version_without_build(version))
    b = utils.normalize_version(_version_without_build(prev_version))
    width = max(len(a), len(b))
    a = a + [0] * (width - len(a))
    b = b + [0] * (width - len(b))
    return (a > b) - (a < b)


def _allow_same_version() -> bool:
    """Planner planned this build (source changed / unverified entry),
    so rebuilding the same app version is intentional; publish decides
    whether it posts. Downgrades are still skipped."""
    return getenv("ALLOW_SAME_VERSION", "").strip().lower() in ("1", "true", "yes")


def _should_skip(version: str, prev_version: str,
                 allow_same_version: bool = False) -> bool:
    """True when the resolved version is already released — or older.

    Equality is the old unchanged case. An older version is a downgrade:
    it happens when the download source serves a stale/older APK than the
    release (Pinterest 14.44.0 served after 14.45.0 was released, runs 34–35,
    Nov 2026: the downgrade posted as msg 65, flipped the manifest down,
    then 14.45.0 posted again as msg 67). Skipping it keeps the manifest
    on the highest released version and stops the flip-flop. A deliberate
    downgrade is still possible with a forced build (FORCE_BUILD=1).
    """
    if not version or not prev_version:
        return False
    cmp = _compare_versions(version, prev_version)
    return cmp < 0 or (cmp == 0 and not allow_same_version)

def _unpatched_build_reason(output: str | None, downloaded_version: str) -> str | None:
    """Return why a zero-exit patch CLI run must not be signed, or None to accept.

    An explicit ``Applying 0 patches`` count is a failed build. A
    ``Filtering patches for <package> v<version>`` line is also a failure when
    that version is not the APK just downloaded. A skipped patch with a
    positive apply count and a matching version is a normal build. Missing
    apply-count text is not evidence of zero; a non-zero CLI exit is handled
    by the caller and must not be passed here.
    """
    if not output:
        return None

    if _APPLYING_ZERO_PATCHES.search(output):
        return (
            f"Patch CLI applied 0 patches to v{downloaded_version}; "
            "refusing to sign an unpatched APK"
        )

    downloaded = utils.normalize_version(_version_without_build(downloaded_version))
    for match in _FILTERING_PATCHES.finditer(output):
        package, filtered = match.group(1), match.group(2).strip()
        # The patch CLI truncates long versions with a trailing '...' in its
        # 'Filtering patches' line (e.g. v18.0.3.954559732-release-arm64-v8a...).
        # Drop it so the version comparison below is not a false mismatch.
        filtered = filtered.rstrip('.')
        if utils.normalize_version(_version_without_build(filtered)) != downloaded:
            return (
                f"Patch CLI filtered {package} v{filtered}, "
                f"which is not the downloaded v{downloaded_version}"
            )
    return None

# Returned by run_build() when the store's latest version is already released.
# Distinct from None (build failure) so main() can exit 0 without an APK.
SKIPPED = object()


def run_build(app_name: str, source: str, arch: str = "universal") -> str | None:
    """Build APK for specific architecture.

    Returns the signed APK path, None on failure, or SKIPPED when the store's
    latest version is already released (nothing to build).
    """
    download_files, name = downloader.download_required(source)

    # Log downloaded files for debugging
    logging.info(f"📦 Downloaded {len(download_files)} files for {source}:")
    for file in download_files:
        logging.info(f"  - {file.name} ({file.stat().st_size} bytes)")

    # DETECT SOURCE TYPE BASED ON DOWNLOADED FILES
    is_morphe = False
    is_revanced = False

    # Check file contents to determine source type
    for file in download_files:
        if "morphe-cli" in file.name.lower():
            is_morphe = True
            break
        elif "revanced-cli" in file.name.lower():
            is_revanced = True
            break

    # If not detected by CLI name, check patch file extension
    if not is_morphe and not is_revanced:
        for file in download_files:
            if file.suffix == ".mpp":
                is_morphe = True
                break
            elif file.suffix in [".rvp", ".jar"] and "patches" in file.name.lower():
                is_revanced = True
                break

    # If still not detected, fallback to source name
    if not is_morphe and not is_revanced:
        is_morphe = "morphe" in source.lower() or "custom" in source.lower()
        is_revanced = not is_morphe  # Default to ReVanced if not Morphe

    logging.info(f"🔍 Detected: {'Morphe' if is_morphe else 'ReVanced'} source type")

    # FIND FILES BASED ON DETECTED TYPE
    if is_morphe:
        # Find Morphe files - prefer non-dev version
        cli = utils.find_file(download_files, contains="morphe-cli", suffix=".jar", exclude=["dev"])
        if not cli:
            # Fallback to any Morphe CLI
            cli = utils.find_file(download_files, contains="morphe", suffix=".jar")
        
        if not cli:
            cli = utils.find_file(download_files, suffix=".jar")
        patches = utils.find_file(download_files, contains="patches", suffix=".mpp")
        if not patches:
            # Fallback to any .mpp file
            patches = utils.find_file(download_files, suffix=".mpp")
    else:
        # Find ReVanced files
        cli = utils.find_file(download_files, contains="revanced-cli", suffix=".jar")
        patches = utils.find_file(download_files, contains="patches", suffix=".rvp")
        
        if not patches:
            # Try .jar extension for patches
            patches = utils.find_file(download_files, contains="patches", suffix=".jar")

    # Validate tools
    if not cli:
        logging.error(f"❌ CLI not found for source: {source}")
        logging.error(f"Available files: {[f.name for f in download_files]}")
        return None
    if not patches:
        logging.error(f"❌ Patches not found for source: {source}")
        logging.error(f"Available files: {[f.name for f in download_files]}")
        return None

    logging.info(f"✅ Using CLI: {cli.name}")
    logging.info(f"✅ Using patches: {patches.name}")

    # Uptodown first: its mobile API is the only source verified to deliver
    # exact pinned versions from CI runners (2026-12-31 probe); APKMirror's
    # Cloudflare challenge is unsolvable there and each blocked source
    # ahead of a working one burns minutes per build. The versionCode gate
    # in the downloader still rejects wrong build variants from any source.
    download_methods = [
        downloader.download_uptodown,
        downloader.download_apkmirror,
        downloader.download_apkpure,
        downloader.download_aptoide,
        downloader.download_apkfab,
        downloader.download_github,
        downloader.download_codeberg,
        downloader.download_apkcombo,
    ]

    # Bundle-declared compatible versionCodes (empty = not declared).
    compatible_codes: set[int] = set()
    for cfg_dir in ("apkmirror", "apkpure", "aptoide", "uptodown"):
        cfg_path = Path("apps") / cfg_dir / f"{app_name}.json"
        if cfg_path.exists():
            try:
                package = json.loads(cfg_path.read_text(encoding="utf-8")).get("package", "")
            except Exception:
                package = ""
            if package:
                compatible_codes = utils.get_supported_version_codes(
                    package, str(cli), str(patches))
                break

    input_apk = None
    version = None
    candidates: list[str] = []
    used_method = None
    for method in download_methods:
        apk_path, ver, cands = method(app_name, str(cli), str(patches), arch)
        if not apk_path:
            continue
        # A corrupt download must never reach the patcher: repair it, and if
        # it is still unusable, discard it and try the next source.
        apk_path = utils.ensure_usable_apk(apk_path, app_name, ver or "")
        if apk_path is None:
            logging.warning(f"Discarding unusable download from {method.__name__}; trying next source")
            continue
        # Reject downloads that provably lack the architecture being built.
        # Mirrors serve per-device variants (for example an XAPK whose only
        # ABI split is armeabi-v7a); patching one and shipping it as
        # "universal" produces an APK that refuses to install on 64-bit-only
        # devices. No ABI evidence (no visible splits or libraries) is not
        # a rejection; the post-merge guard below is the backstop.
        abis = utils.download_abis(apk_path)
        required_abis = {"arm64-v8a"} if arch == "universal" else {arch}
        if abis and not required_abis.issubset(abis):
            logging.warning(
                f"Discarding download from {method.__name__}: it provides ABIs "
                f"{sorted(abis)}, which do not cover {arch}; trying next source"
            )
            apk_path.unlink(missing_ok=True)
            continue
        # Reject build variants the patches do not target. Mirrors serve
        # several builds of one versionName; the bundle's fingerprints
        # match only its declared versionCodes (Instagram 458.0.0.58.163:
        # APKPure vc386514715 vs bundle ARM64 vc386421780 — forced
        # patching then fails fingerprint matching). Discarding here lets
        # the next source (e.g. the GitHub storage mirror) serve the
        # correct variant instead of failing the whole build.
        if compatible_codes:
            code = utils.apk_version_code(apk_path)
            if code is not None and code not in compatible_codes:
                logging.warning(
                    f"Discarding download from {method.__name__}: versionCode "
                    f"{code} is not bundle-compatible {sorted(compatible_codes)}; "
                    f"trying next source"
                )
                apk_path.unlink(missing_ok=True)
                continue
        input_apk, version, candidates = apk_path, ver, cands
        used_method = method
        break

    if input_apk is None or not used_method or not version:
        logging.error(f"❌ Failed to download APK for {app_name}")
        logging.error("All download sources failed. Skipping this app.")
        return None

    # Skip the build when the store's latest version is already released,
    # or older than the released version (downgrade — see _should_skip).
    # The download above is what resolves the version; patching, signing and
    # uploading an identical/older APK would only burn quota and Actions
    # minutes, and would flip the manifest down and re-post on the next run.
    prev_version = _previous_version(app_name, source, arch)
    if not _force_build() and _should_skip(version, prev_version, _allow_same_version()):
        reason = (
            "older than the released version"
            if _compare_versions(version, prev_version) < 0
            else "already released"
        )
        logging.info(
            f"⏭️ Downgrade/unchanged: {app_name}/{source}/{arch} v{version} is {reason} "
            f"(previous v{prev_version}); skipping build."
        )
        print(f"⏭️ Skipping: {app_name} v{version} is {reason} (previous v{prev_version}).")
        input_apk.unlink(missing_ok=True)
        return SKIPPED

    # Try the downloaded version first, then (if available) older compatible
    # versions from the patch set. This prevents a single bad/overstated
    # compatibility entry from breaking the whole build.
    versions_to_try: list[str] = [version]
    if candidates and version in candidates:
        versions_to_try += [v for v in candidates if v != version]

    exclude_patches = []
    include_patches = []

    patches_path = Path("patches") / f"{app_name}-{source}.txt"
    if patches_path.exists():
        with patches_path.open('r') as patches_file:
            for line in patches_file:
                line = line.strip()
                if line.startswith('-'):
                    exclude_patches.extend(["-d", line[1:].strip()])
                elif line.startswith('+'):
                    # Inline patch options: + Patch name {key=value, key2=value2}
                    # become: -e "Patch name" -Okey=value -Okey2=value2
                    name_opts = line[1:].strip()
                    opts: list[str] = []
                    if "{" in name_opts and name_opts.rstrip().endswith("}"):
                        name_part, opts_part = name_opts.split("{", 1)
                        name_opts = name_part.strip()
                        for opt in opts_part.rstrip("}").split(","):
                            opt = opt.strip()
                            if opt:
                                opts.append(f"-O{opt}")
                    include_patches.extend(["-e", name_opts, *opts])

    for attempt_idx, ver in enumerate(versions_to_try):
        if attempt_idx > 0:
            logging.warning(
                f"Retrying {app_name}/{source}/{arch} with older version {ver} due to patch failure..."
            )
            # Cleanup any previous attempt artifacts.
            try:
                input_apk.unlink(missing_ok=True)
            except Exception:
                pass

            input_apk, version, _ = used_method(app_name, str(cli), str(patches), arch, override_version=ver)
            if input_apk is None:
                continue
            input_apk = utils.ensure_usable_apk(input_apk, app_name, ver)
            if input_apk is None:
                logging.warning(f"Re-downloaded APK for {ver} is unusable; trying next version")
                continue
            version = ver

        # --- Normalize/merge input into .apk when needed ---
        if input_apk.suffix != ".apk":
            # Check if it is a split bundle (contains multiple .apk files or is .apkm/.xapk/.apks)
            is_bundle = False
            try:
                import zipfile
                if zipfile.is_zipfile(input_apk):
                    with zipfile.ZipFile(input_apk, "r") as z:
                        namelist = z.namelist()
                        has_split_apks = any(n.endswith(".apk") for n in namelist)
                        is_bundle = has_split_apks or input_apk.suffix.lower() in [".apkm", ".xapk", ".apks", ".zip"]
            except Exception as e:
                logging.debug(f"Zip inspection failed for {input_apk}: {e}")

            target_apk = input_apk.with_name(f"{input_apk.stem}.apk" if not input_apk.name.endswith(".apk") else input_apk.name)

            if is_bundle:
                logging.info(f"Input file is a bundle ({input_apk.name}), using APKEditor to merge")
                apk_editor = downloader.download_apkeditor()
                merged_apk = input_apk.with_suffix(".apk")
                merged_apk.unlink(missing_ok=True)

                try:
                    utils.run_process([
                        "java", "-jar", str(apk_editor), "m",
                        "-f",
                        "-i", str(input_apk),
                        "-o", str(merged_apk)
                    ], silent=True, check=True)
                    input_apk.unlink(missing_ok=True)
                    input_apk = merged_apk
                except Exception as e:
                    logging.warning(f"APKEditor merge failed ({e}); checking if file can be used as standalone APK")
                    if input_apk.exists():
                        target_apk.unlink(missing_ok=True)
                        os.replace(input_apk, target_apk)
                        input_apk = target_apk
            else:
                logging.info(f"Normalizing standalone APK filename to {target_apk.name}")
                if input_apk != target_apk:
                    target_apk.unlink(missing_ok=True)
                    os.replace(input_apk, target_apk)
                    input_apk = target_apk

            if not input_apk.exists():
                logging.error("Processed APK file not found")
                raise RuntimeError("Processed APK file not found")

            # Clean up filename: remove build number like (1575420) and -1575420.
            # Only strip 6+ digit build-number tokens so legitimate short version
            # segments (e.g. "app-2_0") are not mangled.
            clean_name = re.sub(r'\(\d+\)', '', input_apk.name)  # Remove (1575420)
            clean_name = re.sub(r'-\d{6,}_', '_', clean_name)  # Remove -1575420_ -> _
            if clean_name != input_apk.name:
                clean_apk = input_apk.with_name(clean_name)
                clean_apk.unlink(missing_ok=True)
                os.replace(input_apk, clean_apk)
                input_apk = clean_apk

            logging.info(f"Normalized APK file: {input_apk}")

        # --- ARCHITECTURE-SPECIFIC PROCESSING ---
        if arch != "universal":
            logging.info(f"Processing APK for {arch} architecture...")
            if arch == "arm64-v8a":
                utils.strip_zip_entries(input_apk, ["lib/x86/*", "lib/x86_64/*", "lib/armeabi-v7a/*"])
            elif arch == "armeabi-v7a":
                utils.strip_zip_entries(input_apk, ["lib/x86/*", "lib/x86_64/*", "lib/arm64-v8a/*"])
        else:
            utils.strip_zip_entries(input_apk, ["lib/x86/*", "lib/x86_64/*"])

        # Final ABI guard: never ship a build whose native libraries do not
        # cover the architecture in its label. (2026-10-30: "universal" X and
        # Reddit builds merged from a single armeabi-v7a variant would not
        # install on 64-bit-only devices.) Failing the attempt is correct;
        # the store keeps serving the previous good build.
        merged_abis = utils.download_abis(input_apk)
        if merged_abis:
            if arch == "universal" and "arm64-v8a" not in merged_abis:
                logging.error(
                    f"Universal build for {app_name} v{version} contains only "
                    f"{sorted(merged_abis)} native libraries; refusing to ship "
                    f"a build that 64-bit-only devices cannot install"
                )
                continue
            if arch != "universal" and arch not in merged_abis:
                logging.error(
                    f"Build for {app_name} v{version} contains only "
                    f"{sorted(merged_abis)} native libraries, not {arch}; "
                    f"refusing to ship it under the {arch} label"
                )
                continue

        # Validate APK integrity (safety net: downloads were already validated,
        # but bundle merging / arch stripping can corrupt the file).
        # Note: Only check integrity here, NOT signature. Merged bundles are
        # unsigned (APKEditor doesn't sign); the APK gets signed after patching.
        logging.info("Checking APK integrity...")
        if not utils.check_apk_integrity(input_apk):
            logging.error(f"APK for {app_name} v{version} is corrupt and could not be repaired; trying next version")
            continue

        # Include architecture in output filename
        output_apk = Path(f"{app_name}-{arch}-patch-v{version}.apk")

        cli_output = None
        try:
            # USE DIFFERENT COMMANDS BASED ON SOURCE TYPE
            if is_morphe:
                logging.info("🔧 Using Morphe patching system...")
                def _morphe_patch(force: bool = False):
                    cmd = [
                        "java", "-jar", str(cli),
                        "patch", "--patches", str(patches),
                        "--out", str(output_apk), str(input_apk),
                        *exclude_patches, *include_patches
                    ]
                    if force:
                        cmd.insert(4, "--force")
                    return utils.run_process(cmd, capture=True, stream=True)
                cli_output = _morphe_patch()
                if _unpatched_build_reason(cli_output, version):
                    # Every patch was skipped as "incompatible" although the
                    # versionName matches the bundle's compatible version:
                    # mirrors serve other build variants of the same version
                    # (different versionCode, e.g. APKPure's Instagram
                    # 458.0.0.58.163 vc386514715 vs the bundle's ARM64
                    # vc386421780) or the beta channel of a -release version
                    # (SoundCloud 2026.11.20-beta vs -release). The CLI's
                    # compatibility gate keys on that exact build, so retry
                    # once with --force; patch fingerprints still decide —
                    # the CLI stops on the first failing patch, so a forced
                    # run either applies the full selection or fails loudly.
                    logging.warning(
                        "0 patches applied (build-variant mismatch); "
                        "retrying once with --force"
                    )
                    output_apk.unlink(missing_ok=True)
                    cli_output = _morphe_patch(force=True)
            else:
                logging.info("🔧 Using ReVanced patching system...")
                cli_name = Path(cli).name.lower()
                is_revanced_v6_or_newer = (
                    'revanced-cli-6' in cli_name or 'revanced-cli-7' in cli_name or 'revanced-cli-8' in cli_name
                )

                if is_revanced_v6_or_newer:
                    cli_output = utils.run_process([
                        "java", "-jar", str(cli),
                        "patch", "-p", str(patches), "-b",
                        "--out", str(output_apk), str(input_apk),
                        *exclude_patches, *include_patches
                    ], capture=True, stream=True)
                else:
                    cli_output = utils.run_process([
                        "java", "-jar", str(cli),
                        "patch", "--patches", str(patches),
                        "--out", str(output_apk), str(input_apk),
                        *exclude_patches, *include_patches
                    ], capture=True, stream=True)

        except subprocess.CalledProcessError as e:
            # Remove temp input apk; we'll re-download if retrying.
            input_apk.unlink(missing_ok=True)
            output_apk.unlink(missing_ok=True)

            if attempt_idx < len(versions_to_try) - 1 and _should_retry_with_older_version(getattr(e, "output", None)):
                continue
            raise

        rejection = _unpatched_build_reason(cli_output, version)
        if rejection:
            logging.error(f"❌ {rejection}")
            input_apk.unlink(missing_ok=True)
            output_apk.unlink(missing_ok=True)
            if attempt_idx < len(versions_to_try) - 1:
                continue
            return None

        # Patch succeeded -> cleanup input and sign.
        input_apk.unlink(missing_ok=True)

        signed_apk = Path(f"{app_name}-{arch}-{name}-v{version}.apk")

        apksigner = utils.find_apksigner()
        if not apksigner:
            raise RuntimeError("apksigner not found")

        if app_name in ("tiktok", "twitter", "x-new"):
            from src.play_updates import disable_play_store_updates
            disable_play_store_updates(output_apk)
            zipalign = shutil.which("zipalign") or str(Path(apksigner).with_name("zipalign"))
            aligned_apk = output_apk.with_suffix(".aligned.apk")
            utils.run_process([zipalign, "-f", "-P", "16", "4", str(output_apk), str(aligned_apk)])
            aligned_apk.replace(output_apk)

        # Signing key: env-driven so every APK (daily + manual builds) is signed
        # with the same private keystore. Defaults keep local runs working with
        # the public keystore; CI always sets these from the SIGNING_* secrets.
        ks_path = os.environ.get("KEYSTORE_PATH", "keystore/public.jks")
        ks_pass = os.environ.get("KEYSTORE_PASS", "public")
        key_pass = os.environ.get("KEY_PASS", ks_pass)
        ks_alias = os.environ.get("KEY_ALIAS", "public")
        ks_type = os.environ.get("KEYSTORE_TYPE", "JKS")

        try:
            utils.run_process([
                str(apksigner), "sign", "--verbose",
                "--ks", ks_path,
                "--ks-type", ks_type,
                "--ks-pass", f"pass:{ks_pass}",
                "--key-pass", f"pass:{key_pass}",
                "--ks-key-alias", ks_alias,
                "--in", str(output_apk), "--out", str(signed_apk)
            ], capture=True, stream=True)
        except Exception as e:
            logging.warning(f"Standard signing failed: {e}")
            logging.info("Trying alternative signing method...")

            utils.run_process([
                str(apksigner), "sign", "--verbose",
                "--min-sdk-version", "21",
                "--ks", ks_path,
                "--ks-type", ks_type,
                "--ks-pass", f"pass:{ks_pass}",
                "--key-pass", f"pass:{key_pass}",
                "--ks-key-alias", ks_alias,
                "--in", str(output_apk), "--out", str(signed_apk)
            ], capture=True, stream=True)

        output_apk.unlink(missing_ok=True)
        print(f"✅ APK built: {signed_apk.name}")
        return str(signed_apk)

    # If we got here, every candidate version failed.
    return None

def _write_built_output(built: bool) -> None:
    """Expose built=true/false to the workflow step via $GITHUB_OUTPUT."""
    gh_output = getenv("GITHUB_OUTPUT", "")
    if not gh_output:
        return
    try:
        with open(gh_output, "a", encoding="utf-8") as fh:
            fh.write(f"built={'true' if built else 'false'}\n")
    except Exception as e:
        logging.warning(f"Could not write built output to {gh_output}: {e}")


def main():
    app_name = getenv("APP_NAME")
    source = getenv("SOURCE")

    if not app_name or not source:
        logging.error("APP_NAME and SOURCE environment variables must be set")
        exit(1)

    # Read arch-config.json
    arch_config_path = Path("arch-config.json")
    if arch_config_path.exists():
        with open(arch_config_path) as f:
            arch_config = json.load(f)
        
        # Find arches for this app
        arches = [(getenv("ARCH") or "universal").strip()]
        for config in arch_config:
            if not getenv("ARCH") and config["app_name"] == app_name and config["source"] == source:
                arches = config["arches"]
                break
        
        # Build for each architecture
        built_apks = []
        skipped_any = False
        for arch in arches:
            logging.info(f"🔨 Building {app_name} for {arch} architecture...")
            apk_path = run_build(app_name, source, arch)
            if apk_path is SKIPPED:
                skipped_any = True
                print(f"⏭️ Skipped {arch}: version unchanged")
                continue
            if apk_path:
                built_apks.append(apk_path)
                print(f"✅ Built {arch} version: {Path(apk_path).name}")
        
        # Summary
        print(f"\n🎯 Built {len(built_apks)} APK(s) for {app_name}:")
        for apk in built_apks:
            print(f"  📱 {Path(apk).name}")
        # Tell the workflow whether an APK was produced (drives artifact upload).
        _write_built_output(bool(built_apks))
        if not built_apks:
            if skipped_any:
                print("⏭️ All builds skipped (versions unchanged); nothing to upload.")
                return
            logging.error(f"❌ No APKs built for {app_name}; failing the job.")
            exit(1)
        
    else:
        # Fallback to single universal build
        logging.warning("arch-config.json not found, building universal only")
        apk_path = run_build(app_name, source, "universal")
        if apk_path is SKIPPED:
            print("⏭️ Skipped: version unchanged; nothing to upload.")
            _write_built_output(False)
            return
        if apk_path:
            print(f"🎯 Final APK path: {apk_path}")
            _write_built_output(True)
        else:
            _write_built_output(False)
            logging.error(f"❌ No APK built for {app_name}; failing the job.")
            exit(1)

if __name__ == "__main__":
    main()
