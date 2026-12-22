#!/usr/bin/env python3

# Allow direct execution
import copy
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


from yt_dlp import YoutubeDL
from yt_dlp.extractor import YoutubeIE
from yt_dlp.extractor.youtube import _base as yt_base, _video as yt_video
from yt_dlp.extractor.youtube._base import YoutubeBaseInfoExtractor
from yt_dlp.utils import ExtractorError


class TestYoutubeMisc(unittest.TestCase):
    def test_youtube_extract(self):
        assertExtractId = lambda url, video_id: self.assertEqual(YoutubeIE.extract_id(url), video_id)
        assertExtractId('http://www.youtube.com/watch?&v=BaW_jenozKc', 'BaW_jenozKc')
        assertExtractId('https://www.youtube.com/watch?&v=BaW_jenozKc', 'BaW_jenozKc')
        assertExtractId('https://www.youtube.com/watch?feature=player_embedded&v=BaW_jenozKc', 'BaW_jenozKc')
        assertExtractId('https://www.youtube.com/watch_popup?v=BaW_jenozKc', 'BaW_jenozKc')
        assertExtractId('http://www.youtube.com/watch?v=BaW_jenozKcsharePLED17F32AD9753930', 'BaW_jenozKc')
        assertExtractId('BaW_jenozKc', 'BaW_jenozKc')

    def test_extract_relative_time(self):
        ert = YoutubeBaseInfoExtractor.extract_relative_time

        # Abbreviated forms must equal their long-form equivalents.
        self.assertEqual(ert('5d ago'), ert('5 days ago'))
        self.assertEqual(ert('1mo ago'), ert('1 month ago'))
        self.assertEqual(ert('2mo ago'), ert('2 months ago'))
        self.assertEqual(ert('1y ago'), ert('1 year ago'))
        self.assertEqual(ert('1yr ago'), ert('1 year ago'))
        self.assertEqual(ert('3w ago'), ert('3 weeks ago'))
        self.assertEqual(ert('3wk ago'), ert('3 weeks ago'))

        self.assertIsNotNone(ert('30s ago'))
        self.assertIsNotNone(ert('30sec ago'))
        self.assertIsNotNone(ert('10min ago'))
        self.assertIsNotNone(ert('5h ago'))
        self.assertIsNotNone(ert('5hr ago'))

        self.assertIsNotNone(ert('today'))
        self.assertIsNotNone(ert('yesterday'))
        self.assertIsNotNone(ert('now'))

        self.assertEqual(ert('5 days ago'), ert('5 day ago'))

        self.assertIsNotNone(ert('streamed 6 days ago'))
        self.assertIsNotNone(ert('5 seconds ago (edited)'))
        self.assertIsNotNone(ert('updated today'))
        self.assertIsNotNone(ert('8 yr ago'))

        self.assertIsNone(ert('not a date string'))
        self.assertIsNone(ert(''))

        # Small safety check to prevent "drift".
        for unit in YoutubeBaseInfoExtractor._RELATIVE_TIME_UNIT_MAP:
            self.assertIsNotNone(ert(f'1 {unit} ago'), f'unit {unit!r} did not parse')

    def test_download_ytcfg_caches_static_clients(self):
        with yt_base._YTCFG_CACHE_LOCK:
            yt_base._YTCFG_CACHE.clear()
        ydl = YoutubeDL({'quiet': True})
        try:
            ie = ydl.get_info_extractor('Youtube')
            with mock.patch.object(ie, '_download_webpage_with_retries', return_value='HTML') as dl, \
                    mock.patch.object(ie, 'extract_ytcfg', side_effect=lambda *_: {'PLAYER_JS_URL': '/s/player/abc/base.js', 'INNERTUBE_CONTEXT': {}}):
                first = ie._download_ytcfg('tv_samsung', 'vid1')
                first['MUTATED'] = True
                second = ie._download_ytcfg('tv_samsung', 'vid2')
                self.assertEqual(dl.call_count, 1)
                self.assertNotIn('MUTATED', second)
                self.assertEqual(second['PLAYER_JS_URL'], '/s/player/abc/base.js')

                # web_embedded URL depends on video_id and must not be cached.
                ie._download_ytcfg('web_embedded', 'vid1')
                ie._download_ytcfg('web_embedded', 'vid2')
                self.assertEqual(dl.call_count, 3)

            # Empty ytcfg must not be cached.
            with yt_base._YTCFG_CACHE_LOCK:
                yt_base._YTCFG_CACHE.clear()
            with mock.patch.object(ie, '_download_webpage_with_retries', return_value='HTML') as dl, \
                    mock.patch.object(ie, 'extract_ytcfg', return_value={}):
                self.assertEqual(ie._download_ytcfg('tv_samsung', 'vid1'), {})
                self.assertEqual(ie._download_ytcfg('tv_samsung', 'vid2'), {})
                self.assertEqual(dl.call_count, 2)
        finally:
            ydl.close()
            with yt_base._YTCFG_CACHE_LOCK:
                yt_base._YTCFG_CACHE.clear()

    def test_download_ytcfg_opt_out(self):
        with yt_base._YTCFG_CACHE_LOCK:
            yt_base._YTCFG_CACHE.clear()
        ydl = YoutubeDL({'quiet': True, 'extractor_args': {'youtube': {'ytcfg_cache': ['false']}}})
        try:
            ie = ydl.get_info_extractor('Youtube')
            with mock.patch.object(ie, '_download_webpage_with_retries', return_value='HTML') as dl, \
                    mock.patch.object(ie, 'extract_ytcfg', return_value={'STS': 20790}):
                ie._download_ytcfg('tv_samsung', 'vid1')
                ie._download_ytcfg('tv_samsung', 'vid2')
                self.assertEqual(dl.call_count, 2)
        finally:
            ydl.close()
            with yt_base._YTCFG_CACHE_LOCK:
                yt_base._YTCFG_CACHE.clear()

    def test_extract_signature_timestamp_persists_to_disk_cache(self):
        tmp_dir = tempfile.mkdtemp(prefix='ytdlp_sts_')
        try:
            player_url = 'https://www.youtube.com/s/player/deadbeef/base.js'
            ydl1 = YoutubeDL({'quiet': True, 'cachedir': tmp_dir})
            try:
                ie1 = ydl1.get_info_extractor('Youtube')
                with mock.patch.object(ie1, '_load_player', return_value='signatureTimestamp:20790') as load1:
                    self.assertEqual(ie1._extract_signature_timestamp('vid1', player_url), 20790)
                    load1.assert_called_once()
            finally:
                ydl1.close()

            # A brand-new YoutubeDL instance should read sts from disk cache without downloading player JS.
            ydl2 = YoutubeDL({'quiet': True, 'cachedir': tmp_dir})
            try:
                ie2 = ydl2.get_info_extractor('Youtube')
                with mock.patch.object(ie2, '_load_player', side_effect=AssertionError('should not fetch player')):
                    self.assertEqual(ie2._extract_signature_timestamp('vid2', player_url), 20790)
            finally:
                ydl2.close()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_vod_hls_skip_only_affects_non_live(self):
        ydl = YoutubeDL({'quiet': True, 'extractor_args': {'youtube': {'skip': ['vod_hls']}}})
        try:
            ie = ydl.get_info_extractor('Youtube')
            pr = {
                'streamingData': {
                    'hlsManifestUrl': 'https://manifest.googlevideo.com/api/manifest/hls_variant/index.m3u8',
                    yt_video.STREAMING_DATA_CLIENT_NAME: 'visionos',
                    yt_video.STREAMING_DATA_FETCH_GVS_PO_TOKEN: lambda **kw: None,
                    yt_video.STREAMING_DATA_FETCH_SUBS_PO_TOKEN: lambda **kw: None,
                    yt_video.STREAMING_DATA_PLAYER_TOKEN_PROVIDED: False,
                    yt_video.STREAMING_DATA_IS_PREMIUM_SUBSCRIBER: False,
                    yt_video.STREAMING_DATA_AVAILABLE_AT_TIMESTAMP: 0,
                },
            }
            with mock.patch.object(ie, '_extract_m3u8_formats_and_subtitles', return_value=([], {})) as m3u8:
                list(ie._extract_formats_and_subtitles('vid1', [pr], {}, 'not_live', 120))
                m3u8.assert_not_called()
                list(ie._extract_formats_and_subtitles('vid2', [pr], {}, 'is_live', None))
                m3u8.assert_called_once()
        finally:
            ydl.close()

    def _ask_clients(self, answers, clients=('visionos', 'tv_samsung'), stop='true'):
        """Returns the clients that were asked, and the ones whose answers were used"""
        asked = []

        def respond(client, video_id, **kwargs):
            asked.append(client)
            answer = copy.deepcopy(answers[client])
            if isinstance(answer, Exception):
                raise answer
            return {'videoDetails': {'videoId': video_id}, 'playabilityStatus': {'status': 'OK'}, **answer}

        args = {'player_skip': ['configs']}
        if stop:
            args['stop_when_playable'] = [stop]
        with YoutubeDL({'quiet': True, 'no_warnings': True, 'extractor_args': {'youtube': args}}) as ydl:
            ie = ydl.get_info_extractor('Youtube')
            ie._jsc_director = mock.Mock(providers={})
            with mock.patch.object(ie, '_extract_player_response', side_effect=respond), \
                    mock.patch.object(ie, '_extract_player_url', return_value=None), \
                    mock.patch.object(ie, 'fetch_po_token', return_value=None):
                prs, _ = ie._extract_player_responses(list(clients), 'BaW_jenozKc', None, 'web', {}, False)
        return asked, [pr['streamingData'][yt_video.STREAMING_DATA_CLIENT_NAME] for pr in prs]

    def test_stop_when_playable(self):
        def formats(*kinds, **extra):
            return {'streamingData': {'adaptiveFormats': [
                {'mimeType': f'{kind}/mp4; codecs="x"', 'url': 'https://example.com/', **extra} for kind in kinds]}}

        both = ['visionos', 'tv_samsung']
        playable = formats('video', 'audio')

        # The second client is only skipped when asked to
        self.assertEqual(self._ask_clients({'visionos': playable, 'tv_samsung': playable}), (['visionos'], ['visionos']))
        for stop in (None, 'false'):
            self.assertEqual(self._ask_clients({'visionos': playable, 'tv_samsung': playable}, stop=stop), (both, both))

        # Formats of clients that need the JS player may turn out to be unusable
        self.assertEqual(
            self._ask_clients({'visionos': playable, 'tv_samsung': playable}, clients=both[::-1]), (both[::-1], both[::-1]))
        # The same goes for those that need a PO token
        self.assertEqual(
            self._ask_clients({'ios': playable, 'visionos': playable}, clients=['ios', 'visionos']),
            (['ios', 'visionos'], ['ios', 'visionos']))

        for name, answer in {
            'nothing': {},
            'no audio': formats('video'),
            'no video': formats('audio'),
            'drm': formats('video', 'audio', drmFamilies=['WIDEVINE']),
            'otf': formats('video', 'audio', type='FORMAT_STREAM_TYPE_OTF'),
            'no url': formats('video', 'audio', url=None),
        }.items():
            with self.subTest(name):
                self.assertEqual(self._ask_clients({'visionos': answer, 'tv_samsung': playable}), (both, both))

        # A failed request, and an answer for a different video
        self.assertEqual(
            self._ask_clients({'visionos': ExtractorError('failed'), 'tv_samsung': playable}), (both, ['tv_samsung']))
        self.assertEqual(
            self._ask_clients({'visionos': {**playable, 'videoDetails': {'videoId': 'aaaaaaaaaaa'}}, 'tv_samsung': playable}),
            (both, ['tv_samsung']))
        # What the first client has is kept when the second one fails
        self.assertEqual(
            self._ask_clients({'visionos': formats('video'), 'tv_samsung': ExtractorError('failed')}), (both, ['visionos']))

    def test_stop_when_playable_uses_all_clients_for_livestreams(self):
        live = {
            'videoDetails': {'videoId': 'BaW_jenozKc', 'isLive': True},
            'streamingData': {'adaptiveFormats': [
                {'mimeType': f'{kind}/mp4', 'url': 'https://example.com/'} for kind in ('video', 'audio')]},
        }
        asked, _ = self._ask_clients({'visionos': live, 'tv_samsung': live, 'android': live})
        self.assertEqual(set(asked), {'visionos', 'tv_samsung', 'android'})


if __name__ == '__main__':
    unittest.main()
