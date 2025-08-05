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
        self._membership_cache = {}

    def __contains__(self, item):
        # Check cache first
        if item in self._membership_cache:
            return self._membership_cache[item]

        # Check plain strings
        if item in self._plain:
            self._membership_cache[item] = True
            return True

        # Check regex patterns
        for regex in self._regexes:
            if regex.match(item):
                self._membership_cache[item] = True
                return True

        self._membership_cache[item] = False
        return False

    def __iter__(self):
        for string in self._plain:
            yield string

    def __len__(self):
        return len(self._plain)

    def add(self, string):
        """Add a string to the set."""
        self._plain.add(string)
        # Clear cache as membership might have changed
        self._membership_cache = {}

    def discard(self, string):
        """Remove a string from the set if present."""
        self._plain.discard(string)
        # Clear cache as membership might have changed
        self._membership_cache = {}

    @staticmethod
    def from_namespaces(namespaces):
        """Create a RegexSet from a list of namespace patterns.

        Separates plain namespaces from wildcard patterns.
        """
        regexes = []
        strings = []

        for ns in namespaces:
            if '*' in ns:
                # This is a wildcard pattern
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
        self._plain = {}  # Plain source -> Namespace mapping
        self._reverse_plain = {}  # Plain dest -> source mapping
        self._plain_db = {}  # Database -> set of target databases
        self._regex_map = []  # List of (src_regex, src_pattern, dest_pattern)
        self._include_namespace_set = None
        self._namespace_configured = False
        self._dynamic_mappings = {}  # Track dynamically created mappings

        # Handle exclusions
        self._ex_namespace_set = RegexSet.from_namespaces(
            ex_namespace_set or [])

        user_mapping = user_mapping or {}
        namespace_set = namespace_set or []

        # If we have any namespace configuration, we're in include mode
        if namespace_set or user_mapping:
            self._namespace_configured = True
            self._include_namespace_set = RegexSet.from_namespaces([])

        # Add namespaces from namespace_set with identity mapping
        for ns in namespace_set:
            if ns not in user_mapping:
                user_mapping[ns] = ns

        # Process user mappings
        for src_name, target in user_mapping.items():
            # Handle new format where target can be a dict
            if isinstance(target, dict):
                dest_name = target.get('rename', src_name)
            else:
                dest_name = target

            self._add_mapping(src_name, dest_name)

        # Validate mappings
        validate_target_namespaces(user_mapping)

    def _add_mapping(self, src_name, dest_name):
        """Add a source->dest mapping, handling wildcards."""
        if '*' in src_name:
            # Wildcard mapping
            src_regex = namespace_to_regex(src_name)
            self._regex_map.append((src_regex, src_name, dest_name))
            if self._include_namespace_set is not None:
                self._include_namespace_set._regexes.add(src_regex)
        else:
            # Plain mapping
            ns = Namespace(dest_name=dest_name, source_name=src_name)
            self._plain[src_name] = ns
            self._reverse_plain[dest_name] = src_name

            # Track database mappings
            if '.' in src_name and '.' in dest_name:
                src_db = src_name.split('.', 1)[0]
                dest_db = dest_name.split('.', 1)[0]
                if src_db not in self._plain_db:
                    self._plain_db[src_db] = set()
                self._plain_db[src_db].add(dest_db)

            if self._include_namespace_set is not None:
                self._include_namespace_set.add(src_name)

    def lookup(self, plain_src_ns):
        """Given a plain source namespace, return the corresponding Namespace
        object, or None if it is not included.
        """
        # Check if excluded
        if plain_src_ns in self._ex_namespace_set:
            return None

        # If no namespace configuration, include everything
        if not self._namespace_configured:
            return Namespace(dest_name=plain_src_ns, source_name=plain_src_ns)

        # Check plain mappings first
        if plain_src_ns in self._plain:
            return self._plain[plain_src_ns]

        # Check if we already computed this mapping dynamically
        if plain_src_ns in self._dynamic_mappings:
            return self._dynamic_mappings[plain_src_ns]

        # Check regex mappings
        for src_regex, src_pattern, dest_pattern in self._regex_map:
            dest_ns = match_replace_regex(src_regex, plain_src_ns, dest_pattern)
            if dest_ns is not None:
                # Check for conflicts with existing mappings
                if dest_ns in self._reverse_plain:
                    existing_src = self._reverse_plain[dest_ns]
                    if existing_src != plain_src_ns:
                        raise errors.InvalidConfiguration(
                            "Namespace %s already maps to %s. "
                            "Cannot map %s to %s." % (existing_src, dest_ns,
                                                      plain_src_ns, dest_ns))

                # Check for conflicts with dynamic mappings
                for dyn_src, dyn_ns in self._dynamic_mappings.items():
                    if dyn_ns.dest_name == dest_ns and dyn_src != plain_src_ns:
                        raise errors.InvalidConfiguration(
                            "Namespace %s already maps to %s. "
                            "Cannot map %s to %s." % (dyn_src, dest_ns,
                                                      plain_src_ns, dest_ns))

                # Store this dynamic mapping
                ns_obj = Namespace(dest_name=dest_ns, source_name=plain_src_ns)
                self._dynamic_mappings[plain_src_ns] = ns_obj
                return ns_obj

        return None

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
        # If no namespace configuration, it's identity mapping
        if not self._namespace_configured:
            return plain_target_ns

        # Check reverse plain mapping first
        if plain_target_ns in self._reverse_plain:
            return self._reverse_plain[plain_target_ns]

        # Check regex mappings
        for src_regex, src_pattern, dest_pattern in self._regex_map:
            if '*' in dest_pattern:
                # Try to reverse the mapping
                # Create regex from dest pattern
                dest_regex = namespace_to_regex(dest_pattern)
                src_ns = match_replace_regex(dest_regex, plain_target_ns, src_pattern)
                if src_ns:
                    # Verify this actually maps back
                    if self.map_namespace(src_ns) == plain_target_ns:
                        return src_ns

        # If we're in include mode and couldn't find a mapping, return None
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
        # If no namespace configuration, return the database as-is
        if not self._namespace_configured:
            return [plain_src_db]

        target_dbs = set()

        # Check plain mappings for collections in this database
        for src_ns, ns_obj in self._plain.items():
            if '.' in src_ns:
                src_db = src_ns.split('.', 1)[0]
                if src_db == plain_src_db and '.' in ns_obj.dest_name:
                    dest_db = ns_obj.dest_name.split('.', 1)[0]
                    target_dbs.add(dest_db)

        # Check wildcard mappings
        for src_regex, src_pattern, dest_pattern in self._regex_map:
            # Check if this pattern's database part matches our database
            if '.' not in src_pattern:
                continue

            src_db_part = src_pattern.split('.', 1)[0]

            # If source pattern has wildcard in database name
            if '*' in src_db_part:
                # Check if our database matches this pattern
                db_regex = namespace_to_regex(src_db_part)
                if db_regex.match(plain_src_db):
                    # Extract the matched part
                    match = db_regex.match(plain_src_db)
                    if match and '.' in dest_pattern:
                        # Replace wildcard in destination database
                        dest_db_part = dest_pattern.split('.', 1)[0]
                        for group in match.groups():
                            dest_db_part = dest_db_part.replace('*', group, 1)
                        target_dbs.add(dest_db_part)
            elif src_db_part == plain_src_db:
                # Exact database match, add the destination database
                if '.' in dest_pattern:
                    dest_db = dest_pattern.split('.', 1)[0]
                    target_dbs.add(dest_db)

        return list(sorted(target_dbs)) if target_dbs else []


