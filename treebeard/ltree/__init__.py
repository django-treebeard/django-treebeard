"""Postgres Ltree Trees"""

import functools
import itertools
import operator
import string
from collections.abc import Iterable

from django.core import checks, serializers
from django.db import models, transaction
from django.db.models import F, Func, OuterRef, Q, Subquery, Value
from django.db.models.functions import Concat
from django.dispatch import Signal
from django.utils.translation import gettext_noop as _

from treebeard.exceptions import InvalidMoveToDescendant, PathOverflow
from treebeard.models import Node, NodeManager
from treebeard.utils import check_create_args

from .fields import Ltree2Text, PathField, PathValue, Subpath, Text2LTree

subtree_moved_right = Signal()
subtree_moved = Signal()
nodes_deleted = Signal()


class InvalidLabelConstraints(Exception): ...


# The alphabet used for path labels. Labels are compared byte by byte by Postgres, so the
# ordering of this string is the ordering of single character labels.
LABEL_ALPHABET = string.digits + string.ascii_uppercase

# The character appended to labels to shift nodes to the right when there is no label available
# for a new node. It has to be the lowest sorting character of the alphabet, see
# `LT_NodeManager._move_subtree_right`.
MOVE_RIGHT_CHAR = LABEL_ALPHABET[0]


def generate_label(
    skip: set[str],
    before: str | None = None,
    after: str | None = None,
):
    """
    Generate a new label value that will order the label before `before` and after `after`.

    Uses an alphabet of digits and ascii uppercase letters.
    If no `before` constraint is provided, then chooses only from letters: this allows room
    for digits to be used in future if nodes are inserted to the left of this one, without
    having to move large chunks of the tree.

    :raise InvalidLabelConstraints: when no label could be generated within the given constraints.
    """
    char_choices = string.ascii_uppercase if not before and not after else LABEL_ALPHABET

    start = after or char_choices[0]

    if before:
        if after:
            # If before == {after}0 there is no semantic gap in between
            if before <= after or before == f"{after}0":
                raise InvalidLabelConstraints
        elif before <= char_choices[0]:
            # Nothing sorts before the first character of the alphabet
            raise InvalidLabelConstraints

    # Construct sets of characters for each position, appending one at the end if we need to extend the string
    char_lists = [char_choices[idx:] for idx in [char_choices.index(char) for char in start]]
    char_lists.append(char_choices)

    # There is no point testing portions of the strings that are identical
    start_from = 0
    for ch1, ch2 in zip(before or "", after or ""):
        if ch1 != ch2:
            break
        start_from += 1

    for i in range(start_from, len(char_lists)):
        iter = itertools.product(*char_lists[: i + 1])
        for label_parts in iter:
            label = "".join(label_parts)
            if after and label <= after:
                continue
            if label in skip:
                continue
            if before and label >= before:
                break  # No point looking any further
            return label

    # We should never reach here... right?
    raise ValueError("Failed to generate label. Please report this as a bug.")


def generate_path(
    prefix: PathValue | None = None,
    before: str | None = None,
    after: str | None = None,
    skip: Iterable[PathValue] | None = None,
) -> PathValue:
    skip = {path[-1] for path in skip} if skip else set()
    label = generate_label(before=before, after=after, skip=skip)
    return PathValue((prefix or []) + [label])


class LT_NodeQuerySet(models.query.QuerySet):
    """
    Custom queryset for the tree node manager.

    Needed only for the custom delete method.
    """

    def delete(self, *args, **kwargs):
        """
        Custom delete method, will remove all descendant nodes to ensure a
        consistent tree (no orphans)

        :returns: tuple of the number of objects deleted and a dictionary
                  with the number of deletions per object type
        """
        # Construct the minimal list of nodes that need deleting along with their descendants
        paths_to_remove = set()
        pks_to_remove = []
        for node in self.order_by("path").only("path").prefetch_related(None).select_related(None).iterator():
            found = False
            for depth in range(1, len(node.path)):
                path = node.path[0:depth]
                if str(path) in paths_to_remove:
                    # we are already removing an ancestor of this node, so skip it
                    found = True
                    break
            if not found:
                if node.path:
                    paths_to_remove.add(str(node.path))
                else:
                    # Guard against the edge case of a node having been created manually outside of
                    # Treebeard's manager methods, with an empty path. We don't want to clobber the whole tree
                    # by finding all descendants of the empty path prefix
                    pks_to_remove.append(node.pk)

        manager = self.model.objects.tree_manager

        if not (paths_to_remove or pks_to_remove):
            return super(LT_NodeQuerySet, manager.none()).delete(*args, **kwargs)

        query = functools.reduce(
            operator.or_, [Q(path__descendants=path) for path in paths_to_remove] + [Q(pk=pk) for pk in pks_to_remove]
        )
        result = super(LT_NodeQuerySet, manager.filter(query)).delete(*args, **kwargs)
        nodes_deleted.send(sender=self.model.objects.tree_model, paths_to_remove=paths_to_remove, using=self.db)
        return result

    delete.alters_data = True
    delete.queryset_only = True


