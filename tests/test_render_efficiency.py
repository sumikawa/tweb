from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, patch

from requests import Response

from tweb import TWebDocument, parse_document
from tweb.css import build_style_context
from tweb.fetcher import Resource
from tweb.js_runtime import QuickJSRuntime
from tweb.render_efficiency import body_signature, resource_classification


BODY = "A useful paragraph with real content. " * 10


def document(html: str) -> TWebDocument:
  if not html.lstrip().startswith("<html>"):
    html = f"<html><body>{html}</body></html>"
  return TWebDocument(parse_document(Resource(source="https://example.com/page", content=html)))


def response() -> Response:
  result = Response()
  result.status_code = 200
  result._content = b'{"text":"loaded"}'
  result.headers["Content-Type"] = "application/json"
  return result


class RenderEfficiencyTest(unittest.TestCase):
  def test_embedded_resources_preserve_content_fetch_and_xhr(self) -> None:
    page = document("""<html><body><main id="main"></main><script>
      navigator.sendBeacon('/arbitrary-endpoint', 'private-value');
      fetch('/telemetry/collect?token=secret');
      fetch('/image.png');
      fetch('/movie.mp4');
      fetch('/font.woff2');
      fetch('/api/content?analytics=1').then(r => r.json()).then(data => {
        document.querySelector('#main').textContent = data.text;
      });
      const xhr = new XMLHttpRequest();
      xhr.open('GET', '/api/search');
      xhr.send();
    </script></body></html>""")
    session = Mock()
    session.cookies = []
    session.request.side_effect = lambda *args, **kwargs: response()
    with patch("tweb.api.create_persistent_session_pool", return_value=session):
      page.execute_embedded_scripts(session=session, ignore_errors=False)
    self.assertEqual([call.args[1] for call in session.request.call_args_list], [
      "https://example.com/api/content?analytics=1", "https://example.com/api/search",
    ])
    self.assertIn("loaded", page.body_text())
    debug = page.javascript_debug()
    self.assertEqual(debug["counts"]["nonessential_resources_blocked"], 5)
    decisions = debug["render_efficiency"]["resource_decisions"]
    self.assertNotIn("secret", json.dumps(decisions))
    self.assertNotIn("private-value", json.dumps(decisions))
    self.assertEqual({item["classification"] for item in decisions}, {
      "beacon", "telemetry", "image", "media", "font", "content-candidate",
    })

  def test_efficiency_can_be_disabled(self) -> None:
    page = document("<script>navigator.sendBeacon('/telemetry/ping', 'value');</script>")
    session = Mock()
    session.cookies = []
    session.request.return_value = response()
    with patch("tweb.api.create_persistent_session_pool", return_value=session):
      page.execute_embedded_scripts(session=session, render_efficiency=False, ignore_errors=False)
    self.assertEqual(session.request.call_count, 1)
    self.assertFalse(page.javascript_debug()["render_efficiency"]["enabled"])

  def test_telemetry_script_is_blocked_before_prefetch_and_cache(self) -> None:
    page = document('<script src="/telemetry/tracker.js"></script><script src="/app.js"></script>')
    with patch("tweb.js_runtime.fetch_resource", return_value=Resource(
      source="https://example.com/app.js", content="window.appLoaded = true;",
    )) as fetch:
      page.execute_embedded_scripts(ignore_errors=False, use_script_cache=False)
    self.assertEqual([call.args[0] for call in fetch.call_args_list], ["https://example.com/app.js"])
    self.assertTrue(page.execute_script("window.appLoaded"))
    self.assertTrue(any(item["classification"] == "telemetry" for item in
      page.javascript_debug()["render_efficiency"]["resource_decisions"]))

  def make_runtime(self, body: str | None = None, *, enabled: bool = True) -> QuickJSRuntime:
    page = document(f'<main><p id="content">{BODY if body is None else body}</p></main><div id="clock"></div>')
    return QuickJSRuntime(page.document, render_efficiency=enabled)

  def test_stable_body_stops_background_dom_updates(self) -> None:
    runtime = self.make_runtime()
    runtime.eval("""
      let ticks = 0;
      setInterval(() => document.querySelector('#clock').textContent = String(++ticks), 50);
    """, drain_timers=False)
    runtime.drain_post_load_async_work(max_time_advance_ms=2000)
    self.assertLess(runtime.eval("ticks", drain_timers=False), 40)
    debug = runtime.performance_summary()
    self.assertEqual(debug["counts"]["body_stable_early_stops"], 1)
    self.assertEqual(debug["render_efficiency"]["async_drain_stops"][-1]["reason"], "body-stable")
    self.assertTrue(runtime.has_pending_timer())

  def test_pending_content_and_equal_length_changes_reset_stability(self) -> None:
    runtime = self.make_runtime()
    runtime.eval("""
      let ticks = 0;
      setInterval(() => document.querySelector('#clock').textContent = String(++ticks), 50);
      setTimeout(() => document.querySelector('#content').textContent = 'B'.repeat(370), 700);
      setTimeout(() => document.querySelector('#content').textContent = 'C'.repeat(370), 1100);
    """, drain_timers=False)
    runtime.drain_post_load_async_work(max_time_advance_ms=2500)
    self.assertEqual(runtime.eval("document.querySelector('#content').textContent", drain_timers=False), "C" * 370)
    self.assertGreaterEqual(runtime.eval("__twebGetCurrentTime()", drain_timers=False), 1600)

  def test_changing_body_does_not_stop_early(self) -> None:
    runtime = self.make_runtime()
    runtime.eval("""
      let ticks = 0;
      setInterval(() => document.querySelector('#content').textContent = 'content '.repeat(50) + (++ticks), 50);
    """, drain_timers=False)
    runtime.drain_post_load_async_work(max_time_advance_ms=2000)
    self.assertEqual(runtime.eval("ticks", drain_timers=False), 40)
    self.assertNotIn("body_stable_early_stops", runtime.performance_summary()["counts"])

  def test_sparse_or_hidden_body_does_not_qualify(self) -> None:
    for html in (
      "<main><p>Loading...</p></main>",
      f'<section hidden><main><p>{BODY}</p></main></section>',
      f'<style>main {{display:none}}</style><main><p>{BODY}</p></main>',
      f'<div><p>{BODY}</p></div>',
    ):
      with self.subTest(html=html[:50]):
        page = document(html)
        self.assertIsNone(body_signature(page.document, build_style_context(page.document, 160)))

  def test_disabled_body_monitor_finishes_existing_time_window(self) -> None:
    runtime = self.make_runtime(enabled=False)
    runtime.eval("""
      let ticks = 0;
      setInterval(() => document.querySelector('#clock').textContent = String(++ticks), 50);
    """, drain_timers=False)
    runtime.drain_post_load_async_work(max_time_advance_ms=2000)
    self.assertEqual(runtime.eval("ticks", drain_timers=False), 40)

  def test_resource_classification_does_not_use_query_substrings(self) -> None:
    self.assertEqual(resource_classification("https://example.com/api/report?url=font.woff2&analytics=1", initiator="fetch-xhr"), "content-candidate")
    self.assertEqual(resource_classification("https://example.com/api/analytics/data", initiator="fetch-xhr"), "content-candidate")
    self.assertEqual(resource_classification("https://example.com/photography/image.png", initiator="script"), "content-candidate")

  def test_large_body_probe_does_not_hash_only_a_prefix(self) -> None:
    page = document(f'<main><p>{"a" * 200_001}</p></main>')
    self.assertIsNone(body_signature(page.document, build_style_context(page.document, 160)))

  def test_fetch_json_preserves_base64_padding_lengths(self) -> None:
    for value in ("a", "ab", "abc"):
      with self.subTest(value=value):
        runtime = self.make_runtime()
        runtime.session = Mock()
        result = response()
        result._content = json.dumps({"value": value}).encode("utf-8")
        runtime.session.request.return_value = result
        runtime.eval("fetch('/api/content').then(r => r.json()).then(data => window.result = data.value);")
        self.assertEqual(runtime.eval("window.result", drain_timers=False), value)

  def test_embedded_script_path_uses_body_stability_monitor(self) -> None:
    page = document(f'''<main><p>{BODY}</p></main><div id="clock"></div><script>
      document.addEventListener('DOMContentLoaded', () => {{
        let ticks = 0;
        setInterval(() => document.querySelector('#clock').textContent = String(++ticks), 50);
      }});
    </script>''')
    page.execute_embedded_scripts(ignore_errors=False)
    self.assertEqual(page.javascript_debug()["counts"]["body_stable_early_stops"], 1)
    self.assertIn(BODY.strip(), page.body_text())

  def test_api_activity_prevents_body_stability_cutoff(self) -> None:
    runtime = self.make_runtime()
    runtime.session = Mock()
    runtime.session.request.side_effect = lambda *args, **kwargs: response()
    runtime.eval("setInterval(() => fetch('/api/updates'), 50);", drain_timers=False)
    runtime.drain_post_load_async_work(max_time_advance_ms=2000)
    self.assertNotIn("body_stable_early_stops", runtime.performance_summary()["counts"])
    self.assertEqual(runtime.session.request.call_count, 40)

  def test_resource_diagnostics_are_bounded_for_beacon_flood(self) -> None:
    runtime = self.make_runtime()
    runtime.session = Mock()
    runtime.eval("for (let i=0; i<100; i++) navigator.sendBeacon('/ping?secret=' + i, 'secret');")
    # The existing stable-timer budget processes at most 32 no-op callbacks
    # per drain; finish queued callbacks to inspect retention across drains.
    for _ in range(3):
      runtime.eval("void 0;")
    debug = runtime.performance_summary()
    self.assertEqual(debug["counts"]["nonessential_resources_blocked"], 100)
    self.assertEqual(len(debug["render_efficiency"]["resource_decisions"]), 64)
    self.assertNotIn("secret", json.dumps(debug["render_efficiency"]))
    runtime.session.request.assert_not_called()

  def test_body_probe_detects_change_beyond_preview_and_control_state(self) -> None:
    page = document(f'<main><p>{"a" * 6000}</p><input value="first"></main>')
    initial = body_signature(page.document, build_style_context(page.document, 160))
    page.find('p').node.set_text_content("a" * 5999 + "b")
    changed_text = body_signature(page.document, build_style_context(page.document, 160))
    self.assertNotEqual(initial, changed_text)
    page.find('input').node.attrs['value'] = 'other'
    self.assertNotEqual(changed_text, body_signature(page.document, build_style_context(page.document, 160)))

  def test_explicit_button_uses_existing_network_permission(self) -> None:
    for policy, should_request in (("dom", False), ("network", True)):
      with self.subTest(policy=policy):
        page = document('<button id="report">Send report</button>')
        runtime = QuickJSRuntime(page.document, render_efficiency=True)
        runtime.session = Mock()
        runtime.session.request.return_value = response()
        runtime.eval("document.querySelector('#report').onclick = () => fetch('/telemetry/report');", drain_timers=False)
        result = runtime.click_element(page.find('button').node, policy=policy)
        self.assertEqual(runtime.session.request.called, should_request)
        self.assertEqual(result.blocked_by_policy, not should_request)
        self.assertTrue(runtime.render_efficiency)


if __name__ == "__main__":
  unittest.main()
