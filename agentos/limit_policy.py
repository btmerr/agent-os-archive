"""Operating ceilings below fixed parser, storage-page and artifact contracts."""


def entries(policy):
    rows = [
        ('limits.product_page_default', 50, (1, 100), 'surfaces', 'Default product list size; also bounded by the configured page maximum.'),
        ('limits.product_page_max', 100, (1, 100), 'surfaces', 'Product list ceiling within the existing 100-row page contract; larger collections use cursors.'),
        ('limits.memory_results', 500, (1, 1000), 'surfaces', 'Maximum returned memory records; storage reads use bounded iterator pages.'),
        ('limits.graph_edges', 10000, (1, 10000), 'surfaces', 'Maximum edges in a visual graph response; omitted edges set the existing truncated flag. Authority queries stay complete.'),
        ('limits.portfolio_days', 3650, (1, 36500), 'surfaces', 'Maximum requested portfolio history in days; does not change stored timestamps.'),
        ('limits.portfolio_rows', 500, (1, 10000), 'surfaces', 'Maximum requested portfolio report rows; does not change recorded outcomes.'),
        ('limits.request_body_bytes', 1000000, (1024, 1000000), 'surfaces', 'Incoming JSON body ceiling within the existing one-megabyte transport bound; archived records are unchanged.'),
        ('limits.corpus_packet_chars', 4800, (512, 4800), 'brain', 'Operating character ceiling for newly assembled corpus packets; saved request/packet contracts remain fixed.'),
        ('limits.corpus_packet_chunks', 4, (1, 4), 'brain', 'Operating chunk ceiling for newly assembled corpus packets within the existing packet contract.'),
        ('limits.sense_observation_chars', 60000, (1024, 60000), 'brain', 'Maximum observation text inserted into a new model turn; truncation stays explicit.'),
        ('limits.sense_requests', 8, (0, 8), 'brain', 'Default read-only sense requests per new turn; this does not grant any new tool authority.'),
        ('limits.visual_history_versions', 200, (1, 200), 'surfaces', 'Visual versions returned per Work detail within the existing page contract; total count remains separate.'),
        ('limits.complete_observation_bytes', 67108864, (1048576, 536870912), 'brain', 'Byte budget for complete grooming observations; an incomplete observation never authorizes retirement.'),
        ('detectors.wedged_idle_window_seconds', 60, (1, 600), 'brain', 'Minimum interval between idle samples; time alone never cancels or fails a run.'),
        ('detectors.wedged_idle_windows', 3, (1, 12), 'brain', 'Consecutive flat output/CPU windows before an advisory idle decision.'),
        ('detectors.silent_park_grace_seconds', 120, (1, 3600), 'deploy', 'Quiet interval for one undeployed commit before a silent-park notification.'),
        ('detectors.silent_park_ticks', 2, (2, 10), 'deploy', 'Distinct watchdog observations required for the same silent-park commit.'),
        ('detectors.release_blocked_lock_seconds', 900, (60, 21600), 'deploy', 'How long one lock holder or merge gate may defer the core release before a release-blocked notification.'),
        ('detectors.release_blocked_work_seconds', 3600, (300, 21600), 'deploy', 'How long the same running Build work may defer the core release before a release-blocked notification; normal Builds run 20 to 40 minutes.'),
    ]
    return tuple(policy(key, 'int', default, bounds, category, description)
                 for key, default, bounds, category, description in rows)


def body_length(header):
    """Validate an incoming body; saved JSON records keep their fixed decoder."""
    from . import policy
    length = int(header or 0)
    if length <= 0:
        raise ValueError('JSON body is required')
    maximum = policy.get_int('limits.request_body_bytes')
    if length > maximum:
        raise ValueError(f'JSON body exceeds {maximum} bytes; send a smaller request')
    return length


def validate_portfolio(days, rows):
    from . import policy
    max_days, max_rows = policy.get_int('limits.portfolio_days'), policy.get_int('limits.portfolio_rows')
    if not 1 <= days <= max_days or not 1 <= rows <= max_rows:
        raise ValueError(f'days must be 1..{max_days} and limit must be 1..{max_rows}')
