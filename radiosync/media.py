"""Pause/resume the browser video through Windows media controls (SMTC).

Chrome, Edge, Firefox etc. publish whatever video is playing to Windows'
media transport controls, the same thing the keyboard play/pause key and the
volume flyout use. We use it to pause the game for a few seconds when the
radio stream is running behind the video.
"""
import asyncio
import threading

PLAYING, PAUSED = 4, 5


class MediaControl:
    def __init__(self, log, apps):
        self.log = log
        self.apps = [a.lower() for a in apps]
        self.loop = asyncio.new_event_loop()
        self.ok = True
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        try:
            from winrt.windows.media.control import (  # noqa: F401
                GlobalSystemMediaTransportControlsSessionManager)
        except Exception as e:
            self.ok = False
            self.log(f"media control unavailable: {e!r}")

    def _run(self, coro, timeout=5):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _find(self):
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Mgr)
        mgr = await Mgr.request_async()
        best = None
        for s in mgr.get_sessions():
            app = (s.source_app_user_model_id or "").lower()
            if not any(a in app for a in self.apps):
                continue
            status = s.get_playback_info().playback_status
            if status == PLAYING:
                return s
            best = best or s
        return best

    async def _pause(self):
        s = await self._find()
        if s is None:
            return None
        await s.try_pause_async()
        return s

    async def _play(self, s):
        await s.try_play_async()

    def pause(self):
        """Pause the browser video. Returns a handle for resume(), or None."""
        if not self.ok:
            return None
        try:
            return self._run(self._pause())
        except Exception as e:
            self.log(f"media pause failed: {e!r}")
            return None

    def resume(self, handle):
        try:
            self._run(self._play(handle))
        except Exception as e:
            self.log(f"media play failed: {e!r}")
