"""Read-only inventory of declared caps and API-aware graph-page conformance.

Numbers alone are not caps: HTTP statuses, permission bits and protocol values
are not forbidden. Inventory findings remain source facts, not permission to
change a wire contract or an authority check.
"""

import argparse
import ast
import json
import operator
from pathlib import Path
import re

_CAP_NAME = re.compile(r'(?:^|_)(?:MAX|MIN|LIMIT|CAP|BUDGET|TIMEOUT|THRESHOLD|INTERVAL|WINDOW|RETRIES|RETENTION)(?:_|$)')
_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
              ast.Pow: operator.pow, ast.LShift: operator.lshift}
_PAGE_APIS = {'nodes_of_type': 1000, 'repository_memories': 1000,
              'events_matching': 10000, 'events_with_kind_prefix': 10000}
MISSION_GET_KEYS = frozenset({'goal', 'repository', 'writable_paths', 'limits',
                              'verification_commands', 'criteria_coverage', 'success_criteria'})


def mission_census(root):
    return sum(1 for path in (Path(root) / 'agentos').rglob('*.py')
               for node in ast.walk(ast.parse(path.read_text()))
               if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == 'get' and node.args and isinstance(node.args[0], ast.Constant)
               and node.args[0].value in MISSION_GET_KEYS)


def lower_mission_ceiling(root):
    """Prepare a decreasing baseline before commit; never rewrite a gated candidate."""
    path = Path(root) / 'tests/test_mission_contract.py'
    source = path.read_text()
    match = re.search(r'^MISSION_GET_CEILING = (\d+)$', source, re.MULTILINE)
    if match is None:
        raise ValueError('limits.mission_census_baseline_missing')
    count, previous = mission_census(root), int(match.group(1))
    if count > previous:
        raise ValueError(f'limits.mission_census_grew:{count}>{previous}; refactor before landing')
    if count < previous:
        path.write_text(source[:match.start(1)] + str(count) + source[match.end(1):])
    return {'previous': previous, 'current': count, 'changed': count < previous}


def _number(node, constants):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _number(node.operand, constants)
        return (-value if isinstance(node.op, ast.USub) else value) if value is not None else None
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        left, right = _number(node.left, constants), _number(node.right, constants)
        if left is not None and right is not None and abs(left) <= 2**63 and abs(right) <= 2**63:
            if isinstance(node.op, (ast.Pow, ast.LShift)) and not 0 <= right <= 63:
                return None
            value = _OPERATORS[type(node.op)](left, right)
            return value if abs(value) <= 2**63 else None
    return None


def _documentation(lines, line):
    notes = []
    for previous in reversed(lines[max(0, line - 7):line - 1]):
        if not previous.strip().startswith('#'):
            break
        notes.append(previous.strip().lstrip('#:').strip())
    return ' '.join(reversed(notes)) or None


def inspect_source(source, path):
    tree = ast.parse(source)
    lines = source.splitlines()
    constants, caps, violations = {}, [], []
    aliases = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and (node.module or '').endswith('node_reads'):
            aliases.update(item.asname or item.name for item in node.names if item.name == 'select')
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        value = _number(node.value, constants) if targets else None
        for target in targets:
            if not isinstance(target, ast.Name) or value is None:
                continue
            constants[target.id] = value
            if _CAP_NAME.search(target.id):
                caps.append({'path': path, 'line': node.lineno, 'name': target.id, 'value': value,
                             'kind': 'code_bound', 'documentation': _documentation(lines, node.lineno)})
    # Include local imports: a local alias must not bypass the same API check.
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or '').endswith('node_reads'):
            aliases.update(item.asname or item.name for item in node.names if item.name == 'select')
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for match in re.finditer(r'\bLIMIT\s+(\d+)\b', node.value, re.IGNORECASE):
                caps.append({'path': path, 'line': node.lineno, 'name': 'SQL LIMIT',
                             'value': int(match.group(1)), 'kind': 'query_window'})
        if isinstance(node, ast.Tuple) and len(node.elts) == 5:
            try:
                key, default, bounds, category, reason = ast.literal_eval(node)
            except (ValueError, TypeError):
                pass
            else:
                if isinstance(key, str) and key.startswith(('limits.', 'storage.', 'detectors.')):
                    caps.append({'path': path, 'line': node.lineno, 'name': key, 'value': default,
                                 'bounds': bounds, 'kind': 'operating_policy', 'documentation': reason})
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            positional = list(zip(node.args.args[-len(node.args.defaults):], node.args.defaults)) if node.args.defaults else []
            for argument, default in [*positional, *zip(node.args.kwonlyargs, node.args.kw_defaults)]:
                if default is not None and _CAP_NAME.search(argument.arg.upper()):
                    value = _number(default, constants)
                    if value is not None:
                        caps.append({'path': path, 'line': node.lineno, 'name': f'{node.name}.{argument.arg}',
                                     'value': value, 'kind': 'caller_default'})
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id if isinstance(node.func, ast.Name) else ''
        if name == '_p' and len(node.args) >= 6:
            try:
                key, value_type, default, bounds, category, reason = [ast.literal_eval(value) for value in node.args[:6]]
            except (ValueError, TypeError):
                pass
            else:
                if value_type in ('int', 'float'):
                    caps.append({'path': path, 'line': node.lineno, 'name': key, 'value': default,
                                 'bounds': bounds, 'kind': 'operating_policy', 'documentation': reason})
        maximum = _PAGE_APIS.get(name)
        if isinstance(node.func, ast.Name) and name in aliases:
            maximum = 10001  # the selector's explicit complete-or-refuse overflow probe
        if maximum is not None:
            limit = next((keyword.value for keyword in node.keywords if keyword.arg == 'limit'), None)
            value = _number(limit, constants) if limit is not None else None
            if value is not None and not 1 <= value <= maximum:
                violations.append({'path': path, 'line': node.lineno, 'api': name, 'limit': value,
                    'maximum': maximum, 'remedy': 'Use iter_type/iter_select for a complete scan, or a valid page.'})
    return caps, violations


def inventory(root):
    root = Path(root)
    if not (root / 'agentos').is_dir():
        raise ValueError('limits.repository_required')
    caps, violations = [], []
    for path in sorted((root / 'agentos').rglob('*.py')):
        found, invalid = inspect_source(path.read_text(), path.relative_to(root).as_posix())
        caps.extend(found); violations.extend(invalid)
    # These are explicit source declarations, not a numeric-literal ban or a
    # claim that every inline application invariant is an adjustable setting.
    return {'schema': 'agentos.limit-inventory.v1', 'caps': caps, 'violations': violations,
            'inventory_scope': 'Named numeric bounds, numeric limit defaults, and literal SQL windows',
            'fixed_contracts': ['Serialized execution envelopes and artifacts', 'Permissions and protocol values',
                               'Complete authorization/lifecycle predicates'],
            'operating_policy_modules': ['agentos/policy.py', 'agentos/limit_policy.py']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--update-census', action='store_true', help='lower the Mission-get baseline before committing; refuses growth')
    args = parser.parse_args(argv)
    result = inventory(args.root)
    if args.update_census:
        result['mission_census'] = lower_mission_ceiling(args.root)
    print(json.dumps(result, indent=2))
    return 1 if args.check and result['violations'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
