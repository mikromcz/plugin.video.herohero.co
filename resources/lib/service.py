# -*- coding: utf-8 -*-
"""Background service: reports playback progress of Herohero videos back to
the website, the same way its web player does (seconds, via gjirafaId).

The plugin hands over what it is about to play through a property on Kodi's
home window (see plugin.HANDOFF_PROPERTY); this service picks it up when
playback starts and follows the player until it stops.
"""
import json
import os
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui

try:
    from xbmcvfs import translatePath
except ImportError:  # pragma: no cover - Kodi 18
    translatePath = xbmc.translatePath

from .api import HeroheroClient, HeroheroError, LoginRequired
from .cache import Cache

ADDON_ID = 'plugin.video.herohero.co'
HANDOFF_PROPERTY = 'herohero.handoff'
ENDED_PROPERTY = 'herohero.ended'   # time.time() when a video last played to its end
REPORT_EVERY = 30       # seconds between progress reports while playing (web: 20 s)
HANDOFF_MAX_AGE = 180   # ignore hand-overs older than this (seconds)
SEEK_TOLERANCE = 10     # don't seek if Kodi already started within this many seconds


def log(msg, level=xbmc.LOGDEBUG):
    xbmc.log('[%s service] %s' % (ADDON_ID, msg), level)


def profile_dir():
    return translatePath(xbmcaddon.Addon(ADDON_ID).getAddonInfo('profile'))


class Reporter(object):
    """Sends progress in a worker thread so player callbacks never block."""

    def __init__(self):
        self._lock = threading.Lock()

    def send(self, item, seconds, final=False):
        threading.Thread(target=self._send, args=(item, seconds, final)).start()

    def _send(self, item, seconds, final):
        with self._lock:
            addon = xbmcaddon.Addon(ADDON_ID)
            if addon.getSetting('sync_progress') == 'false':
                return
            profile = profile_dir()
            api = HeroheroClient(profile, addon.getSetting('email'), addon.getSetting('password'),
                                 log=log)
            if not api.has_credentials:
                return
            seconds = max(0.0, min(float(seconds), float(item.get('duration') or seconds)))
            try:
                api.update_progress(item['asset_id'], seconds, item['post_id'])
                log('Progress %s @ %.0fs%s' % (item['asset_id'], seconds,
                                               ' (final)' if final else ''))
            except (HeroheroError, LoginRequired, IOError, OSError) as e:
                log('Progress update failed: %s' % e, xbmc.LOGWARNING)
            except Exception as e:  # noqa: BLE001 - never let the service die
                log('Progress update failed: %r' % e, xbmc.LOGWARNING)
            if final:
                # Listings (resume points, Continue watching) changed on the server.
                Cache(os.path.join(profile, 'cache')).bump()
                refresh_when_idle()


def kodi_busy():
    return (xbmc.getCondVisibility('Container.IsUpdating')
            or xbmc.getCondVisibility('Window.IsActive(busydialog)')
            or xbmc.getCondVisibility('Window.IsActive(busydialognocancel)'))


def refresh_when_idle(timeout=15, quiet=1.5):
    """Refresh our listing so it shows the new progress - but only once Kodi is idle.

    After playback Kodi reloads the listing by itself; starting a second load of the
    same directory while the first is running can crash Kodi (race in its directory
    cache), so wait until nothing has been loading for `quiet` seconds.
    """
    monitor = xbmc.Monitor()
    deadline = time.time() + timeout
    idle_since = None
    while True:
        if monitor.waitForAbort(0.25) or time.time() > deadline:
            return
        if xbmc.getCondVisibility('Player.HasMedia'):
            return  # something else is playing now
        if kodi_busy():
            idle_since = None
            continue
        idle_since = idle_since or time.time()
        if time.time() - idle_since >= quiet:
            break
    if (xbmc.getCondVisibility('Window.IsActive(videos)')
            and xbmc.getInfoLabel('Container.FolderPath').startswith('plugin://' + ADDON_ID)):
        log('Refreshing listing after playback')
        xbmc.executebuiltin('Container.Refresh')


class Player(xbmc.Player):
    def __init__(self, reporter):
        super(Player, self).__init__()
        self.reporter = reporter
        self.item = None        # what we are tracking, from the hand-over
        self.position = 0.0     # last known position (getTime() fails after stop)
        self.last_report = 0.0
        self.report_now = False

    # -- helpers
    @staticmethod
    def _take_handoff():
        window = xbmcgui.Window(10000)
        raw = window.getProperty(HANDOFF_PROPERTY)
        window.clearProperty(HANDOFF_PROPERTY)
        if not raw:
            return None
        try:
            item = json.loads(raw)
        except ValueError:
            return None
        if time.time() - item.get('at', 0) > HANDOFF_MAX_AGE:
            return None
        return item

    def _finish(self, seconds):
        if self.item:
            # Invalidate cached listings right away, so Kodi's own reload after
            # playback already fetches fresh data from the server.
            Cache(os.path.join(profile_dir(), 'cache')).bump()
            self.reporter.send(self.item, seconds, final=True)
        self.item = None

    # -- player callbacks
    def onAVStarted(self):
        item = self._take_handoff()
        try:
            playing = self.getPlayingFile()
        except RuntimeError:
            playing = ''
        if not item or item['asset_id'] not in playing:
            self.item = None
            return
        self.item = item
        self.position = float(item.get('start') or 0)
        self.last_report = time.time()
        start = float(item.get('start') or 0)
        if start > 0:
            try:
                if abs(self.getTime() - start) > SEEK_TOLERANCE:
                    log('Seeking to resume point %.0fs' % start)
                    self.seekTime(start)
            except RuntimeError:
                pass
        log('Tracking %s (post %s)' % (item['asset_id'], item['post_id']))

    def onPlayBackPaused(self):
        self.report_now = True

    def onPlayBackSeek(self, time_ms, offset_ms):
        self.report_now = True

    def onPlayBackStopped(self):
        self._finish(self.position)

    def onPlayBackEnded(self):
        # Lets the plugin recognise a play request that follows right after the end
        # (Kodi starting the next item by itself) - see Plugin.autoplay_blocked.
        xbmcgui.Window(10000).setProperty(ENDED_PROPERTY, '%.3f' % time.time())
        item = self.item
        self._finish(float((item or {}).get('duration') or self.position))

    def onPlayBackError(self):
        self.item = None

    # -- called every second from the service loop
    def tick(self):
        if not self.item or not self.isPlaying():
            return
        try:
            self.position = self.getTime()
        except RuntimeError:
            return
        if self.report_now or time.time() - self.last_report >= REPORT_EVERY:
            self.report_now = False
            self.last_report = time.time()
            self.reporter.send(self.item, self.position)


def run():
    monitor = xbmc.Monitor()
    player = Player(Reporter())
    log('Started')
    while not monitor.abortRequested():
        if monitor.waitForAbort(1):
            break
        player.tick()
    log('Stopped')
