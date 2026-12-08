"""Tests for the packaging command line."""
import json
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(*args):
	return subprocess.run([sys.executable, '-m', 'edi_835_parser.cli', *args],
						  cwd=BASE, text=True, capture_output=True)


def test_plan_emits_and_verifies(tmp_path):
	sample = os.path.join(BASE, 'tests', 'test_edi_835_files', 'emedny_sample.txt')
	out = tmp_path / 'out'
	result = run('plan', sample, '--out', str(out))
	assert result.returncode == 0, result.stderr
	report = json.loads(result.stdout.split('wrote')[0])
	assert report['complete']
	assert report['packages'] == 1

	files = sorted(path.name for path in out.glob('*.835'))
	assert files == ['package-0001.835']
	manifest = json.loads((out / 'package-manifest.json').read_text())
	assert manifest['packages'][0]['claims'] == 3
	assert manifest['packages'][0]['sha256']

	verify = run('verify', str(out / 'package-0001.835'))
	assert verify.returncode == 0
	assert json.loads(verify.stdout)['ok']


def test_plan_blocker_exits_non_zero(tmp_path):
	# An impossible literal: a value that contains both element candidates.
	data = (
		'ISA|00|          |00|          |ZZ|SENDER         |ZZ|RECEIVER       '
		'|260101|1200|^|00501|000000001|0|T|:'
		'~GS|HP|SENDER|RECEIVER|20260101|1200|000000001|X|005010X221A1'
		'~ST|835|000000001'
		'~BPR|I|10.00|C|CHK'
		'~LX|1'
		"~CLP|P1|1|10.00|10.00|0|12|ICN-1|11"
		'~SVC|HC^59430|10.00|10.00||1|HC^59430'
		'~REF|6R|A*B|C|D'
		'~SE|8|000000001~GE|1|000000001~IEA|1|000000001~'
	)
	path = tmp_path / 'impossible.835'
	path.write_text(data)
	result = run('plan', str(path), '--out', str(tmp_path / 'out'), '--dry-run')
	assert result.returncode == 2
	report = json.loads(result.stdout)
	assert not report['complete']
	assert 'legacy read produced' in report['blockers'][0]
