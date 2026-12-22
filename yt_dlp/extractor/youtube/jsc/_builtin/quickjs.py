from __future__ import annotations

import atexit
import contextlib
import json
import pathlib
import shlex
import subprocess
import tempfile
import threading

from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP
from yt_dlp.extractor.youtube.jsc.provider import (
    JsChallengeProvider,
    JsChallengeProviderError,
    JsChallengeRequest,
    register_preference,
    register_provider,
)
from yt_dlp.extractor.youtube.pot._provider import BuiltinIEContentProvider
from yt_dlp.utils import Popen

_REPLY_PREFIX = '__YTDLP_QJS__'
_MAX_SKIPPED_LINES = 64
_IDLE_TIMEOUT = 300.0
# Limits for a QuickJS that stops answering. Normal solves take well under a second,
# loading a prepared player a few, and preparing one from scratch several more on a phone.
_SOLVE_TIMEOUT = 15.0
_LOAD_TIMEOUT = 30.0
_ONESHOT_TIMEOUT = 120.0

_PERSISTENT_WORKER_JS = f'''\
"use strict";
(function () {{
  const _out = std.out;
  const _in = std.in;
  const _loadFile = std.loadFile;
  const _exit = std.exit;
  // YouTube's code runs in the global scope: take away the file and process access
  // that --std puts there. The names above are only visible in this function.
  ["std", "os", "bjson", "__loadScript"].forEach(function (name) {{
    Reflect.deleteProperty(globalThis, name);
  }});
  const _PREFIX = {json.dumps(_REPLY_PREFIX)};
  if (typeof structuredClone !== "function") {{
    globalThis.structuredClone = function (x) {{ return JSON.parse(JSON.stringify(x)); }};
  }}
  const _silence = function () {{}};
  if (typeof globalThis.console === "object" && globalThis.console !== null) {{
    globalThis.console.log = _silence;
    globalThis.console.info = _silence;
    globalThis.console.debug = _silence;
    globalThis.console.warn = _silence;
  }}
  if (typeof globalThis.print === "function") {{
    globalThis.print = _silence;
  }}
  let _solvers = null;
  function _reply(obj) {{
    _out.puts(_PREFIX + JSON.stringify(obj) + "\\n");
    _out.flush();
  }}
  function _solveRequests(solvers, requests) {{
    return requests.map(function (req) {{
      if (req.type !== "n" && req.type !== "sig") {{
        return {{ type: "error", error: "Unknown request type: " + req.type }};
      }}
      const solver = solvers[req.type];
      if (!solver) {{
        return {{ type: "error", error: "Failed to extract " + req.type + " function" }};
      }}
      try {{
        const data = {{}};
        for (let i = 0; i < req.challenges.length; i++) {{
          const c = req.challenges[i];
          data[c] = solver(c);
        }}
        return {{ type: "result", data: data }};
      }} catch (error) {{
        return {{
          type: "error",
          error: error instanceof Error ? (error.message + "\\n" + error.stack) : String(error),
        }};
      }}
    }});
  }}
  while (true) {{
    const line = _in.getline();
    if (line === null) break;
    if (!line) continue;
    try {{
      const msg = JSON.parse(line);
      if (msg.op === "load") {{
        const code = _loadFile(msg.file);
        if (code === null || code === undefined) {{
          throw new Error("Failed to read preprocessed player file");
        }}
        const resultObj = {{ n: null, sig: null }};
        Function("_result", code)(resultObj);
        _solvers = resultObj;
      }}
      if (!_solvers) {{
        _reply({{ type: "error", error: "No player loaded" }});
        continue;
      }}
      _reply({{ type: "result", responses: _solveRequests(_solvers, msg.requests || []) }});
    }} catch (error) {{
      _reply({{
        type: "error",
        error: error instanceof Error ? (error.message + "\\n" + error.stack) : String(error),
      }});
    }}
  }}
  // Quit here: pending promises would run now, and import("std") is one way back to std
  _exit(0);
}})();
'''


