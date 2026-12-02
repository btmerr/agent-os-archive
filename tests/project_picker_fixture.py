"""Run the native project picker proof: python -B -m tests.project_picker_fixture.

Only localhost:8767 is served. No live configuration or credentials are read.
Core checkouts sit at numbered paths, so the picker must name them by slug;
a root with no slug keeps its last path segment, and another host's root is
left out.
"""

import argparse
import json
import signal
from urllib.parse import urlsplit

from tools import verify_work_browser as fixture


REPOSITORIES = [
    *({'root': f'/data/agentos/repositories/{index}',
       'slug': f'btmerr/agent-os-{index}',
       'status': 'available', 'on_this_host': True} for index in range(8)),
    {'root': '/repos/scratch', 'status': 'available', 'on_this_host': True},
    {'root': '/Users/owner/src/notes', 'slug': 'btmerr/notes',
     'status': 'available', 'on_this_host': False},
]


class Handler(fixture.Handler):
    def do_GET(self):
        if urlsplit(self.path).path == '/api/agent/v1/repos':
            return self._json(REPOSITORIES)
        return super().do_GET()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--print-repositories', action='store_true',
                        help='print the served repository rows and exit')
    args = parser.parse_args(argv)
    if args.print_repositories:
        print(json.dumps(REPOSITORIES, indent=1))
        return 0
    config = fixture.FixtureConfig()
    server = fixture.FixtureServer(('127.0.0.1', 8767), Handler, config, fixture.FixtureRuntime(config))
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    print('Project picker fixture ready on 8767', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
