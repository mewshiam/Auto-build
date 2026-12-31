# Auto-build rebuild plan (2026-12-31)

Arshia's order: «کلا از اول بکوب بساز یچیزی نو و تازه که از پایه همه چیز
درست باشه» — tear down the orchestration, rebuild on a correct foundation.
This document is the plan; the implementation follows it exactly.

## Why the old pipeline kept breaking

1. **State was implicit.** "What is published / posted" was inferred from
   asset upload dates, build records, CDN-fresh manifest reads and job
   outputs. Every inference broke eventually: CDN skew posted duplicates
   (Pinterest msg 65/67), and migrating release assets on 2026-12-31
   refreshed `updated_at`, so run 69's planner marked five failed apps
   current and planned only wps-office.
2. **Failure advanced state.** A build that failed after planning could
   still be treated as up to date on the next run; there was no single
   record that only moves forward on success.
3. **Posting was not idempotent.** Nothing recorded *which version was
   posted to Telegram*, so dedup depended on comparing against a
   previous manifest fetched at the right moment.

## Foundation: one state document, explicit state machine

The **manifest on the `latest` release is the only state**. Schema v2:

```json
{
  "schema": 2,
  "run_id": "…",
  "entries": [{
    "key": "app|source|arch",
    "app_name": "…", "source": "…", "arch": "…",
    "version": "published APK version",
    "apk": "asset filename",
    "source_sig": "signature of patch source the APK was built with",
    "posted_version": "version last posted to Telegram",
    "posted_sig": "source_sig last posted",
    "posted_message_id": 123,
    "updated_at": "ISO"
  }]
}
```

Per-entry lifecycle, each transition only on success of that step:

```
planned ──build ok──▶ asset uploaded ──publish──▶ manifest.version/sig updated
        ──telegram ok──▶ manifest.posted_* updated (immediately, per app)
```

- Build/upload failure: manifest untouched → entry replanned next run.
- Telegram failure: `version > posted_version` remains → next run plans a
  **post-only** retry (no rebuild).
- Idempotency key = `(key, version, source_sig)` vs
  `(posted_version, posted_sig)`: same pair never posts twice.
- Downgrades never advance state and never post.
- Same-version rebuild posts only when a *recorded* source_sig changed
  (genuine patch-only update); a rebuild that merely verifies an
  unsigned/previously-failed entry does not re-post.

## Planner (desired vs actual)

Desired state = config (14 apps, pinned versions) + latest patch-source
signature + recommended APK version per source. Diff vs manifest:

- no entry / asset missing / pinned ≠ published / recommended > published
- `source_sig` missing (unverified — includes every previously failed
  entry) or changed
- signature unknown → fail-safe rebuild of that source only
- `version > posted_version` → post-only
- source switch: old entry for same app/arch is the baseline; it survives
  in the manifest until the new source's first successful build replaces it

Manifest unreadable ⇒ fail loudly, never plan blind. Asset dates are
never used as evidence of currency.

## Structure

```
pipeline/            NEW orchestration (stdlib + requests only)
  versions.py        version compare (single implementation)
  state.py           manifest schema v2, v1 migration, entry model
  github_api.py      release/asset/manifest IO (replace-asset upload)
  plan.py            planner job entrypoint (pure diff + probes)
  publish.py         merge records → manifest → telegram → finalize → prune
  telegram.py        caption/icon/send (50MB rule), returns message_id
  record.py          build-job record writer
src/                 RETAINED patch engine + downloaders (proven; APKMirror
                     via FlareSolverr etc.) — not orchestration, rewriting
                     it would only reintroduce solved download bugs
config (unchanged formats, panel-compatible):
  patch-config.json, arch-config.json, apps/<platform>/<app>.json,
  sources/<source>.json, patches/<app>-<source>.txt, icons/
.github/workflows/patch.yml   plan → build matrix (changed only) → publish
tests/test_pipeline.py        planner diff, migration, dedup/idempotency,
                              downgrade, source switch, prune
```

Deleted: `scripts/plan_builds.py`, `scripts/publish_release.py`,
`scripts/telegram_post.py`, `scripts/record_build.py` (superseded by
`pipeline/`). `delete_channel_posts.py` moves to `tools/`.

## Invariants kept

- 14 apps (youtube-music ×2 arch = 15 entries), pinned versions,
  all-patches policy; never Clone/package-change, cert-pinning override,
  trust-user-certs, disable-Play-updates; no MicroG for duolingo/youtube.
- One private keystore from existing GitHub secrets; build fails loudly
  if missing. Secrets never printed.
- APKMirror directed download source (telegram.org OK for Telegram);
  dead patch sources → next highest-starred replacement
  (WPS: ginDoki19/GinArena-patch 404 → HaiGH-Space/morphe-patches,
  v1.23.1, WPS 26.11.2, MicroG Support + Unlock Premium & VIP).
- Dedup: only genuinely updated apps post; downgrades never.
- Telegram: ≤50MB sendDocument, else icon photo + release link;
  caption = icon, version, Shamsi patch date, patch features, link.
- Concurrency group: runs never overlap. Per-app failure isolation:
  one app failing never blocks others' publish/post.
- Existing 33 release assets + v1 manifest preserved: v1 entries migrate
  with `posted_version = version` (already posted, never reposted),
  `source_sig = ""` (unverified → one verify-rebuild each; same version
  does not re-post, newer version posts once).
- Prune: superseded APKs/records deleted after manifest upload, full
  plans only.

## Verification

Unit tests, then one dispatched run: plan must include previously failed
apps; publish posts exactly the genuinely-new versions once; manifest v2
written with posted ids; a second plan (dry) shows failed entries
replanned and successful entries current.
