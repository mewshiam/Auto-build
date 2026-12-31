# Auto-build — Patched Android Apps

Daily CI pipeline that downloads popular Android apps, applies community
patches (Morphe / ReVanced), signs them with one private key, publishes
them to this repo's GitHub Release (tag `latest`), and posts every
genuinely new version to Telegram [@underground_typeshit](https://t.me/underground_typeshit).

This repository is **public** and holds both the build automation and
the built APKs (release assets), so channel subscribers can download
directly from here. Architecture and state model: [REBUILD_PLAN.md](REBUILD_PLAN.md).

Based on [RookieEnough/Morphe-AutoBuilds](https://github.com/RookieEnough/Morphe-AutoBuilds)
(GPL-3.0): the patch engine + downloaders (`src/`), app/source
definitions (`apps/`, `sources/`) and patch-selection files (`patches/`)
originate there. The orchestration (`pipeline/`) is a clean rebuild
(2026-12-31).

## How it works

The **manifest on the `latest` release is the only state**: per app it
records published version, patch-source signature, asset name, and the
version/signature/message-id last posted to Telegram. State advances
only on success of each step, so failed builds replan next run and
failed posts retry post-only — never duplicates, never downgrades.

1. **Plan** (`pipeline/plan.py`, ~1 min) — desired state (config +
   latest patch-source signatures + recommended versions) diffed
   against the manifest. Unchanged day = empty matrix.
2. **Build** — matrix over changed entries only. Downloads the stock
   APK (APKMirror via FlareSolverr, fallbacks APKPure/Uptodown/Aptoide;
   telegram.org for Telegram), patches with Morphe/ReVanced CLI, signs
   with the private keystore from secrets (fails loudly if missing),
   uploads APK + build record straight to the release. One app failing
   never blocks the others.
3. **Publish** (`pipeline/publish.py`) — merges fresh records into the
   manifest, uploads it, posts new versions to Telegram (≤50 MB as
   document; larger as icon photo + release link; caption = icon,
   version, Shamsi patch date, patch features), finalizes posted state
   per app immediately after each post, prunes superseded assets.

## Apps (14, 15 entries)

| App | Patch source |
| --- | --- |
| YouTube | morphe |
| YouTube Music (arm64-v8a + armeabi-v7a) | morphe |
| SoundCloud | V4n1X |
| Instagram | piko |
| TikTok | icysymmetra |
| X | piko |
| Pinterest | browzomje |
| Telegram | rushiranpise |
| CamScanner | rushiranpise |
| Duolingo | hxreborn |
| WPS Office | HaiGH-Space |
| Discord | venusisjaded |
| Twitch | lurk |
| Truecaller | heval |

Patch policy: all default patches on; `patches/<app>-<source>.txt`
only force-includes default-off patches or excludes. Never enabled:
Clone/package-change, certificate-pinning override, trust user
certificates, disable Play Store updates. No MicroG for Duolingo/YouTube.

## Config format (panel-compatible)

The auto-build panel exports the same files the pipeline reads —
format unchanged by the rebuild:

- `patch-config.json` — `{"patch_list": [{"app_name", "source"}, …]}`
- `arch-config.json` — per app+source architecture list
- `apps/<store>/<app>.json` — package, pinned `version` ("" = latest
  recommended), download definition
- `sources/<source>.json` — patch-source repos (CLI + patches)
- `patches/<app>-<source>.txt` — `+ name` include / `- name` exclude

## Required secrets

| Secret | Value |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token (bot must be channel admin, can post) |
| `TELEGRAM_CHAT_ID` | Channel id / @username |
| `SIGNING_KEYSTORE_BASE64` | Private PKCS12 keystore, base64 |
| `SIGNING_KEYSTORE_PASSWORD` | Keystore password |
| `SIGNING_KEY_ALIAS` | Key alias |
| `SIGNING_KEY_PASSWORD` | Key password |

## Manual runs & local use

- Actions → **Build and Publish Patched Apps**: all apps, one app
  (`app` input), or `force` (rebuild + repost).
- Actions → **Manual Single-App Build**: one APK to tag `manual`,
  no manifest/Telegram.
- Local build: `APP_NAME=youtube SOURCE=morphe python -m src`
  (Python 3.11+, Java, `zip`, `apksigner`).
- Tests: `python3 -m unittest discover -s tests`

## Costs and limits

Public repo ⇒ unlimited Actions minutes; planner still skips unchanged
apps. No Actions artifacts anywhere. Telegram Bot API document cap
50 MB (handled above).

## Disclaimer

No APKs or copyrighted media are committed here; builds are produced
in CI from third-party sources and live only as release assets.
Educational/personal use; not affiliated with Morphe, ReVanced, or
any app publisher. You are responsible for complying with the licenses
and terms of the apps and patch sources you use.

## License

GNU General Public License v3.0 — see [LICENSE](LICENSE).
