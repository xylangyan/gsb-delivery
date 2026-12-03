"""
Stateful local CKAN stand-in for ordered application export scenarios.

Serves ``/api/action/package_show`` with optional pinned ``version``
parameters and a mutable catalog.  Tests and the scenario driver use the
``/__control/*`` endpoints to:

* reset the catalog and the package_show call log,
* apply the "before recovery" catalog mutation (``garden`` now points at
  a brand-new dataset ``D``; ``grove`` only sees C version 4),
* inject per-target response latency (to cut a worker mid-flight),
* inspect every package_show request actually received.

Run standalone::

    python -m ckanapi.tests.mock.order_ckan [--port 8912]

The server prints ``ORDER_CKAN_READY port=<port>`` once it is accepting
connections.
"""

import argparse
import json
import threading
import time
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, WSGIRequestHandler


def package_record(dataset_id, name, version, title, **extra):
    record = {
        'id': dataset_id,
        'name': name,
        'title': title,
        'version': str(version) if version is not None else None,
        'state': 'active',
        'type': 'dataset',
        'notes': '',
        'resources': [],
        'tags': [],
        'organization': None,
    }
    record.update(extra)
    return record


def initial_catalog():
    """Catalog at the start of the four-ticket scenario (round one)."""
    a_v7 = package_record(
        'A', 'A', 7, 'Alpha approved version 7',
        notes='complete approved body shared by the two A tickets',
        round_approval='garden binding -> A@7')
    b = package_record(
        'B', 'B', None, 'Beta fast record',
        notes='middle ticket B returns first')
    c_v3 = package_record(
        'C', 'C', 3, 'Gamma approved old version 3',
        notes='grove binding -> C@3')
    return {
        'datasets': {
            'A': {'id': 'A', 'name': 'A', 'current': '7',
                  'versions': {'7': a_v7}},
            'B': {'id': 'B', 'name': 'B', 'current': '',
                  'versions': {'': b}},
            'C': {'id': 'C', 'name': 'C', 'current': '3',
                  'versions': {'3': c_v3}},
        },
        # live name -> dataset id registry
        'names': {'A': 'A', 'B': 'B', 'C': 'C',
                  'garden': 'A', 'grove': 'C'},
        # optional latency keyed by "id\\x00version"
        'latency': {},
    }


def phase_two_catalog_patch():
    """
    Mutation applied while the local worker is cut:

    * ``garden`` now resolves to a later same-name dataset ``D``;
    * the new catalog only retains C version 4 (approved C@3 is gone).
    """
    d = package_record(
        'D', 'garden', 1, 'Garden replacement dataset D',
        notes='later same-name dataset; must never fill the old A slots')
    c_v4 = package_record(
        'C', 'C', 4, 'Gamma new version 4',
        notes='the only C version visible after recovery')
    return {
        'new_datasets': {
            'D': {'id': 'D', 'name': 'garden', 'current': '1',
                  'versions': {'1': d}},
        },
        'name_changes': {'garden': 'D'},
        'version_replaces': {
            'C': {'id': 'C', 'name': 'C', 'current': '4',
                  'versions': {'4': c_v4}},
        },
    }


class NotFoundError(Exception):
    def __init__(self, message):
        super(NotFoundError, self).__init__(message)
        self.message = message


class OrderCKANState(object):
    def __init__(self):
        self.lock = threading.RLock()
        self.reset()

    def reset(self):
        with self.lock:
            self.catalog = initial_catalog()
            self.calls = []
            self.events = []

    def record_call(self, params):
        self.calls.append({
            'at': time.time(),
            'params': dict(params),
        })

    def mutate_phase_two(self):
        with self.lock:
            patch = phase_two_catalog_patch()
            self.catalog['datasets'].update(patch['new_datasets'])
            self.catalog['names'].update(patch['name_changes'])
            for dataset_id, replacement in patch['version_replaces'].items():
                self.catalog['datasets'][dataset_id] = replacement
            self.events.append({'at': time.time(), 'event': 'mutate-phase2'})
            return self.snapshot()

    def set_latency(self, rules):
        with self.lock:
            latency = {}
            for rule in rules or []:
                key = '{0}\x00{1}'.format(rule['id'], rule.get('version') or '')
                latency[key] = float(rule.get('delay', 0))
            self.catalog['latency'] = latency
            return latency

    def snapshot(self):
        with self.lock:
            return {
                'names': dict(self.catalog['names']),
                'datasets': {
                    dataset_id: {
                        'id': meta['id'],
                        'name': meta['name'],
                        'current': meta['current'],
                        'versions': sorted(meta['versions'].keys()),
                    } for dataset_id, meta in self.catalog['datasets'].items()
                },
                'latency': {k.replace('\x00', '@'): v
                            for k, v in self.catalog['latency'].items()},
                'calls': list(self.calls),
            }

    def _resolve_dataset(self, requested_id):
        catalog = self.catalog
        if requested_id in catalog['datasets']:
            return catalog['datasets'][requested_id]
        target_id = catalog['names'].get(requested_id)
        if target_id and target_id in catalog['datasets']:
            return catalog['datasets'][target_id]
        raise NotFoundError(
            'Dataset {0!r} not found in the catalog'.format(requested_id))

    def package_show(self, params):
        requested_id = params.get('id')
        version = params.get('version')
        version_key = '' if version is None else str(version)

        with self.lock:
            # log at arrival so an in-flight request cut mid-response is
            # still visible in the actual package_show call audit
            self.record_call(params)
            delay = self.catalog['latency'].get(
                '{0}\x00{1}'.format(requested_id, version_key), 0.0)
        if delay:
            time.sleep(delay)

        with self.lock:
            dataset = self._resolve_dataset(requested_id)
            if version is not None:
                if version_key not in dataset['versions']:
                    available = sorted(dataset['versions'].keys())
                    raise NotFoundError(
                        'Version {0} of dataset {1} is not available; '
                        'catalog has versions {2}'.format(
                            version_key, dataset['id'], available))
                return dict(dataset['versions'][version_key])
            current_key = dataset['current']
            if current_key not in dataset['versions']:
                current_key = next(iter(dataset['versions']))
            return dict(dataset['versions'][current_key])


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):
        return


