from lsg.protection.audit import decode_sysrq_mask, inspect_writeback
from lsg.recovery.tracker import check_and_update_boot_session, mark_clean_shutdown
from lsg.storage.db import Storage


def test_sysrq_bitmask_decoding():
    assert "sync(S)" in decode_sysrq_mask(176)
    assert "keyboard(R)" not in decode_sysrq_mask(176)
    flags_244 = decode_sysrq_mask(244)
    assert set(flags_244) == {"keyboard(R)", "sync(S)", "remount-ro(U)", "signal(E/I)", "reboot(B/O)"}


def test_writeback_inspection(tmp_path):
    vm = tmp_path / "sys/vm"
    vm.mkdir(parents=True)
    (vm / "dirty_expire_centisecs").write_text("3000\n")
    (vm / "dirty_writeback_centisecs").write_text("500\n")
    wb = inspect_writeback(proc_root=tmp_path)
    assert wb["dirty_expire_sec"] == 30.0
    assert wb["dirty_writeback_sec"] == 5.0


def test_unclean_vs_clean_shutdown_detection(tmp_path):
    st = Storage(db_path=tmp_path / "rec.db")
    r1 = check_and_update_boot_session(st, current_boot_id="boot-1", services_summary={"ollama": "active"})
    assert not r1["unclean_shutdown"]

    # Simulate hard crash: new boot_id without mark_clean_shutdown
    r2 = check_and_update_boot_session(st, current_boot_id="boot-2", services_summary={"ollama": "active"})
    assert r2["unclean_shutdown"] is True
    assert r2["report"]["previous_boot_id"] == "boot-1"

    # Simulate clean shutdown followed by new boot
    mark_clean_shutdown(st, current_boot_id="boot-2")
    r3 = check_and_update_boot_session(st, current_boot_id="boot-3")
    assert r3["unclean_shutdown"] is False
    st.close()
