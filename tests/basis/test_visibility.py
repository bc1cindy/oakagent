from oakagent.basis.privacy import Visibility
from oakagent.review import context


def test_visibility_joins_toward_private():
    assert Visibility.PUBLIC | Visibility.PUBLIC is Visibility.PUBLIC
    assert Visibility.PUBLIC | Visibility.PRIVATE is Visibility.PRIVATE
    assert Visibility.PRIVATE | Visibility.PUBLIC is Visibility.PRIVATE


def test_visibility_of_an_unreadable_flag():
    assert Visibility.of(None) is Visibility.PUBLIC and Visibility.of(True) is Visibility.PRIVATE


def test_a_pull_request_is_as_visible_as_its_base_repository():
    assert context.visibility({"base": {"repo": {"private": True}}}) is Visibility.PRIVATE
    assert context.visibility({"base": {"repo": None}}) is Visibility.PUBLIC
    assert context.visibility({}) is Visibility.PUBLIC
