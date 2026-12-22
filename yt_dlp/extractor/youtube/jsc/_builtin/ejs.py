from __future__ import annotations

import collections
import contextlib
import dataclasses
import enum
import functools
import hashlib
import json
import os
import threading
import time
import urllib.parse

from yt_dlp.dependencies import yt_dlp_ejs as _has_ejs
from yt_dlp.extractor.youtube.jsc._builtin import vendor
from yt_dlp.extractor.youtube.jsc.provider import (
    JsChallengeProvider,
    JsChallengeProviderError,
    JsChallengeProviderRejectedRequest,
    JsChallengeProviderResponse,
    JsChallengeResponse,
    JsChallengeType,
    NChallengeOutput,
    SigChallengeOutput,
)
from yt_dlp.extractor.youtube.pot._provider import configuration_arg
from yt_dlp.extractor.youtube.pot.provider import provider_bug_report_message
from yt_dlp.utils import version_tuple
from yt_dlp.utils._jsruntime import JsRuntimeInfo

if _has_ejs:
    import yt_dlp_ejs.yt.solver

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from yt_dlp.extractor.youtube.jsc.provider import JsChallengeRequest

_EJS_WIKI_URL = 'https://github.com/yt-dlp/yt-dlp/wiki/EJS'

_PLAYER_CACHE_PREFIX = urllib.parse.quote('player:', safe='').replace('%', ',')
_MAX_MEM_PLAYERS = 2
_MEM_CACHE_LOCK = threading.Lock()
_PREPROCESSED_MEM_CACHE: collections.OrderedDict[tuple[str | None, str], str] = collections.OrderedDict()
_PREP_LOCKS_GUARD = threading.Lock()
_PREP_LOCKS: dict[str, threading.Lock] = {}
# A prepared player that fails is replaced at most this often, so one video
# with an unsolvable challenge can't force a slow rebuild on every lookup.
_DISCARD_COOLDOWN = 5 * 60
_DISCARD_LOCK = threading.Lock()
_LAST_DISCARD: collections.OrderedDict[tuple[str | None, str], float] = collections.OrderedDict()


def _get_prep_lock(player_url: str) -> threading.Lock:
    with _PREP_LOCKS_GUARD:
        lock = _PREP_LOCKS.get(player_url)
        if lock is None:
            if len(_PREP_LOCKS) >= 32:
                for key, existing in list(_PREP_LOCKS.items()):
                    if not existing.locked():
                        _PREP_LOCKS.pop(key, None)
            lock = threading.Lock()
            _PREP_LOCKS[player_url] = lock
        return lock

_PREPROCESSED_RUNNER_JS = '''\
if (typeof structuredClone !== "function") {
  function structuredClone(x) { return JSON.parse(JSON.stringify(x)); }
}
function _runPreprocessed(input) {
  const solvers = { n: null, sig: null };
  try {
    Function("_result", input.preprocessed_player)(solvers);
  } catch (error) {
    return {
      type: "error",
      error: error instanceof Error ? `${error.message}\\n${error.stack}` : `${error}`,
    };
  }
  const responses = input.requests.map((req) => {
    if (req.type !== "n" && req.type !== "sig") {
      return { type: "error", error: `Unknown request type: ${req.type}` };
    }
    const solver = solvers[req.type];
    if (!solver) {
      return { type: "error", error: `Failed to extract ${req.type} function` };
    }
    try {
      const data = {};
      for (const challenge of req.challenges) {
        data[challenge] = solver(challenge);
      }
      return { type: "result", data };
    } catch (error) {
      return {
        type: "error",
        error: error instanceof Error ? `${error.message}\\n${error.stack}` : `${error}`,
      };
    }
  });
  return { type: "result", responses };
}
'''


class ScriptType(enum.Enum):
    LIB = 'lib'
    CORE = 'core'


class ScriptVariant(enum.Enum):
    UNKNOWN = 'unknown'
    MINIFIED = 'minified'
    UNMINIFIED = 'unminified'
    DENO_NPM = 'deno_npm'
    BUN_NPM = 'bun_npm'


