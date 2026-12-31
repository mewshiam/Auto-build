#!/usr/bin/env python3
"""Unit tests for the rebuilt pipeline (no network).

Covers: version compare, v1 manifest migration, planner diff
(incl. run-69 regression: unsigned/failed entries always replan),
publish merge (dedup/idempotency, downgrade, source switch,
post-only retry), prune.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import plan as pl
from pipeline import publish as pub
from pipeline import state, versions

KEY = "pinterest|browzomje|universal"
APK = "pinterest-universal-morphe-patches-v14.45.0.apk"
ASSETS = {APK: {"name": APK, "updated_at": "2026-12-31T10:00:00Z"}}
SIG = "browzomje/browzomje-patches@v1@2026-11-30|patches.mpp:sha256:aa"


def entry(**over):
    e = {"key": KEY, "app_name": "pinterest", "source": "browzomje",
         "arch": "universal", "version": "14.45.0", "apk": APK,
         "source_sig": SIG, "posted_version": "14.45.0",
         "posted_sig": SIG, "posted_message_id": 64, "updated_at": ""}
    e.update(over)
    return e


def decide(**over):
    kw = dict(prev=entry(), assets=ASSETS, sig=SIG, pinned="",
              recommended="", forced=False)
    kw.update(over)
    return pl.decide(**kw)


class Versions(unittest.TestCase):
    def test_compare(self):
        self.assertEqual(versions.compare("14.45.0", "14.44.0"), 1)
        self.assertEqual(versions.compare("14.45", "14.45.0"), 0)
        self.assertEqual(versions.compare("9.30.53", "21.30.216"), -1)
        self.assertTrue(versions.is_newer("26.11.2", "26.11.1"))


class Migration(unittest.TestCase):
    def test_v1_entries_posted_and_unverified(self):
        m = state.migrate({"run_id": 1, "entries": [{
            "key": KEY, "app_name": "pinterest", "source": "browzomje",
            "arch": "universal", "apk": APK,
            "resolved_version": "14.45.0"}]})
        e = m["entries"][0]
        self.assertEqual(m["schema"], 2)
        self.assertEqual(e["version"], "14.45.0")
        self.assertEqual(e["posted_version"], "14.45.0")  # never repost
        self.assertEqual(e["source_sig"], "")              # unverified


class PlannerDiff(unittest.TestCase):
    def test_current_entry_skips(self):
        self.assertEqual(decide(), (False, []))

    def test_unsigned_entry_replans_regardless_of_asset_date(self):
        # Run 69: migrated assets had fresh updated_at; five failed
        # apps were marked current. No sig must always replan.
        build, reasons = decide(prev=entry(source_sig="", posted_sig=""))
        self.assertTrue(build)
        self.assertTrue(any("no source_sig" in r for r in reasons))

    def test_sig_change_replans(self):
        build, reasons = decide(sig=SIG + ";new")
        self.assertTrue(build)
        self.assertIn("patch source changed", reasons)

    def test_unknown_sig_fail_safe(self):
        build, _ = decide(sig=None)
        self.assertTrue(build)

    def test_missing_asset_and_entry(self):
        self.assertTrue(decide(assets={})[0])
        self.assertTrue(decide(prev=None)[0])

    def test_pinned_and_recommended_drift(self):
        self.assertTrue(decide(pinned="14.46.0")[0])
        self.assertFalse(decide(pinned="14.45.0")[0])
        self.assertTrue(decide(recommended="14.46.0")[0])
        self.assertFalse(decide(recommended="14.44.0")[0])

    def test_post_only_detection(self):
        e = entry(version="14.46.0", posted_version="14.45.0")
        self.assertTrue(state.needs_post(e))
        self.assertFalse(state.needs_post(entry()))


PLAN = {"timestamp": "2026-12-31T06:00:00Z", "full": True, "entries": {
    KEY: {"build": True, "source_sig": "new-sig", "post_same_version": True},
    "twitch|lurk|universal": {"build": False, "source_sig": "lurk-sig",
                              "post_same_version": False},
}}
MANIFEST = {"schema": 2, "entries": [entry(), {
    "key": "twitch|lurk|universal", "app_name": "twitch", "source": "lurk",
    "arch": "universal", "version": "31.8.0", "apk": "twitch.apk",
    "source_sig": "lurk-sig", "posted_version": "31.8.0",
    "posted_sig": "lurk-sig", "posted_message_id": 1, "updated_at": ""}]}


def record(version, key=KEY, app="pinterest", source="browzomje",
           apk=APK, updated="2026-12-31T06:20:00Z"):
    return {key: {"record": {"key": key, "app_name": app, "source": source,
                             "arch": "universal", "apk": apk,
                             "resolved_version": version},
                  "asset_updated_at": updated}}


class PublishMerge(unittest.TestCase):
    def test_newer_version_posts_and_advances(self):
        recs = record("14.46.0")
        rebuilt = pub.rebuilt_keys(PLAN, recs)
        manifest, to_post = pub.merge(PLAN, recs, MANIFEST, rebuilt)
        self.assertEqual(to_post, [KEY])
        e = state.by_key(manifest)[KEY]
        self.assertEqual(e["version"], "14.46.0")
        self.assertEqual(e["source_sig"], "new-sig")
        self.assertEqual(e["posted_version"], "14.45.0")  # until telegram ok

    def test_patch_only_same_version_posts(self):
        recs = record("14.45.0")
        _, to_post = pub.merge(PLAN, recs, MANIFEST,
                               pub.rebuilt_keys(PLAN, recs))
        self.assertEqual(to_post, [KEY])

    def test_verify_only_same_version_never_reposts(self):
        plan = {"timestamp": PLAN["timestamp"], "full": True, "entries": {
            KEY: {"build": True, "source_sig": "s",
                  "post_same_version": False}}}
        recs = record("14.45.0")
        manifest, to_post = pub.merge(plan, recs, MANIFEST,
                                      pub.rebuilt_keys(plan, recs))
        self.assertEqual(to_post, [])
        # ...but the sig is now stamped: next plan skips it.
        e = state.by_key(manifest)[KEY]
        self.assertEqual(e["source_sig"], "s")

    def test_downgrade_never_advances_or_posts(self):
        recs = record("14.44.0")
        manifest, to_post = pub.merge(PLAN, recs, MANIFEST,
                                      pub.rebuilt_keys(PLAN, recs))
        self.assertEqual(to_post, [])
        self.assertEqual(state.by_key(manifest)[KEY]["version"], "14.45.0")

    def test_failed_build_state_unchanged_replans(self):
        # No fresh record -> not rebuilt -> manifest entry verbatim.
        manifest, to_post = pub.merge(PLAN, {}, MANIFEST, [])
        self.assertEqual(to_post, [])
        self.assertEqual(state.by_key(manifest)[KEY], entry())

    def test_stale_record_not_rebuilt(self):
        recs = record("14.46.0", updated="2026-12-01T00:00:00Z")
        self.assertEqual(pub.rebuilt_keys(PLAN, recs), [])

    def test_post_only_retry(self):
        manifest = {"schema": 2, "entries": [
            entry(version="14.46.0", posted_version="14.45.0")]}
        plan = {"timestamp": PLAN["timestamp"], "full": True, "entries": {
            KEY: {"build": False, "post_only": True,
                  "source_sig": SIG, "post_same_version": False}}}
        _, to_post = pub.merge(plan, {}, manifest, [])
        self.assertEqual(to_post, [KEY])

    def test_source_switch_baseline_and_survival(self):
        new_key = "wps-office|HaiGH-Space|universal"
        plan = {"timestamp": PLAN["timestamp"], "full": True, "entries": {
            new_key: {"build": True, "source_sig": "h",
                      "post_same_version": False}}}
        manifest = {"schema": 2, "entries": [{
            "key": "wps-office|ginDoki19|universal", "app_name": "wps-office",
            "source": "ginDoki19", "arch": "universal", "version": "26.11.1",
            "apk": "wps.apk", "source_sig": "", "posted_version": "26.11.1",
            "posted_sig": "", "posted_message_id": 1, "updated_at": ""}]}
        # Failed first build: old entry (and APK) survives.
        merged, to_post = pub.merge(plan, {}, manifest, [])
        self.assertEqual([e["key"] for e in merged["entries"]],
                         ["wps-office|ginDoki19|universal"])
        self.assertEqual(to_post, [])
        # Same version from new source: no repost. Newer: posts once.
        recs = record("26.11.1", key=new_key, app="wps-office",
                      source="HaiGH-Space", apk="wps2.apk")
        _, to_post = pub.merge(plan, recs, manifest, [new_key])
        self.assertEqual(to_post, [])
        recs = record("26.11.2", key=new_key, app="wps-office",
                      source="HaiGH-Space", apk="wps2.apk")
        merged, to_post = pub.merge(plan, recs, manifest, [new_key])
        self.assertEqual(to_post, [new_key])
        self.assertEqual([e["key"] for e in merged["entries"]], [new_key])


class Prune(unittest.TestCase):
    def test_stale_assets(self):
        assets = [{"name": "manifest.json"}, {"name": APK},
                  {"name": "old-v1.apk"},
                  {"name": "pinterest__browzomje__universal.json"},
                  {"name": "gone__hoo__universal.json"},
                  {"name": "notes.txt"}]
        stale = [a["name"] for a in pub.stale_assets(assets, MANIFEST)]
        self.assertEqual(sorted(stale),
                         ["gone__hoo__universal.json", "old-v1.apk"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
