"""Venue intake from anuspirits.com/partner: an entry is stored before any
email is tried, bots store nothing, a flood is held rather than refused,
only the website (and local dev) may post from a browser, and only the
admin token or the owner passcode can read the entries."""
import importlib.util
import itertools
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, ROOT)

ORIGIN = 'https://anuspirits.com'
ADMIN = 'test-admin-token-intake'


@pytest.fixture(scope='module')
def app_module():
    saved = {k: os.environ.get(k) for k in ('DB_DIR', 'RESEND_API_KEY', 'BREVO_API_KEY', 'ADMIN_TOKEN')}
    tmp = tempfile.mkdtemp(prefix='intake_')
    os.environ.pop('DATABASE_URL', None)
    os.environ.pop('RESEND_API_KEY', None)
    os.environ.pop('BREVO_API_KEY', None)
    os.environ['DB_DIR'] = tmp
    os.environ['SALVAGE_RESTORE_DISABLED'] = '1'
    for m in list(sys.modules):
        if m == 'app' or m.startswith('app.'):
            del sys.modules[m]
    spec = importlib.util.spec_from_file_location('app', os.path.join(ROOT, 'app.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    for m in list(sys.modules):
        if m == 'app' or m.startswith('app.'):
            del sys.modules[m]


@pytest.fixture
def intake(app_module, monkeypatch):
    mod = app_module.intake
    mod.limiter.reset()
    # Run the email step inline so its outcome can be asserted.
    monkeypatch.setattr(mod, '_spawn', lambda fn, *args: fn(*args))
    monkeypatch.delenv('RESEND_API_KEY', raising=False)
    monkeypatch.delenv('BREVO_API_KEY', raising=False)
    return mod


@pytest.fixture
def client(app_module, intake):
    return app_module.app.test_client()


def _db(app_module):
    conn = sqlite3.connect(app_module.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _count(app_module):
    with _db(app_module) as c:
        return c.execute('SELECT COUNT(*) FROM customer_intake').fetchone()[0]


def _payload(**over):
    p = {
        'venue': {'name': 'Saffron Table', 'type': 'restaurant', 'address': '12 Queen St W',
                  'city': 'Toronto', 'postal': 'm5h2n2', 'province': 'ON', 'lat': 43.6512, 'lon': -79.3832,
                  'osm_type': 'N', 'osm_id': '123456', 'phone': '+1 416-555-0100',
                  'website': 'saffrontable.example.ca', 'instagram': '@saffron.table',
                  'licence_no': '', 'cuisine': 'indian'},
        'contacts': [{'name': 'Priya Shah', 'role': 'owner', 'email': 'priya@saffrontable.example.ca',
                      'mobile': '(416) 555-0199', 'prefers': ['text', 'email'], 'best_time': 'afternoon'},
                     {'name': 'Dev Rao', 'role': 'bar_manager', 'email': '', 'mobile': '647 555 0123',
                      'prefers': [], 'best_time': ''}],
        'products': ['rutland_square', 'goenchi_cashew', 'bone_idyll'],
        'goals_business': ['signature_cocktails', 'quiet_nights'],
        'goals_business_note': 'Tuesday is slow.',
        'goals_partner': ['staff_sessions', 'serves'],
        'goals_partner_note': '',
        'notes': 'Call after 2 pm.',
        'consent_age': True, 'consent_contact': True,
        'rep': 'Namit', 'source': 'qr-front', 'hp': '', 'elapsed_ms': 45000,
    }
    p.update(over)
    return p


_seq = itertools.count(1)


def _unique(**over):
    """A payload no earlier test sent, so the 15 minute resend check does
    not answer it with an earlier reference."""
    p = _payload(**over)
    p['notes'] = f"{p.get('notes') or ''} [{next(_seq)}-{time.time()}]".strip()
    return p


def _post(client, payload, ip, origin=ORIGIN, **kw):
    headers = {'X-Forwarded-For': ip}
    if origin:
        headers['Origin'] = origin
    headers.update(kw.pop('headers', {}) or {})
    return client.post('/api/public/intake', json=payload, headers=headers, **kw)


def _row(app_module, ref):
    with _db(app_module) as c:
        r = c.execute('SELECT * FROM customer_intake WHERE ref = ?', (ref,)).fetchone()
    return dict(r) if r else None


class _Resp:
    def __init__(self, code):
        self.status_code = code


class TestSubmit:
    def test_happy_path_stores_a_row_and_returns_a_ref(self, client, app_module):
        before = _count(app_module)
        r = _post(client, _payload(), '10.0.0.1')
        assert r.status_code == 201, r.get_json()
        body = r.get_json()
        assert body['ok'] is True and set(body) == {'ok', 'ref'}
        assert body['ref'].startswith('ANU-') and len(body['ref']) == 10
        assert r.headers.get('Access-Control-Allow-Origin') == ORIGIN
        assert _count(app_module) == before + 1
        with _db(app_module) as c:
            row = dict(c.execute('SELECT * FROM customer_intake WHERE ref = ?', (body['ref'],)).fetchone())
        assert row['venue_name'] == 'Saffron Table' and row['postal'] == 'M5H 2N2'
        assert row['osm_type'] == 'node' and row['osm_id'] == '123456'
        assert row['website'] == 'https://saffrontable.example.ca' and row['instagram'] == 'saffron.table'
        assert '"Priya Shah"' in row['contacts_json'] and '"rutland_square"' in row['products_json']
        assert row['consent_age'] == 1 and row['consent_contact'] == 1 and '19 or older' in row['consent_text']
        assert row['status'] == 'new'
        assert row['email_status'] == 'not_configured', 'no key: the body is logged, the entry is kept'
        assert '10.0.0.1' not in ' '.join(str(v) for v in row.values()), 'no IP address is stored'

    def test_missing_fields_give_field_errors(self, client, app_module):
        before = _count(app_module)
        p = _payload(venue={'name': ' '}, contacts=[{'name': '', 'email': '', 'mobile': ''}],
                     consent_age=False, consent_contact='yes')
        r = _post(client, p, '10.0.0.2')
        assert r.status_code == 400
        errs = r.get_json()['errors']
        for path in ('venue.name', 'venue.city', 'contacts.0.name', 'contacts.0.email',
                     'contacts.0.mobile', 'consent_age', 'consent_contact'):
            assert path in errs, path
        assert _count(app_module) == before

    def test_bad_email_and_role_are_named(self, client):
        p = _payload()
        p['contacts'][0]['email'] = 'priya@'
        p['contacts'][1]['role'] = 'sommelier'
        errs = _post(client, p, '10.0.0.3').get_json()['errors']
        assert set(errs) == {'contacts.0.email', 'contacts.1.role'}

    def test_unknown_product_key_rejected(self, client, app_module):
        before = _count(app_module)
        r = _post(client, _payload(products=['rutland_square', 'mystery_vodka']), '10.0.0.4')
        assert r.status_code == 400 and 'products' in r.get_json()['errors']
        assert _count(app_module) == before

    def test_more_than_three_contacts_rejected(self, client):
        c = {'name': 'A', 'email': 'a@example.com'}
        r = _post(client, _payload(contacts=[c, c, c, c]), '10.0.0.5')
        assert r.status_code == 400 and 'contacts' in r.get_json()['errors']

    def test_honeypot_and_fast_submit_store_nothing_but_answer_201(self, client, app_module):
        before = _count(app_module)
        for i, p in enumerate((_payload(hp='http://spam.example'), _payload(elapsed_ms=900), _payload(elapsed_ms=None))):
            r = _post(client, p, f'10.0.1.{i}')
            assert r.status_code == 201 and r.get_json()['ref'].startswith('ANU-')
        assert _count(app_module) == before

    def test_rate_limit_gives_429(self, client):
        for _ in range(5):
            assert _post(client, _payload(), '10.0.2.1').status_code == 201
        r = _post(client, _payload(), '10.0.2.1')
        assert r.status_code == 429 and r.get_json()['ok'] is False
        assert _post(client, _payload(), '10.0.2.2').status_code == 201, 'another venue is unaffected'

    def test_past_the_daily_ceiling_the_entry_is_held_not_refused(self, client, app_module, intake, monkeypatch):
        calls = []
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: calls.append(kw) or _Resp(200))
        monkeypatch.setenv('INTAKE_DAILY_CAP', str(_count(app_module)))
        before = _count(app_module)
        r = _post(client, _unique(), '10.0.3.1')
        assert r.status_code == 201, 'a real venue never loses its entry to a flood'
        assert _count(app_module) == before + 1
        row = _row(app_module, r.get_json()['ref'])
        assert row['status'] == 'held' and row['email_status'] == 'held'
        ref = r.get_json()['ref']
        assert not any(ref in kw['json']['text'] for kw in calls), 'a held entry is not emailed'
        intake.retry_unsent_emails(limit=500)
        assert not any(ref in kw['json']['text'] for kw in calls), 'and the retry job leaves it alone'
        assert _row(app_module, ref)['email_status'] == 'held'

    def test_hard_ceiling_gives_429_and_stores_nothing(self, client, app_module, monkeypatch):
        monkeypatch.setenv('INTAKE_HARD_CAP', str(_count(app_module)))
        before = _count(app_module)
        r = _post(client, _unique(), '10.0.3.2')
        assert r.status_code == 429 and r.get_json()['ok'] is False
        assert _count(app_module) == before

    def test_same_entry_twice_gives_the_same_ref_and_one_email(self, client, app_module, intake, monkeypatch):
        calls = []
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: calls.append(kw) or _Resp(200))
        p = _unique()
        before = _count(app_module)
        first = _post(client, p, '10.0.3.3')
        p2 = dict(p, elapsed_ms=p['elapsed_ms'] + 9000)  # the page's resend after a slow answer
        second = _post(client, p2, '10.0.3.3')
        assert first.status_code == second.status_code == 201
        assert first.get_json()['ref'] == second.get_json()['ref']
        assert _count(app_module) == before + 1 and len(calls) == 1
        changed = _post(client, dict(p, notes=p['notes'] + ' and a change'), '10.0.3.3')
        assert changed.get_json()['ref'] != first.get_json()['ref'], 'an edited entry is kept as new'

    def test_over_long_text_is_refused_by_name_never_cut(self, client, app_module):
        before = _count(app_module)
        p = _unique(goals_partner_note='y' * 1501)
        p['venue'] = dict(p['venue'], name='N' * 161)
        p['contacts'][0] = dict(p['contacts'][0], name='C' * 121)
        r = _post(client, p, '10.0.3.4')
        assert r.status_code == 400
        errs = r.get_json()['errors']
        assert set(errs) == {'venue.name', 'contacts.0.name', 'goals_partner_note'}
        assert 'shorten' in errs['venue.name'] and '160' in errs['venue.name']
        assert _count(app_module) == before
        # The page's own limits are accepted in full.
        p = _unique(goals_business_note='b' * 1000, goals_partner_note='p' * 1500, notes='n' * 1400)
        p['venue'] = dict(p['venue'], name='V' * 160, city='C' * 100, licence_no='L' * 40)
        r = _post(client, p, '10.0.3.5')
        assert r.status_code == 201, r.get_json()
        row = _row(app_module, r.get_json()['ref'])
        assert len(row['venue_name']) == 160 and len(row['city']) == 100 and len(row['licence_no']) == 40
        assert len(row['goals_partner_note']) == 1500 and len(row['goals_business_note']) == 1000

    def test_rep_and_source_tags_kept_as_the_page_keeps_them(self, client, app_module):
        r = _post(client, _unique(rep='namit@anuspirits.com', source='qr+front.v2<script>' + 'x' * 60), '10.0.3.6')
        row = _row(app_module, r.get_json()['ref'])
        assert row['rep'] == 'namit@anuspirits.com'
        assert row['source'].startswith('qr+front.v2script') and len(row['source']) == 40

    def test_odd_input_gets_a_400_or_is_dropped_never_a_500(self, client, app_module):
        deep = '[' * 15000 + ']' * 15000
        r = client.post('/api/public/intake', data=deep, content_type='application/json',
                        headers={'Origin': ORIGIN, 'X-Forwarded-For': '10.0.3.7'})
        assert r.status_code == 400
        p = _unique()
        p['venue'] = dict(p['venue'], lat=10 ** 400, name='Caf\ud83c Bar')
        r = _post(client, p, '10.0.3.8')
        assert r.status_code == 201, r.get_json()
        row = _row(app_module, r.get_json()['ref'])
        assert row['lat'] is None and row['venue_name'] == 'Caf Bar'
        before = _count(app_module)
        r = _post(client, _unique(elapsed_ms=10 ** 400), '10.0.3.9')
        assert r.status_code == 201 and _count(app_module) == before, 'no usable timing: dropped as a bot'

    def test_cloudflare_header_is_the_counted_connection(self, client):
        for i in range(5):
            assert _post(client, _unique(), f'10.9.9.{i}', headers={'CF-Connecting-IP': '203.0.113.5'}).status_code == 201
        r = _post(client, _unique(), '10.9.9.99', headers={'CF-Connecting-IP': '203.0.113.5'})
        assert r.status_code == 429, 'a fresh inner address in X-Forwarded-For does not reset the count'
        assert _post(client, _unique(), '10.9.9.99', headers={'CF-Connecting-IP': '203.0.113.6'}).status_code == 201

    def test_oversize_and_non_json_refused(self, client, app_module):
        before = _count(app_module)
        r = _post(client, _payload(notes='x' * 40000), '10.0.4.1')
        assert r.status_code == 413
        r = client.post('/api/public/intake', data='venue=x', content_type='application/x-www-form-urlencoded',
                        headers={'Origin': ORIGIN, 'X-Forwarded-For': '10.0.4.2'})
        assert r.status_code == 400
        assert _count(app_module) == before

    def test_public_form_needs_no_api_key_but_the_rest_still_does(self, client, app_module, monkeypatch):
        monkeypatch.setattr(app_module, 'API_KEY', 'test-api-key')
        assert _post(client, _payload(), '10.0.5.1').status_code == 201
        assert client.get('/api/intake', headers={'X-Admin-Token': ADMIN}).status_code == 401


class TestCors:
    def test_preflight_from_the_site_is_allowed(self, client):
        for origin in (ORIGIN, 'https://www.anuspirits.com', 'http://localhost:5500', 'http://127.0.0.1:8000'):
            r = client.options('/api/public/intake', headers={
                'Origin': origin, 'Access-Control-Request-Method': 'POST',
                'Access-Control-Request-Headers': 'content-type'})
            assert r.status_code == 204, origin
            assert r.headers.get('Access-Control-Allow-Origin') == origin
            assert 'POST' in r.headers.get('Access-Control-Allow-Methods', '')
            assert 'Content-Type' in r.headers.get('Access-Control-Allow-Headers', '')

    def test_other_origins_are_refused(self, client, app_module):
        for origin in ('https://evil.example', 'http://localhost.evil.example', 'https://anuspirits.com.evil.example'):
            r = client.options('/api/public/intake', headers={
                'Origin': origin, 'Access-Control-Request-Method': 'POST'})
            assert 'Access-Control-Allow-Origin' not in r.headers, origin
            assert r.status_code == 403
        before = _count(app_module)
        r = _post(client, _payload(), '10.0.6.1', origin='https://evil.example')
        assert r.status_code == 403 and 'Access-Control-Allow-Origin' not in r.headers
        assert _count(app_module) == before


class TestLimiter:
    def test_books_stay_bounded_whatever_the_sender_does(self, intake, monkeypatch):
        lim = intake._Limiter()
        monkeypatch.setattr(intake._Limiter, 'MAX_KEYS', 50)
        for i in range(500):
            lim.check(f'198.51.100.{i}' + 'z' * 500)
            lim.hit(f'198.51.100.{i}')
        assert len(lim.attempts) <= 50 and len(lim.accepted) <= 50
        assert max(len(k) for k in lim.attempts) <= 64
        for _ in range(200):
            lim.check('one-sender')
        assert len(lim.attempts['one-sender']) <= 31, 'a hammering sender cannot grow its own list'


class TestManagerRead:
    def test_list_refused_without_token(self, client, monkeypatch):
        monkeypatch.setenv('ADMIN_TOKEN', ADMIN)
        assert client.get('/api/intake').status_code == 403
        assert client.get('/api/intake', headers={'X-Admin-Token': 'wrong-token-of-same-size!'}).status_code == 403

    def test_a_manager_rep_session_cannot_read_entries(self, client, app_module, monkeypatch):
        monkeypatch.setenv('ADMIN_TOKEN', ADMIN)
        monkeypatch.setenv('OWNER_PASSCODE', 'owner-pass-1234')
        monkeypatch.setattr(app_module, '_session_rep_from_request', lambda: {'name': 'M', 'role': 'manager'})
        with app_module.app.test_request_context('/api/intake'):
            assert app_module._manager_ok() is True, 'the session does open manager screens'
        assert client.get('/api/intake').status_code == 403, 'but not venue contact details'
        assert client.get('/api/intake', headers={'X-Owner-Passcode': 'owner-pass-1234'}).status_code == 200
        assert client.get('/api/intake', headers={'X-Admin-Token': ADMIN}).status_code == 200

    def test_list_allowed_with_token_newest_first_and_csv(self, client, monkeypatch):
        monkeypatch.setenv('ADMIN_TOKEN', ADMIN)
        first = _post(client, _payload(venue=dict(_payload()['venue'], name='First Venue')), '10.0.7.1').get_json()['ref']
        second = _post(client, _payload(venue=dict(_payload()['venue'], name='Second Venue')), '10.0.7.2').get_json()['ref']
        r = client.get('/api/intake?limit=2', headers={'X-Admin-Token': ADMIN})
        assert r.status_code == 200
        entries = r.get_json()['entries']
        assert [e['ref'] for e in entries] == [second, first]
        assert entries[0]['contacts'][0]['name'] == 'Priya Shah' and entries[0]['products'][0] == 'rutland_square'
        csv_r = client.get('/api/intake?format=csv', headers={'X-Admin-Token': ADMIN})
        assert csv_r.status_code == 200 and csv_r.mimetype == 'text/csv'
        text = csv_r.get_data(as_text=True)
        assert text.startswith('ref,received_utc,status,venue') and second in text
        assert 'Rutland Square Chai Spiced Gin (LCBO 49902)' in text


class TestEmail:
    def test_email_body_escapes_a_script_venue_name(self, intake):
        record, errors = intake.validate(_payload(venue=dict(_payload()['venue'], name='<script>alert(1)</script> Bar')))
        assert not errors
        from datetime import datetime
        subject, html_body, text_body = intake.build_email(record, 'ANU-TEST01', datetime(2026, 12, 20, 20, 5))
        assert '<script>' not in html_body and '&lt;script&gt;' in html_body
        assert subject == 'New venue intake: <script>alert(1)</script> Bar, Toronto'
        assert 'Sunday 20 December 2026, 3:05 pm (Toronto time)' in text_body
        for dash in ('\u2014', '\u2013'):
            assert dash not in html_body and dash not in text_body and dash not in subject
        assert 'href="tel:4165550199"' in html_body and 'href="tel:+14165550100"' in html_body
        assert 'mailto:priya@saffrontable.example.ca' in html_body
        assert 'https://www.openstreetmap.org/node/123456' in html_body
        assert 'Bone Idyll London Dry Gin (LCBO 51603, arriving)' in text_body

    def test_sent_via_resend_with_reply_to_and_matches(self, client, app_module, intake, monkeypatch):
        with app_module.app.app_context():
            db = app_module.get_db()
            app_module._ensure_horeca_v2(db)
            db.execute("INSERT INTO agco_licensees (licence_number, name, city, licence_type, status) "
                       "VALUES ('LIC-77', 'The Copper Pot Restaurant', 'Hamilton', 'Liquor Sales Licence', 'Active')")
            db.execute("INSERT INTO horeca_accounts (name, city, postal, status) "
                       "VALUES ('Copper Pot', 'Hamilton', 'L8P 1A1', 'prospect')")
            db.commit()
            acct_id = db.execute("SELECT id FROM horeca_accounts WHERE name = 'Copper Pot'").fetchone()[0]
        sent = {}

        class _Resp:
            status_code = 200

        def fake_post(url, **kw):
            sent['url'], sent['json'] = url, kw['json']
            return _Resp()

        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        monkeypatch.setenv('ALERT_EMAIL_FROM', 'alerts@anuspirits.com')
        monkeypatch.delenv('INTAKE_EMAIL_TO', raising=False)
        monkeypatch.setattr(intake, '_http_post', fake_post)
        venue = dict(_payload()['venue'], name='Copper Pot', city='Hamilton', postal='L8P1A1')
        r = _post(client, _payload(venue=venue), '10.0.8.1')
        assert r.status_code == 201
        body = r.get_json()
        assert 'agco' not in str(body).lower() and 'account' not in str(body).lower()
        msg = sent['json']
        assert sent['url'] == 'https://api.resend.com/emails'
        assert msg['to'] == ['sales@anuspirits.com'] and msg['from'] == 'Anu Spirits <alerts@anuspirits.com>'
        assert msg['reply_to'] == 'priya@saffrontable.example.ca'
        assert msg['subject'] == 'New venue intake: Copper Pot, Hamilton'
        assert 'LIC-77' in msg['text'] and f'#{acct_id} Copper Pot' in msg['text']
        with _db(app_module) as c:
            row = c.execute('SELECT email_status, email_sent_at, agco_licence_match, matched_account_id '
                            'FROM customer_intake WHERE ref = ?', (body['ref'],)).fetchone()
        assert row['email_status'] == 'sent' and row['email_sent_at']
        assert row['agco_licence_match'] == 'LIC-77' and row['matched_account_id'] == acct_id

    def test_failed_email_keeps_the_entry_and_the_retry_job_sends_it(self, client, app_module, intake, monkeypatch):
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: _Resp(403))
        r = _post(client, _unique(), '10.0.9.1')
        assert r.status_code == 201
        ref = r.get_json()['ref']
        row = _row(app_module, ref)
        assert row['email_status'] == 'failed: http 403' and row['email_tries'] == 1
        # Resend is fixed: the scheduled job sends it, once.
        sent = []
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: sent.append(kw['json']) or _Resp(200))
        assert intake.retry_unsent_emails(limit=500) >= 1
        row = _row(app_module, ref)
        assert row['email_status'] == 'sent' and row['email_tries'] == 2 and row['email_sent_at']
        assert any(ref in m['text'] for m in sent)
        n = len(sent)
        intake.retry_unsent_emails(limit=500)
        assert not any(ref in m['text'] for m in sent[n:]), 'a sent entry is never sent again'

    def test_retry_job_gives_up_after_the_last_try_and_picks_up_lost_sends(self, client, app_module, intake, monkeypatch):
        r = _post(client, _unique(), '10.0.9.2')  # no key yet: not_configured
        ref = r.get_json()['ref']
        assert _row(app_module, ref)['email_status'] == 'not_configured'
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: _Resp(500))
        monkeypatch.setenv('INTAKE_RETRY_SECONDS', '0')
        for _ in range(10):
            intake.retry_unsent_emails(limit=500)
        row = _row(app_module, ref)
        assert row['email_status'] == 'failed: http 500' and row['email_tries'] == intake.EMAIL_MAX_TRIES
        # A send lost to a restart: still 'pending' long after it was stored.
        r = _post(client, _unique(), '10.0.9.3')
        ref2 = r.get_json()['ref']
        with _db(app_module) as c:
            c.execute("UPDATE customer_intake SET email_status = 'pending', email_tries = 0, "
                      "created_at = datetime('now', '-30 minutes') WHERE ref = ?", (ref2,))
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: _Resp(200))
        intake.retry_unsent_emails(limit=500)
        assert _row(app_module, ref2)['email_status'] == 'sent'

    def test_real_background_thread_answers_first_then_sends(self, app_module, monkeypatch):
        mod = app_module.intake
        mod.limiter.reset()
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        gate = threading.Event()

        def slow_post(url, **kw):
            gate.wait(5)
            return _Resp(200)

        monkeypatch.setattr(mod, '_http_post', slow_post)
        client = app_module.app.test_client()
        t0 = time.time()
        r = _post(client, _unique(), '10.0.9.4')
        assert r.status_code == 201 and time.time() - t0 < 3, 'the visitor never waits on email'
        ref = r.get_json()['ref']
        assert _row(app_module, ref)['email_status'] == 'pending'
        gate.set()
        for t in [t for t in threading.enumerate() if t.name == 'intake-email']:
            t.join(10)
        assert _row(app_module, ref)['email_status'] == 'sent'

    def test_mailto_is_encoded_and_reply_to_only_for_plain_addresses(self, intake):
        from datetime import datetime
        p = _payload()
        p['contacts'][0] = dict(p['contacts'][0], email='a?cc=x@evil.example.com')
        record, errors = intake.validate(p)
        assert not errors
        _, html_body, _ = intake.build_email(record, 'ANU-TEST02', datetime(2026, 12, 20, 20, 5))
        assert 'mailto:a%3Fcc%3Dx@evil.example.com' in html_body and 'mailto:a?cc' not in html_body
        assert intake.reply_address(record) == ''
        record['contacts'][0]['email'] = "o'neil+bar@example.com"
        assert intake.reply_address(record) == "o'neil+bar@example.com"

    def test_consent_is_named_for_the_person_who_ticked_it(self, client, app_module, intake, monkeypatch):
        from datetime import datetime
        record, _ = intake.validate(_payload())
        _, html_body, text_body = intake.build_email(record, 'ANU-TEST03', datetime(2026, 12, 20, 20, 5))
        assert 'Consent given by Priya Shah on the form.' in text_body
        assert 'Colleagues they added have not consented themselves' in text_body
        assert 'name Priya Shah as the referral' in text_body and 'COLLEAGUES THEY ADDED' in text_body
        assert 'Consent given by Priya Shah on the form.' in html_body
        solo, _ = intake.validate(_payload(contacts=[_payload()['contacts'][0]]))
        assert intake.consent_note(solo) == 'Consent given by Priya Shah on the form.'
        monkeypatch.setenv('ADMIN_TOKEN', ADMIN)
        _post(client, _unique(venue=dict(_payload()['venue'], name='Consent Column Bar')), '10.0.9.5')
        text = client.get('/api/intake?format=csv', headers={'X-Admin-Token': ADMIN}).get_data(as_text=True)
        assert text.splitlines()[0].endswith(',consent_note')
        assert 'Colleagues they added have not consented themselves' in text

    def test_an_earlier_opt_out_is_flagged_to_sales(self, client, app_module, intake, monkeypatch):
        with app_module.app.app_context():
            db = app_module.get_db()
            app_module._ensure_outreach(db)
            db.execute("INSERT INTO outreach_suppression (destination, channel, reason) "
                       "VALUES ('6475550123', 'all', 'unsubscribe')")
            db.commit()
        sent = []
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: sent.append(kw['json']) or _Resp(200))
        r = _post(client, _unique(venue=dict(_payload()['venue'], name='Opt Out Check Bar')), '10.0.9.6')
        assert r.status_code == 201
        text = sent[-1]['text']
        assert 'ON THE DO-NOT-CONTACT LIST' in text
        assert 'Dev Rao (6475550123) asked us to stop (all channels)' in text and 'Do not message them.' in text
        assert 'Priya Shah (' not in text.split('ON THE DO-NOT-CONTACT LIST')[1].split('KEY CONTACT')[0]

    def test_no_dashes_or_banned_words_in_the_email(self, intake):
        from datetime import datetime
        record, _ = intake.validate(_payload())
        optouts = [(1, record['contacts'][1], '6475550123', 'all', '2026-11-03 10:00:00')]
        subject, html_body, text_body = intake.build_email(record, 'ANU-TEST04', datetime(2026, 12, 20, 20, 5),
                                                           None, None, optouts)
        words = ('delve', 'seamless', 'elevate', 'unlock', 'harness', 'robust', 'tapestry', 'vibrant',
                 'testament', 'landscape', 'bustling', 'curated', 'not just', 'discount')
        for body in (subject, html_body, text_body):
            assert '—' not in body and '–' not in body
            low = body.lower()
            for w in words:
                assert w not in low, w


