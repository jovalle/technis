import json
import unittest
from unittest.mock import patch

from release import main, versions


class ReleaseVersionsTest(unittest.TestCase):
    def test_returns_every_stable_release_since_the_first_supported_version(self):
        releases = [
            {"tag_name": "v4.39.30"},
            {"tag_name": "v4.39.9"},
            {"tag_name": "v4.39.29", "draft": True},
            {"tag_name": "v4.39.29-rc.1", "prerelease": True},
            {"tag_name": "v4.39.29"},
            {"tag_name": "v4.39.28"},
            {"tag_name": "v4.39.30"},
        ]
        self.assertEqual(versions(releases), ["4.39.28", "4.39.29", "4.39.30"])

    def test_rejects_tags_that_cannot_be_stable_versions(self):
        self.assertEqual(versions([{"tag_name": "v4.50.0-rc.1"}, {"tag_name": "v4.050.0"}]), [])

    @patch("release.subprocess.run")
    @patch("release.manifest", return_value="previous-stable")
    @patch("release.publish", side_effect=["old-version", "new-build"])
    @patch("release.output", return_value=json.dumps([[{"tag_name": "v4.39.28"}, {"tag_name": "v4.39.29"}]]))
    def test_manual_rebuild_only_forces_the_newest_stable_release(self, output, publish, manifest, run):
        image = "ghcr.io/example/authelia"
        self.assertFalse(main(image, rebuild_latest=True))
        self.assertEqual([call.kwargs["rebuild"] for call in publish.call_args_list], [False, True])
        self.assertEqual(run.call_args.args[0][-1], f"{image}@new-build")


if __name__ == "__main__":
    unittest.main()
