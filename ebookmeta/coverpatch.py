"""
Offline cover patch entry for EPUB volumes that bundle several OPF files.

The archive is never rewritten by guessing member names: every read follows
exactly one of the two historical read ports.

* The warehouse reviewer port percent-decodes every manifest href exactly
  once, joins it against the OPF directory, and looks the member up
  case-sensitively.
* The native ebookmeta port is version dependent. An EPUB3 cover item with
  properties="cover-image" opens the literal manifest href joined against the
  OPF directory (no decoding); the EPUB2 path decodes the href once, exactly
  like the warehouse port. native_member_for/reviewer_member_for expose the
  two raw resolution rules, and read_manifest_ports picks the native rule
  from each OPF's package version.

A patch ticket names the OPF to modify, the manifest item that carries its
cover, the exact bytes of the new image, the finite set of hrefs that may be
written into that item, and the ZIP members whose content is allowed to
change. New member positions are taken from the ticket as well. Members and
manifest items that are not part of a ticket keep their original content and
position.
"""
import hashlib
import os
import posixpath
import shutil
import tempfile
import urllib.parse

from lxml import etree

from .exceptions import CoverPatchError, NoCoverPlanError, TicketValidationError
from .myzipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

OPF_NS = 'http://www.idpf.org/2007/opf'
CONTAINER_NS = 'urn:oasis:names:tc:opendocument:xmlns:container'
CONTAINER_MEMBER = 'META-INF/container.xml'
NS_MAP = {'n': CONTAINER_NS, 'opf': OPF_NS}


def _split_member(member):
    directory, _ = posixpath.split(member)
    return directory + '/' if directory else ''


def native_member_for(opf_member, href):
    """Literal rule: the member an EPUB3 native reader opens for an href."""
    return posixpath.normpath(posixpath.join(_split_member(opf_member), href))


def reviewer_member_for(opf_member, href):
    """Reviewer rule: href percent-decoded exactly once, then joined."""
    decoded = urllib.parse.unquote(href)
    return posixpath.normpath(
        posixpath.join(_split_member(opf_member), decoded))


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


class CoverTicket:
    """A single signed ticket describing one cover replacement."""

    def __init__(self, opf, manifest_item_id, image_data, allowed_hrefs,
                 allowed_members, new_members=None):
        self.opf = opf
        self.manifest_item_id = manifest_item_id
        self.image_data = bytes(image_data)
        self.allowed_hrefs = list(allowed_hrefs)
        self.allowed_members = set(allowed_members)
        self.new_members = set(new_members or ())

    @classmethod
    def from_dict(cls, data):
        try:
            return cls(
                data['opf'],
                data['manifest_item'],
                data['image_data'],
                data['allowed_hrefs'],
                data['allowed_members'],
                data.get('new_members', ()),
            )
        except KeyError as key:
            raise TicketValidationError(
                'ticket for {!r} is missing field {}'.format(
                    data.get('opf'), key))

    def __repr__(self):
        return 'CoverTicket(opf={!r}, item={!r}, hrefs={!r})'.format(
            self.opf, self.manifest_item_id, self.allowed_hrefs)


class MemberRead:
    """What one read port actually read for one manifest item."""

    __slots__ = ('port', 'rule', 'href', 'member', 'exists', 'size',
                 'sha256')

    def __init__(self, port, rule, href, member, exists, size, sha256):
        self.port = port
        self.rule = rule
        self.href = href
        self.member = member
        self.exists = exists
        self.size = size
        self.sha256 = sha256

    def as_dict(self):
        return {
            'port': self.port,
            'rule': self.rule,
            'href': self.href,
            'member': self.member,
            'exists': self.exists,
            'size': self.size,
            'sha256': self.sha256,
        }


