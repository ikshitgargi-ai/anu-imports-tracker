"""Brand applications from anuspirits.com: an entry is stored before any email
is tried, a failed email is sent again until it lands, text over a limit is
refused by name, bots store nothing, a flood is held rather than refused,
and only the admin token or the owner passcode can read the entries. The
partner form next door keeps its own limits and its own sender."""
import html
import importlib.util
import itertools
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta

import pytest

ROOT = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, ROOT)

URL = '/api/public/brand-application'
ORIGIN = 'https://anuspirits.com'
ADMIN = 'test-admin-token-brand'
NOW = datetime(2026, 12, 27, 6, 5)  # 1:05 am in Toronto

# House rule words that never reach sales or the page. Written in two halves,
# so a search of the code for them only ever finds a real use.
BANNED = [a + b for a, b in (
    ('del', 've'), ('seam', 'less'), ('ele', 'vate'), ('un', 'lock'), ('har', 'ness'), ('rob', 'ust'),
    ('tape', 'stry'), ('vib', 'rant'), ('testa', 'ment'), ('land', 'scape'), ('bust', 'ling'),
    ('lever', 'age'), ('cur', 'ated'), ('world', '-class'), ('one', '-stop'))]
DASHES = ('\u2014', '\u2013')


@pytest.fixture(scope='module')
def app_module():
    names = ('DB_DIR', 'DATABASE_URL', 'RESEND_API_KEY', 'BREVO_API_KEY', 'ADMIN_TOKEN', 'SALVAGE_RESTORE_DISABLED')
    saved = {k: os.environ.pop(k, None) for k in names}
    os.environ['DB_DIR'] = tempfile.mkdtemp(prefix='brand_')
    os.environ['SALVAGE_RESTORE_DISABLED'] = '1'
    for m in list(sys.modules):
        if m == 'app' or m.startswith('app.'):
            del sys.modules[m]
    spec = importlib.util.spec_from_file_location('app', os.path.join(ROOT, 'app.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    for k, v in saved.items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
    for m in list(sys.modules):
        if m == 'app' or m.startswith('app.'):
            del sys.modules[m]


@pytest.fixture
def brand(app_module, monkeypatch):
    mod = app_module.brand_applications
    mod.limiter.reset()
    app_module.intake.limiter.reset()
    # Run the email step inline so its outcome can be asserted.
    monkeypatch.setattr(mod, '_spawn', lambda fn, *args: fn(*args))
    monkeypatch.setattr(app_module.intake, '_spawn', lambda fn, *args: fn(*args))
    for name in ('RESEND_API_KEY', 'BREVO_API_KEY', 'INTAKE_EMAIL_TO', 'INTAKE_EMAIL_FROM'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('ADMIN_TOKEN', ADMIN)
    monkeypatch.setenv('INTAKE_RETRY_SECONDS', '0')
    return mod


@pytest.fixture
def client(app_module, brand):
    return app_module.app.test_client()


class _Resp:
    def __init__(self, code):
        self.status_code = code


@pytest.fixture
def mail(app_module, brand, monkeypatch):
    """A set key and a stand-in for the mail service. `mail.sent` holds what
    it was given; `mail.code` is what it answers."""
    class Mail:
        sent = []
        code = 201

        def about(self, ref):
            return [m for m in self.sent if ref in m['textContent']]

    box = Mail()
    box.sent = []

    def post(url, **kw):
        assert url == 'https://api.brevo.com/v3/smtp/email'
        box.sent.append(kw['json'])
        return _Resp(box.code)

    monkeypatch.setenv('BREVO_API_KEY', 'xkeysib-test')
    monkeypatch.setattr(app_module.intake, '_http_post', post)
    return box


_seq = itertools.count(1)


def _payload(**over):
    """A complete application no earlier test sent, so the 15 minute resend
    check never answers it with an earlier reference."""
    p = {
        'start': 'selling_abroad', 'drink': ['spirit', 'rtd'],
        'services': ['distribution', 'route_to_market', 'packaging'],
        'name': 'Priya Shah', 'company': 'Saffron Spirits', 'email': 'priya@saffron.example.com',
        'phone': '+91 98765 43210', 'country': 'India', 'region': 'Goa',
        'link': 'https://www.saffron.example.com/story', 'markets': ['ontario', 'united_states'],
        'markets_note': 'Ontario first.', 'timing': 'within_6_months', 'budget': 'from_25k',
        'heard': 'ai_assistant', 'heard_note': 'Asked about feni.',
        'story': f'We make a cashew spirit.\n\nTwo stills, one family. [{next(_seq)}-{time.time()}]',
        'consent_age': True, 'consent_contact': True, 'consent_updates': False,
        'source': 'guide-start-a-brand', 'hp': '', 'elapsed_ms': 64000,
    }
    p.update(over)
    return p


_ip = itertools.count(1)


def _post(client, payload, ip=None, origin=ORIGIN, url=URL, headers=None):
    n = next(_ip)
    h = {'X-Forwarded-For': ip or f'10.20.{n // 250}.{n % 250}'}
    if origin:
        h['Origin'] = origin
    h.update(headers or {})
    return client.post(url, json=payload, headers=h)


def _errors(client, **over):
    r = _post(client, _payload(**over))
    assert r.status_code == 400, r.get_json()
    body = r.get_json()
    assert body['ok'] is False
    return body['errors']


def _db(app_module):
    conn = sqlite3.connect(app_module.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _count(app_module):
    with _db(app_module) as c:
        return c.execute('SELECT COUNT(*) FROM brand_applications').fetchone()[0]


def _row(app_module, ref):
    with _db(app_module) as c:
        r = c.execute('SELECT * FROM brand_applications WHERE ref = ?', (ref,)).fetchone()
    return dict(r) if r else None


def _set(app_module, ref, **values):
    with _db(app_module) as c:
        c.execute(f"UPDATE brand_applications SET {', '.join(f'{k} = ?' for k in values)} WHERE ref = ?",
                  (*values.values(), ref))


def _ago(**delta):
    return (datetime.utcnow() - timedelta(**delta)).strftime('%Y-%m-%d %H:%M:%S')


def _store(client, **over):
    r = _post(client, _payload(**over))
    assert r.status_code == 201, r.get_json()
    return r.get_json()['ref']


class TestSubmit:
    def test_a_full_application_is_stored_as_typed_and_answers_with_a_reference(self, client, app_module, brand,
                                                                                monkeypatch):
        monkeypatch.setattr(brand, 'ASK_FOR_UPDATES', True)
        before = _count(app_module)
        p = _payload(consent_updates=True)
        r = _post(client, p, ip='198.51.100.77')
        assert r.status_code == 201, r.get_json()
        body = r.get_json()
        assert set(body) == {'ok', 'ref'} and body['ok'] is True
        assert re.fullmatch(r'APP-[A-HJ-NP-Z2-9]{6}', body['ref'])
        assert r.headers.get('Access-Control-Allow-Origin') == ORIGIN
        assert _count(app_module) == before + 1
        row = _row(app_module, body['ref'])
        for key in ('start', 'name', 'company', 'email', 'phone', 'country', 'region', 'link', 'markets_note',
                    'timing', 'budget', 'heard', 'heard_note', 'story', 'source'):
            assert row[key] == p[key], key
        for key in ('drink', 'services', 'markets'):
            assert json.loads(row[f'{key}_json']) == p[key], key
        assert row['consent_age'] == row['consent_contact'] == row['consent_updates'] == 1
        assert row['status'] == 'new'
        assert row['email_status'] == 'not_configured', 'no key: the body is logged, the entry is kept'
        assert '198.51.100.77' not in ' '.join(str(v) for v in row.values()), 'no IP address is stored'

    def test_every_required_field_is_named_when_it_is_missing(self, client, app_module, brand):
        before = _count(app_module)
        required = [key for key, _message in brand._REQUIRED] + ['company']
        for key in required:
            for blank in (None, '', [], False):
                errs = _errors(client, **{key: blank})
                assert set(errs) == {key}, (key, blank, errs)
                assert errs[key].endswith('.') and len(errs[key]) < 90
        errs = _post(client, {'elapsed_ms': 9000}).get_json()['errors']
        assert set(errs) == set(required) - {'company'}, 'company is only asked for once we know the stage'
        assert _count(app_module) == before

    def test_an_idea_or_a_recipe_needs_no_company_and_the_optional_fields_can_stay_out(self, client, app_module):
        for start in ('idea', 'liquid'):
            p = _payload(start=start)
            for key in ('company', 'phone', 'region', 'link', 'markets_note', 'budget', 'heard', 'heard_note',
                        'consent_updates', 'source'):
                del p[key]
            r = _post(client, p)
            assert r.status_code == 201, r.get_json()
            row = _row(app_module, r.get_json()['ref'])
            assert row['company'] == row['phone'] == row['budget'] == row['heard'] == ''
            assert row['consent_updates'] == 0
        for start in ('brand_ready', 'selling_abroad', 'selling_canada', 'maker'):
            assert set(_errors(client, start=start, company=' ')) == {'company'}

    def test_every_key_on_every_list_is_accepted_and_kept_in_order(self, client, app_module, brand):
        everything = {'drink': list(brand.DRINK), 'services': list(brand.SERVICES), 'markets': list(brand.MARKETS)}
        row = _row(app_module, _store(client, **everything))
        for key, keys in everything.items():
            assert json.loads(row[f'{key}_json']) == keys
        for field, table in (('start', brand.START), ('timing', brand.TIMING),
                             ('budget', brand.BUDGET), ('heard', brand.HEARD)):
            for key in table:
                assert _row(app_module, _store(client, **{field: key}))[field] == key
        assert len(brand.SERVICES) == 11, 'the eleven things the Director named'
        assert brand.BUDGET['rather_not_say'] == 'Rather not say'

    def test_a_choice_that_is_not_on_the_list_is_refused(self, client, app_module):
        before = _count(app_module)
        for field in ('start', 'timing', 'budget', 'heard'):
            for bad in ('free_money', ['idea'], {'a': 1}, 7, True):
                assert set(_errors(client, **{field: bad})) == {field}, (field, bad)
        for field in ('drink', 'services', 'markets'):
            for bad in (['spirit', 'free_money'], 'spirit', {'a': 1}, [['spirit']], [None]):
                assert set(_errors(client, **{field: bad})) == {field}, (field, bad)
        assert _count(app_module) == before

    def test_text_over_a_limit_is_refused_by_name_never_cut(self, client, app_module, brand):
        before = _count(app_module)
        for key, cap in brand.CAPS.items():
            errs = _errors(client, **{key: 'y' * (cap + 1)})
            assert set(errs) == {key}, (key, errs)
            assert errs[key] == f'Please shorten this to {cap:,} characters or fewer.'
        assert brand.CAPS['story'] == 2500
        assert _count(app_module) == before
        full = {key: 'y' * cap for key, cap in brand.CAPS.items() if key not in ('email', 'phone', 'story')}
        full['email'] = 'a' * (254 - len('@example.com')) + '@example.com'
        full['phone'] = '+1 (416) 555-0199' + ' ' * 10 + 'ext 12'
        full['story'] = 'क' * 2499 + '\U0001f943'
        row = _row(app_module, _store(client, **full))
        for key, value in full.items():
            assert row[key] == (' '.join(value.split()) if key == 'phone' else value), key

    def test_contact_details_are_checked_and_nothing_is_dropped_quietly(self, client, app_module):
        for bad in ('priya@', 'priya', 'a b@example.com', 'x@y'):
            assert _errors(client, email=bad) == {'email': 'Check the email address.'}
        for bad in ('call me', '12345', '1' * 16):
            assert _errors(client, phone=bad) == {'phone': 'Check the phone number.'}
        for two in ('416 555 0199 / 647 555 0123', '416 555 0199, 647 555 0123'):
            assert _errors(client, phone=two) == {'phone': 'One phone number, please.'}
        assert _row(app_module, _store(client, phone='416 555 0199, ext. 12'))['phone'] == '416 555 0199 ext. 12'
        for good in ('+44 20 7946 0958', '(416) 555-0199 ext 12', '0091 98765 43210'):
            assert _row(app_module, _store(client, phone=good))['phone'] == good
        for good in ('@saffron.spirits', 'saffron.example.com', 'Saffron Spirits on Instagram', 'http://saffron.example'):
            assert _row(app_module, _store(client, link=good))['link'] == good
        for bad in ('javascript:alert(1)', ' JavaScript :alert(1)', 'data:text/html,x'):
            assert _errors(client, link=bad) == {'link': 'Check the website or social address.'}

    def test_updates_are_off_until_the_page_asks_for_them(self, client, app_module, brand):
        """As it goes live: two boxes, no mailing address, an updates tick ignored."""
        assert brand.ASK_FOR_UPDATES is False
        for sent in (True, False, None):
            row = _row(app_module, _store(client, consent_updates=sent))
            assert row['consent_updates'] == 0
            assert row['consent_text'] == (
                f'[{brand.CONSENT_VERSION}] Ticked: {brand.CONSENT_AGE_TEXT} Ticked: {brand.CONSENT_CONTACT_TEXT} '
                f'Shown beside the boxes: {brand.CONTACT_LINE}. Shown beside the story: {brand.NOTICE_SECRETS} '
                f'{brand.NOTICE_IDEAS} Privacy notice linked: {brand.PRIVACY_VERSION}.')
            assert 'Keele' not in row['consent_text'] and 'occasional updates' not in row['consent_text']
        for needed in ('Anu Spirits Limited', '819-0257', 'sales@anuspirits.com'):
            assert needed in brand.CONTACT_LINE

    def test_consents_are_strict_separate_and_kept_word_for_word(self, client, app_module, brand, monkeypatch):
        monkeypatch.setattr(brand, 'ASK_FOR_UPDATES', True)
        for almost in ('true', 'yes', 1, None, [True]):
            assert set(_errors(client, consent_age=almost, consent_contact=almost)) == {'consent_age', 'consent_contact'}
        for almost in ('true', 1):
            assert _row(app_module, _store(client, consent_updates=almost))['consent_updates'] == 0
        yes = _row(app_module, _store(client, consent_updates=True))['consent_text']
        no = _row(app_module, _store(client))['consent_text']
        for text in (yes, no):
            assert text.startswith(f'[{brand.CONSENT_VERSION}] Ticked: {brand.CONSENT_AGE_TEXT} '
                                   f'Ticked: {brand.CONSENT_CONTACT_TEXT} ')
        shown = (f' Shown beside the boxes: {brand.SENDER_LINE}. Shown beside the story: {brand.NOTICE_SECRETS} '
                 f'{brand.NOTICE_IDEAS} Privacy notice linked: {brand.PRIVACY_VERSION}.')
        assert yes.endswith(f'Ticked: {brand.CONSENT_UPDATES_TEXT}{shown}')
        assert no.endswith(f'Left blank: {brand.CONSENT_UPDATES_TEXT}{shown}')
        for needed in ('Anu Spirits Limited', 'Keele St', 'M3M 0E1', 'sales@anuspirits.com'):
            assert needed in brand.SENDER_LINE, 'a request for consent says who is asking, with a mailing address'
        assert 'updates' not in brand.CONSENT_CONTACT_TEXT, 'one box never carries the other'

    def test_bots_store_nothing_but_see_the_usual_answer(self, client, app_module):
        before = _count(app_module)
        no_timing = _payload()
        del no_timing['elapsed_ms']
        for p in (_payload(hp='http://spam.example'), _payload(elapsed_ms=2999), _payload(elapsed_ms='soon'),
                  _payload(elapsed_ms=10 ** 400), no_timing):
            r = _post(client, p)
            assert r.status_code == 201 and set(r.get_json()) == {'ok', 'ref'}
            assert r.get_json()['ref'].startswith('APP-') and _row(app_module, r.get_json()['ref']) is None
        assert _count(app_module) == before
        assert _post(client, _payload(elapsed_ms=3000)).status_code == 201 and _count(app_module) == before + 1

    def test_odd_input_gets_a_clear_answer_never_a_crash(self, client, app_module):
        h = {'Origin': ORIGIN, 'X-Forwarded-For': '10.30.0.1'}
        for data, kind, status in (('[' * 15000 + ']' * 15000, 'application/json', 400),
                                   ('{"start": ', 'application/json', 400),
                                   ('["idea"]', 'application/json', 400),
                                   (b'\xff\xfe{}', 'application/json', 400),
                                   ('', 'application/json', 400),
                                   ('start=idea', 'application/x-www-form-urlencoded', 400),
                                   ('{"story": "' + 'x' * 40000 + '"}', 'application/json', 413)):
            r = client.post(URL, data=data, content_type=kind, headers=h)
            assert r.status_code == status, (status, r.status_code, data[:20])
            body = r.get_json()
            assert body['ok'] is False
            assert ('_body' in body['errors']) if status == 400 else body['error']
        for value in (['x'], {'x': 1}, True):
            assert set(_errors(client, name=value)) == {'name'}
        row = _row(app_module, _store(client, name='Caf\ud83c\u0000 Owner', story='One\r\n\r\n\r\n\r\ntwo   three'))
        assert row['name'] == 'Caf Owner' and row['story'] == 'One\n\ntwo three'
        assert _row(app_module, _store(client, source='Guide <b>x</b>' + 'z' * 60))['source'] == ('Guide bxb' + 'z' * 60)[:40]

    def test_a_store_that_fails_says_so_and_leaves_the_entry_in_the_log(self, client, app_module, brand, monkeypatch, capsys):
        before = _count(app_module)

        def down(*_a, **_k):
            raise sqlite3.OperationalError('database is away')
        monkeypatch.setattr(brand, 'store', down)
        p = _payload(name='Kept In The Log')
        r = _post(client, p)
        assert r.status_code == 503 and r.get_json()['ok'] is False
        assert 'sales@anuspirits.com' in r.get_json()['error'] and 'database' not in r.get_json()['error']
        assert _count(app_module) == before
        out = capsys.readouterr().out
        assert 'Kept In The Log' in out and p['email'] in out
        monkeypatch.undo()

    def test_the_form_needs_no_api_key_but_reading_still_does(self, client, app_module, monkeypatch):
        monkeypatch.setattr(app_module, 'API_KEY', 'test-api-key')
        assert _post(client, _payload()).status_code == 201
        assert client.get('/api/brand-applications', headers={'X-Admin-Token': ADMIN}).status_code == 401


class TestLimits:
    def test_five_an_hour_from_one_connection(self, client):
        for _ in range(5):
            assert _post(client, _payload(), ip='10.40.0.1').status_code == 201
        r = _post(client, _payload(), ip='10.40.0.1')
        assert r.status_code == 429 and 'sales@anuspirits.com' in r.get_json()['error']
        assert r.headers.get('Access-Control-Allow-Origin') == ORIGIN, 'the page can read the answer'
        assert _post(client, _payload(), ip='10.40.0.2').status_code == 201, 'another applicant is unaffected'

    def test_twenty_a_day_and_thirty_tries_an_hour(self, client, monkeypatch):
        monkeypatch.setenv('INTAKE_LIMIT_HOUR', '100')
        assert [_post(client, _payload(), ip='10.40.0.3').status_code for _ in range(21)] == [201] * 20 + [429]
        codes = [_post(client, _payload(name=''), ip='10.40.0.4').status_code for _ in range(31)]
        assert codes == [400] * 30 + [429], 'mistakes are free until they look like a script'

    def test_the_connection_is_the_one_cloudflare_names(self, client):
        for i in range(5):
            assert _post(client, _payload(), ip=f'10.9.9.{i}', headers={'CF-Connecting-IP': '203.0.113.5'}).status_code == 201
        assert _post(client, _payload(), ip='10.9.9.99', headers={'CF-Connecting-IP': '203.0.113.5'}).status_code == 429

    def test_the_two_forms_never_use_up_each_others_limit(self, client):
        for _ in range(5):
            assert _post(client, _payload(), ip='10.40.0.5').status_code == 201
        assert _post(client, _payload(), ip='10.40.0.5').status_code == 429
        venue = {'venue': {'name': 'Saffron Table', 'city': 'Toronto'},
                 'contacts': [{'name': 'Priya Shah', 'email': 'priya@saffron.example.com'}],
                 'consent_age': True, 'consent_contact': True, 'elapsed_ms': 45000}
        for i in range(5):
            r = _post(client, dict(venue, notes=f'{i} {time.time()}'), ip='10.40.0.5', url='/api/public/intake')
            assert r.status_code == 201 and r.get_json()['ref'].startswith('ANU-')
        assert _post(client, venue, ip='10.40.0.5', url='/api/public/intake').status_code == 429

    def test_past_the_daily_ceiling_an_entry_is_held_not_refused(self, client, app_module, brand, mail, monkeypatch):
        monkeypatch.setenv('INTAKE_DAILY_CAP', '0')
        ref = _store(client)
        row = _row(app_module, ref)
        assert row['status'] == row['email_status'] == 'held' and row['email_next_try_at'] is None
        _set(app_module, ref, created_at=_ago(days=2))
        brand.retry_unsent_emails(limit=500)
        assert not mail.about(ref) and _row(app_module, ref)['email_status'] == 'held', 'held is never emailed'

    def test_past_the_hard_stop_nothing_is_stored(self, client, app_module, monkeypatch):
        before = _count(app_module)
        monkeypatch.setenv('INTAKE_HARD_CAP', '0')
        r = _post(client, _payload())
        assert r.status_code == 429 and 'sales@anuspirits.com' in r.get_json()['error']
        assert _count(app_module) == before

    def test_the_same_entry_again_gets_the_same_reference_and_one_email(self, client, app_module, mail):
        before = _count(app_module)
        p = _payload()
        first = _post(client, p).get_json()['ref']
        assert _post(client, dict(p, elapsed_ms=99000)).get_json()['ref'] == first
        assert _count(app_module) == before + 1 and len(mail.sent) == 1
        edited = _post(client, dict(p, story=p['story'] + ' One more line.')).get_json()['ref']
        assert edited != first, 'an edited entry is kept as new'
        _set(app_module, first, created_at=_ago(minutes=16))
        assert _post(client, p).get_json()['ref'] not in (first, edited), 'after 15 minutes it counts as new'

    def test_copies_and_bots_count_toward_the_limit_too(self, client):
        p = _payload()
        assert [_post(client, p, ip='10.40.0.6').status_code for _ in range(6)] == [201] * 5 + [429]
        assert [_post(client, _payload(hp='x'), ip='10.40.0.7').status_code for _ in range(6)] == [201] * 5 + [429]

    def test_two_copies_at_the_same_moment_are_stored_once(self, client, app_module, brand, monkeypatch):
        before = _count(app_module)
        p = _payload()
        looked = brand.find_recent_duplicate

        def slow_look(conn, fp):
            found = looked(conn, fp)
            time.sleep(0.3)  # long enough for the other copy to look too
            return found
        monkeypatch.setattr(brand, 'find_recent_duplicate', slow_look)
        refs = []
        threads = [threading.Thread(target=lambda: refs.append(
            _post(app_module.app.test_client(), p).get_json()['ref'])) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert len(refs) == 3 and len(set(refs)) == 1 and _count(app_module) == before + 1


class TestCors:
    def test_the_site_and_local_pages_may_post(self, client):
        for origin in (ORIGIN, 'https://www.anuspirits.com', 'http://localhost:5500', 'http://127.0.0.1:8000'):
            r = client.options(URL, headers={'Origin': origin, 'Access-Control-Request-Method': 'POST',
                                             'Access-Control-Request-Headers': 'content-type'})
            assert r.status_code == 204, origin
            assert r.headers.getlist('Access-Control-Allow-Origin') == [origin]
            assert 'POST' in r.headers['Access-Control-Allow-Methods']
            assert 'Content-Type' in r.headers['Access-Control-Allow-Headers']
            assert r.headers.get_all('Vary').count('Origin') == 1, 'the headers are set once, not once per form'

    def test_other_sites_may_not(self, client, app_module):
        before = _count(app_module)
        for origin in ('https://evil.example', 'https://anuspirits.com.evil.example', 'http://anuspirits.com', 'null'):
            r = client.options(URL, headers={'Origin': origin, 'Access-Control-Request-Method': 'POST'})
            assert r.status_code == 403 and 'Access-Control-Allow-Origin' not in r.headers, origin
            r = _post(client, _payload(), origin=origin)
            assert r.status_code == 403 and 'Access-Control-Allow-Origin' not in r.headers, origin
        assert _count(app_module) == before
        assert client.get(URL).status_code == 405, 'the public address only takes entries'


class TestReading:
    def test_only_the_admin_token_or_the_owner_passcode_opens_the_list(self, client, app_module, monkeypatch):
        monkeypatch.setenv('OWNER_PASSCODE', 'owner-pass-1234')
        monkeypatch.setattr(app_module, '_session_rep_from_request', lambda: {'name': 'M', 'role': 'manager'})
        for headers in ({}, {'X-Admin-Token': 'x' * len(ADMIN)}, {'X-Owner-Passcode': 'wrong'}):
            for q in ('', '?format=csv'):
                r = client.get(f'/api/brand-applications{q}', headers=headers)
                assert r.status_code == 403 and r.get_json()['error'] == 'forbidden'
        for headers in ({'X-Admin-Token': ADMIN}, {'X-Owner-Passcode': 'owner-pass-1234'}):
            r = client.get('/api/brand-applications', headers=headers)
            assert r.status_code == 200 and r.headers['Cache-Control'] == 'no-store', 'contact details are never cached'

    def test_newest_first_with_a_limit_and_the_keys_the_page_sent(self, client):
        p = _payload()
        refs = [_store(client), _post(client, p).get_json()['ref']]
        get = lambda q: client.get(f'/api/brand-applications{q}', headers={'X-Admin-Token': ADMIN}).get_json()
        body = get('?limit=2')
        assert body['count'] == 2 and [d['ref'] for d in body['entries']] == refs[::-1]
        entry = body['entries'][0]
        for key in set(p) - {'hp', 'elapsed_ms'}:
            assert entry[key] == p[key], key
        assert 'fingerprint' not in entry and entry['email_status'] == 'not_configured'
        assert get('?limit=0')['count'] == 1 and get('?limit=lots')['count'] >= 2 and get('?limit=9999')['count'] <= 500

    def test_the_spreadsheet_has_labels_and_no_live_formulas(self, client):
        ref = _store(client, name='=HYPERLINK("http://evil.example")', budget='')
        r = client.get('/api/brand-applications?format=csv&limit=5', headers={'X-Admin-Token': ADMIN})
        assert r.status_code == 200 and r.mimetype == 'text/csv'
        assert 'anu_brand_applications_' in r.headers['Content-Disposition']
        import csv as _csv
        import io
        rows = list(_csv.DictReader(io.StringIO(r.get_data(as_text=True))))
        row = [x for x in rows if x['ref'] == ref][0]
        assert row['starting_from'] == 'A brand selling outside Canada' and row['drink'] == 'Spirit; Ready to drink'
        assert row['help_wanted'] == 'Distribution; Route to market; Packaging'
        assert row['markets'] == 'Ontario; United States' and row['timing'] == 'Within six months'
        assert row['name'].startswith("'=") and row['phone'].startswith("'+") and row['budget'] == ''
        assert row['consent_contact'] == 'yes' and row['consent_updates'] == 'no' and '\n' in row['story']


class TestEmail:
    def _build(self, brand, optouts=None, **over):
        record, errors = brand.validate(_payload(**over))
        assert not errors, errors
        return brand.build_email(record, 'APP-TEST23', NOW, optouts)

    def test_it_goes_to_sales_from_its_own_name_with_the_applicant_as_reply_to(self, client, app_module, mail):
        ref = _store(client)
        msg, = mail.sent
        assert msg['to'] == [{'email': 'sales@anuspirits.com'}]
        assert msg['sender'] == {'name': 'Anu Spirits brand applications', 'email': 'sales@anuspirits.com'}
        assert msg['replyTo'] == {'email': 'priya@saffron.example.com'}
        assert msg['subject'] == 'New brand application: Saffron Spirits, India'
        assert set(msg) == {'sender', 'to', 'subject', 'htmlContent', 'textContent', 'replyTo'}
        assert ref in msg['htmlContent'] and ref in msg['textContent']
        row = _row(app_module, ref)
        assert row['email_status'] == 'sent' and row['email_sent_at'] and row['email_tries'] == 1
        assert row['email_next_try_at'] is None

    def test_the_partner_forms_own_sender_is_unchanged(self, app_module, mail):
        app_module.intake.send_email('Subject', '<p>x</p>', 'x')
        assert mail.sent[-1]['sender'] == {'name': 'Anu Spirits partner form', 'email': 'sales@anuspirits.com'}

    def test_it_reads_in_order_who_start_wants_words_reply_reference(self, brand):
        story = 'We make a cashew spirit.\n\nTwo stills, one family.'
        subject, page, text = self._build(brand, story=story)
        order = ['Priya Shah', 'Saffron Spirits', 'Goa, India', 'Sunday 27 December 2026, 1:05 am (Toronto time)',
                 'priya@saffron.example.com', '+91 98765 43210', 'www.saffron.example.com/story',
                 'A brand selling outside Canada', 'Spirit, Ready to drink',
                 'Distribution', 'Route to market', 'Packaging', 'Ontario, United States', 'Within six months',
                 '$25,000 to $100,000 (Canadian dollars)', story, 'Reply to Priya Shah',
                 'An AI assistant such as ChatGPT, Claude or Gemini', 'Asked about feni.',
                 'No. Write to them about this application only.', 'APP-TEST23']
        seen = html.unescape(re.sub(r'<[^>]+>', '\n', page.split('<body')[1]))
        at = 0
        for part in order:
            found = seen.find(part, at)
            assert found >= 0, f'{part!r} is missing or out of order'
            at = found
        for part in order:
            if part not in ('Reply to Priya Shah', order[3]):
                assert part in text, part
        assert text.startswith('New brand application APP-TEST23\nReceived Sunday 27 December 2026, 1:05 am')

    def test_one_tap_replies_and_one_tap_calls(self, brand):
        _, page, _ = self._build(brand, phone='(416) 555-0199 ext 12')
        assert ('href="mailto:priya@saffron.example.com?subject='
                'Your%20application%20to%20Anu%20Spirits%2C%20APP-TEST23"') in page
        assert page.count('href="tel:4165550199"') == 2, 'an extension is never dialled as part of the number'
        _, page, _ = self._build(brand, phone='')
        assert 'tel:' not in page and 'Call ' not in page

    def test_nothing_in_it_is_tracked_or_fetched(self, brand):
        _, page, text = self._build(brand)
        assert re.findall(r'href="([a-z]+):', page) and set(re.findall(r'href="([a-z]+):', page)) == {'mailto', 'tel'}
        for part in ('http', '<img', 'src=', 'url(', '<link', '<script', '@import', '@font-face'):
            assert part not in page.lower(), part
        assert 'http' not in text and 'Website or social: www.saffron.example.com/story' in text

    def test_what_an_applicant_types_can_never_become_code_or_a_second_recipient(self, brand, client, mail):
        bad = '<script>alert(1)</script>"\'&'
        subject, page, text = self._build(brand, name=bad, company=bad, country=bad, region=bad, link=bad,
                                          markets_note=bad, heard_note=bad, story=bad,
                                          email='a?cc=x&bcc=y@evil.example.com')
        assert '<script' not in page and page.count('&lt;script&gt;') >= 8
        assert 'mailto:a%3Fcc%3Dx%26bcc%3Dy@evil.example.com?subject=' in page
        assert '\n' not in subject and len(subject) <= 200
        assert 'A plain reply to this email comes back to us.' in text
        _store(client, email='a?cc=x@evil.example.com', name='Line\nbreak')
        assert 'replyTo' not in mail.sent[-1], 'an odd address never reaches the mail service as reply-to'
        assert self._build(brand, email="o'neil+bar@example.com")[2].count("o'neil+bar@example.com") == 2

    def test_updates_and_blanks_are_said_plainly(self, brand, monkeypatch):
        monkeypatch.setattr(brand, 'ASK_FOR_UPDATES', True)
        _, page, text = self._build(brand, consent_updates=True, budget='', heard='', start='idea', company='', link='')
        assert 'Updates by email: Yes, they asked for them.' in text and 'Their own budget: Not answered' in text
        assert 'Heard of us through: Not answered' in text
        assert 'Website or social' not in text and 'None' not in text and 'None' not in page
        assert self._build(brand, budget='rather_not_say')[2].count('Their own budget: Rather not say') == 1
        assert self._build(brand, start='idea', company='')[0] == 'New brand application: Priya Shah, India'

    def test_someone_who_asked_us_to_stop_is_flagged(self, client, app_module, mail):
        with app_module.app.app_context():
            db = app_module.get_db()
            app_module._ensure_outreach(db)
            db.execute("INSERT INTO outreach_suppression (destination, channel, reason) "
                       "VALUES ('stopped@saffron.example.com', 'email', 'unsubscribe')")
            db.commit()
        _store(client, email='Stopped@saffron.example.com')
        text = mail.sent[-1]['textContent']
        assert 'ON THE DO-NOT-CONTACT LIST' in text and 'asked us to stop (email)' in text
        assert 'On the do-not-contact list' in mail.sent[-1]['htmlContent']
        _store(client)
        assert 'DO-NOT-CONTACT' not in mail.sent[-1]['textContent']

    def test_house_words_in_the_email_the_answers_and_the_labels(self, brand):
        everything = dict(drink=list(brand.DRINK), services=list(brand.SERVICES), markets=list(brand.MARKETS))
        texts = []
        for updates in (True, False):
            stop = [(0, {'name': 'Priya Shah'}, 'priya@saffron.example.com', 'all', '2026-11-03 10:00:00')]
            texts += self._build(brand, optouts=stop, consent_updates=updates, **everything)
        for table in (brand.START, brand.DRINK, brand.SERVICES, brand.MARKETS, brand.TIMING, brand.BUDGET, brand.HEARD):
            texts += list(table.values())
        texts += [message for _key, message in brand._REQUIRED]
        texts += [brand.CONSENT_AGE_TEXT, brand.CONSENT_CONTACT_TEXT, brand.CONSENT_UPDATES_TEXT]
        for name in ('brand_applications.py', os.path.join('tests', 'test_brand_applications.py')):
            with open(os.path.join(ROOT, name), encoding='utf-8') as f:
                texts.append(f.read())
        for text in texts:
            for dash in DASHES:
                assert dash not in text
            for word in BANNED:
                assert word not in text.lower(), word


class TestSendingAgain:
    def test_a_failed_email_keeps_the_entry_and_goes_out_when_the_service_is_back(self, client, app_module, brand, mail):
        mail.code = 401
        ref = _store(client)
        row = _row(app_module, ref)
        assert row['email_status'] == 'failed: brevo http 401' and row['email_tries'] == 1
        assert row['email_next_try_at'] > _ago(minutes=-9) and row['email_sent_at'] is None
        mail.code = 201
        brand.retry_unsent_emails(limit=500)
        assert len(mail.about(ref)) == 1, 'not before its next try is due'
        _set(app_module, ref, email_next_try_at=_ago(minutes=1))
        assert brand.retry_unsent_emails(limit=500) >= 1
        row = _row(app_module, ref)
        assert row['email_status'] == 'sent' and row['email_tries'] == 2 and row['email_sent_at']
        first, second = mail.about(ref)
        assert first == second, 'the later email is the same email'
        _set(app_module, ref, email_next_try_at=_ago(minutes=1))
        brand.retry_unsent_emails(limit=500)
        assert len(mail.about(ref)) == 2, 'a sent entry is never sent again'

    def test_the_gaps_grow_and_the_tries_go_on_for_thirty_days(self, client, app_module, brand, mail):
        mail.code = 500
        ref = _store(client)
        gaps = []
        for tries in range(1, 13):
            row = _row(app_module, ref)
            assert row['email_tries'] == tries and row['email_status'] == 'failed: brevo http 500'
            due = datetime.strptime(row['email_next_try_at'], '%Y-%m-%d %H:%M:%S')
            gaps.append(round((due - datetime.utcnow()).total_seconds() / 60))
            _set(app_module, ref, email_next_try_at=_ago(minutes=1))
            brand.retry_unsent_emails(limit=500)
        assert gaps == [10, 15, 30, 60, 120, 240, 480] + [1440] * 5
        sends = len(mail.about(ref))
        _set(app_module, ref, email_next_try_at=_ago(minutes=1), created_at=_ago(days=31))
        brand.retry_unsent_emails(limit=500)
        assert len(mail.about(ref)) == sends, 'after 30 days it stops trying'
        assert _row(app_module, ref)['name'] == 'Priya Shah', 'and the entry is still there'

    def test_a_send_lost_to_a_restart_or_waiting_for_a_key_is_picked_up(self, client, app_module, brand, mail, monkeypatch):
        monkeypatch.setattr(brand, '_spawn', lambda fn, *args: None)  # the server stopped right after storing
        lost = _store(client)
        row = _row(app_module, lost)
        assert row['email_status'] == 'pending' and row['email_tries'] == 0
        brand.retry_unsent_emails(limit=500)
        assert not mail.about(lost), 'the first send gets ten minutes'
        _set(app_module, lost, email_next_try_at=_ago(minutes=1))
        monkeypatch.undo()
        monkeypatch.setattr(brand, '_spawn', lambda fn, *args: fn(*args))
        for name in ('BREVO_API_KEY', 'RESEND_API_KEY'):
            monkeypatch.delenv(name, raising=False)
        waiting = _store(client)
        assert _row(app_module, waiting)['email_status'] == 'not_configured'
        assert _row(app_module, waiting)['email_tries'] == 0
        assert brand.retry_unsent_emails(limit=500) == 0, 'no key, nothing is tried'
        sent = []
        monkeypatch.setenv('BREVO_API_KEY', 'xkeysib-test')
        monkeypatch.setattr(app_module.intake, '_http_post', lambda url, **kw: sent.append(kw['json']) or _Resp(201))
        assert brand.retry_unsent_emails(limit=500) >= 2
        for ref in (lost, waiting):
            assert _row(app_module, ref)['email_status'] == 'sent'
            assert len([m for m in sent if ref in m['textContent']]) == 1

    def test_two_runs_can_never_both_send_an_entry(self, client, app_module, brand, mail, monkeypatch):
        mail.code = 401
        ref = _store(client)
        _set(app_module, ref, email_next_try_at=_ago(minutes=1))
        mail.code = 201
        deliver = brand._deliver

        def second_run_meanwhile(*args, **kw):
            monkeypatch.setattr(brand, '_deliver', deliver)
            brand.retry_unsent_emails(limit=500)  # another server wakes up in the middle of the first send
            return deliver(*args, **kw)
        monkeypatch.setattr(brand, '_deliver', second_run_meanwhile)
        brand.retry_unsent_emails(limit=500)
        assert len(mail.about(ref)) == 2, 'the failed first try and one good send'
        assert _row(app_module, ref)['email_status'] == 'sent'

    def test_an_entry_taken_by_another_run_after_we_looked_is_left_alone(self, client, app_module, brand, mail, monkeypatch):
        mail.code = 401
        ref = _store(client)
        _set(app_module, ref, email_next_try_at=_ago(minutes=1))
        mail.code = 201
        next_try = brand._next_try

        def other_run_first(tries):
            monkeypatch.setattr(brand, '_next_try', next_try)
            brand.retry_unsent_emails(limit=500)  # it sends between our look and our claim
            return next_try(tries)
        monkeypatch.setattr(brand, '_next_try', other_run_first)
        brand.retry_unsent_emails(limit=500)
        assert len(mail.about(ref)) == 2, 'the failed first try and one good send'
        assert _row(app_module, ref)['email_status'] == 'sent'

    def test_a_fault_in_our_own_step_is_recorded_and_tried_again(self, client, app_module, brand, mail, monkeypatch):
        build = brand.build_email

        def broken(*_a, **_k):
            raise KeyError('a bug')
        monkeypatch.setattr(brand, 'build_email', broken)
        ref = _store(client)
        row = _row(app_module, ref)
        assert row['email_status'] == 'failed: KeyError' and row['email_tries'] == 1 and row['email_next_try_at']
        _set(app_module, ref, email_next_try_at=_ago(minutes=1))
        brand.retry_unsent_emails(limit=500)
        assert _row(app_module, ref)['email_tries'] == 2
        monkeypatch.setattr(brand, 'build_email', build)
        _set(app_module, ref, email_next_try_at=_ago(minutes=1))
        brand.retry_unsent_emails(limit=500)
        assert _row(app_module, ref)['email_status'] == 'sent' and len(mail.about(ref)) == 1

    def test_no_thread_to_spare_still_answers_with_the_reference(self, client, app_module, brand, monkeypatch):
        def no_thread(*_a):
            raise RuntimeError("can't start new thread")
        monkeypatch.setattr(brand, '_spawn', no_thread)
        assert _row(app_module, _store(client))['email_status'] == 'pending'

    def test_the_applicant_never_waits_on_the_email(self, app_module, monkeypatch):
        mod = app_module.brand_applications
        mod.limiter.reset()
        gate = threading.Event()
        monkeypatch.setenv('BREVO_API_KEY', 'xkeysib-test')
        monkeypatch.setattr(app_module.intake, '_http_post', lambda url, **kw: gate.wait(30) and _Resp(201))
        r = _post(app_module.app.test_client(), _payload())
        assert r.status_code == 201, 'answered while the mail service is still thinking'
        ref = r.get_json()['ref']
        assert _row(app_module, ref)['email_status'] == 'pending'
        gate.set()
        for t in [t for t in threading.enumerate() if t.name == 'brand-application-email']:
            t.join(20)
        assert _row(app_module, ref)['email_status'] == 'sent'

    def test_the_partner_forms_retry_job_never_touches_an_application(self, client, app_module, brand, mail):
        mail.code = 401
        ref = _store(client)
        _set(app_module, ref, email_next_try_at=_ago(minutes=1))
        mail.code = 201
        app_module.intake.retry_unsent_emails(limit=500)
        assert _row(app_module, ref)['email_status'] == 'failed: brevo http 401'


class TestStorage:
    def test_the_table_can_be_ensured_any_number_of_times(self, client, app_module, brand):
        ref = _store(client)
        before = _row(app_module, ref)
        conn = app_module._sod_get_conn()
        for _ in range(3):
            brand.ensure_schema(conn)
        conn.close()
        assert _row(app_module, ref) == before

    def test_an_older_copy_of_the_table_gains_the_missing_columns(self, brand, monkeypatch):
        conn = sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE brand_applications (id INTEGER PRIMARY KEY AUTOINCREMENT, '
                     'ref TEXT UNIQUE NOT NULL, created_at TIMESTAMP, name TEXT, fingerprint TEXT)')
        conn.execute("INSERT INTO brand_applications (ref, name) VALUES ('APP-OLDER2', 'An Older Row')")
        brand.ensure_schema(conn)
        columns = [r[1] for r in conn.execute('PRAGMA table_info(brand_applications)')]
        assert set(columns) == set(brand._READ_COLUMNS)
        row = conn.execute('SELECT name, email_status, drink_json FROM brand_applications').fetchone()
        assert row == ('An Older Row', 'pending', '[]')

    def test_a_database_that_is_away_at_the_start_never_stops_the_app(self, brand, monkeypatch, tmp_path):
        from flask import Flask
        for key, value in dict(brand._deps).items():
            monkeypatch.setitem(brand._deps, key, value)  # register() writes these; put them back afterwards
        monkeypatch.setitem(brand._ready, 'schema', True)
        back = []

        def get_conn():
            if not back:
                raise sqlite3.OperationalError('away')
            return sqlite3.connect(str(tmp_path / 'late.db'))
        late = Flask('late')
        brand.register(late, get_conn=get_conn, use_postgres=False, reader_ok=lambda: True, client_ip=lambda: '10.50.0.1')
        assert _post(late.test_client(), _payload()).status_code == 503
        back.append(True)
        assert _post(late.test_client(), _payload()).status_code == 201, 'the table is made on first use'

    def test_a_clash_on_the_reference_picks_another(self, client, app_module, brand, monkeypatch):
        taken = _store(client)
        refs = iter([taken, taken, 'APP-FRESH2'])
        monkeypatch.setattr(brand, 'new_ref', lambda: next(refs))
        assert _store(client) == 'APP-FRESH2'

    def test_it_rides_the_backup_and_is_never_wiped(self, client, app_module, brand):
        assert dict(app_module._EXPORT_TABLES)['brand_applications'] == 'ref'
        assert 'brand_applications' in app_module._RETENTION_PROTECTED_TABLES
        ref = _store(client)
        table = client.get('/api/admin/export', headers={'X-Admin-Token': ADMIN}).get_json()['tables']['brand_applications']
        assert ref in [r['ref'] for r in table['rows']]
        line = brand.backup_summary({'rows': [{'email_status': s} for s in (
            'sent', 'held', 'failed: http 500', 'pending', None)]})
        assert line.startswith('Brand applications: 5 stored, 3 not yet emailed to sales, 1 held')
        assert brand.backup_summary({'error': 'x'}) == brand.backup_summary(None) == ''

    def test_the_nightly_backup_email_counts_what_is_unsent(self, app_module, brand, monkeypatch):
        got = {}

        class Requests:
            @staticmethod
            def post(url, **kw):
                got.update(kw.get('json') or {})
                return _Resp(200)
        monkeypatch.setattr(app_module, 'http_requests', Requests)
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        monkeypatch.setenv('ALERT_EMAIL_TO', 'someone@example.com')
        app_module._send_backup_email({'tables': {
            'customer_intake': {'row_count': 1, 'rows': [{'email_status': 'sent'}]},
            'brand_applications': {'row_count': 2, 'rows': [{'email_status': 'sent'}, {'email_status': 'pending'}]}}})
        text = json.dumps(got)
        assert 'Venue intake forms: 1 stored, 0 not yet emailed' in text
        assert 'Brand applications: 2 stored, 1 not yet emailed' in text

    def test_a_restore_adds_missing_entries_and_never_overwrites(self, client, app_module):
        ref = _store(client)
        here = _row(app_module, ref)
        admin = {'X-Admin-Token': ADMIN}
        exported = client.get('/api/admin/export', headers=admin).get_json()['tables']['brand_applications']
        mine = [r for r in exported['rows'] if r['ref'] == ref]
        gone = dict(mine[0], id=here['id'], ref='APP-REST22', name='From The Backup')
        for query in ('mode=merge', 'mode=replace&confirm=YES'):
            tables = {'brand_applications': {'columns': list(gone), 'rows': [dict(mine[0], name='OVERWRITTEN'), gone]}}
            out = client.post(f'/api/admin/import?{query}', json={'tables': tables}, headers=admin).get_json()
            result = out['tables']['brand_applications']
            assert result['error'] is None and result['mode'] == 'append' and 'never overwritten' in result['note']
            assert _row(app_module, ref) == here
        back = _row(app_module, 'APP-REST22')
        assert back['name'] == 'From The Backup' and back['story'] == here['story'] and back['id'] != here['id']


# -- The Postgres path ------------------------------------------------------
# There is no Postgres on the Director's Mac, so this stand-in takes only what
# psycopg2 and Postgres take, and behaves as they do where it matters: %s
# marks, no ? and no SQLite words, RETURNING id, real datetimes back, no
# conn.execute, and a transaction that stays broken after an error until it
# is rolled back. Underneath it is a SQLite file.
class _PgCursor:
    def __init__(self, conn):
        self._conn, self._cur, self._new_id = conn, conn.db.cursor(), False
        self.description = None

    def execute(self, sql, params=None):
        params = tuple(params or ())
        assert not self._conn.broken, 'current transaction is aborted, commands ignored until end of block'
        assert '?' not in sql and '%' not in sql.replace('%s', ''), sql
        assert sql.count('%s') == len(params), sql
        assert not re.search(r'AUTOINCREMENT|PRAGMA|INSERT OR|datetime\(', sql, re.I), sql
        self._conn.statements.append(sql)
        self._new_id = sql.endswith(' RETURNING id')
        if sql.startswith('INSERT'):
            assert self._new_id, 'psycopg2 has no lastrowid for this'
            sql = sql[:-len(' RETURNING id')]
        added = re.match(r'(ALTER TABLE (\w+) ADD COLUMN) IF NOT EXISTS (\w+) (.*)', sql)
        if added:
            self._cur.execute(f'PRAGMA table_info({added.group(2)})')
            if added.group(3) in [r[1] for r in self._cur.fetchall()]:
                return
            sql = f'{added.group(1)} {added.group(3)} {added.group(4)}'
        sql = sql.replace('BIGSERIAL PRIMARY KEY', 'INTEGER PRIMARY KEY AUTOINCREMENT').replace('%s', '?')
        try:
            self._cur.execute(sql, params)
        except sqlite3.Error:
            self._conn.broken = True
            raise
        self.description = self._cur.description

    @property
    def rowcount(self):
        return self._cur.rowcount

    def _row(self, row):
        names = [c[0] for c in self._cur.description]
        return row and tuple(datetime.strptime(v, '%Y-%m-%d %H:%M:%S') if v and n.endswith('_at') else v
                             for n, v in zip(names, row))

    def fetchone(self):
        return (self._cur.lastrowid,) if self._new_id else self._row(self._cur.fetchone())

    def fetchall(self):
        return [self._row(r) for r in self._cur.fetchall()]

    def close(self):
        self._cur.close()


class _PgConn:
    statements = []

    def __init__(self, path):
        self.db, self.broken = sqlite3.connect(path, timeout=30), False

    def cursor(self):
        return _PgCursor(self)

    def commit(self):
        assert not self.broken
        self.db.commit()

    def rollback(self):
        self.db.rollback()
        self.broken = False

    def close(self):
        self.db.close()


def test_the_whole_path_speaks_postgres(client, app_module, brand, mail, tmp_path, monkeypatch):
    path = str(tmp_path / 'pg.db')
    monkeypatch.setitem(brand._deps, 'use_postgres', True)
    monkeypatch.setitem(brand._deps, 'get_conn', lambda: _PgConn(path))
    monkeypatch.setitem(brand._ready, 'schema', False)
    _PgConn.statements = []

    def row(ref):
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        return dict(db.execute('SELECT * FROM brand_applications WHERE ref = ?', (ref,)).fetchone())

    # No outreach_suppression table here: the lookup fails, rolls back, and the email still goes.
    p = _payload()
    ref = _post(client, p).get_json()['ref']
    assert row(ref)['email_status'] == 'sent' and len(mail.about(ref)) == 1
    assert _post(client, p).get_json()['ref'] == ref, 'the resend check'
    mail.code = 500
    later = _store(client)
    assert row(later)['email_status'] == 'failed: brevo http 500'
    db = sqlite3.connect(path)
    db.execute('UPDATE brand_applications SET email_next_try_at = ? WHERE ref = ?', (_ago(minutes=1), later))
    db.commit()
    mail.code = 201
    assert brand.retry_unsent_emails() == 1 and row(later)['email_status'] == 'sent'
    assert 'Received Sunday' in mail.about(later)[-1]['textContent'] or 'Received ' in mail.about(later)[-1]['textContent']
    entries = client.get('/api/brand-applications', headers={'X-Admin-Token': ADMIN}).get_json()['entries']
    assert [e['ref'] for e in entries] == [later, ref] and re.match(r'\d{4}-\d\d-\d\d \d\d:', entries[0]['created_at'])
    assert client.get('/api/brand-applications?format=csv', headers={'X-Admin-Token': ADMIN}).status_code == 200
    refs = iter([ref, 'APP-FRESH3'])
    monkeypatch.setattr(brand, 'new_ref', lambda: next(refs))
    assert _store(client) == 'APP-FRESH3', 'a clash is rolled back before the next try'
    # An older copy of the table gains its missing column the Postgres way.
    monkeypatch.setattr(brand, '_COLUMNS', brand._COLUMNS + (('later_note', "TEXT DEFAULT ''"),))
    for _ in range(2):
        brand.ensure_schema(_PgConn(path))
    added = [s for s in _PgConn.statements if s.startswith('ALTER')]
    assert added == ["ALTER TABLE brand_applications ADD COLUMN IF NOT EXISTS later_note TEXT DEFAULT ''"]
    assert any(s.startswith('CREATE TABLE IF NOT EXISTS brand_applications (id BIGSERIAL PRIMARY KEY')
               for s in _PgConn.statements)


def test_the_page_says_what_the_record_says():
    """Run with BRAND_APPLICATION_HTML set to the finished page: the consent
    sentences, the line saying who is asking and the two notices word for
    word, a link to the privacy notice, and every key and label. While updates
    are off, the page has no third box and no street address."""
    page = os.environ.get('BRAND_APPLICATION_HTML') or ''
    if not os.path.exists(page):
        pytest.skip('set BRAND_APPLICATION_HTML to the page to run this')
    import brand_applications as mod
    with open(page, encoding='utf-8') as f:
        src = f.read()
    plain = ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', src)).split())
    boxes = [('consent_age', mod.CONSENT_AGE_TEXT), ('consent_contact', mod.CONSENT_CONTACT_TEXT)]
    if mod.ASK_FOR_UPDATES:
        boxes.append(('consent_updates', mod.CONSENT_UPDATES_TEXT))
    else:
        assert 'consent_updates' not in src, 'no updates box while updates are off'
        assert 'keele' not in src.lower() and 'm3m' not in src.lower(), 'no street address on the page'
    for box, sentence in boxes:
        label = re.search(r'<(\w+)[^>]*\bid="' + box + r'_text"[^>]*>(.*?)</\1>', src, re.S)
        assert label, f'{box}_text'
        assert ' '.join(html.unescape(re.sub(r'<[^>]+>', '', label.group(2))).split()) == sentence
    # The record says these were shown, so they have to be. Spacing is ignored,
    # because a tag may sit between any two words.
    squash = lambda text: re.sub(r'\s+', '', text)
    for sentence in (mod.who_is_asking(), mod.NOTICE_SECRETS, mod.NOTICE_IDEAS):
        assert squash(sentence) in squash(plain), sentence
    assert re.search(r'<a\b[^>]*href="[^"]*privacy', src), 'a link to the privacy notice'
    for table in (mod.START, mod.DRINK, mod.SERVICES, mod.MARKETS, mod.TIMING, mod.BUDGET, mod.HEARD):
        for key, label in table.items():
            assert f'"{key}"' in src or f"'{key}'" in src, key
            assert label in plain or label in html.unescape(src), label
