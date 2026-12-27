"""Brand applications: the brand program form on anuspirits.com posts here.

Someone with an idea, a liquid, a finished brand, a brand already selling or
spare production capacity tells us where they are starting from, what they
want help with and how to reach them. The entry is committed to
`brand_applications` first. Only then, in a background thread with its own
connection, is it emailed to sales@anuspirits.com. The applicant never waits
on email, and a failed email never loses an entry: `email_status` records
what happened (pending, retrying, sent, failed: <reason>, not_configured,
held), and a scheduler job sends again what did not go out, at growing gaps
for 30 days (retry_unsent_emails).

This is the sister of the venue form (intake.py) and borrows its checks by
import: the website origins it accepts, the size cap, the honeypot and the
minimum fill time, the limits per visitor and per connection, the daily hold,
the cleaning of text, the do-not-contact list and the sending itself (Brevo,
then Resend). The same settings (INTAKE_LIMIT_HOUR and the rest) apply to both
forms, and each form keeps its own count, so a busy day on one never closes
the other.

Past the daily ceiling (INTAKE_DAILY_CAP, 200) an entry is still stored, as
status 'held' with no email. Only the hard stop (INTAKE_HARD_CAP, 2000 in 24
hours) refuses. The very same entry sent again within 15 minutes answers with
the first reference and stores nothing new.

Public:  POST /api/public/brand-application
Readers: GET  /api/brand-applications    ?limit=N (max 500), ?format=csv
         The admin token or the owner passcode only: these are people's
         contact details and unpublished plans.

app.py calls register(app, ...) once, after intake.register(), which sets the
cross-origin headers for every /api/public/ address. No IP address is stored,
and nothing here deletes or overwrites an entry.
"""
import csv
import io
import json
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import intake

# -- Choice lists (the page sends keys; labels are for the email and CSV) ---
START = {
    'idea': 'An idea or a concept',
    'liquid': 'A liquid or a recipe',
    'brand_ready': 'A brand that is ready to launch',
    'selling_abroad': 'A brand selling outside Canada',
    'selling_canada': 'A brand selling in Canada that wants to grow',
    'maker': 'A maker with spare capacity',
}
DRINK = {
    'spirit': 'Spirit', 'wine': 'Wine', 'beer': 'Beer', 'cider': 'Cider',
    'rtd': 'Ready to drink', 'no_alcohol': 'No alcohol', 'not_sure': 'Not sure yet',
}
SERVICES = {
    'liquid': 'Liquid and recipe',
    'branding': 'Branding',
    'design': 'Design',
    'packaging': 'Packaging',
    'manufacturing': 'Manufacturing',
    'distribution': 'Distribution',
    'route_to_market': 'Route to market',
    'brand_profit': 'Brand and profit optimization',
    'brand_line': 'Brand line optimization',
    'new_lines': 'New brand lines',
    'diversification': 'Portfolio diversification',
}
# What the applicant is after, not where Anu works today.
MARKETS = {
    'ontario': 'Ontario',
    'rest_of_canada': 'Rest of Canada',
    'united_states': 'United States',
    'uk_europe': 'United Kingdom and Europe',
    'india': 'India',
    'middle_east': 'Middle East',
    'asia_pacific': 'Asia Pacific',
    'africa': 'Africa',
    'latin_america': 'Latin America and the Caribbean',
    'not_sure': 'Not sure yet',
}
TIMING = {
    'now': 'As soon as possible',
    'within_6_months': 'Within six months',
    'within_12_months': 'Six to twelve months',
    'over_a_year': 'More than a year away',
    'exploring': 'Just exploring',
}
# The applicant's own budget for the whole project, in Canadian dollars.
BUDGET = {
    'under_25k': 'Under $25,000',
    'from_25k': '$25,000 to $100,000',
    'from_100k': '$100,000 to $250,000',
    'over_250k': 'Over $250,000',
    'not_set': 'Not set yet',
    'rather_not_say': 'Rather not say',
}
HEARD = {
    'search': 'A search engine',
    'ai_assistant': 'An AI assistant such as ChatGPT, Claude or Gemini',
    'social': 'Social media',
    'referral': 'Someone told me about you',
    'event': 'An event or a tasting',
    'saw_brands': 'I saw your brands at the LCBO, a bar or a restaurant',
    'press': 'An article or a podcast',
    'other': 'Somewhere else',
}
# An idea or a recipe often has no company or brand name yet.
NO_COMPANY_YET = ('idea', 'liquid')

# The exact consent wording kept with every entry, and which boxes were
# ticked. The page shows these same words beside three unticked boxes. Any
# change to the wording, here or in the lines below it, needs a new
# CONSENT_VERSION. Consent to be contacted about the application and consent
# to updates are separate on purpose.
CONSENT_VERSION = 'brand-2026-12-27'
CONSENT_AGE_TEXT = 'I confirm I am 19 or older.'
CONSENT_CONTACT_TEXT = ('I agree that Anu Spirits Limited may contact me by email, phone, text '
                        'or WhatsApp about this application. I can withdraw this consent at any '
                        'time by writing to sales@anuspirits.com.')
