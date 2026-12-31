# -*- coding: utf-8 -*-
"""Kodi routing, menus and playback for the Herohero add-on."""
import json
import os
import re
import time

try:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
except ImportError:  # pragma: no cover
    from urllib import urlencode
    from urlparse import parse_qsl, urlsplit, urlunsplit

import requests
import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

try:
    from xbmcvfs import translatePath
except ImportError:  # pragma: no cover - Kodi 18
    translatePath = xbmc.translatePath

from .api import AuthError, HeroheroClient, HeroheroError, LoginRequired, TwoFactorRequired
from .cache import Cache
from .service import ENDED_PROPERTY, HANDOFF_PROPERTY

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')
ADDON_NAME = ADDON.getAddonInfo('name')
ICON = ADDON.getAddonInfo('icon')
FANART = ADDON.getAddonInfo('fanart')
PROFILE = translatePath(ADDON.getAddonInfo('profile'))
KODI_MAJOR = int(xbmc.getInfoLabel('System.BuildVersion').split('.')[0] or 19)

LOCALES = ['', 'en', 'cs', 'sk', 'pl', 'es', 'de']  # index = setting value
PAGE_SIZES = [10, 20, 30, 50]
THUMB_WIDTHS = [320, 640, 1280]
CATEGORY_LABELS = {
    'news-politics-commentary': 30120,
    'sports': 30121,
    'fitness-wellness': 30122,
    'travel-adventure': 30123,
    'education-learning': 30124,
    'entertainment-pop-culture': 30125,
}
DAY = 24 * 3600
SEARCH_HISTORY_SIZE = 15
RESUME_MIN = 10        # seconds watched before offering to resume
FINISHED_LEFT = 20     # seconds left at which a video counts as watched
AUTOPLAY_WINDOW = 5    # a play request this soon after a video ended is Kodi's autoplay


def L(string_id):
    return ADDON.getLocalizedString(string_id)


def log(msg, level=xbmc.LOGDEBUG):
    xbmc.log('[%s] %s' % (ADDON_ID, msg), level)


def notify(msg, icon=ICON, time=4000):
    xbmcgui.Dialog().notification(ADDON_NAME, msg, icon, time)


def setting_int(key, default=0):
    try:
        return int(ADDON.getSetting(key))
    except ValueError:
        return default


def setting_bool(key):
    return ADDON.getSetting(key) == 'true'


# ----------------------------------------------------------------------------
# Plugin
# ----------------------------------------------------------------------------