class LT_NodeManager(NodeManager):
    """Custom manager for nodes in a Materialized Path tree."""

    def get_queryset(self):
        """Sets the custom queryset as the default."""
        return LT_NodeQuerySet(self.model, using=self._db).order_by("path")

    def get_tree(self, parent=None, max_depth: int | None = None):
        """
        :returns:

            A queryset of nodes ordered as DFS, including the parent. If
            no parent is given, the entire tree is returned.

            If max_depth is set then the tree is limited to the specified depth, relative
            to the parent (or the root if no parent is specified).
        """
        filters = {}
        if parent:
            filters["path__descendants"] = parent.path

        if max_depth:
            filters["path__depth__lte"] = max_depth + (parent.get_depth() if parent else 0)

        return self.tree_manager.filter(**filters)

    @transaction.atomic
    @check_create_args
    def add_root(self, create_kwargs=None, *, instance=None):
        """
        Adds a root node to the tree.
        """
        # do we have a root node already?
        last_root = self.get_last_root_node()

        if last_root and last_root.node_order_by:
            # There are root nodes and node_order_by has been set.
            # Delegate sorted insertion to add_sibling.
            # We must pass an instance here to ensure that the right object is created for
            # models with multi-table inheritance.
            return self.add_sibling(last_root, "sorted-sibling", instance=instance or self.model(**create_kwargs))

        newobj = instance or self.model(**create_kwargs)
        newobj.path = generate_path(after=last_root.path[-1] if last_root else None)

        # saving the instance before returning it
        newobj.save(using=self._db)
        return newobj

    @transaction.atomic
    @check_create_args
    def add_child(self, target, create_kwargs=None, *, instance=None):
        """
        Adds a child to the node.

        This method saves the node in database. The object is populated as if via:

        ```
        obj = self.__class__(**create_kwargs)
        ```
        """
        # Lock parent row, and use its current path in case the target object is out of date
        target.path = self.tree_manager.filter(pk=target.pk).select_for_update().values_list("path", flat=True).get()

        last_child = self.get_last_child(target)

        if self.model.node_order_by and last_child:
            # there are child nodes and node_order_by has been set
            # delegate sorted insertion to add_sibling
            return self.add_sibling(last_child, "sorted-sibling", create_kwargs=create_kwargs, instance=instance)

        newobj = instance or self.model(**create_kwargs)
        newobj.path = generate_path(prefix=target.path, after=last_child.path[-1] if last_child else None)

        # saving the instance before returning it
        newobj.save(using=self._db)
        return newobj

    @transaction.atomic
    @check_create_args
    def add_sibling(self, target, pos=None, create_kwargs=None, *, instance=None):
        """
        Adds a new node as a sibling to the current node object.

        This method saves the node in database. The object is populated as if via:

        ```
        obj = self.__class__(**create_kwargs)
        ```
        """
        pos = self._prepare_pos_var_for_add_sibling(pos)

        newobj = instance or self.model(**create_kwargs)

        insert_before = None
        insert_after = None
        if pos == "sorted-sibling":
            insert_before = self.get_sorted_pos_queryset(self.get_siblings(target), newobj).first()
            if insert_before:
                insert_after = self.get_prev_sibling(insert_before)
            else:
                # Nothing sorts after the new node, so it goes after the last sibling
                insert_after = self.get_last_sibling(target)
        elif pos == "first-sibling":
            insert_before = self.get_first_sibling(target)
        elif pos == "left":
            insert_before = target
            insert_after = self.get_prev_sibling(target)
        elif pos == "right":
            insert_after = target
            insert_before = self.get_next_sibling(target)
        elif pos == "last-sibling":
            insert_after = self.get_last_sibling(target)

        newobj.path, _ = self._get_new_path(target.path[:-1], insert_before, insert_after)
        newobj.save(using=self._db)
        # The target may have been shifted to make room for the new node
        self._refresh_tree_fields(target)
        return newobj

    @transaction.atomic
    def move(self, node, target, pos=None):
        """
        Moves the current node and all it's descendants to a new position
        relative to another node.
        """
        pos = self._prepare_pos_var_for_move(pos)

        if pos in ("first-child", "last-child", "sorted-child"):
            if target == node:
                raise InvalidMoveToDescendant(_("Can't move node to itself."))

        if target.is_descendant_of(node):
            raise InvalidMoveToDescendant(_("Can't move node to a descendant."))

        insert_before = None
        insert_after = None
        prefix = target.path[:-1]  # Assume initially that target is a sibling

        if pos == "sorted-sibling":
            insert_before = self.get_sorted_pos_queryset(self.get_siblings(target), node).first()
            if insert_before:
                insert_after = self.get_prev_sibling(insert_before)
            else:
                # Nothing sorts after the node, so it goes after the last sibling
                insert_after = self.get_siblings(target).last()
        elif pos == "sorted-child":
            insert_before = self.get_sorted_pos_queryset(self.get_children(target), node).first()
            if insert_before:
                insert_after = self.get_prev_sibling(insert_before)
            else:
                # Nothing sorts after the node, so it goes after the last child
                insert_after = self.get_children(target).last()
            prefix = target.path
        elif pos == "first-sibling":
            insert_before = self.get_siblings(target).first()
        elif pos == "last-sibling":
            insert_after = self.get_siblings(target).last()
        elif pos == "left":
            insert_before = target
            insert_after = self.get_prev_sibling(target)
        elif pos == "right":
            insert_after = target
            insert_before = self.get_next_sibling(target)
        elif pos == "first-child":
            insert_before = self.get_children(target).first()
            prefix = target.path
        elif pos == "last-child":
            insert_after = self.get_children(target).last()
            prefix = target.path

        new_path, nodes_moved = self._get_new_path(prefix, insert_before, insert_after)
        if nodes_moved:
            node.refresh_from_db()

        # Update the path for all the descendants of the node
        old_path = node.path
        queryset = self.tree_manager.filter(path__descendants=old_path, path__depth__gt=len(old_path))
        queryset.update(
            path=Concat(
                Value(new_path, output_field=PathField()),
                Subpath(F("path"), len(old_path)),
            )
        )
        # And update the path for the node itself
        node.path = new_path
        node.save()

        subtree_moved.send(
            sender=self.tree_model,
            old_path=old_path,
            new_path=new_path,
            using=queryset.db,
        )
        # The target may have been shifted to make room for the node
        self._refresh_tree_fields(node, target)

    def get_root_nodes(self):
        """:returns: A queryset containing the root nodes in the tree."""
        return self.tree_manager.filter(path__depth=1).order_by("path")

    def get_descendants_group_count(self, parent=None):
        """
        Helper for a very common case: get a group of siblings and the number
        of *descendants* (not only children) in every sibling.

        :param parent:

            The parent of the siblings to return. If no parent is given, the
            root nodes will be returned.

        :returns:

            A Queryset of node objects with an extra attribute: `descendants_count`.
        """
        qs = self.get_children(parent) if parent else self.get_root_nodes()
        subquery = (
            self.tree_manager.filter(path__descendants=OuterRef("path"))
            .order_by()
            .annotate(count=Func(F("pk"), function="Count"))
            .values("count")
        )
        return qs.annotate(
            descendants_count=Subquery(subquery, output_field=models.IntegerField()) - 1
        )  # Subtract the parent node from the count

    def dump_bulk(self, parent=None, keep_ids=True):
        """Dumps a tree branch to a python data structure."""

        # Because of fix_tree, this method assumes that the depth
        # and numchild properties in the nodes can be incorrect,
        # so no helper methods are used
        qset = self.tree_manager.all()
        if parent:
            qset = qset.filter(path__descendants=parent.path)
        ret, lnk = [], {}
        pk_field = self.tree_model._meta.pk.attname
        for pyobj in serializers.serialize("python", qset.iterator()):
            # django's serializer stores the attributes in 'fields'
            fields = pyobj["fields"]
            path = PathValue(fields["path"])
            depth = len(path)
            # this will be useless in load_bulk
            del fields["path"]
            if pk_field in fields:
                # this happens immediately after a load_bulk
                del fields[pk_field]

            newobj = {"data": fields}
            if keep_ids:
                newobj[pk_field] = pyobj["pk"]

            if (not parent and depth == 1) or (parent and len(path) == len(parent.path)):
                ret.append(newobj)
            else:
                parentpath = path[0 : depth - 1]
                parentobj = lnk[str(parentpath)]
                if "children" not in parentobj:
                    parentobj["children"] = []
                parentobj["children"].append(newobj)
            lnk[str(path)] = newobj
        return ret

    def _get_new_path(self, prefix, insert_before, insert_after, nodes_moved=False, num_iters=0):
        insert_before_path = insert_before.path[-1] if insert_before else None
        insert_after_path = insert_after.path[-1] if insert_after else None

        if insert_before_path and insert_after_path and insert_after_path > insert_before_path:
            raise ValueError("Invalid path constraints")

        siblings = self.tree_manager.filter(path__descendants=prefix, path__depth=len(prefix) + 1)

        try:
            path = generate_path(
                prefix=prefix,
                before=insert_before_path,
                after=insert_after_path,
                skip=siblings.values_list("path", flat=True),
            )
        except InvalidLabelConstraints:
            # We failed to find a path within the available range. That means we need to move the insert_before
            # node and everything after it to the right
            self._move_subtree_right(insert_before)
            insert_before.refresh_from_db()
            num_iters += 1

            # We should never end up here... the move right operation should always succeed
            if num_iters > 2:
                raise PathOverflow("Failed to generate a new path for node. Please report this as a bug.")
            return self._get_new_path(prefix, insert_before, insert_after, nodes_moved=True, num_iters=num_iters)

        return path, nodes_moved

    def _move_subtree_right(self, start_node):
        """
        Move the node and all siblings after it in the tree to the right. This is achieved simply by
        appending an extra character to the topmost label in the path.

        The appended character must be the first character of the label alphabet, otherwise the
        existing labels can be reordered: appending a character to both ``X`` and the longer
        ``Xd...`` swaps their order whenever ``d`` sorts before that character. Using the first
        character of the alphabet makes ``X`` sort before ``Xd...`` either because ``d`` is greater
        than it, or because ``X`` is the shorter label.
        """
        node_depth = len(start_node.path)
        shifted_label = Text2LTree(Concat(Ltree2Text(Subpath(F("path"), node_depth - 1, 1)), Value(MOVE_RIGHT_CHAR)))

        if node_depth > 1:
            self.tree_manager.filter(
                path__descendants=start_node.path[:-1], path__gte=start_node.path, path__depth=node_depth
            ).update(
                path=Concat(
                    Subpath(F("path"), 0, node_depth - 1),
                    shifted_label,
                )
            )
            queryset = self.tree_manager.filter(
                path__descendants=start_node.path[:-1], path__gte=start_node.path, path__depth__gt=node_depth
            )
            queryset.update(
                path=Concat(
                    Subpath(F("path"), 0, node_depth - 1),
                    shifted_label,
                    Subpath(F("path"), node_depth),
                ),
            )
        else:
            # Moving root nodes
            self.tree_manager.filter(path__gte=start_node.path, path__depth=1).update(path=shifted_label)
            queryset = self.tree_manager.filter(path__gte=start_node.path, path__depth__gt=1)
            queryset.update(path=Concat(shifted_label, Subpath(F("path"), node_depth)))

        subtree_moved_right.send(
            sender=self.tree_model,
            path=start_node.path,
            using=queryset.db,
        )

    def get_children(self, node):
        """:returns: A queryset of all the node's children"""
        return self.tree_manager.filter(path__descendants=node.path, path__depth=len(node.path) + 1)

    def get_siblings(self, node):
        """
        :returns: A queryset of all the node's siblings, including the node
            itself.
        """
        return self.tree_manager.filter(path__descendants=node.path[:-1], path__depth=len(node.path))

    def get_root(self, node):
        """:returns: the root node for the current node object."""
        return self.tree_manager.get(path=node.path[0])

    def get_parent(self, node, update=False):
        """
        :returns: the parent node of the supplied node object.
        """
        if len(node.path) == 1:
            return

        return self.tree_manager.get(path=node.path[:-1])

    def get_ancestors(self, node):
        """
        :returns: A queryset containing the node's ancestors,
            starting by the root node and descending to the parent.
        """
        return self.tree_manager.filter(path__ancestors=node.path).exclude(pk=node.pk)

    def get_next_sibling(self, node):
        """
        :returns: The next node's sibling, or None if it was the rightmost
            sibling.
        """
        return self.get_siblings(node).filter(path__gt=node.path).first()

    def get_descendants(self, node, include_self=False, max_depth: int | None = None):
        """
        :returns: A queryset of all the node's descendants as DFS, doesn't
            include the node itself if `include_self` is False

            If max_depth is set then the tree is limited to the specified depth relative
            to the node.
        """
        if include_self:
            return self.tree_manager.get_tree(node, max_depth=max_depth)

        return self.tree_manager.get_tree(node, max_depth=max_depth).exclude(pk=node.pk)

    def get_prev_sibling(self, node):
        """
        :returns: The node's previous sibling, or None if it was the leftmost
            sibling.
        """
        return self.get_siblings(node).filter(path__lt=node.path).last()


