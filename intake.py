"""Venue intake: the partner form at anuspirits.com/partner posts here.

A restaurant, bar, hotel or caterer tells us who they are, who to talk to,
which of our products they want to hear about and what they want from a
beverage partner. The entry is committed to `customer_intake` first. Only
then, in a background thread with its own connection, is it matched against
the AGCO licence list and the tracker's HORECA accounts and emailed to
sales@anuspirits.com. The visitor never waits on email, and a failed email
never loses an entry: `email_status` records what happened
(pending, retrying, sent, failed: <reason>, not_configured, held), and a
scheduler job sends again what did not go out (retry_unsent_emails).

Past the daily ceiling (INTAKE_DAILY_CAP, 200) an entry is still stored, as
status 'held' with no email, so a flood can never cost a real venue its entry.
Only the hard stop (INTAKE_HARD_CAP, 2000 in 24 hours) refuses, to protect
storage. A retried send of the very same entry within 15 minutes answers with
the first reference and stores nothing new.

Public:  POST /api/public/intake   CORS: anuspirits.com, www.anuspirits.com,
                                    http://localhost:<port>, http://127.0.0.1:<port>
Readers: GET  /api/intake           ?limit=N (max 500), ?format=csv
         The admin token or the owner passcode only: venue contact details
         are not shown to a rep session.

No IP address is stored or logged. The limits live in memory only, in books
of at most 10,000 keys, and each form counts twice: the visitor's own address
and, far wider, the address that connects to us (see client_keys).
Nothing here deletes or overwrites an entry; managers read, sales follows up.

app.py calls register(app, ...) once and passes every dependency in, so this
module never imports app (app.py runs as __main__ locally and as `app` under
gunicorn).
"""
import csv
import html
import io
import ipaddress
import json
import math
import os
import re
import secrets
import hashlib
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

# -- Choice lists (the page sends keys; labels are for the email and CSV) ---
VENUE_TYPES = {
    'restaurant': 'Restaurant', 'bar': 'Bar', 'hotel': 'Hotel',
    'banquet': 'Banquet hall', 'caterer': 'Caterer', 'other': 'Other',
}
ROLES = {
    'owner': 'Owner', 'gm': 'General manager', 'bar_manager': 'Bar manager',
    'chef': 'Chef', 'buyer': 'Buyer', 'other': 'Other',
}
PREFERS = {'call': 'Call', 'text': 'Text', 'whatsapp': 'WhatsApp', 'email': 'Email'}
BEST_TIMES = {'morning': 'Morning', 'afternoon': 'Afternoon', 'evening': 'Evening', 'any': 'Any time'}

# key: (label, LCBO number, note)
PRODUCTS = {
    'fratelli_sauvignon': ('Fratelli Sauvignon Blanc', '46286', ''),
    'fratelli_chenin': ('Fratelli Chenin Blanc', '46285', ''),
    'fratelli_cabernet': ('Fratelli Cabernet Sauvignon', '46287', ''),
    'fratelli_shiraz': ('Fratelli Classic Shiraz', '46282', ''),
    'goenchi_cashew': ('Goenchi Cashew Feni', '46340', ''),
    'goenchi_coconut': ('Goenchi Coconut Feni', '46343', ''),
    'rutland_square': ('Rutland Square Chai Spiced Gin', '49902', ''),
    'bone_idyll': ('Bone Idyll London Dry Gin', '51603', 'arriving'),
    'rock_paper_rum': ('Rock Paper Rum Indian Spiced Rum', '45378', ''),
    'duppy_share_white': ('Duppy Share White Rum', '51781', 'arriving'),
    'gianchand': ('GianChand Indian Single Malt Whisky', '47777', ''),
    'gran_diamante_reposado': ('Gran Diamante Reposado Tequila', '466473', 'through LCBO Specialty Services'),
}

GOALS_BUSINESS = {
    'grow_drink_sales': 'Grow bar revenue with better serves',
    'table_value': 'Higher value per table from premium serves and pairings',
    'pour_cost': 'Better pour cost and margin',
    'new_guests': 'Bring in new guests',
    'quiet_nights': 'Fill quieter nights',
    'signature_cocktails': 'Build a signature cocktail list',
    'seasonal_features': 'A feature list that changes with the seasons',
    'menu_pairings': 'Pairings that suit our menu',
    'events': 'Events and private parties',
    'stand_out': 'Stand out with spirits guests have not tried',
    'memorable_experiences': 'Guest experiences people remember',
    'team_training': 'A team that knows every bottle',
}
GOALS_PARTNER = {
    'cocktail_menus': 'Cocktail menus',
    'feature_menus': 'Feature menus',
    'tasting_menus': 'Tasting menus and flights',
    'event_partnerships': 'Events and event partnerships',
    'guest_experiences': 'Guest experiences',
    'margin': 'Profit per serve',
    'staff_sessions': 'Staff product sessions',
    'serves': 'Serve specs for every bottle',
    'social': 'Social media support',
    'print': 'Print support',
    'responsible': 'Responsible service education',
    'lcbo_ordering': 'Simple LCBO ordering',
}

# The exact consent wording recorded with every entry. partner.html shows
# these same words beside the two unticked boxes, and
# tests/test_intake.py fails if the page and these constants drift apart.
# Any change to the wording needs a new CONSENT_VERSION.
CONSENT_VERSION = 'partner-2026-12-20'
CONSENT_AGE_TEXT = 'I confirm I am 19 or older.'
CONSENT_CONTACT_TEXT = ('I agree that Anu Spirits Limited may contact me by email, phone, text '
                        'or WhatsApp about this enquiry and about its products and services. '
                        'I can withdraw this consent at any time by writing to sales@anuspirits.com.')
CONSENT_TEXT = f'[{CONSENT_VERSION}] {CONSENT_AGE_TEXT} {CONSENT_CONTACT_TEXT}'

# Text limits, the same numbers as the page's maxlength values. Anything
# longer is refused with a 400 naming the field, never cut without a word.
CAPS = {
    'venue.name': 160, 'venue.address': 200, 'venue.city': 100, 'venue.cuisine': 120,
    'venue.licence_no': 40, 'contact.name': 120,
    'goals_business_note': 1000, 'goals_partner_note': 1500, 'notes': 2000,
}
TAG_CAP = 40  # rep and source tags from the QR link, as the page's clean() keeps them

# -- CORS for /api/public/* (independent of the CORS_ORIGINS env) -----------
_PUBLIC_EXACT = ('https://anuspirits.com', 'https://www.anuspirits.com')
_LOCAL_ORIGIN = re.compile(r'^http://(localhost|127\.0\.0\.1)(:\d{1,5})?$')
# Handed to flask_cors in app.py so its /api/public/* rule (longest pattern,
# so it is tried before /api/*) allows exactly the same origins.
PUBLIC_ORIGINS = list(_PUBLIC_EXACT) + [_LOCAL_ORIGIN]


def origin_allowed(origin):
    origin = (origin or '').strip().rstrip('/')
    return origin in _PUBLIC_EXACT or bool(_LOCAL_ORIGIN.match(origin))


# -- Limits -----------------------------------------------------------------
MAX_BODY = 32 * 1024
BOT_MIN_ELAPSED_MS = 3000
SALES_EMAIL = 'sales@anuspirits.com'
ACTIVE_LICENCE = ('Active', 'Deemed to Continue')
DUPLICATE_MINUTES = 15
EMAIL_MAX_TRIES = 6          # the first send plus up to five scheduled retries
EMAIL_RETRY_AFTER_MIN = 10   # an entry still 'pending' this long lost its send thread