class _PersistentQuickJSWorker:
    """Keeps one QuickJS process warm with a single compiled preprocessed player."""

    def __init__(
        self,
        idle_timeout: float = _IDLE_TIMEOUT,
        solve_timeout: float = _SOLVE_TIMEOUT,
        load_timeout: float = _LOAD_TIMEOUT,
    ):
        self._lock = threading.Lock()
        self._proc: Popen | None = None
        self._script_path: pathlib.Path | None = None
        self._runtime_path: str | None = None
        self._player_url: str | None = None
        self._timer: threading.Timer | None = None
        self._idle_timeout = idle_timeout
        self._solve_timeout = solve_timeout
        self._load_timeout = load_timeout
        self._supported_paths: set[str] = set()
        self._unsupported_paths: set[str] = set()

    def has_player(self, runtime_path: str, player_url: str) -> bool:
        with self._lock:
            return (
                self._proc is not None
                and self._proc.poll() is None
                and self._runtime_path == runtime_path
                and self._player_url == player_url
            )

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm_timer_locked(self) -> None:
        self._cancel_timer_locked()
        if self._idle_timeout > 0:
            timer = threading.Timer(self._idle_timeout, self.close)
            timer.daemon = True
            timer.start()
            self._timer = timer

    def _abort_locked(self, reader: threading.Thread) -> None:
        """Kill a QuickJS that `reader` is still waiting for"""
        proc = self._proc
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.kill()
            reader.join(timeout=1)
            if reader.is_alive():
                # Closing pipes that are still being read would block; leave them to `reader`
                proc.stdin = proc.stdout = None
        self._close_locked()

    def _close_locked(self) -> None:
        self._cancel_timer_locked()
        proc, self._proc = self._proc, None
        script_path, self._script_path = self._script_path, None
        self._runtime_path = None
        self._player_url = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=1)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    with contextlib.suppress(OSError):
                        stream.close()
        if script_path is not None:
            script_path.unlink(missing_ok=True)

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _start_locked(self, runtime_path: str) -> bool:
        self._close_locked()
        temp_file = tempfile.NamedTemporaryFile(mode='w', suffix='.js', delete=False, encoding='utf-8')
        try:
            temp_file.write(_PERSISTENT_WORKER_JS)
            temp_file.close()
            script_path = pathlib.Path(temp_file.name)
        except Exception:
            pathlib.Path(temp_file.name).unlink(missing_ok=True)
            return False

        try:
            proc = Popen(
                [runtime_path, '--std', '--script', str(script_path)],
                text=True,
                encoding='utf-8',
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            script_path.unlink(missing_ok=True)
            return False

        self._proc = proc
        self._script_path = script_path
        self._runtime_path = runtime_path
        self._player_url = None
        return True

    def _exchange_locked(self, payload: dict, timeout: float) -> dict | None:
        """Returns None if QuickJS quit or replied with garbage. Raises TimeoutError if it hung (and was killed)"""
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
            return None
        stdin, stdout = proc.stdin, proc.stdout
        reply = None

        def exchange():
            nonlocal reply
            with contextlib.suppress(OSError, ValueError):
                stdin.write(json.dumps(payload) + '\n')
                stdin.flush()
                for _ in range(_MAX_SKIPPED_LINES):
                    line = stdout.readline()
                    if not line:
                        return
                    if line.startswith(_REPLY_PREFIX):
                        reply = json.loads(line[len(_REPLY_PREFIX):])
                        return

        # Pipes have no portable read timeout, so wait for a thread instead
        reader = threading.Thread(target=exchange, name='ytdlp-quickjs', daemon=True)
        reader.start()
        try:
            reader.join(timeout)
        except BaseException:  # Including KeyboardInterrupt
            # Its late reply must not be taken for the answer to the next request
            self._abort_locked(reader)
            raise
        if reader.is_alive():
            self._abort_locked(reader)
            raise TimeoutError(f'QuickJS did not answer within {timeout:g} seconds')
        return reply

    def solve(
        self,
        runtime_path: str,
        player_url: str,
        player: str | None,
        json_requests: list[dict],
    ) -> dict | None:
        with self._lock:
            if runtime_path in self._unsupported_paths:
                return None

            self._cancel_timer_locked()
            warm_hit = (
                self._proc is not None
                and self._proc.poll() is None
                and self._runtime_path == runtime_path
                and self._player_url == player_url
            )
            if warm_hit:
                try:
                    output = self._exchange_locked(
                        {'op': 'solve', 'requests': json_requests}, self._solve_timeout)
                except TimeoutError:
                    # Try once more in a new process
                    output = None
                if output is not None:
                    self._arm_timer_locked()
                    return output
                self._close_locked()
                if player is None:
                    return None

            if player is None:
                return None

            if not self._start_locked(runtime_path):
                if runtime_path not in self._supported_paths:
                    self._unsupported_paths.add(runtime_path)
                return None

            player_file = tempfile.NamedTemporaryFile(mode='w', suffix='.js', delete=False, encoding='utf-8')
            player_path = pathlib.Path(player_file.name)
            try:
                player_file.write(player)
                player_file.close()
                output = self._exchange_locked({
                    'op': 'load',
                    'file': str(player_path),
                    'requests': json_requests,
                }, self._load_timeout)
            except TimeoutError as e:
                return {'type': 'error', 'error': str(e)}
            finally:
                player_path.unlink(missing_ok=True)

            if output is None:
                self._close_locked()
                if runtime_path not in self._supported_paths:
                    self._unsupported_paths.add(runtime_path)
                return None

            self._supported_paths.add(runtime_path)
            if output.get('type') == 'error':
                self._close_locked()
                return output

            self._player_url = player_url
            self._arm_timer_locked()
            return output


_PERSISTENT_WORKER = _PersistentQuickJSWorker()
atexit.register(_PERSISTENT_WORKER.close)


@register_provider
class QuickJSJCP(EJSBaseJCP, BuiltinIEContentProvider):
    PROVIDER_NAME = 'quickjs'
    JS_RUNTIME_NAME = 'quickjs'
    _QJS_MIN_RECOMMENDED = {
        'quickjs': (2025, 4, 26),
        'quickjs-ng': (0, 12, 0),
    }
    _QJS_WARNING_TMPL = (
        '{name} versions older than {version} are missing important optimizations '
        'and will solve the JS challenges very slowly. Consider upgrading.')

    def _warn_old_qjs(self) -> None:
        min_recommended_version = self._QJS_MIN_RECOMMENDED[self.runtime_info.name]
        if self.runtime_info.version_tuple < min_recommended_version:
            self.logger.warning(self._QJS_WARNING_TMPL.format(
                name=self.runtime_info.name,
                version='.'.join(map(str, min_recommended_version))))

    def _persistent_enabled(self) -> bool:
        return self.ejs_setting('persistent_qjs', ['true'])[0] != 'false'

    def _has_loaded_player(self, player_url: str, /) -> bool:
        if not self._persistent_enabled() or not self.runtime_info:
            return False
        return _PERSISTENT_WORKER.has_player(self.runtime_info.path, player_url)

    def _reset_loaded_player(self, /) -> None:
        _PERSISTENT_WORKER.close()

    def _solve_preprocessed(
        self, player_url: str, player: str | None, requests: list[JsChallengeRequest], /,
    ) -> dict | None:
        if not self._persistent_enabled() or not self.runtime_info:
            return None
        self._warn_old_qjs()
        json_requests = [{
            'type': request.type.value,
            'challenges': request.input.challenges,
        } for request in requests]
        return _PERSISTENT_WORKER.solve(
            self.runtime_info.path, player_url, player, json_requests)

    def _run_js_runtime(self, stdin: str, /) -> str:
        self._warn_old_qjs()

        # QuickJS does not support reading from stdin, so we have to use a temp file
        temp_file = tempfile.NamedTemporaryFile(mode='w', suffix='.js', delete=False, encoding='utf-8')
        try:
            temp_file.write(stdin)
            temp_file.close()
            cmd = [self.runtime_info.path, '--script', temp_file.name]
            self.logger.debug(f'Running QuickJS: {shlex.join(cmd)}')
            with Popen(
                cmd,
                text=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as proc:
                try:
                    stdout, stderr = proc.communicate_or_kill(timeout=_ONESHOT_TIMEOUT)
                except subprocess.TimeoutExpired as e:
                    raise JsChallengeProviderError(
                        f'QuickJS did not finish within {_ONESHOT_TIMEOUT:g} seconds') from e
                if proc.returncode or stderr:
                    msg = f'Error running QuickJS process (returncode: {proc.returncode})'
                    if stderr:
                        msg = f'{msg}: {stderr.strip()}'
                    raise JsChallengeProviderError(msg)
        finally:
            pathlib.Path(temp_file.name).unlink(missing_ok=True)

        return stdout


@register_preference(QuickJSJCP)
def preference(provider: JsChallengeProvider, requests: list[JsChallengeRequest]) -> int:
    return 850