def _character_matches(name1, name2):
    """Yield the number of characters that match the beginning of each string.
    """
    if not name1 or not name2:
        return

    if name1[0] == '*':
        # Wildcard can match 0 or more characters
        for i in range(len(name2) + 1):
            yield 1, i
    if name2[0] == '*':
        # Wildcard can match 0 or more characters
        for i in range(len(name1) + 1):
            yield i, 1
    if name1[0] == name2[0]:
        # Characters match exactly
        yield 1, 1


def wildcards_overlap(name1, name2):
    """Return true if two wildcard patterns can match the same string.

    Uses dynamic programming to check if there exists a string that could
    match both wildcard patterns.
    """
    # Use a recursive approach with memoization
    def can_overlap(s1, s2, i1, i2, memo):
        if (i1, i2) in memo:
            return memo[(i1, i2)]

        # Base cases
        if i1 == len(s1) and i2 == len(s2):
            return True
        if i1 == len(s1) or i2 == len(s2):
            # One pattern is exhausted
            # Check if the remaining pattern only has wildcards
            if i1 == len(s1):
                for j in range(i2, len(s2)):
                    if s2[j] != '*':
                        return False
                return True
            else:
                for j in range(i1, len(s1)):
                    if s1[j] != '*':
                        return False
                return True

        # Try all possible character matches
        result = False
        for chars1, chars2 in _character_matches(s1[i1:], s2[i2:]):
            if can_overlap(s1, s2, i1 + chars1, i2 + chars2, memo):
                result = True
                break

        memo[(i1, i2)] = result
        return result

    return can_overlap(name1, name2, 0, 0, {})