def _env_int(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


# The setting and its default for: entries an hour, entries a day, tries an
# hour. A setting that is not a number counts as not set.
# The wide numbers look after honest visitors first, who share one of Vercel's
# addresses. 150 a day is less than the 200 emails a day (INTAKE_DAILY_CAP), so
# one caller cannot use up the emails and leave everybody else's entries held.
# 600 tries an hour take twenty people at their own limit, so a few who send
# nothing but broken forms cannot shut the form for the rest.
VISITOR_LIMITS = (('INTAKE_LIMIT_HOUR', 5), ('INTAKE_LIMIT_DAY', 20), ('INTAKE_ATTEMPTS_HOUR', 30))
WIDE_LIMITS = (('INTAKE_WIDE_LIMIT_HOUR', 60), ('INTAKE_WIDE_LIMIT_DAY', 150), ('INTAKE_WIDE_ATTEMPTS_HOUR', 600))
TOO_MANY = f'We have received several entries from this connection. Please try again later, or email {SALES_EMAIL}.'


class _Limiter:
    """Per client key, in memory only (one gunicorn worker on Render).
    `accepted` counts entries (_TwoLimits.take says which);
    `attempts` counts every POST so a script cannot hammer validation.
    `limits` is VISITOR_LIMITS or WIDE_LIMITS, read again at every request.

    Both books are bounded whatever a sender does: keys are cut to 64
    characters, each book holds at most MAX_KEYS keys (the least recently
    seen go first), an attempts list never grows past its limit plus one,
    and idle keys are dropped at most once a minute, oldest first."""

    MAX_KEYS = 10000
    KEY_LEN = 64
    PRUNE_EVERY = 60.0

    def __init__(self, limits=VISITOR_LIMITS):
        self.limits = limits
        self.lock = threading.Lock()
        self.accepted = OrderedDict()   # key -> deque of entry times, last 24 hours
        self.attempts = OrderedDict()   # key -> deque of POST times, last hour
        self._pruned_at = 0.0

    @classmethod
    def key(cls, ip):
        return (str(ip or '').strip() or 'unknown')[:cls.KEY_LEN]

    @staticmethod
    def _trim(dq, horizon):
        while dq and dq[0] < horizon:
            dq.popleft()

    def _book_entry(self, book, key):
        dq = book.get(key)
        if dq is None:
            dq = book[key] = deque()
            while len(book) > self.MAX_KEYS:
                book.popitem(last=False)
        else:
            book.move_to_end(key)
        return dq

    def _prune(self, now):
        if now - self._pruned_at < self.PRUNE_EVERY:
            return
        self._pruned_at = now
        for book, idle in ((self.attempts, 3600), (self.accepted, 86400)):
            # Least recently seen first: stop at the first key still in use.
            while book:
                dq = next(iter(book.values()))
                if dq and dq[-1] >= now - idle:
                    break
                book.popitem(last=False)

    def _full(self, k, now, tries=True):
        """Whether this key has used up one of its limits; tries=False looks at
        its entries only. The lock is held."""
        per_hour, per_day, attempts_hour = (_env_int(name, default) for name, default in self.limits)
        att, acc = self.attempts.get(k, ()), self.accepted.get(k, ())
        self._trim(att, now - 3600)
        self._trim(acc, now - 86400)
        return ((tries and len(att) >= attempts_hour) or len(acc) >= per_day
                or sum(1 for t in acc if t >= now - 3600) >= per_hour)

    def full(self, ip, tries=True):
        """The same question. Only looks: nothing is recorded."""
        with self.lock:
            return self._full(self.key(ip), time.time(), tries)

    def check(self, ip):
        """Records the attempt; returns an error message when over a limit."""
        now = time.time()
        k = self.key(ip)
        with self.lock:
            self._prune(now)
            full = self._full(k, now)
            att = self._book_entry(self.attempts, k)
            if len(att) <= _env_int(*self.limits[2]):
                att.append(now)
        return TOO_MANY if full else None

    def hit(self, ip):
        with self.lock:
            self._book_entry(self.accepted, self.key(ip)).append(time.time())

    def unhit(self, ip):
        """Takes this key's latest entry out of the count again."""
        with self.lock:
            acc = self.accepted.get(self.key(ip))
            if acc:
                acc.pop()

    def reset(self):
        with self.lock:
            self.accepted.clear()
            self.attempts.clear()
            self._pruned_at = 0.0


class _TwoLimits:
    """The limits of one form. `visitor` counts one person; `wide` counts the
    connection, which on the website is one of Vercel's and shared by many
    (see client_keys). Whichever is full first refuses, with the same message.

    Every call takes the request itself, so a form never holds an address and
    a crash report, which carries a function's variables, cannot show one."""

    def __init__(self):
        self.lock = threading.Lock()  # for take(): looking and counting in one go
        self.visitor = _Limiter(VISITOR_LIMITS)
        self.wide = _Limiter(WIDE_LIMITS)
        # Its lists are far longer, so it holds a tenth of the keys. That is
        # plenty: a connecting address cannot be invented.
        self.wide.MAX_KEYS = _Limiter.MAX_KEYS // 10

    def check(self, request, client_ip):
        """Records the attempt; returns an error message when over a limit.

        The order matters. Once the wide count is full, a caller who invents
        addresses adds no more of them to the visitor book. And a try that
        the visitor's own limit refuses stays out of the wide count, so one
        person hammering never shuts out the others on the same connection."""
        visitor, connection = client_keys(request, client_ip)
        if self.wide.full(connection):
            return TOO_MANY
        return self.visitor.check(visitor) or self.wide.check(connection)

    def take(self, request, client_ip, stored=True):
        """Counts an entry just before it is stored, so that many sent at the
        same moment cannot all slip past check(). Returns an error message
        when no place is left.

        The visitor's count takes every entry answered with a 201. The wide
        count takes only what is stored: a robot in the trap (stored=False)
        or a copy (give_back) must never use up the places of the others who
        come through the same connection."""
        visitor, connection = client_keys(request, client_ip)
        with self.lock:
            if self.visitor.full(visitor, tries=False) or (stored and self.wide.full(connection, tries=False)):
                return TOO_MANY
            self.visitor.hit(visitor)
            if stored:
                self.wide.hit(connection)
        return None

    def give_back(self, request, client_ip, copy=False):
        """The entry was not stored after all. A copy of an earlier entry was
        still answered with a 201, so the visitor's place stays used."""
        visitor, connection = client_keys(request, client_ip)
        self.wide.unhit(connection)
        if not copy:
            self.visitor.unhit(visitor)

    def reset(self):
        self.visitor.reset()
        self.wide.reset()


limiter = _TwoLimits()

# -- Cleaning and validation ------------------------------------------------
_CTRL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
# Half of an emoji (a lone UTF-16 surrogate, as JSON.stringify sends one) can
# never be stored, so it is dropped before anything else sees the text.
_SURROGATE = re.compile('[\ud800-\udfff]')
_EMAIL = re.compile(r"^[^@\s<>,;:\"()\[\]\\]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}$")
# A reply-to address handed to Resend: plain characters only, so an odd but
# valid address can never make the email to sales fail.
_PLAIN_EMAIL = re.compile(r"^[A-Za-z0-9._'+-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}$")
_REF_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
_OSM_TYPES = {'n': 'node', 'node': 'node', 'w': 'way', 'way': 'way', 'r': 'relation', 'relation': 'relation'}


def _s(value, cap=None, multiline=False):
    """A clean string: control characters and half emoji out, whitespace
    tidied, cut at `cap` when one is given."""
    if value is None or isinstance(value, bool):
        return ''
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return ''
    value = _SURROGATE.sub('', _CTRL.sub('', value))
    if multiline:
        value = value.replace('\r\n', '\n').replace('\r', '\n')
        lines = [' '.join(line.split()) for line in value.split('\n')]
        value = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines))
    else:
        value = ' '.join(value.split())
    value = value.strip()
    return value[:cap].strip() if cap is not None else value


def _text(value, path, errors, cap_key=None, multiline=False):
    """Free text the venue typed. Over the page's own limit is a 400 that
    names the field, never a silent cut."""
    cap = CAPS[cap_key or path]
    s = _s(value, None, multiline)
    if len(s) > cap:
        errors[path] = f'Please shorten this to {cap:,} characters or fewer.'
        return s[:cap].strip()
    return s


def _tag(value):
    """A rep or source tag from the QR link, kept exactly as the page's
    clean() keeps it: letters, digits, space and _ . @ + - up to 40."""
    return re.sub(r'[^A-Za-z0-9 _.@+-]', '', _s(value, 200))[:TAG_CAP].strip()


def phone_digits(value):
    """Digits and + only, the form used for matching and tel: links."""
    return re.sub(r'[^\d+]', '', value or '')


def _phone(value, cap=40):
    """Returns (display, error). OSM can list several numbers split by ';'."""
    s = _s(value, 80)
    if not s:
        return '', None
    s = re.split(r'[;,/]', s)[0].strip()
    main = re.split(r'(?i)\s*(?:ext\.?|x)\s*\d', s)[0]
    if re.search(r'[^\d+\-(). ]', main):
        return '', 'Check the phone number.'
    n = len(re.sub(r'\D', '', main))
    if n < 7 or n > 15:
        return '', 'Check the phone number.'
    return s[:cap], None


def _email(value):
    s = _s(value, 254)
    if not s:
        return '', None
    if not _EMAIL.match(s):
        return '', 'Check the email address.'
    return s, None


def _website(value):
    s = _s(value, 200)
    if not s:
        return '', None
    if not re.match(r'(?i)^https?://', s):
        s = 'https://' + s
    try:
        p = urlparse(s)
    except ValueError:
        return '', 'Check the website address.'
    host = p.hostname or ''
    if (p.scheme.lower() not in ('http', 'https') or '.' not in host
            or re.search(r'[\s<>"\'`\\]', s)):
        return '', 'Check the website address.'
    return s, None


def _instagram(value):
    s = _s(value, 120)
    if not s:
        return '', None
    m = re.search(r'(?i)instagram\.com/([A-Za-z0-9._]+)', s)
    handle = m.group(1) if m else s.lstrip('@').strip()
    if not re.fullmatch(r'[A-Za-z0-9._]{1,30}', handle):
        return '', 'Check the Instagram handle.'
    return handle, None


def _postal(value):
    p = re.sub(r'[^A-Za-z0-9]', '', _s(value, 20)).upper()[:10]
    if re.fullmatch(r'[A-Z]\d[A-Z]\d[A-Z]\d', p):
        return p[:3] + ' ' + p[3:]
    return p


def _coord(value, lo, hi):
    """Machine fields from the map: an odd value is dropped, never an error."""
    if value is None or value == '' or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if math.isnan(f) or math.isinf(f) or not lo <= f <= hi:
        return None
    return round(f, 7)


def _keys(value, allowed, path, errors):
    if value is None or value == '':
        return []
    if not isinstance(value, list):
        errors[path] = 'Pick from the list.'
        return []
    out = []
    for k in value:
        if not isinstance(k, str) or k not in allowed:
            errors[path] = ('One of these choices is not on our list. '
                            'Please refresh the page and pick again.')
            return []
        if k not in out:
            out.append(k)
    return out


