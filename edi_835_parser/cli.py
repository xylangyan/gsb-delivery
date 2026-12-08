"""Command line entry point for dual-reader package planning."""
import argparse
import json
import sys

from edi_835_parser import packaging


def main(argv=None):
	parser = argparse.ArgumentParser(prog='edi-835-package')
	sub = parser.add_subparsers(dest='command', required=True)

	plan = sub.add_parser('plan', help='plan and emit the fewest dual-readable packages')
	plan.add_argument('volumes', nargs='+', help='input 835 files (one interchange each)')
	plan.add_argument('--out', required=True, help='output directory')
	plan.add_argument('--prefix', default='package')
	plan.add_argument('--max-empty-components', type=int, default=1,
					  help='extra empty components allowed on SVC (default 1)')
	plan.add_argument('--max-empty-fields', type=int, default=1,
					  help='extra empty elements allowed on REF (default 1)')
	plan.add_argument('--signed', help='JSON allowance map for already-signed volumes')
	plan.add_argument('--allowance', help='JSON allowance map, e.g. {"REF":[1,0],"SVC":[0,1]}')
	plan.add_argument('--dry-run', action='store_true')

	verify = sub.add_parser('verify', help='open one package with both readers')
	verify.add_argument('files', nargs='+')

	audit = sub.add_parser('audit', help='re-audit signed bytes after a revision')
	audit.add_argument('--allowance', required=True,
					   help='JSON allowance map after the revision')
	audit.add_argument('--volume', required=True, help='volume whose allowance changed')
	audit.add_argument('files', nargs='+', help='previously signed packages')

	args = parser.parse_args(argv)

	if args.command == 'plan':
		return _plan(args)
	if args.command == 'verify':
		return _verify(args)
	return _audit(args)


def _allowance(raw):
	if raw is None:
		return None
	value = json.loads(raw)
	return {identifier: packaging.Allowance(int(item[0]), int(item[1]))
			for identifier, item in value.items()}


def _plan(args):
	allowance = _allowance(args.allowance)
	if allowance is None and args.max_empty_components >= 0:
		allowance = {
			'REF': packaging.Allowance(args.max_empty_fields, 0),
			'SVC': packaging.Allowance(0, args.max_empty_components),
		}
	signed = packaging.SignatureLedger() if args.signed else None
	volumes = [packaging.read_volume(path) for path in args.volumes]

	result = packaging.plan_packages(volumes, signed=signed, allowance=allowance)
	report = {
		'complete': result.complete,
		'packages': result.package_count,
		'claims': len(result.occurrences),
		'duplicates': result.duplicates,
		'already_signed': result.already_signed,
		'empty_components': result.surplus_components,
		'empty_fields': result.surplus_fields,
		'blockers': [str(item) for item in result.blockers],
	}
	print(json.dumps(report, indent=2, sort_keys=True))

	if not result.complete or result.blockers:
		return 2
	if args.dry_run:
		return 0

	paths = packaging.emit_packages(result, args.out, prefix=args.prefix)
	for path in paths:
		print(f'wrote {path}')
	return 0


def _verify(args):
	failed = 0
	for path in args.files:
		with open(path, 'rb') as handle:
			result = packaging.verify_dual(handle.read())
		print(json.dumps({'path': path, 'ok': result.ok, 'mismatch': result.mismatch},
						 indent=2, sort_keys=True))
		if not result.ok:
			failed = 1
	return failed


def _audit(args):
	allowance = _allowance(args.allowance)
	ledger = packaging.SignatureLedger()
	for path in args.files:
		ledger.register_file(path)
	report = ledger.revise(args.volume, allowance)
	output = {
		'summary': report.summary,
		'entries': [
			{'signature': entry.key, 'volume': entry.volume,
			 'valid': entry.valid, 'reason': entry.reason}
			for entry in report.entries
		],
	}
	print(json.dumps(output, indent=2, sort_keys=True))
	return 0


if __name__ == '__main__':
	sys.exit(main())
