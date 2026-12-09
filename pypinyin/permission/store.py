# -*- coding: utf-8 -*-
"""读音许可的存储与内容寻址索引。

索引是一棵按词段逐字展开的哈希 Trie：

* Trie 的节点不可变，节点按内容寻址（节点的身份由它的内容决定）；
* 改签一个词段只会重建根到该词段路径上的节点，
  其余节点在新旧版本之间共享（写时复制）；
* 整卷里有多少无关标签不影响一次局部改签的开销，
  读写量和驻留内存只取决于真正变动的词段数量及其长度。
"""
from __future__ import unicode_literals

from collections import deque

from pypinyin.compat import text_type


class ReadingPermission(object):
    """一条读音许可。

    :param han: 原始字位（单个汉字）
    :param segment: 许可生效的确切词段
    :param index: 字位在词段中的位置（从 0 开始）
    :param reading: 该处采用的带声调拼音，如 ``'háng'``
    :param source: 许可来处（项目/签次的标识）
    """

    def __init__(self, han, segment, index, reading, source):
        self.han = han
        self.segment = segment
        self.index = index
        self.reading = reading
        self.source = source

    @property
    def is_phrase(self):
        """整词许可（词段长度大于 1）。"""
        return len(self.segment) > 1

    @property
    def is_single(self):
        """单字许可（词段只有一个字位）。"""
        return len(self.segment) == 1

    def __eq__(self, other):
        if not isinstance(other, ReadingPermission):
            return NotImplemented
        return (
            self.han == other.han
            and self.segment == other.segment
            and self.index == other.index
            and self.reading == other.reading
            and self.source == other.source
        )

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __repr__(self):
        return (
            'ReadingPermission(han=%r, segment=%r, index=%r, '
            'reading=%r, source=%r)'
        ) % (self.han, self.segment, self.index, self.reading, self.source)


class _Node(object):
    """Trie 中的不可变节点。

    ``children`` 把下一个字位映射到子节点；
    ``readings`` 与 ``sources`` 只在词段的终点节点上存在，
    按字位位置存放该处获准的读音及其来处。
    """

    __slots__ = ('children', 'readings', 'sources', 'key')

    def __init__(self, children=None, readings=None, sources=None):
        self.children = children or {}
        self.readings = readings
        self.sources = sources
        self.key = None

    def content_key(self):
        if self.key is not None:
            return self.key
        child_keys = tuple(
            (char, node.content_key())
            for char, node in sorted(self.children.items())
        )
        if self.readings is None:
            reading_keys = None
            source_keys = None
        else:
            reading_keys = tuple(
                (index, tuple(sorted(set(values))))
                for index, values in sorted(self.readings.items())
            )
            source_keys = tuple(
                sorted(self.sources.items())
            ) if self.sources else None
        return child_keys, reading_keys, source_keys