def is_bot(payload):
    """Honeypot filled, or the form went in faster than a person can type."""
    hp = payload.get('hp')
    if hp not in (None, '', False):
        return 'honeypot'
    try:
        elapsed = float(payload.get('elapsed_ms'))
    except (TypeError, ValueError, OverflowError):
        return 'no_timing'
    if math.isnan(elapsed) or elapsed < BOT_MIN_ELAPSED_MS:
        return 'too_fast'
    return None


def validate(payload):
    """Returns (record, errors). `errors` maps a field path such as
    'venue.name' or 'contacts.0.email' to a plain message for the page."""
    errors = {}
    v = payload.get('venue')
    if not isinstance(v, dict):
        v = {}

    venue_type = _s(v.get('type'), 20).lower()
    if venue_type and venue_type not in VENUE_TYPES:
        errors['venue.type'] = 'Pick a venue type from the list.'
        venue_type = ''
    website, err = _website(v.get('website'))
    if err:
        errors['venue.website'] = err
    instagram, err = _instagram(v.get('instagram'))
    if err:
        errors['venue.instagram'] = err
    vphone, err = _phone(v.get('phone'))
    if err:
        errors['venue.phone'] = err
    osm_type = _OSM_TYPES.get(_s(v.get('osm_type'), 10).lower(), '')
    osm_id = _s(v.get('osm_id'), 24)
    osm_id = osm_id if re.fullmatch(r'\d{1,20}', osm_id) else ''

    venue = {
        'venue_name': _text(v.get('name'), 'venue.name', errors),
        'venue_type': venue_type,
        'address': _text(v.get('address'), 'venue.address', errors),
        'city': _text(v.get('city'), 'venue.city', errors),
        'postal': _postal(v.get('postal')),
        'province': _s(v.get('province'), 40),
        'lat': _coord(v.get('lat'), -90, 90),
        'lon': _coord(v.get('lon'), -180, 180),
        'osm_type': osm_type if osm_id else '',
        'osm_id': osm_id if osm_type else '',
        'phone': vphone,
        'website': website,
        'instagram': instagram,
        'licence_no': re.sub(r'[^A-Za-z0-9 -]', '', _text(v.get('licence_no'), 'venue.licence_no', errors)).strip(),
        'cuisine': _text(v.get('cuisine'), 'venue.cuisine', errors),
    }
    if not venue['venue_name']:
        errors['venue.name'] = 'Add the name of your venue.'
    if not venue['city'] and not venue['address']:
        errors['venue.city'] = 'Add your city or street address.'

    raw_contacts = payload.get('contacts')
    if not isinstance(raw_contacts, list) or not raw_contacts:
        raw_contacts = [{}]
    if len(raw_contacts) > 3:
        errors['contacts'] = 'Up to three contacts, please.'
        raw_contacts = raw_contacts[:3]
    contacts = []
    for i, c in enumerate(raw_contacts):
        if not isinstance(c, dict):
            errors[f'contacts.{i}'] = 'Check this contact.'
            continue
        name_errors = {}
        name = _text(c.get('name'), f'contacts.{i}.name', name_errors, cap_key='contact.name')
        role = _s(c.get('role'), 20).lower()
        email, email_err = _email(c.get('email'))
        mobile, mobile_err = _phone(c.get('mobile'))
        blank = not (name or _s(c.get('email'), 10) or _s(c.get('mobile'), 10))
        if i > 0 and blank:
            continue
        errors.update(name_errors)
        # The first contact is the person filling in the form (the page says
        # "Start with you"); the others are colleagues they added.
        if not name:
            errors[f'contacts.{i}.name'] = ('Add your name.' if i == 0
                                            else 'Add a name for this colleague.')
        if role and role not in ROLES:
            errors[f'contacts.{i}.role'] = 'Pick a role from the list.'
            role = ''
        if email_err:
            errors[f'contacts.{i}.email'] = email_err
        if mobile_err:
            errors[f'contacts.{i}.mobile'] = mobile_err
        if i == 0 and not email and not mobile and not email_err and not mobile_err:
            errors['contacts.0.email'] = 'Add an email or a mobile number.'
            errors['contacts.0.mobile'] = 'Add an email or a mobile number.'
        prefers = _keys(c.get('prefers'), PREFERS, f'contacts.{i}.prefers', errors)
        best_time = _s(c.get('best_time'), 20).lower()
        if best_time and best_time not in BEST_TIMES:
            errors[f'contacts.{i}.best_time'] = 'Pick a time from the list.'
            best_time = ''
        contacts.append({'name': name, 'role': role, 'email': email, 'mobile': mobile,
                         'prefers': prefers, 'best_time': best_time})

    record = dict(venue)
    record.update({
        'contacts': contacts,
        'products': _keys(payload.get('products'), PRODUCTS, 'products', errors),
        'goals_business': _keys(payload.get('goals_business'), GOALS_BUSINESS, 'goals_business', errors),
        'goals_business_note': _text(payload.get('goals_business_note'), 'goals_business_note', errors,
                                     multiline=True),
        'goals_partner': _keys(payload.get('goals_partner'), GOALS_PARTNER, 'goals_partner', errors),
        'goals_partner_note': _text(payload.get('goals_partner_note'), 'goals_partner_note', errors,
                                    multiline=True),
        'notes': _text(payload.get('notes'), 'notes', errors, multiline=True),
        'consent_age': payload.get('consent_age') is True,
        'consent_contact': payload.get('consent_contact') is True,
        'rep': _tag(payload.get('rep')),
        'source': _tag(payload.get('source')),
    })
    if not record['consent_age']:
        errors['consent_age'] = 'Please confirm you are 19 or older.'
    if not record['consent_contact']:
        errors['consent_contact'] = 'Please agree that we may contact you, so we can reply.'
    return record, errors


# -- Storage ----------------------------------------------------------------
_COLUMNS = (
    'ref', 'created_at', 'venue_name', 'venue_type', 'address', 'city', 'postal', 'province',
    'lat', 'lon', 'osm_type', 'osm_id', 'phone', 'website', 'instagram', 'licence_no', 'cuisine',
    'contacts_json', 'products_json', 'goals_business_json', 'goals_business_note',
    'goals_partner_json', 'goals_partner_note', 'notes', 'consent_age', 'consent_contact',
    'consent_text', 'rep', 'source', 'agco_licence_match', 'matched_account_id',
    'email_status', 'email_sent_at', 'status', 'email_tries', 'fingerprint',
)
_READ_COLUMNS = ('id',) + _COLUMNS
# Columns added after the table was first created: ensure_schema adds any
# that an older copy of the table lacks.
_ADDED_COLUMNS = (
    ('email_tries', 'INTEGER DEFAULT 0'),
    ('fingerprint', "TEXT DEFAULT ''"),
)


def ensure_schema(conn, use_postgres):
    """Idempotent on both engines; never touches a row."""
    pk = 'BIGSERIAL PRIMARY KEY' if use_postgres else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    real = 'DOUBLE PRECISION' if use_postgres else 'REAL'
    cur = conn.cursor()
    cur.execute(f'''CREATE TABLE IF NOT EXISTS customer_intake (
        id {pk},
        ref TEXT UNIQUE NOT NULL,
        created_at TIMESTAMP,
        venue_name TEXT NOT NULL,
        venue_type TEXT DEFAULT '',
        address TEXT DEFAULT '',
        city TEXT DEFAULT '',
        postal TEXT DEFAULT '',
        province TEXT DEFAULT '',
        lat {real},
        lon {real},
        osm_type TEXT DEFAULT '',
        osm_id TEXT DEFAULT '',
        phone TEXT DEFAULT '',
        website TEXT DEFAULT '',
        instagram TEXT DEFAULT '',
        licence_no TEXT DEFAULT '',
        cuisine TEXT DEFAULT '',
        contacts_json TEXT DEFAULT '[]',
        products_json TEXT DEFAULT '[]',
        goals_business_json TEXT DEFAULT '[]',
        goals_business_note TEXT DEFAULT '',
        goals_partner_json TEXT DEFAULT '[]',
        goals_partner_note TEXT DEFAULT '',
        notes TEXT DEFAULT '',
        consent_age INTEGER DEFAULT 0,
        consent_contact INTEGER DEFAULT 0,
        consent_text TEXT DEFAULT '',
        rep TEXT DEFAULT '',
        source TEXT DEFAULT '',
        agco_licence_match TEXT,
        matched_account_id INTEGER,
        email_status TEXT DEFAULT 'pending',
        email_sent_at TIMESTAMP,
        status TEXT DEFAULT 'new',
        email_tries INTEGER DEFAULT 0,
        fingerprint TEXT DEFAULT '')''')
    if use_postgres:
        for col, decl in _ADDED_COLUMNS:
            cur.execute(f'ALTER TABLE customer_intake ADD COLUMN IF NOT EXISTS {col} {decl}')
    else:
        cur.execute('PRAGMA table_info(customer_intake)')
        have = {r[1] for r in cur.fetchall()}
        for col, decl in _ADDED_COLUMNS:
            if col not in have:
                cur.execute(f'ALTER TABLE customer_intake ADD COLUMN {col} {decl}')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_customer_intake_created ON customer_intake(created_at)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_customer_intake_fingerprint ON customer_intake(fingerprint)')
    conn.commit()
    cur.close()


def _utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def new_ref():
    return 'ANU-' + ''.join(secrets.choice(_REF_ALPHABET) for _ in range(6))


def _j(value):
    return json.dumps(value, ensure_ascii=False)


