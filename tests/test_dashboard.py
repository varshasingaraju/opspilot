"""The dashboard must render without errors, whether or not the API and Prometheus are running.

Streamlit's AppTest runs the page's script without a browser. In CI nothing else is
running, so this also proves the page handles missing services gracefully.
"""

from pathlib import Path

from streamlit.testing.v1 import AppTest

APP = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"


def test_dashboard_renders_without_errors():
    app = AppTest.from_file(str(APP), default_timeout=90).run()
    assert not app.exception, [e.value for e in app.exception]
    assert [t.value for t in app.title] == ["🛟 OpsPilot"]
    assert [t.label for t in app.tabs] == ["🏪 Shop", "🚨 Incidents", "📊 Evaluation"]
    assert "Reset the shop to normal" in [b.label for b in app.button]
