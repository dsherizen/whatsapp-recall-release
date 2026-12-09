"""What the Chats page is built on (Phase 21): one catalog of every chat
without reading the backup, the preview of what saving a choice does, tags
managed in place, the CSV saved where the user picks (a cloud-synced folder
included, ADR 0012), and password errors the app can answer."""


import pytest
from test_selection import GROUP, ALEX, _patch_extract, _run
from test_sync_export import make_source

from whatsapp_recall import core
from whatsapp_recall.export import saved_exports
from whatsapp_recall.recovery import open_recovery
from whatsapp_recall.selection import load_selection, save_selection
from whatsapp_recall.verify import PasswordError

LOST = "15550009999@s.whatsapp.net"


def _synced(tmp_path, monkeypatch, decisions=None, mode="all"):
    src = tmp_path / "ChatStorage.sqlite"
    make_source(src)
    _patch_extract(monkeypatch, src)
    (tmp_path / "backup").mkdir()
    if decisions is not None:
        cfg = load_selection(tmp_path / "store", "tester")
        cfg["mode"] = mode
        cfg["decisions"] = decisions
        save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)
    return tmp_path / "store"


def _by_jid(catalog):
    return {c["jid"]: c for c in catalog["chats"]}


# --- catalog -------------------------------------------------------------------

def test_catalog_lists_archive_chats_without_the_backup(tmp_path,
                                                        monkeypatch):
    store = _synced(tmp_path, monkeypatch)
    cat = core.chat_catalog(store, "tester")
    chats = _by_jid(cat)
    assert set(chats) == {ALEX, GROUP}          # status isn't a pickable chat
    assert chats[ALEX]["name"] == "Alex" and chats[ALEX]["in_archive"]
    assert chats[ALEX]["message_count"] == 4
    assert chats[GROUP]["is_group"] is True
    assert chats[ALEX]["decision"] is None
    assert cat["other_sessions"] == {"chats": 1, "messages": 1}
    assert cat["mode"] == "all"


def test_home_counts_the_chats_the_chats_page_lists(tmp_path, monkeypatch):
    """Home said 1,194 chats while the Chats page listed 933: the summary
    counted status updates and channels as chats."""
    monkeypatch.setattr(core, "schedule_info", lambda user: None)
    store = _synced(tmp_path, monkeypatch)
    s = core.user_summary(store, tmp_path / "exports", "tester")
    listed = [c for c in core.chat_catalog(store, "tester")["chats"]
              if c["in_archive"]]
    assert s["chats"] == len(listed) == 2
    assert s["messages"] == sum(c["message_count"] for c in listed)
    assert (s["other_chats"], s["other_messages"]) == (1, 1)


def test_left_out_chat_keeps_its_name_from_the_undo_copy(tmp_path,
                                                         monkeypatch):
    store = _synced(tmp_path, monkeypatch)
    core.apply_selection(store, "tester", decisions={GROUP: False})
    chats = _by_jid(core.chat_catalog(store, "tester"))
    assert chats[GROUP]["in_archive"] is False
    assert chats[GROUP]["undo_copy"] is True
    assert chats[GROUP]["name"] == "Deal Group"
    assert chats[GROUP]["decision"] is False
    # Once the undo copy is gone, only the number is known.
    core.purge_recovery(store, "tester")
    chats = _by_jid(core.chat_catalog(store, "tester"))
    assert chats[GROUP]["name"] == "Group chat"
    assert chats[GROUP]["name_known"] is False


def test_catalog_shows_pending_chats_by_name(tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch, decisions={ALEX: True},
                    mode="selected")
    chats = _by_jid(core.chat_catalog(store, "tester"))
    assert chats[GROUP]["pending"] is True
    assert chats[GROUP]["name"] == "Deal Group"
    assert chats[GROUP]["in_archive"] is False
    assert chats[GROUP]["last_ts"] is not None


def test_merge_peek_fills_names_and_adds_new_chats(tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch)
    cfg = load_selection(store, "tester")
    cfg["decisions"][LOST] = False
    save_selection(store, "tester", cfg)
    cat = core.chat_catalog(store, "tester")
    assert _by_jid(cat)[LOST]["name"] == "+15550009999"
    core.merge_peek(cat, [
        {"jid": LOST, "name": "Old Friend", "is_group": 0,
         "message_count": 12},
        {"jid": "new@s.whatsapp.net", "name": "Brand New", "is_group": 0,
         "message_count": 2, "decision": None},
        {"jid": ALEX, "name": "Alex", "is_group": 0, "message_count": 3}])
    chats = _by_jid(cat)
    assert chats[LOST]["name"] == "Old Friend"
    assert chats[LOST]["message_count"] == 12
    assert chats["new@s.whatsapp.net"]["in_archive"] is False
    assert chats[ALEX]["message_count"] == 4     # the archive's count wins


def test_display_name_for_jid():
    assert core.display_name_for_jid("15551234567@s.whatsapp.net") == \
        "+15551234567"
    assert core.display_name_for_jid("1203630-163@g.us") == "Group chat"
    assert core.display_name_for_jid("abc@lid") == "Unknown chat"


# --- preview -------------------------------------------------------------------

def test_preview_counts_what_leaves_and_what_comes(tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch)
    cat = core.chat_catalog(store, "tester")
    p = core.preview_changes(cat, "all", {GROUP: False})
    assert [c["jid"] for c in p["removed"]] == [GROUP]
    assert p["removed_messages"] == 2
    assert p["added"] == [] and p["other_sessions"]["chats"] == 0


