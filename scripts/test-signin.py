#!/usr/bin/env python3
"""Local test for the sign-in bridge (crew-signin.py), read out of infra/kirocrew.yaml.
Usage: python3 scripts/test-signin.py [TEMPLATE]   (needs PyYAML and openssl)
Uses a throwaway P-256 key (openssl), real ES256 signatures, a fake mint command, a real HTTP server on 127.0.0.1."""
import base64, http.client, importlib.util, io, json, os, subprocess, sys, tempfile, threading, time, contextlib
import yaml

TEMPLATE = sys.argv[1] if len(sys.argv) > 1 else 'infra/kirocrew.yaml'


class _L(yaml.SafeLoader):
    pass


_L.add_multi_constructor('!', lambda loader, suffix, node: None)  # intrinsic tags are not evaluated here
_files = yaml.load(open(TEMPLATE), _L)['Resources']['LaunchTemplate']['Metadata']['AWS::CloudFormation::Init']['config']['files']
SRC = os.path.join(tempfile.mkdtemp(), 'crew-signin.py')  # the bridge exactly as the template ships it
open(SRC, 'w').write(_files['/usr/local/bin/crew-signin.py']['content'])
ALB = 'arn:aws:elasticloadbalancing:us-east-1:111111111111:loadbalancer/app/test/abc'
os.environ.update(SIGNIN_DOMAIN='crew.example.test', SIGNIN_ALB_ARN=ALB, SIGNIN_REGION='us-east-1', SIGNIN_PORT='0')
spec = importlib.util.spec_from_file_location('signin', SRC)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

d = tempfile.mkdtemp()
subprocess.run(['openssl', 'ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', d + '/k.pem'], check=True, capture_output=True)
pub = subprocess.run(['openssl', 'ec', '-in', d + '/k.pem', '-pubout'], check=True, capture_output=True).stdout
subprocess.run(['openssl', 'ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', d + '/other.pem'], check=True, capture_output=True)

b64 = lambda b: base64.urlsafe_b64encode(b).decode()  # keeps '=' padding, as the ALB does


def raw_from_der(der):
    assert der[0] == 0x30
    i, out = 2, []
    for _ in range(2):
        assert der[i] == 2
        n = der[i + 1]
        out.append(der[i + 2:i + 2 + n].lstrip(b'\0').rjust(32, b'\0'))
        i += 2 + n
    return b''.join(out)


def make(hdr=None, claims=None, key='k.pem'):
    h = {'typ': 'JWT', 'kid': '12345678-1234-1234-1234-123456789abc', 'alg': 'ES256', 'signer': ALB, 'iss': 'x', 'client': 'c', 'exp': int(time.time()) + 60}
    h.update(hdr or {})
    c = {'sub': 'user-1', 'email': 'Alice@Example.test', 'exp': int(time.time()) + 60}
    c.update(claims or {})
    si = b64(json.dumps(h).encode()) + '.' + b64(json.dumps(c).encode())
    der = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', d + '/' + key], input=si.encode(), check=True, capture_output=True).stdout
    return si + '.' + b64(raw_from_der(der))


m.pubkey = lambda kid: pub
FAKE_TOKEN = 'eyJhbGciOiJIUzI1NiJ9.' + 'A' * 60 + '.' + 'B' * 43
m.MINT = ['/bin/sh', '-c', 'echo "http://localhost:5476?token=%s"; echo; echo "https://crew.example.test/?token=%s"' % (FAKE_TOKEN, FAKE_TOKEN)]

srv = m.ThreadingHTTPServer(('127.0.0.1', 0), m.Handler)
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
log = io.StringIO()


def get(path, jwt=None):
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    c.request('GET', path, headers={'x-amzn-oidc-data': jwt} if jwt else {})
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read().decode()


fails = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        fails.append(name)


with contextlib.redirect_stderr(log):
    s, h, _ = get('/healthz'); check('healthz 200', s == 200)
    s, h, _ = get('/other'); check('unknown path 404', s == 404)
    s, h, _ = get('/signin'); check('no header -> 401', s == 401)
    s, h, _ = get('/signin', make()); check('valid -> 302', s == 302)
    check('Location is fixed domain + token', h.get('Location') == 'https://crew.example.test/?token=' + FAKE_TOKEN)
    check('no-store + no-referrer', h.get('Cache-Control') == 'no-store' and h.get('Referrer-Policy') == 'no-referrer')
    m._last.clear()
    s, _, _ = get('/signin', make(claims={'sub': 'u2'}) ); check('second user ok', s == 302)
    s, _, _ = get('/signin', make(claims={'sub': 'u2'})); check('same user again within 5s -> 429', s == 429)
    s, _, _ = get('/signin', make(hdr={'signer': 'arn:aws:elasticloadbalancing:us-east-1:222222222222:loadbalancer/app/evil/x'})); check('other ALB signer -> 403', s == 403)
    s, _, _ = get('/signin', make(claims={'sub': 'u3', 'exp': int(time.time()) - 5})); check('expired -> 403', s == 403)
    s, _, _ = get('/signin', make(key='other.pem', claims={'sub': 'u4'})); check('wrong key -> 403', s == 403)
    t = make(claims={'sub': 'u5'}); a, b, c = t.split('.')
    forged = a + '.' + b64(json.dumps({'sub': 'admin', 'exp': int(time.time()) + 60}).encode()) + '.' + c
    s, _, _ = get('/signin', forged); check('tampered payload -> 403', s == 403)
    s, _, _ = get('/signin', make(hdr={'kid': '../../etc/passwd'}, claims={'sub': 'u6'})); check('bad kid -> 403', s == 403)
    s, _, _ = get('/signin', make(hdr={'alg': 'none'}, claims={'sub': 'u7'})); check('alg none -> 403', s == 403)
    s, _, _ = get('/signin', 'a.b'); check('garbage -> 403', s == 403)
    m.ALLOWED = {'bob@example.test'}
    s, _, _ = get('/signin', make(claims={'sub': 'u8'})); check('allowlist set, not listed -> 403', s == 403)
    m.ALLOWED = {'alice@example.test'}
    s, _, _ = get('/signin', make(claims={'sub': 'u9'})); check('allowlist set, listed (case-insens) -> 302', s == 302)
    m.ALLOWED = set()
    m.MINT = ['/bin/false']
    s, _, body = get('/signin', make(claims={'sub': 'u10'})); check('mint fails -> 503, no token in body', s == 503 and FAKE_TOKEN not in body)
    m.MINT = ['/bin/sh', '-c', 'echo nothing']
    s, _, _ = get('/signin', make(claims={'sub': 'u11'})); check('no token in output -> 503', s == 503)

check('token never in the log', FAKE_TOKEN not in log.getvalue() and 'eyJ' not in log.getvalue())
check('log names the user', 'Alice@Example.test' in log.getvalue())
print('\n'.join(log.getvalue().splitlines()[:4]))
print('FAILED: %s' % fails if fails else 'ALL PASSED')
sys.exit(1 if fails else 0)
