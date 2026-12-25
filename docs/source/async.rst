Async support
=============

Treebeard follows Django's conventions for asynchronous code: the methods documented for
:class:`~treebeard.models.Node` and :class:`~treebeard.models.NodeManager`, and those specific to
a tree type such as :meth:`MP_NodeManager.fix_tree() <treebeard.mp_tree.MP_NodeManager.fix_tree>`,
have an async version on the same class. Its name has an ``a`` prefix, and it takes the same
arguments and raises the same exceptions as the sync method.

.. code-block:: python

    root = await MyNode.objects.aadd_root({"name": "root"})
    first = await MyNode.objects.aadd_child(root, {"name": "first"})
    second = await MyNode.objects.aadd_child(root, {"name": "second"})
    await MyNode.objects.amove(second, first, "left")

    parent = await MyNode.objects.aget_parent(second)
    is_leaf = await first.ais_leaf()

    await second.adelete()

The deprecated methods on the node class that have moved to the manager do not have async versions.

Methods returning several nodes
-------------------------------

Methods such as ``aget_children()`` and ``aget_descendants()`` return the same type as the sync
method. When that is a queryset it has not been evaluated yet, so use ``async for`` or
the async queryset methods to fetch the nodes:

.. code-block:: python

    children = await MyNode.objects.aget_children(node)
    async for child in children:
        ...

    count = await children.acount()

``aget_tree()``, ``aget_descendants()`` and ``aget_ancestors()`` return a list for
:class:`~treebeard.al_tree.AL_Node` trees, which can be used directly. So does
``aget_descendants_group_count()`` for :class:`~treebeard.al_tree.AL_Node` and
:class:`~treebeard.ns_tree.NS_Node` trees.

Transactions
------------

The async methods run the sync implementation in a thread, using ``sync_to_async()``. Each operation
is wrapped in a transaction in the same way as its sync version. Django does not support transactions
in async code, so to combine several operations in one transaction, write them as a sync function and call
that with ``sync_to_async()``:

.. code-block:: python

    from asgiref.sync import sync_to_async
    from django.db import transaction

    @transaction.atomic
    def add_branch():
        root = MyNode.objects.add_root({"name": "root"})
        MyNode.objects.add_child(root, {"name": "child"})

    await sync_to_async(add_branch)()
