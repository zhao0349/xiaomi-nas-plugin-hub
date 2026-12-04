import hashlib
import io
import os
import unittest
from unittest.mock import patch

from scripts import mirror_gitee_release as mirror


class MirrorReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tag = "plugin-demo-v1.0.0"
        self.name = "demo-1.0.0.mihub"
        self.path = f"/releases/download/{self.tag}/{self.name}"
        self.data = b"signed plugin envelope"
        self.asset = {
            "name": self.name, "size": len(self.data),
            "digest": "sha256:" + hashlib.sha256(self.data).hexdigest(), "state": "uploaded",
            "browser_download_url": f"https://github.com/{mirror.PROJECT}{self.path}",
        }
        self.source = {"tag_name": self.tag, "name": "Demo", "body": "Notes", "prerelease": True,
                       "assets": [self.asset]}
        self.dest = {"id": 50, "name": self.name, "size": len(self.data),
                     "browser_download_url": mirror.MIRROR + self.path}
        self.release = {"id": 3, "tag_name": self.tag, "name": "Demo", "body": "Notes", "prerelease": True}

    def test_read_only_verifies_original_release_without_receipt(self):
        with patch.object(mirror, "gitee_release", return_value=self.release), \
                patch.object(mirror, "gitee_attachments", return_value={self.name: self.dest}), \
                patch.object(mirror, "check_public") as read, patch.object(mirror, "release_form") as publish:
            mirror.sync_release(self.source)
            read.assert_called_once_with(self.dest["browser_download_url"], self.asset)
            publish.assert_not_called()

    def test_optional_github_token_is_scoped_to_github_metadata(self):
        with patch.dict(os.environ, {"GH_TOKEN": "metadata-only"}), \
                patch.object(mirror.API, "open", side_effect=lambda *a, **kw: io.BytesIO(b"{}")) as get_json, \
                patch.object(mirror.PUBLIC, "open", side_effect=lambda *a, **kw: io.BytesIO(self.data)) as public:
            mirror.read_json(mirror.GITHUB + "/releases")
            self.assertEqual(get_json.call_args.args[0].get_header("Authorization"), "Bearer metadata-only")
            mirror.read_json(mirror.GITEE + "/releases")
            self.assertFalse(get_json.call_args.args[0].has_header("Authorization"))
            for url in (self.asset["browser_download_url"], self.dest["browser_download_url"]):
                mirror.check_public(url, self.asset)
                self.assertFalse(public.call_args.args[0].has_header("Authorization"))

    def test_publish_once_then_skip_bytes_until_attachment_changes(self):
        with patch.object(mirror, "gitee_release", return_value=self.release), \
                patch.object(mirror, "gitee_attachments", return_value={}) as attachments, \
                patch.object(mirror, "check_public") as read, \
                patch.object(mirror, "upload", return_value=self.dest) as upload, \
                patch.object(mirror, "release_form") as publish:
            mirror.sync_release(self.source, token="example")
            self.assertEqual([c.args[0] for c in read.call_args_list],
                             [self.asset["browser_download_url"], self.dest["browser_download_url"]])
            upload.assert_called_once()
            self.release["body"] = publish.call_args.args[1]
            attachments.return_value = {self.name: self.dest}
            read.reset_mock()
            publish.reset_mock()
            mirror.sync_release(self.source, token="example")
            read.assert_not_called()
            publish.assert_not_called()

            mirror.sync_release(self.source, token=None)
            read.assert_called_once_with(self.dest["browser_download_url"], self.asset)
            publish.assert_not_called()
            self.dest["id"] += 1
            read.side_effect = mirror.MirrorError("different digest")
            with self.assertRaises(mirror.MirrorError):
                mirror.sync_release(self.source, token="example")
            upload.assert_called_once()
            publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
