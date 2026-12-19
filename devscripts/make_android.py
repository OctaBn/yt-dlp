#!/usr/bin/env python3
"""Precompile startup modules in a yt-dlp zipapp for Android workers.

Run with the same CPython minor version as the target.
    python3.12 devscripts/make_android.py yt-dlp dist/yt-dlp-android-cp312.pyz

Source stays in the archive for interpreters with a different bytecode version.
"""

import argparse
import py_compile
import shutil
import tempfile
import zipfile
from pathlib import Path


def startup_module(name):
    if not name.startswith('yt_dlp/') or not name.endswith('.py'):
        return False
    # Keep unrelated sites source-only. The lazy index still lists every site.
    return (not name.startswith('yt_dlp/extractor/')
            or name.startswith('yt_dlp/extractor/youtube/')
            or name in {
                'yt_dlp/extractor/__init__.py', 'yt_dlp/extractor/common.py',
                'yt_dlp/extractor/extractors.py', 'yt_dlp/extractor/lazy_extractors.py',
                'yt_dlp/extractor/adobepass.py', 'yt_dlp/extractor/afreecatv.py',
                'yt_dlp/extractor/openload.py',
            })


def build(source, destination):
    if source.resolve() == destination.resolve():
        raise ValueError('Choose a separate output file')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        archive = Path(tmp, 'android.zip')
        module = Path(tmp, 'module.py')
        bytecode = Path(tmp, 'module.pyc')
        shutil.copyfile(source, archive)
        with zipfile.ZipFile(archive, 'a') as bundle:
            names = bundle.namelist()
            if 'yt_dlp/extractor/lazy_extractors.py' not in names or any(n.endswith('.pyc') for n in names):
                raise ValueError('Expected a source zipapp with lazy extractors')
            for name in filter(startup_module, names):
                module.write_bytes(bundle.read(name))
                py_compile.compile(
                    module, cfile=bytecode, dfile=name, doraise=True, optimize=0,
                    invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
                # zipimport looks beside the source, not under __pycache__.
                bundle.writestr(zipfile.ZipInfo(name + 'c'), bytecode.read_bytes(), zipfile.ZIP_DEFLATED)
        shutil.copymode(source, archive)
        archive.replace(destination)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    build(args.source, args.destination)