class LT_Node(Node):
    """Abstract model to create your own Postgres LTree trees."""

    node_order_by = []
    path = PathField()

    TREEBEARD_IDENTIFYING_FIELD = "path"
    _TREE_FIELDS = ("path",)
    MOVENODE_FORM_EXCLUDED_FIELDS = _TREE_FIELDS
    _DEFAULT_TREEBEARD_MANAGER = LT_NodeManager

    objects = LT_NodeManager()

    _cached_attributes = (*Node._cached_attributes,)

    def get_depth(self):
        """:returns: the depth (level) of the node"""
        return len(self.path)

    def is_sibling_of(self, node) -> bool:
        """
        :returns: ``True`` if the node is a sibling of another node given as an
            argument, else, returns ``False``
        """
        return self.path[:-1] == node.path[:-1]

    def is_child_of(self, node) -> bool:
        """
        :returns: ``True`` is the node if a child of another node given as an
            argument, else, returns ``False``
        """
        return self.path[:-1] == node.path

    def is_descendant_of(self, node) -> bool:
        """
        :returns: ``True`` if the node is a descendant of another node given
            as an argument, else, returns ``False``
        """
        return len(self.path) > len(node.path) and all([self.path[idx] == label for idx, label in enumerate(node.path)])

    def is_root(self):
        """:returns: True if the node is a root node (else, returns False)"""
        return len(self.path) == 1

    def is_leaf(self):
        """:returns: True if the node is a leaf node (else, returns False)"""
        return not self.__class__.objects.get_children(self).exists()

    @classmethod
    def check(cls, **kwargs):
        errors = super().check(**kwargs)
        errors.extend(cls._check_path_constraints())
        return errors

    @classmethod
    def _check_path_constraints(cls):
        """
        Check that the model has the constraints defined in `LT_Node.Meta`.

        A model that defines its own `Meta` class without inheriting from `LT_Node.Meta`, or
        that sets `constraints` without including the inherited ones, silently drops them.
        """
        if cls._meta.get_field("path").model is not cls:
            # Proxy models and multi-table inheritance children use the path column, and
            # so the constraints, of their parent model.
            return []

        def without_name(constraint):
            path, args, kwargs = constraint.deconstruct()
            kwargs.pop("name")
            return path, args, kwargs

        model_constraints = [without_name(constraint) for constraint in cls._meta.constraints]
        name_context = {"app_label": cls._meta.app_label.lower(), "class": cls.__name__.lower()}
        return [
            checks.Warning(
                f"{cls.__name__} does not have the '{constraint.name % name_context}' constraint "
                "that is defined in LT_Node.Meta.constraints.",
                hint=(
                    "If the model defines its own Meta class it must inherit from LT_Node.Meta, "
                    "and if that sets constraints it must include LT_Node.Meta.constraints."
                ),
                obj=cls,
                id="treebeard.W001",
            )
            for constraint in LT_Node.Meta.constraints
            if without_name(constraint) not in model_constraints
        ]

    class Meta:
        abstract = True
        constraints = [
            models.UniqueConstraint(
                name="%(app_label)s_%(class)s_deferred_unique_path",
                fields=["path"],
                deferrable=models.Deferrable.DEFERRED,
            )
        ]
