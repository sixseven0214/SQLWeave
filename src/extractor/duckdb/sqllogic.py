from dataclasses import dataclass
from pathlib import Path
import re


class Unsupported(ValueError):
    pass


@dataclass(frozen=True)
class Record:
    line: int
    kind: str
    header: tuple
    sql: str = ""
    output: tuple = ()


def records(path):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        text = lines[i].strip()
        if not text or text.startswith("#"):
            i += 1
            continue
        number, header = i + 1, tuple(text.split())
        i += 1
        if header[0] not in {"statement", "query"}:
            yield Record(number, header[0], header)
            continue
        sql, output = [], []
        while i < len(lines) and lines[i].strip() and lines[i].strip() != "----":
            sql.append(lines[i])
            i += 1
        if i < len(lines) and lines[i].strip() == "----":
            i += 1
            while i < len(lines) and lines[i].strip():
                output.append(lines[i])
                i += 1
        yield Record(number, header[0], header, "\n".join(sql), tuple(output))


def expand(records_iter, max_expanded=10000, max_loop=100):
    items, emitted = list(records_iter), 0

    def visit(start, end, bindings):
        nonlocal emitted
        i = start
        while i < end:
            item = items[i]
            header = tuple(substitute(x, bindings) for x in item.header)
            if item.kind in {"loop", "foreach"}:
                depth, close = 1, i + 1
                while close < end:
                    if items[close].kind in {"loop", "foreach"}:
                        depth += 1
                    elif items[close].kind == "endloop":
                        depth -= 1
                        if depth == 0:
                            break
                    close += 1
                if close == end:
                    raise Unsupported(f"unclosed loop at {item.line}")
                if len(header) < 3 or not re.fullmatch(r"[A-Za-z_]\w*", header[1]):
                    raise Unsupported(f"unsupported loop at {item.line}")
                if item.kind == "loop":
                    if len(header) != 4:
                        raise Unsupported(f"unsupported loop bounds at {item.line}")
                    try:
                        first, last = int(header[2]), int(header[3])
                    except ValueError as error:
                        raise Unsupported(f"noninteger loop at {item.line}") from error
                    values = range(first, last)
                    if last < first:
                        raise Unsupported(f"descending loop at {item.line}")
                else:
                    values = header[2:]
                    if any("<" in x or ">" in x for x in values):
                        raise Unsupported(f"foreach type group at {item.line}")
                if len(values) > max_loop:
                    raise Unsupported(f"loop exceeds {max_loop} iterations at {item.line}")
                for value in values:
                    yield from visit(i + 1, close, {**bindings, header[1]: str(value)})
                i = close + 1
                continue
            if item.kind == "endloop":
                raise Unsupported(f"unexpected endloop at {item.line}")
            emitted += 1
            if emitted > max_expanded:
                raise Unsupported("expanded record limit")
            yield Record(item.line, item.kind, header, substitute(item.sql, bindings), item.output)
            i += 1

    yield from visit(0, len(items), {})


def substitute(text, bindings):
    for key, value in bindings.items():
        text = text.replace("${" + key + "}", value).replace("{" + key + "}", value)
    return text


def events(path, supported_extensions=()):
    for record in expand(records(path)):
        h = record.header
        if record.kind == "require":
            if len(h) == 2 and h[1] in supported_extensions:
                continue
            if h[1:] in {
                ("64bit",),
                ("noforcestorage",),
                ("no_force_storage",),
                ("skip_reload",),
                ("no_alternative_verify",),
                ("vector_size", "2048"),
                ("exact_vector_size", "2048"),
            }:
                continue
            raise Unsupported(f'unsupported requirement at {record.line}: {" ".join(h)}')
        if record.kind not in {"statement", "query"}:
            raise Unsupported(f'unsupported directive at {record.line}: {" ".join(h)}')
        if record.kind == "statement":
            if len(h) != 2 or h[1] not in {"ok", "error"}:
                raise Unsupported(f"multi-session/unknown statement header at {record.line}")
        else:
            if (
                len(h) < 2
                or not re.fullmatch(r"[IRTBDN?]+", h[1])
                or len(h) > 4
                or len(h) >= 3
                and h[2] not in {"nosort", "rowsort", "valuesort"}
            ):
                raise Unsupported(f"ambiguous query/connection header at {record.line}")
        if not record.sql.strip():
            raise Unsupported(f"empty SQL at {record.line}")
        yield record
