from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from unittest import mock

from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube.jsc._builtin import ejs, quickjs
from yt_dlp.extractor.youtube.jsc.provider import (
    JsChallengeRequest,
    JsChallengeType,
    NChallengeInput,
    SigChallengeInput,
)
from yt_dlp.utils._jsruntime import JsRuntimeInfo


_FAKE_PREPROCESSED_A = '''
console.log("noisy player init");
_result.n = (s) => "A:" + s.split("").reverse().join("");
_result.sig = (s) => "ASIG:" + s;
'''

_FAKE_PREPROCESSED_B = '''
_result.n = (s) => "B:" + s.toUpperCase();
_result.sig = (s) => "BSIG:" + s;
'''


def _make_fake_qjs_wrapper(tmp_dir, node_path, log_path):
    """Creates a Node-backed shim implementing QuickJS --std --script with std.in/out/loadFile."""
    shim_js = os.path.join(tmp_dir, 'qjs_shim.cjs')
    with open(shim_js, 'w', encoding='utf-8') as f:
        f.write(textwrap.dedent('''\
            const fs = require('fs');
            const args = process.argv.slice(2);
            const scriptIdx = args.indexOf('--script');
            const scriptPath = scriptIdx >= 0 ? args[scriptIdx + 1] : args[args.length - 1];
            const hasStd = args.includes('--std');
            fs.appendFileSync(process.env.QJS_SHIM_LOG, JSON.stringify({ hasStd, args }) + '\\n');
            if (hasStd) {
              const fd = 0;
              let buf = Buffer.alloc(0);
              const chunk = Buffer.alloc(4096);
              let eof = false;
              globalThis.std = {
                in: {
                  getline() {
                    while (true) {
                      const nl = buf.indexOf(10);
                      if (nl >= 0) {
                        let line = buf.subarray(0, nl).toString('utf8');
                        if (line.endsWith('\\r')) line = line.slice(0, -1);
                        buf = buf.subarray(nl + 1);
                        return line;
                      }
                      if (eof) {
                        if (buf.length > 0) {
                          const line = buf.toString('utf8');
                          buf = Buffer.alloc(0);
                          return line;
                        }
                        return null;
                      }
                      let n = 0;
                      try {
                        n = fs.readSync(fd, chunk, 0, chunk.length, null);
                      } catch (e) {
                        eof = true;
                        continue;
                      }
                      if (n === 0) {
                        eof = true;
                      } else {
                        buf = Buffer.concat([buf, chunk.subarray(0, n)]);
                      }
                    }
                  },
                },
                out: {
                  puts(s) { fs.writeSync(1, s); },
                  flush() {},
                },
                loadFile(p) { return fs.readFileSync(p, 'utf8'); },
              };
            }
            const code = fs.readFileSync(scriptPath, 'utf8');
            (0, eval)(code);
        '''))
    if os.name == 'nt':
        exe = os.path.join(tmp_dir, 'fake_qjs.cmd')
        with open(exe, 'w', encoding='utf-8') as f:
            f.write(f'@echo off\r\n"{node_path}" "{shim_js}" %*\r\n')
    else:
        exe = os.path.join(tmp_dir, 'fake_qjs.sh')
        with open(exe, 'w', encoding='utf-8') as f:
            f.write(f'#!/bin/sh\nexec "{node_path}" "{shim_js}" "$@"\n')
        os.chmod(exe, 0o755)
    return exe


