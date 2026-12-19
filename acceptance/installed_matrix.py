"""Exercise the installed workflows that need separate workspace configuration."""

import argparse
from pathlib import Path
import subprocess
import sys


CASES = {
    'analytics': ['--analytics-only', '--analytics-region-proxy', '--analytics-bandwidth',
                  '--analytics-unique', '--analytics-captions', '--analytics-community'],
    'audience': ['--audience-accounts-only'],
    'alternate-audio': ['--audio-tracks-only'],
    'panorama': ['--panorama-only'],
    'brand-kits': ['--brand-kits-only'],
    'editor-design': ['--editor-design-only'],
    'catalog-scale': ['--catalog-scale-only'],
    'webinar-mail': ['--webinar-mail-only'],
    'organization-analytics': ['--organization-analytics-only'],
    'organization-flows': ['--organization-flows-only'],
    'visual-highlights': ['--visual-highlights-only'],
    'ai-usage': ['--ai-usage-only'],
    'portable-presets': ['--portable-presets-only'],
    'unified-presets': ['--unified-presets-only'],
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('launcher', type=Path)
    parser.add_argument('package', type=Path)
    parser.add_argument('receipts', type=Path)
    parser.add_argument('--case', choices=CASES, action='append')
    args = parser.parse_args()
    if not args.launcher.is_file() or not args.package.is_file():
        parser.error('Both the installed launcher and its package are required.')
    args.receipts.mkdir(parents=True, exist_ok=True)
    failures = []
    for name in args.case or CASES:
        print(f'Running installed {name}', flush=True)
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('installed_package.py')),
                                 str(args.launcher), '.', str(args.receipts / (name + '.json')),
                                 '--only', 'fresh', '--tested-package', str(args.package), *CASES[name]])
        if result.returncode:
            failures.append(name)
    if failures:
        raise SystemExit('Failed installed workflows: ' + ', '.join(failures))


if __name__ == '__main__':
    main()