CONSENT_UPDATES_TEXT = ('Please also send me occasional updates by email about Anu Spirits Limited, '
                        'its brands and its services. I can unsubscribe at any time by writing to '
                        'sales@anuspirits.com.')
# Also on the page, so also kept with the entry: who is asking, beside the
# boxes; two notices beside the story; and which privacy notice was linked.
SENDER_LINE = ('Anu Spirits Limited, 918-3100 Keele St, North York ON M3M 0E1, '
               '+1 (647) 819-0257, sales@anuspirits.com')
# Updates by email are off for now. Asking for that consent means showing a
# mailing address beside the box, and which address goes on a public page is
# the Director's call. While this is False the page has two boxes and the
# shorter line below, and an updates tick is ignored. To turn it on: set it to
# True, put the third box and SENDER_LINE on the page, use a new
# CONSENT_VERSION.
ASK_FOR_UPDATES = False
CONTACT_LINE = 'Anu Spirits Limited, +1 (647) 819-0257, sales@anuspirits.com'
NOTICE_SECRETS = ('Please do not send recipes, formulas, costings or anything confidential here. '
                  'Tell us what you want to build in a few plain sentences. If we both want to go '
                  'further, we can sign a confidentiality agreement first.')
NOTICE_IDEAS = ('We also develop our own brands and work with other producers, so we may already be '
                'working on something similar. Sending this form does not create a contract, a '
                'partnership or a duty of confidence, and it gives us no rights to your idea.')
PRIVACY_VERSION = 'brand-2026-12-27'

# Text limits, for the page's maxlength values too. Anything longer is
# refused with a 400 naming the field, never cut without a word.
CAPS = {
    'name': 120, 'company': 160, 'email': 254, 'phone': 40, 'country': 80, 'region': 80,
    'link': 200, 'markets_note': 200, 'heard_note': 160, 'story': 2500,
}

SENDER_NAME = 'Anu Spirits brand applications'
# Minutes to wait after each failed try; the last one repeats, once a day.
RETRY_GAPS_MIN = (10, 15, 30, 60, 120, 240, 480, 1440)

limiter = intake._TwoLimits()  # this form's own counts, same limits as the venue form


# -- Validation -------------------------------------------------------------
def _text(payload, key, errors, multiline=False):
    """Text the applicant typed. Over the limit is an error that names the
    field, never a silent cut."""
    s = intake._s(payload.get(key), None, multiline)
    if len(s) > CAPS[key]:
        errors[key] = f'Please shorten this to {CAPS[key]:,} characters or fewer.'
        return ''
    return s


def _choice(payload, key, allowed, errors, message):
    """One key from a list, or blank."""
    k = payload.get(key)
    if k is None or k == '':
        return ''
    if not isinstance(k, str) or k not in allowed:
        errors[key] = message
        return ''
    return k


def _email(payload, errors):
    s = _text(payload, 'email', errors)
    email, err = intake._email(s)
    if err:
        errors['email'] = err
    return email


def _phone(payload, errors):
    s = _text(payload, 'phone', errors)
    # "416 555 0100, ext 204" is one number, so that comma goes first.
    s = re.sub(r'(?i)\s*[;,]\s*(?=(?:ext\.?|x)\s*\d)', ' ', s)
    if re.search(r'[;,/]', s):
        # intake keeps the first of several numbers; here nothing is dropped.
        errors['phone'] = 'One phone number, please.'
        return ''
    phone, err = intake._phone(s)
    if err:
        errors['phone'] = err
    return phone


def _link(payload, errors):
    """A web address, a social handle or a few words, kept as typed. It is
    only ever shown as text; an address that could run code is refused."""
    s = _text(payload, 'link', errors)
    if re.match(r'(?i)(javascript|vbscript|data|file|blob)\s*:', s):
        errors['link'] = 'Check the website or social address.'
        return ''
    return s


_REQUIRED = (
    ('start', 'Choose where you are starting from.'),
    ('drink', 'Choose at least one kind of drink, or Not sure yet.'),
    ('services', 'Choose at least one thing you want help with.'),
    ('name', 'Add your name.'),
    ('email', 'Add your email address.'),
    ('country', 'Add your country.'),
    ('markets', 'Choose at least one market, or Not sure yet.'),
    ('timing', 'Choose your timing.'),
    ('story', 'Tell us about it in your own words. A few lines are enough.'),
    ('consent_age', 'Please confirm you are 19 or older.'),
    ('consent_contact', 'Please agree that we may contact you, so we can reply.'),
)


