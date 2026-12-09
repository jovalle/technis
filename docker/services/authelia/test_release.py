import unittest

from release import versions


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


if __name__ == "__main__":
    unittest.main()
