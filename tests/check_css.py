#!/usr/bin/env python3
"""Fail if a CSS class used by the dashboard has no non-empty CSS rule."""
import json
import re
import sys
from pathlib import Path

STATIC = Path(sys.argv[1]) if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else Path(__file__).resolve().parent.parent / "deck" / "static"
CLASS = re.compile(r"^-?[A-Za-z_][A-Za-z0-9_-]*$")
BT = chr(96)

def balanced(text, start):
    depth, i, quote = 1, start, None
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in ("'", '"'):
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    raise ValueError("Unbalanced expression")

def stripped_expr(expr):
    return re.sub(r"""(["']).*?\1""", "", expr).strip()

def literals(expr, js, seen=None):
    seen = set() if seen is None else set(seen)
    out = set()
    expr = re.sub(r"""(?:===|!==|==|!=)\s*(["']).*?\1""", "", expr)
    for m in re.finditer(r"""(["'])(.*?)\1""", expr):
        out.update(x for x in m.group(2).split() if CLASS.match(x))
    # Follow only standalone identifiers or function calls. Ternary conditions
    # are data; the class names are the string literals in their branches.
    candidates = re.findall(r"(?:^|[,+]\s*)\s*(-?[A-Za-z_$][\w$]*)\s*(?:\([^()]*\))?\s*$", stripped_expr(expr))
    for name in set(candidates):
        if name in seen:
            continue
        seen.add(name)
        fn = re.search(r"\bfunction\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", js)
        if fn:
            body, _ = balanced(js, fn.end())
            for ret in re.finditer(r"\breturn\s+([^;]+);", body):
                out.update(literals(ret.group(1), js, seen))
            continue
        for d in re.finditer(r"\b(?:const|let|var)\s+" + re.escape(name) + r"\s*=\s*([^;]+);", js):
            out.update(literals(d.group(1), js, seen))
    return out

def used_classes(html, js):
    used, unresolved = set(), []

    def add_value(value):
        dynamics = []
        static, i = "", 0
        while i < len(value):
            if value.startswith("${", i):
                expr, i = balanced(value, i + 2)
                dynamics.append(expr.strip())
                static += "\x01" + str(len(dynamics) - 1) + "\x01"
            else:
                static += value[i]
                i += 1
        for token in static.split():
            refs = re.findall(r"\x01(\d+)\x01", token)
            if not refs:
                if CLASS.match(token):
                    used.add(token)
                continue
            for ref in refs:
                expr = dynamics[int(ref)]
                if expr == "kind":
                    vals = set(re.findall(r"""\btoast\([^;\n]*?,\s*["']([\w-]+)["']""", js))
                    default = re.search(r"""function\s+toast\s*\([^)]*kind\s*=\s*["']([\w-]+)""", js)
                    if default:
                        vals.add(default.group(1))
                else:
                    vals = literals(expr, js)
                prefix, _, suffix = token.partition("\x01" + ref + "\x01")
                if not vals:
                    unresolved.append(expr)
                for v in vals:
                    used.add(prefix + v + suffix)

    for src in (html, js):
        for m in re.finditer(r"""\bclass\s*=\s*(["'])""", src):
            q, i = m.group(1), m.end()
            buffer = ""
            while i < len(src):
                if src.startswith("${", i):
                    expr, end = balanced(src, i + 2)
                    buffer += "${" + expr + "}"
                    i = end
                    continue
                if src[i] == q:
                    rest = src[i + 1:]
                    if q == "'" and re.match(r"\s*\+", rest):
                        concat = re.match(r"""\s*\+(.*?)\+\s*'""", rest)
                        if concat:
                            used.update(literals(concat.group(1), js))
                            buffer += " "
                            i += 1 + concat.end()
                            continue
                    break
                buffer += src[i]
                i += 1
            add_value(buffer)

    for m in re.finditer(r"\.className\s*=\s*([^;]+);", js):
        expr = m.group(1).strip()
        if (expr.startswith(BT) and expr.endswith(BT)) or re.fullmatch(r"""(["'])[^"']*\1""", expr):
            add_value(expr[1:-1])
        else:
            used.update(literals(expr, js))

    for m in re.finditer(r"\.classList\.(add|remove|toggle|replace)\s*\(([^)]*)\)", js):
        args = m.group(2)
        if m.group(1) == "toggle":
            args = args.split(",")[0]
        found = re.findall(r"""["']([\w-]+)["']""", args)
        used.update(found)
        if not found:
            unresolved.append(m.group(0))
    return used, unresolved

def styled_classes(css):
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    styled = set()
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        selector, body = m.group(1).strip(), m.group(2).strip()
        if re.search(r"[\w-]+\s*:\s*[^;]+", body):
            styled.update(re.findall(r"\.(-?[A-Za-z_][\w-]*)", selector))
    return styled

def main():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    used, unresolved = used_classes(html, js)
    missing = sorted(used - styled_classes(css))
    if "--list" in sys.argv:
        print(" ".join(sorted(used)))
    else:
        print(json.dumps({"used": len(used), "missing": missing, "unresolved": unresolved}, indent=2))
    return 1 if missing or unresolved else 0

if __name__ == "__main__":
    sys.exit(main())
