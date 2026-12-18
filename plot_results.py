#!/usr/bin/env python3
"""Render public aggregate results; never reads the private corpus."""
import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--date', default='October 15, 2026')
    parser.add_argument('--os', default='macOS 27.0')
    args = parser.parse_args()
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    data = json.loads(args.input.read_text())
    labels = {'fff-sdk': 'fff SDK', 'fff-mcp': 'fff MCP', 'ripgrep': 'ripgrep',
              'gnu-grep': 'GNU grep', 'ugrep': 'ugrep', 'grep': 'BSD grep',
              'fff-mcp-literal': 'fff MCP, literal mode', 'ripgrep-in0': 'ripgrep, file list',
              'ripgrep-j1': 'ripgrep, 1 thread', 'ripgrep-mmap': 'ripgrep, --mmap',
              'ripgrep-no-mmap': 'ripgrep, --no-mmap', 'qgrep-indexed': 'qgrep, indexed',
              'qgrep-brute': 'qgrep, brute force', 'ugrep-indexed': 'ugrep, indexed',
              'gnu-grep-utf8': 'GNU grep, UTF-8 locale', 'ugrep-j1': 'ugrep, 1 thread',
              'fff-sdk-no-content-indexing': 'fff SDK, no content index',
              'fff-sdk-no-mmap-cache': 'fff SDK, no mmap cache', 'fast-code-search': 'fast_code_search',
              'codesearch': 'Google codesearch', 'zoekt': 'Zoekt', 'zoekt-max-trigrams': 'Zoekt, raised trigram limit',
              'probe': 'Probe', 'probe-timeout-300': 'Probe, 300 s timeout'}
    rows = sorted(data['text'].items(), key=lambda item: item[1]['median_ms'])
    plt.rcParams.update({'font.family': 'DejaVu Sans', 'font.size': 11,
                         'axes.spines.top': False, 'axes.spines.right': False})
    height = max(6, 1.6 + 0.42 * len(rows))
    fig, (speed, correct) = plt.subplots(1, 2, figsize=(14, height), gridspec_kw={'width_ratios': [1.3, 1]})
    fig.patch.set_facecolor('#f7f9fc')
    for ax in (speed, correct):
        ax.set_facecolor('#f7f9fc')
    names = [labels[k] for k, _ in rows]
    colors = ['#237b64' if r['exact_query_count'] == r['query_count'] else '#bc6518' for _, r in rows]
    speed.barh(names, [r['median_ms'] for _, r in rows], color=colors)
    speed.set_xscale('log')
    speed.set_xlim(min(1, min(r['median_ms'] for _, r in rows) / 2), max(r['median_ms'] for _, r in rows) * 4)
    speed.set_xlabel('Median milliseconds · logarithmic scale')
    speed.set_title('Literal search latency', loc='left', fontweight='bold')
    for i, (_, r) in enumerate(rows):
        speed.text(r['median_ms'] * 1.1, i, f"{r['median_ms']:.1f}", va='center')
    speed.invert_yaxis()
    correct.barh(names, [r['exact_query_count'] for _, r in rows], color=colors)
    correct.set_xlim(0, max(r['query_count'] for _, r in rows) * 1.2)
    correct.set_xlabel('Exact query sets across all 7 repetitions')
    correct.set_title('Correctness comes first', loc='left', fontweight='bold')
    for i, (_, r) in enumerate(rows):
        correct.text(r['exact_query_count'] + .5, i, f"{r['exact_query_count']}/{r['query_count']}", va='center')
    correct.invert_yaxis()
    corpus = data['corpus']
    top = 1 - 1.15 / height
    fig.suptitle(f'Code search benchmark · {args.date}', x=.05, y=1 - .35 / height, ha='left', fontsize=19, fontweight='bold')
    fig.text(.05, 1 - .75 / height, f"{corpus['repo_count']} repositories · {corpus['file_count']:,} files · Apple M3 Pro · {args.os}")
    fig.text(.05, .2 / height, 'Indexed tools and the SDK exclude index build time. CLI timings include process startup. fff MCP default mode uses smart case and fuzzy fallback.\nSetting rows ran in separate steps from their baselines; the report\'s paired table compares settings. Private source dataset; warm runs on a shared workstation. Not a general tool ranking.', fontsize=10, color='#465568')
    fig.subplots_adjust(top=top, bottom=1.25 / height, left=.17, right=.97, wspace=.45)
    fig.savefig(args.output, dpi=180, facecolor=fig.get_facecolor())
    plt.close(fig)


if __name__ == '__main__':
    main()