def test_social_label_matches_the_brochure(app_module):
    assert app_module.intake.GOALS_PARTNER['social'] == 'Social media support'


def test_consent_wording_on_the_page_matches_the_record():
    """The two consent labels on partner.html must be the exact sentences
    stored with every entry; a change to either needs a new CONSENT_VERSION."""
    page = os.environ.get('PARTNER_HTML') or os.path.join(ROOT, '..', '..', 'ASPL', 'deploy', 'partner.html')
    if not os.path.exists(page):
        pytest.skip('partner.html is not beside this repo')
    import html as _html
    import intake as intake_mod
    with open(page, encoding='utf-8') as f:
        src = f.read()
    labels = {}
    for box in ('consent_age', 'consent_contact'):
        m = re.search(r'<span[^>]*id="' + box + r'_text"[^>]*>(.*?)</span>', src, re.S)
        assert m, box
        labels[box] = ' '.join(_html.unescape(re.sub(r'<[^>]+>', '', m.group(1))).split())
    assert labels['consent_age'] == intake_mod.CONSENT_AGE_TEXT
    assert labels['consent_contact'] == intake_mod.CONSENT_CONTACT_TEXT


def test_page_lists_the_same_range_and_goals_as_the_record():
    """Sales reads the email built from intake.py; the venue picked from the
    page. The product names, LCBO numbers and goal labels must agree."""
    page = os.environ.get('PARTNER_HTML') or os.path.join(ROOT, '..', '..', 'ASPL', 'deploy', 'partner.html')
    if not os.path.exists(page):
        pytest.skip('partner.html is not beside this repo')
    import intake as intake_mod
    with open(page, encoding='utf-8') as f:
        src = f.read()
    rows = re.findall(r"\{ k: '([a-z_]+)', g: '[^']*', brand: '[^']*', name: '[^']*', label: '([^']*)', lcbo: '(\d+)'", src)
    assert rows, 'PRODUCTS not found on the page'
    page_products = {k: (label, lcbo) for k, label, lcbo in rows}
    assert page_products == {k: (v[0], v[1]) for k, v in intake_mod.PRODUCTS.items()}
    for name, table in (('GOALS_B', intake_mod.GOALS_BUSINESS), ('GOALS_P', intake_mod.GOALS_PARTNER)):
        block = re.search(r'var ' + name + r' = \[(.*?)\];', src, re.S)
        assert block, name
        pairs = dict(re.findall(r"\['([a-z_]+)', '([^']*)'", block.group(1)))
        assert pairs == table, name


