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
        self._regexes = set(regexes)
        self._plain = set(strings)
        self._cache = {}  # Cache for regex match results

    def __contains__(self, item):
        # First check plain strings
        if item in self._plain:
            return True

        # Check cache
        if item in self._cache:
            return self._cache[item]

        # Check against regex patterns
        for regex in self._regexes:
            if regex.match(item):
                self._cache[item] = True
                return True

        self._cache[item] = False
        return False

    def __iter__(self):
        for string in self._plain:
            yield string

    def __len__(self):
        return len(self._plain)

    def add(self, string):
        self._plain.add(string)
        # Clear cache when modifying the set
        self._cache.clear()

    def discard(self, string):
        self._plain.discard(string)
        # Clear cache when modifying the set
        self._cache.clear()

    @staticmethod
    def from_namespaces(namespaces):
        strings = []
        regexes = []

        for ns in namespaces:
            if '*' in ns:
                # This is a wildcard pattern, convert to regex
                regexes.append(namespace_to_regex(ns))
            else:
                # This is a plain string
                strings.append(ns)

        return RegexSet(regexes, strings)


class DestMapping(object):
    """Manages included and excluded namespaces.
    """
    def __init__(self, namespace_set=None, ex_namespace_set=None,
                 user_mapping=None):
        self._plain = {}
        self._reverse_plain = {}
        self._plain_db = {}
        self._regex_map = []
        self._default_pass_through = namespace_set is None and user_mapping is None

        self._ex_namespace_set = RegexSet.from_namespaces(
            ex_namespace_set or [])

        user_mapping = user_mapping or {}
        namespace_set = namespace_set or []

        for ns in namespace_set:
            user_mapping.setdefault(ns, ns)

        # Validate mappings before adding them
        if user_mapping:
            validate_target_namespaces(user_mapping)

        # Track destinations for dynamic validation (dest -> src mapping)
        self._dest_namespaces = {}

        for src_name, target_name in user_mapping.items():
            # Handle new format where target_name can be a dict
            if isinstance(target_name, dict):
                dest_name = target_name.get('rename', src_name)
            else:
                dest_name = target_name
            self._add_collection(src_name, dest_name)

    def _add_collection(self, src_name, dest_name=None):
        """Add the collection name and the corresponding command namespace."""
        if dest_name is None:
            dest_name = src_name
        self._add_namespace(Namespace(
            dest_name=dest_name, source_name=src_name))

    def _add_namespace(self, mapped_namespace):
        """Add an included and possibly renamed Namespace."""
        src_name = mapped_namespace.source_name

        if '*' in src_name:
            # This is a wildcard pattern
            self._add_regex_namespace(mapped_namespace)
        else:
            # This is a plain namespace
            self._add_plain_namespace(mapped_namespace)

    def _add_regex_namespace(self, mapped_namespace):
        """Add an included and possibly renamed wildcard Namespace."""
        src_name = mapped_namespace.source_name
        dest_name = mapped_namespace.dest_name

        # Create regex for source pattern
        src_regex = namespace_to_regex(src_name)

        # Store the mapping
        self._regex_map.append((src_regex, src_name, dest_name))

        # Extract database part for map_db
        if '.' in src_name:
            src_db = src_name.split('.', 1)[0]
            if '*' not in src_db:
                self._plain_db.setdefault(src_db, set()).add(src_db)

    def _add_plain_namespace(self, mapped_namespace):
        """Add an included and possibly renamed non-wildcard Namespace."""
        src_name = mapped_namespace.source_name
        target_name = mapped_namespace.dest_name

        self._plain[src_name] = mapped_namespace
        self._reverse_plain[target_name] = src_name

        if '.' in src_name:
            src_db = src_name.split('.', 1)[0]
            self._plain_db.setdefault(src_db, set()).add(src_db)

        if '.' in target_name:
            target_db = target_name.split('.', 1)[0]
            self._plain_db.setdefault(src_db, set()).add(target_db)

    def lookup(self, plain_src_ns):
        """Given a plain source namespace, return the corresponding Namespace
        object, or None if it is not included.
        """
        # If default pass-through, return identity mapping
        if self._default_pass_through:
            return Namespace(dest_name=plain_src_ns, source_name=plain_src_ns)

        # Check if excluded
        if plain_src_ns in self._ex_namespace_set:
            return None

        # Check plain mappings first
        if plain_src_ns in self._plain:
            return self._plain[plain_src_ns]

        # Check regex mappings
        for src_regex, src_pattern, dest_pattern in self._regex_map:
            matched_dest = match_replace_regex(src_regex, plain_src_ns, dest_pattern)
            if matched_dest is not None:
                return Namespace(dest_name=matched_dest, source_name=plain_src_ns)

        return None

    def map_namespace(self, plain_src_ns):
        """Given a plain source namespace, return the corresponding plain
        target namespace, or None if it is not included.
        """
        # Check if excluded
        if plain_src_ns in self._ex_namespace_set:
            return None

        mapped = self.lookup(plain_src_ns)
        if mapped:
            dest_name = mapped.dest_name

            # Dynamic validation: check if this destination conflicts with existing ones
            if not self._default_pass_through:
                # Check if we've already seen this destination from a different source
                for cached_dest, cached_src in self._dest_namespaces.items():
                    if cached_dest == dest_name and cached_src != plain_src_ns:
                        raise errors.InvalidConfiguration(
                            f"Multiple source namespaces map to the same destination: "
                            f"{cached_src} and {plain_src_ns} both map to {dest_name}")

            self._dest_namespaces[dest_name] = plain_src_ns
            return dest_name
        return None

    def unmap_namespace(self, plain_target_ns):
        """Given a plain target namespace, return the corresponding source
        namespace.
        """
        # If default pass-through, return identity mapping
        if self._default_pass_through:
            return plain_target_ns

        # Check plain reverse mappings first
        if plain_target_ns in self._reverse_plain:
            return self._reverse_plain[plain_target_ns]

        # Check regex mappings
        for src_regex, src_pattern, dest_pattern in self._regex_map:
            # Try to reverse the mapping
            # Create regex from dest_pattern
            dest_regex = namespace_to_regex(dest_pattern)
            # Check if target matches destination pattern
            matched_src = match_replace_regex(dest_regex, plain_target_ns, src_pattern)
            if matched_src is not None:
                return matched_src

        # If we have explicit mappings and this namespace is not found, return None
        # This means the namespace is not included
        if self._plain or self._regex_map:
            # Check if this would be a valid source namespace if mapped
            test_mapping = self.lookup(plain_target_ns)
            if test_mapping and test_mapping.dest_name == plain_target_ns:
                return plain_target_ns
            return None

        # No mappings defined, return namespace as-is
        return plain_target_ns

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
        # If default pass-through, return the database as-is
        if self._default_pass_through:
            return [plain_src_db]

        # Collect all target databases
        target_dbs = set()

        # Check plain mappings where source db matches
        for src_ns, mapped_ns in self._plain.items():
            if '.' in src_ns:
                src_db = src_ns.split('.', 1)[0]
                if src_db == plain_src_db:
                    dest_db = mapped_ns.dest_name.split('.', 1)[0]
                    target_dbs.add(dest_db)

        # Check regex mappings for patterns that match this database
        for src_regex, src_pattern, dest_pattern in self._regex_map:
            # Check if pattern is for this database
            if '.' in src_pattern:
                src_db_pattern = src_pattern.split('.', 1)[0]
                if '*' in src_db_pattern:
                    # Database has wildcard, check if it matches
                    db_regex = namespace_to_regex(src_db_pattern)
                    if db_regex.match(plain_src_db):
                        # Extract destination database
                        dest_db = dest_pattern.split('.', 1)[0]
                        # Replace wildcards
                        dest_db = match_replace_regex(db_regex, plain_src_db, dest_db)
                        if dest_db:
                            target_dbs.add(dest_db)
                elif src_db_pattern == plain_src_db:
                    # Exact database match
                    dest_db = dest_pattern.split('.', 1)[0]
                    target_dbs.add(dest_db)

        return list(target_dbs)


