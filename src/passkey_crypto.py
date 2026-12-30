"""Pure-Python key pairs and signatures for the passkey service.

The Lambda Python runtime has no cryptography library (see mail_crypto.py),
and a software authenticator needs only three things: make a key pair, sign
a few hundred bytes, and write keys out in the formats browsers and server
libraries read. So this module carries:

  es256  ECDSA P-256 + SHA-256, deterministic nonces (RFC 6979)  COSE alg -7
  eddsa  Ed25519 (RFC 8032)                                      COSE alg -8
  rs256  RSASSA-PKCS1-v1_5 + SHA-256, 2048-bit keys              COSE alg -257

plus DER (PKCS#8 private keys, SubjectPublicKeyInfo public keys), JWK, COSE
keys and the small CBOR encoder they need. Only signing is ever done here:
the relying party (the application under test) is the one that verifies.
"""
import base64
import hashlib
import hmac
import secrets

# ------------------------------------------------------------------ helpers
def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b'=').decode('ascii')


def b64url_decode(s):
    s = str(s).strip()
    s += '=' * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s.replace('+', '-').replace('/', '_'))


def _i2b(n, length=None):
    if length is None:
        length = max(1, (n.bit_length() + 7) // 8)
    return n.to_bytes(length, 'big')


def _b2i(b):
    return int.from_bytes(b, 'big')


# ------------------------------------------------------------------ CBOR (encode only)
def cbor(v):
    """Canonical-enough CBOR for COSE keys and attestation objects: ints, bytes,
    text, lists, dicts (keys sorted the RFC 7049 canonical way), bools, None."""
    if v is True:
        return b'\xf5'
    if v is False:
        return b'\xf4'
    if v is None:
        return b'\xf6'
    if isinstance(v, int):
        return _cbor_head(0, v) if v >= 0 else _cbor_head(1, -1 - v)
    if isinstance(v, (bytes, bytearray)):
        return _cbor_head(2, len(v)) + bytes(v)
    if isinstance(v, str):
        b = v.encode('utf-8')
        return _cbor_head(3, len(b)) + b
    if isinstance(v, (list, tuple)):
        return _cbor_head(4, len(v)) + b''.join(cbor(x) for x in v)
    if isinstance(v, dict):
        items = [(cbor(k), cbor(x)) for k, x in v.items()]
        items.sort(key=lambda kv: (len(kv[0]), kv[0]))
        return _cbor_head(5, len(items)) + b''.join(k + x for k, x in items)
    raise TypeError('cannot CBOR-encode %r' % type(v))


def _cbor_head(major, n):
    if n < 24:
        return bytes([major << 5 | n])
    for ai, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
        if n < 1 << (8 * size):
            return bytes([major << 5 | ai]) + n.to_bytes(size, 'big')
    raise ValueError('CBOR integer too large')


# ------------------------------------------------------------------ DER
def _der_len(n):
    if n < 0x80:
        return bytes([n])
    b = _i2b(n)
    return bytes([0x80 | len(b)]) + b


def der(tag, content):
    return bytes([tag]) + _der_len(len(content)) + content


def der_int(n):
    b = _i2b(n)
    if b[0] & 0x80:
        b = b'\x00' + b
    return der(0x02, b)


def der_seq(*parts):
    return der(0x30, b''.join(parts))


def der_oid(dotted):
    nums = [int(x) for x in dotted.split('.')]
    out = bytearray([40 * nums[0] + nums[1]])
    for n in nums[2:]:
        chunk = [n & 0x7f]
        n >>= 7
        while n:
            chunk.append(0x80 | (n & 0x7f))
            n >>= 7
        out.extend(reversed(chunk))
    return der(0x06, bytes(out))


def der_parse(data, pos=0):
    """One TLV at pos -> (tag, content, next_pos)."""
    if pos + 2 > len(data):
        raise ValueError('truncated DER')
    tag = data[pos]
    ln = data[pos + 1]
    pos += 2
    if ln & 0x80:
        k = ln & 0x7f
        if k == 0 or k > 4 or pos + k > len(data):
            raise ValueError('bad DER length')
        ln = _b2i(data[pos:pos + k])
        pos += k
    if pos + ln > len(data):
        raise ValueError('truncated DER')
    return tag, data[pos:pos + ln], pos + ln


def der_children(content):
    out, pos = [], 0
    while pos < len(content):
        tag, c, pos = der_parse(content, pos)
        out.append((tag, c))
    return out


OID_EC = der_oid('1.2.840.10045.2.1')
OID_P256 = der_oid('1.2.840.10045.3.1.7')
OID_ED25519 = der_oid('1.3.101.112')
OID_RSA = der_oid('1.2.840.113549.1.1.1')
DER_NULL = b'\x05\x00'


# ------------------------------------------------------------------ P-256
P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
A = P - 3
B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b
N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
     0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def _jdouble(X, Y, Z):
    if not Y:
        return 0, 1, 0
    YY = Y * Y % P
    S = 4 * X * YY % P
    ZZ = Z * Z % P
    M = 3 * (X - ZZ) * (X + ZZ) % P          # a = -3
    X3 = (M * M - 2 * S) % P
    Y3 = (M * (S - X3) - 8 * YY * YY) % P
    Z3 = 2 * Y * Z % P
    return X3, Y3, Z3


def _jadd(X1, Y1, Z1, X2, Y2, Z2):
    if not Z1:
        return X2, Y2, Z2
    if not Z2:
        return X1, Y1, Z1
    Z1Z1 = Z1 * Z1 % P
    Z2Z2 = Z2 * Z2 % P
    U1 = X1 * Z2Z2 % P
    U2 = X2 * Z1Z1 % P
    S1 = Y1 * Z2 * Z2Z2 % P
    S2 = Y2 * Z1 * Z1Z1 % P
    if U1 == U2:
        if S1 != S2:
            return 0, 1, 0
        return _jdouble(X1, Y1, Z1)
    H = (U2 - U1) % P
    R = (S2 - S1) % P
    HH = H * H % P
    HHH = H * HH % P
    V = U1 * HH % P
    X3 = (R * R - HHH - 2 * V) % P
    Y3 = (R * (V - X3) - S1 * HHH) % P
    Z3 = H * Z1 * Z2 % P
    return X3, Y3, Z3


def _to_affine(X, Y, Z):
    if not Z:
        raise ValueError('point at infinity')
    zi = pow(Z, -1, P)
    zi2 = zi * zi % P
    return X * zi2 % P, Y * zi2 * zi % P


def p256_mul(k, point=G):
    """k * point, affine in and out (double-and-add over a 4-bit window)."""
    k %= N
    if not k:
        raise ValueError('zero scalar')
    table = [(0, 1, 0), (point[0], point[1], 1)]
    for _ in range(14):
        table.append(_jadd(*table[-1], point[0], point[1], 1))
    R = (0, 1, 0)
    for i in range(252, -4, -4):
        R = _jdouble(*_jdouble(*_jdouble(*_jdouble(*R))))
        w = (k >> i) & 0xf
        if w:
            R = _jadd(*R, *table[w])
    return _to_affine(*R)


def p256_on_curve(x, y):
    return (y * y - (x * x * x + A * x + B)) % P == 0


def _rfc6979_k(d, h1):
    """RFC 6979 section 3.2 with HMAC-SHA256 for P-256."""
    x = _i2b(d, 32)
    h = _i2b(_b2i(h1) % N, 32)
    V = b'\x01' * 32
    K = b'\x00' * 32
    K = hmac.new(K, V + b'\x00' + x + h, hashlib.sha256).digest()
    V = hmac.new(K, V, hashlib.sha256).digest()
    K = hmac.new(K, V + b'\x01' + x + h, hashlib.sha256).digest()
    V = hmac.new(K, V, hashlib.sha256).digest()
    while True:
        V = hmac.new(K, V, hashlib.sha256).digest()
        k = _b2i(V)
        if 1 <= k < N:
            return k
        K = hmac.new(K, V + b'\x00', hashlib.sha256).digest()
        V = hmac.new(K, V, hashlib.sha256).digest()


def es256_sign(d, message):
    """DER-encoded ECDSA signature (what WebAuthn carries for alg -7)."""
    h1 = hashlib.sha256(message).digest()
    e = _b2i(h1) % N
    while True:
        k = _rfc6979_k(d, h1)
        r = p256_mul(k)[0] % N
        if not r:
            h1 = hashlib.sha256(h1).digest()
            continue
        s = pow(k, -1, N) * (e + r * d) % N
        if s:
            break
        h1 = hashlib.sha256(h1).digest()
    if s > N // 2:                       # low-S, as most authenticators emit
        s = N - s
    return der_seq(der_int(r), der_int(s))


# ------------------------------------------------------------------ Ed25519 (RFC 8032)
EP = 2 ** 255 - 19
EL = 2 ** 252 + 27742317777372353535851937790883648493
ED = -121665 * pow(121666, -1, EP) % EP
_SQRT_M1 = pow(2, (EP - 1) // 4, EP)


def _ed_recover_x(y, sign):
    x2 = (y * y - 1) * pow(ED * y * y + 1, -1, EP) % EP
    x = pow(x2, (EP + 3) // 8, EP)
    if (x * x - x2) % EP:
        x = x * _SQRT_M1 % EP
    if x & 1 != sign:
        x = EP - x
    return x


_EBy = 4 * pow(5, -1, EP) % EP
EB = (_ed_recover_x(_EBy, 0), _EBy, 1, _ed_recover_x(_EBy, 0) * _EBy % EP)


def _ed_add(Pt, Q):
    A_ = (Pt[1] - Pt[0]) * (Q[1] - Q[0]) % EP
    B_ = (Pt[1] + Pt[0]) * (Q[1] + Q[0]) % EP
    C = 2 * Pt[3] * Q[3] * ED % EP
    D = 2 * Pt[2] * Q[2] % EP
    E, F, G_, H = B_ - A_, D - C, D + C, B_ + A_
    return E * F % EP, G_ * H % EP, F * G_ % EP, E * H % EP


def _ed_mul(s, Pt):
    Q = (0, 1, 1, 0)
    while s:
        if s & 1:
            Q = _ed_add(Q, Pt)
        Pt = _ed_add(Pt, Pt)
        s >>= 1
    return Q


def _ed_compress(Pt):
    zi = pow(Pt[2], -1, EP)
    x = Pt[0] * zi % EP
    y = Pt[1] * zi % EP
    return _i2b(y | ((x & 1) << 255), 32)[::-1]


def _ed_expand(seed):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], 'little')
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def ed25519_public(seed):
    a, _ = _ed_expand(seed)
    return _ed_compress(_ed_mul(a, EB))


def ed25519_sign(seed, message):
    a, prefix = _ed_expand(seed)
    A_ = _ed_compress(_ed_mul(a, EB))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), 'little') % EL
    R = _ed_compress(_ed_mul(r, EB))
    k = int.from_bytes(hashlib.sha512(R + A_ + message).digest(), 'little') % EL
    s = (r + k * a) % EL
    return R + s.to_bytes(32, 'little')


