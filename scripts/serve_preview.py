#!/usr/bin/env python3
"""Serve one allowlisted whiteboard project to the Codex in-app browser."""
import argparse
import hashlib
import json
import math
import mimetypes
import os
from pathlib import Path
import secrets
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit


def revision(data):
    return hashlib.sha256(data).hexdigest()


def validate(cfg, canvas):
    if not isinstance(cfg, dict) or cfg.get('canvas') != canvas:
        raise ValueError('画布尺寸不可通过预览台改变')
    elements = cfg.get('elements')
    if not isinstance(elements, list):
        raise ValueError('elements 必须是列表')
    def number(value, minimum):
        return type(value) in (int, float) and math.isfinite(value) and value >= minimum
    if not number(cfg.get('sceneDurationMs'), 1):
        raise ValueError('场景时长无效')
    for index, elem in enumerate(elements, 1):
        if not isinstance(elem, dict) or elem.get('sequence') != index:
            raise ValueError('sequence 必须从 1 开始连续排列')
        r, reveal = elem.get('region', {}), elem.get('reveal', {})
        if not isinstance(r, dict) or not isinstance(reveal, dict):
            raise ValueError('区域或时序格式无效')
        if any(type(r.get(k)) is not int or r[k] < minimum for k, minimum in [('x', 0), ('y', 0), ('width', 1), ('height', 1)]):
            raise ValueError('区域必须使用有效的整数像素')
        if r['x'] + r['width'] > canvas['width'] or r['y'] + r['height'] > canvas['height']:
            raise ValueError('区域超出画布')
        if not number(reveal.get('startMs'), 0) or not number(reveal.get('durationMs'), 1):
            raise ValueError('区域时序无效')
        if reveal.get('direction') not in {'left_to_right', 'right_to_left', 'top_to_bottom', 'bottom_to_top'}:
            raise ValueError('方向无效')


def make_server(project, port=0, hand=None):
    project = Path(project).resolve(strict=True)
    assets = Path(__file__).resolve().parent.parent / 'assets'
    html = (assets / 'preview.html').read_text(encoding='utf-8')
    prefix = '/' + secrets.token_urlsafe(24) + '/'
    html = html.replace('<script>', '<script>window.WHITEBOARD_LOCAL = true;</script>\n<script>', 1).encode('utf-8')
    hand_data = Path(hand or assets / 'drawing-hand.png').read_bytes()
    scenes = []
    for img in sorted(project.iterdir()):
        if not img.is_file() or img.suffix.lower() not in {'.png', '.jpg', '.jpeg'}:
            continue
        cfg = img.with_suffix('.annotation.json')
        if not cfg.is_file() or img.resolve().parent != project or cfg.resolve().parent != project:
            continue
        initial = json.loads(cfg.read_text(encoding='utf-8-sig'))
        validate(initial, initial.get('canvas'))
        scenes.append({'img': img, 'cfg': cfg, 'canvas': initial['canvas']})
    if not scenes:
        raise ValueError('目录中没有有效的图片与同名 annotation.json')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # Keep the private session URL out of routine access logs.

        def respond(self, status, data, mime='application/json; charset=utf-8'):
            if not isinstance(data, bytes):
                data = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(data)

        def route(self):
            expected_host = f'127.0.0.1:{self.server.server_port}'
            path = urlsplit(self.path).path
            if self.headers.get('Host') != expected_host or not path.startswith(prefix):
                return None
            return path[len(prefix):]

        def do_GET(self):
            route = self.route()
            if route == '':
                return self.respond(200, html, 'text/html; charset=utf-8')
            if route == 'drawing-hand.png':
                return self.respond(200, hand_data, 'image/png')
            if route == 'api/scenes':
                result = []
                for i, sc in enumerate(scenes):
                    raw = sc['cfg'].read_bytes()
                    result.append({'name': sc['img'].stem, 'imgName': sc['img'].name,
                                   'cfgName': sc['cfg'].name, 'imgUrl': f'images/{i}',
                                   'cfg': json.loads(raw.decode('utf-8-sig')), 'hasConfig': True,
                                   'remoteId': i, 'revision': revision(raw)})
                return self.respond(200, {'project': project.name, 'scenes': result})
            for i, sc in enumerate(scenes):
                if route == f'images/{i}':
                    return self.respond(200, sc['img'].read_bytes(), mimetypes.guess_type(sc['img'].name)[0] or 'application/octet-stream')
            self.respond(404, {'error': '资源不存在'})

        def do_POST(self):
            route = self.route()
            origin = f'http://127.0.0.1:{self.server.server_port}'
            if route is None or self.headers.get('Origin') != origin or self.headers.get_content_type() != 'application/json':
                return self.respond(403, {'error': '仅允许本预览页面保存'})
            selected = next((s for i, s in enumerate(scenes) if route == f'api/scenes/{i}'), None)
            if selected is None:
                return self.respond(404, {'error': '场景不存在'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2_000_000:
                    raise ValueError('请求大小无效')
                body = json.loads(self.rfile.read(length))
                path = selected['cfg']
                if path.resolve().parent != project:
                    raise ValueError('保存目标不在项目目录中')
                current = path.read_bytes()
                if body.get('revision') != revision(current):
                    return self.respond(409, {'error': '标注已被其他程序修改，请保留当前修改并重新载入核对'})
                validate(body.get('cfg'), selected['canvas'])
                data = (json.dumps(body['cfg'], ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
                tmp = None
                try:
                    with tempfile.NamedTemporaryFile(dir=project, suffix='.tmp', delete=False) as f:
                        tmp = Path(f.name)
                        f.write(data)
                    os.replace(tmp, path)
                finally:
                    if tmp and tmp.exists():
                        tmp.unlink()
                self.respond(200, {'revision': revision(data)})
            except (ValueError, TypeError, KeyError, OSError) as exc:
                self.respond(400, {'error': str(exc)})

    server = HTTPServer(('127.0.0.1', port), Handler)
    server.preview_url = f'http://127.0.0.1:{server.server_port}{prefix}'
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', help='Only this directory of paired images and annotations is exposed')
    parser.add_argument('--port', type=int, default=0, help='0 chooses a free local port')
    parser.add_argument('--hand', help='Optional project-specific hand PNG')
    parser.add_argument('--url-file', type=Path, help='Write the live preview URL to this file')
    args = parser.parse_args()
    server = make_server(args.project, args.port, args.hand)
    if args.url_file:
        args.url_file.write_text(server.preview_url, encoding='utf-8')
    print('PREVIEW_URL=' + server.preview_url, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