def _wildcards_overlap_helper(chars1, chars2, i1, i2):
    """Helper function for wildcards_overlap using recursion."""
    # Base cases
    if i1 == len(chars1) and i2 == len(chars2):
        return True
    if i1 == len(chars1):
        # Check if remaining chars2 are all wildcards
        return all(c == '*' for c in chars2[i2:])
    if i2 == len(chars2):
        # Check if remaining chars1 are all wildcards
        return all(c == '*' for c in chars1[i1:])

    # If both are wildcards, they can match
    if chars1[i1] == '*' and chars2[i2] == '*':
        # Try multiple possibilities
        for skip1 in range(len(chars1) - i1):
            for skip2 in range(len(chars2) - i2):
                if _wildcards_overlap_helper(chars1, chars2, i1 + 1, i2 + skip2):
                    return True
                if _wildcards_overlap_helper(chars1, chars2, i1 + skip1, i2 + 1):
                    return True
        return False

    # If first has wildcard
    if chars1[i1] == '*':
        # Wildcard can match 0 or more characters
        for skip in range(len(chars2) - i2 + 1):
            if _wildcards_overlap_helper(chars1, chars2, i1 + 1, i2 + skip):
                return True
        return False

    # If second has wildcard
    if chars2[i2] == '*':
        # Wildcard can match 0 or more characters
        for skip in range(len(chars1) - i1 + 1):
            if _wildcards_overlap_helper(chars1, chars2, i1 + skip, i2 + 1):
                return True
        return False

    # Neither is wildcard, they must match exactly
    if chars1[i1] == chars2[i2]:
        return _wildcards_overlap_helper(chars1, chars2, i1 + 1, i2 + 1)
    else:
        return False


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
    """Return true if two wildcard patterns can match the same string.

    This uses a recursive algorithm to check if any string could match
    both wildcard patterns.
    """
    # Convert to lists for easier manipulation
    chars1 = list(name1)
    chars2 = list(name2)

    # Use dynamic programming approach
    return _wildcards_overlap_helper(chars1, chars2, 0, 0)


