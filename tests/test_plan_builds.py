#!/usr/bin/env python3
"""Unit tests for scripts/plan_builds.py + scripts/publish_release.py.

Plain unittest, no network: planner decisions are exercised through
fixtures, publish logic through in-memory records/manifests.

Run: python3 -m unittest tests.test_plan_builds  (from repo root)
 or: python3 tests/test_plan_builds.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import plan_builds as pb
import publish_release as pr

ENTRY = {"app_name": "pinterest", "source": "browzomje", "arch": "universal"}
KEY = "pinterest|browzomje|universal"
APK = "pinterest-universal-browzomje-v14.45.0.apk"
ASSETS = {APK: {"name": APK, "updated_at": "2026-12-01T10:00:00Z"}}
SIG = "browzomje/browzomje-patches@v1@2026-11-30T00:00:00Z|patches.mpp:sha256:aa"


def manifest_entry(**over):
    e = {"key": KEY, "app_name": "pinterest", "source": "browzomje",
         "arch": "universal", "apk": APK, "resolved_version": "14.45.0",
         "source_sig": SIG}
    e.update(over)
    return e


def decide(**over):
    kw = dict(entry=ENTRY, manifest_entry=manifest_entry(), assets=ASSETS,
              sig=SIG, published_at="2026-11-30T00:00:00Z",
              pinned_version="", recommended="", forced=False)
    kw.update(over)
    return pb.decide_entry(**kw)


class PlannerDecisions(unittest.TestCase):
    def test_no_change_empty_matrix(self):
        build, reasons = decide()
        self.assertFalse(build)
        self.assertEqual(reasons, [])

    def test_source_sig_change_rebuilds_only_that_app(self):
        build, reasons = decide(sig=SIG + ";new")
        self.assertTrue(build)
        self.assertIn("patch source changed", reasons)
        # A different app with matching sig stays skipped.
        other = {"app_name": "twitch", "source": "lurk", "arch": "universal"}
        e = manifest_entry(key="twitch|lurk|universal", app_name="twitch",
                           source="lurk", apk="twitch.apk",
                           resolved_version="31.8.0", source_sig="lurk-sig")
        build2, _ = pb.decide_entry(
            other, e, {"twitch.apk": {"updated_at": "2026-12-01T00:00:00Z"}},
            "lurk-sig", "2026-11-01T00:00:00Z", "", "", False)
        self.assertFalse(build2)

    def test_no_source_sig_rebuilds_regardless_of_asset_date(self):
        # Run 69 regression: assets migrated/re-uploaded 2026-12-31
        # refreshed updated_at, and the old date-based migration rule
        # marked five failed apps current. No sig = unverified =
        # rebuild, even if the asset looks newer than the source.
        for published in ("2026-12-15T00:00:00Z", "2026-11-30T00:00:00Z"):
            build, reasons = decide(
                manifest_entry=manifest_entry(source_sig=""),
                published_at=published)
            self.assertTrue(build)
            self.assertTrue(any("no source_sig" in r for r in reasons))

    def test_missing_asset_rebuilds(self):
        build, reasons = decide(assets={})
        self.assertTrue(build)
        self.assertIn("APK asset missing from release", reasons)

    def test_missing_manifest_entry_rebuilds(self):
        build, _ = decide(manifest_entry=None)
        self.assertTrue(build)

    def test_unknown_signature_fails_safe_per_source(self):
        build, reasons = decide(sig=None, published_at=None)
        self.assertTrue(build)
        self.assertTrue(any("unknown" in r for r in reasons))

    def test_pinned_version_differs_rebuilds(self):
        build, _ = decide(pinned_version="14.46.0")
        self.assertTrue(build)
        build, _ = decide(pinned_version="14.45.0")
        self.assertFalse(build)

    def test_recommended_newer_rebuilds(self):
        build, _ = decide(recommended="14.46.0")
        self.assertTrue(build)
        build, _ = decide(recommended="14.45.0")
        self.assertFalse(build)
        build, _ = decide(recommended="14.44.0")
        self.assertFalse(build)

    def test_forced_rebuilds(self):
        build, _ = decide(forced=True)
        self.assertTrue(build)

    def test_expand_matrix_arches(self):
        pc = {"patch_list": [
            {"app_name": "youtube-music", "source": "morphe"},
            {"app_name": "instagram", "source": "piko"},
            {"app_name": "twitch", "source": "lurk"},
        ]}
        ac = [
            {"app_name": "youtube-music", "source": "morphe",
             "arches": ["arm64-v8a", "armeabi-v7a"]},
            {"app_name": "instagram", "source": "piko",
             "arches": ["arm64-v8a"]},
            # Source mismatch must NOT apply (old jq semantics).
            {"app_name": "twitch", "source": "other", "arches": ["x86"]},
        ]
        entries = pb.expand_matrix(pc, ac)
        self.assertEqual(
            [(e["app_name"], e["arch"]) for e in entries],
            [("youtube-music", "arm64-v8a"),
             ("youtube-music", "armeabi-v7a"),
             ("instagram", "arm64-v8a"),
             ("twitch", "universal")])

    def test_recommended_target_pick(self):
        pj = {"patches": [{"compatiblePackages": [{
            "packageName": "com.pinterest",
            "targets": [
                {"version": "14.44.0", "isExperimental": False},
                {"version": "14.46.0", "isExperimental": False},
                {"version": "14.47.0", "isExperimental": True},
            ]}]}]}
        self.assertEqual(pb.pick_recommended_target(pj, "com.pinterest"),
                         "14.46.0")
        self.assertEqual(pb.pick_recommended_target(pj, "com.other"), "")


PLAN = {
    "timestamp": "2026-12-22T06:00:00Z",
    "entries": {
        KEY: {"build": True, "reasons": ["patch source changed"],
              "source_sig": "new-sig", "prev_version": "14.45.0",
              "post_same_version": True},
        "twitch|lurk|universal": {"build": False, "reasons": [],
                                  "source_sig": "lurk-sig",
                                  "prev_version": "31.8.0"},
    },
}
PREV = {
    KEY: manifest_entry(),
    "twitch|lurk|universal": {
        "key": "twitch|lurk|universal", "app_name": "twitch",
        "source": "lurk", "arch": "universal", "apk": "twitch.apk",
        "resolved_version": "31.8.0"},  # no source_sig (migration)
}


def record(version, updated="2026-12-22T06:20:00Z", apk=APK):
    return {KEY: {"record": {"key": KEY, "app_name": "pinterest",
                             "source": "browzomje", "arch": "universal",
                             "apk": apk, "resolved_version": version},
                  "asset_updated_at": updated}}


class PublishLogic(unittest.TestCase):
    def test_rebuilt_requires_fresh_record(self):
        self.assertEqual(pr.rebuilt_keys(PLAN, record("14.46.0")), [KEY])
        stale = record("14.46.0", updated="2026-12-01T10:00:00Z")
        self.assertEqual(pr.rebuilt_keys(PLAN, stale), [])

    def test_downgrade_not_changed(self):
        recs = record("14.44.0")
        rebuilt = pr.rebuilt_keys(PLAN, recs)
        self.assertEqual(pr.compute_changed(rebuilt, recs, PREV), [])
        # ...unless deliberately forced.
        self.assertEqual(
            pr.compute_changed(rebuilt, recs, PREV, force=True), [KEY])

    def test_patch_only_same_version_changed(self):
        # Known source_sig changed (PLAN post_same_version) -> posts.
        recs = record("14.45.0")
        rebuilt = pr.rebuilt_keys(PLAN, recs)
        self.assertEqual(
            pr.compute_changed(rebuilt, recs, PREV, plan=PLAN), [KEY])

    def test_verify_only_same_version_not_changed(self):
        # Rebuild only to verify an unsigned/failed entry: same
        # version must NOT re-post (dedup), newer version must.
        plan = {"timestamp": PLAN["timestamp"], "entries": {
            KEY: {"build": True, "source_sig": "s",
                  "post_same_version": False}}}
        recs = record("14.45.0")
        rebuilt = pr.rebuilt_keys(plan, recs)
        self.assertEqual(
            pr.compute_changed(rebuilt, recs, PREV, plan=plan), [])
        recs = record("14.46.0")
        rebuilt = pr.rebuilt_keys(plan, recs)
        self.assertEqual(
            pr.compute_changed(rebuilt, recs, PREV, plan=plan), [KEY])

    def test_source_switch_prev_baseline_and_old_entry_kept(self):
        # wps-office ginDoki19 -> HaiGH-Space: new key, old entry is
        # the baseline; if the new build fails, old entry survives.
        new_key = "wps-office|HaiGH-Space|universal"
        plan = {"timestamp": PLAN["timestamp"], "full": True, "entries": {
            new_key: {"build": True, "source_sig": "h",
                      "post_same_version": False}}}
        prev = {"wps-office|ginDoki19|universal": {
            "key": "wps-office|ginDoki19|universal",
            "app_name": "wps-office", "source": "ginDoki19",
            "arch": "universal", "apk": "wps.apk",
            "resolved_version": "26.11.1"}}
        manifest = pr.build_manifest(plan, {}, prev, [], [], "1")
        self.assertEqual([e["key"] for e in manifest["entries"]],
                         ["wps-office|ginDoki19|universal"])
        recs = {new_key: {"record": {
            "key": new_key, "app_name": "wps-office",
            "source": "HaiGH-Space", "arch": "universal",
            "apk": "wps2.apk", "resolved_version": "26.11.1"},
            "asset_updated_at": "2026-12-31T00:00:00Z"}}
        # Same version after source switch: no post.
        self.assertEqual(pr.compute_changed(
            [new_key], recs, prev, plan=plan), [])

    def test_newer_version_changed(self):
        recs = record("14.46.0")
        rebuilt = pr.rebuilt_keys(PLAN, recs)
        self.assertEqual(pr.compute_changed(rebuilt, recs, PREV), [KEY])

    def test_manifest_embeds_sigs_and_guards_downgrade(self):
        recs = record("14.44.0")  # downgrade rebuild attempt
        rebuilt = pr.rebuilt_keys(PLAN, recs)
        changed = pr.compute_changed(rebuilt, recs, PREV)
        manifest = pr.build_manifest(PLAN, recs, PREV, rebuilt, changed, "123")
        by_key = {e["key"]: e for e in manifest["entries"]}
        # Downgrade did not overwrite the higher entry or its sig.
        self.assertEqual(by_key[KEY]["resolved_version"], "14.45.0")
        self.assertEqual(by_key[KEY]["source_sig"], SIG)
        # Migration: verified-current entry got its sig stamped.
        self.assertEqual(by_key["twitch|lurk|universal"]["source_sig"],
                         "lurk-sig")
        self.assertEqual(manifest["changed"], [])
        self.assertEqual(manifest["run_id"], "123")

    def test_manifest_overlay_new_version(self):
        recs = record("14.46.0", apk="pinterest-universal-browzomje-v14.46.0.apk")
        rebuilt = pr.rebuilt_keys(PLAN, recs)
        changed = pr.compute_changed(rebuilt, recs, PREV)
        manifest = pr.build_manifest(PLAN, recs, PREV, rebuilt, changed, "124")
        by_key = {e["key"]: e for e in manifest["entries"]}
        self.assertEqual(by_key[KEY]["resolved_version"], "14.46.0")
        self.assertEqual(by_key[KEY]["source_sig"], "new-sig")
        self.assertEqual(manifest["changed"], [KEY])




class CliExclusion(unittest.TestCase):
    def test_cli_repo_detection(self):
        self.assertTrue(pb._is_cli_repo("morphe-cli"))
        self.assertTrue(pb._is_cli_repo("revanced-cli"))
        self.assertFalse(pb._is_cli_repo("morphe-patches"))

    def test_cli_release_does_not_flip_signature(self):
        import tempfile, json as _json
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sources").mkdir()
            (root / "sources" / "demo.json").write_text(_json.dumps([
                {"name": "demo"},
                {"user": "MorpheApp", "repo": "morphe-cli", "tag": "latest"},
                {"user": "someone", "repo": "demo-patches", "tag": "latest"},
            ]))

            class FakeGH:
                def repo_release(self, user, repo, tag):
                    if repo == "morphe-cli":
                        return {"tag_name": "v9.9.9",
                                "published_at": "2026-12-20T00:00:00Z",
                                "assets": []}
                    return {"tag_name": "v1.0.0",
                            "published_at": "2026-11-01T00:00:00Z",
                            "assets": [{"name": "patches.mpp",
                                        "digest": "sha256:aa"}]}

            sig, published = pb.source_signature(FakeGH(), "demo", root)
            self.assertNotIn("morphe-cli", sig)
            self.assertEqual(published, "2026-11-01T00:00:00Z")

if __name__ == "__main__":
    unittest.main(verbosity=2)