def fingerprint(record):
    """The same entry sent twice (a retry after a timeout) has the same
    fingerprint; any edit in between gives a new one."""
    return hashlib.sha256(json.dumps(record, sort_keys=True, ensure_ascii=False,
                                     default=str).encode('utf-8')).hexdigest()[:40]


def find_recent_duplicate(conn, use_postgres, fp, minutes=DUPLICATE_MINUTES):
    """The ref of the same entry stored in the last `minutes`, else None."""
    ph = '%s' if use_postgres else '?'
    since = (_utc_now() - timedelta(minutes=minutes)).strftime('%Y-%m-%d %H:%M:%S')
    cur = conn.cursor()
    try:
        cur.execute(f'SELECT ref FROM customer_intake WHERE fingerprint = {ph} AND created_at >= {ph} '
                    f'ORDER BY id DESC LIMIT 1', (fp, since))
        row = cur.fetchone()
        return row[0] if row else None
    finally:
        cur.close()


def store(conn, use_postgres, record, held=False, fp=''):
    """Inserts and commits one entry. Returns (row_id, ref, created_at).
    A held entry (past the daily ceiling) is kept but never emailed."""
    ph = '%s' if use_postgres else '?'
    created = _utc_now()
    created_s = created.strftime('%Y-%m-%d %H:%M:%S')
    cols = _COLUMNS[:29] + ('email_status', 'status', 'fingerprint')  # matches and email time use defaults
    sql = (f"INSERT INTO customer_intake ({', '.join(cols)}) "
           f"VALUES ({', '.join([ph] * len(cols))})")
    if use_postgres:
        sql += ' RETURNING id'
    last_err = None
    for _attempt in range(4):
        ref = new_ref()
        vals = (
            ref, created_s, record['venue_name'], record['venue_type'], record['address'],
            record['city'], record['postal'], record['province'], record['lat'], record['lon'],
            record['osm_type'], record['osm_id'], record['phone'], record['website'],
            record['instagram'], record['licence_no'], record['cuisine'],
            _j(record['contacts']), _j(record['products']),
            _j(record['goals_business']), record['goals_business_note'],
            _j(record['goals_partner']), record['goals_partner_note'], record['notes'],
            1 if record['consent_age'] else 0, 1 if record['consent_contact'] else 0,
            CONSENT_TEXT, record['rep'], record['source'],
            'held' if held else 'pending', 'held' if held else 'new', fp or '',
        )
        cur = conn.cursor()
        try:
            cur.execute(sql, vals)
            row_id = cur.fetchone()[0] if use_postgres else cur.lastrowid
            conn.commit()
            return row_id, ref, created
        except Exception as e:
            last_err = e
            try:
                conn.rollback()
            except Exception:
                pass
            # Only a clash on the ref itself retries with a new ref; any other
            # constraint (an id behind its sequence, say) is a real fault.
            msg = str(e).lower()
            if 'unique' not in msg and 'duplicate' not in msg:
                raise
            if 'ref' not in msg.replace('customer_intake', ''):
                raise
        finally:
            cur.close()
    raise last_err


def stored_last_24h(conn, use_postgres):
    ph = '%s' if use_postgres else '?'
    since = (_utc_now() - timedelta(hours=24)).strftime('%Y-%m-%d %H:%M:%S')
    cur = conn.cursor()
    try:
        cur.execute(f'SELECT COUNT(*) FROM customer_intake WHERE created_at >= {ph}', (since,))
        return int(cur.fetchone()[0] or 0)
    finally:
        cur.close()


# -- Best-effort matching (never returned to the browser) --------------------
def _search_token(norm_value):
    words = [w for w in norm_value.split() if len(w) >= 3]
    return max(words, key=len) if words else norm_value.strip()


def _safe_rows(conn, sql, params):
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        return cur.fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return []
    finally:
        cur.close()


def match_agco(conn, use_postgres, record, norm_name):
    """The AGCO licence when exactly one currently held licence fits: the
    licence number the venue typed, else the same normalised name in the same
    city. Returns a dict or None."""
    ph = '%s' if use_postgres else '?'
    cols = 'licence_number, name, licence_type, address, city, status'

    def as_dict(r):
        return {'licence_number': r[0], 'name': r[1], 'licence_type': r[2] or '',
                'address': r[3] or '', 'city': r[4] or ''}

    lic = (record.get('licence_no') or '').replace(' ', '').upper()
    if lic:
        rows = _safe_rows(conn, f'SELECT {cols} FROM agco_licensees WHERE UPPER(licence_number) = {ph}', (lic,))
        rows = [r for r in rows if (r[5] or '') in ACTIVE_LICENCE]
        if len(rows) == 1:
            return as_dict(rows[0])
    city = (record.get('city') or '').strip().lower()
    target = norm_name(record.get('venue_name') or '')
    if not city or not target:
        return None
    rows = _safe_rows(conn, f'SELECT {cols} FROM agco_licensees WHERE LOWER(city) = {ph} AND LOWER(name) LIKE {ph}',
                      (city, f'%{_search_token(target)}%'))
    hits = [r for r in rows if (r[5] or '') in ACTIVE_LICENCE and norm_name(r[1] or '') == target]
    return as_dict(hits[0]) if len(hits) == 1 else None


def match_account(conn, use_postgres, record, norm_name):
    """A HORECA account that clearly is this venue: same normalised name plus
    the same postal code, else the same city (the phone breaks a tie).
    Never creates an account. Returns a dict or None."""
    ph = '%s' if use_postgres else '?'
    target = norm_name(record.get('venue_name') or '')
    if not target:
        return None
    rows = _safe_rows(conn, f'SELECT id, name, city, postal, phone, status, rep_name FROM horeca_accounts '
                            f'WHERE LOWER(name) LIKE {ph}', (f'%{_search_token(target)}%',))
    cands = [r for r in rows if norm_name(r[1] or '') == target]
    if not cands:
        return None
    postal = (record.get('postal') or '').replace(' ', '').upper()
    city = (record.get('city') or '').strip().lower()
    by_postal = [r for r in cands if postal and (r[3] or '').replace(' ', '').upper() == postal]
    by_city = [r for r in cands if city and (r[2] or '').strip().lower() == city]
    pick = None
    if len(by_postal) == 1:
        pick = by_postal[0]
    elif not by_postal and len(by_city) == 1:
        pick = by_city[0]
    else:
        pool = by_postal or by_city
        tail = phone_digits(record.get('phone'))[-10:]
        by_phone = [r for r in pool if tail and phone_digits(r[4])[-10:] == tail]
        if len(by_phone) == 1:
            pick = by_phone[0]
    if pick is None:
        return None
    return {'id': pick[0], 'name': pick[1], 'city': pick[2] or '', 'status': pick[5] or '',
            'rep_name': pick[6] or ''}


# -- Email ------------------------------------------------------------------
def _e(value):
    return html.escape('' if value is None else str(value), quote=True)


def _toronto(dt_utc):
    try:
        from zoneinfo import ZoneInfo
        local = dt_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo('America/Toronto'))
        label = 'Toronto time'
    except Exception:
        local, label = dt_utc, 'UTC'
    hour = local.hour % 12 or 12
    ampm = 'am' if local.hour < 12 else 'pm'
    return f"{local.strftime('%A')} {local.day} {local.strftime('%B %Y')}, {hour}:{local.minute:02d} {ampm} ({label})"


def map_link(record):
    if record.get('osm_type') and record.get('osm_id'):
        return f"https://www.openstreetmap.org/{record['osm_type']}/{record['osm_id']}"
    lat, lon = record.get('lat'), record.get('lon')
    if lat is not None and lon is not None:
        return f'https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=18/{lat}/{lon}'
    q = ', '.join(x for x in (record.get('venue_name'), record.get('address'), record.get('city')) if x)
    return 'https://www.openstreetmap.org/search?query=' + quote(q)


def _product_line(key):
    label, lcbo, note = PRODUCTS[key]
    return f'{label} (LCBO {lcbo}, {note})' if note else f'{label} (LCBO {lcbo})'


def _contact_bits(c):
    role = ROLES.get(c.get('role') or '', '')
    prefers = ', '.join(PREFERS.get(p, p) for p in c.get('prefers') or [])
    best = BEST_TIMES.get(c.get('best_time') or '', '')
    return role, prefers, best


def reply_address(record):
    """The key contact's email as the reply-to, only when it is plain enough
    that Resend can never refuse the email to sales over it."""
    contacts = record.get('contacts') or []
    email = (contacts[0].get('email') or '').strip() if contacts else ''
    return email if _PLAIN_EMAIL.match(email) else ''


def consent_note(record):
    """Who gave consent, for the email and the CSV. Only the person who filled
    in the form ticked the box; colleagues they added did not."""
    contacts = record.get('contacts') or []
    key = (contacts[0].get('name') if contacts else '') or 'the key contact'
    note = f'Consent given by {key} on the form.'
    if len(contacts) > 1:
        note += (f' Colleagues they added have not consented themselves: call first, '
                 f'or name {key} as the referral in a first message.')
    return note


