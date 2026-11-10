from datetime import date

import pytest
from sqlalchemy import select

from garmin_mcp.shared.db import AthleteNote


def test_users_only_see_their_own_rows(two_users):
    alice, bob = two_users
    alice.add(AthleteNote(category="goal", summary="sub-50 10k"))
    alice.commit()
    bob.add(AthleteNote(category="injury", summary="tight calf"))
    bob.commit()

    assert [n.summary for n in alice.all(alice.select(AthleteNote))] == ["sub-50 10k"]
    assert [n.summary for n in bob.all(bob.select(AthleteNote))] == ["tight calf"]


def test_get_by_id_refuses_other_users_row(two_users):
    alice, bob = two_users
    alice.add(note := AthleteNote(category="goal", summary="mine", valid_from=date(2026, 1, 1)))
    alice.commit()
    assert bob.get(AthleteNote, note.id) is None
    assert alice.get(AthleteNote, note.id) is not None


def test_add_stamps_current_user_even_if_caller_sets_another(two_users):
    alice, bob = two_users
    alice.add(n := AthleteNote(category="goal", summary="x", user_id=bob.user_id))
    alice.commit()
    assert n.user_id == alice.user_id


def test_unscoped_query_is_rejected(two_users):
    alice, _ = two_users
    with pytest.raises(PermissionError):
        alice.all(select(AthleteNote))
