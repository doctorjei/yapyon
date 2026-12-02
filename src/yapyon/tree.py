"""yapyon trees: a document read but not resolved — SPEC §15.

`parse(text)` and `parse_file(path)` return a `Tree`: the document as
written, holes unresolved and slots unfilled, every value keeping its
lexeme and its place. A consumer walks it with **handles**, combines trees
with `merge`, fills slots with `fill`, drops values with `remove`, and
then calls `resolve()` once.

A handle is a **location**, not an object: it holds its tree and the path
to its value, and reads that path each time it is used. So it is live —
it sees every later edit — and a handle kept after replacing a value
still names the place, which is how a consumer replaces it again. One whose
path no longer exists raises `KeyError` or `IndexError`, as a dict or list
would.

The parser's nodes stay private: nothing here hands one out. That is the
point of the module (operator, 2026-10-23: making the AST the interface
"makes me shudder") — the parser may change its node classes freely, and
consumers never notice.

Every edit takes its own copy of what it is given (§15.3's linearity): one
tree may fill or be merged into many places, and each keeps its own.
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field

from ._digits import REFUSE_DIGITS
from ._keys import key_error, name_key
from .assembly import (FillCheck, MergedMapping, cancellable, merge_nodes,
                       project, replace_selected_slot, selected_slot)
from .environment import STANDARD_ENV, environment
from .lexer import AkanError, Lexer, Yakamashiwa, fold_name
from .parser import (Comprehension, Copy, Expression, Mapping, Merge, MultiMap, Node,
                     Pair, Parser, Scalar, Sequence, Slot, YString, children)
from .resolver import REFUSE_DEPTH, REFUSE_SIZE, resolve

__all__ = ["Tree", "Handle", "Key", "parse", "parse_file", "merge"]


@dataclass(frozen=True)
class Key:
    """An unresolved key's location, returned by Tree.keys/items.

    Use it to index the same mapping without evaluating the key. Its lexeme
    is display information, not key equality. It never exposes an AST node.
    """

    identity: int
    lexeme: str = field(compare=False)

    def __repr__(self):
        return f"<key {self.lexeme}>"


@dataclass(frozen=True)
class _Operand:
    index: int

    def __str__(self):
        return f"<contribution {self.index + 1}>"


@dataclass(frozen=True)
class _Entry:
    index: int

    def __str__(self):
        return f"<entry {self.index + 1}>"


def _keys_pairs(node):
    if isinstance(node, Expression):
        raise TypeError("an expression has no generated keys before resolution")
    return node.walk_pairs() if isinstance(node, MergedMapping) else node.pairs


def _key(pair):
    return Key(pair.identity, pair.lexeme) if isinstance(pair.key, YString) else pair.key


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #
def parse(text: str, *, source: str | None = None,
          max_digits: int = REFUSE_DIGITS) -> "Tree":
    """Read a document without resolving it (SPEC §15.7).

    The text must be well-formed (GRAMMAR); nothing is looked up, filled,
    or checked against the environment until `Tree.resolve`. `source`
    names the document in every diagnostic about a value from it, wherever
    that value is merged or filled to."""
    lexer = Lexer(text, source=source, max_digits=max_digits)
    parser = Parser(lexer.tokenize(), lexer.warnings, source=source)
    return Tree(parser.parse(), source=source, warnings=parser.warnings)


def parse_file(path, *, source: str | None = None,
               max_digits: int = REFUSE_DIGITS) -> "Tree":
    """`parse` on a file's text (UTF-8); the file's path is the source
    unless `source` says otherwise."""
    with open(path, encoding="utf-8") as fp:
        text = fp.read()
    return parse(text, source=str(path) if source is None else source,
                 max_digits=max_digits)


def merge(*layers) -> "Tree":
    """A new tree: the first layer, with each later one merged over it
    (SPEC §15.2). Layers are trees or handles; none is changed."""
    if not layers:
        raise TypeError("merge needs at least one tree")
    out = Tree(_own(layers[0]))
    out.merge(*layers[1:])
    return out


# --------------------------------------------------------------------------- #
# The tree
# --------------------------------------------------------------------------- #
class Tree:
    """A document, read but not resolved. Index it like its top value:
    `tree["agent"]["persona"]` is a handle."""

    def __init__(self, root: Node, *, source: str | None = None,
                 warnings: list | None = None):
        self._root = root
        self.source = source
        self.warnings = list(warnings or [])   # shirans found while reading

    def __repr__(self):
        name = f" {self.source!r}" if self.source else ""
        return f"<yapyon.Tree{name}>"

    # -- walking (delegated to the top value) --------------------------------
    @property
    def root(self) -> "Handle":
        return Handle(self, ())

    def __getitem__(self, key) -> "Handle":
        return self.root[key]

    def __contains__(self, key) -> bool:
        return key in self.root

    def __iter__(self):
        return iter(self.root)

    def __len__(self) -> int:
        return len(self.root)

    def keys(self):
        return self.root.keys()

    def items(self):
        return self.root.items()

    def at(self, *path) -> "Handle":
        """The handle at `path` — keys and list indices — from the top."""
        handle = self.root
        for step in path:
            handle = handle[step]
        return handle

    def slots(self, label: str | tuple[str, ...] | None = None) -> list["Handle"]:
        """All retained slots, optionally matching a complete label (§15.6).

        Labels are dotted text or tuples of names; empty text/tuple selects
        abstract slots. Repeated labels return every match in document order.
        Scope discovery with a subtree handle's slots() method. Slots inside
        another unfilled slot's overrides belong to its fill and stay hidden.
        """
        return self.root.slots(label)

    # -- editing -------------------------------------------------------------
    def merge(self, *layers, at=()) -> None:
        """Merge each layer over the value at `at` (the top by default), in
        order — later wins (SPEC §15.2). Where `at`'s last key is absent
        from its mapping, the first layer is placed there. Layers are trees
        or handles; they are copied, never changed.

        A key with a possibly canceling contribution (§5.7) keeps its
        contribution boundaries: the layer is added as a new contribution,
        as an authored overlay would be, because combining the key's
        contributions into one value first would let a cancellation remove
        the whole field instead of only its own assignment."""
        path = tuple(at)
        for layer in layers:
            node = _own(layer)
            if path and not self._has(path):
                parent = self._node(path[:-1])
                if not isinstance(parent, Mapping) or isinstance(path[-1], int):
                    self._node(path)          # raises the natural KeyError
                self._place(path, node)
            elif self._guarded_key(path):
                self._merge_over_contributions(path, node)
            else:
                self._replace(path, merge_nodes(self._node(path, raw=True), node))

    def _guarded_key(self, path: tuple) -> bool:
        """Whether `path`'s last key has a possibly canceling contribution."""
        if not path or not isinstance(path[-1], str):
            return False
        parent = self._node(path[:-1])
        if not isinstance(parent, Mapping):
            return False
        step = path[-1]
        sources = (list(parent.key_layers())
                   if isinstance(parent, MergedMapping) and parent.layers
                   else [parent])
        return any(pair.key == step and cancellable(pair.value)
                   for layer in sources for pair in layer.pairs)

    def _merge_over_contributions(self, path: tuple, node: Node) -> None:
        """Merge `node` at `path` as a new document layer, so existing
        contributions keep their §5.7 boundaries like an authored overlay."""
        wrapped = node
        for depth in range(len(path) - 1, -1, -1):
            wrapped = Mapping(node.line, node.col,
                              [self._contributed_pair(path[:depth],
                                                      path[depth], wrapped)])
            wrapped.source = node.source
        self._replace((), merge_nodes(self._root, wrapped))

    def _contributed_pair(self, parent_path: tuple, step, value: Node) -> Pair:
        """A pair for a new contribution, spelled like the field it joins."""
        try:
            existing = _pair(self._node(parent_path), step, parent_path)
        except KeyError:
            existing = None
        named = name_key(step)
        key = fold_name(step) if named else step
        lexeme = (existing.lexeme if existing is not None
                  else step if named else "")
        pair = Pair(value.line, value.col, key, value, lexeme, named=named)
        pair.source = value.source
        return pair

    def to_source(self) -> str:
        """Write unfinished yapyon without resolving or changing this tree.

        Structurally redundant merges collapse; expressions and necessary
        contribution boundaries, replacement intent, and slot programs stay
        deferred. No expression or collection duplicate comparison runs.
        Output may have a lower syntactic tier or resource cost. A completed
        fill's undecided historical abstract-slot obligation remains akan
        (§15.8). Layout/comments and original diagnostic positions do not
        survive reloading; retained literal and expression spellings do.
        """
        from ._source import to_source
        return to_source(self._root, source=self.source)

    def resolve(self, *, env_allow=STANDARD_ENV, env=os.environ, warn=None,
                max_depth: int = REFUSE_DEPTH, max_size: int = REFUSE_SIZE,
                max_digits: int = REFUSE_DIGITS, contract=None,
                provide=None):
        """Resolve once, to plain Python — as `yapyon.loads` does, with the
        same arguments. Holes bind where their values now sit (SPEC §15.6);
        a slot still unfilled is akan. The tree itself is not changed, so
        it may be resolved again, or edited and resolved again."""
        from .loader import build
        done = self._resolve_node(env_allow=env_allow, env=env, warn=warn,
                                  max_depth=max_depth, max_size=max_size,
                                  max_digits=max_digits, contract=contract,
                                  provide=provide)
        return build(done, self.source)

    def _resolve_node(self, *, env_allow=STANDARD_ENV, env=os.environ, warn=None,
                      max_depth=REFUSE_DEPTH, max_size=REFUSE_SIZE,
                      max_digits=REFUSE_DIGITS, contract=None, provide=None):
        from .loader import _functions
        if warn is not None:
            for message in self.warnings:
                warn(message)
        root = copy.deepcopy(self._root)
        return resolve(root, warn=warn, max_depth=max_depth, max_size=max_size,
                       max_digits=max_digits,
                       functions=_functions(contract, provide),
                       environment=environment(env, env_allow), source=self.source)

    def to_yamlplus(self, *, env_allow=STANDARD_ENV, env=os.environ, warn=None,
                    info=None, max_depth=REFUSE_DEPTH, max_size=REFUSE_SIZE,
                    max_digits=REFUSE_DIGITS, contract=None, provide=None):
        """Resolve a private copy and emit a validated profile document (§14.9).

        This is resolved-data output, not non-evaluating unfinished-source saving.
        """
        from .yamlplus import _callback_option, _from_node
        _callback_option(warn, "warn")
        _callback_option(info, "info")
        done = self._resolve_node(env_allow=env_allow, env=env, warn=warn,
                                  max_depth=max_depth, max_size=max_size,
                                  max_digits=max_digits, contract=contract,
                                  provide=provide)
        return _from_node(done, warn=warn, info=info,
                          max_digits=max_digits, max_size=max_size)

    # -- paths ---------------------------------------------------------------
    def _node(self, path: tuple, *, raw=False) -> Node:
        node = self._root
        for i, step in enumerate(path):
            node = _child(node, step, path[:i])
        return node if raw else project(node, collections=True)

    def _editable(self, path):
        stored = self._node(path, raw=True)
        view = project(stored, collections=True)
        if isinstance(stored, Expression) and isinstance(view, (Sequence, MultiMap)):
            self._replace(path, copy.deepcopy(view))
            return self._node(path)
        return view

    def _has(self, path: tuple) -> bool:
        try:
            self._node(path)
        except (KeyError, IndexError):
            return False
        return True

    def _replace(self, path: tuple, new: Node) -> None:
        if not path:
            self._root = new
            return
        step = path[-1]
        if isinstance(step, _Operand):
            parent = self._node(path[:-1], raw=True)
            parent.args[step.index] = new
            parent.__dict__.pop("_projection", None)
            return
        parent = self._editable(path[:-1])
        if isinstance(parent, Mapping):
            pair = _pair(parent, step, path[:-1])
            if isinstance(parent, MergedMapping) and parent.layers:
                parent.edit_pair(pair, new)
            else:
                pair.value = new
                parent.reindex()
        elif isinstance(parent, Sequence):
            parent.items[_index(parent, step, path[:-1])] = new
        else:
            raise Yakamashiwa("a path step through a value with no children")

    def _place(self, path: tuple, new: Node) -> None:
        text = path[-1]
        why = key_error(text)
        if why:
            raise ValueError(why)
        named = name_key(text)
        key = fold_name(text) if named else text
        pair = Pair(new.line, new.col, key, new, text if named else "", named=named)
        pair.source = new.source
        layer = Mapping(new.line, new.col, [pair])
        layer.source = new.source
        self._replace(path[:-1], merge_nodes(self._node(path[:-1], raw=True), layer))

    def _remove(self, path: tuple) -> None:
        if not path:
            raise ValueError("the top of a tree cannot be removed")
        parent = self._editable(path[:-1])
        step = path[-1]
        if isinstance(parent, Mapping):
            pair = _pair(parent, step, path[:-1])
            if isinstance(parent, MergedMapping) and parent.layers:
                parent.edit_pair(pair, remove=True)
            else:
                parent.pairs.remove(pair)
                parent.reindex()
        elif isinstance(parent, Sequence):
            del parent.items[_index(parent, step, path[:-1])]
        else:
            raise Yakamashiwa("a path step through a value with no children")