class ManifestRead:
    """Both read ports applied to one manifest item of one OPF."""

    __slots__ = ('opf', 'opf_version', 'item_id', 'media_type', 'href',
                 'native', 'reviewer')

    def __init__(self, opf, opf_version, item_id, media_type, href,
                 native, reviewer):
        self.opf = opf
        self.opf_version = opf_version
        self.item_id = item_id
        self.media_type = media_type
        self.href = href
        self.native = native
        self.reviewer = reviewer

    def as_dict(self):
        return {
            'opf': self.opf,
            'opf_version': self.opf_version,
            'item_id': self.item_id,
            'media_type': self.media_type,
            'href': self.href,
            'native': self.native.as_dict(),
            'reviewer': self.reviewer.as_dict(),
        }


class CoverPatchResult:
    """Outcome of a cover patch run."""

    def __init__(self, output_file, assignments, image_members,
                 written_members, changed_members, before_reads, after_reads,
                 plan_cost, opf_order):
        self.output_file = output_file
        self.assignments = assignments
        self.image_members = image_members
        self.written_members = written_members
        self.changed_members = changed_members
        self.before_reads = before_reads
        self.after_reads = after_reads
        self.plan_cost = plan_cost
        self.opf_order = opf_order

    @property
    def image_member_cost(self):
        return self.plan_cost

    def as_dict(self):
        return {
            'output_file': self.output_file,
            'assignments': {
                opf: {'href': href, 'member': member}
                for opf, (href, member) in self.assignments.items()
            },
            'image_members': sorted(self.image_members),
            'written_members': sorted(self.written_members),
            'changed_members': sorted(self.changed_members),
            'image_member_cost': self.plan_cost,
            'opf_order': list(self.opf_order),
            'before': [read.as_dict() for group in self.before_reads
                       for read in group],
            'after': [read.as_dict() for group in self.after_reads
                      for read in group],
        }


def _load_opf_tree(zf, opf_member):
    return etree.fromstring(zf.read(opf_member))


def _opf_version(tree):
    nodes = tree.xpath('/opf:package/@version', namespaces=NS_MAP)
    return nodes[0] if nodes else ''


def _manifest_item(tree, item_id, opf_member):
    nodes = tree.xpath(
        'opf:manifest/opf:item[@id=$id]',
        namespaces=NS_MAP, id=item_id)
    if not nodes:
        raise TicketValidationError(
            'manifest item {!r} not found in OPF {!r}'.format(
                item_id, opf_member))
    return nodes[0]


def _read_port(zf, port, rule, opf_member, href, resolver):
    member = resolver(opf_member, href)
    try:
        data = zf.read(member)
    except KeyError:
        return MemberRead(port, rule, href, member, False, None, None)
    return MemberRead(port, rule, href, member, True, len(data),
                      _sha256(data))


def read_manifest_ports(epub_file, opf_member, item_id=None):
    """
    Read one OPF manifest through both ports.

    With item_id given, only that manifest item is inspected. Otherwise every
    manifest item is reported. The native port follows the OPF version:
    EPUB3 uses the literal href, EPUB2 decodes it once. Returns a list of
    ManifestRead.
    """
    result = []
    with ZipFile(epub_file, mode='r') as zf:
        tree = _load_opf_tree(zf, opf_member)
        version = _opf_version(tree)
        is_epub3 = version[:1] == '3'
        native_rule = 'literal' if is_epub3 else 'percent-decoded'
        native_resolver = native_member_for if is_epub3 \
            else reviewer_member_for
        nodes = tree.xpath('opf:manifest/opf:item', namespaces=NS_MAP)
        for node in nodes:
            if item_id is not None and node.attrib.get('id') != item_id:
                continue
            href = node.attrib.get('href')
            if href is None:
                continue
            native = _read_port(zf, 'ebookmeta', native_rule, opf_member,
                                href, native_resolver)
            reviewer = _read_port(zf, 'warehouse', 'percent-decoded',
                                  opf_member, href, reviewer_member_for)
            result.append(ManifestRead(
                opf_member,
                version,
                node.attrib.get('id'),
                node.attrib.get('media-type'),
                href,
                native,
                reviewer,
            ))
    if item_id is not None and not result:
        raise TicketValidationError(
            'manifest item {!r} not found in OPF {!r}'.format(
                item_id, opf_member))
    return result