def test_table_rides_the_backup_by_ref_and_is_protected(app_module):
    assert dict(app_module._EXPORT_TABLES)['customer_intake'] == 'ref'
    assert 'customer_intake' in app_module._RETENTION_PROTECTED_TABLES
    line = app_module.intake.backup_summary({'rows': [
        {'email_status': 'sent'}, {'email_status': 'held'}, {'email_status': 'failed: http 500'},
        {'email_status': 'pending'}]})
    assert line.startswith('Venue intake forms: 4 stored, 2 not yet emailed to sales, 1 held')


def test_restore_adds_missing_entries_by_ref_and_never_overwrites(client, app_module, monkeypatch):
    monkeypatch.setenv('ADMIN_TOKEN', ADMIN)
    r = _post(client, _unique(venue=dict(_payload()['venue'], name='Restore Check Bar')), '10.0.9.7')
    ref = r.get_json()['ref']
    here = _row(app_module, ref)
    cols = ['id', 'ref', 'created_at', 'venue_name', 'contacts_json', 'consent_text']
    payload = {'tables': {'customer_intake': {'columns': cols, 'rows': [
        {'id': 1, 'ref': ref, 'created_at': here['created_at'], 'venue_name': 'OVERWRITTEN',
         'contacts_json': '[]', 'consent_text': ''},
        {'id': 1, 'ref': 'ANU-RESTO1', 'created_at': '2026-12-01 10:00:00', 'venue_name': 'From Backup',
         'contacts_json': '[]', 'consent_text': ''},
    ]}}}
    out = client.post('/api/admin/import?mode=merge', json=payload, headers={'X-Admin-Token': ADMIN}).get_json()
    res = out['tables']['customer_intake']
    assert res['inserted'] == 1 and res['skipped'] == 1 and res['error'] is None
    assert _row(app_module, ref)['venue_name'] == 'Restore Check Bar', 'an entry here is never overwritten'
    restored = _row(app_module, 'ANU-RESTO1')
    assert restored['venue_name'] == 'From Backup' and restored['id'] != 1, 'the id comes from the database'


