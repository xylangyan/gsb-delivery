
from .epub2 import Epub2
from .utils import xstr
from .exceptions import AmbiguousPersonException, WriteEpubException

CREDIT_ORDER_PROPERTY = 'cat:credit-order'

class Epub3(Epub2):
    ####### Getters (override) #######
    def get_title(self):
        node = self._get_title_node()
        if node is not None:
            return xstr(node.text)

    def get_author_list(self):
        result = []
        node_list = self._get_person_node_list('aut')
        for node in node_list: result.append(xstr(node.text))
        return result

    def get_translator_list(self):
        result = []
        node_list = self._get_person_node_list('trl')
        for node in node_list: result.append(xstr(node.text))
        return result

    def get_author_id_list(self):
        return self._get_person_id_list('aut')

    def get_translator_id_list(self):
        return self._get_person_id_list('trl')

    def get_cover_data(self):
        media_type = None
        href = None
        data = None
        node = self._get('opf:manifest/opf:item[@properties="cover-image"]')
        if node is not None:
            if 'media-type' in node.attrib: media_type = node.attrib['media-type']
            if 'href'in node.attrib: href = node.attrib['href']
            if href: data = self._get_file_content(self.content_root + href)
        else:
            return super().get_cover_data()
        return (href, media_type, data)

    ####### Setters (override) #######
    def set_title(self, title):
        node = self._get_title_node()
        if node is not None:
            node.text = title

    def set_author_list(self, author_list):
        self._set_person_list(author_list, 'aut')

    def set_translator_list(self, translator_list):
        self._set_person_list(translator_list, 'trl')

    def set_cover_data(self, href, media_type, data):
        (href, _, _) = self.get_cover_data()
        if href and data:
            self.cover_href = href
            self.cover_data = data

    ####### Service methods #######
    def _set_person_list(self, person_list, role):
        entries = []
        for entry in person_list:
            (person_id, name) = self._parse_person_entry(entry)
            if name:
                entries.append((person_id, name))

        meta_node = self._get('opf:metadata')
        creator_list = self._get_all('opf:metadata/dc:creator')

        # Pass 1: resolve every entry to an existing dc:creator or mark it for creation.
        resolved = []
        for (person_id, name) in entries:
            creator = None
            if person_id:
                creator = self._find_creator_by_id(creator_list, person_id)
                if creator is None and self._id_exists(person_id):
                    raise WriteEpubException('Person id "{0}" is already used by a non-creator element'.format(person_id))
            else:
                matches = [node for node in creator_list if xstr(node.text) == name]
                if len(matches) > 1:
                    raise AmbiguousPersonException(name, [self._get_element_id(node) or '?' for node in matches])
                if matches:
                    creator = matches[0]
            resolved.append((creator, person_id, name))

        # Pass 2: apply changes.
        final_creators = []
        for (creator, person_id, name) in resolved:
            if creator is None:
                creator = self._create_creator(meta_node, person_id, name, role)
            if not any(creator is node for node in final_creators):
                final_creators.append(creator)
            self._ensure_role_entry(meta_node, creator, role)

        # Remove role entries of this role for creators no longer listed.
        for creator in self._get_all('opf:metadata/dc:creator'):
            if any(creator is node for node in final_creators):
                continue
            role_entry = self._get_role_entry_node(creator, role)
            if role_entry is not None:
                self._remove_refine_chain(self._get_element_id(role_entry))
                role_entry.getparent().remove(role_entry)
                if not self._has_role_entries(creator):
                    self._remove_creator(creator)
            elif role == 'aut' and not self._has_role_entries(creator):
                self._remove_creator(creator)

        if self._uses_credit_order():
            for index, creator in enumerate(final_creators, start=1):
                role_entry = self._get_role_entry_node(creator, role)
                self._set_credit_order(meta_node, role_entry, index)
        else:
            self._reorder_creators(meta_node, final_creators)

    def _parse_person_entry(self, entry):
        person_id = None
        name = entry
        if isinstance(entry, dict):
            person_id = entry.get('id')
            name = entry.get('name')
        elif isinstance(entry, (tuple, list)):
            if len(entry) != 2:
                raise WriteEpubException('Person entry must be a name or a (person_id, name) pair: {0!r}'.format(entry))
            (person_id, name) = entry
        if person_id is not None:
            person_id = xstr(person_id).strip() or None
        return (person_id, xstr(name))

    def _find_creator_by_id(self, creator_list, person_id):
        for node in creator_list:
            if self._get_element_id(node) == person_id:
                return node
        return None

    def _create_creator(self, meta_node, person_id, name, role):
        node = self._sub_element(meta_node, 'dc:creator')
        node.text = name
        node.attrib['id'] = person_id if person_id else self._generate_id(role)
        node.tail = '\n'
        return node

    def _ensure_role_entry(self, meta_node, creator, role):
        role_entry = self._get_role_entry_node(creator, role)
        if role_entry is not None:
            return role_entry
        creator_id = self._get_element_id(creator)
        if not creator_id:
            creator_id = self._generate_id(role)
            creator.attrib['id'] = creator_id
        role_entry = self._sub_element(meta_node, 'opf:meta')
        role_entry.attrib['refines'] = '#{0}'.format(creator_id)
        role_entry.attrib['id'] = self._generate_role_entry_id(creator_id, role)
        role_entry.attrib['scheme'] = 'marc:relators'
        role_entry.attrib['property'] = 'role'
        role_entry.text = role
        role_entry.tail = '\n'
        return role_entry

    def _get_role_entry_node(self, creator, role):
        creator_id = self._get_element_id(creator)
        if not creator_id:
            return None
        meta_list = self._get_all('opf:metadata/opf:meta[@refines="#{0}" and @property="role"]'.format(creator_id))
        for meta in meta_list:
            if xstr(meta.text) == role:
                return meta
        return None

    def _has_role_entries(self, creator):
        creator_id = self._get_element_id(creator)
        if not creator_id:
            return False
        return len(self._get_all('opf:metadata/opf:meta[@refines="#{0}" and @property="role"]'.format(creator_id))) > 0

    def _remove_creator(self, creator):
        self._remove_refine_chain(self._get_element_id(creator))
        creator.getparent().remove(creator)

    def _remove_refine_chain(self, target_id):
        if not target_id:
            return
        meta_list = self._get_all('opf:metadata/opf:meta[@refines="#{0}"]'.format(target_id))
        for meta in meta_list:
            self._remove_refine_chain(self._get_element_id(meta))
            meta.getparent().remove(meta)

    def _uses_credit_order(self):
        return self._get('opf:metadata/opf:meta[@property="{0}"]'.format(CREDIT_ORDER_PROPERTY)) is not None

    def _get_credit_order(self, role_entry, creator):
        for target_id in (self._get_element_id(role_entry), self._get_element_id(creator)):
            if target_id:
                node = self._get('opf:metadata/opf:meta[@refines="#{0}" and @property="{1}"]'.format(target_id, CREDIT_ORDER_PROPERTY))
                if node is not None and node.text:
                    try:
                        return float(node.text.strip())
                    except ValueError:
                        return None
        return None

    def _set_credit_order(self, meta_node, role_entry, value):
        entry_id = self._get_element_id(role_entry)
        if not entry_id:
            entry_id = self._generate_id('role')
            role_entry.attrib['id'] = entry_id
        node = self._get('opf:metadata/opf:meta[@refines="#{0}" and @property="{1}"]'.format(entry_id, CREDIT_ORDER_PROPERTY))
        if node is None:
            node = self._sub_element(meta_node, 'opf:meta')
            node.attrib['refines'] = '#{0}'.format(entry_id)
            node.attrib['property'] = CREDIT_ORDER_PROPERTY
            node.tail = '\n'
        node.text = str(value)

    def _reorder_creators(self, meta_node, creator_list):
        positions = []
        for index, child in enumerate(meta_node):
            if any(child is node for node in creator_list):
                positions.append(index)
        if not positions:
            return
        position = min(positions)
        for node in creator_list:
            meta_node.remove(node)
        for offset, node in enumerate(creator_list):
            meta_node.insert(position + offset, node)

    def _id_exists(self, id_value):
        return len(self.tree.xpath('//*[@id="{0}"]'.format(id_value))) > 0

    def _generate_id(self, prefix):
        index = 1
        while True:
            candidate = '{0}{1:02d}'.format(prefix, index)
            if not self._id_exists(candidate):
                return candidate
            index += 1

    def _generate_role_entry_id(self, creator_id, role):
        base = '{0}-{1}'.format(creator_id, role)
        candidate = base
        index = 2
        while self._id_exists(candidate):
            candidate = '{0}-{1}'.format(base, index)
            index += 1
        return candidate

    def _get_person_id_list(self, role):
        result = []
        for node in self._get_person_node_list(role):
            result.append(self._get_element_id(node) or None)
        return result

    def _get_title_node(self):
        node_list = self._get_all('opf:metadata/dc:title')
        for node in node_list:
            refines_list = self._get_all('opf:metadata/opf:meta[@refines="#{0}" and @property="title-type"]'.format(self._get_element_id(node)))
            if len(refines_list) == 0:
                return node
            else:
                for refines in refines_list:
                    if refines.text == 'main':
                        return node

    def _get_person_node_list(self, role):
        result_list = []
        node_list = self._get_all('opf:metadata/dc:creator')
        for index, node in enumerate(node_list):
            role_entry = self._get_role_entry_node(node, role)
            if role_entry is None:
                if role == 'aut' and not self._has_role_entries(node):
                    result_list.append((node, None, index))
            else:
                result_list.append((node, self._get_credit_order(role_entry, node), index))

        result_list.sort(key=lambda item: (item[1] is None, item[1] if item[1] is not None else 0, item[2]))
        return [item[0] for item in result_list]

    def _get_element_refines(self, id, property):
        value = self._get('opf:metadata/opf:meta[@refines="#{0}" and @property="{1}"]'.format(id, property))
        if value is not None:
            return xstr(value.text)
        return ''

    def _get_element_id(self, e):
        return e.attrib['id'] if 'id' in e.attrib else ''
