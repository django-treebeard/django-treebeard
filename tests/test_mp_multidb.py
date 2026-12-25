import pytest
from django.conf import settings

from tests.models import MP_TestNode

HAS_OTHER_DB = "other" in settings.DATABASES


@pytest.mark.skipif(not HAS_OTHER_DB, reason="Requires 'other' database configured")
@pytest.mark.django_db(databases=["default", "other"] if HAS_OTHER_DB else ["default"])
def test_mp_manager_respects_using_db():
    manager = MP_TestNode.objects.db_manager("other")

    root = manager.add_root({"desc": "root"})
    child1 = manager.add_child(root, {"desc": "child1"})
    child2 = manager.add_sibling(child1, "right", {"desc": "child2"})

    assert MP_TestNode.objects.using("default").count() == 0
    assert manager.count() == 3
    assert [n.desc for n in manager.get_tree()] == ["root", "child1", "child2"]
    assert [n.desc for n in manager.get_children(root)] == ["child1", "child2"]
    assert [n.desc for n in manager.get_siblings(child1)] == ["child1", "child2"]
    assert manager.get_parent(child2).pk == root.pk
    assert [n.desc for n in manager.get_ancestors(child2)] == ["root"]
