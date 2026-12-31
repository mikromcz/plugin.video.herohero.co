# -*- coding: utf-8 -*-
"""Herohero API client (Firebase login + GraphQL), independent of Kodi.

The website is a single-page app that talks to a GraphQL API, so instead of
parsing rendered HTML we call the same endpoints the site uses:

  1. Firebase  accounts:signInWithPassword   e-mail + password -> idToken
  2. POST /auth/v1/firebase/verify           idToken -> session cookies
  3. POST /auth/v1/oauth/refresh             renews the session cookies
  4. POST /graphql/                          all content queries
"""
import base64
import json
import os
import random
import string
import time

try:
    from http.cookiejar import LWPCookieJar
except ImportError:  # pragma: no cover - Python 2 is not supported by Kodi 19+
    from cookielib import LWPCookieJar

import requests

FIREBASE_KEY = 'AIzaSyAyRuph71fyUAixh43yQ92ThJ3Bpq1t81A'
FIREBASE_SIGNIN = ('https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key='
                   + FIREBASE_KEY)
FIREBASE_MFA_FINALIZE = ('https://identitytoolkit.googleapis.com/v2/accounts/mfaSignIn:finalize?key='
                         + FIREBASE_KEY)
MFA_REQUIRED = 'MFA_REQUIRED'
MFA_ATTEMPTS = 3
MFA_CANCEL_QUIET = 600  # after "cancel" don't ask for a code again (except on explicit login)
LOCK_STALE = 30         # seconds after which a refresh lock is considered abandoned
ACCESS_TTL = 300        # renew the session at least this often (the web assumes ~400 s)
API_BASE = 'https://svc-prod.herohero.co'
GRAPHQL_URL = API_BASE + '/graphql/'
VERIFY_URL = API_BASE + '/auth/v1/firebase/verify'
REFRESH_URL = API_BASE + '/auth/v1/oauth/refresh'
LOGOUT_URL = API_BASE + '/auth/v1/oauth/logout'
WEB_BASE = 'https://herohero.co'

LOGIN_RETRY_AFTER = 300  # seconds to wait before retrying a failed login
USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
TIMEOUT = 30

# --------------------------------------------------------------------------
# GraphQL documents (trimmed versions of the website's queries)
# --------------------------------------------------------------------------

_USER_FIELDS = '''
fragment KUser on User {
  id name path bio verified hasCountsHidden lastPostAt isFollowing
  image { url }
  coverImage { url }
  counts { posts followers }
}
'''

_POST_FIELDS = '''
fragment KPost on Post {
  __typename
  id
  ... on CompleteContentPost {
    title text publishedAt isAgeRestricted
    savedPostInfo { savedAt }
    user { id name path isFollowing image { url } coverImage { url } }
    assets {
      __typename
      ... on PostImageAsset { url }
      ... on PostGjirafaAsset {
        gjirafaId duration hasVideo width height status timestamp
        thumbnailUrl previewStaticUrl
        videoStreamUrl audioStreamUrl audioStaticUrl
      }
      ... on PostGjirafaLivestreamAsset { gjirafaId thumbnailUrl }
      ... on PostYoutubeAsset { id thumbnailUrl }
      ... on PostBunnyAsset { url }
      ... on PostDocumentAsset { name url }
    }
  }
  ... on PreviewContentPost {
    title text publishedAt
    savedPostInfo { savedAt }
    user { id name path isFollowing image { url } coverImage { url } }
    assets {
      __typename
      ... on PostPreviewImageAsset { url }
      ... on PostPreviewGjirafaAsset {
        duration width height thumbnailUrl previewStaticUrl
        previewGjirafaAssetType: type
      }
      ... on PostPreviewGjirafaLiveAsset { thumbnailUrl }
      ... on PostPreviewYoutubeAsset { thumbnailUrl }
      ... on PostPreviewDocumentAsset { name }
    }
  }
  ... on LimitedContentPost {
    publishedAt
    savedPostInfo { savedAt }
    user { id name path isFollowing image { url } coverImage { url } }
  }
}
'''

_PAGE = 'pageInfo { hasNextPage endCursor }'