def validate(payload):
    """Returns (record, errors). `errors` maps a field, such as 'email', to a
    plain message for the page."""
    errors = {}
    messages = dict(_REQUIRED)
    record = {
        'start': _choice(payload, 'start', START, errors, messages['start']),
        'drink': intake._keys(payload.get('drink'), DRINK, 'drink', errors),
        'services': intake._keys(payload.get('services'), SERVICES, 'services', errors),
        'name': _text(payload, 'name', errors),
        'company': _text(payload, 'company', errors),
        'email': _email(payload, errors),
        'phone': _phone(payload, errors),
        'country': _text(payload, 'country', errors),
        'region': _text(payload, 'region', errors),
        'link': _link(payload, errors),
        'markets': intake._keys(payload.get('markets'), MARKETS, 'markets', errors),
        'markets_note': _text(payload, 'markets_note', errors),
        'timing': _choice(payload, 'timing', TIMING, errors, messages['timing']),
        'budget': _choice(payload, 'budget', BUDGET, errors, 'Choose a budget from the list, or leave it out.'),
        'heard': _choice(payload, 'heard', HEARD, errors, 'Choose how you heard of us from the list, or leave it out.'),
        'heard_note': _text(payload, 'heard_note', errors),
        'story': _text(payload, 'story', errors, multiline=True),
        'consent_age': payload.get('consent_age') is True,
        'consent_contact': payload.get('consent_contact') is True,
        'consent_updates': ASK_FOR_UPDATES and payload.get('consent_updates') is True,
        'source': intake._tag(payload.get('source')),
    }
    for key, message in _REQUIRED:
        if not record[key]:
            errors.setdefault(key, message)
    if not record['company'] and record['start'] and record['start'] not in NO_COMPANY_YET:
        errors.setdefault('company', 'Add your company or brand name.')
    return record, errors


def who_is_asking():
    """The line beside the boxes: with a mailing address only when the page
    asks for consent to updates."""
    return SENDER_LINE if ASK_FOR_UPDATES else CONTACT_LINE


def consent_text(updates):
    """What the page said and which boxes were ticked, word for word."""
    third = f"{'Ticked' if updates else 'Left blank'}: {CONSENT_UPDATES_TEXT} " if ASK_FOR_UPDATES else ''
    return (f'[{CONSENT_VERSION}] Ticked: {CONSENT_AGE_TEXT} Ticked: {CONSENT_CONTACT_TEXT} {third}'
            f'Shown beside the boxes: {who_is_asking()}. Shown beside the story: {NOTICE_SECRETS} {NOTICE_IDEAS} '
            f'Privacy notice linked: {PRIVACY_VERSION}.')


# -- Storage ----------------------------------------------------------------
_TEXTS = ('start', 'name', 'company', 'email', 'phone', 'country', 'region', 'link', 'markets_note',
          'timing', 'budget', 'heard', 'heard_note', 'story', 'source')
_LISTS = ('drink', 'services', 'markets')              # stored as <key>_json
_FLAGS = ('consent_age', 'consent_contact', 'consent_updates')

# Every column the code writes, with its type. ensure_schema adds any that an
# older copy of the table lacks, so a later column only needs a line here.
_COLUMNS = (
    ('ref', 'TEXT UNIQUE NOT NULL'),
    ('created_at', 'TIMESTAMP'),
    ('start', "TEXT DEFAULT ''"),
    ('drink_json', "TEXT DEFAULT '[]'"),
    ('services_json', "TEXT DEFAULT '[]'"),
    ('name', "TEXT DEFAULT ''"),
    ('company', "TEXT DEFAULT ''"),
    ('email', "TEXT DEFAULT ''"),
    ('phone', "TEXT DEFAULT ''"),
    ('country', "TEXT DEFAULT ''"),
    ('region', "TEXT DEFAULT ''"),
    ('link', "TEXT DEFAULT ''"),
    ('markets_json', "TEXT DEFAULT '[]'"),
    ('markets_note', "TEXT DEFAULT ''"),
    ('timing', "TEXT DEFAULT ''"),
    ('budget', "TEXT DEFAULT ''"),
    ('heard', "TEXT DEFAULT ''"),
    ('heard_note', "TEXT DEFAULT ''"),
    ('story', "TEXT DEFAULT ''"),
    ('consent_age', 'INTEGER DEFAULT 0'),
    ('consent_contact', 'INTEGER DEFAULT 0'),
    ('consent_updates', 'INTEGER DEFAULT 0'),
    ('consent_text', "TEXT DEFAULT ''"),
    ('source', "TEXT DEFAULT ''"),
    ('email_status', "TEXT DEFAULT 'pending'"),
    ('email_sent_at', 'TIMESTAMP'),
    ('email_tries', 'INTEGER DEFAULT 0'),
    ('email_next_try_at', 'TIMESTAMP'),
    ('status', "TEXT DEFAULT 'new'"),
    ('fingerprint', "TEXT DEFAULT ''"),
)
_READ_COLUMNS = ('id',) + tuple(name for name, _kind in _COLUMNS)

_deps = {}
_ready = {'schema': False}
_save_lock = threading.Lock()


def _execute(conn, sql, params=()):
    """Runs one statement, written with ? marks, on either engine. Returns
    the cursor."""
    cur = conn.cursor()
    cur.execute(sql.replace('?', '%s') if _deps['use_postgres'] else sql, params)
    return cur


def _close(conn):
    try:
        if conn is not None:
            conn.close()
    except Exception:
        pass


def _stamp(when):
    return when.strftime('%Y-%m-%d %H:%M:%S')