def suppressed_contacts(conn, use_postgres, contacts):
    """Contacts already on the tracker's do-not-contact list
    (outreach_suppression). Reads only, and a missing table simply means no
    list yet. Returns [(index, contact, destination, channel, since)]."""
    ph = '%s' if use_postgres else '?'
    emails = {}
    phones = {}
    for i, c in enumerate(contacts or []):
        if c.get('email'):
            emails.setdefault(c['email'].strip().lower(), i)
        tail = phone_digits(c.get('mobile')).lstrip('+')[-10:]
        if len(tail) >= 7:
            phones.setdefault(tail, i)
    hits = []
    if emails:
        keys = list(emails)
        rows = _safe_rows(conn, 'SELECT destination, channel, requested_at FROM outreach_suppression '
                                f"WHERE LOWER(destination) IN ({', '.join([ph] * len(keys))})", tuple(keys))
        for dest, channel, since in rows:
            i = emails.get((dest or '').strip().lower())
            if i is not None:
                hits.append((i, contacts[i], dest, channel or 'all', since))
    if phones:
        rows = _safe_rows(conn, 'SELECT destination, channel, requested_at FROM outreach_suppression '
                                f'WHERE destination NOT LIKE {ph} LIMIT 20000', ('%@%',))
        for dest, channel, since in rows:
            tail = phone_digits(dest).lstrip('+')[-10:]
            i = phones.get(tail) if len(tail) >= 7 else None
            if i is not None:
                hits.append((i, contacts[i], dest, channel or 'all', since))
    seen, out = set(), []
    for h in hits:
        k = (h[0], (h[2] or '').lower())
        if k not in seen:
            seen.add(k)
            out.append(h)
    return out


def _optout_lines(optouts):
    """Plain sentences for sales about earlier opt-outs."""
    lines = []
    for i, c, dest, channel, since in optouts or []:
        when = str(since)[:10] if since else 'an earlier date'
        who = c.get('name') or 'This contact'
        where = 'all channels' if channel == 'all' else channel
        if i == 0:
            lines.append(f'{who} ({dest}) asked us to stop ({where}) on {when}. The tracker still blocks '
                         'messages to them. They ticked consent on this form; a person should confirm '
                         'with them before clearing the old entry.')
        else:
            lines.append(f'{who} ({dest}) asked us to stop ({where}) on {when}. Do not message them.')
    return lines


def build_email(record, ref, received_utc, agco=None, account=None, optouts=None):
    """Returns (subject, html_body, text_body). Every user value is escaped
    in the HTML; links are only built from validated values."""
    venue = record.get('venue_name') or 'Unnamed venue'
    where = record.get('city') or record.get('address') or ''
    subject = f'New venue intake: {venue}, {where}' if where else f'New venue intake: {venue}'
    subject = ' '.join(subject.split())[:200]
    received = _toronto(received_utc)
    contacts = record.get('contacts') or []
    key = contacts[0] if contacts else {}
    others = contacts[1:]
    osm = map_link(record)
    type_label = VENUE_TYPES.get(record.get('venue_type') or '', '')
    place = ', '.join(x for x in (record.get('city'), record.get('province'), record.get('postal')) if x)
    # .get() so a retried email of an older entry survives a renamed list key.
    products = [_product_line(k) if k in PRODUCTS else k for k in record.get('products') or []]
    gb = [GOALS_BUSINESS.get(k, k) for k in record.get('goals_business') or []]
    gp = [GOALS_PARTNER.get(k, k) for k in record.get('goals_partner') or []]

    # ---- plain text ----
    t = [f'New venue intake {ref}', f'Received {received}', '', 'VENUE', venue]
    for line in (type_label, record.get('address'), place):
        if line:
            t.append(line)
    if record.get('cuisine'):
        t.append(f"Cuisine: {record['cuisine']}")
    if record.get('phone'):
        t.append(f"Phone: {record['phone']}")
    if record.get('website'):
        t.append(f"Website: {record['website']}")
    if record.get('instagram'):
        t.append(f"Instagram: @{record['instagram']}")
    if record.get('licence_no'):
        t.append(f"Licence number given: {record['licence_no']}")
    t.append(f'Map: {osm}')
    optout_lines = _optout_lines(optouts)
    if optout_lines:
        t += ['', 'ON THE DO-NOT-CONTACT LIST'] + optout_lines
    t += ['', 'KEY CONTACT (FILLED IN THE FORM)']
    role, prefers, best = _contact_bits(key)
    t.append(key.get('name', '') + (f' ({role})' if role else ''))
    if key.get('email'):
        t.append(f"Email: {key['email']}")
    if key.get('mobile'):
        t.append(f"Mobile: {key['mobile']}")
    if prefers:
        t.append(f'Prefers: {prefers}')
    if best:
        t.append(f'Best time: {best}')
    if others:
        t += ['', 'COLLEAGUES THEY ADDED (NO CONSENT OF THEIR OWN)']
        for c in others:
            r2, p2, b2 = _contact_bits(c)
            bits = [c.get('name', '') + (f' ({r2})' if r2 else '')]
            bits += [x for x in (c.get('email'), c.get('mobile')) if x]
            if p2:
                bits.append(f'prefers {p2}')
            if b2:
                bits.append(f'best time {b2.lower()}')
            t.append('; '.join(bits))
    t += ['', 'PRODUCTS THEY WANT TO HEAR ABOUT'] + ([f'- {p}' for p in products] or ['None picked'])
    t += ['', 'THEIR GOALS FOR THE BUSINESS'] + ([f'- {g}' for g in gb] or ['None picked'])
    if record.get('goals_business_note'):
        t.append(f"Note: {record['goals_business_note']}")
    t += ['', 'WHAT THEY WANT FROM US AS THEIR BEVERAGE PARTNER'] + ([f'- {g}' for g in gp] or ['None picked'])
    if record.get('goals_partner_note'):
        t.append(f"Note: {record['goals_partner_note']}")
    if record.get('notes'):
        t += ['', 'TELL US MORE', record['notes']]
    t += ['', 'TRACKER CHECKS']
    t.append(f"AGCO licence: {agco['licence_number']} ({agco['name']}, {agco['licence_type']})"
             if agco else 'AGCO licence: no single match found')
    t.append(f"Tracker account: #{account['id']} {account['name']} ({account['status'] or 'no status'})"
             if account else 'Tracker account: no match found, not created')
    t += ['', 'REFERRAL', f"Rep: {record.get('rep') or 'none given'}",
          f"Source: {record.get('source') or 'none given'}"]
    consent = consent_note(record)
    t += ['', 'CONSENT', consent,
          'They confirmed they are 19 or older and agreed to be contacted (CASL). Wording on file: '
          + CONSENT_VERSION, '', f'Ref {ref}']
    text_body = '\n'.join(t)

    # ---- HTML ----
    navy, gold, cream, ink, muted = '#060c18', '#d8ad58', '#f3eccf', '#1a2233', '#6b7385'
    head_font = "'Cormorant Garamond', Georgia, 'Times New Roman', serif"
    body_font = "Outfit, 'Helvetica Neue', Helvetica, Arial, sans-serif"

    def section(title, inner):
        return (f'<tr><td style="padding:18px 28px 4px 28px;font-family:{head_font};font-size:19px;'
                f'color:{navy};border-top:1px solid #ece4cc;">{_e(title)}</td></tr>'
                f'<tr><td style="padding:2px 28px 14px 28px;font-family:{body_font};font-size:14px;'
                f'line-height:1.55;color:{ink};">{inner}</td></tr>')

    def line(label, value_html):
        return (f'<div><span style="color:{muted};">{_e(label)}:</span> {value_html}</div>'
                if value_html else '')

    def items(values):
        if not values:
            return f'<div style="color:{muted};">None picked</div>'
        return '<ul style="margin:4px 0 0 18px;padding:0;">' + ''.join(
            f'<li style="margin:2px 0;">{_e(x)}</li>' for x in values) + '</ul>'

    def note(value):
        if not value:
            return ''
        return (f'<div style="margin-top:6px;padding:8px 10px;background:#faf6ea;border-left:3px solid {gold};'
                f'white-space:pre-wrap;">{_e(value)}</div>')

    def tel(value):
        d = phone_digits(value)
        return f'<a href="tel:{_e(d)}" style="color:{navy};">{_e(value)}</a>' if d else ''

    def mailto(value):
        # Percent-encoded, so an address holding ? or & can never add a
        # subject, body or extra recipient to the link.
        return (f'<a href="mailto:{_e(quote(value, safe="@"))}" style="color:{navy};">{_e(value)}</a>'
                if value else '')

    v_html = [f'<div style="font-family:{head_font};font-size:22px;color:{navy};">{_e(venue)}</div>']
    for x in (type_label, record.get('address'), place):
        if x:
            v_html.append(f'<div>{_e(x)}</div>')
    v_html.append(line('Cuisine', _e(record.get('cuisine'))))
    v_html.append(line('Phone', tel(record.get('phone')) if record.get('phone') else ''))
    if record.get('website'):
        v_html.append(line('Website', f'<a href="{_e(record["website"])}" style="color:{navy};">{_e(record["website"])}</a>'))
    if record.get('instagram'):
        ig = record['instagram']
        v_html.append(line('Instagram', f'<a href="https://www.instagram.com/{_e(ig)}/" style="color:{navy};">@{_e(ig)}</a>'))
    v_html.append(line('Licence number given', _e(record.get('licence_no'))))
    v_html.append(f'<div style="margin-top:6px;"><a href="{_e(osm)}" style="color:{navy};">Open on OpenStreetMap</a></div>')

    k_html = [f'<div style="font-size:16px;"><strong>{_e(key.get("name"))}</strong>'
              + (f' <span style="color:{muted};">{_e(role)}</span>' if role else '') + '</div>']
    k_html.append(line('Email', mailto(key.get('email'))))
    k_html.append(line('Mobile', tel(key.get('mobile')) if key.get('mobile') else ''))
    k_html.append(line('Prefers', _e(prefers)))
    k_html.append(line('Best time', _e(best)))

    o_html = []
    for c in others:
        r2, p2, b2 = _contact_bits(c)
        bits = [f'<strong>{_e(c.get("name"))}</strong>' + (f' ({_e(r2)})' if r2 else '')]
        if c.get('email'):
            bits.append(mailto(c['email']))
        if c.get('mobile'):
            bits.append(tel(c['mobile']))
        if p2:
            bits.append(f'prefers {_e(p2)}')
        if b2:
            bits.append(f'best time {_e(b2.lower())}')
        o_html.append(f'<div style="margin:3px 0;">{" &middot; ".join(bits)}</div>')

    checks = [
        line('AGCO licence', (f"{_e(agco['licence_number'])} ({_e(agco['name'])}, {_e(agco['licence_type'])})"
                              if agco else f'<span style="color:{muted};">no single match found</span>')),
        line('Tracker account', (f"#{_e(account['id'])} {_e(account['name'])} ({_e(account['status'] or 'no status')})"
                                 if account else f'<span style="color:{muted};">no match found, not created</span>')),
    ]
    referral = [line('Rep', _e(record.get('rep') or 'none given')),
                line('Source', _e(record.get('source') or 'none given'))]
    if reply_address(record):
        reply_hint = 'Reply to this email to reach the key contact directly.'
    elif key.get('email'):
        reply_hint = 'Write to the key contact at the address above.'
    else:
        reply_hint = 'No email given; use the mobile number above.'
    optout_html = ''.join(
        f'<div style="margin:3px 0;padding:8px 10px;background:#fbeaea;border-left:3px solid #a33;">{_e(x)}</div>'
        for x in optout_lines)

    body = ''.join([
        section('Venue', ''.join(v_html)),
        section('On the do-not-contact list', optout_html) if optout_html else '',
        section('Key contact (filled in the form)', ''.join(k_html)),
        section('Colleagues they added (no consent of their own)', ''.join(o_html)) if o_html else '',
        section('Products they want to hear about', items(products)),
        section('Their goals for the business', items(gb) + note(record.get('goals_business_note'))),
        section('What they want from us as their beverage partner', items(gp) + note(record.get('goals_partner_note'))),
        section('Tell us more', note(record.get('notes'))) if record.get('notes') else '',
        section('Tracker checks', ''.join(checks)),
        section('Referral', ''.join(referral)),
        section('Consent', f'<div>{_e(consent)}</div><div>'
                           + _e('They confirmed they are 19 or older and agreed to be contacted (CASL). '
                                'Wording on file: ' + CONSENT_VERSION) + '</div>'),
    ])
    html_body = (
        f'<!DOCTYPE html><html><body style="margin:0;padding:0;background:#efe9d8;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#efe9d8;">'
        f'<tr><td align="center" style="padding:24px 12px;">'
        f'<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
        f'style="max-width:600px;width:100%;background:#ffffff;border-radius:6px;overflow:hidden;">'
        f'<tr><td style="background:{navy};padding:22px 28px;">'
        f'<div style="font-family:{body_font};font-size:11px;letter-spacing:3px;color:{gold};">ANU SPIRITS</div>'
        f'<div style="font-family:{head_font};font-size:28px;color:{cream};margin-top:4px;">New venue intake</div>'
        f'<div style="font-family:{body_font};font-size:13px;color:{cream};opacity:0.8;margin-top:6px;">'
        f'{_e(ref)} &middot; received {_e(received)}</div></td></tr>'
        f'{body}'
        f'<tr><td style="padding:16px 28px 22px 28px;font-family:{body_font};font-size:12px;color:{muted};'
        f'border-top:1px solid #ece4cc;">{_e(reply_hint)} Ref {_e(ref)}.</td></tr>'
        f'</table></td></tr></table></body></html>'
    )
    return subject, html_body, text_body