class PermissionStore(object):
    """一个读音许可卷的内容寻址存储。

    存储自身只持有不可变的 Trie 节点；
    :class:`~pypinyin.permission.version.PermissionVersion`
    通过根节点引用某个版本。多次改签产生的节点会被各版本共享。
    """

    def __init__(self):
        self._nodes = {}
        self._empty = self._intern(_Node())

    @property
    def empty_root(self):
        """空版本使用的根节点。"""
        return self._empty

    def _intern(self, node):
        """按内容放入节点，已存在等价节点时直接复用。"""
        key = node.content_key()
        existing = self._nodes.get(key)
        if existing is not None:
            return existing
        node.key = key
        self._nodes[key] = node
        return node

    def get(self, root, segment, index):
        """取词段 ``segment`` 第 ``index`` 个字位上的许可读音列表。

        词段未登记或该字位没有许可时返回 ``None``。
        单字许可可能返回多个候选；整词许可只返回一个有效读音。
        """
        node = self._walk(root, segment)
        if node is None or node.readings is None:
            return None
        values = node.readings.get(index)
        if not values:
            return None
        return list(values)

    def source(self, root, segment, index):
        """取某个词段字位许可的来处，没有许可时返回 ``None``。"""
        node = self._walk(root, segment)
        if node is None or node.sources is None:
            return None
        return node.sources.get(index)

    def put(self, root, segment, readings, sources=None):
        """在一份根节点上写入整个词段的许可，返回新的根节点。

        :param root: 写入前的根节点
        :param segment: 确切词段
        :param readings: 按字位位置给出的读音。单字许可的字位可以给
                         多个候选（``list``/``tuple``），
                         整词许可每个字位只给一个读音。
        :param sources: 可选的按字位来处标识
        :return: 写入后的新根节点；内容没有变化时返回原根节点
        """
        sources = sources or {}
        new_readings = {}
        new_sources = {}
        for index, value in readings.items():
            if isinstance(value, (list, tuple)):
                values = list(value)
            else:
                values = [value]
            if not values:
                raise ValueError('字位 %s 没有任何许可读音' % index)
            new_readings[index] = values
            if index in sources:
                new_sources[index] = sources[index]

        path_nodes, chars = self._path(root, segment)
        terminal = self._intern(
            _Node(
                children=path_nodes[-1].children,
                readings=new_readings,
                sources=new_sources or None,
            )
        )
        if terminal is path_nodes[-1]:
            return root

        current = terminal
        for pos in range(len(chars) - 1, -1, -1):
            existing = path_nodes[pos]
            children = dict(existing.children)
            children[chars[pos]] = current
            current = self._intern(_Node(
                children=children,
                readings=existing.readings,
                sources=existing.sources,
            ))
        return current

    def remove(self, root, segment):
        """删除一个词段的全部许可，返回新的根节点。"""
        path_nodes, chars = self._path(root, segment)
        terminal = path_nodes[-1]
        if terminal.readings is None:
            return root

        current = self._intern(_Node(children=terminal.children))
        for pos in range(len(chars) - 1, -1, -1):
            existing = path_nodes[pos]
            children = dict(existing.children)
            if current.children or current.readings is not None:
                children[chars[pos]] = current
            else:
                children.pop(chars[pos], None)
            current = self._intern(_Node(
                children=children,
                readings=existing.readings,
                sources=existing.sources,
            ))
        return current

    def longest_prefix(self, root, text, start=0):
        """取 ``text[start:]`` 上最长的、已许可的词段前缀，没有则 ``None``。

        更长的整词许可优先于较短词段（含单字许可）。
        """
        node = root
        match = None
        for pos in range(start, len(text)):
            node = node.children.get(text[pos])
            if node is None:
                break
            if node.readings is not None:
                match = text[start:pos + 1]
        return match

    def contains(self, root, segment):
        """词段是否存在有效许可。"""
        node = self._walk(root, segment)
        return node is not None and node.readings is not None

    def segments(self, root):
        """遍历版本中的全部许可词段。"""
        results = []
        queue = deque([(root, '')])
        while queue:
            node, prefix = queue.popleft()
            if node.readings is not None:
                results.append(prefix)
            for char, child in node.children.items():
                queue.append((child, prefix + char))
        return results

    def changed_segments(self, old_root, new_root):
        """比较两个版本，返回真正发生改签的词段。

        读音或来处任一发生变化都算改签。
        """
        old_nodes = self._terminal_nodes(old_root)
        new_nodes = self._terminal_nodes(new_root)
        old_set = set(old_nodes)
        new_set = set(new_nodes)
        changed = old_set ^ new_set
        for segment in old_set & new_set:
            old_node = old_nodes[segment]
            new_node = new_nodes[segment]
            if old_node.readings != new_node.readings or \
                    old_node.sources != new_node.sources:
                changed.add(segment)
        return changed

    def node_count(self):
        """存储当前驻留的节点数量（含各版本共享的节点）。"""
        return len(self._nodes)

    def reachable_node_count(self, root):
        """从某个根节点可达的节点数量。"""
        count = 0
        queue = deque([root])
        while queue:
            node = queue.popleft()
            count += 1
            queue.extend(node.children.values())
        return count

    def _terminal_nodes(self, root):
        results = {}
        queue = deque([(root, '')])
        while queue:
            node, prefix = queue.popleft()
            if node.readings is not None:
                results[prefix] = node
            for char, child in node.children.items():
                queue.append((child, prefix + char))
        return results

    def _walk(self, root, segment):
        node = root
        for char in segment:
            node = node.children.get(char)
            if node is None:
                return None
        return node

    def _path(self, root, segment):
        """返回根到词段终点的节点列表，以及对应的每段字符。

        ``nodes[i]`` 是 ``segment[:i]`` 对应的节点，
        ``chars[i]`` 是从 ``nodes[i]`` 走向 ``nodes[i + 1]`` 的字符，
        因此 ``len(nodes) == len(chars) + 1``。
        路径上缺失的节点会以空节点补入存储。
        """
        if not isinstance(segment, text_type) or not segment:
            raise ValueError('词段必须是非空字符串')

        nodes = [root]
        chars = []
        node = root
        for char in segment:
            next_node = node.children.get(char)
            if next_node is None:
                next_node = self._intern(_Node())
            nodes.append(next_node)
            chars.append(char)
            node = next_node
        return nodes, chars