def ensure_schema(conn):
    """Creates the table when it is missing and adds any column it lacks.
    Safe to run any number of times, on both engines; never touches a row."""
    pg = _deps['use_postgres']
    pk = 'BIGSERIAL PRIMARY KEY' if pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    declared = ', '.join(f'{name} {kind}' for name, kind in _COLUMNS)
    _execute(conn, f'CREATE TABLE IF NOT EXISTS brand_applications (id {pk}, {declared})').close()
    cur = _execute(conn, 'SELECT * FROM brand_applications LIMIT 0')
    have = {column[0] for column in cur.description}
    cur.close()
    for name, kind in _COLUMNS:
        if name not in have:
            _execute(conn, 'ALTER TABLE brand_applications ADD COLUMN '
                           f"{'IF NOT EXISTS ' if pg else ''}{name} {kind}").close()
    for name in ('created_at', 'fingerprint'):
        _execute(conn, f'CREATE INDEX IF NOT EXISTS idx_brand_applications_{name} '
                       f'ON brand_applications({name})').close()
    conn.commit()


def _ensure_ready(conn):
    if not _ready['schema']:
        ensure_schema(conn)
        _ready['schema'] = True


def new_ref():
    return 'APP-' + ''.join(secrets.choice(intake._REF_ALPHABET) for _ in range(6))


def find_recent_duplicate(conn, fp):
    """The ref of the same entry stored in the last 15 minutes, else None."""
    since = intake._utc_now() - timedelta(minutes=intake.DUPLICATE_MINUTES)
    cur = _execute(conn, 'SELECT ref FROM brand_applications WHERE fingerprint = ? AND created_at >= ? '
                         'ORDER BY id DESC LIMIT 1', (fp, _stamp(since)))
    row = cur.fetchone()
    cur.close()
    return row[0] if row else None


def stored_last_24h(conn):
    since = intake._utc_now() - timedelta(hours=24)
    cur = _execute(conn, 'SELECT COUNT(*) FROM brand_applications WHERE created_at >= ?', (_stamp(since),))
    n = int(cur.fetchone()[0] or 0)
    cur.close()
    return n


def store(conn, record, held=False, fp=''):
    """Inserts and commits one entry. Returns (row_id, ref, created_at). A
    held entry (past the daily ceiling) is kept but never emailed."""
    created = intake._utc_now()
    row = {key: record[key] for key in _TEXTS}
    row.update({f'{key}_json': intake._j(record[key]) for key in _LISTS})
    row.update({key: 1 if record[key] else 0 for key in _FLAGS})
    row.update({
        'created_at': _stamp(created),
        'consent_text': consent_text(record['consent_updates']),
        'email_status': 'held' if held else 'pending',
        'status': 'held' if held else 'new',
        # If the send is lost to a restart, the retry job takes it from here.
        'email_next_try_at': (None if held else
                              _stamp(created + timedelta(minutes=intake.EMAIL_RETRY_AFTER_MIN))),
        'fingerprint': fp,
    })
    sql = (f"INSERT INTO brand_applications (ref, {', '.join(row)}) VALUES ({', '.join('?' * (len(row) + 1))})"
           + (' RETURNING id' if _deps['use_postgres'] else ''))
    for attempt in range(4):
        ref = new_ref()
        try:
            cur = _execute(conn, sql, (ref,) + tuple(row.values()))
            row_id = cur.fetchone()[0] if _deps['use_postgres'] else cur.lastrowid
            conn.commit()
            cur.close()
            return row_id, ref, created
        except Exception as ex:
            try:
                conn.rollback()
            except Exception:
                pass
            # Only a clash on the ref itself is worth another try with a new
            # one; anything else is a real fault.
            text = str(ex).lower()
            if attempt == 3 or 'unique' not in text or 'ref' not in text:
                raise


def save(record):
    """Keeps one entry, or finds the same one sent minutes ago. Returns
    (outcome, ref, row_id, created_at). The outcomes: 'new'; 'held', kept past
    the daily ceiling; 'again', the same entry a second time; 'full', past
    the hard stop and refused."""
    fp = intake.fingerprint(record)
    conn = _deps['get_conn']()
    # One at a time, so a copy that arrives while the first is still being
    # saved is seen as a copy. The server runs as a single process.
    locked = _save_lock.acquire(timeout=10)
    try:
        _ensure_ready(conn)
        ref = find_recent_duplicate(conn, fp)
        if ref:
            return 'again', ref, None, None
        today = stored_last_24h(conn)
        if today >= intake._env_int('INTAKE_HARD_CAP', 2000):
            return 'full', None, None, None
        held = today >= intake._env_int('INTAKE_DAILY_CAP', 200)
        row_id, ref, created = store(conn, record, held=held, fp=fp)
        return 'held' if held else 'new', ref, row_id, created
    finally:
        if locked:
            _save_lock.release()
        _close(conn)