class ScriptSource(enum.Enum):
    PYPACKAGE = 'python package'  # PyPI, PyInstaller exe, zipimport binary, etc
    CACHE = 'cache'  # GitHub release assets (cached)
    WEB = 'web'  # GitHub release assets (downloaded)
    BUILTIN = 'builtin'  # vendored (full core script; import-only lib script + NPM cache)


@dataclasses.dataclass
class Script:
    type: ScriptType
    variant: ScriptVariant
    source: ScriptSource
    version: str
    code: str

    @functools.cached_property
    def hash(self, /) -> str:
        return hashlib.sha3_512(self.code.encode()).hexdigest()

    def __str__(self, /):
        return f'<Script {self.type.value!r} v{self.version} (source: {self.source.value}) variant={self.variant.value!r} size={len(self.code)} hash={self.hash[:7]}...>'


class EJSBaseJCP(JsChallengeProvider):
    JS_RUNTIME_NAME: str
    _CACHE_SECTION = 'challenge-solver'

    _REPOSITORY = 'yt-dlp/ejs'
    _SUPPORTED_TYPES = [JsChallengeType.N, JsChallengeType.SIG]
    _SCRIPT_VERSION = vendor.VERSION
    # TODO: Integration tests for each kind of scripts source
    _ALLOWED_HASHES = {
        ScriptType.LIB: {
            ScriptVariant.UNMINIFIED: vendor.HASHES['yt.solver.lib.js'],
            ScriptVariant.MINIFIED: vendor.HASHES['yt.solver.lib.min.js'],
            ScriptVariant.DENO_NPM: vendor.HASHES['yt.solver.deno.lib.js'],
            ScriptVariant.BUN_NPM: vendor.HASHES['yt.solver.bun.lib.js'],
        },
        ScriptType.CORE: {
            ScriptVariant.MINIFIED: vendor.HASHES['yt.solver.core.min.js'],
            ScriptVariant.UNMINIFIED: vendor.HASHES['yt.solver.core.js'],
        },
    }

    _SCRIPT_FILENAMES = {
        ScriptType.LIB: 'yt.solver.lib.js',
        ScriptType.CORE: 'yt.solver.core.js',
    }

    _MIN_SCRIPT_FILENAMES = {
        ScriptType.LIB: 'yt.solver.lib.min.js',
        ScriptType.CORE: 'yt.solver.core.min.js',
    }

    # Enabled in this fork with bounded in-memory caching and automatic disk rotation.
    _ENABLE_PREPROCESSED_PLAYER_CACHE = True
    _MAX_CACHED_PLAYERS = 4
    _PLAYER_CACHE_MAX_AGE = 14 * 24 * 60 * 60

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._available = True
        self.ejs_settings = self.ie.get_param('extractor_args', {}).get('youtube-ejs', {})

        # Note: The following 3 args are for developer use only & intentionally not documented.
        # - dev: bypasses verification of script hashes and versions.
        # - repo: use a custom GitHub repository to fetch web script from.
        # - script_version: use a custom script version.
        # E.g. --extractor-args "youtube-ejs:dev=true;script_version=0.1.4"

        self.is_dev = self.ejs_setting('dev', ['false'])[0] == 'true'
        if self.is_dev:
            self.report_dev_option('You have enabled dev mode for EJS JCP Providers.')

        custom_repo = self.ejs_setting('repo', [None])[0]
        if custom_repo:
            self.report_dev_option(f'You have set a custom GitHub repository for EJS JCP Providers ({custom_repo}).')
            self._REPOSITORY = custom_repo

        custom_version = self.ejs_setting('script_version', [None])[0]
        if custom_version:
            self.report_dev_option(f'You have set a custom EJS script version for EJS JCP Providers ({custom_version}).')
            self._SCRIPT_VERSION = custom_version

    def ejs_setting(self, key, *args, **kwargs):
        return configuration_arg(self.ejs_settings, key, *args, **kwargs)

    def report_dev_option(self, message: str):
        self.ie.report_warning(
            f'{message} '
            f'This is a developer option intended for debugging. \n'
            '         If you experience any issues while using this option, '
            f'{self.ie._downloader._format_err("DO NOT", self.ie._downloader.Styles.ERROR)} open a bug report', only_once=True)

    def _run_js_runtime(self, stdin: str, /) -> str:
        """To be implemented by subclasses"""
        raise NotImplementedError

    def _has_loaded_player(self, player_url: str, /) -> bool:
        return False

    def _reset_loaded_player(self, /) -> None:
        pass

    def _solve_preprocessed(
        self, player_url: str, player: str | None, requests: list[JsChallengeRequest], /,
    ) -> dict | None:
        return None

    def _preprocessed_cache_enabled(self, /) -> bool:
        return (
            bool(self._ENABLE_PREPROCESSED_PLAYER_CACHE)
            and self.ejs_setting('preprocessed_player_cache', ['true'])[0] != 'false'
        )

    def _player_cache_fn(self, player_url: str, /) -> str | None:
        if not self.ie.cache.enabled:
            return None
        return self.ie.cache._get_cache_fn(self._CACHE_SECTION, f'player:{player_url}', 'json')

    def _load_preprocessed_player(self, player_url: str, /) -> str | None:
        if not self._preprocessed_cache_enabled():
            return None
        cache_fn = self._player_cache_fn(player_url)
        mem_key = (cache_fn, player_url)
        with _MEM_CACHE_LOCK:
            cached = _PREPROCESSED_MEM_CACHE.get(mem_key)
            if cached is not None:
                if cache_fn is None or os.path.isfile(cache_fn):
                    _PREPROCESSED_MEM_CACHE.move_to_end(mem_key)
                    return cached
                _PREPROCESSED_MEM_CACHE.pop(mem_key, None)
        if not self.ie.cache.enabled:
            return None
        entry = self.ie.cache.load(self._CACHE_SECTION, f'player:{player_url}')
        # A player prepared by another solver version is prepared again and overwritten
        if not isinstance(entry, dict) or entry.get('solver_version') != self._SCRIPT_VERSION:
            return None
        cached = entry.get('player')
        if not cached or not isinstance(cached, str):
            return None
        self._remember_preprocessed_player(cache_fn, player_url, cached)
        return cached

    def _remember_preprocessed_player(self, cache_fn: str | None, player_url: str, preprocessed: str, /) -> None:
        mem_key = (cache_fn, player_url)
        with _MEM_CACHE_LOCK:
            _PREPROCESSED_MEM_CACHE[mem_key] = preprocessed
            _PREPROCESSED_MEM_CACHE.move_to_end(mem_key)
            while len(_PREPROCESSED_MEM_CACHE) > _MAX_MEM_PLAYERS:
                _PREPROCESSED_MEM_CACHE.popitem(last=False)

    def _forget_preprocessed_player(self, player_url: str, /) -> bool:
        with _MEM_CACHE_LOCK:
            keys = [k for k in _PREPROCESSED_MEM_CACHE if k[1] == player_url]
            for key in keys:
                _PREPROCESSED_MEM_CACHE.pop(key, None)
            return bool(keys)

    def _discard_preprocessed_player(self, player_url: str, started: float, /) -> bool:
        """
        Drop a prepared player that failed in an attempt begun at `started` (monotonic).
        Returns whether solving again would use a newly prepared one.
        """
        self._reset_loaded_player()
        forgotten = self._forget_preprocessed_player(player_url)
        if not self._preprocessed_cache_enabled():
            return False
        cache_fn = self._player_cache_fn(player_url)
        key = (cache_fn, player_url)
        with _DISCARD_LOCK:
            now = time.monotonic()
            last = _LAST_DISCARD.get(key)
            if last is not None:
                if last >= started:
                    # A concurrent lookup already dropped the copy this one used
                    return True
                if now - last < _DISCARD_COOLDOWN:
                    return False
            if cache_fn is None:
                if not forgotten:
                    return False
            else:
                try:
                    os.unlink(cache_fn)
                except OSError:
                    return False
            _LAST_DISCARD[key] = now
            _LAST_DISCARD.move_to_end(key)
            while len(_LAST_DISCARD) > 32:
                _LAST_DISCARD.popitem(last=False)
            return True

    def _store_preprocessed_player(self, player_url: str, preprocessed: str, /) -> None:
        if not self._preprocessed_cache_enabled():
            return
        cache_fn = self._player_cache_fn(player_url)
        if cache_fn is not None:
            self.ie.cache.store(self._CACHE_SECTION, f'player:{player_url}', {
                'solver_version': self._SCRIPT_VERSION,
                'player': preprocessed,
            })
            self._prune_player_cache(os.path.dirname(cache_fn), keep=cache_fn)
        self._remember_preprocessed_player(cache_fn, player_url, preprocessed)

    def _prune_player_cache(self, cache_dir: str, /, *, keep: str | None = None) -> None:
        try:
            entries = []
            now = time.time()
            keep_norm = os.path.normcase(os.path.abspath(keep)) if keep else None
            with os.scandir(cache_dir) as it:
                for entry in it:
                    if not (entry.name.startswith(_PLAYER_CACHE_PREFIX) and entry.name.endswith('.json')):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    path = entry.path
                    if keep_norm and os.path.normcase(os.path.abspath(path)) == keep_norm:
                        entries.append((mtime, path, True))
                        continue
                    if self._PLAYER_CACHE_MAX_AGE > 0 and now - mtime > self._PLAYER_CACHE_MAX_AGE:
                        with contextlib.suppress(OSError):
                            os.unlink(path)
                        continue
                    entries.append((mtime, path, False))
            if self._MAX_CACHED_PLAYERS > 0 and len(entries) > self._MAX_CACHED_PLAYERS:
                entries.sort(key=lambda item: (item[2], item[0]), reverse=True)
                for _, path, is_keep in entries[self._MAX_CACHED_PLAYERS:]:
                    if not is_keep:
                        with contextlib.suppress(OSError):
                            os.unlink(path)
        except OSError:
            pass

    def _solve_for_player(self, player_url: str, grouped_requests: list[JsChallengeRequest], /) -> tuple[dict, bool]:
        """Returns the output and whether it came from an already prepared player"""
        cache_enabled = self._preprocessed_cache_enabled()
        cache_fn = self._player_cache_fn(player_url) if cache_enabled else None

        def try_warm() -> dict | None:
            if not self._has_loaded_player(player_url):
                return None
            if cache_fn is None or os.path.isfile(cache_fn):
                self.logger.info(f'Solving JS challenges using {self.JS_RUNTIME_NAME}')
                return self._solve_preprocessed(player_url, None, grouped_requests)
            self._reset_loaded_player()
            self._forget_preprocessed_player(player_url)
            return None

        def run_with_preprocessed(player: str) -> dict:
            self.logger.info(f'Solving JS challenges using {self.JS_RUNTIME_NAME}')
            output = self._solve_preprocessed(player_url, player, grouped_requests)
            if output is None:
                stdin = self._construct_stdin(player, True, grouped_requests)
                try:
                    output = json.loads(self._run_js_runtime(stdin))
                except (JsChallengeProviderError, ValueError) as e:
                    output = {'type': 'error', 'error': str(e)}
            return output

        if (output := try_warm()) is not None:
            return output, True

        if (player := self._load_preprocessed_player(player_url)):
            return run_with_preprocessed(player), True

        # Serialize cold preparation per player URL so concurrent lookups share one prep.
        with _get_prep_lock(player_url):
            if (output := try_warm()) is not None:
                return output, True
            if (player := self._load_preprocessed_player(player_url)):
                return run_with_preprocessed(player), True

            video_id = next((request.video_id for request in grouped_requests), None)
            player = self._get_player(video_id, player_url)
            # NB: This output belongs after the player request
            self.logger.info(f'Solving JS challenges using {self.JS_RUNTIME_NAME}')
            stdin = self._construct_stdin(player, False, grouped_requests)
            output = json.loads(self._run_js_runtime(stdin))
            if (
                output.get('type') == 'result'
                and not any(r.get('type') == 'error' for r in output.get('responses') or ())
                and (preprocessed := output.get('preprocessed_player'))
            ):
                self._store_preprocessed_player(player_url, preprocessed)
            return output, False

    def _solve_with_recovery(self, player_url: str, grouped_requests: list[JsChallengeRequest], /) -> dict:
        """Solve, and if a prepared player fails, replace it and try once more"""
        started = time.monotonic()
        output, was_prepared = self._solve_for_player(player_url, grouped_requests)
        failed = output['type'] == 'error' or any(
            response['type'] == 'error' for response in output['responses'])
        if not failed or not was_prepared or not self._discard_preprocessed_player(player_url, started):
            return output

        self.logger.debug('Preparing the player again, as the prepared one failed')
        # If that fails altogether, keep the challenges the first attempt did solve
        has_partial = output['type'] != 'error'
        try:
            retried, _ = self._solve_for_player(player_url, grouped_requests)
        except (JsChallengeProviderError, ValueError):
            if not has_partial:
                raise
            return output
        return output if has_partial and retried['type'] == 'error' else retried

    def _real_bulk_solve(self, /, requests: list[JsChallengeRequest]):
        grouped: dict[str, list[JsChallengeRequest]] = collections.defaultdict(list)
        for request in requests:
            grouped[request.input.player_url].append(request)

        for player_url, grouped_requests in grouped.items():
            output = self._solve_with_recovery(player_url, grouped_requests)

            if output['type'] == 'error':
                raise JsChallengeProviderError(output['error'])

            for request, response_data in zip(grouped_requests, output['responses'], strict=True):
                if response_data['type'] == 'error':
                    yield JsChallengeProviderResponse(request, None, response_data['error'])
                else:
                    yield JsChallengeProviderResponse(request, JsChallengeResponse(request.type, (
                        NChallengeOutput(response_data['data']) if request.type is JsChallengeType.N
                        else SigChallengeOutput(response_data['data']))))

    def _construct_stdin(self, player: str, preprocessed: bool, requests: list[JsChallengeRequest], /) -> str:
        json_requests = [{
            'type': request.type.value,
            'challenges': request.input.challenges,
        } for request in requests]
        if preprocessed:
            data = {
                'type': 'preprocessed',
                'preprocessed_player': player,
                'requests': json_requests,
            }
            return f'{_PREPROCESSED_RUNNER_JS}console.log(JSON.stringify(_runPreprocessed({json.dumps(data)})));\n'
        data = {
            'type': 'player',
            'player': player,
            'requests': json_requests,
            'output_preprocessed': True,
        }
        return f'''\
        {self._lib_script.code}
        function require(name) {{
          const result = (lib?.lib ?? lib)[name];
          if (!result) {{
            throw `Missing library: ${{name}}`;
          }}
          return result;
        }}
        if (typeof structuredClone !== "function") {{
          function structuredClone(x) {{ return JSON.parse(JSON.stringify(x)); }}
        }}
        {self._core_script.code}
        console.log(JSON.stringify(jsc.default({json.dumps(data)})));
        '''

    # region: challenge solver script

    @functools.cached_property
    def _lib_script(self, /):
        return self._get_script(ScriptType.LIB)

    @functools.cached_property
    def _core_script(self, /):
        return self._get_script(ScriptType.CORE)

    def _get_script(self, script_type: ScriptType, /) -> Script:
        skipped_components: list[_SkippedComponent] = []
        for _, from_source in self._iter_script_sources():
            script = from_source(script_type)
            if not script:
                continue
            if isinstance(script, _SkippedComponent):
                skipped_components.append(script)
                continue
            if not self.is_dev:
                # Matching patch version is expected to have same hash
                if version_tuple(script.version, lenient=True)[:2] != version_tuple(self._SCRIPT_VERSION, lenient=True)[:2]:
                    self.logger.warning(
                        f'Challenge solver {script_type.value} script version {script.version} '
                        f'is not supported (source: {script.source.value}, variant: {script.variant}, supported version: {self._SCRIPT_VERSION})')
                    if script.source is ScriptSource.CACHE:
                        self.logger.debug('Clearing outdated cached script')
                        self.ie.cache.store(self._CACHE_SECTION, script_type.value, None)
                    continue
                expected_hash = self._ALLOWED_HASHES[script.type].get(script.variant)
                if expected_hash and script.hash != expected_hash:
                    self.logger.warning(
                        f'Hash mismatch on challenge solver {script.type.value} script '
                        f'(source: {script.source.value}, variant: {script.variant}, hash: {script.hash})!{provider_bug_report_message(self)}')
                    if script.source is ScriptSource.CACHE:
                        self.logger.debug('Clearing invalid cached script')
                        self.ie.cache.store(self._CACHE_SECTION, script_type.value, None)
                    continue
            self.logger.debug(
                f'Using challenge solver {script.type.value} script v{script.version} '
                f'(source: {script.source.value}, variant: {script.variant.value})')
            break

        else:
            self._available = False
            raise JsChallengeProviderRejectedRequest(
                f'No usable challenge solver {script_type.value} script available',
                _skipped_components=skipped_components or None,
            )

        return script

    def _iter_script_sources(self) -> Generator[tuple[ScriptSource, Callable[[ScriptType], Script | None]]]:
        yield from [
            (ScriptSource.PYPACKAGE, self._pypackage_source),
            (ScriptSource.CACHE, self._cached_source),
            (ScriptSource.BUILTIN, self._builtin_source),
            (ScriptSource.WEB, self._web_release_source)]

    def _pypackage_source(self, script_type: ScriptType, /) -> Script | None:
        if not _has_ejs:
            return None
        try:
            code = yt_dlp_ejs.yt.solver.core() if script_type is ScriptType.CORE else yt_dlp_ejs.yt.solver.lib()
        except Exception as e:
            self.logger.warning(
                f'Failed to load challenge solver {script_type.value} script from python package: {e}{provider_bug_report_message(self)}')
            return None
        return Script(script_type, ScriptVariant.MINIFIED, ScriptSource.PYPACKAGE, yt_dlp_ejs.version, code)

    def _cached_source(self, script_type: ScriptType, /) -> Script | None:
        if data := self.ie.cache.load(self._CACHE_SECTION, script_type.value):
            return Script(script_type, ScriptVariant(data['variant']), ScriptSource.CACHE, data['version'], data['code'])
        return None

    def _builtin_source(self, script_type: ScriptType, /) -> Script | None:
        error_hook = lambda _: self.logger.warning(
            f'Failed to read builtin challenge solver {script_type.value} script{provider_bug_report_message(self)}')
        code = vendor.load_script(
            self._SCRIPT_FILENAMES[script_type], error_hook=error_hook)
        if code:
            return Script(script_type, ScriptVariant.UNMINIFIED, ScriptSource.BUILTIN, self._SCRIPT_VERSION, code)
        return None

    def _web_release_source(self, script_type: ScriptType, /):
        if 'ejs:github' not in (self.ie.get_param('remote_components') or ()):
            return self._skip_component('ejs:github')
        url = f'https://github.com/{self._REPOSITORY}/releases/download/{self._SCRIPT_VERSION}/{self._MIN_SCRIPT_FILENAMES[script_type]}'
        if code := self.ie._download_webpage_with_retries(
            url, None, f'[{self.logger.prefix}] Downloading challenge solver {script_type.value} script from  {url}',
            f'[{self.logger.prefix}] Failed to download challenge solver {script_type.value} script', fatal=False,
        ):
            self.ie.cache.store(self._CACHE_SECTION, script_type.value, {
                'version': self._SCRIPT_VERSION,
                'variant': ScriptVariant.MINIFIED.value,
                'code': code,
            })
            return Script(script_type, ScriptVariant.MINIFIED, ScriptSource.WEB, self._SCRIPT_VERSION, code)
        return None

    # endregion: challenge solver script

    @property
    def runtime_info(self) -> JsRuntimeInfo | None:
        runtime = self.ie._downloader._js_runtimes.get(self.JS_RUNTIME_NAME)
        if not runtime or not runtime.info or not runtime.info.supported:
            return None
        return runtime.info

    def is_available(self, /) -> bool:
        if not self.runtime_info:
            return False
        return self._available

    def _skip_component(self, component: str, /):
        return _SkippedComponent(component, self.JS_RUNTIME_NAME)


@dataclasses.dataclass
class _SkippedComponent:
    component: str
    runtime: str
