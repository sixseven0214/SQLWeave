import math
import os
import random
import string
import struct
import unicodedata

import sqlglot
from sqlglot import exp


SPECIAL_VALUE_PROB = 0.3


INT_32_SPECIAL_VALUES = [
    0,
    1,
    -1,
    2,
    -2,
    127,
    -128,
    255,
    -255,
    256,
    -256,
    32767,
    -32768,
    65535,
    -65536,
    2147483647,
    -2147483648,
    2147483646,
    -2147483647,
]

INT_64_SPECIAL_VALUES = [
    0,
    1,
    -1,
    9223372036854775807,
    -9223372036854775808,
    9223372036854775806,
    -9223372036854775807,
    4294967295,
    4294967296,
    -4294967296,
    2**53,
    2**53 - 1,
    -(2**53),
    2**62,
    -(2**62),
]

ALL_INT_SPECIAL_VALUES = sorted(set(INT_32_SPECIAL_VALUES + INT_64_SPECIAL_VALUES))


_DBL_MAX = 1.7976931348623157e308
_DBL_MIN_POS = 5e-324
_DBL_MIN_NORMAL = 2.2250738585072014e-308

FLOAT_SPECIAL_VALUES = [
    0.0,
    -0.0,
    1.0,
    -1.0,
    0.5,
    -0.5,
    _DBL_MAX,
    -_DBL_MAX,
    _DBL_MIN_POS,
    -_DBL_MIN_POS,
    _DBL_MIN_NORMAL,
    -_DBL_MIN_NORMAL,
    1e-10,
    -1e-10,
    1e10,
    -1e10,
    1e100,
    -1e100,
    1e308,
    -1e308,
    0.1,
    0.1 + 0.2,
    1 / 3,
    math.pi,
    math.e,
    math.sqrt(2),
    float(2**53),
    float(2**53 + 1),
    float(2**53 - 1),
    float(-(2**53)),
    struct.unpack("d", b"\x00\x00\x00\x00\x00\x00\xf0\x3f")[0],
    struct.unpack("d", b"\xff\xff\xff\xff\xff\xff\xef\x7f")[0],
]
FLOAT_SPECIAL_VALUES = [v for v in FLOAT_SPECIAL_VALUES if math.isfinite(v)]


STRING_SPECIAL_VALUES = [
    "",
    " ",
    "\t",
    "\n",
    "\r\n",
    "   ",
    "'",
    "''",
    '"',
    "\\",
    "'; DROP TABLE users; --",
    "1 OR 1=1",
    "1; SELECT * FROM sqlite_master",
    "NULL",
    "null",
    "TRUE",
    "FALSE",
    "\u0000",
    "\uFFFD",
    "\uFFFF",
    "\U0001F600",
    "\U0001F4A9",
    "\U0001F004\U0001F3B2\U0001F0CF",
    "\u200B",
    "\u200C",
    "\u200D",
    "\uFEFF",
    "\u202E",
    "e\u0301",
    "\u00e9",
    "\u4f60\u597d\u4e16\u754c",
    "\u3053\u3093\u306b\u3061\u306f",
    "\uc548\ub155\ud558\uc138\uc694",
    "\u0645\u0631\u062d\u0628\u0627",
    "\u041f\u0440\u0438\u0432\u0435\u0442",
    "H\u00e9llo W\u00f6rld",
    "\x01\x02\x03",
    "\x1b[31mRED\x1b[0m",
    "0",
    "-1",
    "1.5",
    "1e10",
    "9999999999999999999",
    "0x1A",
    "%",
    "_",
    "%%",
    "100%",
    "a_b",
    "../../../../etc/passwd",
    "%s %d %n",
    "$(id)",
]


BLOB_SPECIAL_VALUES = [
    b"",
    b"\x00",
    b"\x00" * 100,
    b"\xff" * 100,
    b"\x00\xff" * 50,
    bytes(range(256)),
    b"SQLite format 3\x00",
    os.urandom(1),
    os.urandom(1000),
]


def randInt32() -> int:
    return random.randint(-2147483648, 2147483647)


def randInt64() -> int:
    return random.randint(-9223372036854775808, 9223372036854775807)


def randInt(*, allow_special: bool = True) -> int:
    if allow_special and random.random() < SPECIAL_VALUE_PROB:
        return random.choice(ALL_INT_SPECIAL_VALUES)
    if random.random() < 0.5:
        return randInt32()
    return randInt64()


def randFloat(*, allow_special: bool = True) -> float:
    if allow_special and random.random() < SPECIAL_VALUE_PROB:
        v = random.choice(FLOAT_SPECIAL_VALUES)
        if not math.isfinite(v):
            return 0.0
        return v

    region = random.random()
    if region < 0.1:
        return 0.0
    elif region < 0.3:
        return random.uniform(-1e6, 1e6)
    elif region < 0.6:
        return random.uniform(-1e100, 1e100)
    else:
        while True:
            exp_bits = random.randint(0x3F0, 0x7FE)
            mantissa = random.getrandbits(52)
            sign = random.randint(0, 1)
            bits = (sign << 63) | (exp_bits << 52) | mantissa
            v = struct.unpack("d", bits.to_bytes(8, "little"))[0]
            if math.isfinite(v):
                return v