Q_VIEWER = 'query KViewer { viewer { id name path } }'

Q_POSTS = '''
query KPosts($first: Int, $after: String, $filter: PostFilter, $sort: PostSort) {
  posts(first: $first, after: $after, filter: $filter, sort: $sort) {
    %s
    nodes { ...KPost }
  }
}
''' % _PAGE + _POST_FIELDS

Q_FEATURED_POSTS = '''
query KFeaturedPosts($first: Int, $after: String, $filter: FeaturedPostsFilter, $sort: PostSort) {
  featuredPosts(first: $first, after: $after, filter: $filter, sort: $sort) {
    %s
    nodes { ...KPost }
  }
}
''' % _PAGE + _POST_FIELDS

Q_SAVED_POSTS = '''
query KSavedPosts($first: Int, $after: String) {
  savedPosts(first: $first, after: $after) {
    %s
    nodes { post { ...KPost } }
  }
}
''' % _PAGE + _POST_FIELDS

Q_POST = '''
query KPost($id: ID!) { post(id: $id) { ...KPost } }
''' + _POST_FIELDS

Q_USER = '''
query KUserDetail($id: ID!) { user(id: $id) { ...KUser } }
''' + _USER_FIELDS

Q_USERS = '''
query KUsers($first: Int, $after: String, $filter: UserFilter, $sort: UserSort) {
  users(first: $first, after: $after, filter: $filter, sort: $sort) {
    %s
    nodes { ...KUser }
  }
}
''' % _PAGE + _USER_FIELDS

Q_SEARCH_USERS = '''
query KSearchUsers($query: String!, $first: Int!) {
  searchUsers(query: $query, first: $first) { nodes { ...KUser } }
}
''' + _USER_FIELDS

Q_FOLLOWING = '''
query KFollowing($userId: ID!, $first: Int!, $after: String) {
  following(userId: $userId, first: $first, after: $after, sortDirection: DESC, filter: {}) {
    %s
    nodes { creator { ...KUser } }
  }
}
''' % _PAGE + _USER_FIELDS

Q_SUBSCRIPTIONS = '''
query KSubscriptions($userId: ID!, $first: Int!, $after: String) {
  subscriptions(userId: $userId, first: $first, after: $after,
                filter: {expired: false}, orderBy: CREATOR_LAST_ACTIVITY) {
    %s
    nodes { creator { ...KUser } }
  }
}
''' % _PAGE + _USER_FIELDS

Q_CATEGORIES = 'query KCategories { creatorCategories { id position } }'

M_FOLLOW = 'mutation KFollow($creatorId: ID!) { creatorFollow(creatorId: $creatorId) { success } }'
M_UNFOLLOW = 'mutation KUnfollow($creatorId: ID!) { creatorUnfollow(creatorId: $creatorId) { success } }'
M_SAVE = ('mutation KSave($postId: ID!) '
          '{ postAddToLibrary(postId: $postId) { savedPost { savedAt } } }')
M_PROGRESS = ('mutation KProgress($assetId: ID!, $timestamp: Float, $postId: ID) '
              '{ assetTimestampUpdate(assetId: $assetId, timestamp: $timestamp, postId: $postId) '
              '{ success } }')
M_UNSAVE = 'mutation KUnsave($postId: ID!) { postRemoveFromLibrary(postId: $postId) { success } }'


# --------------------------------------------------------------------------

class HeroheroError(Exception):
    pass


class AuthError(HeroheroError):
    """Login failed or the session can't be (re)established."""


class LoginRequired(HeroheroError):
    """The request needs a logged-in user but no credentials are set."""


class TwoFactorRequired(AuthError):
    """The account has two-factor authentication and no code could be asked for."""


def _jwt_exp(token):
    """Return the `exp` claim of a JWT without verifying it, or None."""
    try:
        payload = token.split('.')[1]
        payload += '=' * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload.encode('ascii')))['exp'])
    except Exception:  # noqa: BLE001 - any malformed token just means "unknown"
        return None


def _device_id():
    alphabet = string.ascii_letters + string.digits + '_-'
    return ''.join(random.choice(alphabet) for _ in range(21))