class TestBrevoEmail:
    def test_brevo_sends_first_from_the_verified_sender(self, client, app_module, intake, monkeypatch):
        sent = []
        monkeypatch.setenv('BREVO_API_KEY', 'xkeysib-test')
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
        monkeypatch.delenv('INTAKE_EMAIL_FROM', raising=False)
        monkeypatch.delenv('INTAKE_EMAIL_TO', raising=False)
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: sent.append((url, kw)) or _Resp(201))
        r = _post(client, _unique(), '10.0.11.1')
        assert r.status_code == 201
        ref = r.get_json()['ref']
        assert len(sent) == 1, 'Brevo took it, so Resend is never called'
        url, kw = sent[0]
        assert url == 'https://api.brevo.com/v3/smtp/email' and kw['headers']['api-key'] == 'xkeysib-test'
        msg = kw['json']
        assert msg['sender'] == {'name': 'Anu Spirits partner form', 'email': 'sales@anuspirits.com'}
        assert msg['to'] == [{'email': 'sales@anuspirits.com'}]
        assert msg['replyTo'] == {'email': 'priya@saffrontable.example.ca'}
        assert ref in msg['textContent'] and ref in msg['htmlContent']
        assert 'TELL US MORE' in msg['textContent'] and 'Tell us more' in msg['htmlContent']
        assert _row(app_module, ref)['email_status'] == 'sent'

    def test_a_brevo_refusal_falls_back_to_resend(self, client, app_module, intake, monkeypatch):
        urls = []
        monkeypatch.setenv('BREVO_API_KEY', 'xkeysib-test')
        monkeypatch.setenv('RESEND_API_KEY', 're_test_key')

        def fake(url, **kw):
            urls.append(url)
            return _Resp(400) if 'brevo' in url else _Resp(200)
        monkeypatch.setattr(intake, '_http_post', fake)
        r = _post(client, _unique(), '10.0.11.2')
        assert _row(app_module, r.get_json()['ref'])['email_status'] == 'sent'
        assert urls == ['https://api.brevo.com/v3/smtp/email', 'https://api.resend.com/emails'], 'a 400 is not retried'

    def test_brevo_only_failure_is_recorded_and_the_retry_job_sends_it(self, client, app_module, intake, monkeypatch):
        monkeypatch.setenv('BREVO_API_KEY', 'xkeysib-test')
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: _Resp(401))
        r = _post(client, _unique(), '10.0.11.3')
        ref = r.get_json()['ref']
        assert _row(app_module, ref)['email_status'] == 'failed: brevo http 401'
        monkeypatch.setattr(intake, '_http_post', lambda url, **kw: _Resp(201))
        assert intake.retry_unsent_emails(limit=500) >= 1
        assert _row(app_module, ref)['email_status'] == 'sent'

    def test_keepalive_uses_the_key_and_logs_the_status_only(self, intake, monkeypatch, capsys):
        got = {}

        def fake_get(url, **kw):
            got['url'], got['kw'] = url, kw
            return _Resp(200)
        monkeypatch.setattr(intake, '_http_get', fake_get)
        assert intake.brevo_keepalive() is None and not got, 'no key, no call'
        monkeypatch.setenv('BREVO_API_KEY', 'xkeysib-secret-value')
        assert intake.brevo_keepalive() == 200
        assert got['url'] == 'https://api.brevo.com/v3/smtp/statistics/aggregatedReport'
        assert got['kw']['headers']['api-key'] == 'xkeysib-secret-value'
        assert 'xkeysib-secret-value' not in capsys.readouterr().out, 'the key never reaches the log'

    def test_sender_can_be_overridden(self, intake, monkeypatch):
        monkeypatch.setenv('INTAKE_EMAIL_FROM', 'Anu Spirits <sales@anuspirits.com>')
        assert intake._brevo_sender() == {'name': 'Anu Spirits', 'email': 'sales@anuspirits.com'}
        monkeypatch.setenv('INTAKE_EMAIL_FROM', 'sales@anuspirits.com')
        assert intake._brevo_sender() == {'name': 'Anu Spirits', 'email': 'sales@anuspirits.com'}


