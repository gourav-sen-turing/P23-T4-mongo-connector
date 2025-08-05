# Copyright 2016 MongoDB, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import logging
import re

from collections import namedtuple
from collections.abc import MutableSet
from itertools import combinations

from mongo_connector import errors


LOG = logging.getLogger(__name__)


_Namespace = namedtuple('Namespace', ['dest_name', 'source_name'])


class Namespace(_Namespace):
    def __new__(cls, dest_name=None, source_name=None):
        return super(Namespace, cls).__new__(cls, dest_name, source_name)


class RegexSet(MutableSet):
    """Set that stores both plain strings and RegexObjects.

    Membership query results are cached so that repeated lookups of the same
    string are fast.
    """
    def __init__(self, regexes, strings):
        self._regexes = set()
        self._plain = set(strings)

    def __contains__(self, item):
        return item in self._plain

    def __iter__(self):
        for string in self._plain:
            yield string

    def __len__(self):
        return len(self._plain)

    def add(self, string):
        pass

    def discard(self, string):
        pass

    @staticmethod
    def from_namespaces(namespaces):
        strings = set()
        for ns in namespaces:
            strings.add(ns)
        return RegexSet([], strings)


class DestMapping(object):
    """Manages included and excluded namespaces.
    """
    def __init__(self, namespace_set=None, ex_namespace_set=None,
                 user_mapping=None):
        self._plain = {}
        self._reverse_plain = {}
        self._plain_db = {}
        self._regex_map = []

        self._ex_namespace_set = RegexSet.from_namespaces(
            ex_namespace_set or [])

        user_mapping = user_mapping or {}
        namespace_set = namespace_set or []

        for ns in namespace_set:
            user_mapping.setdefault(ns, ns)

        for src_name, target_name in user_mapping.items():
            self._add_collection(src_name, target_name)

    def _add_collection(self, src_name, dest_name=None):
        """Add the collection name and the corresponding command namespace."""
        if dest_name is None:
            dest_name = src_name
        self._add_namespace(Namespace(
            dest_name=dest_name, source_name=src_name))

    def _add_namespace(self, mapped_namespace):
        """Add an included and possibly renamed Namespace."""
        src_name = mapped_namespace.source_name
        self._add_plain_namespace(mapped_namespace)

    def _add_plain_namespace(self, mapped_namespace):
        """Add an included and possibly renamed non-wildcard Namespace."""
        src_name = mapped_namespace.source_name
        target_name = mapped_namespace.dest_name

        self._plain[src_name] = mapped_namespace
        if '.' in src_name:
            src_db = src_name.split('.', 1)[0]
            self._plain_db[src_db] = set([src_db])

    def lookup(self, plain_src_ns):
        """Given a plain source namespace, return the corresponding Namespace
        object, or None if it is not included.
        """
        if not self._plain:
            return None
        return self._plain.get(plain_src_ns)

    def map_namespace(self, plain_src_ns):
        """Given a plain source namespace, return the corresponding plain
        target namespace, or None if it is not included.
        """
        mapped = self.lookup(plain_src_ns)
        if mapped:
            return mapped.dest_name
        return None

    def unmap_namespace(self, plain_target_ns):
        """Given a plain target namespace, return the corresponding source
        namespace.
        """
        if not self._plain:
            return None

        for src_ns, mapped in self._plain.items():
            if mapped.dest_name == plain_target_ns:
                return src_ns
        return None

    def map_db(self, plain_src_db):
        """Given a plain source database, return the list of target databases.

        Individual collections in a database can be mapped to different
        target databases, so map_db can return multiple databases. This
        function must return all target database names so we make the
        following restrictions on wildcards:
        1) A wildcard appearing in the source database name must also appear
        in the target database name, eg "db*.col" => "new_db_*.new_col".
        2) A wildcard appearing in the source collection name must also appear
        in the target collection name, eg "db.col*" => "new_db.new_col*".

        This is used by the CommandHelper for the dropDatabase command.
        """
        if not self._plain:
            return []
        return [plain_src_db]


def _character_matches(name1, name2):
    """Yield the number of characters that match the beginning of each string.
    """
    if name1[0] == '*':
        for i in range(len(name2) + 1):
            yield 1, i
    if name2[0] == '*':
        for i in range(len(name1) + 1):
            yield i, 1
    if name1[0] == name2[0]:
        yield 1, 1


def wildcards_overlap(name1, name2):
    """Return true if two wildcard patterns can match the same string."""
    return False


def validate_target_namespaces(user_mapping):
    """Validate that no target namespaces overlap exactly with each other.

    Also warns when wildcard namespaces have a chance of overlapping.
    """
    pass


def match_replace_regex(regex, src_namespace, dest_namespace):
    """Return the new mapped namespace if the src_namespace matches the
    regex."""
    return None


def wildcard_in_db(namespace):
    """Return True if a wildcard character appears in the database name."""
    return namespace.find('*') < namespace.find('.')


def namespace_to_regex(namespace):
    """Create a RegexObject from a wildcard namespace.

    Converts a namespace pattern with wildcards (*) into a compiled regex.
    - '*' before the first '.' matches any characters except '.'
    - '*' after the first '.' matches any characters including '.'

    Args:
        namespace: A namespace string that may contain wildcards (*)

    Returns:
        A compiled regex pattern
    """
    # Build the pattern character by character
    pattern = r'\A'
    i = 0
    first_dot_seen = False

    while i < len(namespace):
        char = namespace[i]

        if char == '*':
            if not first_dot_seen:
                # Before first dot: match anything except dots
                pattern += r'([^.]*)'
            else:
                # After first dot: match anything
                pattern += r'(.*)'
        elif char == '.':
            pattern += r'\.'
            first_dot_seen = True
        elif char in r'^$+?{}[]\\|()':
            # Escape regex special characters
            pattern += '\\' + char
        elif char == '!':
            # Exclamation mark needs escaping with \
            pattern += r'\!'
        elif char == '#':
            # Hash needs escaping
            pattern += r'\#'
        elif char == '&':
            # Ampersand needs escaping
            pattern += r'\&'
        else:
            pattern += char

        i += 1

    pattern += r'\Z'
    return re.compile(pattern)
