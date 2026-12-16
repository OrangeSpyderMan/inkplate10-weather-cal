const assert = require("node:assert/strict");
const test = require("node:test");

const origin = "https://calendar.example";
const listeners = {};
const actions = [];
global.self = {
  location: { origin },
  addEventListener(name, callback) { listeners[name] = callback; },
  skipWaiting() { actions.push("activate"); },
  clients: { claim() { actions.push("claim"); } }
};
global.caches = {
  async open(name) {
    return { async addAll(paths) {
      assert.ok(paths.includes("/app"));
      assert.ok(!paths.includes("/status"));
      actions.push("install " + name);
    } };
  },
  async keys() { return ["weather-calendar-pwa-v5", "weather-calendar-pwa-v6", "unrelated"]; },
  async delete(name) { actions.push("delete " + name); },
  async match(request, options) { return options.cacheName; }
};
require("../server/views/pwa/sw.js");

function intercept(path, method = "GET") {
  let response;
  listeners.fetch({
    request: { url: new URL(path, origin).href, method },
    respondWith(result) { response = result; }
  });
  return response;
}

test("leave authentication, live data and unrelated requests to the browser", () => {
  for (const path of ["/status", "/status/", "/status?tab=logs", "/status.js", "/status.css",
                      "/api/v1/status", "/api/v1/weather", "/app/calendar.png",
                      "https://other.example/app", "/app.js?version=2"]) {
    assert.equal(intercept(path), undefined, path);
  }
  assert.equal(intercept("/app", "POST"), undefined);
});

test("replace the old worker on open tabs and serve the current calendar shell", async () => {
  for (const event of ["install", "activate"]) {
    let pending;
    listeners[event]({ waitUntil(task) { pending = task; } });
    await pending;
  }
  assert.deepEqual(actions, [
    "install weather-calendar-pwa-v6", "activate", "delete weather-calendar-pwa-v5", "claim"
  ]);
  assert.equal(await intercept("/app"), "weather-calendar-pwa-v6");
  assert.equal(await intercept("/app.js"), "weather-calendar-pwa-v6");
});