class HeroheroClient(object):
    def __init__(self, profile_dir, email='', password='', cache=None, log=None,
                 code_provider=None):
        """code_provider() -> str: asks the user for a 2FA code ('' = cancelled).
        Without it (background service) logins needing a code fail with TwoFactorRequired."""
        self.email = (email or '').strip()
        self.password = password or ''
        self.cache = cache
        self.code_provider = code_provider
        self._log = log or (lambda msg: None)
        if not os.path.isdir(profile_dir):
            os.makedirs(profile_dir)
        self._state_path = os.path.join(profile_dir, 'session.json')
        self._lock_path = os.path.join(profile_dir, 'session.lock')
        self._cookie_path = os.path.join(profile_dir, 'cookies.lwp')
        self._mfa_cancelled = False
        self._state = self._load_state()

        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': USER_AGENT,
            'Origin': WEB_BASE,
            'Referer': WEB_BASE + '/',
            'Accept': 'application/json',
            'X-Device-Id': self._state.setdefault('device_id', _device_id()),
        })
        self.session.cookies = LWPCookieJar(self._cookie_path)
        self._load_cookies()

        # Credentials changed since the session was created -> start over.
        if self._state.get('account') and self._state.get('account') != self._account_key():
            self._log('Credentials changed, dropping old session')
            self._drop_session()

    # ------------------------------------------------------------------ state
    def _load_cookies(self):
        self.session.cookies.clear()
        try:
            self.session.cookies.load(ignore_discard=True, ignore_expires=True)
        except (IOError, OSError, ValueError):
            pass

    def _reload(self):
        """Pick up a session another Kodi process (plugin / service) has just renewed."""
        state = self._load_state()
        if state.get('account') == self._account_key():
            self._state = state
            self._load_cookies()

    def _lock(self, timeout=15):
        """Inter-process lock around refresh/login, so two processes never use the
        same refresh token at once (the loser would need a new login + 2FA code)."""
        deadline = time.time() + timeout
        while True:
            try:
                fd = os.open(self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return True
            except OSError:
                try:
                    if time.time() - os.path.getmtime(self._lock_path) > LOCK_STALE:
                        os.remove(self._lock_path)
                        continue
                except OSError:
                    pass  # just released, or the profile isn't writable: wait, then give up
                if time.time() > deadline:
                    return False
                time.sleep(0.2)

    def _unlock(self):
        try:
            os.remove(self._lock_path)
        except OSError:
            pass

    def _load_state(self):
        try:
            with open(self._state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (IOError, OSError, ValueError):
            return {}

    def _save_state(self):
        with open(self._state_path, 'w', encoding='utf-8') as f:
            json.dump(self._state, f)
        try:
            self.session.cookies.save(ignore_discard=True, ignore_expires=True)
        except (IOError, OSError):
            pass

    def _account_key(self):
        import hashlib
        raw = (self.email.lower() + '\n' + self.password).encode('utf-8')
        return hashlib.sha256(raw).hexdigest() if self.email else ''

    def _drop_session(self, logout=False):
        # login_failed / mfa_cancelled contain a hash of the credentials: gone after logout.
        keep = ('device_id',) if logout else ('device_id', 'login_failed', 'mfa_cancelled')
        self._state = {k: v for k, v in self._state.items() if k in keep}
        self._state.setdefault('device_id', _device_id())
        self.session.cookies.clear()
        self.session.headers.pop('Authorization', None)
        self._save_state()

    @property
    def has_credentials(self):
        return bool(self.email and self.password)

    @property
    def logged_in(self):
        return bool(self._state.get('user_id'))

    @property
    def user_id(self):
        return self._state.get('user_id')

    @property
    def user_name(self):
        return self._state.get('user_name')

    def cache_scope(self):
        """Cache namespace: logged-in users see different content than guests."""
        return self._state.get('user_id') or 'anonymous'

    # ------------------------------------------------------------------- auth
    def login(self, force=False, interactive=False):
        """Log in.

        force       -- user clicked "Log in": skip back-off, always ask for a 2FA code
        interactive -- a 2FA code may be asked for (via code_provider)
        """
        if not self.has_credentials:
            raise LoginRequired('No e-mail / password set')
        interactive = (interactive or force) and self.code_provider is not None
        account = self._account_key()
        if interactive and not force:
            # The user cancelled the code prompt recently: don't pester them again.
            cancelled = self._state.get('mfa_cancelled') or {}
            if self._mfa_cancelled or (cancelled.get('account') == account and
                                       time.time() - cancelled.get('at', 0) < MFA_CANCEL_QUIET):
                interactive = False
        # Don't hammer Firebase (it rate-limits) after a recent failure with the same credentials.
        failed = self._state.get('login_failed') or {}
        if (not force and failed.get('account') == account
                and time.time() - failed.get('at', 0) < LOGIN_RETRY_AFTER):
            if failed.get('error') != MFA_REQUIRED:
                raise AuthError(failed.get('error', 'login failed'))
            if not interactive:
                raise TwoFactorRequired(MFA_REQUIRED)
        try:
            self._login(interactive)
        except TwoFactorRequired:
            # Not a failure: remember it so background calls don't retry the password
            # sign-in over and over; interactive calls will ask for the code.
            self._state['login_failed'] = {'account': account, 'at': time.time(),
                                           'error': MFA_REQUIRED}
            self._save_state()
            raise
        except AuthError as e:
            self._state['login_failed'] = {'account': account, 'at': time.time(),
                                           'error': str(e)}
            self._save_state()
            raise

    def _login(self, interactive):
        self._log('Logging in')
        self._drop_session()

        r = requests.post(FIREBASE_SIGNIN, timeout=TIMEOUT, json={
            'returnSecureToken': True,
            'email': self.email,
            'password': self.password,
            'clientType': 'CLIENT_TYPE_WEB',
        }, headers={'User-Agent': USER_AGENT, 'Origin': WEB_BASE, 'Referer': WEB_BASE + '/'})
        data = self._json(r)
        if r.status_code == 200 and data.get('mfaPendingCredential'):
            data = self._second_factor(data, interactive)
        if r.status_code != 200 or 'idToken' not in data:
            code = (data.get('error') or {}).get('message', 'HTTP %d' % r.status_code)
            raise AuthError(code)

        r = self.session.post(VERIFY_URL, json={'token': data['idToken']}, timeout=TIMEOUT)
        verify = self._json(r)
        if r.status_code != 200 or not verify.get('userId'):
            raise AuthError('verify failed: HTTP %d' % r.status_code)

        self._state.pop('login_failed', None)
        self._state.update({
            'account': self._account_key(),
            'user_id': verify['userId'],
            'user_name': data.get('displayName') or '',
        })
        self._apply_tokens(verify)
        self._save_state()
        self._log('Logged in as user %s' % verify['userId'])

    def _second_factor(self, data, interactive):
        """Finish a sign-in that needs a code from an authenticator app (TOTP)."""
        factors = data.get('mfaInfo') or []
        factor = next((f for f in factors if 'totpInfo' in f), None)
        if factor is None:
            raise AuthError('Unsupported second factor (only authenticator apps are supported)')
        if not interactive:
            raise TwoFactorRequired(MFA_REQUIRED)
        for attempt in range(MFA_ATTEMPTS):
            code = (self.code_provider(attempt) or '').strip().replace(' ', '')
            if not code:
                self._mfa_cancelled = True
                self._state['mfa_cancelled'] = {'account': self._account_key(),
                                                'at': time.time()}
                self._save_state()
                raise TwoFactorRequired('cancelled')
            r = requests.post(FIREBASE_MFA_FINALIZE, timeout=TIMEOUT, json={
                'mfaPendingCredential': data['mfaPendingCredential'],
                'mfaEnrollmentId': factor['mfaEnrollmentId'],
                'totpVerificationInfo': {'verificationCode': code},
            }, headers={'User-Agent': USER_AGENT, 'Origin': WEB_BASE, 'Referer': WEB_BASE + '/'})
            result = self._json(r)
            if r.status_code == 200 and result.get('idToken'):
                self._state.pop('mfa_cancelled', None)
                result.setdefault('displayName', data.get('displayName'))
                return result
            message = (result.get('error') or {}).get('message', 'HTTP %d' % r.status_code)
            self._log('2FA code rejected: %s' % message)
            if 'CODE' not in message.upper():
                raise AuthError(message)  # e.g. pending credential expired
        raise AuthError('INVALID_VERIFICATION_CODE')

    def _apply_tokens(self, body):
        """Remember when the access token expires.

        The website keeps the session in HttpOnly cookies set by the server.
        If (unexpectedly) no cookie comes back, fall back to a Bearer header
        with the access token from the response body.
        """
        access = body.get('accessToken') if isinstance(body, dict) else None
        exp = _jwt_exp(access) if access else None
        if exp is None:
            # Only an access-token cookie tells when the session expires - a refresh
            # token cookie lives for weeks and would stop us from ever renewing.
            for cookie in self.session.cookies:
                if 'access' in (cookie.name or '').lower():
                    exp = _jwt_exp(cookie.value or '')
                    if exp:
                        break
        # The server quietly treats an expired session as a guest (locked posts,
        # no error), so never trust it for longer than the website does.
        limit = int(time.time()) + ACCESS_TTL
        self._state['access_exp'] = min(exp, limit) if exp else limit
        has_cookie = any('herohero' in (c.domain or '') for c in self.session.cookies)
        if access and not has_cookie:
            self._log('No session cookie received, using Bearer token')
            self._state['bearer'] = access
        elif has_cookie:
            self._state.pop('bearer', None)
        bearer = self._state.get('bearer')
        if bearer:
            self.session.headers['Authorization'] = 'Bearer ' + bearer

    def refresh(self):
        self._log('Refreshing session')
        try:
            r = self.session.post(REFRESH_URL, timeout=TIMEOUT)
        except requests.RequestException:
            return False
        if r.status_code not in (200, 204):
            return False
        self._apply_tokens(self._json(r))
        self._save_state()
        return True

    def _expired(self):
        soon = time.time() + 60
        if self._state.get('access_exp', 0) < soon:
            return True
        # A session cookie (JWT) that is about to expire would no longer be sent.
        for cookie in self.session.cookies:
            if (cookie.expires and cookie.expires < soon and 'herohero' in (cookie.domain or '')
                    and (cookie.value or '').startswith('eyJ')):
                return True
        return False

    def ensure_session(self, interactive=False):
        """Make sure an authenticated session exists when credentials are set.

        interactive -- allowed to ask the user for a 2FA code if a new login is needed
        """
        if not self.has_credentials:
            if self.logged_in:
                self._drop_session()
            return
        if self.logged_in and not self._expired():
            if self._state.get('bearer'):
                self.session.headers['Authorization'] = 'Bearer ' + self._state['bearer']
            return
        locked = self._lock()
        try:
            self._reload()  # maybe another process renewed it while we waited
            if self._state.get('bearer'):
                self.session.headers['Authorization'] = 'Bearer ' + self._state['bearer']
            if not self.logged_in:
                self.login(interactive=interactive)
            elif self._expired() and not self.refresh():
                self.login(interactive=interactive)
        finally:
            if locked:
                self._unlock()

    def logout(self):
        """Log out on the server and forget the session.

        Returns False if the server didn't confirm it; the local session is dropped anyway.
        """
        locked = self._lock()
        try:
            self._reload()
            confirmed = True
            if self.logged_in:
                # Not ensure_session(): that could log in again just to log out.
                if self._expired():
                    self.refresh()
                if self._state.get('bearer'):
                    self.session.headers['Authorization'] = 'Bearer ' + self._state['bearer']
                try:
                    r = self.session.post(LOGOUT_URL, timeout=10)
                    confirmed = r.status_code < 400
                    if not confirmed:
                        self._log('Logout failed: HTTP %d' % r.status_code)
                except requests.RequestException as e:
                    self._log('Logout failed: %s' % e.__class__.__name__)
                    confirmed = False
            self._drop_session(logout=True)
            return confirmed
        finally:
            if locked:
                self._unlock()

    # ---------------------------------------------------------------- graphql
    @staticmethod
    def _json(response):
        try:
            return response.json()
        except ValueError:
            return {}

    @staticmethod
    def _is_auth_error(status, body):
        if status in (401, 403):
            return True
        for err in body.get('errors') or []:
            ext = err.get('extensions') or {}
            if ext.get('code') in ('UNAUTHORIZED', 'UNAUTHENTICATED', 'FORBIDDEN'):
                return True
            if (ext.get('response') or {}).get('status') in (401, 403):
                return True
        return False

    def query(self, document, variables=None, ttl=0, auth=False):
        """Run a GraphQL query.

        ttl  -- seconds to cache the result (0 = no cache)
        auth -- the query only makes sense for a logged-in user
        """
        variables = variables or {}
        if auth and not self.has_credentials:
            raise LoginRequired('Login required')
        try:
            self.ensure_session(interactive=auth)
        except AuthError:
            if auth:
                raise
            # Public content still works without a session.
            self._log('Login failed, continuing anonymously')

        key = None
        if ttl and self.cache:
            key = self.cache.make_key(self.cache_scope(), document, variables)
            cached = self.cache.get(key)
            if cached is not None:
                return cached

        payload = {'query': document, 'variables': variables}
        for attempt in (1, 2):
            r = self.session.post(GRAPHQL_URL, json=payload, timeout=TIMEOUT, headers={
                'Content-Type': 'application/json',
                'x-graphql-client-name': 'graphql-request',
                'x-graphql-client-version': '6.1.0',
            })
            body = self._json(r)
            if attempt == 1 and self.has_credentials and self._is_auth_error(r.status_code, body):
                if not self.refresh():
                    try:
                        self.login(interactive=auth)
                    except AuthError:
                        if auth:
                            raise
                        break
                continue
            break

        if r.status_code >= 500 or (r.status_code >= 400 and not body):
            raise HeroheroError('HTTP %d' % r.status_code)
        if body.get('errors') and not body.get('data'):
            if self._is_auth_error(r.status_code, body):
                raise (AuthError if self.has_credentials else LoginRequired)(
                    body['errors'][0].get('message', 'Unauthorized'))
            raise HeroheroError(body['errors'][0].get('message', 'GraphQL error'))

        data = body.get('data') or {}
        if key:
            self.cache.set(key, data, ttl)
        return data

    # ------------------------------------------------------------ high level
    # Every list method returns (items, next_cursor_or_None).

    @staticmethod
    def _page(conn):
        conn = conn or {}
        info = conn.get('pageInfo') or {}
        cursor = info.get('endCursor') if info.get('hasNextPage') else None
        return conn.get('nodes') or [], cursor

    def viewer(self):
        return self.query(Q_VIEWER, auth=True).get('viewer')

    def posts(self, flt=None, sort=None, first=20, after=None, ttl=0, auth=False):
        data = self.query(Q_POSTS, {'first': first, 'after': after, 'filter': flt, 'sort': sort},
                          ttl=ttl, auth=auth)
        return self._page(data.get('posts'))

    def feed(self, first=20, after=None, ttl=0):
        flt = {'sources': ['SUBSCRIBED_CREATORS', 'FOLLOWED_CREATORS']}
        if self.user_id:
            flt['excludedCreatorIds'] = [self.user_id]
        return self.posts(flt, {'by': 'PUBLISHED_AT', 'order': 'DESC'}, first, after, ttl, auth=True)

    def in_progress(self, first=20, after=None, ttl=0):
        return self.posts({'type': 'IN_PROGRESS'}, {'by': 'WATCHED_AT', 'order': 'DESC'},
                          first, after, ttl, auth=True)

    def watch_history(self, first=20, after=None, ttl=0):
        return self.posts({'watchStatus': 'WATCHED'}, {'by': 'WATCHED_AT', 'order': 'DESC'},
                          first, after, ttl, auth=True)

    def creator_posts(self, creator_id, sort='latest', first=20, after=None, ttl=0):
        sorts = {
            'latest': {'by': 'PUBLISHED_AT', 'order': 'DESC'},
            'oldest': {'by': 'PUBLISHED_AT', 'order': 'ASC'},
            'popular': {'by': 'VIEWS', 'order': 'DESC'},
        }
        return self.posts({'creatorId': creator_id}, sorts.get(sort, sorts['latest']),
                          first, after, ttl)

    def search_posts(self, term, first=20, after=None, ttl=0):
        return self.posts({'term': term}, {'by': 'TERM_RELEVANCE', 'order': 'DESC'},
                          first, after, ttl)

    def featured_posts(self, locale=None, sort=None, first=20, after=None, ttl=0):
        flt = {'localization': locale} if locale else None
        data = self.query(Q_FEATURED_POSTS, {'first': first, 'after': after,
                                             'filter': flt, 'sort': sort}, ttl=ttl)
        return self._page(data.get('featuredPosts'))

    def saved_posts(self, first=20, after=None, ttl=0):
        data = self.query(Q_SAVED_POSTS, {'first': first, 'after': after}, ttl=ttl, auth=True)
        nodes, cursor = self._page(data.get('savedPosts'))
        return [n['post'] for n in nodes if n.get('post')], cursor

    def post(self, post_id, ttl=0):
        return self.query(Q_POST, {'id': post_id}, ttl=ttl).get('post')

    def user(self, id_or_path, ttl=0):
        return self.query(Q_USER, {'id': id_or_path}, ttl=ttl).get('user')

    def users(self, flt=None, sort=None, first=20, after=None, ttl=0):
        data = self.query(Q_USERS, {'first': first, 'after': after, 'filter': flt, 'sort': sort},
                          ttl=ttl)
        return self._page(data.get('users'))

    def search_users(self, term, first=30, ttl=0):
        data = self.query(Q_SEARCH_USERS, {'query': term, 'first': first}, ttl=ttl)
        return (data.get('searchUsers') or {}).get('nodes') or [], None

    def following(self, first=20, after=None, ttl=0):
        self.ensure_session(interactive=True)
        data = self.query(Q_FOLLOWING, {'userId': self.user_id, 'first': first, 'after': after},
                          ttl=ttl, auth=True)
        nodes, cursor = self._page(data.get('following'))
        return [n['creator'] for n in nodes if n.get('creator')], cursor

    def subscriptions(self, first=20, after=None, ttl=0):
        self.ensure_session(interactive=True)
        data = self.query(Q_SUBSCRIPTIONS, {'userId': self.user_id, 'first': first,
                                            'after': after}, ttl=ttl, auth=True)
        nodes, cursor = self._page(data.get('subscriptions'))
        return [n['creator'] for n in nodes if n.get('creator')], cursor

    def categories(self, ttl=0):
        cats = self.query(Q_CATEGORIES, ttl=ttl).get('creatorCategories') or []
        return sorted(cats, key=lambda c: c.get('position', 0))

    # -------------------------------------------------------------- actions
    def follow(self, creator_id):
        data = self.query(M_FOLLOW, {'creatorId': creator_id}, auth=True)
        return bool((data.get('creatorFollow') or {}).get('success'))

    def unfollow(self, creator_id):
        data = self.query(M_UNFOLLOW, {'creatorId': creator_id}, auth=True)
        return bool((data.get('creatorUnfollow') or {}).get('success'))

    def save_post(self, post_id):
        data = self.query(M_SAVE, {'postId': post_id}, auth=True)
        return bool((data.get('postAddToLibrary') or {}).get('savedPost'))

    def unsave_post(self, post_id):
        data = self.query(M_UNSAVE, {'postId': post_id}, auth=True)
        return bool((data.get('postRemoveFromLibrary') or {}).get('success'))

    def update_progress(self, asset_id, seconds, post_id):
        """Report the playback position (seconds) of a video, like the web player does.

        asset_id is the asset's gjirafaId; seconds == duration marks it as watched.
        """
        data = self.query(M_PROGRESS, {'assetId': asset_id, 'timestamp': float(seconds),
                                       'postId': post_id}, auth=True)
        return bool((data.get('assetTimestampUpdate') or {}).get('success'))