class TestQuickJSPersistentWorker(unittest.TestCase):
    def setUp(self):
        self.node = shutil.which('node')
        if not self.node:
            self.skipTest('node not available for JS execution test')
        self.tmp_dir = os.path.abspath(f'.tmp_qjs_test_{os.getpid()}_{id(self)}')
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.log_path = os.path.join(self.tmp_dir, 'launches.log')
        self.fake_qjs = _make_fake_qjs_wrapper(self.tmp_dir, self.node, self.log_path)
        self.env_patch = mock.patch.dict(os.environ, {'QJS_SHIM_LOG': self.log_path})
        self.env_patch.start()
        self.worker = quickjs._PersistentQuickJSWorker(idle_timeout=60.0)
        self.worker_patch = mock.patch.object(quickjs, '_PERSISTENT_WORKER', self.worker)
        self.worker_patch.start()
        with ejs._MEM_CACHE_LOCK:
            ejs._PREPROCESSED_MEM_CACHE.clear()

    def tearDown(self):
        self.worker.close()
        self.worker_patch.stop()
        self.env_patch.stop()
        with ejs._MEM_CACHE_LOCK:
            ejs._PREPROCESSED_MEM_CACHE.clear()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_provider(self, cache_dir, enable_cache=True):
        ydl = YoutubeDL({'cachedir': cache_dir, 'quiet': True})
        ie = ydl.get_info_extractor('Youtube')
        provider = quickjs.QuickJSJCP(ie, mock.MagicMock(), {})
        provider._ENABLE_PREPROCESSED_PLAYER_CACHE = enable_cache
        info = JsRuntimeInfo(name='quickjs', path=self.fake_qjs, version='2025-04-26', version_tuple=(2025, 4, 26))
        return ydl, ie, provider, info

    def test_preprocessed_stdin_skips_lib_and_core_scripts(self):
        cache_dir = os.path.join(self.tmp_dir, 'cache_stdin')
        ydl, _, provider, _ = self._make_provider(cache_dir)
        try:
            req = JsChallengeRequest(
                JsChallengeType.N,
                NChallengeInput('https://www.youtube.com/s/player/a/base.js', ['abc']),
            )
            with mock.patch.object(ejs.EJSBaseJCP, '_get_script', side_effect=AssertionError('must not load lib/core')):
                stdin = provider._construct_stdin(_FAKE_PREPROCESSED_A, True, [req])
            proc = subprocess.run([self.node, '-e', stdin], capture_output=True, text=True, check=True)
            # First line is noisy console.log from fake player; last line is JSON result.
            output = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(output, {'type': 'result', 'responses': [{'type': 'result', 'data': {'abc': 'A:cba'}}]})
        finally:
            ydl.close()

    def test_persistent_worker_reuses_compiled_player_and_switches_cleanly(self):
        cache_dir = os.path.join(self.tmp_dir, 'cache_warm')
        ydl, ie, provider, info = self._make_provider(cache_dir)
        try:
            url_a = 'https://www.youtube.com/s/player/aaaa/base.js'
            url_b = 'https://www.youtube.com/s/player/bbbb/base.js'
            ie.cache.store(provider._CACHE_SECTION, f'player:{url_a}', _FAKE_PREPROCESSED_A)
            ie.cache.store(provider._CACHE_SECTION, f'player:{url_b}', _FAKE_PREPROCESSED_B)

            with mock.patch.object(quickjs.QuickJSJCP, 'runtime_info', new_callable=mock.PropertyMock, return_value=info):
                req1 = JsChallengeRequest(JsChallengeType.N, NChallengeInput(url_a, ['hello']))
                res1 = list(provider.bulk_solve([req1]))
                self.assertEqual(res1[0].response.output.results, {'hello': 'A:olleh'})

                # Second solve for same player must NOT re-read disk cache or spawn another QuickJS process.
                with mock.patch.object(ie.cache, 'load', side_effect=AssertionError('should not reload disk cache')):
                    req2 = JsChallengeRequest(JsChallengeType.SIG, SigChallengeInput(url_a, ['xyz']))
                    res2 = list(provider.bulk_solve([req2]))
                self.assertEqual(res2[0].response.output.results, {'xyz': 'ASIG:xyz'})

                with open(self.log_path, encoding='utf-8') as f:
                    self.assertEqual(len(f.read().splitlines()), 1)

                # Different player URL restarts worker cleanly with zero state bleed.
                req3 = JsChallengeRequest(JsChallengeType.N, NChallengeInput(url_b, ['hello']))
                res3 = list(provider.bulk_solve([req3]))
                self.assertEqual(res3[0].response.output.results, {'hello': 'B:HELLO'})

                with open(self.log_path, encoding='utf-8') as f:
                    self.assertEqual(len(f.read().splitlines()), 2)
        finally:
            ydl.close()

    def test_disk_cache_wipe_invalidates_warm_worker(self):
        cache_dir = os.path.join(self.tmp_dir, 'cache_wipe')
        ydl, ie, provider, info = self._make_provider(cache_dir)
        try:
            url_a = 'https://www.youtube.com/s/player/wipe/base.js'
            ie.cache.store(provider._CACHE_SECTION, f'player:{url_a}', _FAKE_PREPROCESSED_A)

            with mock.patch.object(quickjs.QuickJSJCP, 'runtime_info', new_callable=mock.PropertyMock, return_value=info):
                req1 = JsChallengeRequest(JsChallengeType.N, NChallengeInput(url_a, ['one']))
                self.assertEqual(list(provider.bulk_solve([req1]))[0].response.output.results, {'one': 'A:eno'})
                self.assertTrue(self.worker.has_player(self.fake_qjs, url_a))

                # Simulate external cache wipe (as Vista/Cadence do on solver errors).
                shutil.rmtree(os.path.join(cache_dir, provider._CACHE_SECTION))
                with mock.patch.object(provider, '_get_player', return_value='RAW') as get_player, \
                        mock.patch.object(provider, '_construct_stdin', return_value='SCRIPT'), \
                        mock.patch.object(
                            provider, '_run_js_runtime',
                            return_value=json.dumps({
                                'type': 'result',
                                'responses': [{'type': 'result', 'data': {'two': 'FRESH'}}],
                            }),
                        ):
                    req2 = JsChallengeRequest(JsChallengeType.N, NChallengeInput(url_a, ['two']))
                    res2 = list(provider.bulk_solve([req2]))
                self.assertEqual(res2[0].response.output.results, {'two': 'FRESH'})
                get_player.assert_called_once()
                self.assertFalse(self.worker.has_player(self.fake_qjs, url_a))
        finally:
            ydl.close()

    def test_idle_timer_closes_worker_and_concurrent_solves_serialize(self):
        idle_worker = quickjs._PersistentQuickJSWorker(idle_timeout=0.15)
        try:
            url_a = 'https://www.youtube.com/s/player/conc/base.js'
            out0 = idle_worker.solve(self.fake_qjs, url_a, _FAKE_PREPROCESSED_A, [{'type': 'n', 'challenges': ['ab']}])
            self.assertEqual(out0['responses'][0]['data'], {'ab': 'A:ba'})

            results = {}
            errors = []

            def run(idx):
                try:
                    val = f'v{idx}'
                    r = idle_worker.solve(self.fake_qjs, url_a, None, [{'type': 'n', 'challenges': [val]}])
                    results[idx] = r['responses'][0]['data'][val]
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=run, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            self.assertEqual(results, {i: f'A:{f"v{i}"[::-1]}' for i in range(6)})
            time.sleep(0.35)
            self.assertFalse(idle_worker.has_player(self.fake_qjs, url_a))
        finally:
            idle_worker.close()

    def test_persistent_failure_falls_back_to_oneshot(self):
        cache_dir = os.path.join(self.tmp_dir, 'cache_fallback')
        ydl, ie, provider, _ = self._make_provider(cache_dir)
        try:
            url_a = 'https://www.youtube.com/s/player/fb/base.js'
            ie.cache.store(provider._CACHE_SECTION, f'player:{url_a}', _FAKE_PREPROCESSED_A)
            bad_info = JsRuntimeInfo(
                name='quickjs', path=sys.executable, version='2025-04-26', version_tuple=(2025, 4, 26))
            with mock.patch.object(quickjs.QuickJSJCP, 'runtime_info', new_callable=mock.PropertyMock, return_value=bad_info), \
                    mock.patch.object(
                        provider, '_run_js_runtime',
                        return_value=json.dumps({'type': 'result', 'responses': [{'type': 'result', 'data': {'hi': 'FALLBACK'}}]}),
                    ) as oneshot:
                req = JsChallengeRequest(JsChallengeType.N, NChallengeInput(url_a, ['hi']))
                res = list(provider.bulk_solve([req]))
            self.assertEqual(res[0].response.output.results, {'hi': 'FALLBACK'})
            oneshot.assert_called_once()
        finally:
            ydl.close()

    def test_builtin_player_cache_rotation_and_non_player_preservation(self):
        cache_dir = os.path.join(self.tmp_dir, 'cache_rotate')
        ydl, ie, provider, _ = self._make_provider(cache_dir)
        try:
            self.assertTrue(ejs.EJSBaseJCP._ENABLE_PREPROCESSED_PLAYER_CACHE)
            # Store unrelated solver script cache files that must never be pruned.
            ie.cache.store(provider._CACHE_SECTION, 'lib', {'code': 'lib'})
            ie.cache.store(provider._CACHE_SECTION, 'core', {'code': 'core'})

            section_dir = os.path.join(cache_dir, provider._CACHE_SECTION)
            base_time = time.time() - 500
            for idx in range(6):
                url = f'https://www.youtube.com/s/player/p{idx}/base.js'
                provider._store_preprocessed_player(url, _FAKE_PREPROCESSED_A)
                fn = ie.cache._get_cache_fn(provider._CACHE_SECTION, f'player:{url}', 'json')
                os.utime(fn, (base_time + idx * 10, base_time + idx * 10))

            # Store one fresh player to trigger final count pruning to _MAX_CACHED_PLAYERS (4).
            newest_url = 'https://www.youtube.com/s/player/newest/base.js'
            provider._store_preprocessed_player(newest_url, _FAKE_PREPROCESSED_A)

            # Create an expired player file (20 days old) and verify age pruning removes it.
            expired_url = 'https://www.youtube.com/s/player/expired/base.js'
            ie.cache.store(provider._CACHE_SECTION, f'player:{expired_url}', _FAKE_PREPROCESSED_A)
            expired_fn = ie.cache._get_cache_fn(provider._CACHE_SECTION, f'player:{expired_url}', 'json')
            old_ts = time.time() - (20 * 24 * 60 * 60)
            os.utime(expired_fn, (old_ts, old_ts))
            provider._prune_player_cache(section_dir)

            self.assertFalse(os.path.exists(expired_fn))
            player_files = [
                f for f in os.listdir(section_dir)
                if f.startswith(ejs._PLAYER_CACHE_PREFIX) and f.endswith('.json')
            ]
            self.assertLessEqual(len(player_files), provider._MAX_CACHED_PLAYERS)
            self.assertTrue(os.path.exists(ie.cache._get_cache_fn(provider._CACHE_SECTION, 'lib', 'json')))
            self.assertTrue(os.path.exists(ie.cache._get_cache_fn(provider._CACHE_SECTION, 'core', 'json')))
        finally:
            ydl.close()

    def test_concurrent_cold_prep_deduplicates_per_player(self):
        cache_dir = os.path.join(self.tmp_dir, 'cache_dedup')
        ydl, _, provider, info = self._make_provider(cache_dir)
        try:
            url = 'https://www.youtube.com/s/player/cold/base.js'
            prep_calls = []

            def fake_get_player(video_id, player_url):
                prep_calls.append(player_url)
                time.sleep(0.1)
                return 'RAW_PLAYER'

            def fake_oneshot(stdin):
                return json.dumps({
                    'type': 'result',
                    'preprocessed_player': _FAKE_PREPROCESSED_A,
                    'responses': [{'type': 'result', 'data': {'a1': 'A:1a'}}],
                })

            results = {}
            errors = []

            def run(key):
                try:
                    req = JsChallengeRequest(JsChallengeType.N, NChallengeInput(url, [key]))
                    res = list(provider.bulk_solve([req]))
                    results[key] = res[0].response.output.results[key]
                except Exception as exc:
                    errors.append(exc)

            with mock.patch.object(quickjs.QuickJSJCP, 'runtime_info', new_callable=mock.PropertyMock, return_value=info), \
                    mock.patch.object(provider, '_get_player', side_effect=fake_get_player), \
                    mock.patch.object(provider, '_construct_stdin', return_value='COLD_SCRIPT'), \
                    mock.patch.object(provider, '_run_js_runtime', side_effect=fake_oneshot):
                t1 = threading.Thread(target=run, args=('a1',))
                t2 = threading.Thread(target=run, args=('b2',))
                t1.start()
                time.sleep(0.02)
                t2.start()
                t1.join()
                t2.join()

            self.assertEqual(errors, [])
            self.assertEqual(len(prep_calls), 1)
            self.assertEqual(results, {'a1': 'A:1a', 'b2': 'A:2b'})
        finally:
            ydl.close()

    def test_preprocessed_cache_opt_out_setting(self):
        cache_dir = os.path.join(self.tmp_dir, 'cache_optout')
        ydl = YoutubeDL({
            'cachedir': cache_dir,
            'quiet': True,
            'extractor_args': {'youtube-ejs': {'preprocessed_player_cache': ['false']}},
        })
        try:
            ie = ydl.get_info_extractor('Youtube')
            provider = quickjs.QuickJSJCP(ie, mock.MagicMock(), {})
            self.assertFalse(provider._preprocessed_cache_enabled())
        finally:
            ydl.close()


if __name__ == '__main__':
    unittest.main()