class Plugin(object):
    def __init__(self, argv):
        self.base = argv[0]
        self.handle = int(argv[1])
        self.params = dict(parse_qsl(argv[2].lstrip('?'), keep_blank_values=True))
        # Kodi passes 'resume:true' / 'resume:false' after its own resume prompt.
        self.resume_arg = argv[3] if len(argv) > 3 else ''

        self.page_size = PAGE_SIZES[min(setting_int('page_size', 1), len(PAGE_SIZES) - 1)]
        self.thumb_width = THUMB_WIDTHS[min(setting_int('thumb_width', 1), len(THUMB_WIDTHS) - 1)]
        self.show_locked = setting_bool('show_locked')
        self.sync = ADDON.getSetting('sync_progress') != 'false'
        cache_on = setting_bool('cache_enabled')
        self.ttl_feed = setting_int('cache_feed', 10) * 60 if cache_on else 0
        self.ttl_explore = setting_int('cache_explore', 60) * 60 if cache_on else 0
        self.ttl_static = DAY if cache_on else 0

        self.cache = Cache(os.path.join(PROFILE, 'cache'), enabled=cache_on)
        self.api = self.make_client(ADDON)

    def make_client(self, addon):
        return HeroheroClient(PROFILE, addon.getSetting('email'), addon.getSetting('password'),
                              cache=self.cache, log=log, code_provider=ask_2fa_code)

    # ---------------------------------------------------------------- helpers
    def url(self, **kwargs):
        return self.base + '?' + urlencode({k: v for k, v in kwargs.items() if v is not None})

    def locale(self):
        idx = setting_int('locale', 0)
        if 0 < idx < len(LOCALES):
            return LOCALES[idx]
        lang = xbmc.getLanguage(xbmc.ISO_639_1) or 'en'
        return lang if lang in LOCALES[1:] else 'en'

    def img(self, url, width=None):
        """Ask the image CDN for a smaller rendition where it supports it."""
        if not url:
            return None
        if 'assets.herohero.co' in url and 'width=' not in url:
            parts = urlsplit(url)
            query = (parts.query + '&' if parts.query else '') + 'width=%d' % (width or self.thumb_width)
            return urlunsplit(parts._replace(query=query))
        return url

    def refresh_menu(self):
        return [(L(30161), 'RunPlugin(%s)' % self.url(action='clear_cache', refresh='1'))]

    def add_dir(self, label, url, thumb=None, fanart=None, plot=None, context=None):
        li = xbmcgui.ListItem(label, offscreen=True)
        li.setArt({'thumb': thumb or ICON, 'icon': thumb or ICON, 'fanart': fanart or FANART})
        if plot:
            set_video_info(li, {'title': label, 'plot': plot})
        li.addContextMenuItems((context or []) + self.refresh_menu())
        xbmcplugin.addDirectoryItem(self.handle, url, li, isFolder=True)

    def add_next_page(self, cursor):
        if not cursor:
            return
        params = dict(self.params, cursor=cursor)
        params['page'] = str(int(params.get('page', '1')) + 1)
        label = '%s (%s) >>' % (L(30140), params['page'])
        li = xbmcgui.ListItem(label, offscreen=True)
        li.setArt({'icon': 'DefaultFolder.png', 'thumb': 'DefaultFolder.png', 'fanart': FANART})
        xbmcplugin.addDirectoryItem(self.handle, self.base + '?' + urlencode(params), li, True)

    def end(self, content='videos', cache=True):
        xbmcplugin.setContent(self.handle, content)
        xbmcplugin.addSortMethod(self.handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(self.handle, succeeded=True, cacheToDisc=cache)

    # --------------------------------------------------------------- dispatch
    def run(self):
        action = self.params.get('action', 'root')
        handler = getattr(self, 'do_' + action, None)
        if handler is None:
            log('Unknown action %s' % action, xbmc.LOGWARNING)
            return
        directory = action not in ('play', 'locked', 'login', 'logout', 'clear_cache',
                                   'search_clear', 'settings', 'follow', 'unfollow', 'save',
                                   'unsave')
        try:
            handler()
        except LoginRequired:
            notify(L(30156))
            if directory:
                xbmcplugin.endOfDirectory(self.handle, succeeded=False)
        except TwoFactorRequired as e:
            log('Login needs a 2FA code: %s' % e, xbmc.LOGINFO)
            notify(L(30192), time=6000)
            self._fail(action, directory)
        except AuthError as e:
            log('Login failed: %s' % e, xbmc.LOGERROR)
            xbmcgui.Dialog().ok(ADDON_NAME, L(30153) % auth_message(e))
            self._fail(action, directory)
        except requests.RequestException as e:
            log('Network error: %s' % e, xbmc.LOGERROR)
            notify(L(30157) % e.__class__.__name__, xbmcgui.NOTIFICATION_ERROR)
            self._fail(action, directory)
        except HeroheroError as e:
            log('API error: %s' % e, xbmc.LOGERROR)
            notify(L(30163) % e, xbmcgui.NOTIFICATION_ERROR)
            self._fail(action, directory)

    def _fail(self, action, directory):
        if action == 'play':
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
        elif directory:
            xbmcplugin.endOfDirectory(self.handle, succeeded=False)

    # ------------------------------------------------------------------ menus
    def do_root(self):
        self.cache.prune()
        logged_in = False
        if self.api.has_credentials:
            try:
                self.api.ensure_session(interactive=True)
                logged_in = True
                set_status(ADDON, self.api.user_name or self.api.email)
            except TwoFactorRequired:
                set_status(ADDON, None)
                notify(L(30192), time=6000)
            except AuthError as e:
                log('Login failed: %s' % e, xbmc.LOGERROR)
                set_status(ADDON, None)
                notify(L(30153) % auth_message(e), xbmcgui.NOTIFICATION_ERROR, 6000)
        if logged_in:
            self.add_dir(L(30100), self.url(action='feed'))
            self.add_dir(L(30101), self.url(action='continue'))
            self.add_dir(L(30102), self.url(action='following'))
            self.add_dir(L(30103), self.url(action='subscriptions'))
            self.add_dir(L(30104), self.url(action='saved'))
            self.add_dir(L(30105), self.url(action='history'))
        else:
            li = xbmcgui.ListItem('[B]%s[/B]' % L(30108), offscreen=True)
            li.setArt({'icon': 'DefaultUser.png', 'thumb': 'DefaultUser.png', 'fanart': FANART})
            xbmcplugin.addDirectoryItem(self.handle, self.url(action='settings'), li, False)
        self.add_dir(L(30106), self.url(action='explore'))
        self.add_dir(L(30107), self.url(action='search_menu'))
        self.end('files', cache=False)

    def do_settings(self):
        """Root "Log in" item: open settings, then log in with what was entered."""
        ADDON.openSettings()  # blocks until the dialog is closed
        self.interactive_login(force=False)
        xbmc.executebuiltin('Container.Refresh')

    def do_login(self):
        """"Log in" button in the settings."""
        self.interactive_login(force=True)
        xbmc.executebuiltin('Container.Refresh')

    def interactive_login(self, force):
        # A fresh Addon object is needed to see values just saved in the settings dialog.
        addon = xbmcaddon.Addon()
        self.api = self.make_client(addon)
        if not self.api.has_credentials:
            set_status(addon, None)
            if force:
                notify(L(30156))
            return False
        fresh_login = force or not self.api.logged_in
        try:
            if fresh_login:
                # The user just entered credentials or pressed "Log in": ask for a 2FA code.
                self.api.login(force=True)
            else:
                self.api.ensure_session(interactive=True)
        except TwoFactorRequired:
            set_status(addon, None)
            notify(L(30192), time=6000)
            return False
        except AuthError as e:
            log('Login failed: %s' % e, xbmc.LOGERROR)
            set_status(addon, None)
            xbmcgui.Dialog().ok(ADDON_NAME, L(30153) % auth_message(e))
            return False
        name = self.api.user_name or self.api.email
        set_status(addon, name)
        if fresh_login:
            notify(L(30166) % name)
        return True

    def do_explore(self):
        self.add_dir(L(30110), self.url(action='creators', kind='trending'))
        self.add_dir(L(30111), self.url(action='creators', kind='new'))
        self.add_dir(L(30112), self.url(action='featured', sort='views'))
        self.add_dir(L(30113), self.url(action='creators', kind='trial'))
        self.add_dir(L(30114), self.url(action='featured'))
        for cat in self.api.categories(ttl=self.ttl_static):
            label_id = CATEGORY_LABELS.get(cat['id'])
            label = L(label_id) if label_id else cat['id'].replace('-', ' ').title()
            self.add_dir(label, self.url(action='creators', kind='category', category=cat['id']))
        self.end('files')

    def do_search_menu(self):
        self.add_dir(L(30130), self.url(action='search', kind='creators'))
        if self.api.has_credentials:
            self.add_dir(L(30131), self.url(action='search', kind='posts'))
        self.end('files')

    # ---------------------------------------------------------------- search
    def _history_path(self):
        return os.path.join(PROFILE, 'search_history.json')

    def _history(self):
        try:
            with open(self._history_path(), 'r', encoding='utf-8') as f:
                return json.load(f)
        except (IOError, OSError, ValueError):
            return {}

    def _save_history(self, data):
        with open(self._history_path(), 'w', encoding='utf-8') as f:
            json.dump(data, f)

    def do_search(self):
        kind = self.params.get('kind', 'creators')
        query = self.params.get('q')
        if query is None:
            history = self._history().get(kind, [])
            li = xbmcgui.ListItem('[B]%s[/B]' % L(30132), offscreen=True)
            li.setArt({'icon': 'DefaultAddonsSearch.png', 'thumb': 'DefaultAddonsSearch.png',
                       'fanart': FANART})
            xbmcplugin.addDirectoryItem(self.handle, self.url(action='search', kind=kind, q=''),
                                        li, True)
            for term in history:
                self.add_dir(term, self.url(action='search', kind=kind, q=term), context=[
                    (L(30133), 'RunPlugin(%s)' % self.url(action='search_clear', kind=kind))])
            self.end('files', cache=False)
            return

        if not query:
            query = xbmcgui.Dialog().input(L(30107)).strip()
            if not query:
                xbmcplugin.endOfDirectory(self.handle, succeeded=False)
                return
            data = self._history()
            terms = [t for t in data.get(kind, []) if t.lower() != query.lower()]
            data[kind] = ([query] + terms)[:SEARCH_HISTORY_SIZE]
            self._save_history(data)
            self.params['q'] = query

        if kind == 'posts':
            posts, cursor = self.api.search_posts(query, self.page_size, self.params.get('cursor'),
                                                  ttl=self.ttl_feed)
            self.list_posts(posts, cursor)
        else:
            creators, _ = self.api.search_users(query, 50, ttl=self.ttl_feed)
            self.list_creators(creators, None)

    def do_search_clear(self):
        data = self._history()
        data.pop(self.params.get('kind', 'creators'), None)
        self._save_history(data)
        xbmc.executebuiltin('Container.Refresh')

    # ------------------------------------------------------- post listings
    def _cursor(self):
        return self.params.get('cursor')

    def do_feed(self):
        self.list_posts(*self.api.feed(self.page_size, self._cursor(), ttl=self.ttl_feed),
                        show_creator=True)

    def do_continue(self):
        self.list_posts(*self.api.in_progress(self.page_size, self._cursor(), ttl=self.ttl_feed),
                        show_creator=True, cache=False)

    def do_history(self):
        self.list_posts(*self.api.watch_history(self.page_size, self._cursor(), ttl=self.ttl_feed),
                        show_creator=True, cache=False)

    def do_saved(self):
        self.list_posts(*self.api.saved_posts(self.page_size, self._cursor(), ttl=self.ttl_feed),
                        show_creator=True)

    def do_featured(self):
        sort = {'by': 'VIEWS', 'order': 'DESC'} if self.params.get('sort') == 'views' else None
        posts, cursor = self.api.featured_posts(self.locale(), sort, self.page_size, self._cursor(),
                                                ttl=self.ttl_explore)
        self.list_posts(posts, cursor, show_creator=True)

    def do_creator(self):
        creator_id = self.params['id']
        sort = self.params.get('sort', 'latest')
        cursor = self._cursor()
        if not cursor and sort == 'latest':
            creator = self.api.user(creator_id, ttl=self.ttl_explore) or {}
            thumb = self.img((creator.get('image') or {}).get('url'), 400)
            fanart = self.img((creator.get('coverImage') or {}).get('url'), 1280)
            self.add_dir('[B]%s[/B]' % L(30141), self.url(action='creator', id=creator_id,
                                                         sort='popular'), thumb, fanart)
            self.add_dir('[B]%s[/B]' % L(30142), self.url(action='creator', id=creator_id,
                                                         sort='oldest'), thumb, fanart)
        posts, cursor = self.api.creator_posts(creator_id, sort, self.page_size, cursor,
                                               ttl=self.ttl_feed)
        self.list_posts(posts, cursor)

    def do_post(self):
        """A post with several videos: list every part."""
        post = self.api.post(self.params['id'], ttl=self.ttl_feed)
        if not post:
            raise HeroheroError('Post not found')
        info = self.post_info(post)
        for idx, asset in enumerate(playable_assets(post)):
            label = '%s - %s' % (L(30162) % (idx + 1), info['title'])
            li = self.media_item(label, post, info, asset)
            xbmcplugin.addDirectoryItem(
                self.handle, self.play_url(post['id'], idx, asset), li, False)
        self.end('videos')

    def list_posts(self, posts, cursor, show_creator=False, cache=True):
        for post in posts:
            item = self.post_item(post, show_creator)
            if item:
                xbmcplugin.addDirectoryItem(self.handle, *item)
        self.add_next_page(cursor)
        self.end('videos', cache=cache)

    def post_info(self, post):
        user = post.get('user') or {}
        title = no_emoji(post.get('title') or '')
        text = no_emoji(strip_html(post.get('text') or ''))
        if not title:
            title = text.split('\n', 1)[0][:100] if text else ''
        date = (post.get('publishedAt') or '')[:10]
        if not title:
            title = date or post.get('id', '')
        return {
            'title': title,
            'plot': text,
            'date': date,
            'creator': no_emoji(user.get('name') or ''),
            'creator_id': user.get('id') or user.get('path'),
            'following': user.get('isFollowing'),
            'post_id': post.get('id'),
            'saved': bool(post.get('savedPostInfo')),
            'avatar': (user.get('image') or {}).get('url'),
            'cover': (user.get('coverImage') or {}).get('url'),
        }

    @property
    def can_act(self):
        """Follow / save actions need a logged-in session."""
        return self.api.has_credentials and self.api.logged_in

    def follow_menu(self, creator_id, name, following):
        if not (self.can_act and creator_id):
            return []
        if following:
            return [(L(30171), 'RunPlugin(%s)' % self.url(action='unfollow', id=creator_id,
                                                          name=name))]
        return [(L(30170), 'RunPlugin(%s)' % self.url(action='follow', id=creator_id, name=name))]

    def post_context(self, info):
        items = []
        if info.get('creator_id'):
            items.append((L(30160), 'Container.Update(%s)' % self.url(action='creator',
                                                                      id=info['creator_id'])))
        items += self.follow_menu(info.get('creator_id'), info['creator'], info.get('following'))
        if self.can_act and info.get('post_id'):
            if info.get('saved'):
                items.append((L(30173), 'RunPlugin(%s)' % self.url(action='unsave',
                                                                   id=info['post_id'])))
            else:
                items.append((L(30172), 'RunPlugin(%s)' % self.url(action='save',
                                                                   id=info['post_id'])))
        return items + self.refresh_menu()

    def progress(self, asset):
        """(position, duration, finished) of a video as stored on herohero.co."""
        if not self.sync or asset.get('__typename') != 'PostGjirafaAsset':
            return 0.0, 0.0, False
        duration = float(asset.get('duration') or 0)
        position = float(asset.get('timestamp') or 0)
        finished = duration > 0 and position >= duration - FINISHED_LEFT
        return position, duration, finished

    def play_url(self, post_id, idx, asset):
        # The listed resume position is part of the URL: it tells do_play whether Kodi
        # already asked "resume?", and keeps Kodi's own bookmarks for an old URL from
        # being shown with fresh data.
        position, _, finished = self.progress(asset)
        marker = 'w' if finished else str(int(position)) if position >= RESUME_MIN else '0'
        return self.url(action='play', id=post_id, idx=str(idx), r=marker)

    def media_item(self, label, post, info, asset, with_progress=True):
        thumb = self.img(asset.get('thumbnailUrl') or asset.get('previewStaticUrl')
                         or first_image(post) or info['avatar'])
        li = xbmcgui.ListItem(label, offscreen=True)
        li.setArt({'thumb': thumb or ICON, 'icon': thumb or ICON, 'poster': thumb or ICON,
                   'fanart': self.img(info['cover'], 1280) or FANART})
        set_video_info(li, {
            'title': label,
            'plot': info['plot'],
            'duration': int(asset.get('duration') or 0),
            'date': info['date'],
            'studio': info['creator'],
            'artist': info['creator'],
        })
        if with_progress:
            position, duration, finished = self.progress(asset)
            if finished:
                set_progress(li, playcount=1)
            elif position >= RESUME_MIN:
                set_progress(li, resume=(position, duration))
        li.setProperty('IsPlayable', 'true')
        li.addContextMenuItems(self.post_context(info))
        return li

    def post_item(self, post, show_creator):
        """Return (url, listitem, is_folder) for a post, or None to skip it."""
        info = self.post_info(post)
        label = info['title']
        if show_creator and info['creator']:
            label = '[COLOR grey]%s:[/COLOR] %s' % (info['creator'], label)
        typename = post.get('__typename')

        if typename == 'CompleteContentPost':
            media = playable_assets(post)
            if not media:
                return None
            if len(media) > 1:
                li = self.media_item(label, post, info, media[0], with_progress=False)
                li.setProperty('IsPlayable', 'false')
                return self.url(action='post', id=post['id']), li, True
            li = self.media_item(label, post, info, media[0])
            return self.play_url(post['id'], 0, media[0]), li, False

        # Locked content: PreviewContentPost (title + preview) or LimitedContentPost (nothing).
        if not self.show_locked:
            return None
        preview = [a for a in post.get('assets') or []
                   if a.get('__typename') in ('PostPreviewGjirafaAsset', 'PostPreviewYoutubeAsset',
                                              'PostPreviewGjirafaLiveAsset')]
        if typename == 'PreviewContentPost' and not preview:
            return None
        if typename == 'LimitedContentPost':
            title = '%s - %s' % (L(30150), info['date']) if info['date'] else L(30150)
            label = ('[COLOR grey]%s:[/COLOR] %s' % (info['creator'], title)
                     if show_creator and info['creator'] else title)
        asset = preview[0] if preview else {}
        thumb = self.img(asset.get('thumbnailUrl') or asset.get('previewStaticUrl')
                         or first_image(post) or info['avatar'])
        # A text tag rather than a lock emoji: Kodi's fonts have no emoji.
        li = xbmcgui.ListItem('[COLOR FFE0A030]%s[/COLOR] %s' % (L(30197), label), offscreen=True)
        li.setArt({'thumb': thumb or ICON, 'icon': thumb or ICON,
                   'fanart': self.img(info['cover'], 1280) or FANART})
        set_video_info(li, {
            'title': label,
            'plot': info['plot'] or L(30151),
            'duration': int(asset.get('duration') or 0),
            'date': info['date'],
            'studio': info['creator'],
        })
        li.setProperty('IsPlayable', 'false')
        li.addContextMenuItems(self.post_context(info))
        return self.url(action='locked'), li, False

    def do_locked(self):
        notify(L(30151))

    # ---------------------------------------------------- creator listings
    def do_following(self):
        self.list_creators(*self.api.following(self.page_size, self._cursor(), ttl=self.ttl_feed))

    def do_subscriptions(self):
        self.list_creators(*self.api.subscriptions(self.page_size, self._cursor(),
                                                   ttl=self.ttl_feed))

    def do_creators(self):
        kind = self.params.get('kind')
        flt = {'localization': self.locale()}
        sort = {'by': 'PROFILE_VIEWS', 'order': 'DESC'}
        if kind == 'new':
            flt['createdWithinDays'] = 90
        elif kind == 'trial':
            flt['hasActiveFreeTrial'] = True
            sort = {'by': 'SUBSCRIBERS', 'order': 'DESC'}
        elif kind == 'category':
            flt['creatorCategoryId'] = self.params.get('category')
            sort = {'by': 'SUBSCRIBERS', 'order': 'DESC'}
        self.list_creators(*self.api.users(flt, sort, self.page_size, self._cursor(),
                                           ttl=self.ttl_explore))

    def list_creators(self, creators, cursor):
        for user in creators:
            if not user or user.get('isDeleted'):
                continue
            name = no_emoji(user.get('name') or '') or user.get('path') or user.get('id')
            counts = user.get('counts') or {}
            lines = []
            if not user.get('hasCountsHidden') and counts:
                lines.append(' | '.join(
                    [L(30164) % counts.get('posts', 0), L(30165) % counts.get('followers', 0)]))
            if user.get('bio'):
                lines.append(no_emoji(user['bio']))
            thumb = self.img((user.get('image') or {}).get('url'), 400)
            fanart = self.img((user.get('coverImage') or {}).get('url'), 1280)
            li = xbmcgui.ListItem(name, offscreen=True)
            li.setArt({'thumb': thumb or 'DefaultArtist.png', 'icon': thumb or 'DefaultArtist.png',
                       'poster': thumb, 'fanart': fanart or FANART})
            set_video_info(li, {'title': name, 'plot': '\n\n'.join(lines)})
            li.addContextMenuItems(self.follow_menu(user['id'], name, user.get('isFollowing'))
                                   + self.refresh_menu())
            xbmcplugin.addDirectoryItem(self.handle, self.url(action='creator', id=user['id']),
                                        li, True)
        self.add_next_page(cursor)
        self.end('videos')

    # ---------------------------------------------------------------- playback
    def do_play(self):
        autoplay = ADDON.getSetting('autoplay_next') == 'true'
        if not autoplay:
            self.trim_autoplay_queue()
        # Always fetch fresh: stream URLs are signed and subscription state can change.
        post = self.api.post(self.params['id'])
        if not autoplay and self.autoplay_blocked():
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return
        if not post or post.get('__typename') != 'CompleteContentPost':
            notify(L(30151))
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return
        media = playable_assets(post)
        idx = int(self.params.get('idx', 0))
        if idx >= len(media):
            notify(L(30152))
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return
        asset = media[idx]
        kind = asset['__typename']
        info = self.post_info(post)

        if kind == 'PostYoutubeAsset':
            if not xbmc.getCondVisibility('System.HasAddon(plugin.video.youtube)'):
                notify(L(30159))
                xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
                return
            path = 'plugin://plugin.video.youtube/play/?' + urlencode({'video_id': asset['id']})
            li = xbmcgui.ListItem(info['title'], path=path)
            xbmcplugin.setResolvedUrl(self.handle, True, li)
            return

        if kind == 'PostGjirafaLivestreamAsset':
            notify(L(30158))
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return

        if kind == 'PostBunnyAsset':
            path = asset['url']
        elif asset.get('hasVideo') is False or not asset.get('videoStreamUrl'):
            path = asset.get('audioStaticUrl') or asset.get('audioStreamUrl')
        else:
            path = asset['videoStreamUrl']
        if not path:
            notify(L(30152))
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return
        if not is_safe_stream(path):
            log('Refusing to play an unexpected stream address (%s)' % path.split(':', 1)[0][:20],
                xbmc.LOGERROR)
            notify(L(30152), xbmcgui.NOTIFICATION_ERROR)
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return

        start = self.resume_position(asset)
        if start is None:  # resume dialog cancelled
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return

        li = self.media_item(info['title'], post, info, asset, with_progress=False)
        li.setPath(path)
        li.setContentLookup(False)
        if start:
            li.setProperty('StartOffset', '%.1f' % start)
        if path.split('?')[0].endswith('.m3u8'):
            li.setMimeType('application/vnd.apple.mpegurl')
            if setting_bool('use_isa') and has_inputstream_adaptive():
                li.setProperty('inputstream', 'inputstream.adaptive')
                if KODI_MAJOR < 21:
                    li.setProperty('inputstream.adaptive.manifest_type', 'hls')
        elif path.split('?')[0].endswith('.mp3'):
            li.setMimeType('audio/mpeg')
        if kind == 'PostGjirafaAsset' and asset.get('gjirafaId'):
            # Tell the service what is starting, so it can report progress back.
            xbmcgui.Window(10000).setProperty(HANDOFF_PROPERTY, json.dumps({
                'post_id': post['id'],
                'asset_id': asset['gjirafaId'],
                'duration': float(asset.get('duration') or 0),
                'start': start,
                'at': time.time(),
            }))
        log('Playing %s from %.0fs' % (path.split('?')[0], start))
        xbmcplugin.setResolvedUrl(self.handle, True, li)

    def autoplay_blocked(self):
        """True if this play request came right after a video ended, i.e. it was
        started by Kodi (playlist/queue) rather than by the user."""
        try:
            ended = float(xbmcgui.Window(10000).getProperty(ENDED_PROPERTY) or 0)
        except ValueError:
            ended = 0
        since = time.time() - ended
        video, music = xbmc.PlayList(xbmc.PLAYLIST_VIDEO), xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
        log('Play request %s/%s: video playlist %d/%d, music playlist %d/%d, '
            '%.1fs after last end'
            % (self.params.get('id'), self.params.get('idx', 0), video.getposition(),
               video.size(), music.getposition(), music.size(), since), xbmc.LOGINFO)
        if 0 <= since < AUTOPLAY_WINDOW:
            log('Not playing: started automatically after the previous video ended',
                xbmc.LOGINFO)
            return True
        return False

    def trim_autoplay_queue(self):
        """Stop Kodi from playing the next video when this one ends.

        With "Play next video automatically" (videos) or "Play next song
        automatically" (music, on by default) Kodi queues the rest of the folder in
        a playlist and starts at the chosen item. If that playlist is what is
        resolving us right now, drop our items queued after it.
        """
        for kind in (xbmc.PLAYLIST_VIDEO, xbmc.PLAYLIST_MUSIC):
            try:
                self._trim_playlist(xbmc.PlayList(kind))
            except (RuntimeError, IndexError, AttributeError) as e:
                log('Could not trim the playlist: %r' % e, xbmc.LOGWARNING)

    def _trim_playlist(self, playlist):
        size, pos = playlist.size(), playlist.getposition()
        if size < 2 or not 0 <= pos < size:
            return
        current = playlist[pos].getPath()
        if query_of(current) != self.params:
            return  # not started from this playlist
        prefix = 'plugin://%s/' % ADDON_ID
        removed = 0
        for i in range(size - 1, pos, -1):
            path = playlist[i].getPath()
            if path.startswith(prefix) and path != current:
                playlist.remove(path)
                removed += 1
        if removed:
            log('Autoplay off: removed %d queued item(s)' % removed, xbmc.LOGINFO)

    def resume_position(self, asset):
        """Where to start: 0, the saved position, or None if the user cancelled."""
        position, _, finished = self.progress(asset)  # fresh from the server
        if finished or position < RESUME_MIN:
            return 0.0
        listed = self.params.get('r', '0')
        if listed not in ('0', 'w') and self.resume_arg.startswith('resume:'):
            # The list item had a resume point, so Kodi already asked the user.
            return position if self.resume_arg == 'resume:true' else 0.0
        # Kodi didn't ask (no progress when the list was built): ask ourselves.
        choice = xbmcgui.Dialog().contextmenu([L(30180) % format_time(position), L(30181)])
        if choice < 0:
            return None
        return position if choice == 0 else 0.0

    # ---------------------------------------------------------- user actions
    def _after_change(self, message):
        # Lists (Following, Saved, feeds...) changed on the server: drop cached copies.
        self.cache.bump()
        notify(message)
        xbmc.executebuiltin('Container.Refresh')

    def do_follow(self):
        name = self.params.get('name', '')
        if not xbmcgui.Dialog().yesno(ADDON_NAME, L(30179) % name):
            return
        if self.api.follow(self.params['id']):
            self._after_change(L(30174) % name)

    def do_unfollow(self):
        name = self.params.get('name', '')
        if not xbmcgui.Dialog().yesno(ADDON_NAME, L(30178) % name):
            return
        if self.api.unfollow(self.params['id']):
            self._after_change(L(30175) % name)

    def do_save(self):
        if self.api.save_post(self.params['id']):
            self._after_change(L(30176))

    def do_unsave(self):
        if self.api.unsave_post(self.params['id']):
            self._after_change(L(30177))

    # ------------------------------------------------------------------ admin
    def do_clear_cache(self):
        self.cache.clear()
        notify(L(30154))
        if self.params.get('refresh'):
            xbmc.executebuiltin('Container.Refresh')

    def do_logout(self):
        if not xbmcgui.Dialog().yesno(ADDON_NAME, L(30198)):
            return
        confirmed = self.api.logout()
        self.cache.clear()
        ADDON.setSetting('password', '')
        set_status(ADDON, None)
        if confirmed:
            notify(L(30155))
        else:
            notify(L(30199), xbmcgui.NOTIFICATION_WARNING, 6000)
        xbmc.executebuiltin('Container.Refresh')


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

_TAG_RE = re.compile(r'<[^>]+>')
_BR_RE = re.compile(r'<\s*(br|/p|/div|/li)\s*/?>', re.I)


# Emoji and pictographs: Kodi's fonts can't draw them (they show as boxes).
_EMOJI_RE = re.compile(
    '[\U0001F000-\U0001FAFF'   # emoticons, pictographs, transport, flags, ...
    '\u2300-\u23FF'            # technical (watch, hourglass, play/pause, ...)
    '\u2600-\u27BF'            # misc symbols, dingbats (heart, star, check, ...)
    '\u2B00-\u2BFF'            # arrows & stars (white star, ...)
    '\uFE00-\uFE0F'            # variation selectors
    '\U000E0000-\U000E007F'    # tag characters (subdivision flags)
    '\u200D\u20E3]')           # zero-width joiner, keycap


def no_emoji(text):
    if not text:
        return text or ''
    text = _EMOJI_RE.sub('', text)
    lines = (re.sub(r'[ \t]{2,}', ' ', line).strip() for line in text.split('\n'))
    return '\n'.join(lines).strip()


def strip_html(text):
    try:
        from html import unescape
    except ImportError:  # pragma: no cover
        unescape = lambda s: s  # noqa: E731
    text = _BR_RE.sub('\n', text)
    text = unescape(_TAG_RE.sub('', text))
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def query_of(url):
    """Parameters of a plugin:// URL, as the plugin parses them."""
    if not url.startswith('plugin://%s/' % ADDON_ID) or '?' not in url:
        return None
    return dict(parse_qsl(url.split('?', 1)[1], keep_blank_values=True))


def playable_assets(post):
    out = []
    for asset in post.get('assets') or []:
        kind = asset.get('__typename')
        if kind == 'PostGjirafaAsset':
            if asset.get('videoStreamUrl') or asset.get('audioStaticUrl') or asset.get('audioStreamUrl'):
                out.append(asset)
        elif kind in ('PostYoutubeAsset', 'PostGjirafaLivestreamAsset'):
            out.append(asset)
        elif kind == 'PostBunnyAsset' and asset.get('url'):
            out.append(asset)
    return out


def is_safe_stream(url):
    """Only plain https: no plugin://, smb:// or local paths, and no '|' (Kodi's
    separator for extra HTTP options)."""
    return url.lower().startswith('https://') and '|' not in url


def first_image(post):
    for asset in post.get('assets') or []:
        if asset.get('__typename') in ('PostImageAsset', 'PostPreviewImageAsset') and asset.get('url'):
            return asset['url']
    return None


def set_status(addon, name):
    """Show the login state as a read-only line in the settings."""
    value = L(30166) % name if name else L(30167)
    if addon.getSetting('account_status') != value:
        addon.setSetting('account_status', value)


def ask_2fa_code(attempt):
    """Ask for the 6-digit code from the authenticator app ('' = cancelled)."""
    heading = L(30191) if attempt == 0 else L(30193)
    return xbmcgui.Dialog().input(heading, type=xbmcgui.INPUT_NUMERIC)


def auth_message(error):
    """Readable text for Firebase error codes."""
    text = str(error)
    known = {'INVALID_LOGIN_CREDENTIALS': 30194, 'INVALID_PASSWORD': 30194,
             'EMAIL_NOT_FOUND': 30194, 'INVALID_VERIFICATION_CODE': 30195,
             'TOO_MANY_ATTEMPTS_TRY_LATER': 30196}
    for code, string_id in known.items():
        if text.startswith(code):
            return L(string_id)
    return text


def format_time(seconds):
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return '%d:%02d:%02d' % (h, m, s) if h else '%d:%02d' % (m, s)


OVERLAY_UNWATCHED, OVERLAY_WATCHED = 4, 5  # CGUIListItem::GUIIconOverlay


def set_progress(li, resume=None, playcount=None):
    """Resume point (seconds, total) and watched flag for the skin.

    Skins draw the tick from ListItem.Overlay, not from the play count. Kodi's video
    window derives the overlay from the play count itself, other windows (e.g. a
    listing opened from Music) don't - so set it explicitly. 'overlay' is not one
    of the deprecated setInfo keys.
    """
    if KODI_MAJOR >= 20:
        tag = li.getVideoInfoTag()
        if resume:
            tag.setResumePoint(resume[0], resume[1])
        if playcount is not None:
            tag.setPlaycount(playcount)
            li.setInfo('video', {'overlay': OVERLAY_WATCHED if playcount else OVERLAY_UNWATCHED})
        return
    if resume:
        li.setProperty('ResumeTime', str(resume[0]))
        li.setProperty('TotalTime', str(resume[1]))
    if playcount is not None:
        li.setInfo('video', {'playcount': playcount,
                             'overlay': OVERLAY_WATCHED if playcount else OVERLAY_UNWATCHED})


def has_inputstream_adaptive():
    return xbmc.getCondVisibility('System.HasAddon(inputstream.adaptive)')


def set_video_info(li, info):
    """Set metadata via InfoTagVideo (Kodi 20+) or setInfo (Kodi 19)."""
    if KODI_MAJOR >= 20:
        tag = li.getVideoInfoTag()
        tag.setMediaType('video')
        if info.get('title'):
            tag.setTitle(info['title'])
        if info.get('plot'):
            tag.setPlot(info['plot'])
        if info.get('duration'):
            tag.setDuration(info['duration'])
        if info.get('date'):
            tag.setPremiered(info['date'])
            tag.setFirstAired(info['date'])
            try:
                tag.setYear(int(info['date'][:4]))
            except ValueError:
                pass
        if info.get('studio'):
            tag.setStudios([info['studio']])
        return
    labels = {'mediatype': 'video'}
    for key in ('title', 'plot', 'duration', 'studio'):
        if info.get(key):
            labels[key] = info[key]
    if info.get('date'):
        labels['premiered'] = labels['aired'] = info['date']
        labels['year'] = int(info['date'][:4])
    li.setInfo('video', labels)


def run(argv):
    Plugin(argv).run()
