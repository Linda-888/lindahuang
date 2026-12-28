"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const appDir = process.env.CAMPUS_APP_DIR || __dirname;
const html = fs.readFileSync(path.join(appDir, "index.html"), "utf8");
const app = fs.readFileSync(path.join(appDir, "app.js"), "utf8");

function element(id) {
  return { id, value: "", textContent: "", hidden: false };
}

// Keep this test independent of the server and of real student records. The
// preview must work entirely with visitor-entered data.
const ids = ["guest-interests", "guest-preview-time", "guest-preview-interest", "guest-preview-title", "guest-preview-selected-time"];
const elements = Object.fromEntries(ids.map((id) => [id, element(id)]));
const context = {
  document: {
    getElementById(id) { return elements[id] || null; },
    addEventListener() {},
  },
  fetch() { throw new Error("A guest preview must not call a private API"); },
};
vm.createContext(context);
vm.runInContext(app + "\nglobalThis.guestTestApi = { renderGuestPreview };", context, { filename: "app.js" });

test("guest page keeps sign-in optional and offers a visible preview", () => {
  assert.match(html, /<header[^>]*>[\s\S]*id="header-signin"[^>]*>Sign in<\/button>/i);
  assert.match(html, /id="guest-match-preview"/);
  assert.match(html, /id="guest-find-people"/);
  assert.match(html, /id="guest-preview-interest"/);
  assert.match(html, /id="guest-create-account"/);
  assert.match(html, /id="guest-preview-signin"/);
  assert.match(html, /id="guest-match-preview"[\s\S]*?\bExample match\b/i);
  assert.match(app, /byId\('header-signin'\)\.addEventListener\('click', \(\) => showAuthScreen\('login'\)\)/);
});

test("Find people opens the public preview before authentication", () => {
  assert.match(html, /<a[^>]*id="guest-find-people"[^>]*href="#guest-match-preview"/);
  assert.doesNotMatch(app, /byId\('guest-find-people'\)\.addEventListener\('click',[^\n]*showAuthScreen/);
  assert.match(app, /byId\('guest-create-account'\)\.addEventListener\('click', \(\) => showAuthScreen\('register'\)\)/);
  assert.match(app, /byId\('guest-preview-signin'\)\.addEventListener\('click', \(\) => showAuthScreen\('login'\)\)/);
});

test("preview follows guest interests without a network request", () => {
  elements["guest-interests"].value = "photography, hiking";
  elements["guest-preview-time"].value = "Saturday at 11:00 AM";
  context.guestTestApi.renderGuestPreview();
  assert.match(elements["guest-preview-interest"].textContent, /photography/i);
  assert.equal(elements["guest-preview-selected-time"].textContent, "Saturday at 11:00 AM");
  elements["guest-interests"].value = "badminton";
  context.guestTestApi.renderGuestPreview();
  assert.match(elements["guest-preview-interest"].textContent, /badminton/i);
});
