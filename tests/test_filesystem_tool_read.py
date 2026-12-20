import os
import tempfile
import unittest


class FileSystemToolReadTests(unittest.TestCase):
    """read_file_content must match get_edit_region: strip BOM, reject binary."""

    def test_bom_is_stripped(self):
        from blindspot.tools.filesystem.file_system_tool import FileSystemTool

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bom.py")
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write("x = 1\n")
            content = FileSystemTool().read_file_content(path)
        self.assertEqual(content, "x = 1\n")

    def test_binary_file_is_rejected(self):
        from blindspot.tools.filesystem.file_system_tool import FileSystemTool

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bin.dat")
            with open(path, "wb") as f:
                f.write(b"\x00\x01abc")
            with self.assertRaises(ValueError):
                FileSystemTool().read_file_content(path)


if __name__ == "__main__":
    unittest.main()