# --------------------------------------------------------------------------- #
# Handles
# --------------------------------------------------------------------------- #
_KIND = {Mapping: "mapping", Sequence: "sequence", MultiMap: "multimap",
         Slot: "slot", Scalar: "scalar", Copy: "copy", YString: "ystring",
         Comprehension: "comprehension", Expression: "expression"}


class Handle:
    """A place in a tree: its path from the top, read each time it is used.

    `kind` is one of mapping, sequence, multimap, slot, scalar, ystring,
    or copy. Scalars have a `type` (str, bytes, int, float, bool, none) and
    a `value`; y-strings a `type` (str, bytes, template). Every value but
    a container has a `lexeme`, its spelling as written; a slot has a
    `label` and its `overrides`. `where` is (source, line, column)."""

    __slots__ = ("tree", "path")

    def __init__(self, tree: Tree, path: tuple):
        self.tree, self.path = tree, path

    def __repr__(self):
        return f"<yapyon.Handle {self.kind} at {self._show()}>"

    def _show(self) -> str:
        return _show(self.path) or "the top"

    @property
    def _node(self) -> Node:
        return self.tree._node(self.path)

    # -- reading -------------------------------------------------------------
    @property
    def kind(self) -> str:
        node = self._node
        if selected_slot(node) is not None:
            return "slot"
        for cls in type(node).__mro__:
            if cls in _KIND:
                return _KIND[cls]
        raise Yakamashiwa(f"a tree holds a {type(node).__name__}")

    @property
    def key(self):
        """The last step of the path: a key, an index, or None at the top."""
        return self.path[-1] if self.path else None

    @property
    def type(self) -> str:
        node = self._node
        if isinstance(node, (Scalar, YString)):
            return node.type
        raise TypeError(f"a {self.kind} has no scalar type")

    @property
    def value(self):
        node = self._node
        if isinstance(node, Scalar):
            return node.value
        raise TypeError(f"{self._show()} is a {self.kind}, which has no "
                        f"value until the tree is resolved"
                        if isinstance(node, (YString, Slot)) else
                        f"{self._show()} is a {self.kind}; walk it, or "
                        f"resolve the tree")

    @property
    def lexeme(self) -> str | None:
        node = self._node
        if isinstance(node, (Scalar, YString, Slot)):
            return node.lexeme
        return None

    @property
    def where(self) -> tuple:
        node = self._node
        return (node.source, node.line, node.col)

    @property
    def label(self) -> tuple:
        node = self._slot("label")
        return node.label

    @property
    def abstract(self) -> bool:
        return self._slot("abstract").abstract

    @property
    def overrides(self) -> "Tree":
        """A copied, premerged inspection view, not a replay of the complete
        sequential override program. Editing it changes nothing here."""
        node = self._slot("overrides")
        merged = Mapping(node.line, node.col, [])
        for layer in node.layers:
            merged = merge_nodes(merged, copy.deepcopy(layer))
        return Tree(merged, source=node.source)

    def __getitem__(self, step) -> "Handle":
        node = self._node
        _child(node, step, self.path)            # raises if absent
        return Handle(self.tree, self.path + (step,))

    def __contains__(self, key) -> bool:
        node = self._node
        if isinstance(node, Expression) or not isinstance(node, Mapping):
            return False
        try:
            _pair(node, key, self.path)
        except KeyError:
            return False
        return True

    def __len__(self) -> int:
        node = self._node
        if isinstance(node, Mapping):
            return len(_keys_pairs(node))
        if isinstance(node, Sequence):
            return len(node.items)
        if isinstance(node, MultiMap):
            return len(node.entries)
        raise TypeError(f"a {self.kind} has no length")

    def __iter__(self):
        """A mapping's keys, or a sequence's items as handles."""
        node = self._node
        if isinstance(node, Mapping):
            return iter([_key(pair) for pair in _keys_pairs(node)])
        if isinstance(node, Sequence):
            return iter([self[i] for i in range(len(node.items))])
        raise TypeError(f"a {self.kind} cannot be iterated; "
                        f"{'resolve the tree' if self.kind == 'multimap' else 'it holds no values'}")

    def keys(self) -> list:
        node = self._node
        if not isinstance(node, Mapping):
            raise TypeError(f"a {self.kind} has no keys")
        return [_key(pair) for pair in _keys_pairs(node)]

    def items(self) -> list:
        return [(key, self[key]) for key in self.keys()]

    def slots(self, label: str | tuple[str, ...] | None = None) -> list["Handle"]:
        """Retained slots within this place; filtering matches complete labels.

        As with Tree.slots(), an unfilled slot hides its nested overrides,
        whether or not its own label matches the filter.
        """
        if label is not None:
            if isinstance(label, str):
                label = tuple(label.split('.')) if label else ()
            if not isinstance(label, tuple) or not all(isinstance(part, str) for part in label):
                raise TypeError("slot label must be dotted text or a tuple of names")
            label = tuple(fold_name(part) for part in label)
        found = []
        pending = [(self.tree._node(self.path, raw=True), self.path)]
        while pending:
            node, path = pending.pop()
            slot = selected_slot(node)
            if slot is not None:
                if label is None or slot.label == label:
                    found.append(Handle(self.tree, path))
                continue
            pending.extend((child, path + (step,)) for step, child in reversed(_steps(node)))
        return found

    def key_lexeme(self) -> str | None:
        """The key this value sits under, as written."""
        if not self.path or isinstance(self.path[-1], int):
            return None
        parent = self.tree._node(self.path[:-1])
        return _pair(parent, self.path[-1], self.path[:-1]).lexeme

    # -- editing -------------------------------------------------------------
    def merge(self, *layers) -> None:
        """Merge each layer over this value, in order (SPEC §15.2)."""
        self.tree.merge(*layers, at=self.path)

    def replace(self, value) -> None:
        """Put a copy of `value` (a tree or handle) here, whole."""
        self.tree._replace(self.path, _own(value))

    def remove(self) -> None:
        """Take this value, and its key, out of the tree."""
        self.tree._remove(self.path)

    def fill(self, filler) -> None:
        """Fill this slot (SPEC §15.3).

        A **tree** is what the label's first name stands for: the rest of
        the label is followed inside it (§15.4) — `agent<base.agent>`
        filled with base's tree takes its `agent`. A **handle** is used as
        it is. Either way a copy is taken; the slot's overrides are merged
        over it; and if what the label reaches is itself a slot, that slot
        takes this one's place, with this one's overrides over its own."""
        original = self.tree._node(self.path, raw=True)
        slot = self._slot("fill")
        node = self._reach(slot, filler)
        if isinstance(node, Slot):
            moved = Slot(node.line, node.col, node.label,
                         node.layers + slot.layers, node.lexeme, node.key)
            moved.source = node.source
            self.tree._replace(self.path, replace_selected_slot(original, moved))
            return
        layers = copy.deepcopy(slot.layers)
        checks = self._oblige(node, layers, slot)
        for layer in layers:
            node = merge_nodes(node, layer)
        if checks:
            node.fill_checks += tuple(checks)
        self.tree._replace(self.path, replace_selected_slot(original, node))

    # -- filling, in detail --------------------------------------------------
    def _slot(self, what: str) -> Slot:
        node = selected_slot(self._node)
        if node is None:
            raise TypeError(f"{self._show()} is a {self.kind}, not a slot; "
                            f"only a slot has a {what}"
                            if what != "fill" else
                            f"{self._show()} is a {self.kind}, not a slot; "
                            f"use replace or merge")
        return node

    def _reach(self, slot: Slot, filler) -> Node:
        """The copy a fill takes: the filler, followed along the label's
        path if it is a whole tree (SPEC §15.4)."""
        if isinstance(filler, Handle):
            if filler.tree is self.tree and \
                    self.path[:len(filler.path)] == filler.path:
                raise AkanError(f"{_label(slot)}: a slot cannot be filled "
                                f"with a value that contains it (SPEC §15.3)",
                                slot.line, slot.col, slot.source)
            return copy.deepcopy(filler.tree._node(filler.path, raw=True))
        if not isinstance(filler, Tree):
            raise TypeError("fill takes a yapyon Tree or Handle")
        if filler is self.tree:
            raise AkanError(f"{_label(slot)}: a slot cannot be filled with "
                            f"the tree that holds it (SPEC §15.3)",
                            slot.line, slot.col, slot.source)
        node = filler._root
        steps = slot.label[1:]
        for i, step in enumerate(steps):
            node = project(node)
            if selected_slot(node) is not None:
                raise AkanError(
                    f"{_label(slot)}: {'.'.join(slot.label[:i + 1])} is a "
                    f"slot not yet filled, and the label goes through it; "
                    f"fill that one first (SPEC §15.4)",
                    slot.line, slot.col, slot.source)
            pair = node.key_pair(step, named=True) if isinstance(node, Mapping) else None
            if pair is None:
                raise AkanError(
                    f"{_label(slot)}: what {slot.label[0]!r} stands for has "
                    f"no {'.'.join(slot.label[1:i + 2])!r} (SPEC §15.4)",
                    slot.line, slot.col, slot.source)
            node = pair.value
        return copy.deepcopy(node)

    def _oblige(self, filler: Node, layers: list, slot: Slot) -> list:
        """SPEC §15.5: defer only the comparison of keys not yet known."""
        checks = []
        for path, abstract in _abstracts(filler):
            node, steps = filler, []
            for step in path:
                if isinstance(node, Mapping):
                    pair = _pair(node, step, ())
                    steps.append(pair)
                    node = pair.value
                else:
                    steps.append(step.index if isinstance(step, _Entry) else step)
                    node = _child(node, step, ())
            check = FillCheck(steps, layers, slot)
            try:
                done = check.check()
            except AkanError:
                where = ".".join(str(step) for step in path)
                raise AkanError(
                    f"{_label(slot)}: what fills this slot has the abstract "
                    f"slot {where}<> (at {_at(abstract)}), and these "
                    f"overrides give it no value — name what fills it "
                    f"({path[-1]}<label>: {{}}), pass it on ({path[-1]}<>: "
                    f"{{}}), or replace it (SPEC §15.5)",
                    slot.line, slot.col, slot.source) from None
            if not done:
                checks.append(check)
        return checks


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _own(value) -> Node:
    if isinstance(value, Tree):
        return copy.deepcopy(value._root)
    if isinstance(value, Handle):
        return copy.deepcopy(value.tree._node(value.path, raw=True))
    raise TypeError("expected a yapyon Tree or Handle")