def test_switch_to_selected_keeps_everything_unless_unticked(tmp_path,
                                                             monkeypatch):
    """The old picker started with every box unticked: switching mode and
    saving would have purged the whole archive. keep_current_chats makes the
    switch itself remove nothing."""
    store = _synced(tmp_path, monkeypatch)
    cat = core.chat_catalog(store, "tester")
    raw = core.preview_changes(cat, "selected", {})
    assert len(raw["removed"]) == 2             # what the old UI risked
    keep = core.keep_current_chats(cat)
    assert keep == {ALEX: True, GROUP: True}
    p = core.preview_changes(cat, "selected", keep)
    assert p["removed"] == []
    assert p["other_sessions"] == {"chats": 1, "messages": 1}   # status


def test_preview_added_only_counts_real_flips(tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch, decisions={ALEX: True},
                    mode="selected")
    cat = core.chat_catalog(store, "tester")
    p = core.preview_changes(cat, "selected", {GROUP: True})
    assert [c["jid"] for c in p["added"]] == [GROUP]
    p = core.preview_changes(cat, "all", {})
    assert [c["jid"] for c in p["added"]] == [GROUP]   # undecided comes in


# --- tags ----------------------------------------------------------------------

def test_tags_bulk_rename_merge_and_delete(tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch)
    n = core.set_tags(store, "tester", [ALEX, GROUP, "nope@s"], " Work ",
                      True)
    assert n == 2
    assert load_selection(store, "tester")["palette"] == ["work"]
    core.set_tags(store, "tester", [GROUP], "deals", True)
    assert core.tag_counts(store, "tester") == {"work": 2, "deals": 1}
    # Renaming onto an existing tag merges them.
    assert core.rename_tag(store, "tester", "deals", "WORK") == "work"
    assert core.tag_counts(store, "tester") == {"work": 2}
    core.rename_tag(store, "tester", "work", "clients")
    chats = _by_jid(core.chat_catalog(store, "tester"))
    assert chats[ALEX]["tags"] == ["clients"]
    core.delete_tag(store, "tester", "clients")
    assert core.tag_counts(store, "tester") == {}
    assert load_selection(store, "tester")["palette"] == []
    with pytest.raises(ValueError):
        core.set_tags(store, "tester", [ALEX], "   ", True)


def test_renaming_a_tag_reaches_the_undo_copy(tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch)
    core.set_tags(store, "tester", [GROUP], "deals", True)
    core.apply_selection(store, "tester", decisions={GROUP: False})
    core.rename_tag(store, "tester", "deals", "pipeline")
    rec = open_recovery(store, "tester")
    tags = {r[0] for r in rec.execute("SELECT tag FROM chat_tags")}
    rec.close()
    assert tags == {"pipeline"}


# --- CSV where the user saves it ------------------------------------------------

def test_csv_saved_elsewhere_is_remembered_and_deleted_on_purge(
        tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch)
    exports = tmp_path / "exports"
    dest = tmp_path / "Downloads" / "my whatsapp.csv"
    rep = core.export_csv(store, exports, "tester", str(dest))
    assert rep["export_file"] == str(dest) and dest.is_file()
    assert dest in saved_exports(exports, "tester")
    assert core.csv_copies(exports, "tester") == [dest]
    res = core.apply_selection(store, "tester", decisions={GROUP: False},
                               exports_root=exports)
    assert res["csv_removed"] is True
    assert not dest.exists()


def test_a_different_file_at_a_remembered_place_is_left_alone(
        tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch)
    exports = tmp_path / "exports"
    dest = tmp_path / "x.csv"
    core.export_csv(store, exports, "tester", str(dest))
    dest.write_text("budget,2027\n1,2\n", encoding="utf-8")  # user's own file
    core.delete_csv_copies(exports, "tester")
    assert dest.read_text(encoding="utf-8").startswith("budget")


def test_csv_goes_into_a_cloud_synced_folder_and_a_purge_deletes_it_there(
        tmp_path, monkeypatch):
    """ADR 0012: the user picks the folder, Google Drive included. The copy
    is remembered like any other, so leaving a chat out still deletes it."""
    store = _synced(tmp_path, monkeypatch)
    exports = tmp_path / "exports"
    cloud = tmp_path / "OneDrive - Contoso"
    monkeypatch.setenv("OneDrive", str(cloud))
    dest = tmp_path / "Google Drive" / "My Drive" / "w.csv"
    for target in (dest, cloud / "Documents" / "w.csv"):
        rep = core.export_csv(store, exports, "tester", str(target))
        assert rep["export_file"] == str(target) and target.is_file()
    assert set(core.csv_copies(exports, "tester")) == {
        dest, cloud / "Documents" / "w.csv"}
    res = core.apply_selection(store, "tester", decisions={GROUP: False},
                               exports_root=exports)
    assert res["csv_removed"] is True
    assert core.csv_copies(exports, "tester") == []


# --- passwords -----------------------------------------------------------------

def test_missing_password_is_a_password_error(tmp_path, monkeypatch):
    monkeypatch.setattr(core.credentials, "load_password", lambda u: None)
    provider = core._passphrase("tester", None)
    with pytest.raises(PasswordError):
        provider()
    assert core._passphrase("tester", "typed")() == "typed"
    monkeypatch.setattr(core.credentials, "load_password", lambda u: "saved")
    assert core._passphrase("tester", None)() == "saved"


def test_switch_to_all_clears_pending_names(tmp_path, monkeypatch):
    store = _synced(tmp_path, monkeypatch, decisions={ALEX: True},
                    mode="selected")
    assert load_selection(store, "tester")["pending"]
    core.apply_selection(store, "tester", mode="all")
    assert load_selection(store, "tester")["pending"] == []