def _default_sender():
    alert_from = (os.environ.get('ALERT_EMAIL_FROM') or '').strip() or 'alerts@anuspirits.com'
    return alert_from if '<' in alert_from else f'Anu Spirits <{alert_from}>'


def _http_post(url, **kwargs):
    import requests
    return requests.post(url, **kwargs)


def _email_keys():
    return ((os.environ.get('BREVO_API_KEY') or '').strip(),
            (os.environ.get('RESEND_API_KEY') or '').strip())


def email_configured():
    return any(_email_keys())


# Brevo sends only from a sender it has verified. sales@anuspirits.com is
# verified there and anuspirits.com is authenticated for Brevo (DKIM brevo1
# and brevo2, SPF include:sendinblue.com, DMARC), read 21 Dec 2026. Resend has
# no DKIM record for anuspirits.com, so Brevo goes first.
BREVO_SENDER = 'Anu Spirits partner form <sales@anuspirits.com>'


def _brevo_sender():
    raw = (os.environ.get('INTAKE_EMAIL_FROM') or '').strip() or BREVO_SENDER
    m = re.match(r'^\s*"?([^"<]*?)"?\s*<\s*([^<>\s]+@[^<>\s]+)\s*>\s*$', raw)
    if m:
        return {'name': m.group(1).strip() or 'Anu Spirits', 'email': m.group(2)}
    return {'name': 'Anu Spirits', 'email': raw}


def _http_get(url, **kwargs):
    import requests
    return requests.get(url, **kwargs)


def _post_with_retry(url, headers, payload):
    """POST, one retry on a network error, 429 or 5xx. Returns (ok, reason)."""
    reason = 'unknown'
    for attempt in (1, 2):
        try:
            r = _http_post(url, headers=headers, json=payload, timeout=15)
            if r.status_code in (200, 201, 202):
                return True, ''
            reason = f'http {r.status_code}'
            if r.status_code < 500 and r.status_code != 429:
                break
        except Exception as ex:
            reason = type(ex).__name__
        if attempt == 1:
            time.sleep(_env_int('INTAKE_RETRY_SECONDS', 5))
    return False, reason


def send_email(subject, html_body, text_body, reply_to='', sender_name=''):
    """Brevo first, then Resend, whichever keys are set, each with one retry
    on a network error, 429 or 5xx. Returns the email_status to record.
    sender_name: another form's own name on the same verified address
    (brand_applications.py); blank keeps this form's sender."""
    brevo, resend = _email_keys()
    if not brevo and not resend:
        print('[intake] email not configured (BREVO_API_KEY and RESEND_API_KEY unset); the entry follows\n'
              + f'Subject: {subject}\n' + text_body, flush=True)
        return 'not_configured'
    to = [a.strip() for a in (os.environ.get('INTAKE_EMAIL_TO') or SALES_EMAIL).split(',') if a.strip()]
    reasons = []
    if brevo:
        sender = _brevo_sender()
        if sender_name:
            sender['name'] = sender_name
        payload = {'sender': sender, 'to': [{'email': a} for a in to], 'subject': subject,
                   'htmlContent': html_body, 'textContent': text_body}
        if reply_to:
            payload['replyTo'] = {'email': reply_to}
        ok, why = _post_with_retry('https://api.brevo.com/v3/smtp/email',
                                   {'api-key': brevo, 'accept': 'application/json',
                                    'content-type': 'application/json'}, payload)
        if ok:
            return 'sent'
        reasons.append(f'brevo {why}')
    if resend:
        payload = {
            'from': (os.environ.get('INTAKE_EMAIL_FROM') or '').strip() or _default_sender(),
            'to': to, 'subject': subject, 'html': html_body, 'text': text_body,
        }
        if reply_to:
            payload['reply_to'] = reply_to
        ok, why = _post_with_retry('https://api.resend.com/emails',
                                   {'Authorization': f'Bearer {resend}', 'Content-Type': 'application/json'},
                                   payload)
        if ok:
            return 'sent'
        reasons.append(f'resend {why}' if brevo else why)
    reason = '; '.join(reasons)
    print(f'[intake] email failed ({reason}); subject: {subject}', flush=True)
    return f'failed: {reason}'[:120]


def brevo_keepalive():
    """Scheduler job (app.py adds it): two minutes after start, then weekly.
    A Brevo key with no fixed expiry still lapses after 90 days without use,
    so a quiet season would switch the form's email off; this read of the
    transactional statistics keeps the key in use. Logs the status only."""
    key = _email_keys()[0]
    if not key:
        return None
    try:
        r = _http_get('https://api.brevo.com/v3/smtp/statistics/aggregatedReport',
                      params={'days': 7}, headers={'api-key': key, 'accept': 'application/json'}, timeout=15)
        status = r.status_code
    except Exception as ex:
        print(f'[intake] brevo keepalive failed: {type(ex).__name__}', flush=True)
        return None
    print(f'[intake] brevo keepalive: http {status}'
          + ('' if status == 200 else ' (check BREVO_API_KEY on Render and the key in Brevo)'), flush=True)
    return status


# -- Wiring -----------------------------------------------------------------
_deps = {}
_ready = {'schema': False}


def _spawn(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True, name='intake-email').start()


def _ensure_ready(conn):
    if not _ready['schema']:
        ensure_schema(conn, _deps['use_postgres'])
        _ready['schema'] = True


