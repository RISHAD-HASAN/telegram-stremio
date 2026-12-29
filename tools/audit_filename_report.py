#!/usr/bin/env python3
"""Review a tab-separated filenames_report.txt, locally and without changing the library.

Example: python tools/audit_filename_report.py filenames_report.txt --output review.json
Findings are review hints, not proof of errors or of missing Telegram messages.
The file contains private names; the output will too. No network requests are made.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from Backend.helper.metadata.plan import plan_media  # noqa: E402
from Backend.helper.name_cleaning import clean_filename  # noqa: E402
from Backend.helper.split_files import parse_split_info  # noqa: E402

# Only compare unambiguous, complete integer SxxEyy markers; decimals are
# handled as specials by the parser and should not be called mistakes here.
_SXE = re.compile(r'(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})(?![\da-z]|\.\d)')


def read_report(path):
    with open(path, encoding='utf-8-sig', newline='') as source:
        rows = csv.reader(source, delimiter='\t')
        header = next(rows, [])
        if header:
            header[0] = header[0].lstrip('# ').strip()
        if 'file_name' not in header:
            raise ValueError('Expected a tab-separated report with a file_name column.')
        for line, row in enumerate(rows, start=2):
            if not row or not any(row):
                continue
            if len(row) != len(header):
                raise ValueError(f'Line {line} has {len(row)} columns; expected {len(header)}.')
            yield line, dict(zip(header, row))


def audit(rows):
    counts = Counter()
    findings = []
    split_groups = defaultdict(list)
    names = defaultdict(list)
    for line, row in rows:
        name = (row.get('file_name') or '').strip()
        counts['rows'] += 1
        if not name:
            findings.append({'line': line, 'type': 'empty_filename'})
            continue
        names[name].append(line)
        cleaned = clean_filename(name)
        plan = plan_media(cleaned, anime_channel=True)
        counts[f"planned_{plan.get('kind') or 'none'}"] += 1
        if plan.get('skip'):
            counts['needs_context'] += 1
            findings.append({'line': line, 'type': 'needs_context', 'filename': name,
                             'reason': plan['skip'], 'episode_title': plan.get('episode_title')})
        # No target comparison for titleless names or deliberate specials.
        marker = _SXE.search(name)
        if marker and not plan.get('skip') and plan.get('season') != 0:
            season, episode = (int(v) for v in marker.groups())
            if (plan.get('kind'), plan.get('season'), plan.get('episode')) != ('tv', season, episode):
                findings.append({'line': line, 'type': 'episode_marker_mismatch', 'filename': name,
                                 'marker': [season, episode], 'planned': [plan.get('season'), plan.get('episode')]})
        part = parse_split_info(cleaned)
        if part:
            counts['split_rows'] += 1
            split_groups[part[0]].append((part[1], line, name))
    counts['split_groups'] = len(split_groups)
    for parts in split_groups.values():
        numbers = sorted({p[0] for p in parts})
        missing = sorted(set(range(1, max(numbers) + 1)) - set(numbers))
        if missing:
            findings.append({'type': 'split_number_gap', 'filename': parts[0][2],
                             'seen': numbers, 'missing_before_last_seen': missing})
    for name, lines in names.items():
        if len(lines) > 1:
            findings.append({'type': 'duplicate_filename', 'filename': name, 'lines': lines})
    counts['findings'] = len(findings)
    return {'summary': dict(counts), 'findings': findings,
            'limitations': ['Offline filename planning only; no metadata, Telegram or database checks.',
                            'Movie/TV labels in the input are not treated as verified answers.',
                            'A split set may still be missing final parts; filenames do not establish the total.',
                            'No watch order can be verified from filenames alone.']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', help='tab-separated filenames report')
    parser.add_argument('--output', help='write detailed JSON locally (may contain private filenames)')
    args = parser.parse_args()
    try:
        result = audit(read_report(args.report))
        print('Summary:', json.dumps(result['summary'], ensure_ascii=False, sort_keys=True))
        print('Findings are review hints, not confirmed errors. No files or messages were changed.')
        if args.output:
            with open(args.output, 'w', encoding='utf-8') as target:
                json.dump(result, target, indent=2, ensure_ascii=False)
                target.write('\n')
            print('Detailed report saved to:', args.output)
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(2, f'Cannot audit report: {exc}\n')


if __name__ == '__main__':
    main()