def first_opf_member(epub_file):
    """The OPF that META-INF/container.xml points at first."""
    with ZipFile(epub_file, mode='r') as zf:
        tree = etree.fromstring(zf.read(CONTAINER_MEMBER))
    paths = tree.xpath(
        'n:rootfiles/n:rootfile/@full-path', namespaces=NS_MAP)
    if not paths:
        raise CoverPatchError(
            '{} declares no rootfile'.format(CONTAINER_MEMBER))
    return paths[0]


def rewrite_container_first_opf(source_file, opf_member, output_file):
    """
    Test-copy helper: repoint the first container rootfile at another OPF.

    This is only for verifying a non-first OPF through the native reader on a
    throwaway copy. Delivery volumes must never be reordered this way.
    """
    with ZipFile(source_file, mode='r') as src:
        container = etree.fromstring(src.read(CONTAINER_MEMBER))
        rootfiles = container.xpath(
            'n:rootfiles/n:rootfile', namespaces=NS_MAP)
        if not rootfiles:
            raise CoverPatchError(
                '{} declares no rootfile'.format(CONTAINER_MEMBER))
        rootfiles[0].attrib['full-path'] = opf_member
        new_container = etree.tostring(
            container, encoding='utf-8', method='xml',
            xml_declaration=True, pretty_print=True)
        with ZipFile(output_file, mode='w') as dest:
            for info in src.infolist():
                if info.filename == CONTAINER_MEMBER:
                    payload = new_container
                else:
                    payload = src.read(info.filename)
                compression = ZIP_STORED if info.filename == 'mimetype' \
                    else ZIP_DEFLATED
                dest.writestr(info.filename, payload, compression)
    return output_file


def verify_native_cover(epub_file, opf_member=None):
    """
    Exercise the real ebookmeta native reader for one OPF.

    For a non-first OPF a temporary test copy is built whose container points
    at that OPF; the delivery file itself is never touched. Returns a dict
    with the href, media type and content hash the native reader returned.
    """
    from . import _get_ebook

    target = epub_file
    tmp_name = None
    try:
        if opf_member is not None \
                and opf_member != first_opf_member(epub_file):
            fd, tmp_name = tempfile.mkstemp(suffix='.epub', prefix='emnative')
            os.close(fd)
            rewrite_container_first_opf(epub_file, opf_member, tmp_name)
            target = tmp_name
        ebook = _get_ebook(target)
        href, media_type, data = ebook.get_cover_data()
        return {
            'opf': opf_member or first_opf_member(epub_file),
            'href': href,
            'media_type': media_type,
            'size': None if data is None else len(data),
            'sha256': None if data is None else _sha256(data),
        }
    finally:
        if tmp_name is not None:
            os.unlink(tmp_name)


def _validate_ticket(ticket, zf, names):
    if ticket.opf not in names:
        raise TicketValidationError(
            'ticket OPF {!r} is not an archive member'.format(ticket.opf))
    tree = _load_opf_tree(zf, ticket.opf)
    node = _manifest_item(tree, ticket.manifest_item_id, ticket.opf)
    if 'href' not in node.attrib:
        raise TicketValidationError(
            'manifest item {!r} of OPF {!r} has no href'.format(
                ticket.manifest_item_id, ticket.opf))
    if not isinstance(ticket.image_data, (bytes, bytearray)):
        raise TicketValidationError(
            'image data for OPF {!r} must be bytes'.format(ticket.opf))
    if not ticket.allowed_hrefs:
        raise TicketValidationError(
            'ticket for OPF {!r} lists no allowed href'.format(ticket.opf))
    if not ticket.allowed_members and not ticket.new_members:
        raise TicketValidationError(
            'ticket for OPF {!r} allows no member writes'.format(ticket.opf))
    for member in ticket.allowed_members:
        if member not in names:
            raise TicketValidationError(
                'allowed member {!r} for OPF {!r} does not exist'.format(
                    member, ticket.opf))
    for member in ticket.new_members:
        if member in names:
            raise TicketValidationError(
                'new member {!r} for OPF {!r} already exists'.format(
                    member, ticket.opf))
    for href in ticket.allowed_hrefs:
        if native_member_for(ticket.opf, href) != \
                reviewer_member_for(ticket.opf, href):
            raise TicketValidationError(
                'allowed href {!r} for OPF {!r} splits the read ports: '
                'only hrefs without percent-encoding are admissible'
                .format(href, ticket.opf))