def _read_params(environ):
    params = {}
    query = parse_query(environ.get('QUERY_STRING', ''))
    for key, values in query.items():
        if values:
            params[key] = values[-1]
    if environ.get('REQUEST_METHOD') == 'POST':
        try:
            length = int(environ.get('CONTENT_LENGTH') or 0)
        except (TypeError, ValueError):
            length = 0
        if length:
            body = environ['wsgi.input'].read(length)
            content_type = environ.get('CONTENT_TYPE', '')
            if 'application/json' in content_type:
                try:
                    parsed = json.loads(body.decode('utf-8'))
                    if isinstance(parsed, dict):
                        params.update(parsed)
                except ValueError:
                    pass
            else:
                for key, values in parse_query(body.decode('utf-8')).items():
                    if values:
                        params[key] = values[-1]
    return params


def parse_query(text):
    from urllib.parse import parse_qs
    return parse_qs(text, keep_blank_values=True)


def _json_response(start_response, payload, status='200 OK'):
    body = json.dumps(payload).encode('utf-8')
    start_response(status, [
        ('Content-Type', 'application/json;charset=utf-8'),
        ('Content-Length', str(len(body))),
    ])
    return [body]


def _ckan_error(start_response, message, status='404 Not Found',
                error_type='Not Found Error'):
    return _json_response(start_response, {
        'help': 'http://localhost/api/action',
        'success': False,
        'error': {'__type': error_type, 'message': message},
    }, status=status)


def make_app(state):
    def app(environ, start_response):
        path = environ.get('PATH_INFO', '')

        if path == '/__control/health':
            return _json_response(start_response, {'ok': True})

        if path == '/__control/reset' and environ['REQUEST_METHOD'] == 'POST':
            state.reset()
            return _json_response(start_response, {'ok': True,
                                                   'catalog': state.snapshot()})

        if path == '/__control/mutate-phase2' and environ['REQUEST_METHOD'] == 'POST':
            snapshot = state.mutate_phase_two()
            return _json_response(start_response, {'ok': True, 'catalog': snapshot})

        if path == '/__control/latency' and environ['REQUEST_METHOD'] == 'POST':
            params = _read_params(environ)
            rules = params.get('latency')
            if isinstance(rules, str):
                rules = json.loads(rules)
            latency = state.set_latency(rules)
            return _json_response(start_response, {'ok': True, 'latency': latency})

        if path == '/__control/calls':
            return _json_response(start_response, {'calls': state.calls})

        if path == '/__control/catalog':
            return _json_response(start_response, state.snapshot())

        if path.startswith('/api/action/'):
            action = path.rstrip('/').rsplit('/', 1)[-1]
            params = _read_params(environ)
            if action == 'package_show':
                try:
                    result = state.package_show(params)
                except NotFoundError as exc:
                    return _ckan_error(start_response, exc.message)
                return _json_response(start_response, {
                    'help': 'http://localhost/api/action/package_show',
                    'success': True,
                    'result': result,
                })
            if action == 'site_read':
                return _json_response(start_response, {'success': True,
                                                        'result': True})
            return _ckan_error(start_response,
                               'Unknown action {0}'.format(action),
                               status='404 Not Found')

        start_response('404 Not Found', [('Content-Type', 'text/plain')])
        return [b'not found']

    return app


def create_server(port=0, host='127.0.0.1', state=None):
    state = state or OrderCKANState()
    httpd = ThreadingWSGIServer((host, port), QuietHandler)
    httpd.set_app(make_app(state))
    return httpd, state


def main(argv=None):
    parser = argparse.ArgumentParser(description='Local CKAN stand-in')
    parser.add_argument('--port', type=int, default=8912)
    parser.add_argument('--host', default='127.0.0.1')
    args = parser.parse_args(argv)

    httpd, _state = create_server(port=args.port, host=args.host)
    actual_port = httpd.server_address[1]
    print('ORDER_CKAN_READY port={0}'.format(actual_port), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == '__main__':
    main()