def _row_dict(row):
    """A stored row with the same keys the page sends, so an email sent again
    later is built exactly like the first one."""
    d = dict(zip(_READ_COLUMNS, row))
    for key in _LISTS:
        try:
            d[key] = json.loads(d.pop(f'{key}_json') or '[]')
        except (TypeError, ValueError):
            d[key] = []
    for key in _FLAGS:
        d[key] = bool(d.get(key))
    for key in ('created_at', 'email_sent_at', 'email_next_try_at'):
        if hasattr(d.get(key), 'isoformat'):
            d[key] = d[key].isoformat(sep=' ')
    d['email_tries'] = int(d.get('email_tries') or 0)
    d.pop('fingerprint', None)  # only for spotting a resend; no use to a reader
    return d


# -- Email ------------------------------------------------------------------
def _label(table, key):
    # An older entry survives a key that later leaves the list.
    return table.get(key or '', key or '')


def _labels(table, keys):
    return [_label(table, key) for key in keys or []]


def reply_address(record):
    """The applicant's email as the reply-to, only when it is plain enough
    that the mail service can never refuse the email to sales over it."""
    email = record.get('email') or ''
    return email if intake._PLAIN_EMAIL.match(email) else ''


def build_email(record, ref, received_utc, optouts=None):
    """Returns (subject, html_body, text_body), made for a phone: who, where
    they start, what they want, their words, one tap to reply, the reference.

    Every value is escaped. Nothing in it is tracked: no picture, no web
    link, and the applicant's site is shown as plain text without https://,
    so the mail service has no link to rewrite."""
    e = intake._e
    name = record.get('name') or 'No name given'
    company = record.get('company') or ''
    email = record.get('email') or ''
    phone = record.get('phone') or ''
    place = ', '.join(x for x in (record.get('region'), record.get('country')) if x)
    site = re.sub(r'(?i)^https?://', '', record.get('link') or '')
    received = f'Received {intake._toronto(received_utc)}'
    subject = f'New brand application: {company or name}'
    if record.get('country'):
        subject += f", {record['country']}"
    subject = ' '.join(subject.split())[:200]

    start = _label(START, record.get('start'))
    drinks = ', '.join(_labels(DRINK, record.get('drink')))
    services = _labels(SERVICES, record.get('services'))
    budget = _label(BUDGET, record.get('budget'))
    wants = [
        ('Markets', ', '.join(_labels(MARKETS, record.get('markets')))),
        ('About the markets', record.get('markets_note')),
        ('Timing', _label(TIMING, record.get('timing'))),
        ('Their own budget', f'{budget} (Canadian dollars)' if '$' in budget else budget or 'Not answered'),
    ]
    file_notes = [
        ('Heard of us through', _label(HEARD, record.get('heard')) or 'Not answered'),
        ('They added', record.get('heard_note')),
        ('Came in from', record.get('source')),
        ('Consent', f'{name} confirmed they are 19 or older and agreed that we may contact them about '
                    f'this application. Wording on file: {CONSENT_VERSION}.'),
        ('Updates by email', 'Yes, they asked for them.' if record.get('consent_updates') else
                             'No. Write to them about this application only.'),
    ]
    if reply_address(record):
        reply_hint = f'A plain reply to this email also goes to {name}.'
    else:
        reply_hint = f'Use the address above to answer {name}. A plain reply to this email comes back to us.'
    stop = intake._optout_lines(optouts)

    # ---- plain text ----
    def facts(pairs):
        return [f'{label}: {value}' for label, value in pairs if value]

    t = [f'New brand application {ref}', received, '', 'WHO', name]
    t += [x for x in (company, place) if x]
    t += facts([('Email', email), ('Phone', phone), ('Website or social', site)])
    if stop:
        t += ['', 'ON THE DO-NOT-CONTACT LIST'] + stop
    t += ['', 'WHERE THEY START', start] + facts([('Drink', drinks)])
    t += ['', 'WHAT THEY WANT HELP WITH'] + [f'- {x}' for x in services] + facts(wants)
    t += ['', 'IN THEIR WORDS', record.get('story') or '']
    t += ['', 'TO REPLY', f'Write to {email}. {reply_hint}']
    t += ['', 'ON FILE'] + facts(file_notes)
    t += ['', f'Reference {ref}']
    text_body = '\n'.join(t)

    # ---- HTML ----
    navy, gold, cream, paper = '#060c18', '#d8ad58', '#f3eccf', '#f7f2e9'
    ink, dim, bronze = '#11112a', '#4d4d5e', '#8e5e1c'
    head_font = "'Cormorant Garamond', Georgia, 'Times New Roman', serif"
    body_font = "Outfit, 'Helvetica Neue', Helvetica, Arial, sans-serif"

    def section(title, inner):
        return (f'<tr><td style="padding:18px 20px 16px;border-top:1px solid #e6dcc4;font-family:{body_font};'
                f'font-size:16px;line-height:1.5;color:{ink};word-break:break-word;">'
                f'<div style="font-size:14px;font-weight:600;color:{bronze};padding-bottom:4px;">{e(title)}</div>'
                f'{inner}</td></tr>')

    def html_facts(pairs):
        return ''.join(f'<div style="padding-top:4px;"><span style="color:{dim};">{e(label)}:</span> {value}</div>'
                       for label, value in pairs if value)

    def escaped(pairs):
        return [(label, e(value) if value else '') for label, value in pairs]

    def button(href, label, solid):
        look = (f'background:{gold};color:{navy};border:1px solid {gold};' if solid
                else f'background:#ffffff;color:{navy};border:1px solid {navy};')
        return (f'<a href="{e(href)}" style="display:block;margin-top:10px;padding:15px 16px;border-radius:6px;{look}'
                f'font-size:17px;font-weight:600;line-height:1.3;text-align:center;text-decoration:none;">{e(label)}</a>')

    # Percent-encoded, so an address holding ? or & can never add a second
    # recipient or its own text to the link.
    mailto = f"mailto:{quote(email, safe='@')}"
    subject_for_them = quote(f'Your application to Anu Spirits, {ref}')
    # An extension is not part of the number a phone dials.
    dial = intake.phone_digits(re.split(r'(?i)\s*(?:ext\.?|x)\s*\d', phone)[0])

    link_style = f'color:{navy};'
    who = html_facts([
        ('Email', f'<a href="{e(mailto)}" style="{link_style}">{e(email)}</a>' if email else ''),
        ('Phone', f'<a href="tel:{e(dial)}" style="{link_style}">{e(phone)}</a>' if phone else ''),
        ('Website or social', e(site)),
    ])
    warning = ''.join(f'<div style="margin-top:6px;padding:10px 12px;background:#fbeaea;border-left:3px solid #a33333;">'
                      f'{e(x)}</div>' for x in stop)
    asked = ''.join(f'<li style="margin:3px 0;">{e(x)}</li>' for x in services)
    buttons = button(f'{mailto}?subject={subject_for_them}', f'Reply to {name}', True) if email else ''
    if dial:
        buttons += button(f'tel:{dial}', f'Call {phone}', False)

    body = ''.join([
        section('How to reach them', who),
        section('On the do-not-contact list', warning) if warning else '',
        section('Where they start', f'<div style="font-size:18px;">{e(start)}</div>'
                                    + html_facts(escaped([('Drink', drinks)]))),
        section('What they want help with', f'<ul style="margin:4px 0 6px 20px;padding:0;">{asked}</ul>'
                                            + html_facts(escaped(wants))),
        section('In their words', f'<div style="margin-top:4px;padding:12px 14px;background:{paper};'
                                  f'border-left:3px solid {gold};white-space:pre-wrap;">{e(record.get("story"))}</div>'),
        section('Reply', buttons + f'<div style="padding-top:10px;font-size:14px;color:{dim};">{e(reply_hint)}</div>'),
        section('On file', f'<div style="font-size:14px;">{html_facts(escaped(file_notes))}</div>'),
    ])
    html_body = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{e(subject)}</title></head>'
        f'<body style="margin:0;padding:0;background:{paper};">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{paper};">'
        '<tr><td align="center" style="padding:12px 8px 24px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:600px;background:#ffffff;border-radius:8px;overflow:hidden;text-align:left;">'
        f'<tr><td style="background:{navy};padding:20px;font-family:{body_font};color:{cream};word-break:break-word;">'
        f'<div style="font-size:14px;color:{gold};">New brand application</div>'
        f'<div style="font-family:{head_font};font-size:30px;line-height:1.15;padding:4px 0;">{e(name)}</div>'
        + ''.join(f'<div style="font-size:17px;line-height:1.4;">{e(x)}</div>' for x in (company, place) if x)
        + f'<div style="font-size:14px;line-height:1.4;padding-top:8px;">{e(received)}</div></td></tr>'
        f'{body}'
        f'<tr><td style="padding:16px 20px 20px;border-top:1px solid #e6dcc4;font-family:{body_font};font-size:16px;'
        f'color:{ink};">Reference <strong>{e(ref)}</strong></td></tr>'
        '</table></td></tr></table></body></html>'
    )
    return subject, html_body, text_body