def _candidate_targets(ticket):
    """(href, member) pairs the ticket permits, write permission checked."""
    candidates = []
    for href in ticket.allowed_hrefs:
        member = native_member_for(ticket.opf, href)
        writable = (member in ticket.allowed_members
                    or member in ticket.new_members)
        if not writable:
            continue
        candidates.append((href, member))
    return candidates


def _plan(tickets, names, original_data):
    """
    Find the minimum-cost assignment of (href, member) per ticket.

    Cost counts physical image members that have to be created or whose
    content changes; rewriting an OPF href costs nothing. Tickets may share
    one member only with identical image bytes. A member can never be written
    twice with different content.
    """
    options_by_ticket = {}
    for ticket in tickets:
        options = _candidate_targets(ticket)
        if not options:
            raise NoCoverPlanError(
                'no usable href for OPF {!r}: every allowed href points at '
                'a member the ticket cannot write'.format(ticket.opf),
                conflicts=[{
                    'opf': ticket.opf,
                    'manifest_item': ticket.manifest_item_id,
                    'allowed_hrefs': list(ticket.allowed_hrefs),
                    'allowed_members': sorted(ticket.allowed_members),
                    'new_members': sorted(ticket.new_members),
                }])
        options_by_ticket[ticket] = options

    best = None
    chosen = [None] * len(tickets)

    def evaluate(selection):
        owner = {}
        for ticket, (_, member) in selection.items():
            previous = owner.get(member)
            if previous is not None and \
                    previous.image_data != ticket.image_data:
                return None
            if previous is None:
                owner[member] = ticket
        cost = 0
        for member, ticket in owner.items():
            if member not in names:
                cost += 1
            elif original_data.get(member) != ticket.image_data:
                cost += 1
        return cost, owner

    def search(index):
        nonlocal best
        if index == len(tickets):
            selection = {ticket: chosen[i]
                         for i, ticket in enumerate(tickets)}
            evaluated = evaluate(selection)
            if evaluated is None:
                return
            cost, owner = evaluated
            signature = sorted(owner)
            if best is None or cost < best[0] or \
                    (cost == best[0] and signature < best[3]):
                best = (cost, dict(selection), owner, signature)
            return
        ticket = tickets[index]
        for option in options_by_ticket[ticket]:
            chosen[index] = option
            search(index + 1)

    search(0)
    if best is None:
        conflicts = []
        for ticket in tickets:
            conflicts.append({
                'opf': ticket.opf,
                'manifest_item': ticket.manifest_item_id,
                'allowed_hrefs': list(ticket.allowed_hrefs),
                'allowed_members': sorted(ticket.allowed_members),
                'new_members': sorted(ticket.new_members),
                'image_sha256': _sha256(ticket.image_data),
            })
        raise NoCoverPlanError(
            'no common cover plan: different approved images collide on the '
            'same member names', conflicts)
    return best[0], best[1], best[2]


def _serialize_opf(tree):
    return etree.tostring(tree, encoding='utf-8', method='xml',
                          xml_declaration=True, pretty_print=True)