def _deliver(conn, row_id, ref, record, created, count_try):
    """Match, check the do-not-contact list, email sales, record the outcome.
    count_try adds one to email_tries (the first send; a retry has already
    counted its try when it claimed the row). Returns the email_status."""
    use_pg = _deps['use_postgres']
    ph = '%s' if use_pg else '?'
    agco = account = None
    try:
        agco = match_agco(conn, use_pg, record, _deps['norm_name'])
        account = match_account(conn, use_pg, record, _deps['norm_name'])
        if agco or account:
            cur = conn.cursor()
            cur.execute(f'UPDATE customer_intake SET agco_licence_match = {ph}, matched_account_id = {ph} '
                        f'WHERE id = {ph}',
                        (agco['licence_number'] if agco else None, account['id'] if account else None, row_id))
            conn.commit()
            cur.close()
    except Exception as ex:
        print(f'[intake] matching skipped for {ref}: {ex}', flush=True)
        try:
            conn.rollback()
        except Exception:
            pass
    optouts = suppressed_contacts(conn, use_pg, record.get('contacts') or [])
    subject, html_body, text_body = build_email(record, ref, created, agco, account, optouts)
    status = send_email(subject, html_body, text_body, reply_address(record))
    tries = ', email_tries = COALESCE(email_tries, 0) + 1' if count_try and status != 'not_configured' else ''
    cur = conn.cursor()
    cur.execute(f'UPDATE customer_intake SET email_status = {ph}, email_sent_at = {ph}{tries} WHERE id = {ph}',
                (status, _utc_now().strftime('%Y-%m-%d %H:%M:%S') if status == 'sent' else None, row_id))
    conn.commit()
    cur.close()
    return status


def _mark_failed(conn, row_id, ref, ex):
    print(f'[intake] email step failed for {ref}: {ex}', flush=True)
    ph = '%s' if _deps['use_postgres'] else '?'
    try:
        if conn is not None:
            conn.rollback()
            cur = conn.cursor()
            cur.execute(f'UPDATE customer_intake SET email_status = {ph} WHERE id = {ph}',
                        (f'failed: {type(ex).__name__}'[:120], row_id))
            conn.commit()
            cur.close()
    except Exception:
        pass


