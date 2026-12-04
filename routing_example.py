#!/usr/bin/python

"""Small worked example for the versioned routing archive."""

import routing


def main():
    archive = routing.RoutingArchive()
    archive.add_version('v1', {
        'NW': 'A',
        'NW/2': 'B',
        'NW/2/x': 'X1',
        'NW/20': 'Z',
    })
    archive.set_registrations([
        (10, 'NW/2/x/q'),
        (11, 'NW/2/y'),
        (12, 'NW/20/y'),
        (13, 'NW/2/x/q'),
    ])
    archive.new_version('v2', 'v1', [
        ('set_prefix', 'NW/2', 'C'),
        ('set', 'NW/2/x', 'X2'),
    ])
    archive.new_version('v3', 'v2', [('delete', 'NW/2')])

    for old, new in (('v1', 'v2'), ('v2', 'v3')):
        print('%s -> %s' % (old, new))
        for row in archive.changes_table(old, new):
            print('  %s -> %s: %d item(s), smallest %d (%s -> %s)' % (
                row['old_receipt'], row['new_receipt'], row['count'],
                row['min_item_id'], row['old_rule'].path,
                row['new_rule'].path))

    print('Item 10: %s -> %s' % (archive.item_rules(10, 'v1', 'v2').old.receipt,
                                 archive.item_rules(10, 'v1', 'v2').new.receipt))


if __name__ == '__main__':
    main()
