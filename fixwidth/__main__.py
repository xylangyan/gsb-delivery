"""Command-line interface for :mod:`fixwidth`."""

import csv
import logging
import sys

from .fixwidth import read_file_format, parse_file


def main(schema, files, output=None, delimiter='\t', ignore_type_errors=False,
         skip_blank_lines=False):
    """Process fixed width files and write to standard output.

    Args:
        schema (str): Path to the tab-delimited layout file.
        files (list | str): One or more fixed-width data files to parse.
        output (file | None): Text file object to write to. Defaults to
            :data:`sys.stdout`.
        delimiter (str): Field delimiter for output rows.
        ignore_type_errors (bool): Replace invalid field data with ``None``
            instead of raising a :class:`ValueError`.
        skip_blank_lines (bool): Ignore lines that are empty after removing
            trailing newline characters.

    Returns:
        list[fixwidth.fixwidth.FieldInfo]: The loaded layout specification.
    """

    if output is None:
        output = sys.stdout

    if isinstance(files, (str, bytes)):
        # assume we got a single file path instead of a list of paths
        files = [files]

    title, spec = read_file_format(schema)

    writer = csv.DictWriter(
        output,
        delimiter=delimiter,
        fieldnames=[field.name for field in spec if field.width > 0]
    )
    writer.writeheader()

    for fpath in files:

        rows = parse_file(
            fpath,
            spec=spec,
            type_errors='ignore' if ignore_type_errors else 'raise',
            skip_blank_lines=skip_blank_lines
        )

        try:
            writer.writerows(rows)
        except BrokenPipeError:
            if output != sys.stdout:
                raise
            else:
                break

    return spec


def audit_main(output, data_file, schema, start, end, expected, skips):
    """Audit one raw byte window and write a JSON report."""

    import json

    from .audit import audit_file

    result = audit_file(
        data_file, schema, start, end, expected, skips
    )
    json.dump(result.to_dict(), output, indent=2, default=str)
    output.write('\n')
    return 0 if result.ok else 1


def audit_cli(argv=None):
    """Run the offline audit command without changing the normal CLI."""

    import argparse

    def skip_range(text):
        try:
            start, end = text.split(':', 1)
        except ValueError:
            start, end = text.split('-', 1)
        return (int(start), int(end))

    argp = argparse.ArgumentParser(
        prog='pyfixwidth audit',
        description='Audit fixed-width records in a raw byte window'
    )
    argp.add_argument('schema', help='Path to file describing record layout')
    argp.add_argument('data', help='Path to the raw data file')
    argp.add_argument('--start', type=int, required=True,
                     help='First approved byte offset (inclusive)')
    argp.add_argument('--end', type=int, required=True,
                     help='Last approved byte offset (exclusive)')
    argp.add_argument('--expected', required=True,
                     help='Comma-separated record numbers in ledger order')
    argp.add_argument('--skip', action='append', default=[], type=skip_range,
                     metavar='START:END',
                     help='Approved whole-segment byte range; repeatable')
    argp.add_argument('-o', '--output', type=argparse.FileType('w'),
                     default=sys.stdout, help='Report file (default stdout)')

    opts = argp.parse_args(argv)
    expected = [x.strip() for x in opts.expected.split(',') if x.strip()]
    return audit_main(
        opts.output, opts.data, opts.schema, opts.start, opts.end,
        expected, opts.skip
    )


def cli(argv=None):
    """Parse command-line arguments and run the CLI entry point."""

    import atexit
    import argparse

    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == 'audit' and any(
            a.startswith('--start') or a.startswith('--end')
            for a in argv[1:]):
        return audit_cli(argv[1:])

    argp = argparse.ArgumentParser(
        prog='pyfixwidth',
        description='Read fixed width files'
    )
    argp.add_argument('schema', help='Path to file describing record layout')
    argp.add_argument('files', nargs='+', help='Paths to data files')
    argp.add_argument('-i', '--ignore-type-errors', action='store_true',
                      help='Set fields that raise errors to None and continue')
    argp.add_argument('-s', '--skip-blank-lines', action='store_true',
                      help='Ignore blank lines in input data')
    argp.add_argument('-d', '--delimiter', default='\t', help='Field separator')
    argp.add_argument('-o', '--output', type=argparse.FileType('w'),
                      default=sys.stdout, help='Output file (default stdout)')
    argp.add_argument('--nolog', action='store_true', help='Do not log warnings')

    opts = argp.parse_args(argv)
    atexit.register(opts.output.close)  # close output file when script ends

    logging.basicConfig(
        level=logging.CRITICAL if opts.nolog else logging.WARNING
    )

    main(opts.schema, opts.files, opts.output, opts.delimiter,
         opts.ignore_type_errors, opts.skip_blank_lines)
    return 0


if __name__ == '__main__':
    raise SystemExit(cli())