# -- Sending ----------------------------------------------------------------
def _spawn(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True, name='brand-application-email').start()


def _next_try(tries):
    """When to try again after this many failed tries."""
    gap = RETRY_GAPS_MIN[min(max(tries, 1), len(RETRY_GAPS_MIN)) - 1]
    return _stamp(intake._utc_now() + timedelta(minutes=gap))


def _record_send(conn, row_id, status, tries):
    """Writes down how a send went. `tries` counts this one."""
    sent_at = next_try = None
    if status == 'sent':
        sent_at = _stamp(intake._utc_now())
    elif status == 'not_configured':
        tries -= 1  # nothing was tried; the job sends it once a key is set
        next_try = _stamp(intake._utc_now())
    else:
        next_try = _next_try(tries)
    _execute(conn, 'UPDATE brand_applications SET email_status = ?, email_sent_at = ?, email_tries = ?, '
                   'email_next_try_at = ? WHERE id = ?', (status, sent_at, tries, next_try, row_id)).close()
    conn.commit()


def _deliver(conn, row_id, ref, record, created, tries):
    """Checks the do-not-contact list, emails sales, records the outcome.
    Returns the email_status."""
    optouts = intake.suppressed_contacts(conn, _deps['use_postgres'], [
        {'name': record.get('name'), 'email': record.get('email'), 'mobile': record.get('phone')}])
    conn.commit()  # so no transaction stays open while the email goes out
    subject, html_body, text_body = build_email(record, ref, created, optouts)
    status = intake.send_email(subject, html_body, text_body, reply_address(record), sender_name=SENDER_NAME)
    _record_send(conn, row_id, status, tries)
    return status


