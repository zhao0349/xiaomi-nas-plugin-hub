"""WSGI file-format search sample. SPDX-License-Identifier: GPL-3.0-only"""
import json
from urllib.parse import parse_qs


FORMATS = ["JPEG · 图片", "PNG · 图片", "MP4 · 视频", "PDF · 文档"]


def application(environ, start_response):
    if environ["PATH_INFO"] != "/api/extensions":
        start_response("404 Not Found", [("Content-Type", "text/plain")])
        return [b"Not found"]
    if environ["REQUEST_METHOD"] != "GET":
        start_response("405 Method Not Allowed", [("Allow", "GET"), ("Content-Type", "text/plain")])
        return [b"Use GET"]
    query = parse_qs(environ["QUERY_STRING"])
    keyword = query.get("keyword", [""])[0].strip().casefold()
    matches = [item for item in FORMATS if keyword in item.casefold()]
    body = json.dumps(matches, ensure_ascii=False).encode("utf-8")
    start_response("200 OK", [("Content-Type", "application/json; charset=utf-8"),
                              ("Content-Length", str(len(body)))])
    return [body]
