"""Combine ordered local styles without changing their cascade or URL targets."""

import posixpath
import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit

_CSS_TOKEN = re.compile(
    r"/\*.*?\*/"
    r'|"(?:[^"\\\r\n]|\\(?:\r\n|[\s\S]))*"'
    r"|'(?:[^'\\\r\n]|\\(?:\r\n|[\s\S]))*'"
    r"|(@import(?![A-Za-z0-9_-])[^;{}]*;?)"
    r"|url\(\s*([\"']?)([^\"')]+)\2\s*\)",
    re.I | re.S,
)


def bundle_styles(payload, styles, destination):
    def target(source, reference):
        value = urlsplit(reference.strip())
        if value.scheme or value.netloc or value.path.startswith("/"):
            raise ValueError("Styles must use local assets: " + reference)
        path = posixpath.normpath(posixpath.join(posixpath.dirname(source), unquote(value.path)))
        if path not in payload:
            raise ValueError("Missing stylesheet dependency: " + path)
        return path, value

    def rewrite(source):
        def replace(match):
            if match[1] is not None:
                raise ValueError(f"Nested stylesheet @import is disallowed in {source}: {match[1].strip()}")
            if match[3] is None:
                return match[0]
            reference = match[3].strip()
            if reference.lower().startswith(("data:", "#")):
                return match[0]
            path, url = target(source, reference)
            relative = posixpath.relpath(path, posixpath.dirname(destination))
            return 'url("' + urlunsplit(("", "", quote(relative, safe="/-._~"), url.query, url.fragment)) + '")'

        return _CSS_TOKEN.sub(replace, payload[source].decode("utf-8"))

    combined = "\n\n".join("/* " + name + " */\n" + rewrite(name) for name in styles)
    return re.sub(r"[ \t]+\n", "\n", combined).encode("utf-8")