def _send_failed(conn, row_id, ref, ex, tries):
    """A fault in our own step, not at the mail service. If even this cannot
    be written, the row keeps its next try time and the job finds it."""
    print(f'[brand] email step failed for {ref}: {ex}', flush=True)
    try:
        conn.rollback()
        _record_send(conn, row_id, f'failed: {type(ex).__name__}'[:120], tries)
    except Exception:
        pass


def _after_store(row_id, ref, record, created):
    """Background: email sales and record the outcome. Own connection."""
    conn = None
    try:
        conn = _deps['get_conn']()
        _deliver(conn, row_id, ref, record, created, tries=1)
    except Exception as ex:
        _send_failed(conn, row_id, ref, ex, tries=1)
    finally:
        _close(conn)


def retry_unsent_emails(limit=10):
    """Scheduler job, every 15 minutes (app.py adds it): sends again each
    entry whose email to sales did not go out and whose next try is due. That
    is a failed send, a send lost to a restart, or 'not_configured' once an
    email key is set. Held entries are never sent. Each row is claimed first
    with a conditional UPDATE on its try count, so two runs can never both
    send it. The gaps grow to one day, and the tries go on for 30 days
    (INTAKE_RETRY_DAYS); the entry itself always stays. Returns the number
    sent."""
    if not _deps or not intake.email_configured():
        return 0
    now = intake._utc_now()
    since = now - timedelta(days=intake._env_int('INTAKE_RETRY_DAYS', 30))
    unsent = "COALESCE(email_status, 'pending') NOT IN ('sent', 'held')"
    sent = 0
    conn = None
    try:
        conn = _deps['get_conn']()
        _ensure_ready(conn)
        cur = _execute(conn, f"SELECT {', '.join(_READ_COLUMNS)} FROM brand_applications "
                             f'WHERE {unsent} AND created_at >= ? AND COALESCE(email_next_try_at, created_at) <= ? '
                             'ORDER BY COALESCE(email_next_try_at, created_at), id LIMIT ?',
                       (_stamp(since), _stamp(now), int(limit)))
        rows = [_row_dict(r) for r in cur.fetchall()]
        cur.close()
        for d in rows:
            tries = d['email_tries'] + 1
            cur = _execute(conn, "UPDATE brand_applications SET email_status = 'retrying', email_tries = ?, "
                                 f'email_next_try_at = ? WHERE id = ? AND COALESCE(email_tries, 0) = ? AND {unsent}',
                           (tries, _next_try(tries), d['id'], d['email_tries']))
            claimed = cur.rowcount == 1
            conn.commit()
            cur.close()
            if not claimed:
                continue
            try:
                status = _deliver(conn, d['id'], d['ref'], d, intake._created_dt(d['created_at']), tries)
                print(f"[brand] email try {tries} for {d['ref']}: {status}", flush=True)
                sent += 1 if status == 'sent' else 0
            except Exception as ex:
                _send_failed(conn, d['id'], d['ref'], ex, tries)
    except Exception as ex:
        print(f'[brand] email retry run failed: {ex}', flush=True)
    finally:
        _close(conn)
    return sent


def backup_summary(table):
    """One line for the nightly backup email, counted from the
    brand_applications rows the backup already holds."""
    if not isinstance(table, dict) or 'rows' not in table:
        return ''
    states = [(r.get('email_status') or '') for r in table.get('rows') or []]
    held = states.count('held')
    unsent = len(states) - held - states.count('sent')
    return (f'Brand applications: {len(states)} stored, {unsent} not yet emailed to sales, '
            f'{held} held past the daily ceiling (GET /api/brand-applications lists them).')


# -- Reading and wiring -----------------------------------------------------
def _csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['ref', 'received_utc', 'status', 'starting_from', 'drink', 'help_wanted', 'name', 'company',
                'email', 'phone', 'country', 'region', 'website_or_social', 'markets', 'markets_note', 'timing',
                'budget', 'heard_through', 'heard_note', 'story', 'consent_age', 'consent_contact',
                'consent_updates', 'source', 'email_status', 'email_sent_at', 'consent_text'])
    for d in rows:
        w.writerow([intake._csv_cell(x) for x in (
            d['ref'], d['created_at'], d['status'], _label(START, d['start']),
            '; '.join(_labels(DRINK, d['drink'])), '; '.join(_labels(SERVICES, d['services'])),
            d['name'], d['company'], d['email'], d['phone'], d['country'], d['region'], d['link'],
            '; '.join(_labels(MARKETS, d['markets'])), d['markets_note'], _label(TIMING, d['timing']),
            _label(BUDGET, d['budget']), _label(HEARD, d['heard']), d['heard_note'], d['story'],
            *('yes' if d[key] else 'no' for key in _FLAGS),
            d['source'], d['email_status'], d['email_sent_at'], d['consent_text'])])
    return buf.getvalue()