def validate_target_namespaces(user_mapping):
    """Validate that no target namespaces overlap exactly with each other.

    Also warns when wildcard namespaces have a chance of overlapping.
    """
    # Convert all mappings to a standard format
    mappings = {}
    for src, dest in user_mapping.items():
        if isinstance(dest, dict):
            dest_ns = dest.get('rename', src)
        else:
            dest_ns = dest
        mappings[src] = dest_ns

    # Check for exact duplicates in destination namespaces
    dest_to_src = {}
    for src, dest in mappings.items():
        if '*' not in dest:
            # Plain destination namespace
            if dest in dest_to_src:
                raise errors.InvalidConfiguration(
                    "Multiple source namespaces map to the same destination: "
                    f"{dest_to_src[dest]} and {src} both map to {dest}")
            dest_to_src[dest] = src

    # Check for wildcard overlaps
    wildcard_mappings = [(src, dest) for src, dest in mappings.items() if '*' in src or '*' in dest]

    for i, (src1, dest1) in enumerate(wildcard_mappings):
        for src2, dest2 in wildcard_mappings[i+1:]:
            # Check if destinations could overlap
            if wildcards_overlap(dest1, dest2):
                # Check if sources could also overlap (which would cause conflicts)
                if not wildcards_overlap(src1, src2):
                    # Different sources mapping to overlapping destinations
                    raise errors.InvalidConfiguration(
                        f"Multiple source namespaces could map to overlapping destinations: "
                        f"{src1} => {dest1} and {src2} => {dest2}")

    # Check for invalid wildcard movements
    for src, dest in mappings.items():
        if '*' not in src and '*' not in dest:
            continue

        # Count wildcards in database and collection parts
        src_parts = src.split('.', 1)
        dest_parts = dest.split('.', 1)

        if len(src_parts) == 2 and len(dest_parts) == 2:
            src_db, src_col = src_parts
            dest_db, dest_col = dest_parts

            # Check if wildcard moved from db to collection
            if '*' in src_db and '*' not in dest_db and '*' in dest_col:
                raise errors.InvalidConfiguration(
                    f"Cannot move wildcard from database to collection: {src} => {dest}")

            # Check if wildcard moved from collection to db
            if '*' in src_col and '*' not in dest_col and '*' in dest_db:
                raise errors.InvalidConfiguration(
                    f"Cannot move wildcard from collection to database: {src} => {dest}")


def match_replace_regex(regex, src_namespace, dest_namespace):
    """Return the new mapped namespace if the src_namespace matches the
    regex.

    Args:
        regex: Compiled regex pattern with capture groups
        src_namespace: Source namespace to match against
        dest_namespace: Destination pattern with wildcards to replace

    Returns:
        The destination namespace with wildcards replaced by captured groups,
        or None if no match
    """
    match = regex.match(src_namespace)
    if not match:
        return None

    # Get the captured groups
    groups = match.groups()

    # Replace wildcards in dest_namespace with captured groups
    result = dest_namespace
    for i, group in enumerate(groups):
        # Replace the first * with the captured group
        result = result.replace('*', group, 1)

    return result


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
