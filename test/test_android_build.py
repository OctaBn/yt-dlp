import py_compile
import tempfile
import unittest
import zipfile
import zipimport
from pathlib import Path

from devscripts.make_android import build


class TestAndroidBuild(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name, 'yt-dlp-extra')
        self.output = Path(directory.name, 'dist', 'android')
        self.source.write_bytes(b'#!/usr/bin/env python3\n')
        with zipfile.ZipFile(self.source, 'a') as bundle:
            bundle.writestr('yt_dlp/__init__.py', 'value = 42')
            bundle.writestr('yt_dlp/extractor/lazy_extractors.py', '')
            bundle.writestr('yt_dlp/extractor/youtube/_video.py', '')
            bundle.writestr('yt_dlp/extractor/other.py', '')
            bundle.writestr('resource.txt', 'untouched')

    def test_import_and_source_fallback(self):
        original = self.source.read_bytes()
        build(self.source, self.output)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertTrue(self.output.read_bytes().startswith(b'#!/usr/bin/env python3\n'))
        with zipfile.ZipFile(self.output) as bundle:
            self.assertEqual(bundle.read('yt_dlp/__init__.py'), b'value = 42')
            self.assertEqual(bundle.read('resource.txt'), b'untouched')
            self.assertIn('yt_dlp/extractor/lazy_extractors.pyc', bundle.namelist())
            self.assertIn('yt_dlp/extractor/youtube/_video.pyc', bundle.namelist())
            self.assertNotIn('yt_dlp/extractor/other.pyc', bundle.namelist())
        importer = zipimport.zipimporter(str(self.output))
        self.assertTrue(importer.get_filename('yt_dlp').endswith('.pyc'))
        namespace = {}
        exec(importer.get_code('yt_dlp'), namespace)
        self.assertEqual(namespace['value'], 42)

        # A Python update changes the bytecode magic. The source must still load.
        fallback = self.output.with_name('fallback')
        with zipfile.ZipFile(self.output) as src, zipfile.ZipFile(fallback, 'w') as dst:
            for name in src.namelist():
                data = src.read(name)
                if name.endswith('.pyc'):
                    data = b'\x00' * 4 + data[4:]
                dst.writestr(name, data)
        importer = zipimport.zipimporter(str(fallback))
        self.assertTrue(importer.get_filename('yt_dlp').endswith('.py'))
        self.assertIsNotNone(importer.get_code('yt_dlp'))

    def test_reject_in_place_and_repeated_builds(self):
        with self.assertRaises(ValueError):
            build(self.source, self.source)
        build(self.source, self.output)
        with self.assertRaises(ValueError):
            build(self.output, self.source)

    def test_failed_build_preserves_previous_output(self):
        build(self.source, self.output)
        previous = self.output.read_bytes()
        with zipfile.ZipFile(self.source, 'a') as bundle:
            bundle.writestr('yt_dlp/broken.py', 'invalid =')
        with self.assertRaises(py_compile.PyCompileError):
            build(self.source, self.output)
        self.assertEqual(self.output.read_bytes(), previous)

    def test_youtube_only_strips_other_extractors_and_preserves_shebang(self):
        with zipfile.ZipFile(self.source, 'a') as bundle:
            bundle.writestr('yt_dlp/extractor/__init__.py', '')
            bundle.writestr('yt_dlp/extractor/generic.py', 'class GenericIE: pass\n')
            bundle.writestr('yt_dlp/extractor/commonprotocols.py', '')
            bundle.writestr('yt_dlp/extractor/youtube/__init__.py', 'class YoutubeIE: pass\n')
            bundle.writestr('yt_dlp/extractor/vimeo.py', 'class VimeoIE: pass\n')
        build(self.source, self.output, youtube_only=True)
        self.assertTrue(self.output.read_bytes().startswith(b'#!/usr/bin/env python3\n'))
        with zipfile.ZipFile(self.output) as bundle:
            names = set(bundle.namelist())
            self.assertIn('yt_dlp/__init__.pyc', names)
            self.assertIn('yt_dlp/extractor/youtube/_video.pyc', names)
            self.assertIn('yt_dlp/extractor/generic.pyc', names)
            self.assertIn('yt_dlp/extractor/commonprotocols.pyc', names)
            self.assertIn('yt_dlp/extractor/_extractors.py', names)
            self.assertIn('yt_dlp/extractor/_extractors.pyc', names)
            self.assertNotIn('yt_dlp/extractor/lazy_extractors.py', names)
            self.assertNotIn('yt_dlp/extractor/lazy_extractors.pyc', names)
            self.assertNotIn('yt_dlp/extractor/other.py', names)
            self.assertNotIn('yt_dlp/extractor/vimeo.py', names)
            self.assertEqual(bundle.read('resource.txt'), b'untouched')