def register(app, *, get_conn, use_postgres, reader_ok, client_ip):
    """Wires the two routes into `app`. Call it after intake.register().
    get_conn: () -> a new DB connection (tuple rows) the caller may close.
    reader_ok: () -> bool, who may read the entries. client_ip: () -> str."""
    from flask import Response, jsonify, request

    _deps.update(get_conn=get_conn, use_postgres=use_postgres)
    _ready['schema'] = False  # a fresh app (or a test reload) may point at a new database
    conn = None
    try:
        conn = get_conn()
        _ensure_ready(conn)
    except Exception as ex:
        print(f'[brand] schema deferred to first use: {ex}', flush=True)
    finally:
        _close(conn)

    def refuse(status, message):
        return jsonify({'ok': False, 'error': message}), status

    def unreadable(message):
        return jsonify({'ok': False, 'errors': {'_body': message}}), 400

    @app.route('/api/public/brand-application', methods=['POST', 'OPTIONS'])
    def api_public_brand_application():
        origin = (request.headers.get('Origin') or '').strip()
        if request.method == 'OPTIONS':
            return ('', 204) if intake.origin_allowed(origin) else ('', 403)
        if origin and not intake.origin_allowed(origin):
            return refuse(403, 'This form only takes applications from anuspirits.com.')
        over = limiter.check(request, client_ip)
        if over:
            return refuse(429, over)
        too_large = 'That application is too large. Please shorten your story and try again.'
        if request.content_length is not None and request.content_length > intake.MAX_BODY:
            return refuse(413, too_large)
        raw = request.stream.read(intake.MAX_BODY + 1)
        if len(raw) > intake.MAX_BODY:
            return refuse(413, too_large)
        if request.mimetype != 'application/json':
            return unreadable('Send the form as JSON.')
        try:
            payload = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            return unreadable('The form could not be read. Please try again.')

        bot = intake.is_bot(payload)
        if bot:
            limiter.take(request, client_ip, stored=False)
            print(f'[brand] dropped a likely bot ({bot}); nothing stored', flush=True)
            return jsonify({'ok': True, 'ref': new_ref()}), 201

        record, errors = validate(payload)
        if errors:
            return jsonify({'ok': False, 'errors': errors}), 400
        over = limiter.take(request, client_ip)
        if over:
            return refuse(429, over)
        try:
            outcome, ref, row_id, created = save(record)
        except Exception as ex:
            limiter.give_back(request, client_ip)
            # Kept in the log, so a person can still key the entry in by hand.
            print(f'[brand] STORE FAILED ({type(ex).__name__}: {ex}); entry follows\n'
                  + json.dumps(record, default=str), flush=True)
            return refuse(503, f'We could not save this just now. Please try again, or email {intake.SALES_EMAIL}.')
        if outcome == 'full':
            limiter.give_back(request, client_ip)
            print('[brand] hard ceiling reached; entry refused', flush=True)
            return refuse(429, 'We have had a lot of applications today. Please email yours to '
                               f'{intake.SALES_EMAIL}, or try again later.')
        if outcome == 'again':
            limiter.give_back(request, client_ip, copy=True)
        if outcome == 'new':
            try:
                _spawn(_after_store, row_id, ref, record, created)
            except RuntimeError as ex:  # no thread to spare: the entry is safe and the job sends it
                print(f'[brand] email for {ref} left to the retry job: {ex}', flush=True)
        else:
            print(f'[brand] {ref}: ' + ('daily ceiling passed, stored as held, no email' if outcome == 'held'
                                        else 'the same entry sent again, answered with its first reference'),
                  flush=True)
        return jsonify({'ok': True, 'ref': ref}), 201

    @app.route('/api/brand-applications', methods=['GET'])
    def api_brand_applications():
        if not reader_ok():
            return jsonify({'error': 'forbidden',
                            'detail': 'Provide X-Admin-Token or X-Owner-Passcode. Applications hold contact '
                                      'details and private plans, so a rep sign-in does not open them.'}), 403
        try:
            limit = int(request.args.get('limit', 100))
        except (TypeError, ValueError):
            limit = 100
        conn = _deps['get_conn']()
        try:
            _ensure_ready(conn)
            cur = _execute(conn, f"SELECT {', '.join(_READ_COLUMNS)} FROM brand_applications "
                                 'ORDER BY created_at DESC, id DESC LIMIT ?', (max(1, min(limit, 500)),))
            rows = [_row_dict(r) for r in cur.fetchall()]
            cur.close()
        finally:
            _close(conn)
        if (request.args.get('format') or '').lower() == 'csv':
            stamp = datetime.now(timezone.utc).strftime('%Y%m%d')
            return Response(_csv(rows), mimetype='text/csv', headers={
                'Content-Disposition': f'attachment; filename="anu_brand_applications_{stamp}.csv"'})
        return jsonify({'count': len(rows), 'entries': rows})