def _steps(node: Node):
    """Locations in a proven view, or retained operands with no effective indices."""
    view = project(node)
    if isinstance(view, Expression) and view is not node:
        index = 1 if isinstance(node, Merge) else 0
        return [(_Operand(index), node.args[index])]
    node = view
    if isinstance(node, Expression):
        return [(_Operand(index), child) for index, child in enumerate(node.args)
                if isinstance(child, Node)]
    if isinstance(node, Mapping):
        return [(_key(pair), pair.value) for pair in _keys_pairs(node)]
    if isinstance(node, Sequence):
        return list(enumerate(node.items))
    if isinstance(node, MultiMap):
        return [(_Entry(index), pair.value) for index, pair in enumerate(node.entries)]
    return []


def _child(node: Node, step, where: tuple) -> Node:
    if isinstance(step, _Operand) and isinstance(node, Expression):
        return node.args[step.index]
    node = project(node, collections=True)
    if isinstance(step, _Entry) and isinstance(node, MultiMap):
        return node.entries[step.index].value
    if not isinstance(node, Expression) and isinstance(node, Mapping) and isinstance(step, (str, Key)):
        return _pair(node, step, where).value
    if isinstance(node, Sequence) and isinstance(step, int) \
            and not isinstance(step, bool):
        return node.items[_index(node, step, where)]
    kind = next((_KIND[c] for c in type(node).__mro__ if c in _KIND), "value")
    raise KeyError(f"{_show(where) or 'the top'} is a {kind}; "
                   f"{step!r} names nothing in it")