# ------------------------------------------------------------------ RSA
_SMALL_PRIMES = [p for p in range(3, 2000) if all(p % q for q in range(2, int(p ** 0.5) + 1))]


def _probable_prime(n, rounds=40):
    for p in _SMALL_PRIMES:
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while not d & 1:
        d >>= 1
        r += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = x * x % n
            if x == n - 1:
                break
        else:
            return False
    return True


def _rsa_prime(bits, e):
    while True:
        c = secrets.randbits(bits) | (3 << (bits - 2)) | 1
        if (c - 1) % e and _probable_prime(c):
            return c


def rsa_generate(bits=2048, e=65537):
    while True:
        p = _rsa_prime(bits // 2, e)
        q = _rsa_prime(bits // 2, e)
        if p == q:
            continue
        n = p * q
        if n.bit_length() != bits:
            continue
        if p < q:
            p, q = q, p
        d = pow(e, -1, (p - 1) * (q - 1))
        return {'n': n, 'e': e, 'd': d, 'p': p, 'q': q}


_SHA256_PREFIX = bytes.fromhex('3031300d060960864801650304020105000420')


def rs256_sign(k, message):
    n = k['n']
    size = (n.bit_length() + 7) // 8
    t = _SHA256_PREFIX + hashlib.sha256(message).digest()
    em = b'\x00\x01' + b'\xff' * (size - len(t) - 3) + b'\x00' + t
    m = _b2i(em)
    p, q, d = k['p'], k['q'], k['d']
    m1 = pow(m, d % (p - 1), p)
    m2 = pow(m, d % (q - 1), q)
    h = pow(q, -1, p) * (m1 - m2) % p
    return _i2b(m2 + h * q, size)


def rs256_verify(n, e, signature, message):
    """n and e as big-endian bytes, as a JWK has them."""
    n, e = _b2i(n), _b2i(e)
    size = (n.bit_length() + 7) // 8
    t = _SHA256_PREFIX + hashlib.sha256(message).digest()
    em = b'\x00\x01' + b'\xff' * (size - len(t) - 3) + b'\x00' + t
    return len(signature) == size and _i2b(pow(_b2i(signature), e, n), size) == em


# ------------------------------------------------------------------ key objects
ALGS = {'es256': -7, 'eddsa': -8, 'rs256': -257}
ALG_NAMES = {v: k for k, v in ALGS.items()}


class KeyPair:
    """One credential's key. alg is es256 / eddsa / rs256."""

    def __init__(self, alg, priv):
        self.alg = alg
        self.priv = priv          # es256: int d; eddsa: 32-byte seed; rs256: dict
        if alg == 'es256':
            self.pub = p256_mul(priv)
        elif alg == 'eddsa':
            self.pub = ed25519_public(priv)
        else:
            self.pub = (priv['n'], priv['e'])

    @classmethod
    def generate(cls, alg):
        if alg == 'es256':
            return cls(alg, secrets.randbelow(N - 1) + 1)
        if alg == 'eddsa':
            return cls(alg, secrets.token_bytes(32))
        if alg == 'rs256':
            return cls(alg, rsa_generate())
        raise ValueError(alg)

    @property
    def cose_alg(self):
        return ALGS[self.alg]

    def sign(self, message):
        if self.alg == 'es256':
            return es256_sign(self.priv, message)
        if self.alg == 'eddsa':
            return ed25519_sign(self.priv, message)
        return rs256_sign(self.priv, message)

    # ---- public formats
    def cose(self):
        if self.alg == 'es256':
            return cbor({1: 2, 3: -7, -1: 1, -2: _i2b(self.pub[0], 32), -3: _i2b(self.pub[1], 32)})
        if self.alg == 'eddsa':
            return cbor({1: 1, 3: -8, -1: 6, -2: self.pub})
        return cbor({1: 3, 3: -257, -1: _i2b(self.pub[0]), -2: _i2b(self.pub[1])})

    def spki(self):
        if self.alg == 'es256':
            point = b'\x04' + _i2b(self.pub[0], 32) + _i2b(self.pub[1], 32)
            return der_seq(der_seq(OID_EC, OID_P256), der(0x03, b'\x00' + point))
        if self.alg == 'eddsa':
            return der_seq(der_seq(OID_ED25519), der(0x03, b'\x00' + self.pub))
        rsapub = der_seq(der_int(self.pub[0]), der_int(self.pub[1]))
        return der_seq(der_seq(OID_RSA, DER_NULL), der(0x03, b'\x00' + rsapub))

    def pem(self):
        b = base64.b64encode(self.spki()).decode('ascii')
        lines = [b[i:i + 64] for i in range(0, len(b), 64)]
        return '-----BEGIN PUBLIC KEY-----\n' + '\n'.join(lines) + '\n-----END PUBLIC KEY-----\n'

    def jwk(self):
        if self.alg == 'es256':
            return {'kty': 'EC', 'crv': 'P-256', 'alg': 'ES256',
                    'x': b64url(_i2b(self.pub[0], 32)), 'y': b64url(_i2b(self.pub[1], 32))}
        if self.alg == 'eddsa':
            return {'kty': 'OKP', 'crv': 'Ed25519', 'alg': 'EdDSA', 'x': b64url(self.pub)}
        return {'kty': 'RSA', 'alg': 'RS256', 'n': b64url(_i2b(self.pub[0])),
                'e': b64url(_i2b(self.pub[1]))}

    # ---- private format: PKCS#8 (what Chrome's virtual authenticator and Selenium take)
    def pkcs8(self):
        if self.alg == 'es256':
            point = b'\x04' + _i2b(self.pub[0], 32) + _i2b(self.pub[1], 32)
            ecpriv = der_seq(der_int(1), der(0x04, _i2b(self.priv, 32)),
                             der(0xa1, der(0x03, b'\x00' + point)))
            return der_seq(der_int(0), der_seq(OID_EC, OID_P256), der(0x04, ecpriv))
        if self.alg == 'eddsa':
            return der_seq(der_int(0), der_seq(OID_ED25519), der(0x04, der(0x04, self.priv)))
        k = self.priv
        rsapriv = der_seq(der_int(0), der_int(k['n']), der_int(k['e']), der_int(k['d']),
                          der_int(k['p']), der_int(k['q']), der_int(k['d'] % (k['p'] - 1)),
                          der_int(k['d'] % (k['q'] - 1)), der_int(pow(k['q'], -1, k['p'])))
        return der_seq(der_int(0), der_seq(OID_RSA, DER_NULL), der(0x04, rsapriv))

    @classmethod
    def from_pkcs8(cls, data):
        """Parse a PKCS#8 PrivateKeyInfo for P-256, Ed25519 or RSA. ValueError if not one."""
        tag, body, end = der_parse(data)
        if tag != 0x30 or end != len(data):
            raise ValueError('not a PKCS#8 PrivateKeyInfo (expected one DER SEQUENCE)')
        kids = der_children(body)
        if len(kids) < 3 or kids[0][0] != 0x02 or kids[1][0] != 0x30 or kids[2][0] != 0x04:
            raise ValueError('not a PKCS#8 PrivateKeyInfo')
        algid = der_children(kids[1][1])
        oid = der(0x06, algid[0][1]) if algid and algid[0][0] == 0x06 else None
        inner = kids[2][1]
        if oid == OID_EC:
            if len(algid) < 2 or der(0x06, algid[1][1]) != OID_P256:
                raise ValueError('only the P-256 curve is supported for EC keys')
            t, ec, _ = der_parse(inner)
            parts = der_children(ec)
            if t != 0x30 or len(parts) < 2 or parts[1][0] != 0x04:
                raise ValueError('malformed ECPrivateKey')
            d = _b2i(parts[1][1])
            if not 1 <= d < N:
                raise ValueError('EC private key out of range')
            return cls('es256', d)
        if oid == OID_ED25519:
            t, seed, _ = der_parse(inner)
            if t != 0x04 or len(seed) != 32:
                raise ValueError('malformed Ed25519 private key')
            return cls('eddsa', bytes(seed))
        if oid == OID_RSA:
            t, rk, _ = der_parse(inner)
            parts = der_children(rk)
            if t != 0x30 or len(parts) < 6:
                raise ValueError('malformed RSAPrivateKey')
            n, e, d, p, q = (_b2i(parts[i][1]) for i in range(1, 6))
            if p * q != n:
                raise ValueError('RSA key is inconsistent (p*q != n)')
            if p < q:
                p, q = q, p
            return cls('rs256', {'n': n, 'e': e, 'd': d, 'p': p, 'q': q})
        raise ValueError('unsupported key type: P-256 (EC), Ed25519 and RSA only')


# ------------------------------------------------------------------ verification (health/check)
def es256_verify(spki_der, signature_der, message):
    """True when signature_der is a valid ES256 signature of message under the P-256
    SubjectPublicKeyInfo spki_der. Used by health/check to prove a round trip."""
    try:
        _, body, _ = der_parse(spki_der)
        algid, bits = der_children(body)
        point = bits[1][1:] if bits[0] == 0x03 else b''
        if der(0x06, der_children(algid[1])[0][1]) != OID_EC or len(point) != 65 or point[0] != 4:
            return False
        q = (_b2i(point[1:33]), _b2i(point[33:]))
        if not p256_on_curve(*q):
            return False
        _, sig, _ = der_parse(signature_der)
        (_, rb), (_, sb) = der_children(sig)
        r, s = _b2i(rb), _b2i(sb)
    except (ValueError, IndexError, TypeError):
        return False
    if not (1 <= r < N and 1 <= s < N):
        return False
    e = _b2i(hashlib.sha256(message).digest()) % N
    w = pow(s, -1, N)
    u1, u2 = e * w % N, r * w % N
    pts = [p for p in ((p256_mul(u1) if u1 else None), (p256_mul(u2, q) if u2 else None)) if p]
    X = (0, 1, 0)
    for p in pts:
        X = _jadd(*X, p[0], p[1], 1)
    if not X[2]:
        return False
    return _to_affine(*X)[0] % N == r
