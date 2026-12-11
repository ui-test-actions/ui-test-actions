import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import windows_jab
from windows_jab import JAB_DLL, find_jab_dll


def touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


class FindJabDllTest(unittest.TestCase):
    """The lookup must not walk whole trees: an rglob of the hosted tool cache outlasted an 8 min CI job."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        env = {"SystemRoot": str(self.tmp / "windows"), "JAVA_HOME": "", "UI_TEST_WINDOWS_JAB_DLL": ""}
        for patcher in (patch.dict(os.environ, env), patch("windows_jab.shutil.which", return_value=None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_direct_location_wins_without_searching_install_roots(self):
        java_home = self.tmp / "jdk"
        dll = touch(java_home / "bin" / JAB_DLL)
        with patch.dict(os.environ, {"JAVA_HOME": str(java_home)}), \
                patch.object(windows_jab, "JDK_ROOTS", (str(self.tmp),)), \
                patch.object(Path, "glob", side_effect=AssertionError("searched install roots")), \
                patch.object(Path, "rglob", side_effect=AssertionError("walked a tree")):
            self.assertEqual(find_jab_dll(), dll)

    def test_install_roots_are_searched_only_at_jdk_bin_depth(self):
        cache = self.tmp / "hostedtoolcache"
        touch(cache / "Java_Temurin-Hotspot_jdk" / "17.0.9" / "x64" / "bin" / JAB_DLL)
        newest = touch(cache / "Java_Temurin-Hotspot_jdk" / "21.0.5" / "x64" / "bin" / JAB_DLL)
        with patch.object(windows_jab, "JDK_ROOTS", (str(self.tmp / "missing"), str(cache))), \
                patch.object(Path, "rglob", side_effect=AssertionError("walked a tree")):
            self.assertEqual(find_jab_dll(), newest)

    def test_program_files_and_legacy_jre_layouts(self):
        modern = touch(self.tmp / "Java" / "jdk-21" / "bin" / JAB_DLL)
        legacy = touch(self.tmp / "Adoptium" / "jdk1.8.0_401" / "jre" / "bin" / JAB_DLL)
        with patch.object(windows_jab, "JDK_ROOTS", (str(self.tmp / "Java"),)):
            self.assertEqual(find_jab_dll(), modern)
        with patch.object(windows_jab, "JDK_ROOTS", (str(self.tmp / "Adoptium"),)):
            self.assertEqual(find_jab_dll(), legacy)

    def test_a_copy_deeper_than_a_jdk_bin_folder_is_not_found(self):
        root = self.tmp / "Microsoft"
        touch(root / "Edge" / "a" / "b" / "c" / "bin" / JAB_DLL)
        with patch.object(windows_jab, "JDK_ROOTS", (str(root),)):
            self.assertIsNone(find_jab_dll())


if __name__ == "__main__":
    unittest.main()
