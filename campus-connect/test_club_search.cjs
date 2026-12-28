"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// The browser app does not expose modules. Load its pure search helpers in an
// isolated context without running DOMContentLoaded or contacting the site.
const context = { document: { addEventListener() {} } };
vm.createContext(context);
const appPath = process.env.CAMPUS_APP_JS || path.join(__dirname, "app.js");
vm.runInContext(
  fs.readFileSync(appPath, "utf8") +
    "\nglobalThis.clubTestApi = { rankClubs, searchClubs, clubQueryScore };",
  context,
  { filename: "app.js" },
);
const { rankClubs, searchClubs, clubQueryScore } = context.clubTestApi;

const clubs = [
  {
    id: 1,
    name: "Badminton For Fun",
    description: "Recreational racket sports and social play.",
    tags: ["badminton", "sports"],
    url: "https://one.illinois.edu/BadmintonForFun/",
  },
  {
    id: 2,
    name: "Flashpoint Photography Club",
    description: "Photography workshops and photo walks.",
    tags: ["photography", "arts"],
    url: "https://one.illinois.edu/FlashpointPhotographyClub/",
  },
  {
    id: 3,
    name: "Outdoor Adventure Club",
    description: "Hiking and camping with other students.",
    tags: ["hiking", "outdoors"],
    url: "https://one.illinois.edu/OutdoorAdventureClub/",
  },
];

test("search finds clubs by name, description, and tags", () => {
  assert.equal(searchClubs(clubs, "BADMINTON", []).map(({ club }) => club.id).join(), "1");
  assert.equal(searchClubs(clubs, "photo walks", []).map(({ club }) => club.id).join(), "2");
  assert.equal(searchClubs(clubs, "outdoors", []).map(({ club }) => club.id).join(), "3");
});

test("search requires every query term and returns an empty result when appropriate", () => {
  assert.equal(searchClubs(clubs, "badminton hiking", []).length, 0);
  assert.equal(searchClubs(clubs, "unknown activity", []).length, 0);
});

test("interest matching gives a relevant club and an explanation", () => {
  const matches = rankClubs(clubs, ["badminton"]);
  assert.equal(matches[0].club.id, 1);
  assert.ok(matches[0].score > 0);
  assert.match(matches[0].reason.toLowerCase(), /badminton/);
});

test("an exact club-name query ranks above a description-only match", () => {
  const named = clubs[0];
  const mentioned = { ...clubs[2], description: "Badminton For Fun is a past group theme." };
  assert.ok(clubQueryScore(named, "badminton for fun") > clubQueryScore(mentioned, "badminton for fun"));
});

test("search still finds a club when saved interests differ", () => {
  assert.equal(searchClubs(clubs, "photography", ["badminton"]).map(({ club }) => club.id).join(), "2");
});

test("Unicode club names and tags remain searchable", () => {
  const chineseClub = {
    id: 4,
    name: "中国学生会",
    description: "Community activities for students.",
    tags: ["中文", "文化"],
    url: "https://one.illinois.edu/ChineseStudents/",
  };
  assert.equal(searchClubs([chineseClub], "中国", []).map(({ club }) => club.id).join(), "4");
});