def patch_epub_covers(source_file, tickets, output_file=None):
    """
    Apply signed cover tickets to an EPUB and return a CoverPatchResult.

    The first OPF of the delivery volume keeps opening with the unmodified
    ebookmeta reader. Every ticketed cover is repointed at an href whose
    literal and once-decoded resolution is the same permitted member, so both
    read ports stay in agreement.
    """
    tickets = list(tickets)
    if output_file is not None and \
            os.path.abspath(output_file) == os.path.abspath(source_file):
        raise CoverPatchError(
            'output_file must differ from the source file; use '
            'patch_epub_covers_in_place to replace the source volume')
    ticket_by_opf = {}
    for ticket in tickets:
        if ticket.opf in ticket_by_opf:
            raise TicketValidationError(
                'duplicate ticket for OPF {!r}'.format(ticket.opf))
        ticket_by_opf[ticket.opf] = ticket

    with ZipFile(source_file, mode='r') as zf:
        names = set(zf.namelist())
        order = [info.filename for info in zf.infolist()]
        for ticket in tickets:
            _validate_ticket(ticket, zf, names)
        before_reads = [
            read_manifest_ports(source_file, ticket.opf,
                                ticket.manifest_item_id)
            for ticket in tickets
        ]

        candidate_members = set()
        for ticket in tickets:
            for _, member in _candidate_targets(ticket):
                candidate_members.add(member)
        original_data = {
            member: zf.read(member) for member in candidate_members
            if member in names
        }
        cost, selection, owner = _plan(tickets, names, original_data)

        opf_bytes = {}
        for ticket in tickets:
            tree = _load_opf_tree(zf, ticket.opf)
            node = _manifest_item(tree, ticket.manifest_item_id, ticket.opf)
            node.attrib['href'] = selection[ticket][0]
            opf_bytes[ticket.opf] = _serialize_opf(tree)

        image_payload = {
            member: bytes(ticket.image_data)
            for member, ticket in owner.items()
        }

        if output_file is None:
            fd, output_file = tempfile.mkstemp(suffix='.epub',
                                               prefix='emcover')
            os.close(fd)

        written_members = set()
        changed_members = set()
        dest = ZipFile(output_file, mode='w')
        try:
            for info in zf.infolist():
                member = info.filename
                if member in opf_bytes:
                    payload = opf_bytes[member]
                    if payload != zf.read(member):
                        changed_members.add(member)
                    written_members.add(member)
                    compression = ZIP_STORED if member == 'mimetype' \
                        else ZIP_DEFLATED
                    dest.writestr(member, payload, compression)
                elif member in image_payload:
                    payload = image_payload[member]
                    if zf.read(member) != payload:
                        changed_members.add(member)
                    written_members.add(member)
                    dest.writestr(member, payload, ZIP_DEFLATED)
                else:
                    payload = zf.read(member)
                    compression = ZIP_STORED if member == 'mimetype' \
                        else ZIP_DEFLATED
                    dest.writestr(member, payload, compression)
            for member, payload in image_payload.items():
                if member in names:
                    continue
                if member in written_members:
                    raise CoverPatchError(
                        'refusing to write member {!r} twice'.format(member))
                dest.writestr(member, payload, ZIP_DEFLATED)
                written_members.add(member)
                changed_members.add(member)
        finally:
            dest.close()

    with ZipFile(output_file, mode='r') as check:
        out_names = check.namelist()
        if len(out_names) != len(set(out_names)):
            raise CoverPatchError('output archive contains duplicate members')

    changed_image_members = {
        member for member in image_payload
        if member not in names or original_data.get(member)
        != image_payload[member]
    }
    if len(changed_image_members) != cost:
        raise CoverPatchError(
            'planned image member cost {} does not match {} rewritten '
            'members'.format(cost, len(changed_image_members)))

    after_reads = [
        read_manifest_ports(output_file, ticket.opf,
                            ticket.manifest_item_id)
        for ticket in tickets
    ]
    assignments = {ticket.opf: selection[ticket] for ticket in tickets}
    return CoverPatchResult(
        output_file, assignments, set(image_payload), written_members,
        changed_members, before_reads, after_reads, cost, order)


def patch_epub_covers_in_place(epub_file, tickets):
    """Convenience wrapper that swaps the source file with the patched one."""
    directory = tempfile.mkdtemp(prefix='emcover')
    try:
        output_file = os.path.join(
            directory, os.path.basename(epub_file))
        result = patch_epub_covers(epub_file, tickets, output_file)
        shutil.copyfile(output_file, epub_file)
        result.output_file = epub_file
        return result
    finally:
        shutil.rmtree(directory, ignore_errors=True)