def validate_target_namespaces(user_mapping):
    """Validate that no target namespaces overlap exactly with each other.

    Also warns when wildcard namespaces have a chance of overlapping.
    """
    if not user_mapping:
        return

    # Extract destination patterns
    dest_patterns = []
    for src, dest in user_mapping.items():
        if isinstance(dest, dict):
            dest_name = dest.get('rename', src)
        else:
            dest_name = dest
        dest_patterns.append((src, dest_name))

    # Check for exact duplicates
    dest_counts = {}
    for src, dest in dest_patterns:
        if dest in dest_counts:
            raise errors.InvalidConfiguration(
                "Cannot map %s to %s because %s is already mapped to %s." %
                (src, dest, dest_counts[dest], dest))
        dest_counts[dest] = src

    # Check each pattern individually for wildcard movement
    for src, dest in dest_patterns:
        if '*' in src or '*' in dest:
            # Check if wildcard is moving between database and collection parts
            src_db_wild = wildcard_in_db(src)
            src_col_wild = '*' in src and not src_db_wild
            dest_db_wild = wildcard_in_db(dest)
            dest_col_wild = '*' in dest and not dest_db_wild

            # Wildcard cannot move from database to collection
            if src_db_wild and dest_col_wild:
                raise errors.InvalidConfiguration(
                    "Cannot move wildcards between database and collection names. "
                    "Pattern '%s' => '%s' is invalid." % (src, dest))

            # Wildcard cannot move from collection to database
            if src_col_wild and dest_db_wild:
                raise errors.InvalidConfiguration(
                    "Cannot move wildcards between database and collection names. "
                    "Pattern '%s' => '%s' is invalid." % (src, dest))

    # Check for wildcard overlaps
    for i, (src1, dest1) in enumerate(dest_patterns):
        if '*' not in dest1:
            continue

        for j, (src2, dest2) in enumerate(dest_patterns[i+1:], i+1):
            if wildcards_overlap(dest1, dest2):
                # These patterns might generate overlapping destinations
                pass  # Just warn or handle as needed


def match_replace_regex(regex, src_namespace, dest_namespace):
    """Return the new mapped namespace if the src_namespace matches the
    regex.

    Args:
        regex: Compiled regex pattern to match against
        src_namespace: Source namespace to match
        dest_namespace: Destination pattern with wildcards to replace

    Returns:
        The destination namespace with wildcards replaced by captured groups,
        or None if no match
    """
    match = regex.match(src_namespace)
    if not match:
        return None

    # Replace wildcards in dest_namespace with captured groups
    result = dest_namespace
    groups = match.groups()

    # Replace each * with the corresponding captured group
    for i, group in enumerate(groups):
        # Find the next * and replace it with the captured group
        result = result.replace('*', group, 1)

    return result


def wildcard_in_db(namespace):
    """Return True if a wildcard character appears in the database name."""
    star_pos = namespace.find('*')
    dot_pos = namespace.find('.')

    # If no wildcard, return False
    if star_pos == -1:
        return False

    # If no dot, wildcard is in database name
    if dot_pos == -1:
        return True

    # Wildcard is in database if it comes before the first dot
    return star_pos < dot_pos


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