def randString(*, allow_special: bool = True) -> str:
    if allow_special and random.random() < SPECIAL_VALUE_PROB:
        safe_values = [v for v in STRING_SPECIAL_VALUES if "\x00" not in v]
        return random.choice(safe_values)

    style = random.choice(
        [
            "ascii_printable",
            "alphanumeric",
            "with_spaces",
            "unicode_latin",
            "unicode_mixed",
            "numeric_str",
            "sql_like_pattern",
            "long_random",
            "whitespace_heavy",
            "binary_like",
        ]
    )

    length = random.randint(0, 20)

    if style == "ascii_printable":
        return "".join(random.choices(string.printable, k=length))

    elif style == "alphanumeric":
        return "".join(random.choices(string.ascii_letters + string.digits, k=length))

    elif style == "with_spaces":
        chars = string.ascii_letters + string.digits + "     "
        return "".join(random.choices(chars, k=length))

    elif style == "unicode_latin":
        pool = [chr(i) for i in range(0x00C0, 0x0180)]
        return "".join(random.choices(pool, k=max(1, length)))

    elif style == "unicode_mixed":
        codepoints = (
            list(range(0x0020, 0x007F))
            + list(range(0x00A0, 0x0300))
            + list(range(0x4E00, 0x4E80))
            + list(range(0x1F600, 0x1F650))
        )
        return "".join(chr(random.choice(codepoints)) for _ in range(max(1, length // 2)))

    elif style == "numeric_str":
        templates = [
            lambda: str(random.randint(-(10**18), 10**18)),
            lambda: str(random.uniform(-1e100, 1e100)),
            lambda: f"{random.randint(0, 999)}.{random.randint(0, 99):02d}",
            lambda: f"1e{random.randint(-300, 300)}",
            lambda: "0" * random.randint(1, 20),
        ]
        return random.choice(templates)()

    elif style == "sql_like_pattern":
        return "".join(random.choices(string.ascii_lowercase + "_%", k=length))

    elif style == "whitespace_heavy":
        ws = " \t\n\r\u00A0\u200B"
        return "".join(random.choices(string.ascii_letters + ws * 3, k=length))

    elif style == "binary_like":
        pool = [chr(i) for i in range(1, 32)] + [chr(0x7F)] + list(string.ascii_letters)
        return "".join(random.choices(pool, k=length))

    return "".join(random.choices(string.ascii_letters, k=max(1, length)))


def randBlob(*, allow_special: bool = True) -> bytes:
    if allow_special and random.random() < SPECIAL_VALUE_PROB:
        return random.choice(BLOB_SPECIAL_VALUES)

    length = random.randint(0, 500)
    style = random.choice(["random", "zeros", "ones", "pattern", "os_random"])

    if style == "random":
        return bytes(random.getrandbits(8) for _ in range(length))
    elif style == "zeros":
        return b"\x00" * length
    elif style == "ones":
        return b"\xff" * length
    elif style == "pattern":
        unit = bytes([random.getrandbits(8) for _ in range(random.randint(1, 8))])
        return (unit * (length // len(unit) + 1))[:length]
    else:
        return os.urandom(length)


def _make_int_node(value: int) -> exp.Expression:
    return exp.Literal.number(value)


def _make_float_node(value: float) -> exp.Expression:
    if not math.isfinite(value):
        return exp.null()
    return exp.Literal.number(repr(value))


def _make_string_node(value: str) -> exp.Expression:
    return exp.Literal.string(value)


def _make_blob_node(value: bytes) -> exp.Expression:
    hex_str = value.hex().upper()
    return exp.HexString(this=hex_str)


def replaceRandomWithSpecificValue(sql: str, dialect: str = "sqlite") -> str:
    print("random sql: {}".format(sql))
    parsed = sqlglot.parse_one(sql, dialect=dialect)

    for node in parsed.find_all(exp.Rand):
        if random.random() < 0.5:
            node.replace(_make_int_node(randInt()))
        else:
            node.replace(_make_float_node(randFloat()))

    for node in list(parsed.find_all(exp.Anonymous)):
        name = (node.this or "").upper()
        if name in ("RANDOMBLOB", "RANDBLOB"):
            node.replace(_make_blob_node(randBlob()))
        elif name in ("RANDOMSTR", "RANDSTR"):
            node.replace(_make_string_node(randString()))

    for node in list(parsed.find_all(exp.Func)):
        sql_name = node.sql_name().upper() if hasattr(node, "sql_name") else ""
        if sql_name in ("RANDOMBLOB", "RANDBLOB"):
            node.replace(_make_blob_node(randBlob()))
        elif sql_name in ("RANDOMSTR", "RANDSTR"):
            node.replace(_make_string_node(randString()))

    return parsed.sql(dialect=dialect)
