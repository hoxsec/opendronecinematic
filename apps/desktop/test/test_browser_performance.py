"""Run after `npm run build`: python apps/desktop/test/test_browser_performance.py -v"""

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from math import ceil
from pathlib import Path
from threading import Thread
from time import perf_counter
import unittest

from playwright.sync_api import expect, sync_playwright


DIST = Path(__file__).resolve().parents[1] / "dist"
WAYPOINTS = 2000


class AssetHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class PlannerPerformance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (DIST / "index.html").exists():
            raise RuntimeError("Run npm run build before the performance tests")
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(AssetHandler, directory=DIST))
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.url = f"http://127.0.0.1:{server.server_port}/"
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        self.addCleanup(self.page.close)
        def local_requests_only(route):
            if route.request.url.startswith(self.url):
                route.continue_()
            else:
                route.abort()

        self.page.route("http**/*", local_requests_only)

    def check_budget(self, metric, elapsed, limit):
        print(f"\n{metric}: {elapsed:.0f} ms (budget {limit} ms)", flush=True)
        self.assertLessEqual(elapsed, limit, metric)

    def test_home_ready(self):
        start = perf_counter()
        self.page.goto(self.url, wait_until="commit")
        # Trial click checks visibility, stability and ability to receive input.
        self.page.get_by_role("button", name="Open project").click(trial=True)
        elapsed = (perf_counter() - start) * 1000
        self.check_budget("Fresh navigation to usable Projects screen", elapsed, 3000)

    def open_large_outline(self):
        page = self.page
        page.goto(self.url, wait_until="networkidle")
        rows = [f"46.{i:06d},7.0,40" for i in range(WAYPOINTS)]
        data = "\n".join(["latitude,longitude,altitude(m)", *rows]).encode()
        with page.expect_file_chooser() as chooser:
            page.get_by_role("button", name="Open project").click()
        chooser.value.set_files({"name": "survey.csv", "mimeType": "text/csv", "buffer": data})
        region = page.get_by_role("region", name="Ordered waypoints")
        expect(region.get_by_role("listitem").first).to_have_attribute("aria-setsize", str(WAYPOINTS))
        return region

    def test_search_latency(self):
        self.open_large_outline()
        search = self.page.get_by_role("textbox", name="Search waypoints")
        samples = []
        for position in range(WAYPOINTS - 5, WAYPOINTS + 1):
            # Measure inside Chromium so Playwright locator retries and IPC do
            # not count as search latency. Wait for a frame with the new result.
            search.evaluate("""(input, position) => {
                input.addEventListener('input', () => {
                    const start = performance.now();
                    window.searchLatency = new Promise((resolve, reject) => {
                        const region = document.querySelector('[aria-label="Ordered waypoints"]');
                        function check() {
                            const rows = region.querySelectorAll('[role="listitem"]');
                            if (rows.length === 1 && rows[0].querySelector(
                                `[aria-label="Select waypoint ${position}"]`
                            )) resolve(performance.now() - start);
                            else if (performance.now() - start > 5000) reject(Error('Missing search result'));
                            else requestAnimationFrame(check);
                        }
                        requestAnimationFrame(check);
                    });
                }, {once: true, capture: true});
            }""", position)
            search.fill(f"waypoint {position}")
            samples.append(self.page.evaluate("window.searchLatency"))
        self.check_budget("Slowest of six search-to-result interactions", max(samples), 500)

    def test_scroll_frame_pacing(self):
        region = self.open_large_outline()
        gaps = region.evaluate("""async el => {
            const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
            let previous = await frame();
            const gaps = [];
            for (let i = 1; i <= 90; i++) {
                el.scrollTop = (el.scrollHeight - el.clientHeight) * i / 90;
                const now = await frame();
                gaps.push(now - previous);
                previous = now;
            }
            return gaps;
        }""")
        last = region.get_by_role("checkbox", name=f"Select waypoint {WAYPOINTS}", exact=True)
        expect(last).to_be_in_viewport()
        with self.subTest(metric="p95"):
            p95 = sorted(gaps)[ceil(.95 * len(gaps)) - 1]
            self.check_budget("95th percentile frame gap while scrolling", p95, 80)
        with self.subTest(metric="worst"):
            self.check_budget("Worst scrolling stall", max(gaps), 350)


if __name__ == "__main__":
    unittest.main()
