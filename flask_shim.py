import re
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

_current_request = ContextVar('current_request')
_current_session = ContextVar('current_session')
_current_flashes = ContextVar('current_flashes', default=[])
_current_endpoint = ContextVar('current_endpoint', default='')
_current_app = ContextVar('current_app')

class _Proxy:
    def __init__(self, getter: Callable[[], Any]):
        object.__setattr__(self, '_getter', getter)
    def _obj(self):
        return object.__getattribute__(self, '_getter')()
    def __getattr__(self, name):
        return getattr(self._obj(), name)
    def __setattr__(self, name, value):
        setattr(self._obj(), name, value)
    def __getitem__(self, key):
        return self._obj()[key]
    def __setitem__(self, key, value):
        self._obj()[key] = value
    def __delitem__(self, key):
        del self._obj()[key]
    def get(self, *a, **kw):
        return self._obj().get(*a, **kw)
    def pop(self, *a, **kw):
        return self._obj().pop(*a, **kw)
    def clear(self):
        return self._obj().clear()
    def setdefault(self, *a, **kw):
        return self._obj().setdefault(*a, **kw)
    def __contains__(self, item):
        return item in self._obj()
    def __iter__(self):
        return iter(self._obj())
    def __bool__(self):
        return bool(self._obj())

request = _Proxy(lambda: _current_request.get())
session = _Proxy(lambda: _current_session.get())

@dataclass
class Route:
    rule: str
    endpoint: str
    methods: set
    view_func: Callable
    regex: Any
    param_converters: dict

class Flask:
    def __init__(self, import_name: str):
        self.import_name = import_name
        self.secret_key = None
        self.jinja_env = type('JinjaEnvHolder', (), {'globals': {}})()
        base_dir = Path(__file__).resolve().parent
        self.template_folder = base_dir / 'templates'
        self.static_folder = base_dir / 'static'
        self.routes = []
        self.endpoint_map = {}
        self._jinja = Environment(
            loader=FileSystemLoader(str(self.template_folder)),
            autoescape=select_autoescape(['html', 'xml']),
        )
        self._jinja.globals.update({
            'url_for': url_for,
            'get_flashed_messages': get_flashed_messages,
            'request': request,
            'session': session,
            'zip': zip,
            'int': int,
            'len': len,
            'enumerate': enumerate,
        })

    def route(self, rule: str, methods=None, **kwargs):
        methods = set((methods or ['GET']))
        def decorator(func):
            endpoint = kwargs.get('endpoint') or func.__name__
            regex, converters = self._compile_rule(rule)
            r = Route(rule, endpoint, {m.upper() for m in methods}, func, regex, converters)
            self.routes.append(r)
            if endpoint not in self.endpoint_map:
                self.endpoint_map[endpoint] = r
            return func
        return decorator

    def _compile_rule(self, rule: str):
        converters = {}
        pat = '^'
        pos = 0
        for m in re.finditer(r'<(?:(int|string):)?(\w+)>', rule):
            pat += re.escape(rule[pos:m.start()])
            conv = m.group(1) or 'string'
            name = m.group(2)
            converters[name] = conv
            pat += rf'(?P<{name}>\d+)' if conv == 'int' else rf'(?P<{name}>[^/]+)'
            pos = m.end()
        pat += re.escape(rule[pos:]) + '$'
        return re.compile(pat), converters

    def match(self, path: str, method: str):
        method = method.upper()
        for route in self.routes:
            m = route.regex.match(path)
            if m and method in route.methods:
                kwargs = {}
                for k, v in m.groupdict().items():
                    kwargs[k] = int(v) if route.param_converters.get(k) == 'int' else v
                return route, kwargs
        return None, None

    def render_template(self, template_name: str, **context):
        self._jinja.globals.update(self.jinja_env.globals)
        self._jinja.globals.update({
            'url_for': url_for,
            'get_flashed_messages': get_flashed_messages,
            'request': request,
            'session': session,
        })
        tpl = self._jinja.get_template(template_name)
        return HttpResponse(tpl.render(**context))

    def run(self, *args, **kwargs):
        return None

class RequestShim:
    def __init__(self, dj_request, endpoint=''):
        self._request = dj_request
        self.args = dj_request.GET
        self.form = dj_request.POST
        self.files = dj_request.FILES
        self.method = dj_request.method
        self.endpoint = endpoint
        self.referrer = dj_request.META.get('HTTP_REFERER')
        self.host_url = f"{dj_request.scheme}://{dj_request.get_host()}/"
        self.path = dj_request.path
        self.url = dj_request.build_absolute_uri()
    def get_json(self, silent=True):
        try:
            import json
            body = self._request.body.decode(self._request.encoding or 'utf-8')
            return json.loads(body) if body else {}
        except Exception:
            return {} if silent else None


def render_template(template_name, **context):
    return _current_app.get().render_template(template_name, **context)

def redirect(location):
    return HttpResponseRedirect(location)

def url_for(endpoint, **values):
    app = _current_app.get()
    if endpoint == 'static':
        filename = values.pop('filename', '')
        path = '/static/' + str(filename).lstrip('/')
    else:
        route = app.endpoint_map.get(endpoint)
        if not route:
            raise KeyError(f'Unknown endpoint: {endpoint}')
        path = route.rule
        for name, conv in route.param_converters.items():
            if name not in values:
                raise KeyError(f'Missing parameter {name} for endpoint {endpoint}')
            path = re.sub(rf'<(?:[^:>]+:)?{name}>', str(values.pop(name)), path, count=1)
    if values:
        path += '?' + urlencode(values, doseq=True)
    return path

def flash(message, category='message'):
    flashes = list(_current_flashes.get())
    flashes.append((category, message))
    _current_flashes.set(flashes)

def get_flashed_messages(with_categories=False):
    flashes = list(_current_flashes.get())
    _current_flashes.set([])
    if with_categories:
        return flashes
    return [m for _, m in flashes]

def jsonify(*args, **kwargs):
    if args and kwargs:
        raise TypeError('jsonify accepts either args or kwargs')
    if len(args) == 1:
        data = args[0]
    elif args:
        data = list(args)
    else:
        data = kwargs
    safe = isinstance(data, dict)
    return JsonResponse(data, safe=safe, json_dumps_params={'ensure_ascii': False})
