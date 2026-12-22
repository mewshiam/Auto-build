"""Unit tests for release-asset pruning + manifest seeding prune.

scripts/publish_release.py: stale_assets() selection, and
build_manifest() dropping stale prev entries only on a full plan.
No network.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import publish_release as pub  # noqa: E402

MANIFEST = {"entries": [
    {"key": "youtube|morphe|universal", "app_name": "youtube",
     "source": "morphe", "arch": "universal",
     "apk": "youtube-morphe-universal-v21.0.apk",
     "resolved_version": "21.0"},
    {"key": "discord|venusisjaded|universal", "app_name": "discord",
     "source": "venusisjaded", "arch": "universal",
     "apk": "discord-venusisjaded-universal-v351.apk",
     "resolved_version": "351"},
]}


def asset(name, id=1):
    return {"name": name, "id": id}


class StaleAssets(unittest.TestCase):
    def test_superseded_apk_and_stale_record_deleted(self):
        assets = [
            asset("youtube-morphe-universal-v21.0.apk"),
            asset("youtube-morphe-universal-v20.0.apk"),   # superseded
            asset("spotify-revanced-universal-v9.apk"),    # removed app
            asset("youtube__morphe__universal.json"),      # live record
            asset("spotify__revanced__universal.json"),    # stale record
            asset("discord__venusisjaded__universal.json"),
        ]
        stale = [a["name"] for a in pub.stale_assets(assets, MANIFEST)]
        self.assertEqual(stale, ["youtube-morphe-universal-v20.0.apk",
                                 "spotify-revanced-universal-v9.apk",
                                 "spotify__revanced__universal.json"])

    def test_keep_assets_never_deleted(self):
        assets = [asset("manifest.json"), asset("body.txt"),
                  asset("prev-manifest.json")]
        self.assertEqual(pub.stale_assets(assets, MANIFEST), [])

    def test_unclassifiable_assets_kept(self):
        assets = [asset("notes.txt"), asset("weird.json"),
                  asset("a__b.json"), asset("icon.png")]
        self.assertEqual(pub.stale_assets(assets, MANIFEST), [])

    def test_dict_shaped_manifest(self):
        manifest = {"entries": {
            "youtube|morphe|universal":
                {"apk": "youtube-morphe-universal-v21.0.apk"}}}
        assets = [asset("youtube-morphe-universal-v21.0.apk"),
                  asset("youtube__morphe__universal.json"),
                  asset("old.apk")]
        stale = [a["name"] for a in pub.stale_assets(assets, manifest)]
        self.assertEqual(stale, ["old.apk"])


PREV = {
    "youtube|morphe|universal": {
        "key": "youtube|morphe|universal", "app_name": "youtube",
        "source": "morphe", "arch": "universal",
        "apk": "youtube-morphe-universal-v21.0.apk",
        "resolved_version": "21.0", "source_sig": "sig1"},
    "spotify|revanced|universal": {   # Hoo-era leftover, not in matrix
        "key": "spotify|revanced|universal", "app_name": "spotify",
        "source": "revanced", "arch": "universal",
        "apk": "spotify-revanced-universal-v9.apk",
        "resolved_version": "9", "source_sig": "sig0"},
}


class ManifestSeedingPrune(unittest.TestCase):
    def test_full_plan_drops_stale_entries(self):
        plan = {"full": True, "entries": {
            "youtube|morphe|universal": {"build": False,
                                          "source_sig": "sig1"}}}
        manifest = pub.build_manifest(plan, {}, PREV, [], [], "1")
        keys = [e["key"] for e in manifest["entries"]]
        self.assertEqual(keys, ["youtube|morphe|universal"])

    def test_single_app_plan_keeps_everything(self):
        plan = {"full": False, "entries": {
            "youtube|morphe|universal": {"build": True,
                                          "source_sig": "sig1"}}}
        manifest = pub.build_manifest(plan, {}, PREV, [], [], "1")
        keys = sorted(e["key"] for e in manifest["entries"])
        self.assertEqual(keys, ["spotify|revanced|universal",
                                "youtube|morphe|universal"])


if __name__ == "__main__":
    unittest.main()