def _after_store(row_id, ref, record, created):
    """Background: match, email, record the email outcome. Own connection."""
    conn = None
    try:
        conn = _deps['get_conn']()
        _deliver(conn, row_id, ref, record, created, count_try=True)
    except Exception as ex:
        _mark_failed(conn, row_id, ref, ex)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _created_dt(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.strptime(str(value)[:19], '%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError):
        return _utc_now()


def retry_unsent_emails(limit=10):
    """Scheduler job, every 15 minutes (app.py adds it): sends again each
    entry whose email to sales did not go out. That is a failed send, a send
    lost to a restart (still 'pending' after EMAIL_RETRY_AFTER_MIN minutes),
    or 'not_configured' once BREVO_API_KEY or RESEND_API_KEY is set. Held entries are never
    sent. Each row is claimed first with a conditional UPDATE on its status
    and try count, so two runs can never both send it. Gives up after
    EMAIL_MAX_TRIES tries; the nightly backup email counts what is still
    unsent. Returns the number sent."""
    if not _deps or not email_configured():
        return 0
    use_pg = _deps['use_postgres']
    ph = '%s' if use_pg else '?'
    now = _utc_now()
    fmt = '%Y-%m-%d %H:%M:%S'
    stale = (now - timedelta(minutes=EMAIL_RETRY_AFTER_MIN)).strftime(fmt)
    since = (now - timedelta(days=_env_int('INTAKE_RETRY_DAYS', 30))).strftime(fmt)
    max_tries = _env_int('INTAKE_EMAIL_MAX_TRIES', EMAIL_MAX_TRIES)
    sent = 0
    conn = None
    try:
        conn = _deps['get_conn']()
        _ensure_ready(conn)
        cur = conn.cursor()
        cur.execute(f"SELECT {', '.join(_READ_COLUMNS)} FROM customer_intake "
                    f"WHERE created_at >= {ph} AND COALESCE(email_tries, 0) < {ph} AND ("
                    f"email_status LIKE {ph} OR email_status = {ph} OR email_status = {ph} "
                    f"OR (email_status = {ph} AND created_at < {ph})) ORDER BY id LIMIT {ph}",
                    (since, max_tries, 'failed%', 'retrying', 'not_configured', 'pending', stale, int(limit)))
        rows = [_row_dict(r) for r in cur.fetchall()]
        cur.close()
        for d in rows:
            tries = int(d.get('email_tries') or 0)
            cur = conn.cursor()
            cur.execute(f'UPDATE customer_intake SET email_status = {ph}, email_tries = {ph} '
                        f'WHERE id = {ph} AND email_status = {ph} AND COALESCE(email_tries, 0) = {ph}',
                        ('retrying', tries + 1, d['id'], d['email_status'], tries))
            claimed = cur.rowcount == 1
            conn.commit()
            cur.close()
            if not claimed:
                continue
            try:
                status = _deliver(conn, d['id'], d['ref'], d, _created_dt(d.get('created_at')), count_try=False)
                print(f"[intake] email retry {tries + 1} for {d['ref']}: {status}", flush=True)
                sent += 1 if status == 'sent' else 0
            except Exception as ex:
                _mark_failed(conn, d['id'], d['ref'], ex)
    except Exception as ex:
        print(f'[intake] email retry run failed: {ex}', flush=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return sent


def backup_summary(table):
    """One line for the nightly backup email, counted from the
    customer_intake rows the backup already holds."""
    if not isinstance(table, dict) or 'rows' not in table:
        return ''
    rows = table.get('rows') or []
    held = sum(1 for r in rows if (r.get('email_status') or '') == 'held')
    unsent = sum(1 for r in rows if (r.get('email_status') or '') not in ('sent', 'held'))
    return (f'Venue intake forms: {len(rows)} stored, {unsent} not yet emailed to sales, '
            f'{held} held past the daily ceiling (GET /api/intake lists them).')


# [IPv6], [IPv6]:port or IPv4:port, as some proxies write an address.
_BRACKETS_OR_PORT = re.compile(r'\[([^\]]+)\](?::[0-9]+)?|([0-9.]+):[0-9]+')
# Addresses used inside homes, offices, phone networks and machines, and those
# nobody can have. Many people share one, so in first place it does not say who
# is visiting. The ranges kept for examples are left out: tests use them.
_NOT_A_VISITOR = tuple(ipaddress.ip_network(net) for net in (
    '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16', '172.16.0.0/12',
    '192.168.0.0/16', '224.0.0.0/3', '::/8', 'fc00::/7', 'fe80::/10', 'ff00::/8'))


def _address(value):
    """The IP address in one header value, or None when it is not one.
    Spaces, quotes, brackets and a port come off, and an IPv4 address written
    as IPv6 is given back as IPv4."""
    text = (value or '').strip(' \t"')
    found = _BRACKETS_OR_PORT.fullmatch(text)
    if found:
        text = found.group(1) or found.group(2)
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(addr, 'ipv4_mapped', None) or addr


def _counted_as(addr, block=64):
    """The key an address is counted under. IPv6 is handed out in blocks, so
    a whole block counts as one. One home or one phone holds a /64."""
    if addr is None:
        return 'unknown'
    if addr.version == 6:
        rest = 128 - block
        return str(ipaddress.IPv6Network((int(addr) >> rest << rest, block)))
    return str(addr)


_seen_headers = {'logged': False}


def client_keys(request, client_ip):
    """Who the limits count, as (visitor, connection); never stored or logged.

    A form on the website reaches us through Vercel, then Cloudflare, then
    Render. Vercel writes the visitor's address into X-Forwarded-For over
    anything the visitor sent, and each step after it adds the address that
    called it at the end, so the first address is the visitor. Cloudflare
    puts the address that called it into CF-Connecting-IP, over any copy a
    sender adds: one of Vercel's for the website, the caller's own for anyone
    who comes straight to this server. Such a caller can invent the first
    address but not the connecting one, so both are counted (_TwoLimits).

    An IPv6 connection counts by its /48. A rented server or a free tunnel can
    hold one, and would otherwise be a new caller with each of its 65,536 /64s.
    Our name has no IPv6 address, but Cloudflare takes such calls all the same.

    A first address that is missing, broken or an inner one gives way to the
    connecting address. Without CF-Connecting-IP that is the app's own
    client_ip(), then whoever is on the line. The first request logs which
    proxy headers arrived and how many X-Forwarded-For hops, never their
    values, so the setup can be checked from the logs."""
    if not _seen_headers['logged']:
        _seen_headers['logged'] = True
        present = [h for h in ('CF-Connecting-IP', 'True-Client-IP', 'X-Real-IP', 'Forwarded',
                               'X-Forwarded-For') if request.headers.get(h)]
        hops = len([x for x in (request.headers.get('X-Forwarded-For') or '').split(',') if x.strip()])
        print(f'[intake] proxy headers on first request: {present or "none"}; '
              f'X-Forwarded-For hops: {hops}', flush=True)
    try:
        own_reading = client_ip()
    except Exception:
        own_reading = ''
    connection = (_address(request.headers.get('CF-Connecting-IP')) or _address(own_reading)
                  or _address(request.remote_addr))
    visitor = _address((request.headers.get('X-Forwarded-For') or '').partition(',')[0])
    if visitor is None or any(visitor in net for net in _NOT_A_VISITOR):
        visitor = connection
    return _counted_as(visitor), _counted_as(connection, 48)


def _row_dict(row):
    d = dict(zip(_READ_COLUMNS, row))
    for col in ('contacts_json', 'products_json', 'goals_business_json', 'goals_partner_json'):
        try:
            d[col[:-5]] = json.loads(d.pop(col) or '[]')
        except (TypeError, ValueError):
            d[col[:-5]] = []
    for col in ('created_at', 'email_sent_at'):
        if hasattr(d.get(col), 'isoformat'):
            d[col] = d[col].isoformat(sep=' ')
    d['consent_age'] = bool(d.get('consent_age'))
    d['consent_contact'] = bool(d.get('consent_contact'))
    d['email_tries'] = int(d.get('email_tries') or 0)
    d.pop('fingerprint', None)  # only for spotting a resend; no use to a reader
    d['consent_note'] = consent_note(d)
    return d


def _csv_cell(value):
    s = '' if value is None else str(value)
    return "'" + s if s[:1] in ('=', '+', '-', '@', '\t', '\r') else s


def _csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['ref', 'received_utc', 'status', 'venue', 'type', 'address', 'city', 'postal', 'province',
                'phone', 'website', 'instagram', 'licence_no_given', 'cuisine', 'lat', 'lon', 'map',
                'key_contact', 'key_role', 'key_email', 'key_mobile', 'key_prefers', 'key_best_time',
                'other_contacts', 'products', 'goals_business', 'goals_business_note', 'goals_partner',
                'goals_partner_note', 'notes', 'consent_age', 'consent_contact', 'rep', 'source',
                'agco_licence_match', 'matched_account_id', 'email_status', 'email_sent_at',
                'consent_note'])
    for d in rows:
        contacts = d.get('contacts') or []
        key = contacts[0] if contacts else {}
        role, prefers, best = _contact_bits(key)
        others = ' | '.join(
            ', '.join(x for x in (c.get('name'), ROLES.get(c.get('role') or '', ''), c.get('email'), c.get('mobile')) if x)
            for c in contacts[1:])
        w.writerow([_csv_cell(x) for x in (
            d.get('ref'), d.get('created_at'), d.get('status'), d.get('venue_name'),
            VENUE_TYPES.get(d.get('venue_type') or '', ''), d.get('address'), d.get('city'), d.get('postal'),
            d.get('province'), d.get('phone'), d.get('website'), d.get('instagram'), d.get('licence_no'),
            d.get('cuisine'), d.get('lat'), d.get('lon'), map_link(d),
            key.get('name'), role, key.get('email'), key.get('mobile'), prefers, best, others,
            '; '.join(_product_line(k) for k in d.get('products') or [] if k in PRODUCTS),
            '; '.join(GOALS_BUSINESS.get(k, k) for k in d.get('goals_business') or []),
            d.get('goals_business_note'),
            '; '.join(GOALS_PARTNER.get(k, k) for k in d.get('goals_partner') or []),
            d.get('goals_partner_note'), d.get('notes'),
            'yes' if d.get('consent_age') else 'no', 'yes' if d.get('consent_contact') else 'no',
            d.get('rep'), d.get('source'), d.get('agco_licence_match'), d.get('matched_account_id'),
            d.get('email_status'), d.get('email_sent_at'), consent_note(d))])
    return buf.getvalue()


def register(app, *, get_conn, use_postgres, manager_ok, client_ip, norm_name, reader_ok=None):
    """Wires the two routes and the /api/public/* CORS headers into `app`.
    get_conn: () -> a new DB connection (tuple rows) the caller may close.
    reader_ok: () -> bool, who may read the entries: the admin token or the
    owner passcode only, since entries hold venue contact details (falls
    back to manager_ok when not given). client_ip: () -> str.
    norm_name: venue name normaliser shared with the AGCO sync."""
    from flask import Response, jsonify, request

    reader_ok = reader_ok or manager_ok
    _deps.update(get_conn=get_conn, use_postgres=use_postgres, manager_ok=manager_ok,
                 reader_ok=reader_ok, client_ip=client_ip, norm_name=norm_name)
    _ready['schema'] = False  # a fresh app (or a test reload) may point at a new database
    try:
        conn = get_conn()
        try:
            _ensure_ready(conn)
        finally:
            conn.close()
    except Exception as ex:
        print(f'[intake] schema deferred to first use: {ex}', flush=True)

    @app.after_request
    def _intake_public_cors(resp):
        # Registered after flask_cors, so it runs first; flask_cors then sees
        # the header already set and leaves the response alone.
        if request.path.startswith('/api/public/'):
            origin = (request.headers.get('Origin') or '').strip()
            resp.headers.add('Vary', 'Origin')
            if origin_allowed(origin):
                resp.headers['Access-Control-Allow-Origin'] = origin
                resp.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
                resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Accept'
                resp.headers['Access-Control-Max-Age'] = '600'
            else:
                resp.headers.pop('Access-Control-Allow-Origin', None)
        return resp

    def fail(status, message):
        return jsonify({'ok': False, 'error': message}), status

    @app.route('/api/public/intake', methods=['POST', 'OPTIONS'])
    def api_public_intake():
        origin = (request.headers.get('Origin') or '').strip()
        if request.method == 'OPTIONS':
            return ('', 204) if origin_allowed(origin) else ('', 403)
        if origin and not origin_allowed(origin):
            return fail(403, 'This form only takes entries from anuspirits.com.')
        over = limiter.check(request, client_ip)
        if over:
            return fail(429, over)
        if request.content_length is not None and request.content_length > MAX_BODY:
            return fail(413, 'That entry is too large. Please shorten the notes and try again.')
        raw = request.stream.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            return fail(413, 'That entry is too large. Please shorten the notes and try again.')
        if request.mimetype != 'application/json':
            return jsonify({'ok': False, 'errors': {'_body': 'Send the form as JSON.'}}), 400
        try:
            payload = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return jsonify({'ok': False, 'errors': {'_body': 'The form could not be read. Please try again.'}}), 400
        if not isinstance(payload, dict):
            return jsonify({'ok': False, 'errors': {'_body': 'The form could not be read. Please try again.'}}), 400

        bot = is_bot(payload)
        if bot:
            limiter.take(request, client_ip, stored=False)
            print(f'[intake] dropped a likely bot ({bot}); email_status would be skipped_bot', flush=True)
            return jsonify({'ok': True, 'ref': new_ref()}), 201

        record, errors = validate(payload)
        if errors:
            return jsonify({'ok': False, 'errors': errors}), 400

        over = limiter.take(request, client_ip)
        if over:
            return fail(429, over)
        conn = None
        held = False
        try:
            conn = get_conn()
            _ensure_ready(conn)
            fp = fingerprint(record)
            dup = find_recent_duplicate(conn, use_postgres, fp)
            if dup:
                # The page sent the same entry again (a retry after a slow
                # answer): same reference, nothing stored, no second email.
                print(f'[intake] same entry sent again within {DUPLICATE_MINUTES} minutes; '
                      f'answered with {dup}', flush=True)
                limiter.give_back(request, client_ip, copy=True)
                return jsonify({'ok': True, 'ref': dup}), 201
            n_day = stored_last_24h(conn, use_postgres)
            if n_day >= _env_int('INTAKE_HARD_CAP', 2000):
                limiter.give_back(request, client_ip)
                print('[intake] hard ceiling reached; entry refused', flush=True)
                return fail(429, 'We have had a lot of entries today. Please email it to '
                                 f'{SALES_EMAIL}, or try again later.')
            # Past the daily ceiling an entry is still kept, as held: no email
            # goes out, and a person reviews it in GET /api/intake.
            held = n_day >= _env_int('INTAKE_DAILY_CAP', 200)
            if held:
                print('[intake] daily ceiling passed; entry stored as held, no email', flush=True)
            row_id, ref, created = store(conn, use_postgres, record, held=held, fp=fp)
        except Exception as ex:
            limiter.give_back(request, client_ip)
            # Keep the entry in the logs so it can be keyed in by hand.
            print(f'[intake] STORE FAILED ({type(ex).__name__}: {ex}); entry follows\n'
                  + json.dumps(record, default=str), flush=True)
            return fail(503, f'We could not save this just now. Please try again, or email {SALES_EMAIL}.')
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if not held:
            _spawn(_after_store, row_id, ref, record, created)
        return jsonify({'ok': True, 'ref': ref}), 201

    @app.route('/api/intake', methods=['GET'])
    def api_intake_list():
        if not reader_ok():
            return jsonify({'error': 'forbidden',
                            'detail': 'Provide X-Admin-Token or X-Owner-Passcode. Venue entries hold '
                                      'contact details, so a rep sign-in does not open them.'}), 403
        try:
            limit = int(request.args.get('limit', 100))
        except (TypeError, ValueError):
            limit = 100
        limit = max(1, min(limit, 500))
        ph = '%s' if use_postgres else '?'
        conn = get_conn()
        try:
            _ensure_ready(conn)
            cur = conn.cursor()
            cur.execute(f"SELECT {', '.join(_READ_COLUMNS)} FROM customer_intake "
                        f'ORDER BY created_at DESC, id DESC LIMIT {ph}', (limit,))
            rows = [_row_dict(r) for r in cur.fetchall()]
            cur.close()
        finally:
            conn.close()
        if (request.args.get('format') or '').lower() == 'csv':
            stamp = datetime.now(timezone.utc).strftime('%Y%m%d')
            return Response(_csv(rows), mimetype='text/csv', headers={
                'Content-Disposition': f'attachment; filename="anu_venue_intake_{stamp}.csv"'})
        return jsonify({'count': len(rows), 'entries': rows})
