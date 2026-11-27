"""화면 렌더링 테스트 (터미널 없이 Buffer에 그린다)."""

from postgresqltop.app import App, Help, Normal
from postgresqltop.collector import Snapshot, SnapshotMsg
from postgresqltop.model import Mode
from postgresqltop.ui import Buffer, UiState, draw

from test_app import sess, status


def screen(app, w, h):
    buf = Buffer(w, h)
    draw(app, buf, UiState())
    return buf.text()


def test_renders_every_mode_and_popups():
    app = App(["db1"], Mode.QUERIES, 1.0, False)
    ss = [sess(55, 12, application_name="app.exe", wait_event_type="IO", wait_event="DataFileRead")]
    for ticks in (1000, 2000):
        app.on_message(SnapshotMsg(0, Snapshot(Mode.QUERIES, status(ticks, ticks), sessions=list(ss))))
    s = screen(app, 200, 30)
    assert "[Q] Query List" in s, s
    assert "IO:DataFileRead" in s and "SELECT 55" in s
    assert "tps " in s and "PostgreSQL 16.4" in s and "pg1:5432" in s
    assert "Time▼" in s
    for m in Mode:
        app.mode = m
        assert m.title in screen(app, 200, 30), m
        # 아주 작은 터미널에서도 예외가 나면 안 된다
        screen(app, 20, 5)
        screen(app, 1, 1)
        screen(app, 0, 0)
    app.mode = Mode.QUERIES
    app.input = Help()
    assert "postgresqltop help" in screen(app, 120, 40)
    app.input = Normal()
    app.handle_key("ENTER")
    s = screen(app, 120, 40)
    assert "pid 55" in s and "DataFileRead" in s


def test_buffer_wide_chars():
    b = Buffer(6, 1)
    b.put(0, 0, "한글ab")
    assert b.text() == "한글ab"
    b.put(0, 1, "x")  # 전각 문자의 반쪽을 덮어쓴다
    assert b.text() == " x글ab"
    b2 = Buffer(3, 1)
    b2.put(0, 0, "가나")
    assert b2.text() == "가 "
