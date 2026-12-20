import subprocess
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from probes.publication_check import check, check_text


class PublicationTests(unittest.TestCase):
    def test_working_tree_index_and_local_markers_stay_separate(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def git(*args):
                subprocess.run(["git", "-C", name, *args], check=True, capture_output=True)

            git("init", "--quiet")
            state = root / ".relay"
            state.mkdir()
            (state / "identities.json").write_text('{"sample-operator":{"role":"user","name":"测试姓名"}}')
            (root / ".gitignore").write_text(".relay/\n*.zip\n")
            doc = root / "README.md"
            doc.write_text("sample-operator")
            git("add", "README.md")
            doc.write_text("Public material")
            (root / "accidental.zip").write_bytes(b"test")
            git("add", "-f", "accidental.zip")
            (root / "work.py").write_text("sk-" + "a" * 30)
            (root / "sample-operator.md").write_text("Public content")
            files, issues = check(root)
            self.assertIn(Path("README.md"), files)
            self.assertIn((Path("README.md"), "暂存区：与本机私有标记匹配"), issues)
            self.assertIn((Path("accidental.zip"), "包含本机忽略项"), issues)
            self.assertIn((Path("work.py"), "服务凭据格式"), issues)
            self.assertIn((Path("sample-operator.md"), "文件名与本机私有标记匹配"), issues)
            self.assertNotIn(Path(".relay/identities.json"), files)

    def test_public_reference_is_scoped_to_markdown_url(self):
        identifier = str(uuid4())
        url = f"https://www.isc.org.cn/profile/2026/10/29/{identifier}.pdf"
        self.assertEqual(check_text(url.encode(), set(), markdown=True), set())
        self.assertIn("原生或任务标识", check_text((url + "\n" + identifier).encode(), set(), markdown=True))
