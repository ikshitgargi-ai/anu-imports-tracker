#!/usr/bin/env python3
"""Runs this app on this Mac, so the website's forms can be tested against the
real code with a throwaway database and no way to send an email.

    python3 scripts/local_form_server.py                  http://127.0.0.1:5077, a new empty database
    python3 scripts/local_form_server.py --dir FOLDER     keep the database and the outbox in FOLDER
    python3 scripts/local_form_server.py --real-limits    the live limits (five entries an hour)
    python3 scripts/local_form_server.py --fail-store     every valid brand application answers 503
    python3 scripts/local_form_server.py --delay 8        answer every form eight seconds late

What sales would have received is written to FOLDER/outbox: one .html, .txt
and .json file for each email. Read the stored entries back with
    curl -s -H 'X-Admin-Token: local-test' http://127.0.0.1:5077/api/brand-applications

Why no real email can leave this process:
1. It starts from an almost empty environment, so it holds no key to a mail
   service, no database address and no LCBO sign-in.
2. The one function these forms use to reach a mail service
   (intake._http_post) is replaced by one that writes the email to the
   outbox folder.
3. Every network connection that is not to this Mac is refused, and it checks
   that before it starts.
4. No scheduler runs, so nothing calls out in the background.
"""
import argparse
import json
import os
import re
import socket
import sys
import tempfile
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
KEEP = ('PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TMPDIR', 'TZ')
REFUSED = 'refused: the local form server only talks to this Mac'


def only_this_mac():
    """Refuses every lookup and connection that is not to this Mac."""
    here = ('127.0.0.1', '::1', 'localhost', '', None)
    lookup, connect, connect_ex = socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex

    def check(host):
        if host not in here:
            raise OSError(f'{REFUSED} ({host})')

    def guarded_lookup(host, *args, **kw):
        check(host)
        return lookup(host, *args, **kw)

    def guarded(real):
        def call(self, address):
            if isinstance(address, tuple):
                check(address[0])
            return real(self, address)
        return call

    socket.getaddrinfo = guarded_lookup
    socket.socket.connect = guarded(connect)
    socket.socket.connect_ex = guarded(connect_ex)
    try:
        socket.create_connection(('api.brevo.com', 443), timeout=3).close()
    except OSError as ex:
        if REFUSED in str(ex):
            return
    sys.exit('The network guard is not working, so the server did not start.')


def main():
    ap = argparse.ArgumentParser(description='The website forms against a throwaway local database.')
    ap.add_argument('--port', type=int, default=5077)
    ap.add_argument('--dir', default='', help='folder for the database and the outbox (default: a new one)')
    ap.add_argument('--real-limits', action='store_true')
    ap.add_argument('--fail-store', action='store_true')
    ap.add_argument('--delay', type=float, default=0)
    args = ap.parse_args()

    folder = os.path.abspath(args.dir) if args.dir else tempfile.mkdtemp(prefix='anu_form_test_')
    outbox = os.path.join(folder, 'outbox')
    os.makedirs(outbox, exist_ok=True)

    only_this_mac()
    for name in list(os.environ):
        if name not in KEEP:
            del os.environ[name]
    os.environ.update(DB_DIR=folder, ADMIN_TOKEN='local-test', BREVO_API_KEY='not-a-real-key',
                      INTAKE_RETRY_SECONDS='0', DISABLE_SCHEDULERS='1', SALVAGE_RESTORE_DISABLED='1')
    if not args.real_limits:
        for name in ('LIMIT_HOUR', 'LIMIT_DAY', 'ATTEMPTS_HOUR'):
            os.environ['INTAKE_' + name] = os.environ['INTAKE_WIDE_' + name] = '100000'
    # Some of the app's timers do not look at DISABLE_SCHEDULERS; without this
    # library none of them can start.
    sys.modules['apscheduler'] = None

    sys.path.insert(0, ROOT)
    import app as tracker
    if tracker.USE_POSTGRES:
        sys.exit('This would use a real database, so the server did not start.')

    class Accepted:
        status_code = 201

    def to_outbox(url, **kw):
        mail = kw['json']
        ref = re.search(r'(?:APP|ANU)-[A-Z0-9]{6}', mail['textContent'])
        name = f"{len(os.listdir(outbox)) // 3 + 1:03d}_{ref.group(0) if ref else 'email'}"
        for ending, text in (('html', mail['htmlContent']), ('txt', mail['textContent']),
                             ('json', json.dumps({k: v for k, v in mail.items() if not k.endswith('Content')},
                                                 indent=1, ensure_ascii=False))):
            with open(os.path.join(outbox, f'{name}.{ending}'), 'w', encoding='utf-8') as f:
                f.write(text)
        print(f'[local] not sent, written to {os.path.join(outbox, name)}.html', flush=True)
        return Accepted

    tracker.intake._http_post = to_outbox

    if args.fail_store:
        def away(*_args, **_kw):
            raise RuntimeError('local test: the database is away')
        tracker.brand_applications.store = away

    if args.delay:
        @tracker.app.before_request
        def _late():
            from flask import request
            if request.method == 'POST' and request.path.startswith('/api/public/'):
                time.sleep(args.delay)

    print(f'[local] http://127.0.0.1:{args.port}   database and outbox: {folder}', flush=True)
    tracker.app.run(host='127.0.0.1', port=args.port, debug=False, use_reloader=False, threaded=True)


if __name__ == '__main__':
    main()