def _pair(mapping: Mapping, key: str, where: tuple) -> Pair:
    if isinstance(key, Key):
        pair = next((p for p in _keys_pairs(mapping) if p.identity == key.identity), None)
    elif isinstance(key, str):
        pair = mapping.key_pair(key)
    else:
        pair = None
    if pair is not None:
        return pair
    raise KeyError(f"{_show(where + (key,))} is not in the tree")


def _index(seq: Sequence, index: int, where: tuple) -> int:
    if not -len(seq.items) <= index < len(seq.items):
        raise IndexError(f"{_show(where + (index,))} is past the end "
                         f"({len(seq.items)} items)")
    return index % len(seq.items)


def _show(path: tuple) -> str:
    out = ""
    for step in path:
        out += f"[{step}]" if isinstance(step, int) else (
            f".{step}" if out else str(step))
    return out


def _label(slot: Slot) -> str:
    return f"{slot.key}{slot.lexeme or '<>'}"


def _at(node: Node) -> str:
    where = f"line {node.line}, col {node.col}"
    return f"{node.source}:{node.line}:{node.col}" if node.source else where


def _abstracts(node: Node, path: tuple = ()):
    """(path, slot) for each abstract slot in a filler, outside any other
    slot's overrides — the ones a fill brings in (SPEC §15.5)."""
    slot = selected_slot(node)
    if slot is not None:
        if slot.abstract:
            yield path, slot
        return
    for step, child in _steps(node):
        yield from _abstracts(child, path + (step,))
