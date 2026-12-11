"""Generate the baseline workbook: python -m discount_service.sample_data PATH [--rows N]"""

import argparse

from .workbook import create_sample_workbook


def main(argv=None):
    parser = argparse.ArgumentParser(description="Create the sample discounts workbook")
    parser.add_argument("path", help="output .xlsx path")
    parser.add_argument("--rows", type=int, default=30000,
                        help="extra data rows outside the window (default 30000)")
    args = parser.parse_args(argv)
    create_sample_workbook(args.path, data_rows=args.rows)
    print("wrote %s with %d extra rows" % (args.path, args.rows))


if __name__ == "__main__":
    main()