class TestProgramGoals:
    """Somewhere New, the Anu partner program (21 Dec 2026): twelve goals for
    the business and twelve for us as their partner, the same keys and labels
    as partner.html, and every one reaches sales in the email."""

    NEW_B = ['table_value', 'seasonal_features', 'memorable_experiences']
    NEW_P = ['cocktail_menus', 'feature_menus', 'tasting_menus', 'event_partnerships', 'guest_experiences']
    OLD_B = ['grow_drink_sales', 'signature_cocktails', 'new_guests', 'pour_cost', 'quiet_nights',
             'events', 'stand_out', 'menu_pairings', 'team_training']
    OLD_P = ['staff_sessions', 'serves', 'social', 'print', 'margin', 'lcbo_ordering', 'responsible']

    def test_both_lists_hold_twelve_goals(self, intake):
        assert len(intake.GOALS_BUSINESS) == 12 and len(intake.GOALS_PARTNER) == 12
        assert set(self.NEW_B) <= set(intake.GOALS_BUSINESS)
        assert set(self.NEW_P) <= set(intake.GOALS_PARTNER)
        assert intake.GOALS_BUSINESS['table_value'] == 'Higher value per table from premium serves and pairings'
        assert intake.GOALS_PARTNER['event_partnerships'] == 'Events and event partnerships'
        assert intake.GOALS_PARTNER['margin'] == 'Profit per serve'

    def test_new_goal_keys_are_accepted_and_stored_in_order(self, client, app_module):
        import json
        gb = self.NEW_B + ['grow_drink_sales']
        gp = self.NEW_P + ['margin', 'staff_sessions']
        r = _post(client, _unique(goals_business=gb, goals_partner=gp), '10.0.12.1')
        assert r.status_code == 201, r.get_json()
        row = _row(app_module, r.get_json()['ref'])
        assert json.loads(row['goals_business_json']) == gb
        assert json.loads(row['goals_partner_json']) == gp

    def test_keys_from_the_earlier_form_still_go_through(self, client, intake):
        """A venue with the old page still open, or a saved draft, sends the
        earlier keys. Every one of them is still on the list."""
        assert set(self.OLD_B) <= set(intake.GOALS_BUSINESS)
        assert set(self.OLD_P) <= set(intake.GOALS_PARTNER)
        r = _post(client, _unique(goals_business=self.OLD_B, goals_partner=self.OLD_P), '10.0.12.2')
        assert r.status_code == 201, r.get_json()

    def test_a_goal_not_on_the_list_is_refused(self, client, app_module):
        before = _count(app_module)
        r = _post(client, _unique(goals_partner=['cocktail_menus', 'build_your_list']), '10.0.12.3')
        assert r.status_code == 400 and 'goals_partner' in r.get_json()['errors']
        r = _post(client, _unique(goals_business=['table_value', 'pour_more']), '10.0.12.4')
        assert r.status_code == 400 and 'goals_business' in r.get_json()['errors']
        assert _count(app_module) == before

    def test_email_names_every_goal_under_its_heading(self, intake):
        from datetime import datetime
        record, errors = intake.validate(_payload(goals_business=list(intake.GOALS_BUSINESS),
                                                  goals_partner=list(intake.GOALS_PARTNER)))
        assert not errors, errors
        subject, html_body, text_body = intake.build_email(record, 'ANU-TEST05', datetime(2026, 12, 21, 11, 0))
        biz = text_body.split('THEIR GOALS FOR THE BUSINESS\n')[1].split('\n\n')[0].split('\n')
        partner = text_body.split('WHAT THEY WANT FROM US AS THEIR BEVERAGE PARTNER\n')[1].split('\n\n')[0].split('\n')
        assert [x for x in biz if x.startswith('- ')] == [f'- {v}' for v in intake.GOALS_BUSINESS.values()]
        assert [x for x in partner if x.startswith('- ')] == [f'- {v}' for v in intake.GOALS_PARTNER.values()]
        for label in ('Grow bar revenue with better serves', 'Higher value per table from premium serves and pairings',
                      'A feature list that changes with the seasons', 'Guest experiences people remember',
                      'A team that knows every bottle', 'Cocktail menus', 'Feature menus', 'Tasting menus and flights',
                      'Events and event partnerships', 'Guest experiences', 'Profit per serve',
                      'Serve specs for every bottle'):
            assert label in html_body, label
        assert html_body.index('Their goals for the business') < html_body.index('Higher value per table')
        assert html_body.index('What they want from us as their beverage partner') < html_body.index('Cocktail menus')

    def test_no_dashes_or_restricted_words_with_every_goal_picked(self, intake):
        from datetime import datetime
        record, _ = intake.validate(_payload(goals_business=list(intake.GOALS_BUSINESS),
                                             goals_partner=list(intake.GOALS_PARTNER)))
        subject, html_body, text_body = intake.build_email(record, 'ANU-TEST06', datetime(2026, 12, 21, 11, 5))
        words = ('delve', 'seamless', 'elevate', 'unlock', 'harness', 'robust', 'tapestry', 'vibrant',
                 'testament', 'landscape', 'bustling', 'curated', 'not just', 'discount')
        for body in (subject, html_body, text_body):
            assert '\u2014' not in body and '\u2013' not in body
            low = body.lower()
            for w in words:
                assert w not in low, w
        labels = ' '.join(list(intake.GOALS_BUSINESS.values()) + list(intake.GOALS_PARTNER.values())).lower()
        for w in ('free', 'rebate', 'volume pricing', 'deal', 'discount', 'drink more'):
            assert not re.search(r'\b' + w + r'\b', labels), w
